import io
import json
import pathlib
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from lab import cli
from lab import events as E
from lab import report as R

BENCH = pathlib.Path(__file__).resolve().parent.parent / "bench"


def metrics(gbps, cpu=0.5):
    one = lambda v: {"median": v, "min": v, "max": v, "n": 3, "cv": 0.01}
    test = {"gbps": one(gbps), "gw_proc_cpu_s_per_gb": one(cpu), "server_proc_cpu_s_per_gb": one(cpu * 2)}
    return {"p4-up": test, "p4-down": test, "rss": {"gw_peak_kib": one(18432), "server_peak_kib": one(16384)}}


def result(ours=8.3, rival=6.5, status="ok", compat=None):
    cores = {"ours": {"status": status, "metrics": metrics(ours), "samples": []} if status == "ok" else
             {"status": status, "reason": "did not start"},
             "tachyon": {"status": "ok", "metrics": metrics(rival), "samples": []}}
    return {"started": "2026-11-17 05:10:03", "stand": "mystand",
            "cores": {"ours": {"version": "my-branch@59deac3a1b2c", "sha256": "ab" * 32}},
            "settings": {"remote": {"client": {}}, "streams": [4], "tests": ["tcp-up", "tcp-down"], "runs": 3,
                         "budgets": ["1"], "cores": ["ours", "tachyon"], "command": "bench bench"},
            "perf": {"vless.grpc.tls@1": {"case": {"id": "vless.grpc.tls"}, "budget": {"name": "1"}, "cores": cores}},
            **({"compat": compat} if compat else {})}


class Summary(unittest.TestCase):
    def test_schema(self):
        doc, code = R.summary(result(), "results/main-baseline")
        self.assertEqual(code, 0)
        self.assertEqual((doc["schema"], doc["run"], doc["stand"], doc["ours"]), (1, "main-baseline", "mystand", "59deac3"))
        cell = doc["cells"][0]
        self.assertEqual((cell["case"], cell["core"], cell["budget"], cell["streams"]), ("vless.grpc.tls", "ours", "1", 4))
        self.assertEqual((cell["up_gbps"], cell["cpu_s_per_gb"], cell["rss_mib"]["client"]),
                         (8.3, {"client": 0.5, "server": 1.0}, 18.0))
        self.assertEqual(doc["verdict"]["ahead_of"], {"tachyon": 100})
        self.assertIn("cpu_client", R.csv_text(doc).splitlines()[0])

    def test_exit_codes(self):
        self.assertEqual(R.summary(result(ours=7.5), "r", result(ours=8.3), 5.0)[1], 3)
        self.assertEqual(R.summary(result(ours=8.0), "r", result(ours=8.3), 5.0)[1], 0)
        self.assertEqual(R.summary(result(ours=8.35), "r", result(ours=8.3), 0.1)[1], 0)
        self.assertEqual(R.summary(result(status="fail"), "r")[1], 1)
        compat = {"clean": {"vless.grpc.tls": {"pairs": {"ours->xray": {"verdict": "FAIL", "reason": "x"}}}}}
        self.assertEqual(R.summary(result(compat=compat), "r")[1], 4)

    def test_noise(self):
        rows = R.diff(result(ours=8.30), result(ours=8.35))
        self.assertTrue(next(r for r in rows if r["core"] == "ours" and r["key"] == "gbps")["noise"])
        rows = R.diff(result(ours=8.30), result(ours=8.60))
        self.assertFalse(next(r for r in rows if r["core"] == "ours" and r["key"] == "gbps")["noise"])


class Automate(unittest.TestCase):
    def run_with(self, argv, res):
        out = tempfile.mkdtemp()
        o = cli.build_parser().parse_args(argv + ["--out", out])

        def fake(o, argv):
            cli.baseline_of(o)
            cli.begin(o, argv, [mock.Mock(id="vless.grpc.tls")], {}, "mystand", [])
            (pathlib.Path(o.out) / "result.json").write_text(json.dumps(res))
        with mock.patch.object(cli, "cmd_run", fake), mock.patch.object(E.EV, "listen"):
            code = cli.automate(o, argv)
        events = [json.loads(l) for l in (pathlib.Path(out) / "events.jsonl").read_text().splitlines()]
        return code, events

    def test_regression_and_events(self):
        base = tempfile.mkdtemp()
        (pathlib.Path(base) / "result.json").write_text(json.dumps(result(ours=9.0)))
        code, events = self.run_with(["bench", "--baseline", base], result(ours=8.0))
        self.assertEqual(code, 3)
        self.assertEqual([e["ev"] for e in events], ["start", "end"])
        self.assertEqual(events[-1]["verdict"]["regressions"][0]["core"], "ours")

    def test_plain_run_keeps_exit_zero(self):
        self.assertEqual(self.run_with(["run"], result(status="fail"))[0], 0)
        self.assertEqual(self.run_with(["bench"], result(status="fail"))[0], 1)


class Process(unittest.TestCase):
    def bench(self, *argv):
        return subprocess.run([sys.executable, str(BENCH), *argv], capture_output=True, text=True, timeout=60)

    def test_bad_arguments(self):
        p = self.bench("bench", "--cores", "nope", "--json")
        self.assertEqual(p.returncode, 2)
        self.assertEqual(json.loads(p.stdout)["exit"], 2)
        self.assertIn("unknown core", p.stderr)
        self.assertEqual(self.bench("bench", "--bogus").returncode, 2)
        self.assertEqual(self.bench("compat", "--config", "example", "--json").returncode, 2)

    def test_dry_run_json(self):
        p = self.bench("bench", "--config", "example", "--case", "vless.grpc.tls", "--dry-run", "--json")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(json.loads(p.stdout)["cases"], ["vless.grpc.tls"])
        self.assertIn("remote: cases 1", p.stderr)


if __name__ == "__main__":
    unittest.main()

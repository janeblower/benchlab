import http.client
import json
import os
import pathlib
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

from lab import events as E
from lab import web as W
from test_cli import result

FORM = {"kind": "bench", "stand": "mystand", "build": "my-branch", "cores": ["ours", "tachyon"],
        "cases": ["vless.grpc.tls", "vless.tcp.reality*"], "tests": ["tcp-up", "tcp-down"], "budgets": ["1", "2x0.5"],
        "streams": ["4"], "runs": "3", "seconds": ""}


class Argv(unittest.TestCase):
    def setUp(self):
        patch = mock.patch.object(W.ST, "names", return_value=["mystand"])
        patch.start()
        self.addCleanup(patch.stop)

    def test_form(self):
        self.assertEqual(W.argv_of(FORM), [
            "bench", "--config", "mystand", "--ours-ref", "my-branch", "--cores", "ours,tachyon",
            "--case", "vless.grpc.tls,vless.tcp.reality*", "--tests", "tcp-up,tcp-down", "--budgets", "1,2x0.5",
            "--streams", "4", "--runs", "3", "--offline"])
        local = W.argv_of({**FORM, "stand": "local", "kind": "compat", "netem": ["clean", "lan-1g"], "build": ""})
        self.assertEqual(local[:1] + local[local.index("--netem"):], ["compat", "--netem", "clean,lan-1g", "--offline"])
        self.assertNotIn("--budgets", local)

    def test_rejects(self):
        for bad in ({"cores": ["ours", "rm -rf"]}, {"cases": ["no.such.case"]}, {"cases": ["--out=/x"]},
                    {"stand": "nowhere"}, {"kind": "compat"}, {"budgets": ["3x2"]}, {"tests": ["tls-up"]},
                    {"build": "-x"}, {"build": "/no/such/binary"}, {"runs": "0"}, {"streams": ["a"]}, {"kind": "rm"}):
            with self.assertRaises(ValueError, msg=bad):
                W.argv_of({**FORM, **bad})

    def test_raw_argv(self):
        self.assertEqual(W.check_argv(["bench", "--cores", "ours"]), ["bench", "--cores", "ours"])
        for bad in (["bench", "--out", "/tmp/x"], ["list"], ["bench", "--bogus"], []):
            with self.assertRaises(ValueError):
                W.check_argv(bad)


FAKE_BENCH = """import json, os, sys, time
out = sys.argv[sys.argv.index("--out") + 1]
os.makedirs(out)
with open(os.path.join(out, "events.jsonl"), "w") as f:
    f.write(json.dumps({"t": time.time(), "ev": "start", "pid": os.getpid()}) + "\\n")
    f.write(json.dumps({"t": time.time(), "ev": "end", "exit": 3}) + "\\n")
sys.exit(3 if "fail" in sys.argv else 0)
"""


class Queue(unittest.TestCase):
    def setUp(self):
        d = pathlib.Path(tempfile.mkdtemp())
        (d / "bench").write_text(FAKE_BENCH)
        self.busy = False
        self.q = W.Queue(d / "queue", d / "results", d / "bench", busy=lambda: self.busy)

    def drain(self):
        for _ in range(100):
            self.q.tick()
            if not any(j["state"] in ("queued", "running") for j in self.q.jobs()):
                return
            time.sleep(0.05)

    def test_order_cancel_pause_run(self):
        a = self.q.add(["bench", "--cores", "ours"])
        b = self.q.add(["bench", "--cores", "xray", "--offline"])
        c = self.q.add(["compat"], first=True)
        self.assertEqual([j["id"] for j in self.q.jobs()], [c["id"], a["id"], b["id"]])
        self.q.move(b["id"], -1)
        self.assertEqual([j["id"] for j in self.q.jobs()], [c["id"], b["id"], a["id"]])
        self.q.cancel(c["id"])
        self.q.pause(True)
        self.q.tick()
        self.assertEqual({j["state"] for j in self.q.jobs()}, {"queued", "cancelled"})
        self.q.pause(False)
        self.busy = True
        self.q.tick()
        self.assertTrue(self.q.get(b["id"])["waiting"])
        self.busy = False
        self.drain()
        states = {j["id"]: j for j in self.q.jobs()}
        self.assertEqual((states[a["id"]]["state"], states[b["id"]]["state"]), ("done", "done"))
        self.assertTrue((self.q.results / states[a["id"]]["run"] / "events.jsonl").exists())

    def test_failed_job_and_restart(self):
        job = self.q.add(["bench"])
        job["argv"].append("fail")
        self.q.save(job)
        self.drain()
        self.assertEqual((self.q.get(job["id"])["state"], self.q.get(job["id"])["exit"]), ("failed", 3))
        # A job left running by an earlier server takes its exit code from the end event.
        job = self.q.get(job["id"])
        job.update(state="running", pid=1, exit=None)
        self.q.save(job)
        fresh = W.Queue(self.q.root, self.q.results, self.q.bench, busy=lambda: False)
        with mock.patch.object(W.E, "alive", return_value=False):
            fresh.tick()
        self.assertEqual(fresh.get(job["id"])["exit"], 3)


class Server(unittest.TestCase):
    def setUp(self):
        self.dir = pathlib.Path(tempfile.mkdtemp())
        for name, gbps in (("run-a", 8.3), ("run-b", 7.0)):
            (self.dir / name).mkdir()
            (self.dir / name / "result.json").write_text(json.dumps(result(ours=gbps)))
        events = [{"t": 1, "ev": "start", "pid": os.getpid(), "run": "run-b", "stand": "mystand", "control": ["skip"]},
                  {"t": 2, "ev": "cell", "case": "vless.grpc.tls", "core": "ours", "budget": "1", "run": 1, "runs": 3},
                  {"t": 3, "ev": "iv", "s": 0.5, "gbps": 7.9, "omitted": False}]
        (self.dir / "run-b" / "events.jsonl").write_text("".join(json.dumps(e) + "\n" for e in events))
        patches = [mock.patch.object(W, "RESULTS", self.dir), mock.patch.object(W, "PREFS", self.dir / "ui.json"),
                   mock.patch.object(W.E, "alive", return_value=True)]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        queue = W.Queue(self.dir / "queue", self.dir, self.dir / "bench", busy=lambda: False)
        self.server = W.make_server("127.0.0.1", 0, queue)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.addCleanup(self.server.stopping.set)

    def get(self, path, method="GET", body=None, host=None):
        c = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=10)
        headers = {"Content-Type": "application/json"}
        if host:
            headers["Host"] = host
        c.request(method, path, body=json.dumps(body) if body is not None else None, headers=headers)
        r = c.getresponse()
        return r.status, r.read().decode()

    def test_page_and_api(self):
        status, page = self.get("/")
        self.assertEqual(status, 200)
        self.assertIn("I18N", page)
        runs = json.loads(self.get("/api/runs")[1])
        self.assertEqual({r["run"] for r in runs}, {"run-a", "run-b"})
        self.assertEqual(json.loads(self.get("/api/live")[1])["run"], "run-b")
        cmp_ = json.loads(self.get("/api/compare?a=run-a&b=run-b")[1])
        row = next(r for r in cmp_["rows"] if r["core"] == "ours" and r["key"] == "gbps")
        self.assertFalse(row["better"] or row["noise"])
        self.assertTrue(self.get("/api/runs/run-a/csv")[1].startswith("case,budget,core"))
        self.assertEqual(self.get("/api/runs/..%2Fx/csv")[0], 400)
        self.assertEqual(json.loads(self.get("/api/pin", "POST", {"run": "run-a"})[1])["baseline"], "run-a")
        self.assertEqual(self.get("/api/control/profile", "POST", {})[0], 400)

    def test_sse_tails_the_events(self):
        c = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=10)
        c.request("GET", "/api/events/run-b")
        r = c.getresponse()
        self.assertEqual(r.getheader("Content-Type"), "text/event-stream")
        got = [r.readline() for _ in range(6)]
        with open(self.dir / "run-b" / "events.jsonl", "a") as f:
            f.write(json.dumps({"t": 4, "ev": "end", "exit": 0}) + "\n")
        got += r.read().splitlines(keepends=True)
        events = [json.loads(l[6:]) for l in got if l.startswith(b"data: ")]
        self.assertEqual([e["ev"] for e in events], ["start", "cell", "iv", "end"])

    def test_rebinding_and_cross_origin_are_refused(self):
        self.assertEqual(self.get("/api/meta", host="evil.example:8766")[0], 403)
        c = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=10)
        c.request("POST", "/api/pin", body="{}", headers={"Origin": "http://evil.example"})
        self.assertEqual(c.getresponse().status, 403)

    def test_token_when_bound_wider(self):
        self.server.token = "s3cret"
        self.assertEqual(self.get("/api/meta")[0], 403)
        self.assertEqual(self.get("/api/meta?token=s3cret")[0], 200)


if __name__ == "__main__":
    unittest.main()

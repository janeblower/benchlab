import io
import json
import os
import pathlib
import tempfile
import unittest
from unittest import mock

from lab import events as E
from lab import remote as RM
from lab import runner as X

STREAM = [
    '{"event":"start","data":{"version":"iperf 3.17"}}\n',
    '{"event":"interval","data":{"sum":{"start":0,"end":0.5,"bits_per_second":4.2e9,"omitted":true}}}\n',
    '{"event":"interval","data":{"sum":{"start":0.5,"end":1.0,"bits_per_second":8.31e9,"omitted":false}}}\n',
    '{"event":"end","data":{"sum_received":{"bytes":100,"bits_per_second":8.3e9}}}\n',
]


class Iperf(unittest.TestCase):
    def test_stream_assembles_the_document(self):
        seen = []
        res = E.iperf_stream(STREAM, seen.append)
        self.assertEqual(len(res["intervals"]), 2)
        self.assertEqual(res["end"]["sum_received"]["bytes"], 100)
        self.assertEqual(len(seen), 2)
        self.assertNotIn("error", res)
        self.assertEqual(E.interval(seen[1]), {"s": 1.0, "gbps": 8.31, "omitted": False})
        self.assertTrue(E.interval(seen[0])["omitted"])

    def test_stream_error(self):
        self.assertEqual(E.iperf_stream(['{"event":"error","data":"unable to connect"}'])["error"], "unable to connect")
        self.assertIn("refused", E.iperf_stream(["ssh: connect refused\n"])["error"])


class RemoteIperf(unittest.TestCase):
    def stand(self, stream):
        st = RM.Stand.__new__(RM.Stand)
        st.json_stream = stream
        st.nic, st.target = True, "192.0.2.10"
        st.client = mock.Mock(env={"BL_LOAD": "16-31"})
        st.client.stream.return_value = iter(STREAM)
        st.client.run.return_value = json.dumps({"intervals": [json.loads(STREAM[2])["data"]], "end": {}})
        return st

    def test_intervals_become_events(self):
        for stream, flag in ((True, "--json-stream"), (False, " -J")):
            seen = []
            st = self.stand(stream)
            with mock.patch.object(RM, "EV", lambda ev, **d: seen.append(ev)):
                res = st.iperf(4, 5, 1, False, label="p4-up")
            call = (st.client.stream if stream else st.client.run).call_args[0][0]
            self.assertIn(flag, call)
            self.assertIn("-i 0.5", call)
            self.assertIn("iperf3 -c 192.0.2.10 ", call)
            self.assertNotIn("netns", call)
            self.assertIn("end", res)
            self.assertEqual(seen, ["load", "iv", "iv"] if stream else ["load", "iv"])


class File(unittest.TestCase):
    def setUp(self):
        self.dir = pathlib.Path(tempfile.mkdtemp())
        self.path = self.dir / "run1" / "events.jsonl"
        self.path.parent.mkdir()
        self.ev = E.Events()

    def tearDown(self):
        self.ev.close()

    def test_write_echo_and_read(self):
        echo = io.StringIO()
        self.ev.echo = echo
        self.ev.open(self.path)
        self.ev("start", pid=os.getpid())
        self.ev("log", msg="hello")
        lines, offset = E.read(self.path)
        self.assertEqual([json.loads(l)["ev"] for l in lines], ["start", "log"])
        self.assertEqual(echo.getvalue().count("\n"), 2)
        with open(self.path, "a") as f:
            f.write('{"ev": "log", "msg": "half')
        more, offset2 = E.read(self.path, offset)
        self.assertEqual((more, offset2), ([], offset))

    def test_active_run(self):
        self.ev.open(self.path)
        self.ev("start", pid=os.getpid(), control=["skip"])
        with mock.patch.object(E, "alive", return_value=True):
            self.assertEqual(E.active(self.dir)["run"], "run1")
            self.ev("end", exit=0)
            self.assertIsNone(E.active(self.dir))

    def test_control_checks_what_the_run_takes(self):
        self.ev.open(self.path)
        self.ev("start", pid=12345, control=[])
        with mock.patch.object(E, "alive", return_value=True), mock.patch("os.kill") as kill:
            self.assertIn("error", E.control(self.dir, "profile"))
            self.assertEqual(E.control(self.dir, "stop")["action"], "stop")
            kill.assert_called_once()

    def test_flags(self):
        self.ev.flags.add("skip")
        self.assertTrue(self.ev.take("skip"))
        self.assertFalse(self.ev.take("skip"))


class Output(unittest.TestCase):
    def test_say_and_step_become_events(self):
        seen = []
        with mock.patch.object(X, "EV", lambda ev, **d: seen.append((ev, d))), \
                mock.patch("sys.stdout", io.StringIO()):
            out = X.Output()
            out.start(False, 4)
            out.say("\nrun 1/3")
            out.step("vless.tcp ours")
        self.assertEqual(seen, [("log", {"msg": "run 1/3"}),
                                ("progress", {"done": 1, "total": 4, "label": "vless.tcp ours"})])

    def test_brief(self):
        sample = {"p4-up": {"gbps": 8.3, "gw_proc_cpu_s_per_gb": 0.5, "gw_threads": {}}, "idle": {"gw_kib": 1},
                  "rss": {"gw_peak_kib": 18000, "server_peak_kib": 16000, "gw_after_kib": 1}}
        self.assertEqual(X.brief(sample), {"p4-up": {"gbps": 8.3, "gw_proc_cpu_s_per_gb": 0.5},
                                           "rss": {"gw_peak_kib": 18000, "server_peak_kib": 16000}})


if __name__ == "__main__":
    unittest.main()

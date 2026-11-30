import pathlib
import tempfile
import tomllib
import unittest
from unittest import mock

from lab import stands as ST

PROFILE = """
port = 8443
[client]
ssh = "192.0.2.10"
user = "debian"
key = "~/.ssh/id_bench"
proxy_cpus = "0-3"
[server]
ssh = "bench-server"
auth = "alias"
addr = "198.51.100.11"
jump = "admin@192.0.2.1"
"""


class Profiles(unittest.TestCase):
    def setUp(self):
        self.dir = pathlib.Path(tempfile.mkdtemp())

    def write(self, name, text):
        path = self.dir / name
        path.write_text(text)
        return str(path)

    def test_load(self):
        cfg = ST.load(self.write("mystand.toml", PROFILE))
        self.assertEqual(cfg["name"], "mystand")
        self.assertEqual(cfg["port"], 8443)
        self.assertEqual((cfg["client_addr"], cfg["server_addr"]), ("192.0.2.10", "198.51.100.11"))
        self.assertEqual(cfg["hosts"]["client"]["auth"], "key")
        self.assertTrue(cfg["hosts"]["client"]["key"].endswith("/.ssh/id_bench"))
        self.assertEqual(cfg["hosts"]["client"]["proxy_cpus"], "0-3")
        self.assertEqual(cfg["topology"], "nic")

    def test_topology(self):
        cfg = ST.load(self.write("veth.toml", 'topology = "veth"\n' + PROFILE))
        self.assertEqual(cfg["topology"], "veth")
        with self.assertRaises(SystemExit) as e:
            ST.load(self.write("odd.toml", 'topology = "lo"\n' + PROFILE))
        self.assertIn("topology must be one of nic, veth", str(e.exception))

    def test_legacy(self):
        cfg = ST.load(self.write("remote.local.toml", 'client = "192.0.2.10"\nserver = "192.0.2.11"\n'
                                 'server_addr = "10.0.0.11"\nuser = "u"\nkey = "/k"\nirq = "mlx5"\nproxy_cpus = "0-7"\n'))
        self.assertEqual(cfg["server_addr"], "10.0.0.11")
        self.assertEqual(cfg["client_addr"], "192.0.2.10")
        self.assertEqual(cfg["port"], 443)
        self.assertEqual(cfg["irq"], "mlx5")
        self.assertEqual(cfg["hosts"]["server"]["proxy_cpus"], "0-7")
        self.assertEqual(ST.ssh_argv(cfg, "server", "/c")[-1], "u@192.0.2.11")

    def test_problems(self):
        path = self.write("bad.toml", '[client]\nssh = "a"\nauth = "key"\n[server]\nuser = "u"\ncolour = 1\n')
        with self.assertRaises(SystemExit) as e:
            ST.load(path)
        for text in ("needs key", "[client] user is missing", "[server] ssh is missing", "unknown key colour"):
            self.assertIn(text, str(e.exception))

    def test_alias_resolves_through_ssh_config(self):
        with mock.patch.object(ST, "alias_address", return_value="203.0.113.5"):
            cfg = ST.normalize({"client": {"ssh": "c", "auth": "alias"}, "server": {"ssh": "s", "auth": "alias"}}, "x")
        self.assertEqual(cfg["server_addr"], "203.0.113.5")
        self.assertEqual(ST.ssh_argv(cfg, "server", "/c")[-1], "s")

    def test_ssh_argv(self):
        cfg = ST.load(self.write("v.toml", PROFILE.replace("[server]", "[server]\nssh_port = 2222")))
        argv = ST.ssh_argv(cfg, "server", "/c")
        self.assertIn("-J", argv)
        self.assertIn("2222", argv)
        self.assertNotIn("-i", argv)
        self.assertIn("-i", ST.ssh_argv(cfg, "client", "/c"))

    def test_dump_round_trip(self):
        raw = tomllib.loads(PROFILE)
        self.assertEqual(tomllib.loads(ST.dump(raw)), raw)

    def test_save(self):
        with mock.patch.object(ST, "DIR", self.dir):
            raw = tomllib.loads(PROFILE)
            raw["client"]["ssh_port"] = "22"
            path = ST.save("lab-1", raw)
            self.assertEqual(ST.load("lab-1")["hosts"]["client"]["ssh_port"], 22)
            self.assertEqual(path.name, "lab-1.toml")
            self.assertIn("lab-1", ST.names())
            for bad in ("../x", "example", ""):
                with self.assertRaises(SystemExit):
                    ST.save(bad, raw)

    def test_example_ships_placeholders_only(self):
        cfg = ST.load(str(ST.DIR / "example.toml"))
        self.assertTrue(cfg["client_addr"].startswith("192.0.2."))


GOOD = {"ssh": "ok", "sudo": "ok", "kernel": "6.12.117", "cpus": "32", "cgroup": "cgroup2fs", "iperf3": "3.18",
        "python3": "3.11", "mod_nft_tproxy": "ok", "mod_tls": "ok", "mod_wireguard": "ok", "tool_nft": "ok",
        "tool_ss": "ok", "tool_taskset": "ok", "tool_setpriv": "ok", "tool_perf": "ok", "dev": "eth0", "via": "",
        "speed": "25000"}
CFG = {"name": "mystand", "port": 443, "server_addr": "10.0.0.1"}


class Check(unittest.TestCase):
    def test_ready(self):
        res = ST.evaluate(CFG, {"client": GOOD, "server": GOOD}, {"hops": 1, "rtt_ms": 0.09},
                          {"tcp": "open", "udp": "open"})
        self.assertTrue(res["ok"])
        self.assertEqual(res["problems"], [])
        text = ST.format_check(res)
        self.assertIn("10.0.0.1, 1 hop(s), RTT 0.09 ms", text)
        self.assertIn("25 Gbit/s", text)
        self.assertTrue(text.endswith("ready"))

    def test_udp_blocked_skips_quic_only(self):
        res = ST.evaluate(CFG, {"client": GOOD, "server": GOOD}, {"hops": 1, "rtt_ms": 0.1},
                          {"tcp": "open", "udp": "no-reply"})
        self.assertTrue(res["ok"])
        (p,) = res["problems"]
        self.assertEqual((p["id"], p["level"]), ("udp", "warn"))
        self.assertIn("QUIC", p["skips"])
        self.assertIn("allow UDP 443", p["fix"])

    def test_failures_have_fixes(self):
        server = {**GOOD, "sudo": "no", "cgroup": "tmpfs", "mod_wireguard": "no", "iperf3": "3.16"}
        res = ST.evaluate(CFG, {"client": {"ssh": "no", "error": "Permission denied"}, "server": server}, None, None)
        self.assertFalse(res["ok"])
        ids = {p["id"]: p for p in res["problems"]}
        self.assertEqual(set(ids), {"ssh", "sudo", "cgroup", "wireguard", "iperf3-old"})
        self.assertIn("Permission denied", ids["ssh"]["text"])
        self.assertEqual(ids["sudo"]["skips"], ST.EVERYTHING)
        self.assertIn("NxF", ids["cgroup"]["skips"])
        self.assertIn("not ready", ST.format_check(res))

    def test_fingerprint(self):
        stand = mock.Mock(cfg={"client_addr": "a", "server_addr": "b"})
        stand.each = lambda fn: [fn(mock.Mock(role="client")), fn(mock.Mock(role="server"))]
        with mock.patch.object(ST, "probe", return_value=GOOD):
            env = ST.fingerprint({"ours": {"sha256": "ab" * 32}}, stand)
        self.assertEqual(env["binaries"]["ours"], "ab" * 8)
        self.assertEqual((env["server"]["link_mbit"], env["client"]["kernel"]), ("25000", "6.12.117"))

    def test_ports_and_path(self):
        stand = mock.Mock(cfg={"server_addr": "10.0.0.1"})
        stand.server.ssh = ["ssh", "s"]
        stand.client.run.return_value = "tcp open\nudp no-reply\n"
        server = mock.Mock()
        server.stdout.readline.return_value = "ready\n"
        with mock.patch.object(ST.subprocess, "Popen", return_value=server):
            self.assertEqual(ST.ports(stand, 443), {"tcp": "open", "udp": "no-reply"})
        server.kill.assert_called_once()
        server.stdout.readline.return_value = "Traceback\n"
        server.communicate.return_value = ("OSError: [Errno 98] Address already in use\n", None)
        with mock.patch.object(ST.subprocess, "Popen", return_value=server):
            self.assertEqual(ST.ports(stand, 443)["udp"], "busy")
        stand.client.run.return_value = "64 bytes from 10.0.0.1: icmp_seq=1 ttl=64 time=0.1 ms\n" \
                                        "rtt min/avg/max/mdev = 0.081/0.090/0.100/0.008 ms\n"
        self.assertEqual(ST.path(stand), {"hops": 1, "rtt_ms": 0.09})


if __name__ == "__main__":
    unittest.main()

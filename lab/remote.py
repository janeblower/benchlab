"""Remote mode (`bench run --remote`): the case runs between two hosts over a real NIC.

The stand profile's `topology` places the iperf3 ends:

  nic (default), both legs of the proxy cross the NIC:
    client host: iperf3 -c --lo-- tproxy -> client side of the case --NIC-->
    server host: server side of the case --NIC--> iperf3 sink on the client host
  veth, only the encrypted leg does:
    client host: netns blab-cli (iperf3) --veth-- tproxy -> client side of the case --NIC-->
    server host: server side of the case -> veth -- netns blab-tgt (iperf3 sink)

Everything is driven from this machine over ssh. Hosts and how to reach them come from a stand
profile (lab/stands.py: stands/<name>.toml, or remote.local.toml). Binaries,
configurations and the helpers are staged into `dir` on both hosts; lab/remote_host.sh sets up
and removes the plumbing and starts and stops the processes it tracks by pidfile.
"""

import concurrent.futures
import hashlib
import io
import json
import os
import pathlib
import platform
import re
import shlex
import subprocess
import tarfile
import threading
import time
import shutil

from . import cases as C
from . import report as R
from . import runner as X
from . import stand as S
from . import stands as ST
from .cores import ROOT
from .events import EV, interval, iperf_stream

LAB = pathlib.Path(__file__).resolve().parent
CLIENT_NS, TARGET = "blab-cli", "10.88.2.2"
# What a WireGuard interface that is no proxy routes into the tunnel on either host.
CLIENT_NET, TARGET_NET = "10.88.1.0/30", "10.88.2.0/30"
IPERF_PORT = 5201
AFTER_LOAD_S = 3
TESTS = ("tcp-up", "tcp-down", "udp", "latency", "conns", "memory")
# The conns test: short connections from this many processes at once, this many in all. Few
# enough that the TIME_WAIT the proxy's own connections leave does not run its ports out.
CONN_WORKERS, CONN_COUNT = 8, 8000
HELPERS = ("agent.py", "hostsnap.py", "remote_host.sh", "wgcore.py")
CGROUP = "/sys/fs/cgroup/benchlab/proxy"
# A short period keeps throttling fine-grained: with the default 100 ms a capped proxy runs
# flat out for tens of milliseconds and then stalls, which TCP sees as loss.
QUOTA_PERIOD_US = 10_000
DEFAULTS = {"runs": 3, "seconds": 5, "omit": 1, "pause": 0.2, "warmup_seconds": 1, "streams": [1, 4],
            "budgets": ["1", "2x0.5", "4x0.25"], "tests": ["tcp-up", "tcp-down"]}


def cpus_of(text):
    out = []
    for part in text.split(","):
        a, _, b = part.partition("-")
        out += range(int(a), int(b or a) + 1)
    return out


def cpulist(cpus):
    return ",".join(map(str, cpus))


def parse_budget(text):
    """`N`: N distinct physical cores; `NxF`: N cores sharing a cpu.max quota of N*F CPUs, so the
    proxy has to spread over cores to use its CPU at all."""
    m = re.fullmatch(r"(\d+)(?:x(\d*\.?\d+))?", text)
    if not m or int(m[1]) < 1 or (m[2] and not 0 < float(m[2]) <= 1):
        raise SystemExit(f"bad CPU budget {text!r}: expected N or NxF, e.g. 1, 2, 2x0.5")
    cores = int(m[1])
    return {"name": text, "cores": cores, "quota": cores * float(m[2]) if m[2] else None}


class Host:
    """One stand host over a shared ssh connection."""

    def __init__(self, cfg, role):
        self.role = role
        self.addr = cfg[role]
        self.dir = cfg["dir"]
        S.STATE.mkdir(parents=True, exist_ok=True)
        # Two stands never share a master connection. Not %C: its 40 characters and ssh's
        # temporary suffix overflow the 108 bytes of a socket path in a deep checkout.
        host = cfg["hosts"][role]
        who = "\0".join(str(host.get(k) or "") for k in ("user", "ssh", "ssh_port", "jump", "key"))
        self.ssh = ST.ssh_argv(cfg, role, S.STATE / f"ssh-{hashlib.sha256(who.encode()).hexdigest()[:12]}")
        self.env = {}

    def run(self, command, check=True, timeout=120, data=None):
        """A shell command line on the host; returns its stdout."""
        try:
            run = subprocess.run(self.ssh + [command], input=data, capture_output=True, timeout=timeout,
                                 text=data is None)
        except subprocess.TimeoutExpired:
            raise RuntimeError(f"{self.role} host: timeout: {command[:100]}")
        out = run.stdout if data is None else run.stdout.decode(errors="replace")
        err = run.stderr if data is None else run.stderr.decode(errors="replace")
        if check and run.returncode:
            raise RuntimeError(f"{self.role} host: exit {run.returncode}: {command[:100]}: "
                               f"{(err or out).strip()[-300:]}")
        return out

    def stream(self, command, timeout):
        """The lines a command prints, as they come."""
        proc = subprocess.Popen(self.ssh + [command], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        timer = threading.Timer(timeout, proc.kill)
        timer.start()
        try:
            yield from proc.stdout
        finally:
            timer.cancel()
            proc.kill()
            proc.wait()

    def helper(self, *args, check=True, timeout=120):
        env = " ".join(f"{k}={shlex.quote(str(v))}" for k, v in self.env.items())
        cmd = f"sudo env {env} sh {self.dir}/lab/remote_host.sh " + " ".join(shlex.quote(str(a)) for a in args)
        return self.run(cmd, check=check, timeout=timeout)

    def close(self):
        subprocess.run(self.ssh[:1] + ["-O", "exit"] + self.ssh[1:], capture_output=True)


class Stand:
    """Both hosts of the remote stand: staging, plumbing and the processes of a case."""

    def __init__(self, cfg):
        self.cfg = cfg
        self.client = Host(cfg, "client")
        self.server = Host(cfg, "server")
        self.hosts = (self.client, self.server)
        self.info = {}
        self.pids = {}
        self.json_stream = None
        self.nic = cfg["topology"] == "nic"
        self.target = cfg["client_addr"] if self.nic else TARGET
        self.netns = "-" if self.nic else CLIENT_NS

    def on_client(self):
        """How a command of the load starts on the client host."""
        return "sudo" if self.nic else f"sudo ip netns exec {CLIENT_NS}"

    def each(self, fn):
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            return list(pool.map(fn, self.hosts))

    def inspect(self):
        """CPU layout of the hosts. With several L3 domains (CCDs) the proxy takes distinct
        physical cores of the first one and the NIC IRQs the rest of its physical cores, so what
        it reads lands in its own L3; the load generators and the RPS of the veths get the other
        domains. Crossing a CCD costs ~200 ns against ~35 ns inside one."""
        script = ("uname -r; nproc; grep -m1 'model name' /proc/cpuinfo | cut -d: -f2; "
                  "for c in /sys/devices/system/cpu/cpu[0-9]*; do "
                  "echo ${c##*cpu} $(cat $c/topology/thread_siblings_list) "
                  "$(cat $c/cache/index3/shared_cpu_list 2>/dev/null || echo -); done")

        def one(host):
            lines = host.run(script).splitlines()
            ncpu = int(lines[1])
            rows = [l.split() for l in lines[3:]]
            siblings = {int(r[0]): cpus_of(r[1]) for r in rows}
            l3 = sorted({tuple(cpus_of(r[2])) for r in rows if r[2] != "-"})
            first = [c for c in l3[0] if min(siblings.get(c, [c])) == c] if len(l3) > 1 else []
            half = len(first) // 2
            own = self.cfg["hosts"][host.role]
            if first:
                rest = sorted(set(range(ncpu)) - set(l3[0]))
                proxy_default = cpulist(sorted(c for c in l3[0] if min(siblings[c]) in first[:half]))
                irq_default = cpulist(first[half:])
                load_default = cpulist(rest)
            else:
                proxy_default, load_default = f"0-{ncpu // 2 - 1}", f"{ncpu // 2}-{ncpu - 1}"
                irq_default = None
            proxy = cpus_of(own.get("proxy_cpus") or proxy_default)
            load = cpus_of(own.get("load_cpus") or load_default)
            irq = cpus_of(own.get("irq_cpus") or irq_default or cpulist(load))
            cores = [c for c in proxy if min(siblings.get(c, [c])) == c]
            host.env = {"BL_DIR": self.cfg["dir"], "BL_LOAD": cpulist(load),
                        "BL_LOADMASK": format(sum(1 << c for c in load), "x"),
                        "BL_IRQCPUS": " ".join(map(str, irq)), "BL_IRQ": self.cfg["irq"],
                        "BL_ADDR": self.cfg[f"{host.role}_addr"], "BL_TOPO": self.cfg["topology"]}
            return {"kernel": lines[0], "cpus": ncpu, "model": lines[2].strip(), "cores": cores,
                    "load": cpulist(load), "irq": cpulist(irq) if self.cfg["irq"] else None,
                    "l3": [cpulist(list(d)) for d in l3]}

        self.info = dict(zip(("client", "server"), self.each(one)))
        return self.info

    def budget_cpus(self, host, budget):
        cores = self.info[host.role]["cores"]
        if budget["cores"] > len(cores):
            raise SystemExit(f"budget {budget['name']}: the {host.role} host has {len(cores)} physical cores "
                             "in proxy_cpus")
        return cores[:budget["cores"]]

    def stage(self, files, binaries):
        """files: {remote relative path: bytes}; binaries: {remote relative path: local path},
        uploaded only when missing (they are kept under their SHA)."""
        d = self.cfg["dir"]
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as tar:
            for name, data in files.items():
                info = tarfile.TarInfo(name)
                info.size, info.mode, info.mtime = len(data), 0o755 if name.endswith(".sh") else 0o644, time.time()
                tar.addfile(info, io.BytesIO(data))
        blob = buf.getvalue()

        def one(host):
            host.run(f"sudo install -d -o $(id -un) -m 755 {d} && rm -rf {d}/configs {d}/lab {d}/certs "
                     f"&& mkdir -p {d}/bin {d}/run && tar -C {d} -xf -", data=blob)
            have = set(host.run(f"cd {d}/bin && find . -type f").split())
            for rel, local in binaries.items():
                if f"./{rel}" in have:
                    continue
                X.say(f"  uploading {pathlib.Path(local).name} to the {host.role} host")
                dest = f"{d}/bin/{rel}"
                host.run(f"mkdir -p {shlex.quote(os.path.dirname(dest))} && cat > {dest}.part && chmod 755 {dest}.part "
                         f"&& mv {dest}.part {dest}", data=pathlib.Path(local).read_bytes(), timeout=900)

        self.each(one)

    def up(self):
        self.down()
        self.client.helper("client-up")
        self.server.helper("server-up")

    def down(self):
        self.each(lambda h: h.helper("down", check=False))
        self.pids = {}

    def status(self):
        return {h.role: h.helper("status", check=False).strip() for h in self.hosts}

    def close(self):
        for h in self.hosts:
            h.close()

    def start(self, host, name, cpus, argv, port=None, proto=None, cgroup=False, timeout=15, link=None, netns="-"):
        """Starts a process of the case and waits for its port (or its interface `link`, or for
        nothing); returns (pid, startup ms)."""
        pid, t0 = host.helper("start", name, cpulist(cpus), netns, CGROUP if cgroup else "-", *argv).split()
        self.pids[(host.role, name)] = pid
        if link:
            wait = ("waitlink", pid, link, timeout, t0)
        elif port:
            wait = ("waitport", pid, "-", port, proto, timeout, t0)
        else:
            return pid, None
        res = host.helper(*wait, check=False, timeout=timeout + 30).strip()
        if not res.isdigit():
            log = host.run(f"tail -c 2000 {self.cfg['dir']}/run/{name}.log", check=False)
            raise RuntimeError(f"{name} on the {host.role} host {res or 'failed'}: {S.clean_error(log)}")
        return pid, int(res)

    def stop(self, host, name):
        host.helper("stop", name, check=False)
        self.pids.pop((host.role, name), None)

    def log(self, host, name):
        return host.run(f"tail -c 65536 {self.cfg['dir']}/run/{name}.log", check=False)

    def snaps(self, pids, cgroup=False):
        def one(host):
            pid = pids.get(host.role) or ""
            opt = f"--cgroup {CGROUP} " if cgroup else ""
            out = host.run(f"sudo python3 -I {self.cfg['dir']}/lab/hostsnap.py {opt}{pid or ''}")
            return json.loads(out)
        return dict(zip(("client", "server"), self.each(one)))

    def iperf(self, streams, seconds, omit, reverse, udp_mbit=0, label="warm-up"):
        """One iperf3 test; its intervals go out as events, live where iperf3 has --json-stream
        (3.17), at its end otherwise."""
        if self.json_stream is None:
            self.json_stream = ST.version(self.client.run("iperf3 --version", check=False)) >= (3, 17)
        load = self.client.env["BL_LOAD"]
        cmd = (f"{self.on_client()} timeout {seconds + omit + 30} taskset -c {load} iperf3 -c {self.target} "
               f"-p {IPERF_PORT} -P {streams} -t {seconds} -i 0.5 --connect-timeout 5000"
               + (" --json-stream" if self.json_stream else " -J")
               + (f" -O {omit}" if omit else "") + (" -R" if reverse else "")
               + (f" -u -b {udp_mbit / streams:.0f}M -l 1200" if udp_mbit else ""))
        EV("load", test=label, streams=streams, seconds=seconds, omit=omit)
        if self.json_stream:
            res = iperf_stream(self.client.stream(cmd, seconds + omit + 60), lambda iv: EV("iv", **interval(iv)))
        else:
            out = self.client.run(cmd, check=False, timeout=seconds + omit + 60)
            try:
                res = json.loads(out)
            except ValueError:
                return {"error": out.strip()[-300:] or "iperf3: no output"}
            for iv in res.get("intervals") or []:
                EV("iv", **interval(iv))
        if res.get("error") or "end" not in res:
            return {"error": f"iperf3: {res.get('error', 'no result')}"}
        return res

    def agent(self, *args, timeout=120):
        """A command of lab/agent.py where iperf3 runs, towards the target; its JSON."""
        cmd = (f"{self.on_client()} env BL_TARGET={self.target} taskset -c {self.client.env['BL_LOAD']} "
               f"python3 -I {self.cfg['dir']}/lab/agent.py " + " ".join(shlex.quote(str(a)) for a in args))
        out = self.client.run(cmd, check=False, timeout=timeout)
        try:
            return json.loads(out.strip().splitlines()[-1])
        except (ValueError, IndexError):
            return {"error": out.strip()[-300:] or "agent: no output"}


def threads(s0, s1, pid, hz):
    p0, p1 = s0["procs"].get(pid, {}), s1["procs"].get(pid, {})
    if "ticks" not in p0 or "ticks" not in p1:
        return None, {}
    per = {}
    for name, t in p1["threads"].items():
        d = t - p0["threads"].get(name, 0)
        if d:
            per[name] = d / hz
    return (p1["ticks"] - p0["ticks"]) / hz, per


def spread(per):
    """Busiest shard over the mean of the shards that worked (1.00: even)."""
    shards = [v for name, v in per.items() if name.startswith("shard-") and not name.startswith("shard-load")]
    shards = [v for v in shards if v > 0.05]
    if len(shards) < 2:
        return None
    return max(shards) / (sum(shards) / len(shards))


def busy(s0, s1, cpus=None):
    if cpus is None:
        return (s1["cpu"]["cpu"] - s0["cpu"]["cpu"]) / s1["hz"]
    return sum(s1["cpu"][f"cpu{c}"] - s0["cpu"][f"cpu{c}"] for c in cpus) / s1["hz"]


def total_bytes(res):
    """Bytes of the whole test, the omitted first seconds included, to match the CPU counters
    that cover all of it."""
    intervals = res.get("intervals") or []
    total = sum(i["sum"]["bytes"] for i in intervals if "sum" in i)
    return total or res["end"]["sum_received"]["bytes"]


def received(end):
    """The receiver's totals; iperf3 reports UDP without a receiver block when it is old."""
    return end.get("sum_received") or end["sum"]


def rss(snap, pid, key):
    return snap["procs"].get(pid, {}).get(key) if pid else None


class Session:
    def __init__(self, opts, cores, mat, outdir, cfg, settings):
        self.opts = opts
        self.cores = cores
        self.mat = mat
        self.cfg = cfg
        self.settings = settings
        self.out = pathlib.Path(outdir)
        (self.out / "raw").mkdir(parents=True, exist_ok=True)
        self.stand = Stand(cfg)
        self.probe = S.Probe(mat)
        self.wg_tool = None

    def close(self):
        try:
            self.stand.down()
        finally:
            self.stand.close()
            self.probe.save()

    def remote_bin(self, core):
        return f"{self.cfg['dir']}/bin/{core['sha256'][:12]}/{pathlib.Path(core['path']).name}"

    def stage(self, case_list):
        """Configurations of every selected case and core, certificates, helpers and binaries."""
        d = self.cfg["dir"]
        files = {f"lab/{f}": (LAB / f).read_bytes() for f in HELPERS}
        for f in ("ca.pem", "server.pem", "server.key"):
            files[f"certs/{f}"] = (S.STATE / "certs" / f).read_bytes()
        for case in case_list:
            for name, core in self.cores.items():
                for role in ("client", "server"):
                    cfg = C.config(core["family"], case, self.mat, role)
                    if cfg is None:
                        continue
                    text, suffix = C.render(core["family"], cfg)
                    text = text.replace(str(S.STATE / "certs"), f"{d}/certs")
                    local = self.out / "configs" / case.id / f"{name}.{role}{suffix}"
                    local.parent.mkdir(parents=True, exist_ok=True)
                    local.write_text(text)
                    files[f"configs/{case.id}/{name}.{role}{suffix}"] = text.encode()
        binaries = {self.remote_bin(c)[len(d) + 5:]: c["path"] for c in self.cores.values()}
        if any(c.get("mode") == "wireguard-go" for c in self.cores.values()):
            # wireguard-go leaves its configuration to `wg`, which the hosts need not have.
            local = shutil.which("wg")
            if not local:
                raise SystemExit("wireguard-go: needs `wg` here, to stage it on the hosts")
            tool = {"path": local, "sha256": hashlib.sha256(pathlib.Path(local).read_bytes()).hexdigest()}
            self.wg_tool = self.remote_bin(tool)
            binaries[self.wg_tool[len(d) + 5:]] = local
        self.stand.stage(files, binaries)

    def config_path(self, core, case, role):
        suffix = ".yaml" if core["family"] in ("native", "native-kernel") else ".json"
        return f"{self.cfg['dir']}/configs/{case.id}/{core['name']}.{role}{suffix}"

    def argv(self, core, case, role):
        if core["family"] in C.WG_FAMILIES:
            argv = ["python3", "-I", f"{self.cfg['dir']}/lab/wgcore.py", core["mode"], self.remote_bin(core),
                    self.config_path(core, case, role)]
            return ["env", f"WG={self.wg_tool}"] + argv if self.wg_tool else argv
        argv = [self.remote_bin(core), "run", "-c", self.config_path(core, case, role)]
        if core.get("env"):
            argv = ["env", *core["env"]] + argv
        if core.get("unprivileged"):
            caps = "+net_admin,+net_raw,+net_bind_service"
            argv = ["setpriv", "--reuid=nobody", "--regid=nogroup", "--clear-groups",
                    f"--inh-caps={caps}", f"--ambient-caps={caps}"] + argv
        return argv

    def profile(self, pids, seconds=5):
        """perf record of both proxies during the next test (the UI's Profile button); the
        reports go to profiles/ of the result."""
        def one(host):
            if not pids.get(host.role):
                return
            data = f"{self.cfg['dir']}/run/profile.data"
            text = host.run(f"sudo perf record -q -F 499 -g -p {pids[host.role]} -o {data} -- sleep {seconds} "
                            f">/dev/null 2>&1; sudo perf report -i {data} --stdio --no-children --percent-limit 0.5 "
                            "2>&1 | head -400", check=False, timeout=seconds + 120)
            path = self.out / "profiles" / f"{time.strftime('%H%M%S')}-{host.role}.txt"
            path.parent.mkdir(exist_ok=True)
            path.write_text(text)
            EV("profile", host=host.role, path=str(path.relative_to(self.out)))
        thread = threading.Thread(target=self.stand.each, args=(one,))
        thread.start()
        return thread

    def load(self, streams, reverse, pids, cpus, quota, udp_mbit=0):
        st, s = self.stand, self.settings
        if EV.take("skip"):
            raise RuntimeError("skipped from the UI")
        kind = f"p{streams}-udp{udp_mbit}" if udp_mbit else f"p{streams}-{'down' if reverse else 'up'}"
        s0 = st.snaps(pids, quota)
        profiling = self.profile(pids) if EV.take("profile") else None
        res = st.iperf(streams, s["seconds"], s["omit"], reverse, udp_mbit, label=kind)
        if profiling:
            profiling.join()
        s1 = st.snaps(pids, quota)
        (self.out / "raw" / f"{time.time_ns()}.{kind}.json").write_text(json.dumps(res))
        if "error" in res:
            return res
        end = res["end"]
        row = received(end)
        # Datagrams lost on the way are no goodput: UDP counts what arrived.
        gb = (row["bytes"] if udp_mbit else total_bytes(res)) / 1e9
        out = {"gbps": row["bits_per_second"] / 1e9, "bytes": row["bytes"]}
        if udp_mbit:
            out["loss_pct"] = row.get("lost_percent")
        if end.get("sum_sent", {}).get("retransmits") is not None:
            out["retransmits"] = end["sum_sent"]["retransmits"]
        for side, host in (("gw", "client"), ("server", "server")):
            proc, per = threads(s0[host], s1[host], pids[host], s1[host]["hz"])
            if proc is not None:
                out[f"{side}_proc_cpu_s_per_gb"] = proc / gb
                out[f"{side}_threads"] = {k: round(v, 3) for k, v in sorted(per.items(), key=lambda kv: -kv[1])}
                if spread(per) is not None:
                    out[f"{side}_shard_spread"] = spread(per)
            c0, c1 = s0[host].get("cgroup"), s1[host].get("cgroup")
            if c0 and c1 and c1["nr_periods"] > c0["nr_periods"]:
                out[f"{side}_throttled_share"] = ((c1["nr_throttled"] - c0["nr_throttled"])
                                                  / (c1["nr_periods"] - c0["nr_periods"]))
            out[f"{side}_cpu_s_per_gb"] = busy(s0[host], s1[host], cpus[host]) / gb
            out[f"{side}_host_cpu_s_per_gb"] = busy(s0[host], s1[host]) / gb
        if profiling:
            out["profiled"] = True
        EV("snap", test=kind, **{k: v for k, v in out.items() if not isinstance(v, dict)},
           gw_rss_kib=rss(s1["client"], pids["client"], "Rss"), server_rss_kib=rss(s1["server"], pids["server"], "Rss"),
           shards={k: v for k, v in (out.get("gw_threads") or {}).items()
                   if k.startswith("shard-") and not k.startswith("shard-load")})
        return out

    def udp_search(self, streams, pids, cpus, quota):
        """The highest UDP goodput with loss at most X.UDP_LOSS_MAX, the offered rate doubling
        from --udp-start-mbit, as the local stand searches it."""
        s = self.settings
        best = last = None
        mbit = s["udp_start_mbit"]
        while mbit <= s["udp_mbit"]:
            time.sleep(s["pause"])
            res = self.load(streams, False, pids, cpus, quota, udp_mbit=mbit)
            if "error" in res:
                return res if best is None else best
            res["offered_mbit"] = mbit
            last = res
            if (res.get("loss_pct") or 0) > X.UDP_LOSS_MAX:
                break
            best = res
            mbit *= 2
        out = dict(best or {"gbps": 0.0, "bytes": 0})
        if last is not None and last is not best:
            out.update(flood_offered_mbit=last["offered_mbit"], flood_gbps=last["gbps"],
                       flood_loss_pct=last.get("loss_pct"))
        return out

    def hold(self, pids):
        """RSS with --hold echo-confirmed connections open through the case, against the RSS just
        before they open."""
        st, s, d = self.stand, self.settings, self.cfg["dir"]
        before = st.snaps(pids)
        argv = ["env", f"BL_TARGET={st.target}", "python3", "-I", f"{d}/lab/agent.py", "hold", s["hold"], 16384,
                s["hold_timeout"]]
        st.start(st.client, "hold", cpus_of(st.client.env["BL_LOAD"]), argv, netns=st.netns)
        try:
            deadline = time.monotonic() + s["hold_timeout"] + 30
            ready = ""
            while not ready and time.monotonic() < deadline:
                time.sleep(1)
                ready = st.client.run(f"grep -m1 ^ready {d}/run/hold.log", check=False).strip()
            if not ready:
                return {"error": "hold did not finish: " + S.clean_error(st.log(st.client, "hold"))}
            held = int(ready.split()[1])
            time.sleep(2)
            after = st.snaps(pids)
        finally:
            st.stop(st.client, "hold")
        if not held:
            return {"error": "no connection held"}
        out = {"held": held, "asked": s["hold"]}
        for side, host in (("gw", "client"), ("server", "server")):
            idle, full = rss(before[host], pids[host], "Rss"), rss(after[host], pids[host], "Rss")
            if idle is not None and full is not None:
                out.update({f"{side}_idle_kib": idle, f"{side}_held_kib": full,
                            f"{side}_kib_per_conn": (full - idle) / held})
        return out

    def conns(self, pids):
        """Short connections through the case as fast as the client makes them: their rate, and
        the CPU of each proxy per connection."""
        st = self.stand
        s0 = st.snaps(pids)
        res = st.agent("conns", CONN_WORKERS, CONN_COUNT, timeout=600)
        s1 = st.snaps(pids)
        if "error" in res:
            return res
        if not res["conns"]:
            return {"error": "no connection made"}
        out = {"per_s": res["conns"] / res["seconds"], "failed": res["failed"]}
        for side, host in (("gw", "client"), ("server", "server")):
            proc, _ = threads(s0[host], s1[host], pids[host], s1[host]["hz"])
            if proc is not None:
                out[f"{side}_cpu_us_per_conn"] = proc * 1e6 / res["conns"]
        return out

    def wg_pid(self, host, core, case, role):
        """The pid of wireguard-go, which lab/wgcore.py writes next to the configuration; none
        for an interface of the kernel."""
        if core["mode"].startswith("kernel"):
            return None
        path = self.config_path(core, case, role) + ".pid"
        for _ in range(50):
            pid = host.run(f"cat {path} 2>/dev/null", check=False).strip()
            if pid:
                return pid
            time.sleep(0.1)
        raise RuntimeError(f"{core['name']} {role}: no pid in {path}")

    def measure(self, case, core, budget, label, hold=False):
        """One session: both sides up, a warm-up load, every test, memory after; then down."""
        st, s = self.stand, self.settings
        cpus = {h.role: st.budget_cpus(h, budget) for h in st.hosts}
        port, proto = case.server_port, "u" if case.server_udp else "t"
        quota = budget["quota"] is not None
        # A WireGuard interface that is no proxy routes the stand's traffic itself.
        routed = core["family"] in C.WG_FAMILIES
        sample, started = {}, []
        try:
            if quota:
                # One cgroup per host holds the whole proxy, whatever its threads.
                st.each(lambda h: h.helper("quota", round(budget["quota"] * QUOTA_PERIOD_US)))
            if routed:
                st.each(lambda h: h.helper("forward"))
                st.client.helper("tproxy", "off")
                st.each(lambda h: h.run(f"sudo rm -f {self.config_path(core, case, h.role)}.pid"))
            started.append(st.server)
            spid, sms = st.start(st.server, "server", cpus["server"], self.argv(core, case, "server"), port, proto,
                                 quota)
            started.append(st.client)
            if routed:
                gpid, gms = st.start(st.client, "client", cpus["client"], self.argv(core, case, "client"),
                                     cgroup=quota, link="wgc0")
                spid, gpid = self.wg_pid(st.server, core, case, "server"), self.wg_pid(st.client, core, case, "client")
            else:
                gpid, gms = st.start(st.client, "client", cpus["client"], self.argv(core, case, "client"), 7895, "t",
                                     quota)
            pids = {"client": gpid, "server": spid}
            sample["startup"] = {"gw_ms": gms, "server_ms": sms}
            time.sleep(0.5)
            idle = st.snaps(pids)
            sample["idle"] = {"gw_kib": rss(idle["client"], gpid, "Rss"), "server_kib": rss(idle["server"], spid, "Rss")}
            if s["warmup_seconds"]:
                warm = st.iperf(max(s["streams"]), s["warmup_seconds"], 0, False)
                if "error" in warm:
                    return {"error": f"warm-up: {warm['error']}"}
            if "latency" in s["tests"]:
                lat = st.agent("latency", 200, "/dev/null")
                if "error" in lat:
                    return {"error": f"latency: {lat['error']}"}
                sample["latency"] = {"connect_echo_p50_ms": lat["connect_echo_ms"]["p50"],
                                     "connect_echo_p95_ms": lat["connect_echo_ms"]["p95"],
                                     "echo_p50_ms": lat["echo_ms"]["p50"], "echo_p99_ms": lat["echo_ms"]["p99"]}
            if "conns" in s["tests"]:
                res = self.conns(pids)
                if "error" in res:
                    return {"error": f"conns: {res['error']}"}
                sample["conns"] = res
            for streams in s["streams"]:
                for test in ("tcp-up", "tcp-down"):
                    if test not in s["tests"]:
                        continue
                    time.sleep(s["pause"])
                    res = self.load(streams, test == "tcp-down", pids, cpus, quota)
                    if "error" in res:
                        return {"error": f"P{streams} {test}: {res['error']}"}
                    sample[f"p{streams}-{test[4:]}"] = res
            if "udp" in s["tests"] and case.udp:
                res = self.udp_search(R.remote_main_streams(s), pids, cpus, quota)
                if "error" in res:
                    return {"error": f"udp: {res['error']}"}
                sample["udp"] = res
            time.sleep(AFTER_LOAD_S)
            fin = st.snaps(pids)
            sample["rss"] = {"gw_peak_kib": rss(fin["client"], gpid, "VmHWM"),
                             "server_peak_kib": rss(fin["server"], spid, "VmHWM"),
                             "gw_after_kib": rss(fin["client"], gpid, "Rss"),
                             "server_after_kib": rss(fin["server"], spid, "Rss")}
            if hold and "memory" in s["tests"]:
                mem = self.hold(pids)
                sample["memory" if "error" not in mem else "memory_error"] = mem
            return sample
        except (RuntimeError, KeyError) as error:
            return {"error": str(error)}
        finally:
            logs = self.out / "logs" / label
            logs.mkdir(parents=True, exist_ok=True)
            for host in started:
                role = host.role
                st.stop(host, role)
                (logs / f"{role}-{core['name']}.log").write_text(st.log(host, role))
            if routed:
                st.each(lambda h: h.run("sudo ip link del wgc0 2>/dev/null; sudo ip link del wgs0 2>/dev/null",
                                        check=False))
                st.client.helper("tproxy", "on", check=False)


def settings_of(o):
    s = {k: (list(v) if isinstance(v, list) else v) for k, v in DEFAULTS.items()}
    for key in ("runs", "seconds", "omit", "pause", "warmup_seconds"):
        if getattr(o, key, None) is not None:
            s[key] = getattr(o, key)
    if o.streams:
        s["streams"] = [int(p) for p in o.streams]
    if o.budgets:
        s["budgets"] = o.budgets
    if o.tests:
        bad = set(o.tests) - set(TESTS)
        if bad:
            raise SystemExit(f"--remote runs only {', '.join(TESTS)}, not {', '.join(sorted(bad))}")
        s["tests"] = [t for t in TESTS if t in o.tests]
    s.update(hold=o.hold or 1000, hold_timeout=o.hold_timeout, udp_start_mbit=o.udp_start_mbit, udp_mbit=o.udp_mbit)
    s["budget_specs"] = [parse_budget(b) for b in s["budgets"]]
    return s


def unsupported(case, core, topology):
    if case.serverless:
        return "no server side to place on the server host"
    if topology == "nic" and core["family"] in C.WG_FAMILIES:
        return "routes the stand's own subnets: needs topology = \"veth\""
    return None


def supports(session, case, core):
    """Why a core cannot run a case, or None. Whether the kernel has a WireGuard module is up to
    the hosts, not this machine: a missing one fails the start instead."""
    if core["family"] != "native-kernel":
        return session.probe.supports(core, case)
    if any(C.config(core["family"], case, session.mat, role) is None for role in ("client", "server")):
        return "not expressible in this core's configuration"
    return None


def run(session, case_list, core_names, results):
    """Runs outermost, then budgets and cases, the core order rotated per run, so the samples of
    a cell are spread over the whole campaign."""
    s = session.settings
    entries, active, errors = {}, {}, {}
    for case in case_list:
        reasons = {n: unsupported(case, session.cores[n], session.cfg["topology"])
                   or supports(session, case, session.cores[n])
                   for n in core_names}
        for b in s["budget_specs"]:
            key = f"{case.id}@{b['name']}"
            entries[key] = results.setdefault(key, {"case": case.__dict__ | {"id": case.id}, "budget": b, "cores": {}})
            for n, reason in reasons.items():
                if reason:
                    entries[key]["cores"][n] = {"status": "n/a", "reason": reason}
            active[key] = [n for n in core_names if not reasons[n]]
    samples = {key: {n: [] for n in names} for key, names in active.items()}
    for run_ in range(s["runs"]):
        for b in s["budget_specs"]:
            for case in case_list:
                key = f"{case.id}@{b['name']}"
                names = active[key]
                if not names:
                    continue
                X.say(f"\nrun {run_ + 1}/{s['runs']}, budget {b['name']}: {case.id}")
                k = run_ % len(names)
                for name in names[k:] + names[:k]:
                    if (key, name) in errors:
                        X.OUT.step(f"{key} {name}")
                        continue
                    EV("cell", case=case.id, budget=b["name"], core=name, run=run_ + 1, runs=s["runs"])
                    sample = session.measure(case, session.cores[name], b, f"{case.id}/{b['name']}/{name}/run{run_}",
                                             hold=run_ == s["runs"] - 1)
                    EV("result", case=case.id, budget=b["name"], core=name, run=run_ + 1, error=sample.get("error"),
                       sample=X.brief(sample))
                    X.OUT.step(f"{key} {name}")
                    if "error" in sample:
                        errors[(key, name)] = sample["error"]
                        X.say(f"  {name:9} FAIL {sample['error']}")
                        continue
                    samples[key][name].append(sample)
                    X.say("  " + line(name, sample, run_ + 1, s["runs"]))
    for key, names in active.items():
        for name in names:
            if (key, name) in errors:
                entries[key]["cores"][name] = {"status": "fail", "reason": errors[(key, name)],
                                               "samples": samples[key][name]}
            else:
                entries[key]["cores"][name] = {"status": "ok", "metrics": X.aggregate(samples[key][name]),
                                               "samples": samples[key][name]}
                memory_error = next((x["memory_error"]["error"] for x in samples[key][name] if "memory_error" in x), None)
                if memory_error:
                    entries[key]["cores"][name]["memory_error"] = memory_error
    session.probe.save()


def line(name, sample, run_, runs):
    parts = [f"{name:9} run {run_}/{runs}"]
    for kind, res in sample.items():
        if kind.startswith("p") and "gbps" in res:
            parts.append(f"{kind} {res['gbps']:.2f}"
                         + (f" ({res.get('gw_proc_cpu_s_per_gb', 0):.2f}+{res.get('server_proc_cpu_s_per_gb', 0):.2f})"))
    if "udp" in sample:
        parts.append(f"udp {sample['udp']['gbps']:.2f}")
    if "latency" in sample:
        parts.append(f"conn+echo p50 {sample['latency']['connect_echo_p50_ms']:.2f} ms")
    if "conns" in sample:
        c = sample["conns"]
        parts.append(f"{c['per_s']:.0f} conn/s ({c.get('gw_cpu_us_per_conn', 0):.0f}+{c.get('server_cpu_us_per_conn', 0):.0f} us)")
    mib = lambda kib: f"{kib / 1024:.1f}" if kib else "-"
    parts.append(f"peak {mib(sample['rss']['gw_peak_kib'])}/{mib(sample['rss']['server_peak_kib'])} MiB")
    if "memory" in sample:
        m = sample["memory"]
        parts.append(f"{m['held']} held {mib(m.get('gw_held_kib'))}/{mib(m.get('server_held_kib'))} MiB")
    return " | ".join(parts)


def plumbing(o):
    """`bench remote up|down|status`."""
    cfg = ST.load(o.remote_config)
    stand = Stand(cfg)
    try:
        stand.inspect()
        if o.action == "up":
            stand.stage({f"lab/{f}": (LAB / f).read_bytes() for f in HELPERS}
                        | {f"certs/{f}": (S.STATE / "certs" / f).read_bytes()
                           for f in ("ca.pem", "server.pem", "server.key")}, {})
            stand.up()
        elif o.action == "down":
            stand.down()
        for role, text in stand.status().items():
            print(f"{role} host:\n" + ("\n".join("  " + l for l in text.splitlines()) or "  clean"))
    finally:
        stand.close()


def cmd_run(o, argv, case_list, cores, mat):
    """The remote counterpart of cli.cmd_run; returns the result directory."""
    cfg = ST.load(o.remote_config)
    settings = settings_of(o)
    C.SERVER, C.PORT = cfg["server_addr"], cfg["port"]
    C.CLIENT_NET, C.TARGET_NET = CLIENT_NET, TARGET_NET
    started = time.strftime("%Y-%m-%d %H:%M:%S")
    out = pathlib.Path(o.out or ROOT / "results" / f"{time.strftime('%Y%m%d-%H%M%S')}-remote")
    out.mkdir(parents=True, exist_ok=True)
    session = Session(o, cores, mat, out, cfg, settings)
    result = {"started": started, "host": {"kernel": platform.release(), "cpus": os.cpu_count()},
              "cores": {n: {k: v for k, v in i.items() if k in ("version", "path", "sha256", "family")}
                        for n, i in cores.items()},
              "settings": {**{k: v for k, v in settings.items() if k != "budget_specs"}, "profile": "remote",
                           "topology": cfg["topology"],
                           "cores": o.cores, "cases": [c.id for c in case_list],
                           "command": "bench " + " ".join(shlex.quote(a) for a in argv)},
              "perf": {}}
    X.OUT.start(o.quiet, settings["runs"] * len(settings["budgets"]) * len(case_list) * len(o.cores))
    with S.lock():
        try:
            result["settings"]["remote"] = session.stand.inspect()
            result.update(stand=cfg["name"], env=ST.fingerprint(cores, session.stand))
            for name, core in cores.items():
                if core.get("mode", "").startswith("kernel"):
                    core["version"] = result["cores"][name]["version"] = f"kernel {session.stand.info['server']['kernel']}"
            X.say("staging binaries and configurations")
            session.stage(case_list)
            session.stand.up()
            run(session, case_list, o.cores, result["perf"])
        except KeyboardInterrupt:
            print("\ninterrupted; writing what was measured")
            result["interrupted"] = True
        finally:
            session.close()
            result["finished"] = time.strftime("%Y-%m-%d %H:%M:%S")
            written = R.write(result, out)
    X.OUT.finish()
    if o.quiet:
        print(R.tables(result))
        print(f"results: {out}" + (" (interrupted)" if result.get("interrupted") else ""))
    else:
        print(f"\nresults: {out}")
        for path in written:
            print(f"  {path}")

"""Performance and compatibility runs over the stand."""

import json
import os
import pathlib
import statistics
import subprocess
import sys
import time

from . import cases as C
from . import stand as S
from .events import EV

PROFILES = {
    # tests: loads per case and core; runs: repetitions (median reported); warmup: discarded runs
    # compat_runs: throughput loads per pair; compat_recheck: extra rounds for a slow pair
    "quick": {"runs": 1, "warmup": 0, "seconds": 5, "clients": 4, "hold": 1000,
              "tests": ["tcp-up", "tcp-down", "latency"], "compat_runs": 1, "compat_recheck": 2},
    "full": {"runs": 5, "warmup": 1, "seconds": 10, "clients": 8, "hold": 10000,
             "tests": ["tcp-up", "tcp-down", "tcp-single", "udp", "latency", "memory"],
             "compat_runs": 3, "compat_recheck": 2},
}
PERF_TESTS = ["tcp-up", "tcp-down", "tcp-single", "tls-up", "tls-down", "udp", "latency", "memory"]
LOADS = ("tcp-up", "tcp-down", "tcp-single", "tls-up", "tls-down", "udp")
NOISY_CV = 0.10
UDP_LOSS_MAX = 5.0
AFTER_LOAD_S = 3


class Output:
    """Where a run reports to. Quiet mode drops the per-run lines and keeps a progress bar on
    stderr: redrawn in place on a terminal, a line per tenth of the run otherwise."""

    def __init__(self):
        self.quiet = False
        self.total = self.done = 0
        self.shown = -1

    def start(self, quiet, total):
        self.quiet, self.total, self.done, self.shown = quiet, total, 0, -1

    def say(self, message):
        EV("log", msg=message.strip("\n"))
        if not self.quiet:
            print(message, flush=True)

    def step(self, label=""):
        self.done += 1
        EV("progress", done=self.done, total=self.total, label=label)
        if not self.quiet or not self.total:
            return
        share = min(self.done / self.total, 1.0)
        if sys.stderr.isatty():
            bar = "#" * int(share * 30)
            print(f"\r[{bar:<30}] {self.done}/{self.total} {label:<48.48}", end="", file=sys.stderr, flush=True)
        elif int(share * 10) != self.shown:
            self.shown = int(share * 10)
            print(f"[{share * 100:3.0f}%] {self.done}/{self.total} {label}", file=sys.stderr, flush=True)

    def finish(self):
        if self.quiet and self.total and sys.stderr.isatty():
            print(file=sys.stderr)


OUT = Output()
say = OUT.say


def proc_cpu(where, pid):
    if not pid:
        return None
    try:
        fields = S.read_text(where, f"/proc/{pid}/stat").rsplit(")", 1)[1].split()
        return int(fields[11]) + int(fields[12])
    except (AttributeError, IndexError, ValueError):
        return None


def proc_status(where, pid, key):
    if not pid:
        return None
    for line in (S.read_text(where, f"/proc/{pid}/status") or "").splitlines():
        if line.startswith(key + ":"):
            return int(line.split()[1])
    return None


def smaps_rss(where, pid):
    for line in (S.read_text(where, f"/proc/{pid}/smaps_rollup") or "").splitlines():
        if line.startswith("Rss:"):
            return int(line.split()[1])
    return None


def tail(path, lines=6):
    try:
        text = pathlib.Path(path).read_text(errors="replace").splitlines()
    except OSError:
        return ""
    return S.clean_error("\n".join(text[-lines:])) if text else ""


class Session:
    def __init__(self, opts, cores, mat, outdir):
        self.opts = opts
        self.cores = cores
        self.mat = mat
        self.out = pathlib.Path(outdir)
        (self.out / "raw").mkdir(parents=True, exist_ok=True)
        self.stand = S.Stand(self.out / "work", opts.proxy_cpus, opts.server_cpus,
                             vm=(opts.vm_cpus, opts.vm_memory) if opts.vm else None,
                             cpu_quota=getattr(opts, "cpu_quota", None))
        self.probe = S.Probe(mat)
        self.hz = os.sysconf("SC_CLK_TCK")

    def close(self):
        self.stand.close()
        self.probe.save()
        S.cleanup_nobody()

    def bring_up(self, case, client, server, netem=None, label=""):
        """Starts the server side then the gateway side. Returns a dict with pids and startup
        times, or {"error": ...}."""
        st = self.stand
        st.logdir = self.out / "logs" / label if label else None
        st.up(netem)
        if case.security == "reality" or case.proto == "shadowtls":
            st.tls_site(self.mat)
        if case.proto == "wireguard":
            # sing-box's WireGuard dials its peers from the default route's interface.
            S.ns("gw", "ip", "route", "add", "default", "via", "10.202.2.10")
            S.ns("server", "ip", "route", "add", "default", "via", "10.202.3.10")
        cfg_dir = self.out / "configs" / case.id
        handles = {}
        for role, core in (("server", server), ("client", client)):
            if role == "server" and case.serverless:
                handles[role] = {"pid": None, "startup_ms": None, "log": ""}
                continue
            cfg = C.config(core["family"], case, self.mat, role)
            path, error = S.write_config(core, cfg, cfg_dir, f"{core['name']}.{role}")
            if error:
                return {"error": f"{core['name']} {role}: {error}"}
            proc, log, started, pidfile = st.start_core(core, role, path)
            if role == "server":
                port, proto = case.server_port, "udp" if case.server_udp else "tcp"
                where = "server"
            else:
                port, proto, where = 7895, "tcp", "gw"
            if core["family"] in C.WG_FAMILIES and role == "client":
                # A tunnel of the kernel or wireguard-go listens on no proxy port: the gateway
                # routes into it once its interface is up.
                port, proto = 0, "udp"
            if port and not st.wait_port(where, port, proto, 15):
                return {"error": f"{core['name']} {role} did not start: {tail(log)}", "log": str(log)}
            if not port:
                time.sleep(1)
            pid = st.pid_of(pidfile)
            if core["family"] in C.WG_FAMILIES:
                # wireguard-go's own pid; the kernel's interface has no process.
                pid = st.pid_of(f"{path}.pid") if not core["mode"].startswith("kernel") else None
            handles[role] = {"pid": pid, "startup_ms": (time.monotonic() - started) * 1000, "log": str(log)}
        time.sleep(0.3)
        return handles

    def udp_search(self, seconds, clients, h):
        """The highest UDP goodput with loss at most UDP_LOSS_MAX: the offered rate doubles from
        --udp-start-mbit until loss exceeds it (flooding far past capacity only measures how a
        core collapses, which the last step still records as `flood_*`)."""
        best = None
        last = None
        mbit = self.opts.udp_start_mbit
        while mbit <= self.opts.udp_mbit:
            res = self.load("udp", min(seconds, 5), clients, h, udp_mbit=mbit)
            if "error" in res:
                return res if best is None else best
            res["offered_mbit"] = mbit
            last = res
            if (res.get("loss_pct") or 0) > UDP_LOSS_MAX:
                break
            best = res
            mbit *= 2
        out = dict(best or {"gbps": 0.0, "bytes": 0})
        if last is not None and last is not best:
            out["flood_offered_mbit"] = last["offered_mbit"]
            out["flood_gbps"] = last["gbps"]
            out["flood_loss_pct"] = last.get("loss_pct")
        return out

    def load(self, kind, seconds, clients, h, udp_mbit=None):
        """One load with CPU accounting; kind is one of LOADS. The tls-* loads carry data shaped as
        TLS 1.3 records (what Vision splices), the tcp-* ones plain iperf3 streams."""
        st = self.stand
        streams = 1 if kind == "tcp-single" else clients
        if kind == "udp" and udp_mbit is None:
            return self.udp_search(seconds, clients, h)
        udp_mbit = udp_mbit if kind == "udp" else 0
        reverse = 1 if kind == "tcp-down" else 0
        gpid, spid = h["client"]["pid"], h["server"]["pid"]
        g0, s0 = st.busy("gw", st.gw_cpus), st.busy("server", st.server_cpus)
        pg0, ps0 = proc_cpu("gw", gpid), proc_cpu("server", spid)
        raw = self.out / "raw" / f"{time.time_ns()}.{kind}.json"
        if kind.startswith("tls-"):
            res = st.tlsish(kind[4:], clients, seconds)
        else:
            res = st.agent("load", streams, seconds, st.peer_cpus[0], len(st.peer_cpus), udp_mbit, reverse, raw,
                           timeout=seconds + 60)
        g1, s1 = st.busy("gw", st.gw_cpus), st.busy("server", st.server_cpus)
        pg1, ps1 = proc_cpu("gw", gpid), proc_cpu("server", spid)
        if "error" in res:
            return res
        gb = res["bytes"] / 1e9
        out = {"gbps": res["gbps"], "bytes": res["bytes"]}
        if gb > 0:
            out["gw_cpu_s_per_gb"] = (g1 - g0) / self.hz / gb
            if spid:
                out["server_cpu_s_per_gb"] = (s1 - s0) / self.hz / gb
            if pg0 is not None and pg1 is not None:
                out["gw_proc_cpu_s_per_gb"] = (pg1 - pg0) / self.hz / gb
            if ps0 is not None and ps1 is not None:
                out["server_proc_cpu_s_per_gb"] = (ps1 - ps0) / self.hz / gb
        if "loss_pct" in res:
            out["loss_pct"] = res["loss_pct"]
        return out

    def memory(self, count, h):
        st = self.stand
        gpid, spid = h["client"]["pid"], h["server"]["pid"]
        gi, si = smaps_rss("gw", gpid), spid and smaps_rss("server", spid)
        log = st.workdir / "hold.log"
        log.write_text("")
        proc = st.spawn("client", ["taskset", "-c", st.cpulist(st.peer_cpus), "python3", "-I", str(S.AGENT),
                                   "hold", str(count), "16384", str(self.opts.hold_timeout), *S.CLIENT_SOURCES],
                        log, ulimit=True)
        deadline = time.monotonic() + self.opts.hold_timeout + 30
        line = ""
        while time.monotonic() < deadline:
            line = next((l for l in log.read_text().splitlines() if l.startswith("ready")), "")
            if line or proc.poll() is not None:
                break
            time.sleep(0.5)
        if not line:
            return {"error": f"hold did not finish: {tail(log)}"}
        held = int(line.split()[1])
        time.sleep(2)
        gl, sl = smaps_rss("gw", gpid), spid and smaps_rss("server", spid)
        pids = subprocess.run(["sudo", "ip", "netns", "pids", f"{S.PREFIX}-client"], capture_output=True,
                              text=True).stdout.split()
        if pids:
            subprocess.run(["sudo", "kill", "-9", *pids], capture_output=True)
        if held == 0 or None in (gi, gl) or (spid and None in (si, sl)):
            return {"error": "no connection held", "held": held}
        out = {"held": held, "asked": count, "gw_idle_kib": gi, "gw_held_kib": gl, "gw_kib_per_conn": (gl - gi) / held}
        if spid:
            out.update(server_idle_kib=si, server_held_kib=sl, server_kib_per_conn=(sl - si) / held)
        return out


def summarize(values):
    values = [v for v in values if v is not None]
    if not values:
        return None
    med = statistics.median(values)
    out = {"median": med, "min": min(values), "max": max(values), "n": len(values)}
    if len(values) > 1 and med:
        out["cv"] = statistics.pstdev(values) / abs(med)
        out["noisy"] = out["cv"] > NOISY_CV
    return out


def aggregate(samples):
    """samples: list of dicts with the same nested keys -> same keys with summaries."""
    keys = {}
    for sample in samples:
        for test, values in sample.items():
            if isinstance(values, dict):
                for k, v in values.items():
                    if isinstance(v, (int, float)) and not isinstance(v, bool):
                        keys.setdefault(test, {}).setdefault(k, []).append(v)
    return {test: {k: summarize(v) for k, v in metrics.items()} for test, metrics in keys.items()}


def run_perf(session, case_list, core_names, settings, results):
    """Each core runs both sides of each case; runs interleave the cores."""
    tests = settings["tests"]
    for index, case in enumerate(case_list, 1):
        say(f"\n[{index}/{len(case_list)}] {case.id}")
        entry = results.setdefault(case.id, {"case": case.__dict__ | {"id": case.id}, "cores": {}})
        active = []
        for name in core_names:
            reason = session.probe.supports(session.cores[name], case)
            if not reason and session.opts.gateway_core:
                reason = session.probe(session.cores[session.opts.gateway_core], case, "client")
            if reason:
                entry["cores"][name] = {"status": "n/a", "reason": reason}
                say(f"  {name:9} N/A  {reason}")
                for _ in range(settings["warmup"] + settings["runs"]):
                    OUT.step(f"{case.id} {name}")
            else:
                active.append(name)
        samples = {name: [] for name in active}
        errors = {}
        total_runs = settings["warmup"] + settings["runs"]
        for run in range(total_runs):
            order = active if run % 2 == 0 else list(reversed(active))
            for name in order:
                if name in errors:
                    OUT.step(f"{case.id} {name}")
                    continue
                core = session.cores[name]
                gateway = session.cores[session.opts.gateway_core] if session.opts.gateway_core else core
                EV("cell", case=case.id, core=name, run=run + 1, runs=total_runs, warmup=run < settings["warmup"])
                h = session.bring_up(case, gateway, core, None if session.opts.link == "clean" else session.opts.link,
                                     label=f"perf/{case.id}/{name}/run{run}")
                if "error" in h:
                    errors[name] = h["error"]
                    EV("result", case=case.id, core=name, run=run + 1, error=h["error"])
                    say(f"  {name:9} FAIL {h['error']}")
                    session.stand.down()
                    OUT.step(f"{case.id} {name}")
                    continue
                sample = {"startup": {"gw_ms": h["client"]["startup_ms"], "server_ms": h["server"]["startup_ms"]},
                          "idle": {"gw_kib": smaps_rss("gw", h["client"]["pid"]),
                                   "server_kib": h["server"]["pid"] and smaps_rss("server", h["server"]["pid"])}}
                if "latency" in tests:
                    lat = session.stand.agent("latency", 200, session.out / "raw" / f"lat-{time.time_ns()}.json",
                                              timeout=120)
                    if "error" in lat:
                        errors[name] = f"latency: {lat['error']}"
                    else:
                        sample["latency"] = {"connect_echo_p50_ms": lat["connect_echo_ms"]["p50"],
                                             "connect_echo_p95_ms": lat["connect_echo_ms"]["p95"],
                                             "echo_p50_ms": lat["echo_ms"]["p50"],
                                             "echo_p99_ms": lat["echo_ms"]["p99"]}
                for kind in LOADS:
                    if kind not in tests or name in errors:
                        continue
                    if kind == "udp" and not case.udp:
                        continue
                    if EV.take("skip"):
                        errors[name] = "skipped from the UI"
                        continue
                    res = session.load(kind, settings["seconds"], settings["clients"], h)
                    if "error" in res:
                        errors[name] = f"{kind}: {res['error']}"
                    else:
                        sample[kind] = res
                if name not in errors and case.ktls:
                    (gt, gr), (st_, sr) = session.stand.ktls("gw"), session.stand.ktls("server")
                    sample["ktls"] = {"gw_tx": gt, "gw_rx": gr, "server_tx": st_, "server_rx": sr}
                if name not in errors:
                    sample["rss"] = {"gw_peak_kib": proc_status("gw", h["client"]["pid"], "VmHWM"),
                                     "server_peak_kib": proc_status("server", h["server"]["pid"], "VmHWM")}
                    if any(kind in tests for kind in LOADS):
                        # What a core gives back once the load is gone: buffer caches, allocator trim.
                        time.sleep(AFTER_LOAD_S)
                        sample["rss"].update(gw_after_kib=smaps_rss("gw", h["client"]["pid"]),
                                             server_after_kib=h["server"]["pid"] and smaps_rss("server", h["server"]["pid"]))
                if "memory" in tests and name not in errors and run == total_runs - 1:
                    mem = session.memory(settings["hold"], h)
                    if "error" in mem:
                        sample["memory_error"] = mem["error"]
                    else:
                        sample["memory"] = mem
                session.stand.down()
                EV("result", case=case.id, core=name, run=run + 1, error=errors.get(name), sample=brief(sample))
                OUT.step(f"{case.id} {name}")
                if name in errors:
                    say(f"  {name:9} FAIL {errors[name]}")
                    continue
                if run >= settings["warmup"]:
                    samples[name].append(sample)
                say("  " + perf_line(name, sample, run - settings["warmup"] + 1, settings["runs"]))
        for name in active:
            if name in errors:
                entry["cores"][name] = {"status": "fail", "reason": errors[name], "samples": samples[name]}
            else:
                memory_error = next((s.get("memory_error") for s in samples[name] if s.get("memory_error")), None)
                entry["cores"][name] = {"status": "ok", "metrics": aggregate(samples[name]),
                                        "samples": samples[name]}
                if memory_error:
                    entry["cores"][name]["memory_error"] = memory_error
        session.probe.save()


def brief(sample):
    """What the UI shows of a session: Gb/s, CPU s/GB of both sides and peak RSS per test."""
    out = {}
    for test, res in sample.items():
        if isinstance(res, dict) and "gbps" in res:
            out[test] = {k: res.get(k) for k in ("gbps", "gw_proc_cpu_s_per_gb", "server_proc_cpu_s_per_gb",
                                                  "gw_cpu_s_per_gb", "server_cpu_s_per_gb") if res.get(k) is not None}
    if sample.get("rss"):
        out["rss"] = {k: sample["rss"].get(k) for k in ("gw_peak_kib", "server_peak_kib")}
    return out


def perf_line(name, s, run, runs):
    parts = [f"{name:9} run {run}/{runs}" if run > 0 else f"{name:9} warmup"]
    for kind in LOADS:
        if kind in s:
            parts.append(f"{kind} {s[kind]['gbps']:.2f} Gb/s"
                         + (f" ({s[kind].get('gw_cpu_s_per_gb', 0):.2f}+{s[kind].get('server_cpu_s_per_gb', 0):.2f} cpu-s/GB)"
                            if kind == "tcp-up" else ""))
    if "latency" in s:
        parts.append(f"conn+echo p50 {s['latency']['connect_echo_p50_ms']:.2f} ms")
    if "memory" in s:
        parts.append(f"mem {s['memory']['gw_kib_per_conn']:.1f}/{s['memory'].get('server_kib_per_conn', 0):.1f} KiB/conn")
    return " | ".join(parts)


def integrity_size(netem):
    """Bytes per TCP flow so an integrity pass takes seconds, not minutes, on slow links."""
    spec = S.NETEM.get(netem) or ""
    flows = 4
    if "rate" in spec:
        mbit = float(spec.split("rate ")[1].split("mbit")[0])
        return flows, int(max(64 * 1024, min(16 << 20, mbit * 1e6 / 8 * 3 / flows / 2)))
    return 8, 16 << 20


def throughput(session, h, settings, runs):
    """Median over `runs` of min(upload, download), each load retried once on a load-tool
    failure; returns (samples, error)."""
    samples = []
    for _ in range(runs):
        rates = []
        for kind in ("tcp-up", "tcp-down"):
            load = session.load(kind, settings["compat_seconds"], settings["clients"], h)
            if "error" in load:
                load = session.load(kind, settings["compat_seconds"], settings["clients"], h)
            if "error" in load:
                return samples, f"{kind}: {load['error']}"
            rates.append(load["gbps"])
        samples.append(min(rates))
    return samples, None


def compat_pair(session, case, a, b, netem, flows, nbytes, settings, label):
    """Integrity first, then throughput. The cell's verdict is FAIL or, pending the
    comparison with the references, MEASURED."""
    h = session.bring_up(case, session.cores[a], session.cores[b], netem, label=label)
    try:
        if "error" in h:
            return {"verdict": "FAIL", "reason": h["error"], "log": h.get("log")}
        cell = {"logs": str(session.out / "logs" / label)}
        res = session.stand.agent("integrity", flows, nbytes, 20 if case.udp else 0,
                                  session.out / "raw" / f"int-{time.time_ns()}.json", timeout=240)
        if "error" in res:
            return {**cell, "verdict": "FAIL", "reason": f"integrity: {res['error']}"}
        cell["integrity"] = res
        problems = []
        if not res["tcp"]["ok"]:
            problems.append("tcp: " + "; ".join(res["tcp"]["errors"][:2]))
        if res.get("udp") and not res["udp"]["ok"]:
            problems.append(f"udp: lost {res['udp']['lost']}/{res['udp']['sent']}, corrupt {res['udp']['corrupt']}")
        if problems:
            return {**cell, "verdict": "FAIL", "reason": "; ".join(problems)}
        samples, error = throughput(session, h, settings, settings["compat_runs"])
        if error:
            return {**cell, "verdict": "FAIL", "reason": error, "samples": samples}
        return {**cell, "verdict": "MEASURED", "samples": samples, "gbps": statistics.median(samples)}
    finally:
        session.stand.down()


def remeasure(session, case, a, b, netem, settings, cell, label):
    if cell.get("verdict") not in ("PASS", "SLOW") or "samples" not in cell:
        return
    h = session.bring_up(case, session.cores[a], session.cores[b], netem, label=label)
    try:
        if "error" in h:
            return
        samples, error = throughput(session, h, settings, 1)
        if not error:
            cell["samples"] += samples
            cell["gbps"] = statistics.median(cell["samples"])
    finally:
        session.stand.down()


def judge(entry, a, b, ratio):
    cell = entry["pairs"][f"{a}->{b}"]
    if cell["verdict"] not in ("MEASURED", "PASS", "SLOW"):
        return
    if a == b:
        cell["verdict"] = "PASS"
        return
    refs = [entry["pairs"].get(f"{x}->{x}", {}) for x in (a, b)]
    ref_rates = [r["gbps"] for r in refs if r.get("verdict") == "PASS" and r.get("gbps")]
    if not ref_rates:
        cell["verdict"] = "PASS"
        cell["note"] = "no working reference pair to compare speed with"
        return
    ref = min(ref_rates)
    cell["reference_gbps"] = ref
    cell["speed_ratio"] = cell["gbps"] / ref if ref else None
    cell["verdict"] = "PASS" if cell["gbps"] >= ratio * ref else "SLOW"


def run_compat(session, case_list, core_names, settings, netems, results):
    """Every client core against every server core, per netem preset. A pair passes when data
    arrives intact and its throughput reaches `ratio` of the slower of the two cores' own pairs
    (the diagonal) under the same conditions. A pair found slow is measured again together with
    its references before the verdict stands, since one short load on a lossy link is noise."""
    ratio = session.opts.compat_ratio
    for netem in netems:
        say(f"\n=== netem preset: {netem} ({S.NETEM.get(netem) or 'unshaped'})")
        flows, nbytes = integrity_size(netem)
        for index, case in enumerate(case_list, 1):
            say(f"\n[{index}/{len(case_list)}] {case.id} @ {netem}")
            entry = results.setdefault(netem, {}).setdefault(case.id, {"case": case.__dict__ | {"id": case.id},
                                                                        "pairs": {}, "support": {}})
            support = {}
            for name in core_names:
                core = session.cores[name]
                support[name] = {"client": session.probe(core, case, "client"),
                                 "server": session.probe(core, case, "server")}
            entry["support"] = support
            pairs = [(a, b) for a in core_names for b in core_names]
            pairs.sort(key=lambda p: p[0] != p[1])  # the diagonal first: it is the reference
            for a, b in pairs:
                key = f"{a}->{b}"
                if support[a]["client"] or support[b]["server"]:
                    reason = (f"{a} client: {support[a]['client']}" if support[a]["client"]
                              else f"{b} server: {support[b]['server']}")
                    entry["pairs"][key] = {"verdict": "N/A", "reason": reason}
                    OUT.step(f"{case.id} {key}")
                    continue
                EV("cell", case=case.id, core=key, netem=netem)
                cell = compat_pair(session, case, a, b, netem, flows, nbytes, settings,
                                   f"compat/{netem}/{case.id}/{a}-{b}")
                entry["pairs"][key] = cell
                EV("result", case=case.id, core=key, netem=netem, verdict=cell["verdict"], gbps=cell.get("gbps"),
                   error=cell.get("reason"))
                OUT.step(f"{case.id} {key}")
                if a == b:
                    judge(entry, a, b, ratio)
                    say("  " + cell_line(a, b, cell))
            for a, b in pairs:
                judge(entry, a, b, ratio)
            slow = [(a, b) for a, b in pairs if entry["pairs"][f"{a}->{b}"]["verdict"] == "SLOW"]
            for round_ in range(settings["compat_recheck"] if slow else 0):
                involved = {(a, b) for a, b in slow} | {(x, x) for p in slow for x in p}
                for a, b in sorted(involved):
                    remeasure(session, case, a, b, netem, settings, entry["pairs"][f"{a}->{b}"],
                              f"compat/{netem}/{case.id}/{a}-{b}.recheck{round_ + 1}")
                for a, b in slow:
                    judge(entry, a, b, ratio)
                slow = [p for p in slow if entry["pairs"][f"{p[0]}->{p[1]}"]["verdict"] == "SLOW"]
                if not slow:
                    break
            for a, b in pairs:
                if a != b and entry["pairs"][f"{a}->{b}"]["verdict"] != "N/A":
                    say("  " + cell_line(a, b, entry["pairs"][f"{a}->{b}"]))
            session.probe.save()


def cell_line(a, b, cell):
    extra = ""
    if "gbps" in cell:
        extra = f" {cell['gbps']:.3f} Gb/s"
        if len(cell.get("samples", [])) > 1:
            extra += f" (median of {len(cell['samples'])})"
        if cell.get("speed_ratio") is not None:
            extra += f", {cell['speed_ratio'] * 100:.0f}% of reference {cell['reference_gbps']:.3f}"
    if cell.get("reason"):
        extra += f" {cell['reason']}"
    return f"{a:>9} -> {b:<9} {cell['verdict']:5}{extra}"


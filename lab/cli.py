"""Command line and interactive front end."""

import argparse
import json
import os
import pathlib
import platform
import shlex
import sys
import time
import traceback

from . import cases as C
from . import cores as K
from . import events as E
from . import remote as RM
from . import report as R
from . import runner as X
from . import stand as S
from . import stands as ST

RESULTS = K.ROOT / "results"
CONFIGS = K.ROOT / "configs"
PROTOS = sorted({c.proto for c in C.MATRIX})
TRANSPORTS = ["tcp", "ws", "httpupgrade", "http", "grpc", "quic", "xhttp"]
SECURITIES = ["none", "tls", "reality"]
EXTRAS = ["plain", "vision", "vlessenc", "h2mux", "smux", "yamux", "muxcool", "ktls"]
# Set once the arguments of a run are known to be good: errors before are usage errors (exit 2).
ARGS_OK = False


def csv(value):
    return [v for v in value.split(",") if v] if value else []


def add_selection(p):
    g = p.add_argument_group("selection")
    g.add_argument("--cores", type=csv, default=list(K.ALL), help=f"comma list of {','.join(K.ALL)}")
    g.add_argument("--proto", type=csv, help=f"protocols: {','.join(PROTOS)}")
    g.add_argument("--transport", type=csv, help=f"transports: {','.join(TRANSPORTS)}")
    g.add_argument("--security", type=csv, help=f"security: {','.join(SECURITIES)}")
    g.add_argument("--extra", type=csv, help=f"flow/enc/mux: {','.join(EXTRAS)} (plain = none of them)")
    g.add_argument("--case", type=csv, help="case id globs, e.g. 'vless.*.reality*'")


def percent(text):
    return float(text.rstrip("%"))


def add_run_args(r):
    add_selection(r)
    r.add_argument("--profile", choices=list(X.PROFILES), default="quick")
    r.add_argument("--tests", type=csv, help=f"perf loads: {','.join(X.PERF_TESTS)} (default from profile)")
    r.add_argument("--runs", type=int, help="measured runs per case and core")
    r.add_argument("--warmup", type=int, help="discarded runs before them")
    r.add_argument("--seconds", type=int, help="length of each load")
    r.add_argument("--clients", type=int, help="parallel streams of a load")
    r.add_argument("--hold", type=int, help="connections held for the memory test")
    r.add_argument("--hold-timeout", type=int, default=300)
    r.add_argument("--udp-start-mbit", type=int, default=250, help="first offered UDP rate (default 250)")
    r.add_argument("--udp-mbit", type=int, default=16000,
                   help="highest offered UDP rate; the rate doubles from the start until loss > 5%% (default 16000)")
    r.add_argument("--netem", type=csv, default=["clean"], help=f"compat presets: {','.join(S.NETEM)} or 'all'")
    r.add_argument("--compat-ratio", type=float, default=0.7,
                   help="cross pair must reach this share of the slower reference pair (default 0.7)")
    r.add_argument("--compat-seconds", type=int, default=4, help="length of each compat throughput load")
    r.add_argument("--compat-runs", type=int, help="throughput loads per pair, median taken (profile default)")
    r.add_argument("--compat-recheck", type=int, help="extra rounds for a pair found slow (default 2)")
    r.add_argument("--link", choices=list(S.NETEM), default="clean",
                   help="netem preset of the WAN link during perf loads (default clean: unshaped)")
    r.add_argument("--gateway-core", metavar="CORE",
                   help="perf: this core runs the gateway of every row, so rows compare servers only")
    r.add_argument("--proxy-cpus", type=int, help="CPUs of the gateway (default a fifth of all)")
    r.add_argument("--server-cpus", type=int, help="CPUs of the server (default as the gateway)")
    r.add_argument("--cpu-quota", type=float, metavar="CPUS",
                   help="cap each proxy process at CPUS CPUs (cgroup v2 cpu.max, 10 ms period), "
                        "for CPU-bound comparisons when the link is not the limit")
    r.add_argument("--vm", action="store_true",
                   help="run gw and server in KVM guests with virtio-net instead of namespaces (see lab/vm.py)")
    r.add_argument("--vm-cpus", type=int, default=4, help="vCPUs of each guest, each on a host CPU of its own (default 4)")
    r.add_argument("--vm-memory", type=int, default=1536, help="memory of each guest, MiB (default 1536)")
    g = r.add_argument_group("remote stand (--remote)")
    g.add_argument("--remote", action="store_true",
                   help="run the client side on one host and the server side on another over ssh (see README)")
    g.add_argument("--config", "--remote-config", dest="remote_config", metavar="STAND",
                   help="stand profile: NAME of stands/NAME.toml or a path; implies --remote "
                        "(default of --remote: $BENCHLAB_REMOTE or remote.local.toml)")
    g.add_argument("--streams", type=csv, help="parallel iperf3 streams, a test each (default 1,4)")
    g.add_argument("--budgets", type=csv,
                   help="proxy CPU budgets: N cores, or NxF: N cores sharing a quota of N*F CPUs "
                        f"(default {','.join(RM.DEFAULTS['budgets'])})")
    g.add_argument("--omit", type=int, help="iperf3 --omit seconds before each test (default 1)")
    g.add_argument("--pause", type=float, help="seconds between tests (default 0.2)")
    g.add_argument("--warmup-seconds", type=int, help="unrecorded load after start (default 1)")
    r.add_argument("--out", help="result directory (default results/<time>-<mode>)")
    r.add_argument("--dry-run", action="store_true", help="show what would run and exit")
    r.add_argument("-q", "--quiet", action="store_true",
                   help="only a progress bar on stderr and the final table (the full report stays in the result directory)")
    K.add_arguments(r)
    g = r.add_argument_group("automation")
    g.add_argument("--json", action="store_true",
                   help="stdout: only the summary as JSON (schema 1); the log goes to stderr")
    g.add_argument("--events", action="store_true", help="stdout: the run's events as NDJSON while it runs")
    g.add_argument("--baseline", metavar="RUN", help="result directory or its name in results/ to compare with")
    g.add_argument("--max-regression", type=percent, default=5.0, metavar="N%",
                   help="exit 3 when ours loses more than N%% of throughput or CPU against --baseline (default 5%%)")


RUNS = (("run", "run benchmarks and/or compatibility"),
        ("bench", "benchmarks, as run --mode perf (remote with --config)"),
        ("compat", "compatibility, as run --mode compat"))


def build_parser():
    p = argparse.ArgumentParser(prog="bench", description="Comparative benchmarks and interop of proxy cores. "
                                "Without a command, starts the interactive mode.")
    sub = p.add_subparsers(dest="command")

    for name, text in RUNS:
        r = sub.add_parser(name, help=text)
        if name == "run":
            r.add_argument("--mode", choices=["perf", "compat", "both"], default="perf")
        add_run_args(r)

    l = sub.add_parser("list", help="list cases and which core supports them")
    add_selection(l)
    K.add_arguments(l)

    c = sub.add_parser("configs", help="write every case's configs for every core")
    add_selection(c)
    c.add_argument("--out", default=str(CONFIGS))
    K.add_arguments(c)

    u = sub.add_parser("update", help="install the pinned third-party releases")
    u.add_argument("--ask-update", action="store_true")
    u.add_argument("--yes-update", action="store_true", help=argparse.SUPPRESS)
    u.add_argument("--force-update", action="store_true")

    rem = sub.add_parser("remote", help="set up, remove or show the plumbing of the remote stand")
    rem.add_argument("action", choices=["up", "down", "status"])
    rem.add_argument("--config", "--remote-config", dest="remote_config", metavar="STAND")

    for name, text in (("check", "check that a stand is ready: ssh, sudo, tools, modules, path, port"),
                       ("prepare", "install what a stand lacks and create its work directory")):
        c = sub.add_parser(name, help=text)
        c.add_argument("--config", "--remote-config", dest="remote_config", metavar="STAND")
        c.add_argument("--json", action="store_true")

    u = sub.add_parser("ui", help="web UI: live run, queue, history, stands")
    u.add_argument("--host", default="127.0.0.1", help="anything but loopback needs the token of state/ui-token")
    u.add_argument("--port", type=int, default=8766)

    sub.add_parser("vm-image", help="make the guest image of --vm from the Debian cloud image")
    sub.add_parser("presets", help="list netem presets")
    cmp_ = sub.add_parser("compare", help="compare two perf result directories")
    cmp_.add_argument("a")
    cmp_.add_argument("b")
    rep = sub.add_parser("report", help="re-render the markdown of a result directory")
    rep.add_argument("dir")
    rep.add_argument("--table", action="store_true", help="print the compact final table instead")
    return p


def selected_cases(o):
    return C.select(o.proto, o.transport, o.security, o.case, o.extra)


def check_cores(names):
    bad = [n for n in names if K.base_core(n) not in K.CORES]
    if bad:
        raise SystemExit(f"unknown core(s): {', '.join(bad)}")


def cmd_list(o):
    check_cores(o.cores)
    cores = K.resolve(o.cores, o)
    mat = S.materials(cores.get("xray", {}).get("path") or K.installed_path("xray"))
    probe = S.Probe(mat)
    case_list = selected_cases(o)
    width = max(len(c.id) for c in case_list) if case_list else 10
    print(f"{'case':{width}}  " + "  ".join(f"{n:>8}" for n in o.cores))
    for case in case_list:
        marks = []
        for n in o.cores:
            client = probe(cores[n], case, "client")
            server = probe(cores[n], case, "server")
            marks.append("yes" if not client and not server else "srv" if not server else "cli" if not client else "-")
        print(f"{case.id:{width}}  " + "  ".join(f"{m:>8}" for m in marks))
    probe.save()
    S.cleanup_nobody()
    print("\nyes: client and server; cli/srv: only that side; -: unsupported")


def cmd_configs(o):
    check_cores(o.cores)
    cores = K.resolve(o.cores, o)
    mat = S.materials(cores.get("xray", {}).get("path") or K.installed_path("xray"))
    out = pathlib.Path(o.out)
    count = 0
    for case in selected_cases(o):
        for name, core in cores.items():
            for role in ("client", "server"):
                cfg = C.config(core["family"], case, mat, role)
                if cfg is None:
                    continue
                S.write_config({**core, "unprivileged": False}, cfg, out / case.id, f"{name}.{role}")
                count += 1
    print(f"{count} configs in {out}/<case>/<core>.<client|server>.<json|yaml>")
    print("certificates and keys they reference: " + str(S.STATE))


def settings_of(o):
    profile = dict(X.PROFILES[o.profile])
    for key in ("runs", "warmup", "seconds", "clients", "hold", "compat_runs", "compat_recheck"):
        if getattr(o, key, None) is not None:
            profile[key] = getattr(o, key)
    if o.tests:
        bad = set(o.tests) - set(X.PERF_TESTS)
        if bad:
            raise SystemExit(f"unknown tests: {', '.join(sorted(bad))}")
        profile["tests"] = o.tests
    profile["compat_seconds"] = o.compat_seconds
    return profile


def cmd_run(o, argv):
    check_cores(o.cores)
    if o.netem == ["all"]:
        o.netem = list(S.NETEM)
    bad = [n for n in o.netem if n not in S.NETEM]
    if bad:
        raise SystemExit(f"unknown netem preset(s): {', '.join(bad)}")
    if o.gateway_core and o.gateway_core not in o.cores:
        o.cores = o.cores + [o.gateway_core]
        check_cores(o.cores)
    case_list = selected_cases(o)
    if not case_list:
        raise SystemExit("no case matches the selection (see `bench list`)")
    baseline_of(o)
    if o.remote:
        return cmd_remote(o, argv, case_list)
    settings = settings_of(o)
    modes = ["perf", "compat"] if o.mode == "both" else [o.mode]
    K.QUIET = o.quiet
    info = (lambda *a: None) if o.quiet else print
    info(f"cases: {len(case_list)}  cores: {','.join(o.cores)}  mode: {o.mode}  profile: {o.profile}")
    if "perf" in modes:
        per = settings["warmup"] + settings["runs"]
        loads = len([t for t in settings["tests"] if t != "latency" and t != "memory"])
        est = len(case_list) * len(o.cores) * per * (loads * (settings["seconds"] + 2) + 6)
        info(f"perf: tests {','.join(settings['tests'])}, {settings['runs']} runs (+{settings['warmup']} warmup), "
              f"{settings['seconds']} s × {settings['clients']} streams; at most ~{est / 60:.0f} min")
    if "compat" in modes:
        est = len(case_list) * len(o.cores) ** 2 * len(o.netem) * (
            2 * o.compat_seconds * settings["compat_runs"] + 12)
        info(f"compat: presets {','.join(o.netem)}, ratio {o.compat_ratio}; at most ~{est / 60:.0f} min")
    begin(o, argv, case_list, settings, "local", ["skip"] if "perf" in modes else [])
    if o.dry_run:
        for case in case_list:
            print("  " + case.id)
        return
    S.ensure_root_ok()
    cores = K.resolve(o.cores, o)
    for name, core in cores.items():
        info(f"  {name:9} {core['version']}")
    mat = S.materials(cores.get("xray", {}).get("path") or K.installed_path("xray"))
    started = time.strftime("%Y-%m-%d %H:%M:%S")
    out = pathlib.Path(o.out)
    os.chmod(out, 0o755)
    result = {"started": started, "host": {"kernel": platform.release(), "cpus": os.cpu_count()},
              "stand": "local", "env": ST.fingerprint(cores),
              "cores": {n: {k: v for k, v in i.items() if k in ("version", "path", "sha256", "family")}
                        for n, i in cores.items()},
              "settings": {**settings, "profile": o.profile, "cores": o.cores, "cases": [c.id for c in case_list],
                           "netem": o.netem, "netem_specs": {n: S.NETEM[n] for n in o.netem},
                           "compat_ratio": o.compat_ratio, "udp_mbit": o.udp_mbit,
                           "link": o.link, "gateway_core": o.gateway_core, "cpu_quota": o.cpu_quota,
                           "vm": {"cpus": o.vm_cpus, "memory_mib": o.vm_memory} if o.vm else None,
                           "command": "bench " + " ".join(shlex.quote(a) for a in argv)},
              "perf": {}, "compat": {}}
    total = 0
    if "perf" in modes:
        total += len(case_list) * len(o.cores) * (settings["warmup"] + settings["runs"])
    if "compat" in modes:
        total += len(case_list) * len(o.cores) ** 2 * len(o.netem)
    X.OUT.start(o.quiet, total)
    with S.lock():
        session = X.Session(o, cores, mat, out)
        result["settings"]["cpus"] = {"gw": session.stand.cpulist(session.stand.gw_cpus),
                                      "server": session.stand.cpulist(session.stand.server_cpus),
                                      "peers": session.stand.cpulist(session.stand.peer_cpus)}
        try:
            if "perf" in modes:
                X.run_perf(session, case_list, o.cores, settings, result["perf"])
                if o.cpu_quota:
                    result["settings"]["cpu_throttling"] = session.stand.throttling()
                R.write(result, out)
            if "compat" in modes:
                X.run_compat(session, case_list, o.cores, settings, o.netem, result["compat"])
        except KeyboardInterrupt:
            print("\ninterrupted; writing what was measured", file=sys.stderr)
            result["interrupted"] = True
        finally:
            session.close()
            result["finished"] = time.strftime("%Y-%m-%d %H:%M:%S")
            written = R.write(result, out)
    X.OUT.finish()
    if o.quiet:
        print(R.tables(result))
        print(f"results: {out}" + (" (interrupted)" if result.get("interrupted") else ""))
        return
    print(f"\nresults: {out}")
    for path in written:
        print(f"  {path}")


def cmd_remote(o, argv, case_list):
    clash = [f for f, v in (("--vm", o.vm), ("--cpu-quota", o.cpu_quota), ("--gateway-core", o.gateway_core),
                            ("--link", o.link != "clean"), ("--mode", o.mode != "perf")) if v]
    if clash:
        raise SystemExit(f"--remote: not with {', '.join(clash)}")
    settings = RM.settings_of(o)
    stand = ST.load(o.remote_config)
    K.QUIET = o.quiet
    info = (lambda *a: None) if o.quiet else print
    sessions = settings["runs"] * len(settings["budgets"]) * len(case_list) * len(o.cores)
    per = (settings["warmup_seconds"] + RM.AFTER_LOAD_S + 2 + len(settings["streams"]) * len(settings["tests"])
           * (settings["seconds"] + settings["omit"] + settings["pause"] + 1))
    info(f"remote: cases {len(case_list)}, cores {','.join(o.cores)}, budgets {','.join(settings['budgets'])}, "
         f"streams {','.join(map(str, settings['streams']))}, {settings['runs']} runs, {settings['seconds']} s "
         f"(+{settings['omit']} omitted); at most ~{sessions * per / 60:.0f} min")
    begin(o, argv, case_list, {k: v for k, v in settings.items() if k != "budget_specs"}, stand["name"],
          ["skip", "profile"])
    if o.dry_run:
        for case in case_list:
            print("  " + case.id)
        return
    cores = K.resolve(o.cores, o)
    for name, core in cores.items():
        info(f"  {name:9} {core['version']}")
    mat = S.materials(cores.get("xray", {}).get("path") or K.installed_path("xray"))
    RM.cmd_run(o, argv, case_list, cores, mat)


def baseline_of(o):
    o.baseline_result = None
    if o.baseline:
        path = pathlib.Path(o.baseline)
        path = path if path.is_dir() else RESULTS / o.baseline
        try:
            o.baseline_result = json.loads((path / "result.json").read_text())
        except (OSError, ValueError):
            raise SystemExit(f"--baseline: no result.json in {path}")


def begin(o, argv, case_list, settings, stand, control):
    """From here on errors are the stand's or the run's (exit 1). Makes the result directory
    and starts its events."""
    global ARGS_OK
    ARGS_OK = True
    o.case_ids = [c.id for c in case_list]
    if o.dry_run:
        return
    out = pathlib.Path(o.out or RESULTS / f"{time.strftime('%Y%m%d-%H%M%S')}-{'remote' if o.remote else o.mode}")
    out.mkdir(parents=True, exist_ok=True)
    o.out = str(out)
    E.EV.open(out / "events.jsonl")
    E.EV("start", run=out.name, pid=os.getpid(), stand=stand, mode=o.mode, cores=o.cores,
         cases=[c.id for c in case_list], settings=settings, control=control,
         command="bench " + " ".join(shlex.quote(a) for a in argv))


def automate(o, argv):
    """run, bench and compat: the run, then its summary and exit code (see README). With --json
    or --events stdout carries only JSON."""
    global ARGS_OK
    ARGS_OK = False
    if o.command != "run":
        o.mode = "perf" if o.command == "bench" else "compat"
    o.remote = o.remote or bool(o.remote_config)
    stdout = sys.stdout
    if o.json or o.events:
        # Builds and helpers inherit fd 1: all of it goes to stderr, stdout keeps the JSON.
        sys.stdout.flush()
        stdout = os.fdopen(os.dup(1), "w")
        os.dup2(2, 1)
        E.EV.echo = stdout if o.events else None
    E.EV.listen()
    code, error = 0, None
    try:
        if o.remote and o.mode != "perf":
            raise SystemExit("compatibility runs on the local stand only: drop --config/--remote")
        cmd_run(o, argv)
    except SystemExit as e:
        if not isinstance(e.code, str):
            raise
        error, code = e.code, 1 if ARGS_OK else 2
        print(error, file=sys.stderr)
    except KeyboardInterrupt:
        error, code = "interrupted", 130
    except Exception as e:
        traceback.print_exc()
        error, code = f"{type(e).__name__}: {e}", 1
    doc = {"schema": 1, "error": error}
    if o.dry_run and ARGS_OK:
        doc.update(dry_run=True, cases=o.case_ids)
    result = pathlib.Path(o.out or ".") / "result.json"
    if ARGS_OK and not o.dry_run and result.exists():
        doc, verdict = R.summary(json.loads(result.read_text()), o.out, o.baseline_result, o.max_regression)
        if o.command != "run" or o.json or o.baseline:
            code = code or verdict
    doc["exit"] = code
    E.EV("end", exit=code, error=error, verdict=doc.get("verdict"))
    E.EV.close()
    if o.json:
        stdout.write(json.dumps(doc, indent=None if o.events else 1) + "\n")
        stdout.flush()
    return code


def cmd_check(o):
    try:
        cfg = ST.load(o.remote_config)
    except SystemExit as e:
        print(e.code, file=sys.stderr)
        return 2
    if o.command == "check":
        res = ST.check(cfg)
        print(json.dumps(res, indent=1) if o.json else ST.format_check(res))
        return 0 if res["ok"] else 1
    res = ST.prepare(cfg)
    if o.json:
        print(json.dumps(res, indent=1))
    else:
        for role in ST.ROLES:
            print(f"{role} host: {'ok' if res[role]['ok'] else 'FAILED'}\n" + res[role]["log"].rstrip())
    return 0 if all(res[r]["ok"] for r in ST.ROLES) else 1


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if not argv or (argv[0].startswith("-") and argv[0] not in ("-h", "--help")):
        # Interactive; flags given on the command line (e.g. --offline, --ours PATH) are kept.
        from . import ui
        extra = argv
        argv = ui.interactive()
        if not argv:
            return
        if argv[0] != "update":
            argv += extra
        print("\nequivalent command:\n  ./bench " + " ".join(shlex.quote(a) for a in argv) + "\n")
    o = build_parser().parse_args(argv)
    if o.command in ("run", "bench", "compat"):
        sys.exit(automate(o, argv))
    elif o.command in ("check", "prepare"):
        sys.exit(cmd_check(o))
    elif o.command == "ui":
        from . import web
        web.serve(o.host, o.port)
    elif o.command == "list":
        cmd_list(o)
    elif o.command == "configs":
        cmd_configs(o)
    elif o.command == "update":
        K.check_updates(K.RELEASES, force=o.force_update, assume_yes=not o.ask_update)
    elif o.command == "remote":
        RM.plumbing(o)
    elif o.command == "vm-image":
        from . import vm
        vm.prepare()
    elif o.command == "presets":
        for name, spec in S.NETEM.items():
            print(f"{name:12} {spec or 'unshaped'}")
    elif o.command == "compare":
        R.compare(o.a, o.b)
    elif o.command == "report":
        d = pathlib.Path(o.dir)
        if o.table:
            print(R.tables(json.loads((d / "result.json").read_text())))
            return
        for path in R.write(json.loads((d / "result.json").read_text()), d):
            print(path)
    else:
        build_parser().print_help()

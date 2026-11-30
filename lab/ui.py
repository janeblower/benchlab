"""Interactive mode: asks what to run and returns the equivalent command line."""

from . import cases as C
from . import cores as K
from . import runner as X
from . import stand as S

PROTOS = sorted({c.proto for c in C.MATRIX})
TRANSPORTS = ["tcp", "ws", "httpupgrade", "http", "grpc", "quic", "xhttp"]
SECURITIES = ["none", "tls", "reality"]
EXTRAS = ["plain", "vision", "vlessenc", "h2mux", "smux", "yamux", "muxcool", "ktls"]


def ask(prompt, default=""):
    try:
        answer = input(f"{prompt}" + (f" [{default}]" if default else "") + ": ").strip()
    except EOFError:
        raise SystemExit(0)
    return answer or default


def choose_one(title, options, default=0):
    print(f"\n{title}")
    for i, (key, text) in enumerate(options, 1):
        print(f"  {i}) {text}")
    while True:
        answer = ask("choice", str(default + 1))
        if answer.isdigit() and 1 <= int(answer) <= len(options):
            return options[int(answer) - 1][0]
        print("  enter a number from the list")


def choose_many(title, options, default_all=True, hint=""):
    """Returns the chosen keys; empty input keeps the default (all or none)."""
    print(f"\n{title}" + (f"  ({hint})" if hint else ""))
    for i, (key, text) in enumerate(options, 1):
        print(f"  {i:2}) {text}")
    while True:
        answer = ask("numbers separated by spaces/commas, 'a' for all", "a" if default_all else "")
        if answer in ("a", "all", "*"):
            return [k for k, _ in options]
        if not answer:
            return []
        picks = answer.replace(",", " ").split()
        if all(p.isdigit() and 1 <= int(p) <= len(options) for p in picks):
            return [options[int(p) - 1][0] for p in dict.fromkeys(picks)]
        print("  enter numbers from the list")


def yes(prompt, default=True):
    answer = ask(prompt + " (y/n)", "y" if default else "n").lower()
    return answer in ("y", "yes", "д", "да")


def interactive():
    print("benchlab — comparative benchmarks and compatibility of proxy cores")
    action = choose_one("What to do?", [
        ("perf", "performance: throughput, CPU, memory, latency (each core against itself)"),
        ("compat", "compatibility: every client core against every server core, with netem presets"),
        ("both", "both"),
        ("list", "show the case matrix and which core supports what"),
        ("configs", "write all configs to configs/"),
        ("update", "install the pinned releases of sing-box, Xray and tachyon"),
    ])
    if action == "update":
        return ["update"]
    cores = choose_many("Cores", [(n, f"{n:9} {K.CORES[n]['title']}") for n in K.ALL])
    if not cores:
        raise SystemExit("no core selected")
    argv = [action if action in ("list", "configs") else "run"]
    if argv[0] == "run":
        argv += ["--mode", action]
    argv += ["--cores", ",".join(cores)]

    how = choose_one("Which cases?", [
        ("filter", "filter by protocol / transport / security / extras"),
        ("pick", "pick cases from the full list"),
        ("all", f"all {len(C.MATRIX)} cases"),
    ])
    if how == "filter":
        protos = choose_many("Protocols", [(p, p) for p in PROTOS])
        transports = choose_many("Transports", [(t, t) for t in TRANSPORTS])
        securities = choose_many("Security", [(s, s) for s in SECURITIES])
        extras = choose_many("Extras (flow / encryption / multiplex)",
                             [(e, e if e != "plain" else "plain (none of them)") for e in EXTRAS])
        if protos and len(protos) < len(PROTOS):
            argv += ["--proto", ",".join(protos)]
        if transports and len(transports) < len(TRANSPORTS):
            argv += ["--transport", ",".join(transports)]
        if securities and len(securities) < len(SECURITIES):
            argv += ["--security", ",".join(securities)]
        if extras and len(extras) < len(EXTRAS):
            argv += ["--extra", ",".join(extras)]
        chosen = C.select(protos or None, transports or None, securities or None, None, extras or None)
        print(f"\n{len(chosen)} cases match")
        if not chosen:
            raise SystemExit("nothing matches")
    elif how == "pick":
        picked = choose_many("Cases", [(c.id, c.id) for c in C.MATRIX], default_all=False)
        if not picked:
            raise SystemExit("no case selected")
        argv += ["--case", ",".join(picked)]

    if argv[0] != "run":
        return argv

    profile = choose_one("Profile", [
        ("quick", "quick: 1 run, 5 s loads, upload/download + latency"),
        ("full", "full: warmup + 5 runs (median, spread), 10 s loads, all tests incl. UDP and 10k-connection memory"),
    ])
    argv += ["--profile", profile]
    if action in ("perf", "both"):
        default_tests = X.PROFILES[profile]["tests"]
        if not yes(f"Perf tests: {', '.join(default_tests)} — keep?"):
            tests = choose_many("Perf tests", [(t, t) for t in X.PERF_TESTS])
            argv += ["--tests", ",".join(tests)]
    if action in ("compat", "both"):
        presets = choose_many("Netem presets for compatibility",
                              [(n, f"{n:11} {s or 'unshaped'}") for n, s in S.NETEM.items()], default_all=False,
                              hint="empty = clean only")
        argv += ["--netem", ",".join(presets or ["clean"])]
    if yes("Change advanced settings (runs, seconds, streams, CPUs, ours ref/binary)?", False):
        for flag, prompt in (("--runs", "runs"), ("--seconds", "seconds per load"),
                             ("--clients", "parallel streams"), ("--proxy-cpus", "gateway CPUs"),
                             ("--server-cpus", "server CPUs"), ("--ours-ref", "ours git ref (default master)"),
                             ("--ours", "ours binary path (instead of building)")):
            value = ask(f"  {prompt} (empty = default)")
            if value:
                argv += [flag, value]
    if not yes("Start?"):
        return None
    return argv

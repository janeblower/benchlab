"""Cold idle RSS, startup and SIGHUP reload with a verified held SOCKS flow.

No traffic/builds should run concurrently. Timings include process launch/log
observation (2 ms polling), not just the rounded timings printed by the proxy.
Reload adds/removes an unused direct outbound; this is not a loaded graph benchmark.
"""

import argparse
import hashlib
import json
import os
from pathlib import Path
import signal
import socket
import struct
import subprocess
import sys
import time

import math

from native_config import write


def percentiles(values):
    ordered = sorted(values)
    return {f"p{p}": ordered[math.ceil(len(ordered) * p / 100) - 1] for p in (50, 95, 99)}


def configs(listen, unused):
    """A SOCKS inbound and a direct outbound, optionally with a second, unused one."""
    names = ["out"] + (["unused"] if unused else [])
    sing_box = {"log": {"level": "info", "timestamp": False},
                "inbounds": [{"type": "socks", "tag": "in", "listen": "127.0.0.1", "listen_port": listen}],
                "outbounds": [{"type": "direct", "tag": name} for name in names]}
    native = {"log": {"level": "info", "timestamp": False},
              "inbounds": {"in": {"socks": {"listen": f"127.0.0.1:{listen}"}}},
              "outbounds": {name: {"direct": None} for name in names},
              "route": {"final": {"outbound": "out"}}}
    return sing_box, native


def port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def exact(sock, count):
    result = bytearray()
    while len(result) < count:
        data = sock.recv(count - len(result))
        if not data:
            raise EOFError("incomplete SOCKS/echo reply")
        result.extend(data)
    return bytes(result)


def connect(proxy, target):
    sock = socket.create_connection(("127.0.0.1", proxy), timeout=10)
    try:
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        sock.sendall(b"\x05\x01\x00")
        if exact(sock, 2) != b"\x05\x00":
            raise ValueError("SOCKS authentication failed")
        sock.sendall(b"\x05\x01\x00\x01\x7f\x00\x00\x01" + struct.pack(">H", target))
        header = exact(sock, 4)
        if header[:3] != b"\x05\x00\x00":
            raise ValueError(f"SOCKS connect failed: {header.hex()}")
        size = {1: 4, 4: 16}.get(header[3])
        if size is None:
            size = exact(sock, 1)[0]
        exact(sock, size + 2)
        exchange(sock)
        return sock
    except BaseException:
        sock.close()
        raise


def exchange(sock):
    token = b"ours-lifecycle-confirmation"
    sock.sendall(token)
    if exact(sock, len(token)) != token:
        raise ValueError("held flow changed across reload")


def stop(proc):
    if proc.poll() is None:
        proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()


def observe(proc, path, marker, offset=0):
    deadline = time.monotonic() + 15
    while True:
        data = path.read_text()
        if marker in data[offset:]:
            return len(data)
        if proc.poll() is not None or time.monotonic() >= deadline:
            raise RuntimeError(f"no {marker!r}; exit={proc.poll()}; see {path}")
        time.sleep(.002)


def rss(pid):
    row = next(line for line in Path(f"/proc/{pid}/status").read_text().splitlines() if line.startswith("VmRSS:"))
    return int(row.split()[1])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--cpus", default="0-3")
    parser.add_argument("--runs", type=int, default=5)
    parser.add_argument("--reloads", type=int, default=5)
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=False)
    target = port()
    target_log = (args.out / "target.log").open("w")
    endpoint = subprocess.Popen([sys.executable, "-I", str(Path(os.environ.get("OURS_REPO") or Path(__file__).resolve().parents[2] / "ours") / "tests/e2e/bin/hold.py"),
                                 "serve", "127.0.0.1", str(target)], stdout=target_log, stderr=subprocess.STDOUT)
    rows = []
    try:
        deadline = time.monotonic() + 10
        while True:
            try:
                with socket.create_connection(("127.0.0.1", target), timeout=.1):
                    break
            except OSError:
                if endpoint.poll() is not None or time.monotonic() >= deadline:
                    raise RuntimeError("echo endpoint did not start")
                time.sleep(.01)
        for run in range(args.runs):
            listen = port()
            source = args.out / str(run)
            path = write(args.binary, source, *configs(listen, False))
            log_path = args.out / f"{run}.log"
            with log_path.open("w") as log:
                start = time.monotonic_ns()
                proc = subprocess.Popen(["taskset", "-c", args.cpus, args.binary, "run", "-c", str(path)],
                                        stdout=log, stderr=subprocess.STDOUT)
                held = None
                try:
                    offset = observe(proc, log_path, "started (")
                    startup = (time.monotonic_ns() - start) / 1e6
                    time.sleep(.2)
                    idle = rss(proc.pid)
                    for name in ("status", "smaps_rollup", "smaps"):
                        (args.out / f"{run}.{name}").write_text(Path(f"/proc/{proc.pid}/{name}").read_text())
                    rollup = Path(f"/proc/{proc.pid}/smaps_rollup").read_text()
                    exact_rss = int(next(line for line in rollup.splitlines() if line.startswith("Rss:")).split()[1])
                    held = connect(listen, target)
                    reloads = []
                    for index in range(args.reloads):
                        # Unused, so the reload changes a component and nothing else.
                        write(args.binary, source, *configs(listen, index % 2 == 0))
                        start = time.monotonic_ns()
                        proc.send_signal(signal.SIGHUP)
                        offset = observe(proc, log_path, "reloaded (", offset)
                        reloads.append((time.monotonic_ns() - start) / 1e6)
                        exchange(held)
                        with connect(listen, target):
                            pass
                    rows.append({"run": run, "startup_ms": startup, "idle_rss_kib": exact_rss, "vmrss_kib": idle,
                                 "reload_ms": reloads, "held_flow_verified": True})
                    (args.out / "samples.json").write_text(json.dumps(rows, indent=2) + "\n")
                finally:
                    if held:
                        held.close()
                    stop(proc)
        result = {"binary": args.binary, "sha256": hashlib.sha256(Path(args.binary).read_bytes()).hexdigest(),
                  "cpus": args.cpus, "rows": rows, "startup_ms": percentiles([r["startup_ms"] for r in rows]),
                  "reload_ms": percentiles([v for r in rows for v in r["reload_ms"]]),
                  "idle_rss_kib": [r["idle_rss_kib"] for r in rows]}
        (args.out / "summary.json").write_text(json.dumps(result, indent=2) + "\n")
        print(json.dumps({k: v for k, v in result.items() if k != "rows"}))
    finally:
        stop(endpoint)
        target_log.close()


if __name__ == "__main__":
    main()

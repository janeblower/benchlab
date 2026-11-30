"""Events of a run: a JSON object per line in results/<run>/events.jsonl.

`bench ui` tails the file of the active run and `--events` copies it to stdout. Every event has
`t` (unix time) and `ev`: start, log, progress, cell (a core's session of a case begins), load
(an iperf3 test begins), iv (an iperf3 interval), snap (a test's CPU, RSS and shards), result
(a session's numbers or error), profile and end.
"""

import json
import os
import pathlib
import signal
import time


class Events:
    def __init__(self):
        self.files = []
        self.echo = None
        self.flags = set()

    def open(self, path):
        self.close()
        self.files = [open(path, "a", buffering=1)] + ([self.echo] if self.echo else [])

    def close(self):
        if self.files:
            self.files[0].close()
        self.files = []

    def __call__(self, ev, **data):
        if not self.files:
            return
        line = json.dumps({"t": round(time.time(), 3), "ev": ev, **data}, default=str) + "\n"
        for f in self.files:
            try:
                f.write(line)
                f.flush()
            except (OSError, ValueError):
                pass

    def listen(self):
        """The UI's buttons: SIGUSR1 skips the session being measured, SIGUSR2 profiles the
        next test."""
        signal.signal(signal.SIGUSR1, lambda *_: self.flags.add("skip"))
        signal.signal(signal.SIGUSR2, lambda *_: self.flags.add("profile"))

    def take(self, flag):
        found = flag in self.flags
        self.flags.discard(flag)
        return found


EV = Events()


def interval(data):
    """An iperf3 interval as an `iv` event: end second, Gbit/s, whether --omit drops it."""
    s = data.get("sum") or {}
    return {"s": round(s.get("end", 0), 2), "gbps": round(s.get("bits_per_second", 0) / 1e9, 3),
            "omitted": bool(s.get("omitted"))}


def iperf_stream(lines, on_interval=None):
    """The document `iperf3 -J` prints, put together from the lines of `--json-stream`."""
    res, text = {"intervals": []}, []
    for line in lines:
        try:
            obj = json.loads(line)
        except ValueError:
            text.append(line.strip())
            continue
        kind, data = obj.get("event"), obj.get("data")
        if kind == "interval":
            res["intervals"].append(data)
            if on_interval:
                on_interval(data)
        elif kind in ("start", "end"):
            res[kind] = data
        elif kind == "error":
            res["error"] = data
    if "end" not in res and "error" not in res:
        res["error"] = " ".join(t for t in text if t)[-300:] or "no result"
    return res


def read(path, offset=0):
    """Complete lines from `offset` on, and the offset after them."""
    try:
        with open(path, "rb") as f:
            f.seek(offset)
            data = f.read()
    except OSError:
        return [], offset
    end = data.rfind(b"\n") + 1
    return data[:end].splitlines(), offset + end


def alive(pid):
    try:
        return b"bench" in pathlib.Path(f"/proc/{int(pid)}/cmdline").read_bytes()
    except (OSError, ValueError, TypeError):
        return False


def state(path):
    """The start event of a run, with whether it still runs (its process lives, no end yet)."""
    path = pathlib.Path(path)
    try:
        with open(path, "rb") as f:
            start = json.loads(f.readline())
            f.seek(max(0, path.stat().st_size - 4096))
            last = f.read().splitlines()[-1]
    except (OSError, ValueError, IndexError):
        return None
    ended = b'"ev": "end"' in last
    return {**start, "run": path.parent.name, "live": not ended and alive(start.get("pid"))}


def active(results):
    """The newest run of `results` that still runs, or None."""
    paths = sorted(pathlib.Path(results).glob("*/events.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)
    for path in paths[:5]:
        st = state(path)
        if st and st["live"]:
            return st
    return None


def control(results, action):
    """Stop, skip or profile the active run; returns what was signalled or an error."""
    st = active(results)
    if not st:
        return {"error": "no active run"}
    if action != "stop" and action not in st.get("control", []):
        return {"error": f"this run does not take {action}"}
    sig = {"stop": signal.SIGTERM, "skip": signal.SIGUSR1, "profile": signal.SIGUSR2}[action]
    os.kill(st["pid"], sig)
    return {"run": st["run"], "action": action}

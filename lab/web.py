"""`bench ui`: the running run, a job queue, history and comparison of the results, the stand
profiles. Standard library only; the page is lab/web.html, the data the JSON below /api/.

Jobs are the argv of `bench bench|compat|run`, one file each in state/queue/, run one at a time
by a thread of this server as children that outlive it; a job waits while anything holds the
stand lock, a run started from the command line included.
"""

import contextlib
import fcntl
import http.server
import io
import json
import os
import pathlib
import re
import secrets
import shlex
import signal
import subprocess
import sys
import threading
import time
import urllib.parse

from . import cases as C
from . import cores as K
from . import events as E
from . import remote as RM
from . import report as R
from . import runner as X
from . import stand as S
from . import stands as ST

RESULTS = K.ROOT / "results"
QUEUE = S.STATE / "queue"
PAGE = pathlib.Path(__file__).with_name("web.html")
PREFS = S.STATE / "ui.json"
BENCH = K.ROOT / "bench"
REF = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_./@^~-]*")


def bad(message):
    raise ValueError(message)


def ints(values, low, high, what):
    try:
        out = [int(v) for v in values]
    except (TypeError, ValueError):
        bad(f"{what}: whole numbers")
    if any(not low <= v <= high for v in out):
        bad(f"{what}: {low}-{high}")
    return out


def argv_of(form):
    """The argv of a job from the New job form, from known cores, cases, tests and flags only."""
    kind = form.get("kind", "bench")
    if kind not in ("bench", "compat"):
        bad("kind: bench or compat")
    argv = [kind]
    stand = form.get("stand") or "local"
    remote = stand != "local"
    if remote:
        if stand not in ST.names():
            bad(f"no stand {stand}")
        if kind == "compat":
            bad("compatibility runs on the local stand only")
        argv += ["--config", stand]
    build = (form.get("build") or "").strip()
    if build:
        if "/" in build:
            if not pathlib.Path(build).expanduser().is_file():
                bad(f"no binary {build}")
            argv += ["--ours", build]
        elif REF.fullmatch(build):
            argv += ["--ours-ref", build]
        else:
            bad(f"bad git ref {build!r}")
    cores = form.get("cores") or []
    if not cores or any(c not in K.CORES for c in cores):
        bad("cores: pick from the list")
    argv += ["--cores", ",".join(cores)]
    cases = [c.strip() for c in form.get("cases") or [] if c.strip()]
    if any(c.startswith("-") or not C.select(patterns=[c]) for c in cases):
        bad("cases: every id or glob must match a case")
    if cases:
        argv += ["--case", ",".join(cases)]
    tests = form.get("tests") or []
    if tests and kind == "bench":
        known = RM.TESTS if remote else X.PERF_TESTS
        if any(t not in known for t in tests):
            bad(f"tests: {', '.join(known)}")
        argv += ["--tests", ",".join(tests)]
    if remote and form.get("budgets"):
        for b in form["budgets"]:
            try:
                RM.parse_budget(b)
            except SystemExit as error:
                bad(str(error))
        argv += ["--budgets", ",".join(form["budgets"])]
    if remote and form.get("streams"):
        argv += ["--streams", ",".join(map(str, ints(form["streams"], 1, 128, "streams")))]
    for key, flag, high in (("runs", "--runs", 100), ("seconds", "--seconds", 600)):
        if form.get(key) not in (None, ""):
            argv += [flag, str(ints([form[key]], 1, high, key)[0])]
    if kind == "compat" and form.get("netem"):
        if any(n not in S.NETEM for n in form["netem"]):
            bad(f"netem: {', '.join(S.NETEM)}")
        argv += ["--netem", ",".join(form["netem"])]
    if form.get("offline", True):
        argv.append("--offline")
    return argv


def check_argv(argv):
    """A job's argv must parse as bench, compat or run; the queue adds --out itself."""
    from . import cli
    if not argv or argv[0] not in ("bench", "compat", "run") or not all(isinstance(a, str) for a in argv):
        bad("a job is `bench`, `compat` or `run` with its flags")
    if any(a in ("--out", "--json", "--events") or a.startswith("--out=") for a in argv):
        bad("the queue sets --out itself")
    err = io.StringIO()
    try:
        with contextlib.redirect_stderr(err):
            cli.build_parser().parse_args(argv)
    except SystemExit:
        bad(err.getvalue().strip().splitlines()[-1] if err.getvalue().strip() else "bad arguments")
    return argv


def again(run):
    """The argv of a recorded run, for Run again."""
    res = json.loads((RESULTS / run / "result.json").read_text())
    argv = shlex.split(res["settings"]["command"])[1:]
    out = []
    skip = False
    for a in argv:
        if skip:
            skip = False
        elif a == "--out":
            skip = True
        elif not a.startswith("--out=") and a not in ("--json", "--events"):
            out.append(a)
    return check_argv(out)


def stand_busy():
    """Whether something (a run from the CLI, the queue's own job) holds the stand lock."""
    S.STATE.mkdir(parents=True, exist_ok=True)
    with open(S.STATE / "stand.lock", "a") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(f, fcntl.LOCK_UN)
    return False


class Queue:
    def __init__(self, root=QUEUE, results=RESULTS, bench=BENCH, busy=stand_busy):
        self.root, self.results, self.bench, self.busy = pathlib.Path(root), pathlib.Path(results), bench, busy
        self.root.mkdir(parents=True, exist_ok=True)
        self.procs = {}
        self.lock = threading.Lock()

    def jobs(self):
        out = []
        for path in self.root.glob("*.json"):
            try:
                out.append(json.loads(path.read_text()))
            except (OSError, ValueError):
                continue
        return sorted(out, key=lambda j: j["order"])

    def get(self, id_):
        return next((j for j in self.jobs() if j["id"] == id_), None) or bad(f"no job {id_}")

    def save(self, job):
        path = self.root / f"{job['id']}.json"
        path.with_suffix(".tmp").write_text(json.dumps(job))
        path.with_suffix(".tmp").replace(path)

    def add(self, argv, first=False):
        with self.lock:
            jobs = self.jobs()
            orders = [j["order"] for j in jobs] or [0]
            job = {"id": time.strftime("%Y%m%d-%H%M%S-") + secrets.token_hex(2), "argv": check_argv(argv),
                   "state": "queued", "order": min(orders) - 1 if first else max(orders) + 1,
                   "created": time.time()}
            self.save(job)
            return job

    @property
    def paused(self):
        return (self.root / "paused").exists()

    def pause(self, on):
        flag = self.root / "paused"
        flag.touch() if on else flag.unlink(missing_ok=True)

    def cancel(self, id_):
        with self.lock:
            job = self.get(id_)
            if job["state"] == "queued":
                job["state"] = "cancelled"
                self.save(job)
            elif job["state"] == "running" and E.alive(job.get("pid")):
                os.kill(job["pid"], signal.SIGTERM)
            return job

    def move(self, id_, step):
        with self.lock:
            queued = [j for j in self.jobs() if j["state"] == "queued"]
            i = next((n for n, j in enumerate(queued) if j["id"] == id_), None)
            if i is None or not 0 <= i + step < len(queued):
                return
            a, b = queued[i], queued[i + step]
            a["order"], b["order"] = b["order"], a["order"]
            self.save(a)
            self.save(b)

    def tick(self):
        """One step of the worker: notes jobs that ended, starts the next one when nothing runs
        and the stand is free."""
        with self.lock:
            jobs = self.jobs()
            for job in jobs:
                if job["state"] == "running" and not self.running(job):
                    self.finish(job)
            if any(j["state"] == "running" for j in jobs) or self.paused:
                return
            job = next((j for j in jobs if j["state"] == "queued"), None)
            if not job:
                return
            if self.busy():
                if not job.get("waiting"):
                    job["waiting"] = True
                    self.save(job)
                return
            self.start(job)

    def running(self, job):
        proc = self.procs.get(job["id"])
        if proc:
            return proc.poll() is None
        return E.alive(job.get("pid"))

    def start(self, job):
        run = f"{time.strftime('%Y%m%d-%H%M%S')}-{job['argv'][0]}-{job['id'][-4:]}"
        log = open(self.root / f"{job['id']}.log", "w")
        proc = subprocess.Popen([sys.executable, str(self.bench), *job["argv"], "--out", str(self.results / run)],
                                cwd=K.ROOT, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                                start_new_session=True)
        log.close()
        self.procs[job["id"]] = proc
        job.update(state="running", waiting=False, pid=proc.pid, run=run, started=time.time())
        self.save(job)

    def finish(self, job):
        proc = self.procs.pop(job["id"], None)
        code = proc.returncode if proc else None
        if code is None:
            # Started before this server: its exit code is in the end event.
            for line in reversed(E.read(self.results / job.get("run", "") / "events.jsonl")[0]):
                event = json.loads(line)
                if event.get("ev") == "end":
                    code = event.get("exit")
                    break
        log = (self.root / f"{job['id']}.log").read_text(errors="replace") if (self.root / f"{job['id']}.log").exists() else ""
        if "holds the stand" in log[-2000:]:
            # A run from the command line took the lock between the check and the start.
            job.update(state="queued", waiting=True)
        else:
            job.update(state="done" if code == 0 else "failed", exit=code, finished=time.time())
        self.save(job)

    def log(self, id_):
        path = self.root / f"{self.get(id_)['id']}.log"
        return path.read_text(errors="replace")[-20000:] if path.exists() else ""

    def worker(self, stop):
        while not stop.wait(1):
            try:
                self.tick()
            except Exception as error:
                print(f"queue: {error}", file=sys.stderr)


CACHE = {}


def run_info(d):
    """A line of History: when, where, which ours, how it did."""
    res_path, ev_path = d / "result.json", d / "events.jsonl"
    stamp = tuple(p.stat().st_mtime if p.exists() else 0 for p in (res_path, ev_path))
    if CACHE.get(d, (None,))[0] == stamp:
        return CACHE[d][1]
    st = E.state(ev_path) if ev_path.exists() else None
    info = {"run": d.name, "live": bool(st and st["live"])}
    if res_path.exists():
        try:
            res = json.loads(res_path.read_text())
            doc, code = R.summary(res, d)
            info.update(started=res.get("started"), stand=doc["stand"], ours=doc["ours"],
                        cores=res["settings"].get("cores"), cases=len(res["settings"].get("cases") or []),
                        kind="compat" if res.get("compat") and not res.get("perf") else "bench",
                        ahead=doc["verdict"]["ahead_of"], exit=code, interrupted=doc["interrupted"],
                        command=res["settings"].get("command"))
        except (ValueError, KeyError, TypeError, AttributeError) as error:
            info["error"] = f"unreadable result: {error}"
    elif st:
        info.update(started=time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(st["t"])), stand=st.get("stand"),
                    cores=st.get("cores"), cases=len(st.get("cases") or []), kind=st.get("mode"))
    else:
        return None
    CACHE[d] = (stamp, info)
    return info


def runs():
    out = [run_info(d) for d in RESULTS.iterdir() if d.is_dir()] if RESULTS.exists() else []
    return sorted((i for i in out if i), key=lambda i: i.get("started") or "", reverse=True)


def result_of(run):
    if not REF.fullmatch(run) or "/" in run:
        bad(f"bad run {run!r}")
    try:
        return json.loads((RESULTS / run / "result.json").read_text())
    except OSError:
        bad(f"no result of {run}")


def env_changes(a, b):
    """Where the stands of two runs differ: kernel, CPU, link."""
    ea, eb = a.get("env") or {}, b.get("env") or {}
    return [f"{role} {key}: {ea[role].get(key)} -> {eb[role].get(key)}" for role in ("local", "client", "server")
            if role in ea and role in eb for key in ("kernel", "cpu", "link_mbit")
            if ea[role].get(key) != eb[role].get(key)]


def stand_name(name):
    return name if name in ST.names() else bad(f"no stand {name}")


def prefs(update=None):
    try:
        data = json.loads(PREFS.read_text())
    except (OSError, ValueError):
        data = {}
    if update is not None:
        data.update(update)
        PREFS.write_text(json.dumps(data))
    return data


def meta():
    return {"cores": list(K.CORES), "cases": [c.id for c in C.MATRIX], "tests": {"local": X.PERF_TESTS, "remote": list(RM.TESTS)},
            "netem": list(S.NETEM), "remote": {k: RM.DEFAULTS[k] for k in ("budgets", "streams", "runs", "seconds", "tests")},
            "local": {"runs": X.PROFILES["quick"]["runs"], "seconds": X.PROFILES["quick"]["seconds"],
                      "tests": X.PROFILES["quick"]["tests"]},
            "stands": ST.names(), "baseline": prefs().get("baseline")}


def token():
    path = S.STATE / "ui-token"
    if not path.exists():
        S.STATE.mkdir(parents=True, exist_ok=True)
        path.touch(mode=0o600)
        path.write_text(secrets.token_urlsafe(24))
    return path.read_text().strip()


class Handler(http.server.BaseHTTPRequestHandler):
    server_version = "benchlab"

    def log_message(self, fmt, *args):
        pass

    def send(self, body, status=200, kind="application/json", headers=()):
        data = body if isinstance(body, bytes) else (json.dumps(body) if kind == "application/json" else body).encode()
        self.send_response(status)
        self.send_header("Content-Type", kind + ("; charset=utf-8" if not kind.startswith("image") else ""))
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        for k, v in headers:
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def allowed(self, query):
        host = self.headers.get("Host", "")
        if self.command == "POST":
            origin = self.headers.get("Origin")
            if origin and urllib.parse.urlparse(origin).netloc != host:
                return False
        want = self.server.token
        if want is None:
            # Loopback only; a foreign Host header is a DNS rebinding attempt.
            return host.rsplit(":", 1)[0] in ("127.0.0.1", "localhost", "[::1]")
        cookie = next((c.split("=", 1)[1] for c in self.headers.get("Cookie", "").split("; ") if c.startswith("blab=")), "")
        return any(secrets.compare_digest(t, want) for t in (cookie, query.get("token", [""])[0]))

    def body(self):
        length = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(length) or b"{}") if length else {}

    def do_GET(self):
        self.route("GET")

    def do_POST(self):
        self.route("POST")

    def route(self, method):
        url = urllib.parse.urlparse(self.path)
        query = urllib.parse.parse_qs(url.query)
        if not self.allowed(query):
            return self.send({"error": "forbidden: open the URL with ?token= from state/ui-token"}, 403)
        parts = [urllib.parse.unquote(p) for p in url.path.strip("/").split("/") if p]
        try:
            if method == "GET" and not parts:
                headers = [("Set-Cookie", f"blab={self.server.token}; HttpOnly; SameSite=Strict; Path=/")] \
                    if self.server.token else []
                return self.send(PAGE.read_bytes(), kind="text/html", headers=headers)
            if parts[:1] != ["api"]:
                return self.send({"error": "not found"}, 404)
            if len(parts) == 3 and parts[1] == "events" and method == "GET":
                return self.events(parts[2])
            res = self.api(method, parts[1:], query)
            if isinstance(res, tuple):
                return self.send(*res)
            return self.send(res)
        except ValueError as error:
            return self.send({"error": str(error)}, 400)
        except SystemExit as error:
            return self.send({"error": str(error.code)}, 400)
        except (BrokenPipeError, ConnectionResetError):
            return None

    def api(self, method, parts, query):
        q = self.server.queue
        one = lambda key: (query.get(key) or [""])[0]
        if method == "GET":
            if parts == ["meta"]:
                return meta()
            if parts == ["live"]:
                return E.active(RESULTS) or {}
            if parts == ["runs"]:
                return runs()
            if len(parts) == 2 and parts[0] == "runs":
                res = result_of(parts[1])
                return {**R.summary(res, RESULTS / parts[1])[0], "markdown": R.perf_markdown(res) if res.get("perf") else ""}
            if len(parts) == 3 and parts[0] == "runs" and parts[2] in ("md", "csv", "json"):
                res = result_of(parts[1])
                doc = R.summary(res, RESULTS / parts[1])[0]
                text, kind = {"json": (lambda: json.dumps(doc, indent=1), "application/json"),
                              "csv": (lambda: R.csv_text(doc), "text/csv"),
                              "md": (lambda: "\n\n".join(m(res) for m, k in ((R.perf_markdown, "perf"),
                                                                           (R.compat_markdown, "compat")) if res.get(k)),
                                     "text/markdown")}[parts[2]]
                return text().encode(), 200, kind, [("Content-Disposition", f'attachment; filename="{parts[1]}.{parts[2]}"')]
            if parts == ["compare"]:
                a, b = result_of(one("a")), result_of(one("b"))
                return {"rows": R.diff(a, b), "env": env_changes(a, b), "noise": [R.NOISE_MEDIAN, R.NOISE_P90]}
            if parts == ["queue"]:
                return {"jobs": q.jobs()[-50:], "paused": q.paused, "busy": stand_busy(), "live": E.active(RESULTS)}
            if len(parts) == 3 and parts[0] == "queue" and parts[2] == "log":
                return q.log(parts[1]).encode(), 200, "text/plain"
            if parts == ["stands"]:
                return ST.names()
            if len(parts) == 2 and parts[0] == "stands":
                return ST.read(stand_name(parts[1]))[0]
        else:
            body = self.body()
            if parts == ["argv"]:
                argv = argv_of(body)
                return {"argv": argv, "command": "./bench " + " ".join(shlex.quote(a) for a in argv)}
            if parts == ["queue"]:
                argv = again(body["again"]) if body.get("again") else argv_of(body)
                return q.add(argv, first=bool(body.get("next")))
            if parts == ["queue", "pause"]:
                q.pause(bool(body.get("on")))
                return {"paused": q.paused}
            if len(parts) == 3 and parts[0] == "queue" and parts[2] in ("cancel", "up", "down"):
                if parts[2] == "cancel":
                    return q.cancel(parts[1])
                q.move(parts[1], -1 if parts[2] == "up" else 1)
                return {"ok": True}
            if len(parts) == 2 and parts[0] == "control":
                res = E.control(RESULTS, parts[1]) if parts[1] in ("stop", "skip", "profile") else bad("no such action")
                return bad(res["error"]) if "error" in res else res
            if parts == ["pin"]:
                return prefs({"baseline": body.get("run")})
            if len(parts) == 2 and parts[0] == "stands":
                return {"path": str(ST.save(parts[1], body))}
            if len(parts) == 3 and parts[0] == "stands" and parts[2] in ("check", "prepare"):
                cfg = ST.load(stand_name(parts[1]))
                return ST.check(cfg) if parts[2] == "check" else ST.prepare(cfg)
        return {"error": "not found"}, 404

    def events(self, run):
        """Server-sent events: the run's events.jsonl from the start, then as it grows."""
        if not REF.fullmatch(run) or "/" in run:
            return self.send({"error": "bad run"}, 400)
        path = RESULTS / run / "events.jsonl"
        if not path.exists():
            return self.send({"error": "no events"}, 404)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        offset, quiet = 0, 0.0
        try:
            while not self.server.stopping.is_set():
                lines, offset = E.read(path, offset)
                for line in lines:
                    self.wfile.write(b"data: " + line + b"\n\n")
                if lines:
                    self.wfile.flush()
                    quiet = 0.0
                    if b'"ev": "end"' in lines[-1]:
                        return
                else:
                    quiet += 0.3
                    if quiet >= 15:
                        self.wfile.write(b": ping\n\n")
                        self.wfile.flush()
                        quiet = 0.0
                    st = E.state(path)
                    if st is not None and not st["live"]:
                        return
                time.sleep(0.3)
        except (BrokenPipeError, ConnectionResetError):
            return


def make_server(host, port, queue=None):
    server = http.server.ThreadingHTTPServer((host, port), Handler)
    server.daemon_threads = True
    server.token = None if host in ("127.0.0.1", "localhost", "::1") else token()
    server.queue = queue or Queue()
    server.stopping = threading.Event()
    return server


def serve(host, port):
    server = make_server(host, port)
    worker = threading.Thread(target=server.queue.worker, args=(server.stopping,), daemon=True)
    worker.start()
    url = f"http://{host if ':' not in host else f'[{host}]'}:{port}/"
    print(f"benchlab UI on {url}" + (f"?token={server.token}" if server.token else ""), file=sys.stderr)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.stopping.set()
        server.server_close()

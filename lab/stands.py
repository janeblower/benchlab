"""Profiles of the remote stand: stands/<name>.toml (see stands/example.toml), or the older flat
remote.local.toml. load() returns the dict the rest of the lab takes; check() and prepare()
are `bench check` and `bench prepare`.
"""

import json
import os
import pathlib
import platform
import re
import shlex
import subprocess
import tomllib

from .cores import ROOT

DIR = ROOT / "stands"
LEGACY = ROOT / "remote.local.toml"
LEGACY_NAME = "remote.local"
ROLES = ("client", "server")
TOP_KEYS = ("dir", "port", "irq", "known_hosts", "topology")
TOPOLOGIES = ("nic", "veth")
HOST_KEYS = ("ssh", "ssh_port", "user", "auth", "key", "jump", "addr", "proxy_cpus", "load_cpus", "irq_cpus")
AUTHS = ("key", "agent", "alias")
NAME = re.compile(r"[A-Za-z0-9_.-]+")


def names():
    out = sorted(p.stem for p in DIR.glob("*.toml") if p.stem != "example")
    return out + ([LEGACY_NAME] if LEGACY.exists() else [])


def path_of(name=None):
    if not name:
        return pathlib.Path(os.environ.get("BENCHLAB_REMOTE") or LEGACY).expanduser()
    if name == LEGACY_NAME:
        return LEGACY
    if name.endswith(".toml") or "/" in name:
        return pathlib.Path(name).expanduser()
    return DIR / f"{name}.toml"


def read(name=None):
    """The profile as written, in the stands/ layout even when it is a remote.local.toml."""
    path = path_of(name)
    try:
        raw = tomllib.loads(path.read_text())
    except FileNotFoundError:
        raise SystemExit(f"no stand profile {path} (copy stands/example.toml)")
    except tomllib.TOMLDecodeError as error:
        raise SystemExit(f"{path}: {error}")
    return (from_legacy(raw) if isinstance(raw.get("client"), str) else raw), path


def load(name=None):
    raw, path = read(name)
    cfg = normalize(raw, LEGACY_NAME if path == LEGACY else path.stem)
    cfg["path"] = str(path)
    return cfg


def from_legacy(raw):
    """remote.local.toml: client, server, user and key at the top level."""
    out = {k: raw[k] for k in TOP_KEYS if k in raw}
    for role in ROLES:
        host = {"ssh": raw.get(role), "user": raw.get("user"), "key": raw.get("key")}
        for key in ("proxy_cpus", "load_cpus", "irq_cpus"):
            if raw.get(key):
                host[key] = raw[key]
        if raw.get(f"{role}_addr"):
            host["addr"] = raw[f"{role}_addr"]
        out[role] = {k: v for k, v in host.items() if v is not None}
    return out


def expand(path):
    return str(pathlib.Path(path).expanduser())


def alias_address(alias):
    """What ~/.ssh/config resolves an alias to; ssh -G reads the configuration only."""
    try:
        out = subprocess.run(["ssh", "-G", alias], capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.TimeoutExpired):
        return None
    return next((l.split()[1] for l in out.splitlines() if l.startswith("hostname ")), None)


def normalize(raw, name):
    problems = [f"unknown key {k}" for k in raw if k not in TOP_KEYS + ROLES]
    try:
        port = int(raw.get("port", 443))
    except (TypeError, ValueError):
        port = 0
    if not 0 < port < 65536:
        problems.append("port must be 1-65535")
    cfg = {"name": name, "dir": raw.get("dir") or "/opt/benchlab", "port": port, "irq": raw.get("irq") or "",
           "topology": raw.get("topology") or "nic", "hosts": {}}
    if cfg["topology"] not in TOPOLOGIES:
        problems.append(f"topology must be one of {', '.join(TOPOLOGIES)}")
    if raw.get("known_hosts"):
        cfg["known_hosts"] = expand(raw["known_hosts"])
    for role in ROLES:
        host = {k: v for k, v in dict(raw.get(role) or {}).items() if v not in (None, "")}
        problems += [f"[{role}] unknown key {k}" for k in host if k not in HOST_KEYS]
        host.setdefault("auth", "key" if host.get("key") else "agent")
        if not host.get("ssh"):
            problems.append(f"[{role}] ssh is missing")
        if host["auth"] not in AUTHS:
            problems.append(f"[{role}] auth must be one of {', '.join(AUTHS)}")
        if host["auth"] == "key":
            if host.get("key"):
                host["key"] = expand(host["key"])
            else:
                problems.append(f"[{role}] auth = \"key\" needs key")
        if host["auth"] != "alias" and not host.get("user"):
            problems.append(f"[{role}] user is missing")
        if not host.get("addr"):
            host["addr"] = host.get("ssh") if host["auth"] != "alias" else alias_address(host.get("ssh", ""))
            if not host["addr"]:
                problems.append(f"[{role}] addr is missing (the alias resolves to no hostname)")
        cfg["hosts"][role] = host
        # The names lab/remote.py has always read.
        cfg[role], cfg[f"{role}_addr"] = host.get("ssh"), host.get("addr")
    if problems:
        raise SystemExit(f"stand {name}: " + "; ".join(problems))
    return cfg


def dump(raw):
    """TOML of a profile in the stands/ layout (scalars at the top, a table per host)."""
    def value(v):
        return str(v).lower() if isinstance(v, bool) else str(v) if isinstance(v, int) else json.dumps(str(v))
    lines = [f"{k} = {value(raw[k])}" for k in TOP_KEYS if raw.get(k) not in (None, "")]
    for role in ROLES:
        host = raw.get(role) or {}
        lines += ["", f"[{role}]"] + [f"{k} = {value(host[k])}" for k in HOST_KEYS if host.get(k) not in (None, "")]
    return "\n".join(lines).lstrip() + "\n"


def save(name, raw):
    """Writes stands/<name>.toml after checking it loads; returns its path."""
    if not NAME.fullmatch(name or "") or name in ("example", LEGACY_NAME):
        raise SystemExit(f"bad stand name {name!r}: letters, digits, '.', '_', '-'; not example or {LEGACY_NAME}")
    for role in ROLES:
        host = raw.get(role) or {}
        if host.get("ssh_port") not in (None, ""):
            host["ssh_port"] = int(host["ssh_port"])
    if raw.get("port") not in (None, ""):
        raw["port"] = int(raw["port"])
    normalize(json.loads(json.dumps(raw)), name)
    DIR.mkdir(exist_ok=True)
    path = DIR / f"{name}.toml"
    path.write_text(dump(raw))
    return path


def ssh_argv(cfg, role, control):
    host = cfg["hosts"][role]
    opts = ["-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "-o", "ControlMaster=auto",
            "-o", f"ControlPath={control}", "-o", "ControlPersist=600", "-o", "ServerAliveInterval=15"]
    if cfg.get("known_hosts"):
        opts += ["-o", f"UserKnownHostsFile={cfg['known_hosts']}", "-o", "StrictHostKeyChecking=accept-new"]
    if host["auth"] == "key":
        opts += ["-i", host["key"], "-o", "IdentitiesOnly=yes"]
    if host.get("ssh_port"):
        opts += ["-p", str(host["ssh_port"])]
    if host.get("jump"):
        opts += ["-J", host["jump"]]
    dest = f"{host['user']}@{host['ssh']}" if host.get("user") else host["ssh"]
    return ["ssh", "-q", *opts, dest]


PROBE = r"""PATH=$PATH:/usr/sbin:/sbin
echo kernel=$(uname -r)
echo cpu=$(grep -m1 'model name' /proc/cpuinfo | cut -d: -f2 | sed 's/^ *//')
echo cpus=$(nproc)
echo cgroup=$(stat -fc %T /sys/fs/cgroup)
sudo -n true 2>/dev/null && echo sudo=ok || echo sudo=no
echo iperf3=$(iperf3 --version 2>/dev/null | head -1 | cut -d' ' -f2)
echo python3=$(python3 -c 'import sys; print("%d.%d" % sys.version_info[:2])' 2>/dev/null)
for m in nft_tproxy tls wireguard; do
	if [ -d /sys/module/$m ] || modinfo $m >/dev/null 2>&1; then echo mod_$m=ok; else echo mod_$m=no; fi
done
for t in nft ss taskset setpriv perf; do command -v $t >/dev/null 2>&1 && echo tool_$t=ok || echo tool_$t=no; done
route=$(ip -o route get "$PEER" 2>/dev/null)
dev=$(echo "$route" | sed -n 's/.* dev \([^ ]*\).*/\1/p')
echo dev=$dev
echo via=$(echo "$route" | sed -n 's/.* via \([^ ]*\).*/\1/p')
echo speed=$(cat /sys/class/net/$dev/speed 2>/dev/null)
"""

LISTEN = r"""import select, socket, sys, time
port, seconds = int(sys.argv[1]), float(sys.argv[2])
t = socket.socket()
t.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
t.bind(("", port))
t.listen()
u = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
u.bind(("", port))
print("ready", flush=True)
end = time.time() + seconds
while time.time() < end:
    for s in select.select([t, u], [], [], 0.5)[0]:
        if s is t:
            c = t.accept()[0]
            c.sendall(b"blab")
            c.close()
        else:
            data, peer = u.recvfrom(64)
            u.sendto(data, peer)
"""

DIAL = r"""import socket, sys
addr, port = sys.argv[1], int(sys.argv[2])
try:
    c = socket.create_connection((addr, port), 3)
    print("tcp", "open" if c.recv(4) == b"blab" else "other")
except OSError as e:
    print("tcp", "refused" if isinstance(e, ConnectionRefusedError) else "timeout")
u = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
u.settimeout(1)
answer = "no-reply"
for _ in range(3):
    u.sendto(b"blab", (addr, port))
    try:
        if u.recvfrom(64)[0] == b"blab":
            answer = "open"
            break
    except OSError:
        pass
print("udp", answer)
"""


def facts_of(text):
    return dict(l.split("=", 1) for l in text.splitlines() if "=" in l)


def probe(host, peer):
    """Facts of one host: kernel, CPU, sudo, tools, modules, the route and link to `peer`."""
    return facts_of(host.run(f"PEER={shlex.quote(peer)} sh -s", data=PROBE.encode(), timeout=30))


def version(text):
    return tuple(int(x) for x in re.findall(r"\d+", text or "")[:2]) or (0,)


def other(role):
    return "server" if role == "client" else "client"


def local_cpu():
    try:
        return next(l.split(":", 1)[1].strip() for l in open("/proc/cpuinfo") if l.startswith("model name"))
    except (OSError, StopIteration):
        return platform.processor()


def fingerprint(cores, stand=None):
    """What a run's numbers depend on besides the code: kernels, CPUs, the link, the binaries."""
    env = {"local": {"kernel": platform.release(), "cpu": local_cpu(), "cpus": os.cpu_count()},
           "binaries": {n: (c.get("sha256") or "")[:16] for n, c in cores.items()}}
    if stand:
        def one(host):
            try:
                f = probe(host, stand.cfg[f"{other(host.role)}_addr"])
            except RuntimeError as error:
                return {"error": str(error)}
            return {"kernel": f.get("kernel"), "cpu": f.get("cpu"), "cpus": f.get("cpus"), "iperf3": f.get("iperf3"),
                    "link": f.get("dev"), "link_mbit": f.get("speed") or None, "via": f.get("via") or None}
        env.update(zip(ROLES, stand.each(one)))
    return env


def ports(stand, port):
    """Whether the client reaches `port` of the server's proxy address over TCP and over UDP:
    a throwaway listener on the server, a dial from the client."""
    server = subprocess.Popen(stand.server.ssh + [f"sudo timeout 15 python3 -c {shlex.quote(LISTEN)} {port} 10"],
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
        first = server.stdout.readline().strip()
        if first != "ready":
            rest = first + " " + server.communicate(timeout=30)[0]
            busy = "in use" in rest
            return {"tcp": "busy" if busy else "error", "udp": "busy" if busy else "error", "error": rest[-200:]}
        out = stand.client.run(f"python3 -c {shlex.quote(DIAL)} {shlex.quote(stand.cfg['server_addr'])} {port}",
                               check=False, timeout=30)
        return dict(l.split(None, 1) for l in out.splitlines() if " " in l)
    finally:
        server.kill()
        server.wait()


def path(stand):
    """Ping from the client to the server's proxy address: hops (from the reply TTL) and RTT."""
    out = stand.client.run(f"ping -c 3 -i 0.2 -n -W 1 {shlex.quote(stand.cfg['server_addr'])}", check=False,
                           timeout=20)
    ttl = re.search(r"ttl=(\d+)", out)
    rtt = re.search(r"= [\d.]+/([\d.]+)/", out)
    return {"hops": 65 - int(ttl[1]) if ttl and int(ttl[1]) <= 64 else None, "rtt_ms": float(rtt[1]) if rtt else None}


def check(cfg):
    from . import remote as RM
    from . import stand as S
    stand = RM.Stand(cfg)
    facts, route, reach = {}, None, None
    try:
        def one(host):
            try:
                return {"ssh": "ok", **probe(host, cfg[f"{other(host.role)}_addr"])}
            except RuntimeError as error:
                # ssh -q leaves only its exit code: 255 is ssh's own failure, not the command's.
                text = "cannot connect or log in (ssh exit 255)" if "exit 255" in str(error) else str(error)
                return {"ssh": "no", "error": S.clean_error(text)}
        facts = dict(zip(ROLES, stand.each(one)))
        if all(f["ssh"] == "ok" for f in facts.values()):
            route = path(stand)
            if all(f.get("sudo") == "ok" and f.get("python3") for f in facts.values()):
                reach = ports(stand, cfg["port"])
    finally:
        stand.close()
    return evaluate(cfg, facts, route, reach)


EVERYTHING = "every case"
# id, title, fact (or a function of the facts), roles, problem, fix, skipped
HOST_RULES = [
    ("ssh", "SSH", "ssh", ROLES, "ssh to the {role} host fails: {error}",
     "check ssh, user and key (or the agent, the alias) of the profile; try the same ssh by hand", EVERYTHING),
    ("sudo", "sudo", "sudo", ROLES, "sudo on the {role} host asks for a password",
     "allow passwordless sudo, e.g. `USER ALL=(ALL) NOPASSWD:ALL` in /etc/sudoers.d/benchlab", EVERYTHING),
    ("python3", "python3", "python3", ROLES, "python3 is missing on the {role} host", "./bench prepare", EVERYTHING),
    ("iperf3", "iperf3", "iperf3", ROLES, "iperf3 is missing on the {role} host", "./bench prepare", EVERYTHING),
    ("tools", "nft, ss, taskset, setpriv", lambda f: all(f.get(f"tool_{t}") == "ok" for t in ("nft", "ss", "taskset", "setpriv")),
     ROLES, "nft, ss, taskset or setpriv is missing on the {role} host", "./bench prepare (nftables, iproute2, util-linux)",
     EVERYTHING),
    ("tproxy", "module nft_tproxy", "mod_nft_tproxy", ("client",), "the client host has no nft_tproxy module",
     "install the kernel's extra modules (linux-modules-extra on Ubuntu)", EVERYTHING),
    ("cgroup", "cgroup v2", lambda f: f.get("cgroup") == "cgroup2fs", ROLES, "the {role} host does not run cgroup v2",
     "boot with systemd.unified_cgroup_hierarchy=1", "quota budgets (NxF, e.g. 2x0.5)"),
    ("tls", "module tls", "mod_tls", ROLES, "the {role} host has no kernel TLS module",
     "install the kernel's extra modules", "kTLS cases (*.ktls)"),
    ("wireguard", "module wireguard", "mod_wireguard", ROLES, "the {role} host has no wireguard module",
     "install the kernel's extra modules", "kernel WireGuard cores (wg, awg kernel)"),
    ("perf", "perf", "tool_perf", ROLES, "perf is missing on the {role} host",
     "install linux-perf (Debian) or linux-tools (Ubuntu)", "the Profile 5 s button"),
]


def evaluate(cfg, facts, route, reach):
    """Rows of the check table and the problems, each with a fix and what it costs."""
    rows, problems = [], []

    def problem(id_, text, fix, skips):
        problems.append({"id": id_, "level": "error" if skips == EVERYTHING else "warn", "text": text,
                         "fix": fix, "skips": skips})

    for id_, title, fact, roles, text, fix, skips in HOST_RULES:
        row = {"id": id_, "what": title}
        for role in ROLES:
            f = facts.get(role) or {}
            if f.get("ssh") != "ok" and id_ != "ssh":
                continue
            if role not in roles:
                continue
            ok = fact(f) if callable(fact) else f.get(fact) not in (None, "", "no")
            value = f.get(fact) if isinstance(fact, str) and f.get(fact) not in ("ok", "no", None) else None
            row[role] = {"ok": bool(ok), "text": value or ("ok" if ok else "no")}
            if not ok:
                problem(id_, text.format(role=role, error=f.get("error", "")), fix, skips)
        if any(r in row for r in ROLES):
            rows.append(row)
    up = {r: f for r, f in facts.items() if f.get("ssh") == "ok"}
    if up:
        rows.append({"id": "kernel", "what": "kernel", **{r: {"ok": True, "text": f.get("kernel")} for r, f in up.items()}})
        rows.append({"id": "cpus", "what": "CPUs", **{r: {"ok": True, "text": f.get("cpus")} for r, f in up.items()}})
        stream = all(version(f.get("iperf3")) >= (3, 17) for f in up.values() if f.get("iperf3"))
        if not stream:
            problem("iperf3-old", "iperf3 is older than 3.17 (no --json-stream)", "a newer iperf3 (Debian trixie, "
                    "Ubuntu 24.10+)", "live per-0.5 s throughput: it arrives at the end of each test")
    if route:
        client = facts["client"]
        text = f"{cfg['server_addr']}, {route['hops'] or '?'} hop(s), RTT {route['rtt_ms'] or '?'} ms"
        ok = route["rtt_ms"] is not None
        rows.append({"id": "path", "what": "direct path client → server", "value": text, "ok": ok})
        if not ok:
            problem("path", f"the client gets no ping reply from {cfg['server_addr']}",
                    "check addr of the server and that ICMP is allowed", "nothing, if the port checks pass")
        elif client.get("via"):
            problem("path", f"traffic to the server is routed via {client['via']}",
                    "put the hosts in one subnet, or set the server's addr to its address there",
                    "nothing, but the router is part of every number")
    if reach:
        port = cfg["port"]
        for proto, skips in (("tcp", EVERYTHING), ("udp", "QUIC cases (hysteria, hysteria2, tuic, *.quic.*) and WireGuard")):
            state = reach.get(proto, "error")
            rows.append({"id": proto, "what": f"benchmark port {port}/{proto.upper()}", "value": state,
                         "ok": state == "open"})
            if state == "busy":
                problem(proto, f"port {port} is in use on the server host",
                        "stop what listens there (`sudo ss -lntup`) or pick another port in the profile", EVERYTHING)
            elif state != "open":
                problem(proto, f"{proto.upper()} {port} on the server is not reachable from the client ({state})",
                        f"allow {proto.upper()} {port} in the cloud firewall / security group, or set another port "
                        "that is open for both TCP and UDP", skips)
    if up:
        rows.append({"id": "link", "what": "link speed", **{r: {"ok": True, "text": f"{int(f['speed']) / 1000:g} Gbit/s"
                     if f.get("speed", "").lstrip("-").isdigit() and int(f["speed"]) > 0 else "unknown"}
                     for r, f in up.items()}})
    return {"schema": 1, "stand": cfg["name"], "ok": not any(p["level"] == "error" for p in problems),
            "rows": rows, "problems": problems}


def format_check(res):
    lines = [f"stand {res['stand']}", f"{'':34}{'client':18}server"]
    for row in res["rows"]:
        if "value" in row:
            lines.append(f"{row['what']:34}{'ok ' if row['ok'] else 'NO '}{row['value']}")
            continue
        cells = [(("ok " if row[r]["ok"] else "NO ") + str(row[r]["text"])) if r in row else "-" for r in ROLES]
        lines.append(f"{row['what']:34}{cells[0]:18}{cells[1]}")
    for p in res["problems"]:
        lines += ["", f"{'ERROR' if p['level'] == 'error' else 'warn'}: {p['text']}", f"  fix: {p['fix']}",
                  f"  skipped: {p['skips']}"]
    lines += ["", "ready" if res["ok"] else "not ready"]
    return "\n".join(lines)


PREPARE = r"""set -e
PATH=$PATH:/usr/sbin:/sbin
sudo install -d -o $(id -un) -m 755 "$BL_DIR"
need=""
command -v iperf3 >/dev/null || need="$need iperf3"
command -v python3 >/dev/null || need="$need python3"
command -v nft >/dev/null || need="$need nftables"
command -v ss >/dev/null || need="$need iproute2"
command -v setpriv >/dev/null || need="$need util-linux"
if [ -n "$need" ]; then
	echo "installing:$need"
	if command -v apt-get >/dev/null; then
		sudo apt-get update -q && sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -q $need
	elif command -v dnf >/dev/null; then
		sudo dnf install -y $need
	else
		echo "no apt-get or dnf: install$need by hand"; exit 1
	fi
fi
for m in nft_tproxy tls wireguard; do sudo modprobe $m 2>/dev/null || echo "no module $m"; done
echo prepared
"""


def prepare(cfg):
    """Installs what the stand needs on both hosts and creates the work directory."""
    from . import remote as RM
    stand = RM.Stand(cfg)

    def one(host):
        try:
            out = host.run(f"BL_DIR={shlex.quote(cfg['dir'])} sh -s", data=PREPARE.encode(), timeout=900)
            return {"ok": True, "log": out[-2000:]}
        except RuntimeError as error:
            return {"ok": False, "log": str(error)[-2000:]}
    try:
        return {"schema": 1, "stand": cfg["name"], **dict(zip(ROLES, stand.each(one)))}
    finally:
        stand.close()

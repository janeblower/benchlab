"""The test stand: four network namespaces joined by veth pairs.

  client --veth-- gw --veth(WAN)-- server --veth-- target

The client's TCP and UDP are taken by tproxy on the gateway, which runs the client side of the
case; the server runs the server side and leaves through direct to the target, where iperf3 and
the echo services listen. Netem presets shape the WAN link at both ends. CPUs are split between
the gateway, the server and the peers (client and target) so the cores never share a CPU with
the load generators.
"""

import contextlib
import fcntl
import hashlib
import json
import os
import pathlib
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time

from . import cases as C
from . import vm as V
from .cores import ROOT

STATE = ROOT / "state"
AGENT = pathlib.Path(__file__).resolve().parent / "agent.py"
TLSISH = pathlib.Path(__file__).resolve().parent / "tlsish.py"
PREFIX = "blab"
CLIENT_SOURCES = [f"10.202.1.{i}" for i in range(11, 19)]

# Netem presets for the WAN link, applied at both of its ends (so delay is one way).
NETEM = {
    "clean": None,
    "lan-1g": "delay 0.25ms rate 1000mbit limit 1000",
    "wan-100m": "delay 15ms 2ms distribution normal rate 100mbit limit 1000",
    "lossy-1pct": "delay 10ms loss 1% limit 1000",
    "mobile-4g": "delay 30ms 10ms distribution normal loss 0.5% rate 30mbit limit 500",
    "mobile-3g": "delay 75ms 25ms distribution normal loss 1.5% rate 4mbit limit 200",
    "satellite": "delay 300ms 10ms loss 0.3% rate 50mbit limit 2000",
    "hostile": "delay 40ms 20ms loss 3% duplicate 1% reorder 5% 50% corrupt 0.1% rate 50mbit limit 500",
}


def sh(*args, check=True, capture=False, **kw):
    return subprocess.run(args, check=check, text=True,
                          stdout=subprocess.PIPE if capture else None,
                          stderr=subprocess.PIPE if capture else None, **kw)


# The guests when gw and server run as virtual machines (`--vm`).
MACHINES = None


def ns_cmd(name, *args):
    if MACHINES and name in V.GUESTS:
        return V.remote(name, *args)
    return ["sudo", "ip", "netns", "exec", f"{PREFIX}-{name}", *args]


def read_text(name, path):
    """A file as seen where `name` runs, or None."""
    run = sh(*ns_cmd(name, "cat", str(path)), check=False, capture=True)
    return run.stdout if run.returncode == 0 else None


def ns(name, *args, check=True, capture=False, **kw):
    return sh(*ns_cmd(name, *args), check=check, capture=capture, **kw)


@contextlib.contextmanager
def lock():
    STATE.mkdir(parents=True, exist_ok=True)
    handle = open(STATE / "stand.lock", "w")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise SystemExit("another benchlab run holds the stand (state/stand.lock)")
    try:
        yield
    finally:
        handle.close()


def wireguard_keys():
    """A key pair for each side of the WireGuard cases, made with `wg`."""
    keys = {}
    for side in ("client", "server"):
        private = sh("wg", "genkey", capture=True).stdout.strip()
        keys[f"wg_{side}_private"] = private
        keys[f"wg_{side}_public"] = sh("wg", "pubkey", capture=True, input=private + "\n").stdout.strip()
    return keys


def materials(xray_bin=None):
    """Certificates and keys shared by every case, generated once into state/."""
    STATE.mkdir(parents=True, exist_ok=True)
    path = STATE / "materials.json"
    files = ("ca", "cert", "key")
    if path.exists():
        data = json.loads(path.read_text())
        if "wg_server_private" not in data:
            data.update(wireguard_keys())
            path.write_text(json.dumps(data, indent=2) + "\n")
        return {**data, **{name: str(STATE / data[name]) for name in files}}
    certs = STATE / "certs"
    certs.mkdir(exist_ok=True)
    run = lambda *a: sh(*a, capture=True)
    run("openssl", "ecparam", "-name", "prime256v1", "-genkey", "-noout", "-out", str(certs / "ca.key"))
    run("openssl", "req", "-x509", "-new", "-key", str(certs / "ca.key"), "-days", "3650",
        "-subj", "/CN=benchlab CA", "-out", str(certs / "ca.pem"))
    run("openssl", "ecparam", "-name", "prime256v1", "-genkey", "-noout", "-out", str(certs / "server.key"))
    run("openssl", "req", "-new", "-key", str(certs / "server.key"), "-subj", f"/CN={C.SNI}",
        "-out", str(certs / "server.csr"))
    ext = certs / "ext.cnf"
    ext.write_text(f"subjectAltName=DNS:{C.SNI}\nbasicConstraints=CA:FALSE\n"
                   "keyUsage=digitalSignature\nextendedKeyUsage=serverAuth\n")
    run("openssl", "x509", "-req", "-in", str(certs / "server.csr"), "-CA", str(certs / "ca.pem"),
        "-CAkey", str(certs / "ca.key"), "-CAcreateserial", "-days", "3650", "-extfile", str(ext),
        "-out", str(certs / "server.pem"))
    for f in certs.iterdir():
        f.chmod(0o644)
    if not xray_bin:
        raise SystemExit("key generation needs the xray binary")

    def pair():
        out = sh(xray_bin, "x25519", capture=True).stdout
        fields = dict(line.split(": ", 1) for line in out.splitlines() if ": " in line)
        return fields["PrivateKey"], fields["Password (PublicKey)"]

    reality_private, reality_public = pair()
    enc_private, enc_public = pair()
    data = {"ca": str(certs / "ca.pem"), "cert": str(certs / "server.pem"), "key": str(certs / "server.key"),
            "reality_private": reality_private, "reality_public": reality_public,
            "enc_private": enc_private, "enc_public": enc_public, **wireguard_keys()}
    stored = {**data, **{name: os.path.relpath(data[name], STATE) for name in files}}
    path.write_text(json.dumps(stored, indent=2) + "\n")
    return data


CGROUP = pathlib.Path("/sys/fs/cgroup") / f"{PREFIX}-quota"
# A short period keeps the throttling fine-grained: with the default 100 ms a capped proxy runs
# flat out for tens of milliseconds and then stalls, which TCP sees as loss.
QUOTA_PERIOD_US = 10_000


def make_cgroups(cpus):
    """A cgroup per proxy side, each capped at `cpus` CPUs."""
    controllers = pathlib.Path("/sys/fs/cgroup/cgroup.controllers").read_text().split()
    if "cpu" not in controllers:
        raise SystemExit("--cpu-quota: the cgroup v2 cpu controller is not available")
    sh("sudo", "mkdir", "-p", str(CGROUP))
    sh("sudo", "sh", "-c", f"echo +cpu > {CGROUP}/cgroup.subtree_control")
    out = {}
    for name in ("gw", "server"):
        path = CGROUP / name
        sh("sudo", "mkdir", "-p", str(path))
        sh("sudo", "sh", "-c", f"echo '{round(cpus * QUOTA_PERIOD_US)} {QUOTA_PERIOD_US}' > {path}/cpu.max")
        out[name] = path
    return out


class Stand:
    def __init__(self, workdir, proxy_cpus=None, server_cpus=None, vm=None, cpu_quota=None):
        """`vm`: (vCPUs, MiB) of each guest to run gw and server in virtual machines.
        `cpu_quota`: CPUs each proxy process may use (cgroup v2 `cpu.max`), on top of pinning."""
        global MACHINES
        self.workdir = pathlib.Path(workdir)
        self.workdir.mkdir(parents=True, exist_ok=True)
        os.chmod(self.workdir, 0o755)
        cpus = os.cpu_count()
        if vm:
            vcpus, memory = vm
            # Inside a guest the core has all of its CPUs; on the host each guest has its own.
            self.gw_cpus = self.server_cpus = list(range(vcpus))
            self.peer_cpus = list(range(2 * vcpus, cpus)) or [cpus - 1]
            MACHINES = V.Machines({"gw": list(range(vcpus)), "server": list(range(vcpus, 2 * vcpus))},
                                  vcpus, memory)
            MACHINES.start()
        else:
            gw = proxy_cpus or max(1, cpus // 5)
            srv = server_cpus or gw
            self.gw_cpus = list(range(0, gw))
            self.server_cpus = list(range(gw, gw + srv))
            self.peer_cpus = list(range(gw + srv, cpus)) or [cpus - 1]
        self.procs = []
        self.netem = None
        self.logdir = None
        self.cgroups = {}
        if cpu_quota:
            if vm:
                raise SystemExit("--cpu-quota: not with --vm")
            self.cgroups = make_cgroups(cpu_quota)
        sh("sudo", "modprobe", "-a", "nft_tproxy", "nf_tproxy_ipv4", "nft_fib_inet", "veth", "tls",
           "sch_netem", check=False, capture=True)

    @staticmethod
    def cpulist(cpus):
        return ",".join(map(str, cpus))

    @staticmethod
    def mask(cpus):
        return format(sum(1 << c for c in cpus), "x")

    def down(self):
        for p in self.procs:
            with contextlib.suppress(Exception):
                p.kill()
        self.procs = []
        for name in ("client", "gw", "server", "target"):
            if MACHINES and name in V.GUESTS:
                MACHINES.reset(name)
                continue
            pids = sh("sudo", "ip", "netns", "pids", f"{PREFIX}-{name}", check=False, capture=True).stdout.split()
            if pids:
                sh("sudo", "kill", "-9", *pids, check=False, capture=True)
            sh("sudo", "ip", "netns", "del", f"{PREFIX}-{name}", check=False, capture=True)

    def close(self):
        global MACHINES
        self.down()
        # Killed processes leave their cgroup when reaped, a moment after the kill.
        for _ in range(50 if self.cgroups else 0):
            for path in self.cgroups.values():
                sh("sudo", "rmdir", str(path), check=False, capture=True)
            if not any(path.exists() for path in self.cgroups.values()):
                sh("sudo", "rmdir", str(CGROUP), check=False, capture=True)
                break
            time.sleep(0.1)
        self.cgroups = {}
        if MACHINES:
            MACHINES.stop()
            MACHINES = None

    def busy(self, name, cpus):
        """CPU ticks spent on `cpus` (user, system, interrupts) where `name` runs."""
        text = read_text(name, "/proc/stat") if MACHINES and name in V.GUESTS else pathlib.Path("/proc/stat").read_text()
        total = 0
        for line in (text or "").splitlines():
            if line.startswith("cpu") and line[3].isdigit():
                fields = line.split()
                if int(fields[0][3:]) in cpus:
                    v = list(map(int, fields[1:]))
                    total += v[0] + v[1] + v[2] + v[5] + v[6] + v[7]
        return total

    def up(self, netem=None):
        self.down()
        for name in ("client", "gw", "server", "target"):
            if MACHINES and name in V.GUESTS:
                continue
            sh("sudo", "ip", "netns", "add", f"{PREFIX}-{name}")
            ns(name, "ip", "link", "set", "lo", "up")
        if MACHINES:
            MACHINES.attach("br-lan", f"{PREFIX}-client", f"{PREFIX}-c", f"{PREFIX}-cl")
            MACHINES.attach("br-out", f"{PREFIX}-target", f"{PREFIX}-t", f"{PREFIX}-to")
        else:
            sh("sudo", "ip", "link", "add", f"{PREFIX}-c", "netns", f"{PREFIX}-client", "type", "veth",
               "peer", "name", f"{PREFIX}-lan", "netns", f"{PREFIX}-gw")
            sh("sudo", "ip", "link", "add", f"{PREFIX}-wan", "netns", f"{PREFIX}-gw", "type", "veth",
               "peer", "name", f"{PREFIX}-in", "netns", f"{PREFIX}-server")
            sh("sudo", "ip", "link", "add", f"{PREFIX}-out", "netns", f"{PREFIX}-server", "type", "veth",
               "peer", "name", f"{PREFIX}-t", "netns", f"{PREFIX}-target")

        def link(name, dev, addr, cpus):
            ns(name, "ip", "addr", "add", addr, "dev", dev)
            ns(name, "ip", "link", "set", dev, "up")
            ns(name, "sh", "-c", f"echo {self.mask(cpus)} > /sys/class/net/{dev}/queues/rx-0/rps_cpus")

        link("client", f"{PREFIX}-c", "10.202.1.10/24", self.peer_cpus)
        for source in CLIENT_SOURCES:
            ns("client", "ip", "addr", "add", f"{source}/24", "dev", f"{PREFIX}-c")
        link("gw", f"{PREFIX}-lan", "10.202.1.254/24", self.gw_cpus)
        link("gw", f"{PREFIX}-wan", "10.202.2.254/24", self.gw_cpus)
        link("server", f"{PREFIX}-in", "10.202.2.10/24", self.server_cpus)
        link("server", f"{PREFIX}-out", "10.202.3.254/24", self.server_cpus)
        link("target", f"{PREFIX}-t", "10.202.3.10/24", self.peer_cpus)
        self.netem = NETEM.get(netem) if netem else None
        if self.netem:
            for name, dev in (("gw", f"{PREFIX}-wan"), ("server", f"{PREFIX}-in")):
                ns(name, "tc", "qdisc", "add", "dev", dev, "root", "netem", *self.netem.split())
        ns("client", "ip", "route", "add", "default", "via", "10.202.1.254")
        ns("target", "ip", "addr", "add", "203.0.113.10/32", "dev", "lo")
        ns("target", "ip", "route", "add", "default", "via", "10.202.3.254")
        for name in ("client", "gw", "server"):
            ns(name, "sysctl", "-qw", "net.ipv4.ip_local_port_range=1024 65535")
            ns(name, "sysctl", "-qw", "net.ipv4.tcp_tw_reuse=2")
        ns("target", "sysctl", "-qw", "net.core.somaxconn=65535")
        ns("target", "sysctl", "-qw", "net.ipv4.tcp_max_syn_backlog=65535")
        ns("server", "ip", "route", "add", "203.0.113.0/24", "via", "10.202.3.10")
        # A serverless case forwards through this namespace without a process.
        ns("server", "sysctl", "-qw", "net.ipv4.ip_forward=1")
        ns("gw", "ip", "route", "add", "203.0.113.0/24", "via", "10.202.2.10")
        ns("gw", "ip", "rule", "add", "fwmark", "1", "lookup", "100")
        ns("gw", "ip", "route", "add", "local", "0.0.0.0/0", "dev", "lo", "table", "100")
        rules = (f"table inet benchlab {{\n chain prerouting {{\n"
                 f"  type filter hook prerouting priority mangle + 1; policy accept;\n"
                 f"  iifname \"{PREFIX}-lan\" fib daddr type local return\n"
                 f"  iifname \"{PREFIX}-lan\" meta l4proto {{ tcp, udp }} tproxy ip to :7895 meta mark set 1 accept\n"
                 f" }}\n}}\n")
        sh(*ns_cmd("gw", "nft", "-f", "-"), input=rules)
        peers = self.cpulist(self.peer_cpus)
        for port in range(5201, 5233):
            ns("target", "taskset", "-c", peers, "iperf3", "-s", "-B", "203.0.113.10", "-p", str(port), "-D",
               capture=True)
        self.spawn("target", ["taskset", "-c", peers, "python3", "-I", str(AGENT), "serve", "203.0.113.10",
                              "7000", "9000"], self.workdir / "target-echo.log", ulimit=True)
        self.spawn("target", ["taskset", "-c", peers, "python3", "-I", str(TLSISH), "serve", "203.0.113.10",
                              "6000"], self.workdir / "target-tlsish.log", ulimit=True)

    def tls_site(self, mat):
        cpus = self.server_cpus if MACHINES else self.peer_cpus
        self.spawn("server", ["taskset", "-c", self.cpulist(cpus), "python3", "-I", str(AGENT),
                              "tls-serve", C.SERVER, "8443", mat["cert"], mat["key"]],
                   self.workdir / "tls-site.log")
        self.wait_port("server", 8443, "tcp", 10)

    def spawn(self, name, argv, log_path, ulimit=False, pidfile=None, cgroup=None):
        inner = " ".join(shlex.quote(a) for a in argv)
        prefix = "ulimit -n 1048576; " if ulimit else ""
        if pidfile:
            prefix += f"echo $$ > {shlex.quote(str(pidfile))}; "
        log = open(log_path, "ab")
        argv = ns_cmd(name, "sh", "-c", prefix + "exec " + inner)
        if cgroup:
            # Joined before entering the namespace: `ip netns exec` mounts a sysfs of its own,
            # without the cgroup tree; children stay in the cgroup.
            procs = shlex.quote(str(cgroup / "cgroup.procs"))
            argv = ["sudo", "sh", "-c", f'echo $$ > {procs} && exec "$@"', "sh", *argv]
        proc = subprocess.Popen(argv, stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)
        self.procs.append(proc)
        return proc

    def throttling(self):
        """Per side: the share of quota periods the proxy was throttled in, and the seconds."""
        out = {}
        for name, path in self.cgroups.items():
            stat = dict(line.split() for line in (path / "cpu.stat").read_text().splitlines())
            periods = int(stat.get("nr_periods", 0))
            out[name] = {"throttled_share": int(stat.get("nr_throttled", 0)) / periods if periods else 0.0,
                         "throttled_s": int(stat.get("throttled_usec", 0)) / 1e6}
        return out

    def wait_port(self, name, port, proto, timeout):
        flag = "-Hltn" if proto == "tcp" else "-Hlun"
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            out = ns(name, "ss", flag, check=False, capture=True).stdout
            if f":{port} " in out:
                return True
            time.sleep(0.02)
        return False

    def start_core(self, core, role, config_path):
        """Starts a core in the gw or server namespace; returns (pid, startup seconds)."""
        name = "gw" if role == "client" else "server"
        cpus = self.gw_cpus if role == "client" else self.server_cpus
        argv = run_argv(core, config_path)
        if core.get("env"):
            argv = ["env", *core["env"]] + argv
        if core.get("unprivileged"):
            # A closed binary runs as nobody, keeping only what tproxy and port 443 need.
            caps = "+net_admin,+net_raw,+net_bind_service"
            argv = ["setpriv", "--reuid=nobody", "--regid=nogroup", "--clear-groups",
                    f"--inh-caps={caps}", f"--ambient-caps={caps}"] + argv
        pidfile = self.workdir / f"{role}.pid"
        with contextlib.suppress(FileNotFoundError):
            os.unlink(pidfile)
        logdir = self.logdir or self.workdir
        logdir.mkdir(parents=True, exist_ok=True)
        log = logdir / f"{role}-{core['name']}.log"
        started = time.monotonic()
        proc = self.spawn(name, ["taskset", "-c", self.cpulist(cpus)] + argv, log, ulimit=True, pidfile=pidfile,
                          cgroup=self.cgroups.get(name))
        return proc, log, started, pidfile

    def pid_of(self, pidfile):
        for _ in range(100):
            with contextlib.suppress(FileNotFoundError, ValueError):
                return int(pathlib.Path(pidfile).read_text().strip())
            time.sleep(0.02)
        return None

    def tlsish(self, direction, clients, seconds):
        """Bulk data shaped as TLS 1.3 records, so Vision sees an inner TLS connection and goes
        direct; returns {"gbps", "bytes"} summed over the clients, or {"error"}."""
        cpus = self.peer_cpus
        one = "taskset -c {cpu} python3 -I " + shlex.quote(str(TLSISH)) + f" {direction} 203.0.113.10 6000 {seconds} &"
        script = " ".join(one.format(cpu=cpus[i % len(cpus)]) for i in range(clients)) + " wait"
        try:
            run = subprocess.run(ns_cmd("client", "sh", "-c", script), capture_output=True, text=True,
                                 timeout=seconds + 60)
        except subprocess.TimeoutExpired:
            return {"error": "tlsish timeout"}
        try:
            rates = [float(line.split()[0]) for line in run.stdout.splitlines() if line.strip()]
        except ValueError:
            rates = []
        if len(rates) != clients:
            return {"error": (run.stderr.strip().splitlines() or [f"{len(rates)} of {clients} flows finished"])[-1][:300]}
        gbps = sum(rates)
        return {"gbps": gbps, "bytes": int(gbps * 1e9 / 8 * seconds)}

    def ktls(self, name):
        """Connections the kernel took over in a namespace, sending and receiving."""
        out = ns(name, "cat", "/proc/net/tls_stat", check=False, capture=True).stdout
        fields = dict(line.split()[:2] for line in out.splitlines() if len(line.split()) >= 2)
        return int(fields.get("TlsTxSw", 0)), int(fields.get("TlsRxSw", 0))

    def agent(self, *args, timeout=None, name="client"):
        argv = ns_cmd(name, "sh", "-c", "ulimit -n 1048576; exec taskset -c "
                      + self.cpulist(self.peer_cpus) + " python3 -I " + shlex.quote(str(AGENT)) + " "
                      + " ".join(shlex.quote(str(a)) for a in args))
        try:
            run = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            return {"error": "agent timeout"}
        try:
            out = json.loads(run.stdout.strip().splitlines()[-1])
        except (ValueError, IndexError):
            out = {"error": (run.stderr.strip().splitlines() or ["agent failed"])[-1][:300]}
        return out


WGCORE = pathlib.Path(__file__).with_name("wgcore.py")


def run_argv(core, config_path):
    if core["family"] in C.WG_FAMILIES:
        return ["python3", "-I", str(WGCORE), core["mode"], core["path"], str(config_path)]
    if core["family"] == "xray":
        return [core["path"], "run", "-c", str(config_path)]
    return [core["path"], "run", "-c", str(config_path)]


NOBODY_DIRS = []


def cleanup_nobody():
    while NOBODY_DIRS:
        shutil.rmtree(NOBODY_DIRS.pop(), ignore_errors=True)


def write_config(core, cfg, directory, stem):
    """Writes the configuration a core runs, in its own dialect; returns (path, error)."""
    directory = pathlib.Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    os.chmod(directory, 0o755)
    text, suffix = C.render(core["family"], cfg)
    if core.get("unprivileged"):
        # nobody cannot traverse the home directory: the config and certificates it reads are
        # copied to a world-readable directory, the kept copy stays next to the other configs.
        (directory / f"{stem}{suffix}").write_text(text)
        # A guest sees the shared tree, not the host's /tmp.
        nobody = pathlib.Path(tempfile.mkdtemp(prefix="benchlab-nobody-", dir=STATE if MACHINES else "/tmp"))
        os.chmod(nobody, 0o755)
        NOBODY_DIRS.append(nobody)
        for f in (STATE / "certs").glob("*.pem"):
            shutil.copy(f, nobody / f.name)
        for f in (STATE / "certs").glob("*.key"):
            shutil.copy(f, nobody / f.name)
        for f in nobody.iterdir():
            f.chmod(0o644)
        text = text.replace(str(STATE / "certs"), str(nobody))
        directory = nobody
    path = directory / f"{stem}{suffix}"
    path.write_text(text)
    path.chmod(0o644)
    return path, None


def first_line(text):
    for line in (text or "").splitlines():
        line = line.strip()
        if line:
            return line[:240]
    return ""


def check_config(core, path):
    if core["family"] in C.WG_FAMILIES:
        return None
    if core["family"] == "xray":
        argv = [core["path"], "run", "-test", "-c", str(path)]
    else:
        argv = [core["path"], "check", "-c", str(path)]
    run = sh(*argv, check=False, capture=True, timeout=30)
    if run.returncode:
        return clean_error((run.stderr or "") + (run.stdout or "")) or "check failed"
    return None


def clean_error(text):
    text = re.sub(r"\x1b\[[0-9;]*m", "", text or "")
    text = re.sub(r"(decode |read )?config at \S+: ", "", text)
    text = re.sub(r"^\S*FATAL\S*\s*(\[\d+\]\s*)?", "", text, flags=re.M)
    lines = [l.strip() for l in text.splitlines() if l.strip() and "Configuration OK" not in l]
    return (lines[-1] if lines else "")[:240]


class Probe:
    """Whether each core can run each case in each role, cached by binary and configuration."""

    def __init__(self, mat):
        self.mat = mat
        self.path = STATE / "probe-cache.json"
        try:
            self.cache = json.loads(self.path.read_text())
        except (OSError, ValueError):
            self.cache = {}
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="probe-", dir=STATE))

    def save(self):
        self.path.write_text(json.dumps(self.cache, indent=1, sort_keys=True) + "\n")
        shutil.rmtree(self.tmp, ignore_errors=True)

    def __call__(self, core, case, role):
        """Returns None when the core accepts the case in that role, else the reason."""
        if case.serverless and role == "server":
            return None
        cfg = C.config(core["family"], case, self.mat, role)
        if cfg is None:
            return "not expressible in this core's configuration"
        key = hashlib.sha256((core["sha256"] + role + json.dumps(cfg, sort_keys=True)).encode()).hexdigest()
        if key in self.cache:
            return self.cache[key]
        path, error = write_config({**core, "unprivileged": False}, cfg, self.tmp, f"{core['name']}-{role}")
        if error is None:
            error = check_config(core, path)
        self.cache[key] = error
        return error

    def supports(self, core, case):
        reasons = [r for r in (self(core, case, "client"), self(core, case, "server")) if r]
        return reasons[0] if reasons else None


def ensure_root_ok():
    if sh("sudo", "-n", "true", check=False, capture=True).returncode:
        raise SystemExit("benchlab needs passwordless sudo for network namespaces")

"""The gateway and the server as virtual machines (`--vm`).

On the namespace stand both sides share one kernel with the load generators, and every link is
a veth: no NIC driver, no interrupts, and MSG_ZEROCOPY is always copied. Here gw and server are
KVM guests with virtio-net over vhost, each on CPUs of its own; the client and the target stay
network namespaces on the remaining CPUs. The taps of the guests live in the namespace
`blab-vm`, joined by bridges, so the per-case namespaces can be made anew without touching them:

  client --veth-- [br-lan] --tap-- gw VM --tap-- [br-wan] --tap-- server VM --tap-- [br-out] --veth-- target

The guests run a minimal Debian (glibc: tachyon and sing-box link against it) made once from
the cloud image into `state/vm/base.qcow2` by `./vm-image`. The checkout's parent directory is
shared by 9p at the same path, so binaries, configurations and logs are where the host expects
them. Commands reach a guest by ssh over its user-mode management NIC.
"""

import contextlib
import os
import pathlib
import shlex
import subprocess
import time

from .cores import DEFAULT_REPO, ROOT

DIR = ROOT / "state" / "vm"
BASE = DIR / "base.qcow2"
KEY = DIR / "id_ed25519"
# The guests see both checkouts through one 9p share.
SHARE = pathlib.Path(os.path.commonpath([ROOT, DEFAULT_REPO]))
NETNS = "blab-vm"
MGMT_MAC = "52:54:00:00:00:ff"

# Guest: ssh port and its data NICs, (name in the guest, bridge).
GUESTS = {
    "gw": (2201, [("blab-lan", "br-lan"), ("blab-wan", "br-wan")]),
    "server": (2202, [("blab-in", "br-wan"), ("blab-out", "br-out")]),
}


def sh(*args, check=True, capture=True, **kw):
    return subprocess.run(args, check=check, text=True, capture_output=capture, **kw)


def ssh_argv(name):
    port = GUESTS[name][0]
    return ["ssh", "-q", "-i", str(KEY), "-p", str(port),
            "-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null", "-o", "LogLevel=ERROR",
            "-o", "ConnectTimeout=5",
            "-o", "ControlMaster=auto", "-o", f"ControlPath={DIR}/cm-{name}", "-o", "ControlPersist=3600",
            "root@127.0.0.1"]


def remote(name, *args):
    """The argv that runs `args` in guest `name`, in the host's working directory: the paths
    the stand passes may be relative to it."""
    return ssh_argv(name) + [f"cd {shlex.quote(os.getcwd())} 2>/dev/null; exec " + shlex.join(str(a) for a in args)]


def mac(guest, index):
    return f"52:54:00:{0x10 + list(GUESTS).index(guest):02x}:00:{index:02x}"


def tap(guest, index):
    return f"blab-{guest[:2]}{index}"


class Machines:
    """Both guests: started once per session, reset between cases."""

    def __init__(self, host_cpus, vcpus, memory_mib):
        self.host_cpus = host_cpus
        self.vcpus = vcpus
        self.memory = memory_mib
        self.running = False

    def start(self):
        if self.running:
            return
        if not BASE.exists():
            raise SystemExit(f"vm: no {BASE}; make it with ./vm-image")
        self.stop()
        sh("sudo", "ip", "netns", "add", NETNS)
        for bridge in ("br-lan", "br-wan", "br-out"):
            sh("sudo", "ip", "-n", NETNS, "link", "add", bridge, "type", "bridge")
            sh("sudo", "ip", "-n", NETNS, "link", "set", bridge, "up")
        for name, (port, nics) in GUESTS.items():
            overlay = DIR / f"{name}.qcow2"
            overlay.unlink(missing_ok=True)
            sh("qemu-img", "create", "-q", "-f", "qcow2", "-F", "qcow2", "-b", str(BASE), str(overlay))
            queues = self.vcpus
            argv = ["sudo", "taskset", "-c", ",".join(map(str, self.host_cpus[name])),
                    "qemu-system-x86_64", "-enable-kvm", "-cpu", "host,kvm-hint-dedicated=on", "-smp", str(self.vcpus),
                    "-m", str(self.memory), "-display", "none", "-monitor", "none",
                    "-serial", f"file:{DIR}/{name}-serial.log", "-pidfile", str(DIR / f"{name}.pid"),
                    "-daemonize",
                    "-drive", f"file={overlay},if=virtio,cache=unsafe",
                    "-netdev", f"user,id=mgmt,hostfwd=tcp:127.0.0.1:{port}-:22",
                    "-device", f"virtio-net-pci,netdev=mgmt,mac={MGMT_MAC}",
                    "-virtfs", f"local,path={SHARE},mount_tag=share,security_model=none,id=share"]
            for index, _ in enumerate(nics):
                argv += ["-netdev", f"tap,id=d{index},ifname={tap(name, index)},script=no,downscript=no,"
                                    f"vhost=on,queues={queues}",
                         "-device", f"virtio-net-pci,netdev=d{index},mac={mac(name, index)},mq=on,"
                                    f"vectors={2 * queues + 2}"]
            sh(*argv)
            for index, (_, bridge) in enumerate(nics):
                sh("sudo", "ip", "link", "set", tap(name, index), "netns", NETNS)
                sh("sudo", "ip", "-n", NETNS, "link", "set", tap(name, index), "master", bridge, "up")
        self.running = True
        try:
            for name in GUESTS:
                self.wait(name)
                self.setup(name)
        except BaseException:
            self.stop()
            raise

    def wait(self, name, timeout=120):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with contextlib.suppress(subprocess.TimeoutExpired):
                if sh(*remote(name, "true"), check=False, timeout=10).returncode == 0:
                    return
            time.sleep(1)
        raise SystemExit(f"vm: {name} did not come up, see {DIR}/{name}-serial.log")

    def setup(self, name):
        lines = [f"mkdir -p {shlex.quote(str(SHARE))}",
                 f"mountpoint -q {shlex.quote(str(SHARE))} || mount -t 9p -o trans=virtio,version=9p2000.L,"
                 f"msize=1048576 share {shlex.quote(str(SHARE))}"]
        for index, (dev, _) in enumerate(GUESTS[name][1]):
            lines += [f"d=$(ip -o link | awk -F': ' '/{mac(name, index)}/{{print $2}}' | cut -d@ -f1)",
                      f"ip link set \"$d\" down; ip link set \"$d\" name {dev}",
                      f"ethtool -L {dev} combined {self.vcpus} 2>/dev/null || true",
                      # Off by default; without it each QUIC datagram crosses virtio on its own,
                      # as no NIC that offloads UDP segmentation would make it.
                      f"ethtool -K {dev} tx-udp-segmentation on 2>/dev/null || true",
                      f"ip link set {dev} up"]
        lines += ["sysctl -qw net.ipv4.ip_local_port_range='1024 65535' net.ipv4.tcp_tw_reuse=2",
                  "modprobe -a nft_tproxy nf_tproxy_ipv4 nft_fib_inet tls sch_netem"]
        sh(*remote(name, "sh", "-ec", "\n".join(lines)))

    def reset(self, name):
        """Ends what a case started in the guest and undoes its network setup."""
        devs = " ".join(dev for dev, _ in GUESTS[name][1])
        # Bracketed, the pattern does not match this script's own command line.
        pattern = "[" + str(SHARE)[0] + "]" + str(SHARE)[1:]
        script = f"""
pkill -9 -f {shlex.quote(pattern)} || true
nft flush ruleset
ip rule del fwmark 1 lookup 100 2>/dev/null || true
ip route flush table 100 2>/dev/null || true
for d in {devs}; do tc qdisc del dev $d root 2>/dev/null || true; ip addr flush dev $d; done
ip route del 203.0.113.0/24 2>/dev/null || true
"""
        sh(*remote(name, "sh", "-c", script), check=False)

    def stop(self):
        for name in GUESTS:
            pidfile = DIR / f"{name}.pid"
            with contextlib.suppress(ValueError):
                pid = int(sh("sudo", "cat", str(pidfile), check=False).stdout.strip())
                sh("sudo", "kill", str(pid), check=False)
                for _ in range(50):
                    if sh("sudo", "kill", "-0", str(pid), check=False).returncode != 0:
                        break
                    time.sleep(0.1)
                sh("sudo", "kill", "-9", str(pid), check=False)
            sh("sudo", "rm", "-f", str(pidfile), check=False)
            sh("ssh", "-o", f"ControlPath={DIR}/cm-{name}", "-O", "exit", "x", check=False)
            (DIR / f"{name}.qcow2").unlink(missing_ok=True)
        sh("sudo", "ip", "netns", "del", NETNS, check=False)
        self.running = False

    def attach(self, bridge, peer_netns, dev, host_dev):
        """A veth from `peer_netns` (as `dev`) to a bridge of the guests."""
        sh("sudo", "ip", "link", "add", dev, "netns", peer_netns, "type", "veth", "peer", "name", host_dev,
           "netns", NETNS)
        sh("sudo", "ip", "-n", NETNS, "link", "set", host_dev, "master", bridge, "up")


CLOUD = "https://cloud.debian.org/images/cloud/trixie/latest"
CLOUD_IMAGE = "debian-13-genericcloud-amd64.qcow2"

# One boot of the cloud image: the generic kernel (the cloud one has no 9p), what the stand runs
# in a guest, and nothing that wakes up on its own; then it powers off.
USER_DATA = """#cloud-config
disable_root: false
ssh_pwauth: false
users:
  - name: root
    ssh_authorized_keys: [{key}]
package_update: true
packages: [linux-image-amd64, nftables, ethtool, iperf3, python3]
runcmd:
  - DEBIAN_FRONTEND=noninteractive apt-get purge -y 'linux-image-*cloud*'
  - apt-get clean
  - systemctl disable unattended-upgrades apt-daily.timer apt-daily-upgrade.timer man-db.timer e2scrub_all.timer fstrim.timer cron || true
  - systemctl mask systemd-networkd-wait-online.service
  - rm -f /etc/netplan/*.yaml
  - printf '[Match]\\nMACAddress={mgmt}\\n\\n[Network]\\nDHCP=ipv4\\n' > /etc/systemd/network/10-mgmt.network
  - printf '9p\\n9pnet_virtio\\n' > /etc/modules-load.d/benchlab.conf
  - touch /etc/cloud/cloud-init.disabled
power_state:
  mode: poweroff
  timeout: 30
"""


def prepare():
    """Makes `base.qcow2`: downloads the Debian cloud image (checked against its SHA512SUMS) and
    boots it once with the configuration above."""
    import hashlib
    import urllib.request
    DIR.mkdir(parents=True, exist_ok=True)
    image = DIR / CLOUD_IMAGE
    if not image.exists():
        sums = urllib.request.urlopen(f"{CLOUD}/SHA512SUMS", timeout=60).read().decode()
        expected = next(line.split()[0] for line in sums.splitlines() if line.endswith(" " + CLOUD_IMAGE))
        partial = image.with_suffix(".part")
        urllib.request.urlretrieve(f"{CLOUD}/{CLOUD_IMAGE}", partial)
        digest = hashlib.sha512(partial.read_bytes()).hexdigest()
        if digest != expected:
            partial.unlink()
            raise SystemExit(f"vm: {CLOUD_IMAGE}: SHA-512 mismatch")
        partial.rename(image)
    if not KEY.exists():
        sh("ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "benchlab", "-f", str(KEY))
    seed = DIR / "seed"
    seed.mkdir(exist_ok=True)
    (seed / "meta-data").write_text("instance-id: benchlab-base\nlocal-hostname: benchlab\n")
    (seed / "user-data").write_text(USER_DATA.format(key=(DIR / "id_ed25519.pub").read_text().strip(),
                                                     mgmt=MGMT_MAC))
    sh("genisoimage", "-quiet", "-output", str(DIR / "seed.iso"), "-volid", "cidata", "-joliet", "-rock",
       str(seed / "user-data"), str(seed / "meta-data"))
    work = DIR / "prepare.qcow2"
    work.unlink(missing_ok=True)
    sh("qemu-img", "create", "-q", "-f", "qcow2", "-F", "qcow2", "-b", str(image), str(work), "4G")
    print("vm: installing the guest (a few minutes)")
    sh("qemu-system-x86_64", "-enable-kvm", "-cpu", "host,kvm-hint-dedicated=on", "-smp", "2", "-m", "1024", "-display", "none",
       "-monitor", "none", "-serial", f"file:{DIR}/prepare-serial.log",
       "-drive", f"file={work},if=virtio", "-drive", f"file={DIR / 'seed.iso'},if=virtio,media=cdrom",
       "-netdev", "user,id=n0", "-device", f"virtio-net-pci,netdev=n0,mac={MGMT_MAC}", timeout=1800)
    sh("qemu-img", "convert", "-O", "qcow2", str(work), str(BASE))
    work.unlink()
    print(f"vm: {BASE}")

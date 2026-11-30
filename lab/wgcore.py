"""Runs a WireGuard interface of the kernel, wireguard-go or amneziawg-go as one side of a case,
for cores that are no proxies: `wgcore.py MODE BINARY CONFIG` sets the interface up from the JSON
the case wrote (lab/cases.py `wg_config`, `awg_config`) and stays until it is killed. `wg` sets
up the first two (BINARY in kernel mode; for wireguard-go the `WG` environment variable, else
PATH); amneziawg-go, whose AWG parameters `wg` does not know, is set over its UAPI socket. In
`kernel-awg` mode the interface is one of the amneziawg kernel module and BINARY its `awg` tool.

On the gateway the client's traffic is routed into the tunnel instead of to the tproxy listener,
so the benchlab table goes; on the server the tunnel's traffic is forwarded to the target.
The pid of wireguard-go goes to CONFIG.pid, for the CPU accounting of the run.
"""

import base64
import json
import os
import signal
import socket
import subprocess
import sys
import time



def run(*args, **kw):
    subprocess.run(args, check=True, **kw)


def uapi(name, cfg):
    """Configures amneziawg-go: keys in hex, the `awg` block and `ciphers` as its UAPI keys."""
    hexkey = lambda key: base64.b64decode(key).hex()
    lines = ["set=1", f"private_key={hexkey(cfg['private_key'])}"]
    if cfg.get("listen_port"):
        lines.append(f"listen_port={cfg['listen_port']}")
    lines += [f"{key}={value}" for key, value in cfg.get("awg", {}).items()]
    if cfg.get("ciphers"):
        lines.append("ciphers=" + ",".join(cfg["ciphers"]))
    for peer in cfg["peers"]:
        lines += [f"public_key={hexkey(peer['public_key'])}", "replace_allowed_ips=true"]
        lines += [f"allowed_ip={ip}" for ip in peer["allowed_ips"]]
        if peer.get("address"):
            lines.append(f"endpoint={peer['address']}:{peer['port']}")
    path = f"/var/run/amneziawg/{name}.sock"
    for _ in range(200):
        if os.path.exists(path):
            break
        time.sleep(0.01)
    with socket.socket(socket.AF_UNIX) as conn:
        conn.connect(path)
        conn.sendall(("\n".join(lines) + "\n\n").encode())
        answer = conn.makefile().readline().strip()
    if answer != "errno=0":
        raise SystemExit(f"amneziawg-go: {answer}")


def main():
    mode, binary, path = sys.argv[1:4]
    cfg = json.loads(open(path).read())
    # Both sides share /var/run/wireguard, where wireguard-go keeps a socket by interface name.
    name = "wgc0" if cfg["role"] == "client" else "wgs0"
    child = None
    if mode in ("kernel", "kernel-awg"):
        run("ip", "link", "add", name, "type", "wireguard" if mode == "kernel" else "amneziawg")
    else:
        child = subprocess.Popen([binary, "-f", name], env={**os.environ, "WG_PROCESS_FOREGROUND": "1"})
        for _ in range(200):
            if os.path.exists(f"/sys/class/net/{name}"):
                break
            time.sleep(0.01)
        with open(path + ".pid", "w") as pid:
            pid.write(str(child.pid))
    if mode == "amneziawg-go":
        uapi(name, cfg)
    else:
        key = path + ".key"
        with open(key, "w") as out:
            out.write(cfg["private_key"] + "\n")
        tool = binary if mode.startswith("kernel") else os.environ.get("WG", "wg")
        command = [tool, "set", name, "private-key", key]
        if cfg.get("listen_port"):
            command += ["listen-port", str(cfg["listen_port"])]
        for param, value in cfg.get("awg", {}).items():
            if param == "header_protection_key":
                # `awg` reads it from a file, in base64 like the other keys.
                value = path + ".hpk"
                with open(value, "w") as out:
                    out.write(base64.b64encode(bytes.fromhex(cfg["awg"][param])).decode() + "\n")
            command += [param.replace("_", "-"), str(value)]
        for peer in cfg["peers"]:
            command += ["peer", peer["public_key"], "allowed-ips", ",".join(peer["allowed_ips"])]
            if peer.get("address"):
                command += ["endpoint", f"{peer['address']}:{peer['port']}"]
        run(*command)
    for address in cfg["address"]:
        run("ip", "addr", "add", address, "dev", name)
    run("ip", "link", "set", name, "mtu", str(cfg["mtu"]), "up")
    if cfg["role"] == "client":
        subprocess.run(["nft", "delete", "table", "inet", "benchlab"], check=False, stderr=subprocess.DEVNULL)
        with open("/proc/sys/net/ipv4/ip_forward", "w") as forward:
            forward.write("1")
    for route in cfg["routes"]:
        run("ip", "route", "replace", route, "dev", name)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    try:
        if child:
            child.wait()
        else:
            while True:
                time.sleep(3600)
    finally:
        if child and child.poll() is None:
            child.terminate()
        subprocess.run(["ip", "link", "del", name], check=False)


if __name__ == "__main__":
    main()

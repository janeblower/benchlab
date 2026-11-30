"""Load, echo and verification helpers; each command runs inside one of the stand's namespaces.

  agent.py serve <addr> <tcp_echo_port> <udp_echo_port>
  agent.py tls-serve <addr> <port> <cert> <key>
  agent.py load <clients> <seconds> <first_cpu> <cpus> <udp_mbit> <reverse 0|1> <out.json>
  agent.py latency <count> <out.json>
  agent.py conns <workers> <count>
  agent.py integrity <tcp_flows> <tcp_bytes> <udp_rounds> <out.json>
  agent.py hold <count> <payload> <timeout> <source>...

Every result is JSON on stdout or in the output file; a failure exits non-zero with a reason.
"""

import asyncio
import concurrent.futures
import hashlib
import json
import math
import os
import pathlib
import socket
import ssl
import subprocess
import sys
import time

# The remote stand puts its target elsewhere.
TARGET = os.environ.get("BL_TARGET", "203.0.113.10")
TCP_ECHO = 7000
UDP_ECHO = 9000


async def serve(addr, tcp_port, udp_port):
    async def echo(reader, writer):
        try:
            while data := await reader.read(65536):
                writer.write(data)
                await writer.drain()
        except (ConnectionError, OSError):
            pass
        finally:
            writer.close()

    class Udp(asyncio.DatagramProtocol):
        def connection_made(self, transport):
            self.transport = transport

        def datagram_received(self, data, peer):
            self.transport.sendto(data, peer)

    loop = asyncio.get_running_loop()
    await loop.create_datagram_endpoint(Udp, local_addr=(addr, int(udp_port)))
    server = await asyncio.start_server(echo, addr, int(tcp_port), backlog=65535)
    await server.serve_forever()


async def tls_serve(addr, port, cert, key):
    """A TLS 1.3 site for REALITY and ShadowTLS handshakes."""
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(cert, key)
    context.set_alpn_protocols(["h2", "http/1.1"])

    async def site(reader, writer):
        try:
            await asyncio.wait_for(reader.read(4096), 10)
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok")
            await writer.drain()
        except (asyncio.TimeoutError, ConnectionError, OSError, ssl.SSLError):
            pass
        finally:
            writer.close()

    server = await asyncio.start_server(site, addr, int(port), ssl=context, backlog=4096)
    await server.serve_forever()


def received(result):
    if result.get("error"):
        raise ValueError(result["error"])
    end = result["end"]
    row = end.get("sum_received") or end.get("sum")
    if not row or row.get("bytes", 0) <= 0 or row.get("seconds", 0) <= 0:
        raise ValueError("no received bytes")
    return row


def load(clients, seconds, first, cpus, udp_mbit, reverse, output):
    def flow(index):
        command = ["taskset", "-c", str(first + index % cpus), "iperf3", "-c", TARGET,
                   "-p", str(5201 + index), "-t", str(seconds), "--connect-timeout", "5000", "-J"]
        if udp_mbit:
            command += ["-u", "-b", f"{udp_mbit / clients:.0f}M", "-l", "1200"]
        if reverse:
            command.append("-R")
        try:
            run = subprocess.run(command, capture_output=True, text=True, timeout=seconds + 30)
            result = json.loads(run.stdout) if run.stdout.strip() else {"error": run.stderr.strip()}
            code = run.returncode
        except subprocess.TimeoutExpired:
            result, code = {"error": "iperf3 hung"}, -1
        except ValueError:
            result, code = {"error": "invalid iperf3 JSON"}, -1
        return {"command": command, "exit_code": code, "result": result}

    with concurrent.futures.ThreadPoolExecutor(max_workers=clients) as pool:
        rows = list(pool.map(flow, range(clients)))
    pathlib.Path(output).write_text(json.dumps(rows) + "\n")
    errors = [r["result"].get("error") or f"exit {r['exit_code']}" for r in rows
              if r["exit_code"] or r["result"].get("error")]
    if errors:
        print(json.dumps({"error": errors[0], "failed_flows": len(errors)}))
        return 1
    totals = [received(r["result"]) for r in rows]
    nbytes = sum(t["bytes"] for t in totals)
    gbps = sum(t["bytes"] * 8 / t["seconds"] / 1e9 for t in totals)
    out = {"gbps": gbps, "bytes": nbytes}
    if udp_mbit:
        lost = sum(t.get("lost_packets", 0) for t in totals)
        packets = sum(t.get("packets", 0) for t in totals)
        out["loss_pct"] = 100.0 * lost / packets if packets else None
    print(json.dumps(out))
    return 0


def percentiles(values):
    ordered = sorted(values)
    return {f"p{p}": ordered[max(0, math.ceil(len(ordered) * p / 100) - 1)] for p in (50, 95, 99)}


def exchange(sock, payload):
    sock.sendall(payload)
    reply = bytearray()
    while len(reply) < len(payload):
        data = sock.recv(len(payload) - len(reply))
        if not data:
            raise EOFError("echo closed early")
        reply.extend(data)
    if reply != payload:
        raise ValueError("echo mismatch")


def latency(count, output):
    count = int(count)
    token = b"benchlab-latency"
    cold, warm = [], []
    for _ in range(count):
        start = time.monotonic_ns()
        with socket.create_connection((TARGET, TCP_ECHO), timeout=10) as sock:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            exchange(sock, token)
        cold.append((time.monotonic_ns() - start) / 1e6)
    with socket.create_connection((TARGET, TCP_ECHO), timeout=10) as sock:
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        exchange(sock, token)
        for _ in range(count):
            start = time.monotonic_ns()
            exchange(sock, token)
            warm.append((time.monotonic_ns() - start) / 1e6)
    result = {"connect_echo_ms": percentiles(cold), "echo_ms": percentiles(warm)}
    pathlib.Path(output).write_text(json.dumps({**result, "cold": cold, "warm": warm}) + "\n")
    print(json.dumps(result))
    return 0


def short_connections(count):
    token = b"benchlab-conns!!"
    linger = (1).to_bytes(4, "little") + (0).to_bytes(4, "little")
    failed = 0
    for _ in range(count):
        try:
            with socket.create_connection((TARGET, TCP_ECHO), timeout=10) as sock:
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                exchange(sock, token)
                # A reset instead of FIN leaves no TIME_WAIT here to run the ports out.
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, linger)
        except (OSError, EOFError, ValueError):
            failed += 1
    return failed


def conns(workers, count):
    """`count` connections, each a connect, a 16-byte echo and a close, from `workers` processes
    at once: how long they took."""
    workers, count = int(workers), int(count)
    start = time.monotonic()
    with concurrent.futures.ProcessPoolExecutor(workers) as pool:
        failed = sum(pool.map(short_connections, [count // workers] * workers))
    seconds = time.monotonic() - start
    print(json.dumps({"conns": count // workers * workers - failed, "failed": failed, "seconds": seconds}))
    return 0


def integrity(flows, nbytes, udp_rounds, output):
    """Parallel TCP flows each echo random bytes, compared by digest; UDP datagrams of several
    sizes are echoed and compared one by one."""
    flows, nbytes, udp_rounds = int(flows), int(nbytes), int(udp_rounds)
    report = {"tcp": None, "udp": None}

    def tcp_flow(index):
        payload = os.urandom(nbytes)
        digest = hashlib.sha256()
        with socket.create_connection((TARGET, TCP_ECHO), timeout=15) as sock:
            sock.settimeout(30)
            sent = 0
            got = 0
            chunk = 65536
            while got < nbytes:
                if sent < nbytes:
                    piece = payload[sent:sent + chunk]
                    sock.sendall(piece)
                    sent += len(piece)
                # No half-close after the last byte: Go sing-box tears the whole flow down on it,
                # even against itself, and this checks interop, not half-close.
                data = sock.recv(262144)
                if not data:
                    break
                digest.update(data)
                got += len(data)
        if got != nbytes:
            return f"flow {index}: received {got} of {nbytes} bytes"
        if digest.digest() != hashlib.sha256(payload).digest():
            return f"flow {index}: payload mismatch"
        return None

    with concurrent.futures.ThreadPoolExecutor(max_workers=flows) as pool:
        errors = [e for e in pool.map(tcp_flow, range(flows)) if e]
    report["tcp"] = {"flows": flows, "bytes": nbytes, "errors": errors[:5], "ok": not errors}

    if udp_rounds:
        sizes = [1, 64, 512, 1200, 1400]
        sent = lost = bad = 0
        earlier = set()
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.settimeout(1)
        for _ in range(udp_rounds):
            if lost >= 10 and lost == sent:
                break  # nothing comes back: no need to wait out every datagram
            for size in sizes:
                payload = os.urandom(size)
                sent += 1
                sock.sendto(payload, (TARGET, UDP_ECHO))
                try:
                    while True:
                        data, _ = sock.recvfrom(65536)
                        if data == payload:
                            break
                        if data in earlier:
                            lost -= 1  # a late echo of a datagram already counted lost
                            continue
                        bad += 1
                        break
                except socket.timeout:
                    lost += 1
                earlier.add(payload)
        sock.close()
        report["udp"] = {"sent": sent, "lost": lost, "corrupt": bad,
                         "ok": bad == 0 and lost <= sent * 0.05}
    pathlib.Path(output).write_text(json.dumps(report) + "\n")
    print(json.dumps(report))
    return 0


async def hold(count, payload_size, timeout, *sources):
    """Opens <count> echo-confirmed TCP connections and keeps them; prints "ready <n>"."""
    count, payload_size = int(count), max(24, int(payload_size))
    loop = asyncio.get_running_loop()
    held = []
    failures = 0
    batch_size = 16

    async def confirmed(sock):
        await loop.sock_connect(sock, (TARGET, TCP_ECHO))
        token = b"benchlab" + os.urandom(16) + bytes(payload_size - 24)
        await loop.sock_sendall(sock, token)
        reply = bytearray()
        while len(reply) < len(token):
            data = await loop.sock_recv(sock, len(token) - len(reply))
            if not data:
                raise EOFError
            reply.extend(data)
        if reply != token:
            raise ValueError

    deadline = time.monotonic() + float(timeout)
    for start in range(0, count, batch_size):
        if time.monotonic() > deadline:
            failures += count - start
            break
        batch = []
        for index in range(start, min(start + batch_size, count)):
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
            sock.setblocking(False)
            if sources:
                sock.bind((sources[index % len(sources)], 0))
            batch.append(sock)
        results = await asyncio.gather(*(asyncio.wait_for(confirmed(s), 30) for s in batch),
                                       return_exceptions=True)
        for sock, result in zip(batch, results):
            if isinstance(result, BaseException):
                failures += 1
                sock.close()
            else:
                held.append(sock)
    print(f"ready {len(held)} failed {failures}", flush=True)
    await asyncio.Event().wait()


def main(argv):
    command, *args = argv
    if command == "serve":
        asyncio.run(serve(*args))
    elif command == "tls-serve":
        asyncio.run(tls_serve(*args))
    elif command == "load":
        clients, seconds, first, cpus, udp_mbit, reverse = map(int, args[:6])
        return load(clients, seconds, first, cpus, udp_mbit, reverse, args[6])
    elif command == "latency":
        return latency(*args)
    elif command == "conns":
        return conns(*args)
    elif command == "integrity":
        return integrity(*args)
    elif command == "hold":
        asyncio.run(hold(*args))
    else:
        raise SystemExit(f"unknown command {command}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

#!/usr/bin/env python3
"""Useful UDP/TCP on a VLESS mux carrier whose other UDP dial is stalled.

Runs real binaries, including Go sing-box, with the same wire traffic/configuration.
The SOCKS endpoint accepts TCP but never answers its handshake. No remote service needed.
"""
import argparse
import hashlib
import json
import pathlib
import socket
import struct
import subprocess
import threading
import time
import uuid
from native_config import write

UUID = "b831381d-6324-4d53-ad4f-8cda48b30811"


def listener(kind=socket.SOCK_STREAM):
    sock = socket.socket(socket.AF_INET, kind)
    sock.bind(("127.0.0.1", 0))
    if kind == socket.SOCK_STREAM:
        sock.listen()
    return sock


def exact(sock, size):
    out = b""
    while len(out) < size:
        part = sock.recv(size - len(out))
        if not part:
            raise EOFError("mux carrier closed")
        out += part
    return out


def frame(session, payload=None, network=None, port=None):
    header = struct.pack("!HBB", session, 1 if network else 2, int(payload is not None))
    if network:
        header += bytes([network]) + struct.pack("!HB", port, 1) + socket.inet_aton("127.0.0.1")
    return struct.pack("!H", len(header)) + header + (b"" if payload is None else struct.pack("!H", len(payload)) + payload)


def run(binary, folder, duration, flood):
    folder.mkdir(parents=True, exist_ok=True)
    udp, tcp, stalled = listener(socket.SOCK_DGRAM), listener(), listener()
    endpoints = [udp, tcp, stalled]
    accepted = []
    stop = threading.Event()

    def serve_udp():
        udp.settimeout(.1)
        while not stop.is_set():
            try:
                data, peer = udp.recvfrom(65535)
                udp.sendto(data, peer)
            except socket.timeout:
                pass
            except OSError:
                break

    def serve_tcp():
        tcp.settimeout(.1)
        while not stop.is_set():
            try:
                conn, _ = tcp.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            accepted.append(conn)
            conn.settimeout(.1)
            while not stop.is_set():
                try:
                    data = conn.recv(65535)
                    if not data:
                        break
                    conn.sendall(data)
                except socket.timeout:
                    continue
                except OSError:
                    break

    def serve_stalled():
        stalled.settimeout(.1)
        while not stop.is_set():
            try:
                conn, _ = stalled.accept()
                accepted.append(conn)
            except socket.timeout:
                pass
            except OSError:
                break

    threads = [threading.Thread(target=fn) for fn in (serve_udp, serve_tcp, serve_stalled)]
    for thread in threads:
        thread.start()
    with listener() as reserve:
        port = reserve.getsockname()[1]
    config = {"log": {"level": "error"}, "inbounds": [{"type": "vless", "tag": "in", "listen": "127.0.0.1", "listen_port": port, "users": [{"uuid": UUID}]}],
              "outbounds": [{"type": "direct", "tag": "direct"}, {"type": "socks", "tag": "stall", "server": "127.0.0.1", "server_port": stalled.getsockname()[1], "version": "5"}],
              "route": {"final": "direct", "rules": [{"port": [9], "outbound": "stall"}]}}
    native = {"log": {"level": "error"},
              "inbounds": {"in": {"vless": {"listen": f"127.0.0.1:{port}", "users": [{"uuid": UUID}]}}},
              "outbounds": {"direct": {"direct": None},
                            "stall": {"socks": {"server": f"127.0.0.1:{stalled.getsockname()[1]}", "version": "5"}}},
              "route": {"rules": [{"match": {"port": [9]}, "to": {"outbound": "stall"}}], "final": {"outbound": "direct"}}}
    path = write(binary, folder / "config", config, native)
    process = None
    carrier = None
    try:
        with (folder / "proxy.log").open("w") as log:
            process = subprocess.Popen([binary, "run", "-c", str(path)], stdout=log, stderr=log)
            for _ in range(200):
                if process.poll() is not None:
                    raise RuntimeError(f"proxy exited: {folder / 'proxy.log'}")
                try:
                    carrier = socket.create_connection(("127.0.0.1", port), timeout=.1)
                    break
                except OSError:
                    time.sleep(.01)
            if carrier is None:
                raise TimeoutError("proxy did not start")
            carrier.settimeout(duration + 3)
            opening = frame(1, network=2, port=9) if flood else b""
            carrier.sendall(b"\0" + uuid.UUID(UUID).bytes + b"\0\3" + opening + frame(2, network=2, port=udp.getsockname()[1]) + frame(3, network=1, port=tcp.getsockname()[1]))
            pending = {}
            received = set()
            latencies = []
            tcp_data = bytearray()
            errors = []
            reading_done = threading.Event()

            def read():
                try:
                    version, addons = exact(carrier, 2)
                    if version != 0:
                        raise ValueError("wrong VLESS version")
                    exact(carrier, addons)
                    while not reading_done.is_set():
                        length = struct.unpack("!H", exact(carrier, 2))[0]
                        header = exact(carrier, length)
                        session, status, options = struct.unpack("!HBB", header[:4])
                        data = exact(carrier, struct.unpack("!H", exact(carrier, 2))[0]) if options & 1 else b""
                        if status == 2 and session == 2 and len(data) == 8:
                            seq = struct.unpack("!Q", data)[0]
                            if seq in pending and seq not in received:
                                received.add(seq)
                                latencies.append((time.monotonic_ns() - pending[seq]) / 1e6)
                        if session == 3:
                            tcp_data.extend(data)
                except (OSError, EOFError) as error:
                    if not reading_done.is_set():
                        errors.append(str(error))

            reader = threading.Thread(target=read)
            reader.start()
            started = time.monotonic()
            flood_frame = frame(1, b"x" * 64)
            sent_flood = 0
            seq = 0
            while time.monotonic() - started < duration:
                pending[seq] = time.monotonic_ns()
                carrier.sendall(flood_frame * flood + frame(2, struct.pack("!Q", seq)) + frame(3, b"T"))
                sent_flood += flood
                seq += 1
                time.sleep(max(0, started + seq * .01 - time.monotonic()))
            deadline = time.monotonic() + 1
            while time.monotonic() < deadline and (len(received) < seq or len(tcp_data) < seq):
                time.sleep(.01)
            reading_done.set()
            carrier.shutdown(socket.SHUT_RDWR)
            reader.join(timeout=2)
            result = {"binary": binary, "sha256": hashlib.sha256(pathlib.Path(binary).read_bytes()).hexdigest(), "duration_s": duration, "flood_packets": sent_flood, "flood_payload_bytes": sent_flood * 64,
                      "useful_udp_sent": seq, "useful_udp_received": len(received), "useful_tcp_sent": seq, "useful_tcp_received": len(tcp_data), "reader_errors": errors}
            ordered = sorted(latencies)
            result["udp_latency_ms"] = {str(p): ordered[min(len(ordered)-1, int((len(ordered)-1)*p/100))] if ordered else None for p in (50, 95, 99)}
            result["pass"] = len(received) == seq and tcp_data == b"T" * seq and not errors
            (folder / "result.json").write_text(json.dumps(result, indent=2) + "\n")
            return result
    finally:
        stop.set()
        if carrier:
            carrier.close()
        if process:
            process.terminate()
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        for sock in accepted + endpoints:
            sock.close()
        for thread in threads:
            thread.join(timeout=1)


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--binary", required=True)
    ap.add_argument("--out", required=True, type=pathlib.Path)
    ap.add_argument("--duration", type=float, default=3)
    ap.add_argument("--flood-per-tick", type=int, default=50)
    args = ap.parse_args()
    result = run(args.binary, args.out, args.duration, args.flood_per_tick)
    print(json.dumps(result))
    raise SystemExit(0 if result["pass"] else 1)


if __name__ == "__main__":
    main()

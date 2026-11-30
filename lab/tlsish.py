"""Bulk data in the shape of TLS 1.3 without its cryptography, so that Vision inside a proxy sees
an inner TLS 1.3 connection and goes direct, while the peers spend nothing on encryption.

  tlsish.py serve <address> <port>                   answer each connection's hello, then
                                                     receive (up) or send (down)
  tlsish.py up <address> <port> <seconds>            send records for <seconds>; print the
                                                     rate the server received, in Gbit/s
  tlsish.py down <address> <port> <seconds>          receive records for <seconds>; print the
                                                     rate received, in Gbit/s
  tlsish.py site <address> <port> <cert> <key>       a real TLS server that answers and closes,
                                                     for REALITY's handshakes

The client says which way in its hello, after the record. After sending, the client half-closes
and reads how much arrived; a proxy that closes both ways at that point leaves it to ask over
a new connection, by the id it sent.
"""

import socket
import struct
import sys
import threading
import os
import time

totals = {}
done = threading.Condition()

RECORD = 16384
# Records go out a batch at a time, so a send call carries a quarter megabyte.
BATCH = (b"\x17\x03\x03" + struct.pack(">H", RECORD) + bytes(RECORD)) * 16


def client_hello():
    body = b"\x03\x03" + bytes(32) + b"\x20" + bytes(32) + b"\x00\x02\x13\x01\x01\x00"
    body += struct.pack(">H", 8) + b"\x00\x2b\x00\x03\x02\x03\x04" + b"\x00"
    handshake = b"\x01" + struct.pack(">I", len(body))[1:] + body
    return b"\x16\x03\x01" + struct.pack(">H", len(handshake)) + handshake


def server_hello():
    """TLS 1.3 with TLS_AES_128_GCM_SHA256, as Vision's filter reads it."""
    body = b"\x03\x03" + bytes([0x11] * 32) + b"\x20" + bytes([0x22] * 32) + b"\x13\x01\x00"
    extensions = b"\x00\x2b\x00\x02\x03\x04" + b"\x00\x33\x00\x24\x00\x1d\x00\x20" + bytes(32)
    body += struct.pack(">H", len(extensions)) + extensions
    handshake = b"\x02" + struct.pack(">I", len(body))[1:] + body
    return b"\x16\x03\x03" + struct.pack(">H", len(handshake)) + handshake


def read_record(conn):
    header = read_exact(conn, 5)
    return header + read_exact(conn, struct.unpack(">H", header[3:5])[0])


def read_exact(conn, count):
    data = b""
    while len(data) < count:
        chunk = conn.recv(count - len(data))
        if not chunk:
            raise EOFError
        data += chunk
    return data


def drain(conn):
    total = 0
    buf = bytearray(1 << 20)
    while True:
        received = conn.recv_into(buf)
        if not received:
            return total
        total += received


def handle(conn):
    try:
        read_record(conn)
        direction = read_exact(conn, 1)
        conn.sendall(server_hello())
        if direction == b"u":
            ident = read_exact(conn, 8)
            total = drain(conn)
            with done:
                totals[ident] = total
                done.notify_all()
            conn.sendall(struct.pack(">Q", total))
        elif direction == b"q":
            ident = read_exact(conn, 8)
            with done:
                done.wait_for(lambda: ident in totals, timeout=30)
                total = totals.pop(ident, 0)
            conn.sendall(struct.pack(">Q", total))
        else:
            seconds = struct.unpack(">d", read_exact(conn, 8))[0]
            end = time.monotonic() + seconds
            while time.monotonic() < end:
                conn.sendall(BATCH)
            conn.shutdown(socket.SHUT_WR)
            drain(conn)
    except (EOFError, OSError):
        pass
    finally:
        conn.close()


def serve(address, port):
    server = socket.create_server((address, int(port)), backlog=1024)
    while True:
        conn, _ = server.accept()
        threading.Thread(target=handle, args=(conn,), daemon=True).start()


def up(address, port, seconds):
    seconds = float(seconds)
    ident = os.urandom(8)
    conn = socket.create_connection((address, int(port)))
    conn.sendall(client_hello() + b"u" + ident)
    read_record(conn)
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        conn.sendall(BATCH)
    conn.shutdown(socket.SHUT_WR)
    try:
        total = struct.unpack(">Q", read_exact(conn, 8))[0]
    except (EOFError, OSError):
        query = socket.create_connection((address, int(port)))
        query.sendall(client_hello() + b"q" + ident)
        read_record(query)
        total = struct.unpack(">Q", read_exact(query, 8))[0]
    print(f"{total * 8 / seconds / 1e9:.3f}")


def down(address, port, seconds):
    seconds = float(seconds)
    conn = socket.create_connection((address, int(port)))
    conn.sendall(client_hello() + b"d" + struct.pack(">d", seconds))
    read_record(conn)
    total = drain(conn)
    print(f"{total * 8 / seconds / 1e9:.3f}")


def site(address, port, cert, key):
    import ssl

    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
    # Xray's REALITY copies the length of the site's EncryptedExtensions record into its own, so a
    # site without ALPN breaks it: its record is too short for what REALITY has to send.
    context.set_alpn_protocols(["http/1.1"])
    server = socket.create_server((address, int(port)), backlog=1024)

    def answer(conn):
        try:
            with context.wrap_socket(conn, server_side=True) as tls:
                tls.recv(1)
        except (OSError, ssl.SSLError):
            pass

    while True:
        conn, _ = server.accept()
        threading.Thread(target=answer, args=(conn,), daemon=True).start()


if __name__ == "__main__":
    {"serve": serve, "up": up, "down": down, "site": site}[sys.argv[1]](*sys.argv[2:])

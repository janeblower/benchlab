"""The case matrix and the client/server configuration of every case in each dialect.

A case is one way of carrying traffic between the gateway and the server: a protocol (with its
cipher or variant), a transport, a security layer and optionally a flow or a multiplexer. Every
core gets the same case in its own dialect; a builder returns None where the dialect has no way
to express the case, and the run reports N/A for that core. Whether a core actually accepts an
expressible configuration is probed by the core itself (see stand.Stand.probe).
"""

import fnmatch
import json
import re
from dataclasses import dataclass, field

SERVER = "10.202.2.10"
# The server side of every case listens here; a remote stand's profile may move it.
PORT = 443
SNI = "example.com"
UUID = "b831381d-6324-4d53-ad4f-8cda48b30811"
PASSWORD = "8JCsPssfgS8tiRwiMlhARg"
SHORT_ID = "0123abcd"
SS_KEYS = {
    "2022-blake3-aes-128-gcm": "8JCsPssfgS8tiRwiMlhARg==",
    "2022-blake3-aes-256-gcm": "rRJHq3Wp6bqYrP1oKTJJ2dF8l2kUZz0qkYyLNTzIjKQ=",
    "2022-blake3-chacha20-poly1305": "rRJHq3Wp6bqYrP1oKTJJ2dF8l2kUZz0qkYyLNTzIjKQ=",
}


@dataclass(frozen=True)
class Case:
    proto: str                 # direct socks http shadowsocks vmess trojan vless anytls shadowtls hysteria hysteria2 tuic
    variant: str = ""          # cipher / vmess security
    transport: str = "tcp"     # tcp ws httpupgrade http grpc quic xhttp-<mode>
    security: str = "none"     # none tls reality
    flow: str = ""             # vision
    mux: str = ""              # h2mux smux yamux muxcool
    enc: str = ""              # vlessenc
    ktls: bool = False         # kernel TLS asked for on both sides
    udp: bool = True           # whether a UDP load is meaningful through this case
    tags: tuple = field(default=())

    @property
    def id(self):
        parts = [self.proto + (f"-{self.variant}" if self.variant else ""), self.transport, self.security]
        parts += [p for p in (self.flow, self.enc, self.mux, "ktls" if self.ktls else "") if p]
        return ".".join(parts)

    @property
    def server_port(self):
        return PORT

    @property
    def server_udp(self):
        """The server listens on UDP only (QUIC-based protocols, WireGuard)."""
        return self.proto in ("hysteria", "hysteria2", "tuic", "wireguard") or self.transport == "quic"

    @property
    def serverless(self):
        """Nothing runs on the server: the gateway leaves through direct and the server
        namespace only forwards."""
        return self.proto == "direct"


SS_METHODS = ["aes-128-gcm", "aes-256-gcm", "chacha20-ietf-poly1305",
              "2022-blake3-aes-128-gcm", "2022-blake3-aes-256-gcm", "2022-blake3-chacha20-poly1305"]
VMESS_SECURITY = ["aes-128-gcm", "chacha20-poly1305", "none"]
XHTTP_MODES = ["stream-one", "stream-up", "packet-up"]
MUXES = ["h2mux", "smux", "yamux"]
# Variants whose transport cipher both sides insist on, as janeblower/amneziawg-go feat/aes-gcm
# negotiates it; that build is what `--bin amneziawg-go` has to be for them.
WG_CIPHERS = {"aes128": "aes-gcm-128", "aes256": "aes-gcm-256"}
# AmneziaWG 2.0 parameters with 3.x header protection: what keeps every datagram of a batch one
# length, so the per-packet cost of the obfuscation is what the `wireguard-awg` case measures.
WG_AWG = {"jc": 4, "jmin": 40, "jmax": 70, "s1": 15, "s2": 18, "s3": 20, "s4": 24,
          "h1": "1000-1100", "h2": "2000-2100", "h3": "3000-3100", "h4": "4000-4100",
          "i1": "<b 0xc0ffee><r 16>", "header_protection_key": "5c" * 32}
# The variants that take the cost of `awg` apart: the same without header protection, and with
# content padding, whose transport datagrams vary in length; `mtu1396` is plain WireGuard at the
# MTU the S4 prefix leaves.
WG_AWG_SETS = {"awg": WG_AWG,
               "awg-nohp": {k: v for k, v in WG_AWG.items() if k != "header_protection_key"},
               "awg-pad": {**WG_AWG, "content_padding_addition": "16-64"}}
WG_SHORT_MTU = "mtu1396"

# Which security layers each transport is paired with.
TRANSPORT_SECURITY = {
    "tcp": ["none", "tls", "reality"],
    "ws": ["none", "tls"],
    "httpupgrade": ["none", "tls"],
    "http": ["none", "tls"],
    "grpc": ["none", "tls", "reality"],
    "quic": ["tls"],
    **{f"xhttp-{m}": ["none", "tls", "reality"] for m in XHTTP_MODES},
}


def build_matrix():
    cases = [Case("direct"), Case("socks", udp=True), Case("socks", "v4", udp=False), Case("http", udp=False),
             Case("http", security="tls", udp=False), Case("http", security="tls", udp=False, ktls=True)]
    cases += [Case("shadowsocks", m) for m in SS_METHODS]
    cases += [Case("shadowsocks", "2022-blake3-aes-128-gcm", mux=m) for m in MUXES]
    for transport, securities in TRANSPORT_SECURITY.items():
        for security in securities:
            cases.append(Case("vless", transport=transport, security=security))
            if security != "reality":
                cases.append(Case("vmess", "aes-128-gcm", transport=transport, security=security))
            if security == "tls":
                cases.append(Case("trojan", transport=transport, security="tls"))
    cases += [Case("vmess", s) for s in VMESS_SECURITY if s != "aes-128-gcm"]
    cases += [Case("vless", transport="tcp", security=s, flow="vision") for s in ("tls", "reality")]
    cases += [Case("vless", transport="tcp", security="none", enc="vlessenc"),
              Case("vless", transport="xhttp-packet-up", security="tls", enc="vlessenc")]
    cases += [Case("vless", transport="tcp", security=s, mux=m) for s in ("tls", "reality") for m in MUXES]
    cases += [Case("vless", transport="tcp", security="tls", mux="muxcool")]
    cases += [Case("vless", transport="tcp", security="reality", flow=f, ktls=True) for f in ("", "vision")]
    cases += [Case("trojan", transport="tcp", security="tls", mux=m) for m in MUXES]
    cases += [Case("vmess", "aes-128-gcm", transport="tcp", security="tls", mux=m) for m in MUXES]
    # ShadowTLS carries TCP only: UDP over it needs udp_over_tcp, which not every core has.
    cases += [Case("anytls", security="tls"), Case("shadowtls", "v3", security="tls", udp=False),
              Case("hysteria", transport="quic", security="tls"),
              Case("hysteria2", transport="quic", security="tls"),
              Case("hysteria2", "salamander", transport="quic", security="tls"),
              Case("tuic", transport="quic", security="tls"),
              Case("wireguard", transport="udp")]
    cases += [Case("wireguard", variant, transport="udp") for variant in [*WG_AWG_SETS, WG_SHORT_MTU, *WG_CIPHERS]]
    unique = {}
    for case in cases:
        unique.setdefault(case.id, case)
    return list(unique.values())


MATRIX = build_matrix()


def select(protos=None, transports=None, securities=None, patterns=None, extras=None):
    """Filters the matrix. Each argument is a list; empty or None means any. `extras` picks
    cases with a flow/enc/mux among the given values, or `plain` for cases without any."""
    out = []
    for case in MATRIX:
        if protos and case.proto not in protos:
            continue
        if transports and not any(case.transport == t or case.transport.startswith(t + "-") for t in transports):
            continue
        if securities and case.security not in securities:
            continue
        if extras:
            have = {x for x in (case.flow, case.enc, case.mux, "ktls" if case.ktls else "") if x} or {"plain"}
            if not have & set(extras):
                continue
        if patterns and not any(fnmatch.fnmatch(case.id, p) for p in patterns):
            continue
        out.append(case)
    return out


def sb_tls(case, ctx, server, alpn=None):
    if case.security == "none":
        return None
    if case.security == "reality":
        if server:
            return {"enabled": True, "server_name": SNI,
                    "reality": {"enabled": True, "handshake": {"server": SERVER, "server_port": 8443},
                                "private_key": ctx["reality_private"], "short_id": [SHORT_ID]}}
        return {"enabled": True, "server_name": SNI, "utls": {"enabled": True, "fingerprint": "chrome"},
                "reality": {"enabled": True, "public_key": ctx["reality_public"], "short_id": SHORT_ID}}
    tls = {"enabled": True}
    if server:
        tls.update(certificate_path=ctx["cert"], key_path=ctx["key"])
    else:
        tls.update(server_name=SNI, certificate_path=ctx["ca"])
    if alpn:
        tls["alpn"] = alpn
    return tls


def with_ktls(case, tls, native=False):
    if case.ktls and tls:
        tls.update(ktls={"tx": True, "rx": True}) if native else tls.update(kernel_tx=True, kernel_rx=True)
        if case.security == "tls":
            tls["cipher_suites"] = ["TLS_AES_128_GCM_SHA256"]
    return tls


def sb_transport(case):
    t = case.transport
    if t == "tcp":
        return None
    if t == "ws":
        return {"type": "ws", "path": "/ws", "headers": {"Host": SNI}}
    if t == "httpupgrade":
        return {"type": "httpupgrade", "host": SNI, "path": "/up"}
    if t == "http":
        return {"type": "http", "host": [SNI], "path": "/h2"}
    if t == "grpc":
        return {"type": "grpc", "service_name": "TunService"}
    if t == "quic":
        return {"type": "quic"}
    if t.startswith("xhttp-"):
        # No http_version: h1 without TLS and h2 with it is everyone's default, and tachyon has
        # no such field.
        return {"type": "xhttp", "host": SNI, "path": "/xh", "mode": t[len("xhttp-"):]}
    raise ValueError(t)


# WireGuard: the tunnel's addresses, and what each side routes into it. The server's peer takes
# the clients' own addresses too, for a gateway that routes them into the tunnel itself.
WG_MTU = 1420
WG_CLIENT = "10.203.0.1"
WG_SERVER = "10.203.0.2"
WG_CLIENT_ALLOWED = ["0.0.0.0/0"]
# Where the client's own traffic comes from and goes to, for such a gateway; the remote stand
# sets its own.
CLIENT_NET = "10.202.1.0/24"
TARGET_NET = "203.0.113.0/24"


def wireguard(case, ctx, role):
    """The interface of either side, in sing-box's endpoint fields, with ours' `awg` block for
    the `awg` variant and its `ciphers` for the cipher variants."""
    side = wireguard_side(case, ctx, role)
    if case.variant in WG_CIPHERS:
        side["ciphers"] = [WG_CIPHERS[case.variant]]
    if case.variant in WG_AWG_SETS:
        side["awg"] = dict(WG_AWG_SETS[case.variant])
    if case.variant in WG_AWG_SETS or case.variant == WG_SHORT_MTU:
        # S4 bytes go before every transport message: the datagrams must still fit the link.
        side["mtu"] = WG_MTU - WG_AWG["s4"]
    return side


def wireguard_side(case, ctx, role):
    if role == "server":
        return {"address": [f"{WG_SERVER}/24"], "private_key": ctx["wg_server_private"], "listen_port": case.server_port,
                "mtu": WG_MTU, "peers": [{"public_key": ctx["wg_client_public"],
                                            "allowed_ips": [f"{WG_CLIENT}/32", CLIENT_NET]}]}
    return {"address": [f"{WG_CLIENT}/24"], "private_key": ctx["wg_client_private"], "mtu": WG_MTU,
            "peers": [{"address": SERVER, "port": case.server_port, "public_key": ctx["wg_server_public"],
                       "allowed_ips": WG_CLIENT_ALLOWED}]}


def singbox(case, ctx, role):
    """Returns {"outbounds": [...]} for the client or {"inbounds": [...]} for the server, the
    first outbound being the one traffic leaves through; None if the dialect cannot say it."""
    server = role == "server"
    p = case.proto
    if p == "wireguard":
        if case.variant:
            return None
        return {"endpoints": [{"type": "wireguard", "tag": "proxy-in" if server else "proxy", **wireguard(case, ctx, role)}]}
    base_in = {"tag": "proxy-in", "listen": "0.0.0.0", "listen_port": case.server_port}
    base_out = {"tag": "proxy", "server": SERVER, "server_port": case.server_port}
    if case.mux == "muxcool" and not server:
        return None  # sing-box has no mux.cool client; the server side accepts it from Xray.
    if p in ("socks", "http"):
        if server:
            node = {"type": p, **base_in}
            if p == "http":
                node["users"] = [{"username": "u", "password": "p"}]
        else:
            node = {"type": p, **base_out}
            node.update({"version": "4" if case.variant == "v4" else "5"} if p == "socks"
                        else {"username": "u", "password": "p"})
    elif p == "shadowsocks":
        password = SS_KEYS.get(case.variant, PASSWORD)
        node = ({"type": p, **base_in} if server else {"type": p, **base_out})
        node.update(method=case.variant, password=password)
    elif p == "vmess":
        if server:
            node = {"type": p, **base_in, "users": [{"name": "u", "uuid": UUID, "alterId": 0}]}
        else:
            node = {"type": p, **base_out, "uuid": UUID, "security": case.variant, "alter_id": 0}
    elif p == "trojan":
        if server:
            node = {"type": p, **base_in, "users": [{"name": "u", "password": PASSWORD}]}
        else:
            node = {"type": p, **base_out, "password": PASSWORD}
    elif p == "vless":
        flow = "xtls-rprx-vision" if case.flow == "vision" else ""
        if server:
            node = {"type": p, **base_in, "users": [{"name": "u", "uuid": UUID, "flow": flow}]}
            if case.enc == "vlessenc":
                node["decryption"] = f"mlkem768x25519plus.native.0s.{ctx['enc_private']}"
        else:
            node = {"type": p, **base_out, "uuid": UUID, "flow": flow, "packet_encoding": "xudp"}
            if case.enc == "vlessenc":
                node["encryption"] = f"mlkem768x25519plus.native.1rtt.{ctx['enc_public']}"
    elif p == "anytls":
        if server:
            node = {"type": p, **base_in, "users": [{"name": "u", "password": PASSWORD}]}
        else:
            node = {"type": p, **base_out, "password": PASSWORD}
    elif p == "hysteria":
        speed = {"up_mbps": 10000, "down_mbps": 10000}
        if server:
            node = {"type": p, **base_in, **speed, "users": [{"name": "u", "auth_str": PASSWORD}]}
        else:
            node = {"type": p, **base_out, **speed, "auth_str": PASSWORD}
        node["tls"] = sb_tls(case, ctx, server)
        return {"inbounds" if server else "outbounds": [node]}
    elif p == "hysteria2":
        if server:
            node = {"type": p, **base_in, "users": [{"name": "u", "password": PASSWORD}]}
        else:
            node = {"type": p, **base_out, "password": PASSWORD}
        if case.variant == "salamander":
            node["obfs"] = {"type": "salamander", "password": PASSWORD}
        node["tls"] = sb_tls(case, ctx, server, alpn=["h3"])
        return {"inbounds" if server else "outbounds": [node]}
    elif p == "tuic":
        if server:
            node = {"type": p, **base_in, "users": [{"name": "u", "uuid": UUID, "password": PASSWORD}],
                    "congestion_control": "bbr"}
        else:
            node = {"type": p, **base_out, "uuid": UUID, "password": PASSWORD, "congestion_control": "bbr"}
        node["tls"] = sb_tls(case, ctx, server, alpn=["h3"])
        return {"inbounds" if server else "outbounds": [node]}
    elif p == "shadowtls":
        method = "2022-blake3-aes-128-gcm"
        if server:
            return {"inbounds": [
                {"type": "shadowtls", **base_in, "version": 3, "users": [{"name": "u", "password": PASSWORD}],
                 "handshake": {"server": SERVER, "server_port": 8443}, "strict_mode": True, "detour": "ss-in"},
                {"type": "shadowsocks", "tag": "ss-in", "listen": "127.0.0.1", "listen_port": 8388,
                 "method": method, "password": SS_KEYS[method]}]}
        return {"outbounds": [
            {"type": "shadowsocks", "tag": "proxy", "server": SERVER, "server_port": case.server_port,
             "method": method, "password": SS_KEYS[method], "detour": "stls"},
            {"type": "shadowtls", "tag": "stls", "server": SERVER, "server_port": case.server_port,
             "version": 3, "password": PASSWORD,
             "tls": {"enabled": True, "server_name": SNI, "certificate_path": ctx["ca"],
                     "utls": {"enabled": True, "fingerprint": "chrome"}}}]}
    else:
        raise ValueError(p)

    tls = with_ktls(case, sb_tls(case, ctx, server))
    if tls:
        node["tls"] = tls
    transport = sb_transport(case)
    if transport:
        node["transport"] = transport
    if case.mux in MUXES:
        node["multiplex"] = {"enabled": True} if server else {"enabled": True, "protocol": case.mux}
    return {"inbounds" if server else "outbounds": [node]}


def singbox_config(case, ctx, role, log_level="warn"):
    if case.serverless:
        return None if role == "server" else {
            "log": {"level": log_level},
            "inbounds": [{"type": "tproxy", "tag": "in", "listen": "0.0.0.0", "listen_port": 7895}],
            "outbounds": [{"type": "direct", "tag": "direct"}], "route": {"final": "direct"}}
    part = singbox(case, ctx, role)
    if part is None:
        return None
    endpoints = {"endpoints": part["endpoints"]} if "endpoints" in part else {}
    if role == "server":
        return {"log": {"level": log_level}, "inbounds": part.get("inbounds", []), **endpoints,
                "outbounds": [{"type": "direct", "tag": "direct"}], "route": {"final": "direct"}}
    return {"log": {"level": log_level},
            "inbounds": [{"type": "tproxy", "tag": "in", "listen": "0.0.0.0", "listen_port": 7895}],
            **endpoints, "outbounds": part.get("outbounds", []) + [{"type": "direct", "tag": "direct"}],
            "route": {"final": "proxy"}}


def xr_stream(case, ctx, server):
    t = case.transport
    if t == "quic" or t == "http":
        return False  # Xray removed both transports.
    network = {"tcp": "raw"}.get(t, "xhttp" if t.startswith("xhttp-") else t)
    stream = {"network": network}
    if t == "ws":
        stream["wsSettings"] = {"path": "/ws", "host": SNI}
    elif t == "httpupgrade":
        stream["httpupgradeSettings"] = {"path": "/up", "host": SNI}
    elif t == "grpc":
        stream["grpcSettings"] = {"serviceName": "TunService"}
    elif t.startswith("xhttp-"):
        stream["xhttpSettings"] = {"path": "/xh", "host": SNI, "mode": t[len("xhttp-"):]}
    if case.security == "tls":
        stream["security"] = "tls"
        if server:
            stream["tlsSettings"] = {"certificates": [{"certificateFile": ctx["cert"], "keyFile": ctx["key"]}]}
            if t.startswith("xhttp-") or t == "grpc":
                stream["tlsSettings"]["alpn"] = ["h2", "http/1.1"]
        else:
            stream["tlsSettings"] = {"serverName": SNI,
                                     "certificates": [{"usage": "verify", "certificateFile": ctx["ca"]}]}
            if t.startswith("xhttp-"):
                stream["tlsSettings"]["alpn"] = ["h2"]
    elif case.security == "reality":
        stream["security"] = "reality"
        if server:
            stream["realitySettings"] = {"target": f"{SERVER}:8443", "serverNames": [SNI],
                                         "privateKey": ctx["reality_private"], "shortIds": [SHORT_ID]}
        else:
            stream["realitySettings"] = {"serverName": SNI, "fingerprint": "chrome",
                                         "password": ctx["reality_public"], "shortId": SHORT_ID}
    return stream


def xray(case, ctx, role):
    """Returns the proxy inbound (server) or outbound (client) object, or None."""
    server = role == "server"
    p = case.proto
    if case.mux in MUXES or case.ktls or case.variant == "v4" or p in ("anytls", "shadowtls", "tuic", "hysteria", "wireguard"):
        return None
    if p == "hysteria2" and case.variant:
        return None
    if p == "hysteria2":
        tls = ({"certificates": [{"certificateFile": ctx["cert"], "keyFile": ctx["key"]}], "alpn": ["h3"]}
               if server else
               {"serverName": SNI, "alpn": ["h3"], "certificates": [{"usage": "verify", "certificateFile": ctx["ca"]}]})
        stream = {"network": "hysteria", "security": "tls", "tlsSettings": tls,
                  "hysteriaSettings": {"version": 2} if server else {"version": 2, "auth": PASSWORD}}
        if server:
            return {"tag": "proxy-in", "protocol": "hysteria", "listen": "0.0.0.0", "port": case.server_port,
                    "settings": {"version": 2, "clients": [{"auth": PASSWORD}]}, "streamSettings": stream}
        return {"tag": "proxy", "protocol": "hysteria", "streamSettings": stream,
                "settings": {"version": 2, "address": SERVER, "port": case.server_port}}
    stream = xr_stream(case, ctx, server)
    if stream is False:
        return None
    node = {"tag": "proxy-in" if server else "proxy", "protocol": p}
    if server:
        node.update(listen="0.0.0.0", port=case.server_port)
    target = {"address": SERVER, "port": case.server_port}
    if p == "socks":
        node["settings"] = {"udp": True, "ip": SERVER} if server else {"servers": [target]}
    elif p == "http":
        node["settings"] = ({"accounts": [{"user": "u", "pass": "p"}]} if server
                            else {"servers": [{**target, "users": [{"user": "u", "pass": "p"}]}]})
    elif p == "shadowsocks":
        password = SS_KEYS.get(case.variant, PASSWORD)
        if server:
            node["settings"] = {"method": case.variant, "password": password, "network": "tcp,udp"}
        else:
            node["settings"] = {"servers": [{**target, "method": case.variant, "password": password}]}
    elif p == "vmess":
        if server:
            node["settings"] = {"clients": [{"id": UUID}]}
        else:
            node["settings"] = {"vnext": [{**target, "users": [{"id": UUID, "security": case.variant}]}]}
    elif p == "trojan":
        node["settings"] = ({"clients": [{"password": PASSWORD}]} if server
                            else {"servers": [{**target, "password": PASSWORD}]})
    elif p == "vless":
        flow = "xtls-rprx-vision" if case.flow == "vision" else ""
        if server:
            decryption = f"mlkem768x25519plus.native.0s.{ctx['enc_private']}" if case.enc else "none"
            node["settings"] = {"clients": [{"id": UUID, "flow": flow}], "decryption": decryption}
        else:
            encryption = f"mlkem768x25519plus.native.1rtt.{ctx['enc_public']}" if case.enc else "none"
            node["settings"] = {"vnext": [{**target, "users": [{"id": UUID, "flow": flow,
                                                                "encryption": encryption}]}]}
            if case.mux == "muxcool":
                node["mux"] = {"enabled": True, "concurrency": 8, "xudpConcurrency": 8}
    else:
        return None
    if stream["network"] != "raw" or "security" in stream:
        node["streamSettings"] = stream
    return node


def xray_config(case, ctx, role, log_level="warning"):
    log = {"loglevel": log_level}
    if case.serverless:
        if role == "server":
            return None
        node = {"protocol": "freedom", "tag": "direct", "settings": {"finalRules": [{"action": "allow"}]}}
    else:
        node = xray(case, ctx, role)
    if node is None:
        return None
    if role == "server":
        # Since 26.x freedom blackholes private and reserved targets behind REALITY by default;
        # the stand's target lives in 203.0.113.0/24.
        return {"log": log, "inbounds": [node],
                "outbounds": [{"protocol": "freedom", "tag": "direct",
                               "settings": {"finalRules": [{"action": "allow"}]}}]}
    tproxy = {"tag": "in", "listen": "0.0.0.0", "port": 7895, "protocol": "dokodemo-door",
              "settings": {"network": "tcp,udp", "followRedirect": True},
              "streamSettings": {"sockopt": {"tproxy": "tproxy"}}}
    return {"log": log, "inbounds": [tproxy], "outbounds": [node]}


def nt_tls(case, ctx, server, alpn=None):
    if case.security == "none":
        return None
    if case.security == "reality":
        if server:
            return {"sni": SNI, "reality": {"handshake": {"server": f"{SERVER}:8443"},
                                            "private_key": ctx["reality_private"], "short_id": SHORT_ID}}
        return {"sni": SNI, "utls": {"fingerprint": "chrome"},
                "reality": {"public_key": ctx["reality_public"], "short_id": SHORT_ID}}
    tls = ({"certificate_path": ctx["cert"], "key_path": ctx["key"]} if server
           else {"sni": SNI, "certificate_path": ctx["ca"]})
    if alpn:
        tls["alpn"] = alpn
    return tls


def nt_transport(case):
    t = case.transport
    if t == "tcp":
        return None
    if t == "ws":
        return {"ws": {"path": "/ws", "headers": {"Host": SNI}}}
    if t == "httpupgrade":
        return {"httpupgrade": {"host": SNI, "path": "/up"}}
    if t == "http":
        return {"http": {"host": SNI, "path": "/h2"}}
    if t == "grpc":
        return {"grpc": {"service_name": "TunService"}}
    if t == "quic":
        return {"quic": None}
    if t.startswith("xhttp-"):
        return {"xhttp": {"host": SNI, "path": "/xh", "mode": t[len("xhttp-"):]}}
    raise ValueError(t)


def native(case, ctx, role):
    """Returns {name: node} of the proxy's inbounds (server) or outbounds (client) in our native
    form, the outbound `proxy` being the one traffic leaves through; None if it cannot say it."""
    server = role == "server"
    p = case.proto
    where = {"listen": f"0.0.0.0:{case.server_port}"} if server else {"server": f"{SERVER}:{case.server_port}"}
    name = "proxy-in" if server else "proxy"
    if p == "wireguard":
        side = wireguard(case, ctx, role)
        if server:
            # Peers come from the stand's link, not the default route's: `auto` would drop them.
            side["listen"] = "all"
        return {"endpoints": {name: {"wireguard": side}}}
    if case.mux == "muxcool" and not server:
        return None
    if p == "shadowtls":
        method = "2022-blake3-aes-128-gcm"
        inner = {"method": method, "password": SS_KEYS[method]}
        if server:
            return {name: {"shadowtls": {**where, "version": 3, "users": [{"name": "u", "password": PASSWORD}],
                                         "handshake": {"server": f"{SERVER}:8443"}, "strict_mode": True,
                                         "detour": "ss-in"}},
                    "ss-in": {"shadowsocks": {"listen": "127.0.0.1:8388", **inner}}}
        return {name: {"shadowsocks": {**where, **inner}, "dial": {"detour": "stls"}},
                "stls": {"shadowtls": {**where, "version": 3, "password": PASSWORD,
                                       "tls": {"sni": SNI, "certificate_path": ctx["ca"], "utls": {"fingerprint": "chrome"}}}}}
    user = {"name": "u"}
    alpn = None
    if p == "socks":
        members = {} if server else {"version": "4" if case.variant == "v4" else "5"}
    elif p == "http":
        members = {"users": [{"username": "u", "password": "p"}]} if server else {"username": "u", "password": "p"}
    elif p == "hysteria":
        members = {"up_mbps": 10000, "down_mbps": 10000,
                   **({"users": [{**user, "auth_str": PASSWORD}]} if server else {"auth_str": PASSWORD})}
    elif p == "shadowsocks":
        members = {"method": case.variant, "password": SS_KEYS.get(case.variant, PASSWORD)}
    elif p == "vmess":
        members = {"users": [{**user, "uuid": UUID}]} if server else {"uuid": UUID, "security": case.variant}
    elif p in ("trojan", "anytls", "hysteria2"):
        members = {"users": [{**user, "password": PASSWORD}]} if server else {"password": PASSWORD}
        alpn = ["h3"] if p == "hysteria2" else None
    elif p == "tuic":
        members = ({"users": [{**user, "uuid": UUID, "password": PASSWORD}]} if server
                   else {"uuid": UUID, "password": PASSWORD})
        members["congestion_control"] = "bbr"
        alpn = ["h3"]
    elif p == "vless":
        flow = {"flow": "xtls-rprx-vision"} if case.flow == "vision" else {}
        if server:
            members = {"users": [{**user, "uuid": UUID, **flow}]}
            if case.enc == "vlessenc":
                members["decryption"] = f"mlkem768x25519plus.native.0s.{ctx['enc_private']}"
        else:
            members = {"uuid": UUID, **flow, "packet_encoding": "xudp"}
            if case.enc == "vlessenc":
                members["encryption"] = f"mlkem768x25519plus.native.1rtt.{ctx['enc_public']}"
    else:
        raise ValueError(p)
    if p == "hysteria2" and case.variant == "salamander":
        members["obfs"] = {"salamander": {"password": PASSWORD}}
    node = {p: {**where, **members}}
    tls = with_ktls(case, nt_tls(case, ctx, server, alpn), native=True)
    if tls:
        node[p]["tls"] = tls
    transport = None if p in ("hysteria", "hysteria2", "tuic") else nt_transport(case)
    if transport:
        node[p]["transport"] = transport
    if case.mux in MUXES:
        node[p]["mux"] = None if server else {case.mux: None}
    return {name: node}


def native_config(case, ctx, role, log_level="warn"):
    direct = {"direct": {"direct": None}}
    if case.serverless:
        return None if role == "server" else {
            "log": {"level": log_level}, "inbounds": {"in": {"tproxy": {"listen": "0.0.0.0:7895"}}},
            "outbounds": direct, "route": {"final": {"outbound": "direct"}}}
    part = native(case, ctx, role)
    if part is None:
        return None
    endpoints = part.pop("endpoints", None)
    extra = {"endpoints": endpoints} if endpoints else {}
    if role == "server":
        return {"log": {"level": log_level}, **({"inbounds": part} if part else {}), **extra, "outbounds": direct,
                "route": {"final": {"outbound": "direct"}}}
    return {"log": {"level": log_level}, "inbounds": {"in": {"tproxy": {"listen": "0.0.0.0:7895"}}}, **extra,
            "outbounds": {**part, **direct}, "route": {"final": {"outbound": "proxy"}}}


PLAIN = re.compile(r"[A-Za-z_/][\w./@-]*\Z")
WORDS = {"true", "false", "null", "yes", "no", "on", "off", "y", "n"}


def yaml_text(value, indent=0):
    """Block-style YAML of a JSON-like tree; strings are quoted unless they are plainly words."""
    pad = "  " * indent

    def scalar(v):
        if v is None:
            return ""
        if isinstance(v, bool):
            return "true" if v else "false"
        if isinstance(v, (int, float)):
            return str(v)
        return v if PLAIN.match(v) and v.lower() not in WORDS else json.dumps(v, ensure_ascii=False)

    out = []
    if isinstance(value, dict):
        for key, v in value.items():
            if isinstance(v, (dict, list)) and v:
                out.append(f"{pad}{scalar(key)}:\n{yaml_text(v, indent + 1)}")
            else:
                out.append(f"{pad}{scalar(key)}:{' ' + scalar(v) if v not in (None, {}, []) else ''}\n")
            if indent == 0:
                out.append("\n")
        return "".join(out).rstrip("\n") + "\n" if indent == 0 else "".join(out)
    for item in value:
        if isinstance(item, (dict, list)) and item:
            body = yaml_text(item, indent + 1)
            out.append(f"{pad}- {body[len(pad) + 2:]}")
        else:
            out.append(f"{pad}- {scalar(item)}\n")
    return "".join(out)


def wg_config(case, ctx, role, log_level="warn"):
    """A WireGuard interface of the kernel or wireguard-go, which lab/wgcore.py sets up: the
    gateway routes the client's traffic into it, the server forwards it on."""
    if case.proto != "wireguard" or case.variant:
        return None
    return wg_side(case, ctx, role)


def awg_config(case, ctx, role, log_level="warn"):
    """The same of amneziawg-go, which takes the `awg` parameters too."""
    if case.proto != "wireguard":
        return None
    return wg_side(case, ctx, role)


def awg_kernel_config(case, ctx, role, log_level="warn"):
    """The same of the amneziawg kernel module, which speaks ChaCha20-Poly1305 only."""
    if case.proto != "wireguard" or case.variant in WG_CIPHERS:
        return None
    return wg_side(case, ctx, role)


def wg_side(case, ctx, role):
    routes = [TARGET_NET] if role == "client" else [CLIENT_NET]
    return {"role": role, "routes": routes, **wireguard(case, ctx, role)}


def native_kernel_config(case, ctx, role, log_level="warn"):
    """Ours with its WireGuard endpoints driving the kernel's module."""
    if case.variant in WG_CIPHERS:
        return None  # The kernel modules speak ChaCha20-Poly1305 only.
    cfg = native_config(case, ctx, role, log_level)
    for endpoint in (cfg or {}).get("endpoints", {}).values():
        if "wireguard" in endpoint:
            endpoint["wireguard"]["mode"] = "kernel"
    return cfg


BUILDERS = {"singbox": singbox_config, "xray": xray_config, "native": native_config, "native-kernel": native_kernel_config,
            "wg": wg_config, "awg": awg_config, "awg-kernel": awg_kernel_config}

# Families whose interface lab/wgcore.py runs.
WG_FAMILIES = ("wg", "awg", "awg-kernel")


def config(family, case, ctx, role):
    return BUILDERS[family](case, ctx, role)


def render(family, cfg):
    """The text of a configuration and the suffix of its file."""
    if family in ("native", "native-kernel"):
        return yaml_text(cfg), ".yaml"
    if family in WG_FAMILIES:
        return json.dumps(cfg, indent=2) + "\n", ".json"
    return json.dumps(cfg, indent=2) + "\n", ".json"

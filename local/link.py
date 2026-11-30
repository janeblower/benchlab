"""Sets the GSO and GRO size limits of a link for IPv6 and IPv4 alike, which iproute2 does only
from 6.3 on: the IPv4 limits are what BIG TCP needs over IPv4.

  link.py <device> <bytes>
"""

import os
import socket
import struct
import sys

IFLA_GSO_MAX_SIZE = 41
IFLA_GRO_MAX_SIZE = 58
IFLA_GSO_IPV4_MAX_SIZE = 63
IFLA_GRO_IPV4_MAX_SIZE = 64
RTM_NEWLINK = 16
NLMSG_ERROR = 2
NLM_F_REQUEST = 1
NLM_F_ACK = 4


def main(device, size):
    attrs = b"".join(
        struct.pack("=HHI", 8, kind, int(size))
        for kind in (IFLA_GSO_MAX_SIZE, IFLA_GRO_MAX_SIZE, IFLA_GSO_IPV4_MAX_SIZE, IFLA_GRO_IPV4_MAX_SIZE)
    )
    ifinfomsg = struct.pack("=BxHiII", socket.AF_UNSPEC, 0, socket.if_nametoindex(device), 0, 0)
    body = ifinfomsg + attrs
    header = struct.pack("=IHHII", 16 + len(body), RTM_NEWLINK, NLM_F_REQUEST | NLM_F_ACK, 1, 0)
    with socket.socket(socket.AF_NETLINK, socket.SOCK_RAW, socket.NETLINK_ROUTE) as rtnl:
        rtnl.send(header + body)
        reply = rtnl.recv(4096)
    (kind,) = struct.unpack_from("=H", reply, 4)
    (error,) = struct.unpack_from("=i", reply, 16)
    if kind == NLMSG_ERROR and error:
        sys.exit(f"{device}: {os.strerror(-error)}")


if __name__ == "__main__":
    main(*sys.argv[1:])

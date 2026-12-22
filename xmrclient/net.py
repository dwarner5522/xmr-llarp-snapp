"""Small network helpers: .snode addresses and a DNS A lookup against llarpd's resolver."""

import os
import socket
import struct

B32Z = "ybndrfg8ejkmcpqxot1uwisza345h769"  # LLARP's z-base32 (from llarp_core)


def b32z(data: bytes) -> str:
    bits = val = 0
    out = ""
    for byte in data:
        val = (val << 8) | byte
        bits += 8
        while bits >= 5:
            bits -= 5
            out += B32Z[(val >> bits) & 31]
    if bits:
        out += B32Z[(val << (5 - bits)) & 31]
    return out


def snode_address(pubkey_hex: str) -> str:
    return b32z(bytes.fromhex(pubkey_hex)) + ".snode"


def dns_query(name: str, qid: int) -> bytes:
    q = struct.pack(">HHHHHH", qid, 0x0100, 1, 0, 0, 0)
    for label in name.rstrip(".").split("."):
        q += bytes([len(label)]) + label.encode()
    return q + b"\x00" + struct.pack(">HH", 1, 1)


def _skip_name(msg, i):
    while True:
        n = msg[i]
        if n == 0:
            return i + 1
        if n & 0xC0 == 0xC0:
            return i + 2
        i += 1 + n


def parse_a(msg: bytes, qid: int):
    """The first A record in a DNS answer, or None."""
    if len(msg) < 12:
        return None
    rid, flags, qd, an = struct.unpack(">HHHH", msg[:8])
    if rid != qid or flags & 0x000F:  # rcode
        return None
    i = 12
    for _ in range(qd):
        i = _skip_name(msg, i) + 4
    for _ in range(an):
        i = _skip_name(msg, i)
        rtype, _cls, _ttl, rdlen = struct.unpack(">HHIH", msg[i:i + 10])
        i += 10
        if rtype == 1 and rdlen == 4:
            return socket.inet_ntoa(msg[i:i + 4])
        i += rdlen
    return None


def resolve_a(name, server="127.0.0.1", port=53, timeout=2.0):
    qid = int.from_bytes(os.urandom(2), "big")
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.settimeout(timeout)
        s.sendto(dns_query(name, qid), (server, port))
        try:
            msg, _ = s.recvfrom(1500)
        except OSError:
            return None
    return parse_a(msg, qid)


def split_hostport(s, default_host="127.0.0.1"):
    host, _, port = s.rpartition(":")
    return host or default_host, int(port)

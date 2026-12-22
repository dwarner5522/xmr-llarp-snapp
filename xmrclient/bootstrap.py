"""Bootstrap files: the signed router contacts llarpd starts from.

A client bootstraps from a snode on the ledger, usually the one it uses: the XMR LLARP
Snode page (Router -> Download bootstrap file) gives its self.signed. import_file() checks
that a file is a signed router contact and copies it into the client's config folder, so
the setting keeps working after the download is moved or deleted.

bdecode is copied from xmr-llarp-snode/xmrsnode/llarp_core.py.
"""

import hashlib
from pathlib import Path

from .net import snode_address

MAX_SIZE = 256 * 1024


class BootstrapError(Exception):
    pass


def bdecode(data, i=0):
    """Decode one bencoded value from data at offset i; returns (value, next_i)."""
    c = data[i : i + 1]
    if c == b"i":
        end = data.index(b"e", i)
        return int(data[i + 1 : end]), end + 1
    if c == b"l":
        i += 1
        out = []
        while data[i : i + 1] != b"e":
            v, i = bdecode(data, i)
            out.append(v)
        return out, i + 1
    if c == b"d":
        i += 1
        out = {}
        while data[i : i + 1] != b"e":
            k, i = bdecode(data, i)
            v, i = bdecode(data, i)
            out[k] = v
        return out, i + 1
    if c.isdigit():
        colon = data.index(b":", i)
        n = int(data[i:colon])
        start = colon + 1
        if start + n > len(data):
            raise ValueError("truncated string")
        return data[start : start + n], start + n
    raise ValueError(f"invalid bencode at offset {i}")


def inspect(data: bytes):
    """The .snode addresses of the router contacts in a bootstrap file, or BootstrapError."""
    if not data:
        raise BootstrapError("the file is empty")
    if len(data) > MAX_SIZE:
        raise BootstrapError("the file is too big to be a bootstrap file")
    try:
        value, end = bdecode(data)
    except (ValueError, IndexError, RecursionError):
        raise BootstrapError("not a bootstrap file (it isn't a signed router contact)") from None
    if data[end:].strip():
        raise BootstrapError("not a bootstrap file (trailing data)")
    rcs = value if isinstance(value, list) else [value]
    out = []
    for rc in rcs:
        if not isinstance(rc, dict) or not isinstance(rc.get(b"k"), bytes) or len(rc[b"k"]) != 32 or b"z" not in rc:
            raise BootstrapError("not a bootstrap file (it isn't a signed router contact)")
        out.append(snode_address(rc[b"k"].hex()))
    if not out:
        raise BootstrapError("the bootstrap file lists no routers")
    return out


def import_file(path, home):
    """Check a bootstrap file and copy it to <home>/bootstrap/. Returns (copy, addresses)."""
    path = Path(path).expanduser()
    try:
        data = path.read_bytes()
    except OSError as e:
        raise BootstrapError(f"can't read {path}: {e.strerror or e}") from None
    addresses = inspect(data)
    d = Path(home) / "bootstrap"
    d.mkdir(parents=True, exist_ok=True)
    copy = d / f"{hashlib.sha256(data).hexdigest()[:16]}.signed"
    if not copy.exists():
        tmp = copy.with_suffix(".tmp")
        tmp.write_bytes(data)
        tmp.replace(copy)
    return copy, addresses

"""The server's settings: xmr-llarp-client's, with a few added and other defaults
(<data>/settings.json; <data> is /var/lib/xmr-llarp-snapp, or $XMR_SNAPP_DATA)."""

import os
import re
from pathlib import Path

from xmrclient import settings as base
from xmrclient.net import B32Z
from xmrclient.settings import Settings, SettingsError

ROOT = Path(__file__).resolve().parent.parent


def data_dir():
    return Path(os.environ.get("XMR_SNAPP_DATA") or "/var/lib/xmr-llarp-snapp")


# LLARP keeps each .loki address's descriptor on 4 relays (IntroSetStorageRedundancy), and a
# relay refuses to store one while it knows fewer (llarp/dht/messages/pubintro.cpp)
MIN_SNODES = 4


class PublishError(SettingsError):
    pass


def parse_publish(entry):
    """"80=/srv/www" (a folder), "80=127.0.0.1:8080" (a TCP service) or "22=direct" (a
    program that listens on the tunnel address itself). -> (port, kind, target)"""
    port, sep, target = str(entry).partition("=")
    if not sep or not port.isdigit() or not 1 <= int(port) <= 65535:
        raise PublishError(f"publish {entry!r}: use PORT=/folder, PORT=HOST:PORT or PORT=direct")
    if target == "direct":
        return int(port), "direct", None
    if target.startswith("/"):
        return int(port), "folder", target
    m = re.fullmatch(r"([A-Za-z0-9.-]+):(\d+)", target)
    if m and 1 <= int(m.group(2)) <= 65535:
        return int(port), "tcp", (m.group(1), int(m.group(2)))
    raise PublishError(f"publish {entry!r}: use PORT=/folder, PORT=HOST:PORT or PORT=direct")


def valid_edges(v):
    return isinstance(v, list) and all(re.fullmatch(f"[{B32Z}]{{52}}\\.snode", str(x)) for x in v) and len(set(v)) == len(v)


def valid_publish(entries):
    try:
        ports = [parse_publish(e)[0] for e in entries]
    except PublishError:
        return False
    return len(set(ports)) == len(ports)


# this process only runs the SNApp server, so its settings replace the client's defaults.
# The names and ports differ from the client's and the snode's, so all three can share a host.
for k in ("edge", "relay_listen", "pause_on_battery"):  # leases and laptops: not used here
    base.DEFAULTS.pop(k, None)
base.DEFAULTS.update({
    # the snodes (.snode addresses) whose operators let this server in without a lease
    "edges": [],
    "idle_minutes": 10,  # mine from a visit until there's been no traffic for this long
    "publish": [],  # what the .loki address serves; see parse_publish
    "cpu_percent": 50,  # hard limit on the miner: share of all this server's CPU time
    "mode": "auto",  # fast if the memory is there, else light
    "ifname": "xmrsnapp0",
    "ifaddr": "10.69.0.1/16",
    "dns": "127.0.0.1:5369",
    "miner_api_port": 21561,
    # restart after this long without a way into the network
    "reconnect_minutes": 10,
    "llarpd": os.environ.get("LLARPD") or str(ROOT / "bin" / "llarpd"),
    "miner": os.environ.get("XMR_LLARP_MINER") or str(ROOT / "bin" / "xmr-llarp-miner"),
})
base.VALID.update({
    "mode": lambda v: v in ("auto", "fast", "light"),
    "publish": lambda v: isinstance(v, list) and valid_publish(v),
    "reconnect_minutes": lambda v: isinstance(v, int) and v >= 1,
    "idle_minutes": lambda v: isinstance(v, int) and 1 <= v <= 1440,
    "edges": valid_edges,
    # these end up in llarpd.ini and in the firewall rules
    "ifname": lambda v: isinstance(v, str) and re.fullmatch(r"[a-z][a-z0-9_-]{0,14}", v) is not None,
    "ifaddr": lambda v: isinstance(v, str) and re.fullmatch(r"\d+(\.\d+){3}/\d+", v) is not None,
})
DEFAULTS = base.DEFAULTS


def load(path=None):
    return Settings(path or data_dir() / "settings.json")

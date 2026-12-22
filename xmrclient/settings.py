"""The client's settings (~/.config/xmr-llarp-client/settings.json) and where it keeps
its state."""

import json
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def config_dir():
    return Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "xmr-llarp-client"


DEFAULTS = {
    # the user has agreed that this computer mines while it's connected (never mine without)
    "consent": False,
    # the snode ledger: where the gateways, the edges and the lease parameters come from
    "ledger_rpc": "",
    # LLARP: bootstrap router contacts (.signed files); llarpd's own default if empty
    "bootstrap": [],
    "netid": "",  # "" = the main network
    "edge": "",  # snode pubkey (hex); "" = a random active snode
    "gateway": "",  # snode pubkey (hex); "" = a random gateway
    "gateway_port": 3340,  # the gateway's stratum proxy, on its .snode address
    "hops": 4,
    "ifname": "xmrllarp0",
    "ifaddr": "10.67.0.1/16",
    "dns": "127.0.0.1:5359",  # llarpd's resolver (.snode/.loki names)
    "block_bogons": True,  # False only for private test networks
    # reach the ledger node's own snode at the ledger's LAN address, when the ledger is on
    # your network (a home router often can't loop back to its own public address)
    "lan_snode": True,
    # more snodes to reach at another address: "<snode pubkey hex>=<ip[:port]>"
    "peer_addresses": [],
    # the miner
    "mode": "fast",  # fast (2 GB dataset) or light (256 MB, about 10x slower)
    "threads": 0,  # 0 = let the miner choose
    "cpu_percent": 50,  # share of the CPU's threads to use, 1-100
    "priority": 1,  # miner thread priority, 1 (lowest) to 5
    "huge_pages": True,
    "pause_on_battery": True,
    # local ports
    "relay_listen": "127.0.0.1:3350",
    "miner_api_port": 21560,
    # binaries (built by build.sh)
    "llarpd": str(ROOT / "bin" / "llarpd"),
    "miner": str(ROOT / "bin" / "xmr-llarp-miner"),
}

VALID = {
    "mode": lambda v: v in ("fast", "light"),
    "threads": lambda v: isinstance(v, int) and 0 <= v <= 1024,
    "cpu_percent": lambda v: isinstance(v, int) and 1 <= v <= 100,
    "priority": lambda v: isinstance(v, int) and 1 <= v <= 5,
    "hops": lambda v: isinstance(v, int) and 2 <= v <= 8,
    "gateway_port": lambda v: isinstance(v, int) and 1 <= v <= 65535,
    "miner_api_port": lambda v: isinstance(v, int) and 1 <= v <= 65535,
    "edge": lambda v: v == "" or (len(v) == 64 and all(c in "0123456789abcdef" for c in v)),
    "gateway": lambda v: v == "" or (len(v) == 64 and all(c in "0123456789abcdef" for c in v)),
    "bootstrap": lambda v: isinstance(v, list) and all(isinstance(x, str) for x in v),
    "peer_addresses": lambda v: isinstance(v, list) and all(
        isinstance(x, str) and len(x.split("=", 1)[0]) == 64 and "=" in x for x in v),
}

BOOLS = ("consent", "huge_pages", "pause_on_battery", "block_bogons", "lan_snode")


class SettingsError(Exception):
    pass


# set by the AppImage: where it keeps llarpd and the miner (outside the AppImage, so
# llarpd can keep its network capability)
BIN_ENV = "XMR_LLARP_CLIENT_BIN"


class Settings(dict):
    def __init__(self, path=None):
        super().__init__(DEFAULTS)
        self.path = Path(path) if path else config_dir() / "settings.json"
        try:
            self.update(json.loads(self.path.read_text()))
        except FileNotFoundError:
            pass
        except ValueError as e:
            raise SettingsError(f"{self.path}: {e}") from None
        if os.environ.get(BIN_ENV):
            self["llarpd"] = str(Path(os.environ[BIN_ENV]) / "llarpd")
            self["miner"] = str(Path(os.environ[BIN_ENV]) / "xmr-llarp-miner")

    @property
    def home(self):
        return self.path.parent

    def save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({k: v for k, v in self.items()}, indent=2) + "\n")
        tmp.replace(self.path)

    def set(self, key, value):
        """Set from a string (CLI) or a typed value (GUI), checked."""
        if key not in DEFAULTS:
            raise SettingsError(f"unknown setting {key}")
        if isinstance(value, str):
            default = DEFAULTS[key]
            if key in BOOLS:
                if value.lower() not in ("true", "false", "on", "off", "yes", "no", "1", "0"):
                    raise SettingsError(f"{key} is true or false")
                value = value.lower() in ("true", "on", "yes", "1")
            elif isinstance(default, int):
                try:
                    value = int(value)
                except ValueError:
                    raise SettingsError(f"{key} is a number") from None
            elif isinstance(default, list):
                value = [x for x in value.split(",") if x]
        if key in VALID and not VALID[key](value):
            raise SettingsError(f"bad value for {key}: {value!r}")
        self[key] = value

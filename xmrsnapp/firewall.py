"""The tunnel's own packet filter.

llarpd hands every packet for the .loki address to the tunnel interface, so anything
listening on 0.0.0.0 (SSH, databases, the hosting panel) would be open to everyone who has
the address, and a cloud provider's firewall can't see it. This nftables table drops
whatever isn't published, and counts what visitors send to the ports that are. It matches the interface by name, so it's in place before llarpd
creates the interface, and the service doesn't start without it."""

import json
import shutil
import subprocess

TABLE = "xmr_llarp_snapp"


class FirewallError(RuntimeError):
    pass


def ruleset(ifname, ports):
    rules = [f'iifname != "{ifname}" accept']
    if ports:  # before "established", so that a visitor's every packet counts
        rules.append("tcp dport { " + ", ".join(str(p) for p in sorted(ports)) + " } counter name visits accept")
    rules += ["ct state established,related accept", "drop"]
    body = "\n    ".join(rules)
    # one transaction: there's no moment without the filter while it's being replaced
    return f"""table inet {TABLE} {{}}
delete table inet {TABLE}
table inet {TABLE} {{
  counter visits {{}}
  chain input {{
    type filter hook input priority -10; policy accept;
    {body}
  }}
  chain forward {{
    type filter hook forward priority -10; policy accept;
    iifname "{ifname}" drop
  }}
}}
"""


def _nft(text, *args):
    nft = shutil.which("nft", path="/usr/sbin:/sbin:/usr/bin:/bin")
    if not nft:
        raise FirewallError("nftables isn't installed (apt install nftables): the server won't start without "
                            "its filter, because every open port would be reachable at the .loki address")
    p = subprocess.run([nft, *(args or ("-f", "-"))], input=text, capture_output=True, text=True)
    if p.returncode:
        raise FirewallError(f"can't set up the tunnel's packet filter: {p.stderr.strip()[:300]}")
    return p.stdout


def apply(ifname, ports):
    _nft(ruleset(ifname, ports))


def visits():
    """Packets visitors have sent to published ports since the last apply()."""
    for x in json.loads(_nft("", "-j", "list", "counter", "inet", TABLE, "visits"))["nftables"]:
        if "counter" in x:
            return int(x["counter"]["packets"])
    raise FirewallError("the visit counter is gone")


def remove():
    _nft(f"table inet {TABLE} {{}}\ndelete table inet {TABLE}\n")

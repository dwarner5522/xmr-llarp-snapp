"""Reading the snode ledger (CometBFT RPC): the lease parameters, the gateways and the
snodes a client can use. CometRpc is copied from xmr-llarp-snode/xmrsnode/ledger.py."""

import base64
import ipaddress
import json
import random
import socket
import urllib.parse
import urllib.error
import urllib.request


class LedgerError(Exception):
    pass


class CometRpc:
    def __init__(self, url, timeout=10):
        url = url.strip().rstrip("/")
        # "192.168.1.88:26667" is what people type; CometBFT's RPC is plain HTTP
        self.url = url if "://" in url else "http://" + url
        self.timeout = timeout

    def call(self, method, **params):
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
        req = urllib.request.Request(self.url, body, {"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                reply = json.loads(resp.read())
        except (urllib.error.URLError, OSError) as e:
            raise LedgerError(f"can't reach the ledger at {self.url}: {getattr(e, 'reason', e)}") from None
        except ValueError:
            raise LedgerError(f"{self.url}: not a CometBFT RPC") from None
        if reply.get("error"):
            err = reply["error"]
            raise LedgerError(f"{method}: {err.get('message')} {err.get('data', '')}".strip())
        return reply["result"]

    def query(self, path):
        """An llarp-ledgerd query, decoded, or None if it isn't there."""
        res = self.call("abci_query", path=path)["response"]
        if res.get("code", 0) != 0:
            return None
        return json.loads(base64.b64decode(res.get("value") or b"") or b"null")


def leases_view(rpc_url):
    """The ledger's /leases answer: chain, parameters and the active snodes."""
    q = CometRpc(rpc_url).query("/leases")
    if not q or not q.get("snodes"):
        raise LedgerError("the ledger lists no active snodes")
    return q


def choose(view, edge="", gateway="", rnd=random):
    """Pick the edge (any active snode) and the gateway (an active snode with a lease
    key). A setting wins if it names an active snode."""
    active = [s["snode"] for s in view["snodes"]]
    gateways = [s["snode"] for s in view["snodes"] if s.get("lease_key")]
    if gateway:
        if gateway not in gateways:
            raise LedgerError(f"the gateway setting {gateway[:12]}… isn't an active gateway on the ledger")
    elif not gateways:
        raise LedgerError("the ledger has no mining gateways yet")
    else:
        gateway = rnd.choice(gateways)
    if edge:
        if edge not in active:
            raise LedgerError(f"the edge setting {edge[:12]}… isn't an active snode on the ledger")
    else:
        edge = rnd.choice(active)
    return edge, gateway


def lan_snode(rpc_url, view):
    """When the ledger node is on a private (LAN) address, the snode running it is on that
    host too: a ledger node's validator key is its snode's key. Returns (pubkey, ip) if that
    snode is active, else None. Lets a client on the same network reach the snode there,
    since home routers often can't loop back to their own public address."""
    rpc = CometRpc(rpc_url)
    host = urllib.parse.urlsplit(rpc.url).hostname or ""
    try:
        ip = ipaddress.ip_address(socket.gethostbyname(host))
    except (OSError, ValueError):
        return None
    if not ip.is_private or ip.is_loopback or ip.is_link_local:
        return None
    try:
        key = rpc.call("status")["validator_info"]["pub_key"]["value"]
        pubkey = base64.b64decode(key).hex()
    except (LedgerError, KeyError, TypeError, ValueError):
        return None
    if pubkey not in {s["snode"] for s in view["snodes"]}:
        return None
    return pubkey, str(ip)

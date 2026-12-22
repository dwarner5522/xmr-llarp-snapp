"""The SNApp server: keeps a .loki address online, and mines while it has visitors.

  packet filter -> router, with a kept identity and .loki address -> publish the services
  every 2 s: visitors' packets counted? mine; none for idle_minutes? pause the miner

Being reachable doesn't depend on mining: the operators of the snodes in "edges" let this
server's identity in without an access lease (llarpd's lease-exempt). So nothing the miner,
its gateway or the ledger node does can take the address offline. On a failure of the router
the process exits with status 1 and systemd starts it again."""

import asyncio
import os
import random
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

from xmrclient.client import Supervisor, read_json, write_json
from xmrclient.ledger import LedgerError, choose, lan_snode, leases_view
from xmrclient.net import _skip_name, dns_query, resolve_a, snode_address, split_hostport
from xmrclient.router import Router, router_ini

from . import cpu, firewall
from .publish import Publisher
from .settings import MIN_SNODES, SettingsError, load, parse_publish

LOG_LIMIT = 20 * 1024 * 1024
PROBE_SECONDS = 30  # between checks that the network lets us through
ONLINE_SECONDS = 90  # a check counts for this long
GATEWAY_SECONDS = 90  # to reach a gateway, or stay disconnected from it, before trying another
CNAME = 5


def rotate(path, limit=LOG_LIMIT):
    """Keep one old copy of a log that's open for appending. True if it was rotated."""
    path = Path(path)
    try:
        if path.stat().st_size <= limit:
            return False
        path.with_suffix(path.suffix + ".1").write_bytes(path.read_bytes())
        os.truncate(path, 0)
        return True
    except OSError:
        return False


def parse_cname(msg, qid):
    """The first CNAME in a DNS answer, or None."""
    try:
        if int.from_bytes(msg[:2], "big") != qid or msg[3] & 0x0F or not int.from_bytes(msg[6:8], "big"):
            return None
        i = 12
        for _ in range(int.from_bytes(msg[4:6], "big")):
            i = _skip_name(msg, i) + 4
        i = _skip_name(msg, i)
        if int.from_bytes(msg[i:i + 2], "big") != CNAME:
            return None
        i += 10
        labels = []
        while msg[i]:
            if msg[i] & 0xC0:  # a pointer: carry on from there
                i = int.from_bytes(msg[i:i + 2], "big") & 0x3FFF
                if len(labels) > 10:
                    return None
                continue
            labels.append(msg[i + 1:i + 1 + msg[i]].decode("ascii"))
            i += 1 + msg[i]
            if len(labels) > 10:
                return None
        return ".".join(labels)
    except (IndexError, UnicodeDecodeError):
        return None


def own_address(server, port, timeout=2.0):
    """This server's .loki address: llarpd answers it as localhost.loki's CNAME."""
    qid = int.from_bytes(os.urandom(2), "big")
    q = dns_query("localhost.loki", qid)[:-4] + bytes([0, CNAME, 0, 1])
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.settimeout(timeout)
        try:
            s.sendto(q, (server, port))
            return parse_cname(s.recvfrom(1500)[0], qid)
        except OSError:
            return None


def server_id(home):
    """The identity (hex) snode operators let in, or None before the router's first start."""
    try:
        data = (Path(home) / "identity.key").read_bytes()
    except OSError:
        return None
    data = data[3:] if data.startswith(b"64:") else data
    return data[32:].hex() if len(data) == 64 else None  # seed || pubkey


def snapp_ini(settings, data_dir, edges, peers, home):
    """The client's llarpd.ini, but let in by its identity instead of by leases, and with a
    kept address that's published on the network."""
    ini = router_ini(settings, data_dir, "00" * 32, "", None, peers)
    lines = [x for x in ini.splitlines() if not x.startswith("lease-")]
    at = lines.index("[network]") + 1
    lines[at:at] = [f"keyfile={home}/snapp.key", "reachable=true", f"identity-key={home}/identity.key",
                    *(f"exempt-edge={e}" for e in edges)]
    return "\n".join(lines) + "\n"


class SnappRouter(Router):
    def start(self, edges, peers=None):
        self.dir.mkdir(parents=True, exist_ok=True)
        ini = self.dir / "llarpd.ini"
        ini.write_text(snapp_ini(self.s, self.dir, edges, peers, self.dir.parent))
        with open(self.log_path, "ab") as log:
            self._log_pos = self.log_path.stat().st_size
            self.proc = subprocess.Popen([self.s["llarpd"], str(ini)], stdin=subprocess.DEVNULL, stdout=log,
                                         stderr=subprocess.STDOUT, cwd=self.dir)
        time.sleep(1)
        if self.proc.poll() is not None:
            raise RuntimeError(f"llarpd exited at start; see {self.log_path}" + self._hint())

    def poll_log(self):
        super().poll_log()
        if rotate(self.log_path):
            self._log_pos = 0


class SnappServer(Supervisor):
    def __init__(self, settings):
        settings["mode"] = cpu.pick_mode(settings["mode"])
        if not settings["threads"]:
            settings["threads"] = cpu.threads_for(settings["cpu_percent"])
        super().__init__(settings)
        self.router = SnappRouter(settings, self.home)
        self.miner = cpu.CappedMiner(settings, self.home / "miner.log")
        self.lease_dir = self.home  # the client's; there are no leases here
        self.tunnel_ip = settings["ifaddr"].split("/")[0]
        self.publisher = Publisher(self.tunnel_ip, lambda m: self.log(f"publish: {m}"))
        self.settings_mtime = None
        self.address = None
        self.view = None  # the ledger's snodes and gateways, as last read
        self.view_at = 0
        self.probe = None
        self.online_at = 0  # when the network last let us through
        self.good_at = time.time()  # the same, or our start: for the watchdog
        self.packets = 0  # visitors' packets at the last look
        self.visit_at = None
        self.gateway_since = 0  # trying to reach (or stay connected to) this gateway since

    # ---- the address: router, filter, published services

    async def _read_ledger(self):
        """The last answer is kept on disk: a ledger node that's down can't stop the server."""
        self.view_at = time.time()
        cache = self.home / "ledger.json"
        try:
            self.view = await asyncio.to_thread(leases_view, self.s["ledger_rpc"])
            write_json(cache, self.view)
        except LedgerError as e:
            self.log(f"ledger: {e}")
            self.view = self.view or read_json(cache)

    @property
    def snodes(self):
        return len(self.view["snodes"]) if self.view else None

    async def _start(self):
        s = self.s
        self.log(f"while there are visitors, mining on {s['threads']} thread(s), at most {s['cpu_percent']} % of "
                 f"{cpu.cpus()} CPU(s), {s['mode']} mode; pausing after {s['idle_minutes']} min without traffic")
        await self._apply_publish(listen=False)  # the filter is up before the tunnel exists
        await self._read_ledger()
        if self.view and self.snodes < MIN_SNODES:
            self.log(f"the ledger has {self.snodes} active snodes; .loki addresses need at least {MIN_SNODES}")
        peers = dict(x.split("=", 1) for x in s["peer_addresses"])
        if s["lan_snode"] and self.view:
            lan = await asyncio.to_thread(lan_snode, s["ledger_rpc"], self.view)
            if lan:
                peers.setdefault(*lan)
        self._set("starting the router")
        # in a new order each time: if one edge has stopped letting us in, a restart gets past it
        edges = random.sample(s["edges"], len(s["edges"]))
        await asyncio.to_thread(self.router.start, edges, peers)
        self.log(f"this server's ID, for the snodes that let it in: {server_id(self.home)}")
        for _ in range(60):  # the tunnel's address has to exist before anything can listen on it
            if self.stopping.is_set() or self._tunnel_up():
                break
            await asyncio.sleep(0.5)
        self.settings_mtime = None
        await self._apply_publish()
        self._set("connecting")

    def _tunnel_up(self):
        with socket.socket() as x:
            try:
                x.bind((self.tunnel_ip, 0))
                return True
            except OSError:
                return False

    async def _apply_publish(self, listen=True):
        """Publish what settings.json says; picks up `xmr-snapp publish` without a restart."""
        try:
            mtime = self.s.path.stat().st_mtime_ns
            if mtime == self.settings_mtime:
                return
            self.settings_mtime = mtime
            entries = [parse_publish(e) for e in load(self.s.path)["publish"]]
        except (OSError, SettingsError) as e:
            self.log(f"settings: {e}")
            return
        await asyncio.to_thread(firewall.apply, self.s["ifname"], [e[0] for e in entries])
        if listen:
            await self.publisher.update(entries)

    async def _tick(self):
        if not self.router.running():
            raise RuntimeError(f"llarpd stopped; see {self.router.log_path}")
        self.router.poll_log()
        await self._apply_publish()
        if not self.address:
            self.address = await asyncio.to_thread(own_address, *split_hostport(self.s["dns"]))
            if self.address:
                (self.home / "address").write_text(self.address + "\n")
                self.log(f"this SNApp's address: {self.address}")
        if time.time() - self.view_at > (300 if self.view else 30):
            await self._read_ledger()
        if self.probe is None or self.probe.done():
            self.probe = asyncio.create_task(self._probe())
        await self._count_visits()
        stats = await self._mine()
        self.state = "online" if self.online() else "connecting"
        rotate(self.miner.log_path)
        self._write_status(stats)
        self._watchdog()

    async def _probe(self):
        """Can we build paths into the network? Asks for the way to another snode, which the
        edge refuses to a client it neither has a lease from nor lets in without one."""
        names = [snode_address(x["snode"]) for x in (self.view or {}).get("snodes", [])] or list(self.s["edges"])
        random.shuffle(names)
        names.sort(key=lambda n: n in self.s["edges"])  # a path can't end at the edge it starts from
        host, port = split_hostport(self.s["dns"])
        for name in names[:4]:
            if await asyncio.to_thread(resolve_a, name, host, port):
                self.online_at = self.good_at = time.time()
                break
        await asyncio.sleep(PROBE_SECONDS if self.online() else 3)

    def online(self):
        return time.time() - self.online_at < ONLINE_SECONDS

    def _watchdog(self):
        """Start over, with the edges in another order, after a long time without access."""
        if self.view and time.time() - self.good_at > self.s["reconnect_minutes"] * 60:
            raise RuntimeError(f"no way into the network for {self.s['reconnect_minutes']} minutes: do the snodes "
                               "in `edges` still let this server's ID in? Starting over")

    # ---- mining, only around visits

    async def _count_visits(self):
        n = await asyncio.to_thread(firewall.visits)
        if n and n != self.packets:
            if not self.wanted():
                self.log("a visitor: mining")
            self.visit_at = time.time()
        self.packets = n  # back to 0 whenever the filter is replaced

    def wanted(self):
        return self.visit_at is not None and time.time() - self.visit_at < self.s["idle_minutes"] * 60

    async def _mine(self):
        """Runs or pauses the miner. Its problems are reported, but never stop the server."""
        now = time.time()
        if not self.wanted():
            if self.miner.proc:
                self.log(f"no traffic for {self.s['idle_minutes']} min: pausing the miner")
                await asyncio.to_thread(self.miner.stop)
            self.gateway = self.problem = None
            self.miner_failures = self.miner_retry_at = 0
            return None
        if self.miner.running():
            stats = await asyncio.to_thread(self.miner.stats)
            if (stats or {}).get("starting") or (stats or {}).get("connected"):
                self.gateway_since = now
                if now - self.miner.started > 60:
                    self.miner_failures, self.problem = 0, None
            elif now - self.gateway_since > GATEWAY_SECONDS:
                self.log(f"the miner lost gateway {snode_address(self.gateway)}: trying another")
                await asyncio.to_thread(self.miner.stop)
                self.gateway = None
            return stats
        if self.miner.proc is not None:
            # it exited: back off (2, 4, ... 60 s) so a broken miner doesn't spin
            self.miner_failures += 1
            self.miner_retry_at = now + min(60, 2 ** self.miner_failures)
            self.problem = f"the miner exited: {self.miner.last_error() or 'see ' + str(self.miner.log_path)}"
            self.log(self.problem)
            await asyncio.to_thread(self.miner.stop)  # also ends its governor
        if now < self.miner_retry_at:
            return None
        if self.gateway is None or now - self.gateway_since > GATEWAY_SECONDS:
            try:
                if not self.view:
                    raise LedgerError("the ledger can't be read, so there's no gateway to mine through")
                self.gateway = choose(self.view, "", self.s["gateway"])[1]
                self.gateway_since = now
            except LedgerError as e:
                self.problem, self.miner_retry_at = str(e), now + 30
                return None
        ip = await asyncio.to_thread(resolve_a, snode_address(self.gateway), *split_hostport(self.s["dns"]))
        if ip:
            self.log(f"starting the miner, through gateway {snode_address(self.gateway)}")
            self.gateway_since = now
            self.miner.start(f"{ip}:{self.s['gateway_port']}")
        return None

    def _write_status(self, miner_stats=None):
        now = time.time()
        wanted = self.wanted()
        write_json(self.home / "status.json", {
            "updated": int(now),
            "state": self.state,
            "problem": self.problem,
            "online": self.router.running() and self.online(),
            "id": server_id(self.home),
            "address": self.address,
            "snodes": self.snodes,
            "min_snodes": MIN_SNODES,
            "edges": self.s["edges"],
            "gateway": self.gateway and snode_address(self.gateway),
            "miner": {"running": self.miner.running(), "wanted": wanted, "mode": self.s["mode"],
                      "idle_minutes": self.s["idle_minutes"], "last_visit": self.visit_at and int(self.visit_at),
                      "pauses_in": max(0, round(self.visit_at + self.s["idle_minutes"] * 60 - now)) if wanted else None,
                      **(miner_stats or {})},
            "cpu": {"cpus": cpu.cpus(), "percent": self.s["cpu_percent"], "threads": self.s["threads"]},
            "published": [{"port": p, "kind": k, "target": ":".join(map(str, x)) if k == "tcp" else x}
                          for p, (k, x, _) in sorted(self.publisher.active.items())],
            "publish_errors": {str(p): e for p, e in self.publisher.errors.items()},
        })

    async def run(self):
        try:
            await super().run()  # reports failures (RuntimeError, OSError, LedgerError) as "failed"
        finally:
            if self.probe:
                self.probe.cancel()
            await self.publisher.close()
            try:
                firewall.remove()  # the tunnel is gone by now
            except firewall.FirewallError:
                pass
        return 1 if self.state == "failed" else 0


def check_ready(s):
    if not s["consent"] or not s["ledger_rpc"] or not s["bootstrap"]:
        raise SettingsError("not set up yet: run `sudo xmr-snapp setup`")
    for b in s["bootstrap"]:
        if not Path(b).is_file():
            raise SettingsError(f"the bootstrap file {b} is gone: run `sudo xmr-snapp setup` again")
    if not s["edges"]:
        raise SettingsError("no snode to let this server in: run `sudo xmr-snapp setup --edge NAME.snode`")
    for key in ("llarpd", "miner"):
        if not Path(s[key]).is_file():
            raise SettingsError(f"{s[key]} is missing")
    if b"exempt-edge" not in Path(s["llarpd"]).read_bytes():
        raise SettingsError(f"{s['llarpd']} is too old: it needs xmr-llarp-snode's 0006-lease-exempt patch")


def main():
    """`xmr-snapp run`: the service itself, in the foreground."""
    os.umask(0o077)  # the address's private key is in this folder
    try:
        s = load()
        check_ready(s)
    except SettingsError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    signal.signal(signal.SIGPIPE, signal.SIG_IGN)
    return asyncio.run(SnappServer(s).run())


if __name__ == "__main__":
    sys.exit(main())

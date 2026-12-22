"""The client's supervisor: one process that keeps the router, the lease relay and the
miner going, and writes status.json for the CLI and the window.

  start: ledger (/leases) -> pick an edge and a gateway -> llarpd (lease-edge) ->
         resolve the gateway's .snode name -> lease relay -> miner -> leases flow ->
         the edge accepts them -> full access
  every 2 s: mine unless paused (by the user, or on battery); write status.json

Access lasts only while the miner hashes: the gateway issues a lease each period while
the pseudo-shares keep coming, and when they stop the last lease runs out within one
lease period and the edge drops the client's paths."""

import asyncio
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

from . import leaseclient
from .ledger import LedgerError, choose, lan_snode, leases_view
from .miner import Miner
from .net import resolve_a, snode_address, split_hostport
from .power import on_battery
from .router import Router, has_net_caps
from .settings import ROOT, Settings

TICK = 2
REACH_SECONDS = 120  # to reach the gateway before restarting the router
REACH_TRIES = 3
CONSENT_TEXT = (
    "XMR LLARP access is paid for by mining. While you're connected, this computer mines "
    "Monero (RandomX) for the network's service nodes, using the CPU share you set. "
    "Mining uses power and makes the computer warmer. When mining stops, for any reason, "
    "access ends within a couple of minutes.")


class ClientError(Exception):
    pass


def read_json(path, default=None):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return default


def write_json(path, data):
    path = Path(path)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2))
    tmp.replace(path)


# ---------------------------------------------------------------- control (CLI and GUI)


class Control:
    """Starts and stops the supervisor, and reads what it reports."""

    def __init__(self, settings=None):
        self.s = settings or Settings()
        self.home = self.s.home

    @property
    def pid_file(self):
        return self.home / "supervisor.pid"

    def pid(self):
        try:
            pid = int(self.pid_file.read_text())
            os.kill(pid, 0)
            if b"xmrclient" not in Path(f"/proc/{pid}/cmdline").read_bytes():
                return None
            return pid
        except (OSError, ValueError):
            return None

    def check_ready(self):
        s = self.s
        if not s["consent"]:
            raise ClientError("mining hasn't been agreed to yet: run `xmr-llarp-client consent` (or use the window)")
        if not s["ledger_rpc"]:
            raise ClientError("set ledger_rpc first: `xmr-llarp-client config ledger_rpc http://<ledger node>:26667`")
        if not s["bootstrap"]:
            raise ClientError("choose a bootstrap file first, so the router can find the network: download it from "
                              "your snode's page (Router → Download bootstrap file), then pick it under Settings → "
                              "Bootstrap file, or run `xmr-llarp-client config bootstrap <file>`")
        for b in s["bootstrap"]:
            if not Path(b).is_file():
                raise ClientError(f"the bootstrap file {b} is gone: choose it again")
        for key in ("llarpd", "miner"):
            if not Path(s[key]).is_file():
                raise ClientError(f"{s[key]} isn't built: run ./build.sh")
        if os.geteuid() != 0 and not has_net_caps(s["llarpd"]):
            raise ClientError("llarpd may not create its network interface yet. Allow it once (the window has "
                              f"a button): sudo setcap cap_net_admin,cap_net_bind_service=+ep {s['llarpd']}")

    def start(self):
        if self.pid():
            return
        self.check_ready()
        self.home.mkdir(parents=True, exist_ok=True)
        self.set_paused(False)
        env = {**os.environ, "PYTHONPATH": str(ROOT)}
        log = open(self.home / "client.log", "ab")
        subprocess.Popen([sys.executable, "-m", "xmrclient.client", "run", "--settings", str(self.s.path)],
                         cwd=ROOT, env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                         start_new_session=True)
        log.close()
        for _ in range(50):
            time.sleep(0.1)
            if self.pid():
                return
        raise ClientError(f"the client didn't start; see {self.home / 'client.log'}")

    def stop(self):
        pid = self.pid()
        if not pid:
            return
        os.kill(pid, signal.SIGTERM)
        for _ in range(300):
            time.sleep(0.1)
            if not self.pid():
                return
        os.kill(pid, signal.SIGKILL)

    def set_paused(self, paused):
        self.home.mkdir(parents=True, exist_ok=True)
        write_json(self.home / "control.json", {"paused": bool(paused)})

    def status(self):
        st = read_json(self.home / "status.json", {}) or {}
        if not self.pid():
            # after it stops, only a failure is worth showing
            st = {"state": "failed", "problem": st.get("problem")} if st.get("state") == "failed" else {}
        st["running"] = bool(self.pid())
        if st["running"] and st.get("lease", {}).get("expiry"):
            st["lease"]["seconds_left"] = max(0, st["lease"]["expiry"] - int(time.time()))
        return st


# ---------------------------------------------------------------- the supervisor


class Supervisor:
    def __init__(self, settings):
        self.s = settings
        self.home = settings.home
        self.lease_dir = self.home / "lease"
        self.router = Router(settings, self.home)
        self.miner = Miner(settings, self.home / "miner.log")
        self.relay = None
        self.relay_server = None
        self.state = "starting"
        self.problem = None
        self.relay_note = None
        self.edge = self.gateway = self.gateway_ip = None
        self.lease_seconds = None
        self.miner_failures = 0
        self.miner_retry_at = 0
        self.stopping = asyncio.Event()

    def log(self, m):
        print(time.strftime("%Y-%m-%d %H:%M:%S ") + m, flush=True)

    def relay_log(self, m):
        self.log(f"lease relay: {m}")
        if m.startswith("no lease yet") or "signature is bad" in m or m.startswith("ledger:"):
            self.relay_note = m
        elif m.startswith("lease "):
            self.relay_note = None

    async def run(self):
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, self.stopping.set)
        (self.home / "supervisor.pid").write_text(str(os.getpid()))
        self.lease_dir.mkdir(parents=True, exist_ok=True)
        try:
            await self._start()
            while not self.stopping.is_set():
                await self._tick()
                try:
                    await asyncio.wait_for(self.stopping.wait(), TICK)
                except asyncio.TimeoutError:
                    pass
        except (LedgerError, RuntimeError, OSError) as e:
            self.problem = str(e)
            self.state = "failed"
            self.log(f"stopped: {e}")
            self._write_status()
        finally:
            self.miner.stop()
            if self.relay_server:
                self.relay_server.close()
            self.router.stop()
            if self.state != "failed":
                self.state = "stopped"
                self._write_status()
            (self.home / "supervisor.pid").unlink(missing_ok=True)

    async def _start(self):
        s = self.s
        self._set("choosing an edge and a gateway from the ledger")
        view = await asyncio.to_thread(leases_view, s["ledger_rpc"])
        self.lease_seconds = int(view["lease_seconds"])
        self.edge, self.gateway = choose(view, s["edge"], s["gateway"])
        self.log(f"edge {snode_address(self.edge)}, gateway {snode_address(self.gateway)}")
        peers = dict(x.split("=", 1) for x in s["peer_addresses"])
        if s["lan_snode"]:
            lan = await asyncio.to_thread(lan_snode, s["ledger_rpc"], view)
            if lan and lan[0] not in peers:
                peers[lan[0]] = lan[1]
                self.log(f"{snode_address(lan[0])} runs the ledger node on your network: reaching it at {lan[1]}")

        # a lease from an earlier run is no use: this run's edge hasn't seen it
        (self.lease_dir / "lease.json").unlink(missing_ok=True)
        self._set("starting the router")
        await asyncio.to_thread(self.router.start, self.edge, self.lease_dir / "lease.json", self.gateway, peers)

        self._set("reaching the gateway")
        host, port = split_hostport(s["dns"])
        name = snode_address(self.gateway)
        tries, end = 1, time.time() + REACH_SECONDS
        while not self.stopping.is_set():
            self.gateway_ip = await asyncio.to_thread(resolve_a, name, host, port)
            if self.gateway_ip:
                break
            if not self.router.running():
                raise RuntimeError(f"llarpd stopped; see {self.router.log_path}")
            if time.time() > end:
                if tries >= REACH_TRIES:
                    raise RuntimeError(f"can't reach the gateway over LLARP after {tries} tries "
                                       f"(its name doesn't resolve); see {self.router.log_path}")
                # LLARP's link handshakes sometimes stall; a fresh router usually gets through
                tries += 1
                self._set(f"reaching the gateway (restarting the router, try {tries} of {REACH_TRIES})")
                await asyncio.to_thread(self.router.stop)
                await asyncio.to_thread(self.router.start, self.edge, self.lease_dir / "lease.json", self.gateway, peers)
                end = time.time() + REACH_SECONDS
            self._write_status()
            await asyncio.sleep(2)
        if self.stopping.is_set():
            return
        self.log(f"gateway reachable at {self.gateway_ip}")

        self.relay = leaseclient.LeaseRelay((self.gateway_ip, s["gateway_port"]), self.gateway,
                                            leaseclient.LedgerView(s["ledger_rpc"], self.gateway),
                                            self.lease_dir, log=self.relay_log)
        rh, rp = split_hostport(s["relay_listen"])
        self.relay_server = await asyncio.start_server(self.relay.handle, rh, rp, limit=64 * 1024)
        self._set("mining")

    def _set(self, state):
        self.state = state
        self.log(state)
        self._write_status()

    def pause_reason(self):
        if (read_json(self.home / "control.json", {}) or {}).get("paused"):
            return "paused by you"
        if self.s["pause_on_battery"] and on_battery():
            return "paused: on battery"
        return None

    async def _tick(self):
        if not self.router.running():
            raise RuntimeError(f"llarpd stopped; see {self.router.log_path}")
        self.router.poll_log()
        reason = self.pause_reason()
        if reason:
            if self.miner.running():
                self.log(f"stopping the miner ({reason})")
                self.miner.stop()
            self.state = reason
        else:
            if not self.miner.running():
                now = time.time()
                if self.miner.proc is not None:
                    # it exited: back off (2, 4, ... 60 s) so a broken miner doesn't spin
                    self.miner_failures += 1
                    self.miner_retry_at = now + min(60, 2 ** self.miner_failures)
                    self.problem = f"the miner exited: {self.miner.last_error() or 'see ' + str(self.miner.log_path)}"
                    self.log(self.problem + f"; restarting in {self.miner_retry_at - now:.0f} s")
                    self.miner.proc = None
                if now >= self.miner_retry_at:
                    self.log("starting the miner")
                    self.miner.start(self.s["relay_listen"])
            elif self.miner_failures and time.time() - self.miner.started > 60:
                self.miner_failures = 0
                self.problem = None
            self.state = "mining"
        self._write_status(await asyncio.to_thread(self.miner.stats))

    def _write_status(self, miner_stats=None):
        now = int(time.time())
        lease = read_json(self.lease_dir / "lease.json", {}) or {}
        expiry = int(lease.get("expiry") or 0)
        edge_ok = self.router.edge_until > now
        st = {
            "updated": now,
            "state": self.state,
            "problem": self.problem,
            "edge": self.edge and snode_address(self.edge),
            "gateway": self.gateway and snode_address(self.gateway),
            "gateway_ip": self.gateway_ip,
            "router": self.router.running(),
            "miner": {"running": self.miner.running(), "mode": self.s["mode"],
                      **(miner_stats or {})},
            "lease": {"expiry": expiry or None, "seconds_left": max(0, expiry - now) if expiry else 0,
                      "received": self.relay.leases if self.relay else 0, "note": self.relay_note,
                      "lease_seconds": self.lease_seconds,
                      "edge_accepted_until": self.router.edge_until or None, "edge_problem": self.router.edge_problem},
            # full access: the edge has accepted a lease that's still current
            "connected": bool(self.router.running() and edge_ok and expiry > now),
        }
        write_json(self.home / "status.json", st)


def main(argv=None):
    import argparse

    ap = argparse.ArgumentParser(prog="python3 -m xmrclient.client")
    ap.add_argument("command", choices=["run"])
    ap.add_argument("--settings")
    a = ap.parse_args(argv)
    s = Settings(a.settings)
    Control(s).check_ready()
    asyncio.run(Supervisor(s).run())
    return 0


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""End to end: a visitor (xmr-llarp-client) opens a SNApp hosted by this server, over a
private network where the visitor must mine for access and the server's edges let it in
without. The server has to mine only around visits and stay reachable either way.

The network is xmr-llarp-snode's (tests/e2e/g3_network.py: patched relays with lease
services, a gateway) inside `unshare -Urn`, with the miner's mock pool behind the gateway
checking every share. No root needed. About 8 minutes; most of it is waiting for paths and idle times.

  python3 tests/e2e/snapp_network.py [--relays 4] [--keep]
"""

import argparse
import asyncio
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CLIENT = ROOT.parent / "xmr-llarp-client"
SNODE = ROOT.parent / "xmr-llarp-snode"
sys.path[:0] = [str(CLIENT), str(SNODE / "tests" / "e2e")]
CPUS = 3  # the pretend VPS: 50 % of 3 CPUs is 1.5, so the thread count alone can't do it


async def run(a, g3, work, procs, results):
    from xmrclient.client import Control
    from xmrclient.settings import Settings

    llarpd = str(ROOT / "bin" / "llarpd")
    g3.NRELAYS, g3.EXEMPT = a.relays, True
    if a.relays < g3.EDGE:
        g3.GW, g3.SVC, g3.EDGE = 2, 1, 1
    procs.start("pool", [sys.executable, str(CLIENT / "miner/brsminer/tests/mock_pool.py"),
                         "--mode", "cn", "--port", "3399", "--diff", "500"])
    net = await g3.start_network(llarpd, str(SNODE / "ledgerd/bin/llarp-ledgerd"), work, procs,
                                 upstream=("127.0.0.1", 3399), difficulty=500, min_hashrate=50, pss=10)

    # programs on the "VPS": one published, one that only happens to listen everywhere
    async def app(r, w):
        w.write(b"app:" + await r.readline())
        await w.drain()
        w.close()
    keep = [await asyncio.start_server(app, "127.0.0.1", 9000), await asyncio.start_server(app, "0.0.0.0", 2222)]

    data = work / "snapp"
    data.mkdir()
    env = {**os.environ, "XMR_SNAPP_DATA": str(data)}

    def cli(*args, check=True):
        p = subprocess.run([str(ROOT / "xmr-snapp"), *args], env=env, capture_output=True, text=True, stdin=subprocess.DEVNULL)
        if check and p.returncode:
            raise RuntimeError(f"xmr-snapp {' '.join(args)}: {p.stdout}{p.stderr}")
        return p

    boot = str(work / "r1" / "self.signed")
    ledger = f"127.0.0.1:{g3.RPC_PORT}"
    results["refuses_without_consent"] = cli("setup", "--ledger", ledger, "--bootstrap", boot, check=False).returncode != 0
    edges = [a.relays - 1, a.relays]  # not the gateway, nor the visitor's edge
    cli("setup", "--ledger", ledger, "--bootstrap", boot, "--agree-to-mine", "--idle", "1",
        *(x for i in edges for x in ("--edge", net["snode"][i])))
    cli("publish", "9000=127.0.0.1:9000")
    for k, v in (("netid", g3.CHAIN), ("block_bogons", "false"), ("hops", str(a.hops))):
        cli("config", k, v)

    def start_server():
        return subprocess.Popen(["taskset", "-c", f"{a.first_cpu}-{a.first_cpu + CPUS - 1}", str(ROOT / "xmr-snapp"), "run"], env=env,
                                stdin=subprocess.DEVNULL, stdout=open(work / "server.log", "ab"), stderr=subprocess.STDOUT)

    def status():
        return json.loads(cli("status", "--json").stdout)

    s = Settings(work / "cfg" / "settings.json")
    for k, v in {"ledger_rpc": ledger, "netid": g3.CHAIN, "bootstrap": [boot], "hops": a.hops, "ifname": "xcl0",
                 "ifaddr": "10.240.0.1/16", "dns": "127.0.0.1:5390", "block_bogons": False, "threads": 2,
                 "pause_on_battery": False, "edge": net["pk"][1], "llarpd": llarpd, "miner": str(ROOT / "bin/xmr-llarp-miner")}.items():
        s.set(k, v)
    s["consent"] = True
    s.save()
    visitor = Control(s)

    t0 = time.time()
    srv = start_server()
    visitor.start()

    async def online():
        return status().get("online")

    async def both():
        return await online() and visitor.status().get("connected")

    async def mining(want=True):
        return bool(status()["miner"].get("hashrate_10s") if want else not status()["miner"]["running"])

    def let_in(relays, on=True):
        for i in relays:
            (work / f"r{i}" / "exempt.txt").write_text(f"{cli('id').stdout.strip()} test\n" if on else "")

    async def ask(host, port, line=b"hello\n"):
        try:
            r, w = await asyncio.wait_for(asyncio.open_connection(host, port), 8)
            w.write(line)
            out = await asyncio.wait_for(r.read(), 8)
            w.close()
            return out
        except (OSError, asyncio.TimeoutError):
            return None

    async def page(ip):
        return b"This SNApp is online" in (await ask(ip, 80, b"GET / HTTP/1.0\r\n\r\n") or b"")

    try:
        # nobody has let the server in yet
        results["kept_out_at_first"] = await g3.never(online, 60)
        let_in(edges)
        results["both_have_access"] = await g3.until(both, 300)
        results["access_after_s"] = round(time.time() - t0)
        g3.log(f"server and visitor have access: {results['both_have_access']} after {results['access_after_s']} s")
        if not results["both_have_access"]:
            return
        address = cli("address").stdout.strip()
        results["address"] = address

        async def opened():
            ip = await asyncio.to_thread(g3.resolve, 5390, address, 5, False)
            return bool(ip) and await page(ip)
        results["not_mining_before_a_visit"] = await mining(False) and not status()["miner"]["wanted"]
        t = time.time()
        results["page_opens"] = await g3.until(opened, 150)
        results["page_after_s"] = round(time.time() - t)
        g3.log(f"page opens at {address}: {results['page_opens']} ({results['page_after_s']} s)")
        if not results["page_opens"]:
            return
        ip = await asyncio.to_thread(g3.resolve, 5390, address, 10)
        results["program_answers"] = await ask(ip, 9000) == b"app:hello\n"
        results["unpublished_port_blocked"] = await ask(ip, 2222) is None
        cli("publish", "2222=direct")  # live; and it shows that only the filter blocked it
        results["publish_is_live"] = await g3.until(lambda: _is(ask(ip, 2222), b"app:hello\n"), 30)
        cli("unpublish", "2222")
        results["unpublish_is_live"] = await g3.until(lambda: _is(ask(ip, 2222), None), 30)

        results["visit_starts_mining"] = await g3.until(mining, 120)
        g3.log(f"mining after the visit: {results['visit_starts_mining']}")

        # the CPU limit, on the real miner while the page keeps working
        from importlib import util
        spec = util.spec_from_file_location("snapp_cpu", ROOT / "xmrsnapp" / "cpu.py")
        cpu = util.module_from_spec(spec)
        spec.loader.exec_module(cpu)
        pid = next(int(p.name) for p in Path("/proc").iterdir() if p.name.isdigit() and _cmd(p).startswith(str(ROOT / "bin/xmr-llarp-miner"))
                   and "21561" in _cmd(p))
        used, t, ok = cpu.cpu_time(pid), time.time(), []
        while time.time() - t < 45:
            ok.append(await page(ip))
            await asyncio.sleep(3)
        results["miner_cores_used"] = round((cpu.cpu_time(pid) - used) / (time.time() - t), 2)
        results["miner_cores_allowed"] = CPUS / 2
        results["page_checks"] = f"{sum(ok)}/{len(ok)}"
        results["page_stayed_up"] = len(ok) >= 10 and all(ok)
        st = status()
        results["server_hashrate"] = round(st["miner"]["hashrate_10s"])
        g3.log(f"miner uses {results['miner_cores_used']} of {CPUS} CPUs; page {results['page_checks']}")

        # no traffic: the miner stops, and long after any lease would have run out the page opens
        t = time.time()
        results["pauses_when_idle"] = await g3.until(lambda: mining(False), 100)
        results["paused_after_s"] = round(time.time() - t)
        await asyncio.sleep(2 * net["view"]["lease_seconds"] + 10)
        results["still_paused"] = await mining(False)
        t = time.time()
        results["opens_while_paused"] = await page(ip)
        g3.log(f"paused after {results['paused_after_s']} s; opens while paused: {results['opens_while_paused']}")
        results["mines_again"] = await g3.until(mining, 120)

        # the edge in use goes away: the other one takes over, without a restart
        if a.relays > 5:  # fewer, and too few relays are left for .loki addresses
            ini = (data / "router" / "llarpd.ini").read_text()
            first = ini.split("exempt-edge=")[1].split("\n")[0]
            dead = next(i for i in edges if net["snode"][i] == first)
            procs.stop(next(p for n, p in procs.procs if n == f"r{dead}"))
            t = time.time()
            await asyncio.sleep(5)
            results["survives_a_dead_edge"] = await g3.until(opened, 240, every=3) and srv.poll() is None
            results["dead_edge_after_s"] = round(time.time() - t)
            g3.log(f"edge r{dead} stopped: page back {results['survives_a_dead_edge']} ({results['dead_edge_after_s']} s)")

        # a restart keeps the address, and visitors get back in
        srv.terminate()
        results["stops_cleanly"] = await asyncio.to_thread(srv.wait, 40) == 0
        results["filter_removed"] = "xmr_llarp_snapp" not in subprocess.run(["nft", "list", "ruleset"], capture_output=True, text=True).stdout
        cli("key", "export", str(work / "key"))
        cli("key", "import", str(work / "key"))  # restoring the backup gives the same address
        srv = start_server()
        t = time.time()
        results["back_after_restart"] = await g3.until(opened, 240, every=3)
        results["back_after_s"] = round(time.time() - t)
        results["same_address"] = cli("address").stdout.strip() == address
        g3.log(f"back after a restart: {results['back_after_restart']} ({results['back_after_s']} s)")

        # taken off the lists: its paths are dropped
        let_in(edges, on=False)

        async def shut():
            return not await page(ip)
        results["kept_out_again"] = await g3.until(shut, 60) and await g3.never(lambda: page(ip), 20)
        results["used_no_lease"] = "lease" not in (work / "server.log").read_text() and not (data / "lease").exists()
    finally:
        if srv.poll() is None:
            srv.terminate()
            await asyncio.to_thread(srv.wait, 40)
        visitor.stop()
        for x in keep:
            x.close()


async def _is(coro, want):
    return await coro == want


def _cmd(p):
    try:
        return (p / "cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace")
    except OSError:
        return ""


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--relays", type=int, default=6)
    ap.add_argument("--first-cpu", type=int, default=0, help="the pretend VPS's first CPU (keep parallel runs apart)")
    ap.add_argument("--hops", type=int, default=3)
    ap.add_argument("--keep", action="store_true", help="keep the work directory")
    a = ap.parse_args()
    if os.environ.get("SNAPPNET_INNER") != "1":
        os.environ["PATH"] += ":/usr/sbin:/sbin"
        os.execvpe("unshare", ["unshare", "-Urn", sys.executable, __file__, *sys.argv[1:]], {**os.environ, "SNAPPNET_INNER": "1"})
    import g3_network as g3

    work = Path(tempfile.mkdtemp(prefix="snappnet-"))
    g3.log(f"work directory {work}")
    procs = g3.Procs(work)
    results = {}
    try:
        asyncio.run(run(a, g3, work, procs, results))
    finally:
        procs.stop_all()
        print(json.dumps(results, indent=1))
        if not a.keep:
            shutil.rmtree(work, ignore_errors=True)
    need = ("refuses_without_consent", "both_have_access", "page_opens", "program_answers", "unpublished_port_blocked",
            "publish_is_live", "unpublish_is_live", "stops_cleanly", "filter_removed", "back_after_restart", "same_address",
            "kept_out_at_first", "not_mining_before_a_visit", "visit_starts_mining", "pauses_when_idle", "still_paused",
            "opens_while_paused", "mines_again", "kept_out_again", "used_no_lease")
    ok = (all(results.get(k) for k in need) and results.get("survives_a_dead_edge", a.relays <= 5) and results.get("page_stayed_up")
          and 0 < results.get("miner_cores_used", 0) <= results.get("miner_cores_allowed", 0) * 1.05)
    print("PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())

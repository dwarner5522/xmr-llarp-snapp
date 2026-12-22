import asyncio
import filecmp
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from xmrsnapp import cpu, firewall, publish, server  # noqa: E402
from xmrsnapp.settings import PublishError, SettingsError, load, parse_publish  # noqa: E402
from xmrclient.miner import miner_args  # noqa: E402

CLIENT = ROOT.parent / "xmr-llarp-client" / "xmrclient"


class CopyTests(unittest.TestCase):
    @unittest.skipUnless(CLIENT.is_dir(), "no xmr-llarp-client next to this repository")
    def test_client_copy_is_current(self):
        names = sorted(p.name for p in CLIENT.glob("*.py"))
        self.assertEqual(names, sorted(p.name for p in (ROOT / "xmrclient").glob("*.py")))
        for n in names:
            self.assertTrue(filecmp.cmp(CLIENT / n, ROOT / "xmrclient" / n, shallow=False), f"{n}: run ./sync-client.sh")


class SettingsTests(unittest.TestCase):
    def setUp(self):
        self.s = load(Path(tempfile.mkdtemp()) / "settings.json")

    def test_defaults(self):
        self.assertEqual((self.s["cpu_percent"], self.s["mode"], self.s["consent"]), (50, "auto", False))

    def test_publish(self):
        self.assertEqual(parse_publish("80=/srv/www"), (80, "folder", "/srv/www"))
        self.assertEqual(parse_publish("80=127.0.0.1:8080"), (80, "tcp", ("127.0.0.1", 8080)))
        self.assertEqual(parse_publish("22=direct"), (22, "direct", None))
        for bad in ("80", "0=/x", "70000=/x", "80=localhost", "80=h:0", "x=/y", "80=h:99999", "80=a b:1"):
            with self.assertRaises(PublishError, msg=bad):
                parse_publish(bad)
        with self.assertRaises(SettingsError):
            self.s.set("publish", ["80=/a", "80=/b"])

    def test_names_that_reach_config_files_are_checked(self):
        for k, v in (("ifname", 'x" accept'), ("ifname", "a\nb"), ("ifaddr", "10.0.0.1/16\nkeyfile=x")):
            with self.assertRaises(SettingsError):
                self.s.set(k, v)

    def test_miner_args(self):
        self.s["mode"], self.s["threads"] = "fast", 2
        a = miner_args(self.s, "127.0.0.1:1")
        self.assertEqual(a[a.index("-t") + 1], "2")


class CpuTests(unittest.TestCase):
    def test_share(self):
        self.assertEqual([cpu.threads_for(50, n) for n in (1, 2, 3, 4, 8)], [1, 1, 2, 2, 4])
        self.assertEqual([cpu.cores_for(50, n) for n in (1, 3)], [0.5, 1.5])

    def test_mode(self):
        self.assertEqual(cpu.pick_mode("auto", 8 << 30), "fast")
        self.assertEqual(cpu.pick_mode("auto", 1 << 30), "light")
        self.assertEqual(cpu.pick_mode("fast", 0), "fast")

    def busy(self, threads):
        return subprocess.Popen([sys.executable, "-c", f"""
import hashlib, threading
b = bytes(1 << 22)
def f():
    while True: hashlib.sha256(b).digest()
for _ in range({threads}): threading.Thread(target=f).start()
"""])

    def test_governor_holds_the_limit(self):
        for threads, cores in ((1, 0.5), (3, 1.5)):
            p = self.busy(threads)
            g = cpu.Governor(p, cores)
            try:
                g.start()
                time.sleep(0.5)
                a, t = cpu.cpu_time(p.pid), time.time()
                time.sleep(5)
                used = (cpu.cpu_time(p.pid) - a) / (time.time() - t)
                self.assertLess(used, cores * 1.08)
                self.assertGreater(used, cores * 0.85)
            finally:
                g.stop()
                state = Path(f"/proc/{p.pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
                p.kill()
                p.wait()
            self.assertNotEqual(state, "T")  # not left paused


class FirewallTests(unittest.TestCase):
    def test_rules(self):
        r = firewall.ruleset("xmrsnapp0", [443, 80])
        self.assertIn("tcp dport { 80, 443 } counter name visits accept", r)
        self.assertNotIn("dport", firewall.ruleset("xmrsnapp0", []))

    def test_kernel_accepts_them(self):
        """Applied twice (replacing), then removed, in a private network namespace."""
        code = ("import sys; sys.path.insert(0, sys.argv[1]); from xmrsnapp import firewall as f; import subprocess as s\n"
                "f.apply('xmrsnapp0', [80]); assert f.visits() == 0; f.apply('xmrsnapp0', [])\n"
                "print(s.run(['nft', 'list', 'ruleset'], capture_output=True, text=True).stdout)\n"
                "f.remove(); assert not s.run(['nft', 'list', 'ruleset'], capture_output=True, text=True).stdout")
        env = {**os.environ, "PATH": os.environ["PATH"] + ":/usr/sbin:/sbin"}
        # real root needs no user namespace (in one, it couldn't read a checkout another user owns)
        p = subprocess.run(["unshare", "-n" if os.geteuid() == 0 else "-Urn", sys.executable, "-c", code, str(ROOT)], capture_output=True, text=True, env=env)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(p.stdout.count("chain input"), 1)
        self.assertNotIn("dport", p.stdout)


class PublishTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.p = publish.Publisher("127.0.0.1", lambda m: None)

    async def asyncTearDown(self):
        await self.p.close()

    @staticmethod
    def get(url):
        try:
            with urllib.request.urlopen(url, timeout=5) as r:
                return r.status, r.read(), r.headers["Server"]
        except urllib.error.HTTPError as e:
            return e.code, b"", e.headers["Server"]

    async def test_folder(self):
        d = Path(tempfile.mkdtemp())
        (d / "a.txt").write_text("hi")
        (d / "sub").mkdir()
        (d / ".git").mkdir()
        (d / ".git" / "config").write_text("secret")
        await self.p.update([(38080, "folder", str(d))])
        g = lambda path: asyncio.to_thread(self.get, "http://127.0.0.1:38080" + path)  # noqa: E731
        self.assertEqual(await g("/a.txt"), (200, b"hi", "xmr-llarp-snapp"))
        for path in ("/", "/sub/", "/.git/config", "/%2egit/config", "/../../etc/passwd", "/nope"):
            self.assertEqual((await g(path))[0], 404, path)
        await self.p.update([])
        with self.assertRaises(OSError):
            await asyncio.open_connection("127.0.0.1", 38080)

    async def test_forward_and_live_change(self):
        async def upper(r, w):
            w.write((await r.read()).upper())  # answers only after the visitor's EOF
            await w.drain()
            w.close()
        srv = await asyncio.start_server(upper, "127.0.0.1", 38081)
        await self.p.update([(38082, "tcp", ("127.0.0.1", 38081)), (38081, "tcp", ("127.0.0.1", 1))])
        self.assertIn("38081=direct", self.p.errors[38081])  # the port is taken
        r, w = await asyncio.open_connection("127.0.0.1", 38082)
        w.write(b"hello" * 50000)
        w.write_eof()
        self.assertEqual(await asyncio.wait_for(r.read(), 5), b"HELLO" * 50000)
        w.close()
        await self.p.update([(38082, "tcp", ("127.0.0.1", 1))])  # nothing there: closed, not hung
        r, w = await asyncio.open_connection("127.0.0.1", 38082)
        self.assertEqual(await asyncio.wait_for(r.read(), 5), b"")
        w.close()
        srv.close()


class ServerTests(unittest.IsolatedAsyncioTestCase):
    def server(self, **settings):
        s = load(Path(tempfile.mkdtemp()) / "settings.json")
        s.update({"threads": 1, "edges": ["y" * 52 + ".snode"], **settings})
        return server.SnappServer(s)

    def test_ini(self):
        s = load(Path(tempfile.mkdtemp()) / "settings.json")
        ini = server.snapp_ini(s, "/d", ["a.snode", "b.snode"], {}, "/h")
        net = ini.split("[network]\n")[1].split("[dns]")[0].splitlines()
        for line in ("keyfile=/h/snapp.key", "identity-key=/h/identity.key", "reachable=true", "ifname=xmrsnapp0"):
            self.assertIn(line, net)
        self.assertEqual([x for x in net if "edge" in x], ["exempt-edge=a.snode", "exempt-edge=b.snode"])
        self.assertNotIn("lease", ini)

    def test_edges_setting(self):
        s = load(Path(tempfile.mkdtemp()) / "settings.json")
        s.set("edges", ["y" * 52 + ".snode"])
        for bad in (["x.snode"], ["y" * 52 + ".snode"] * 2, ["y" * 52 + ".snode\nhops=1"], ["l" * 52 + ".snode"]):
            with self.assertRaises(SettingsError):
                s.set("edges", bad)

    def test_id(self):
        d = Path(tempfile.mkdtemp())
        self.assertIsNone(server.server_id(d))
        for prefix in (b"", b"64:"):
            (d / "identity.key").write_bytes(prefix + b"\1" * 32 + b"\2" * 32)
            self.assertEqual(server.server_id(d), "02" * 32)

    async def test_mines_from_a_visit_until_idle(self):
        sv = self.server(idle_minutes=5)
        sv.view = {"snodes": [{"snode": "11" * 32, "lease_key": "aa"}]}

        class FakeMiner:
            proc, started, pools = None, 0, []

            def running(self):
                return self.proc is not None

            def start(self, pool):
                self.proc = 1
                self.pools.append(pool)

            def stop(self):
                self.proc = None

            def stats(self):
                return {"connected": True}
        sv.miner = FakeMiner()

        async def look(packets, minutes=0):
            with mock.patch.object(server.time, "time", lambda: 1e6 + minutes * 60), \
                    mock.patch.object(server.firewall, "visits", lambda: packets), \
                    mock.patch.object(server, "resolve_a", lambda *a: "10.0.0.9"):
                await sv._count_visits()
                await sv._mine()
                return sv.miner.running()
        self.assertFalse(await look(0))
        self.assertTrue(await look(3))
        self.assertEqual(sv.miner.pools, ["10.0.0.9:3340"])
        self.assertTrue(await look(3, 4))
        self.assertTrue(await look(4, 4))  # traffic: the wait starts again
        self.assertTrue(await look(4, 8.9))
        self.assertFalse(await look(4, 9.1))
        self.assertFalse(await look(0, 10))  # publishing something replaces the filter: no visit
        self.assertTrue(await look(1, 11))

    async def test_no_gateway_is_only_a_mining_problem(self):
        sv = self.server()
        sv.visit_at = time.time()
        await sv._mine()
        self.assertIn("ledger", sv.problem)

    async def test_ledger_down_uses_the_last_answer(self):
        sv = self.server(ledger_rpc="127.0.0.1:1")
        await sv._read_ledger()
        self.assertIsNone(sv.view)
        server.write_json(sv.home / "ledger.json", {"snodes": [{"snode": "11" * 32}]})
        await sv._read_ledger()
        self.assertEqual(sv.snodes, 1)

    def test_watchdog(self):
        sv = self.server()
        sv.view = {"snodes": []}
        sv._watchdog()
        sv.good_at -= 3600
        with self.assertRaises(RuntimeError):
            sv._watchdog()

    def test_cname(self):
        q = b"\x09localhost\x04loki\x00"
        head = bytes.fromhex("0007 8180 0001 0001 0000 0000".replace(" ", ""))
        target = b"\x04abcd\x04loki\x00"
        ans = head + q + b"\x00\x05\x00\x01" + b"\xc0\x0c\x00\x05\x00\x01\x00\x00\x00\x01" + bytes([0, len(target)]) + target
        self.assertEqual(server.parse_cname(ans, 7), "abcd.loki")
        self.assertIsNone(server.parse_cname(ans, 8))
        self.assertIsNone(server.parse_cname(ans[:-4], 7))
        self.assertIsNone(server.parse_cname(b"", 7))

    def test_rotate_while_open(self):
        f = Path(tempfile.mkdtemp()) / "x.log"
        with open(f, "ab", buffering=0) as log:
            log.write(b"a" * 100)
            self.assertFalse(server.rotate(f, 100))
            self.assertTrue(server.rotate(f, 50))
            log.write(b"b")
        self.assertEqual((f.read_bytes(), f.with_suffix(".log.1").stat().st_size), (b"b", 100))


if __name__ == "__main__":
    unittest.main()

"""xmr-llarp-miner: the client's miner, our copy of BRSMiner (desktop) or ARM-xmr-miner
(ARM), run as a separate process. It mines RandomX to the lease relay on this computer,
which passes the stratum on to the gateway over LLARP."""

import json
import signal
import subprocess
import time
import urllib.request


def miner_args(settings, pool):
    s = settings
    args = [s["miner"], "-a", "randomx", "-o", pool, "-u", "xmr-llarp-client", "--worker", "client",
            "--api-enable", "--api-host", "127.0.0.1", "--api-port", str(s["miner_api_port"]),
            "--cpu-threads-priority", str(s["priority"]),
            "--retry-time", "5"]
    if s["threads"]:
        args += ["-t", str(s["threads"])]
    elif s["cpu_percent"] < 100:
        args += ["--cpu-threads-percent", str(s["cpu_percent"])]
    if s["mode"] == "light":
        args.append("--randomx-light-mode")
    if not s["huge_pages"]:
        args.append("--disable-huge-pages")
    return args


def parse_stats(d):
    """The few numbers the client shows, from BRSMiner's or ARM-xmr-miner's API JSON."""
    hr = d.get("hashrate") or {}
    out = {"hashrate_10s": float(hr.get("total_10s") or 0), "hashrate_60s": float(hr.get("total_60s") or 0),
           "accepted": 0, "rejected": 0, "connected": False}
    groups = d.get("algorithms") if isinstance(d.get("algorithms"), list) else [d]
    for g in groups:
        sh = g.get("shares") or {}
        out["accepted"] += int(sh.get("accepted") or 0)
        out["rejected"] += int(sh.get("rejected") or 0)
        pool = g.get("pool") or {}
        out["connected"] = out["connected"] or bool(pool.get("connected"))
        sh = pool.get("shares") or {}  # ARM-xmr-miner keeps them under pool
        out["accepted"] += int(sh.get("accepted") or 0)
        out["rejected"] += int(sh.get("rejected") or 0)
    threads = (d.get("cpu") or {}).get("thread_list")
    if isinstance(threads, list):
        out["threads"] = len(threads)
    return out


class Miner:
    def __init__(self, settings, log_path):
        self.s = settings
        self.log_path = log_path
        self.proc = None
        self.started = 0

    def running(self):
        return self.proc is not None and self.proc.poll() is None

    def start(self, pool):
        if self.running():
            return
        log = open(self.log_path, "ab")
        self.proc = subprocess.Popen(miner_args(self.s, pool), stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT)
        log.close()
        self.started = time.time()

    def stop(self):
        if not self.proc:
            return
        if self.proc.poll() is None:
            self.proc.send_signal(signal.SIGINT)  # lets it restore huge-page settings
            try:
                self.proc.wait(15)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()
        self.proc = None

    def last_error(self):
        """The miner's last "Error:" line, for status when it exits."""
        try:
            with open(self.log_path, "rb") as f:
                f.seek(max(0, f.seek(0, 2) - 4096))
                lines = f.read().decode(errors="replace").splitlines()
        except OSError:
            return None
        errs = [ln.strip() for ln in lines if "rror" in ln]
        return errs[-1][:200] if errs else None

    def stats(self):
        if not self.running():
            return None
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{self.s['miner_api_port']}/", timeout=2) as r:
                return parse_stats(json.loads(r.read()))
        except (OSError, ValueError):
            return {"starting": True}

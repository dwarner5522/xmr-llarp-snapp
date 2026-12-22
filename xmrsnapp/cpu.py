"""Keeps the miner within its share of the CPU.

A thread count alone can't do that on a small server: "50 %" of one CPU is still one whole
thread. So the miner gets just enough threads for its share, and the governor pauses the
process (SIGSTOP/SIGCONT, many times a second) whenever it has used more CPU time than its
share so far. This also covers the RandomX dataset build, and needs no root or cgroup."""

import math
import os
import signal
import threading
import time
from pathlib import Path

from xmrclient.miner import Miner

TICK = 0.05
BURST = 0.25  # seconds of its share the miner may save up
HZ = os.sysconf("SC_CLK_TCK")

FAST_MEMORY = 2800 * 1024 * 1024  # the 2080 MB dataset, the 256 MB cache, and some room
LIGHT_MEMORY = 400 * 1024 * 1024


def cpus():
    return len(os.sched_getaffinity(0))


def cores_for(percent, n=None):
    """The CPU time per second that this percentage of the server allows."""
    return (n or cpus()) * percent / 100


def threads_for(percent, n=None):
    return max(1, math.ceil(cores_for(percent, n) - 1e-9))


def memory_available():
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) * 1024
    except (OSError, ValueError):
        pass
    return 0


def pick_mode(mode, available=None):
    if mode != "auto":
        return mode
    return "fast" if (memory_available() if available is None else available) >= FAST_MEMORY else "light"


def cpu_time(pid):
    """CPU seconds used by all the process's threads."""
    stat = Path(f"/proc/{pid}/stat").read_text()
    f = stat.rsplit(")", 1)[1].split()
    return (int(f[11]) + int(f[12])) / HZ


class Governor(threading.Thread):
    def __init__(self, proc, cores):
        super().__init__(daemon=True, name="cpu-governor")
        self.proc = proc
        self.cores = cores
        self.halt = threading.Event()
        self.paused = False

    def _signal(self, pause):
        if pause != self.paused:
            self.proc.send_signal(signal.SIGSTOP if pause else signal.SIGCONT)
            self.paused = pause

    def run(self):
        used = at = None
        credit = 0.0
        try:
            while not self.halt.wait(TICK) and self.proc.poll() is None:
                now, total = time.monotonic(), cpu_time(self.proc.pid)
                if used is not None:
                    credit = min(credit + (now - at) * self.cores - (total - used), BURST * self.cores)
                    self._signal(credit < 0)
                used, at = total, now
        except (OSError, ValueError, IndexError):
            pass  # the miner has just exited
        finally:
            self._signal(False)  # never leave it paused: it couldn't stop cleanly

    def stop(self):
        self.halt.set()
        self.join(5)


class CappedMiner(Miner):
    def __init__(self, settings, log_path):
        super().__init__(settings, log_path)
        self.governor = None

    def start(self, pool):
        if self.running():
            return
        super().start(pool)
        self.governor = Governor(self.proc, cores_for(self.s["cpu_percent"]))
        self.governor.start()

    def stop(self):
        if self.governor:
            self.governor.stop()
            self.governor = None
        super().stop()

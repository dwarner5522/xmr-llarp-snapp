"""The client's router: the patched llarpd (M6 + G3) in client mode, with a tun
interface. Every path starts at the edge, which gets the client's access lease."""

import os
import re
import signal
import subprocess
import time
from pathlib import Path

from .net import snode_address


def router_ini(settings, data_dir, edge, lease_file, gateway=None, peers=None):
    s = settings
    lines = ["[router]", f"data-dir={data_dir}"]
    if s["netid"]:
        lines.append(f"netid={s['netid']}")
    if not s["block_bogons"]:
        lines.append("block-bogons=false")
    lines += ["[network]", "type=tun", f"ifname={s['ifname']}", f"ifaddr={s['ifaddr']}", f"hops={s['hops']}",
              f"lease-edge={snode_address(edge)}", f"lease-file={lease_file}"]
    if gateway:  # without a lease, only the gateway is worth building paths to
        lines.append(f"lease-gateway={snode_address(gateway)}")
    for pubkey, addr in sorted((peers or {}).items()):  # reach these snodes at another address
        lines.append(f"peer-address={snode_address(pubkey)}={addr}")
    lines += ["[dns]", f"bind={s['dns']}"]
    if s["bootstrap"]:
        lines.append("[bootstrap]")
        lines += [f"add-node={b}" for b in s["bootstrap"]]
    # XMR_LLARP_CLIENT_LOG_LEVEL=debug for llarpd's full log (troubleshooting)
    lines += ["[logging]", "level=" + (os.environ.get("XMR_LLARP_CLIENT_LOG_LEVEL") or "info")]
    return "\n".join(lines) + "\n"


def has_net_caps(path):
    """Has llarpd been given the capability to create its network interface? (setcap
    stores it in the file's security.capability attribute.)"""
    try:
        return bool(os.getxattr(path, "security.capability"))
    except OSError:
        return False


def grant_command(path):
    return ["pkexec", "setcap", "cap_net_admin,cap_net_bind_service=+ep", str(path)]


ACCEPTED_RE = re.compile(r"edge \S+ accepted the lease, until (\d+)")
REFUSED_RE = re.compile(r"edge \S+ refused the lease: (.*)")


class Router:
    def __init__(self, settings, home):
        self.s = settings
        self.dir = Path(home) / "router"
        self.log_path = Path(home) / "router.log"
        self.proc = None
        self._log_pos = 0
        self.edge_until = 0  # the edge's last acceptance (unix seconds)
        self.edge_problem = None

    def running(self):
        return self.proc is not None and self.proc.poll() is None

    def start(self, edge, lease_file, gateway=None, peers=None):
        self.dir.mkdir(parents=True, exist_ok=True)
        ini = self.dir / "llarpd.ini"
        ini.write_text(router_ini(self.s, self.dir, edge, lease_file, gateway, peers))
        log = open(self.log_path, "ab")
        self._log_pos = self.log_path.stat().st_size
        self.proc = subprocess.Popen([self.s["llarpd"], str(ini)], stdin=subprocess.DEVNULL, stdout=log,
                                     stderr=subprocess.STDOUT, cwd=self.dir)
        log.close()
        time.sleep(1)
        if self.proc.poll() is not None:
            raise RuntimeError(f"llarpd exited at start; see {self.log_path}" + self._hint())

    def _hint(self):
        try:
            text = self.log_path.read_text(errors="replace")[-4000:]
        except OSError:
            return ""
        if "Operation not permitted" in text or "permission" in text.lower():
            return (" (it can't create its network interface: run once "
                    f"`sudo setcap cap_net_admin,cap_net_bind_service=+ep {self.s['llarpd']}`)")
        return ""

    def stop(self):
        if self.proc and self.proc.poll() is None:
            self.proc.send_signal(signal.SIGTERM)
            try:
                self.proc.wait(20)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()
        self.proc = None

    def poll_log(self):
        """Follow llarpd's log for the edge's answers to our leases."""
        try:
            with open(self.log_path, "rb") as f:
                f.seek(self._log_pos)
                chunk = f.read()
                self._log_pos = f.tell()
        except OSError:
            return
        for line in chunk.decode(errors="replace").splitlines():
            if m := ACCEPTED_RE.search(line):
                self.edge_until = max(self.edge_until, int(m.group(1)))
                self.edge_problem = None
            elif m := REFUSED_RE.search(line):
                self.edge_problem = m.group(1).strip()

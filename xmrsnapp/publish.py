"""What the .loki address serves: each published port listens on the tunnel address and
passes connections to a local TCP service, or serves a folder of static files."""

import asyncio
import errno
import functools
import http.server
import threading
from http import HTTPStatus
from pathlib import Path

MAX_CONNECTIONS = 512  # per published port
IDLE_SECONDS = 600
CHUNK = 64 * 1024


class FolderHandler(http.server.SimpleHTTPRequestHandler):
    """Static files: no folder listings, no dotfiles, no Python version in the headers."""

    timeout = 30

    def version_string(self):
        return "xmr-llarp-snapp"

    def send_head(self):
        path = Path(self.translate_path(self.path))
        try:
            hidden = any(p.startswith(".") for p in path.relative_to(self.directory).parts)
        except ValueError:
            hidden = True
        if hidden:
            self.send_error(HTTPStatus.NOT_FOUND)
            return None
        return super().send_head()

    def list_directory(self, path):
        self.send_error(HTTPStatus.NOT_FOUND)
        return None

    def log_message(self, *args):
        pass  # no visitor log


class FolderServer(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, addr, folder):
        self.slots = threading.BoundedSemaphore(MAX_CONNECTIONS)
        super().__init__(addr, functools.partial(FolderHandler, directory=str(folder)))

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()

    def handle_error(self, request, client_address):
        pass  # visitors disconnecting


class Forwarder:
    def __init__(self, target, log):
        self.target = target
        self.log = log
        self.open = 0
        self.tasks = set()

    async def handle(self, reader, writer):
        if self.open >= MAX_CONNECTIONS:
            writer.close()
            return
        self.open += 1
        self.tasks.add(asyncio.current_task())
        up_writer = None
        try:
            up_reader, up_writer = await asyncio.wait_for(asyncio.open_connection(*self.target), 10)
            await asyncio.gather(self._copy(reader, up_writer), self._copy(up_reader, writer))
        except (OSError, asyncio.TimeoutError) as e:
            if up_writer is None:
                self.log(f"can't reach {self.target[0]}:{self.target[1]}: {e or 'timed out'}")
        finally:
            for w in (writer, up_writer):
                if w:
                    w.close()
            self.open -= 1
            self.tasks.discard(asyncio.current_task())

    @staticmethod
    async def _copy(reader, writer):
        while data := await asyncio.wait_for(reader.read(CHUNK), IDLE_SECONDS):
            writer.write(data)
            await writer.drain()
        if writer.can_write_eof():
            writer.write_eof()  # the other direction may still have data


class Publisher:
    """The listeners for the publish setting; update() changes them while running."""

    def __init__(self, host, log):
        self.host = host
        self.log = log
        self.active = {}  # port -> (kind, target, close function)
        self.errors = {}  # port -> why it isn't being served

    async def update(self, entries):
        """entries: parse_publish() results"""
        want = {port: (kind, target) for port, kind, target in entries}
        for port in [p for p, v in self.active.items() if want.get(p) != v[:2]]:
            self.active.pop(port)[2]()
        self.errors = {}
        for port, (kind, target) in want.items():
            if port in self.active:
                continue
            try:
                close = await self._open(port, kind, target)
            except OSError as e:
                self.errors[port] = e.strerror or str(e)
                if e.errno == errno.EADDRINUSE:
                    self.errors[port] += (f": a program on this server listens on port {port} on all addresses; "
                                          f"publish it as {port}=direct")
                self.log(f"can't publish port {port}: {self.errors[port]}")
                continue
            self.active[port] = (kind, target, close)
            self.log(f"publishing port {port}: {kind} {target or ''}".rstrip())

    async def _open(self, port, kind, target):
        if kind == "direct":
            return lambda: None
        if kind == "folder":
            if not Path(target).is_dir():
                raise OSError(None, f"{target} isn't a folder this service can read")
            srv = FolderServer((self.host, port), target)
            threading.Thread(target=srv.serve_forever, args=(0.1,), daemon=True).start()

            def close():
                srv.shutdown()  # waits up to the 0.1 s poll above
                srv.server_close()
            return close
        fwd = Forwarder(target, self.log)
        server = await asyncio.start_server(fwd.handle, self.host, port)

        def close():
            server.close()
            for t in list(fwd.tasks):
                t.cancel()
        return close

    async def close(self):
        await self.update([])

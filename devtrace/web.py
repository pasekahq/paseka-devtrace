"""HTTP server: routes, the Tailscale login check, error pages."""

from __future__ import annotations

import http.client
import os
import re
import socket
import socketserver
import sys
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qsl, urlsplit

from . import index, pages
from .config import Config
from .ui import page
from .util import esc

ROUTES = [
    (re.compile(r"^/$"), lambda c, m: pages.overview(c)),
    (re.compile(r"^/secretary$"), lambda c, m: pages.secretary(c)),
    (re.compile(r"^/turn/(\d+)/(\d+)$"), lambda c, m: pages.turn_page(c, int(m[1]), int(m[2]))),
    (re.compile(r"^/turn/(\d+)/(\d+)/prompt/(\d+)$"), lambda c, m: pages.prompt_page(c, int(m[1]), int(m[2]), int(m[3]))),
    (re.compile(r"^/hive$"), lambda c, m: pages.hive(c)),
    (re.compile(r"^/card/(h_[0-9a-zA-Z_-]+)$"), lambda c, m: pages.card_page(c, m[1])),
    (re.compile(r"^/run/(\d+)$"), lambda c, m: pages.run_page(c, int(m[1]))),
    (re.compile(r"^/qb$"), lambda c, m: pages.qb(c)),
    (re.compile(r"^/flags$"), lambda c, m: pages.flags_page(c)),
    (re.compile(r"^/logs$"), lambda c, m: pages.logs_page(c)),
    (re.compile(r"^/sources$"), lambda c, m: pages.sources_page(c)),
]


def make_handler(cfg: Config, collector):
    class Handler(BaseHTTPRequestHandler):
        server_version = "devtrace"

        def log_message(self, fmt, *args):  # quiet; errors go to stderr below
            pass

        def address_string(self):  # a unix socket peer has no address
            return str(self.client_address[0]) if self.client_address else "unix"

        def _send(self, code: int, body: str, ctype: str = "text/html; charset=utf-8"):
            data = body.encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            url = urlsplit(self.path)
            if url.path == "/healthz":
                return self._send(200, "ok\n", "text/plain")
            if cfg.allow_logins:
                login = self.headers.get("Tailscale-User-Login", "")
                if login not in cfg.allow_logins:
                    return self._send(403, "forbidden\n", "text/plain")
            for rx, fn in ROUTES:
                m = rx.match(url.path)
                if not m:
                    continue
                idx = index.reader(cfg.index)
                try:
                    ctx = pages.Ctx(cfg=cfg, idx=idx, collector=collector, q=dict(parse_qsl(url.query)), path=url.path)
                    return self._send(200, fn(ctx, m))
                except pages.NotFound as e:
                    return self._send(404, page("Не найдено", f"<h1>Не найдено</h1><p>{esc(e)}</p>"))
                except Exception:
                    tb = traceback.format_exc()
                    print(tb, file=sys.stderr, flush=True)
                    return self._send(500, page("Ошибка", f"<h1>Ошибка</h1><pre>{esc(tb)}</pre>"))
                finally:
                    idx.close()
            return self._send(404, page("Не найдено", "<h1>Не найдено</h1>"))

    return Handler


class ThreadingUnixHTTPServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True

    def server_bind(self):
        socketserver.UnixStreamServer.server_bind(self)
        os.chmod(self.server_address, 0o600)
        self.server_name, self.server_port = "localhost", 0


def serve(cfg: Config, collector):
    handler = make_handler(cfg, collector)
    if cfg.unix_path:
        os.makedirs(os.path.dirname(cfg.unix_path), mode=0o700, exist_ok=True)
        if os.path.exists(cfg.unix_path):
            os.unlink(cfg.unix_path)
        old = os.umask(0o077)
        try:
            return ThreadingUnixHTTPServer(cfg.unix_path, handler)
        finally:
            os.umask(old)
    srv = ThreadingHTTPServer(cfg.host_port, handler)
    srv.daemon_threads = True
    return srv


class UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, path: str, timeout: float = 60):
        super().__init__("localhost", timeout=timeout)
        self.unix_path = path

    def connect(self):
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(self.timeout)
        s.connect(self.unix_path)
        self.sock = s


def fetch(base: str, path: str, headers: dict | None = None, timeout: float = 60) -> tuple[int, bytes]:
    """GET over TCP (`http://host:port`) or a unix socket (`unix:/path`)."""
    if base.startswith("unix:"):
        conn = UnixHTTPConnection(base[5:], timeout)
    else:
        u = urlsplit(base)
        conn = http.client.HTTPConnection(u.hostname, u.port, timeout=timeout)
    try:
        conn.request("GET", path, headers=headers or {})
        r = conn.getresponse()
        return r.status, r.read()
    finally:
        conn.close()

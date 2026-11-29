"""HTTP servers. Two listeners, never mixed:

- the tailnet listener (`listen`): tailscale serve, tailnet only; `allow_logins` checks the
  Tailscale-User-Login header that tailscale serve sets;
- the public listener (`[public] listen`): Tailscale Funnel under `[public] prefix`; every request
  needs a one-time-code session (auth.py), whatever headers it carries; host, origin and
  cross-site rules as in Pulse.

Both listen on unix sockets with mode 0600 on the live host, so other users of the host cannot
connect and forge headers."""

from __future__ import annotations

import hmac
import http.client
import ipaddress
import os
import re
import secrets
import socket
import socketserver
import sys
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qsl, urlencode, urlsplit

from . import index, pages
from .auth import AUTH_WINDOW, TOKEN_RE, Auth
from .config import Config
from .ui import CSP, UI_JS, login_page, page
from .util import esc

ROUTES = [
    (re.compile(r"^/$"), lambda c, m: pages.overview(c)),
    (re.compile(r"^/secretary$"), lambda c, m: pages.secretary(c)),
    (re.compile(r"^/turn/(\d+)/(\d+)$"), lambda c, m: pages.turn_page(c, int(m[1]), int(m[2]))),
    (re.compile(r"^/turn/(\d+)/(\d+)/prompt/(\d+)$"), lambda c, m: pages.prompt_page(c, int(m[1]), int(m[2]), int(m[3]))),
    (re.compile(r"^/context/(\d+)$"), lambda c, m: pages.context_page(c, int(m[1]))),
    (re.compile(r"^/hive$"), lambda c, m: pages.hive(c)),
    (re.compile(r"^/card/(h_[0-9a-zA-Z_-]+)$"), lambda c, m: pages.card_page(c, m[1])),
    (re.compile(r"^/run/(\d+)$"), lambda c, m: pages.run_page(c, int(m[1]))),
    (re.compile(r"^/qb$"), lambda c, m: pages.qb(c)),
    (re.compile(r"^/flags$"), lambda c, m: pages.flags_page(c)),
    (re.compile(r"^/logs$"), lambda c, m: pages.logs_page(c)),
    (re.compile(r"^/sources$"), lambda c, m: pages.sources_page(c)),
]

SESSION_COOKIE = "__Secure-devtrace-session"
CSRF_COOKIE = "__Secure-devtrace-csrf"
LINK_RX = re.compile(rb"""(\s(?:href|action|src)=)(["'])/(?!/)""")
MAX_FORM = 2048


CONTROL_RX = re.compile(r"[\x00-\x1f\x7f]")


def _safe_next(value: str) -> str:
    """A local path to redirect to after login; it goes into a Location header, so no control
    characters (a CR/LF from the form would split the response)."""
    if (not value.startswith("/") or value.startswith("//") or "\\" in value or len(value) > 1000
            or CONTROL_RX.search(value)):
        return "/"
    return value


def make_handler(cfg: Config, collector, public: bool = False, auth: Auth | None = None):
    pub = cfg.public
    prefix = pub.prefix.encode()

    class Handler(BaseHTTPRequestHandler):
        server_version = "devtrace"
        sys_version = ""

        def log_message(self, fmt, *args):  # quiet; errors go to stderr below
            pass

        def address_string(self):  # a unix socket peer has no address
            return str(self.client_address[0]) if self.client_address else "unix"

        # --- output ---------------------------------------------------------------------

        def _send(self, code: int, body, ctype: str = "text/html; charset=utf-8", headers: list | None = None,
                  referrer: str = "no-referrer"):
            data = body if isinstance(body, bytes) else body.encode()
            if public and ctype.startswith("text/html"):
                data = LINK_RX.sub(lambda m: m.group(1) + m.group(2) + prefix + b"/", data)
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Security-Policy", CSP)
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", referrer)
            self.send_header("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
            for k, v in headers or []:
                self.send_header(k, v)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(data)

        def _cookie(self, value: str, name: str, max_age: int) -> tuple[str, str]:
            return ("Set-Cookie", f"{name}={value}; Max-Age={max_age}; Path={pub.prefix}/; Secure; HttpOnly; SameSite=Strict")

        # --- request helpers -------------------------------------------------------------

        def _cookies(self, name: str) -> list[str]:
            out = []
            for header in self.headers.get_all("Cookie") or []:
                for part in header.split(";"):
                    k, _, v = part.strip().partition("=")
                    if k == name:
                        out.append(v)
            return out

        def _ip(self) -> str:
            # Only tailscaled can reach the public socket; Funnel sets exactly one source address.
            values = self.headers.get_all("X-Forwarded-For") or []
            try:
                addr = ipaddress.ip_address(values[0].strip()) if len(values) == 1 else None
            except ValueError:
                addr = None
            if addr is None:
                return "unknown"
            return str(ipaddress.ip_network(f"{addr}/64", strict=False)) if addr.version == 6 else str(addr)

        def _host(self) -> str:
            # Funnel to a unix socket sends Host: localhost and the browser's host in
            # X-Forwarded-Host. Only tailscaled (root) and our user can reach the socket.
            fwd = self.headers.get_all("X-Forwarded-Host") or []
            if len(fwd) == 1:
                return fwd[0].strip()
            return self.headers.get("Host", "")

        def _cross_site_blocked(self) -> bool:
            if self.headers.get("Sec-Fetch-Site") != "cross-site":
                return False
            # A link opened from another site may only navigate to a document; no embeds, no fetches.
            return not (self.command in ("GET", "HEAD") and self.headers.get("Sec-Fetch-Mode") == "navigate"
                        and self.headers.get("Sec-Fetch-Dest") == "document")

        def _authenticated(self) -> bool:
            tokens = self._cookies(SESSION_COOKIE)
            return len(tokens) == 1 and auth.valid(tokens[0])

        def _login_form(self, status: int, code: str = "", next_path: str = "/"):
            csrf = self._cookies(CSRF_COOKIE)
            csrf = csrf[0] if len(csrf) == 1 and TOKEN_RE.fullmatch(csrf[0]) else secrets.token_urlsafe(32)
            html = login_page("/auth/login", csrf, code, next_path, failed=status == 403, locked=status == 429)
            extra = [self._cookie(csrf, CSRF_COOKIE, AUTH_WINDOW)]
            if status == 429:
                extra.append(("Retry-After", str(AUTH_WINDOW)))
            # With no-referrer a browser sends `Origin: null` on the form POST and the origin check
            # fails; the form page loads nothing from other origins, so same-origin leaks nothing.
            return self._send(status, html, headers=extra, referrer="same-origin")

        def _fail(self, status: int, reason: str):
            """A refused login POST is audited and counted like a wrong code."""
            _, limited = auth.redeem("", self._ip(), csrf_ok=False, failure_reason=reason)
            return self._send(429 if limited == 429 else status, f"{status}\n", "text/plain")

        # --- methods ----------------------------------------------------------------------

        def do_HEAD(self):
            self.do_GET()

        def do_POST(self):
            url = urlsplit(self.path)
            if not public or url.path != "/auth/login":
                return self._send(405, "method not allowed\n", "text/plain")
            try:
                if self._host() != pub.host:
                    return self._fail(403, "host")
                if self._cross_site_blocked():
                    return self._fail(403, "origin")
                if url.query:
                    return self._fail(400, "query")  # codes belong in bodies, never in URLs of a POST
                length = int(self.headers.get("Content-Length") or 0)
                if length > MAX_FORM:
                    return self._fail(413, "size")
                form = parse_qsl(self.rfile.read(length).decode("utf-8", "replace"), keep_blank_values=True)
                fields: dict[str, list[str]] = {}
                for k, v in form:
                    fields.setdefault(k, []).append(v)
                csrf = (fields.get("csrf") or [""])[0]
                cookies = self._cookies(CSRF_COOKIE)
                origin_ok = self.headers.get("Origin") == pub.origin
                csrf_ok = (origin_ok and len(cookies) == 1 and bool(TOKEN_RE.fullmatch(cookies[0]))
                           and bool(TOKEN_RE.fullmatch(csrf)) and hmac.compare_digest(csrf, cookies[0]))
                codes = fields.get("code") or []
                token, status = auth.redeem(codes[0] if len(codes) == 1 else "", self._ip(), csrf_ok,
                                            "csrf" if origin_ok else "origin")
            except (OSError, ValueError) as e:
                print(f"devtrace auth: {type(e).__name__}: {e}", file=sys.stderr, flush=True)
                return self._send(503, "auth storage unavailable\n", "text/plain")
            if status != 200:
                return self._login_form(status, next_path=_safe_next((fields.get("next") or ["/"])[0]))
            nxt = _safe_next((fields.get("next") or ["/"])[0])
            return self._send(303, "", "text/plain", headers=[
                ("Location", pub.prefix + nxt),
                self._cookie(token, SESSION_COOKIE, int(auth.session_seconds)),
                self._cookie("", CSRF_COOKIE, 0),
            ])

        def do_GET(self):
            url = urlsplit(self.path)
            if url.path == "/healthz":
                return self._send(200, "ok\n", "text/plain")
            if public:
                if self._host() != pub.host or self._cross_site_blocked():
                    return self._send(403, "forbidden\n", "text/plain")
                query = dict(parse_qsl(url.query))
                try:
                    authed = self._authenticated()
                except (OSError, ValueError):
                    return self._send(503, "auth storage unavailable\n", "text/plain")
                if url.path == "/auth/login" or not authed:
                    rest = {k: v for k, v in query.items() if k != "code"}
                    nxt = "/" if url.path == "/auth/login" else url.path + ("?" + urlencode(rest) if rest else "")
                    return self._login_form(200 if url.path == "/auth/login" or url.path == "/" else 401,
                                            code=query.get("code", "")[:64], next_path=_safe_next(nxt))
            elif cfg.allow_logins:
                if self.headers.get("Tailscale-User-Login", "") not in cfg.allow_logins:
                    return self._send(403, "forbidden\n", "text/plain")
            if url.path == "/ui.js":
                return self._send(200, UI_JS, "text/javascript; charset=utf-8")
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
                    body = f"<pre>{esc(tb)}</pre>" if not public else "<p>Подробности в журнале сервиса.</p>"
                    return self._send(500, page("Ошибка", f"<h1>Ошибка</h1>{body}"))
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


def _bind(listen_unix: str | None, host_port, handler):
    if listen_unix:
        os.makedirs(os.path.dirname(listen_unix), mode=0o700, exist_ok=True)
        if os.path.exists(listen_unix):
            os.unlink(listen_unix)
        old = os.umask(0o077)
        try:
            return ThreadingUnixHTTPServer(listen_unix, handler)
        finally:
            os.umask(old)
    srv = ThreadingHTTPServer(host_port, handler)
    srv.daemon_threads = True
    return srv


def serve(cfg: Config, collector):
    """The tailnet listener."""
    return _bind(cfg.unix_path, None if cfg.unix_path else cfg.host_port, make_handler(cfg, collector))


def serve_public(cfg: Config, collector, auth: Auth):
    """The public (Funnel) listener, or None when not configured."""
    if not cfg.public.listen:
        return None
    return _bind(cfg.public.unix_path, None, make_handler(cfg, collector, public=True, auth=auth))


class UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, path: str, timeout: float = 60):
        super().__init__("localhost", timeout=timeout)
        self.unix_path = path

    def connect(self):
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(self.timeout)
        s.connect(self.unix_path)
        self.sock = s


def fetch(base: str, path: str, headers: dict | None = None, timeout: float = 60, method: str = "GET",
          body: bytes | None = None) -> tuple[int, bytes]:
    """A request over TCP (`http://host:port`) or a unix socket (`unix:/path`)."""
    status, data, _ = fetch_full(base, path, headers, timeout, method, body)
    return status, data


def fetch_full(base: str, path: str, headers: dict | None = None, timeout: float = 60, method: str = "GET",
               body: bytes | None = None):
    if base.startswith("unix:"):
        conn = UnixHTTPConnection(base[5:], timeout)
    else:
        u = urlsplit(base)
        conn = http.client.HTTPConnection(u.hostname, u.port, timeout=timeout)
    try:
        conn.request(method, path, body=body, headers=headers or {})
        r = conn.getresponse()
        return r.status, r.read(), r.getheaders()
    finally:
        conn.close()

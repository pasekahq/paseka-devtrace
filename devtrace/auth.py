"""One-time-code login of the public listener, the same scheme as Pulse (body-dashboard).

A code is issued only on the host (`python -m devtrace otp issue`): 10 characters of a 32-letter
alphabet (50 random bits), valid 10 minutes, one outstanding code at a time, stored as a SHA-256
digest. Redeeming it gives a 14-day session token, also stored as a digest. Failures are limited
per client IP (5) and globally (30) per 10-minute window. Every issue, login, failure and revoke
is audited without codes, tokens or URLs; `otp notify` tells the owner's inbox about each login."""

from __future__ import annotations

import hashlib
import hmac
import os
import re
import secrets
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

AUTH_WINDOW = 600
OTP_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{43}")
LIMITS = (("ip:", 5), ("global", 30))

SCHEMA = """
CREATE TABLE IF NOT EXISTS otp (id INTEGER PRIMARY KEY CHECK (id=1), digest TEXT NOT NULL, expires REAL NOT NULL);
CREATE TABLE IF NOT EXISTS sessions (digest TEXT PRIMARY KEY, expires REAL NOT NULL);
CREATE TABLE IF NOT EXISTS limits (bucket TEXT PRIMARY KEY, failures INTEGER NOT NULL, expires REAL NOT NULL);
CREATE TABLE IF NOT EXISTS audit (id TEXT PRIMARY KEY, at REAL NOT NULL, kind TEXT NOT NULL, ip TEXT NOT NULL,
  reason TEXT NOT NULL DEFAULT '', notified INTEGER NOT NULL DEFAULT 0);
"""


class Auth:
    def __init__(self, directory: str, session_seconds: int = 14 * 86400, clock=time.time):
        self.dir = Path(directory)
        self.session_seconds = session_seconds
        self.clock = clock

    @contextmanager
    def db(self):
        self.dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        st = self.dir.stat()
        if self.dir.is_symlink() or st.st_uid != os.getuid() or st.st_mode & 0o077:
            raise PermissionError(f"{self.dir} must be owner-only")
        path = self.dir / "auth.sqlite3"
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            os.close(fd)
        except FileExistsError:
            pass
        st = path.lstat()
        if path.is_symlink() or st.st_uid != os.getuid() or st.st_mode & 0o077:
            raise PermissionError(f"{path} must be owner-only")
        conn = sqlite3.connect(path, timeout=3, isolation_level=None)
        try:
            conn.execute("PRAGMA synchronous=FULL")
            conn.executescript(SCHEMA)
            yield conn
        finally:
            conn.close()

    @staticmethod
    def digest(value: str) -> str:
        return hashlib.sha256(value.encode()).hexdigest()

    @staticmethod
    def normalize(code: str) -> str:
        return re.sub(r"[\s-]+", "", code).upper().translate(str.maketrans({"O": "0", "I": "1", "L": "1"}))

    def _event(self, conn, kind: str, ip: str = "local", reason: str = "") -> None:
        conn.execute("INSERT INTO audit (id, at, kind, ip, reason) VALUES (?,?,?,?,?)",
                     (secrets.token_hex(16), self.clock(), kind, ip, reason))

    def issue(self, replace_existing: bool = True) -> str | None:
        raw = "".join(secrets.choice(OTP_ALPHABET) for _ in range(10))
        code = raw[:5] + "-" + raw[5:]
        with self.db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                now = self.clock()
                if not replace_existing and conn.execute("SELECT 1 FROM otp WHERE expires>?", (now,)).fetchone():
                    conn.execute("ROLLBACK")
                    return None
                conn.execute("INSERT OR REPLACE INTO otp VALUES (1, ?, ?)", (self.digest(self.normalize(code)), now + AUTH_WINDOW))
                conn.execute("DELETE FROM sessions WHERE expires<=?", (now,))
                conn.execute("DELETE FROM limits WHERE expires<=?", (now,))
                self._event(conn, "issued")
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
        return code

    def redeem(self, code: str, ip: str, csrf_ok: bool = True, failure_reason: str = "csrf") -> tuple[str | None, int]:
        """(session token, 200) or (None, 403 | 429)."""
        with self.db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                now = self.clock()
                conn.execute("DELETE FROM limits WHERE expires<=?", (now,))
                buckets = [(("ip:" + ip) if name == "ip:" else name, maximum) for name, maximum in LIMITS]
                for bucket, maximum in buckets:
                    row = conn.execute("SELECT failures FROM limits WHERE bucket=?", (bucket,)).fetchone()
                    if row and row[0] >= maximum:
                        self._event(conn, "blocked", ip, "locked")
                        conn.execute("COMMIT")
                        return None, 429
                row = conn.execute("SELECT digest, expires FROM otp WHERE id=1").fetchone()
                match = hmac.compare_digest(self.digest(self.normalize(code)), row[0] if row else "0" * 64)
                if not (csrf_ok and match and row and row[1] > now):
                    for bucket, _ in buckets:
                        conn.execute("INSERT INTO limits VALUES (?, 1, ?) ON CONFLICT(bucket) DO UPDATE SET failures=failures+1",
                                     (bucket, now + AUTH_WINDOW))
                    reason = failure_reason if not csrf_ok else ("consumed" if not row else "expired" if row[1] <= now else "mismatch")
                    self._event(conn, "failed", ip, reason)
                    conn.execute("COMMIT")
                    return None, 403
                token = secrets.token_urlsafe(32)
                conn.execute("DELETE FROM otp WHERE id=1")
                conn.execute("DELETE FROM sessions WHERE expires<=?", (now,))
                conn.execute("INSERT INTO sessions VALUES (?, ?)", (self.digest(token), now + self.session_seconds))
                self._event(conn, "login", ip)
                conn.execute("COMMIT")
                return token, 200
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

    def valid(self, token: str | None) -> bool:
        if not token or not TOKEN_RE.fullmatch(token):
            return False
        d = self.digest(token)
        with self.db() as conn:
            row = conn.execute("SELECT digest, expires FROM sessions WHERE digest=?", (d,)).fetchone()
        return bool(row and hmac.compare_digest(d, row[0]) and row[1] > self.clock())

    def revoke_all(self) -> None:
        with self.db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("DELETE FROM sessions")
            conn.execute("DELETE FROM otp")
            self._event(conn, "revoked")
            conn.execute("COMMIT")

    def pending_logins(self) -> list[tuple[str, float, str]]:
        with self.db() as conn:
            return conn.execute("SELECT id, at, ip FROM audit WHERE kind='login' AND notified=0 ORDER BY at").fetchall()

    def mark_notified(self, ident: str) -> None:
        with self.db() as conn:
            conn.execute("UPDATE audit SET notified=1 WHERE id=?", (ident,))

    def recent(self, limit: int = 50) -> list[tuple]:
        with self.db() as conn:
            return conn.execute("SELECT at, kind, ip, reason FROM audit ORDER BY at DESC LIMIT ?", (limit,)).fetchall()


def notify(auth: Auth, inbox_lib: str, owner_inbox: str, origin: str) -> int:
    """Publish one owner-inbox event per unnotified login, idempotent by audit id (as Pulse does)."""
    import sys

    sys.path.insert(0, inbox_lib)
    from inbox import Inbox  # the secretary's event inbox library

    inbox = Inbox(owner_inbox)
    sent = 0
    for ident, at, ip in auth.pending_logins():
        when = datetime.fromtimestamp(at, timezone.utc).isoformat()
        packet = inbox.packet(
            "task_result", "devtrace-login:" + ident,
            f"Безопасность devtrace: успешный публичный вход по одноразовому коду ({origin}). IP: {ip}. "
            f"Время UTC: {when}. Если это не владелец, отозвать сессии: python3 -m devtrace otp revoke-all.", at)
        inbox.publish(packet)
        auth.mark_notified(ident)
        sent += 1
    return sent

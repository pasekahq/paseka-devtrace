"""Config: one TOML file, every key optional except the source paths you want to read."""

from __future__ import annotations

import tomllib
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class Thresholds:
    ctx_tokens: int = 150_000          # whole input of one model call
    tool_result_bytes: int = 20_000    # one tool result
    tool_gap_seconds: float = 30.0     # time between two model calls of a turn (tools + overhead)
    head_tool_seconds: float = 60.0    # one tool call of a hive head
    steps_per_turn: int = 15
    cache_write_tokens: int = 20_000   # cache rewrite on a step after the first
    run_seconds: float = 1800.0        # one hive run
    card_retries: int = 3


@dataclass
class Sources:
    engine_journal: str = ""
    engine_trace: str = ""             # engine.trace_file of ulei (ADR-0092); empty = off
    qb_usage: str = ""
    hive_db: str = ""
    # journald units; system units are matched by _SYSTEMD_UNIT, user units by _SYSTEMD_USER_UNIT
    log_units: list[str] = field(default_factory=list)
    log_user_units: list[str] = field(default_factory=list)
    journalctl: str = "journalctl"


@dataclass
class Public:
    """The public listener behind Tailscale Funnel: every request needs a one-time-code session."""
    listen: str = ""                   # "unix:/path"; empty = no public listener
    origin: str = ""                   # exact https origin the browser sees, e.g. https://host.ts.net:10000
    prefix: str = "/devtrace"          # Funnel path; Funnel strips it before forwarding
    auth_dir: str = ""                 # auth.sqlite3 lives here (owner-only)
    session_days: float = 14.0
    inbox_lib: str = ""                # the secretary's event_inbox library, for `otp notify`
    owner_inbox: str = ""

    @property
    def unix_path(self) -> str | None:
        return self.listen[5:] if self.listen.startswith("unix:") else None

    @property
    def host(self) -> str:
        return self.origin.split("://", 1)[-1]


@dataclass
class Config:
    listen: str = "127.0.0.1:8799"
    index: str = "devtrace.sqlite3"
    poll_seconds: float = 10.0
    backfill_days: float = 7.0
    log_backfill_days: float = 1.0
    retention_days: float = 30.0
    allow_logins: list[str] = field(default_factory=list)  # Tailscale-User-Login values
    tz: str = ""  # IANA name; empty = the host's local time
    sources: Sources = field(default_factory=Sources)
    thresholds: Thresholds = field(default_factory=Thresholds)
    public: Public = field(default_factory=Public)
    path: str = ""

    @property
    def unix_path(self) -> str | None:
        """`listen = "unix:/path"` serves on a unix socket with mode 0600."""
        return self.listen[5:] if self.listen.startswith("unix:") else None

    @property
    def host_port(self) -> tuple[str, int]:
        host, _, port = self.listen.rpartition(":")
        return host or "127.0.0.1", int(port)

    @property
    def base_url(self) -> str:
        return f"unix:{self.unix_path}" if self.unix_path else "http://%s:%d" % self.host_port


def _fill(obj, data: dict, where: str):
    for key, value in data.items():
        if not hasattr(obj, key):
            raise ValueError(f"config: unknown key {where}{key}")
        current = getattr(obj, key)
        if isinstance(current, (Sources, Thresholds, Public)):
            if not isinstance(value, dict):
                raise ValueError(f"config: {where}{key} must be a table")
            _fill(current, value, f"{where}{key}.")
            continue
        if isinstance(current, float) and isinstance(value, int):
            value = float(value)
        if type(current) is not type(value):
            raise ValueError(f"config: {where}{key} must be {type(current).__name__}, got {value!r}")
        setattr(obj, key, value)


def load(path: str) -> Config:
    data = tomllib.loads(Path(path).read_text())
    cfg = Config()
    _fill(cfg, data, "")
    cfg.path = str(path)
    if not cfg.unix_path:
        cfg.host_port  # validates listen
    p = cfg.public
    if p.listen:
        if not p.unix_path:
            raise ValueError("config: public.listen must be unix:/path (a TCP port would be reachable by every local user)")
        if not p.origin.startswith("https://"):
            raise ValueError("config: public.origin must be the exact https origin")
        if not p.auth_dir:
            raise ValueError("config: public.auth_dir is required")
        if not (p.prefix.startswith("/") and not p.prefix.endswith("/")):
            raise ValueError("config: public.prefix must look like /devtrace")
    return cfg

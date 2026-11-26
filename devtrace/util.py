"""Small shared helpers: time, sizes, HTML escaping, read-only SQLite."""

from __future__ import annotations

import html
import json
import re
import sqlite3
import time
from datetime import datetime, timezone

_TZ = None  # set by set_tz


def set_tz(name: str) -> None:
    global _TZ
    if name:
        from zoneinfo import ZoneInfo

        _TZ = ZoneInfo(name)
    else:
        _TZ = None


def now() -> float:
    return time.time()


def dt(ts: float | None) -> datetime | None:
    if ts is None:
        return None
    d = datetime.fromtimestamp(ts, timezone.utc)
    return d.astimezone(_TZ) if _TZ else d.astimezone()


def fmt_ts(ts: float | None, seconds: bool = True) -> str:
    d = dt(ts)
    if d is None:
        return "—"
    today = dt(time.time()).date()
    clock = d.strftime("%H:%M:%S" if seconds else "%H:%M")
    return clock if d.date() == today else d.strftime("%d.%m ") + clock


def fmt_dur(seconds: float | None) -> str:
    if seconds is None:
        return "—"
    s = float(seconds)
    if s < 0:
        return "−" + fmt_dur(-s)
    if s < 1:
        return f"{s * 1000:.0f} мс"
    if s < 60:
        return f"{s:.1f} с"
    if s < 3600:
        return f"{int(s // 60)} мин {int(s % 60):02d} с"
    return f"{int(s // 3600)} ч {int(s % 3600 // 60):02d} мин"


def fmt_int(n: float | int | None) -> str:
    if n is None:
        return "—"
    return f"{int(n):,}".replace(",", " ")


def fmt_tok(n: float | int | None) -> str:
    if n is None:
        return "—"
    n = int(n)
    if n >= 1_000_000:
        return f"{n / 1e6:.1f}M"
    if n >= 10_000:
        return f"{n / 1000:.0f}k"
    if n >= 1000:
        return f"{n / 1000:.1f}k"
    return str(n)


def fmt_bytes(n: int | None) -> str:
    if n is None:
        return "—"
    if n >= 1 << 20:
        return f"{n / (1 << 20):.1f} МБ"
    if n >= 1024:
        return f"{n / 1024:.1f} КБ"
    return f"{n} Б"


def fmt_usd(x: float | None) -> str:
    if not x:
        return "—"
    return f"${x:.2f}" if x >= 0.1 else f"${x:.3f}"


def esc(s) -> str:
    return html.escape("" if s is None else str(s), quote=True)


CARD_RE = re.compile(r"\bh_[0-9a-f]{8}\b")


def esc_link_cards(s: str) -> str:
    """Escape text and turn hive card ids into links."""
    out, last = [], 0
    for m in CARD_RE.finditer(s):
        out.append(esc(s[last : m.start()]))
        out.append(f'<a href="/card/{m.group(0)}">{m.group(0)}</a>')
        last = m.end()
    out.append(esc(s[last:]))
    return "".join(out)


def jloads(s, default=None):
    if s is None:
        return default
    try:
        return json.loads(s)
    except (ValueError, TypeError):
        return default


def jdump(v, indent: int | None = 1) -> str:
    return json.dumps(v, ensure_ascii=False, indent=indent)


def ro_connect(path: str, busy_ms: int = 2000) -> sqlite3.Connection:
    """Open a product database read-only. Statements are autocommit, so a read holds its
    shared lock only while the statement runs; callers fetch rows at once."""
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=busy_ms / 1000, check_same_thread=False)
    conn.execute(f"PRAGMA busy_timeout={int(busy_ms)}")
    conn.execute("PRAGMA query_only=1")
    return conn


def truncate(s: str, limit: int) -> tuple[str, bool]:
    if len(s) <= limit:
        return s, False
    return s[:limit], True

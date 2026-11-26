"""Collectors: each source is read incrementally from a cursor kept in the index.

- qb usage ledger: file offset and inode, rotation followed through `<file>.<stamp>`;
- hive.db: `events.id` and `runs.id`, open runs refreshed until they end, touched cards copied;
- journald: the journal cursor of the listed units;
- engine journal: the highest message `n`; every turn with a newer message is summarized again.

Product databases are opened read-only and read in short statements."""

from __future__ import annotations

import glob
import json
import os
import re
import sqlite3
import subprocess
import threading
import time
import traceback

from . import detect, index, journal
from .config import Config
from .util import jloads, now, ro_connect

ENGINE_ID = re.compile(r"^s\d+-t\d+-\d+(-[0-9a-f]+)?$")
LEDGER_COLS = ("at", "duration_ms", "request_id", "client", "route", "step", "login", "model", "outcome",
               "stop", "error", "input", "output", "cache_read", "cache_write", "usd")
RUN_COLS = ("id", "card_id", "round", "role", "vendor", "model", "effort", "status", "started_at", "ended_at",
            "duration_s", "exit_code", "outcome", "verdict", "tokens_in", "tokens_out", "run_dir", "error")
CARD_COLS = ("id", "title", "kind", "card_class", "state", "step", "round", "source", "created_by", "created_at",
             "updated_at", "finished_at", "block_reason", "wait_reason")
BATCH = 2000
MAX_ROWS_PER_POLL = 50_000


# --- qb usage ledger -----------------------------------------------------------------------

def _rotated(path: str) -> list[tuple[int, str]]:
    out = []
    for f in glob.glob(glob.escape(path) + ".*"):
        stamp = f[len(path) + 1:]
        if stamp.isdigit():
            out.append((int(stamp), f))
    return sorted(out)


def _read_lines(path: str, offset: int) -> tuple[list[bytes], int]:
    with open(path, "rb") as fh:
        fh.seek(offset)
        data = fh.read()
    end = data.rfind(b"\n")
    if end < 0:
        return [], offset
    return data[: end + 1].splitlines(), offset + end + 1


def ingest_ledger(conn: sqlite3.Connection, cfg: Config) -> int:
    path = cfg.sources.qb_usage
    if not path or not os.path.exists(path):
        return 0
    cutoff = now() - cfg.backfill_days * 86400
    cur = jloads(index.get_cursor(conn, "ledger"), None)
    st = os.stat(path)
    todo: list[tuple[str, int]] = []
    if not cur:
        todo += [(f, 0) for stamp, f in _rotated(path) if stamp >= cutoff]
        todo.append((path, 0))
    elif cur["ino"] == st.st_ino:
        todo.append((path, cur["off"] if st.st_size >= cur["off"] else 0))
    else:
        for _, f in _rotated(path):
            try:
                if os.stat(f).st_ino == cur["ino"]:
                    todo.append((f, cur["off"]))
            except FileNotFoundError:
                pass
        todo.append((path, 0))
    added, buckets = 0, set()
    off = 0
    for f, start in todo:
        lines, off = _read_lines(f, start)
        for raw in lines:
            o = jloads(raw, None)
            if not isinstance(o, dict) or "at" not in o or o["at"] < cutoff:
                continue
            row = [o.get(k) for k in LEDGER_COLS] + [json.dumps(o.get("tools") or [], ensure_ascii=False), 1 if o.get("batch") else 0]
            conn.execute(
                f"INSERT INTO ledger ({','.join(LEDGER_COLS)}, tools, batch) VALUES ({','.join('?' * (len(LEDGER_COLS) + 2))})",
                row,
            )
            added += 1
            rid = o.get("request_id") or ""
            if not ENGINE_ID.match(rid):
                buckets.add((o.get("client"), o.get("route"), int(o["at"] // 3600 * 3600)))
    index.set_cursor(conn, "ledger", json.dumps({"ino": st.st_ino, "off": off}))
    for client, route, hour in buckets:
        _ledger_bucket_flags(conn, cfg, client, route, hour)
    return added


def _ledger_bucket_flags(conn, cfg: Config, client, route, hour: int) -> None:
    """Flags of the non-engine model calls, one per client, route and hour."""
    th = cfg.thresholds
    rows = conn.execute(
        "SELECT * FROM ledger WHERE client IS ? AND route IS ? AND at>=? AND at<?", (client, route, hour, hour + 3600)
    ).fetchall()
    rows = [dict(r) for r in rows if not ENGINE_ID.match(r["request_id"] or "")]
    ref = f"{client}/{route}/{hour}"
    flags = []
    big = [r for r in rows if (r["input"] or 0) + (r["cache_read"] or 0) + (r["cache_write"] or 0) >= th.ctx_tokens]
    if big:
        top = max(big, key=lambda r: (r["input"] or 0) + (r["cache_read"] or 0) + (r["cache_write"] or 0))
        f = detect.ledger_flag(top, th)
        if f and f["kind"] == "ctx_big":
            f["title"] = f"{client}/{route}: {len(big)} из {len(rows)} вызовов за час с контекстом ≥ {th.ctx_tokens // 1000}k, " + f["title"].split(": ", 1)[1]
            f["ts"] = max(r["at"] for r in big)
            flags.append(f)
    bad = [r for r in rows if r["outcome"] not in (None, "ok")]
    if bad:
        f = detect.ledger_flag(bad[-1], th)
        if f:
            f["title"] = f"{len(bad)} неудачных вызовов за час; последний — " + f["title"]
            flags.append(f)
    index.replace_flags(conn, "qb", ref, flags)


# --- engine trace (ulei ADR-0087) ------------------------------------------------------------

TRACE_VERSION = 1


def ingest_trace(conn: sqlite3.Connection, cfg: Config) -> int:
    """Tail `engine.trace_file`; the engine renames it to `<file>.1` at 64 MiB."""
    path = cfg.sources.engine_trace
    if not path or not os.path.exists(path):
        return 0
    rotated = path + ".1"
    cutoff = now() - cfg.backfill_days * 86400
    cur = jloads(index.get_cursor(conn, "trace"), None)
    st = os.stat(path)
    todo: list[tuple[str, int]] = []
    if not cur:
        if os.path.exists(rotated):
            todo.append((rotated, 0))
        todo.append((path, 0))
    elif cur["ino"] == st.st_ino:
        todo.append((path, cur["off"] if st.st_size >= cur["off"] else 0))
    else:
        try:
            if os.stat(rotated).st_ino == cur["ino"]:
                todo.append((rotated, cur["off"]))
        except FileNotFoundError:
            pass
        todo.append((path, 0))
    added = off = 0
    for f, start in todo:
        lines, off = _read_lines(f, start)
        for raw in lines:
            o = jloads(raw, None)
            if not isinstance(o, dict) or o.get("v") != TRACE_VERSION or not isinstance(o.get("at"), (int, float)):
                continue
            kind = o.get("kind")
            if o["at"] < cutoff and kind != "tools":
                continue
            conn.execute(
                "INSERT INTO trace (at, kind, session, turn, request_id, hash, line) VALUES (?,?,?,?,?,?,?)",
                (o["at"], kind, o.get("session"), o.get("turn"), o.get("request_id"),
                 o.get("hash") if kind == "tools" else o.get("tools_hash"), raw.decode("utf-8", "replace")),
            )
            added += 1
    index.set_cursor(conn, "trace", json.dumps({"ino": st.st_ino, "off": off}))
    return added


# --- hive ------------------------------------------------------------------------------------

def _columns(h: sqlite3.Connection, table: str) -> set[str]:
    return {r[1] for r in h.execute(f"PRAGMA table_info({table})")}


def _first_id_since(h: sqlite3.Connection, table: str, col: str, cutoff: float) -> int:
    lo = h.execute(f"SELECT min(id) FROM {table}").fetchone()[0]
    hi = h.execute(f"SELECT max(id) FROM {table}").fetchone()[0]
    if lo is None:
        return 0
    while lo < hi:
        mid = (lo + hi) // 2
        r = h.execute(f"SELECT {col} FROM {table} WHERE id>=? ORDER BY id LIMIT 1", (mid,)).fetchone()
        if r is None or r[0] is None or r[0] >= cutoff:
            hi = mid
        else:
            lo = mid + 1
    return lo


def ingest_hive(conn: sqlite3.Connection, cfg: Config) -> int:
    path = cfg.sources.hive_db
    if not path or not os.path.exists(path):
        return 0
    h = ro_connect(path)
    try:
        cutoff = now() - cfg.backfill_days * 86400
        touched: set[str] = set()
        added = 0
        # events
        last = index.get_cursor(conn, "hive_events")
        last = int(last) if last else _first_id_since(h, "events", "at", cutoff) - 1
        while added < MAX_ROWS_PER_POLL:
            rows = h.execute(
                "SELECT id, card_id, at, kind, actor, substr(data, 1, 4000) FROM events WHERE id>? ORDER BY id LIMIT ?",
                (last, BATCH),
            ).fetchall()
            for r in rows:
                conn.execute("INSERT OR REPLACE INTO hive_events (id, card_id, at, kind, actor, data) VALUES (?,?,?,?,?,?)", r)
                if r[1]:
                    touched.add(r[1])
            added += len(rows)
            if rows:
                last = rows[-1][0]
            if len(rows) < BATCH:
                break
        index.set_cursor(conn, "hive_events", last)
        # runs: new ones, then the open ones again
        cols = [c for c in RUN_COLS if c in _columns(h, "runs")]
        sel = ", ".join(c if c != "error" else "substr(error, 1, 1000)" for c in cols)
        last_run = index.get_cursor(conn, "hive_runs")
        last_run = int(last_run) if last_run else _first_id_since(h, "runs", "started_at", cutoff) - 1
        while True:
            rows = h.execute(f"SELECT {sel} FROM runs WHERE id>? ORDER BY id LIMIT ?", (last_run, BATCH)).fetchall()
            _put_runs(conn, cols, rows, touched)
            added += len(rows)
            if rows:
                last_run = rows[-1][0]
            if len(rows) < BATCH:
                break
        index.set_cursor(conn, "hive_runs", last_run)
        open_ids = [r[0] for r in conn.execute("SELECT id FROM hive_runs WHERE ended_at IS NULL")]
        for i in range(0, len(open_ids), 500):
            chunk = open_ids[i : i + 500]
            rows = h.execute(f"SELECT {sel} FROM runs WHERE id IN ({','.join('?' * len(chunk))})", chunk).fetchall()
            _put_runs(conn, cols, rows, touched)
        # cards
        ccols = [c for c in CARD_COLS if c in _columns(h, "cards")]
        ids = sorted(touched)
        for i in range(0, len(ids), 500):
            chunk = ids[i : i + 500]
            rows = h.execute(f"SELECT {', '.join(ccols)} FROM cards WHERE id IN ({','.join('?' * len(chunk))})", chunk).fetchall()
            for r in rows:
                rec = dict(zip(ccols, r))
                rec["last_event"] = conn.execute("SELECT max(at) FROM hive_events WHERE card_id=?", (rec["id"],)).fetchone()[0] or rec.get("updated_at")
                keys = list(rec)
                conn.execute(
                    f"INSERT OR REPLACE INTO hive_cards ({', '.join(keys)}, flags) VALUES ({','.join('?' * len(keys))}, 0)",
                    [rec[k] for k in keys],
                )
                _card_flags(conn, cfg, rec["id"])
        return added
    finally:
        h.close()


def _put_runs(conn, cols, rows, touched: set) -> None:
    for r in rows:
        rec = dict(zip(cols, r))
        keys = list(rec)
        conn.execute(f"INSERT OR REPLACE INTO hive_runs ({', '.join(keys)}) VALUES ({','.join('?' * len(keys))})", [rec[k] for k in keys])
        if rec.get("card_id"):
            touched.add(rec["card_id"])


def _card_flags(conn, cfg: Config, card_id: str) -> None:
    events = conn.execute("SELECT * FROM hive_events WHERE card_id=? ORDER BY id", (card_id,)).fetchall()
    runs = conn.execute("SELECT * FROM hive_runs WHERE card_id=? ORDER BY id", (card_id,)).fetchall()
    n = index.replace_flags(conn, "card", card_id, detect.card_flags(card_id, events, runs, cfg.thresholds))
    conn.execute("UPDATE hive_cards SET flags=? WHERE id=?", (n, card_id))


# --- journald ------------------------------------------------------------------------------

def ingest_logs(conn: sqlite3.Connection, cfg: Config) -> int:
    s = cfg.sources
    if not s.log_units and not s.log_user_units:
        return 0
    args = [s.journalctl, "-o", "json", "--no-pager", "-q"]
    cursor = index.get_cursor(conn, "logs")
    if cursor:
        args += ["--after-cursor", cursor]
    else:
        args += ["--since", f"@{int(now() - cfg.log_backfill_days * 86400)}"]
    groups = []
    if s.log_units:
        groups.append([f"_SYSTEMD_UNIT={u if '.' in u else u + '.service'}" for u in s.log_units])
    if s.log_user_units:
        groups.append([f"_SYSTEMD_USER_UNIT={u if '.' in u else u + '.service'}" for u in s.log_user_units])
    for i, g in enumerate(groups):
        if i:
            args.append("+")
        args += g
    out = subprocess.run(args, capture_output=True, timeout=30).stdout
    added, last_cursor = 0, cursor
    for raw in out.splitlines():
        o = jloads(raw, None)
        if not isinstance(o, dict):
            continue
        msg = o.get("MESSAGE")
        if isinstance(msg, list):  # non-UTF-8 message: list of byte values
            msg = bytes(x for x in msg if isinstance(x, int)).decode("utf-8", "replace")
        unit = o.get("_SYSTEMD_USER_UNIT") or o.get("_SYSTEMD_UNIT") or o.get("SYSLOG_IDENTIFIER")
        ts = int(o.get("__REALTIME_TIMESTAMP", 0)) / 1e6
        prio = int(o.get("PRIORITY", 6)) if str(o.get("PRIORITY", "6")).isdigit() else 6
        conn.execute("INSERT INTO logs (ts, unit, prio, message) VALUES (?,?,?,?)", (ts, unit, prio, (msg or "")[:4000]))
        added += 1
        last_cursor = o.get("__CURSOR", last_cursor)
    if last_cursor:
        index.set_cursor(conn, "logs", last_cursor)
    return added


# --- engine journal -------------------------------------------------------------------------

def summarize_turn(conn: sqlite3.Connection, j: sqlite3.Connection, cfg: Config, sid: int, turn: int) -> None:
    t = journal.build_turn(j, conn, sid, turn)
    if t is None:
        return
    lo, hi = (t.start or t.end or 0) - 3, (t.end or t.start or 0) + 2
    logs = conn.execute("SELECT * FROM logs WHERE ts>=? AND ts<=? ORDER BY ts", (lo, hi)).fetchall()
    flags = detect.turn_flags(t, cfg.thresholds, logs)
    n = index.replace_flags(conn, "turn", f"{sid}/{turn}", flags)
    tools: dict[str, int] = {}
    for s in t.steps:
        for c in s.tool_calls():
            tools[c.get("name", "?")] = tools.get(c.get("name", "?"), 0) + 1
    inp = t.input
    preview = (inp.text() if inp else "")[:240]
    conn.execute(
        "INSERT OR REPLACE INTO turns (session, turn, key, start, end, steps, ctx_max, out_sum, usd, model_ms, tools, preview, flags) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (sid, turn, t.key, t.start, t.end, len(t.steps), max((s.ctx or 0 for s in t.steps), default=0),
         sum(int(s.usage.get("output", 0)) for s in t.steps), sum(s.usd for s in t.steps),
         sum(s.model_ms for s in t.steps), json.dumps(tools, ensure_ascii=False), preview, n),
    )


def ingest_turns(conn: sqlite3.Connection, cfg: Config) -> int:
    path = cfg.sources.engine_journal
    if not path or not os.path.exists(path):
        return 0
    j = ro_connect(path)
    try:
        last = int(index.get_cursor(conn, "journal_n", "-1"))
        pairs, top = journal.changed_turns(j, last)
        # turns summarized before their ledger lines arrived
        late = conn.execute(
            "SELECT session, turn FROM turns WHERE start IS NULL AND steps>0 AND end>?", (now() - 3600,)
        ).fetchall()
        # turns whose trace lines arrived since the last pass
        last_trace = int(index.get_cursor(conn, "trace_turns", "0"))
        traced = conn.execute(
            "SELECT DISTINCT session, turn FROM trace WHERE id>? AND kind!='tools' AND session IS NOT NULL", (last_trace,)
        ).fetchall()
        top_trace = conn.execute("SELECT max(id) FROM trace").fetchone()[0] or last_trace
        known = {(r[0], r[1]) for r in conn.execute("SELECT session, turn FROM turns")} if traced else set()
        todo = sorted(set(pairs) | {(r[0], r[1]) for r in late} | ({(r[0], r[1]) for r in traced} & known))
        for sid, turn in todo:
            summarize_turn(conn, j, cfg, sid, turn)
        index.set_cursor(conn, "journal_n", top)
        index.set_cursor(conn, "trace_turns", top_trace)
        return len(todo)
    finally:
        j.close()


# --- retention and the loop ------------------------------------------------------------------

def retention(conn: sqlite3.Connection, cfg: Config) -> None:
    cutoff = now() - cfg.retention_days * 86400
    conn.execute("DELETE FROM ledger WHERE at<?", (cutoff,))
    conn.execute("DELETE FROM hive_events WHERE at<?", (cutoff,))
    conn.execute("DELETE FROM hive_runs WHERE started_at<?", (cutoff,))
    conn.execute("DELETE FROM hive_cards WHERE last_event<?", (cutoff,))
    conn.execute("DELETE FROM logs WHERE ts<?", (cutoff,))
    conn.execute("DELETE FROM flags WHERE ts<?", (cutoff,))
    conn.execute("DELETE FROM trace WHERE at<? AND kind!='tools'", (cutoff,))


def checkpoint(conn: sqlite3.Connection) -> None:
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")


SOURCES = (("ledger", ingest_ledger), ("trace", ingest_trace), ("hive", ingest_hive), ("logs", ingest_logs),
           ("turns", ingest_turns))


class Collector:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.conn = index.connect(cfg.index)
        self.status: dict[str, dict] = {name: {} for name, _ in SOURCES}
        self._last_retention = 0.0
        self.lock = threading.Lock()

    def poll(self) -> dict[str, int]:
        counts = {}
        with self.lock:
            for name, fn in SOURCES:
                t0 = time.monotonic()
                try:
                    n = fn(self.conn, self.cfg)
                    self.conn.commit()
                    counts[name] = n
                    self.status[name] = {"ok_at": now(), "added": n, "ms": int((time.monotonic() - t0) * 1000),
                                         "error": None, "error_at": None}
                except Exception as e:  # keep the loop alive; the status page shows the error
                    self.conn.rollback()
                    st = self.status.setdefault(name, {})
                    st["error"] = f"{type(e).__name__}: {e}"
                    st["error_at"] = now()
                    st["trace"] = traceback.format_exc(limit=5)
            if now() - self._last_retention > 3600:
                retention(self.conn, self.cfg)
                self.conn.commit()
                checkpoint(self.conn)
                self._last_retention = now()
        return counts

    def run(self, stop: threading.Event) -> None:
        while not stop.is_set():
            self.poll()
            stop.wait(self.cfg.poll_seconds)

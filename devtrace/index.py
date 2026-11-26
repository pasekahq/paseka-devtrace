"""devtrace's own SQLite: cursors, the qb ledger, hive metadata, logs, turn summaries and flags.
Texts stay in the sources; the index keeps metadata and short previews only."""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path

SCHEMA_VERSION = 2

SCHEMA = """
CREATE TABLE IF NOT EXISTS cursors (name TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS ledger (
  id INTEGER PRIMARY KEY, at REAL NOT NULL, duration_ms INTEGER, request_id TEXT, client TEXT,
  route TEXT, step INTEGER, login TEXT, model TEXT, outcome TEXT, stop TEXT, error TEXT,
  input INTEGER, output INTEGER, cache_read INTEGER, cache_write INTEGER, usd REAL, tools TEXT,
  batch INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS ledger_req ON ledger (request_id);
CREATE INDEX IF NOT EXISTS ledger_at ON ledger (at);
CREATE TABLE IF NOT EXISTS turns (
  session INTEGER NOT NULL, turn INTEGER NOT NULL, key TEXT, start REAL, end REAL,
  steps INTEGER, ctx_max INTEGER, out_sum INTEGER, usd REAL, model_ms INTEGER, tools TEXT,
  preview TEXT, flags INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (session, turn));
CREATE INDEX IF NOT EXISTS turns_end ON turns (end);
CREATE TABLE IF NOT EXISTS hive_events (
  id INTEGER PRIMARY KEY, card_id TEXT, at REAL NOT NULL, kind TEXT, actor TEXT, data TEXT);
CREATE INDEX IF NOT EXISTS hive_events_card ON hive_events (card_id, id);
CREATE INDEX IF NOT EXISTS hive_events_at ON hive_events (at);
CREATE TABLE IF NOT EXISTS hive_runs (
  id INTEGER PRIMARY KEY, card_id TEXT, round INTEGER, role TEXT, vendor TEXT, model TEXT,
  effort TEXT, status TEXT, started_at REAL, ended_at REAL, duration_s REAL, exit_code INTEGER,
  outcome TEXT, verdict TEXT, tokens_in INTEGER, tokens_out INTEGER, run_dir TEXT, error TEXT);
CREATE INDEX IF NOT EXISTS hive_runs_card ON hive_runs (card_id);
CREATE INDEX IF NOT EXISTS hive_runs_started ON hive_runs (started_at);
CREATE INDEX IF NOT EXISTS hive_runs_open ON hive_runs (status);
CREATE TABLE IF NOT EXISTS hive_cards (
  id TEXT PRIMARY KEY, title TEXT, kind TEXT, card_class TEXT, state TEXT, step INTEGER,
  round INTEGER, source TEXT, created_by TEXT, created_at REAL, updated_at REAL,
  finished_at REAL, block_reason TEXT, wait_reason TEXT, last_event REAL,
  flags INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS hive_cards_last ON hive_cards (last_event);
CREATE TABLE IF NOT EXISTS logs (
  id INTEGER PRIMARY KEY, ts REAL NOT NULL, unit TEXT, prio INTEGER, message TEXT);
CREATE INDEX IF NOT EXISTS logs_ts ON logs (ts);
CREATE TABLE IF NOT EXISTS trace (
  id INTEGER PRIMARY KEY, at REAL NOT NULL, kind TEXT NOT NULL, session INTEGER, turn INTEGER,
  request_id TEXT, hash TEXT, line TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS trace_turn ON trace (session, turn, id);
CREATE INDEX IF NOT EXISTS trace_hash ON trace (hash) WHERE kind='tools';
CREATE TABLE IF NOT EXISTS flags (
  id INTEGER PRIMARY KEY, ts REAL NOT NULL, kind TEXT NOT NULL, severity INTEGER NOT NULL,
  ref_kind TEXT NOT NULL, ref TEXT NOT NULL, title TEXT NOT NULL, detail TEXT,
  UNIQUE (kind, ref_kind, ref));
CREATE INDEX IF NOT EXISTS flags_ts ON flags (ts);
CREATE INDEX IF NOT EXISTS flags_ref ON flags (ref_kind, ref);
"""


def connect(path: str) -> sqlite3.Connection:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    fresh = not os.path.exists(path)
    conn = sqlite3.connect(path, timeout=10, check_same_thread=False)
    if fresh:
        os.chmod(path, 0o600)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA journal_size_limit=4194304")  # a big first backfill must not leave a big WAL
    conn.execute("PRAGMA busy_timeout=5000")
    conn.executescript(SCHEMA)
    conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
    return conn


def reader(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def get_cursor(conn: sqlite3.Connection, name: str, default: str = "") -> str:
    row = conn.execute("SELECT value FROM cursors WHERE name=?", (name,)).fetchone()
    return row[0] if row else default


def set_cursor(conn: sqlite3.Connection, name: str, value) -> None:
    conn.execute(
        "INSERT INTO cursors (name, value) VALUES (?, ?) ON CONFLICT(name) DO UPDATE SET value=excluded.value",
        (name, str(value)),
    )


def replace_flags(conn: sqlite3.Connection, ref_kind: str, ref: str, flags: list[dict]) -> int:
    """Replace the flags of one object; returns how many it has now."""
    conn.execute("DELETE FROM flags WHERE ref_kind=? AND ref=?", (ref_kind, ref))
    for f in flags:
        conn.execute(
            "INSERT OR REPLACE INTO flags (ts, kind, severity, ref_kind, ref, title, detail) VALUES (?,?,?,?,?,?,?)",
            (f["ts"], f["kind"], f.get("severity", 1), ref_kind, ref, f["title"], f.get("detail")),
        )
    return len(flags)

"""Synthetic sources in the shapes the live host writes: engine journal (C8 schema 8), qb usage
ledger, hive.db, a Claude Code stream-json head.log and a fake journalctl. No real content."""

from __future__ import annotations

import json
import os
import sqlite3
import stat
import textwrap
import time

JOURNAL_SCHEMA = """
CREATE TABLE sessions (id INTEGER PRIMARY KEY, key TEXT NOT NULL, system_prompt TEXT, route TEXT);
CREATE INDEX sessions_key ON sessions (key, id);
CREATE TABLE steps (
  session INTEGER NOT NULL REFERENCES sessions (id), turn INTEGER NOT NULL,
  step INTEGER NOT NULL, request_id TEXT NOT NULL UNIQUE, route TEXT, usage TEXT,
  PRIMARY KEY (session, turn, step)) WITHOUT ROWID;
CREATE TABLE deliveries (event_id TEXT PRIMARY KEY, attempt INTEGER NOT NULL, turn TEXT NOT NULL, delivery TEXT) WITHOUT ROWID;
CREATE TABLE messages (
  session INTEGER NOT NULL REFERENCES sessions (id), seq INTEGER NOT NULL,
  turn INTEGER NOT NULL, message TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1,
  compacted INTEGER NOT NULL DEFAULT 0, n INTEGER NOT NULL UNIQUE, at INTEGER,
  origin TEXT NOT NULL CHECK (origin IN ('turn', 'compaction')),
  PRIMARY KEY (session, seq)) WITHOUT ROWID;
CREATE INDEX messages_live ON messages (session, active, seq);
CREATE TABLE marks (id INTEGER PRIMARY KEY, n INTEGER NOT NULL REFERENCES messages (n), at INTEGER NOT NULL,
  reason TEXT NOT NULL, provenance TEXT NOT NULL, lifted_at INTEGER, lifted_provenance TEXT);
PRAGMA user_version=8;
"""

HIVE_SCHEMA = """
CREATE TABLE cards(
  id TEXT PRIMARY KEY, kind TEXT NOT NULL DEFAULT 'task', lane TEXT NOT NULL DEFAULT 'task',
  title TEXT NOT NULL, goal TEXT NOT NULL, acceptance TEXT NOT NULL, body TEXT NOT NULL DEFAULT '',
  step INTEGER NOT NULL, review INTEGER NOT NULL DEFAULT 0, task_type TEXT NOT NULL DEFAULT 'general',
  source TEXT NOT NULL, created_by TEXT NOT NULL, idem_key TEXT UNIQUE, priority INTEGER NOT NULL DEFAULT 0,
  not_before REAL, state TEXT NOT NULL, round INTEGER NOT NULL DEFAULT 0, version INTEGER NOT NULL DEFAULT 0,
  workdir TEXT, block_reason TEXT, result TEXT, feedback TEXT, created_at REAL NOT NULL, updated_at REAL NOT NULL,
  finished_at REAL, wait_reason TEXT, card_class TEXT);
CREATE TABLE events(id INTEGER PRIMARY KEY AUTOINCREMENT, card_id TEXT, at REAL NOT NULL, kind TEXT NOT NULL,
  actor TEXT NOT NULL DEFAULT 'dispatcher', data TEXT);
CREATE INDEX events_card ON events(card_id, id);
CREATE TABLE runs(id INTEGER PRIMARY KEY AUTOINCREMENT, card_id TEXT NOT NULL REFERENCES cards(id),
  round INTEGER NOT NULL, role TEXT NOT NULL, vendor TEXT NOT NULL, model TEXT NOT NULL, effort TEXT NOT NULL,
  step INTEGER NOT NULL, task_type TEXT, prompt TEXT NOT NULL, status TEXT NOT NULL, handled INTEGER NOT NULL DEFAULT 0,
  pid INTEGER, unit TEXT, run_dir TEXT, started_at REAL NOT NULL, heartbeat_at REAL, ended_at REAL, duration_s REAL,
  exit_code INTEGER, outcome TEXT, verdict TEXT, tokens_in INTEGER, tokens_out INTEGER, tokens_json TEXT,
  report TEXT, error TEXT, provider_failure TEXT, member TEXT, report_file TEXT, job TEXT, report_sha256 TEXT, report_tail TEXT);
CREATE INDEX runs_by_card ON runs(card_id, role, round);
CREATE TABLE gates(id INTEGER PRIMARY KEY AUTOINCREMENT, card_id TEXT NOT NULL, round INTEGER NOT NULL,
  command TEXT NOT NULL, exit_code INTEGER, passed INTEGER NOT NULL, output TEXT, at REAL NOT NULL, duration_s REAL,
  UNIQUE(card_id, round));
CREATE TABLE links(card_id TEXT NOT NULL, kind TEXT NOT NULL, target_id TEXT NOT NULL, created_at REAL NOT NULL,
  optional INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(card_id, kind, target_id));
"""

T0 = int(time.time()) - 3 * 3600  # three hours ago


def msg(role, *blocks):
    return {"role": role, "content": list(blocks)}


def text(t):
    return {"type": "text", "text": t}


def use(i, name, inp):
    return {"type": "tool_use", "id": i, "name": name, "input": inp}


def res(i, content, err=False):
    return {"type": "tool_result", "id": i, "content": content, "is_error": err}


def thinking():
    return {"type": "thinking", "vendor": "anthropic", "opaque": "x" * 600}


def build(root: str) -> dict:
    os.makedirs(root, exist_ok=True)
    paths = {
        "journal": os.path.join(root, "journal.sqlite3"),
        "ledger": os.path.join(root, "usage", "usage.jsonl"),
        "hive": os.path.join(root, "hive.db"),
        "journalctl": os.path.join(root, "fake-journalctl"),
        "index": os.path.join(root, "state", "index.sqlite3"),
        "trace": os.path.join(root, "trace.ndjson"),
    }
    os.makedirs(os.path.dirname(paths["ledger"]), exist_ok=True)
    _journal(paths["journal"])
    _ledger(paths["ledger"])
    _hive(paths["hive"], root)
    _journalctl(paths["journalctl"])
    _trace(paths["trace"])
    cfg = os.path.join(root, "devtrace.toml")
    with open(cfg, "w") as f:
        f.write(textwrap.dedent(f"""
            listen = "127.0.0.1:0"
            index = "{paths['index']}"
            poll_seconds = 1
            [sources]
            engine_journal = "{paths['journal']}"
            engine_trace = "{paths['trace']}"
            qb_usage = "{paths['ledger']}"
            hive_db = "{paths['hive']}"
            log_units = ["ulei-engine"]
            log_user_units = ["ulei-tg"]
            journalctl = "{paths['journalctl']}"
        """))
    paths["config"] = cfg
    return paths


# Turn layout of session 1. Each turn: list of (assistant message, results message or None).
TURNS = {
    1: (msg("user", text("Привет, что у меня завтра?")), [
        (msg("assistant", use("tu_1", "terminal", {"command": "calendar --tomorrow"})),
         msg("user", res("tu_1", "10:00 стоматолог\n15:00 созвон"))),
        (msg("assistant", text("Завтра стоматолог в 10 и созвон в 15.")), None),
    ]),
    2: (msg("user", text("Найди договор аренды и создай карточку h_1234abcd на продление")), [
        (msg("assistant", thinking(), use("tu_2", "read_file", {"path": "/docs/lease.md"})),
         msg("user", res("tu_2", "L" * 30_000))),
        (msg("assistant", use("tu_3", "read_file", {"path": "/docs/lease.md"})),
         msg("user", res("tu_3", "L" * 30_000))),
        (msg("assistant", use("tu_4", "search_files", {"pattern": "аренда"})),
         msg("user", res("tu_4", "lease.md\nlease-old.md"))),
        (msg("assistant", text("Нашёл договор, карточка h_1234abcd создана.")), None),
    ]),
}
COMPACTION = [msg("user", text("Сводка: владелец спрашивал про календарь и договор аренды.")),
              msg("assistant", text("Понял, продолжаю."))]
TURN3 = (msg("user", text("А что с машиной?")), [
    (msg("assistant", use("tu_5", "terminal", {"command": "garage status"})), msg("user", res("tu_5", "ТО через 2 недели"))),
    (msg("assistant", text("ТО через две недели.")), None),
])

# per (turn, step): usage, model seconds, gap after the step in seconds
USAGE = {
    (1, 0): ({"input": 3, "output": 40, "cache_read": 18_000, "cache_write": 1200}, 3.2, 1.0),
    (1, 1): ({"input": 2, "output": 30, "cache_read": 19_200, "cache_write": 60}, 2.1, 0),
    (2, 0): ({"input": 3, "output": 80, "cache_read": 19_300, "cache_write": 400}, 4.0, 2.0),
    (2, 1): ({"input": 2, "output": 60, "cache_read": 19_700, "cache_write": 10_100}, 3.0, 45.0),
    (2, 2): ({"input": 2, "output": 50, "cache_read": 29_800, "cache_write": 25_100}, 3.5, 1.0),
    (2, 3): ({"input": 2, "output": 70, "cache_read": 160_000, "cache_write": 30}, 9.0, 0),
    (3, 0): ({"input": 3, "output": 40, "cache_read": 12_000, "cache_write": 300}, 2.5, 1.0),
    (3, 1): ({"input": 2, "output": 20, "cache_read": 12_300, "cache_write": 40}, 1.5, 0),
}


def rid(turn, step):
    return f"s1-t{turn}-{step}-abcdef012345"


def _journal(path):
    db = sqlite3.connect(path)
    db.executescript(JOURNAL_SCHEMA)
    db.execute("INSERT INTO sessions VALUES (1, 'agent:main:telegram:dm:1', ?, 'opus')", ("Ты секретарь. " * 400,))
    db.execute("INSERT INTO sessions VALUES (2, 'sandbox-check', 'тест', NULL)")
    seq = n = 0
    rows = []

    def add(turn, m, at, origin="turn"):
        nonlocal seq, n
        rows.append([1, seq, turn, json.dumps(m, ensure_ascii=False), 1, 0, n, at, origin])
        seq += 1
        n += 1

    clock = T0
    for turn in (1, 2):
        inp, steps = TURNS[turn]
        start = clock
        add(turn, inp, None)
        for k, (a, r) in enumerate(steps):
            add(turn, a, None)
            if r:
                add(turn, r, None)
            u, model_s, gap = USAGE[(turn, k)]
            clock += model_s + gap
        for row in rows:
            if row[2] == turn and row[7] is None:
                row[7] = int(clock) + 1
        clock += 60
    # compaction during turn 3's start: everything before is archived
    for row in rows:
        row[4], row[5] = 0, 1
    for m in COMPACTION:
        add(3, m, int(clock), "compaction")
    inp, steps = TURN3
    add(3, inp, None)
    for k, (a, r) in enumerate(steps):
        add(3, a, None)
        if r:
            add(3, r, None)
        clock += USAGE[(3, k)][1] + USAGE[(3, k)][2]
    for row in rows:
        if row[7] is None:
            row[7] = int(clock) + 1
    db.executemany("INSERT INTO messages VALUES (?,?,?,?,?,?,?,?,?)", rows)
    for (turn, step), (u, _, _) in USAGE.items():
        route = {"vendor": "claude-max", "model": "claude-opus-5-5", "login_label": "claude-max-b", "lease": f"l-{turn}{step}"}
        db.execute("INSERT INTO steps VALUES (1, ?, ?, ?, ?, ?)", (turn, step, rid(turn, step), json.dumps(route), json.dumps(u)))
    db.commit()
    db.close()


def ledger_lines():
    out = []
    clock = T0
    for turn in (1, 2, 3):
        for step in range(10):
            if (turn, step) not in USAGE:
                break
            u, model_s, gap = USAGE[(turn, step)]
            clock += model_s
            line = {"at": int(clock), "duration_ms": int(model_s * 1000), "request_id": rid(turn, step), "client": "uid:1001",
                    "route": "opus", "step": 0, "login": "claude-max-b", "model": "claude-opus-5-5", "outcome": "ok",
                    "stop": "tool_use", "usd": 0.05, "usd_source": "prices", "tools": [], **u}
            if (turn, step) == (2, 2):  # one rate-limited attempt before the answering one
                out.append({**line, "at": int(clock - model_s), "duration_ms": 400, "login": "claude-max-a",
                            "outcome": "http_429", "error": "rate_limited", "output": 0})
            out.append(line)
            clock += gap
        clock += 60
    for i in range(30):  # background calls of an anonymous client
        out.append({"at": T0 + 600 + i * 30, "duration_ms": 8000, "request_id": f"night-{i}", "client": "uid:1001",
                    "route": "cheap", "step": 0, "login": "key-1", "model": "claude-haiku-5-5", "outcome": "ok",
                    "stop": "end", "input": 5, "output": 300, "cache_read": 0, "cache_write": 170_000 if i % 10 == 0 else 20_000,
                    "usd": 0.01, "usd_source": "prices", "tools": []})
    out.append({"at": T0 + 1700, "duration_ms": 1200, "request_id": "judge-1", "client": "uid:1001", "route": "hive-judge",
                "step": 0, "login": "claude-max-b", "model": "claude-sonnet-5-5", "outcome": "usage_limit", "error": "usage_limit",
                "input": 0, "output": 0, "cache_read": 0, "cache_write": 0, "tools": []})
    return sorted(out, key=lambda o: o["at"])


def _ledger(path):
    lines = ledger_lines()
    half = len(lines) // 2
    rotated = f"{path}.{lines[half - 1]['at'] + 1}"
    with open(rotated, "w") as f:
        for o in lines[:half]:
            f.write(json.dumps(o, ensure_ascii=False) + "\n")
    with open(path, "w") as f:
        for o in lines[half:]:
            f.write(json.dumps(o, ensure_ascii=False) + "\n")


HEAD_LOG = [
    {"type": "system", "subtype": "init", "model": "claude-opus-5-5", "cwd": "/w", "claude_code_version": "2.9.0",
     "tools": ["Bash", "Read", "Edit"], "mcp_servers": [{"name": "hive", "status": "connected"}], "permissionMode": "bypassPermissions"},
    {"type": "user", "timestamp": "{t+0}", "message": {"role": "user", "content": "Сделай задачу"}},
    {"type": "assistant", "timestamp": "{t+5}", "message": {"id": "msg_1", "model": "claude-opus-5-5", "role": "assistant",
     "content": [{"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "pytest -q"}}],
     "usage": {"input_tokens": 3, "cache_read_input_tokens": 20000, "cache_creation_input_tokens": 500, "output_tokens": 60}}},
    {"type": "user", "timestamp": "{t+95}", "message": {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": "t1", "content": "P" * 25_000}]}},
    {"type": "assistant", "timestamp": "{t+100}", "message": {"id": "msg_2", "model": "claude-opus-5-5", "role": "assistant",
     "content": [{"type": "text", "text": "Тесты прошли."}], "stop_reason": "end_turn",
     "usage": {"input_tokens": 3, "cache_read_input_tokens": 26000, "cache_creation_input_tokens": 100, "output_tokens": 20}}},
    {"type": "system", "subtype": "thinking_tokens", "estimated_tokens": 10},
    {"type": "result", "subtype": "success", "duration_ms": 101000, "duration_api_ms": 9000, "num_turns": 2,
     "total_cost_usd": 0.42, "is_error": False},
]


def _hive(path, root):
    db = sqlite3.connect(path)
    db.executescript(HIVE_SCHEMA)
    db.execute("PRAGMA journal_mode=WAL")
    t = T0 + 1000
    db.execute("INSERT INTO cards (id, title, goal, acceptance, step, source, created_by, state, round, created_at, updated_at, card_class) "
               "VALUES ('h_1234abcd', 'Продлить аренду', 'цель', 'тест проходит', 2, 'secretary', 'secretary', 'blocked', 3, ?, ?, 'task')", (t, t + 900))
    db.execute("INSERT INTO cards (id, title, goal, acceptance, step, source, created_by, state, round, created_at, updated_at, finished_at, card_class) "
               "VALUES ('h_00000001', 'Ночной сбор', 'цель', 'ok', 1, 'cron:x', 'cron:x', 'done', 1, ?, ?, ?, 'series_run')", (t, t + 50, t + 50))
    run_dir = os.path.join(root, "cards", "h_1234abcd", ".hive", "r1-worker")
    os.makedirs(run_dir, exist_ok=True)
    with open(os.path.join(run_dir, "head.log"), "w") as f:
        for o in HEAD_LOG:
            s = json.dumps(o, ensure_ascii=False)
            for k in (0, 5, 95, 100):
                s = s.replace(f"{{t+{k}}}", time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(t + 10 + k)) + ".000Z")
            f.write(s + "\n")
        f.write("not json\n")
    db.execute("INSERT INTO runs (card_id, round, role, vendor, model, effort, step, prompt, status, run_dir, started_at, ended_at, duration_s, "
               "exit_code, outcome, tokens_in, tokens_out) VALUES ('h_1234abcd', 1, 'worker', 'claude', 'claude-opus-5-5', 'high', 2, "
               "'Сделай задачу', 'exited', ?, ?, ?, 101, 0, 'ok', 46000, 80)", (run_dir, t + 10, t + 111))
    db.execute("INSERT INTO runs (card_id, round, role, vendor, model, effort, step, prompt, status, run_dir, started_at, ended_at, duration_s, "
               "exit_code, outcome, error) VALUES ('h_1234abcd', 2, 'worker', 'claude', 'claude-opus-5-5', 'high', 2, 'Ещё раз', 'exited', "
               "'/nonexistent', ?, ?, 2400, 1, 'failed', 'head exited 1')", (t + 200, t + 2600))
    db.execute("INSERT INTO runs (card_id, round, role, vendor, model, effort, step, prompt, status, started_at, ended_at, duration_s, "
               "exit_code, error) VALUES ('h_00000001', 1, 'worker', 'claude', 'm', 'low', 1, 'p', 'exited', ?, ?, 3, 1, "
               "'stopped by SIGTERM')", (t + 20, t + 23))
    db.execute("INSERT INTO runs (card_id, round, role, vendor, model, effort, step, prompt, status, started_at) "
               "VALUES ('h_1234abcd', 3, 'worker', 'claude', 'claude-opus-5-5', 'high', 2, 'Третий', 'running', ?)", (t + 2700,))
    db.execute("INSERT INTO gates (card_id, round, command, exit_code, passed, output, at, duration_s) VALUES ('h_1234abcd', 1, 'pytest', 1, 0, 'FAILED', ?, 12)", (t + 130,))
    ev = [("created", {"by": "secretary"}, 0), ("claimed", {}, 5), ("retry", {"round": 1, "reason": "gate failed"}, 140),
          ("retry", {"round": 2, "reason": "gate failed"}, 2610), ("retry", {"round": 3, "reason": "gate failed"}, 2650),
          ("blocked", {"reason": "two consecutive identical gate failures"}, 2690), ("budget_wait", {"why": "limit"}, 2695)]
    for kind, data, dt_ in ev:
        db.execute("INSERT INTO events (card_id, at, kind, data) VALUES ('h_1234abcd', ?, ?, ?)", (t + dt_, kind, json.dumps(data, ensure_ascii=False)))
    db.execute("INSERT INTO events (card_id, at, kind, data) VALUES ('h_00000001', ?, 'done', '{}')", (t + 50,))
    db.execute("INSERT INTO events (card_id, at, kind, data) VALUES ('h_00000002', ?, 'created', '{}')", (T0 - 30 * 86400,))  # too old
    db.execute("INSERT INTO links VALUES ('h_00000001', 'parent', 'h_1234abcd', ?, 0)", (t,))
    db.commit()
    db.close()


def _journalctl(path):
    line = {"__CURSOR": "c1", "__REALTIME_TIMESTAMP": str(int((T0 + 3) * 1e6)), "_SYSTEMD_UNIT": "ulei-engine.service",
            "PRIORITY": "6", "MESSAGE": "ulei-engine: garden pointers: garden timed out; the turn runs without them"}
    line2 = {"__CURSOR": "c2", "__REALTIME_TIMESTAMP": str(int((T0 + 200) * 1e6)), "_SYSTEMD_USER_UNIT": "ulei-tg.service",
             "PRIORITY": "3", "MESSAGE": [104, 105, 255]}
    with open(path, "w") as f:
        f.write("#!/bin/sh\n")
        f.write('case "$*" in *after-cursor*) exit 0;; esac\n')
        f.write(f"cat <<'EOF'\n{json.dumps(line)}\n{json.dumps(line2)}\nEOF\n")
    os.chmod(path, os.stat(path).st_mode | stat.S_IEXEC)


TOOLS = [
    {"name": "terminal", "description": "Run a shell command.", "input_schema": {"type": "object", "properties": {"command": {"type": "string"}}}},
    {"name": "read_file", "description": "Read a file. " + "Long description. " * 200, "input_schema": {"type": "object"}},
    {"name": "search_files", "description": "Search files.", "input_schema": {"type": "object"}},
]
TOOLS_HASH = "0123456789abcdef"
POINTERS = "\n\n<memory-context>Pointers\n- договор аренды лежит в /docs\n- продление в декабре</memory-context>"
REMINDER = "\n\nНапоминание: отвечай коротко."


def trace_lines() -> list[dict]:
    """The engine's debug trace (ulei ADR-0092) of turns 1 and 2, on the ledger's clock."""
    out = []

    def line(kind, turn, at, **fields):
        out.append({"v": 1, "at": round(at, 3), "kind": kind, "session": 1, "turn": turn, **fields})

    clock = T0
    for turn in (1, 2):
        inp, steps = TURNS[turn]
        garden = ({"ms": 150.0, "pointers": 0, "error": "garden timed out"} if turn == 1
                  else {"ms": 40.0, "pointers": 2, "error": None})
        line("turn", turn, clock, key="agent:main:telegram:dm:1", route="opus", sender="Owner", channel="tg",
             caller_context_chars=0, input_chars=len(inp["content"][0]["text"]), images=0, garden=garden)
        text = REMINDER if turn == 1 else POINTERS + REMINDER
        line("context", turn, clock, origin="TopLevelOwner", text=text, chars=len(text), images=0)
        if turn == 1:
            line("tools", turn, clock, hash=TOOLS_HASH, count=len(TOOLS), bytes=len(json.dumps(TOOLS)), tools=TOOLS)
        for k, (a, r) in enumerate(steps):
            u, model_s, gap = USAGE[(turn, k)]
            start, end = clock, clock + model_s
            uses = [b for b in a["content"] if b["type"] == "tool_use"]
            line("request", turn, end, request_id=rid(turn, k), start=round(start, 3), end=round(end, 3),
                 ms=model_s * 1000, messages=3 + 2 * k, tools_hash=TOOLS_HASH, usage=u,
                 route={"vendor": "claude-max", "model": "claude-opus-5-5", "login_label": "claude-max-b", "lease": "l"},
                 stop="tool_use" if uses else "end", error=None)
            for b in uses:
                t_end = end + max(gap - 0.1, 0.05)
                result = next(x for x in r["content"] if x["id"] == b["id"])
                line("tool", turn, t_end, request_id=rid(turn, k), id=b["id"], name=b["name"], start=round(end, 3),
                     end=round(t_end, 3), ms=round((t_end - end) * 1000), result_chars=len(result["content"]), is_error=False)
            clock += model_s + gap
        line("turn_end", turn, clock, steps=len(steps), ended="Stopped(End)")
        clock += 60
    return out


def _trace(path):
    with open(path, "w") as f:
        for o in trace_lines():
            f.write(json.dumps(o, ensure_ascii=False) + "\n")

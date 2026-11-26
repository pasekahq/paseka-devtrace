"""Reader of the ulei engine session journal (C8, schema 8): sessions, turns, steps, and the
prompt of any step rebuilt from the stored messages.

What the journal holds: the session's system prompt, every message (live and archived) with its
turn, and per step the request id, the route and the usage. What it does not hold: tool
definitions, the turn context the engine appends to the owner's message when it sends it
(reminders, garden pointers), and any time but the end of each turn (`messages.at`, one value
per turn). Step times come from the qb usage ledger, joined by request id."""

from __future__ import annotations

import json
import sqlite3
import statistics
from dataclasses import dataclass, field

from .util import jloads


@dataclass
class Msg:
    seq: int
    turn: int
    role: str
    content: list
    active: bool
    compacted: bool
    n: int
    at: int | None
    origin: str
    raw_len: int = 0

    @property
    def blocks(self) -> list[dict]:
        return [b for b in self.content if isinstance(b, dict)]

    def tool_uses(self) -> list[dict]:
        return [b for b in self.blocks if b.get("type") == "tool_use"]

    def tool_results(self) -> list[dict]:
        return [b for b in self.blocks if b.get("type") == "tool_result"]

    def has_thinking(self) -> bool:
        return any(b.get("type") == "thinking" for b in self.blocks)

    def text(self) -> str:
        return "\n".join(b.get("text", "") for b in self.blocks if b.get("type") == "text")

    def chars(self) -> int:
        """Characters a tokenizer sees, without opaque thinking."""
        return sum(block_chars(b) for b in self.blocks)


def result_text(block: dict) -> str:
    c = block.get("content")
    if isinstance(c, str):
        return c
    if isinstance(c, list):
        return "\n".join(p.get("text", "") for p in c if isinstance(p, dict) and p.get("type") == "text")
    return "" if c is None else json.dumps(c, ensure_ascii=False)


def block_chars(b: dict) -> int:
    t = b.get("type")
    if t == "text":
        return len(b.get("text", ""))
    if t == "tool_use":
        return len(b.get("name", "")) + len(json.dumps(b.get("input"), ensure_ascii=False))
    if t == "tool_result":
        return len(result_text(b))
    return 0


def usage_total(u: dict | None) -> int | None:
    if not u:
        return None
    return int(u.get("input", 0)) + int(u.get("cache_read", 0)) + int(u.get("cache_write", 0))


def _msg(row) -> Msg:
    raw = row[2]
    m = jloads(raw, {}) or {}
    return Msg(
        seq=row[0], turn=row[1], role=m.get("role", "?"), content=m.get("content") or [],
        active=bool(row[3]), compacted=bool(row[4]), n=row[5], at=row[6], origin=row[7],
        raw_len=len(raw or ""),
    )


_COLS = "seq, turn, message, active, compacted, n, at, origin"


def sessions(conn: sqlite3.Connection) -> list[dict]:
    rows = conn.execute(
        "SELECT s.id, s.key, length(s.system_prompt), s.route, "
        "(SELECT max(turn) FROM messages m WHERE m.session=s.id), "
        "(SELECT max(at) FROM messages m WHERE m.session=s.id) FROM sessions s ORDER BY s.id"
    ).fetchall()
    return [
        {"id": r[0], "key": r[1], "prompt_chars": r[2], "route": r[3], "turns": r[4] or 0, "last_at": r[5]}
        for r in rows
    ]


def session(conn: sqlite3.Connection, sid: int) -> dict | None:
    r = conn.execute("SELECT id, key, system_prompt, route FROM sessions WHERE id=?", (sid,)).fetchone()
    if not r:
        return None
    return {"id": r[0], "key": r[1], "system_prompt": r[2] or "", "route": r[3]}


def messages(conn: sqlite3.Connection, sid: int, upto_turn: int | None = None) -> list[Msg]:
    if upto_turn is None:
        rows = conn.execute(f"SELECT {_COLS} FROM messages WHERE session=? ORDER BY seq", (sid,)).fetchall()
    else:
        rows = conn.execute(
            f"SELECT {_COLS} FROM messages WHERE session=? AND turn<=? ORDER BY seq", (sid, upto_turn)
        ).fetchall()
    return [_msg(r) for r in rows]


def turn_messages(conn: sqlite3.Connection, sid: int, turn: int) -> list[Msg]:
    rows = conn.execute(
        f"SELECT {_COLS} FROM messages WHERE session=? AND turn=? ORDER BY seq", (sid, turn)
    ).fetchall()
    return [_msg(r) for r in rows]


def steps(conn: sqlite3.Connection, sid: int, turn: int | None = None) -> list[dict]:
    if turn is None:
        rows = conn.execute(
            "SELECT turn, step, request_id, route, usage FROM steps WHERE session=? ORDER BY turn, step", (sid,)
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT turn, step, request_id, route, usage FROM steps WHERE session=? AND turn=? ORDER BY step",
            (sid, turn),
        ).fetchall()
    return [
        {"turn": r[0], "step": r[1], "request_id": r[2], "route": jloads(r[3], {}) or {}, "usage": jloads(r[4], {}) or {}}
        for r in rows
    ]


def changed_turns(conn: sqlite3.Connection, after_n: int) -> tuple[list[tuple[int, int]], int]:
    """(session, turn) pairs with a message whose `n` is above `after_n`, and the highest `n`."""
    rows = conn.execute("SELECT DISTINCT session, turn FROM messages WHERE n>?", (after_n,)).fetchall()
    top = conn.execute("SELECT max(n) FROM messages").fetchone()[0] or 0
    return [(r[0], r[1]) for r in rows], top


# --- engine trace (ulei ADR-0092) -------------------------------------------------------------


@dataclass
class TraceInfo:
    """What the engine's debug trace says about one turn; the last run of the turn wins."""
    turn: dict | None = None          # the `turn` line: garden call, sender, channel, ...
    context: dict | None = None       # the `context` line: exact appended text
    requests: dict[str, dict] = field(default_factory=dict)       # by request_id
    tools: dict[str, list[dict]] = field(default_factory=dict)    # by request_id of the step
    compactions: list[dict] = field(default_factory=list)
    end: dict | None = None

    @property
    def garden(self) -> dict | None:
        return (self.turn or {}).get("garden")


def load_trace(iconn: sqlite3.Connection, sid: int, turn: int) -> TraceInfo | None:
    rows = iconn.execute("SELECT kind, line FROM trace WHERE session=? AND turn=? AND kind!='tools' ORDER BY id",
                         (sid, turn)).fetchall()
    if not rows:
        return None
    info = TraceInfo()
    for kind, line in rows:
        o = jloads(line, {}) or {}
        if kind == "turn":
            info = TraceInfo(turn=o)  # a later run of the same turn starts over
        elif kind == "context":
            info.context = o
        elif kind == "request":
            info.requests[o.get("request_id", "")] = o
        elif kind == "tool":
            info.tools.setdefault(o.get("request_id", ""), []).append(o)
        elif kind == "compaction":
            info.compactions.append(o)
        elif kind == "turn_end":
            info.end = o
    return info


def trace_tools(iconn: sqlite3.Connection, tools_hash: str | None) -> list[dict] | None:
    """The tool definitions a request sent, by the hash of its `request` line."""
    if not tools_hash:
        return None
    row = iconn.execute("SELECT line FROM trace WHERE kind='tools' AND hash=? ORDER BY id DESC LIMIT 1",
                        (tools_hash,)).fetchone()
    return (jloads(row[0], {}) or {}).get("tools") if row else None


# --- turn trace ----------------------------------------------------------------------------


@dataclass
class Step:
    index: int
    request_id: str
    usage: dict
    route: dict
    assistant: Msg | None
    results: Msg | None  # the user message with this step's tool results
    attempts: list[dict] = field(default_factory=list)  # qb ledger lines
    traced: dict | None = None                           # the engine trace's `request` line
    traced_tools: list[dict] = field(default_factory=list)  # its `tool` lines

    @property
    def ctx(self) -> int | None:
        return usage_total(self.usage)

    @property
    def start(self) -> float | None:
        if not self.attempts:
            return None
        return min(a["at"] - (a["duration_ms"] or 0) / 1000 for a in self.attempts)

    @property
    def end(self) -> float | None:
        return max(a["at"] for a in self.attempts) if self.attempts else None

    @property
    def model_ms(self) -> int:
        return sum(a["duration_ms"] or 0 for a in self.attempts)

    @property
    def usd(self) -> float:
        return sum(a["usd"] or 0 for a in self.attempts)

    def tool_calls(self) -> list[dict]:
        return self.assistant.tool_uses() if self.assistant else []

    def result_for(self, tool_id: str) -> dict | None:
        if not self.results:
            return None
        for b in self.results.tool_results():
            if b.get("id") == tool_id or b.get("tool_use_id") == tool_id:
                return b
        return None


@dataclass
class Turn:
    session: int
    key: str
    turn: int
    messages: list[Msg]
    steps: list[Step]
    end_at: int | None
    trace: TraceInfo | None = None

    @property
    def start(self) -> float | None:
        starts = [s.start for s in self.steps if s.start is not None]
        if self.trace and self.trace.turn:
            g = self.trace.garden or {}
            starts.append(self.trace.turn["at"] - (g.get("ms") or 0) / 1000)
        starts += [s.traced["start"] for s in self.steps if s.traced]
        return min(starts) if starts else None

    @property
    def end(self) -> float | None:
        ends = [s.end for s in self.steps if s.end is not None]
        ends += [s.traced["end"] for s in self.steps if s.traced]
        if self.trace and self.trace.end:
            ends.append(self.trace.end["at"])
        candidates = ends + ([self.end_at] if self.end_at else [])
        return max(candidates) if candidates else None

    @property
    def input(self) -> Msg | None:
        for m in self.messages:
            if m.origin == "turn" and m.role == "user":
                return m
        return None

    def final_text(self) -> str:
        for m in reversed(self.messages):
            if m.role == "assistant" and m.text().strip():
                return m.text()
        return ""

    def gaps(self) -> list[tuple[Step, float]]:
        """Time between the end of a step's model call and the start of the next one: the tools
        of that step plus the engine's own work. Ledger times are whole seconds."""
        out = []
        for a, b in zip(self.steps, self.steps[1:]):
            if a.end is not None and b.start is not None:
                out.append((a, max(0.0, b.start - a.end)))
        return out


def ledger_lines(iconn: sqlite3.Connection, request_ids: list[str]) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = {}
    if not request_ids:
        return out
    for i in range(0, len(request_ids), 500):
        chunk = request_ids[i : i + 500]
        q = f"SELECT * FROM ledger WHERE request_id IN ({','.join('?' * len(chunk))}) ORDER BY at, id"
        for r in iconn.execute(q, chunk):
            out.setdefault(r["request_id"], []).append(dict(r))
    return out


def build_turn(jconn: sqlite3.Connection, iconn: sqlite3.Connection, sid: int, turn: int) -> Turn | None:
    s = jconn.execute("SELECT key FROM sessions WHERE id=?", (sid,)).fetchone()
    if not s:
        return None
    msgs = turn_messages(jconn, sid, turn)
    st = steps(jconn, sid, turn)
    if not msgs and not st:
        return None
    lines = ledger_lines(iconn, [x["request_id"] for x in st])
    turn_msgs = [m for m in msgs if m.origin == "turn"]
    assistants = [i for i, m in enumerate(turn_msgs) if m.role == "assistant"]
    out_steps = []
    for k, x in enumerate(st):
        a = r = None
        if k < len(assistants):
            ai = assistants[k]
            a = turn_msgs[ai]
            nxt = turn_msgs[ai + 1] if ai + 1 < len(turn_msgs) else None
            if nxt is not None and nxt.role == "user" and nxt.tool_results():
                r = nxt
        out_steps.append(
            Step(index=x["step"], request_id=x["request_id"], usage=x["usage"], route=x["route"],
                 assistant=a, results=r, attempts=lines.get(x["request_id"], []))
        )
    tr = load_trace(iconn, sid, turn)
    if tr:
        for st in out_steps:
            st.traced = tr.requests.get(st.request_id)
            st.traced_tools = tr.tools.get(st.request_id, [])
    end_at = max((m.at for m in msgs if m.at), default=None)
    return Turn(session=sid, key=s[0], turn=turn, messages=msgs, steps=out_steps, end_at=end_at, trace=tr)


# --- prompt reconstruction -----------------------------------------------------------------


@dataclass
class Prompt:
    system: str
    live: list[Msg]
    step: Step | None
    ratio: float  # characters per token used for the estimates
    ratio_samples: int
    previous_live: list[Msg]  # live set of the step before, for the diff
    context_text: str | None = None    # exact turn context from the engine trace
    tools: list[dict] | None = None    # tool definitions the step sent, from the engine trace

    def est(self, chars: int) -> int:
        return int(round(chars / self.ratio)) if self.ratio else 0

    @property
    def est_system(self) -> int:
        return self.est(len(self.system))

    @property
    def est_messages(self) -> int:
        return self.est(sum(m.chars() for m in self.live))

    @property
    def real_total(self) -> int | None:
        return self.step.ctx if self.step else None

    @property
    def est_context(self) -> int:
        return self.est(len(self.context_text or ""))

    @property
    def tools_chars(self) -> int:
        return len(json.dumps(self.tools, ensure_ascii=False)) if self.tools else 0

    @property
    def est_tools(self) -> int:
        return self.est(self.tools_chars)

    @property
    def residual(self) -> int | None:
        if self.real_total is None:
            return None
        return self.real_total - self.est_system - self.est_messages - self.est_context - self.est_tools

    def added(self) -> list[Msg]:
        before = {m.n for m in self.previous_live}
        return [m for m in self.live if m.n not in before]


def live_before(msgs: list[Msg], turn: int, step: int) -> list[Msg]:
    """The messages a step sent: walk the session in `seq` order up to the step's assistant
    message; a run of compaction rows replaces everything before it (C8: the compacted set
    follows the archived messages as the new live set)."""
    live: list[Msg] = []
    prev_comp = False
    k = -1
    for m in msgs:
        if m.turn > turn:
            break
        if m.turn == turn and m.origin == "turn" and m.role == "assistant":
            k += 1
            if k == step:
                break
        if m.origin == "compaction":
            if not prev_comp:
                live = []
            prev_comp = True
        else:
            prev_comp = False
        live.append(m)
    return live


def calibrate(msgs: list[Msg], all_steps: list[dict], default: float = 3.0) -> tuple[float, int]:
    """Characters per token for this session, from step-to-step growth of the real input:
    within a turn, step k sends what step k-1 sent plus its assistant message and tool results.
    Steps whose added messages carry opaque thinking are left out."""
    by_turn: dict[int, list[Msg]] = {}
    for m in msgs:
        if m.origin == "turn":
            by_turn.setdefault(m.turn, []).append(m)
    totals: dict[tuple[int, int], int] = {}
    for x in all_steps:
        t = usage_total(x["usage"])
        if t is not None:
            totals[(x["turn"], x["step"])] = t
    ratios = []
    for turn, tm in by_turn.items():
        a_idx = [i for i, m in enumerate(tm) if m.role == "assistant"]
        for k in range(1, len(a_idx)):
            t0, t1 = totals.get((turn, k - 1)), totals.get((turn, k))
            if t0 is None or t1 is None:
                continue
            added = tm[a_idx[k - 1] : a_idx[k]]
            if any(m.has_thinking() for m in added):
                continue
            dchars = sum(m.chars() for m in added)
            dtok = t1 - t0
            if dtok > 50 and dchars > 0:
                ratios.append(dchars / dtok)
    if len(ratios) < 3:
        return default, len(ratios)
    return min(6.0, max(1.5, statistics.median(ratios))), len(ratios)


def prompt_at(jconn: sqlite3.Connection, iconn: sqlite3.Connection, sid: int, turn: int, step: int) -> Prompt | None:
    s = session(jconn, sid)
    if not s:
        return None
    msgs = messages(jconn, sid)
    t = build_turn(jconn, iconn, sid, turn)
    st = next((x for x in (t.steps if t else []) if x.index == step), None)
    all_steps = steps(jconn, sid)
    ratio, samples = calibrate(msgs, all_steps)
    if step > 0:
        previous = live_before(msgs, turn, step - 1)
    else:  # the last step of the session's previous turn that had steps
        earlier = [x for x in all_steps if x["turn"] < turn]
        previous = live_before(msgs, earlier[-1]["turn"], earlier[-1]["step"]) if earlier else []
    context_text = tools = None
    if t and t.trace:
        if t.trace.context is not None:
            context_text = t.trace.context.get("text") or ""
        if st and st.traced:
            tools = trace_tools(iconn, st.traced.get("tools_hash"))
    return Prompt(
        system=s["system_prompt"], live=live_before(msgs, turn, step), step=st, ratio=ratio,
        ratio_samples=samples, previous_live=previous, context_text=context_text, tools=tools,
    )

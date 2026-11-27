"""What one step's context is made of. Every block of the live set goes into one category, with its
tool, its age in turns and its size; the page shows totals, a per-tool and per-event breakdown, an
age matrix, the heaviest blocks and how the mix grew over the session.

The markers are the ones the ulei engine writes: `crates/core/src/prompt.rs` (background events),
`crates/channels/src/ingress/reaction.rs` (system events), `crates/engine/src/compress/text.rs`
(the compaction summary)."""

from __future__ import annotations

import json
import sqlite3
from collections import Counter
from dataclasses import dataclass, field

from . import journal
from .journal import Msg, result_text

EVENT_MARK = "[INTERNAL BACKGROUND EVENT"
SYSTEM_EVENT_MARKS = ("[Системное событие", "[System event")
# SUMMARY_PREFIX, LEGACY_SUMMARY_PREFIX and MERGED_PRIOR_CONTEXT_HEADER (a summary merged into the
# first kept message)
SUMMARY_MARKS = ("[CONTEXT COMPACTION", "[CONTEXT SUMMARY]", "[PRIOR CONTEXT")

# key, label, colour; the order is the order of the bars and tables
CATEGORIES = (
    ("owner", "сообщения владельца", "var(--ok)"),
    ("event", "фоновые события", "var(--warn)"),
    ("sysevent", "системные события", "var(--wait)"),
    ("summary", "пересказ компакции", "var(--mut)"),
    ("assistant", "ответы секретаря", "var(--model)"),
    ("tool_use", "вызовы тулз (аргументы)", "var(--acc)"),
    ("tool_result", "результаты тулз", "var(--tool)"),
)
LABELS = {k: lab for k, lab, _ in CATEGORIES}
AGES = ("этот ход", "1 ход назад", "2–5", "6–20", "больше 20", "из компакции")
GROWTH_TURNS = 120


@dataclass
class Piece:
    cat: str
    chars: int
    msg: Msg
    block: dict
    tool: str = ""                                   # tool_use / tool_result
    kind: str = ""                                   # event kind
    preamble: int = 0                                # event: characters before the JSON payload
    fields: dict[str, int] = field(default_factory=dict)  # event: payload field -> characters


@dataclass
class Composition:
    session: int
    turn: int
    step: int
    steps_in_turn: int
    real: int | None                  # usage of the step: everything the provider counted
    ratio: float
    ratio_samples: int
    system_chars: int
    tools_chars: int | None           # from the engine trace, None without it
    context_chars: int | None         # turn context, from the engine trace
    pieces: list[Piece]
    thinking_blocks: int = 0
    thinking_bytes: int = 0
    images: int = 0
    growth: list[dict] = field(default_factory=list)
    turns: list[int] = field(default_factory=list)   # every turn of the session that has steps
    origin_turn: dict[int, int] = field(default_factory=dict)  # seq of a row compaction kept verbatim -> its turn

    def est(self, chars: int) -> int:
        return int(round(chars / self.ratio)) if self.ratio else 0

    def by_cat(self) -> Counter:
        c: Counter = Counter()
        for p in self.pieces:
            c[p.cat] += p.chars
        return c

    @property
    def message_chars(self) -> int:
        return sum(p.chars for p in self.pieces)

    def msg_turn(self, m: Msg) -> int:
        return self.origin_turn.get(m.seq, m.turn)

    def age(self, p: Piece) -> str:
        return age_bucket(self.turn, p.msg, self.origin_turn.get(p.msg.seq))


def age_bucket(turn: int, m: Msg, orig_turn: int | None = None) -> str:
    """A row a compaction rebuilt has no turn of its own; one it kept verbatim gets the turn of the
    message it copies (`orig_turn`), the rest is «из компакции»."""
    if m.origin == "compaction" and orig_turn is None:
        return AGES[5]
    a = turn - (orig_turn if orig_turn is not None else m.turn)
    return AGES[0] if a <= 0 else AGES[1] if a == 1 else AGES[2] if a <= 5 else AGES[3] if a <= 20 else AGES[4]


def _event_parts(text: str) -> tuple[str, int, dict[str, int]]:
    """kind, characters before the JSON payload, characters per payload field."""
    pos = 0
    for line in text.splitlines(keepends=True):
        if line.lstrip().startswith("{"):
            try:
                ev = json.loads(text[pos:])
            except ValueError:
                break
            if isinstance(ev, dict):
                sizes = {k: len(v) if isinstance(v, str) else len(json.dumps(v, ensure_ascii=False)) for k, v in ev.items()}
                return str(ev.get("kind") or "?"), pos, sizes
            break
        pos += len(line)
    return "?", len(text), {}


def _text_cat(role: str, text: str) -> str:
    head = text.lstrip()
    if head.startswith(SUMMARY_MARKS):
        return "summary"
    if role != "user":
        return "assistant"
    if head.startswith(EVENT_MARK):
        return "event"
    if head.startswith(SYSTEM_EVENT_MARKS):
        return "sysevent"
    return "owner"


def classify(live: list[Msg]) -> tuple[list[Piece], int, int, int]:
    """Pieces of a live set, plus thinking blocks, their opaque bytes, and images."""
    names = {b.get("id"): b.get("name", "?") for m in live for b in m.tool_uses()}
    pieces: list[Piece] = []
    th_n = th_bytes = images = 0
    for m in live:
        for b in m.blocks:
            t = b.get("type")
            if t == "text":
                text = b.get("text", "")
                cat = _text_cat(m.role, text)
                p = Piece(cat, len(text), m, b)
                if cat == "event":
                    p.kind, p.preamble, p.fields = _event_parts(text)
                pieces.append(p)
            elif t == "tool_use":
                pieces.append(Piece("tool_use", journal.block_chars(b), m, b, tool=b.get("name", "?")))
            elif t == "tool_result":
                tid = b.get("id") or b.get("tool_use_id")
                pieces.append(Piece("tool_result", len(result_text(b)), m, b, tool=names.get(tid, "?")))
            elif t in ("thinking", "redacted_thinking"):
                th_n += 1
                th_bytes += len(b.get("opaque") or b.get("signature") or b.get("data") or "")
            elif t == "image":
                images += 1
    return pieces, th_n, th_bytes, images


def _cat_sums(m: Msg) -> Counter:
    c: Counter = Counter()
    for b in m.blocks:
        t = b.get("type")
        if t == "text":
            c[_text_cat(m.role, b.get("text", ""))] += len(b.get("text", ""))
        elif t == "tool_use":
            c["tool_use"] += journal.block_chars(b)
        elif t == "tool_result":
            c["tool_result"] += len(result_text(b))
    return c


def _key(m: Msg) -> tuple[str, str]:
    return m.role, json.dumps(m.content, ensure_ascii=False, sort_keys=True)


def origin_turns(msgs: list[Msg], live: list[Msg]) -> dict[int, int]:
    """For the live rows a compaction wrote, the turn of the identical message they copy."""
    first: dict[tuple[str, str], int] = {}
    for m in msgs:
        if m.origin != "compaction":
            first.setdefault(_key(m), m.turn)
    out = {}
    for m in live:
        if m.origin == "compaction":
            t = first.get(_key(m))
            if t is not None:
                out[m.seq] = t
    return out


def growth(msgs: list[Msg], all_steps: list[dict], upto_turn: int) -> list[dict]:
    """Per turn (its last step): characters per category of the live set and the real input."""
    last: dict[int, dict] = {}
    for x in all_steps:
        if x["turn"] <= upto_turn:
            last[x["turn"]] = x
    turns = sorted(last)[-GROWTH_TURNS:]
    sums = {m.seq: _cat_sums(m) for m in msgs}
    out = []
    for t in turns:
        x = last[t]
        total: Counter = Counter()
        for m in journal.live_before(msgs, t, x["step"]):
            total.update(sums[m.seq])
        out.append({"turn": t, "step": x["step"], "real": journal.usage_total(x["usage"]), "cats": total})
    return out


def analyze(jconn: sqlite3.Connection, iconn: sqlite3.Connection, sid: int,
            turn: int | None = None, step: int | None = None) -> Composition | None:
    s = journal.session(jconn, sid)
    if not s:
        return None
    all_steps = journal.steps(jconn, sid)
    if not all_steps:
        return None
    if turn is None:
        turn = all_steps[-1]["turn"]
    in_turn = [x for x in all_steps if x["turn"] == turn]
    if not in_turn:
        return None
    if step is None or not any(x["step"] == step for x in in_turn):
        step = in_turn[-1]["step"]
    this = next(x for x in in_turn if x["step"] == step)
    msgs = journal.messages(jconn, sid)
    ratio, samples = journal.calibrate(msgs, all_steps)
    live = journal.live_before(msgs, turn, step)
    pieces, th_n, th_bytes, images = classify(live)
    tools_chars = context_chars = None
    tr = journal.load_trace(iconn, sid, turn)
    if tr:
        if tr.context is not None:
            context_chars = len(tr.context.get("text") or "")
        req = tr.requests.get(this["request_id"])
        defs = journal.trace_tools(iconn, req.get("tools_hash")) if req else None
        if defs:
            tools_chars = len(json.dumps(defs, ensure_ascii=False))
    return Composition(
        session=sid, turn=turn, step=step, steps_in_turn=len(in_turn), real=journal.usage_total(this["usage"]),
        ratio=ratio, ratio_samples=samples, system_chars=len(s["system_prompt"]), tools_chars=tools_chars,
        context_chars=context_chars, pieces=pieces, thinking_blocks=th_n, thinking_bytes=th_bytes, images=images,
        growth=growth(msgs, all_steps, turn), origin_turn=origin_turns(msgs, live), turns=sorted({x['turn'] for x in all_steps}),
    )

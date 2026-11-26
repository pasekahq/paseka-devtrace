"""Parser of a hive head's `head.log`: Claude Code `--output-format stream-json` lines.

One assistant message may span several lines (one per content block, same `message.id`).
Lines of assistant and user messages carry an ISO `timestamp`; a tool call lasts from the line
that carries its `tool_use` to the line that carries its `tool_result`. Model calls are timed
from the previous event to the last line of their message, so they include queueing and
streaming."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from datetime import datetime

MAX_BYTES = 64 << 20  # parse at most this much of a log


def _ts(s: str | None) -> float | None:
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _content_text(c) -> str:
    if isinstance(c, str):
        return c
    if isinstance(c, list):
        parts = []
        for p in c:
            if isinstance(p, dict):
                if p.get("type") == "text":
                    parts.append(p.get("text", ""))
                elif p.get("type") == "image":
                    parts.append("[image]")
                else:
                    parts.append(json.dumps(p, ensure_ascii=False))
        return "\n".join(parts)
    return "" if c is None else json.dumps(c, ensure_ascii=False)


@dataclass
class ToolCall:
    id: str
    name: str
    input: object
    start: float | None
    end: float | None = None
    result: str = ""
    is_error: bool = False
    parent: str | None = None  # parent tool_use id for subagent calls

    @property
    def duration(self) -> float | None:
        if self.start is None or self.end is None:
            return None
        return max(0.0, self.end - self.start)

    @property
    def input_json(self) -> str:
        return json.dumps(self.input, ensure_ascii=False, indent=1)


@dataclass
class ModelCall:
    id: str
    start: float | None
    end: float | None
    usage: dict
    texts: list[str] = field(default_factory=list)
    thinking_chars: int = 0
    thinking_ms: int = 0
    tool_ids: list[str] = field(default_factory=list)
    parent: str | None = None
    model: str = ""
    stop: str | None = None

    @property
    def ctx(self) -> int:
        u = self.usage or {}
        return int(u.get("input_tokens", 0)) + int(u.get("cache_read_input_tokens", 0)) + int(
            u.get("cache_creation_input_tokens", 0)
        )

    @property
    def duration(self) -> float | None:
        if self.start is None or self.end is None:
            return None
        return max(0.0, self.end - self.start)


@dataclass
class HeadLog:
    path: str
    size: int
    truncated: bool = False
    init: dict = field(default_factory=dict)
    calls: list[ModelCall] = field(default_factory=list)
    tools: dict[str, ToolCall] = field(default_factory=dict)
    result: dict = field(default_factory=dict)
    first_ts: float | None = None
    last_ts: float | None = None
    other: dict[str, int] = field(default_factory=dict)
    bad_lines: int = 0
    first_prompt: str = ""

    def tool_list(self) -> list[ToolCall]:
        return sorted(self.tools.values(), key=lambda t: (t.start or 0))


def parse(path: str, run_start: float | None = None) -> HeadLog:
    size = os.path.getsize(path)
    log = HeadLog(path=path, size=size, truncated=size > MAX_BYTES)
    calls: dict[str, ModelCall] = {}
    prev_ts = run_start
    with open(path, "rb") as f:
        data = f.read(MAX_BYTES)
    for raw in data.splitlines():
        if not raw.strip():
            continue
        try:
            o = json.loads(raw)
        except ValueError:
            log.bad_lines += 1
            continue
        if not isinstance(o, dict):
            log.bad_lines += 1
            continue
        typ, sub = o.get("type"), o.get("subtype")
        ts = _ts(o.get("timestamp"))
        if ts is not None:
            log.first_ts = ts if log.first_ts is None else min(log.first_ts, ts)
            log.last_ts = ts if log.last_ts is None else max(log.last_ts, ts)
        if typ == "system" and sub == "init":
            log.init = {
                "model": o.get("model"),
                "cwd": o.get("cwd"),
                "version": o.get("claude_code_version"),
                "tools": o.get("tools") or [],
                "mcp_servers": o.get("mcp_servers") or [],
                "permission": o.get("permissionMode"),
            }
            continue
        if typ == "assistant":
            msg = o.get("message") or {}
            mid = msg.get("id") or o.get("uuid") or f"line{len(calls)}"
            c = calls.get(mid)
            if c is None:
                c = ModelCall(id=mid, start=prev_ts, end=ts, usage=msg.get("usage") or {},
                              parent=o.get("parent_tool_use_id"), model=msg.get("model", ""))
                calls[mid] = c
            else:
                if ts is not None:
                    c.end = ts if c.end is None else max(c.end, ts)
                if msg.get("usage"):
                    c.usage = msg["usage"]
            if msg.get("stop_reason"):
                c.stop = msg["stop_reason"]
            c.thinking_ms += int(o.get("thinking_duration_ms") or 0)
            for b in msg.get("content") or []:
                if not isinstance(b, dict):
                    continue
                bt = b.get("type")
                if bt == "text":
                    c.texts.append(b.get("text", ""))
                elif bt == "thinking":
                    c.thinking_chars += len(b.get("thinking", "") or "")
                elif bt == "tool_use":
                    tid = b.get("id", "")
                    c.tool_ids.append(tid)
                    log.tools[tid] = ToolCall(id=tid, name=b.get("name", "?"), input=b.get("input"),
                                              start=ts, parent=o.get("parent_tool_use_id"))
            if ts is not None:
                prev_ts = ts
            continue
        if typ == "user":
            msg = o.get("message") or {}
            content = msg.get("content")
            if isinstance(content, str) or (
                isinstance(content, list) and not any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content)
            ):
                if not log.first_prompt and not o.get("parent_tool_use_id"):
                    log.first_prompt = _content_text(content)
            for b in content if isinstance(content, list) else []:
                if isinstance(b, dict) and b.get("type") == "tool_result":
                    t = log.tools.get(b.get("tool_use_id", ""))
                    if t is None:
                        continue
                    t.end = ts
                    t.result = _content_text(b.get("content"))
                    t.is_error = bool(b.get("is_error"))
            if ts is not None:
                prev_ts = ts
            continue
        if typ == "result":
            log.result = {k: o.get(k) for k in (
                "subtype", "is_error", "duration_ms", "duration_api_ms", "num_turns", "total_cost_usd",
                "ttft_ms", "usage", "terminal_reason", "stop_reason", "permission_denials")}
            continue
        key = f"{typ}/{sub}" if sub else str(typ)
        log.other[key] = log.other.get(key, 0) + 1
    log.calls = sorted(calls.values(), key=lambda c: (c.end or 0))
    return log

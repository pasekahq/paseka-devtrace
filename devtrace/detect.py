"""Red flags: overloaded context, slow or repeated tools, big tool results, cache rewrites,
qb retries and failures, long or failing hive runs, cards that go in circles."""

from __future__ import annotations

import json
import sqlite3

from .config import Thresholds
from .headlog import HeadLog
from .journal import Turn, result_text
from .util import fmt_bytes, fmt_dur, fmt_tok, jloads

KINDS = {
    "ctx_big": "большой контекст",
    "steps_many": "много шагов",
    "tool_slow": "медленная тулза",
    "tool_result_big": "большой результат тулзы",
    "tool_repeat": "повтор вызова",
    "cache_rewrite": "перезапись кэша",
    "qb_retry": "повтор/фолбэк в qb",
    "qb_fail": "ошибка вызова модели",
    "log_warn": "предупреждение в логе",
    "garden_miss": "сад не ответил",
    "run_long": "долгий запуск",
    "run_failed": "запуск упал",
    "card_loop": "карточка ходит по кругу",
    "card_blocked": "карточка заблокирована",
    "budget_wait": "ждёт бюджет",
}

WARN_WORDS = ("timed out", "timeout", "error", "failed", "refused", "panic", "warning")


def turn_flags(t: Turn, th: Thresholds, log_lines: list[sqlite3.Row] | None = None) -> list[dict]:
    flags: list[dict] = []
    ts = t.end or t.start or 0
    ref = f"{t.session}/{t.turn}"
    ctx = [s.ctx or 0 for s in t.steps]
    if ctx and max(ctx) >= th.ctx_tokens:
        k = ctx.index(max(ctx))
        flags.append({"ts": ts, "kind": "ctx_big", "severity": 2,
                      "title": f"контекст {fmt_tok(max(ctx))} токенов на шаге {k}",
                      "detail": f"порог {fmt_tok(th.ctx_tokens)}"})
    if len(t.steps) >= th.steps_per_turn:
        flags.append({"ts": ts, "kind": "steps_many", "severity": 1, "title": f"{len(t.steps)} шагов за ход"})
    seen: dict[str, int] = {}
    for s in t.steps:
        for call in s.tool_calls():
            key = call.get("name", "") + " " + json.dumps(call.get("input"), ensure_ascii=False, sort_keys=True)
            seen[key] = seen.get(key, 0) + 1
            res = s.result_for(call.get("id", ""))
            if res is not None:
                size = len(result_text(res).encode())
                if size >= th.tool_result_bytes:
                    flags.append({"ts": ts, "kind": "tool_result_big", "severity": 1,
                                  "title": f"{call.get('name')} вернул {fmt_bytes(size)} (шаг {s.index})"})
        if s.index > 0 and (s.usage.get("cache_write") or 0) >= th.cache_write_tokens:
            flags.append({"ts": ts, "kind": "cache_rewrite", "severity": 1,
                          "title": f"шаг {s.index}: записано в кэш {fmt_tok(s.usage.get('cache_write'))}",
                          "detail": "префикс промпта поменялся или кэш истёк"})
        if len(s.attempts) > 1 or any(a.get("outcome") not in (None, "ok") for a in s.attempts):
            outs = ", ".join(f"{a.get('login')}:{a.get('outcome')}" for a in s.attempts)
            flags.append({"ts": ts, "kind": "qb_retry", "severity": 1,
                          "title": f"шаг {s.index}: {len(s.attempts)} попытки ({outs})"})
    for key, n in seen.items():
        if n > 1:
            name = key.split(" ", 1)[0]
            flags.append({"ts": ts, "kind": "tool_repeat", "severity": 1,
                          "title": f"{name} с теми же аргументами {n} раза", "detail": key[:300]})
    for s in t.steps:  # exact tool times from the engine trace
        for tool in s.traced_tools:
            ms = tool.get("ms") or 0
            if ms >= th.tool_gap_seconds * 1000:
                flags.append({"ts": ts, "kind": "tool_slow", "severity": 1,
                              "title": f"{tool.get('name')}: {fmt_dur(ms / 1000)} (шаг {s.index})"})
    for s, gap in t.gaps():
        if s.traced_tools:
            continue  # timed exactly above
        if gap >= th.tool_gap_seconds:
            names = ", ".join(c.get("name", "?") for c in s.tool_calls()) or "без тулз"
            flags.append({"ts": ts, "kind": "tool_slow", "severity": 1,
                          "title": f"после шага {s.index}: {fmt_dur(gap)} ({names})"})
    garden = t.trace.garden if t.trace else None
    if garden and garden.get("error"):
        flags.append({"ts": ts, "kind": "garden_miss", "severity": 1,
                      "title": f"сад не ответил за {fmt_dur((garden.get('ms') or 0) / 1000)}: {garden.get('error')}"[:200],
                      "detail": "ход ушёл без указателей сада"})
    for line in log_lines or []:
        msg = line["message"] or ""
        if any(w in msg.lower() for w in WARN_WORDS):
            flags.append({"ts": ts, "kind": "log_warn", "severity": 1,
                          "title": f"{line['unit']}: {msg[:160]}"})
            break  # one per turn is enough; the turn page lists them all
    # one flag per kind and title
    uniq, out = set(), []
    for f in flags:
        k = (f["kind"], f["title"])
        if k not in uniq:
            uniq.add(k)
            out.append(f)
    return out


def ledger_flag(line: dict, th: Thresholds) -> dict | None:
    total = (line.get("input") or 0) + (line.get("cache_read") or 0) + (line.get("cache_write") or 0)
    if line.get("outcome") not in (None, "ok"):
        return {"ts": line["at"], "kind": "qb_fail", "severity": 2,
                "title": f"{line.get('client')}/{line.get('route')}: {line.get('outcome')} {line.get('error') or ''}".strip(),
                "detail": f"{line.get('login')} {line.get('model')}"}
    if total >= th.ctx_tokens:
        return {"ts": line["at"], "kind": "ctx_big", "severity": 2,
                "title": f"{line.get('client')}/{line.get('route')}: контекст {fmt_tok(total)}",
                "detail": f"{line.get('model')}, {fmt_dur((line.get('duration_ms') or 0) / 1000)}"}
    return None


def card_flags(card_id: str, events: list[sqlite3.Row], runs: list[sqlite3.Row], th: Thresholds) -> list[dict]:
    flags: list[dict] = []
    retries = [e for e in events if e["kind"] == "retry"]
    last = max((e["at"] for e in events), default=0)
    if len(retries) >= th.card_retries:
        flags.append({"ts": last, "kind": "card_loop", "severity": 2, "title": f"{len(retries)} повторов"})
    for e in events:
        data = jloads(e["data"], {})
        reason = data.get("reason", "") if isinstance(data, dict) else ""
        if e["kind"] == "loop_stopped":
            flags.append({"ts": e["at"], "kind": "card_loop", "severity": 2, "title": f"цикл остановлен: {reason}"[:200]})
        elif e["kind"] == "blocked":
            flags.append({"ts": e["at"], "kind": "card_blocked", "severity": 1, "title": f"заблокирована: {reason}"[:200]})
    waits = [e for e in events if e["kind"] == "budget_wait"]
    if waits:
        flags.append({"ts": waits[-1]["at"], "kind": "budget_wait", "severity": 0, "title": f"ждала бюджет {len(waits)} раз"})
    for r in runs:
        if r["duration_s"] and r["duration_s"] >= th.run_seconds:
            flags.append({"ts": r["started_at"], "kind": "run_long", "severity": 1,
                          "title": f"запуск {r['id']} ({r['role']}, {r['model'] or r['vendor']}): {fmt_dur(r['duration_s'])}"})
        stopped = "SIGTERM" in (r["error"] or "")  # the dispatcher stops runs on purpose (steer, cancel)
        if not stopped and ((r["exit_code"] not in (None, 0)) or r["error"]):
            flags.append({"ts": r["started_at"], "kind": "run_failed", "severity": 1,
                          "title": f"запуск {r['id']}: exit {r['exit_code']} {(r['error'] or '')[:120]}".strip()})
    uniq, out = set(), []
    for f in flags:
        k = (f["kind"], f["title"])
        if k not in uniq:
            uniq.add(k)
            out.append(f)
    return out


def head_flags(log: HeadLog, th: Thresholds) -> list[dict]:
    flags: list[dict] = []
    ts = log.last_ts or 0
    if log.calls:
        top = max(log.calls, key=lambda c: c.ctx)
        if top.ctx >= th.ctx_tokens:
            flags.append({"ts": ts, "kind": "ctx_big", "severity": 2, "title": f"контекст до {fmt_tok(top.ctx)} токенов"})
    seen: dict[str, int] = {}
    for t in log.tool_list():
        if t.duration is not None and t.duration >= th.head_tool_seconds:
            flags.append({"ts": ts, "kind": "tool_slow", "severity": 1, "title": f"{t.name}: {fmt_dur(t.duration)}"})
        size = len(t.result.encode())
        if size >= th.tool_result_bytes:
            flags.append({"ts": ts, "kind": "tool_result_big", "severity": 1, "title": f"{t.name} вернул {fmt_bytes(size)}"})
        key = t.name + " " + json.dumps(t.input, ensure_ascii=False, sort_keys=True)
        seen[key] = seen.get(key, 0) + 1
    for key, n in seen.items():
        if n > 1:
            flags.append({"ts": ts, "kind": "tool_repeat", "severity": 1,
                          "title": f"{key.split(' ', 1)[0]} с теми же аргументами {n} раза", "detail": key[:300]})
    main = [c for c in log.calls if not c.parent]
    if len(main) >= th.steps_per_turn * 4:
        flags.append({"ts": ts, "kind": "steps_many", "severity": 0, "title": f"{len(main)} вызовов модели"})
    return flags

"""Pages. Each takes a Ctx and returns HTML."""

from __future__ import annotations

import json
import os
import re
import sqlite3
from collections import Counter
from dataclasses import dataclass, field

from . import composition, detect, headlog, journal
from .config import Config
from .journal import Msg, result_text
from .ui import flag_badge, flags_list, page, pre, qs, ref_link, stat, waterfall
from .util import (esc, esc_link_cards, fmt_bytes, fmt_dur, fmt_int, fmt_tok, fmt_ts, fmt_usd, jdump,
                   jloads, now, ro_connect)

ENGINE_RID = re.compile(r"^s(\d+)-t(\d+)-(\d+)")
EVENTS_SHOWN = 400


class NotFound(Exception):
    pass


@dataclass
class Ctx:
    cfg: Config
    idx: sqlite3.Connection
    collector: object = None
    q: dict = field(default_factory=dict)
    path: str = "/"

    def qi(self, name: str, default: int | None = None) -> int | None:
        v = self.q.get(name)
        try:
            return int(v) if v not in (None, "") else default
        except ValueError:
            return default

    def qf(self, name: str, default: float | None = None) -> float | None:
        v = self.q.get(name)
        try:
            return float(v) if v not in (None, "") else default
        except ValueError:
            return default


def _flags_by_ref(ctx: Ctx, ref_kind: str, refs: list[str]) -> dict[str, list]:
    out: dict[str, list] = {}
    for i in range(0, len(refs), 500):
        chunk = refs[i : i + 500]
        if not chunk:
            continue
        for f in ctx.idx.execute(
            f"SELECT * FROM flags WHERE ref_kind=? AND ref IN ({','.join('?' * len(chunk))}) ORDER BY severity DESC",
            [ref_kind, *chunk],
        ):
            out.setdefault(f["ref"], []).append(f)
    return out


def _badges(flags) -> str:
    return "".join(flag_badge(f["kind"], f["severity"], f["title"]) for f in flags or [])


def _ctx_cell(total: int | None, th: int) -> str:
    if total is None:
        return "—"
    cls = " class=err" if total >= th else ""
    return f"<span{cls}>{fmt_tok(total)}</span>"


def _pct(sorted_vals: list[float], p: float) -> float | None:
    if not sorted_vals:
        return None
    i = min(len(sorted_vals) - 1, int(round(p * (len(sorted_vals) - 1))))
    return sorted_vals[i]


# --- overview ------------------------------------------------------------------------------

def overview(ctx: Ctx) -> str:
    since = now() - 86400
    i = ctx.idx
    turns = i.execute("SELECT count(*), sum(usd), sum(model_ms) FROM turns WHERE end>=?", (since,)).fetchone()
    led = i.execute(
        "SELECT count(*), sum(duration_ms), sum(coalesce(input,0)+coalesce(cache_read,0)+coalesce(cache_write,0)), "
        "sum(output), sum(usd) FROM ledger WHERE at>=?", (since,)
    ).fetchone()
    runs = i.execute("SELECT count(*), sum(duration_s), sum(tokens_in) FROM hive_runs WHERE started_at>=?", (since,)).fetchone()
    nflags = i.execute("SELECT count(*) FROM flags WHERE ts>=?", (since,)).fetchone()[0]
    body = ["<h1>Последние 24 часа</h1><div class=stats>",
            stat("ходов секретаря", fmt_int(turns[0])),
            stat("вызовов модели через qb", fmt_int(led[0])),
            stat("время моделей (qb)", fmt_dur((led[1] or 0) / 1000)),
            stat("вход, токенов (qb)", fmt_tok(led[2] or 0)),
            stat("выход, токенов (qb)", fmt_tok(led[3] or 0)),
            stat("стоимость по прайсу (qb)", fmt_usd(led[4])),
            stat("запусков в улье", fmt_int(runs[0])),
            stat("время запусков улья", fmt_dur(runs[1] or 0)),
            stat("флагов", fmt_int(nflags)),
            "</div>"]
    kinds = i.execute("SELECT kind, max(severity) sev, count(*) n FROM flags WHERE ts>=? GROUP BY kind ORDER BY n DESC", (since,)).fetchall()
    if kinds:
        body.append("<h2>Флаги по видам</h2><p>" + " ".join(
            f'<a href="/flags?kind={esc(k["kind"])}">{flag_badge(k["kind"], k["sev"])}×{k["n"]}</a>' for k in kinds) + "</p>")
    body.append("<h2>Свежие флаги</h2>")
    body.append(flags_list(i.execute("SELECT * FROM flags ORDER BY ts DESC LIMIT 15").fetchall()))
    body.append('<h2>Последние ходы секретаря <a class="small" href="/secretary">все</a></h2>')
    body.append(_turns_table(ctx, i.execute("SELECT * FROM turns ORDER BY end DESC LIMIT 10").fetchall()))
    body.append('<h2>Последние карточки улья <a class="small" href="/hive">все</a></h2>')
    body.append(_cards_table(ctx, i.execute("SELECT * FROM hive_cards ORDER BY last_event DESC LIMIT 10").fetchall()))
    return page("Обзор", "".join(body), ctx.path)


# --- secretary -----------------------------------------------------------------------------

def _turns_table(ctx: Ctx, rows) -> str:
    if not rows:
        return '<p class="mut">Ходов нет.</p>'
    th = ctx.cfg.thresholds
    flags = _flags_by_ref(ctx, "turn", [f"{r['session']}/{r['turn']}" for r in rows])
    out = ["<table><tr><th>Конец</th><th>Сессия</th><th class=num>Ход</th><th class=num>Длит.</th>"
           "<th class=num>Шаги</th><th class=num>Контекст</th><th class=num>Вывод</th><th class=num>$</th>"
           "<th>Тулзы</th><th>Флаги</th><th>Сообщение</th></tr>"]
    for r in rows:
        dur = (r["end"] - r["start"]) if r["end"] and r["start"] else None
        tools = jloads(r["tools"], {}) or {}
        tl = ", ".join(f"{k}×{v}" if v > 1 else k for k, v in sorted(tools.items(), key=lambda x: -x[1]))
        key = r["key"] or ""
        out.append(
            f"<tr><td class=num>{fmt_ts(r['end'])}</td><td class='small mono' title='{esc(key)}'>{esc(key[-28:])}</td>"
            f"<td class=num><a href='/turn/{r['session']}/{r['turn']}'>{r['session']}/{r['turn']}</a></td>"
            f"<td class=num>{fmt_dur(dur)}</td><td class=num>{r['steps']}</td>"
            f"<td class=num>{_ctx_cell(r['ctx_max'], th.ctx_tokens)}</td><td class=num>{fmt_tok(r['out_sum'])}</td>"
            f"<td class=num>{fmt_usd(r['usd'])}</td><td class=small>{esc(tl)}</td>"
            f"<td>{_badges(flags.get(f'{r['session']}/{r['turn']}'))}</td>"
            f"<td class=small>{esc((r['preview'] or '')[:120])}</td></tr>"
        )
    out.append("</table>")
    return "".join(out)


def secretary(ctx: Ctx) -> str:
    sid = ctx.qi("session")
    flagged = ctx.q.get("flagged") == "1"
    where, args = [], []
    if sid is not None:
        where.append("session=?")
        args.append(sid)
    if flagged:
        where.append("flags>0")
    sql = "SELECT * FROM turns" + (" WHERE " + " AND ".join(where) if where else "") + " ORDER BY end DESC LIMIT 300"
    rows = ctx.idx.execute(sql, args).fetchall()
    sess = ctx.idx.execute(
        "SELECT session, key, count(*) n, max(end) last FROM turns GROUP BY session ORDER BY last DESC"
    ).fetchall()
    opts = "".join(
        f"<option value='{s['session']}' {'selected' if s['session'] == sid else ''}>{s['session']}: {esc(s['key'])} ({s['n']})</option>"
        for s in sess
    )
    body = [
        "<h1>Секретарь: ходы движка ulei</h1>",
        "<form class=filters><label>Сессия <select name=session data-autosubmit><option value=''>все</option>",
        opts, "</select></label>",
        f"<label><input type=checkbox name=flagged value=1 {'checked' if flagged else ''} data-autosubmit> только с флагами</label>",
        f" <a href='/context/{sid}'>состав контекста сессии {sid}</a>" if sid is not None else "", "</form>",
        _turns_table(ctx, rows),
    ]
    return page("Секретарь", "".join(body), ctx.path)


def _render_block(b: dict, full: bool = False) -> str:
    t = b.get("type")
    limit = 200_000 if full else 6000
    if t == "text":
        return f"<pre>{esc_link_cards(b.get('text', '')[:limit])}</pre>"
    if t == "thinking":
        return f"<div class='mut small'>thinking: непрозрачный блок {fmt_bytes(len(b.get('opaque', '') or ''))} ({esc(b.get('vendor', ''))})</div>"
    if t == "tool_use":
        inp = jdump(b.get("input"))
        return (f"<div><span class=pill>tool_use</span> <b>{esc(b.get('name'))}</b> "
                f"<span class='mut small mono'>{esc(b.get('id', ''))}</span></div>" + pre(inp, limit))
    if t == "tool_result":
        txt = result_text(b)
        err = " <span class=err>is_error</span>" if b.get("is_error") else ""
        head = (f"<span class=pill>tool_result</span> <span class='mut small mono'>{esc(b.get('id') or b.get('tool_use_id') or '')}</span>"
                f" {fmt_bytes(len(txt.encode()))}{err}")
        if len(txt) > 1500 and not full:
            return f"<details><summary>{head}</summary>{pre(txt, limit)}</details>"
        return f"<div>{head}</div><pre>{esc_link_cards(txt[:limit])}</pre>"
    return f"<pre>{esc(jdump(b)[:limit])}</pre>"


def _render_msg(m: Msg, note: str = "", full: bool = False) -> str:
    role = "tool" if m.role == "user" and m.tool_results() else m.role
    flags = []
    if not m.active:
        flags.append("сейчас в архиве" if m.compacted else "неактивное")
    if m.origin == "compaction":
        flags.append("компакция")
    head = (f"<div class=h><b>{esc(m.role)}</b><span>seq {m.seq}</span><span>ход {m.turn}</span>"
            f"<span>{fmt_int(m.chars())} симв.</span>{''.join(f'<span class=pill>{x}</span>' for x in flags)}{note}</div>")
    return f"<div class='msg role-{role}'>{head}{''.join(_render_block(b, full) for b in m.blocks)}</div>"


def _garden_line(tr) -> str:
    g = tr.garden if tr else None
    if not g:
        return "сад не вызывался"
    took = fmt_dur((g.get("ms") or 0) / 1000)
    if g.get("error"):
        return f"сад не ответил за {took}: {g['error']}"
    return f"сад: {g.get('pointers')} указателей за {took}"


def _context_block(tr) -> str:
    if tr is None or tr.context is None:
        return ("<div class='note small'>Движок при отправке дописывает к этому сообщению контекст хода (напоминание, "
                "указатели сада, контекст канала). Trace движка для этого хода нет: <span class=mono>engine.trace_file</span> "
                "не задан или ход был до его включения.</div>")
    text = tr.context.get("text") or ""
    caller = (tr.turn or {}).get("caller_context_chars")
    head = (f"<h2>Контекст хода: {fmt_int(len(text))} символов, картинок {tr.context.get('images', 0)}</h2>"
            f"<p class='small mut'>Точно то, что движок дописал к сообщению при отправке (из trace). {esc(_garden_line(tr))}"
            f"{f' · контекст канала {fmt_int(caller)} симв.' if caller else ''}</p>")
    return head + (pre(text) if text.strip() else "<p class=mut>Движок ничего не дописал.</p>")


def turn_page(ctx: Ctx, sid: int, turn: int) -> str:
    th = ctx.cfg.thresholds
    j = ro_connect(ctx.cfg.sources.engine_journal)
    try:
        t = journal.build_turn(j, ctx.idx, sid, turn)
        if t is None:
            raise NotFound(f"нет хода {sid}/{turn}")
        last_turn = j.execute("SELECT max(turn) FROM messages WHERE session=?", (sid,)).fetchone()[0]
    finally:
        j.close()
    lo, hi = (t.start or t.end or 0) - 3, (t.end or t.start or 0) + 2
    logs = ctx.idx.execute("SELECT * FROM logs WHERE ts>=? AND ts<=? ORDER BY ts", (lo, hi)).fetchall()
    flags = detect.turn_flags(t, th, logs)
    dur = (t.end - t.start) if t.start and t.end else None
    nav = []
    if turn > 1:
        nav.append(f"<a href='/turn/{sid}/{turn - 1}'>← ход {turn - 1}</a>")
    if last_turn and turn < last_turn:
        nav.append(f"<a href='/turn/{sid}/{turn + 1}'>ход {turn + 1} →</a>")
    body = [
        f"<h1>Ход {sid}/{turn} <span class='mut small mono'>{esc(t.key)}</span></h1>",
        f"<p>{' · '.join(nav)} · <a href='/secretary?session={sid}'>все ходы сессии</a> · "
        f"<a href='/context/{sid}?turn={turn}'>состав контекста</a></p>",
        "<div class=stats>",
        stat("начало (первый вызов модели)", fmt_ts(t.start)), stat("конец (запись в журнал)", fmt_ts(t.end)),
        stat("длительность", fmt_dur(dur)), stat("шагов", str(len(t.steps))),
        stat("контекст макс.", fmt_tok(max((s.ctx or 0 for s in t.steps), default=0))),
        stat("вывод", fmt_tok(sum(int(s.usage.get("output", 0)) for s in t.steps))),
        stat("время модели", fmt_dur(sum(s.model_ms for s in t.steps) / 1000)),
        stat("стоимость по прайсу", fmt_usd(sum(s.usd for s in t.steps))),
        "</div>",
    ]
    if flags:
        body.append("<p>" + "".join(flag_badge(f["kind"], f["severity"], f.get("detail")) + esc(f["title"]) + "<br>" for f in flags) + "</p>")
    inp = t.input
    tr = t.trace
    if inp:
        body.append("<h2>Сообщение, с которого начался ход</h2>" + pre(inp.text()))
        body.append(_context_block(tr))
    # waterfall
    rows = []
    traced = tr is not None and any(s.traced for s in t.steps)
    if traced:
        g = tr.garden
        if g and tr.turn:
            g_end = tr.turn["at"]
            rows.append({"label": "сад: указатели", "start": g_end - (g.get("ms") or 0) / 1000, "end": g_end,
                         "cls": "wait", "title": g.get("error") or f"{g.get('pointers')} указателей",
                         "dur_label": fmt_dur((g.get("ms") or 0) / 1000)})
        for c in tr.compactions:
            rows.append({"label": f"компакция ({esc(c.get('trigger'))})", "start": c.get("start"), "end": c.get("end"),
                         "cls": "wait", "title": f"{c.get('messages_before')} → {c.get('messages_after')} сообщений"})
        for s in t.steps:
            r = s.traced
            if r:
                model = (r.get("route") or {}).get("model") or s.route.get("model") or ""
                rows.append({"label": f"шаг {s.index} · {esc(model)}", "start": r.get("start"), "end": r.get("end"),
                             "cls": "model", "dur_label": fmt_dur((r.get("ms") or 0) / 1000),
                             "title": f"ctx {fmt_tok(journal.usage_total(r.get('usage')))} · {r.get('stop') or r.get('error') or ''}"})
            for tl in s.traced_tools:
                err = " · ошибка" if tl.get("is_error") else ""
                rows.append({"label": f"&nbsp;&nbsp;↳ {esc(tl.get('name'))}", "start": tl.get("start"), "end": tl.get("end"),
                             "cls": "tool", "dur_label": fmt_dur((tl.get("ms") or 0) / 1000),
                             "title": f"{fmt_int(tl.get('result_chars'))} симв. результата{err}"})
        rows.sort(key=lambda r: r["start"] or 0)
    for s in ([] if traced else t.steps):
        names = ", ".join(c.get("name", "?") for c in s.tool_calls())
        if not s.attempts:
            rows.append({"label": f"шаг {s.index}: нет строки в ledger qb", "start": None, "end": None})
        for n, a in enumerate(s.attempts):
            st = a["at"] - (a["duration_ms"] or 0) / 1000
            lab = f"шаг {s.index} · {esc(a.get('model') or '')}"
            if len(s.attempts) > 1:
                lab += f" · попытка {n + 1} {esc(a.get('login') or '')}:{esc(a.get('outcome') or '')}"
            rows.append({"label": lab, "start": st, "end": a["at"], "cls": "model",
                         "title": f"{a.get('login')} ctx {fmt_tok(journal.usage_total(s.usage))} out {s.usage.get('output')}",
                         "dur_label": fmt_dur((a['duration_ms'] or 0) / 1000)})
        gap = next((g for st_, g in t.gaps() if st_ is s), None)
        if gap is not None:
            nxt = t.steps[t.steps.index(s) + 1]
            rows.append({"label": f"&nbsp;&nbsp;↳ {esc(names) or 'без тулз'}", "start": s.end, "end": nxt.start,
                         "cls": "tool" if names else "gap", "title": names})
    if not traced and t.steps and t.steps[-1].end and t.end_at and t.end_at > t.steps[-1].end:
        rows.append({"label": "&nbsp;&nbsp;↳ после последнего шага до записи хода", "start": t.steps[-1].end, "end": t.end_at, "cls": "gap"})
    if t.start and t.end:
        body.append("<h2>Водопад</h2>" + waterfall(rows, t.start, t.end))
        if traced:
            body.append("<p class='mut small'>Время — из trace движка, в миллисекундах: вызов сада, каждый запрос к модели "
                        "(вместе с повторами при перегрузке) и каждая тулза отдельно, параллельные тоже.</p>")
        else:
            body.append("<p class='mut small'>Trace движка для этого хода нет, поэтому время вызовов модели взято из ledger qb "
                        "(конец с точностью до секунды, длительность в мс). Отрезок после шага — это тулзы шага плюс работа движка; "
                        "несколько тулз одного шага здесь не разделить. Что было до первого вызова, не видно.</p>")
    else:
        body.append("<div class=note>В ledger qb нет строк этого хода: водопад не построить.</div>")
    # steps table
    body.append("<h2>Шаги</h2><table><tr><th class=num>Шаг</th><th>Модель / логин</th><th class=num>Модель (qb)</th>"
                "<th class=num>Запрос (движок)</th>"
                "<th class=num>Вход всего</th><th class=num>кэш чтение</th><th class=num>кэш запись</th><th class=num>без кэша</th>"
                "<th class=num>Вывод</th><th>Стоп</th><th>Тулзы → размер результата</th><th class=num>После шага</th><th>Промпт</th></tr>")
    gaps = {id(s): g for s, g in t.gaps()}
    for s in t.steps:
        a = s.attempts[-1] if s.attempts else {}
        tools = []
        timed = {tl.get("id"): tl for tl in s.traced_tools}
        for c in s.tool_calls():
            res = s.result_for(c.get("id", ""))
            size = fmt_bytes(len(result_text(res).encode())) if res is not None else "—"
            tl = timed.get(c.get("id"))
            took = f" · {fmt_dur((tl.get('ms') or 0) / 1000)}" if tl else ""
            tools.append(f"{esc(c.get('name'))}{took} → {size}")
        u = s.usage
        body.append(
            f"<tr><td class=num>{s.index}</td><td class=small>{esc(s.route.get('model') or a.get('model') or '')}<br>"
            f"<span class=mut>{esc(s.route.get('login_label') or a.get('login') or '')}</span></td>"
            f"<td class=num>{fmt_dur(s.model_ms / 1000) if s.attempts else '—'}</td>"
            f"<td class=num>{fmt_dur((s.traced.get('ms') or 0) / 1000) if s.traced else '—'}</td>"
            f"<td class=num>{_ctx_cell(s.ctx, th.ctx_tokens)}</td><td class=num>{fmt_tok(u.get('cache_read'))}</td>"
            f"<td class=num>{fmt_tok(u.get('cache_write'))}</td><td class=num>{fmt_tok(u.get('input'))}</td>"
            f"<td class=num>{fmt_tok(u.get('output'))}</td><td class=small>{esc(a.get('stop') or '')}</td>"
            f"<td class=small>{'<br>'.join(tools)}</td><td class=num>{fmt_dur(gaps.get(id(s)))}</td>"
            f"<td><a href='/turn/{sid}/{turn}/prompt/{s.index}'>что ушло</a></td></tr>"
        )
    body.append("</table>")
    # messages
    body.append("<h2>Сообщения хода</h2>")
    body.extend(_render_msg(m) for m in t.messages)
    if logs:
        body.append("<h2>Логи в окне хода</h2>" + _logs_table(logs))
    return page(f"Ход {sid}/{turn}", "".join(body), "/secretary")


def prompt_page(ctx: Ctx, sid: int, turn: int, step: int) -> str:
    j = ro_connect(ctx.cfg.sources.engine_journal)
    try:
        p = journal.prompt_at(j, ctx.idx, sid, turn, step)
        nsteps = j.execute("SELECT count(*) FROM steps WHERE session=? AND turn=?", (sid, turn)).fetchone()[0]
    finally:
        j.close()
    if p is None:
        raise NotFound(f"нет сессии {sid}")
    full = ctx.q.get("full") == "1"
    real = p.real_total
    est_sys = p.est_system
    hist = [m for m in p.live if m.turn < turn or m.origin == "compaction"]
    cur = [m for m in p.live if m not in hist]
    est_hist = p.est(sum(m.chars() for m in hist))
    est_cur = p.est(sum(m.chars() for m in cur))
    resid = p.residual
    traced = p.context_text is not None or p.tools is not None
    nav = []
    if step > 0:
        nav.append(f"<a href='/turn/{sid}/{turn}/prompt/{step - 1}'>← шаг {step - 1}</a>")
    if step + 1 < nsteps:
        nav.append(f"<a href='/turn/{sid}/{turn}/prompt/{step + 1}'>шаг {step + 1} →</a>")
    body = [
        f"<h1>Что ушло в модель: ход {sid}/{turn}, шаг {step}</h1>",
        f"<p><a href='/turn/{sid}/{turn}'>к ходу</a> · {' · '.join(nav)} · "
        f"<a href='/context/{sid}?turn={turn}&step={step}'>состав контекста по категориям</a></p>",
        "<div class='note small'>" + (
            "Промпт собран из журнала движка (системный промпт и живые сообщения на момент шага) и trace движка "
            "(контекст хода и описания тулз этого запроса). В «остатке» только thinking-блоки и служебное. "
            if traced else
            "Промпт восстановлен из журнала движка: системный промпт сессии и живые сообщения на момент шага. "
            "Trace движка для этого шага нет, поэтому описания тулз, контекст хода (напоминания, указатели сада) "
            "и thinking-блоки попадают в «остаток». ") +
        "Токены блоков оценены по символам: "
        f"<b>{p.ratio:.2f} символа на токен</b>, оценка по {p.ratio_samples} приростам шагов этой сессии"
        f"{' (мало данных, взято значение по умолчанию)' if p.ratio_samples < 3 else ''}.</div>",
        "<div class=stats>",
        stat("вход по факту (usage)", fmt_tok(real) if real is not None else "—"),
        stat("системный промпт ≈", fmt_tok(est_sys)),
        stat(f"история ≈ ({len(hist)} сообщ.)", fmt_tok(est_hist)),
        stat(f"этот ход ≈ ({len(cur)} сообщ.)", fmt_tok(est_cur)),
    ]
    if traced:
        body += [stat("контекст хода ≈", fmt_tok(p.est_context)),
                 stat(f"описания тулз ≈ ({len(p.tools or [])})", fmt_tok(p.est_tools)),
                 stat("остаток ≈ (thinking, служебное)", fmt_tok(resid) if resid is not None else "—")]
    else:
        body.append(stat("остаток ≈ (тулзы, контекст хода, thinking, служебное)", fmt_tok(resid) if resid is not None else "—"))
    body.append("</div>")
    if real:
        parts = [("системный", est_sys, "var(--wait)"), ("история", est_hist, "var(--model)"),
                 ("этот ход", est_cur, "var(--ok)")]
        if traced:
            parts += [("контекст хода", p.est_context, "var(--warn)"), ("тулзы", p.est_tools, "var(--tool)")]
        parts.append(("остаток", max(0, resid or 0), "var(--gap)"))
        total = sum(x[1] for x in parts) or 1
        body.append("<div style='display:flex;height:16px;border-radius:4px;overflow:hidden;margin:4px 0 2px'>" + "".join(
            f"<div title='{n}: ≈{fmt_tok(v)}' style='width:{v / total * 100:.2f}%;background:{c}'></div>" for n, v, c in parts) + "</div>")
        body.append("<div class='legend small mut'>" + "".join(
            f"<span style='background:{c}'></span>{n} {v / total * 100:.0f}%" for n, v, c in parts) + "</div>")
    if p.step and p.step.usage:
        u = p.step.usage
        body.append(f"<p class=small>usage шага: кэш чтение {fmt_tok(u.get('cache_read'))}, кэш запись {fmt_tok(u.get('cache_write'))}, "
                    f"без кэша {fmt_tok(u.get('input'))}, вывод {fmt_tok(u.get('output'))}</p>")
    if p.context_text is not None:
        body.append(f"<h2>Контекст хода: {fmt_int(len(p.context_text))} символов, ≈{fmt_tok(p.est_context)} токенов</h2>"
                    "<p class='mut small'>Дописан к сообщению владельца в каждом запросе этого хода; в журнал не попадает.</p>"
                    + (f"<details><summary>показать</summary>{pre(p.context_text)}</details>" if p.context_text.strip()
                       else "<p class=mut>Пусто.</p>"))
    if p.tools:
        sized = sorted(((len(jdump(t, None)), t) for t in p.tools), key=lambda x: -x[0])
        body.append(f"<h2>Описания тулз: {len(p.tools)}, {fmt_int(p.tools_chars)} символов, ≈{fmt_tok(p.est_tools)} токенов</h2>"
                    "<p class='mut small'>Нажмите на строку, чтобы раскрыть описание и схему аргументов.</p>"
                    "<table><tr><th>Тулза</th><th class=num>символов</th><th class=num>≈ токенов</th></tr>")
        for size, t in sized:
            desc = (t.get("description") or "").split("\n", 1)[0][:140]
            body.append(f"<tr><td class=small><details class=heavy><summary><b>{esc(t.get('name'))}</b> "
                        f"<span class=mut>{esc(desc)}</span></summary>{pre(jdump(t))}</details></td>"
                        f"<td class=num>{fmt_int(size)}</td><td class=num>{fmt_tok(p.est(size))}</td></tr>")
        body.append("</table>")
    added = p.added()
    body.append(f"<h2>Добавилось с предыдущего шага: {len(added)} сообщ., ≈{fmt_tok(p.est(sum(m.chars() for m in added)))} токенов</h2>")
    body.extend(_render_msg(m) for m in added)
    biggest = sorted(p.live, key=lambda m: -m.chars())[:10]
    body.append("<h2>Самые тяжёлые сообщения в контексте</h2><p class='mut small'>Нажмите на строку, чтобы раскрыть сообщение целиком.</p><table><tr><th class=num>seq</th><th class=num>ход</th>"
                "<th>роль</th><th>что внутри</th><th class=num>символов</th><th class=num>≈ токенов</th></tr>")
    for m in biggest:
        body.append(f"<tr><td class=num>{m.seq}</td><td class=num><a href='/turn/{sid}/{m.turn}'>{m.turn}</a></td><td>{esc(m.role)}</td>"
                    f"<td class=small><details class=heavy><summary>{esc(_msg_summary(m))}</summary>{_render_msg(m, full=True)}</details></td>"
                    f"<td class=num>{fmt_int(m.chars())}</td><td class=num>{fmt_tok(p.est(m.chars()))}</td></tr>")
    body.append("</table>")
    body.append(f"<h2>Системный промпт: {fmt_int(len(p.system))} символов, ≈{fmt_tok(est_sys)} токенов</h2>"
                f"<details><summary>показать</summary>{pre(p.system, 400_000)}</details>")
    body.append("<h2>Весь контекст по ходам</h2>")
    by_turn: dict[int, list[Msg]] = {}
    for m in p.live:
        by_turn.setdefault(m.turn, []).append(m)
    for tn, ms in by_turn.items():
        ch = sum(m.chars() for m in ms)
        opened = " open" if tn == turn else ""
        body.append(f"<details{opened}><summary>ход {tn}: {len(ms)} сообщ., {fmt_int(ch)} символов, ≈{fmt_tok(p.est(ch))} токенов</summary>")
        body.extend(_render_msg(m, full=full) for m in ms)
        body.append("</details>")
    return page(f"Промпт {sid}/{turn}/{step}", "".join(body), "/secretary")


def _bar(parts: list[tuple[str, int, str]], width_pct: float = 100.0, height: int = 16) -> str:
    total = sum(v for _, v, _ in parts) or 1
    return (f"<div style='display:flex;height:{height}px;width:{width_pct:.2f}%;border-radius:3px;overflow:hidden'>" + "".join(
        f"<div title='{esc(n)}: ≈{fmt_tok(v)}' style='width:{v / total * 100:.2f}%;background:{c}'></div>"
        for n, v, c in parts if v > 0) + "</div>")


def context_page(ctx: Ctx, sid: int) -> str:
    j = ro_connect(ctx.cfg.sources.engine_journal)
    try:
        c = composition.analyze(j, ctx.idx, sid, ctx.qi("turn"), ctx.qi("step"))
    finally:
        j.close()
    if c is None:
        raise NotFound(f"нет шагов в сессии {sid}")
    est = c.est
    cats = c.by_cat()
    msg_tok = est(c.message_chars)
    parts = [("системный промпт", est(c.system_chars), "var(--wait)")]
    if c.tools_chars is not None:
        parts.append(("описания тулз", est(c.tools_chars), "var(--bad)"))
    if c.context_chars is not None:
        parts.append(("контекст хода", est(c.context_chars), "var(--sel)"))
    parts += [(lab, est(cats.get(k, 0)), col) for k, lab, col in composition.CATEGORIES]
    known = sum(v for _, v, _ in parts)
    rest = max(0, (c.real or 0) - known)
    rest_label = "остаток (thinking, служебное)" if c.tools_chars is not None else "остаток (тулзы, контекст хода, thinking)"
    parts.append((rest_label, rest, "var(--gap)"))
    denom = max(c.real or 0, known) or 1

    i = c.turns.index(c.turn) if c.turn in c.turns else -1
    nav = []
    if i > 0:
        nav.append(f"<a href='/context/{sid}?turn={c.turns[i - 1]}'>← ход {c.turns[i - 1]}</a>")
    if 0 <= i < len(c.turns) - 1:
        nav.append(f"<a href='/context/{sid}?turn={c.turns[i + 1]}'>ход {c.turns[i + 1]} →</a>")
    if c.turns and c.turn != c.turns[-1]:
        nav.append(f"<a href='/context/{sid}'>последний ход</a>")
    nav += [f"<a href='/turn/{sid}/{c.turn}'>к ходу</a>", f"<a href='/turn/{sid}/{c.turn}/prompt/{c.step}'>что ушло, целиком</a>"]
    steps_note = f", шаг {c.step} из {c.steps_in_turn}" if c.steps_in_turn > 1 else ""
    body = [
        f"<h1>Состав контекста: сессия {sid}, ход {c.turn}{steps_note}</h1>",
        f"<p>{' · '.join(nav)}</p>",
        "<div class='note small'>Каждый блок живого набора сообщений, отправленного на этом шаге, отнесён к одной категории. "
        "Токены оценены по символам: <b>{:.2f} символа на токен</b> по {} приростам шагов этой сессии{}. "
        "Возраст считается от этого хода. Строку, которую компакция оставила дословно, страница находит в архиве "
        "и считает от её исходного хода; пересказ и изменённые компакцией строки помечены «из компакции».</div>".format(
            c.ratio, c.ratio_samples, " (мало данных, взято значение по умолчанию)" if c.ratio_samples < 3 else ""),
        "<div class=stats>",
        stat("вход по факту (usage)", fmt_tok(c.real) if c.real is not None else "—"),
        stat(f"сообщения ≈ ({len({p.msg.seq for p in c.pieces})})", fmt_tok(msg_tok)),
        stat("из них старше 5 ходов ≈", fmt_tok(est(sum(p.chars for p in c.pieces if c.age(p) in composition.AGES[3:]))))]
    body += [stat("системный промпт ≈", fmt_tok(est(c.system_chars)))]
    if c.tools_chars is not None:
        body.append(stat("описания тулз ≈", fmt_tok(est(c.tools_chars))))
    body += [stat(rest_label + " ≈", fmt_tok(rest)),
             stat("блоков thinking", f"{c.thinking_blocks} <span class='small mut'>{fmt_bytes(c.thinking_bytes)}</span>"),
             stat("картинок", str(c.images)), "</div>"]
    body.append(_bar(parts))
    body.append("<div class='legend small mut'>" + "".join(
        f"<span style='background:{col}'></span>{esc(n)} {v / denom * 100:.0f}%" for n, v, col in parts if v > 0) + "</div>")

    # categories x age
    ages = composition.AGES
    matrix: dict[str, Counter] = {}
    nblocks: Counter = Counter()
    for p in c.pieces:
        matrix.setdefault(p.cat, Counter())[c.age(p)] += p.chars
        nblocks[p.cat] += 1
    body.append("<h2>По категориям и возрасту</h2><p class='mut small'>≈ токены; доля — от входа по факту.</p>"
                "<table><tr><th>Категория</th><th class=num>блоков</th><th class=num>символов</th><th class=num>≈ токенов</th>"
                "<th class=num>доля</th>" + "".join(f"<th class=num>{esc(a)}</th>" for a in ages) + "</tr>")
    for k, lab, col in composition.CATEGORIES:
        if not nblocks[k]:
            continue
        row = matrix.get(k, Counter())
        body.append(f"<tr><td><span class=blk style='width:10px;background:{col}'></span> {esc(lab)}</td>"
                    f"<td class=num>{nblocks[k]}</td><td class=num>{fmt_int(cats[k])}</td><td class=num>{fmt_tok(est(cats[k]))}</td>"
                    f"<td class=num>{est(cats[k]) / denom * 100:.1f}%</td>"
                    + "".join(f"<td class=num>{fmt_tok(est(row[a])) if row[a] else ''}</td>" for a in ages) + "</tr>")
    body.append("</table>")

    # tools
    tools: dict[str, dict] = {}
    for p in c.pieces:
        if p.cat in ("tool_use", "tool_result"):
            t = tools.setdefault(p.tool, {"calls": 0, "args": 0, "res": 0, "max": 0, "old": 0})
            if p.cat == "tool_use":
                t["calls"] += 1
                t["args"] += p.chars
            else:
                t["res"] += p.chars
                t["max"] = max(t["max"], p.chars)
            if c.age(p) != ages[0]:
                t["old"] += p.chars
    if tools:
        body.append("<h2>Тулзы</h2><p class='mut small'>«С прошлых ходов» — то, что тулза принесла раньше этого хода и всё ещё лежит в контексте.</p>"
                    "<table><tr><th>Тулза</th><th class=num>вызовов</th><th class=num>аргументы, симв.</th>"
                    "<th class=num>результаты, симв.</th><th class=num>макс. результат</th><th class=num>≈ токенов</th>"
                    "<th class=num>доля</th><th class=num>с прошлых ходов ≈</th></tr>")
        for name, t in sorted(tools.items(), key=lambda x: -(x[1]["args"] + x[1]["res"])):
            tot = est(t["args"] + t["res"])
            body.append(f"<tr><td class=mono>{esc(name)}</td><td class=num>{t['calls']}</td><td class=num>{fmt_int(t['args'])}</td>"
                        f"<td class=num>{fmt_int(t['res'])}</td><td class=num>{fmt_int(t['max'])}</td><td class=num>{fmt_tok(tot)}</td>"
                        f"<td class=num>{tot / denom * 100:.1f}%</td><td class=num>{fmt_tok(est(t['old']))}</td></tr>")
        body.append("</table>")

    # background events
    evs = [p for p in c.pieces if p.cat == "event"]
    if evs:
        kinds: dict[str, dict] = {}
        for p in evs:
            k = kinds.setdefault(p.kind, {"n": 0, "chars": 0, "pre": 0, "fields": Counter()})
            k["n"] += 1
            k["chars"] += p.chars
            k["pre"] += p.preamble
            k["fields"].update(p.fields)
        body.append("<h2>Фоновые события</h2><p class='mut small'>Преамбула — инструкция перед JSON события, она повторяется "
                    "в каждом событии. Поля — что внутри JSON.</p><table><tr><th>Вид</th><th class=num>событий</th>"
                    "<th class=num>символов</th><th class=num>≈ токенов</th><th class=num>преамбула</th><th>самые тяжёлые поля</th></tr>")
        for kind, k in sorted(kinds.items(), key=lambda x: -x[1]["chars"]):
            top = ", ".join(f"<span class=mono>{esc(f)}</span> {fmt_int(v)}" for f, v in k["fields"].most_common(3))
            body.append(f"<tr><td class=mono>{esc(kind)}</td><td class=num>{k['n']}</td><td class=num>{fmt_int(k['chars'])}</td>"
                        f"<td class=num>{fmt_tok(est(k['chars']))}</td><td class=num>{fmt_int(k['pre'])}</td><td class=small>{top}</td></tr>")
        body.append("</table>")

    # heaviest blocks
    heavy = sorted(c.pieces, key=lambda p: -p.chars)[:15]
    body.append("<h2>Самые тяжёлые блоки</h2><p class='mut small'>Нажмите на строку, чтобы раскрыть блок.</p>"
                "<table><tr><th>Категория</th><th>Тулза / вид</th><th class=num>ход</th><th>возраст</th>"
                "<th class=num>символов</th><th class=num>≈ токенов</th></tr>")
    for p in heavy:
        lead = (p.block.get("text") or result_text(p.block) if p.cat != "tool_use" else jdump(p.block.get("input")))[:100]
        body.append(f"<tr><td class=small><details class=heavy><summary>{esc(composition.LABELS[p.cat])}: "
                    f"<span class=mut>{esc(lead.replace(chr(10), ' '))}</span></summary>{_render_block(p.block, full=True)}</details></td>"
                    f"<td class='small mono'>{esc(p.tool or p.kind)}</td>"
                    f"<td class=num><a href='/turn/{sid}/{c.msg_turn(p.msg)}'>{c.msg_turn(p.msg)}</a></td><td class=small>{esc(c.age(p))}</td>"
                    f"<td class=num>{fmt_int(p.chars)}</td><td class=num>{fmt_tok(est(p.chars))}</td></tr>")
    body.append("</table>")

    # growth over the session
    if c.growth:
        rows = []
        for g in c.growth:
            segs = [(lab, est(g["cats"].get(k, 0)), col) for k, lab, col in composition.CATEGORIES]
            known_g = sum(v for _, v, _ in segs)
            segs.append(("остальное: системный промпт, тулзы, контекст хода, thinking", max(0, (g["real"] or 0) - known_g), "var(--gap)"))
            rows.append((g, segs, max(g["real"] or 0, known_g)))
        top = max(r[2] for r in rows) or 1
        body.append(f"<h2>Как менялся состав по ходам (последние {len(rows)})</h2>"
                    "<p class='mut small'>Последний шаг каждого хода. Длина полосы — вход по факту, цвета — те же категории.</p><div class=wf>")
        for g, segs, total in rows:
            cur = " style='font-weight:600'" if g["turn"] == c.turn else ""
            body.append(f"<div class=row><div class=lab{cur}><a href='/context/{sid}?turn={g['turn']}'>ход {g['turn']}</a></div>"
                        f"<div>{_bar(segs, total / top * 100, 10)}</div><div class=d>{fmt_tok(total)}</div></div>")
        body.append("</div>")
    return page(f"Состав контекста {sid}/{c.turn}", "".join(body), "/secretary")


def _msg_summary(m: Msg) -> str:
    parts = []
    for b in m.blocks:
        t = b.get("type")
        if t == "text":
            parts.append("текст: " + b.get("text", "")[:80].replace("\n", " "))
        elif t == "tool_use":
            parts.append(f"вызов {b.get('name')}")
        elif t == "tool_result":
            parts.append(f"результат {fmt_bytes(len(result_text(b).encode()))}: " + result_text(b)[:60].replace("\n", " "))
        elif t == "thinking":
            parts.append("thinking")
        else:
            parts.append(str(t))
    return "; ".join(parts)[:300]


# --- hive ------------------------------------------------------------------------------------

def _cards_table(ctx: Ctx, rows) -> str:
    if not rows:
        return '<p class="mut">Карточек нет.</p>'
    ids = [r["id"] for r in rows]
    flags = _flags_by_ref(ctx, "card", ids)
    runs: dict[str, tuple] = {}
    for i in range(0, len(ids), 500):
        chunk = ids[i : i + 500]
        for r in ctx.idx.execute(
            f"SELECT card_id, count(*), sum(duration_s), sum(tokens_in) FROM hive_runs WHERE card_id IN ({','.join('?' * len(chunk))}) GROUP BY card_id",
            chunk,
        ):
            runs[r[0]] = (r[1], r[2], r[3])
    out = ["<table><tr><th>Последнее событие</th><th>Карточка</th><th>Название</th><th>Класс</th><th>Состояние</th>"
           "<th class=num>Раунд</th><th class=num>Запуски</th><th class=num>Время запусков</th><th>Флаги</th></tr>"]
    for r in rows:
        n, d, _ = runs.get(r["id"], (0, None, None))
        cls = r["card_class"] or r["kind"] or ""
        out.append(
            f"<tr><td class=num>{fmt_ts(r['last_event'])}</td><td class=mono><a href='/card/{esc(r['id'])}'>{esc(r['id'])}</a></td>"
            f"<td>{esc((r['title'] or '')[:110])}</td><td class=small>{esc(cls)}</td><td class=small>{esc(r['state'])}"
            f"{'<br><span class=mut>' + esc((r['block_reason'] or r['wait_reason'] or '')[:80]) + '</span>' if (r['block_reason'] or r['wait_reason']) else ''}</td>"
            f"<td class=num>{r['round'] if r['round'] is not None else ''}</td><td class=num>{n}</td><td class=num>{fmt_dur(d) if d else '—'}</td>"
            f"<td>{_badges(flags.get(r['id']))}</td></tr>"
        )
    out.append("</table>")
    return "".join(out)


def hive(ctx: Ctx) -> str:
    i = ctx.idx
    state, cls, text = ctx.q.get("state", ""), ctx.q.get("cls", ""), ctx.q.get("q", "")
    flagged = ctx.q.get("flagged") == "1"
    where, args = [], []
    if state:
        where.append("state=?")
        args.append(state)
    if cls:
        where.append("coalesce(card_class, kind)=?")
        args.append(cls)
    if flagged:
        where.append("flags>0")
    if text:
        where.append("(title LIKE ? OR id LIKE ?)")
        args += [f"%{text}%", f"%{text}%"]
    rows = i.execute("SELECT * FROM hive_cards" + (" WHERE " + " AND ".join(where) if where else "")
                     + " ORDER BY last_event DESC LIMIT 300", args).fetchall()
    states = [r[0] for r in i.execute("SELECT DISTINCT state FROM hive_cards ORDER BY 1") if r[0]]
    classes = [r[0] for r in i.execute("SELECT DISTINCT coalesce(card_class, kind) FROM hive_cards ORDER BY 1") if r[0]]
    since = now() - 86400
    by_model = i.execute(
        "SELECT coalesce(nullif(model,''), vendor) m, role, count(*) n, avg(duration_s) d, sum(duration_s) s, "
        "sum(case when exit_code not in (0) or error is not null then 1 else 0 end) bad "
        "FROM hive_runs WHERE started_at>=? GROUP BY 1, 2 ORDER BY s DESC", (since,)).fetchall()
    sel = lambda name, vals, cur: (f"<select name={name} data-autosubmit><option value=''>все</option>" + "".join(
        f"<option {'selected' if v == cur else ''}>{esc(v)}</option>" for v in vals) + "</select>")
    body = ["<h1>Улей</h1><h2>Запуски за 24 часа</h2><table><tr><th>Модель / исполнитель</th><th>Роль</th><th class=num>Запусков</th>"
            "<th class=num>Среднее</th><th class=num>Всего</th><th class=num>С ошибкой</th></tr>"]
    for r in by_model:
        body.append(f"<tr><td>{esc(r['m'])}</td><td>{esc(r['role'])}</td><td class=num>{r['n']}</td><td class=num>{fmt_dur(r['d'])}</td>"
                    f"<td class=num>{fmt_dur(r['s'])}</td><td class=num>{r['bad'] or ''}</td></tr>")
    body.append("</table><h2>Карточки</h2>")
    body.append(f"<form class=filters><label>Состояние {sel('state', states, state)}</label><label>Класс {sel('cls', classes, cls)}</label>"
                f"<label>Поиск <input name=q value='{esc(text)}' placeholder='название или id'></label>"
                f"<label><input type=checkbox name=flagged value=1 {'checked' if flagged else ''} data-autosubmit> только с флагами</label></form>")
    body.append(_cards_table(ctx, rows))
    return page("Улей", "".join(body), ctx.path)


def _hive_conn(ctx: Ctx) -> sqlite3.Connection:
    h = ro_connect(ctx.cfg.sources.hive_db)
    h.row_factory = sqlite3.Row
    return h


def card_page(ctx: Ctx, card_id: str) -> str:
    th = ctx.cfg.thresholds
    h = _hive_conn(ctx)
    try:
        c = h.execute("SELECT * FROM cards WHERE id=?", (card_id,)).fetchone()
        if c is None:
            raise NotFound(f"нет карточки {card_id}")
        events = h.execute("SELECT * FROM events WHERE card_id=? ORDER BY id", (card_id,)).fetchall()
        runs = h.execute(
            "SELECT id, card_id, round, role, vendor, model, effort, status, started_at, ended_at, duration_s, exit_code, "
            "outcome, verdict, tokens_in, tokens_out, run_dir, substr(error,1,1000) error, length(prompt) prompt_len "
            "FROM runs WHERE card_id=? ORDER BY id", (card_id,)).fetchall()
        gates = h.execute("SELECT * FROM gates WHERE card_id=? ORDER BY round", (card_id,)).fetchall()
        links = h.execute("SELECT 'out' dir, kind, target_id other FROM links WHERE card_id=? UNION ALL "
                          "SELECT 'in', kind, card_id FROM links WHERE target_id=?", (card_id, card_id)).fetchall()
    finally:
        h.close()
    keys = c.keys()
    flags = detect.card_flags(card_id, events, runs, th)
    body = [f"<h1><span class=mono>{esc(card_id)}</span> {esc(c['title'])}</h1><div class=stats>",
            stat("состояние", esc(c["state"])), stat("класс", esc((c["card_class"] if "card_class" in keys else None) or c["kind"])),
            stat("ступень", str(c["step"])), stat("раунд", str(c["round"])), stat("создана", fmt_ts(c["created_at"])),
            stat("обновлена", fmt_ts(c["updated_at"])), stat("завершена", fmt_ts(c["finished_at"])),
            stat("источник", esc(c["source"])), "</div>"]
    if c["block_reason"]:
        body.append(f"<div class=note>Блок: {esc(c['block_reason'])}</div>")
    if flags:
        body.append("<p>" + "".join(flag_badge(f["kind"], f["severity"]) + esc(f["title"]) + "<br>" for f in flags) + "</p>")
    if links:
        body.append("<p>Связи: " + ", ".join(
            f"{esc(l['kind'])} {'→' if l['dir'] == 'out' else '←'} <a class=mono href='/card/{esc(l['other'])}'>{esc(l['other'])}</a>" for l in links) + "</p>")
    for k in ("goal", "acceptance", "body", "result", "feedback"):
        if k in keys and c[k]:
            body.append(f"<details><summary>{k} ({fmt_int(len(c[k]))} симв.)</summary>{pre(c[k])}</details>")
    # timeline
    pts = [e["at"] for e in events] + [r["started_at"] for r in runs if r["started_at"]] + [r["ended_at"] for r in runs if r["ended_at"]]
    if pts:
        if any(r["status"] in ("running", "starting") and not r["ended_at"] for r in runs):
            pts.append(now())
        t0, t1 = min(pts), max(max(pts), min(pts) + 1)
        rows = []
        for r in runs:
            end = r["ended_at"] or (now() if r["status"] in ("running", "starting") else r["started_at"])
            rows.append({"label": f"<a href='/run/{r['id']}'>{r['id']}</a> {esc(r['role'])} r{r['round']} {esc(r['model'] or r['vendor'])}",
                         "start": r["started_at"], "end": end, "cls": "model" if r["role"] == "worker" else "wait",
                         "title": f"{r['status']} {r['outcome'] or ''}"})
        for g in gates:
            if g["at"]:
                d = g["duration_s"] or 0
                rows.append({"label": f"гейт r{g['round']}: {'ок' if g['passed'] else 'не прошёл'}", "start": g["at"] - d, "end": g["at"], "cls": "tool"})
        rows.sort(key=lambda r: r["start"] or 0)
        if rows:
            body.append("<h2>Запуски и гейты</h2>" + waterfall(rows, t0, t1))
    body.append("<h2>Запуски</h2><table><tr><th>id</th><th>Роль</th><th class=num>Раунд</th><th>Исполнитель</th><th>Статус</th>"
                "<th>Начало</th><th class=num>Длит.</th><th class=num>Токены вх/вых</th><th>Исход</th><th class=num>Промпт</th></tr>")
    for r in runs:
        body.append(
            f"<tr><td><a href='/run/{r['id']}'>{r['id']}</a></td><td>{esc(r['role'])}</td><td class=num>{r['round']}</td>"
            f"<td class=small>{esc(r['vendor'])} {esc(r['model'] or '')} {esc(r['effort'] or '')}</td><td>{esc(r['status'])}</td>"
            f"<td class=num>{fmt_ts(r['started_at'])}</td><td class=num>{fmt_dur(r['duration_s'])}</td>"
            f"<td class=num>{fmt_tok(r['tokens_in'])} / {fmt_tok(r['tokens_out'])}</td>"
            f"<td class=small>{esc(r['outcome'] or '')} {esc(r['verdict'] or '')} {('<span class=err>' + esc(r['error'][:120]) + '</span>') if r['error'] else ''}</td>"
            f"<td class=num>{fmt_int(r['prompt_len'])}</td></tr>")
    body.append("</table>")
    if gates:
        body.append("<h2>Гейты</h2>")
        for g in gates:
            body.append(f"<details><summary>раунд {g['round']}: {'прошёл' if g['passed'] else 'не прошёл'}, exit {g['exit_code']}, "
                        f"{fmt_dur(g['duration_s'])}, {fmt_ts(g['at'])}</summary>{pre(g['command'] or '')}{pre(g['output'] or '')}</details>")
    shown = events[-EVENTS_SHOWN:]
    more = f", показаны последние {len(shown)}" if len(shown) < len(events) else ""
    body.append(f"<h2>События ({len(events)}{more})</h2><table><tr><th>Когда</th><th>Событие</th><th>Кто</th><th>Данные</th></tr>")
    for e in reversed(shown):
        data = e["data"] or ""
        d = jloads(data, None)
        txt = jdump(d) if d is not None else data
        cell = f"<details><summary class=small>{esc(txt[:140])}</summary>{pre(txt)}</details>" if len(txt) > 140 else f"<span class=small>{esc_link_cards(txt)}</span>"
        body.append(f"<tr><td class=num>{fmt_ts(e['at'])}</td><td>{esc(e['kind'])}</td><td class=small>{esc(e['actor'])}</td><td>{cell}</td></tr>")
    body.append("</table>")
    return page(card_id, "".join(body), "/hive")


def run_page(ctx: Ctx, run_id: int) -> str:
    th = ctx.cfg.thresholds
    h = _hive_conn(ctx)
    try:
        r = h.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
        if r is None:
            raise NotFound(f"нет запуска {run_id}")
        title = h.execute("SELECT title FROM cards WHERE id=?", (r["card_id"],)).fetchone()
    finally:
        h.close()
    body = [f"<h1>Запуск {run_id}: <a class=mono href='/card/{esc(r['card_id'])}'>{esc(r['card_id'])}</a> "
            f"<span class=small>{esc(title[0] if title else '')}</span></h1><div class=stats>",
            stat("роль", f"{esc(r['role'])} r{r['round']}"), stat("исполнитель", f"{esc(r['vendor'])} {esc(r['model'] or '')} {esc(r['effort'] or '')}"),
            stat("статус", esc(r["status"])), stat("начало", fmt_ts(r["started_at"])), stat("длительность", fmt_dur(r["duration_s"])),
            stat("токены вх/вых", f"{fmt_tok(r['tokens_in'])} / {fmt_tok(r['tokens_out'])}"),
            stat("exit / исход", f"{r['exit_code']} {esc(r['outcome'] or '')} {esc(r['verdict'] or '')}"), "</div>"]
    if r["error"]:
        body.append(f"<div class=note>Ошибка: {esc(r['error'][:2000])}</div>")
    body.append(f"<details><summary>Промпт головы ({fmt_int(len(r['prompt'] or ''))} симв.)</summary>{pre(r['prompt'] or '')}</details>")
    if r["report"]:
        body.append(f"<details><summary>Отчёт ({fmt_int(len(r['report']))} симв.)</summary>{pre(r['report'])}</details>")
    run_dir = r["run_dir"] or ""
    path = os.path.join(run_dir, "head.log") if run_dir else ""
    if not path or not os.path.exists(path):
        files = []
        if run_dir and os.path.isdir(run_dir):
            for f in sorted(os.listdir(run_dir))[:50]:
                try:
                    files.append(f"{esc(f)} ({fmt_bytes(os.path.getsize(os.path.join(run_dir, f)))})")
                except OSError:
                    pass
        body.append(f"<div class=note>head.log нет. Каталог запуска: <span class=mono>{esc(run_dir)}</span><br>{'<br>'.join(files)}</div>")
        return page(f"Запуск {run_id}", "".join(body), "/hive")
    log = headlog.parse(path, r["started_at"])
    flags = detect.head_flags(log, th)
    res = log.result or {}
    body.append("<h2>head.log</h2><div class=stats>" + "".join([
        stat("размер лога", fmt_bytes(log.size) + (" (обрезан)" if log.truncated else "")),
        stat("вызовов модели", str(len(log.calls))), stat("вызовов тулз", str(len(log.tools))),
        stat("время всего (result)", fmt_dur((res.get("duration_ms") or 0) / 1000) if res else "—"),
        stat("время API (result)", fmt_dur((res.get("duration_api_ms") or 0) / 1000) if res else "—"),
        stat("контекст макс.", fmt_tok(max((c.ctx for c in log.calls), default=0))),
        stat("стоимость (result)", fmt_usd(res.get("total_cost_usd"))),
    ]) + "</div>")
    if flags:
        body.append("<p>" + "".join(flag_badge(f["kind"], f["severity"]) + esc(f["title"]) + "<br>" for f in flags) + "</p>")
    if log.init:
        mcp = ", ".join(f"{m.get('name')}:{m.get('status')}" if isinstance(m, dict) else str(m) for m in log.init.get("mcp_servers") or [])
        body.append(f"<p class=small>Claude Code {esc(log.init.get('version'))}, {esc(log.init.get('model'))}, "
                    f"{len(log.init.get('tools') or [])} тулз, MCP: {esc(mcp) or '—'}</p>")
    # waterfall
    t0 = r["started_at"] or log.first_ts
    t1 = max(x for x in [log.last_ts, r["ended_at"], t0] if x)
    events = []
    for c in log.calls:
        events.append((c.end or 0, {"label": f"{'&nbsp;&nbsp;↳ ' if c.parent else ''}модель · ctx {fmt_tok(c.ctx)} · out {fmt_tok((c.usage or {}).get('output_tokens'))}",
                                    "start": c.start, "end": c.end, "cls": "model", "title": c.model}))
    for tcall in log.tool_list():
        events.append((tcall.start or 0, {"label": f"{'&nbsp;&nbsp;↳ ' if tcall.parent else ''}&nbsp;&nbsp;{esc(tcall.name)} · {fmt_bytes(len(tcall.result.encode()))}",
                                          "start": tcall.start, "end": tcall.end, "cls": "tool", "title": _short_input(tcall.input)}))
    events.sort(key=lambda x: x[0])
    rows = [e for _, e in events]
    if t0 and t1 and rows:
        shown = rows[:400]
        body.append(waterfall(shown, t0, t1))
        if len(rows) > 400:
            body.append(f"<p class=mut>показаны первые 400 из {len(rows)} строк</p>")
    ctxs = [c.ctx for c in log.calls if not c.parent]
    if ctxs:
        top = max(ctxs) or 1
        body.append("<h3>Рост контекста по вызовам</h3><div class=hist>" + "".join(
            f"<div style='height:{v / top * 100:.1f}%' title='{fmt_tok(v)}'></div>" for v in ctxs) + "</div>")
    agg: dict[str, list] = {}
    for tcall in log.tool_list():
        a = agg.setdefault(tcall.name, [0, 0.0, 0.0, 0, 0])
        a[0] += 1
        a[1] += tcall.duration or 0
        a[2] = max(a[2], tcall.duration or 0)
        a[3] += len(tcall.result.encode())
        a[4] += 1 if tcall.is_error else 0
    if agg:
        body.append("<h2>Тулзы</h2><table><tr><th>Тулза</th><th class=num>Вызовов</th><th class=num>Время всего</th>"
                    "<th class=num>Макс.</th><th class=num>Результаты</th><th class=num>Ошибок</th></tr>")
        for name, a in sorted(agg.items(), key=lambda x: -x[1][1]):
            body.append(f"<tr><td>{esc(name)}</td><td class=num>{a[0]}</td><td class=num>{fmt_dur(a[1])}</td><td class=num>{fmt_dur(a[2])}</td>"
                        f"<td class=num>{fmt_bytes(a[3])}</td><td class=num>{a[4] or ''}</td></tr>")
        body.append("</table>")
    body.append("<h2>Шаги</h2>")
    for n, c in enumerate(log.calls):
        u = c.usage or {}
        body.append(f"<div class='msg role-assistant'><div class=h><b>{'↳ ' if c.parent else ''}вызов {n}</b><span>{fmt_ts(c.end)}</span>"
                    f"<span>{fmt_dur(c.duration)}</span><span>ctx {fmt_tok(c.ctx)} (кэш {fmt_tok(u.get('cache_read_input_tokens'))}, "
                    f"запись {fmt_tok(u.get('cache_creation_input_tokens'))})</span><span>out {fmt_tok(u.get('output_tokens'))}</span>"
                    f"{'<span>thinking ' + fmt_dur(c.thinking_ms / 1000) + '</span>' if c.thinking_ms else ''}"
                    f"<span>{esc(c.stop or '')}</span></div>")
        for tx in c.texts:
            if tx.strip():
                body.append(pre(tx, 4000))
        for tid in c.tool_ids:
            tcall = log.tools.get(tid)
            if not tcall:
                continue
            err = " <span class=err>ошибка</span>" if tcall.is_error else ""
            body.append(f"<details><summary><span class=pill>{esc(tcall.name)}</span> {fmt_dur(tcall.duration)} · результат "
                        f"{fmt_bytes(len(tcall.result.encode()))}{err} <span class='mut small'>{esc(_short_input(tcall.input))}</span></summary>"
                        f"{pre(tcall.input_json, 8000)}{pre(tcall.result, 8000)}</details>")
        body.append("</div>")
    if log.other:
        body.append("<p class='mut small'>Прочие строки: " + ", ".join(f"{esc(k)}×{v}" for k, v in sorted(log.other.items())) + "</p>")
    return page(f"Запуск {run_id}", "".join(body), "/hive")


def _short_input(v) -> str:
    if isinstance(v, dict):
        for k in ("command", "file_path", "path", "pattern", "query", "url", "description", "prompt"):
            if k in v:
                return f"{k}: {str(v[k])[:140]}"
    return json.dumps(v, ensure_ascii=False)[:140]


# --- qb --------------------------------------------------------------------------------------

def qb(ctx: Ctx) -> str:
    hours = ctx.qf("h", 24.0)
    t_to = ctx.qf("to") or now()
    t_from = ctx.qf("from") or (t_to - hours * 3600)
    client, route = ctx.q.get("client", ""), ctx.q.get("route", "")
    where, args = ["at>=?", "at<?"], [t_from, t_to]
    if client:
        where.append("client=?")
        args.append(client)
    if route:
        where.append("route=?")
        args.append(route)
    rows = [dict(r) for r in ctx.idx.execute(f"SELECT * FROM ledger WHERE {' AND '.join(where)} ORDER BY at", args)]
    for r in rows:
        r["ctx"] = (r["input"] or 0) + (r["cache_read"] or 0) + (r["cache_write"] or 0)
    groups: dict[tuple, list] = {}
    for r in rows:
        groups.setdefault((r["client"], r["route"]), []).append(r)
    th = ctx.cfg.thresholds
    filt = qs({"from": int(t_from), "to": int(t_to)})
    body = [f"<h1>qb: вызовы моделей</h1><p class=mut>{fmt_ts(t_from)} — {fmt_ts(t_to)}"
            f"{' · клиент ' + esc(client) if client else ''}{' · маршрут ' + esc(route) if route else ''}</p>",
            "<form class=filters>" + "".join(
                f"<a href='/qb?{qs({'h': h, 'client': client, 'route': route})}'>{lbl}</a>" for h, lbl in ((1, '1 ч'), (6, '6 ч'), (24, '24 ч'), (168, '7 дн')))
            + (" · <a href='/qb'>сбросить фильтр</a>" if client or route else "") + "</form>",
            "<table><tr><th>Клиент</th><th>Маршрут</th><th class=num>Вызовов</th><th class=num>Время всего</th><th class=num>p50</th>"
            "<th class=num>p95</th><th class=num>Контекст ср.</th><th class=num>Контекст макс.</th><th class=num>Вход всего</th>"
            "<th class=num>из них кэш</th><th class=num>Вывод</th><th class=num>$ по прайсу</th><th class=num>Неудач</th></tr>"]
    for (c, rt), g in sorted(groups.items(), key=lambda x: -sum(r["duration_ms"] or 0 for r in x[1])):
        d = sorted((r["duration_ms"] or 0) / 1000 for r in g)
        ctxs = [r["ctx"] for r in g]
        tin = sum(ctxs)
        cache = sum(r["cache_read"] or 0 for r in g)
        bad = sum(1 for r in g if r["outcome"] not in (None, "ok"))
        body.append(
            f"<tr><td><a href='/qb?{qs({'client': c, 'from': int(t_from), 'to': int(t_to)})}'>{esc(c)}</a></td>"
            f"<td><a href='/qb?{qs({'client': c, 'route': rt, 'from': int(t_from), 'to': int(t_to)})}'>{esc(rt)}</a></td>"
            f"<td class=num>{fmt_int(len(g))}</td><td class=num>{fmt_dur(sum(d))}</td><td class=num>{fmt_dur(_pct(d, .5))}</td>"
            f"<td class=num>{fmt_dur(_pct(d, .95))}</td><td class=num>{fmt_tok(tin / len(g))}</td><td class=num>{_ctx_cell(max(ctxs), th.ctx_tokens)}</td>"
            f"<td class=num>{fmt_tok(tin)}</td><td class=num>{(cache / tin * 100 if tin else 0):.0f}%</td>"
            f"<td class=num>{fmt_tok(sum(r['output'] or 0 for r in g))}</td><td class=num>{fmt_usd(sum(r['usd'] or 0 for r in g))}</td>"
            f"<td class=num>{'<span class=err>' + str(bad) + '</span>' if bad else ''}</td></tr>")
    body.append("</table>")
    if rows:
        span = t_to - t_from
        nb = 48 if span > 6 * 3600 else 60
        width = span / nb
        hist = [0] * nb
        for r in rows:
            k = min(nb - 1, int((r["at"] - t_from) / width))
            hist[k] += 1
        top = max(hist) or 1
        body.append(f"<h3>Вызовов по времени (шаг {fmt_dur(width)})</h3><div class=hist>" + "".join(
            f"<div style='height:{v / top * 100:.1f}%' title='{fmt_ts(t_from + i * width, False)}: {v}'></div>" for i, v in enumerate(hist)) + "</div>")
        tools: dict[str, int] = {}
        for r in rows:
            for t in jloads(r["tools"], []) or []:
                tools[t] = tools.get(t, 0) + 1
        if tools:
            body.append("<h3>Тулзы в ответах моделей</h3><p class=small>" + ", ".join(
                f"{esc(k)} {v}" for k, v in sorted(tools.items(), key=lambda x: -x[1])[:40]) + "</p>")
    body.append("<h2>Самые большие контексты</h2>" + _ledger_table(sorted(rows, key=lambda r: -r["ctx"])[:25], th))
    body.append("<h2>Самые долгие вызовы</h2>" + _ledger_table(sorted(rows, key=lambda r: -(r["duration_ms"] or 0))[:25], th))
    bad = [r for r in rows if r["outcome"] not in (None, "ok")]
    if bad:
        body.append("<h2>Неудачные</h2>" + _ledger_table(bad[-50:][::-1], th))
    return page("qb", "".join(body), ctx.path)


def _rid_link(rid: str) -> str:
    m = ENGINE_RID.match(rid or "")
    if m:
        return f"<a class=mono href='/turn/{m.group(1)}/{m.group(2)}/prompt/{m.group(3)}'>{esc(rid)}</a>"
    return f"<span class=mono>{esc(rid)}</span>"


def _ledger_table(rows, th) -> str:
    if not rows:
        return "<p class=mut>Пусто.</p>"
    out = ["<table><tr><th>Конец</th><th>request_id</th><th>Клиент/маршрут</th><th>Модель / логин</th><th class=num>Длит.</th>"
           "<th class=num>Контекст</th><th class=num>Вывод</th><th>Стоп/исход</th><th>Тулзы</th></tr>"]
    for r in rows:
        out.append(
            f"<tr><td class=num>{fmt_ts(r['at'])}</td><td class=small>{_rid_link(r['request_id'])}</td>"
            f"<td class=small>{esc(r['client'])}/{esc(r['route'])}</td><td class=small>{esc(r['model'])}<br><span class=mut>{esc(r['login'])}</span></td>"
            f"<td class=num>{fmt_dur((r['duration_ms'] or 0) / 1000)}</td><td class=num>{_ctx_cell(r['ctx'], th.ctx_tokens)}</td>"
            f"<td class=num>{fmt_tok(r['output'])}</td><td class=small>{esc(r['stop'] or '')} {esc(r['outcome'] if r['outcome'] != 'ok' else '')} {esc(r['error'] or '')}</td>"
            f"<td class=small>{esc(', '.join(jloads(r['tools'], []) or []))}</td></tr>")
    out.append("</table>")
    return "".join(out)


# --- flags, logs, sources ------------------------------------------------------------------

def flags_page(ctx: Ctx) -> str:
    kind, ref_kind = ctx.q.get("kind", ""), ctx.q.get("ref_kind", "")
    where, args = [], []
    if kind:
        where.append("kind=?")
        args.append(kind)
    if ref_kind:
        where.append("ref_kind=?")
        args.append(ref_kind)
    rows = ctx.idx.execute("SELECT * FROM flags" + (" WHERE " + " AND ".join(where) if where else "") + " ORDER BY ts DESC LIMIT 500", args).fetchall()
    kinds = ctx.idx.execute("SELECT kind, count(*) n FROM flags GROUP BY kind ORDER BY n DESC").fetchall()
    body = ["<h1>Флаги</h1><p>" + " ".join(
        f"<a href='/flags?{qs({'kind': k['kind'], 'ref_kind': ref_kind})}'>{flag_badge(k['kind'], 1 if k['kind'] != kind else 2)}×{k['n']}</a>" for k in kinds)
        + " · " + " ".join(f"<a href='/flags?{qs({'kind': kind, 'ref_kind': rk})}'>{lbl}</a>" for rk, lbl in (("turn", "секретарь"), ("card", "улей"), ("qb", "qb"), ("", "все")))
        + "</p>", flags_list(rows)]
    return page("Флаги", "".join(body), ctx.path)


def _logs_table(rows) -> str:
    out = ["<table><tr><th>Когда</th><th>Юнит</th><th>Сообщение</th></tr>"]
    for r in rows:
        cls = " class=err" if (r["prio"] or 6) <= 3 else ""
        out.append(f"<tr><td class=num>{fmt_ts(r['ts'])}</td><td class=small>{esc(r['unit'])}</td><td{cls}><span class='mono small'>{esc_link_cards(r['message'] or '')}</span></td></tr>")
    out.append("</table>")
    return "".join(out)


def logs_page(ctx: Ctx) -> str:
    unit, text = ctx.q.get("unit", ""), ctx.q.get("q", "")
    where, args = [], []
    if unit:
        where.append("unit=?")
        args.append(unit)
    if text:
        where.append("message LIKE ?")
        args.append(f"%{text}%")
    rows = ctx.idx.execute("SELECT * FROM logs" + (" WHERE " + " AND ".join(where) if where else "") + " ORDER BY ts DESC LIMIT 400", args).fetchall()
    units = ctx.idx.execute("SELECT unit, count(*) n FROM logs GROUP BY unit ORDER BY n DESC").fetchall()
    sel = "<select name=unit data-autosubmit><option value=''>все</option>" + "".join(
        f"<option value='{esc(u['unit'])}' {'selected' if u['unit'] == unit else ''}>{esc(u['unit'])} ({u['n']})</option>" for u in units) + "</select>"
    body = [f"<h1>Логи</h1><form class=filters><label>Юнит {sel}</label><label>Текст <input name=q value='{esc(text)}'></label></form>", _logs_table(rows)]
    return page("Логи", "".join(body), ctx.path)


def sources_page(ctx: Ctx) -> str:
    s = ctx.cfg.sources
    body = ["<h1>Источники</h1><table><tr><th>Источник</th><th>Путь</th><th>Есть</th><th>Размер</th></tr>"]
    for name, path in (("журнал движка", s.engine_journal), ("ledger qb", s.qb_usage), ("hive.db", s.hive_db), ("индекс devtrace", ctx.cfg.index)):
        ok = bool(path) and os.path.exists(path)
        size = fmt_bytes(os.path.getsize(path)) if ok else "—"
        body.append(f"<tr><td>{name}</td><td class='mono small'>{esc(path)}</td><td>{'<span class=ok>да</span>' if ok else '<span class=err>нет</span>'}</td><td class=num>{size}</td></tr>")
    body.append(f"<tr><td>journald</td><td class=small colspan=3>системные: {esc(', '.join(s.log_units))}; пользовательские: {esc(', '.join(s.log_user_units))}</td></tr></table>")
    status = getattr(ctx.collector, "status", {}) or {}
    body.append("<h2>Сборщики</h2><table><tr><th>Сборщик</th><th>Последний успех</th><th class=num>Добавлено</th><th class=num>мс</th><th>Ошибка</th></tr>")
    for name, st in status.items():
        err = f"<span class=err>{esc(st.get('error'))}</span> ({fmt_ts(st.get('error_at'))})<details><summary>trace</summary>{pre(st.get('trace') or '')}</details>" if st.get("error") else ""
        body.append(f"<tr><td>{name}</td><td class=num>{fmt_ts(st.get('ok_at'))}</td><td class=num>{st.get('added', '')}</td><td class=num>{st.get('ms', '')}</td><td>{err}</td></tr>")
    body.append("</table><h2>Индекс</h2><table><tr><th>Таблица</th><th class=num>Строк</th></tr>")
    for t in ("ledger", "turns", "hive_events", "hive_runs", "hive_cards", "logs", "flags"):
        body.append(f"<tr><td>{t}</td><td class=num>{fmt_int(ctx.idx.execute(f'SELECT count(*) FROM {t}').fetchone()[0])}</td></tr>")
    body.append("</table><h2>Курсоры</h2><table>")
    for r in ctx.idx.execute("SELECT * FROM cursors ORDER BY name"):
        body.append(f"<tr><td>{esc(r['name'])}</td><td class='mono small'>{esc(r['value'][:200])}</td></tr>")
    body.append("</table>")
    return page("Источники", "".join(body), ctx.path)

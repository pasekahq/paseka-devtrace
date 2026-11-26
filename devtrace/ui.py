"""HTML layout and components. Server-rendered, no build step, no external assets."""

from __future__ import annotations

from .detect import KINDS
from .util import esc, fmt_dur, fmt_ts

CSS = """
:root{--bg:#fbfbfa;--fg:#1d1d1b;--mut:#6b6a65;--line:#e4e3de;--card:#fff;--acc:#2f5fd0;
--model:#5b7fe0;--tool:#e0a23b;--gap:#c9c7bf;--wait:#9c6ad6;--bad:#c8402e;--warn:#c98a12;--ok:#2f8a4c;
--code:#f3f2ee;--sel:#eef3ff}
@media (prefers-color-scheme:dark){:root{--bg:#17171a;--fg:#e8e6e1;--mut:#9a988f;--line:#2e2e33;
--card:#1e1e22;--acc:#8aa8ff;--model:#6f8ff0;--tool:#e8b04f;--gap:#4a4a50;--wait:#b18ae6;--bad:#ef6b55;
--warn:#e3a93a;--ok:#5cc07a;--code:#232328;--sel:#24304a}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);font:14px/1.45 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif}
a{color:var(--acc);text-decoration:none}a:hover{text-decoration:underline}
header{display:flex;gap:18px;align-items:center;padding:10px 20px;border-bottom:1px solid var(--line);background:var(--card);position:sticky;top:0;z-index:5;flex-wrap:wrap}
header b{font-size:15px}header nav{display:flex;gap:14px;flex-wrap:wrap}header nav a.on{font-weight:600;color:var(--fg)}
main{padding:16px 20px;max-width:1500px;margin:0 auto}
h1{font-size:20px;margin:4px 0 12px}h2{font-size:16px;margin:22px 0 8px}h3{font-size:14px;margin:14px 0 6px}
.mut{color:var(--mut)}.small{font-size:12px}.mono,pre,code{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:12.5px}
pre{background:var(--code);padding:10px;border-radius:6px;overflow:auto;max-height:520px;white-space:pre-wrap;word-break:break-word;margin:6px 0}
table{border-collapse:collapse;width:100%;background:var(--card);border:1px solid var(--line);border-radius:6px}
th,td{padding:5px 8px;border-bottom:1px solid var(--line);text-align:left;vertical-align:top}
th{font-weight:600;font-size:12px;color:var(--mut);background:var(--card);position:sticky;top:46px}
td.num,th.num{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}
tr:hover td{background:var(--sel)}
.stats{display:flex;gap:10px;flex-wrap:wrap;margin:8px 0 14px}
.stat{background:var(--card);border:1px solid var(--line);border-radius:8px;padding:8px 12px;min-width:120px}
.stat .v{font-size:18px;font-weight:600;font-variant-numeric:tabular-nums}.stat .k{font-size:12px;color:var(--mut)}
.badge{display:inline-block;padding:1px 7px;border-radius:10px;font-size:11.5px;margin:1px 3px 1px 0;border:1px solid var(--line);white-space:nowrap}
.sev0{color:var(--mut)}.sev1{color:var(--warn);border-color:var(--warn)}.sev2{color:var(--bad);border-color:var(--bad)}
.pill{display:inline-block;padding:0 6px;border-radius:4px;background:var(--code);font-size:12px}
.note{background:var(--card);border:1px solid var(--line);border-left:3px solid var(--warn);padding:8px 12px;border-radius:6px;margin:10px 0}
details{margin:4px 0}summary{cursor:pointer}
details.heavy{margin:0}details.heavy>summary{list-style:none}details.heavy>summary::before{content:"▸ ";color:var(--mut)}
details.heavy[open]>summary::before{content:"▾ "}details.heavy[open]>summary{margin-bottom:6px}
.wf{background:var(--card);border:1px solid var(--line);border-radius:8px;padding:8px 10px}
.wf .row{display:grid;grid-template-columns:260px 1fr 90px;gap:8px;align-items:center;min-height:20px}
.wf .lab{white-space:nowrap;overflow:hidden;text-overflow:ellipsis;font-size:12.5px}
.wf .trk{position:relative;height:14px;background:linear-gradient(90deg,var(--line) 1px,transparent 1px);background-size:10% 100%}
.wf .bar{position:absolute;top:2px;height:10px;border-radius:2px;min-width:2px}
.wf .model{background:var(--model)}.wf .tool{background:var(--tool)}.wf .gap{background:var(--gap)}.wf .wait{background:var(--wait)}
.wf .d{font-size:12px;text-align:right;color:var(--mut);font-variant-numeric:tabular-nums}
.legend span{display:inline-block;width:10px;height:10px;border-radius:2px;margin:0 4px 0 12px;vertical-align:middle}
.msg{border:1px solid var(--line);border-radius:6px;background:var(--card);margin:6px 0;padding:6px 10px}
.msg .h{font-size:12px;color:var(--mut);display:flex;gap:10px;flex-wrap:wrap}
.role-user{border-left:3px solid var(--ok)}.role-assistant{border-left:3px solid var(--model)}.role-tool{border-left:3px solid var(--tool)}.role-system{border-left:3px solid var(--wait)}
.blk{height:12px;border-radius:2px;display:inline-block;vertical-align:middle}
.filters{display:flex;gap:10px;align-items:center;margin:6px 0 12px;flex-wrap:wrap}
.filters select,.filters input{background:var(--card);color:var(--fg);border:1px solid var(--line);border-radius:5px;padding:3px 6px}
.err{color:var(--bad)}.ok{color:var(--ok)}
.hist{display:flex;align-items:flex-end;gap:1px;height:60px;background:var(--card);border:1px solid var(--line);border-radius:6px;padding:4px}
.hist div{background:var(--model);flex:1;min-width:2px}
"""

NAV = (("/", "Обзор"), ("/secretary", "Секретарь"), ("/hive", "Улей"), ("/qb", "qb"), ("/flags", "Флаги"),
       ("/logs", "Логи"), ("/sources", "Источники"))


def page(title: str, body: str, path: str = "/") -> str:
    nav = "".join(
        f'<a href="{h}" class="{"on" if (h == "/" and path == "/") or (h != "/" and path.startswith(h)) else ""}">{t}</a>'
        for h, t in NAV
    )
    return (
        "<!doctype html><html lang=ru><head><meta charset=utf-8>"
        '<meta name=viewport content="width=device-width,initial-scale=1">'
        f"<title>{esc(title)} · devtrace</title><style>{CSS}</style><script src=\"/ui.js\" defer></script></head><body>"
        f"<header><b>devtrace</b><nav>{nav}</nav></header><main>{body}</main></body></html>"
    )


def stat(k: str, v: str) -> str:
    return f'<div class="stat"><div class="v">{v}</div><div class="k">{esc(k)}</div></div>'


def flag_badge(kind: str, severity: int = 1, title: str | None = None) -> str:
    label = KINDS.get(kind, kind)
    t = f' title="{esc(title)}"' if title else ""
    return f'<span class="badge sev{int(severity)}"{t}>{esc(label)}</span>'


def flags_list(rows) -> str:
    if not rows:
        return '<p class="mut">Флагов нет.</p>'
    out = ["<table><tr><th>Когда</th><th>Флаг</th><th>Что</th><th>Где</th></tr>"]
    for f in rows:
        detail = f"<div class='mut small'>{esc(f['detail'])}</div>" if f["detail"] else ""
        out.append(
            f"<tr><td class=num>{fmt_ts(f['ts'])}</td><td>{flag_badge(f['kind'], f['severity'])}</td>"
            f"<td>{esc(f['title'])}{detail}</td>"
            f"<td>{ref_link(f['ref_kind'], f['ref'])}</td></tr>"
        )
    out.append("</table>")
    return "".join(out)


def ref_link(kind: str, ref: str) -> str:
    if kind == "turn":
        s, t = ref.split("/", 1)
        return f'<a href="/turn/{s}/{t}">ход {esc(ref)}</a>'
    if kind == "card":
        return f'<a href="/card/{esc(ref)}">{esc(ref)}</a>'
    if kind == "run":
        return f'<a href="/run/{esc(ref)}">запуск {esc(ref)}</a>'
    if kind == "qb":
        client, route, hour = (ref.split("/") + ["", "", ""])[:3]
        h = f"&from={hour}&to={int(hour) + 3600}" if hour.isdigit() else ""
        return f'<a href="/qb?client={esc(client)}&route={esc(route)}{h}">{esc(client)}/{esc(route)}</a>'
    return esc(f"{kind}:{ref}")


def waterfall(rows: list[dict], t0: float, t1: float) -> str:
    """rows: {label, start, end, cls, dur_label?, title?}; times in Unix seconds."""
    span = max(t1 - t0, 0.001)
    out = ['<div class="wf">']
    for r in rows:
        if r.get("start") is None or r.get("end") is None:
            out.append(f'<div class="row"><div class="lab">{r["label"]}</div><div class="trk"></div><div class="d">—</div></div>')
            continue
        left = max(0.0, (r["start"] - t0) / span * 100)
        width = max(0.15, (r["end"] - r["start"]) / span * 100)
        width = min(width, 100 - left)
        title = esc(r.get("title") or "")
        dur = r.get("dur_label") or fmt_dur(r["end"] - r["start"])
        out.append(
            f'<div class="row"><div class="lab" title="{title}">{r["label"]}</div>'
            f'<div class="trk"><div class="bar {r.get("cls", "model")}" style="left:{left:.3f}%;width:{width:.3f}%" title="{title}"></div></div>'
            f'<div class="d">{dur}</div></div>'
        )
    out.append(
        f'<div class="row"><div class="lab mut small">{fmt_ts(t0)}</div><div class="mut small" style="text-align:right">{fmt_ts(t1)}</div>'
        f'<div class="d">{fmt_dur(t1 - t0)}</div></div></div>'
        '<div class="legend small mut"><span style="background:var(--model)"></span>модель'
        '<span style="background:var(--tool)"></span>тулзы'
        '<span style="background:var(--gap)"></span>прочее/неизвестно'
        '<span style="background:var(--wait)"></span>ожидание</div>'
    )
    return "".join(out)


def pre(text: str, limit: int = 20000, full_href: str | None = None) -> str:
    if len(text) > limit:
        more = f' <a href="{full_href}">целиком</a>' if full_href else ""
        return f"<pre>{esc(text[:limit])}</pre><div class='mut small'>показано {limit} из {len(text)} символов{more}</div>"
    return f"<pre>{esc(text)}</pre>"


def qs(params: dict) -> str:
    from urllib.parse import urlencode

    return urlencode({k: v for k, v in params.items() if v not in (None, "")})


UI_JS = """document.addEventListener('change', e => {
  if (e.target.matches('[data-autosubmit]') && e.target.form) e.target.form.submit();
});
"""

CSP = ("default-src 'none'; script-src 'self'; style-src 'unsafe-inline'; img-src data:; form-action 'self'; "
       "frame-ancestors 'none'; base-uri 'none'")


def login_page(action: str, csrf: str, code: str, next_path: str, failed: bool, locked: bool) -> str:
    msg = ""
    if locked:
        msg = "<p class=err>Слишком много неудачных попыток. Подождите 10 минут.</p>"
    elif failed:
        msg = "<p class=err>Код неверный или истёк. Выпустите новый и попробуйте снова.</p>"
    body = (
        "<h1>devtrace: вход</h1><p class=mut>Одноразовый код выпускается на сервере: "
        "<span class=mono>python3 -m devtrace otp issue</span>. Он действует 10 минут.</p>" + msg +
        f"<form method=post action='{esc(action)}' class=filters>"
        f"<input type=hidden name=csrf value='{esc(csrf)}'><input type=hidden name=next value='{esc(next_path)}'>"
        f"<label>Код <input name=code value='{esc(code)}' autocomplete=one-time-code autocapitalize=off "
        "autocorrect=off spellcheck=false size=14 maxlength=64 required autofocus></label>"
        "<button type=submit>Войти</button></form>"
    )
    return (
        "<!doctype html><html lang=ru><head><meta charset=utf-8>"
        '<meta name=viewport content="width=device-width,initial-scale=1">'
        f"<title>Вход · devtrace</title><style>{CSS}</style></head><body><main>{body}</main></body></html>"
    )

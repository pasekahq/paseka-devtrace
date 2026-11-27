"""CLI: `python -m devtrace serve|ingest|check|smoke --config FILE`, `python -m devtrace otp issue|revoke-all|notify|audit`."""

from __future__ import annotations

import argparse
import os
import signal
import sys
import threading

from . import auth as authmod
from . import config, index, ingest, util, web


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="devtrace")
    ap.add_argument("command", choices=["serve", "ingest", "check", "smoke", "otp"])
    ap.add_argument("action", nargs="?", choices=["issue", "revoke-all", "notify", "audit"], help="otp: what to do")
    ap.add_argument("--if-idle", action="store_true", help="otp issue: refuse to replace a valid unused code")
    ap.add_argument("--config", default=os.environ.get("DEVTRACE_CONFIG", "devtrace.toml"))
    ap.add_argument("--no-ingest", action="store_true", help="serve only, do not run the collectors")
    ap.add_argument("--base", default="", help="smoke: base URL of a running devtrace (default: from listen)")
    ap.add_argument("--limit", type=int, default=20, help="smoke: objects of each kind to open")
    a = ap.parse_args(argv)
    cfg = config.load(a.config)
    util.set_tz(cfg.tz)

    if a.command == "otp":
        return otp(cfg, a.action, a.if_idle)

    if a.command == "smoke":
        return smoke(cfg, a.base or cfg.base_url, a.limit)

    if a.command == "check":
        s = cfg.sources
        ok = True
        for name, path in (("engine_journal", s.engine_journal), ("qb_usage", s.qb_usage), ("hive_db", s.hive_db)):
            exists = bool(path) and os.access(path, os.R_OK)
            ok &= exists or not path
            print(f"{name:15} {'ok ' if exists else 'MISSING' if path else 'off'} {path}")
        return 0 if ok else 1

    collector = ingest.Collector(cfg)
    if a.command == "ingest":
        counts = collector.poll()
        print(counts)
        for name, st in collector.status.items():
            if st.get("error"):
                print(f"{name}: {st['error']}\n{st.get('trace', '')}", file=sys.stderr)
        return 1 if any(st.get("error") for st in collector.status.values()) else 0

    stop = threading.Event()
    if not a.no_ingest:
        threading.Thread(target=collector.run, args=(stop,), name="collector", daemon=True).start()
    servers = [web.serve(cfg, collector)]
    print(f"devtrace on {cfg.base_url} (tailnet)", flush=True)
    if cfg.public.listen:
        auth = authmod.Auth(cfg.public.auth_dir, int(cfg.public.session_days * 86400))
        servers.append(web.serve_public(cfg, collector, auth))
        print(f"devtrace on {cfg.public.listen} (public, one-time codes, {cfg.public.origin}{cfg.public.prefix}/)", flush=True)
    for srv in servers[1:]:
        threading.Thread(target=srv.serve_forever, name="public", daemon=True).start()

    def _stop(*_):
        stop.set()
        for srv in servers:
            threading.Thread(target=srv.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    servers[0].serve_forever()
    return 0


def otp(cfg, action: str | None, if_idle: bool) -> int:
    p = cfg.public
    if not p.listen:
        print("no [public] listener in the config", file=sys.stderr)
        return 2
    auth = authmod.Auth(p.auth_dir, int(p.session_days * 86400))
    if action == "issue":
        code = auth.issue(replace_existing=not if_idle)
        if code is None:
            print("an unused code is still valid; not replacing it", file=sys.stderr)
            return 2
        print(code)  # operator output; never log it
        print(f"{p.origin}{p.prefix}/?code={code}")
        return 0
    if action == "revoke-all":
        auth.revoke_all()
        print("all sessions and the outstanding code revoked")
        return 0
    if action == "notify":
        if not (p.inbox_lib and p.owner_inbox):
            return 0
        n = authmod.notify(auth, p.inbox_lib, p.owner_inbox, p.origin + p.prefix)
        if n:
            print(f"notified {n} login(s)")
        return 0
    if action == "audit":
        for at, kind, ip, reason in auth.recent():
            print(f"{util.fmt_ts(at)}  {kind:8} {ip:24} {reason}")
        return 0
    print("otp needs an action: issue, revoke-all, notify, audit", file=sys.stderr)
    return 2


def smoke(cfg, base: str, limit: int) -> int:
    """Open the pages of the latest turns, prompts, cards and runs of the index; report errors and
    the slowest pages. Only reads."""
    import time

    idx = index.reader(cfg.index)
    paths = ["/", "/secretary", "/hive", "/qb", "/qb?h=168", "/flags", "/logs", "/sources"]
    for r in idx.execute("SELECT session, turn, steps FROM turns ORDER BY end DESC LIMIT ?", (limit,)):
        paths.append(f"/turn/{r[0]}/{r[1]}")
        paths.append(f"/context/{r[0]}?turn={r[1]}")
        for k in range(r[2] or 0):
            paths.append(f"/turn/{r[0]}/{r[1]}/prompt/{k}")
    for r in idx.execute("SELECT id FROM hive_cards ORDER BY last_event DESC LIMIT ?", (limit,)):
        paths.append(f"/card/{r[0]}")
    for r in idx.execute("SELECT id FROM hive_runs WHERE vendor!='script' ORDER BY id DESC LIMIT ?", (limit,)):
        paths.append(f"/run/{r[0]}")
    for r in idx.execute("SELECT id FROM hive_runs WHERE vendor='script' ORDER BY id DESC LIMIT 3"):
        paths.append(f"/run/{r[0]}")
    idx.close()
    headers = {"Tailscale-User-Login": cfg.allow_logins[0]} if cfg.allow_logins else {}
    bad, timings = 0, []
    for p in paths:
        t0 = time.monotonic()
        try:
            code, body = web.fetch(base, p, headers)
            size = len(body)
        except Exception as e:  # connection problems
            code, size = 0, 0
            print(f"ERR {p}: {e}")
        dt = time.monotonic() - t0
        timings.append((dt, p, size))
        if code != 200:
            bad += 1
            print(f"{code} {p}")
    timings.sort(reverse=True)
    print(f"{len(paths)} pages, {bad} not 200")
    for dt, p, size in timings[:10]:
        print(f"{dt * 1000:7.0f} ms {size / 1024:8.0f} KiB {p}")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())

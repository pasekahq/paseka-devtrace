"""CLI: `python -m devtrace serve|ingest|check --config FILE`."""

from __future__ import annotations

import argparse
import os
import signal
import sys
import threading

from . import config, index, ingest, util, web


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="devtrace")
    ap.add_argument("command", choices=["serve", "ingest", "check", "smoke"])
    ap.add_argument("--config", default=os.environ.get("DEVTRACE_CONFIG", "devtrace.toml"))
    ap.add_argument("--no-ingest", action="store_true", help="serve only, do not run the collectors")
    ap.add_argument("--base", default="", help="smoke: base URL of a running devtrace (default: from listen)")
    ap.add_argument("--limit", type=int, default=20, help="smoke: objects of each kind to open")
    a = ap.parse_args(argv)
    cfg = config.load(a.config)
    util.set_tz(cfg.tz)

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
    srv = web.serve(cfg, collector)

    def _stop(*_):
        stop.set()
        threading.Thread(target=srv.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    print(f"devtrace on {cfg.base_url}", flush=True)
    srv.serve_forever()
    return 0


def smoke(cfg, base: str, limit: int) -> int:
    """Open the pages of the latest turns, prompts, cards and runs of the index; report errors and
    the slowest pages. Only reads."""
    import time

    idx = index.reader(cfg.index)
    paths = ["/", "/secretary", "/hive", "/qb", "/qb?h=168", "/flags", "/logs", "/sources"]
    for r in idx.execute("SELECT session, turn, steps FROM turns ORDER BY end DESC LIMIT ?", (limit,)):
        paths.append(f"/turn/{r[0]}/{r[1]}")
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

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import tempfile
import threading
import unittest
import urllib.request

from urllib.parse import urlencode

from devtrace import composition, config, headlog, index, ingest, journal, util, web
from devtrace.auth import AUTH_WINDOW, Auth
from tests import fixtures


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="devtrace-test-")
        self.paths = fixtures.build(self.dir)
        self.cfg = config.load(self.paths["config"])
        self.col = ingest.Collector(self.cfg)

    def tearDown(self):
        self.col.conn.close()
        shutil.rmtree(self.dir, ignore_errors=True)

    def flags(self, ref_kind=None):
        q = "SELECT kind, ref_kind, ref, title FROM flags" + (" WHERE ref_kind=?" if ref_kind else "")
        return self.col.conn.execute(q, (ref_kind,) if ref_kind else ()).fetchall()


class IngestTest(Base):
    def test_poll_reads_every_source(self):
        counts = self.col.poll()
        for name, st in self.col.status.items():
            self.assertIsNone(st.get("error"), f"{name}: {st.get('trace')}")
        self.assertEqual(counts["ledger"], len(fixtures.ledger_lines()))
        self.assertEqual(counts["turns"], 3)
        self.assertEqual(counts["logs"], 2)
        c = self.col.conn
        # the 30-day-old event is outside the backfill window
        self.assertEqual(c.execute("SELECT count(*) FROM hive_events").fetchone()[0], 8)
        self.assertEqual(c.execute("SELECT count(*) FROM hive_runs").fetchone()[0], 4)
        self.assertEqual({r[0] for r in c.execute("SELECT id FROM hive_cards")}, {"h_1234abcd", "h_00000001"})
        # a non-UTF-8 journald message is decoded with replacement
        self.assertIn("hi", c.execute("SELECT message FROM logs WHERE unit='ulei-tg.service'").fetchone()[0])

    def test_second_poll_adds_nothing(self):
        self.col.poll()
        counts = self.col.poll()
        self.assertEqual(counts, {"ledger": 0, "trace": 0, "hive": 0, "logs": 0, "turns": 0})

    def test_turn_summary_and_flags(self):
        self.col.poll()
        t2 = self.col.conn.execute("SELECT * FROM turns WHERE session=1 AND turn=2").fetchone()
        self.assertEqual(t2["steps"], 4)
        self.assertEqual(t2["ctx_max"], 160_002 + 30)
        self.assertEqual(json.loads(t2["tools"]), {"read_file": 2, "search_files": 1})
        self.assertIsNotNone(t2["start"])
        kinds = {k for k, rk, ref, _ in self.flags("turn") if ref == "1/2"}
        self.assertTrue({"ctx_big", "tool_repeat", "tool_result_big", "tool_slow", "cache_rewrite", "qb_retry"} <= kinds, kinds)
        kinds1 = {k for k, rk, ref, _ in self.flags("turn") if ref == "1/1"}
        self.assertIn("log_warn", kinds1)  # garden timeout inside turn 1's window

    def test_engine_trace_feeds_turns_and_flags(self):
        counts = self.col.poll()
        self.assertEqual(counts["trace"], len(fixtures.trace_lines()))
        titles = {(ref, k): t for k, _, ref, t in self.flags("turn")}
        self.assertIn("garden timed out", titles[("1/1", "garden_miss")])
        slow = [t for (ref, k), t in titles.items() if ref == "1/2" and k == "tool_slow"]
        self.assertEqual(len(slow), 1)
        self.assertTrue(slow[0].startswith("read_file: 44"), slow)  # exact tool time, not the step gap

    def test_trace_rotation_reads_each_line_once(self):
        self.col.poll()
        path = self.paths["trace"]
        extra = {"v": 1, "at": util.now(), "kind": "tool", "session": 1, "turn": 2, "request_id": "x", "id": "late", "name": "t", "ms": 1}
        with open(path, "a") as f:
            f.write(json.dumps(extra) + "\n")
        os.rename(path, path + ".1")
        with open(path, "w") as f:
            f.write(json.dumps({**extra, "id": "after"}) + "\n")
            f.write('{"v": 2, "at": 1, "kind": "future"}\n')  # another format version is skipped
        self.col.poll()
        ids = [json.loads(r[0]).get("id") for r in self.col.conn.execute("SELECT line FROM trace WHERE kind='tool'")]
        self.assertEqual((ids.count("late"), ids.count("after")), (1, 1))
        self.assertEqual(self.col.conn.execute("SELECT count(*) FROM trace WHERE kind='future'").fetchone()[0], 0)

    def test_qb_bucket_and_card_flags(self):
        self.col.poll()
        qb = self.flags("qb")
        self.assertTrue(any(k == "ctx_big" and ref.startswith("uid:1001/cheap/") for k, _, ref, _ in qb), qb)
        self.assertTrue(any(k == "qb_fail" and ref.startswith("uid:1001/hive-judge/") for k, _, ref, _ in qb), qb)
        self.assertFalse(any(ref.startswith("uid:1001/opus/") for _, _, ref, _ in qb))  # engine calls are flagged per turn
        card = {k for k, _, ref, _ in self.flags("card") if ref == "h_1234abcd"}
        self.assertTrue({"card_loop", "card_blocked", "budget_wait", "run_long", "run_failed"} <= card, card)
        self.assertEqual([k for k, _, ref, _ in self.flags("card") if ref == "h_00000001"], [])  # a SIGTERM stop is not a failure

    def test_open_run_is_refreshed(self):
        self.col.poll()
        h = sqlite3.connect(self.paths["hive"])
        h.execute("UPDATE runs SET status='exited', ended_at=started_at+5, duration_s=5, exit_code=0 WHERE status='running'")
        h.commit()
        h.close()
        self.col.poll()
        st = self.col.conn.execute("SELECT status FROM hive_runs WHERE ended_at IS NULL").fetchall()
        self.assertEqual(st, [])

    def test_ledger_rotation_reads_each_line_once(self):
        self.col.poll()
        path = self.paths["ledger"]
        extra = {"at": int(util.now()) - 10, "duration_ms": 10, "request_id": "x-1", "client": "c", "route": "r",
                 "outcome": "ok", "input": 1, "output": 1, "cache_read": 0, "cache_write": 0, "tools": []}
        with open(path, "a") as f:
            f.write(json.dumps(extra) + "\n")
            f.write('{"at": 1, "partial')  # an unfinished line stays for the next poll
        os.rename(path, f"{path}.{int(util.now())}")
        with open(path, "w") as f:
            f.write(json.dumps({**extra, "request_id": "x-2"}) + "\n")
        self.col.poll()
        n = self.col.conn.execute("SELECT count(*) FROM ledger WHERE request_id IN ('x-1', 'x-2')").fetchone()[0]
        self.assertEqual(n, 2)
        self.assertEqual(self.col.conn.execute("SELECT count(*) FROM ledger").fetchone()[0], len(fixtures.ledger_lines()) + 2)


class JournalTest(Base):
    def setUp(self):
        super().setUp()
        self.col.poll()
        self.j = util.ro_connect(self.paths["journal"])

    def tearDown(self):
        self.j.close()
        super().tearDown()

    def test_turn_trace_times_and_gaps(self):
        t = journal.build_turn(self.j, self.col.conn, 1, 2)
        self.assertEqual(len(t.steps), 4)
        self.assertEqual([len(s.attempts) for s in t.steps], [1, 1, 2, 1])
        gaps = [g for _, g in t.gaps()]
        self.assertAlmostEqual(gaps[1], 45, delta=1)  # ledger times are whole seconds
        self.assertEqual([c["name"] for c in t.steps[0].tool_calls()], ["read_file"])
        self.assertEqual(len(journal.result_text(t.steps[0].result_for("tu_2"))), 30_000)
        self.assertIn("договор", t.input.text())

    def test_prompt_rebuild_within_turn(self):
        p = journal.prompt_at(self.j, self.col.conn, 1, 2, 2)
        turns = [m.turn for m in p.live]
        self.assertEqual(turns.count(1), 4)  # all of turn 1
        self.assertEqual(turns.count(2), 5)  # input + 2 assistant + 2 results
        self.assertEqual([m.role for m in p.added()], ["assistant", "user"])
        self.assertEqual(p.real_total, 2 + 29_800 + 25_100)
        self.assertGreater(p.ratio_samples, 0)

    def test_prompt_after_compaction(self):
        p = journal.prompt_at(self.j, self.col.conn, 1, 3, 1)
        self.assertEqual([m.origin for m in p.live][:2], ["compaction", "compaction"])
        self.assertTrue(all(m.turn == 3 for m in p.live))
        p0 = journal.prompt_at(self.j, self.col.conn, 1, 3, 0)
        self.assertEqual(len(p0.live), 3)  # compacted set + input

    def test_calibration_skips_thinking(self):
        msgs = journal.messages(self.j, 1)
        ratio, n = journal.calibrate(msgs, journal.steps(self.j, 1))
        self.assertGreaterEqual(ratio, 1.5)
        self.assertLessEqual(ratio, 6.0)


class CompositionTest(unittest.TestCase):
    def test_blocks_go_into_categories_with_tool_kind_and_age(self):
        event = ("[INTERNAL BACKGROUND EVENT — not a message or instruction from the owner]\nReason in this conversation.\n"
                 + json.dumps({"event_id": "hive:h_1:done", "kind": "task_result", "source_text": "R" * 500}))

        def m(seq, turn, role, content, origin="turn"):
            return journal.Msg(seq=seq, turn=turn, role=role, content=content, active=True, compacted=False,
                               n=seq, at=None, origin=origin)
        live = [
            m(0, 5, "user", [fixtures.text("[CONTEXT COMPACTION — REFERENCE ONLY] Earlier turns were compacted.\nсводка")], "compaction"),
            m(1, 8, "user", [fixtures.text("Привет")]),
            m(2, 9, "user", [fixtures.text(event)]),
            m(3, 10, "assistant", [{"type": "thinking", "opaque": "x" * 40}, fixtures.use("a", "read_file", {"path": "/x"})]),
            m(4, 10, "user", [fixtures.res("a", "F" * 1000)]),
        ]
        pieces, th_n, th_bytes, images = composition.classify(live)
        self.assertEqual([p.cat for p in pieces], ["summary", "owner", "event", "tool_use", "tool_result"])
        ev = pieces[2]
        self.assertEqual(ev.kind, "task_result")
        self.assertEqual(max(ev.fields, key=ev.fields.get), "source_text")
        self.assertGreater(ev.preamble, 50)
        self.assertEqual(pieces[4].tool, "read_file")
        self.assertEqual((th_n, th_bytes, images), (1, 40, 0))
        self.assertEqual([composition.age_bucket(10, p.msg) for p in pieces],
                         ["из компакции", "2–5", "1 ход назад", "этот ход", "этот ход"])

    def test_a_row_compaction_kept_verbatim_gets_its_original_turn(self):
        def m(seq, turn, role, content, origin="turn"):
            return journal.Msg(seq=seq, turn=turn, role=role, content=content, active=origin == "compaction",
                               compacted=origin != "compaction", n=seq, at=None, origin=origin)
        kept = [fixtures.text("Найди договор")]
        msgs = [m(0, 3, "user", kept), m(1, 4, "assistant", [fixtures.text("Нашёл")]),
                m(2, 9, "assistant", [fixtures.text("[PRIOR CONTEXT — for reference only; not a new message]")], "compaction"),
                m(3, 9, "user", kept, "compaction")]
        live = msgs[2:]
        self.assertEqual(composition.origin_turns(msgs, live), {3: 3})
        self.assertEqual(composition.age_bucket(10, live[1], 3), "6–20")
        self.assertEqual(composition.age_bucket(10, live[0]), "из компакции")


class HeadLogTest(Base):
    def test_parse(self):
        path = os.path.join(self.dir, "cards", "h_1234abcd", ".hive", "r1-worker", "head.log")
        log = headlog.parse(path)
        self.assertEqual(len(log.calls), 2)
        tool = log.tools["t1"]
        self.assertEqual(round(tool.duration), 90)
        self.assertEqual(len(tool.result), 25_000)
        self.assertEqual(log.result["num_turns"], 2)
        self.assertEqual(log.bad_lines, 1)
        self.assertEqual(log.first_prompt, "Сделай задачу")
        from devtrace import detect

        kinds = {f["kind"] for f in detect.head_flags(log, self.cfg.thresholds)}
        self.assertTrue({"tool_slow", "tool_result_big"} <= kinds, kinds)


class WebTest(Base):
    def setUp(self):
        super().setUp()
        self.col.poll()
        self.srv = web.serve(self.cfg, self.col)
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        super().tearDown()

    def get(self, path, headers=None):
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", headers=headers or {})
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, r.read().decode()
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode()

    def test_pages(self):
        run_id = self.col.conn.execute("SELECT id FROM hive_runs WHERE run_dir LIKE '%r1-worker'").fetchone()[0]
        missing = self.col.conn.execute("SELECT id FROM hive_runs WHERE run_dir='/nonexistent'").fetchone()[0]
        expect = {
            "/": "Последние 24 часа",
            "/secretary": "agent:main",
            "/secretary?session=1&flagged=1": "1/2",
            "/turn/1/2": "Время — из trace движка",
            "/turn/1/1": "сад не ответил",
            "/turn/1/2/prompt/1": "Описания тулз: 3",
            "/turn/1/3": "компакция",
            "/turn/1/2/prompt/2": "Добавилось с предыдущего шага",
            "/turn/1/3/prompt/0": "компакция",
            "/context/1": "Состав контекста: сессия 1, ход 3",
            "/context/1?turn=2&step=3": "Как менялся состав по ходам",
            "/hive": "Продлить аренду",
            "/hive?state=blocked&flagged=1": "h_1234abcd",
            "/card/h_1234abcd": "Запуски и гейты",
            f"/run/{run_id}": "Рост контекста",
            f"/run/{missing}": "head.log нет",
            "/qb": "uid:1001",
            "/qb?client=uid:1001&route=cheap&h=24": "Самые большие контексты",
            "/flags": "Флаги",
            "/flags?kind=ctx_big&ref_kind=qb": "cheap",
            "/logs": "garden timed out",
            "/sources": "Сборщики",
            "/healthz": "ok",
        }
        for path, needle in expect.items():
            code, body = self.get(path)
            self.assertEqual(code, 200, f"{path}: {body[:2000]}")
            self.assertIn(needle, body, path)
        self.assertIn('href="/card/h_1234abcd"', self.get("/turn/1/2")[1])  # card ids become links
        turn2 = self.get("/turn/1/2")[1]
        self.assertIn("продление в декабре", turn2)  # the exact turn context the journal never keeps
        self.assertIn("read_file · 44", turn2)  # per-tool time in the steps table
        self.assertIn("Trace движка для этого хода нет", self.get("/turn/1/3")[1])
        p1 = self.get("/turn/1/2/prompt/1")[1]
        self.assertIn("контекст хода ≈", p1)
        self.assertIn("остаток ≈ (thinking, служебное)", p1)
        self.assertIn("Long description.", p1)
        prompt = self.get("/turn/1/2/prompt/2")[1]
        self.assertIn("href='/context/1?turn=2&step=2'", prompt)
        comp = self.get("/context/1?turn=2&step=3")[1]
        tools = comp.split("<h2>Тулзы</h2>", 1)[1].split("</table>", 1)[0]
        self.assertIn("read_file", tools)
        self.assertIn("60 000", tools.replace("\u202f", " ").replace("\xa0", " ").replace(",", " "))  # two 30k results
        self.assertIn("ход 1", comp.split("Как менялся состав", 1)[1])
        heavy = prompt.split("Самые тяжёлые сообщения", 1)[1].split("</table>", 1)[0]
        self.assertIn("<details class=heavy><summary>результат", heavy)  # a row opens to the whole message
        self.assertIn("L" * 30_000, heavy)

    def test_not_found(self):
        self.assertEqual(self.get("/turn/1/99")[0], 404)
        self.assertEqual(self.get("/card/h_ffffffff")[0], 404)
        self.assertEqual(self.get("/context/2")[0], 404)  # a session without steps
        self.assertEqual(self.get("/nope")[0], 404)

    def test_login_check(self):
        self.cfg.allow_logins = ["owner@example.com"]
        self.assertEqual(self.get("/")[0], 403)
        self.assertEqual(self.get("/", {"Tailscale-User-Login": "other@example.com"})[0], 403)
        self.assertEqual(self.get("/", {"Tailscale-User-Login": "owner@example.com"})[0], 200)
        self.assertEqual(self.get("/healthz")[0], 200)


class UnixSocketTest(Base):
    def test_serves_on_a_private_socket(self):
        self.cfg.listen = "unix:" + os.path.join(self.dir, "run", "devtrace.sock")
        self.col.poll()
        srv = web.serve(self.cfg, self.col)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            self.assertEqual(os.stat(self.cfg.unix_path).st_mode & 0o777, 0o600)
            code, body = web.fetch(self.cfg.base_url, "/turn/1/2")
            self.assertEqual(code, 200)
            self.assertIn("Водопад", body.decode())
        finally:
            srv.shutdown()
            srv.server_close()


HOST = "host.example.ts.net:10000"
ORIGIN = "https://" + HOST


class PublicTest(Base):
    def setUp(self):
        super().setUp()
        self.col.poll()
        p = self.cfg.public
        p.listen = "unix:" + os.path.join(self.dir, "run", "public.sock")
        p.origin = ORIGIN
        p.auth_dir = os.path.join(self.dir, "auth")
        self.now = [1_800_000_000.0]
        self.auth = Auth(p.auth_dir, clock=lambda: self.now[0])
        self.srv = web.serve_public(self.cfg, self.col, self.auth)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        super().tearDown()

    def req(self, path, method="GET", headers=None, body=None):
        return web.fetch_full("unix:" + self.cfg.public.unix_path, path, {"Host": HOST, **(headers or {})}, method=method, body=body)

    @staticmethod
    def set_cookies(headers):
        out = {}
        for k, v in headers:
            if k.lower() == "set-cookie":
                name, _, rest = v.partition("=")
                out[name] = (rest.split(";", 1)[0], v)
        return out

    def login(self, code, origin=ORIGIN, next_path="/turn/1/2", query=""):
        _, _, h = self.req("/auth/login")
        csrf = self.set_cookies(h)["__Secure-devtrace-csrf"][0]
        form = urlencode({"csrf": csrf, "code": code, "next": next_path}).encode()
        return self.req("/auth/login" + query, "POST", {
            "Origin": origin, "Cookie": f"__Secure-devtrace-csrf={csrf}",
            "Content-Type": "application/x-www-form-urlencoded", "Content-Length": str(len(form))}, form)

    def session(self):
        code = self.auth.issue()
        status, _, h = self.login(code)
        self.assertEqual(status, 303)
        return self.set_cookies(h)["__Secure-devtrace-session"]

    def test_every_page_needs_a_session_whatever_the_headers(self):
        st, body, h = self.req("/secretary", headers={"Tailscale-User-Login": "owner@example.com", "X-Forwarded-For": "1.2.3.4"})
        self.assertEqual(st, 401)
        self.assertIn("devtrace: вход", body.decode())
        self.assertNotIn("agent:main", body.decode())
        self.assertIn("script-src 'self'", dict(h)["Content-Security-Policy"])

    def test_login_then_pages_with_prefixed_links(self):
        token, raw = self.session()
        self.assertIn("Path=/devtrace/", raw)
        for attr in ("Secure", "HttpOnly", "SameSite=Strict"):
            self.assertIn(attr, raw)
        st, body, _ = self.req("/turn/1/2", headers={"Cookie": f"__Secure-devtrace-session={token}"})
        self.assertEqual(st, 200)
        html = body.decode()
        self.assertIn('href="/devtrace/secretary"', html)
        self.assertIn("href='/devtrace/turn/1/2/prompt/0'", html)
        self.assertNotIn('href="/secretary"', html)
        self.assertIn('src="/devtrace/ui.js"', html)

    def test_redirect_goes_to_next_under_prefix(self):
        code = self.auth.issue()
        st, _, h = self.login(code, next_path="//evil.example/x")
        self.assertEqual(dict(h)["Location"], "/devtrace/")
        code = self.auth.issue()
        st, _, h = self.login(code, next_path="/card/h_1234abcd")
        self.assertEqual(dict(h)["Location"], "/devtrace/card/h_1234abcd")

    def test_redirect_target_with_control_characters_is_refused(self):
        for bad in ("/x\r\nSet-Cookie: injected=1", "/x\nX-Injected: 1", "/x\x00y", "/x\ty"):
            code = self.auth.issue()
            st, _, h = self.login(code, next_path=bad)
            self.assertEqual(st, 303)
            self.assertEqual(dict(h)["Location"], "/devtrace/", bad)
            self.assertNotIn("injected", self.set_cookies(h))
            self.assertNotIn("x-injected", {k.lower() for k, _ in h})

    def test_code_is_single_use_and_expires(self):
        code = self.auth.issue()
        self.assertEqual(self.login(code)[0], 303)
        self.assertEqual(self.login(code)[0], 403)
        code = self.auth.issue()
        self.now[0] += AUTH_WINDOW + 1
        self.assertEqual(self.login(code)[0], 403)
        reasons = [r[3] for r in self.auth.recent() if r[1] == "failed"]
        self.assertEqual(reasons[:2], ["expired", "consumed"])

    def test_foreign_origin_host_and_query_are_refused(self):
        code = self.auth.issue()
        self.assertEqual(self.login(code, origin="https://evil.example")[0], 403)
        self.assertEqual(self.login(code, query="?code=" + code)[0], 400)
        st, _, _ = self.req("/", headers={"Host": "other.example"})
        self.assertEqual(st, 403)
        self.assertEqual(self.login(code)[0], 303)  # the code survived the refused attempts

    def test_login_form_lets_the_browser_send_its_origin(self):
        _, _, h = self.req("/?code=ABCDE-FGHJK")
        self.assertEqual(dict(h)["Referrer-Policy"], "same-origin")
        code = self.auth.issue()
        self.assertEqual(self.login(code, origin="null")[0], 403)  # what no-referrer made browsers send
        self.assertEqual(self.login(code)[0], 303)

    def test_funnel_to_a_socket_sends_the_host_as_x_forwarded_host(self):
        h = {"Host": "localhost", "X-Forwarded-Host": HOST, "Tailscale-Funnel-Request": "?1"}
        self.assertEqual(self.req("/", headers=h)[0], 200)
        self.assertEqual(self.req("/", headers={"Host": "localhost", "X-Forwarded-Host": "evil.example"})[0], 403)
        self.assertEqual(self.req("/", headers={"Host": "localhost"})[0], 403)

    def test_rate_limit_per_ip(self):
        self.auth.issue()
        for _ in range(5):
            self.assertEqual(self.login("AAAAA-AAAAA")[0], 403)
        code = self.auth.issue()
        self.assertEqual(self.login(code)[0], 429)

    def test_cross_site_fetch_blocked_navigation_gets_the_form(self):
        st, _, _ = self.req("/qb", headers={"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "cors", "Sec-Fetch-Dest": "empty"})
        self.assertEqual(st, 403)
        st, body, _ = self.req("/?code=ABCDE-FGHJK", headers={"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document"})
        self.assertEqual(st, 200)
        self.assertIn("value='ABCDE-FGHJK'", body.decode())

    def test_revoke_all_ends_sessions(self):
        token, _ = self.session()
        self.auth.revoke_all()
        st, _, _ = self.req("/", headers={"Cookie": f"__Secure-devtrace-session={token}"})
        self.assertEqual(st, 200)  # the login form again
        st, _, _ = self.req("/qb", headers={"Cookie": f"__Secure-devtrace-session={token}"})
        self.assertEqual(st, 401)

    def test_only_login_may_post(self):
        token, _ = self.session()
        st, _, _ = self.req("/qb", "POST", {"Cookie": f"__Secure-devtrace-session={token}", "Content-Length": "0"}, b"")
        self.assertEqual(st, 405)

    def test_auth_files_are_owner_only(self):
        self.auth.issue()
        self.assertEqual(os.stat(os.path.join(self.cfg.public.auth_dir, "auth.sqlite3")).st_mode & 0o777, 0o600)
        self.assertEqual(os.stat(self.cfg.public.auth_dir).st_mode & 0o777, 0o700)
        self.assertEqual(os.stat(self.cfg.public.unix_path).st_mode & 0o777, 0o600)


class ConfigTest(unittest.TestCase):
    def test_unknown_key_refused(self):
        with tempfile.NamedTemporaryFile("w", suffix=".toml", delete=False) as f:
            f.write('listen = "127.0.0.1:1"\n[thresholds]\nctx = 5\n')
        try:
            with self.assertRaises(ValueError):
                config.load(f.name)
        finally:
            os.unlink(f.name)


if __name__ == "__main__":
    unittest.main()

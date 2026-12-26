"""modules/mark_watch.py 테스트 — pal2 파서 · baseline · 새 글 1줄 알림 · seen_ids 상한 · SSRF 가드 · 개인정보 미수집."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

import fakes
from modules.base import ModuleConfigError, ModuleError
from modules.mark_watch import (
    DEFAULT_URL, MarkWatchModule, extract_mark_candidates, format_article_alert,
    load_module_config, parse_articles,
)
from security import HttpResponse

WORKER_DIR = Path(__file__).resolve().parent
NICK = "비밀닉네임123"
OTHER_NICK = "운영자닉네임456"


def make_row(doc_id, *, date="2026.12.22", title="누진마크 문의", no="1",
             author=NICK, notice=False, time_title="12:53", href=None):
    """실제 pal2 목록 HTML(row) 구조를 그대로 옮긴 테스트 행(가짜 제목·가짜 닉네임)."""
    link = href or f"https://www.eyeopt.co.kr/xe/pal2/{doc_id}"
    if notice:
        return (
            '\n<tr class="notice">'
            '<td class="no"><strong>공지</strong></td>'
            '<td class="cate" style="color:"><strong>공지</strong></td>'
            '<td class="title">'
            f'<a href="{link}"><strong><span style="font-weight:bold;">누진렌즈 게시판 운영합니다.</span></strong></a>'
            '<span class="extraimages"></span>'
            '</td>'
            f'<td class="author"><span><a href="#popup_menu_area" class="member_348852" '
            f'onclick="return false">{OTHER_NICK}</a></span></td>'
            '<td class="time">2020.04.24</td>'
            '<td class="m_no">9227</td>'
            '</tr>\n'
        )
    return (
        '\n<tr>'
        f'<td class="no">\n\t{no}\t</td>'
        '<td class="cate"><span style="color:">마크</span></td>'
        '<td class="title">\n'
        f'<a href="{link}" class="hx" '
        f'data-viewer="https://www.eyeopt.co.kr/xe/index.php?mid=pal2&amp;document_srl={doc_id}&amp;listStyle=viewer">\n'
        f'\t{title}\t</a>\n'
        f'<a href="https://www.eyeopt.co.kr/xe/pal2/{doc_id}#{doc_id}_comment" class="replyNum" title="댓글">1</a>'
        '<span class="extraimages"></span>'
        '</td>'
        f'<td class="author"><span><a href="#popup_menu_area" class="member_3748123" '
        f'onclick="return false">{author}</a></span></td>'
        f'<td class="time" title="{time_title}">{date}</td>'
        '<td class="m_no">27</td>'
        '</tr>\n'
    )


def make_page(rows, *, before="", after=""):
    return (
        '<!DOCTYPE html>\n<html lang="ko">\n<head>\n<meta charset="utf-8">\n'
        '<meta name="Generator" content="XpressEngine">\n<title>누진마크</title>\n</head>\n<body>\n'
        f'{before}\n<div class="bd_lst_wrp">\n'
        '<table class="bd_lst bd_tb_lst bd_tb">\n'
        '\t<caption class="blind">List of Articles</caption>\n'
        '\t<thead class="bg_f_f9"><tr>\n'
        '\t\t<th scope="col" class="no"><span>번호</span></th>\n'
        '\t\t<th scope="col" class="m_no"><span>분류</span></th>\n'
        '\t\t<th scope="col" class="title"><span>제목</span></th>\n'
        '\t\t<th scope="col"><span>글쓴이</span></th>\n'
        '\t\t<th scope="col"><span>날짜</span></th>\n'
        '\t\t<th scope="col" class="m_no"><span>조회 수</span></th>\n'
        '\t</tr></thead>\n'
        '\t<tbody>\n'
        f'{"".join(rows)}'
        '\t</tbody>\n</table>\n</div>\n'
        f'{after}\n</body>\n</html>\n'
    )


class MarkWatchTests(unittest.TestCase):
    def setUp(self):
        self.now = 1_800_000_000.0
        self.logs = []
        self.queue = []
        self.transport = fakes.FakeTransport(self._handler)
        self.module = MarkWatchModule({}, transport=self.transport, now_fn=lambda: self.now,
                                      log=self.logs.append, resolver=fakes.public_resolver)
        self.cfg = {"enabled": True, "interval_seconds": 21600, "url": DEFAULT_URL,
                    "allow_hosts": ["www.eyeopt.co.kr", "eyeopt.co.kr"]}

    def _handler(self, method, url, headers, body, timeout):
        if not self.queue:
            raise AssertionError("no queued response")
        item = self.queue.pop(0)
        if isinstance(item, Exception):
            raise item
        if hasattr(item, "status"):
            return item
        return fakes.json_response(item, status=200,
                                   headers={"Content-Type": "text/html; charset=utf-8"})

    def _baseline(self, *rows):
        self.queue.append(make_page(list(rows)))
        alerts, state = self.module.check(self.cfg, {})
        self.assertEqual(alerts, [])
        return state

    # ------------------------------------------------------------------ 메타·설정
    def test_metadata_defaults_and_enable_rule(self):
        self.assertEqual(self.module.metadata.name, "mark_watch")
        self.assertFalse(self.module.metadata.enabled_by_default)
        self.assertEqual(self.module.metadata.default_interval_seconds, 21600)
        cfg = load_module_config({})
        self.assertIs(cfg["enabled"], False)
        self.assertEqual(cfg["url"], DEFAULT_URL)
        self.assertEqual(cfg["allow_hosts"], ["www.eyeopt.co.kr", "eyeopt.co.kr"])
        self.assertEqual(cfg["interval_seconds"], 21600)
        self.assertFalse(self.module.enabled({}))
        self.assertFalse(self.module.enabled({"enabled": False}))
        self.assertTrue(self.module.enabled({"enabled": True}))
        self.assertEqual(load_module_config({"interval_seconds": 86400})["interval_seconds"], 86400)

    def test_config_example_has_disabled_mark_watch(self):
        example = json.loads((WORKER_DIR / "config.example.json").read_text(encoding="utf-8"))
        section = example["modules"]["mark_watch"]
        self.assertIs(section["enabled"], False)
        self.assertEqual(section["interval_seconds"], 21600)
        self.assertEqual(section["url"], "https://www.eyeopt.co.kr/xe/pal2")
        self.assertEqual(section["allow_hosts"], ["www.eyeopt.co.kr", "eyeopt.co.kr"])
        self.assertIs(load_module_config(section)["enabled"], False)

    def test_config_validation(self):
        for bad in ({"interval_seconds": 3600}, {"interval_seconds": True},
                    {"request_timeout_seconds": 0}, {"max_alerts_per_poll": -1},
                    {"max_redirects": 6}, {"allow_hosts": []}, {"allow_hosts": [""]},
                    {"url": " "}, {"url": 123}, {"enabled": "yes"},
                    {"max_response_bytes": 10}):
            with self.subTest(bad=bad):
                with self.assertRaises(ModuleConfigError):
                    load_module_config(bad)
        # 설정 오류는 네트워크 요청 전에 거부된다.
        with self.assertRaises(ModuleConfigError):
            self.module.check({"interval_seconds": 60}, {})
        self.assertEqual(self.transport.requests, [])

    def test_worker_registration_and_enable_rule(self):
        from worker import Worker

        with tempfile.TemporaryDirectory() as tmp:
            base = {"poll_slice_seconds": 1, "commands": {"enabled": False},
                    "telegram_commands": {"enabled": False}, "auto_update": {"enabled": False}}
            off = dict(base, modules={"mark_watch": {"enabled": False, "interval_seconds": 21600}})
            w_off = Worker(off, {}, Path(tmp), transport=self.transport,
                           now_fn=lambda: self.now, resolver=fakes.public_resolver,
                           log=self.logs.append)
            self.assertIn("mark_watch", w_off.modules)
            self.assertNotIn("mark_watch", w_off.enabled_module_names())

            on = dict(base, modules={"mark_watch": {"enabled": True, "interval_seconds": 21600}})
            w_on = Worker(on, {}, Path(tmp), transport=self.transport,
                          now_fn=lambda: self.now, resolver=fakes.public_resolver,
                          log=self.logs.append)
            self.assertIn("mark_watch", w_on.enabled_module_names())
            self.queue.append(make_page([make_row("4156592", no="36")]))
            result = w_on.run_module("mark_watch")
            self.assertTrue(result["ok"])
            self.assertEqual(result["alerts"], 0)
            self.assertEqual(w_on.state["modules"]["mark_watch"],
                             {"seen_ids": ["4156592"], "last_fetch_at": self.now})

    # ------------------------------------------------------------------ 파서
    def test_parse_articles_verified_markup(self):
        html = make_page([
            make_row("2534491", notice=True),
            make_row("4156592", no="36", date="2026.12.22", title="각인 V11, 수평점 T 질문"),
            make_row("4134280", no="35", date="2026.11.29", title="누진마크nm 제품 문의"),
            make_row("4156591", no="34", date="2026.12.20", title="마크 문의 드립니다"),
        ])
        articles = parse_articles(html)
        self.assertEqual([a["id"] for a in articles], ["4156592", "4134280", "4156591"])
        for article in articles:
            self.assertEqual(set(article.keys()), {"id", "url", "date", "candidates"})
        self.assertEqual(articles[0]["url"], "https://www.eyeopt.co.kr/xe/pal2/4156592")
        self.assertEqual(articles[0]["date"], "2026.12.22")
        self.assertEqual(articles[0]["candidates"], ["V11", "T"])
        self.assertEqual(articles[1]["candidates"], ["nm"])
        self.assertEqual(articles[2]["candidates"], [])
        dumped = json.dumps(articles, ensure_ascii=False)
        self.assertNotIn(NICK, dumped)
        self.assertNotIn(OTHER_NICK, dumped)
        self.assertNotIn("운영합니다", dumped)       # 공지 행 제외
        self.assertNotIn("수평점 T 질문", dumped)     # 제목 원문 미보관
        self.assertNotIn("2534491", dumped)          # 공지 ID 미포함

    def test_parse_articles_ignores_other_tables_and_foreign_links(self):
        other_table = (
            '<table class="bd_tb"><tr><td class="title">'
            '<a href="https://www.eyeopt.co.kr/xe/pal2/999999">다른 표</a>'
            '<td class="time">2026.12.25</td></tr></table>'
        )
        html = make_page([
            make_row("4156592", no="36", title="각인 OT 문의"),
            make_row("4156593", no="35", href="https://evil.example.com/xe/pal2/4156593"),
            make_row("4156594", no="34", href="http://www.eyeopt.co.kr/xe/pal2/4156594"),
        ], before=other_table, after=other_table)
        articles = parse_articles(html)
        self.assertEqual([a["id"] for a in articles], ["4156592"])
        self.assertEqual(parse_articles("<html><body>no table</body></html>"), [])

    def test_parse_rejects_fragment_and_query_links(self):
        html = make_page([
            make_row("4156595", no="36", href="https://www.eyeopt.co.kr/xe/pal2/4156595#comment"),
            make_row("4156596", no="35", href="https://www.eyeopt.co.kr/xe/pal2/4156596?page=2"),
        ])
        self.assertEqual(parse_articles(html), [])

    def test_extract_mark_candidates(self):
        cases = [
            ("누진마크 문의 드립니다", []),
            ("각인 OT라고 표기된 렌즈 질문", ["OT"]),
            ("각인 V11, 수평점 T 질문", ["V11", "T"]),
            ("누진마크nm 제품 문의", ["nm"]),
            ("1.74 두께 0.00 문의", []),
            ("OT OT ot", ["OT"]),
            ("PX-1 각인", ["PX-1"]),
            ("ABCDEFG ABCDEF", ["ABCDEF"]),
            ("A B C D E F G", ["A", "B", "C", "D", "E"]),
            ("", []),
            (None, []),
        ]
        for title, expected in cases:
            with self.subTest(title=title):
                self.assertEqual(extract_mark_candidates(title), expected)

    # ------------------------------------------------------------------ baseline · 새 글 알림
    def test_baseline_first_run_no_alerts_and_state_only_seen_ids(self):
        state = self._baseline(
            make_row("900003", no="3", date="2026.12.20"),
            make_row("900002", no="2", date="2026.12.19"),
            make_row("900001", no="1", date="2026.12.18"),
        )
        self.assertEqual(state, {"seen_ids": ["900003", "900002", "900001"],
                                 "last_fetch_at": self.now})
        self.assertEqual(len(self.transport.requests), 1)
        self.assertEqual(self.transport.requests[0]["method"], "GET")
        self.assertEqual(self.transport.requests[0]["url"], DEFAULT_URL)
        self.assertIn("mark-watch", self.transport.requests[0]["headers"].get("User-Agent", ""))

    def test_empty_or_invalid_seen_state_triggers_baseline(self):
        for prev in ({}, {"seen_ids": []}, {"seen_ids": "garbage"}, {"seen_ids": [None, True]}):
            with self.subTest(prev=prev):
                self.queue.append(make_page([make_row("900001", no="1")]))
                alerts, state = self.module.check(self.cfg, prev)
                self.assertEqual(alerts, [])
                self.assertEqual(state["seen_ids"], ["900001"])

    def test_new_article_one_line_alert_then_seen_after_sent(self):
        state = self._baseline(make_row("900002", no="2"), make_row("900003", no="1"))
        self.now += 21600
        self.queue.append(make_page([
            make_row("900010", no="3", date="2026.12.25", title="각인 V11, 수평점 T 질문"),
            make_row("900002", no="2"),
            make_row("900003", no="1"),
        ]))
        alerts, state = self.module.check(self.cfg, state)
        self.assertEqual(len(alerts), 1)
        alert = alerts[0]
        self.assertEqual(alert.key, "mark_watch:900010")
        self.assertEqual(alert.module, "mark_watch")
        self.assertEqual(alert.meta["doc_id"], "900010")
        self.assertEqual(alert.meta["candidates"], ["V11", "T"])
        text = alert.text
        self.assertNotIn("\n", text)                      # 1줄 알림
        self.assertIn("[확인 필요]", text)
        self.assertIn("#900010", text)
        self.assertIn("2026.12.25", text)
        self.assertIn("각인 후보: V11, T", text)
        self.assertIn("https://www.eyeopt.co.kr/xe/pal2/900010", text)
        self.assertNotIn(NICK, text)
        self.assertNotIn("수평점 T 질문", text)             # 제목 원문 미포함
        # 발송 전에는 새 글 ID 를 seen_ids 에 넣지 않는다(재시도 가능).
        self.assertEqual(state["seen_ids"], ["900002", "900003"])
        self.module.on_alerts_sent(state, alerts)
        self.assertEqual(state["seen_ids"], ["900010", "900002", "900003"])
        # 같은 페이지 재확인 → 알림 0건
        self.now += 21600
        self.queue.append(make_page([
            make_row("900010", no="3", date="2026.12.25", title="각인 V11, 수평점 T 질문"),
            make_row("900002", no="2"),
            make_row("900003", no="1"),
        ]))
        alerts2, state2 = self.module.check(self.cfg, state)
        self.assertEqual(alerts2, [])
        self.assertEqual(state2["seen_ids"], ["900010", "900002", "900003"])

    def test_alert_without_candidates_and_privacy_in_state(self):
        state = self._baseline(make_row("900002", no="1"))
        self.now += 21600
        self.queue.append(make_page([
            make_row("900020", no="2", date="2026.12.24", title="마크 문의 드립니다 상세내용"),
            make_row("900002", no="1"),
        ]))
        alerts, new_state = self.module.check(self.cfg, state)
        self.assertEqual(len(alerts), 1)
        self.assertIn("각인 후보: 없음", alerts[0].text)
        self.assertIn("본문·닉네임·사진 미수집", alerts[0].text)
        self.assertNotIn("상세내용", alerts[0].text)
        self.module.on_alerts_sent(new_state, alerts)
        blob = json.dumps(new_state, ensure_ascii=False)
        self.assertNotIn(NICK, blob)
        self.assertNotIn("상세내용", blob)
        self.assertEqual(set(new_state.keys()), {"seen_ids", "last_fetch_at"})

    def test_format_article_alert_missing_date(self):
        text = format_article_alert({"id": "1", "date": "", "candidates": [], "url": ""})
        self.assertIn("날짜 미상", text)
        self.assertNotIn("\n", text)

    def test_seen_ids_capped_to_latest_200(self):
        state = {"seen_ids": [str(100000 + i) for i in range(200)]}
        self.queue.append(make_page([
            make_row("999999", no="2", date="2026.12.25"),
            make_row("100000", no="1"),
        ]))
        alerts, state = self.module.check(self.cfg, state)
        self.assertEqual([a.meta["doc_id"] for a in alerts], ["999999"])
        self.module.on_alerts_sent(state, alerts)
        self.assertEqual(len(state["seen_ids"]), 200)
        self.assertEqual(state["seen_ids"][0], "999999")
        self.assertIn("100000", state["seen_ids"])
        self.assertNotIn("100199", state["seen_ids"])

    def test_max_alerts_per_poll_defers_remainder(self):
        cfg = dict(self.cfg, max_alerts_per_poll=2)
        self.queue.append(make_page([make_row("900001", no="1")]))
        _, state = self.module.check(cfg, {})
        rows = [make_row("900011", no="4"), make_row("900012", no="3"),
                make_row("900013", no="2"), make_row("900001", no="1")]
        self.now += 21600
        self.queue.append(make_page(rows))
        alerts, state = self.module.check(cfg, state)
        self.assertEqual([a.meta["doc_id"] for a in alerts], ["900011", "900012"])
        self.module.on_alerts_sent(state, alerts)
        self.assertEqual(state["seen_ids"], ["900011", "900012", "900001"])
        self.now += 21600
        self.queue.append(make_page(rows))
        alerts, state = self.module.check(cfg, state)
        self.assertEqual([a.meta["doc_id"] for a in alerts], ["900013"])

    # ------------------------------------------------------------------ 6시간 하한 · 하드 쿨다운
    def test_interval_seconds_clamps_override_to_6h(self):
        self.assertEqual(self.module.interval_seconds(self.cfg, 10), 21600)
        self.assertEqual(self.module.interval_seconds(self.cfg, 21600), 21600)
        self.assertEqual(self.module.interval_seconds(self.cfg, 86400), 86400)
        self.assertEqual(self.module.interval_seconds(self.cfg, None), 21600)
        self.assertEqual(self.module.interval_seconds({"interval_seconds": 600}, None), 21600)

    def test_interval_override_10s_cannot_bypass_6h_cooldown(self):
        from worker import Worker

        with tempfile.TemporaryDirectory() as tmp:
            base = {"poll_slice_seconds": 1, "commands": {"enabled": False},
                    "telegram_commands": {"enabled": False}, "auto_update": {"enabled": False},
                    "modules": {"mark_watch": {"enabled": True, "interval_seconds": 21600}}}
            w = Worker(base, {}, Path(tmp), transport=self.transport,
                       now_fn=lambda: self.now, resolver=fakes.public_resolver,
                       log=self.logs.append)
            w.state["interval_overrides"]["mark_watch"] = 10
            self.assertEqual(w.interval_for("mark_watch"), 21600)

            self.queue.append(make_page([make_row("900001", no="1")]))
            self.assertTrue(w.run_module("mark_watch")["ok"])
            self.assertEqual(len(self.transport.requests), 1)
            saved = dict(w.state["modules"]["mark_watch"])
            self.assertEqual(saved, {"seen_ids": ["900001"], "last_fetch_at": self.now})

            # interval_overrides={"mark_watch": 10} 여도 스케줄러는 21600초 전엔 due 가 아니다.
            self.now += 10
            self.assertNotIn("mark_watch", w.due_modules(self.now))
            self.assertIn("mark_watch", w.due_modules(saved["last_fetch_at"] + 21600))

            # 10초 뒤 run_module 을 강제 호출해도 check() 하드 쿨다운으로 HTTP GET 0회 · state 유지.
            self.queue.append("unused — should not be fetched")
            r2 = w.run_module("mark_watch")
            self.assertTrue(r2["ok"])
            self.assertEqual(r2["alerts"], 0)
            self.assertEqual(len(self.transport.requests), 1)
            self.assertEqual(w.state["modules"]["mark_watch"], saved)
            self.queue.clear()
            r2b = w.run_module("mark_watch")
            self.assertEqual(r2b["alerts"], 0)
            self.assertEqual(len(self.transport.requests), 1)
            self.assertEqual(w.state["modules"]["mark_watch"], saved)

            # 21600초 경과 후에는 정상 GET 1회 + 새 글 알림 1건.
            self.now = saved["last_fetch_at"] + 21600
            self.queue.append(make_page([make_row("900002", no="2"), make_row("900001", no="1")]))
            r3 = w.run_module("mark_watch")
            self.assertTrue(r3["ok"])
            self.assertEqual(r3["alerts"], 1)
            self.assertEqual(len(self.transport.requests), 2)
            self.assertEqual(self.transport.requests[-1]["method"], "GET")
            self.assertEqual(w.state["modules"]["mark_watch"]["last_fetch_at"], self.now)

    def test_cooldown_keeps_state_and_invalid_last_fetch_at_is_ignored(self):
        state = self._baseline(make_row("900001", no="1"))
        self.now += 21599
        alerts, cool = self.module.check(self.cfg, state)
        self.assertEqual(alerts, [])
        self.assertEqual(cool, state)
        self.assertEqual(len(self.transport.requests), 1)
        # 잘못된 last_fetch_at 은 무시하고 정상 GET.
        self.now += 1
        self.queue.append(make_page([make_row("900001", no="1")]))
        alerts2, fresh = self.module.check(self.cfg, dict(state, last_fetch_at="garbage"))
        self.assertEqual(alerts2, [])
        self.assertEqual(len(self.transport.requests), 2)
        self.assertEqual(fresh["last_fetch_at"], self.now)

    # ------------------------------------------------------------------ 보안 · 오류
    def test_ssrf_blocks_bad_scheme_host_port_and_private_dns(self):
        bad_cfgs = [
            dict(self.cfg, url="http://www.eyeopt.co.kr/xe/pal2"),
            dict(self.cfg, url="https://evil.example.com/xe/pal2"),
            dict(self.cfg, url="https://www.eyeopt.co.kr:8443/xe/pal2"),
            dict(self.cfg, url="https://127.0.0.1/xe/pal2"),
            dict(self.cfg, allow_hosts=["evil.example.com"]),
        ]
        for cfg in bad_cfgs:
            with self.subTest(url=cfg["url"]):
                with self.assertRaises(ModuleError) as ctx:
                    self.module.check(cfg, {})
                self.assertIn("ssrf blocked", str(ctx.exception))
        self.assertEqual(self.transport.requests, [])

        private_module = MarkWatchModule({}, transport=self.transport, now_fn=lambda: self.now,
                                         log=self.logs.append, resolver=fakes.private_resolver)
        with self.assertRaises(ModuleError) as ctx:
            private_module.check(self.cfg, {})
        self.assertIn("ssrf blocked", str(ctx.exception))
        self.assertEqual(self.transport.requests, [])

    def test_redirect_to_foreign_host_is_blocked(self):
        self.queue.append(HttpResponse(302, {"Location": "https://evil.example.com/"}, b""))
        with self.assertRaises(ModuleError) as ctx:
            self.module.check(self.cfg, {})
        self.assertIn("ssrf blocked", str(ctx.exception))
        self.assertEqual(len(self.transport.requests), 1)

    def test_http_error_single_request_no_retry(self):
        self.queue.append(fakes.json_response("server error", status=500))
        with self.assertRaises(ModuleError) as ctx:
            self.module.check(self.cfg, {})
        self.assertIn("HTTP 500", str(ctx.exception))
        self.assertEqual(len(self.transport.requests), 1)

    def test_network_error_raises_module_error(self):
        self.queue.append(TimeoutError("simulated timeout"))
        with self.assertRaises(ModuleError) as ctx:
            self.module.check(self.cfg, {})
        self.assertIn("network error", str(ctx.exception))
        self.assertEqual(len(self.transport.requests), 1)

    def test_empty_page_raises_without_mutating_state(self):
        prev = {"seen_ids": ["900001"]}
        for page in (make_page([]), "<html><body>layout changed</body></html>"):
            with self.subTest(page=page[:30]):
                self.queue.append(page)
                with self.assertRaises(ModuleError) as ctx:
                    self.module.check(self.cfg, prev)
                self.assertIn("no article rows parsed", str(ctx.exception))
        self.assertEqual(prev, {"seen_ids": ["900001"]})

    def test_fetch_failure_keeps_existing_state_and_logs_error(self):
        self.queue.append(fakes.json_response("gone", status=404))
        with self.assertRaises(ModuleError):
            self.module.check(self.cfg, {"seen_ids": ["900001"]})
        self.assertTrue(any("[ERROR] mark_watch" in line for line in self.logs))


if __name__ == "__main__":
    unittest.main()

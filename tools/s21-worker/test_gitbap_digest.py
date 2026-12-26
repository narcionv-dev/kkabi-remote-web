"""modules/gitbap_digest.py 테스트 — HTML 파싱 · TOP N · 하루 1회 · KST 시각 게이트 · 실패 폴백 · SSRF 가드."""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

import fakes
from modules.base import ModuleConfigError
from modules.gitbap_digest import (
    DEFAULT_ALLOW_HOSTS, DEFAULT_URL, GitbapDigestModule, format_digest,
    load_module_config, parse_gitbap_html, parse_schedule_time,
)

KST = timezone(timedelta(hours=9))

# 2026-12-26 실측 응답(https://www.gitbap.com/?depth=mild)의 마크업 구조를 그대로 축약한 픽스처.
GITBAP_HTML = """<!DOCTYPE html><html lang="ko"><body><main class="he-wrap" id="today-feed">
<section class="he-hero-grid" aria-label="오늘의 메인">
<article class="he-hero-card he-card">
<div class="he-hero-eyebrow"><span class="he-pill-acc">오늘의 메인</span><span class="he-edition num">제 325호</span><span class="he-badge">AI 에이전트</span></div>
<h2 class="he-hero-title"><a href="/r/NVlabs/nanolize">코드 에이전트가 사용하는 리포지토리를 간결한 버전으로 재작성하여 토큰 소비를 절반 이상 줄이는 도구</a></h2>
<div class="he-meta-row"><span class="he-mono he-meta-repo">NVlabs/nanolize</span><span class="he-sep" aria-hidden="true"></span><span class="he-meta-stat num"><svg width="13"></svg>3,135</span><span class="he-sep" aria-hidden="true"></span><span class="he-meta-rise num"><svg width="13"></svg>+<!-- -->1,486</span><span class="he-sep" aria-hidden="true"></span><span>Python</span><span class="he-sep" aria-hidden="true"></span><span>Apache-2.0</span><span class="he-sep" aria-hidden="true"></span><span class="gb-diff">난이도<span class="gb-dots" role="img" aria-label="난이도 2 / 5"><i class="f" data-filled="true"></i><i class="" data-filled="false"></i></span></span></div>
<p class="he-hero-excerpt">nanolize는 AI 코딩 에이전트가 사용하는 리포지토리를 재작성하는 도구입니다.</p>
<div class="he-hero-footmeta"><time dateTime="2026-12-26T06:50:59.774+00:00">별 개수 2026. 12. 26. 15:50 KST 기준</time></div>
</article>
<aside class="he-side-rail" aria-label="오늘의 반찬">
<div class="he-rail-head"><h2 class="he-rail-title">오늘의 반찬</h2><span class="he-rail-cnt num">5선</span></div>
<ol class="he-rail-list">
<li><a class="he-side-item he-card" href="/r/rtk-ai/rtk"><span class="he-side-no num">01</span><div class="he-side-body"><div class="he-side-top"><span class="he-side-repo">rtk-ai/rtk</span><span class="he-side-cat">LLM 도구·RAG</span></div><p class="he-side-one">명령어 출력을 압축해 AI 에이전트의 토큰 사용량을 줄이는 도구</p><div class="he-side-meta num"><span class="he-side-stars"><svg width="11"></svg>91,202</span><span class="he-side-rise">+<!-- -->865</span><span class="he-side-lang">Rust</span></div></div></a></li>
<li><a class="he-side-item he-card" href="/r/affaan-m/ECC"><span class="he-side-no num">02</span><div class="he-side-body"><div class="he-side-top"><span class="he-side-repo">affaan-m/ECC</span><span class="he-side-cat">AI 에이전트</span></div><p class="he-side-one">AI 에이전트의 코드 작성을 계획·테스트·검증하도록 조정하는 플러그인</p><div class="he-side-meta num"><span class="he-side-stars"><svg width="11"></svg>329,215</span><span class="he-side-rise">+<!-- -->4,025</span><span class="he-side-lang">JavaScript</span></div></div></a></li>
<li><a class="he-side-item he-card" href="/r/tt-a1i/archify"><span class="he-side-no num">03</span><div class="he-side-body"><div class="he-side-top"><span class="he-side-repo">tt-a1i/archify</span><span class="he-side-cat">자동화·워크플로우</span></div><p class="he-side-one">AI에게 설명한 개념을 인터랙티브한 시각화로 변환하는 도구</p><div class="he-side-meta num"><span class="he-side-stars"><svg width="11"></svg>114,207</span><span class="he-side-rise">+<!-- -->1,947</span><span class="he-side-lang">JavaScript</span></div></div></a></li>
<li><a class="he-side-item he-card" href="/r/immich-app/immich"><span class="he-side-no num">04</span><div class="he-side-body"><div class="he-side-top"><span class="he-side-repo">immich-app/immich</span><span class="he-side-cat">모바일</span></div><p class="he-side-one">내 서버에 설치하는 Google Photos 대체 사진·비디오 관리 및 백업 앱</p><div class="he-side-meta num"><span class="he-side-stars"><svg width="11"></svg>124,173</span><span class="he-side-rise">+<!-- -->2,225</span><span class="he-side-lang">TypeScript</span></div></div></a></li>
<li><a class="he-side-item he-card" href="/r/Zonghang-FU/Meeting-Me"><span class="he-side-no num">05</span><div class="he-side-body"><div class="he-side-top"><span class="he-side-repo">Zonghang-FU/Meeting-Me</span><span class="he-side-cat">LLM 도구·RAG</span></div><p class="he-side-one">회의 음성을 실시간으로 받아쓰고 두 언어로 자막을 보여주는 Mac 앱</p><div class="he-side-meta num"><span class="he-side-stars"><svg width="11"></svg>104</span><span class="he-side-lang">Swift</span></div></div></a></li>
</ol></aside>
</section></main></body></html>"""


def kst_ts(year, month, day, hour, minute=0):
    return datetime(year, month, day, hour, minute, tzinfo=KST).timestamp()


class GitbapWorld:
    """깃밥 서버 대역: URL 별 응답을 돌려주고 호출을 기록한다."""

    def __init__(self, html=GITBAP_HTML, status=200, headers=None):
        self.html = html
        self.status = status
        self.headers = headers
        self.calls = []

    def handler(self, method, url, headers, body, timeout):
        self.calls.append(url)
        if isinstance(self.status, str) and self.status == "timeout":
            raise TimeoutError("simulated timeout")
        return fakes.json_response(self.html, status=self.status, headers=self.headers)


class GitbapParseTests(unittest.TestCase):
    def test_parse_real_shape_html(self):
        parsed = parse_gitbap_html(GITBAP_HTML)
        items = parsed["items"]
        self.assertEqual([i["full_name"] for i in items], [
            "NVlabs/nanolize", "rtk-ai/rtk", "affaan-m/ECC", "tt-a1i/archify",
            "immich-app/immich", "Zonghang-FU/Meeting-Me",
        ])
        hero = items[0]
        self.assertEqual(hero["kind"], "hero")
        self.assertIn("토큰 소비를 절반 이상 줄이는 도구", hero["one_liner"])
        self.assertEqual(hero["stars"], 3135)
        self.assertEqual(hero["weekly_delta"], 1486)
        self.assertEqual(hero["language"], "Python")
        self.assertEqual(hero["category"], "AI 에이전트")
        self.assertEqual(hero["url"], "https://www.gitbap.com/r/NVlabs/nanolize")
        side = items[1]
        self.assertEqual(side["kind"], "side")
        self.assertEqual(side["rank"], 1)
        self.assertEqual(side["one_liner"], "명령어 출력을 압축해 AI 에이전트의 토큰 사용량을 줄이는 도구")
        self.assertEqual(side["stars"], 91202)
        self.assertEqual(side["weekly_delta"], 865)
        self.assertEqual(side["language"], "Rust")
        self.assertEqual(side["url"], "https://www.gitbap.com/r/rtk-ai/rtk")
        # 주간 증가가 없는 항목은 None
        self.assertIsNone(items[5]["weekly_delta"])
        self.assertEqual(parsed["updated_at"], "2026-12-26T06:50:59.774+00:00")
        self.assertEqual(parsed["edition"], "제 325호")

    def test_parse_dedupes_and_orders_side_by_rank(self):
        html = (
            '<article class="he-hero-card"><h2 class="he-hero-title"><a href="/r/o/one">히어로</a></h2>'
            '<span class="he-mono he-meta-repo">o/one</span><span class="he-meta-stat num">10</span></article>'
            '<a class="he-side-item" href="/r/o/two"><span class="he-side-no num">02</span>'
            '<span class="he-side-repo">o/two</span><p class="he-side-one">둘</p></a>'
            '<a class="he-side-item" href="/r/o/one"><span class="he-side-no num">03</span>'
            '<span class="he-side-repo">o/one</span><p class="he-side-one">중복</p></a>'
            '<a class="he-side-item" href="/r/o/three"><span class="he-side-no num">01</span>'
            '<span class="he-side-repo">o/three</span><p class="he-side-one">셋</p></a>'
        )
        parsed = parse_gitbap_html(html)
        self.assertEqual([i["full_name"] for i in parsed["items"]], ["o/one", "o/three", "o/two"])
        self.assertIsNone(parsed["updated_at"])

    def test_parse_empty_or_unrelated_html_returns_no_items(self):
        self.assertEqual(parse_gitbap_html("")["items"], [])
        self.assertEqual(parse_gitbap_html("<html><body>로그인 필요</body></html>")["items"], [])
        # 리포 이름이 없는 사이드 카드는 버린다
        html = '<a class="he-side-item" href="/"><span class="he-side-repo"></span></a>'
        self.assertEqual(parse_gitbap_html(html)["items"], [])

    def test_format_digest_limits_items_and_truncates_long_one_liner(self):
        parsed = parse_gitbap_html(GITBAP_HTML)
        text = format_digest(parsed["items"], now_kst=datetime(2026, 12, 26, 8, 0, tzinfo=KST),
                             updated_at=parsed["updated_at"], max_items=2)
        self.assertIn("오늘의 깃밥 아침 요약 (12/26 토)", text)
        self.assertIn("1. NVlabs/nanolize", text)
        self.assertIn("2. rtk-ai/rtk", text)
        self.assertNotIn("affaan-m/ECC", text)
        self.assertIn("⭐ 3,135", text)
        self.assertIn("주간 +1,486", text)
        self.assertIn("https://www.gitbap.com/r/NVlabs/nanolize", text)
        self.assertIn("별 수 기준 12/26 15:50 KST", text)

        long_items = [{"full_name": "o/long", "one_liner": "가" * 200, "stars": 5,
                       "weekly_delta": -3, "language": "Go", "url": "https://www.gitbap.com/r/o/long"}]
        short = format_digest(long_items, now_kst=datetime(2026, 1, 5, 8, 0, tzinfo=KST),
                              max_one_liner_chars=20)
        self.assertIn("…", short)
        self.assertLess(len(short), 300)
        self.assertIn("(1/5 월)", short)
        self.assertIn("주간 -3", short)


class GitbapConfigTests(unittest.TestCase):
    def test_schedule_time_parsing(self):
        self.assertEqual(parse_schedule_time("08:00"), (8, 0))
        self.assertEqual(parse_schedule_time("7:05"), (7, 5))
        self.assertEqual(parse_schedule_time("23:59"), (23, 59))
        for bad in ("24:00", "08:60", "8am", "0800", "", 800, None):
            with self.assertRaises(ModuleConfigError):
                parse_schedule_time(bad)

    def test_load_config_defaults_and_validation(self):
        cfg = load_module_config({})
        self.assertEqual(cfg["url"], DEFAULT_URL)
        self.assertEqual(cfg["allow_hosts"], DEFAULT_ALLOW_HOSTS)
        self.assertEqual(cfg["schedule_time_kst"], "08:00")
        self.assertEqual(cfg["max_items"], 3)
        for bad in (
            {"max_items": 0}, {"max_items": 21}, {"max_items": True}, {"max_items": "3"},
            {"interval_seconds": 5}, {"max_redirects": 6}, {"max_redirects": -1},
            {"request_timeout_seconds": 0}, {"request_timeout_seconds": "15"},
            {"max_response_bytes": 100}, {"max_one_liner_chars": 5},
            {"allow_hosts": []}, {"allow_hosts": "www.gitbap.com"}, {"url": ""}, {"url": 123},
        ):
            with self.assertRaises(ModuleConfigError, msg=str(bad)):
                load_module_config(bad)

    def test_config_example_has_disabled_gitbap_digest(self):
        path = Path(__file__).with_name("config.example.json")
        example = json.loads(path.read_text(encoding="utf-8"))
        block = example["modules"]["gitbap_digest"]
        self.assertIs(block["enabled"], False)
        self.assertEqual(block["url"], "https://www.gitbap.com/?depth=mild")
        self.assertEqual(block["allow_hosts"], ["www.gitbap.com", "gitbap.com"])
        self.assertEqual(block["max_items"], 3)
        self.assertEqual(load_module_config(block)["schedule_time_kst"], "08:00")

    def test_worker_registers_module_and_is_off_by_default(self):
        import worker as worker_mod
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            cfg_path = base / "config.json"
            cfg_path.write_text(json.dumps({"modules": {"gitbap_digest": {"enabled": False}}}),
                                encoding="utf-8")
            cfg = worker_mod.load_worker_config(cfg_path)
            transport = fakes.FakeTransport(lambda *a: fakes.json_response("ok"))
            w = worker_mod.Worker(cfg, {}, base, transport=transport,
                                  now_fn=lambda: kst_ts(2026, 12, 26, 9),
                                  resolver=fakes.public_resolver, log=lambda m: None)
            self.assertIn("gitbap_digest", w.modules)
            self.assertNotIn("gitbap_digest", w.enabled_module_names())
            cfg["modules"]["gitbap_digest"]["enabled"] = True
            w2 = worker_mod.Worker(cfg, {}, base, transport=transport,
                                   now_fn=lambda: kst_ts(2026, 12, 26, 9),
                                   resolver=fakes.public_resolver, log=lambda m: None)
            self.assertIn("gitbap_digest", w2.enabled_module_names())


class GitbapDigestModuleTests(unittest.TestCase):
    def build(self, world=None, now=None, env=None):
        self.world = world or GitbapWorld()
        self.transport = fakes.FakeTransport(self.world.handler)
        self.now = now if now is not None else kst_ts(2026, 12, 26, 8, 0)
        self.logs = []
        return GitbapDigestModule(env or {}, transport=self.transport, now_fn=lambda: self.now,
                                  log=self.logs.append, resolver=fakes.public_resolver)

    def test_metadata(self):
        module = self.build()
        self.assertEqual(module.metadata.name, "gitbap_digest")
        self.assertFalse(module.metadata.enabled_by_default)
        self.assertEqual(module.metadata.default_interval_seconds, 300)

    def test_before_schedule_time_does_nothing(self):
        module = self.build(now=kst_ts(2026, 12, 26, 7, 59))
        alerts, state = module.check({}, {})
        self.assertEqual(alerts, [])
        self.assertEqual(self.world.calls, [])
        self.assertEqual(state, {"version": 1})

    def test_schedule_exact_time_runs_and_builds_top3_digest(self):
        module = self.build(now=kst_ts(2026, 12, 26, 8, 0))
        alerts, state = module.check({}, {})
        self.assertEqual(len(self.world.calls), 1)
        self.assertEqual(self.world.calls[0], DEFAULT_URL)
        self.assertEqual(len(alerts), 1)
        alert = alerts[0]
        self.assertEqual(alert.module, "gitbap_digest")
        self.assertEqual(alert.key, "gitbap_digest:2026-12-26")
        for expected in ("NVlabs/nanolize", "rtk-ai/rtk", "affaan-m/ECC"):
            self.assertIn(expected, alert.text)
        self.assertNotIn("tt-a1i/archify", alert.text)
        self.assertNotIn("Zonghang-FU/Meeting-Me", alert.text)
        self.assertEqual(alert.meta["date"], "2026-12-26")
        self.assertEqual(alert.meta["items"], ["NVlabs/nanolize", "rtk-ai/rtk", "affaan-m/ECC"])
        self.assertLess(len(alert.text), 4096)
        self.assertEqual(state["last_success_date"], "2026-12-26")
        self.assertIsNone(state["last_error"])
        self.assertEqual(state["consecutive_failures"], 0)
        self.assertEqual(len(state["last_items"]), 3)
        self.assertEqual(state["last_items"][0]["full_name"], "NVlabs/nanolize")

    def test_max_items_config_limits_digest(self):
        module = self.build(now=kst_ts(2026, 12, 26, 9, 30))
        alerts, state = module.check({"max_items": 1}, {})
        self.assertEqual(len(alerts), 1)
        self.assertIn("1. NVlabs/nanolize", alerts[0].text)
        self.assertNotIn("rtk-ai/rtk", alerts[0].text)
        self.assertEqual(len(state["last_items"]), 1)

    def test_daily_dedupe_only_once_per_kst_day(self):
        module = self.build(now=kst_ts(2026, 12, 26, 8, 5))
        alerts, state = module.check({}, {})
        self.assertEqual(len(alerts), 1)
        # 같은 날 두 번째 실행 → 요청조차 하지 않는다
        self.now = kst_ts(2026, 12, 26, 23, 50)
        alerts2, state2 = module.check({}, state)
        self.assertEqual(alerts2, [])
        self.assertEqual(len(self.world.calls), 1)
        self.assertEqual(state2["last_success_date"], "2026-12-26")
        # 다음 날 지정 시각 → 다시 실행
        self.now = kst_ts(2026, 12, 27, 8, 0)
        alerts3, state3 = module.check({}, state2)
        self.assertEqual(len(alerts3), 1)
        self.assertEqual(alerts3[0].key, "gitbap_digest:2026-12-27")
        self.assertEqual(len(self.world.calls), 2)
        self.assertEqual(state3["last_success_date"], "2026-12-27")

    def test_yesterday_success_does_not_block_today(self):
        module = self.build(now=kst_ts(2026, 12, 26, 10, 0))
        prev = {"version": 1, "last_success_date": "2026-12-25", "last_items": [{"full_name": "old/one"}]}
        alerts, state = module.check({}, prev)
        self.assertEqual(len(alerts), 1)
        self.assertEqual(state["last_success_date"], "2026-12-26")
        # 입력 상태는 변경하지 않는다
        self.assertEqual(prev["last_success_date"], "2026-12-25")

    def test_network_error_keeps_state_and_records_reason(self):
        world = GitbapWorld(status="timeout")
        module = self.build(world=world, now=kst_ts(2026, 12, 26, 8, 10))
        prev = {"version": 1, "last_success_date": "2026-12-25",
                "last_success_at": 123, "last_items": [{"full_name": "old/one"}],
                "consecutive_failures": 2}
        alerts, state = module.check({}, prev)
        self.assertEqual(alerts, [])
        self.assertTrue(state["last_error"].startswith("network_error:"))
        self.assertEqual(state["last_success_date"], "2026-12-25")  # 성공 기록 유지
        self.assertEqual(state["last_items"], [{"full_name": "old/one"}])
        self.assertEqual(state["consecutive_failures"], 3)
        self.assertEqual(state["last_failure_date"], "2026-12-26")
        self.assertEqual(state["last_attempt_at"], int(self.now))

    def test_empty_result_records_failure_without_crashing(self):
        module = self.build(world=GitbapWorld(html="<html><body>준비 중</body></html>"),
                            now=kst_ts(2026, 12, 26, 8, 10))
        alerts, state = module.check({}, {})
        self.assertEqual(alerts, [])
        self.assertTrue(state["last_error"].startswith("empty_result:"))
        self.assertNotIn("last_success_date", state)
        self.assertEqual(state["consecutive_failures"], 1)

    def test_http_error_status_records_failure(self):
        module = self.build(world=GitbapWorld(html="err", status=503),
                            now=kst_ts(2026, 12, 26, 8, 10))
        alerts, state = module.check({}, {})
        self.assertEqual(alerts, [])
        self.assertEqual(state["last_error"], "http_status: 503")
        self.assertNotIn("last_success_date", state)

    def test_ssrf_external_host_rejected_without_network(self):
        module = self.build(now=kst_ts(2026, 12, 26, 8, 10))
        alerts, state = module.check({"url": "https://evil.example.com/?depth=mild"}, {})
        self.assertEqual(alerts, [])
        self.assertEqual(self.world.calls, [])
        self.assertTrue(state["last_error"].startswith("ssrf_blocked:"))
        self.assertNotIn("last_success_date", state)

    def test_ssrf_http_scheme_and_ip_literal_rejected(self):
        module = self.build(now=kst_ts(2026, 12, 26, 8, 10))
        for url in ("http://www.gitbap.com/?depth=mild", "https://127.0.0.1/?depth=mild",
                    "https://www.gitbap.com:8443/?depth=mild"):
            alerts, state = module.check({"url": url}, {})
            self.assertEqual(alerts, [])
            self.assertTrue(state["last_error"].startswith("ssrf_blocked:"), url)
        self.assertEqual(self.world.calls, [])

    def test_private_dns_resolution_blocked(self):
        world = GitbapWorld()
        transport = fakes.FakeTransport(world.handler)
        module = GitbapDigestModule({}, transport=transport, now_fn=lambda: kst_ts(2026, 12, 26, 8, 10),
                                    resolver=fakes.private_resolver, log=lambda m: None)
        alerts, state = module.check({}, {})
        self.assertEqual(alerts, [])
        self.assertEqual(world.calls, [])
        self.assertTrue(state["last_error"].startswith("ssrf_blocked:"))

    def test_redirect_to_foreign_host_blocked(self):
        world = GitbapWorld(headers={"Location": "https://evil.example.com/"}, status=302, html="")
        module = self.build(world=world, now=kst_ts(2026, 12, 26, 8, 10))
        alerts, state = module.check({}, {})
        self.assertEqual(alerts, [])
        self.assertEqual(len(world.calls), 1)
        self.assertTrue(state["last_error"].startswith("ssrf_blocked:"))
        self.assertNotIn("last_success_date", state)

    def test_redirect_within_allow_hosts_is_followed(self):
        # 첫 홉: 리다이렉트, 두 번째 홉에서 본문을 받도록 핸들러 구성
        calls = []

        def handler(method, url, headers, body, timeout):
            calls.append(url)
            if len(calls) == 1:
                return fakes.json_response("", status=302, headers={"Location": "https://gitbap.com/?depth=mild"})
            return fakes.json_response(GITBAP_HTML, status=200)

        transport = fakes.FakeTransport(handler)
        module = GitbapDigestModule({}, transport=transport, now_fn=lambda: kst_ts(2026, 12, 26, 8, 10),
                                    log=lambda m: None, resolver=fakes.public_resolver)
        alerts, state = module.check({}, {})
        self.assertEqual(calls, [DEFAULT_URL, "https://gitbap.com/?depth=mild"])
        self.assertEqual(len(alerts), 1)
        self.assertEqual(state["last_success_date"], "2026-12-26")


if __name__ == "__main__":
    unittest.main()

"""modules/winner_watch.py 테스트 — 키워드 감지 · seen_keys 중복 방지 · fail-safe · SSRF · 설정."""

from __future__ import annotations

import json
import unittest
from pathlib import Path

import fakes
from modules.base import ModuleConfigError
from modules.winner_watch import (
    WinnerWatchModule, extract_notice_items, item_key, load_module_config,
)

WORKER_DIR = Path(__file__).resolve().parent
TARGET_URL = "https://example.com/notices"


def listing_html(items) -> str:
    rows = "\n".join(
        f'<li><a href="{href}">{title}</a></li>' for href, title in items
    )
    return f"<html><body><ul>{rows}</ul></body></html>"


class ExtractNoticeItemsTests(unittest.TestCase):
    def test_extracts_keyword_matches_and_resolves_links(self):
        html = listing_html([
            ("/notice/1", "6월 경품 당첨자 발표"),
            ("/notice/2", "명절 휴무 안내"),
            ("https://example.com/notice/3#top", "우수 후기 선정 결과"),
            ("javascript:void(0)", "당첨 안내 스크립트"),
            ("#top", "발표 바로가기"),
            ("mailto:a@example.com", "당첨 문의 메일"),
            ("", "당첨 빈 링크"),
        ])
        items = extract_notice_items(html, TARGET_URL, ["당첨", "발표", "선정"])
        self.assertEqual([i["url"] for i in items], [
            "https://example.com/notice/1",
            "https://example.com/notice/3",
        ])
        self.assertEqual(items[0]["keyword"], "당첨")
        self.assertEqual(items[1]["keyword"], "선정")
        self.assertEqual(items[1]["title"], "우수 후기 선정 결과")

    def test_duplicate_url_keeps_longer_title_and_ignores_script_text(self):
        html = (
            "<html><head><script>var x = '<a href=\"/notice/x\">당첨</a>';</script></head>"
            "<body><a href='/notice/1'>당첨</a>"
            "<a href='/notice/1' title='당첨자 발표 안내'>당첨 안내</a>"
            "<style>.a{}</style></body></html>"
        )
        items = extract_notice_items(html, TARGET_URL, ["당첨"])
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["url"], "https://example.com/notice/1")
        self.assertEqual(items[0]["title"], "당첨 안내")

    def test_anchor_title_attribute_used_when_text_empty(self):
        html = "<html><body><a href='/notice/9' title='당첨 발표'></a></body></html>"
        items = extract_notice_items(html, TARGET_URL, ["당첨"])
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["title"], "당첨 발표")

    def test_ascii_keyword_case_insensitive_and_max_items(self):
        html = listing_html([
            ("/n/1", "Winner ANNOUNCEMENT"),
            ("/n/2", "announcement two"),
            ("/n/3", "announcement three"),
        ])
        items = extract_notice_items(html, TARGET_URL, ["announcement"], max_items=2)
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0]["url"], "https://example.com/n/1")

    def test_item_key_is_stable_sha_based(self):
        item = {"url": "https://example.com/n/1", "title": "당첨"}
        key1 = item_key("event", item)
        key2 = item_key("event", dict(item))
        key3 = item_key("other", item)
        self.assertEqual(key1, key2)
        self.assertNotEqual(key1, key3)
        self.assertTrue(key1.startswith("event:"))
        self.assertNotIn("https://example.com/n/1", key1)


class WinnerWatchModuleTests(unittest.TestCase):
    def setUp(self):
        self.now = 1_800_000_000.0
        self.pages = {
            TARGET_URL: listing_html([
                ("/notice/1", "6월 경품 당첨자 발표"),
                ("/notice/2", "휴무 안내"),
            ]),
        }
        self.behavior = {}
        self.calls = []

        def handler(method, url, headers, body, timeout):
            self.calls.append(url)
            if url in self.behavior:
                action = self.behavior[url]
                if action == "timeout":
                    raise TimeoutError("simulated")
                return fakes.json_response("error", status=action)
            return fakes.json_response(self.pages.get(url, ""), status=200)

        self.transport = fakes.FakeTransport(handler)
        self.logs = []
        self.module = WinnerWatchModule({}, transport=self.transport, now_fn=lambda: self.now,
                                        log=self.logs.append, resolver=fakes.public_resolver)
        self.cfg = {"enabled": True, "targets": [{"name": "event", "url": TARGET_URL}],
                    "allow_hosts": ["example.com"]}

    def test_metadata(self):
        meta = self.module.metadata
        self.assertEqual(meta.name, "winner_watch")
        self.assertFalse(meta.enabled_by_default)
        self.assertEqual(meta.default_interval_seconds, 600)

    def test_disabled_and_empty_config_no_network(self):
        alerts, state = self.module.check({}, {"keep": 1})
        self.assertEqual(alerts, [])
        self.assertEqual(state, {"keep": 1})
        alerts, state = self.module.check({"enabled": False, "targets": "bad"}, {})
        self.assertEqual(alerts, [])
        alerts, state = self.module.check({"enabled": True, "targets": []}, {})
        self.assertEqual(alerts, [])
        self.assertEqual(self.transport.requests, [])

    def test_baseline_then_new_announcement_alert_once(self):
        alerts, state = self.module.check(self.cfg, {})
        self.assertEqual(alerts, [])
        self.assertEqual(len(state["seen_keys"]), 1)
        self.assertTrue(state["targets"]["event"]["initialized"])

        alerts, state = self.module.check(self.cfg, state)
        self.assertEqual(alerts, [])

        # 새 당첨 발표 글 추가
        self.pages[TARGET_URL] = listing_html([
            ("/notice/3", "7월 이벤트 당첨자 발표"),
            ("/notice/1", "6월 경품 당첨자 발표"),
            ("/notice/2", "휴무 안내"),
        ])
        alerts, state = self.module.check(self.cfg, state)
        self.assertEqual(len(alerts), 1)
        alert = alerts[0]
        self.assertEqual(alert.module, "winner_watch")
        self.assertIn("[🎁 당첨발표] event — 7월 이벤트 당첨자 발표", alert.text)
        self.assertIn("https://example.com/notice/3", alert.text)
        self.assertIn("keyword=당첨", alert.text)
        self.assertEqual(alert.text.count("\n"), 1)
        self.assertEqual(len(state["seen_keys"]), 2)

        # 같은 글은 다시 알리지 않는다.
        alerts, state = self.module.check(self.cfg, state)
        self.assertEqual(alerts, [])

    def test_notify_on_initial_true_alerts_existing(self):
        cfg = dict(self.cfg, notify_on_initial=True)
        alerts, state = self.module.check(cfg, {})
        self.assertEqual(len(alerts), 1)
        self.assertIn("6월 경품 당첨자 발표", alerts[0].text)

    def test_target_keywords_override_global(self):
        self.pages[TARGET_URL] = listing_html([
            ("/notice/1", "우수 후기 선정 결과"),
            ("/notice/2", "당첨자 발표"),
        ])
        cfg = {"enabled": True, "notify_on_initial": True,
               "targets": [{"name": "event", "url": TARGET_URL, "keywords": ["선정"]}]}
        alerts, state = self.module.check(cfg, {})
        self.assertEqual(len(alerts), 1)
        self.assertIn("우수 후기 선정", alerts[0].text)
        self.assertEqual(state["targets"]["event"]["matched"], 1)

    def test_fail_safe_keeps_seen_and_checks_other_targets(self):
        url2 = "https://example.com/other"
        self.pages[url2] = listing_html([("/other/1", "이벤트 발표")])
        cfg = {"enabled": True, "allow_hosts": ["example.com"],
               "targets": [{"name": "first", "url": TARGET_URL},
                           {"name": "second", "url": url2}]}
        alerts, state = self.module.check(cfg, {})
        self.assertEqual(alerts, [])
        first_keys = {k: v for k, v in state["seen_keys"].items() if k.startswith("first:")}
        second_keys = {k: v for k, v in state["seen_keys"].items() if k.startswith("second:")}
        self.assertEqual(len(first_keys), 1)
        self.assertEqual(len(second_keys), 1)

        # first 는 타임아웃, second 에 새 글이 추가됨
        self.behavior[TARGET_URL] = "timeout"
        self.pages[url2] = listing_html([
            ("/other/2", "새 경품 발표"),
            ("/other/1", "이벤트 발표"),
        ])
        alerts, state = self.module.check(cfg, state)
        self.assertEqual(len(alerts), 1)
        self.assertIn("second", alerts[0].text)
        self.assertIn("새 경품 발표", alerts[0].text)
        # 실패한 first 의 기존 seen_keys 는 보존된다.
        for key, ts in first_keys.items():
            self.assertEqual(state["seen_keys"][key], ts)
        self.assertTrue(state["targets"]["first"]["last_error"].startswith("network_error:"))
        self.assertIsNone(state["targets"]["second"]["last_error"])

        # first 복구 + 새 글 → 알림
        self.behavior.pop(TARGET_URL)
        self.pages[TARGET_URL] = listing_html([
            ("/notice/4", "8월 당첨 발표"),
            ("/notice/1", "6월 경품 당첨자 발표"),
        ])
        alerts, state = self.module.check(cfg, state)
        self.assertEqual(len(alerts), 1)
        self.assertIn("8월 당첨 발표", alerts[0].text)
        self.assertIsNone(state["targets"]["first"]["last_error"])

    def test_http_error_is_recorded_without_alerts(self):
        alerts, state = self.module.check(self.cfg, {})
        self.assertEqual(alerts, [])
        self.behavior[TARGET_URL] = 503
        alerts, state = self.module.check(self.cfg, state)
        self.assertEqual(alerts, [])
        self.assertEqual(state["targets"]["event"]["last_error"], "http_503")
        self.assertEqual(len(state["seen_keys"]), 1)

    def test_ssrf_blocked_target_never_requests(self):
        transport = fakes.FakeTransport(lambda *a: self.fail("network must not be called"))
        module = WinnerWatchModule({}, transport=transport, now_fn=lambda: self.now,
                                   log=lambda m: None, resolver=fakes.public_resolver)
        cfg = {"enabled": True, "targets": [{"name": "internal", "url": "https://127.0.0.1/list"}],
               "allow_hosts": ["127.0.0.1"]}
        alerts, state = module.check(cfg, {})
        self.assertEqual(alerts, [])
        self.assertIn("ssrf_blocked", state["targets"]["internal"]["last_error"])
        self.assertEqual(transport.requests, [])

        private = WinnerWatchModule({}, transport=transport, now_fn=lambda: self.now,
                                    log=lambda m: None, resolver=fakes.private_resolver)
        alerts, state = private.check(self.cfg, {})
        self.assertEqual(alerts, [])
        self.assertTrue(state["targets"]["event"]["last_error"].startswith("ssrf_blocked"))
        self.assertEqual(transport.requests, [])

    def test_max_alerts_per_poll_and_overflow_summary(self):
        self.pages[TARGET_URL] = listing_html([
            ("/n/1", "당첨 하나"), ("/n/2", "당첨 둘"), ("/n/3", "당첨 셋"),
        ])
        cfg = {"enabled": True, "max_alerts_per_poll": 1, "notify_on_initial": True,
               "targets": [{"name": "event", "url": TARGET_URL}],
               "allow_hosts": ["example.com"]}
        alerts, state = self.module.check(cfg, {})
        self.assertEqual(len(alerts), 2)
        self.assertIn("당첨 하나", alerts[0].text)
        self.assertIn("신규 2건 더", alerts[1].text)
        self.assertEqual(len(state["seen_keys"]), 3)
        alerts, state = self.module.check(cfg, state)
        self.assertEqual(alerts, [])

    def test_ttl_prunes_old_seen_keys(self):
        state = {"seen_keys": {"event:oldkey": 1.0}}
        alerts, state = self.module.check(self.cfg, state)
        self.assertNotIn("event:oldkey", state["seen_keys"])

    def test_secret_in_title_is_masked(self):
        fake_token = "ghp_" + "Z" * 36
        self.pages[TARGET_URL] = listing_html([("/n/1", f"당첨 안내 {fake_token}")])
        cfg = dict(self.cfg, notify_on_initial=True)
        alerts, state = self.module.check(cfg, {})
        self.assertEqual(len(alerts), 1)
        self.assertNotIn(fake_token, alerts[0].text)
        self.assertIn("ghp_***", alerts[0].text)
        self.assertNotIn(fake_token, json.dumps(state, ensure_ascii=False))

    def test_injected_fetcher(self):
        def fetcher(url, *, headers=None):
            return fakes.json_response(listing_html([("/n/1", "당첨 발표")]), status=200)

        module = WinnerWatchModule({}, now_fn=lambda: self.now, log=lambda m: None,
                                   resolver=fakes.public_resolver, fetcher=fetcher)
        alerts, state = module.check(dict(self.cfg, notify_on_initial=True), {})
        self.assertEqual(len(alerts), 1)

    def test_config_validation(self):
        bad_configs = [
            {"enabled": True, "targets": [{"name": "a", "url": "https://example.com/"}, {"name": "a", "url": "https://example.com/b"}]},
            {"enabled": True, "targets": [{"name": "a"}]},
            {"enabled": True, "keywords": []},
            {"enabled": True, "keywords": [""]},
            {"enabled": True, "max_alerts_per_poll": 0},
            {"enabled": True, "seen_ttl_seconds": 1},
            {"enabled": True, "interval_seconds": 5},
            {"enabled": True, "allow_hosts": "example.com"},
        ]
        for cfg in bad_configs:
            with self.subTest(cfg=cfg):
                with self.assertRaises(ModuleConfigError):
                    self.module.check(cfg, {})

    def test_config_example_block_is_disabled(self):
        example = json.loads((WORKER_DIR / "config.example.json").read_text(encoding="utf-8"))
        block = example["modules"]["winner_watch"]
        self.assertIs(block["enabled"], False)
        loaded = load_module_config(block)
        self.assertEqual(loaded["keywords"], ["당첨", "발표", "선정"])
        self.assertTrue(loaded["targets"])
        self.assertFalse(loaded["notify_on_initial"])


if __name__ == "__main__":
    unittest.main()

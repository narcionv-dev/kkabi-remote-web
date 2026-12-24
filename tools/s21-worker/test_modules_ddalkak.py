"""modules/ddalkak_watcher.py 테스트 — 공식 피드 · 5종 필터 · 만료 제외 · retry-safe seen_ids."""

from __future__ import annotations

import unittest

import fakes
from modules.base import ModuleError
from modules import ddalkak_watcher as dd
from modules.ddalkak_watcher import DdalkakWatcherModule


def make_event(eid="e1", **overrides):
    base = {
        "id": eid,
        "title": f"이벤트 {eid}",
        "host": {"name": "주최자"},
        "endsAt": "2099-01-01",
        "endsAtTime": "18:00",
        "daysLeft": 10,
        "requires": {"login": False, "identityVerification": False, "captcha": False,
                     "snsAccount": False, "appInstall": False},
        "prizes": [{"name": "커피 기프티콘", "winners": 10}],
        "entryType": "survey",
        "channel": "naver_form",
        "eligibility": "누구나",
        "piiFields": ["이름", "전화번호"],
        "page": f"https://ddalkak.work/events/{eid}",
        "oneClick": False,
    }
    base.update(overrides)
    return base


class FeedWorld:
    def __init__(self, events):
        self.events = events
        self.status = 200
        self.headers = {}
        self.calls = 0

    def handler(self, method, url, headers, body, timeout):
        self.calls += 1
        if self.status != 200:
            return fakes.json_response({"error": "x"}, status=self.status, headers=self.headers)
        return fakes.json_response({"name": "ddalkak", "asOf": "2026-12-25",
                                    "count": len(self.events), "events": self.events})


class DdalkakWatcherTests(unittest.TestCase):
    def setUp(self):
        self.now = 1_800_000_000.0  # 2027-01-15 근처
        self.world = FeedWorld([make_event("e1"), make_event("e2")])
        self.transport = fakes.FakeTransport(self.world.handler)
        self.logs = []
        self.module = DdalkakWatcherModule(
            {}, transport=self.transport, now_fn=lambda: self.now,
            log=self.logs.append, resolver=fakes.public_resolver,
        )
        self.cfg = {"enabled": True, "interval_seconds": 1800}

    def test_metadata(self):
        self.assertEqual(self.module.metadata.name, "ddalkak_watcher")
        self.assertTrue(self.module.metadata.enabled_by_default)
        self.assertEqual(self.module.metadata.default_interval_seconds, 1800)
        self.assertTrue(self.module.enabled(self.cfg, {}))
        self.assertFalse(self.module.enabled({"enabled": False}, {}))

    def test_uses_official_url_only(self):
        self.module.check(self.cfg, {})
        self.assertTrue(self.transport.requests[0]["url"].startswith("https://ddalkak.work/events.json"))

    def test_requires_all_five_filters(self):
        keys = [("login", True), ("identityVerification", True), ("captcha", True),
                ("snsAccount", True), ("appInstall", True)]
        for req_key, value in keys:
            with self.subTest(req_key=req_key):
                bad = make_event("bad", requires={
                    "login": False, "identityVerification": False, "captcha": False,
                    "snsAccount": False, "appInstall": False, req_key: value})
                good = make_event("good")
                self.assertFalse(dd.event_matches(bad, dd.load_module_config({}), dd.to_kst_now(self.now)))
                self.assertTrue(dd.event_matches(good, dd.load_module_config({}), dd.to_kst_now(self.now)))

    def test_missing_or_non_bool_requirement_excluded(self):
        cfg = dd.load_module_config({})
        now = dd.to_kst_now(self.now)
        self.assertFalse(dd.event_matches(make_event("x", requires={"login": False}), cfg, now))
        self.assertFalse(dd.event_matches(make_event("x", requires=None), cfg, now))

    def test_expired_excluded(self):
        cfg = dd.load_module_config({})
        now = dd.to_kst_now(self.now)
        self.assertFalse(dd.event_matches(make_event("x", endsAt="2020-01-01"), cfg, now))
        self.assertFalse(dd.event_matches(make_event("x", daysLeft=-1), cfg, now))
        cfg2 = dd.load_module_config({"exclude_expired": False})
        self.assertTrue(dd.event_matches(make_event("x", endsAt="2020-01-01"), cfg2, now))

    def test_only_one_click_and_exclude_hosts(self):
        cfg = dd.load_module_config({"only_one_click": True})
        now = dd.to_kst_now(self.now)
        self.assertFalse(dd.event_matches(make_event("x", oneClick=False), cfg, now))
        self.assertTrue(dd.event_matches(make_event("x", oneClick=True), cfg, now))
        cfg2 = dd.load_module_config({"exclude_hosts": ["주최자"]})
        self.assertFalse(dd.event_matches(make_event("x"), cfg2, now))

    def test_alerts_new_events_and_seen_only_after_sent(self):
        alerts, state = self.module.check(self.cfg, {})
        self.assertEqual(len(alerts), 2)
        self.assertEqual(alerts[0].module, "ddalkak_watcher")
        self.assertIn("새 딸깍 이벤트", alerts[0].text)
        self.assertEqual(state["seen_ids"], {})  # 발송 전에는 기록하지 않는다 (retry-safe)
        # 발송 실패 시 다음 폴링에서 다시 나와야 한다
        alerts_retry, state = self.module.check(self.cfg, state)
        self.assertEqual(len(alerts_retry), 2)
        # 발송 성공 후에만 seen_ids 기록
        self.module.on_alerts_sent(state, alerts_retry)
        self.assertIn("e1", state["seen_ids"])
        alerts_after, state = self.module.check(self.cfg, state)
        self.assertEqual(alerts_after, [])

    def test_only_new_event_alerts(self):
        alerts, state = self.module.check(self.cfg, {})
        self.module.on_alerts_sent(state, alerts)
        self.world.events.append(make_event("e3"))
        alerts2, state = self.module.check(self.cfg, state)
        self.assertEqual([a.meta["event_id"] for a in alerts2], ["e3"])

    def test_sorted_by_deadline(self):
        self.world.events = [make_event("late", endsAt="2099-12-31"),
                             make_event("soon", endsAt="2099-01-02")]
        alerts, _ = self.module.check(self.cfg, {})
        self.assertEqual(alerts[0].meta["event_id"], "soon")

    def test_max_alerts_per_poll(self):
        self.world.events = [make_event(f"e{i}") for i in range(5)]
        alerts, state = self.module.check(dict(self.cfg, max_alerts_per_poll=2), {})
        self.assertEqual(len(alerts), 2)
        self.assertEqual(state["last_summary"]["new"], 5)

    def test_seen_ids_pruned_when_absent_and_ttl_expired(self):
        state = {"seen_ids": {"gone": self.now - 100000, "recent": self.now - 10}}
        alerts, new_state = self.module.check(self.cfg, state)
        self.assertNotIn("gone", new_state["seen_ids"])
        self.assertIn("recent", new_state["seen_ids"])

    def test_fetch_error_raises_module_error(self):
        self.world.status = 500
        self.world.headers = {"retry-after": "0"}
        with self.assertRaises(ModuleError):
            self.module.check(dict(self.cfg, max_retries=0, backoff_base_seconds=0), {})

    def test_ssrf_guard_blocks_non_https_or_foreign_host(self):
        for url in ("http://ddalkak.work/events.json", "https://evil.example.com/events.json"):
            with self.subTest(url=url):
                module = DdalkakWatcherModule({}, transport=fakes.FakeTransport(
                    lambda *a: self.fail("network must not be called")),
                    now_fn=lambda: self.now, resolver=fakes.public_resolver)
                with self.assertRaises(ModuleError):
                    module.check({"url": url, "max_retries": 0}, {})

    def test_ssrf_guard_blocks_private_dns(self):
        module = DdalkakWatcherModule({}, transport=self.transport, now_fn=lambda: self.now,
                                      resolver=fakes.private_resolver)
        with self.assertRaises(ModuleError):
            module.check({"max_retries": 0}, {})

    def test_digest_messages(self):
        messages = self.module.digest(self.cfg)
        self.assertGreaterEqual(len(messages), 1)
        self.assertIn("딸깍 이벤트 요약", messages[0])
        self.assertIn("조건 충족 2건", messages[0])

    def test_format_helpers(self):
        now = dd.to_kst_now(self.now)
        ev = make_event("x")
        text = dd.format_event_alert(ev, now)
        self.assertIn("커피 기프티콘", text)
        self.assertIn("로그인 불필요", text)
        self.assertIn("※ 알림만 보냅니다", text)
        self.assertEqual(dd.requirement_state(ev, "login"), False)
        self.assertTrue(dd.telegram_len("한글") == 2)


if __name__ == "__main__":
    unittest.main()

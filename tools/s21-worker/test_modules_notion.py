"""modules/notion_watcher.py 테스트 — 기본 비활성 · 페이지 수정/새 댓글 감지 · 읽기 전용."""

from __future__ import annotations

import unittest

import fakes
from modules.base import ModuleConfigError
from modules.notion_watcher import NotionWatcherModule

PAGE_ID = "440000b883c88195b102e8a98f441819"
PAGE_ID2 = "440000b8-83c8-8195-b102-e8a98f441819"


def page(edited: str, title: str = "S21 페이지") -> dict:
    return {"id": PAGE_ID, "last_edited_time": edited,
            "properties": {"Name": {"type": "title", "title": [{"plain_text": title}]}}}


def comment(cid: str, text: str, author: str = "까바") -> dict:
    return {"id": cid, "rich_text": [{"plain_text": text}], "created_by": {"name": author}}


class NotionWorld:
    def __init__(self):
        self.page = page("2026-12-25T00:00:00.000Z")
        self.comments = []
        self.requests = []

    def handler(self, method, url, headers, body, timeout):
        self.requests.append({"method": method, "url": url, "headers": headers})
        if "/v1/pages/" in url:
            return fakes.json_response(self.page)
        if "/v1/comments" in url:
            return fakes.json_response({"results": self.comments, "has_more": False})
        return fakes.json_response({"message": "not found"}, status=404)


class NotionWatcherTests(unittest.TestCase):
    def setUp(self):
        self.now = 1_800_000_000.0
        self.world = NotionWorld()
        self.transport = fakes.FakeTransport(self.world.handler)
        self.env = {"NOTION_TOKEN": "secret_abcdefghijklmnopqrstuvwxyz"}
        self.module = NotionWatcherModule(self.env, transport=self.transport,
                                          now_fn=lambda: self.now, log=lambda m: None)
        self.cfg = {"enabled": True, "page_ids": [PAGE_ID]}

    def test_disabled_by_default(self):
        self.assertFalse(self.module.metadata.enabled_by_default)
        self.assertFalse(self.module.enabled({"page_ids": [PAGE_ID]}, self.env))
        self.assertFalse(self.module.enabled({"enabled": True, "page_ids": [PAGE_ID]}, {}))
        self.assertFalse(self.module.enabled({"enabled": True, "page_ids": []}, self.env))
        self.assertFalse(self.module.enabled({"enabled": True, "page_ids": ["bad-id"]}, self.env))
        self.assertTrue(self.module.enabled(self.cfg, self.env))

    def test_metadata(self):
        self.assertEqual(self.module.metadata.name, "notion_watcher")
        self.assertEqual(self.module.metadata.default_interval_seconds, 300)

    def test_baseline_then_page_edit_alert(self):
        alerts, state = self.module.check(self.cfg, {})
        self.assertEqual(alerts, [])
        self.assertEqual(state["pages"][PAGE_ID]["last_edited_time"], "2026-12-25T00:00:00.000Z")
        self.world.page = page("2026-12-25T01:00:00.000Z", title="수정된 제목")
        alerts, state = self.module.check(self.cfg, state)
        self.assertEqual(len(alerts), 1)
        self.assertIn("Notion 페이지 수정됨", alerts[0].text)
        self.assertIn("수정된 제목", alerts[0].text)
        self.module.on_alerts_sent(state, alerts)
        alerts2, state = self.module.check(self.cfg, state)
        self.assertEqual(alerts2, [])

    def test_new_comment_alert_and_seen_after_sent(self):
        _, state = self.module.check(self.cfg, {})
        self.world.comments = [comment("c1", "새 댓글입니다")]
        alerts, state = self.module.check(self.cfg, state)
        self.assertEqual(len(alerts), 1)
        self.assertIn("Notion 새 댓글", alerts[0].text)
        self.assertIn("새 댓글입니다", alerts[0].text)
        self.assertIn("까바", alerts[0].text)
        # 발송 전에는 seen 아님
        alerts_retry, state = self.module.check(self.cfg, state)
        self.assertEqual(len(alerts_retry), 1)
        self.module.on_alerts_sent(state, alerts_retry)
        alerts_after, state = self.module.check(self.cfg, state)
        self.assertEqual(alerts_after, [])

    def test_read_only_requests_and_uuid_with_hyphens(self):
        cfg = {"enabled": True, "page_ids": [PAGE_ID2]}
        self.module.check(cfg, {})
        for req in self.world.requests:
            self.assertEqual(req["method"], "GET")
            self.assertTrue(req["url"].startswith("https://api.notion.com/v1/"))
            self.assertEqual(req["headers"].get("Notion-Version"), "2022-06-28")

    def test_missing_token_raises(self):
        module = NotionWatcherModule({}, transport=self.transport)
        with self.assertRaises(ModuleConfigError):
            module.check(self.cfg, {})

    def test_api_error_isolated_per_page(self):
        class FailFirst(NotionWorld):
            def handler(self, method, url, headers, body, timeout):
                if PAGE_ID in url:
                    return fakes.json_response({"message": "unauthorized"}, status=401)
                return fakes.json_response(page("2026-12-25T00:00:00.000Z"))
        module = NotionWatcherModule(self.env, transport=fakes.FakeTransport(FailFirst().handler),
                                     now_fn=lambda: self.now)
        alerts, state = module.check({"enabled": True, "page_ids": [PAGE_ID, PAGE_ID2]}, {})
        self.assertEqual(alerts, [])
        self.assertEqual(state["last_summary"]["errors"], 1)

    def test_token_not_in_error_log(self):
        logs = []
        class Unauthorized(NotionWorld):
            def handler(self, method, url, headers, body, timeout):
                return fakes.json_response({"message": "bad token secret_abcdefghijklmnopqrstuvwxyz"}, status=401)
        module = NotionWatcherModule(self.env, transport=fakes.FakeTransport(Unauthorized().handler),
                                     now_fn=lambda: self.now, log=logs.append)
        module.check(self.cfg, {})
        joined = "\n".join(logs)
        self.assertNotIn("secret_abcdefghijklmnopqrstuvwxyz", joined)


if __name__ == "__main__":
    unittest.main()

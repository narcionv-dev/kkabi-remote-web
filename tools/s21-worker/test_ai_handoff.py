"""ai_handoff.py 테스트 — 기본 비활성 · [S21일꾼] 접두어 · idempotency · 쿨다운 · mock 호출."""

from __future__ import annotations

import unittest

import fakes
from ai_handoff import HANDOFF_PREFIX, HandoffPoster

PAGE_ID = "440000b883c88195b102e8a98f441819"
NOTION_TOKEN = "secret_notiontoken0123456789abcdef"
GITHUB_TOKEN = "ghp_githubtoken0123456789abcdef"


class HandoffTests(unittest.TestCase):
    def setUp(self):
        self.now = 1_800_000_000.0
        self.requests = []
        self.status = 200

        def handler(method, url, headers, body, timeout):
            self.requests.append({"method": method, "url": url, "headers": headers, "body": body})
            return fakes.json_response({"ok": True}, status=self.status)

        self.transport = fakes.FakeTransport(handler)
        self.config = {"handoff": {"enabled": True, "notion_page_id": PAGE_ID,
                                   "github_repo": "narcionv-dev/kkabi-remote-web",
                                   "github_issue_number": 42, "cooldown_seconds": 60}}
        self.env = {"HANDOFF_ENABLED": "true", "NOTION_TOKEN": NOTION_TOKEN,
                    "GITHUB_TOKEN": GITHUB_TOKEN}

    def build(self, env=None, config=None):
        return HandoffPoster(env if env is not None else self.env,
                             config if config is not None else self.config,
                             transport=self.transport, now_fn=lambda: self.now,
                             log=lambda m: None)

    def test_disabled_by_default(self):
        poster = self.build(env={"NOTION_TOKEN": NOTION_TOKEN, "GITHUB_TOKEN": GITHUB_TOKEN})
        self.assertFalse(poster.enabled())
        result, state = poster.post({}, "테스트")
        self.assertEqual(result.status, "disabled")
        self.assertEqual(self.requests, [])

    def test_disabled_when_targets_or_tokens_missing(self):
        poster = self.build(env={"HANDOFF_ENABLED": "true"})
        self.assertFalse(poster.enabled())
        result, _ = poster.post({}, "테스트")
        self.assertEqual(result.status, "disabled")
        self.assertEqual(self.requests, [])
        # 대상은 있지만 토큰이 없으면 비활성
        poster2 = self.build(env={"HANDOFF_ENABLED": "true"},
                             config={"handoff": {"notion_page_id": PAGE_ID, "enabled": True}})
        self.assertFalse(poster2.enabled())

    def test_config_enabled_false_hard_disables(self):
        poster = self.build(config={"handoff": {"enabled": False, "notion_page_id": PAGE_ID}})
        self.assertFalse(poster.enabled())

    def test_posts_to_notion_and_github_with_prefix(self):
        poster = self.build()
        result, state = poster.post({}, "새 작업 배정", idempotency_key="k1")
        self.assertEqual(result.status, "sent", result.message)
        self.assertEqual(len(self.requests), 2)
        notion = [r for r in self.requests if "api.notion.com" in r["url"]][0]
        github = [r for r in self.requests if "api.github.com" in r["url"]][0]
        self.assertEqual(notion["method"], "POST")
        self.assertEqual(notion["url"], "https://api.notion.com/v1/comments")
        self.assertEqual(notion["headers"]["Authorization"], f"Bearer {NOTION_TOKEN}")
        self.assertEqual(notion["body"]["parent"], {"page_id": PAGE_ID})
        content = notion["body"]["rich_text"][0]["text"]["content"]
        self.assertTrue(content.startswith(HANDOFF_PREFIX))
        self.assertIn("새 작업 배정", content)
        self.assertEqual(github["url"],
                         "https://api.github.com/repos/narcionv-dev/kkabi-remote-web/issues/42/comments")
        self.assertEqual(github["headers"]["Authorization"], f"Bearer {GITHUB_TOKEN}")
        self.assertTrue(github["body"]["body"].startswith(HANDOFF_PREFIX))
        self.assertIn("k1", state["handoff"]["sent_keys"])

    def test_existing_prefix_not_doubled(self):
        poster = self.build(env={"HANDOFF_ENABLED": "true", "NOTION_TOKEN": NOTION_TOKEN},
                            config={"handoff": {"notion_page_id": PAGE_ID}})
        poster.post({}, f"{HANDOFF_PREFIX} 이미 붙음")
        content = self.requests[0]["body"]["rich_text"][0]["text"]["content"]
        self.assertEqual(content.count(HANDOFF_PREFIX), 1)

    def test_idempotency_key_prevents_duplicate(self):
        poster = self.build(env={"HANDOFF_ENABLED": "true", "NOTION_TOKEN": NOTION_TOKEN},
                            config={"handoff": {"notion_page_id": PAGE_ID}})
        result1, state = poster.post({}, "첫 번째", idempotency_key="same-key")
        self.assertEqual(result1.status, "sent")
        self.now += 3600  # 쿨다운 지나도 idempotency 는 유지
        result2, state = poster.post(state, "첫 번째", idempotency_key="same-key")
        self.assertEqual(result2.status, "duplicate")
        self.assertEqual(len(self.requests), 1)

    def test_rate_limit_cooldown(self):
        poster = self.build(env={"HANDOFF_ENABLED": "true", "NOTION_TOKEN": NOTION_TOKEN},
                            config={"handoff": {"notion_page_id": PAGE_ID, "cooldown_seconds": 60}})
        result1, state = poster.post({}, "첫 게시", idempotency_key="a")
        self.assertEqual(result1.status, "sent")
        self.now += 30
        result2, state = poster.post(state, "둘째 게시", idempotency_key="b")
        self.assertEqual(result2.status, "cooldown")
        self.assertEqual(len(self.requests), 1)
        self.now += 31
        result3, state = poster.post(state, "둘째 게시", idempotency_key="b")
        self.assertEqual(result3.status, "sent")
        self.assertEqual(len(self.requests), 2)

    def test_error_response_not_recorded(self):
        self.status = 500
        poster = self.build(env={"HANDOFF_ENABLED": "true", "NOTION_TOKEN": NOTION_TOKEN},
                            config={"handoff": {"notion_page_id": PAGE_ID}})
        result, state = poster.post({}, "실패 테스트", idempotency_key="err")
        self.assertEqual(result.status, "error")
        self.assertNotIn("err", state["handoff"]["sent_keys"])
        self.assertIsNone(state["handoff"].get("last_post_at"))

    def test_partial_failure(self):
        def handler(method, url, headers, body, timeout):
            self.requests.append(url)
            if "api.github.com" in url:
                return fakes.json_response({"message": "bad"}, status=403)
            return fakes.json_response({"ok": True})
        poster = HandoffPoster(self.env, self.config, transport=fakes.FakeTransport(handler),
                               now_fn=lambda: self.now)
        result, state = poster.post({}, "부분 실패", idempotency_key="p1")
        self.assertEqual(result.status, "partial")
        self.assertEqual(len(result.posted), 1)
        self.assertEqual(len(result.failed), 1)

    def test_text_redacts_secrets(self):
        poster = self.build(env={"HANDOFF_ENABLED": "true", "NOTION_TOKEN": NOTION_TOKEN},
                            config={"handoff": {"notion_page_id": PAGE_ID}})
        poster.post({}, f"토큰 노출 {NOTION_TOKEN}")
        content = self.requests[0]["body"]["rich_text"][0]["text"]["content"]
        self.assertNotIn(NOTION_TOKEN, content)
        self.assertIn("***", content)

    def test_empty_text_invalid(self):
        poster = self.build()
        result, _ = poster.post({}, "   ")
        self.assertEqual(result.status, "invalid")
        self.assertEqual(self.requests, [])


if __name__ == "__main__":
    unittest.main()

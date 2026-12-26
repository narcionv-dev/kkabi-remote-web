"""Mini Coder 신규 외부 URL 화이트리스트 테스트 — 허용 도메인 밖 http(s) URL 추가 시 Draft PR 중단."""

from __future__ import annotations

import copy
import json
import unittest

from modules.mini_coder import DEFAULT_ALLOWED_URL_HOSTS, host_is_allowed, scan_added_lines_for_urls
from test_mini_coder_diff_security import (
    DiffSecurityTestBase, FakeLLM,
)


class ExternalUrlTests(DiffSecurityTestBase):
    def plan_url(self, url):
        return json.dumps({"summary": "링크 추가", "edits": [
            {"path": "app.py", "search": "hello", "replace": f"see {url}"}]}, ensure_ascii=False)

    def test_unknown_external_https_url_blocks(self):
        self.llm.response = self.plan_url("https://evil.example.com/steal")
        coder = self.build()
        out = coder.handle_command("demo 링크 추가")
        lines = out.splitlines()
        self.assertEqual(lines[0], "SECURITY BLOCK")
        self.assertIn("Unknown external URL detected", lines[1])
        self.assertIn("evil.example.com", lines[1])
        self.assertEqual(lines[2], "PR creation cancelled.")
        self.assertEqual(self.github.calls, [])
        self.assertNotIn("commit", self.runner.subcommands())
        self.assertNotIn("push", self.runner.subcommands())
        self.assertEqual((self.work / "app.py").read_text(encoding="utf-8"), "print('hello')\n")

    def test_unknown_external_http_url_blocks(self):
        self.llm.response = self.plan_url("http://plain.example.org/x")
        coder = self.build()
        out = coder.handle_command("demo 링크 추가")
        self.assertEqual(out.splitlines()[0], "SECURITY BLOCK")
        self.assertIn("plain.example.org", out.splitlines()[1])

    def reset_world(self):
        (self.work / "app.py").write_text("print('hello')\n", encoding="utf-8")
        self.state = {"daily_count": {"date": None, "count": 0}, "last_task": None}
        self.runner = type(self.runner)()
        self.github = type(self.github)()

    def test_whitelisted_domain_is_allowed(self):
        for url in ("https://github.com/narcionv-dev/kkabi-remote-web",
                    "https://raw.githubusercontent.com/x/y",
                    "https://narcion-spec.github.io/option-pro/"):
            with self.subTest(url=url):
                self.reset_world()
                self.llm = FakeLLM(response=self.plan_url(url))
                coder = self.build()
                out = coder.handle_command("demo 링크 추가")
                self.assertIn("✅ 미니 코더 완료", out)

    def test_custom_allowed_url_hosts_config(self):
        cfg = copy.deepcopy(self.config)
        cfg["mini_coder"]["allowed_url_hosts"] = ["docs.example.com"]
        self.config = cfg
        self.llm.response = self.plan_url("https://docs.example.com/guide")
        coder = self.build()
        out = coder.handle_command("demo 링크 추가")
        self.assertIn("✅ 미니 코더 완료", out)
        # 기본 허용 도메인 github.com 도 이제는 차단
        self.reset_world()
        self.llm = FakeLLM(response=self.plan_url("https://github.com/a/b"))
        coder2 = self.build()
        out2 = coder2.handle_command("demo 링크 추가")
        self.assertEqual(out2.splitlines()[0], "SECURITY BLOCK")

    def test_relative_and_mailto_links_not_flagged(self):
        replace = "see /contact/ and mailto:a@b.com and #anchor"
        self.llm.response = json.dumps({"summary": "링크", "edits": [
            {"path": "app.py", "search": "hello", "replace": replace}]}, ensure_ascii=False)
        coder = self.build()
        out = coder.handle_command("demo 링크")
        self.assertIn("✅ 미니 코더 완료", out)

    def test_uppercase_scheme_external_url_blocks(self):
        self.llm.response = self.plan_url("HTTPS://evil.example.com/x")
        coder = self.build()
        out = coder.handle_command("demo 링크 추가")
        lines = out.splitlines()
        self.assertEqual(lines[0], "SECURITY BLOCK")
        self.assertIn("Unknown external URL detected", lines[1])
        self.assertIn("evil.example.com", lines[1])
        self.assertEqual(lines[2], "PR creation cancelled.")
        self.assertEqual(self.github.calls, [])
        self.assertNotIn("commit", self.runner.subcommands())
        self.assertNotIn("push", self.runner.subcommands())
        self.assertEqual((self.work / "app.py").read_text(encoding="utf-8"), "print('hello')\n")

    def test_scan_helpers(self):
        blocked = scan_added_lines_for_urls(
            ["x = 'https://evil.example.com/a'", "y = 'https://github.com/ok'"],
            list(DEFAULT_ALLOWED_URL_HOSTS))
        self.assertEqual(blocked, ["evil.example.com"])
        self.assertTrue(host_is_allowed("api.github.com", ["github.com"]))
        self.assertTrue(host_is_allowed("sub.narcion-spec.github.io", ["narcion-spec.github.io"]))
        self.assertFalse(host_is_allowed("notgithub.com", ["github.com"]))
        self.assertTrue(host_is_allowed("x.y.com", ["*.y.com"]))
        # URL 패턴은 대소문자 구분 없이 스킴을 잡는다(HTTPS:// 우회 차단)
        self.assertEqual(scan_added_lines_for_urls(
            ["x = 'HTTPS://evil.example.com/x'", "y = 'HtTp://mixed.example.org/y'",
             "z = 'HTTPS://github.com/ok'"],
            list(DEFAULT_ALLOWED_URL_HOSTS)), ["evil.example.com", "mixed.example.org"])


if __name__ == "__main__":
    unittest.main()

"""LLM 반복 질문 캐시 테스트 — TTL · 민감 프롬프트 비캐시 · 상한 · 비활성 · legacy 경로 비캐시."""

from __future__ import annotations

import unittest

import fakes
from llm_client import LLMClient, is_sensitive_prompt, load_llm_config, compact_prompt
from security import SecretRedactor

API_KEY = "sk-testsecretkey0123456789abcdef"


class CacheTests(unittest.TestCase):
    def setUp(self):
        self.clock = {"t": 1_800_000_000.0}
        self.calls = []

        def handler(method, url, headers, body, timeout):
            self.calls.append(body)
            content = f"답{len(self.calls)}"
            return fakes.json_response({"choices": [{"message": {"content": content}}]})

        cfg = load_llm_config({"LLM_API_KEY": API_KEY})
        self.client = LLMClient(cfg, transport=fakes.FakeTransport(handler),
                                resolver=fakes.public_resolver,
                                cache={"enabled": True, "ttl_seconds": 900, "max_entries": 10},
                                clock=lambda: self.clock["t"])

    def test_repeated_question_hits_cache_within_ttl(self):
        a = self.client.complete_with_task("ask", "오늘 날씨 어때?")
        b = self.client.complete_with_task("ask", "오늘 날씨 어때?")
        self.assertEqual(a, b)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.client.cache_hits, 1)
        self.assertTrue(self.client.last_usage["cached"])

    def test_different_question_or_task_is_not_cached_together(self):
        self.client.complete_with_task("ask", "질문 A")
        self.client.complete_with_task("ask", "질문 B")
        self.assertEqual(len(self.calls), 2)
        self.client.complete_with_task("coding", "질문 A")
        self.assertEqual(len(self.calls), 3)
        self.assertEqual(self.client.cache_hits, 0)

    def test_cache_expires_after_ttl(self):
        self.client.complete_with_task("ask", "같은 질문")
        self.clock["t"] += 899
        self.client.complete_with_task("ask", "같은 질문")
        self.assertEqual(len(self.calls), 1)
        self.clock["t"] += 2  # TTL 900 초과
        self.client.complete_with_task("ask", "같은 질문")
        self.assertEqual(len(self.calls), 2)

    def test_sensitive_prompt_never_cached(self):
        self.client.complete_with_task("ask", "password=hunter2 이거 뭐야?")
        self.client.complete_with_task("ask", "password=hunter2 이거 뭐야?")
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(self.client.cache_hits, 0)
        # 실제 API 키가 들어간 프롬프트도 비캐시
        self.client.complete_with_task("ask", f"키 {API_KEY} 쓸 수 있어?")
        self.client.complete_with_task("ask", f"키 {API_KEY} 쓸 수 있어?")
        self.assertEqual(len(self.calls), 4)

    def test_is_sensitive_prompt_helper(self):
        red = SecretRedactor([API_KEY])
        self.assertTrue(is_sensitive_prompt("bearer xyz", red))
        self.assertTrue(is_sensitive_prompt("내 키는 sk-abcdefghijklmnop1234", red))
        self.assertTrue(is_sensitive_prompt(f"키 {API_KEY}", red))
        self.assertFalse(is_sensitive_prompt("오늘 날씨 어때?", red))
        self.assertFalse(is_sensitive_prompt("", red))

    def test_max_entries_evicts_oldest(self):
        self.client.cache_settings["max_entries"] = 2
        for q in ("q1", "q2", "q3"):
            self.clock["t"] += 1
            self.client.complete_with_task("ask", q)
        self.assertEqual(len(self.calls), 3)
        self.assertEqual(len(self.client._cache), 2)
        self.client.complete_with_task("ask", "q1")  # 가장 오래된 항목은 제거됨
        self.assertEqual(len(self.calls), 4)

    def test_cache_disabled(self):
        cfg = load_llm_config({"LLM_API_KEY": API_KEY})

        def handler(method, url, headers, body, timeout):
            self.calls.append(body)
            return fakes.json_response({"choices": [{"message": {"content": "답"}}]})

        client = LLMClient(cfg, transport=fakes.FakeTransport(handler),
                           resolver=fakes.public_resolver,
                           cache={"enabled": False, "ttl_seconds": 900, "max_entries": 10},
                           clock=lambda: self.clock["t"])
        client.complete_with_task("ask", "q")
        client.complete_with_task("ask", "q")
        self.assertEqual(len(self.calls), 1 + 1)  # 누적: 앞선 테스트 없이 2회 모두 호출

    def test_legacy_complete_path_is_never_cached(self):
        self.client.complete("p")
        self.client.complete("p")
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(self.client.cache_hits, 0)

    def test_clear_cache(self):
        self.client.complete_with_task("ask", "q")
        self.client.clear_cache()
        self.client.complete_with_task("ask", "q")
        self.assertEqual(len(self.calls), 2)

    def test_whitespace_only_prompt_compaction_still_cached(self):
        # 앞뒤 공백·빈 줄만 다른 같은 질문은 같은 캐시 키로
        self.client.complete_with_task("ask", "질문   \n\n\n\n끝  ")
        self.client.complete_with_task("ask", "질문\n\n끝")
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(compact_prompt("질문   \n\n\n\n끝  "), "질문\n\n끝")


if __name__ == "__main__":
    unittest.main()

"""LLM Token Saver budget 테스트 — ask/coding 입·출력 한도 · context 정리 · 기존 complete() 호환."""

from __future__ import annotations

import unittest

import fakes
from llm_client import (
    DEFAULT_CACHE_MAX_ENTRIES, DEFAULT_CACHE_TTL_SECONDS, TASK_BUDGETS, LLMClient,
    compact_prompt, load_llm_config, normalize_budgets,
)
from worker import Worker

API_KEY = "sk-testsecretkey0123456789abcdef"


def make_client(budgets=None, cache=None, transport=None):
    cfg = load_llm_config({"LLM_API_KEY": API_KEY})
    transport = transport or fakes.FakeTransport(lambda *a: fakes.json_response(
        {"choices": [{"message": {"content": "답"}}]}))
    client = LLMClient(cfg, transport=transport, resolver=fakes.public_resolver,
                       budgets=budgets, cache=cache)
    return client, transport


class TokenBudgetTests(unittest.TestCase):
    def test_default_task_budgets(self):
        self.assertEqual(TASK_BUDGETS["ask"], {"max_input_chars": 6000, "max_output_tokens": 300})
        self.assertEqual(TASK_BUDGETS["coding"], {"max_input_chars": 12000, "max_output_tokens": 1500})
        self.assertEqual(DEFAULT_CACHE_TTL_SECONDS, 900)
        self.assertEqual(DEFAULT_CACHE_MAX_ENTRIES, 200)

    def test_ask_budget_truncates_input_and_output_tokens(self):
        client, transport = make_client()
        long_prompt = "질문 " + ("가" * 7000)
        client.complete_with_task("ask", long_prompt, system="시스템")
        body = transport.requests[0]["body"]
        content = body["messages"][-1]["content"]
        self.assertEqual(len(content), 6000)
        self.assertEqual(body["max_tokens"], 300)
        self.assertEqual(client.last_usage["task"], "ask")
        self.assertEqual(client.last_usage["input_chars"], 6000)
        self.assertEqual(client.last_usage["max_output_tokens"], 300)

    def test_coding_budget_truncates_input_and_output_tokens(self):
        client, transport = make_client()
        long_prompt = "코드 " + ("x" * 13000)
        client.complete_with_task("coding", long_prompt, system="시스템")
        body = transport.requests[0]["body"]
        content = body["messages"][-1]["content"]
        self.assertEqual(len(content), 12000)
        self.assertEqual(body["max_tokens"], 1500)

    def test_unknown_task_falls_back_to_smallest_ask_budget(self):
        client, transport = make_client()
        client.complete_with_task("something", "q" * 7000)
        body = transport.requests[0]["body"]
        self.assertEqual(len(body["messages"][-1]["content"]), 6000)
        self.assertEqual(body["max_tokens"], 300)

    def test_normalize_budgets_clamps_and_falls_back(self):
        budgets = normalize_budgets({"ask": {"max_input_chars": 10, "max_output_tokens": 99999},
                                     "coding": {"max_input_chars": "bad"}})
        self.assertEqual(budgets["ask"]["max_input_chars"], 100)
        self.assertEqual(budgets["ask"]["max_output_tokens"], 2048)
        self.assertEqual(budgets["coding"]["max_input_chars"], 12000)
        self.assertEqual(normalize_budgets("nope"), {k: dict(v) for k, v in TASK_BUDGETS.items()})

    def test_custom_budget_applied(self):
        client, transport = make_client(
            budgets={"ask": {"max_input_chars": 200, "max_output_tokens": 50}})
        client.complete_with_task("ask", "q" * 500)
        body = transport.requests[0]["body"]
        self.assertEqual(len(body["messages"][-1]["content"]), 200)
        self.assertEqual(body["max_tokens"], 50)

    def test_compact_prompt_removes_trailing_spaces_and_blank_runs(self):
        text = "line1   \n\n\n\nline2\t\nline2\nline3  "
        out = compact_prompt(text)
        self.assertEqual(out, "line1\n\nline2\nline2\nline3")
        self.assertEqual(compact_prompt(text, dedupe_lines=True), "line1\n\nline2\nline3")
        self.assertEqual(compact_prompt("  "), "")

    def test_legacy_complete_keeps_config_max_tokens(self):
        client, transport = make_client()
        client.complete("질문", system="시스템")
        self.assertEqual(transport.requests[0]["body"]["max_tokens"], 512)
        client.complete("질문", max_tokens=100)
        self.assertEqual(transport.requests[1]["body"]["max_tokens"], 100)

    def test_worker_ask_uses_ask_budget_from_config(self):
        reqs = []

        def handler(method, url, headers, body, timeout):
            reqs.append({"url": url, "body": body})
            if url.endswith("/chat/completions"):
                return fakes.json_response({"choices": [{"message": {"content": "답변"}}]})
            return fakes.json_response({"ok": True, "result": []})

        config = {
            "poll_slice_seconds": 1, "modules": {},
            "commands": {"enabled": False}, "telegram_commands": {"enabled": False},
            "auto_update": {"enabled": False}, "remote_config": {"enabled": False},
            "llm": {"budgets": {"ask": {"max_input_chars": 500, "max_output_tokens": 120}},
                    "cache": {"enabled": True, "ttl_seconds": 900, "max_entries": 50}},
        }
        env = {"LLM_API_KEY": API_KEY}
        w = Worker(config, env, __import__("pathlib").Path("."), modules={},
                   transport=fakes.FakeTransport(handler), now_fn=lambda: 1_800_000_000.0,
                   resolver=fakes.public_resolver, log=lambda m: None)
        ok, answer = w.ask_llm("질" * 1000)
        self.assertTrue(ok)
        self.assertEqual(answer, "답변")
        llm_call = [r for r in reqs if r["url"].endswith("/chat/completions")][0]
        self.assertLessEqual(len(llm_call["body"]["messages"][-1]["content"]), 500)
        self.assertEqual(llm_call["body"]["max_tokens"], 120)
        # Worker DEFAULT_CONFIG 기본값도 존재
        from worker import DEFAULT_CONFIG
        self.assertEqual(DEFAULT_CONFIG["llm"]["budgets"]["ask"]["max_input_chars"], 6000)
        self.assertEqual(DEFAULT_CONFIG["llm"]["budgets"]["ask"]["max_output_tokens"], 300)
        self.assertEqual(DEFAULT_CONFIG["llm"]["budgets"]["coding"]["max_output_tokens"], 1500)
        self.assertEqual(DEFAULT_CONFIG["llm"]["cache"]["ttl_seconds"], 900)


if __name__ == "__main__":
    unittest.main()

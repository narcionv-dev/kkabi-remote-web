"""mini_coder 상한 상향 + Groq 무료 폴백(1차) 테스트 — 전부 목(mock) 기반, 외부 네트워크 없음."""

from __future__ import annotations

import json
import unittest

import fakes
from llm_client import (
    GROQ_DEFAULT_BASE, GROQ_DEFAULT_MODEL, LLMClient, LLMDisabled, LLMError, TASK_BUDGETS,
    load_llm_config, normalize_fallback_settings,
)
from modules.mini_coder import (
    DEFAULT_MAX_CHANGED_FILES, DEFAULT_MAX_CHANGED_LINES, DEFAULT_MINI_CODER_CONFIG,
    build_settings, parse_llm_plan,
)
from test_mini_coder import FakeLLM, MiniCoderTestBase
from worker import DEFAULT_CONFIG

API_KEY = "sk-testsecretkey0123456789abcdef"
GROQ_KEY = "gsk_testgroqkey0123456789abcdefghij"


def groq_ok(text="{\"summary\": \"ok\"}", status=200):
    return fakes.json_response({"choices": [{"message": {"content": text}}]}, status=status)


def openai_ok(text="primary answer"):
    return fakes.json_response({"choices": [{"message": {"content": text}}]})


def make_client(handler, *, fallback_enabled=True, groq_key=GROQ_KEY,
                primary_key=API_KEY, env_extra=None):
    env = {}
    if primary_key:
        env["LLM_API_KEY"] = primary_key
    if groq_key:
        env["GROQ_API_KEY"] = groq_key
    env.update(env_extra or {})
    cfg = load_llm_config(env)
    transport = fakes.FakeTransport(handler)
    logs = []
    fallback = {"groq": {"enabled": True}} if fallback_enabled else None
    client = LLMClient(cfg, transport=transport, resolver=fakes.public_resolver,
                       log=logs.append, fallback=fallback)
    return client, transport, logs


class RaisedLimitDefaultsTests(unittest.TestCase):
    def test_new_defaults(self):
        self.assertEqual(DEFAULT_MINI_CODER_CONFIG["max_files"], 5)
        self.assertEqual(DEFAULT_MAX_CHANGED_LINES, 600)
        self.assertEqual(DEFAULT_MINI_CODER_CONFIG["max_changed_lines"], 600)
        self.assertEqual(DEFAULT_MINI_CODER_CONFIG["max_changed_files"], DEFAULT_MAX_CHANGED_FILES)
        self.assertEqual(DEFAULT_MINI_CODER_CONFIG["max_changed_files"], 5)
        self.assertEqual(DEFAULT_MINI_CODER_CONFIG["timeout_seconds"], 120)
        self.assertEqual(DEFAULT_MINI_CODER_CONFIG["max_tasks_per_day"], 20)
        self.assertEqual(TASK_BUDGETS["coding"]["max_output_tokens"], 1500)

    def test_worker_defaults_match(self):
        self.assertEqual(DEFAULT_CONFIG["mini_coder"]["max_files"], 5)
        self.assertEqual(DEFAULT_CONFIG["mini_coder"]["max_changed_lines"], 600)
        self.assertEqual(DEFAULT_CONFIG["mini_coder"]["max_changed_files"], 5)
        self.assertEqual(DEFAULT_CONFIG["llm"]["budgets"]["coding"]["max_output_tokens"], 1500)
        self.assertIs(DEFAULT_CONFIG["llm"]["fallback"]["groq"]["enabled"], False)

    def test_build_settings_defaults(self):
        settings = build_settings({})
        self.assertEqual(settings["max_files"], 5)
        self.assertEqual(settings["max_changed_lines"], 600)
        self.assertEqual(settings["max_changed_files"], 5)

    def test_parse_llm_plan_allows_five_files(self):
        edits = [{"path": f"f{i}.txt", "search": "a", "replace": "b"} for i in range(5)]
        plan = parse_llm_plan(json.dumps({"summary": "s", "edits": edits}),
                              max_files=5, max_patch_bytes=16384)
        self.assertEqual(len(plan.edits), 5)


class GroqFallbackClientTests(unittest.TestCase):
    def test_fallback_disabled_without_groq_key(self):
        cli, transport, _ = make_client(
            lambda *a: fakes.json_response({"error": {"message": "rate"}}, status=429),
            groq_key="")
        self.assertFalse(cli.fallback_available)
        with self.assertRaises(LLMError) as ctx:
            cli.complete("hi")
        self.assertIn("429", str(ctx.exception))
        self.assertEqual(len(transport.requests), 1)

    def test_fallback_disabled_by_default_even_with_key(self):
        cli, transport, _ = make_client(
            lambda *a: fakes.json_response({"error": {"message": "rate"}}, status=429),
            fallback_enabled=False)
        self.assertFalse(cli.fallback_available)
        with self.assertRaises(LLMError):
            cli.complete("hi")
        self.assertEqual(len(transport.requests), 1)
        self.assertEqual(normalize_fallback_settings(None), {"groq": {"enabled": False}})
        self.assertEqual(normalize_fallback_settings({"groq": {"enabled": "true"}}),
                         {"groq": {"enabled": False}})

    def test_429_falls_back_to_groq_once(self):
        def handler(method, url, headers, body, timeout):
            if url.startswith(GROQ_DEFAULT_BASE):
                return groq_ok("groq answer")
            return fakes.json_response({"error": {"message": "rate limited"}}, status=429)

        cli, transport, _ = make_client(handler)
        self.assertTrue(cli.fallback_available)
        answer = cli.complete_with_task("coding", "코드 " + ("x" * 50), system="시스템")
        self.assertEqual(answer, "groq answer")
        self.assertEqual(len(transport.requests), 2)
        groq_req = transport.requests[1]
        self.assertEqual(groq_req["method"], "POST")
        self.assertEqual(groq_req["url"], GROQ_DEFAULT_BASE + "/chat/completions")
        self.assertEqual(groq_req["headers"]["Authorization"], f"Bearer {GROQ_KEY}")
        self.assertNotIn(GROQ_KEY, groq_req["url"])
        self.assertEqual(groq_req["body"]["model"], GROQ_DEFAULT_MODEL)
        self.assertEqual(groq_req["body"]["max_tokens"], 1500)
        self.assertEqual(groq_req["body"]["messages"][0], {"role": "system", "content": "시스템"})
        self.assertEqual(cli.last_usage["max_output_tokens"], 1500)
        self.assertEqual(cli.last_usage["task"], "coding")

    def test_5xx_falls_back_to_groq(self):
        def handler(method, url, headers, body, timeout):
            if url.startswith(GROQ_DEFAULT_BASE):
                return groq_ok("groq 5xx fallback")
            return fakes.json_response({"error": {"message": "boom"}}, status=503)

        cli, transport, _ = make_client(handler)
        self.assertEqual(cli.complete("hi"), "groq 5xx fallback")
        self.assertEqual(len(transport.requests), 2)

    def test_network_and_timeout_errors_fall_back(self):
        for exc in (OSError("connection reset"), TimeoutError("timed out")):
            with self.subTest(exc=type(exc).__name__):
                def handler(method, url, headers, body, timeout, _exc=exc):
                    if url.startswith(GROQ_DEFAULT_BASE):
                        return groq_ok("groq net fallback")
                    raise _exc

                cli, transport, _ = make_client(handler)
                self.assertEqual(cli.complete("hi"), "groq net fallback")
                self.assertEqual(len(transport.requests), 2)

    def test_invalid_json_response_falls_back(self):
        def handler(method, url, headers, body, timeout):
            if url.startswith(GROQ_DEFAULT_BASE):
                return groq_ok("groq invalid-json fallback")
            return fakes.json_response(b"<html>not json</html>", status=200)

        cli, transport, _ = make_client(handler)
        self.assertEqual(cli.complete("hi"), "groq invalid-json fallback")
        self.assertEqual(len(transport.requests), 2)

    def test_401_and_400_do_not_fallback(self):
        for status in (401, 400, 403, 404):
            with self.subTest(status=status):
                def handler(method, url, headers, body, timeout, _status=status):
                    if url.startswith(GROQ_DEFAULT_BASE):
                        self.fail("fallback must not be called on 4xx")
                    return fakes.json_response({"error": {"message": "bad"}}, status=_status)

                cli, transport, _ = make_client(handler)
                with self.assertRaises(LLMError) as ctx:
                    cli.complete("hi")
                self.assertIn(f"HTTP {status}", str(ctx.exception))
                self.assertEqual(len(transport.requests), 1)

    def test_groq_error_redacts_both_keys(self):
        def handler(method, url, headers, body, timeout):
            if url.startswith(GROQ_DEFAULT_BASE):
                return fakes.json_response(
                    {"error": {"message": f"bad key {GROQ_KEY} and {API_KEY}"}}, status=401)
            return fakes.json_response({"error": {"message": "rate limit"}}, status=429)

        cli, transport, logs = make_client(handler)
        with self.assertRaises(LLMError) as ctx:
            cli.complete("hi")
        text = str(ctx.exception) + "\n" + "\n".join(logs)
        self.assertNotIn(GROQ_KEY, text)
        self.assertNotIn(API_KEY, text)

    def test_invalid_groq_base_url_disables_only_fallback(self):
        cfg = load_llm_config({"LLM_API_KEY": API_KEY, "GROQ_API_KEY": GROQ_KEY,
                               "GROQ_BASE_URL": "http://api.groq.com/openai/v1"})
        self.assertEqual(cfg.api_key, API_KEY)
        self.assertEqual(cfg.groq_api_key, "")
        cli = LLMClient(cfg, transport=fakes.FakeTransport(lambda *a: None),
                        resolver=fakes.public_resolver, fallback={"groq": {"enabled": True}})
        self.assertFalse(cli.fallback_available)

    def test_groq_model_env_override(self):
        def handler(method, url, headers, body, timeout):
            if url.startswith(GROQ_DEFAULT_BASE):
                return groq_ok("model ok")
            return fakes.json_response({"error": {"message": "rate"}}, status=429)

        cli, transport, _ = make_client(
            handler, env_extra={"GROQ_MODEL": "llama-3.1-8b-instant"})
        self.assertEqual(cli.complete("hi"), "model ok")
        self.assertEqual(transport.requests[1]["body"]["model"], "llama-3.1-8b-instant")

    def test_complete_with_task_fallback_direct_call(self):
        cli, transport, _ = make_client(lambda *a: groq_ok("direct fallback"))
        answer = cli.complete_with_task_fallback("coding", "코드 " + ("y" * 13000))
        self.assertEqual(answer, "direct fallback")
        self.assertEqual(len(transport.requests), 1)
        req = transport.requests[0]
        self.assertEqual(req["url"], GROQ_DEFAULT_BASE + "/chat/completions")
        self.assertEqual(len(req["body"]["messages"][-1]["content"]), 12000)
        self.assertEqual(req["body"]["max_tokens"], 1500)

    def test_complete_with_task_fallback_disabled_raises(self):
        cli, _, _ = make_client(lambda *a: groq_ok(), groq_key="")
        with self.assertRaises(LLMDisabled):
            cli.complete_with_task_fallback("coding", "hi")


class FakeFallbackLLM(FakeLLM):
    """주 응답은 invalid JSON, 폴백 직접 호출은 별도 응답을 돌려주는 목 LLM."""

    def __init__(self, primary_response="not json", fallback_response=None,
                 fallback_available=True, fallback_error=None):
        super().__init__(response=primary_response)
        self.fallback_response = fallback_response
        self.fallback_available = fallback_available
        self.fallback_error = fallback_error
        self.fallback_calls = 0

    def complete_with_task_fallback(self, task, prompt, *, system=None):
        self.fallback_calls += 1
        if self.fallback_error is not None:
            raise self.fallback_error
        return self.fallback_response


class MiniCoderInvalidJsonFallbackTests(MiniCoderTestBase):
    def test_invalid_json_triggers_one_fallback_retry(self):
        llm = FakeFallbackLLM(primary_response="여기 수정안입니다(JSON 아님)",
                              fallback_response=self.plan_json())
        coder = self.build(llm=llm)
        out = coder.handle_command("demo 인사말을 hi 로 바꿔")
        self.assertIn("✅ 미니 코더 완료", out, out)
        self.assertEqual(llm.fallback_calls, 1)
        self.assertEqual(len(self.github.calls), 1)
        self.assertEqual((self.work / "app.py").read_text(encoding="utf-8"), "print('hi')\n")

    def test_guard_rejection_does_not_trigger_fallback(self):
        blocked = json.dumps({"summary": "s", "edits": [
            {"path": ".env", "search": "a", "replace": "b"}]}, ensure_ascii=False)
        llm = FakeFallbackLLM(primary_response=blocked, fallback_response=self.plan_json())
        coder = self.build(llm=llm)
        out = coder.handle_command("demo 수정")
        self.assertIn("계획 거부", out)
        self.assertEqual(llm.fallback_calls, 0)
        self.assertEqual(self.github.calls, [])

    def test_extra_field_rejection_does_not_trigger_fallback(self):
        extra = json.dumps({"summary": "s", "edits": [self.edit()],
                            "commands": ["rm -rf /"]}, ensure_ascii=False)
        llm = FakeFallbackLLM(primary_response=extra, fallback_response=self.plan_json())
        coder = self.build(llm=llm)
        out = coder.handle_command("demo 수정")
        self.assertIn("계획 거부", out)
        self.assertEqual(llm.fallback_calls, 0)

    def test_no_fallback_when_unavailable(self):
        llm = FakeFallbackLLM(primary_response="not json", fallback_available=False)
        coder = self.build(llm=llm)
        out = coder.handle_command("demo 수정")
        self.assertIn("계획 거부", out)
        self.assertEqual(llm.fallback_calls, 0)

    def test_fallback_also_invalid_fails_cleanly(self):
        llm = FakeFallbackLLM(primary_response="not json", fallback_response="still not json")
        coder = self.build(llm=llm)
        out = coder.handle_command("demo 수정")
        self.assertIn("계획 거부", out)
        self.assertEqual(llm.fallback_calls, 1)
        self.assertEqual(self.github.calls, [])


if __name__ == "__main__":
    unittest.main()

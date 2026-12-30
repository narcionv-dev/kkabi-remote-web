"""s21-worker 3단 무료 AI 폴백(Gemini ↔ Groq ↔ OpenRouter :free) 테스트 — 전부 목(mock) 기반, 외부 네트워크 없음."""

from __future__ import annotations

import unittest
from urllib import parse as urlparse

import fakes
from llm_client import (
    LLMClient, LLMDisabled, LLMError, OPENROUTER_DEFAULT_BASE,
    OPENROUTER_DEFAULT_MODEL, OPENROUTER_FREE_SUFFIX, load_llm_config,
    normalize_fallback_settings,
)
from test_mini_coder import MiniCoderTestBase
from worker import DEFAULT_CONFIG

API_KEY = "sk-testsecretkey0123456789abcdef"
GROQ_KEY = "gsk_testgroqkey0123456789abcdefghij"
OPENROUTER_KEY = "sk-or-v1-testopenrouterkey0123456789abcdef"

GEMINI_HOST = "generativelanguage.googleapis.com"
GROQ_HOST = "api.groq.com"
OPENROUTER_HOST = "openrouter.ai"


def host_of(url):
    return urlparse.urlsplit(url).hostname or ""


def openai_ok(text="answer"):
    return fakes.json_response({"choices": [{"message": {"content": text}}]})


def gemini_ok(text="gemini answer"):
    return fakes.json_response({"candidates": [{"content": {"parts": [{"text": text}]}}]})


def error_response(status, message="err"):
    return fakes.json_response({"error": {"message": message}}, status=status)


def make_client(handler, *, provider="gemini", primary_key=API_KEY, groq_key=GROQ_KEY,
                openrouter_key=OPENROUTER_KEY, fallback_enabled=True, env_extra=None,
                fallback=None):
    env = {"LLM_PROVIDER": provider}
    if primary_key:
        env["LLM_API_KEY"] = primary_key
    if groq_key:
        env["GROQ_API_KEY"] = groq_key
    if openrouter_key:
        env["OPENROUTER_API_KEY"] = openrouter_key
    env.update(env_extra or {})
    cfg = load_llm_config(env)
    transport = fakes.FakeTransport(handler)
    logs = []
    if fallback is None and fallback_enabled:
        fallback = {"groq": {"enabled": True}}
    client = LLMClient(cfg, transport=transport, resolver=fakes.public_resolver,
                       log=logs.append, fallback=fallback)
    return client, transport, logs


class OpenRouterConfigTests(unittest.TestCase):
    def test_default_model_is_free(self):
        self.assertTrue(OPENROUTER_DEFAULT_MODEL.endswith(OPENROUTER_FREE_SUFFIX))
        self.assertGreater(len(OPENROUTER_DEFAULT_MODEL), len(OPENROUTER_FREE_SUFFIX))

    def test_worker_default_config_unchanged(self):
        self.assertEqual(DEFAULT_CONFIG["llm"]["fallback"], {"groq": {"enabled": False}})

    def test_openrouter_disabled_without_key(self):
        cfg = load_llm_config({"LLM_API_KEY": API_KEY})
        self.assertEqual(cfg.openrouter_api_key, "")
        self.assertEqual(cfg.openrouter_model, OPENROUTER_DEFAULT_MODEL)
        cli = LLMClient(cfg, transport=fakes.FakeTransport(lambda *a: self.fail("network")),
                        resolver=fakes.public_resolver)
        self.assertFalse(cli.openrouter_available)
        self.assertFalse(cli.fallback_available)

    def test_openrouter_key_is_opt_in(self):
        cfg = load_llm_config({"LLM_API_KEY": API_KEY, "OPENROUTER_API_KEY": OPENROUTER_KEY})
        self.assertEqual(cfg.openrouter_api_key, OPENROUTER_KEY)
        self.assertEqual(cfg.openrouter_base_url, OPENROUTER_DEFAULT_BASE)
        cli = LLMClient(cfg, transport=fakes.FakeTransport(lambda *a: self.fail("network")),
                        resolver=fakes.public_resolver)
        self.assertTrue(cli.openrouter_available)
        self.assertTrue(cli.fallback_available)
        # groq 옵트인 설정이 없어도 OpenRouter 키 옵트인만으로 폴백 체인이 켜진다.
        self.assertFalse(cli.groq_available)

    def test_paid_openrouter_model_rejected_fail_closed(self):
        for model in ("openai/gpt-4o", "openai/gpt-4o-mini", "z-ai/glm-5.3",
                      ":free", "meta-llama/llama-3.3-70b-instruct:free-ish"):
            with self.subTest(model=model):
                logs = []
                cfg = load_llm_config({"LLM_API_KEY": API_KEY, "OPENROUTER_API_KEY": OPENROUTER_KEY,
                                       "OPENROUTER_MODEL": model})
                self.assertEqual(cfg.openrouter_api_key, "")
                self.assertNotEqual(cfg.openrouter_rejected_reason, "")
                cli = LLMClient(cfg, transport=fakes.FakeTransport(lambda *a: self.fail("network")),
                                resolver=fakes.public_resolver, log=logs.append,
                                fallback={"groq": {"enabled": True}})
                self.assertFalse(cli.openrouter_available)
                self.assertTrue(any("openrouter fallback disabled" in line for line in logs), logs)
                self.assertNotIn(OPENROUTER_KEY, "\n".join(logs))

    def test_free_model_override_allowed(self):
        cfg = load_llm_config({"LLM_API_KEY": API_KEY, "OPENROUTER_API_KEY": OPENROUTER_KEY,
                               "OPENROUTER_MODEL": "google/gemma-4-31b-it:free"})
        self.assertEqual(cfg.openrouter_api_key, OPENROUTER_KEY)
        self.assertEqual(cfg.openrouter_model, "google/gemma-4-31b-it:free")
        self.assertEqual(cfg.openrouter_rejected_reason, "")
        cli = LLMClient(cfg, transport=fakes.FakeTransport(lambda *a: None),
                        resolver=fakes.public_resolver)
        self.assertTrue(cli.openrouter_available)

    def test_invalid_openrouter_base_url_disables_only_openrouter(self):
        cfg = load_llm_config({"LLM_API_KEY": API_KEY, "GROQ_API_KEY": GROQ_KEY,
                               "OPENROUTER_API_KEY": OPENROUTER_KEY,
                               "OPENROUTER_BASE_URL": "http://openrouter.ai/api/v1"})
        self.assertEqual(cfg.api_key, API_KEY)
        self.assertEqual(cfg.groq_api_key, GROQ_KEY)
        self.assertEqual(cfg.openrouter_api_key, "")
        self.assertIn("OPENROUTER_BASE_URL", cfg.openrouter_rejected_reason)

    def test_config_can_explicitly_disable_openrouter(self):
        self.assertEqual(normalize_fallback_settings(None), {"groq": {"enabled": False}})
        self.assertEqual(normalize_fallback_settings({"openrouter": {"enabled": False}}),
                         {"groq": {"enabled": False}, "openrouter": {"enabled": False}})
        cli, _, _ = make_client(lambda *a: None, groq_key="",
                                fallback={"openrouter": {"enabled": False}})
        self.assertFalse(cli.openrouter_available)
        self.assertFalse(cli.fallback_available)


class ThreeTierFallbackTests(unittest.TestCase):
    def test_gemini_fail_groq_fail_openrouter_free_succeeds(self):
        def handler(method, url, headers, body, timeout):
            host = host_of(url)
            if host == GEMINI_HOST:
                return error_response(429, "gemini quota")
            if host == GROQ_HOST:
                return error_response(500, "groq boom")
            if host == OPENROUTER_HOST:
                return openai_ok("openrouter free answer")
            self.fail(f"unexpected host: {host}")

        cli, transport, logs = make_client(handler)
        answer = cli.complete_with_task("coding", "코드 " + ("x" * 50), system="시스템")
        self.assertEqual(answer, "openrouter free answer")
        self.assertEqual(len(transport.requests), 3)
        self.assertEqual([host_of(r["url"]) for r in transport.requests],
                         [GEMINI_HOST, GROQ_HOST, OPENROUTER_HOST])

        or_req = transport.requests[2]
        self.assertEqual(or_req["method"], "POST")
        self.assertEqual(or_req["url"], OPENROUTER_DEFAULT_BASE + "/chat/completions")
        self.assertEqual(or_req["headers"]["Authorization"], f"Bearer {OPENROUTER_KEY}")
        self.assertNotIn(OPENROUTER_KEY, or_req["url"])
        self.assertEqual(or_req["body"]["model"], OPENROUTER_DEFAULT_MODEL)
        self.assertTrue(or_req["body"]["model"].endswith(":free"))
        self.assertEqual(or_req["body"]["max_tokens"], 1500)
        self.assertEqual(or_req["body"]["messages"][0], {"role": "system", "content": "시스템"})
        self.assertEqual(cli.last_usage["task"], "coding")
        self.assertEqual(cli.last_usage["fallback"], "openrouter")

        # 감사 로그 — 전환마다 1줄(provider·reason·elapsed_ms), 키·응답 본문 없음
        switch_logs = [line for line in logs if line.startswith("[llm] fallback ")]
        self.assertEqual(len(switch_logs), 2, logs)
        self.assertIn("provider=groq", switch_logs[0])
        self.assertIn("reason=http_429", switch_logs[0])
        self.assertIn("elapsed_ms=", switch_logs[0])
        self.assertIn("provider=openrouter", switch_logs[1])
        self.assertIn("reason=http_500", switch_logs[1])
        self.assertIn("elapsed_ms=", switch_logs[1])
        joined = "\n".join(logs)
        for secret in (API_KEY, GROQ_KEY, OPENROUTER_KEY):
            self.assertNotIn(secret, joined)
        self.assertNotIn("gemini quota", joined)
        self.assertNotIn("groq boom", joined)

    def test_openrouter_skipped_safely_without_key(self):
        def handler(method, url, headers, body, timeout):
            if host_of(url) == OPENROUTER_HOST:
                self.fail("openrouter must not be called without a key")
            return error_response(429, "rate limited")

        cli, transport, logs = make_client(handler, openrouter_key="")
        self.assertFalse(cli.openrouter_available)
        with self.assertRaises(LLMError) as ctx:
            cli.complete("hi")
        self.assertIn("HTTP 429", str(ctx.exception))
        self.assertEqual(len(transport.requests), 2)
        self.assertFalse(any("provider=openrouter" in line for line in logs), logs)

    def test_openrouter_tried_when_groq_key_missing(self):
        def handler(method, url, headers, body, timeout):
            host = host_of(url)
            if host == GEMINI_HOST:
                return error_response(429, "gemini quota")
            if host == OPENROUTER_HOST:
                return openai_ok("openrouter only chain")
            self.fail(f"unexpected host: {host}")

        cli, transport, logs = make_client(handler, groq_key="")
        self.assertFalse(cli.groq_available)
        self.assertTrue(cli.openrouter_available)
        self.assertEqual(cli.complete("hi"), "openrouter only chain")
        self.assertEqual(len(transport.requests), 2)
        self.assertIn("provider=openrouter", "\n".join(logs))
        self.assertNotIn("provider=groq", "\n".join(logs))

    def test_paid_openrouter_model_is_never_called(self):
        def handler(method, url, headers, body, timeout):
            if host_of(url) == OPENROUTER_HOST:
                self.fail("paid model must never be called")
            return error_response(429, "rate limited")

        cli, transport, logs = make_client(
            handler, env_extra={"OPENROUTER_MODEL": "openai/gpt-4o"})
        self.assertFalse(cli.openrouter_available)
        with self.assertRaises(LLMError) as ctx:
            cli.complete("hi")
        self.assertIn("HTTP 429", str(ctx.exception))
        self.assertEqual(len(transport.requests), 2)
        joined = "\n".join(logs)
        self.assertIn("openrouter fallback disabled", joined)
        self.assertNotIn("provider=openrouter", joined)

    def test_429_5xx_timeout_and_network_switch_immediately(self):
        cases = [
            ("http_429_then_503", "http_429", "http_503"),
            ("timeout_then_network", "timeout", "network_OSError"),
        ]
        for name, first_reason, second_reason in cases:
            with self.subTest(name=name):
                def handler(method, url, headers, body, timeout, _name=name):
                    host = host_of(url)
                    if host == OPENROUTER_HOST:
                        return openai_ok("third provider")
                    if _name == "http_429_then_503":
                        return error_response(429 if host == GEMINI_HOST else 503, "busy")
                    if host == GEMINI_HOST:
                        raise TimeoutError("timed out")
                    raise OSError("connection reset")

                cli, transport, logs = make_client(handler)
                self.assertEqual(cli.complete("hi"), "third provider")
                # 프로바이더당 정확히 1회 — 재시도 없이 즉시 전환
                self.assertEqual(len(transport.requests), 3)
                switch_logs = [line for line in logs if line.startswith("[llm] fallback ")]
                self.assertIn(f"reason={first_reason}", switch_logs[0])
                self.assertIn(f"reason={second_reason}", switch_logs[1])

    def test_empty_response_switches_to_next_provider(self):
        def handler(method, url, headers, body, timeout):
            host = host_of(url)
            if host == GEMINI_HOST:
                return fakes.json_response(
                    {"candidates": [{"content": {"parts": [{"text": "   "}]}}]})
            if host == GROQ_HOST:
                return openai_ok("groq after empty gemini")
            self.fail("openrouter must not be needed")

        cli, transport, logs = make_client(handler)
        self.assertEqual(cli.complete("hi"), "groq after empty gemini")
        self.assertEqual(len(transport.requests), 2)
        self.assertIn("reason=invalid_response", "\n".join(logs))

    def test_groq_404_model_retired_switches_to_openrouter(self):
        def handler(method, url, headers, body, timeout):
            host = host_of(url)
            if host == GEMINI_HOST:
                return error_response(502, "bad gateway")
            if host == GROQ_HOST:
                return error_response(404, "model decommissioned")
            if host == OPENROUTER_HOST:
                return openai_ok("openrouter after groq 404")
            self.fail(f"unexpected host: {host}")

        cli, transport, logs = make_client(handler)
        self.assertEqual(cli.complete("hi"), "openrouter after groq 404")
        self.assertEqual(len(transport.requests), 3)
        switch_logs = [line for line in logs if line.startswith("[llm] fallback ")]
        self.assertIn("reason=http_502", switch_logs[0])
        self.assertIn("reason=http_404", switch_logs[1])

    def test_all_providers_fail_raises_last_error_with_keys_redacted(self):
        def handler(method, url, headers, body, timeout):
            host = host_of(url)
            if host == GEMINI_HOST:
                return error_response(429, f"quota for {API_KEY}")
            if host == GROQ_HOST:
                return error_response(429, f"quota for {GROQ_KEY}")
            if host == OPENROUTER_HOST:
                return error_response(
                    401, f"bad key {OPENROUTER_KEY} header Authorization: Bearer {OPENROUTER_KEY}")
            self.fail(f"unexpected host: {host}")

        cli, transport, logs = make_client(handler)
        with self.assertRaises(LLMError) as ctx:
            cli.complete("hi")
        self.assertIn("HTTP 401", str(ctx.exception))
        self.assertEqual(len(transport.requests), 3)
        text = str(ctx.exception) + "\n" + "\n".join(logs)
        for secret in (API_KEY, GROQ_KEY, OPENROUTER_KEY):
            self.assertNotIn(secret, text)
        self.assertNotIn("Bearer sk-", text)

    def test_key_masking_on_transient_openrouter_error(self):
        def handler(method, url, headers, body, timeout):
            host = host_of(url)
            if host == OPENROUTER_HOST:
                return error_response(429, f"rate {OPENROUTER_KEY} Authorization: Bearer {OPENROUTER_KEY}")
            return error_response(429, "rate")

        cli, transport, logs = make_client(handler)
        with self.assertRaises(LLMError) as ctx:
            cli.complete("hi")
        self.assertIn("HTTP 429", str(ctx.exception))
        text = str(ctx.exception) + "\n" + "\n".join(logs)
        self.assertNotIn(OPENROUTER_KEY, text)
        self.assertNotIn("Bearer sk-", text)

    def test_direct_fallback_call_uses_whole_chain(self):
        def handler(method, url, headers, body, timeout):
            host = host_of(url)
            if host == GROQ_HOST:
                return error_response(404, "model gone")
            if host == OPENROUTER_HOST:
                return openai_ok("plan from openrouter")
            self.fail(f"unexpected host: {host}")

        cli, transport, logs = make_client(handler)
        answer = cli.complete_with_task_fallback("coding", "코드 " + ("y" * 13000))
        self.assertEqual(answer, "plan from openrouter")
        self.assertEqual([host_of(r["url"]) for r in transport.requests],
                         [GROQ_HOST, OPENROUTER_HOST])
        or_req = transport.requests[1]
        self.assertEqual(len(or_req["body"]["messages"][-1]["content"]), 12000)
        self.assertEqual(or_req["body"]["max_tokens"], 1500)
        self.assertEqual(cli.last_usage["fallback"], "openrouter")
        self.assertIn("provider=groq", logs[0])
        self.assertIn("reason=invalid_plan", logs[0])
        self.assertIn("provider=openrouter", logs[1])
        self.assertIn("reason=http_404", logs[1])

    def test_direct_fallback_call_disabled_raises(self):
        def handler(method, url, headers, body, timeout):
            self.fail("fallback must not be called")

        cli, _, _ = make_client(handler, groq_key="", openrouter_key="")
        self.assertFalse(cli.fallback_available)
        with self.assertRaises(LLMDisabled):
            cli.complete_with_task_fallback("coding", "hi")


class MiniCoderThreeTierTests(MiniCoderTestBase):
    def _llm_client(self, handler):
        env = {"LLM_PROVIDER": "gemini", "LLM_API_KEY": API_KEY,
               "GROQ_API_KEY": GROQ_KEY, "OPENROUTER_API_KEY": OPENROUTER_KEY}
        cfg = load_llm_config(env)
        return LLMClient(cfg, transport=fakes.FakeTransport(handler),
                         resolver=fakes.public_resolver, log=self.logs.append,
                         fallback={"groq": {"enabled": True}})

    def test_invalid_json_plan_recovered_through_openrouter(self):
        plan = self.plan_json()

        def handler(method, url, headers, body, timeout):
            host = host_of(url)
            if host == GEMINI_HOST:
                return gemini_ok("여기 수정안입니다(JSON 아님)")
            if host == GROQ_HOST:
                return error_response(429, "groq rate limited")
            if host == OPENROUTER_HOST:
                return openai_ok(plan)
            self.fail(f"unexpected host: {host}")

        coder = self.build(llm=self._llm_client(handler))
        out = coder.handle_command("demo 인사말을 hi 로 바꿔")
        self.assertIn("✅ 미니 코더 완료", out, out)
        self.assertEqual(len(self.github.calls), 1)
        self.assertEqual((self.work / "app.py").read_text(encoding="utf-8"), "print('hi')\n")
        joined = "\n".join(self.logs)
        self.assertIn("provider=openrouter", joined)
        for secret in (API_KEY, GROQ_KEY, OPENROUTER_KEY):
            self.assertNotIn(secret, joined)
            self.assertNotIn(secret, out)

    def test_guard_rejection_does_not_call_fallback_chain(self):
        blocked = (
            '{"summary": "s", "edits": [{"path": ".env", "search": "a", "replace": "b"}]}')

        def handler(method, url, headers, body, timeout):
            host = host_of(url)
            if host == GEMINI_HOST:
                return gemini_ok(blocked)
            self.fail(f"fallback must not be called after guard rejection: {host}")

        coder = self.build(llm=self._llm_client(handler))
        out = coder.handle_command("demo 수정")
        self.assertIn("계획 거부", out)
        self.assertEqual(self.github.calls, [])

    def test_all_free_providers_fail_only_then_llm_error_tag(self):
        def handler(method, url, headers, body, timeout):
            host = host_of(url)
            if host == OPENROUTER_HOST:
                return error_response(429, f"openrouter quota {OPENROUTER_KEY}")
            return error_response(429, "rate limited")

        coder = self.build(llm=self._llm_client(handler))
        out = coder.handle_command("demo 수정")
        lines = out.splitlines()
        self.assertEqual(len(lines), 2, out)
        self.assertIn("❌ 미니 코더 실패", lines[0])
        self.assertIn("LLM 호출 실패", lines[0])
        self.assertTrue(lines[0].endswith("[LLM_ERROR]"), lines[0])
        joined = out + "\n" + "\n".join(self.logs)
        for secret in (API_KEY, GROQ_KEY, OPENROUTER_KEY):
            self.assertNotIn(secret, joined)


if __name__ == "__main__":
    unittest.main()

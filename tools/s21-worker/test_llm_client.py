"""llm_client.py 테스트 — 키 없으면 비활성 · OpenAI 호환/Gemini 요청 · 상한/타임아웃 · 비밀값 가리기."""

from __future__ import annotations

import unittest

import fakes
from llm_client import (
    LLMConfigError, LLMClient, LLMDisabled, LLMError, load_llm_config,
)

API_KEY = "sk-testsecretkey0123456789abcdef"


class LLMClientTests(unittest.TestCase):
    def test_disabled_when_key_blank(self):
        cfg = load_llm_config({})
        self.assertFalse(cfg.enabled)
        transport = fakes.FakeTransport(lambda *a: self.fail("network must not be called"))
        client = LLMClient(cfg, transport=transport, resolver=fakes.public_resolver)
        self.assertFalse(client.enabled)
        with self.assertRaises(LLMDisabled):
            client.complete("hello")
        self.assertEqual(transport.requests, [])

    def test_config_defaults_and_provider_normalization(self):
        cfg = load_llm_config({"LLM_API_KEY": API_KEY})
        self.assertEqual(cfg.provider, "openai")
        self.assertEqual(cfg.model, "gpt-4o-mini")
        self.assertEqual(cfg.base_url, "https://api.openai.com/v1")
        self.assertEqual(cfg.max_tokens, 512)
        cfg2 = load_llm_config({"LLM_API_KEY": API_KEY, "LLM_PROVIDER": "google"})
        self.assertEqual(cfg2.provider, "gemini")
        cfg3 = load_llm_config({"LLM_API_KEY": API_KEY, "LLM_PROVIDER": "openai-compatible",
                                "LLM_BASE_URL": "https://llm.example.com/v1",
                                "LLM_MODEL": "my-model"})
        self.assertEqual(cfg3.provider, "openai")
        self.assertEqual(cfg3.base_url, "https://llm.example.com/v1")

    def test_config_rejects_bad_values(self):
        for env in ({"LLM_API_KEY": API_KEY, "LLM_PROVIDER": "unknown"},
                    {"LLM_API_KEY": API_KEY, "LLM_TIMEOUT_SECONDS": "0"},
                    {"LLM_API_KEY": API_KEY, "LLM_TIMEOUT_SECONDS": "999"},
                    {"LLM_API_KEY": API_KEY, "LLM_MAX_TOKENS": "0"},
                    {"LLM_API_KEY": API_KEY, "LLM_BASE_URL": "http://api.openai.com/v1"},
                    {"LLM_API_KEY": API_KEY, "LLM_BASE_URL": "https://127.0.0.1/v1"}):
            with self.subTest(env=env), self.assertRaises(LLMConfigError):
                load_llm_config(env)

    def test_openai_compatible_request(self):
        transport = fakes.FakeTransport(lambda *a: fakes.json_response(
            {"choices": [{"message": {"content": "  답변입니다  "}}]}))
        cfg = load_llm_config({"LLM_API_KEY": API_KEY, "LLM_TIMEOUT_SECONDS": "7"})
        client = LLMClient(cfg, transport=transport, resolver=fakes.public_resolver)
        text = client.complete("질문", system="시스템")
        self.assertEqual(text, "답변입니다")
        req = transport.requests[0]
        self.assertEqual(req["method"], "POST")
        self.assertEqual(req["url"], "https://api.openai.com/v1/chat/completions")
        self.assertEqual(req["headers"]["Authorization"], f"Bearer {API_KEY}")
        self.assertEqual(req["timeout"], 7.0)
        self.assertEqual(req["body"]["model"], "gpt-4o-mini")
        self.assertEqual(req["body"]["max_tokens"], 512)
        self.assertEqual(req["body"]["messages"][0], {"role": "system", "content": "시스템"})
        self.assertEqual(req["body"]["messages"][1], {"role": "user", "content": "질문"})

    def test_gemini_request_key_in_header_not_url(self):
        transport = fakes.FakeTransport(lambda *a: fakes.json_response(
            {"candidates": [{"content": {"parts": [{"text": "Gemini 답"}]}}]}))
        cfg = load_llm_config({"LLM_API_KEY": API_KEY, "LLM_PROVIDER": "gemini"})
        client = LLMClient(cfg, transport=transport, resolver=fakes.public_resolver)
        text = client.complete("질문", system="시스템")
        self.assertEqual(text, "Gemini 답")
        req = transport.requests[0]
        self.assertEqual(req["url"],
                         "https://generativelanguage.googleapis.com/v1beta/models/gemini-1.5-flash:generateContent")
        self.assertNotIn(API_KEY, req["url"])
        self.assertEqual(req["headers"]["x-goog-api-key"], API_KEY)
        self.assertEqual(req["body"]["contents"][0]["parts"][0]["text"], "질문")
        self.assertIn("systemInstruction", req["body"])
        self.assertEqual(req["body"]["generationConfig"]["maxOutputTokens"], 512)

    def test_max_tokens_clamped(self):
        transport = fakes.FakeTransport(lambda *a: fakes.json_response(
            {"choices": [{"message": {"content": "ok"}}]}))
        cfg = load_llm_config({"LLM_API_KEY": API_KEY, "LLM_MAX_TOKENS": "99999"})
        self.assertEqual(cfg.max_tokens, 2048)
        client = LLMClient(cfg, transport=transport, resolver=fakes.public_resolver)
        client.complete("p", max_tokens=5000)
        self.assertEqual(transport.requests[0]["body"]["max_tokens"], 2048)
        client.complete("p", max_tokens=100)
        self.assertEqual(transport.requests[1]["body"]["max_tokens"], 100)

    def test_invalid_max_tokens_argument(self):
        cfg = load_llm_config({"LLM_API_KEY": API_KEY})
        client = LLMClient(cfg, transport=fakes.FakeTransport(lambda *a: None),
                           resolver=fakes.public_resolver)
        with self.assertRaises(LLMError):
            client.complete("p", max_tokens=0)

    def test_error_message_redacts_key(self):
        def handler(method, url, headers, body, timeout):
            return fakes.json_response(
                {"error": {"message": f"invalid key {API_KEY} for project"}}, status=401)
        cfg = load_llm_config({"LLM_API_KEY": API_KEY})
        client = LLMClient(cfg, transport=fakes.FakeTransport(handler),
                           resolver=fakes.public_resolver, log=lambda m: None)
        with self.assertRaises(LLMError) as ctx:
            client.complete("p")
        self.assertIn("HTTP 401", str(ctx.exception))
        self.assertNotIn(API_KEY, str(ctx.exception))

    def test_private_resolution_blocked(self):
        transport = fakes.FakeTransport(lambda *a: self.fail("network must not be called"))
        cfg = load_llm_config({"LLM_API_KEY": API_KEY})
        client = LLMClient(cfg, transport=transport, resolver=fakes.private_resolver)
        with self.assertRaises(LLMError):
            client.complete("p")
        self.assertEqual(transport.requests, [])

    def test_network_exception_becomes_llm_error(self):
        def handler(*a):
            raise OSError("connection reset")
        cfg = load_llm_config({"LLM_API_KEY": API_KEY})
        client = LLMClient(cfg, transport=fakes.FakeTransport(handler),
                           resolver=fakes.public_resolver)
        with self.assertRaises(LLMError) as ctx:
            client.complete("p")
        self.assertIn("network error", str(ctx.exception))
        self.assertNotIn(API_KEY, str(ctx.exception))

    def test_empty_prompt_rejected(self):
        cfg = load_llm_config({"LLM_API_KEY": API_KEY})
        client = LLMClient(cfg, transport=fakes.FakeTransport(lambda *a: None),
                           resolver=fakes.public_resolver)
        with self.assertRaises(LLMError):
            client.complete("   ")

    def test_malformed_response_errors(self):
        cfg = load_llm_config({"LLM_API_KEY": API_KEY})
        for payload in ({}, {"choices": []}, {"choices": [{"message": {}}]}):
            with self.subTest(payload=payload):
                client = LLMClient(cfg, transport=fakes.FakeTransport(
                    lambda *a, p=payload: fakes.json_response(p)), resolver=fakes.public_resolver)
                with self.assertRaises(LLMError):
                    client.complete("p")


if __name__ == "__main__":
    unittest.main()

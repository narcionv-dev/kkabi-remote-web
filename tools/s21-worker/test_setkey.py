"""setkey.py · 텔레그램 /setkey 테스트 — .env 원자적 저장(0o600) · 키 비노출 · 주입 차단 · 즉시 반영."""

from __future__ import annotations

import json
import os
import stat
import tempfile
import unittest
from pathlib import Path

import fakes
import setkey
from storage import parse_env_file
from worker import Worker

TOKEN = "123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi"
CHAT_ID = "555"
GEMINI_KEY = "AIza" + "x" * 35            # 39자 가짜 키
OPENAI_KEY = "sk-proj-" + "a" * 24
COMPAT_KEY = "compat_key_1234567890"
NEW_KEY = "sk-proj-" + "b" * 24

ORIGINAL_ENV = (
    "# s21-worker env\n"
    "GITHUB_TOKEN=ghp_originalgithubtoken0123456789abcdef\n"
    f"TELEGRAM_BOT_TOKEN={TOKEN}\n"
    f"TELEGRAM_CHAT_ID={CHAT_ID}\n"
    "LLM_PROVIDER=\n"
    "LLM_API_KEY=\n"
    "# trailing comment\n"
    "WORKER_TRIGGER_ENABLED=false\n"
)

CONFIG = {
    "poll_slice_seconds": 1,
    "modules": {},
    "security": {"allow_hosts": ["narcion-spec.github.io"]},
    "commands": {"enabled": False},
    "telegram_commands": {"enabled": True},
    "auto_update": {"enabled": False},
    "remote_config": {"enabled": False},
}


def update(update_id: int, text: str, chat_id=CHAT_ID):
    return {"update_id": update_id,
            "message": {"message_id": update_id,
                        "chat": {"id": int(chat_id) if str(chat_id).isdigit() else chat_id},
                        "text": text}}


class SetKeyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.env_path = self.base / ".env"
        self.env_path.write_text(ORIGINAL_ENV, encoding="utf-8")
        os.chmod(self.env_path, 0o644)
        self.now = 1_800_000_000.0
        self.logs = []
        self.requests = []
        self.delete_ok = True
        self.batches = []
        self.transport = fakes.FakeTransport(self._handle)

    def tearDown(self):
        self.tmp.cleanup()

    def _handle(self, method, url, headers, body, timeout):
        self.requests.append({"url": url, "body": body, "headers": dict(headers or {})})
        name = url.rsplit("/", 1)[-1]
        if name == "getUpdates":
            batch = self.batches.pop(0) if self.batches else []
            return fakes.json_response({"ok": True, "result": batch})
        if name == "sendMessage":
            return fakes.json_response({"ok": True, "result": {"message_id": 1}})
        if name == "deleteMessage":
            if self.delete_ok:
                return fakes.json_response({"ok": True, "result": True})
            return fakes.json_response({"ok": False, "description": "message can't be deleted"},
                                       status=400)
        if url.endswith("/chat/completions"):
            return fakes.json_response({"choices": [{"message": {"content": "LLM 응답"}}]})
        if url.endswith(":generateContent"):
            return fakes.json_response({"candidates": [{"content": {"parts": [{"text": "제미니 응답"}]}}]})
        return fakes.json_response({"ok": True, "result": []})

    # ------------------------------------------------------------------ helpers

    def build(self, env=None):
        if env is None:
            env = parse_env_file(self.env_path)
        return Worker(CONFIG, env, self.base, env_path=self.env_path, modules={},
                      transport=self.transport, now_fn=lambda: self.now,
                      resolver=fakes.public_resolver, log=self.logs.append)

    def poll(self, worker, messages):
        self.batches.append(list(messages))
        worker.run_once(poll_telegram=True)

    def sends(self):
        return [r["body"]["text"] for r in self.requests if "/sendMessage" in r["url"]]

    def deletes(self):
        return [r["body"] for r in self.requests if "/deleteMessage" in r["url"]]

    def env_text(self):
        return self.env_path.read_text(encoding="utf-8")

    def assert_no_key_leak(self, key, worker=None):
        haystack = "\n".join(self.logs) + "\n" + "\n".join(self.sends())
        state_path = self.base / "state.json"
        if state_path.exists():
            haystack += "\n" + state_path.read_text(encoding="utf-8")
        if worker is not None:
            haystack += "\n" + "\n".join(worker.emitted)
        self.assertNotIn(key, haystack)
        self.assertNotIn(key[:8], haystack)

    # ------------------------------------------------------------------ 정상 설정

    def test_setkey_gemini_default_model_saves_env_and_activates(self):
        w = self.build()
        self.poll(w, [update(10, f"/setkey gemini {GEMINI_KEY}")])
        self.assertEqual(self.sends(), [
            "✅ LLM 설정 완료: gemini / gemini-2.5-flash (키 길이 39자 · 원본 메시지 삭제 완료)"])
        self.assertEqual(self.deletes(), [{"chat_id": CHAT_ID, "message_id": 10}])
        text = self.env_text()
        self.assertIn("LLM_PROVIDER=gemini", text)
        self.assertIn("LLM_MODEL=gemini-2.5-flash", text)
        self.assertIn(f"LLM_API_KEY={GEMINI_KEY}", text)
        # 다른 줄·주석 원문 보존
        for line in ("# s21-worker env", f"TELEGRAM_BOT_TOKEN={TOKEN}", f"TELEGRAM_CHAT_ID={CHAT_ID}",
                     "GITHUB_TOKEN=ghp_originalgithubtoken0123456789abcdef",
                     "# trailing comment", "WORKER_TRIGGER_ENABLED=false"):
            self.assertIn(line, text)
        self.assertEqual(stat.S_IMODE(os.stat(self.env_path).st_mode), 0o600)
        self.assertEqual([p.name for p in self.base.iterdir() if ".tmp." in p.name], [])
        self.assertTrue(w.llm_enabled())
        self.assertEqual(w.llm_client.config.provider, "gemini")
        self.assertEqual(w.llm_client.config.model, "gemini-2.5-flash")
        self.assertEqual(w.llm_client.config.api_key, GEMINI_KEY)
        self.assert_no_key_leak(GEMINI_KEY, w)

    def test_hot_reload_next_ask_uses_new_key_without_restart(self):
        w = self.build()
        self.assertFalse(w.llm_enabled())
        self.poll(w, [update(20, f"/setkey gemini {GEMINI_KEY}")])
        self.poll(w, [update(21, "/ask 오늘 날씨")])
        self.assertEqual(self.sends()[-1], "제미니 응답")
        calls = [r for r in self.requests if r["url"].endswith(":generateContent")]
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["headers"].get("x-goog-api-key"), GEMINI_KEY)
        self.assertIn("models/gemini-2.5-flash:generateContent", calls[0]["url"])
        self.assert_no_key_leak(GEMINI_KEY, w)

    def test_setkey_custom_model_and_provider_lowercase(self):
        w = self.build()
        self.poll(w, [update(30, f"/setkey GEMINI {GEMINI_KEY} gemini-2.5-pro")])
        self.assertEqual(self.sends(), [
            "✅ LLM 설정 완료: gemini / gemini-2.5-pro (키 길이 39자 · 원본 메시지 삭제 완료)"])
        text = self.env_text()
        self.assertIn("LLM_PROVIDER=gemini", text)
        self.assertIn("LLM_MODEL=gemini-2.5-pro", text)
        self.assertEqual(w.llm_client.config.model, "gemini-2.5-pro")

    def test_setkey_openai_default_model(self):
        w = self.build()
        self.poll(w, [update(40, f"/setkey openai {OPENAI_KEY}")])
        self.assertIn("✅ LLM 설정 완료: openai / gpt-4o-mini", self.sends()[0])
        self.assertIn("LLM_PROVIDER=openai", self.env_text())
        self.assertIn("LLM_MODEL=gpt-4o-mini", self.env_text())
        self.assertTrue(w.llm_enabled())

    def test_setkey_openai_compatible_keeps_existing_model_or_uses_given(self):
        custom_env = ORIGINAL_ENV.replace("LLM_PROVIDER=\n", "LLM_PROVIDER=openai-compatible\n"
                                          "LLM_MODEL=my-existing-model\n")
        self.env_path.write_text(custom_env, encoding="utf-8")
        w = self.build()
        self.poll(w, [update(50, f"/setkey openai-compatible {COMPAT_KEY}")])
        self.assertIn("✅ LLM 설정 완료: openai-compatible / my-existing-model", self.sends()[0])
        self.assertIn("LLM_MODEL=my-existing-model", self.env_text())
        self.assertEqual(w.llm_client.config.model, "my-existing-model")
        self.poll(w, [update(51, f"/setkey openai-compatible {NEW_KEY} my-llm/v2")])
        self.assertIn("✅ LLM 설정 완료: openai-compatible / my-llm/v2", self.sends()[1])
        self.assertIn("LLM_MODEL=my-llm/v2", self.env_text())
        self.assertEqual(w.llm_client.config.model, "my-llm/v2")
        self.assertEqual(w.llm_client.config.api_key, NEW_KEY)
        self.assert_no_key_leak(COMPAT_KEY, w)
        self.assert_no_key_leak(NEW_KEY, w)

    # ------------------------------------------------------------------ 해제

    def test_setkey_off_clears_key_and_disables_ask(self):
        w = self.build()
        self.poll(w, [update(60, f"/setkey gemini {GEMINI_KEY}")])
        self.assertTrue(w.llm_enabled())
        self.poll(w, [update(61, "/setkey off")])
        self.assertIn("비활성화 완료", self.sends()[-1])
        self.assertIn("원본 메시지 삭제 완료", self.sends()[-1])
        text = self.env_text()
        self.assertIn("LLM_API_KEY=\n", text)
        self.assertNotIn(GEMINI_KEY, text)
        self.assertIn("LLM_PROVIDER=gemini", text)  # 키만 비움
        self.assertIn(f"TELEGRAM_CHAT_ID={CHAT_ID}", text)
        self.assertFalse(w.llm_enabled())
        self.assertIsNone(w.llm_client)
        self.assertEqual(w.env.get("LLM_API_KEY"), "")
        self.poll(w, [update(62, "/ask 질문")])
        self.assertIn("비활성", self.sends()[-1])
        self.assertFalse(any(r["url"].endswith(":generateContent") for r in self.requests))
        self.assert_no_key_leak(GEMINI_KEY, w)

    # ------------------------------------------------------------------ 사용법

    def test_setkey_without_args_shows_two_line_usage_without_secret_example(self):
        w = self.build()
        self.poll(w, [update(70, "/setkey")])
        reply = self.sends()[0]
        self.assertEqual(len(reply.splitlines()), 2)
        self.assertIn("사용법: /setkey <provider> <api_key> [model]", reply)
        self.assertIn("/setkey off", reply)
        self.assertIn("gemini, openai, openai-compatible", reply)
        self.assertNotIn("AIza", reply)
        self.assertNotIn("sk-", reply)
        self.assertEqual(self.deletes(), [])
        self.assertEqual(self.env_text(), ORIGINAL_ENV)
        self.assertFalse(w.llm_enabled())

    # ------------------------------------------------------------------ 거부

    def test_setkey_rejects_injection_and_keeps_env_unchanged(self):
        cases = [
            f"/setkey gemini {GEMINI_KEY}\nGITHUB_TOKEN=evil",
            f"/setkey gemini {GEMINI_KEY}\r\nX=1",
            f"/setkey gemini {GEMINI_KEY}\x00",
            f"/setkey gemini {GEMINI_KEY}\tmore",
            f"/setkey gemini {GEMINI_KEY} gemini-2.5-pro extra",
            f'/setkey gemini "fake key value"',
            "/setkey gemini ",
            "/setkey gemini",
            f"/setkey gemini {GEMINI_KEY} model\ninject",
            f"/setkey gemini {GEMINI_KEY} bad?model",
        ]
        for index, command in enumerate(cases):
            with self.subTest(command=command):
                self.env_path.write_text(ORIGINAL_ENV, encoding="utf-8")
                w = self.build()
                self.requests.clear()
                self.poll(w, [update(80 + index, command)])
                self.assertEqual(self.env_text(), ORIGINAL_ENV)
                self.assertFalse(w.llm_enabled())
                reply = self.sends()[0]
                self.assertTrue(reply.startswith("❌"), reply)
                self.assertNotIn(GEMINI_KEY, reply)
                self.assertNotIn(GEMINI_KEY[:8], "\n".join(self.logs))
                # 키가 섞였을 수 있는 메시지는 거부돼도 삭제를 시도한다
                self.assertEqual(len(self.deletes()), 1)

    def test_setkey_rejects_unsupported_provider(self):
        w = self.build()
        self.poll(w, [update(100, "/setkey anthropic abcd1234secretkey")])
        reply = self.sends()[0]
        self.assertTrue(reply.startswith("❌"), reply)
        self.assertIn("지원하지 않는 provider", reply)
        self.assertNotIn("abcd1234secretkey", reply)
        self.assertNotIn("abcd1234", "\n".join(self.logs))
        self.assertEqual(self.env_text(), ORIGINAL_ENV)
        self.assertFalse(w.llm_enabled())

    def test_setkey_unauthorized_chat_id_rejected(self):
        w = self.build()
        self.poll(w, [update(110, f"/setkey gemini {GEMINI_KEY}", chat_id="999")])
        self.assertEqual(self.sends(), [])
        self.assertEqual(self.deletes(), [])
        self.assertEqual(self.env_text(), ORIGINAL_ENV)
        self.assertFalse(w.llm_enabled())
        # 핸들러 내부 재검증 (봇 가드를 우회해 직접 호출해도 거부)
        reply = w.handle_setkey_message(f"gemini {GEMINI_KEY}",
                                        {"message_id": 5, "chat": {"id": 999}})
        self.assertIn("⛔", reply)
        self.assertEqual(self.deletes(), [])
        self.assertEqual(self.env_text(), ORIGINAL_ENV)
        self.assertFalse(w.llm_enabled())

    # ------------------------------------------------------------------ 삭제 / 저장 실패

    def test_delete_message_failure_still_saves_without_key_leak(self):
        self.delete_ok = False
        w = self.build()
        self.poll(w, [update(120, f"/setkey gemini {GEMINI_KEY}")])
        self.assertEqual(self.sends(), [
            "✅ LLM 설정 완료: gemini / gemini-2.5-flash "
            "(키 길이 39자 · 메시지 삭제 실패 — 직접 삭제 권장)"])
        self.assertIn(f"LLM_API_KEY={GEMINI_KEY}", self.env_text())
        self.assertTrue(w.llm_enabled())
        self.assertEqual(stat.S_IMODE(os.stat(self.env_path).st_mode), 0o600)
        self.assert_no_key_leak(GEMINI_KEY, w)
        self.assertIn("deleteMessage", "\n".join(self.logs))

    def test_env_save_failure_does_not_leak_key_or_activate(self):
        self.env_path.unlink()
        self.env_path.mkdir()  # .env 가 디렉터리라 저장 실패
        env = {"TELEGRAM_BOT_TOKEN": TOKEN, "TELEGRAM_CHAT_ID": CHAT_ID}
        w = self.build(env=env)
        self.poll(w, [update(130, f"/setkey gemini {GEMINI_KEY}")])
        reply = self.sends()[0]
        self.assertTrue(reply.startswith("❌"), reply)
        self.assertIn(".env", reply)
        self.assertNotIn(GEMINI_KEY, reply)
        self.assertNotIn(GEMINI_KEY[:8], "\n".join(self.logs))
        self.assertFalse(w.llm_enabled())
        self.assertFalse(w.env.get("LLM_API_KEY"))

    def test_existing_temp_files_do_not_break_write(self):
        stale = self.base / ".env.tmp.stale"
        stale.write_text("stale", encoding="utf-8")
        w = self.build()
        self.poll(w, [update(140, f"/setkey gemini {GEMINI_KEY}")])
        self.assertIn(f"LLM_API_KEY={GEMINI_KEY}", self.env_text())
        self.assertEqual(stale.read_text(encoding="utf-8"), "stale")

    # ------------------------------------------------------------------ 순수 함수

    def test_parse_setkey_args(self):
        req = setkey.parse_setkey_args(f"gemini {GEMINI_KEY}")
        self.assertEqual((req.action, req.provider, req.model), ("set", "gemini", None))
        req2 = setkey.parse_setkey_args(f"OpenAI {OPENAI_KEY} gpt-4o")
        self.assertEqual((req2.provider, req2.model), ("openai", "gpt-4o"))
        self.assertEqual(setkey.parse_setkey_args("").action, "usage")
        self.assertEqual(setkey.parse_setkey_args("  ").action, "usage")
        self.assertEqual(setkey.parse_setkey_args("off").action, "off")
        with self.assertRaises(setkey.SetKeyError):
            setkey.parse_setkey_args("off now")

    def test_update_env_text_preserves_other_lines_and_crlf(self):
        text = ("# comment\r\n"
                "export LLM_API_KEY=old\r\n"
                "OTHER=keep me\r\n"
                "LLM_API_KEY=dup\r\n"
                "LLM_MODEL=old-model\r\n")
        out = setkey.update_env_text(text, {"LLM_MODEL": "new-model", "LLM_API_KEY": "new-key",
                                            "LLM_PROVIDER": "gemini"})
        lines = out.splitlines()
        self.assertEqual(lines[0], "# comment")
        self.assertEqual(lines[1], "LLM_API_KEY=new-key")
        self.assertEqual(lines[2], "OTHER=keep me")
        self.assertEqual(lines[3], "LLM_MODEL=new-model")
        self.assertEqual(lines[4], "LLM_PROVIDER=gemini")
        self.assertEqual(len(lines), 5)
        self.assertTrue(out.endswith("\r\n"))

    def test_update_env_text_empty_creates_keys(self):
        out = setkey.update_env_text("", {"LLM_PROVIDER": "gemini", "LLM_MODEL": "m",
                                          "LLM_API_KEY": "k"})
        self.assertEqual(out, "LLM_PROVIDER=gemini\nLLM_MODEL=m\nLLM_API_KEY=k\n")
        self.assertEqual(setkey.update_env_text("", {"LLM_API_KEY": ""},
                                                append_missing=False), "")

    def test_disable_llm_key_noop_when_missing(self):
        # 이미 빈 값이면 파일을 그대로 두고 False
        self.assertEqual(setkey.disable_llm_key(self.env_path), False)
        self.assertEqual(self.env_text(), ORIGINAL_ENV)
        self.assertEqual(setkey.disable_llm_key(self.base / "missing.env"), False)
        setkey.save_llm_config(self.env_path, "gemini", GEMINI_KEY, "gemini-2.5-flash")
        self.assertEqual(setkey.disable_llm_key(self.env_path), True)
        self.assertIn("LLM_API_KEY=\n", self.env_text())
        self.assertNotIn(GEMINI_KEY, self.env_text())

    def test_resolve_model(self):
        self.assertEqual(setkey.resolve_model("gemini", None, {}), "gemini-2.5-flash")
        self.assertEqual(setkey.resolve_model("openai", None, {}), "gpt-4o-mini")
        self.assertEqual(setkey.resolve_model("gemini", "custom", {}), "custom")
        self.assertEqual(setkey.resolve_model("openai-compatible", None,
                                              {"LLM_MODEL": "kept-model"}), "kept-model")
        self.assertEqual(setkey.resolve_model("openai-compatible", None, {}), "gpt-4o-mini")

    def test_state_json_has_no_key(self):
        w = self.build()
        self.poll(w, [update(150, f"/setkey gemini {GEMINI_KEY}")])
        state = json.loads((self.base / "state.json").read_text(encoding="utf-8"))
        dumped = json.dumps(state, ensure_ascii=False)
        self.assertNotIn(GEMINI_KEY, dumped)
        self.assertNotIn(GEMINI_KEY[:8], dumped)


if __name__ == "__main__":
    unittest.main()

"""/setkey openrouter 테스트 — OPENROUTER_API_KEY 원자적 0600 저장 · 마스킹 · 허용 외 키 거부 · 비인가 chat_id 거부."""

from __future__ import annotations

import os
import stat
import tempfile
import unittest
from pathlib import Path

import fakes
import setkey
from security import SecretRedactor, collect_env_secrets
from storage import parse_env_file
from worker import Worker

TOKEN = "123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi"
CHAT_ID = "555"
GEMINI_KEY = "AIza" + "x" * 35
OPENROUTER_KEY = "sk-or-v1-" + "a1b2c3d4" * 4      # 합성 키 (실제 아님)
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


class SetKeyOpenRouterTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.env_path = self.base / ".env"
        self.env_path.write_text(ORIGINAL_ENV, encoding="utf-8")
        os.chmod(self.env_path, 0o644)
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
            return fakes.json_response({"ok": True, "result": self.batches.pop(0) if self.batches else []})
        if name == "sendMessage":
            return fakes.json_response({"ok": True, "result": {"message_id": 1}})
        if name == "deleteMessage":
            if self.delete_ok:
                return fakes.json_response({"ok": True, "result": True})
            return fakes.json_response({"ok": False, "description": "nope"}, status=400)
        if url.endswith(":generateContent"):
            return fakes.json_response({"candidates": [{"content": {"parts": [{"text": "제미니 응답"}]}}]})
        return fakes.json_response({"ok": True, "result": []})

    def build(self, env=None):
        if env is None:
            env = parse_env_file(self.env_path)
        return Worker(CONFIG, env, self.base, env_path=self.env_path, modules={},
                      transport=self.transport, now_fn=lambda: 1_800_000_000.0,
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

    # ------------------------------------------------------------------ 정상 저장

    def test_setkey_openrouter_saves_env_0600_and_keeps_llm_lines(self):
        w = self.build()
        self.poll(w, [update(10, f"/setkey openrouter {OPENROUTER_KEY}")])
        reply = self.sends()[0]
        self.assertIn("✅ OpenRouter 키 설정 완료", reply)
        self.assertIn(f"키 길이 {len(OPENROUTER_KEY)}자", reply)
        self.assertIn("원본 메시지 삭제 완료", reply)
        self.assertNotIn(OPENROUTER_KEY, reply)
        self.assertNotIn(OPENROUTER_KEY[:8], reply)
        self.assertEqual(self.deletes(), [{"chat_id": CHAT_ID, "message_id": 10}])
        text = self.env_text()
        self.assertIn(f"OPENROUTER_API_KEY={OPENROUTER_KEY}", text)
        self.assertIn("LLM_PROVIDER=\n", text)          # LLM 설정 줄은 건드리지 않음
        self.assertIn("LLM_API_KEY=\n", text)
        self.assertNotIn("LLM_API_KEY=" + OPENROUTER_KEY, text)
        for line in ("# s21-worker env", f"TELEGRAM_BOT_TOKEN={TOKEN}", f"TELEGRAM_CHAT_ID={CHAT_ID}",
                     "GITHUB_TOKEN=ghp_originalgithubtoken0123456789abcdef",
                     "# trailing comment", "WORKER_TRIGGER_ENABLED=false"):
            self.assertIn(line, text)
        self.assertEqual(stat.S_IMODE(os.stat(self.env_path).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(self.base / ".env.bak").st_mode), 0o600)
        self.assertEqual([p.name for p in self.base.iterdir() if ".tmp." in p.name], [])
        self.assertEqual(w.env.get("OPENROUTER_API_KEY"), OPENROUTER_KEY)
        self.assert_no_key_leak(OPENROUTER_KEY, w)

    def test_setkey_openrouter_updates_existing_line(self):
        custom_env = ORIGINAL_ENV + "OPENROUTER_API_KEY=sk-or-v1-oldoldoldoldold\n"
        self.env_path.write_text(custom_env, encoding="utf-8")
        w = self.build()
        self.poll(w, [update(11, f"/setkey openrouter {OPENROUTER_KEY}")])
        text = self.env_text()
        self.assertIn(f"OPENROUTER_API_KEY={OPENROUTER_KEY}", text)
        self.assertNotIn("sk-or-v1-oldoldoldoldold", text)
        self.assertEqual(text.count("OPENROUTER_API_KEY="), 1)
        self.assertEqual(stat.S_IMODE(os.stat(self.env_path).st_mode), 0o600)

    def test_setkey_openrouter_hot_reload_enables_fallback_without_restart(self):
        env = parse_env_file(self.env_path)
        env["LLM_PROVIDER"] = "gemini"
        env["LLM_MODEL"] = "gemini-2.5-flash"
        env["LLM_API_KEY"] = GEMINI_KEY
        w = self.build(env=env)
        self.assertFalse(w.llm_client.openrouter_available)
        self.poll(w, [update(20, f"/setkey openrouter {OPENROUTER_KEY}")])
        self.assertIsNotNone(w.llm_client)
        self.assertEqual(w.llm_client.config.openrouter_api_key, OPENROUTER_KEY)
        self.assertTrue(w.llm_client.openrouter_available)
        self.assertEqual(w.llm_client.config.api_key, GEMINI_KEY)   # 주 키는 그대로
        self.assert_no_key_leak(OPENROUTER_KEY, w)

    # ------------------------------------------------------------------ 마스킹

    def test_setkey_status_masks_openrouter_key(self):
        w = self.build()
        self.poll(w, [update(30, f"/setkey openrouter {OPENROUTER_KEY}")])
        self.poll(w, [update(31, "/setkey status")])
        status = self.sends()[-1]
        self.assertIn("OpenRouter: configured ****" + OPENROUTER_KEY[-4:], status)
        self.assertNotIn(OPENROUTER_KEY, status)
        self.assertNotIn(OPENROUTER_KEY[:8], status)
        self.assertEqual(status.count("not configured"), 3)
        self.assert_no_key_leak(OPENROUTER_KEY, w)

    def test_setkey_status_missing_openrouter_shows_guide(self):
        w = self.build()
        self.poll(w, [update(32, "/setkey status")])
        status = self.sends()[-1]
        self.assertIn("OpenRouter: 미설정 (/setkey openrouter <API_KEY>)", status)
        self.assertEqual(status.count("not configured"), 3)

    def test_secret_redactor_masks_openrouter_key(self):
        red = SecretRedactor()
        masked = red.redact(f"key={OPENROUTER_KEY} end")
        self.assertNotIn(OPENROUTER_KEY, masked)
        self.assertNotIn(OPENROUTER_KEY[:8], masked)
        explicit = SecretRedactor([OPENROUTER_KEY])
        self.assertNotIn(OPENROUTER_KEY, explicit.redact(f"value {OPENROUTER_KEY} end"))
        collected = collect_env_secrets({"OPENROUTER_API_KEY": OPENROUTER_KEY})
        self.assertEqual(collected, [OPENROUTER_KEY])
        self.assertNotIn(OPENROUTER_KEY, SecretRedactor(collected).redact(f"x {OPENROUTER_KEY} y"))

    # ------------------------------------------------------------------ 거부

    def test_setkey_openrouter_rejects_extra_model_arg_and_bad_format(self):
        cases = [
            f"/setkey openrouter {OPENROUTER_KEY} extra-model",
            "/setkey openrouter",
            "/setkey openrouter ",
            f"/setkey openrouter {OPENROUTER_KEY}\nGITHUB_TOKEN=evil",
            f"/setkey openrouter {OPENROUTER_KEY}\x00",
            '/setkey openrouter "fake key"',
            "/setkey openrouter bad?key",
            "/setkey openrouter " + "a" * (setkey.MAX_KEY_LENGTH + 1),
        ]
        for index, command in enumerate(cases):
            with self.subTest(command=command):
                self.env_path.write_text(ORIGINAL_ENV, encoding="utf-8")
                w = self.build()
                self.requests.clear()
                self.poll(w, [update(40 + index, command)])
                self.assertEqual(self.env_text(), ORIGINAL_ENV)
                self.assertNotIn("OPENROUTER_API_KEY", w.env)
                reply = self.sends()[0]
                self.assertTrue(reply.startswith("❌"), reply)
                self.assertNotIn(OPENROUTER_KEY, reply)
                self.assertNotIn(OPENROUTER_KEY[:8], "\n".join(self.logs))
                self.assertEqual(len(self.deletes()), 1)

    def test_setkey_rejects_key_outside_allowlist(self):
        w = self.build()
        self.poll(w, [update(60, "/setkey groq gsk_fakefakefakefakefake123456")])
        reply = self.sends()[0]
        self.assertTrue(reply.startswith("❌"), reply)
        self.assertIn("지원하지 않는 provider", reply)
        self.assertIn("openrouter", reply)             # 허용 목록 안내에 포함
        self.assertEqual(self.env_text(), ORIGINAL_ENV)
        self.assertNotIn("GROQ_API_KEY", w.env)
        with self.assertRaises(setkey.SetKeyError):
            setkey.save_service_key(self.env_path, "groq", "gsk_fakefakefakefakefake123456")
        with self.assertRaises(setkey.SetKeyError):
            setkey.save_service_values(self.env_path, {"GROQ_API_KEY": "gsk_fakefakefakefake123456"})
        with self.assertRaises(setkey.SetKeyError):
            setkey.save_service_values(self.env_path, {"OPENROUTER_API_KEY": "bad key with space"})
        self.assertEqual(self.env_text(), ORIGINAL_ENV)

    def test_setkey_openrouter_unauthorized_chat_id_rejected(self):
        w = self.build()
        self.poll(w, [update(70, f"/setkey openrouter {OPENROUTER_KEY}", chat_id="999")])
        self.assertEqual(self.sends(), [])
        self.assertEqual(self.deletes(), [])
        self.assertEqual(self.env_text(), ORIGINAL_ENV)
        reply = w.handle_setkey_message(f"openrouter {OPENROUTER_KEY}",
                                        {"message_id": 5, "chat": {"id": 999}})
        self.assertIn("⛔", reply)
        self.assertEqual(self.deletes(), [])
        self.assertEqual(self.env_text(), ORIGINAL_ENV)
        self.assertNotIn("OPENROUTER_API_KEY", w.env)
        self.assertNotIn(OPENROUTER_KEY, reply)

    def test_setkey_openrouter_usage_and_allowlist_text(self):
        self.assertIn("openrouter: /setkey openrouter <API_KEY>", setkey.USAGE_TEXT)
        self.assertIn("openrouter", setkey.SERVICE_PROVIDERS_TEXT)
        self.assertEqual(setkey.SERVICE_ENV_KEYS["openrouter"], "OPENROUTER_API_KEY")
        req = setkey.parse_setkey_args(f"OpenRouter {OPENROUTER_KEY}")
        self.assertEqual((req.action, req.provider, req.model), ("set", "openrouter", None))

    def test_delete_failure_still_saves_without_leak(self):
        self.delete_ok = False
        w = self.build()
        self.poll(w, [update(80, f"/setkey openrouter {OPENROUTER_KEY}")])
        reply = self.sends()[0]
        self.assertIn("메시지 삭제 실패 — 직접 삭제 권장", reply)
        self.assertNotIn(OPENROUTER_KEY, reply)
        self.assertIn(f"OPENROUTER_API_KEY={OPENROUTER_KEY}", self.env_text())
        self.assertEqual(stat.S_IMODE(os.stat(self.env_path).st_mode), 0o600)
        self.assertIn("setkey: source message deletion failed", "\n".join(self.logs))
        self.assert_no_key_leak(OPENROUTER_KEY, w)


if __name__ == "__main__":
    unittest.main()

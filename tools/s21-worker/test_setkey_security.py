"""/setkey 보안 강화 테스트 — 키 마스킹 · /setkey status · 삭제 실패 로그 · .env 0600·백업·cleanup."""

from __future__ import annotations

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
FAKE_KEY = "AIza" + "TESTFAKEKEY1234567890abcdefghijk"          # 합성 키 (실제 아님)
FAKE_OPENAI = "sk-" + "TESTFAKEOPENAIKEY0123456789abcdef"
ORIGINAL_ENV = (
    "# s21-worker env\n"
    f"TELEGRAM_BOT_TOKEN={TOKEN}\n"
    f"TELEGRAM_CHAT_ID={CHAT_ID}\n"
    "LLM_PROVIDER=\n"
    "LLM_API_KEY=\n"
)
CONFIG = {
    "poll_slice_seconds": 1, "modules": {},
    "security": {"allow_hosts": ["narcion-spec.github.io"]},
    "commands": {"enabled": False},
    "telegram_commands": {"enabled": True},
    "auto_update": {"enabled": False},
    "remote_config": {"enabled": False},
}


def update(update_id: int, text: str):
    return {"update_id": update_id,
            "message": {"message_id": update_id, "chat": {"id": int(CHAT_ID)}, "text": text}}


class SetKeySecurityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.env_path = self.base / ".env"
        self.env_path.write_text(ORIGINAL_ENV, encoding="utf-8")
        os.chmod(self.env_path, 0o600)
        self.logs = []
        self.requests = []
        self.delete_ok = True
        self.batches = []
        self.transport = fakes.FakeTransport(self._handle)

    def tearDown(self):
        self.tmp.cleanup()

    def _handle(self, method, url, headers, body, timeout):
        self.requests.append({"url": url, "body": body})
        name = url.rsplit("/", 1)[-1]
        if name == "getUpdates":
            return fakes.json_response({"ok": True, "result": self.batches.pop(0) if self.batches else []})
        if name == "sendMessage":
            return fakes.json_response({"ok": True, "result": {"message_id": 1}})
        if name == "deleteMessage":
            if self.delete_ok:
                return fakes.json_response({"ok": True, "result": True})
            return fakes.json_response({"ok": False, "description": "nope"}, status=400)
        return fakes.json_response({"ok": True, "result": []})

    def build(self, env=None, env_path=None):
        if env is None:
            env = parse_env_file(self.env_path)
        return Worker(CONFIG, env, self.base, env_path=env_path or self.env_path, modules={},
                      transport=self.transport, now_fn=lambda: 1_800_000_000.0,
                      resolver=fakes.public_resolver, log=self.logs.append)

    def poll(self, worker, messages):
        self.batches.append(list(messages))
        worker.run_once(poll_telegram=True)

    def sends(self):
        return [r["body"]["text"] for r in self.requests if "/sendMessage" in r["url"]]

    # ------------------------------------------------------------------ 마스킹

    def test_mask_key_only_last_four_digits(self):
        self.assertEqual(setkey.mask_key(FAKE_KEY), "****" + FAKE_KEY[-4:])
        self.assertEqual(setkey.mask_key("short"), "****")
        self.assertEqual(setkey.mask_key(""), "")
        masked = setkey.mask_key(FAKE_KEY)
        self.assertNotIn(FAKE_KEY[:8], masked)
        self.assertNotIn(FAKE_KEY[:-4], masked)

    def test_setkey_status_text_all_providers(self):
        text = setkey.setkey_status_text({"LLM_PROVIDER": "gemini", "LLM_API_KEY": FAKE_KEY})
        self.assertIn("LLM keys", text)
        self.assertIn("Gemini: configured ****" + FAKE_KEY[-4:], text)
        self.assertIn("OpenAI: not configured", text)
        self.assertIn("OpenAI-compatible: not configured", text)
        self.assertNotIn(FAKE_KEY, text)
        self.assertNotIn(FAKE_KEY[:8], text)
        compat = setkey.setkey_status_text({"LLM_PROVIDER": "openai-compatible",
                                            "LLM_API_KEY": FAKE_OPENAI})
        self.assertIn("OpenAI-compatible: configured ****" + FAKE_OPENAI[-4:], compat)
        self.assertIn("Gemini: not configured", compat)
        none = setkey.setkey_status_text({})
        self.assertEqual(none.count("not configured"), 3)

    def test_setkey_status_command_replies_masked_and_deletes_message(self):
        w = self.build({"TELEGRAM_BOT_TOKEN": TOKEN, "TELEGRAM_CHAT_ID": CHAT_ID,
                        "LLM_PROVIDER": "gemini", "LLM_API_KEY": FAKE_KEY})
        self.poll(w, [update(1, "/setkey status")])
        reply = self.sends()[0]
        self.assertIn("Gemini: configured ****" + FAKE_KEY[-4:], reply)
        self.assertIn("OpenAI: not configured", reply)
        self.assertNotIn(FAKE_KEY, reply)
        self.assertNotIn(FAKE_KEY[:8], reply)
        self.assertEqual(len([r for r in self.requests if "/deleteMessage" in r["url"]]), 1)
        joined = "\n".join(self.logs)
        self.assertNotIn(FAKE_KEY, joined)
        self.assertNotIn(FAKE_KEY[:8], joined)
        # usage 안내에 status 가 포함
        self.assertIn("/setkey status", setkey.USAGE_TEXT)
        self.assertEqual(setkey.parse_setkey_args("status").action, "status")

    def test_parse_status_does_not_break_other_forms(self):
        self.assertEqual(setkey.parse_setkey_args("STATUS").action, "status")
        self.assertEqual(setkey.parse_setkey_args("off").action, "off")
        with self.assertRaises(setkey.SetKeyError):
            setkey.parse_setkey_args("status extra")

    # ------------------------------------------------------------------ 삭제 실패 로그

    def test_delete_failure_logs_fixed_message_without_payload(self):
        self.delete_ok = False
        w = self.build()
        self.poll(w, [update(10, f"/setkey gemini {FAKE_KEY}")])
        joined = "\n".join(self.logs)
        self.assertIn("setkey: source message deletion failed", joined)
        self.assertNotIn(FAKE_KEY, joined)
        self.assertNotIn(FAKE_KEY[:8], joined)
        self.assertIn("메시지 삭제 실패", self.sends()[0])
        # 저장은 되고 0600 유지
        self.assertIn(f"LLM_API_KEY={FAKE_KEY}", self.env_path.read_text(encoding="utf-8"))
        self.assertEqual(stat.S_IMODE(os.stat(self.env_path).st_mode), 0o600)

    # ------------------------------------------------------------------ .env 저장 안전성

    def test_atomic_write_env_creates_0600_backup_and_no_temp_left(self):
        old_text = self.env_path.read_text(encoding="utf-8")
        setkey.atomic_write_env(self.env_path, old_text + "NEW=1\n")
        self.assertEqual(stat.S_IMODE(os.stat(self.env_path).st_mode), 0o600)
        backup = self.base / ".env.bak"
        self.assertTrue(backup.exists())
        self.assertEqual(backup.read_text(encoding="utf-8"), old_text)
        self.assertEqual(stat.S_IMODE(os.stat(backup).st_mode), 0o600)
        leftovers = [p.name for p in self.base.iterdir() if ".tmp." in p.name]
        self.assertEqual(leftovers, [])

    def test_atomic_write_env_failure_cleans_temp_and_keeps_original(self):
        old_text = self.env_path.read_text(encoding="utf-8")
        original_replace = os.replace

        def boom(src, dst):
            raise OSError("simulated replace failure")

        setkey.os.replace = boom
        try:
            with self.assertRaises(setkey.SetKeyError) as ctx:
                setkey.atomic_write_env(self.env_path, old_text + f"LLM_API_KEY={FAKE_KEY}\n")
        finally:
            setkey.os.replace = original_replace
        self.assertNotIn(FAKE_KEY, str(ctx.exception))
        self.assertEqual(self.env_path.read_text(encoding="utf-8"), old_text)
        leftovers = [p.name for p in self.base.iterdir() if ".tmp." in p.name]
        self.assertEqual(leftovers, [])

    def test_save_llm_config_keeps_env_0600_and_preserves_other_lines(self):
        setkey.save_llm_config(self.env_path, "gemini", FAKE_KEY, "gemini-2.5-flash")
        text = self.env_path.read_text(encoding="utf-8")
        self.assertIn(f"LLM_API_KEY={FAKE_KEY}", text)
        self.assertIn(f"TELEGRAM_BOT_TOKEN={TOKEN}", text)
        self.assertEqual(stat.S_IMODE(os.stat(self.env_path).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(self.base / ".env.bak").st_mode), 0o600)


if __name__ == "__main__":
    unittest.main()

"""`.env` 권한 자동 검사 테스트 — != 0600 경고 + 자동 0600 수정, 실패 시 고정 경고문만."""

from __future__ import annotations

import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import fakes
import setkey
from storage import parse_env_file
from worker import Worker

FAKE_KEY = "AIzaTESTFAKEKEY1234567890abcdefghijk"
ENV_TEXT = ("TELEGRAM_BOT_TOKEN=123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi\n"
            "TELEGRAM_CHAT_ID=555\n"
            f"LLM_PROVIDER=gemini\n"
            f"LLM_API_KEY={FAKE_KEY}\n")
CONFIG = {
    "poll_slice_seconds": 1, "modules": {},
    "commands": {"enabled": False}, "telegram_commands": {"enabled": False},
    "auto_update": {"enabled": False}, "remote_config": {"enabled": False},
}


class EnvPermissionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.env_path = self.base / ".env"
        self.env_path.write_text(ENV_TEXT, encoding="utf-8")
        self.logs = []

    def tearDown(self):
        self.tmp.cleanup()

    def build(self):
        env = parse_env_file(self.env_path)
        return Worker(CONFIG, env, self.base, env_path=self.env_path, modules={},
                      transport=fakes.FakeTransport(lambda *a: fakes.json_response({})),
                      now_fn=lambda: 1_800_000_000.0,
                      resolver=fakes.public_resolver, log=self.logs.append)

    def test_worker_start_fixes_insecure_env_to_0600_with_warning(self):
        os.chmod(self.env_path, 0o644)
        w = self.build()
        self.assertEqual(stat.S_IMODE(os.stat(self.env_path).st_mode), 0o600)
        joined = "\n".join(self.logs)
        self.assertIn(".env permissions", joined)
        self.assertIn("fixed to 0600", joined)
        self.assertNotIn(FAKE_KEY, joined)
        self.assertNotIn(FAKE_KEY[:8], joined)
        self.assertIsNotNone(w)

    def test_secure_env_emits_no_warning(self):
        os.chmod(self.env_path, 0o600)
        self.build()
        self.assertEqual(self.logs, [])

    def test_fix_failure_logs_fixed_warning_only_without_key(self):
        os.chmod(self.env_path, 0o644)
        with mock.patch.object(setkey.os, "chmod", side_effect=PermissionError("denied")):
            self.build()
        self.assertIn("WARNING: .env permissions are not secure", self.logs)
        joined = "\n".join(self.logs)
        self.assertNotIn(FAKE_KEY, joined)
        self.assertNotIn(FAKE_KEY[:8], joined)
        # 내용은 그대로 — 권한 실패가 파일을 손상시키지 않는다
        self.assertEqual(self.env_path.read_text(encoding="utf-8"), ENV_TEXT)

    def test_missing_env_is_silent(self):
        missing = self.base / "none.env"
        w = Worker(CONFIG, {}, self.base, env_path=missing, modules={},
                   transport=fakes.FakeTransport(lambda *a: fakes.json_response({})),
                   now_fn=lambda: 1_800_000_000.0, log=self.logs.append)
        self.assertEqual(self.logs, [])
        self.assertIsNotNone(w)

    def test_check_env_permissions_return_shape(self):
        os.chmod(self.env_path, 0o640)
        result = setkey.check_env_permissions(self.env_path, fix=False)
        self.assertEqual(result, {"exists": True, "mode": 0o640, "secure": False, "fixed": False})
        fixed = setkey.check_env_permissions(self.env_path)
        self.assertTrue(fixed["secure"])
        self.assertTrue(fixed["fixed"])
        again = setkey.check_env_permissions(self.env_path)
        self.assertTrue(again["secure"])
        self.assertFalse(again["fixed"])
        self.assertEqual(setkey.check_env_permissions(self.base / "nope.env")["exists"], False)


if __name__ == "__main__":
    unittest.main()

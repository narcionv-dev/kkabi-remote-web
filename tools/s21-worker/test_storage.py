"""storage.py 테스트 — .env 파싱 · atomic 상태 저장 · 손상 상태 격리."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

import storage


class StorageTests(unittest.TestCase):
    def test_parse_env_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / ".env"
            path.write_text(
                "# comment\nGITHUB_TOKEN=abc\nx=1\nexport TELEGRAM_CHAT_ID=\"123\"\n"
                "bad key=no\nQUOTED='hello world'\n", encoding="utf-8")
            env = storage.parse_env_file(path)
            self.assertEqual(env["GITHUB_TOKEN"], "abc")
            self.assertEqual(env["TELEGRAM_CHAT_ID"], "123")
            self.assertEqual(env["QUOTED"], "hello world")
            self.assertNotIn("bad key", env)

    def test_load_env_process_overrides_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / ".env"
            path.write_text("A=file\nB=file\n", encoding="utf-8")
            env = storage.load_env(path, {"A": "process"})
            self.assertEqual(env["A"], "process")
            self.assertEqual(env["B"], "file")

    def test_atomic_write_json_replaces_and_leaves_no_tmp(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            storage.atomic_write_json(path, {"b": 1, "a": 2})
            data = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(data, {"a": 2, "b": 1})
            leftovers = [p.name for p in Path(tmp).iterdir() if ".tmp." in p.name]
            self.assertEqual(leftovers, [])
            storage.atomic_write_json(path, {"a": 3})
            self.assertEqual(json.loads(path.read_text(encoding="utf-8")), {"a": 3})

    def test_load_json_state_missing_uses_default(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            data = storage.load_json_state(path, lambda: {"x": 1})
            self.assertEqual(data, {"x": 1})
            self.assertFalse(path.exists())

    def test_corrupt_state_quarantined(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            path.write_text("{broken json", encoding="utf-8")
            data = storage.load_json_state(path, lambda: {"fresh": True})
            self.assertEqual(data, {"fresh": True})
            self.assertTrue((Path(tmp) / "state.json.corrupt").exists())

    def test_load_config_file_rejects_non_object(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            path.write_text("[1,2]", encoding="utf-8")
            with self.assertRaises(storage.StorageError):
                storage.load_config_file(path)

    def test_load_config_file_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(storage.StorageError):
                storage.load_config_file(Path(tmp) / "missing.json")


if __name__ == "__main__":
    unittest.main()

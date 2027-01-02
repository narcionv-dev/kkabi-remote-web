"""텔레그램 `/flag` Issue 큐 ON/OFF 토글 테스트.

- flag_store allowlist: `issue_queue.enabled` 는 boolean(True/False)만 허용 (문자열 "true" 거부)
- `/flag` 1탭 버튼(flag:4:on/off) → 원자적 저장·감사·런타임 즉시 반영
- ON: IssueQueue 초기화 + 폴링 시작 / OFF: 폴링 즉시 중단
- 재시작 시 config.json 의 flag_store 값으로 ON/OFF 복원
- 비인가 chat_id 는 조용히 무시, repo 없음/형식 오류는 fail-closed(네트워크 0회)
"""

from __future__ import annotations

import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from urllib import parse as urlparse

import fakes
import telegram_bot
import worker as worker_mod
from modules import flag_store
from modules.flag_store import FLAG_ALLOWLIST, ISSUE_QUEUE_FLAG_KEY, FlagError, FlagStore
from telegram_bot import build_flag_keyboard, parse_flag_callback
from worker import Worker, load_worker_config

TG_TOKEN = "123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi"
GITHUB_TOKEN = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
CHAT_ID = "777001"
QUEUE_REPO = "narcionv-dev/s21-task-queue"
NOW = 1_800_000_000.0

BASE_CONFIG = {
    "version": 1,
    "poll_slice_seconds": 1,
    "modules": {},
    "commands": {"enabled": False},
    "telegram_commands": {"enabled": True},
    "auto_update": {"enabled": False},
    "remote_config": {"enabled": False},
    "self_update": {"enabled": False},
    "issue_queue": {
        "enabled": False,
        "repo": QUEUE_REPO,
        "poll_interval_seconds": 60,
    },
}


def callback_update(update_id: int, data: str, chat_id=CHAT_ID, cb_id: str = None):
    return {"update_id": update_id,
            "callback_query": {"id": cb_id or f"cb-{update_id}", "from": {"id": 1},
                               "data": data,
                               "message": {"message_id": 100,
                                           "chat": {"id": int(chat_id) if str(chat_id).isdigit() else chat_id}}}}


class FlagWorld:
    """텔레그램 getUpdates/sendMessage + GitHub Issue 큐 최소 목."""

    def __init__(self, update_batches, *, private=True):
        self.batches = list(update_batches)
        self.private = private
        self.requests = []
        self.github_calls = []

    def handler(self, method, url, headers, body, timeout):
        parsed = urlparse.urlsplit(url)
        if "api.telegram.org" in parsed.netloc:
            action = parsed.path.rsplit("/", 1)[-1]
            self.requests.append({"action": action, "body": body})
            if action == "getUpdates":
                batch = self.batches.pop(0) if self.batches else []
                return fakes.json_response({"ok": True, "result": batch})
            if action in ("sendMessage", "answerCallbackQuery", "deleteMessage"):
                return fakes.json_response({"ok": True, "result": {"message_id": 1}})
            return fakes.json_response({"ok": False}, status=404)
        self.github_calls.append({"method": method, "path": parsed.path,
                                  "query": parsed.query, "body": body})
        if method == "GET" and parsed.path == f"/repos/{QUEUE_REPO}":
            return fakes.json_response({"full_name": QUEUE_REPO, "private": self.private})
        if method == "GET" and parsed.path == f"/repos/{QUEUE_REPO}/issues":
            return fakes.json_response([], status=200, headers={"ETag": '"list-1"'})
        raise AssertionError(f"unexpected request: {method} {url}")

    def bodies(self, action):
        return [r["body"] for r in self.requests if r["action"] == action]

    def sends(self):
        return self.bodies("sendMessage")


class IssueQueueFlagStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.config_path = self.base / "config.json"
        self.config_path.write_text(json.dumps(BASE_CONFIG, ensure_ascii=False, indent=2),
                                    encoding="utf-8")
        self.store = FlagStore(self.config_path)

    def tearDown(self):
        self.tmp.cleanup()

    def read_config(self):
        return json.loads(self.config_path.read_text(encoding="utf-8"))

    def test_issue_queue_key_is_boolean_allowlist(self):
        self.assertEqual(ISSUE_QUEUE_FLAG_KEY, "issue_queue.enabled")
        self.assertEqual(FLAG_ALLOWLIST[ISSUE_QUEUE_FLAG_KEY], ("issue_queue", "enabled"))
        self.assertIn(ISSUE_QUEUE_FLAG_KEY, flag_store.FLAG_KEYS)
        self.assertEqual(flag_store.validate_flag_key(ISSUE_QUEUE_FLAG_KEY),
                         ISSUE_QUEUE_FLAG_KEY)
        doc = self.read_config()
        self.assertIs(flag_store.read_flag(doc, ISSUE_QUEUE_FLAG_KEY), False)
        doc["issue_queue"]["enabled"] = "true"
        self.assertIsNone(flag_store.read_flag(doc, ISSUE_QUEUE_FLAG_KEY))

    def test_set_flag_accepts_true_false_and_rejects_non_bool(self):
        before = self.config_path.read_bytes()
        for bad in ("true", "false", "on", "off", 1, 0, None, [], {}):
            with self.subTest(bad=bad):
                with self.assertRaises(FlagError):
                    self.store.set_flag(ISSUE_QUEUE_FLAG_KEY, bad)
        self.assertEqual(self.config_path.read_bytes(), before)
        self.assertFalse((self.base / "state").exists())

        result = self.store.set_flag(ISSUE_QUEUE_FLAG_KEY, True)
        self.assertTrue(result["changed"])
        self.assertIs(result["old"], False)
        self.assertIs(result["new"], True)
        self.assertIs(self.read_config()["issue_queue"]["enabled"], True)
        self.assertEqual(self.config_path.stat().st_mode & 0o777, 0o600)
        audit = self.store.load_audit()
        self.assertEqual(len(audit), 1)
        self.assertEqual(audit[-1]["key"], ISSUE_QUEUE_FLAG_KEY)
        self.assertIs(audit[-1]["old"], False)
        self.assertIs(audit[-1]["new"], True)

        result2 = self.store.set_flag(ISSUE_QUEUE_FLAG_KEY, False)
        self.assertTrue(result2["changed"])
        self.assertIs(result2["old"], True)
        self.assertIs(result2["new"], False)
        self.assertIs(self.read_config()["issue_queue"]["enabled"], False)
        self.assertEqual(len(self.store.load_audit()), 2)
        self.assertNotIn(GITHUB_TOKEN, (self.base / "state" / "flag_audit.jsonl").read_text(encoding="utf-8"))


class IssueQueueFlagKeyboardTests(unittest.TestCase):
    def test_issue_queue_button_uses_existing_flag_row_layout(self):
        keyboard = build_flag_keyboard({
            "issue_queue.enabled": False,
            flag_store.LIMIT_FLAG_KEY: 20,
        })
        rows = keyboard["inline_keyboard"]
        self.assertEqual(len(rows), 14)  # boolean 13종 + 한도 버튼
        issue_button = rows[4][0]
        self.assertEqual(issue_button["callback_data"], "flag:4:on")
        self.assertIn("Issue 큐", issue_button["text"])
        self.assertTrue(issue_button["text"].startswith("⚪ "))
        self.assertTrue(issue_button["text"].endswith(" OFF"))
        self.assertEqual(parse_flag_callback(issue_button["callback_data"]),
                         (ISSUE_QUEUE_FLAG_KEY, "on"))

        on_keyboard = build_flag_keyboard({"issue_queue.enabled": True})
        on_button = on_keyboard["inline_keyboard"][4][0]
        self.assertEqual(on_button["callback_data"], "flag:4:off")
        self.assertTrue(on_button["text"].startswith("🟢 "))
        self.assertTrue(on_button["text"].endswith(" ON"))
        self.assertEqual(parse_flag_callback(on_button["callback_data"]),
                         (ISSUE_QUEUE_FLAG_KEY, "off"))
        self.assertIsNone(parse_flag_callback("flag:13:on"))


class IssueQueueFlagWorkerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.config_path = self.base / "config.json"
        self.config_path.write_text(json.dumps(BASE_CONFIG, ensure_ascii=False, indent=2),
                                    encoding="utf-8")
        self.env = {"TELEGRAM_BOT_TOKEN": TG_TOKEN, "TELEGRAM_CHAT_ID": CHAT_ID,
                    "GITHUB_TOKEN": GITHUB_TOKEN}
        self.logs = []
        self.now = NOW

    def tearDown(self):
        self.tmp.cleanup()

    def read_config(self):
        return json.loads(self.config_path.read_text(encoding="utf-8"))

    def audit(self):
        return FlagStore(self.config_path, self.base / "state" / "flag_audit.jsonl").load_audit()

    def button_map(self, body):
        return {b["callback_data"]: b["text"]
                for row in body["reply_markup"]["inline_keyboard"] for b in row}

    def make_worker(self, batches, *, config=None, private=True):
        self.world = FlagWorld(batches, private=private)
        transport = fakes.FakeTransport(self.world.handler)
        cfg = copy.deepcopy(self.read_config() if config is None else config)
        return Worker(cfg, self.env, self.base, modules={}, config_path=self.config_path,
                      transport=transport, now_fn=lambda: self.now,
                      sleep_fn=lambda s: None, log=self.logs.append)

    def test_callback_on_initializes_polls_and_off_stops_polling(self):
        w = self.make_worker([[callback_update(1, "flag:4:on", cb_id="iq-on")]])
        self.assertIsNone(w.issue_queue)
        self.assertEqual(w.poll_telegram(timeout=0), 1)

        sends = self.world.sends()
        self.assertEqual(len(sends), 1)
        self.assertIn("✅ issue_queue.enabled: off → on", sends[0]["text"])
        self.assertIn("즉시 반영", sends[0]["text"])
        self.assertIs(self.read_config()["issue_queue"]["enabled"], True)
        self.assertIs(w.config["issue_queue"]["enabled"], True)
        self.assertIsNotNone(w.issue_queue)
        self.assertIs(w.issue_queue.enabled, True)
        self.assertEqual(w.issue_queue.settings["repo"], QUEUE_REPO)
        self.assertEqual(w.issue_queue.state_path, self.base / "state" / "issue_queue.json")
        self.assertIn("Issue 큐(s21-task): 활성", w.status_text())
        self.assertIn("Issue 큐", self.button_map(sends[0])["flag:4:off"])
        self.assertTrue(self.button_map(sends[0])["flag:4:off"].startswith("🟢 "))
        audit = self.audit()
        self.assertEqual(len(audit), 1)
        self.assertEqual(audit[-1]["key"], ISSUE_QUEUE_FLAG_KEY)
        self.assertIs(audit[-1]["old"], False)
        self.assertIs(audit[-1]["new"], True)

        # ON 직후 폴링 1회 — Issue 목록 조회 + 비공개 저장소 확인(fail-closed 유지)
        summary = w.run_once(poll_telegram=False)
        self.assertEqual(summary["issue_queue"]["status"], "no_task")
        paths = [c["path"] for c in self.world.github_calls]
        self.assertIn(f"/repos/{QUEUE_REPO}/issues", paths)
        self.assertIn(f"/repos/{QUEUE_REPO}", paths)
        self.assertNotIn(GITHUB_TOKEN, "\n".join(self.logs))

        # OFF 탭 — 즉시 폴링 중단
        self.world.batches.append([callback_update(2, "flag:4:off", cb_id="iq-off")])
        self.assertEqual(w.poll_telegram(timeout=0), 1)
        body2 = self.world.sends()[1]
        self.assertIn("✅ issue_queue.enabled: on → off", body2["text"])
        self.assertIn("즉시 반영", body2["text"])
        self.assertIsNone(w.issue_queue)
        self.assertIs(self.read_config()["issue_queue"]["enabled"], False)
        self.assertIs(w.config["issue_queue"]["enabled"], False)
        self.assertNotIn("Issue 큐(s21-task): 활성", w.status_text())
        self.assertIn("flag:4:on", self.button_map(body2))

        self.now += 120
        before = len(self.world.github_calls)
        summary2 = w.run_once(poll_telegram=False)
        self.assertNotIn("issue_queue", summary2)
        self.assertEqual(len(self.world.github_calls), before)
        self.assertEqual(len(self.audit()), 2)

    def test_persisted_flag_restored_on_restart_with_stale_config(self):
        w = self.make_worker([[callback_update(1, "flag:4:on", cb_id="iq-on")]])
        self.assertEqual(w.poll_telegram(timeout=0), 1)
        self.assertIs(self.read_config()["issue_queue"]["enabled"], True)

        stale_off = copy.deepcopy(BASE_CONFIG)  # 재시작 시 넘긴 config 사본은 아직 off
        self.assertIs(stale_off["issue_queue"]["enabled"], False)
        w2 = self.make_worker([], config=stale_off)
        self.assertIs(w2.config["issue_queue"]["enabled"], True)
        self.assertIs(w2._base_config["issue_queue"]["enabled"], True)
        self.assertIsNotNone(w2.issue_queue)
        self.assertIs(w2.issue_queue.enabled, True)
        self.assertEqual(w2.issue_queue.settings["repo"], QUEUE_REPO)

        # 재시작 뒤 OFF 로 저장하면, 다음 재시작에 stale on config 를 넘겨도 off 유지
        self.world.batches.append([callback_update(2, "flag:4:off", cb_id="iq-off")])
        self.assertEqual(w2.poll_telegram(timeout=0), 1)
        self.assertIs(self.read_config()["issue_queue"]["enabled"], False)
        stale_on = copy.deepcopy(BASE_CONFIG)
        stale_on["issue_queue"]["enabled"] = True
        w3 = self.make_worker([], config=stale_on)
        self.assertIs(w3.config["issue_queue"]["enabled"], False)
        self.assertIsNone(w3.issue_queue)

    def test_toggle_on_without_issue_queue_section_uses_default_repo_after_restart(self):
        # S21 실제 시나리오: config.json 에 issue_queue 섹션 자체가 없음 → load_worker_config 가
        # DEFAULT_CONFIG 의 기본 repo 로 deep-merge 하고, /flag ON 은 enabled 만 추가로 저장한다.
        doc = copy.deepcopy(BASE_CONFIG)
        doc.pop("issue_queue")
        self.config_path.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
        self.world = FlagWorld([[callback_update(1, "flag:4:on", cb_id="iq-on")]])
        transport = fakes.FakeTransport(self.world.handler)
        cfg = load_worker_config(self.config_path)
        self.assertEqual(cfg["issue_queue"]["repo"], QUEUE_REPO)
        w = Worker(cfg, self.env, self.base, modules={}, config_path=self.config_path,
                   transport=transport, now_fn=lambda: self.now, sleep_fn=lambda s: None,
                   log=self.logs.append)
        self.assertEqual(w.poll_telegram(timeout=0), 1)
        self.assertIs(self.read_config()["issue_queue"]["enabled"], True)
        self.assertNotIn("repo", self.read_config()["issue_queue"])
        self.assertIsNotNone(w.issue_queue)
        self.assertIs(w.issue_queue.enabled, True)
        self.assertEqual(w.issue_queue.settings["repo"], QUEUE_REPO)
        summary = w.run_once(poll_telegram=False)
        self.assertEqual(summary["issue_queue"]["status"], "no_task")
        paths = [c["path"] for c in self.world.github_calls]
        self.assertIn(f"/repos/{QUEUE_REPO}/issues", paths)
        self.assertIn(f"/repos/{QUEUE_REPO}", paths)
        # 재시작: config.json(enabled=true, repo 없음)을 새로 deep-merge 해도 같은 기본 repo 로 폴링된다.
        self.world.batches = []
        w2 = Worker(load_worker_config(self.config_path), self.env, self.base, modules={},
                    config_path=self.config_path, transport=transport, now_fn=lambda: self.now + 120,
                    sleep_fn=lambda s: None, log=self.logs.append)
        self.assertIsNotNone(w2.issue_queue)
        self.assertIs(w2.issue_queue.enabled, True)
        self.assertEqual(w2.issue_queue.settings["repo"], QUEUE_REPO)

    def test_toggle_on_with_empty_or_invalid_repo_fails_closed_without_network(self):
        for repo in ("", "../evil", "bad/repo/extra"):
            with self.subTest(repo=repo):
                cfg = copy.deepcopy(BASE_CONFIG)
                cfg["issue_queue"]["repo"] = repo
                self.config_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2),
                                            encoding="utf-8")
                w = self.make_worker([[callback_update(1, "flag:4:on", cb_id="iq-on")]])
                self.assertEqual(w.poll_telegram(timeout=0), 1)
                self.assertIsNotNone(w.issue_queue)
                self.assertIs(w.issue_queue.enabled, True)
                self.assertEqual(w.issue_queue.settings["repo"], "")
                summary = w.run_once(poll_telegram=False)
                self.assertEqual(summary["issue_queue"]["status"], "no_repo")
                self.assertEqual(self.world.github_calls, [])

    def test_private_repo_check_stays_fail_closed_when_toggled_on(self):
        w = self.make_worker([[callback_update(1, "flag:4:on", cb_id="iq-on")]], private=False)
        self.assertEqual(w.poll_telegram(timeout=0), 1)
        self.assertIs(w.issue_queue.enabled, True)
        summary = w.run_once(poll_telegram=False)
        self.assertEqual(summary["issue_queue"]["status"], "rejected")
        # 비공개 확인 실패 시 어떤 라벨 부착·미니코더 실행도 없다.
        self.assertFalse(any(c["method"] != "GET" for c in self.world.github_calls))

    def test_init_failure_is_safe_and_does_not_claim_immediate_apply(self):
        with mock.patch.object(worker_mod, "IssueQueue", side_effect=RuntimeError("bad")):
            w = self.make_worker([[callback_update(1, "flag:4:on", cb_id="iq-on")]])
            self.assertEqual(w.poll_telegram(timeout=0), 1)
        self.assertIsNone(w.issue_queue)
        body = self.world.sends()[0]
        self.assertIn("issue_queue.enabled: off → on", body["text"])
        self.assertIn("재시작 후 반영", body["text"])
        self.assertIs(self.read_config()["issue_queue"]["enabled"], True)
        self.assertTrue(any("issue_queue init failed: RuntimeError" in line for line in self.logs))

    def test_unauthorized_chat_callback_and_text_are_ignored(self):
        w = self.make_worker([[callback_update(1, "flag:4:on", chat_id="999999", cb_id="x")]])
        before = self.config_path.read_bytes()
        self.assertEqual(w.poll_telegram(timeout=0), 0)
        self.assertEqual(self.world.sends(), [])
        self.assertEqual(self.world.bodies("answerCallbackQuery"), [])
        self.assertEqual(w.bot.unauthorized_ignored, 1)
        self.assertIsNone(w.issue_queue)
        self.assertIs(w._bot_dispatchers()["flag"](
            "issue_queue.enabled on", {"chat": {"id": 999999}}), "")
        self.assertIs(w._bot_dispatchers()["flag"](ISSUE_QUEUE_FLAG_KEY + " on", None), "")
        self.assertEqual(self.config_path.read_bytes(), before)
        self.assertEqual(self.audit(), [])


if __name__ == "__main__":
    unittest.main()

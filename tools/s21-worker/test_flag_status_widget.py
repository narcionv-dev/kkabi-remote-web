"""텔레그램 `/flag` status-widget 저장소 허용 ON/OFF 토글 테스트.

- flag_store allowlist: `mini_coder.allow_status_widget` 는 boolean(True/False)만 허용 · 기존 6종 뒤 index 6
- `/flag` 1탭 버튼(flag:6:on/off) — `🟢 status-widget ON` / `⚪ status-widget OFF`
- ON: 런타임 `mini_coder.allowed_repos["status-widget"] = "narcionv-dev/kkabi-status-widget-android"` 보강
  (기존 remote·ai-office 등 다른 alias 유지 · config.json 원문 allowed_repos 는 불변)
- OFF: 토글이 넣을 수 있는 값일 때만 제거 · 사용자가 직접 둔 alias/값은 존중
- 기본값 false(보수적 fail-closed) · 재시작 시 config.json 저장값 복원 · ai-office 토글과 독립
- 비인가 chat_id 는 조용히 무시 · `/task status` 허용 저장소 표시 확인
"""

from __future__ import annotations

import copy
import json
import tempfile
import unittest
from pathlib import Path
from urllib import parse as urlparse

import fakes
import telegram_bot
from modules import flag_store
from modules.flag_store import (
    AI_OFFICE_FLAG_KEY,
    FLAG_ALLOWLIST,
    FLAG_KEYS,
    STATUS_WIDGET_ALIAS,
    STATUS_WIDGET_FLAG_KEY,
    STATUS_WIDGET_REPO,
    FlagError,
    FlagStore,
)
from telegram_bot import build_flag_keyboard, parse_flag_callback
from worker import Worker, load_worker_config

TG_TOKEN = "123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi"
CHAT_ID = "777001"
NOW = 1_800_000_000.0
REMOTE_ALIAS = "remote"

BASE_CONFIG = {
    "version": 1,
    "poll_slice_seconds": 1,
    "modules": {},
    "commands": {"enabled": False},
    "telegram_commands": {"enabled": True},
    "auto_update": {"enabled": False},
    "remote_config": {"enabled": False},
    "self_update": {"enabled": False},
    "mini_coder": {
        "enabled": True,
        "allowed_repos": {
            REMOTE_ALIAS: {"repo": "narcionv-dev/kkabi-remote-web",
                           "test_profile": "python_unittest"},
        },
        "allow_ai_office": False,
        "allow_status_widget": False,
    },
}


def callback_update(update_id: int, data: str, chat_id=CHAT_ID, cb_id: str = None):
    return {"update_id": update_id,
            "callback_query": {"id": cb_id or f"cb-{update_id}", "from": {"id": 1},
                               "data": data,
                               "message": {"message_id": 100,
                                           "chat": {"id": int(chat_id) if str(chat_id).isdigit() else chat_id}}}}
def text_update(update_id: int, text: str, chat_id=CHAT_ID):
    return {"update_id": update_id,
            "message": {"message_id": update_id,
                        "chat": {"id": int(chat_id) if str(chat_id).isdigit() else chat_id},
                        "text": text}}


class FlagWorld:
    """텔레그램 getUpdates/sendMessage 최소 목 (GitHub 호출 없음)."""

    def __init__(self, update_batches):
        self.batches = list(update_batches)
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
        self.github_calls.append({"method": method, "url": url})
        raise AssertionError(f"unexpected request: {method} {url}")

    def bodies(self, action):
        return [r["body"] for r in self.requests if r["action"] == action]

    def sends(self):
        return self.bodies("sendMessage")


class StatusWidgetFlagStoreTests(unittest.TestCase):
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

    def test_status_widget_key_is_boolean_allowlist_at_index_6(self):
        self.assertEqual(STATUS_WIDGET_FLAG_KEY, "mini_coder.allow_status_widget")
        self.assertEqual(FLAG_ALLOWLIST[STATUS_WIDGET_FLAG_KEY],
                         ("mini_coder", "allow_status_widget"))
        # 기존 6종 순서 보존 · 새 키는 index 6 (뒤에 status_metrics.enabled index 7)
        self.assertEqual(FLAG_KEYS.index(STATUS_WIDGET_FLAG_KEY), 6)
        self.assertEqual(FLAG_KEYS.index(AI_OFFICE_FLAG_KEY), 5)
        self.assertEqual(flag_store.validate_flag_key(STATUS_WIDGET_FLAG_KEY), STATUS_WIDGET_FLAG_KEY)
        self.assertEqual(STATUS_WIDGET_ALIAS, "status-widget")
        self.assertEqual(STATUS_WIDGET_REPO, "narcionv-dev/kkabi-status-widget-android")
        doc = self.read_config()
        self.assertIs(flag_store.read_flag(doc, STATUS_WIDGET_FLAG_KEY), False)
        doc["mini_coder"]["allow_status_widget"] = "true"
        self.assertIsNone(flag_store.read_flag(doc, STATUS_WIDGET_FLAG_KEY))
        # allowed_repos·임의 키는 여전히 거부
        for bad in ("allowed_repos", "mini_coder.allowed_repos",
                    "mini_coder.allow_status_widget.alias", "mini_coder.allow_all"):
            with self.subTest(bad=bad):
                with self.assertRaises(FlagError):
                    self.store.set_flag(bad, True)

    def test_set_flag_accepts_only_bool_and_preserves_allowed_repos(self):
        before = self.config_path.read_bytes()
        for bad in ("true", "false", "on", "off", 1, 0, None, [], {}):
            with self.subTest(bad=bad):
                with self.assertRaises(FlagError):
                    self.store.set_flag(STATUS_WIDGET_FLAG_KEY, bad)
        self.assertEqual(self.config_path.read_bytes(), before)
        self.assertFalse((self.base / "state").exists())

        result = self.store.set_flag(STATUS_WIDGET_FLAG_KEY, True)
        self.assertTrue(result["changed"])
        self.assertIs(result["old"], False)
        self.assertIs(result["new"], True)
        doc = self.read_config()
        self.assertIs(doc["mini_coder"]["allow_status_widget"], True)
        # flag_store 는 boolean 1개만 저장 — allowed_repos 원문은 절대 건드리지 않는다.
        self.assertEqual(doc["mini_coder"]["allowed_repos"],
                         BASE_CONFIG["mini_coder"]["allowed_repos"])
        self.assertEqual(self.config_path.stat().st_mode & 0o777, 0o600)
        self.assertEqual([p.name for p in self.base.iterdir() if ".tmp" in p.name], [])
        audit = self.store.load_audit()
        self.assertEqual(len(audit), 1)
        self.assertEqual(audit[-1]["key"], STATUS_WIDGET_FLAG_KEY)
        self.assertIs(audit[-1]["old"], False)
        self.assertIs(audit[-1]["new"], True)

        result2 = self.store.set_flag(STATUS_WIDGET_FLAG_KEY, False)
        self.assertTrue(result2["changed"])
        self.assertIs(self.read_config()["mini_coder"]["allow_status_widget"], False)
        self.assertEqual(len(self.store.load_audit()), 2)


class ApplyStatusWidgetRepoTests(unittest.TestCase):
    def test_on_adds_managed_alias_string_entry(self):
        cfg = {"mini_coder": {"allowed_repos": {"remote": {"repo": "narcionv-dev/kkabi-remote-web"}}}}
        state = flag_store.apply_status_widget_repo(cfg, True, persisted={})
        self.assertEqual(state, "added")
        self.assertEqual(cfg["mini_coder"]["allowed_repos"]["status-widget"],
                         "narcionv-dev/kkabi-status-widget-android")
        self.assertIn("remote", cfg["mini_coder"]["allowed_repos"])
        # apply_flag_repo 도 같은 결과
        self.assertEqual(flag_store.apply_flag_repo(cfg, STATUS_WIDGET_FLAG_KEY, True, persisted={}),
                         "present")
        # 다시 ON 해도 중복 추가 없음
        self.assertEqual(flag_store.apply_status_widget_repo(cfg, True, persisted={}), "present")
        # 관리형 키가 아니면 아무 것도 하지 않는다
        self.assertEqual(flag_store.apply_flag_repo(cfg, "junior_news.dry_run", True, persisted={}),
                         "absent")

    def test_on_respects_existing_value_under_status_widget_alias(self):
        cfg = {"mini_coder": {"allowed_repos": {"status-widget": {"repo": "someone/other"}}}}
        self.assertEqual(flag_store.apply_status_widget_repo(cfg, True, persisted={}), "kept")
        self.assertEqual(cfg["mini_coder"]["allowed_repos"]["status-widget"], {"repo": "someone/other"})

    def test_off_removes_only_managed_value_and_never_persisted_user_entry(self):
        cfg = {"mini_coder": {"allowed_repos": {
            "remote": "a/b", "status-widget": "narcionv-dev/kkabi-status-widget-android"}}}
        self.assertEqual(flag_store.apply_status_widget_repo(cfg, False, persisted={}), "removed")
        self.assertNotIn("status-widget", cfg["mini_coder"]["allowed_repos"])
        self.assertEqual(cfg["mini_coder"]["allowed_repos"]["remote"], "a/b")
        # 사용자가 config.json 원문에 둔 status-widget 항목은 유지
        cfg2 = {"mini_coder": {"allowed_repos": {
            "status-widget": "narcionv-dev/kkabi-status-widget-android"}}}
        persisted = {"mini_coder": {"allowed_repos": {
            "status-widget": "narcionv-dev/kkabi-status-widget-android"}}}
        self.assertEqual(flag_store.apply_status_widget_repo(cfg2, False, persisted=persisted), "kept")
        self.assertEqual(cfg2["mini_coder"]["allowed_repos"]["status-widget"],
                         "narcionv-dev/kkabi-status-widget-android")
        # 다른 값이면 제거하지 않음
        cfg3 = {"mini_coder": {"allowed_repos": {"status-widget": {"repo": "someone/other"}}}}
        self.assertEqual(flag_store.apply_status_widget_repo(cfg3, False, persisted={}), "kept")
        self.assertIn("status-widget", cfg3["mini_coder"]["allowed_repos"])
        # 없는 키는 absent
        self.assertEqual(flag_store.apply_status_widget_repo({"mini_coder": {}}, False, persisted={}),
                         "absent")


class StatusWidgetFlagKeyboardTests(unittest.TestCase):
    def test_status_widget_button_text_and_callback(self):
        keyboard = build_flag_keyboard({STATUS_WIDGET_FLAG_KEY: False})
        rows = keyboard["inline_keyboard"]
        self.assertEqual(len(rows), 13)
        button = rows[6][0]
        self.assertEqual(button["text"], "⚪ status-widget OFF")
        self.assertEqual(button["callback_data"], "flag:6:on")
        self.assertEqual(parse_flag_callback("flag:6:on"), (STATUS_WIDGET_FLAG_KEY, "on"))

        on_keyboard = build_flag_keyboard({STATUS_WIDGET_FLAG_KEY: True})
        on_button = on_keyboard["inline_keyboard"][6][0]
        self.assertEqual(on_button["text"], "🟢 status-widget ON")
        self.assertEqual(on_button["callback_data"], "flag:6:off")
        self.assertEqual(parse_flag_callback("flag:6:off"), (STATUS_WIDGET_FLAG_KEY, "off"))

        # 기존 ai-office 버튼(index 5)은 그대로
        ai_button = rows[5][0]
        self.assertEqual(ai_button["text"], "⚪ ai-office 미설정")
        self.assertEqual(ai_button["callback_data"], "flag:5:on")


class StatusWidgetFlagWorkerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.config_path = self.base / "config.json"
        self.config_path.write_text(json.dumps(BASE_CONFIG, ensure_ascii=False, indent=2),
                                    encoding="utf-8")
        self.env = {"TELEGRAM_BOT_TOKEN": TG_TOKEN, "TELEGRAM_CHAT_ID": CHAT_ID}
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

    def write_config(self, doc):
        self.config_path.write_text(json.dumps(doc, ensure_ascii=False, indent=2),
                                    encoding="utf-8")

    def make_worker(self, batches, *, config=None):
        self.world = FlagWorld(batches)
        transport = fakes.FakeTransport(self.world.handler)
        cfg = copy.deepcopy(self.read_config() if config is None else config)
        return Worker(cfg, self.env, self.base, modules={}, config_path=self.config_path,
                      transport=transport, now_fn=lambda: self.now,
                      resolver=fakes.public_resolver,
                      sleep_fn=lambda s: None, log=self.logs.append)

    def test_default_is_false_and_no_repo_added(self):
        doc = copy.deepcopy(BASE_CONFIG)
        doc["mini_coder"].pop("allow_status_widget")
        doc["mini_coder"].pop("allow_ai_office")
        self.write_config(doc)
        w = self.make_worker([])
        self.assertIs(w._flag_values()[STATUS_WIDGET_FLAG_KEY], False)
        self.assertIs(w._flag_values()[AI_OFFICE_FLAG_KEY], False)
        self.assertNotIn("status-widget", w.mini_coder.settings["allowed_repos"])
        self.assertEqual(list(w.mini_coder.settings["allowed_repos"]), [REMOTE_ALIAS])
        # load_worker_config 기본값도 false
        self.assertIs(load_worker_config(self.config_path)["mini_coder"]["allow_status_widget"], False)
        self.assertIs(w.config["mini_coder"].get("allow_status_widget", False), False)

    def test_callback_on_adds_repo_keeps_remote_and_config_json_untouched(self):
        w = self.make_worker([[callback_update(1, "flag:6:on", cb_id="sw-on")]])
        self.assertEqual(w.poll_telegram(timeout=0), 1)
        sends = self.world.sends()
        self.assertEqual(len(sends), 1)
        self.assertIn("✅ mini_coder.allow_status_widget: off → on", sends[0]["text"])
        self.assertIn("즉시 반영", sends[0]["text"])
        # config.json: boolean 1개만 저장 · allowed_repos 원문 그대로
        doc = self.read_config()
        self.assertIs(doc["mini_coder"]["allow_status_widget"], True)
        self.assertEqual(doc["mini_coder"]["allowed_repos"], BASE_CONFIG["mini_coder"]["allowed_repos"])
        self.assertNotIn("status-widget", doc["mini_coder"]["allowed_repos"])
        # 런타임 config · MiniCoder.settings 즉시 반영
        self.assertIs(w.config["mini_coder"]["allow_status_widget"], True)
        repos = w.mini_coder.settings["allowed_repos"]
        self.assertIn(REMOTE_ALIAS, repos)
        self.assertEqual(repos["status-widget"]["repo"], "narcionv-dev/kkabi-status-widget-android")
        self.assertEqual(repos["status-widget"]["test_profile"], "python_unittest")
        self.assertEqual(repos["status-widget"]["base_branch"], "main")
        # /task status 표시 + 버튼 라벨 갱신
        self.assertIn("허용 저장소: remote, status-widget", w.handle_task("status"))
        buttons = self.button_map(sends[0])
        self.assertEqual(buttons["flag:6:off"], "🟢 status-widget ON")
        audit = self.audit()
        self.assertEqual(len(audit), 1)
        self.assertEqual(audit[-1]["key"], STATUS_WIDGET_FLAG_KEY)
        self.assertIs(audit[-1]["old"], False)
        self.assertIs(audit[-1]["new"], True)
        self.assertEqual(self.world.github_calls, [])

    def test_callback_off_removes_repo_keeps_remote(self):
        w = self.make_worker([[callback_update(1, "flag:6:on", cb_id="sw-on")]])
        self.assertEqual(w.poll_telegram(timeout=0), 1)
        self.assertIn("status-widget", w.mini_coder.settings["allowed_repos"])
        self.world.batches.append([callback_update(2, "flag:6:off", cb_id="sw-off")])
        self.assertEqual(w.poll_telegram(timeout=0), 1)
        body = self.world.sends()[1]
        self.assertIn("✅ mini_coder.allow_status_widget: on → off", body["text"])
        self.assertIn("즉시 반영", body["text"])
        doc = self.read_config()
        self.assertIs(doc["mini_coder"]["allow_status_widget"], False)
        self.assertEqual(doc["mini_coder"]["allowed_repos"], BASE_CONFIG["mini_coder"]["allowed_repos"])
        self.assertIs(w.config["mini_coder"]["allow_status_widget"], False)
        repos = w.mini_coder.settings["allowed_repos"]
        self.assertNotIn("status-widget", repos)
        self.assertIn(REMOTE_ALIAS, repos)
        self.assertIn("허용 저장소: remote", w.handle_task("status"))
        self.assertNotIn("status-widget", w.handle_task("status"))
        buttons = self.button_map(body)
        self.assertEqual(buttons["flag:6:on"], "⚪ status-widget OFF")
        self.assertEqual(len(self.audit()), 2)
        self.assertEqual(self.world.github_calls, [])

    def test_persisted_flag_restored_on_restart_with_stale_config(self):
        w = self.make_worker([[callback_update(1, "flag:6:on", cb_id="sw-on")]])
        self.assertEqual(w.poll_telegram(timeout=0), 1)
        self.assertIs(self.read_config()["mini_coder"]["allow_status_widget"], True)

        stale_off = copy.deepcopy(BASE_CONFIG)  # 재시작 시 넘긴 config 사본은 아직 off
        w2 = self.make_worker([], config=stale_off)
        self.assertIs(w2.config["mini_coder"]["allow_status_widget"], True)
        self.assertIs(w2._base_config["mini_coder"]["allow_status_widget"], True)
        repos = w2.mini_coder.settings["allowed_repos"]
        self.assertEqual(repos["status-widget"]["repo"], "narcionv-dev/kkabi-status-widget-android")
        self.assertIn(REMOTE_ALIAS, repos)
        self.assertIs(w2._flag_values()[STATUS_WIDGET_FLAG_KEY], True)
        self.assertIn("허용 저장소: remote, status-widget", w2.handle_task("status"))

        # 재시작 뒤 OFF 로 저장하면, 다음 재시작에 stale on config 를 넘겨도 off 유지
        self.world.batches.append([callback_update(2, "flag:6:off", cb_id="sw-off")])
        self.assertEqual(w2.poll_telegram(timeout=0), 1)
        self.assertIs(self.read_config()["mini_coder"]["allow_status_widget"], False)
        stale_on = copy.deepcopy(BASE_CONFIG)
        stale_on["mini_coder"]["allow_status_widget"] = True
        w3 = self.make_worker([], config=stale_on)
        self.assertIs(w3.config["mini_coder"]["allow_status_widget"], False)
        self.assertNotIn("status-widget", w3.mini_coder.settings["allowed_repos"])
        self.assertIn(REMOTE_ALIAS, w3.mini_coder.settings["allowed_repos"])

    def test_status_widget_and_ai_office_toggles_are_independent(self):
        w = self.make_worker([
            [callback_update(1, "flag:6:on", cb_id="sw-on"),
             callback_update(2, "flag:5:on", cb_id="ai-on")],
        ])
        self.assertEqual(w.poll_telegram(timeout=0), 2)
        repos = w.mini_coder.settings["allowed_repos"]
        self.assertEqual(repos["status-widget"]["repo"], "narcionv-dev/kkabi-status-widget-android")
        self.assertEqual(repos["ai-office"]["repo"], "narcionv-dev/ai-office")
        self.assertIn(REMOTE_ALIAS, repos)
        doc = self.read_config()
        self.assertIs(doc["mini_coder"]["allow_status_widget"], True)
        self.assertIs(doc["mini_coder"]["allow_ai_office"], True)
        self.assertEqual(doc["mini_coder"]["allowed_repos"], BASE_CONFIG["mini_coder"]["allowed_repos"])
        # status-widget OFF 는 ai-office 를 건드리지 않는다
        self.world.batches.append([callback_update(3, "flag:6:off", cb_id="sw-off")])
        self.assertEqual(w.poll_telegram(timeout=0), 1)
        repos2 = w.mini_coder.settings["allowed_repos"]
        self.assertNotIn("status-widget", repos2)
        self.assertEqual(repos2["ai-office"]["repo"], "narcionv-dev/ai-office")
        doc2 = self.read_config()
        self.assertIs(doc2["mini_coder"]["allow_status_widget"], False)
        self.assertIs(doc2["mini_coder"]["allow_ai_office"], True)
        self.assertEqual(doc2["mini_coder"]["allowed_repos"], BASE_CONFIG["mini_coder"]["allowed_repos"])

    def test_existing_alias_with_same_repo_is_preserved(self):
        doc = copy.deepcopy(BASE_CONFIG)
        doc["mini_coder"]["allowed_repos"]["widget"] = "narcionv-dev/kkabi-status-widget-android"
        self.write_config(doc)
        w = self.make_worker([[callback_update(1, "flag:6:on", cb_id="sw-on")]])
        self.assertEqual(w.poll_telegram(timeout=0), 1)
        repos = w.mini_coder.settings["allowed_repos"]
        self.assertEqual(repos["widget"]["repo"], "narcionv-dev/kkabi-status-widget-android")
        self.assertEqual(repos["status-widget"]["repo"], "narcionv-dev/kkabi-status-widget-android")
        # OFF 는 토글이 넣은 canonical alias 만 제거 — 사용자 alias 는 유지
        self.world.batches.append([callback_update(2, "flag:6:off", cb_id="sw-off")])
        self.assertEqual(w.poll_telegram(timeout=0), 1)
        repos2 = w.mini_coder.settings["allowed_repos"]
        self.assertNotIn("status-widget", repos2)
        self.assertEqual(repos2["widget"]["repo"], "narcionv-dev/kkabi-status-widget-android")
        self.assertEqual(self.read_config()["mini_coder"]["allowed_repos"]["widget"],
                         "narcionv-dev/kkabi-status-widget-android")
        self.assertNotIn("status-widget", self.read_config()["mini_coder"]["allowed_repos"])

    def test_user_owned_status_widget_entry_is_never_overwritten_or_removed(self):
        doc = copy.deepcopy(BASE_CONFIG)
        doc["mini_coder"]["allowed_repos"]["status-widget"] = {"repo": "someone/other",
                                                              "test_profile": "py_compile"}
        self.write_config(doc)
        w = self.make_worker([[callback_update(1, "flag:6:on", cb_id="sw-on")]])
        self.assertEqual(w.poll_telegram(timeout=0), 1)
        repos = w.mini_coder.settings["allowed_repos"]
        self.assertEqual(repos["status-widget"]["repo"], "someone/other")
        self.assertEqual(repos["status-widget"]["test_profile"], "py_compile")
        self.assertTrue(any("state=kept" in line for line in self.logs))
        # OFF 해도 사용자가 config.json 에 둔 status-widget 항목은 유지
        self.world.batches.append([callback_update(2, "flag:6:off", cb_id="sw-off")])
        self.assertEqual(w.poll_telegram(timeout=0), 1)
        repos2 = w.mini_coder.settings["allowed_repos"]
        self.assertEqual(repos2["status-widget"]["repo"], "someone/other")
        self.assertEqual(self.read_config()["mini_coder"]["allowed_repos"]["status-widget"],
                         {"repo": "someone/other", "test_profile": "py_compile"})
        self.assertIn("허용 저장소: remote, status-widget", w.handle_task("status"))

    def test_text_command_and_invalid_word_and_unauthorized_chat(self):
        w = self.make_worker([])
        # 잘못된 단어 → 사용법 안내(변경 없음)
        reply = w._bot_dispatchers()["flag"](f"{STATUS_WIDGET_FLAG_KEY} maybe",
                                             {"chat": {"id": int(CHAT_ID)}})
        self.assertIn("사용법: /flag", reply)
        self.assertIs(self.read_config()["mini_coder"]["allow_status_widget"], False)
        # 비인가 chat_id — callback · text 모두 무시
        self.world.batches.append([callback_update(1, "flag:6:on", chat_id="999999", cb_id="x")])
        self.assertEqual(w.poll_telegram(timeout=0), 0)
        self.assertEqual(self.world.sends(), [])
        self.assertIs(w._bot_dispatchers()["flag"](f"{STATUS_WIDGET_FLAG_KEY} on",
                                                   {"chat": {"id": 999999}}), "")
        self.assertIs(w._bot_dispatchers()["flag"](f"{STATUS_WIDGET_FLAG_KEY} on", None), "")
        self.assertIs(self.read_config()["mini_coder"]["allow_status_widget"], False)
        self.assertNotIn("status-widget", w.mini_coder.settings["allowed_repos"])
        self.assertEqual(self.audit(), [])
        # 인가된 텍스트 명령은 동작
        ok_reply = w._bot_dispatchers()["flag"](f"{STATUS_WIDGET_FLAG_KEY} on",
                                                 {"chat": {"id": int(CHAT_ID)}})
        self.assertIn("✅ mini_coder.allow_status_widget", ok_reply)
        self.assertIn("status-widget", w.mini_coder.settings["allowed_repos"])

    def test_forbidden_callback_index_rejected_without_change(self):
        w = self.make_worker([[callback_update(1, "flag:13:on", cb_id="bad")]])
        before = self.config_path.read_bytes()
        self.assertEqual(w.poll_telegram(timeout=0), 1)
        for body in self.world.sends():
            self.assertIn("⛔ 허용되지 않은 플래그 동작", body["text"])
            self.assertNotIn("reply_markup", body)
        self.assertEqual(self.config_path.read_bytes(), before)
        self.assertEqual(self.audit(), [])
        self.assertNotIn("status-widget", w.mini_coder.settings["allowed_repos"])


if __name__ == "__main__":
    unittest.main()

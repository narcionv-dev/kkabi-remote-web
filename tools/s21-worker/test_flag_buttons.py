"""텔레그램 /flag 1탭 인라인 버튼 + 메뉴 `🚩 플래그` 버튼 테스트.

- /flag 응답에 allowlist 13종 1탭 토글 버튼(현재 상태 on/off/미설정 반영)
- callback_data `flag:<idx>:<on|off>` ≤ 64바이트 · allowlist 인덱스/상태 검증
- 콜백 클릭 → 기존 handle_flag(f"{key} {state}", message) 로 위임 → flag_store 원자적 저장·감사 로그
- off→on · 미설정→on · on→off 토글 후 새 상태 메시지 + 갱신된 버튼
- 허용 외 callback_data 거부 · 다른 chat_id 조용히 무시 · 기존 /flag 텍스트 명령 보존
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from urllib import parse as urlparse

import fakes
import telegram_bot
from modules import flag_store
from modules.flag_store import FLAG_KEYS, FlagStore
from telegram_bot import build_flag_keyboard, parse_flag_callback
from worker import Worker

TOKEN = "123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi"
CHAT_ID = "777001"
NOW = 1_800_000_000.0

BASE_CONFIG = {
    "version": 1,
    "poll_slice_seconds": 1,
    "modules": {
        "junior_news": {
            "enabled": True,
            "dry_run": True,
            "html_enabled": False,
            "output_repo": "narcionv-dev/junior-news-web",
            "html_repo_dir": "",
        },
        "giveaway_watch": {"enabled": False, "interval_seconds": 10800},
    },
    "mini_coder": {
        "enabled": True,
        "allowed_repos": {"demo": {"repo": "narcionv-dev/kkabi-remote-web"}},
        "allowed_path_prefixes": [],
        "self_improve": {"enabled": True, "auto_fix": True,
                         "lessons_path": "state/lessons.jsonl"},
    },
    "security": {"allow_hosts": ["narcionv-dev.github.io"]},
    "commands": {"enabled": True, "commands_file": "commands.json"},
    "telegram_commands": {"enabled": True},
    "auto_update": {"enabled": False},
    "remote_config": {"enabled": False},
    "self_update": {"enabled": False},
}


def tg_update(update_id: int, text: str, chat_id=CHAT_ID):
    return {"update_id": update_id,
            "message": {"message_id": update_id,
                        "chat": {"id": int(chat_id) if str(chat_id).isdigit() else chat_id},
                        "text": text}}


def callback_update(update_id: int, data: str, chat_id=CHAT_ID, cb_id: str = None):
    return {"update_id": update_id,
            "callback_query": {"id": cb_id or f"cb-{update_id}", "from": {"id": 1},
                               "data": data,
                               "message": {"message_id": 100,
                                           "chat": {"id": int(chat_id) if str(chat_id).isdigit() else chat_id}}}}


class FlagWorld:
    def __init__(self, update_batches):
        self.batches = list(update_batches)
        self.requests = []

    def handler(self, method, url, headers, body, timeout):
        action = urlparse.urlsplit(url).path.rsplit("/", 1)[-1]
        self.requests.append({"action": action, "body": body})
        if action == "getUpdates":
            batch = self.batches.pop(0) if self.batches else []
            return fakes.json_response({"ok": True, "result": batch})
        if action in ("sendMessage", "answerCallbackQuery", "deleteMessage"):
            return fakes.json_response({"ok": True, "result": {"message_id": 1}})
        return fakes.json_response({"ok": False}, status=404)

    def bodies(self, action):
        return [r["body"] for r in self.requests if r["action"] == action]

    def sends(self):
        return self.bodies("sendMessage")


class FlagKeyboardTests(unittest.TestCase):
    def test_thirteen_buttons_show_state_and_short_callback_data(self):
        values = {
            "junior_news.html_enabled": False,
            "junior_news.dry_run": True,
            "giveaway_watch.enabled": None,
            "mini_coder.self_improve.enabled": False,
            "issue_queue.enabled": False,
            "mini_coder.allow_ai_office": False,
            "mini_coder.allow_status_widget": False,
            "status_metrics.enabled": False,
            "widget_update.enabled": False,
            "geo_audit.enabled": False,
            "release_watch.enabled": False,
            "ssl_cert_watch.enabled": False,
            "security_scan.enabled": False,
        }
        keyboard = build_flag_keyboard(values)
        rows = keyboard["inline_keyboard"]
        self.assertEqual(len(rows), 13)
        self.assertTrue(all(len(row) == 1 for row in rows))
        buttons = [row[0] for row in rows]
        self.assertEqual([b["callback_data"] for b in buttons],
                         ["flag:0:on", "flag:1:off", "flag:2:on", "flag:3:on", "flag:4:on",
                          "flag:5:on", "flag:6:on", "flag:7:on", "flag:8:on",
                          "flag:9:on", "flag:10:on", "flag:11:on", "flag:12:on"])
        self.assertTrue(buttons[0]["text"].startswith("⚪ ") and buttons[0]["text"].endswith(" OFF"))
        self.assertTrue(buttons[1]["text"].startswith("🟢 ") and buttons[1]["text"].endswith(" ON"))
        self.assertTrue(buttons[2]["text"].startswith("⚪ ") and buttons[2]["text"].endswith(" 미설정"))
        self.assertTrue(buttons[3]["text"].startswith("⚪ ") and buttons[3]["text"].endswith(" OFF"))
        self.assertIn("Issue 큐", buttons[4]["text"])
        self.assertTrue(buttons[4]["text"].startswith("⚪ ") and buttons[4]["text"].endswith(" OFF"))
        self.assertIn("ai-office", buttons[5]["text"])
        self.assertTrue(buttons[5]["text"].startswith("⚪ ") and buttons[5]["text"].endswith(" OFF"))
        self.assertIn("status-widget", buttons[6]["text"])
        self.assertTrue(buttons[6]["text"].startswith("⚪ ") and buttons[6]["text"].endswith(" OFF"))
        self.assertIn("상태 위젯", buttons[7]["text"])
        self.assertTrue(buttons[7]["text"].startswith("⚪ ") and buttons[7]["text"].endswith(" OFF"))
        self.assertIn("원격 업데이트", buttons[8]["text"])
        self.assertEqual(buttons[8]["text"], "⚪ 원격 업데이트 OFF")
        self.assertEqual(buttons[9]["text"], "⚪ GEO 감사 OFF")
        self.assertEqual(buttons[10]["text"], "⚪ 릴리스 감시 OFF")
        self.assertEqual(buttons[11]["text"], "⚪ SSL 인증서 감시 OFF")
        self.assertEqual(buttons[12]["text"], "⚪ 보안 스캔 OFF")
        for button in buttons:
            self.assertLessEqual(len(button["callback_data"].encode("utf-8")), 64)
            key, state = parse_flag_callback(button["callback_data"])
            self.assertIn(key, FLAG_KEYS)
            self.assertEqual(state, button["callback_data"].rsplit(":", 1)[1])

    def test_missing_or_none_defaults_to_unset_on_target(self):
        keyboard = build_flag_keyboard({})
        buttons = [row[0] for row in keyboard["inline_keyboard"]]
        self.assertEqual([b["callback_data"] for b in buttons],
                         [f"flag:{i}:on" for i in range(13)])
        self.assertTrue(all("미설정" in b["text"] for b in buttons))
        keyboard_none = build_flag_keyboard(None)
        self.assertEqual(len(keyboard_none["inline_keyboard"]), 13)

    def test_parse_flag_callback_allowlist(self):
        for index, key in enumerate(FLAG_KEYS):
            for state in ("on", "off"):
                with self.subTest(index=index, state=state):
                    self.assertEqual(parse_flag_callback(f"flag:{index}:{state}"), (key, state))
        bad_values = (None, "", "flag", "flag:", "flag:13:on", "flag:-1:on", "flag:00:on",
                      "flag:0:toggle", "flag:0:ON", "flag:0:true",
                      "flag:junior_news.dry_run:on", "flag:0:on:extra",
                      "toggle:web_qa", "cmd:flag", "flag: 0:on",
                      "flag:0:on" + " " * 60)
        for bad in bad_values:
            with self.subTest(bad=bad):
                self.assertIsNone(parse_flag_callback(bad))

    def test_flag_store_allowlist_stays_thirteen(self):
        self.assertEqual(len(FLAG_KEYS), 13)
        self.assertEqual(set(telegram_bot.FLAG_BUTTON_LABELS), set(FLAG_KEYS))

    def test_limit_button_toggles_between_5_and_20(self):
        low_keyboard = build_flag_keyboard({flag_store.LIMIT_FLAG_KEY: 5})
        self.assertEqual(len(low_keyboard["inline_keyboard"]), 14)
        row = low_keyboard["inline_keyboard"][-1]
        self.assertEqual(len(row), 1)
        self.assertEqual(row[0]["callback_data"], "flag:lim:20")
        self.assertIn("5회 → 20회", row[0]["text"])
        high_keyboard = build_flag_keyboard({flag_store.LIMIT_FLAG_KEY: 20})
        row = high_keyboard["inline_keyboard"][-1]
        self.assertEqual(row[0]["callback_data"], "flag:lim:5")
        self.assertIn("20회 → 5회", row[0]["text"])
        unset_keyboard = build_flag_keyboard({flag_store.LIMIT_FLAG_KEY: None})
        row = unset_keyboard["inline_keyboard"][-1]
        self.assertEqual(row[0]["callback_data"], "flag:lim:5")
        self.assertIn("기본 20회 → 5회", row[0]["text"])
        # boolean 키 13종만 있는 값 dict 에서는 한도 버튼 없이 13줄만
        self.assertEqual(len(build_flag_keyboard({})["inline_keyboard"]), 13)

    def test_parse_flag_callback_limit_allowlist(self):
        for word, expected in (("5", 5), ("20", 20)):
            with self.subTest(word=word):
                self.assertEqual(parse_flag_callback(f"flag:lim:{word}"),
                                 (flag_store.LIMIT_FLAG_KEY, word))
                self.assertEqual(flag_store.parse_limit_word(word), expected)
        for bad in ("flag:lim:7", "flag:lim:10", "flag:lim:0", "flag:lim:100",
                    "flag:lim:on", "flag:lim:off", "flag:lim:020", "flag:lim:+20",
                    "flag:lim:20.0", "flag:lim:", "flag:lim:20:extra", "flag:13:on",
                    "flag:LIM:20", "flag:lim:20" + " " * 60):
            with self.subTest(bad=bad):
                self.assertIsNone(parse_flag_callback(bad))


class FlagButtonWorkerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.config_path = self.base / "config.json"
        self.config_path.write_text(json.dumps(BASE_CONFIG, ensure_ascii=False, indent=2),
                                    encoding="utf-8")
        self.env = {"TELEGRAM_BOT_TOKEN": TOKEN, "TELEGRAM_CHAT_ID": CHAT_ID}
        self.logs = []

    def tearDown(self):
        self.tmp.cleanup()

    def make_worker(self, batches, *, config_mutator=None):
        if config_mutator is not None:
            doc = json.loads(self.config_path.read_text(encoding="utf-8"))
            config_mutator(doc)
            self.config_path.write_text(json.dumps(doc, ensure_ascii=False, indent=2),
                                        encoding="utf-8")
        self.world = FlagWorld(batches)
        transport = fakes.FakeTransport(self.world.handler)
        config = json.loads(self.config_path.read_text(encoding="utf-8"))
        return Worker(config, self.env, self.base, modules={}, config_path=self.config_path,
                      transport=transport, now_fn=lambda: NOW, sleep_fn=lambda s: None,
                      log=self.logs.append)

    def read_config(self):
        return json.loads(self.config_path.read_text(encoding="utf-8"))

    def audit(self):
        return FlagStore(self.config_path, self.base / "state" / "flag_audit.jsonl").load_audit()

    def button_map(self, body):
        return {b["callback_data"]: b["text"]
                for row in body["reply_markup"]["inline_keyboard"] for b in row}

    def test_flag_command_sends_seven_buttons_matching_current_state(self):
        w = self.make_worker([[tg_update(1, "/flag")]])
        self.assertEqual(w.poll_telegram(timeout=0), 1)
        sends = self.world.sends()
        self.assertEqual(len(sends), 1)
        self.assertIn("junior_news.dry_run = on", sends[0]["text"])
        self.assertIn("mini_coder.max_tasks_per_day = 미설정", sends[0]["text"])
        rows = sends[0]["reply_markup"]["inline_keyboard"]
        self.assertEqual(len(rows), 14)
        buttons = self.button_map(sends[0])
        # False → ⚪ OFF · 다음 클릭은 on
        self.assertTrue(buttons["flag:0:on"].startswith("⚪ ") and "OFF" in buttons["flag:0:on"])
        # True → 🟢 ON · 다음 클릭은 off
        self.assertTrue(buttons["flag:1:off"].startswith("🟢 ") and "ON" in buttons["flag:1:off"])
        # False → ⚪ OFF
        self.assertTrue(buttons["flag:2:on"].startswith("⚪ "))
        # True → 🟢 ON
        self.assertTrue(buttons["flag:3:off"].startswith("🟢 "))
        # Issue 큐 미설정 → 버튼 표시 + 다음 클릭은 on
        self.assertIn("flag:4:on", buttons)
        self.assertIn("미설정", buttons["flag:4:on"])
        # ai-office 허용 기본 OFF → 버튼 1탭 토글(다음 클릭은 on)
        self.assertIn("flag:5:on", buttons)
        self.assertTrue(buttons["flag:5:on"].startswith("⚪ "))
        self.assertIn("ai-office", buttons["flag:5:on"])
        self.assertTrue(buttons["flag:5:on"].endswith(" OFF"))
        # status-widget 허용 기본 OFF → 버튼 1탭 토글(다음 클릭은 on)
        self.assertIn("flag:6:on", buttons)
        self.assertTrue(buttons["flag:6:on"].startswith("⚪ "))
        self.assertIn("status-widget", buttons["flag:6:on"])
        self.assertTrue(buttons["flag:6:on"].endswith(" OFF"))
        # 상태 위젯(기본 OFF·미설정도 OFF) → 버튼 1탭 토글(다음 클릭은 on)
        self.assertIn("flag:7:on", buttons)
        self.assertTrue(buttons["flag:7:on"].startswith("⚪ "))
        self.assertIn("상태 위젯", buttons["flag:7:on"])
        self.assertTrue(buttons["flag:7:on"].endswith(" OFF"))
        # 원격 업데이트(기본 OFF·미설정도 OFF) → 버튼 1탭 토글(다음 클릭은 on)
        self.assertIn("flag:8:on", buttons)
        self.assertEqual(buttons["flag:8:on"], "⚪ 원격 업데이트 OFF")
        # 신규 모듈 4종(기본 OFF·미설정도 OFF) → 버튼 1탭 토글(다음 클릭은 on)
        self.assertEqual(buttons["flag:9:on"], "⚪ GEO 감사 OFF")
        self.assertEqual(buttons["flag:10:on"], "⚪ 릴리스 감시 OFF")
        self.assertEqual(buttons["flag:11:on"], "⚪ SSL 인증서 감시 OFF")
        self.assertEqual(buttons["flag:12:on"], "⚪ 보안 스캔 OFF")
        # 한도 미설정(기본 20회) → 다음 클릭은 5회
        self.assertIn("flag:lim:5", buttons)
        self.assertIn("기본 20회 → 5회", buttons["flag:lim:5"])
        for data in buttons:
            self.assertLessEqual(len(data.encode("utf-8")), 64)

    def test_flag_command_미설정_label_and_button(self):
        def drop_giveaway(doc):
            del doc["modules"]["giveaway_watch"]["enabled"]

        w = self.make_worker([[tg_update(1, "/flag")]], config_mutator=drop_giveaway)
        self.assertEqual(w.poll_telegram(timeout=0), 1)
        body = self.world.sends()[0]
        self.assertIn("giveaway_watch.enabled = 미설정", body["text"])
        buttons = self.button_map(body)
        self.assertIn("flag:2:on", buttons)
        self.assertIn("미설정", buttons["flag:2:on"])

    def test_text_toggle_still_works_and_returns_updated_buttons(self):
        w = self.make_worker([[tg_update(1, "/flag junior_news.html_enabled on")]])
        self.assertEqual(w.poll_telegram(timeout=0), 1)
        body = self.world.sends()[0]
        self.assertIn("✅ junior_news.html_enabled", body["text"])
        self.assertIn("→ on", body["text"])
        self.assertIs(self.read_config()["modules"]["junior_news"]["html_enabled"], True)
        buttons = self.button_map(body)
        self.assertIn("flag:0:off", buttons)
        self.assertTrue(buttons["flag:0:off"].startswith("🟢 "))

    def test_callback_off_to_on_toggles_saves_audits_and_refreshes_buttons(self):
        w = self.make_worker([[callback_update(1, "flag:0:on", cb_id="cb-off-on")]])
        self.assertEqual(w.poll_telegram(timeout=0), 1)
        self.assertEqual([a["callback_query_id"] for a in self.world.bodies("answerCallbackQuery")],
                         ["cb-off-on"])
        sends = self.world.sends()
        self.assertEqual(len(sends), 1)
        self.assertIn("✅ junior_news.html_enabled: off → on", sends[0]["text"])
        self.assertIn("즉시 반영", sends[0]["text"])
        self.assertIs(self.read_config()["modules"]["junior_news"]["html_enabled"], True)
        self.assertIs(w.config["modules"]["junior_news"]["html_enabled"], True)
        audit = self.audit()
        self.assertEqual(len(audit), 1)
        self.assertEqual(audit[-1]["key"], "junior_news.html_enabled")
        self.assertIs(audit[-1]["old"], False)
        self.assertIs(audit[-1]["new"], True)
        buttons = self.button_map(sends[0])
        self.assertIn("flag:0:off", buttons)             # 갱신된 버튼 — 이제 누르면 off
        self.assertTrue(buttons["flag:0:off"].startswith("🟢 "))

    def test_callback_unset_to_on_toggles_and_audits_null_old(self):
        def drop_giveaway(doc):
            del doc["modules"]["giveaway_watch"]["enabled"]

        w = self.make_worker([[callback_update(1, "flag:2:on", cb_id="cb-unset")]],
                             config_mutator=drop_giveaway)
        self.assertEqual(w.poll_telegram(timeout=0), 1)
        body = self.world.sends()[0]
        self.assertIn("✅ giveaway_watch.enabled: 미설정 → on", body["text"])
        self.assertIs(self.read_config()["modules"]["giveaway_watch"]["enabled"], True)
        self.assertIs(w.module_cfg("giveaway_watch")["enabled"], True)
        audit = self.audit()
        self.assertEqual(len(audit), 1)
        self.assertIsNone(audit[-1]["old"])
        self.assertIs(audit[-1]["new"], True)
        buttons = self.button_map(body)
        self.assertIn("flag:2:off", buttons)
        self.assertTrue(buttons["flag:2:off"].startswith("🟢 "))

    def test_callback_on_to_off_toggles_and_refreshes_buttons(self):
        w = self.make_worker([[callback_update(1, "flag:1:off", cb_id="cb-on-off")]])
        self.assertEqual(w.poll_telegram(timeout=0), 1)
        body = self.world.sends()[0]
        self.assertIn("✅ junior_news.dry_run: on → off", body["text"])
        self.assertIs(self.read_config()["modules"]["junior_news"]["dry_run"], False)
        audit = self.audit()
        self.assertEqual(audit[-1]["key"], "junior_news.dry_run")
        self.assertIs(audit[-1]["old"], True)
        self.assertIs(audit[-1]["new"], False)
        buttons = self.button_map(body)
        self.assertIn("flag:1:on", buttons)
        self.assertTrue(buttons["flag:1:on"].startswith("⚪ "))

    def test_forbidden_callback_data_rejected_without_change(self):
        bad_data = ("flag:14:on", "flag:13:off", "flag:0:maybe", "flag:0:ON",
                    "flag:junior_news.dry_run:on", "flag:0:on:extra", "flag:",
                    "flag:00:on", "flag:0:on" + " " * 60)
        batches = [[callback_update(i + 1, data, cb_id=f"bad-{i}")
                    for i, data in enumerate(bad_data)]]
        w = self.make_worker(batches)
        before = self.config_path.read_bytes()
        self.assertEqual(w.poll_telegram(timeout=0), len(bad_data))
        for body in self.world.sends():
            self.assertIn("⛔ 허용되지 않은 플래그 동작", body["text"])
            self.assertNotIn("reply_markup", body)
        self.assertEqual(self.config_path.read_bytes(), before)
        self.assertEqual(self.audit(), [])
        self.assertEqual(len(self.world.bodies("answerCallbackQuery")), len(bad_data))

    def test_callback_from_other_chat_ignored_silently(self):
        w = self.make_worker([[callback_update(1, "flag:0:on", chat_id="999999", cb_id="x")]])
        before = self.config_path.read_bytes()
        self.assertEqual(w.poll_telegram(timeout=0), 0)
        self.assertEqual(self.world.bodies("answerCallbackQuery"), [])
        self.assertEqual(self.world.sends(), [])
        self.assertEqual(self.config_path.read_bytes(), before)
        self.assertEqual(self.audit(), [])
        self.assertEqual(w.bot.unauthorized_ignored, 1)

    def test_menu_flag_button_returns_flag_list_with_buttons(self):
        w = self.make_worker([[tg_update(1, "/menu"), callback_update(2, "cmd:flag", cb_id="m1")]])
        self.assertEqual(w.poll_telegram(timeout=0), 2)
        menu_body = self.world.sends()[0]
        menu_buttons = {b["callback_data"]: b["text"]
                        for row in menu_body["reply_markup"]["inline_keyboard"] for b in row}
        self.assertEqual(menu_buttons["cmd:flag"], "🚩 플래그")
        self.assertEqual(len(menu_body["reply_markup"]["inline_keyboard"]), 5)
        flag_body = self.world.sends()[1]
        self.assertIn("🚩 안전 플래그", flag_body["text"])
        self.assertIn("junior_news.dry_run = on", flag_body["text"])
        flag_buttons = self.button_map(flag_body)
        self.assertEqual(len(flag_buttons), 14)
        self.assertIn("flag:1:off", flag_buttons)
        self.assertIn("flag:7:on", flag_buttons)
        self.assertIn("flag:8:on", flag_buttons)
        self.assertIn("flag:9:on", flag_buttons)
        self.assertIn("flag:10:on", flag_buttons)
        self.assertIn("flag:11:on", flag_buttons)
        self.assertIn("flag:12:on", flag_buttons)
        self.assertIn("flag:lim:5", flag_buttons)
        answers = [a["callback_query_id"] for a in self.world.bodies("answerCallbackQuery")]
        self.assertEqual(answers, ["m1"])

    def test_limit_callback_5_to_20_and_back_applies_runtime(self):
        def set_five(doc):
            doc["mini_coder"]["max_tasks_per_day"] = 5

        w = self.make_worker([[callback_update(1, "flag:lim:20", cb_id="lim-20")]],
                             config_mutator=set_five)
        self.assertEqual(w.mini_coder.settings["max_tasks_per_day"], 5)
        self.assertEqual(w.poll_telegram(timeout=0), 1)
        body = self.world.sends()[0]
        self.assertIn("✅ mini_coder.max_tasks_per_day: 5회 → 20회", body["text"])
        self.assertIn("즉시 반영", body["text"])
        self.assertEqual(self.read_config()["mini_coder"]["max_tasks_per_day"], 20)
        self.assertEqual(w.config["mini_coder"]["max_tasks_per_day"], 20)
        self.assertEqual(w.mini_coder.settings["max_tasks_per_day"], 20)
        self.assertEqual(self.config_path.stat().st_mode & 0o777, 0o600)
        self.assertEqual([p.name for p in self.base.iterdir() if ".tmp" in p.name], [])
        audit = self.audit()
        self.assertEqual(len(audit), 1)
        self.assertEqual(audit[-1]["key"], "mini_coder.max_tasks_per_day")
        self.assertEqual(audit[-1]["old"], 5)
        self.assertEqual(audit[-1]["new"], 20)
        buttons = self.button_map(body)
        self.assertIn("flag:lim:5", buttons)
        self.assertIn("20회 → 5회", buttons["flag:lim:5"])
        # 두 번째 탭: 20 → 5
        self.world.batches.append([callback_update(2, "flag:lim:5", cb_id="lim-5")])
        self.assertEqual(w.poll_telegram(timeout=0), 1)
        body2 = self.world.sends()[1]
        self.assertIn("✅ mini_coder.max_tasks_per_day: 20회 → 5회", body2["text"])
        self.assertEqual(self.read_config()["mini_coder"]["max_tasks_per_day"], 5)
        self.assertEqual(w.config["mini_coder"]["max_tasks_per_day"], 5)
        self.assertEqual(w.mini_coder.settings["max_tasks_per_day"], 5)
        self.assertIn("flag:lim:20", self.button_map(body2))
        self.assertEqual(len(self.audit()), 2)

    def test_limit_forbidden_callback_rejected_without_change(self):
        bad_data = ("flag:lim:7", "flag:lim:0", "flag:lim:on",
                    "flag:lim:020", "flag:13:on")
        w = self.make_worker([[callback_update(i + 1, data, cb_id=f"bad-lim-{i}")
                               for i, data in enumerate(bad_data)]])
        before = self.config_path.read_bytes()
        self.assertEqual(w.poll_telegram(timeout=0), len(bad_data))
        for body in self.world.sends():
            self.assertIn("⛔ 허용되지 않은 플래그 동작", body["text"])
            self.assertNotIn("reply_markup", body)
        self.assertEqual(self.config_path.read_bytes(), before)
        self.assertEqual(self.audit(), [])

    def test_limit_callback_from_other_chat_ignored_silently(self):
        def set_five(doc):
            doc["mini_coder"]["max_tasks_per_day"] = 5

        w = self.make_worker([[callback_update(1, "flag:lim:20", chat_id="999999", cb_id="x")]],
                             config_mutator=set_five)
        before = self.config_path.read_bytes()
        self.assertEqual(w.poll_telegram(timeout=0), 0)
        self.assertEqual(self.world.sends(), [])
        self.assertEqual(self.world.bodies("answerCallbackQuery"), [])
        self.assertEqual(self.config_path.read_bytes(), before)
        self.assertEqual(self.audit(), [])
        self.assertEqual(w.bot.unauthorized_ignored, 1)

    def test_limit_text_command_5_20_toggle(self):
        w = self.make_worker([[tg_update(1, "/flag mini_coder.max_tasks_per_day 20")]])
        self.assertEqual(w.poll_telegram(timeout=0), 1)
        body = self.world.sends()[0]
        self.assertIn("✅ mini_coder.max_tasks_per_day: 미설정 → 20회", body["text"])
        self.assertIn("즉시 반영", body["text"])
        self.assertEqual(self.read_config()["mini_coder"]["max_tasks_per_day"], 20)
        self.assertEqual(w.mini_coder.settings["max_tasks_per_day"], 20)
        self.assertIn("flag:lim:5", self.button_map(body))

    def test_flag_provider_failure_falls_back_to_safe_keyboard(self):
        self.world = FlagWorld([[tg_update(1, "/flag")], []])
        bot = telegram_bot.TelegramCommandBot(
            TOKEN, CHAT_ID, transport=fakes.FakeTransport(self.world.handler),
            log=self.logs.append,
            flag_provider=lambda: (_ for _ in ()).throw(RuntimeError("boom")))
        self.logs.clear()
        handled = bot.poll_once({}, {"flag": lambda arg, msg: "🚩 안전 플래그 (텍스트)"})
        self.assertEqual(handled, 1)
        body = self.world.sends()[0]
        self.assertEqual(body["text"], "🚩 안전 플래그 (텍스트)")
        self.assertEqual(len(body["reply_markup"]["inline_keyboard"]), 13)
        self.assertTrue(any("telegram flag build failed" in line for line in self.logs))


if __name__ == "__main__":
    unittest.main()

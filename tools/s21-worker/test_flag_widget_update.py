"""텔레그램 `/flag` widget_update.enabled 1탭 ON/OFF 토글 테스트.

- flag_store allowlist: `widget_update.enabled` 는 boolean(True/False)만 허용 · 기존 8종(index 0..7) 순서 보존,
  새 키는 맨 끝(index 8) → `flag:0:on` ~ `flag:7:off` 호환 100% 유지
- 기본값·미설정 false(보수적 fail-closed) · 엄격 boolean allowlist · config.json 원자적 저장(0o600)
- `/flag` 1탭 버튼(flag:8:on/off) — `🟢 원격 업데이트 ON` / `⚪ 원격 업데이트 OFF`
  (index 7 `상태 위젯` 버튼과 라벨·콜백이 분명히 구분된다)
- ON 즉시 런타임 `modules.widget_update.enabled=true` 반영 + `state.last_run["widget_update"]` 초기화로
  60초 대기 없이 다음 사이클에 첫 `GET /widget/update-apply/next` (기존 `due_modules` 스케줄 로직만 사용)
- OFF 는 config 만 끄고 예약 유지 · 재시작 시 config.json 저장값 복원(stale config 사본에도 유지)
- `widget_update` 의 다른 설정(interval_seconds·relay_url·request_timeout_seconds·allow_hosts)은 보존
- 비인가 chat_id 는 조용히 무시 · 허용 외 키·인덱스·값 거부
"""

from __future__ import annotations

import copy
import json
import tempfile
import unittest
from pathlib import Path
from urllib import parse as urlparse

import fakes
from modules import flag_store
from modules.flag_store import (
    AI_OFFICE_FLAG_KEY,
    FLAG_ALLOWLIST,
    FLAG_KEYS,
    STATUS_METRICS_FLAG_KEY,
    STATUS_WIDGET_FLAG_KEY,
    WIDGET_UPDATE_FLAG_KEY,
    FlagError,
    FlagStore,
)
from telegram_bot import build_flag_keyboard, parse_flag_callback
from worker import Worker, load_worker_config

TG_TOKEN = "123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi"
CHAT_ID = "777001"
NOW = 1_800_000_000.0
RELAY_URL = "https://kkabi-remote-web-relay.example.workers.dev"
RELAY_TOKEN = "relay-test-token-0123456789abcdef"
OTHER_MODULES = (
    "github_watcher", "ddalkak_watcher", "notion_watcher", "site_health", "web_qa",
    "giveaway_watch", "gitbap_digest", "junior_news", "rate_watch",
    "mark_watch", "mark_diff", "kakao_place", "kakao_memo", "worker_health",
)

BASE_CONFIG = {
    "version": 1,
    "poll_slice_seconds": 1,
    "modules": {
        **{name: {"enabled": False} for name in OTHER_MODULES},
        "status_metrics": {"enabled": False, "interval_seconds": 900, "relay_url": RELAY_URL},
        "widget_update": {"enabled": False, "interval_seconds": 60, "relay_url": RELAY_URL,
                          "request_timeout_seconds": 10, "allow_hosts": ["workers.dev"]},
    },
    "mini_coder": {"enabled": True, "allowed_repos": {},
                   "self_improve": {"enabled": False},
                   "allow_ai_office": False, "allow_status_widget": False},
    "commands": {"enabled": False},
    "telegram_commands": {"enabled": True},
    "auto_update": {"enabled": False},
    "remote_config": {"enabled": False},
    "self_update": {"enabled": False},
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
    """텔레그램 getUpdates/sendMessage + Worker GET /widget/update-apply/next 최소 목."""

    def __init__(self, update_batches):
        self.batches = list(update_batches)
        self.requests = []
        self.polls = []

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
        if (parsed.netloc.endswith(".workers.dev")
                and parsed.path == "/widget/update-apply/next"):
            self.polls.append({"method": method, "url": url,
                               "headers": dict(headers or {}), "body": body})
            return fakes.json_response(None, status=204)
        raise AssertionError(f"unexpected request: {method} {url}")

    def bodies(self, action):
        return [r["body"] for r in self.requests if r["action"] == action]

    def sends(self):
        return self.bodies("sendMessage")


class WidgetUpdateFlagStoreTests(unittest.TestCase):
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

    def test_widget_update_key_is_boolean_allowlist_at_index_8(self):
        self.assertEqual(WIDGET_UPDATE_FLAG_KEY, "widget_update.enabled")
        self.assertEqual(FLAG_ALLOWLIST[WIDGET_UPDATE_FLAG_KEY],
                         ("modules", "widget_update", "enabled"))
        # 기존 8종(index 0..7) 순서 그대로 · widget_update 는 index 8 (뒤에 신규 4종 index 9..12)
        self.assertEqual(len(FLAG_KEYS), 13)
        self.assertEqual(FLAG_KEYS.index(WIDGET_UPDATE_FLAG_KEY), 8)
        expected_prefix = (
            "junior_news.html_enabled", "junior_news.dry_run", "giveaway_watch.enabled",
            "mini_coder.self_improve.enabled", "issue_queue.enabled",
            "mini_coder.allow_ai_office", "mini_coder.allow_status_widget",
            "status_metrics.enabled",
        )
        self.assertEqual(FLAG_KEYS[:8], expected_prefix)
        self.assertEqual(FLAG_KEYS.index(STATUS_METRICS_FLAG_KEY), 7)
        self.assertEqual(FLAG_KEYS.index(STATUS_WIDGET_FLAG_KEY), 6)
        self.assertEqual(FLAG_KEYS.index(AI_OFFICE_FLAG_KEY), 5)
        self.assertEqual(flag_store.validate_flag_key(WIDGET_UPDATE_FLAG_KEY),
                         WIDGET_UPDATE_FLAG_KEY)
        self.assertIn(WIDGET_UPDATE_FLAG_KEY, flag_store.DEFAULT_FALSE_FLAGS)
        self.assertIn(STATUS_METRICS_FLAG_KEY, flag_store.DEFAULT_FALSE_FLAGS)
        doc = self.read_config()
        self.assertIs(flag_store.read_flag(doc, WIDGET_UPDATE_FLAG_KEY), False)
        doc["modules"]["widget_update"]["enabled"] = "true"
        self.assertIsNone(flag_store.read_flag(doc, WIDGET_UPDATE_FLAG_KEY))
        self.assertIsNone(flag_store.read_flag({"modules": {}}, WIDGET_UPDATE_FLAG_KEY))
        # 임의 키·다른 widget_update 설정은 여전히 거부
        for bad in ("widget_update", "widget_update.interval_seconds",
                    "widget_update.relay_url", "widget_update.request_timeout_seconds",
                    "widget_update.allow_hosts", "modules.widget_update.enabled",
                    "modules.widget_update.interval_seconds", "modules.widget_update.relay_url",
                    "widget_update.enabled.x", "widget_update.enabled2"):
            with self.subTest(bad=bad):
                with self.assertRaises(FlagError):
                    self.store.set_flag(bad, True)

    def test_set_flag_accepts_only_bool_and_writes_atomically(self):
        before = self.config_path.read_bytes()
        for bad in ("true", "false", "on", "off", 1, 0, None, [], {}):
            with self.subTest(bad=bad):
                with self.assertRaises(FlagError):
                    self.store.set_flag(WIDGET_UPDATE_FLAG_KEY, bad)
        self.assertEqual(self.config_path.read_bytes(), before)
        self.assertFalse((self.base / "state").exists())

        result = self.store.set_flag(WIDGET_UPDATE_FLAG_KEY, True)
        self.assertTrue(result["changed"])
        self.assertIs(result["old"], False)
        self.assertIs(result["new"], True)
        doc = self.read_config()
        self.assertIs(doc["modules"]["widget_update"]["enabled"], True)
        # 다른 widget_update 설정·다른 모듈 원문은 보존
        block = doc["modules"]["widget_update"]
        self.assertEqual(block["interval_seconds"], 60)
        self.assertEqual(block["relay_url"], RELAY_URL)
        self.assertEqual(block["request_timeout_seconds"], 10)
        self.assertEqual(block["allow_hosts"], ["workers.dev"])
        self.assertEqual(doc["modules"]["status_metrics"], BASE_CONFIG["modules"]["status_metrics"])
        self.assertEqual(doc["modules"]["site_health"], BASE_CONFIG["modules"]["site_health"])
        self.assertEqual(self.config_path.stat().st_mode & 0o777, 0o600)
        self.assertEqual([p.name for p in self.base.iterdir() if ".tmp" in p.name], [])
        audit = self.store.load_audit()
        self.assertEqual(len(audit), 1)
        self.assertEqual(audit[-1]["key"], WIDGET_UPDATE_FLAG_KEY)
        self.assertIs(audit[-1]["old"], False)
        self.assertIs(audit[-1]["new"], True)

        result2 = self.store.set_flag(WIDGET_UPDATE_FLAG_KEY, False)
        self.assertTrue(result2["changed"])
        self.assertIs(result2["old"], True)
        self.assertIs(result2["new"], False)
        self.assertIs(self.read_config()["modules"]["widget_update"]["enabled"], False)
        self.assertEqual(len(self.store.load_audit()), 2)

    def test_unset_is_default_false_for_current_values(self):
        self.config_path.write_text(json.dumps({"modules": {}}), encoding="utf-8")
        values = self.store.current_values()
        self.assertIs(values[WIDGET_UPDATE_FLAG_KEY], False)
        self.assertIs(values[STATUS_METRICS_FLAG_KEY], False)
        # 다른 미설정 플래그는 기존대로 None 유지
        self.assertIsNone(values["issue_queue.enabled"])
        self.assertIsNone(values["junior_news.dry_run"])


class WidgetUpdateFlagKeyboardTests(unittest.TestCase):
    def test_widget_update_button_text_and_callback(self):
        keyboard = build_flag_keyboard({WIDGET_UPDATE_FLAG_KEY: False})
        rows = keyboard["inline_keyboard"]
        self.assertEqual(len(rows), 13)
        button = rows[8][0]
        self.assertEqual(button["text"], "⚪ 원격 업데이트 OFF")
        self.assertEqual(button["callback_data"], "flag:8:on")
        self.assertEqual(parse_flag_callback("flag:8:on"), (WIDGET_UPDATE_FLAG_KEY, "on"))

        on_keyboard = build_flag_keyboard({WIDGET_UPDATE_FLAG_KEY: True})
        on_button = on_keyboard["inline_keyboard"][8][0]
        self.assertEqual(on_button["text"], "🟢 원격 업데이트 ON")
        self.assertEqual(on_button["callback_data"], "flag:8:off")
        self.assertEqual(parse_flag_callback("flag:8:off"), (WIDGET_UPDATE_FLAG_KEY, "off"))

        # 기존 버튼(index 7 상태 위젯 · index 0)은 그대로 — 라벨·콜백이 섞이지 않는다
        both = build_flag_keyboard({STATUS_METRICS_FLAG_KEY: False, WIDGET_UPDATE_FLAG_KEY: False})
        metrics_button = both["inline_keyboard"][7][0]
        update_button = both["inline_keyboard"][8][0]
        self.assertEqual(metrics_button["text"], "⚪ 상태 위젯 OFF")
        self.assertEqual(metrics_button["callback_data"], "flag:7:on")
        self.assertEqual(update_button["text"], "⚪ 원격 업데이트 OFF")
        self.assertEqual(update_button["callback_data"], "flag:8:on")
        self.assertNotEqual(metrics_button["text"].split(" ", 1)[1],
                            update_button["text"].split(" ", 1)[1])
        self.assertEqual(rows[7][0]["callback_data"], "flag:7:on")
        self.assertEqual(parse_flag_callback("flag:7:on"), (STATUS_METRICS_FLAG_KEY, "on"))
        self.assertEqual(rows[0][0]["callback_data"], "flag:0:on")
        self.assertEqual(parse_flag_callback("flag:0:on"), ("junior_news.html_enabled", "on"))

    def test_index_9_and_out_of_range_rejected(self):
        for bad in ("flag:13:on", "flag:13:off", "flag:14:on", "flag:12:maybe", "flag:12:toggle",
                    "flag:9:maybe", "flag:9:toggle", "flag:10:toggle", "flag:11:toggle",
                    "flag:8:maybe", "flag:8:toggle",
                    "flag:8:ON", "flag:08:on", "flag:8:on:extra"):
            with self.subTest(bad=bad):
                self.assertIsNone(parse_flag_callback(bad))


class WidgetUpdateFlagWorkerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.config_path = self.base / "config.json"
        self.config_path.write_text(json.dumps(BASE_CONFIG, ensure_ascii=False, indent=2),
                                    encoding="utf-8")
        self.env = {"TELEGRAM_BOT_TOKEN": TG_TOKEN, "TELEGRAM_CHAT_ID": CHAT_ID,
                    "RELAY_TOKEN": RELAY_TOKEN}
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
        return Worker(cfg, self.env, self.base, config_path=self.config_path,
                      transport=transport, now_fn=lambda: self.now,
                      resolver=fakes.public_resolver,
                      sleep_fn=lambda s: None, log=self.logs.append)

    def test_default_is_false_and_listing_shows_off(self):
        w = self.make_worker([])
        self.assertIs(w._flag_values()[WIDGET_UPDATE_FLAG_KEY], False)
        self.assertNotIn("widget_update", w.enabled_module_names())
        self.assertIs(load_worker_config(self.config_path)["modules"]["widget_update"]["enabled"],
                      False)
        listing = w._flag_list_text()
        self.assertIn("widget_update.enabled = off", listing)
        self.assertIn("13종", listing)
        self.assertEqual(self.world.polls, [])

    def test_missing_key_in_config_also_defaults_to_false(self):
        doc = copy.deepcopy(BASE_CONFIG)
        doc["modules"].pop("widget_update")
        self.write_config(doc)
        w = self.make_worker([[text_update(1, "/flag")]])
        self.assertIs(w._flag_values()[WIDGET_UPDATE_FLAG_KEY], False)
        self.assertEqual(w.poll_telegram(timeout=0), 1)
        body = self.world.sends()[0]
        self.assertIn("widget_update.enabled = off", body["text"])
        buttons = self.button_map(body)
        self.assertEqual(buttons["flag:8:on"], "⚪ 원격 업데이트 OFF")
        self.assertEqual(buttons["flag:7:on"], "⚪ 상태 위젯 OFF")

    def test_callback_on_enables_and_first_poll_without_60s_wait(self):
        w = self.make_worker([[callback_update(1, "flag:8:on", cb_id="wu-on")]])
        self.assertEqual(w.poll_telegram(timeout=0), 1)
        sends = self.world.sends()
        self.assertEqual(len(sends), 1)
        self.assertIn("✅ widget_update.enabled: off → on", sends[0]["text"])
        self.assertIn("즉시 반영", sends[0]["text"])
        self.assertEqual(self.button_map(sends[0])["flag:8:off"], "🟢 원격 업데이트 ON")
        self.assertEqual(self.button_map(sends[0])["flag:7:on"], "⚪ 상태 위젯 OFF")
        doc = self.read_config()
        self.assertIs(doc["modules"]["widget_update"]["enabled"], True)
        # 다른 widget_update 설정 보존
        self.assertEqual(doc["modules"]["widget_update"]["interval_seconds"], 60)
        self.assertEqual(doc["modules"]["widget_update"]["relay_url"], RELAY_URL)
        self.assertEqual(doc["modules"]["widget_update"]["allow_hosts"], ["workers.dev"])
        self.assertIs(w.config["modules"]["widget_update"]["enabled"], True)
        self.assertIn("widget_update", w.enabled_module_names())
        audit = self.audit()
        self.assertEqual(len(audit), 1)
        self.assertEqual(audit[-1]["key"], WIDGET_UPDATE_FLAG_KEY)
        # 토글 자체는 폴링하지 않는다 — 다음 사이클에 곧바로 첫 폴링
        self.assertEqual(self.world.polls, [])
        summary = w.run_once(poll_telegram=False, now=NOW)
        self.assertIn("widget_update", summary["modules"])
        self.assertTrue(summary["modules"]["widget_update"]["ok"])
        self.assertEqual(len(self.world.polls), 1)
        poll = self.world.polls[0]
        self.assertEqual(poll["method"], "GET")
        self.assertEqual(poll["url"], RELAY_URL + "/widget/update-apply/next")
        self.assertEqual(poll["headers"]["Authorization"], f"Bearer {RELAY_TOKEN}")
        # 204 대기 없음 → apply(자기 업데이트) 0회
        self.assertEqual(w.restart_requested, False)
        self.assertFalse((self.base / "state.json").read_text(encoding="utf-8").count(
            RELAY_TOKEN))

        # 60초 안 지나면 다시 폴링하지 않는다(기존 주기 로직 그대로)
        self.now = NOW + 5
        summary2 = w.run_once(poll_telegram=False, now=NOW + 5)
        self.assertNotIn("widget_update", summary2["modules"])
        self.assertEqual(len(self.world.polls), 1)

        # OFF → 다음 사이클에도 폴링 없음
        self.world.batches.append([callback_update(2, "flag:8:off", cb_id="wu-off")])
        self.assertEqual(w.poll_telegram(timeout=0), 1)
        self.assertIn("✅ widget_update.enabled: on → off", self.world.sends()[1]["text"])
        self.assertIs(self.read_config()["modules"]["widget_update"]["enabled"], False)
        self.assertIs(w.config["modules"]["widget_update"]["enabled"], False)
        self.assertNotIn("widget_update", w.enabled_module_names())
        self.now = NOW + 10
        summary3 = w.run_once(poll_telegram=False, now=NOW + 10)
        self.assertNotIn("widget_update", summary3["modules"])
        self.assertEqual(len(self.world.polls), 1)

        # 다시 ON — last_run 이 10초 전이라 원래는 60초를 더 기다려야 하지만 schedule 초기화로 즉시 폴링
        self.world.batches.append([callback_update(3, "flag:8:on", cb_id="wu-on2")])
        self.assertEqual(w.poll_telegram(timeout=0), 1)
        self.assertTrue(any("schedule reset" in line for line in self.logs))
        self.world.batches.clear()
        self.now = NOW + 11
        summary4 = w.run_once(poll_telegram=False, now=NOW + 11)
        self.assertIn("widget_update", summary4["modules"])
        self.assertEqual(len(self.world.polls), 2)
        self.assertEqual(len(self.audit()), 3)

    def test_off_keeps_other_flags_and_config_untouched(self):
        before = self.read_config()
        w = self.make_worker([
            [callback_update(1, "flag:8:on", cb_id="wu-on"),
             callback_update(2, "flag:7:on", cb_id="sm-on")],
        ])
        self.assertEqual(w.poll_telegram(timeout=0), 2)
        doc = self.read_config()
        self.assertIs(doc["modules"]["widget_update"]["enabled"], True)
        self.assertIs(doc["modules"]["status_metrics"]["enabled"], True)
        self.assertEqual(doc["modules"]["site_health"], before["modules"]["site_health"])
        self.assertEqual(doc["modules"]["widget_update"]["interval_seconds"], 60)
        self.assertEqual(doc["modules"]["widget_update"]["relay_url"], RELAY_URL)
        self.assertEqual(doc["modules"]["status_metrics"]["interval_seconds"], 900)
        # widget_update 끄기는 status_metrics 토글을 건드리지 않는다
        self.world.batches.append([callback_update(3, "flag:8:off", cb_id="wu-off")])
        self.assertEqual(w.poll_telegram(timeout=0), 1)
        doc2 = self.read_config()
        self.assertIs(doc2["modules"]["widget_update"]["enabled"], False)
        self.assertIs(doc2["modules"]["status_metrics"]["enabled"], True)

    def test_persisted_flag_restored_on_restart_with_stale_config(self):
        w = self.make_worker([[callback_update(1, "flag:8:on", cb_id="wu-on")]])
        self.assertEqual(w.poll_telegram(timeout=0), 1)
        self.assertIs(self.read_config()["modules"]["widget_update"]["enabled"], True)

        stale_off = copy.deepcopy(BASE_CONFIG)  # 재시작 시 넘긴 config 사본은 아직 off
        w2 = self.make_worker([], config=stale_off)
        self.assertIs(w2.config["modules"]["widget_update"]["enabled"], True)
        self.assertIs(w2._base_config["modules"]["widget_update"]["enabled"], True)
        self.assertIs(w2._flag_values()[WIDGET_UPDATE_FLAG_KEY], True)
        self.assertIn("widget_update", w2.enabled_module_names())
        self.assertIn("widget_update.enabled = on", w2._flag_list_text())

        # 재시작 뒤 OFF 로 저장하면, 다음 재시작에 stale on config 를 넘겨도 off 유지
        self.world.batches.append([callback_update(2, "flag:8:off", cb_id="wu-off")])
        self.assertEqual(w2.poll_telegram(timeout=0), 1)
        self.assertIs(self.read_config()["modules"]["widget_update"]["enabled"], False)
        stale_on = copy.deepcopy(BASE_CONFIG)
        stale_on["modules"]["widget_update"]["enabled"] = True
        w3 = self.make_worker([], config=stale_on)
        self.assertIs(w3.config["modules"]["widget_update"]["enabled"], False)
        self.assertIs(w3._base_config["modules"]["widget_update"]["enabled"], False)
        self.assertNotIn("widget_update", w3.enabled_module_names())
        self.assertIn("widget_update.enabled = off", w3._flag_list_text())

    def test_flag_on_clears_conflicting_toggle_override(self):
        state = {"version": 2, "module_toggles": {"widget_update": False}}
        (self.base / "state.json").write_text(json.dumps(state, ensure_ascii=False),
                                               encoding="utf-8")
        w = self.make_worker([[callback_update(1, "flag:8:on", cb_id="wu-on")]])
        # /toggle 덮어쓰기가 남아 있으면 꺼진 상태로 보인다
        self.assertNotIn("widget_update", w.enabled_module_names())
        self.assertEqual(w.poll_telegram(timeout=0), 1)
        self.assertNotIn("widget_update", w.state["module_toggles"])
        self.assertIn("widget_update", w.enabled_module_names())
        self.assertIn("즉시 반영", self.world.sends()[0]["text"])
        summary = w.run_once(poll_telegram=False, now=NOW)
        self.assertIn("widget_update", summary["modules"])
        self.assertEqual(len(self.world.polls), 1)

    def test_invalid_word_and_forbidden_keys_change_nothing(self):
        w = self.make_worker([])
        before = self.config_path.read_bytes()
        message = {"chat": {"id": int(CHAT_ID)}}
        dispatch = w._bot_dispatchers()["flag"]
        reply = dispatch(f"{WIDGET_UPDATE_FLAG_KEY} maybe", message)
        self.assertIn("사용법: /flag", reply)
        for bad in ("widget_update.interval_seconds on", "widget_update.relay_url on",
                    "widget_update.allow_hosts on", "modules.widget_update.enabled on",
                    "widget_update on"):
            with self.subTest(bad=bad):
                self.assertIn("⛔", dispatch(bad, message))
        self.assertEqual(self.config_path.read_bytes(), before)
        self.assertEqual(self.audit(), [])

    def test_unauthorized_chat_and_bad_index_rejected_without_change(self):
        w = self.make_worker([[callback_update(1, "flag:8:on", chat_id="999999", cb_id="x")]])
        before = self.config_path.read_bytes()
        self.assertEqual(w.poll_telegram(timeout=0), 0)
        self.assertEqual(self.world.sends(), [])
        self.assertEqual(self.config_path.read_bytes(), before)

        w2 = self.make_worker([[callback_update(1, "flag:13:on", cb_id="bad")]])
        before2 = self.config_path.read_bytes()
        self.assertEqual(w2.poll_telegram(timeout=0), 1)
        for body in self.world.sends():
            self.assertIn("⛔ 허용되지 않은 플래그 동작", body["text"])
            self.assertNotIn("reply_markup", body)
        self.assertEqual(self.config_path.read_bytes(), before2)
        self.assertEqual(self.audit(), [])

        message = {"chat": {"id": int(CHAT_ID)}}
        reply = w2._bot_dispatchers()["flag"](f"{WIDGET_UPDATE_FLAG_KEY} on", message)
        self.assertIn("✅ widget_update.enabled", reply)
        self.assertIs(w2._bot_dispatchers()["flag"](f"{WIDGET_UPDATE_FLAG_KEY} off", None), "")


if __name__ == "__main__":
    unittest.main()

"""텔레그램 `/flag` status_metrics.enabled 1탭 ON/OFF 토글 테스트.

- flag_store allowlist: `status_metrics.enabled` 는 boolean(True/False)만 허용 · 기존 7종(index 0..6) 순서 보존,
  `status_metrics.enabled` 는 index 7 (뒤에 `widget_update.enabled` index 8) → `flag:0:on` ~ `flag:6:off` 호환 100% 유지
- 기본값·미설정 false(보수적 fail-closed) · 엄격 boolean allowlist · config.json 원자적 저장(0o600)
- `/flag` 1탭 버튼(flag:7:on/off) — `🟢 상태 위젯 ON` / `⚪ 상태 위젯 OFF`
- ON 즉시 런타임 `modules.status_metrics.enabled=true` 반영 + `state.last_run["status_metrics"]` 초기화로
  15분 대기 없이 다음 사이클에 첫 `POST /metrics` (기존 `due_modules` 스케줄 로직만 사용)
- OFF 는 config 만 끄고 예약 유지 · 재시작 시 config.json 저장값 복원(stale config 사본에도 유지)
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
    "giveaway_watch", "gitbap_digest", "notion_watcher", "junior_news", "rate_watch",
    "mark_watch", "mark_diff", "kakao_place", "kakao_memo", "worker_health",
)

BASE_CONFIG = {
    "version": 1,
    "poll_slice_seconds": 1,
    "modules": {
        **{name: {"enabled": False} for name in OTHER_MODULES},
        "status_metrics": {"enabled": False, "interval_seconds": 900, "relay_url": RELAY_URL},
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
    """텔레그램 getUpdates/sendMessage + Worker POST /metrics 최소 목."""

    def __init__(self, update_batches):
        self.batches = list(update_batches)
        self.requests = []
        self.metrics = []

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
        if parsed.netloc.endswith(".workers.dev") and parsed.path == "/metrics":
            self.metrics.append({"method": method, "url": url,
                                 "headers": dict(headers or {}), "body": body})
            return fakes.json_response(None, status=200)
        raise AssertionError(f"unexpected request: {method} {url}")

    def bodies(self, action):
        return [r["body"] for r in self.requests if r["action"] == action]

    def sends(self):
        return self.bodies("sendMessage")


class StatusMetricsFlagStoreTests(unittest.TestCase):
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

    def test_status_metrics_key_is_boolean_allowlist_at_index_7(self):
        self.assertEqual(STATUS_METRICS_FLAG_KEY, "status_metrics.enabled")
        self.assertEqual(FLAG_ALLOWLIST[STATUS_METRICS_FLAG_KEY],
                         ("modules", "status_metrics", "enabled"))
        # 기존 7종(index 0..6) 순서 그대로 · status_metrics 는 index 7 (뒤에 widget_update index 8 · 신규 4종 index 9..12)
        self.assertEqual(len(FLAG_KEYS), 13)
        self.assertEqual(FLAG_KEYS.index(STATUS_METRICS_FLAG_KEY), 7)
        self.assertEqual(FLAG_KEYS.index("widget_update.enabled"), 8)
        self.assertEqual(FLAG_KEYS[9:], ("geo_audit.enabled", "release_watch.enabled",
                                         "ssl_cert_watch.enabled", "security_scan.enabled"))
        expected_prefix = (
            "junior_news.html_enabled", "junior_news.dry_run", "giveaway_watch.enabled",
            "mini_coder.self_improve.enabled", "issue_queue.enabled",
            "mini_coder.allow_ai_office", "mini_coder.allow_status_widget",
        )
        self.assertEqual(FLAG_KEYS[:7], expected_prefix)
        self.assertEqual(FLAG_KEYS.index(STATUS_WIDGET_FLAG_KEY), 6)
        self.assertEqual(FLAG_KEYS.index(AI_OFFICE_FLAG_KEY), 5)
        self.assertEqual(flag_store.validate_flag_key(STATUS_METRICS_FLAG_KEY),
                         STATUS_METRICS_FLAG_KEY)
        doc = self.read_config()
        self.assertIs(flag_store.read_flag(doc, STATUS_METRICS_FLAG_KEY), False)
        doc["modules"]["status_metrics"]["enabled"] = "true"
        self.assertIsNone(flag_store.read_flag(doc, STATUS_METRICS_FLAG_KEY))
        self.assertIsNone(flag_store.read_flag({"modules": {}}, STATUS_METRICS_FLAG_KEY))
        # 임의 키·다른 status_metrics 설정은 여전히 거부
        for bad in ("status_metrics", "status_metrics.interval_seconds",
                    "status_metrics.relay_url", "modules.status_metrics.interval_seconds",
                    "modules.status_metrics.relay_url", "modules.status_metrics.enabled",
                    "status_metrics.enabled.x", "status_metrics.enabled2"):
            with self.subTest(bad=bad):
                with self.assertRaises(FlagError):
                    self.store.set_flag(bad, True)

    def test_set_flag_accepts_only_bool_and_writes_atomically(self):
        before = self.config_path.read_bytes()
        for bad in ("true", "false", "on", "off", 1, 0, None, [], {}):
            with self.subTest(bad=bad):
                with self.assertRaises(FlagError):
                    self.store.set_flag(STATUS_METRICS_FLAG_KEY, bad)
        self.assertEqual(self.config_path.read_bytes(), before)
        self.assertFalse((self.base / "state").exists())

        result = self.store.set_flag(STATUS_METRICS_FLAG_KEY, True)
        self.assertTrue(result["changed"])
        self.assertIs(result["old"], False)
        self.assertIs(result["new"], True)
        doc = self.read_config()
        self.assertIs(doc["modules"]["status_metrics"]["enabled"], True)
        # 다른 status_metrics 설정·다른 모듈 원문은 보존
        self.assertEqual(doc["modules"]["status_metrics"]["interval_seconds"], 900)
        self.assertEqual(doc["modules"]["status_metrics"]["relay_url"], RELAY_URL)
        self.assertEqual(doc["modules"]["site_health"], BASE_CONFIG["modules"]["site_health"])
        self.assertEqual(doc["modules"]["github_watcher"], BASE_CONFIG["modules"]["github_watcher"])
        self.assertEqual(self.config_path.stat().st_mode & 0o777, 0o600)
        self.assertEqual([p.name for p in self.base.iterdir() if ".tmp" in p.name], [])
        audit = self.store.load_audit()
        self.assertEqual(len(audit), 1)
        self.assertEqual(audit[-1]["key"], STATUS_METRICS_FLAG_KEY)
        self.assertIs(audit[-1]["old"], False)
        self.assertIs(audit[-1]["new"], True)

        result2 = self.store.set_flag(STATUS_METRICS_FLAG_KEY, False)
        self.assertTrue(result2["changed"])
        self.assertIs(result2["old"], True)
        self.assertIs(result2["new"], False)
        self.assertIs(self.read_config()["modules"]["status_metrics"]["enabled"], False)
        self.assertEqual(len(self.store.load_audit()), 2)

    def test_unset_is_default_false_for_current_values(self):
        self.config_path.write_text(json.dumps({"modules": {}}), encoding="utf-8")
        values = self.store.current_values()
        self.assertIs(values[STATUS_METRICS_FLAG_KEY], False)
        # 다른 미설정 플래그는 기존대로 None 유지
        self.assertIsNone(values["issue_queue.enabled"])
        self.assertIsNone(values["junior_news.dry_run"])


class StatusMetricsFlagKeyboardTests(unittest.TestCase):
    def test_status_metrics_button_text_and_callback(self):
        keyboard = build_flag_keyboard({STATUS_METRICS_FLAG_KEY: False})
        rows = keyboard["inline_keyboard"]
        self.assertEqual(len(rows), 13)
        button = rows[7][0]
        self.assertEqual(button["text"], "⚪ 상태 위젯 OFF")
        self.assertEqual(button["callback_data"], "flag:7:on")
        self.assertEqual(parse_flag_callback("flag:7:on"), (STATUS_METRICS_FLAG_KEY, "on"))

        on_keyboard = build_flag_keyboard({STATUS_METRICS_FLAG_KEY: True})
        on_button = on_keyboard["inline_keyboard"][7][0]
        self.assertEqual(on_button["text"], "🟢 상태 위젯 ON")
        self.assertEqual(on_button["callback_data"], "flag:7:off")
        self.assertEqual(parse_flag_callback("flag:7:off"), (STATUS_METRICS_FLAG_KEY, "off"))

        # 기존 버튼(index 6 status-widget · index 0)은 그대로
        self.assertEqual(rows[6][0]["callback_data"], "flag:6:on")
        self.assertEqual(parse_flag_callback("flag:6:on"), (STATUS_WIDGET_FLAG_KEY, "on"))
        self.assertEqual(rows[0][0]["callback_data"], "flag:0:on")
        self.assertEqual(parse_flag_callback("flag:0:on"), ("junior_news.html_enabled", "on"))

    def test_index_8_and_out_of_range_rejected(self):
        for bad in ("flag:13:on", "flag:13:off", "flag:14:on", "flag:12:maybe", "flag:12:toggle",
                    "flag:9:maybe", "flag:9:toggle", "flag:10:toggle", "flag:11:toggle",
                    "flag:8:maybe", "flag:8:toggle", "flag:7:maybe", "flag:7:toggle"):
            with self.subTest(bad=bad):
                self.assertIsNone(parse_flag_callback(bad))


class StatusMetricsFlagWorkerTests(unittest.TestCase):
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
        self.assertIs(w._flag_values()[STATUS_METRICS_FLAG_KEY], False)
        self.assertNotIn("status_metrics", w.enabled_module_names())
        self.assertIs(load_worker_config(self.config_path)["modules"]["status_metrics"]["enabled"],
                      False)
        listing = w._flag_list_text()
        self.assertIn("status_metrics.enabled = off", listing)
        self.assertIn("13종", listing)
        self.assertEqual(self.world.metrics, [])

    def test_missing_key_in_config_also_defaults_to_false(self):
        doc = copy.deepcopy(BASE_CONFIG)
        doc["modules"].pop("status_metrics")
        self.write_config(doc)
        w = self.make_worker([[text_update(1, "/flag")]])
        self.assertIs(w._flag_values()[STATUS_METRICS_FLAG_KEY], False)
        self.assertEqual(w.poll_telegram(timeout=0), 1)
        body = self.world.sends()[0]
        self.assertIn("status_metrics.enabled = off", body["text"])
        buttons = self.button_map(body)
        self.assertEqual(buttons["flag:7:on"], "⚪ 상태 위젯 OFF")

    def test_callback_on_enables_and_first_push_without_15min_wait(self):
        w = self.make_worker([[callback_update(1, "flag:7:on", cb_id="sm-on")]])
        self.assertEqual(w.poll_telegram(timeout=0), 1)
        sends = self.world.sends()
        self.assertEqual(len(sends), 1)
        self.assertIn("✅ status_metrics.enabled: off → on", sends[0]["text"])
        self.assertIn("즉시 반영", sends[0]["text"])
        self.assertEqual(self.button_map(sends[0])["flag:7:off"], "🟢 상태 위젯 ON")
        doc = self.read_config()
        self.assertIs(doc["modules"]["status_metrics"]["enabled"], True)
        self.assertIs(w.config["modules"]["status_metrics"]["enabled"], True)
        self.assertIn("status_metrics", w.enabled_module_names())
        audit = self.audit()
        self.assertEqual(len(audit), 1)
        self.assertEqual(audit[-1]["key"], STATUS_METRICS_FLAG_KEY)
        self.assertEqual(self.world.metrics, [])
        # ON 직후 schedule 이 비어 다음 run_once 에서 곧바로 첫 POST /metrics
        summary = w.run_once(poll_telegram=False, now=NOW)
        self.assertIn("status_metrics", summary["modules"])
        self.assertTrue(summary["modules"]["status_metrics"]["ok"])
        self.assertEqual(len(self.world.metrics), 1)
        post = self.world.metrics[0]
        self.assertEqual(post["method"], "POST")
        self.assertEqual(post["url"], RELAY_URL + "/metrics")
        self.assertEqual(post["headers"]["Authorization"], f"Bearer {RELAY_TOKEN}")
        state = json.loads((self.base / "state.json").read_text(encoding="utf-8"))
        self.assertIs(state["modules"]["status_metrics"]["last_push_ok"], True)

        # 900초 안 지나면 다시 push 하지 않는다(기존 주기 로직 그대로)
        self.now = NOW + 5
        summary2 = w.run_once(poll_telegram=False, now=NOW + 5)
        self.assertNotIn("status_metrics", summary2["modules"])
        self.assertEqual(len(self.world.metrics), 1)

        # OFF → 다음 사이클에도 push 없음
        self.world.batches.append([callback_update(2, "flag:7:off", cb_id="sm-off")])
        self.assertEqual(w.poll_telegram(timeout=0), 1)
        self.assertIn("✅ status_metrics.enabled: on → off", self.world.sends()[1]["text"])
        self.assertIs(self.read_config()["modules"]["status_metrics"]["enabled"], False)
        self.assertIs(w.config["modules"]["status_metrics"]["enabled"], False)
        self.assertNotIn("status_metrics", w.enabled_module_names())
        self.now = NOW + 10
        summary3 = w.run_once(poll_telegram=False, now=NOW + 10)
        self.assertNotIn("status_metrics", summary3["modules"])
        self.assertEqual(len(self.world.metrics), 1)

        # 다시 ON — last_run 이 10초 전이라 원래는 900초를 더 기다려야 하지만 schedule 초기화로 즉시 push
        self.world.batches.append([callback_update(3, "flag:7:on", cb_id="sm-on2")])
        self.assertEqual(w.poll_telegram(timeout=0), 1)
        self.assertTrue(any("schedule reset" in line for line in self.logs))
        self.world.batches.clear()
        self.now = NOW + 11
        summary4 = w.run_once(poll_telegram=False, now=NOW + 11)
        self.assertIn("status_metrics", summary4["modules"])
        self.assertEqual(len(self.world.metrics), 2)
        self.assertEqual(len(self.audit()), 3)

    def test_off_keeps_other_flags_and_config_untouched(self):
        before = self.read_config()
        w = self.make_worker([
            [callback_update(1, "flag:7:on", cb_id="sm-on"),
             callback_update(2, "flag:6:on", cb_id="sw-on")],
        ])
        # mini_coder 없이도 status_metrics 토글은 동작하고 다른 키는 그대로
        self.assertEqual(w.poll_telegram(timeout=0), 2)
        doc = self.read_config()
        self.assertIs(doc["modules"]["status_metrics"]["enabled"], True)
        self.assertIs(doc["mini_coder"]["allow_status_widget"], True)
        self.assertEqual(doc["modules"]["site_health"], before["modules"]["site_health"])
        self.assertEqual(doc["modules"]["status_metrics"]["interval_seconds"], 900)
        self.assertEqual(doc["modules"]["status_metrics"]["relay_url"], RELAY_URL)
        # status_metrics 끄기는 status-widget 토글을 건드리지 않는다
        self.world.batches.append([callback_update(3, "flag:7:off", cb_id="sm-off")])
        self.assertEqual(w.poll_telegram(timeout=0), 1)
        doc2 = self.read_config()
        self.assertIs(doc2["modules"]["status_metrics"]["enabled"], False)
        self.assertIs(doc2["mini_coder"]["allow_status_widget"], True)

    def test_persisted_flag_restored_on_restart_with_stale_config(self):
        w = self.make_worker([[callback_update(1, "flag:7:on", cb_id="sm-on")]])
        self.assertEqual(w.poll_telegram(timeout=0), 1)
        self.assertIs(self.read_config()["modules"]["status_metrics"]["enabled"], True)

        stale_off = copy.deepcopy(BASE_CONFIG)  # 재시작 시 넘긴 config 사본은 아직 off
        w2 = self.make_worker([], config=stale_off)
        self.assertIs(w2.config["modules"]["status_metrics"]["enabled"], True)
        self.assertIs(w2._base_config["modules"]["status_metrics"]["enabled"], True)
        self.assertIs(w2._flag_values()[STATUS_METRICS_FLAG_KEY], True)
        self.assertIn("status_metrics", w2.enabled_module_names())
        self.assertIn("status_metrics.enabled = on", w2._flag_list_text())

        # 재시작 뒤 OFF 로 저장하면, 다음 재시작에 stale on config 를 넘겨도 off 유지
        self.world.batches.append([callback_update(2, "flag:7:off", cb_id="sm-off")])
        self.assertEqual(w2.poll_telegram(timeout=0), 1)
        self.assertIs(self.read_config()["modules"]["status_metrics"]["enabled"], False)
        stale_on = copy.deepcopy(BASE_CONFIG)
        stale_on["modules"]["status_metrics"]["enabled"] = True
        w3 = self.make_worker([], config=stale_on)
        self.assertIs(w3.config["modules"]["status_metrics"]["enabled"], False)
        self.assertIs(w3._base_config["modules"]["status_metrics"]["enabled"], False)
        self.assertNotIn("status_metrics", w3.enabled_module_names())
        self.assertIn("status_metrics.enabled = off", w3._flag_list_text())

    def test_flag_on_clears_conflicting_toggle_override(self):
        state = {"version": 2, "module_toggles": {"status_metrics": False}}
        (self.base / "state.json").write_text(json.dumps(state, ensure_ascii=False),
                                               encoding="utf-8")
        w = self.make_worker([[callback_update(1, "flag:7:on", cb_id="sm-on")]])
        # /toggle 덮어쓰기가 남아 있으면 꺼진 상태로 보인다
        self.assertNotIn("status_metrics", w.enabled_module_names())
        self.assertEqual(w.poll_telegram(timeout=0), 1)
        self.assertNotIn("status_metrics", w.state["module_toggles"])
        self.assertIn("status_metrics", w.enabled_module_names())
        self.assertIn("즉시 반영", self.world.sends()[0]["text"])
        summary = w.run_once(poll_telegram=False, now=NOW)
        self.assertIn("status_metrics", summary["modules"])
        self.assertEqual(len(self.world.metrics), 1)

    def test_invalid_word_and_forbidden_keys_change_nothing(self):
        w = self.make_worker([])
        before = self.config_path.read_bytes()
        message = {"chat": {"id": int(CHAT_ID)}}
        dispatch = w._bot_dispatchers()["flag"]
        reply = dispatch(f"{STATUS_METRICS_FLAG_KEY} maybe", message)
        self.assertIn("사용법: /flag", reply)
        for bad in ("status_metrics.interval_seconds on", "modules.status_metrics.relay_url on",
                    "status_metrics.relay_url on", "status_metrics on"):
            with self.subTest(bad=bad):
                self.assertIn("⛔", dispatch(bad, message))
        self.assertEqual(self.config_path.read_bytes(), before)
        self.assertEqual(self.audit(), [])

    def test_unauthorized_chat_and_bad_index_rejected_without_change(self):
        w = self.make_worker([[callback_update(1, "flag:7:on", chat_id="999999", cb_id="x")]])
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
        reply = w2._bot_dispatchers()["flag"](f"{STATUS_METRICS_FLAG_KEY} on", message)
        self.assertIn("✅ status_metrics.enabled", reply)
        self.assertIs(w2._bot_dispatchers()["flag"](f"{STATUS_METRICS_FLAG_KEY} off", None), "")


if __name__ == "__main__":
    unittest.main()

"""텔레그램 `/flag` 신규 모듈 4종(geo_audit·release_watch·ssl_cert_watch·security_scan) 1탭 ON/OFF 테스트.

- flag_store allowlist: 기존 9종(index 0..8) 순서·번호 그대로, 새 키 4종은 맨 끝(index 9..12)
  → `flag:0:on` ~ `flag:8:off` 호환 100% 유지
- 기본값·미설정 false(보수적 fail-closed) · 엄격 boolean allowlist · config.json 원자적 저장(0o600)·감사
- `/flag` 1탭 버튼(flag:9..12:on/off) — `GEO 감사` · `릴리스 감시` · `SSL 인증서 감시` · `보안 스캔`
- config.json 에 대상을 손대지 않아도(빈 targets·빈 repos·example.com 자리표시자·빈 root "")
  `/flag` ON 직후 다음 사이클에 지연 로더(OptionalModuleProxy)가 실제 기본값으로 로드·실행
- 사용자가 config.json 에 직접 넣은 값은 덮어쓰지 않음 · ON 즉시 last_run 초기화로 다음 사이클 실행
- OFF 는 config 만 끄고 다음 사이클부터 실행·import 없음 · 재시작 시 config.json 값 복원
"""

from __future__ import annotations

import copy
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from urllib import parse as urlparse

import fakes
from modules import flag_store
from modules.flag_store import (
    FLAG_ALLOWLIST,
    FLAG_KEYS,
    GEO_AUDIT_FLAG_KEY,
    RELEASE_WATCH_FLAG_KEY,
    SECURITY_SCAN_FLAG_KEY,
    SSL_CERT_WATCH_FLAG_KEY,
    FlagError,
    FlagStore,
)
from telegram_bot import build_flag_keyboard, parse_flag_callback
from worker import (
    GEO_AUDIT_DEFAULT_ALLOW_HOSTS,
    GEO_AUDIT_DEFAULT_TARGETS,
    RELEASE_WATCH_DEFAULT_REPOS,
    SECURITY_SCAN_DEFAULT_ROOT,
    SSL_CERT_WATCH_DEFAULT_TARGETS,
    Worker,
    apply_optin_module_defaults,
    load_worker_config,
)

TG_TOKEN = "123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi"
CHAT_ID = "777001"
NOW = 1_800_000_000.0
HERE = Path(__file__).resolve().parent
EXAMPLE_PATH = HERE / "config.example.json"
OTHER_MODULES = (
    "github_watcher", "ddalkak_watcher", "notion_watcher", "site_health", "web_qa",
    "giveaway_watch", "gitbap_digest", "junior_news", "rate_watch",
    "mark_watch", "mark_diff", "kakao_place", "kakao_memo", "worker_health",
    "status_metrics", "widget_update",
)
KABI_OFFICE_URL = "https://narcionv-dev.github.io/kkabi-office/"
OPTION_PRO_URL = "https://narcion-spec.github.io/option-pro/"

# 사용자가 config.json 을 손대지 않은 상태: 대상이 비어 있거나 example.com 자리표시자·빈 root.
BASE_CONFIG = {
    "version": 1,
    "poll_slice_seconds": 1,
    "modules": {
        **{name: {"enabled": False} for name in OTHER_MODULES},
        "geo_audit": {"enabled": False, "interval_seconds": 21600, "targets": []},
        "release_watch": {"enabled": False, "interval_seconds": 3600, "repos": []},
        "ssl_cert_watch": {"enabled": False, "interval_seconds": 21600,
                           "targets": [{"name": "example", "host": "example.com", "port": 443}]},
        "security_scan": {"enabled": False, "interval_seconds": 21600,
                          "root": "", "paths": [], "ignore_patterns": []},
        "winner_watch": {"enabled": False, "interval_seconds": 600},
    },
    "commands": {"enabled": False},
    "telegram_commands": {"enabled": True},
    "auto_update": {"enabled": False},
    "remote_config": {"enabled": False},
    "self_update": {"enabled": False},
}
NEW_KEYS = (GEO_AUDIT_FLAG_KEY, RELEASE_WATCH_FLAG_KEY, SSL_CERT_WATCH_FLAG_KEY, SECURITY_SCAN_FLAG_KEY)
OLD_KEYS = (
    "junior_news.html_enabled", "junior_news.dry_run", "giveaway_watch.enabled",
    "mini_coder.self_improve.enabled", "issue_queue.enabled",
    "mini_coder.allow_ai_office", "mini_coder.allow_status_widget",
    "status_metrics.enabled", "widget_update.enabled",
)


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
    """텔레그램 + 모듈별 HTTP 요청을 기록하는 최소 목(실제 네트워크 0회)."""

    def __init__(self, update_batches):
        self.batches = list(update_batches)
        self.requests = []
        self.http = []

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
        self.http.append({"method": method, "url": url, "headers": dict(headers or {})})
        if parsed.netloc == "api.github.com":
            return fakes.json_response({"message": "Not Found"}, status=404)
        if parsed.netloc.endswith(".github.io"):
            html = b"<html><head><title>Test target</title></head><body><h1>Hello</h1></body></html>"
            return fakes.HttpResponse(200, {"Content-Type": "text/html"}, html)
        raise AssertionError(f"unexpected request: {method} {url}")

    def bodies(self, action):
        return [r["body"] for r in self.requests if r["action"] == action]

    def sends(self):
        return self.bodies("sendMessage")

    def urls(self):
        return [r["url"] for r in self.http]


# --------------------------------------------------------------------------- flag_store


class FourModulesFlagStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.config_path = self.base / "config.json"
        self.config_path.write_text(json.dumps(BASE_CONFIG, ensure_ascii=False, indent=2),
                                    encoding="utf-8")
        self.store = FlagStore(self.config_path)

    def read_config(self):
        return json.loads(self.config_path.read_text(encoding="utf-8"))

    def test_allowlist_appends_four_at_end_and_preserves_existing_nine(self):
        self.assertEqual(len(FLAG_KEYS), 13)
        self.assertEqual(FLAG_KEYS[:9], OLD_KEYS)
        self.assertEqual(FLAG_KEYS[9:], NEW_KEYS)
        self.assertEqual(FLAG_ALLOWLIST[GEO_AUDIT_FLAG_KEY], ("modules", "geo_audit", "enabled"))
        self.assertEqual(FLAG_ALLOWLIST[RELEASE_WATCH_FLAG_KEY], ("modules", "release_watch", "enabled"))
        self.assertEqual(FLAG_ALLOWLIST[SSL_CERT_WATCH_FLAG_KEY], ("modules", "ssl_cert_watch", "enabled"))
        self.assertEqual(FLAG_ALLOWLIST[SECURITY_SCAN_FLAG_KEY], ("modules", "security_scan", "enabled"))
        for index, key in enumerate(NEW_KEYS, start=9):
            self.assertEqual(FLAG_KEYS.index(key), index)
            self.assertIn(key, flag_store.DEFAULT_FALSE_FLAGS)
            self.assertEqual(flag_store.validate_flag_key(key), key)
        # 미설정도 기본 false 로 표시(버튼 ⚪ OFF), read_flag 원문은 None 유지
        self.assertIsNone(flag_store.read_flag({"modules": {}}, GEO_AUDIT_FLAG_KEY))
        values = self.store.current_values({"modules": {}})
        for key in NEW_KEYS:
            self.assertIs(values[key], False)
        # 임의 키·대상 설정은 여전히 거부
        for bad in ("geo_audit", "geo_audit.targets", "geo_audit.interval_seconds",
                    "release_watch.repos", "ssl_cert_watch.targets", "security_scan.root",
                    "security_scan.paths", "winner_watch.enabled",
                    "modules.geo_audit.enabled", "modules.geo_audit.enabled.x",
                    "geo_audit.enabled2", "geo_audit.enabled "):
            with self.subTest(bad=bad):
                with self.assertRaises(FlagError):
                    self.store.set_flag(bad, True)

    def test_set_flag_boolean_only_atomic_and_preserves_other_config(self):
        before = self.config_path.read_bytes()
        for bad in ("true", "on", 1, 0, None, [], {}):
            with self.subTest(bad=bad):
                with self.assertRaises(FlagError):
                    self.store.set_flag(GEO_AUDIT_FLAG_KEY, bad)
        self.assertEqual(self.config_path.read_bytes(), before)
        self.assertFalse((self.base / "state").exists())

        result = self.store.set_flag(GEO_AUDIT_FLAG_KEY, True)
        self.assertTrue(result["changed"])
        self.assertIs(result["old"], False)
        self.assertIs(result["new"], True)
        doc = self.read_config()
        self.assertIs(doc["modules"]["geo_audit"]["enabled"], True)
        # 대상·주기 등 다른 값과 다른 모듈 원문은 그대로(손대지 않음)
        self.assertEqual(doc["modules"]["geo_audit"]["targets"], [])
        self.assertEqual(doc["modules"]["geo_audit"]["interval_seconds"], 21600)
        self.assertEqual(doc["modules"]["ssl_cert_watch"], BASE_CONFIG["modules"]["ssl_cert_watch"])
        self.assertEqual(doc["modules"]["release_watch"], BASE_CONFIG["modules"]["release_watch"])
        self.assertEqual(doc["modules"]["security_scan"], BASE_CONFIG["modules"]["security_scan"])
        self.assertEqual(doc["modules"]["winner_watch"], BASE_CONFIG["modules"]["winner_watch"])
        self.assertEqual(self.config_path.stat().st_mode & 0o777, 0o600)
        self.assertEqual([p.name for p in self.base.iterdir() if ".tmp" in p.name], [])
        audit = self.store.load_audit()
        self.assertEqual(len(audit), 1)
        self.assertEqual(audit[-1]["key"], GEO_AUDIT_FLAG_KEY)
        self.assertIs(audit[-1]["old"], False)
        self.assertIs(audit[-1]["new"], True)

        result2 = self.store.set_flag(GEO_AUDIT_FLAG_KEY, False)
        self.assertTrue(result2["changed"])
        self.assertIs(self.read_config()["modules"]["geo_audit"]["enabled"], False)
        self.assertEqual(len(self.store.load_audit()), 2)


# --------------------------------------------------------------------------- 키보드


class FourModulesFlagKeyboardTests(unittest.TestCase):
    def test_new_buttons_at_index_9_to_12_labels_and_callbacks(self):
        keyboard = build_flag_keyboard({key: False for key in FLAG_KEYS})
        rows = keyboard["inline_keyboard"]
        self.assertEqual(len(rows), 13)
        labels = [rows[i][0]["text"] for i in range(9, 13)]
        self.assertEqual(labels, ["⚪ GEO 감사 OFF", "⚪ 릴리스 감시 OFF",
                                  "⚪ SSL 인증서 감시 OFF", "⚪ 보안 스캔 OFF"])
        for offset, key in enumerate(NEW_KEYS):
            index = 9 + offset
            button = rows[index][0]
            self.assertEqual(button["callback_data"], f"flag:{index}:on")
            self.assertEqual(parse_flag_callback(button["callback_data"]), (key, "on"))
            on_keyboard = build_flag_keyboard({key: True})
            on_button = on_keyboard["inline_keyboard"][index][0]
            self.assertTrue(on_button["text"].startswith("🟢 "))
            self.assertTrue(on_button["text"].endswith(" ON"))
            self.assertEqual(on_button["callback_data"], f"flag:{index}:off")
            self.assertEqual(parse_flag_callback(on_button["callback_data"]), (key, "off"))
        # 기존 9종 버튼 번호·라벨은 그대로
        self.assertEqual(rows[0][0]["callback_data"], "flag:0:on")
        self.assertEqual(rows[8][0]["callback_data"], "flag:8:on")
        self.assertEqual(rows[8][0]["text"], "⚪ 원격 업데이트 OFF")

    def test_out_of_range_and_unknown_states_rejected(self):
        for bad in ("flag:13:on", "flag:13:off", "flag:14:on", "flag:9:maybe", "flag:12:toggle",
                    "flag:12:ON", "flag:09:on", "flag:9:on:extra"):
            with self.subTest(bad=bad):
                self.assertIsNone(parse_flag_callback(bad))


# --------------------------------------------------------------------------- 기본값 보완


class OptinModuleDefaultTests(unittest.TestCase):
    def test_geo_audit_empty_or_missing_targets_fill_real_defaults(self):
        for raw in ({"enabled": True}, {"enabled": True, "targets": []},
                    {"enabled": True, "targets": [], "allow_hosts": []}):
            with self.subTest(raw=raw):
                before = copy.deepcopy(raw)
                cfg = apply_optin_module_defaults("geo_audit", raw)
                self.assertEqual(cfg["targets"], [
                    {"name": "kkabi-office", "url": KABI_OFFICE_URL},
                    {"name": "option-pro", "url": OPTION_PRO_URL},
                ])
                self.assertEqual(cfg["allow_hosts"], ["narcionv-dev.github.io", "narcion-spec.github.io"])
                self.assertIs(cfg["notify_on_initial"], False)
                self.assertEqual(raw, before)  # 입력은 변경하지 않는다
        self.assertEqual(GEO_AUDIT_DEFAULT_TARGETS[1]["url"], OPTION_PRO_URL)
        self.assertEqual(GEO_AUDIT_DEFAULT_ALLOW_HOSTS,
                         ("narcionv-dev.github.io", "narcion-spec.github.io"))

    def test_geo_audit_custom_values_are_not_overwritten(self):
        raw = {"enabled": True, "targets": [{"name": "mine", "url": OPTION_PRO_URL}],
               "allow_hosts": ["narcion-spec.github.io"], "notify_on_initial": True}
        cfg = apply_optin_module_defaults("geo_audit", raw)
        self.assertEqual(cfg, raw)
        # 커스텀 targets 이 있으면 비어 있는 allow_hosts 도 강제로 덮지 않는다(모듈 로더가 URL 에서 파생)
        cfg2 = apply_optin_module_defaults("geo_audit", {"enabled": True,
                                                          "targets": raw["targets"]})
        self.assertNotIn("allow_hosts", cfg2)
        self.assertEqual(cfg2["targets"], raw["targets"])

    def test_release_watch_empty_repos_fill_defaults_and_preserve_custom(self):
        for raw in ({"enabled": True}, {"enabled": True, "repos": []}):
            cfg = apply_optin_module_defaults("release_watch", raw)
            self.assertEqual(cfg["repos"], ["narcionv-dev/kkabi-remote-web",
                                            "narcionv-dev/kkabi-status-widget-android"])
            self.assertIs(cfg["notify_on_initial"], False)
        custom = {"enabled": True, "repos": ["narcion-spec/option-pro"], "notify_on_initial": True}
        self.assertEqual(apply_optin_module_defaults("release_watch", custom), custom)
        self.assertEqual(RELEASE_WATCH_DEFAULT_REPOS,
                         ("narcionv-dev/kkabi-remote-web", "narcionv-dev/kkabi-status-widget-android"))

    def test_ssl_cert_watch_empty_or_example_placeholder_fills_three_real_targets(self):
        expected = [
            {"name": "option-pro", "host": "narcion-spec.github.io", "port": 443},
            {"name": "kkabi-office", "host": "narcionv-dev.github.io", "port": 443},
            {"name": "relay-worker", "host": "kkabi-remote-web-relay-kkaba.narcionv.workers.dev",
             "port": 443},
        ]
        for raw in ({"enabled": True}, {"enabled": True, "targets": []},
                    {"enabled": True, "targets": [{"name": "example", "host": "example.com", "port": 443}]},
                    {"enabled": True, "targets": ["example.com"]},
                    {"enabled": True, "targets": ["https://EXAMPLE.com:443/path"]}):
            with self.subTest(raw=raw):
                cfg = apply_optin_module_defaults("ssl_cert_watch", raw)
                self.assertEqual(cfg["targets"], expected)
        self.assertEqual([dict(t) for t in SSL_CERT_WATCH_DEFAULT_TARGETS], expected)

    def test_ssl_cert_watch_custom_targets_are_not_overwritten(self):
        raw = {"enabled": True,
               "targets": [{"name": "my-site", "host": "narcion-spec.github.io", "port": 443}]}
        self.assertEqual(apply_optin_module_defaults("ssl_cert_watch", raw), raw)

    def test_security_scan_empty_root_defaults_to_dot_and_preserves_custom(self):
        for raw in ({"enabled": True}, {"enabled": True, "root": ""},
                    {"enabled": True, "root": "   "}):
            cfg = apply_optin_module_defaults("security_scan", raw)
            self.assertEqual(cfg["root"], ".")
            self.assertEqual(cfg["root"], SECURITY_SCAN_DEFAULT_ROOT)
            # paths 는 건드리지 않는다
            self.assertNotIn("paths", cfg)
        custom = {"enabled": True, "root": "/srv/s21-worker", "paths": ["a.py"]}
        self.assertEqual(apply_optin_module_defaults("security_scan", custom), custom)

    def test_untouched_module_gets_plain_copy(self):
        raw = {"enabled": True, "targets": []}
        cfg = apply_optin_module_defaults("winner_watch", raw)
        self.assertEqual(cfg, raw)
        self.assertIsNot(cfg, raw)

    def test_config_example_uses_real_defaults_with_enabled_false(self):
        example = json.loads(EXAMPLE_PATH.read_text(encoding="utf-8"))
        modules = example["modules"]
        for name in ("geo_audit", "release_watch", "ssl_cert_watch", "security_scan"):
            self.assertIs(modules[name]["enabled"], False)
        geo = modules["geo_audit"]
        self.assertEqual(geo["targets"], [
            {"name": "kkabi-office", "url": KABI_OFFICE_URL},
            {"name": "option-pro", "url": OPTION_PRO_URL},
        ])
        self.assertEqual(geo["allow_hosts"], ["narcionv-dev.github.io", "narcion-spec.github.io"])
        self.assertIs(geo["notify_on_initial"], False)
        rel = modules["release_watch"]
        self.assertEqual(rel["repos"], ["narcionv-dev/kkabi-remote-web",
                                        "narcionv-dev/kkabi-status-widget-android"])
        self.assertIs(rel["notify_on_initial"], False)
        ssl = modules["ssl_cert_watch"]
        self.assertEqual([t["name"] for t in ssl["targets"]],
                         ["option-pro", "kkabi-office", "relay-worker"])
        self.assertEqual([t["host"] for t in ssl["targets"]],
                         ["narcion-spec.github.io", "narcionv-dev.github.io",
                          "kkabi-remote-web-relay-kkaba.narcionv.workers.dev"])
        self.assertEqual([t["port"] for t in ssl["targets"]], [443, 443, 443])
        self.assertEqual(modules["security_scan"]["root"], ".")
        # winner_watch 는 건드리지 않았다(자리표시자 그대로)
        self.assertEqual(modules["winner_watch"]["targets"][0]["url"], "https://example.com/notices")
        self.assertEqual(modules["winner_watch"]["allow_hosts"], ["example.com"])
        self.assertIs(modules["winner_watch"]["enabled"], False)


# --------------------------------------------------------------------------- 워커 즉시 반영


class FourModulesFlagWorkerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.config_path = self.base / "config.json"
        self.config_path.write_text(json.dumps(BASE_CONFIG, ensure_ascii=False, indent=2),
                                    encoding="utf-8")
        self.env = {"TELEGRAM_BOT_TOKEN": TG_TOKEN, "TELEGRAM_CHAT_ID": CHAT_ID}
        self.logs = []
        self.now = NOW
        # ssl_cert_watch 기본 대상 3개는 실제 TLS 대신 가짜 인증서 로더로(오프라인·CI 안정성)
        import modules.ssl_cert_watch as ssl_mod
        patcher = mock.patch.object(ssl_mod, "default_cert_loader",
                                    lambda host, port, timeout: {"notAfter": 1_900_000_000})
        patcher.start()
        self.addCleanup(patcher.stop)

    def read_config(self):
        return json.loads(self.config_path.read_text(encoding="utf-8"))

    def write_config(self, doc):
        self.config_path.write_text(json.dumps(doc, ensure_ascii=False, indent=2),
                                    encoding="utf-8")

    def audit(self):
        return FlagStore(self.config_path, self.base / "state" / "flag_audit.jsonl").load_audit()

    def button_map(self, body):
        return {b["callback_data"]: b["text"]
                for row in body["reply_markup"]["inline_keyboard"] for b in row}

    def make_worker(self, batches, *, config=None):
        self.world = FlagWorld(batches)
        transport = fakes.FakeTransport(self.world.handler)
        cfg = copy.deepcopy(self.read_config() if config is None else config)
        return Worker(cfg, self.env, self.base, config_path=self.config_path,
                      transport=transport, now_fn=lambda: self.now,
                      resolver=fakes.public_resolver,
                      sleep_fn=lambda s: None, log=self.logs.append)

    def message(self):
        return {"chat": {"id": int(CHAT_ID)}}

    def test_default_off_buttons_and_listing(self):
        w = self.make_worker([])
        values = w._flag_values()
        for key in NEW_KEYS:
            self.assertIs(values[key], False)
        for name in ("geo_audit", "release_watch", "ssl_cert_watch", "security_scan"):
            self.assertNotIn(name, w.enabled_module_names())
            self.assertIsNone(w.modules[name]._impl)
        listing = w._flag_list_text()
        self.assertIn("13종", listing)
        for key in NEW_KEYS:
            self.assertIn(f"{key} = off", listing)
        self.assertEqual(self.world.http, [])
        self.assertEqual(self.world.sends(), [])

    def test_geo_audit_flag_on_then_next_cycle_loads_proxy_with_real_defaults(self):
        w = self.make_worker([[callback_update(1, "flag:9:on", cb_id="geo-on")]])
        self.assertIsNone(w.modules["geo_audit"]._impl)
        self.assertEqual(w.poll_telegram(timeout=0), 1)
        sends = self.world.sends()
        self.assertEqual(len(sends), 1)
        self.assertIn("✅ geo_audit.enabled: off → on", sends[0]["text"])
        self.assertIn("즉시 반영", sends[0]["text"])
        self.assertEqual(self.button_map(sends[0])["flag:9:off"], "🟢 GEO 감사 ON")
        doc = self.read_config()
        self.assertIs(doc["modules"]["geo_audit"]["enabled"], True)
        # config.json 의 대상은 손대지 않았다(비어 있는 그대로)
        self.assertEqual(doc["modules"]["geo_audit"]["targets"], [])
        self.assertIs(w.config["modules"]["geo_audit"]["enabled"], True)
        self.assertIn("geo_audit", w.enabled_module_names())
        # 토글 시점에는 import·실행 0회
        self.assertIsNone(w.modules["geo_audit"]._impl)
        self.assertEqual(self.world.http, [])

        # 다음 사이클: 지연 로더가 즉시 실제 모듈을 import 하고 기본 대상 2곳을 감사한다
        summary = w.run_once(poll_telegram=False, now=NOW)
        self.assertIn("geo_audit", summary["modules"])
        self.assertTrue(summary["modules"]["geo_audit"]["ok"])
        self.assertEqual(summary["modules"]["geo_audit"]["alerts"], 0)
        self.assertIsNotNone(w.modules["geo_audit"]._impl)
        self.assertEqual(type(w.modules["geo_audit"]._impl).__name__, "GeoAuditModule")
        urls = self.world.urls()
        self.assertIn(KABI_OFFICE_URL, urls)
        self.assertIn(OPTION_PRO_URL, urls)
        geo_state = w.state["modules"]["geo_audit"]
        self.assertEqual(set(geo_state["targets"]), {"kkabi-office", "option-pro"})
        self.assertIsNone(geo_state["targets"]["kkabi-office"]["last_error"])
        self.assertEqual(len(sends), 1)  # notify_on_initial=false → 첫 실행 알림 0

        # OFF → 다음 사이클부터 실행 없음(새 HTTP 요청 0)
        self.world.batches.append([callback_update(2, "flag:9:off", cb_id="geo-off")])
        self.assertEqual(w.poll_telegram(timeout=0), 1)
        self.assertIn("✅ geo_audit.enabled: on → off", self.world.sends()[1]["text"])
        self.assertIs(self.read_config()["modules"]["geo_audit"]["enabled"], False)
        self.assertNotIn("geo_audit", w.enabled_module_names())
        before_http = len(self.world.http)
        summary2 = w.run_once(poll_telegram=False, now=NOW + 10)
        self.assertNotIn("geo_audit", summary2["modules"])
        self.assertEqual(len(self.world.http), before_http)

    def test_flag_on_again_runs_next_cycle_without_waiting_interval(self):
        w = self.make_worker([[callback_update(1, "flag:9:on", cb_id="geo-on")]])
        self.assertEqual(w.poll_telegram(timeout=0), 1)
        self.now = NOW
        self.assertIn("geo_audit", w.run_once(poll_telegram=False, now=NOW)["modules"])
        # OFF → ON 직후, 마지막 실행 10초 전이어도 interval(21600s)을 기다리지 않고 다음 사이클 실행
        self.world.batches.append([callback_update(2, "flag:9:off", cb_id="geo-off")])
        self.assertEqual(w.poll_telegram(timeout=0), 1)
        self.world.batches.append([callback_update(3, "flag:9:on", cb_id="geo-on2")])
        self.assertEqual(w.poll_telegram(timeout=0), 1)
        self.assertTrue(any("schedule reset" in line for line in self.logs))
        before_http = len(self.world.http)
        summary = w.run_once(poll_telegram=False, now=NOW + 11)
        self.assertIn("geo_audit", summary["modules"])
        self.assertTrue(summary["modules"]["geo_audit"]["ok"])
        self.assertGreater(len(self.world.http), before_http)
        self.assertEqual(len(self.audit()), 3)

    def test_release_watch_flag_on_uses_two_default_repos(self):
        w = self.make_worker([[callback_update(1, "flag:10:on", cb_id="rel-on")]])
        self.assertEqual(w.poll_telegram(timeout=0), 1)
        self.assertIn("✅ release_watch.enabled: off → on", self.world.sends()[0]["text"])
        self.assertEqual(self.read_config()["modules"]["release_watch"]["repos"], [])
        summary = w.run_once(poll_telegram=False, now=NOW)
        self.assertIn("release_watch", summary["modules"])
        self.assertTrue(summary["modules"]["release_watch"]["ok"])
        self.assertEqual(type(w.modules["release_watch"]._impl).__name__, "ReleaseWatchModule")
        urls = self.world.urls()
        self.assertIn("https://api.github.com/repos/narcionv-dev/kkabi-remote-web/releases/latest", urls)
        self.assertIn("https://api.github.com/repos/narcionv-dev/kkabi-status-widget-android/releases/latest",
                      urls)
        self.assertEqual(set(w.state["modules"]["release_watch"]["targets"]),
                         {"narcionv-dev/kkabi-remote-web", "narcionv-dev/kkabi-status-widget-android"})

    def test_ssl_cert_watch_flag_on_replaces_example_placeholder_at_runtime(self):
        w = self.make_worker([[callback_update(1, "flag:11:on", cb_id="ssl-on")]])
        self.assertEqual(w.poll_telegram(timeout=0), 1)
        self.assertIn("✅ ssl_cert_watch.enabled: off → on", self.world.sends()[0]["text"])
        # config.json 원문은 example.com 자리표시자 그대로 — 런타임 기본값으로만 보완
        self.assertEqual(self.read_config()["modules"]["ssl_cert_watch"]["targets"][0]["host"],
                         "example.com")
        summary = w.run_once(poll_telegram=False, now=NOW)
        self.assertIn("ssl_cert_watch", summary["modules"])
        self.assertTrue(summary["modules"]["ssl_cert_watch"]["ok"])
        self.assertEqual(summary["modules"]["ssl_cert_watch"]["alerts"], 0)
        ssl_state = w.state["modules"]["ssl_cert_watch"]
        self.assertEqual(set(ssl_state["targets"]), {"option-pro", "kkabi-office", "relay-worker"})
        self.assertEqual(ssl_state["targets"]["relay-worker"]["host"],
                         "kkabi-remote-web-relay-kkaba.narcionv.workers.dev")
        self.assertEqual(ssl_state["targets"]["option-pro"]["host"], "narcion-spec.github.io")
        self.assertEqual(ssl_state["targets"]["kkabi-office"]["host"], "narcionv-dev.github.io")
        for entry in ssl_state["targets"].values():
            self.assertIsNone(entry["last_error"])
        self.assertEqual(ssl_state["last_summary"], {"targets": 3, "alerts": 0})
        self.assertEqual(self.world.http, [])

    def test_security_scan_flag_on_scans_cwd_when_root_empty(self):
        scan_root = self.base / "scanroot"
        scan_root.mkdir()
        secret_token = "ghp_" + "A" * 30
        (scan_root / "leak.py").write_text(f'API_KEY = "{secret_token}"\n', encoding="utf-8")
        doc = copy.deepcopy(BASE_CONFIG)
        doc["modules"]["security_scan"]["paths"] = ["leak.py"]
        self.write_config(doc)
        old_cwd = os.getcwd()
        os.chdir(scan_root)
        try:
            w = self.make_worker([[callback_update(1, "flag:12:on", cb_id="sec-on")]])
            self.assertEqual(w.poll_telegram(timeout=0), 1)
            self.assertIn("✅ security_scan.enabled: off → on", self.world.sends()[0]["text"])
            # config.json 의 root 는 빈 문자열 그대로 — 런타임에서 "." 로 보완
            self.assertEqual(self.read_config()["modules"]["security_scan"]["root"], "")
            summary = w.run_once(poll_telegram=False, now=NOW)
        finally:
            os.chdir(old_cwd)
        self.assertIn("security_scan", summary["modules"])
        self.assertTrue(summary["modules"]["security_scan"]["ok"])
        self.assertEqual(summary["modules"]["security_scan"]["alerts"], 1)
        sec_state = w.state["modules"]["security_scan"]
        self.assertEqual(sec_state["last_summary"]["files_scanned"], 1)
        self.assertEqual(sec_state["last_summary"]["findings"], 1)
        self.assertEqual(len(sec_state["seen_findings"]), 1)
        # 알림 문구에 시크릿 원문은 없다
        alert_sends = self.world.sends()[1:]
        self.assertEqual(len(alert_sends), 1)
        self.assertIn("보안스캔", alert_sends[0]["text"])
        self.assertNotIn(secret_token, alert_sends[0]["text"])

    def test_custom_targets_in_config_are_preserved_on_flag_on(self):
        doc = copy.deepcopy(BASE_CONFIG)
        doc["modules"]["geo_audit"] = {
            "enabled": False, "interval_seconds": 21600,
            "targets": [{"name": "my-option", "url": OPTION_PRO_URL}],
            "allow_hosts": ["narcion-spec.github.io"], "notify_on_initial": True,
        }
        doc["modules"]["ssl_cert_watch"] = {
            "enabled": False, "interval_seconds": 21600,
            "targets": [{"name": "my-ssl", "host": "narcion-spec.github.io", "port": 443}],
        }
        self.write_config(doc)
        w = self.make_worker([
            [callback_update(1, "flag:9:on", cb_id="geo-on"),
             callback_update(2, "flag:11:on", cb_id="ssl-on")],
        ])
        self.assertEqual(w.poll_telegram(timeout=0), 2)
        summary = w.run_once(poll_telegram=False, now=NOW)
        self.assertTrue(summary["modules"]["geo_audit"]["ok"])
        self.assertTrue(summary["modules"]["ssl_cert_watch"]["ok"])
        urls = self.world.urls()
        self.assertIn(OPTION_PRO_URL, urls)
        self.assertNotIn(KABI_OFFICE_URL, urls)
        self.assertEqual(set(w.state["modules"]["geo_audit"]["targets"]), {"my-option"})
        self.assertEqual(set(w.state["modules"]["ssl_cert_watch"]["targets"]), {"my-ssl"})
        # 사용자 커스텀 값은 config.json 에서 그대로
        saved = self.read_config()
        self.assertEqual(saved["modules"]["geo_audit"]["targets"],
                         doc["modules"]["geo_audit"]["targets"])
        self.assertEqual(saved["modules"]["geo_audit"]["allow_hosts"], ["narcion-spec.github.io"])
        self.assertIs(saved["modules"]["geo_audit"]["notify_on_initial"], True)
        self.assertEqual(saved["modules"]["ssl_cert_watch"]["targets"],
                         doc["modules"]["ssl_cert_watch"]["targets"])

    def test_winner_watch_is_not_toggleable(self):
        self.assertNotIn("winner_watch.enabled", FLAG_KEYS)
        w = self.make_worker([])
        reply = w._bot_dispatchers()["flag"]("winner_watch.enabled on", self.message())
        self.assertIn("⛔", reply)
        self.assertEqual(self.audit(), [])

    def test_persisted_toggle_restored_on_restart_with_stale_config(self):
        w = self.make_worker([[callback_update(1, "flag:9:on", cb_id="geo-on"),
                               callback_update(2, "flag:10:on", cb_id="rel-on")]])
        self.assertEqual(w.poll_telegram(timeout=0), 2)
        self.assertIs(self.read_config()["modules"]["geo_audit"]["enabled"], True)

        stale_off = copy.deepcopy(BASE_CONFIG)  # 재시작에 넘긴 오래된 config 사본은 아직 off
        w2 = self.make_worker([], config=stale_off)
        self.assertIs(w2.config["modules"]["geo_audit"]["enabled"], True)
        self.assertIs(w2.config["modules"]["release_watch"]["enabled"], True)
        self.assertIs(w2._base_config["modules"]["geo_audit"]["enabled"], True)
        self.assertIs(w2._flag_values()[GEO_AUDIT_FLAG_KEY], True)
        self.assertIn("geo_audit", w2.enabled_module_names())
        self.assertIn("release_watch", w2.enabled_module_names())
        self.assertIn("geo_audit.enabled = on", w2._flag_list_text())
        self.assertIn("release_watch.enabled = on", w2._flag_list_text())
        # 나머지 두 모듈은 여전히 off
        self.assertNotIn("ssl_cert_watch", w2.enabled_module_names())
        self.assertNotIn("security_scan", w2.enabled_module_names())

        # 재시작 뒤 OFF 로 저장하면 다음 재시작에 stale on config 를 넘겨도 off 유지
        self.world.batches.append([callback_update(3, "flag:9:off", cb_id="geo-off")])
        self.assertEqual(w2.poll_telegram(timeout=0), 1)
        stale_on = copy.deepcopy(BASE_CONFIG)
        stale_on["modules"]["geo_audit"]["enabled"] = True
        w3 = self.make_worker([], config=stale_on)
        self.assertIs(w3.config["modules"]["geo_audit"]["enabled"], False)
        self.assertNotIn("geo_audit", w3.enabled_module_names())

    def test_unauthorized_chat_and_forbidden_index_rejected_without_change(self):
        w = self.make_worker([[callback_update(1, "flag:13:on", chat_id="999999", cb_id="x")]])
        before = self.config_path.read_bytes()
        self.assertEqual(w.poll_telegram(timeout=0), 0)
        self.assertEqual(self.world.sends(), [])
        self.assertEqual(self.config_path.read_bytes(), before)

        w2 = self.make_worker([[callback_update(2, "flag:13:on", cb_id="bad")]])
        before2 = self.config_path.read_bytes()
        self.assertEqual(w2.poll_telegram(timeout=0), 1)
        for body in self.world.sends():
            self.assertIn("⛔ 허용되지 않은 플래그 동작", body["text"])
            self.assertNotIn("reply_markup", body)
        self.assertEqual(self.config_path.read_bytes(), before2)
        self.assertEqual(self.audit(), [])

        # 인가된 텍스트 명령은 동작, 권한 밖 message 는 조용히 무시
        reply = w2._bot_dispatchers()["flag"](f"{GEO_AUDIT_FLAG_KEY} on", self.message())
        self.assertIn("✅ geo_audit.enabled", reply)
        self.assertEqual(w2._bot_dispatchers()["flag"](f"{GEO_AUDIT_FLAG_KEY} off", None), "")

    def test_restart_load_from_config_file_keeps_enabled_and_empty_targets(self):
        w = self.make_worker([[callback_update(1, "flag:12:on", cb_id="sec-on")]])
        self.assertEqual(w.poll_telegram(timeout=0), 1)
        cfg2 = load_worker_config(self.config_path)
        w2 = self.make_worker([], config=cfg2)
        self.assertIs(w2.module_cfg("security_scan")["enabled"], True)
        self.assertIn("security_scan", w2.enabled_module_names())
        self.assertEqual(self.read_config()["modules"]["security_scan"]["root"], "")

    def test_worker_loaded_config_without_module_sections_still_works(self):
        # 실제 S21 config.json 처럼 신규 모듈 4종 키가 아예 없어도(load_worker_config 병합 후)
        # /flag ON → 다음 사이클에 기본 대상으로 로드·실행돼야 한다.
        doc = copy.deepcopy(BASE_CONFIG)
        for name in ("geo_audit", "release_watch", "ssl_cert_watch", "security_scan"):
            doc["modules"].pop(name)
        self.write_config(doc)
        w = self.make_worker([], config=load_worker_config(self.config_path))
        for key in NEW_KEYS:
            self.assertIs(w._flag_values()[key], False)
        for key in NEW_KEYS:
            reply = w._bot_dispatchers()["flag"](f"{key} on", self.message())
            self.assertIn("✅", reply)
            self.assertIn("즉시 반영", reply)
        saved = self.read_config()
        for name in ("geo_audit", "release_watch", "ssl_cert_watch", "security_scan"):
            self.assertEqual(saved["modules"][name], {"enabled": True})  # enabled 외 대상은 쓰지 않음
        summary = w.run_once(poll_telegram=False, now=NOW)
        for name in ("geo_audit", "release_watch", "security_scan"):
            self.assertTrue(summary["modules"][name]["ok"], name)
        self.assertEqual(set(w.state["modules"]["geo_audit"]["targets"]),
                         {"kkabi-office", "option-pro"})
        self.assertEqual(set(w.state["modules"]["release_watch"]["targets"]),
                         {"narcionv-dev/kkabi-remote-web", "narcionv-dev/kkabi-status-widget-android"})
        self.assertIn("updated_at", w.state["modules"]["security_scan"])
        urls = self.world.urls()
        self.assertIn(KABI_OFFICE_URL, urls)
        self.assertIn(OPTION_PRO_URL, urls)
        self.assertIn("https://api.github.com/repos/narcionv-dev/kkabi-remote-web/releases/latest", urls)
        self.assertEqual(w.state["modules"]["ssl_cert_watch"]["last_summary"]["targets"], 3)


if __name__ == "__main__":
    unittest.main()

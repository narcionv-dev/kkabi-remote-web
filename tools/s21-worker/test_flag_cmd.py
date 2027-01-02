"""텔레그램 /flag 안전 플래그 테스트.

- 명시적 allowlist boolean 13종만 조회/ON/OFF · 금지 키(auto_merge·allowed_repos·임의 경로) 차단
- 관리자 TELEGRAM_CHAT_ID 인가 가드(비관리자 거부 · 응답 없음)
- 원자적 쓰기(같은 폴더 .tmp → os.replace · chmod 0o600 · 다른 키 보존)
- 감사 로그 state/flag_audit.jsonl(비밀값 없음 · 200건 FIFO 회전)
- 런타임 반영(모듈 config · mini_coder.self_improve · /toggle 덮어쓰기 정리)
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from urllib import parse as urlparse

import fakes
import telegram_bot
from modules import flag_store
from modules.base import BaseModule, ModuleMetadata
from modules.flag_store import FLAG_ALLOWLIST, FLAG_KEYS, FlagError, FlagStore
from worker import Worker, load_worker_config

TOKEN = "123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi"
CHAT_ID = "777001"
NOW = 1_800_000_000.0
_DEFAULT = object()


class DummyGiveaway(BaseModule):
    metadata = ModuleMetadata(name="giveaway_watch", title="경품 감시",
                              default_interval_seconds=10800, enabled_by_default=False)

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
    # 실제 config.json 과 같은 배치 — mini_coder 섹션은 최상위
    "mini_coder": {
        "enabled": True,
        "allowed_repos": {"demo": {"repo": "narcionv-dev/kkabi-remote-web"}},
        "allowed_path_prefixes": [],
        "self_improve": {"enabled": False, "auto_fix": True,
                         "lessons_path": "state/lessons.jsonl"},
    },
    "security": {"allow_hosts": ["narcionv-dev.github.io"]},
    "commands": {"enabled": True, "commands_file": "commands.json"},
    "telegram_commands": {"enabled": True},
    "auto_update": {"enabled": False},
    "remote_config": {"enabled": False},
    "self_update": {"enabled": False},
}


def chat_message(chat_id=CHAT_ID, text="/flag"):
    return {"message_id": 1,
            "chat": {"id": int(chat_id) if str(chat_id).isdigit() else chat_id},
            "text": text}


def tg_update(update_id: int, text: str, chat_id=CHAT_ID):
    return {"update_id": update_id,
            "message": {"message_id": update_id,
                        "chat": {"id": int(chat_id) if str(chat_id).isdigit() else chat_id},
                        "text": text}}


class AllowlistTests(unittest.TestCase):
    def test_allowlist_is_exact_thirteen_boolean_flags(self):
        self.assertEqual(FLAG_ALLOWLIST, {
            "junior_news.html_enabled": ("modules", "junior_news", "html_enabled"),
            "junior_news.dry_run": ("modules", "junior_news", "dry_run"),
            "giveaway_watch.enabled": ("modules", "giveaway_watch", "enabled"),
            # 실제 config.json 의 mini_coder 배치(최상위) — MiniCoder 도 여기를 읽는다
            "mini_coder.self_improve.enabled": ("mini_coder", "self_improve", "enabled"),
            # s21-task Issue 큐 ON/OFF — config.json 최상위 issue_queue.enabled
            "issue_queue.enabled": ("issue_queue", "enabled"),
            # 미니 코더 ai-office 허용 토글 — boolean 1개만 저장, allowed_repos 보강은 런타임 파생
            "mini_coder.allow_ai_office": ("mini_coder", "allow_ai_office"),
            # 미니 코더 status-widget 허용 토글 — boolean 1개만 저장, allowed_repos 보강은 런타임 파생
            "mini_coder.allow_status_widget": ("mini_coder", "allow_status_widget"),
            # S21 지표 위젯 ON/OFF — 기존 7종(index 0..6) 순서 보존, index 7
            "status_metrics.enabled": ("modules", "status_metrics", "enabled"),
            # 위젯 원격 업데이트 ON/OFF — 기존 8종(index 0..7) 순서 보존, index 8
            "widget_update.enabled": ("modules", "widget_update", "enabled"),
            # 신규 모듈 4종 ON/OFF — 기존 9종(index 0..8) 순서 보존, 맨 끝(index 9..12)
            "geo_audit.enabled": ("modules", "geo_audit", "enabled"),
            "release_watch.enabled": ("modules", "release_watch", "enabled"),
            "ssl_cert_watch.enabled": ("modules", "ssl_cert_watch", "enabled"),
            "security_scan.enabled": ("modules", "security_scan", "enabled"),
        })
        self.assertEqual(set(FLAG_KEYS), set(FLAG_ALLOWLIST))
        for forbidden in ("auto_merge", "allowed_repos", "allow_hosts", "telegram",
                          "api_key", "GITHUB_TOKEN", "TELEGRAM_BOT_TOKEN", "commands",
                          "security.allow_hosts", "mini_coder.enabled", "modules"):
            self.assertNotIn(forbidden, FLAG_ALLOWLIST)

    def test_validate_key_and_bool_words(self):
        self.assertEqual(flag_store.validate_flag_key("junior_news.dry_run"), "junior_news.dry_run")
        for bad in ("auto_merge", "allowed_repos", "allow_hosts", "telegram",
                    "modules.junior_news.dry_run", "Junior_news.dry_run", "", None, 123):
            with self.subTest(bad=bad):
                with self.assertRaises(FlagError):
                    flag_store.validate_flag_key(bad)
        for word, expected in (("on", True), ("ON", True), ("true", True), ("True", True),
                               ("off", False), ("OFF", False), ("false", False), ("False", False)):
            self.assertIs(flag_store.parse_bool_word(word), expected)
        for word in ("yes", "no", "1", "0", "", None, "toggle"):
            self.assertIsNone(flag_store.parse_bool_word(word))

    def test_limit_allowlist_only_5_or_20(self):
        self.assertEqual(flag_store.LIMIT_FLAG_KEY, "mini_coder.max_tasks_per_day")
        self.assertEqual(flag_store.LIMIT_ALLOWLIST,
                         {"mini_coder.max_tasks_per_day": ("mini_coder", "max_tasks_per_day")})
        self.assertEqual(flag_store.LIMIT_VALUES, (5, 20))
        # 한도 키는 boolean allowlist 와 별도 — 13종 FLAG_KEYS 는 그대로
        self.assertNotIn(flag_store.LIMIT_FLAG_KEY, FLAG_ALLOWLIST)
        self.assertEqual(len(FLAG_KEYS), 13)
        for good, expected in (("5", 5), ("20", 20), (5, 5), (20, 20), (" 20 ", 20)):
            with self.subTest(good=good):
                self.assertEqual(flag_store.parse_limit_word(good), expected)
        for bad in ("7", "0", "100", "5.0", "020", "+5", "20x", "on", "off", "", None,
                    True, False, 7, 0, 100, 5.5, 20.0, [20], {"v": 20}):
            with self.subTest(bad=bad):
                self.assertIsNone(flag_store.parse_limit_word(bad))

    def test_flag_command_registered_and_help_lists_it(self):
        self.assertIn("flag", telegram_bot.ALLOWED_BOT_COMMANDS)
        self.assertIn("flag", telegram_bot.ARG_BOT_COMMANDS)
        self.assertEqual(telegram_bot.parse_bot_command("/flag junior_news.dry_run off"),
                         ("flag", "junior_news.dry_run off"))
        self.assertEqual(telegram_bot.parse_bot_command("/flag@kkabiapbot"), ("flag", ""))
        bot = telegram_bot.TelegramCommandBot("t", "c")
        self.assertIn("/flag", bot._help_text())

    def test_gitignore_ignores_state_dir(self):
        gitignore = (Path(__file__).resolve().parent / ".gitignore").read_text(encoding="utf-8")
        lines = [line.strip() for line in gitignore.splitlines()]
        self.assertIn("state/", lines)


class FlagStoreTests(unittest.TestCase):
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

    def test_forbidden_key_rejected_before_any_write(self):
        before = self.config_path.read_bytes()
        for bad in ("auto_merge", "allowed_repos", "allow_hosts", "telegram",
                    "security.allow_hosts", "modules.mini_coder.enabled", "../x"):
            with self.subTest(bad=bad):
                with self.assertRaises(FlagError):
                    self.store.set_flag(bad, True)
        self.assertEqual(self.config_path.read_bytes(), before)
        self.assertFalse((self.base / "state" / "flag_audit.jsonl").exists())

    def test_set_flag_is_atomic_and_preserves_other_keys(self):
        result = self.store.set_flag("junior_news.html_enabled", True)
        self.assertTrue(result["changed"])
        self.assertIs(result["old"], False)
        self.assertIs(result["new"], True)
        doc = self.read_config()
        self.assertIs(doc["modules"]["junior_news"]["html_enabled"], True)
        # 다른 키·구조 전부 보존
        self.assertEqual(doc["modules"]["junior_news"]["output_repo"],
                         "narcionv-dev/junior-news-web")
        self.assertEqual(doc["mini_coder"]["allowed_repos"],
                         {"demo": {"repo": "narcionv-dev/kkabi-remote-web"}})
        self.assertEqual(doc["security"]["allow_hosts"], ["narcionv-dev.github.io"])
        self.assertEqual(doc["auto_update"], {"enabled": False})
        # 원자적 쓰기: 같은 폴더에 .tmp 잔여물 없음 · 0o600
        names = sorted(p.name for p in self.base.iterdir())
        self.assertEqual(names, ["config.json", "state"])
        self.assertFalse([n for n in names if ".tmp" in n])
        self.assertEqual(self.config_path.stat().st_mode & 0o777, 0o600)
        audit_path = self.base / "state" / "flag_audit.jsonl"
        self.assertEqual(audit_path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(sorted(p.name for p in (self.base / "state").iterdir()),
                         ["flag_audit.jsonl"])

    def test_unchanged_value_skips_write_and_audit(self):
        before = self.config_path.read_bytes()
        result = self.store.set_flag("junior_news.dry_run", True)
        self.assertFalse(result["changed"])
        self.assertEqual(self.config_path.read_bytes(), before)
        self.assertEqual(self.store.load_audit(), [])
        self.assertFalse((self.base / "state").exists())

    def test_audit_records_old_new_without_secrets_and_rotates_200(self):
        for i in range(205):
            self.store.set_flag("junior_news.dry_run", i % 2 == 0)
        audit_path = self.base / "state" / "flag_audit.jsonl"
        lines = audit_path.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), flag_store.MAX_AUDIT_ENTRIES)
        first = json.loads(lines[0])
        last = json.loads(lines[-1])
        self.assertEqual(set(first.keys()), {"ts", "key", "old", "new"})
        # 205건 중 최근 200건 → 원본 6번째(i=5)가 첫 줄, i=204(짝수 → True)가 마지막
        self.assertEqual(first["key"], "junior_news.dry_run")
        self.assertIs(first["new"], False)   # i=5 는 홀수 → False
        self.assertIs(last["new"], True)     # i=204 는 짝수 → True
        self.assertEqual(len(self.store.load_audit()), 200)
        # 비밀값·환경값은 감사 로그에 남지 않는다
        raw = audit_path.read_text(encoding="utf-8")
        self.assertNotIn(TOKEN, raw)
        self.assertNotIn("GITHUB_TOKEN", raw)

    def test_corrupt_config_refused_without_overwrite(self):
        self.config_path.write_text("{not json", encoding="utf-8")
        with self.assertRaises(FlagError):
            self.store.set_flag("junior_news.dry_run", False)
        self.assertEqual(self.config_path.read_text(encoding="utf-8"), "{not json")
        self.config_path.write_text("[1, 2]", encoding="utf-8")
        with self.assertRaises(FlagError):
            self.store.set_flag("junior_news.dry_run", False)
        self.assertEqual(self.config_path.read_text(encoding="utf-8"), "[1, 2]")

    def test_missing_config_creates_document_with_flag_only(self):
        self.config_path.unlink()
        self.store.set_flag("giveaway_watch.enabled", True)
        doc = self.read_config()
        self.assertEqual(doc, {"modules": {"giveaway_watch": {"enabled": True}}})

    def test_legacy_modules_mini_coder_path_is_supported(self):
        # config 에 modules.mini_coder.self_improve.enabled 가 이미 있으면 함께 갱신한다.
        doc = {"mini_coder": {"enabled": True},
               "modules": {"mini_coder": {"self_improve": {"enabled": False}}}}
        self.config_path.write_text(json.dumps(doc), encoding="utf-8")
        self.assertIs(flag_store.read_flag(doc, "mini_coder.self_improve.enabled"), False)
        self.store.set_flag("mini_coder.self_improve.enabled", True)
        out = self.read_config()
        self.assertIs(out["mini_coder"]["self_improve"]["enabled"], True)
        self.assertIs(out["modules"]["mini_coder"]["self_improve"]["enabled"], True)
        # 예전 경로가 없으면 최상위(실제 MiniCoder 읽기 경로)만 만든다
        self.config_path.write_text(json.dumps({"mini_coder": {"enabled": True}}),
                                    encoding="utf-8")
        self.store.set_flag("mini_coder.self_improve.enabled", True)
        out2 = self.read_config()
        self.assertIs(out2["mini_coder"]["self_improve"]["enabled"], True)
        self.assertNotIn("modules", out2)


class LimitFlagStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.config_path = self.base / "config.json"
        doc = json.loads(json.dumps(BASE_CONFIG))
        doc["mini_coder"]["max_tasks_per_day"] = 5
        self.config_path.write_text(json.dumps(doc, ensure_ascii=False, indent=2),
                                    encoding="utf-8")
        self.store = FlagStore(self.config_path)

    def tearDown(self):
        self.tmp.cleanup()

    def read_config(self):
        return json.loads(self.config_path.read_text(encoding="utf-8"))

    def test_set_limit_5_20_roundtrip_is_atomic_and_audited(self):
        before = self.read_config()
        result = self.store.set_limit("mini_coder.max_tasks_per_day", 20)
        self.assertTrue(result["changed"])
        self.assertEqual(result["old"], 5)
        self.assertEqual(result["new"], 20)
        doc = self.read_config()
        self.assertEqual(doc["mini_coder"]["max_tasks_per_day"], 20)
        # 다른 키·구조 전부 보존
        self.assertEqual(doc["mini_coder"]["allowed_repos"], before["mini_coder"]["allowed_repos"])
        self.assertEqual(doc["modules"], before["modules"])
        # 원자적 쓰기: 같은 폴더에 .tmp 잔여물 없음 · 0o600
        self.assertEqual(sorted(p.name for p in self.base.iterdir()), ["config.json", "state"])
        self.assertEqual(self.config_path.stat().st_mode & 0o777, 0o600)
        audit_path = self.base / "state" / "flag_audit.jsonl"
        self.assertEqual(audit_path.stat().st_mode & 0o777, 0o600)
        audit = self.store.load_audit()
        self.assertEqual(len(audit), 1)
        self.assertEqual(audit[-1]["key"], "mini_coder.max_tasks_per_day")
        self.assertIs(type(audit[-1]["old"]), int)
        self.assertIs(type(audit[-1]["new"]), int)
        self.assertEqual(audit[-1]["old"], 5)
        self.assertEqual(audit[-1]["new"], 20)
        # 20 → 5 되돌리기
        result2 = self.store.set_limit("mini_coder.max_tasks_per_day", 5)
        self.assertEqual(result2["old"], 20)
        self.assertEqual(result2["new"], 5)
        self.assertEqual(self.read_config()["mini_coder"]["max_tasks_per_day"], 5)
        # 같은 값이면 쓰기·감사 없음
        before_bytes = self.config_path.read_bytes()
        result3 = self.store.set_limit("mini_coder.max_tasks_per_day", 5)
        self.assertFalse(result3["changed"])
        self.assertEqual(self.config_path.read_bytes(), before_bytes)
        self.assertEqual(len(self.store.load_audit()), 2)

    def test_set_limit_rejects_other_values_and_keys_without_write(self):
        before = self.config_path.read_bytes()
        for bad in (7, 0, 100, 10, -5, "20", "5", True, False, None, 20.0, [20]):
            with self.subTest(value=bad):
                with self.assertRaises(FlagError):
                    self.store.set_limit("mini_coder.max_tasks_per_day", bad)
        for bad_key in ("auto_merge", "mini_coder.enabled", "modules.mini_coder.max_tasks_per_day",
                        "../x", None):
            with self.subTest(key=bad_key):
                with self.assertRaises(FlagError):
                    self.store.set_limit(bad_key, 20)
        self.assertEqual(self.config_path.read_bytes(), before)
        self.assertFalse((self.base / "state").exists())

    def test_limit_legacy_path_updated_only_when_present(self):
        doc = {"mini_coder": {"max_tasks_per_day": 5},
               "modules": {"mini_coder": {"max_tasks_per_day": 5}}}
        self.config_path.write_text(json.dumps(doc), encoding="utf-8")
        self.assertEqual(flag_store.read_limit(doc), 5)
        self.store.set_limit("mini_coder.max_tasks_per_day", 20)
        out = self.read_config()
        self.assertEqual(out["mini_coder"]["max_tasks_per_day"], 20)
        self.assertEqual(out["modules"]["mini_coder"]["max_tasks_per_day"], 20)
        # 예전 경로가 없으면 최상위(MiniCoder 읽기 경로)만 만든다
        self.config_path.write_text(json.dumps({"mini_coder": {"enabled": True}}), encoding="utf-8")
        self.store.set_limit("mini_coder.max_tasks_per_day", 20)
        out2 = self.read_config()
        self.assertEqual(out2["mini_coder"]["max_tasks_per_day"], 20)
        self.assertNotIn("modules", out2)


class FlagWorkerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.config_path = self.base / "config.json"
        self.config_path.write_text(json.dumps(BASE_CONFIG, ensure_ascii=False, indent=2),
                                    encoding="utf-8")
        self.logs = []
        self.env = {"TELEGRAM_BOT_TOKEN": TOKEN, "TELEGRAM_CHAT_ID": CHAT_ID}
        self.transport = fakes.FakeTransport(
            lambda *a: fakes.json_response({"ok": True, "result": []}))

    def tearDown(self):
        self.tmp.cleanup()

    def build(self, *, env=None, config=None, state=None, modules=None):
        if config is None:
            config = json.loads(self.config_path.read_text(encoding="utf-8"))
        if state is not None:
            (self.base / "state.json").write_text(json.dumps(state, ensure_ascii=False),
                                                   encoding="utf-8")
        return Worker(config, self.env if env is None else env, self.base,
                      modules={} if modules is None else modules,
                      config_path=self.config_path, transport=self.transport,
                      now_fn=lambda: NOW, sleep_fn=lambda s: None, log=self.logs.append)

    def dispatched(self, w, arg, message=_DEFAULT):
        if message is _DEFAULT:
            message = chat_message()
        return w._bot_dispatchers()["flag"](arg, message)

    def read_config(self):
        return json.loads(self.config_path.read_text(encoding="utf-8"))

    def audit(self):
        return self.new_store().load_audit()

    def new_store(self):
        return FlagStore(self.config_path, self.base / "state" / "flag_audit.jsonl")

    def test_list_shows_all_thirteen_flags(self):
        w = self.build()
        for arg in ("", "list", "LIST"):
            with self.subTest(arg=arg):
                reply = self.dispatched(w, arg)
                self.assertIn("junior_news.html_enabled = off", reply)
                self.assertIn("junior_news.dry_run = on", reply)
                self.assertIn("giveaway_watch.enabled = off", reply)
                self.assertIn("mini_coder.self_improve.enabled = off", reply)
                self.assertIn("issue_queue.enabled = 미설정", reply)
                self.assertIn("mini_coder.allow_ai_office = off", reply)
                self.assertIn("mini_coder.allow_status_widget = off", reply)
                self.assertIn("status_metrics.enabled = off", reply)
                self.assertIn("widget_update.enabled = off", reply)
                self.assertIn("geo_audit.enabled = off", reply)
                self.assertIn("release_watch.enabled = off", reply)
                self.assertIn("ssl_cert_watch.enabled = off", reply)
                self.assertIn("security_scan.enabled = off", reply)
                self.assertIn("/flag <키> on|off", reply)

    def test_allowed_flags_toggle_on_off_and_reflect_runtime(self):
        w = self.build()
        before_audit = len(self.audit())
        for key in FLAG_KEYS:
            with self.subTest(key=key):
                current = bool(flag_store.read_flag(w.config, key))
                first_word = "off" if current else "on"
                second_word = "on" if current else "off"
                reply_first = self.dispatched(w, f"{key} {first_word}")
                self.assertIn("✅", reply_first)
                self.assertIn(key, reply_first)
                self.assertIn(f"→ {first_word}", reply_first)
                self.assertIn("즉시 반영", reply_first)
                self.assertIs(flag_store.read_flag(self.read_config(), key), first_word == "on")
                self.assertIs(flag_store.read_flag(w.config, key), first_word == "on")
                # 파일 저장 · 런타임 반영 · 원자적 쓰기
                self.assertEqual(self.config_path.stat().st_mode & 0o777, 0o600)
                self.assertEqual([p.name for p in self.base.iterdir() if ".tmp" in p.name], [])
                reply_second = self.dispatched(w, f"{key} {second_word}")
                self.assertIn("✅", reply_second)
                self.assertIn(f"→ {second_word}", reply_second)
                self.assertIs(flag_store.read_flag(self.read_config(), key), second_word == "on")
                self.assertIs(flag_store.read_flag(w.config, key), second_word == "on")
        audit = self.audit()
        self.assertEqual(len(audit), before_audit + 26)
        self.assertEqual([a["key"] for a in audit[-2:]], [flag_store.SECURITY_SCAN_FLAG_KEY] * 2)
        self.assertIs(audit[-1]["old"], audit[-1]["new"] is False)

    def test_true_false_words_accepted(self):
        w = self.build()
        self.assertIn("→ on", self.dispatched(w, "junior_news.html_enabled true"))
        self.assertIs(self.read_config()["modules"]["junior_news"]["html_enabled"], True)
        self.assertIn("→ off", self.dispatched(w, "junior_news.html_enabled false"))
        self.assertIs(self.read_config()["modules"]["junior_news"]["html_enabled"], False)

    def test_runtime_reflection_for_each_flag(self):
        w = self.build()
        self.dispatched(w, "junior_news.dry_run off")
        self.assertIs(w.module_cfg("junior_news")["dry_run"], False)
        self.dispatched(w, "junior_news.html_enabled on")
        self.assertIs(w.module_cfg("junior_news")["html_enabled"], True)
        self.dispatched(w, "giveaway_watch.enabled on")
        self.assertIs(w.module_cfg("giveaway_watch")["enabled"], True)
        self.dispatched(w, "mini_coder.self_improve.enabled on")
        self.assertIs(w.mini_coder.settings["self_improve"]["enabled"], True)
        self.dispatched(w, "issue_queue.enabled on")
        self.assertIsNotNone(w.issue_queue)
        self.assertIs(w.issue_queue.enabled, True)
        self.dispatched(w, "issue_queue.enabled off")
        self.assertIsNone(w.issue_queue)
        self.dispatched(w, "status_metrics.enabled on")
        self.assertIs(w.module_cfg("status_metrics")["enabled"], True)
        self.dispatched(w, "status_metrics.enabled off")
        self.assertIs(w.module_cfg("status_metrics")["enabled"], False)
        self.dispatched(w, "widget_update.enabled on")
        self.assertIs(w.module_cfg("widget_update")["enabled"], True)
        self.dispatched(w, "widget_update.enabled off")
        self.assertIs(w.module_cfg("widget_update")["enabled"], False)
        for key, name in ((flag_store.GEO_AUDIT_FLAG_KEY, "geo_audit"),
                          (flag_store.RELEASE_WATCH_FLAG_KEY, "release_watch"),
                          (flag_store.SSL_CERT_WATCH_FLAG_KEY, "ssl_cert_watch"),
                          (flag_store.SECURITY_SCAN_FLAG_KEY, "security_scan")):
            self.dispatched(w, f"{key} on")
            self.assertIs(w.module_cfg(name)["enabled"], True)
            self.dispatched(w, f"{key} off")
            self.assertIs(w.module_cfg(name)["enabled"], False)
        # mini_coder.enabled 같은 다른 설정은 그대로
        self.assertIs(w.mini_coder.settings["enabled"], True)

    def test_restart_persists_from_config_file(self):
        w = self.build()
        self.dispatched(w, "junior_news.html_enabled on")
        self.dispatched(w, "mini_coder.self_improve.enabled on")
        self.dispatched(w, "status_metrics.enabled on")
        self.dispatched(w, "widget_update.enabled on")
        self.dispatched(w, "geo_audit.enabled on")
        self.dispatched(w, "release_watch.enabled on")
        self.dispatched(w, "ssl_cert_watch.enabled on")
        self.dispatched(w, "security_scan.enabled on")
        cfg2 = load_worker_config(self.config_path)
        w2 = self.build(config=cfg2)
        self.assertIs(w2.module_cfg("junior_news")["html_enabled"], True)
        self.assertIs(w2.mini_coder.settings["self_improve"]["enabled"], True)
        self.assertIs(w2.mini_coder.settings["enabled"], True)
        self.assertIs(w2.module_cfg("status_metrics")["enabled"], True)
        self.assertIs(w2.module_cfg("widget_update")["enabled"], True)
        self.assertIs(w2.module_cfg("geo_audit")["enabled"], True)
        self.assertIs(w2.module_cfg("release_watch")["enabled"], True)
        self.assertIs(w2.module_cfg("ssl_cert_watch")["enabled"], True)
        self.assertIs(w2.module_cfg("security_scan")["enabled"], True)
        reply = self.dispatched(w2, "")
        self.assertIn("junior_news.html_enabled = on", reply)
        self.assertIn("mini_coder.self_improve.enabled = on", reply)
        self.assertIn("status_metrics.enabled = on", reply)
        self.assertIn("widget_update.enabled = on", reply)
        self.assertIn("geo_audit.enabled = on", reply)
        self.assertIn("release_watch.enabled = on", reply)
        self.assertIn("ssl_cert_watch.enabled = on", reply)
        self.assertIn("security_scan.enabled = on", reply)

    def test_limit_text_command_5_20_toggle_and_runtime(self):
        w = self.build()
        listing = self.dispatched(w, "")
        self.assertIn("mini_coder.max_tasks_per_day = 미설정", listing)
        self.assertIn("/flag mini_coder.max_tasks_per_day 5|20", listing)
        reply = self.dispatched(w, "mini_coder.max_tasks_per_day 20")
        self.assertIn("✅ mini_coder.max_tasks_per_day: 미설정 → 20회", reply)
        self.assertIn("즉시 반영", reply)
        self.assertEqual(self.read_config()["mini_coder"]["max_tasks_per_day"], 20)
        self.assertEqual(w.config["mini_coder"]["max_tasks_per_day"], 20)
        self.assertEqual(w.mini_coder.settings["max_tasks_per_day"], 20)
        self.assertEqual(self.config_path.stat().st_mode & 0o777, 0o600)
        self.assertEqual([p.name for p in self.base.iterdir() if ".tmp" in p.name], [])
        reply2 = self.dispatched(w, "mini_coder.max_tasks_per_day 5")
        self.assertIn("✅ mini_coder.max_tasks_per_day: 20회 → 5회", reply2)
        self.assertEqual(self.read_config()["mini_coder"]["max_tasks_per_day"], 5)
        self.assertEqual(w.config["mini_coder"]["max_tasks_per_day"], 5)
        self.assertEqual(w.mini_coder.settings["max_tasks_per_day"], 5)
        audit = self.audit()
        self.assertEqual(len(audit), 2)
        self.assertEqual((audit[-1]["key"], audit[-1]["old"], audit[-1]["new"]),
                         ("mini_coder.max_tasks_per_day", 20, 5))
        # 같은 값이면 변경 없음
        reply3 = self.dispatched(w, "mini_coder.max_tasks_per_day 5")
        self.assertIn("이미 5회", reply3)
        self.assertEqual(len(self.audit()), 2)
        # 재시작 뒤에도 config 파일 값 유지
        cfg2 = load_worker_config(self.config_path)
        w2 = self.build(config=cfg2)
        self.assertEqual(w2.mini_coder.settings["max_tasks_per_day"], 5)
        self.assertIn("mini_coder.max_tasks_per_day = 5회", self.dispatched(w2, ""))

    def test_limit_rejects_disallowed_values_and_unauthorized_chat(self):
        w = self.build()
        before = self.config_path.read_bytes()
        for arg in ("mini_coder.max_tasks_per_day 7", "mini_coder.max_tasks_per_day 0",
                    "mini_coder.max_tasks_per_day 100", "mini_coder.max_tasks_per_day on",
                    "mini_coder.max_tasks_per_day 020", "mini_coder.max_tasks_per_day 20 extra"):
            with self.subTest(arg=arg):
                self.assertIn("사용법", self.dispatched(w, arg))
        for msg in (chat_message("999999"), None, {}, {"chat": {}}, {"chat": {"id": 1}}):
            with self.subTest(msg=msg):
                self.assertEqual(self.dispatched(w, "mini_coder.max_tasks_per_day 20", msg), "")
        self.assertEqual(self.config_path.read_bytes(), before)
        self.assertEqual(self.audit(), [])
        # TELEGRAM_CHAT_ID 가 없으면 한도 변경도 전부 거부
        w2 = self.build(env={"TELEGRAM_BOT_TOKEN": TOKEN})
        self.assertEqual(self.dispatched(w2, "mini_coder.max_tasks_per_day 20", chat_message()), "")
        self.assertEqual(self.config_path.read_bytes(), before)
        self.assertEqual(self.audit(), [])

    def test_forbidden_keys_rejected_and_file_untouched(self):
        w = self.build()
        before = self.config_path.read_bytes()
        for bad in ("auto_merge on", "allowed_repos on", "allow_hosts on", "telegram off",
                    "api_key on", "GITHUB_TOKEN on", "modules.mini_coder.enabled on",
                    "security.allow_hosts on", "../config on", "junior_news.html_enabled.x on",
                    "unknown.flag on"):
            with self.subTest(arg=bad):
                reply = self.dispatched(w, bad)
                self.assertIn("⛔", reply)
                self.assertIn("허용되지 않은", reply)
        self.assertEqual(self.config_path.read_bytes(), before)
        self.assertEqual(self.audit(), [])

    def test_unauthorized_chat_or_missing_message_returns_empty_and_does_nothing(self):
        w = self.build()
        before = self.config_path.read_bytes()
        for msg in (chat_message("999999"), None, {}, {"chat": {}}, {"chat": {"id": 1}},
                    {"chat": {"id": "7770019"}}, "nope"):
            with self.subTest(msg=msg):
                self.assertEqual(self.dispatched(w, "junior_news.dry_run off", msg), "")
        self.assertEqual(self.config_path.read_bytes(), before)
        self.assertEqual(self.audit(), [])
        # TELEGRAM_CHAT_ID 가 없으면 어떤 chat 도 통과하지 못한다
        w2 = self.build(env={"TELEGRAM_BOT_TOKEN": TOKEN})
        self.assertEqual(self.dispatched(w2, "junior_news.dry_run off", chat_message()), "")
        self.assertEqual(self.config_path.read_bytes(), before)

    def test_bad_arguments_return_usage_without_change(self):
        w = self.build()
        before = self.config_path.read_bytes()
        for arg in ("junior_news.dry_run", "junior_news.dry_run maybe",
                    "junior_news.dry_run on extra", "junior_news.dry_run 1"):
            with self.subTest(arg=arg):
                reply = self.dispatched(w, arg)
                self.assertIn("사용법", reply)
        self.assertEqual(self.config_path.read_bytes(), before)
        self.assertEqual(self.audit(), [])

    def test_unchanged_value_replies_already_without_audit(self):
        w = self.build()
        reply = self.dispatched(w, "junior_news.dry_run on")
        self.assertIn("이미 on", reply)
        self.assertEqual(self.audit(), [])

    def test_corrupt_config_reply_is_error_and_not_overwritten(self):
        self.config_path.write_text("{oops", encoding="utf-8")
        w = self.build(config={})
        reply = self.dispatched(w, "junior_news.dry_run off")
        self.assertIn("❌", reply)
        self.assertEqual(self.config_path.read_text(encoding="utf-8"), "{oops")

    def test_stale_toggle_override_is_cleared_when_flag_set(self):
        mods = {"giveaway_watch": DummyGiveaway(self.env)}
        w = self.build(modules=mods)
        w.state["module_toggles"] = {"giveaway_watch": True}
        w.save()
        w._apply_effective_config()
        self.assertIs(w.module_cfg("giveaway_watch")["enabled"], True)
        self.assertIs(w.modules["giveaway_watch"].enabled(w.module_cfg("giveaway_watch"), self.env), True)
        reply = self.dispatched(w, "giveaway_watch.enabled off")
        self.assertIn("이미 off", reply)
        self.assertNotIn("giveaway_watch", w.state.get("module_toggles", {}))
        self.assertIs(w.module_cfg("giveaway_watch")["enabled"], False)
        self.assertEqual(w.enabled_module_names(), [])
        # 재시작 뒤에도 config 기준으로 유지
        w2 = self.build(modules={"giveaway_watch": DummyGiveaway(self.env)})
        self.assertIs(w2.module_cfg("giveaway_watch")["enabled"], False)
        self.assertEqual(w2.enabled_module_names(), [])

        # 반대 방향: 파일은 true 인데 상태 토글이 false 덮어쓰기 → flag off 는 파일도 쓰고 토글도 정리
        doc = self.read_config()
        doc["modules"]["giveaway_watch"]["enabled"] = True
        self.config_path.write_text(json.dumps(doc, ensure_ascii=False, indent=2),
                                    encoding="utf-8")
        w3 = self.build(modules={"giveaway_watch": DummyGiveaway(self.env)})
        w3.state["module_toggles"] = {"giveaway_watch": False}
        w3.save()
        w3._apply_effective_config()
        self.assertIs(w3.module_cfg("giveaway_watch")["enabled"], False)
        reply = self.dispatched(w3, "giveaway_watch.enabled off")
        self.assertIn("→ off", reply)
        self.assertNotIn("giveaway_watch", w3.state.get("module_toggles", {}))
        self.assertIs(w3.module_cfg("giveaway_watch")["enabled"], False)
        self.assertEqual(w3.enabled_module_names(), [])


class FlagBotDispatchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.config_path = self.base / "config.json"
        self.config_path.write_text(json.dumps(BASE_CONFIG, ensure_ascii=False, indent=2),
                                    encoding="utf-8")
        self.batches = []
        self.requests = []
        self.env = {"TELEGRAM_BOT_TOKEN": TOKEN, "TELEGRAM_CHAT_ID": CHAT_ID}

    def tearDown(self):
        self.tmp.cleanup()

    def make_world(self):
        requests = self.requests
        batches = self.batches

        def handler(method, url, headers, body, timeout):
            name = urlparse.urlsplit(url).path.rsplit("/", 1)[-1]
            requests.append({"action": name, "body": body})
            if name == "getUpdates":
                batch = batches.pop(0) if batches else []
                return fakes.json_response({"ok": True, "result": batch})
            if name == "sendMessage":
                return fakes.json_response({"ok": True, "result": {"message_id": 1}})
            return fakes.json_response({"ok": False}, status=404)

        transport = fakes.FakeTransport(handler)
        config = json.loads(self.config_path.read_text(encoding="utf-8"))
        return Worker(config, self.env, self.base, modules={}, config_path=self.config_path,
                      transport=transport, now_fn=lambda: NOW, sleep_fn=lambda s: None,
                      log=lambda m: None)

    def sent_texts(self):
        return [r["body"]["text"] for r in self.requests if r["action"] == "sendMessage"]

    def test_authorized_poll_dispatches_flag_reply(self):
        self.batches = [[tg_update(1, "/flag junior_news.dry_run off")], []]
        w = self.make_world()
        handled = w.bot.poll_once(w.state, w._bot_dispatchers(), timeout=0)
        self.assertEqual(handled, 1)
        texts = self.sent_texts()
        self.assertEqual(len(texts), 1)
        self.assertIn("✅ junior_news.dry_run", texts[0])
        self.assertIs(json.loads(self.config_path.read_text(encoding="utf-8"))
                      ["modules"]["junior_news"]["dry_run"], False)

    def test_poll_flag_list_message(self):
        self.batches = [[tg_update(1, "/flag")], []]
        w = self.make_world()
        w.bot.poll_once(w.state, w._bot_dispatchers(), timeout=0)
        texts = self.sent_texts()
        self.assertEqual(len(texts), 1)
        self.assertIn("junior_news.dry_run = on", texts[0])

    def test_unauthorized_chat_gets_no_reply_and_no_change(self):
        before = self.config_path.read_bytes()
        self.batches = [[tg_update(1, "/flag junior_news.dry_run off", chat_id="999999")], []]
        w = self.make_world()
        handled = w.bot.poll_once(w.state, w._bot_dispatchers(), timeout=0)
        self.assertEqual(handled, 0)
        self.assertEqual(self.sent_texts(), [])
        self.assertEqual(w.bot.unauthorized_ignored, 1)
        self.assertEqual(self.config_path.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()

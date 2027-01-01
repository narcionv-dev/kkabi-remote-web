"""modules/status_metrics.py — S21 지표 위젯(/metrics) 빌더·push 모듈 테스트.

검증 범위:
- 설정 기본값(enabled false · 900초)과 config.example.json 미러·잘못된 설정 거부
- KST 시간대 4슬롯 판정(경계 시각·타임스탬프 변환)과 ISO 8601 KST 문자열
- termux-battery-status 파싱(정상/실패/명령 없음/타임아웃)과 null 대체
- 워커 상태(RSS·디스크·로그) · 큐 카운트 · flags(bool/int만) · AI 요약(키 원문 0)
- ticker 로컬 JSON/설정 읽기 · 길이 제한 · SecretRedactor 이중 마스킹
- payload 8필드 스키마 · 16KB 인코딩 상한
- push: 성공·HTTP 오류·타임아웃 삼킴(워커 비중단)·토큰/URL 거부 · 토큰 비노출
- worker.py 배선(기본 비활성 · enabled=true 일 때만 실행)
- AST 무해성 검사: eval/exec/os.system/shell=True/파일 쓰기 없음, subprocess 는 termux-battery-status 1개뿐
"""

from __future__ import annotations

import ast
import json
import os
import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import worker as worker_mod
from modules import status_metrics as sm
from modules.formatting import make_redactor
from security import HttpResponse
from worker import Worker

HERE = Path(__file__).resolve().parent
MODULE_PATH = HERE / "modules" / "status_metrics.py"
KST = timezone(timedelta(hours=9))
NOW = 1_800_000_000.0          # 2027-01-15T17:00:00+09:00 (KST 낮)
TOKEN = "relay-test-token-0123456789abcdef"
RELAY_URL = "https://kkabi-remote-web-relay.example.workers.dev"
EXAMPLE_TICKER = {
    "morning": {"title": "아침", "news": "아침 뉴스 한 줄", "schedule": "09:00 매장", "note": "우산 챙기기"},
    "day": {"title": "낮", "news": "낮 뉴스 한 줄", "schedule": "점심 12:30", "note": ""},
    "evening": {"title": "저녁", "news": "저녁 뉴스 한 줄", "schedule": "19:00 퇴근", "note": ""},
    "night": {"title": "밤", "news": "밤 뉴스 한 줄", "schedule": "23:00 취침", "note": ""},
}


def sample_payload() -> dict:
    return sm.build_payload(
        now=NOW,
        device={"battery_pct": 82, "charging": True, "temp_c": 31.5},
        worker={"rss_mb": 45.2, "disk_free_mb": 12345.6, "log_bytes": 4096, "interval_seconds": 900},
        queue={"open": 1, "running": 0, "done": 12, "failed": 2},
        flags={"issue_queue": True, "mini_coder.max_tasks_per_day": 20},
        ai={"provider": "gemini", "configured": True, "groq": True, "openrouter": False},
        ticker=EXAMPLE_TICKER,
    )


def kst_timestamp(year, month, day, hour, minute=0, second=0) -> float:
    return datetime(year, month, day, hour, minute, second, tzinfo=KST).timestamp()


class DiskUsage:
    def __init__(self, free_bytes: int):
        self.total = 64 * 1024 ** 3
        self.free = int(free_bytes)
        self.used = self.total - self.free


class RecordingTransport:
    """transport.request 를 기록하는 fake. handler 로 응답/예외를 정한다."""

    def __init__(self, handler=None):
        self.handler = handler or (lambda *a: HttpResponse(200, None, {"ok": True}))
        self.requests = []

    def request(self, method, url, headers=None, body=None, timeout=15):
        self.requests.append({
            "method": method, "url": url, "headers": dict(headers or {}),
            "body": body, "timeout": timeout,
        })
        return self.handler(method, url, headers, body, timeout)


# --------------------------------------------------------------------------- 설정


class ConfigTests(unittest.TestCase):
    def test_defaults(self):
        cfg = sm.load_module_config({})
        self.assertIs(cfg["enabled"], False)
        self.assertEqual(cfg["interval_seconds"], 900)
        self.assertEqual(cfg["metrics_path"], "/metrics")
        self.assertEqual(cfg["request_timeout_seconds"], 10)
        self.assertEqual(cfg["max_ticker_chars"], 360)
        self.assertEqual(cfg["schedule_file"], "")
        self.assertEqual(cfg["allow_hosts"], ["workers.dev"])
        self.assertEqual(cfg["ticker"], {})
        self.assertEqual(cfg["queue"], {})
        self.assertEqual(cfg["flags"], {})
        self.assertEqual(cfg["relay_url"], "")
        self.assertIs(cfg["news"]["enabled"], True)
        self.assertEqual(cfg["news"]["max_items"], 5)
        self.assertEqual(cfg["news"]["item_max_chars"], 60)
        self.assertEqual(cfg["news"]["cache_ttl_seconds"], 1800)
        self.assertEqual(cfg["news"]["timeout_seconds"], 5)
        self.assertEqual(cfg["news"]["allow_hosts"], ["www.yna.co.kr", "news.google.com"])

    def test_input_dict_is_not_mutated(self):
        raw = {"enabled": True, "ticker": {"morning": {"news": "x"}}, "allow_hosts": ["workers.dev"]}
        before = json.dumps(raw, sort_keys=True)
        sm.load_module_config(raw)
        self.assertEqual(json.dumps(raw, sort_keys=True), before)

    def test_invalid_config_rejected(self):
        bad_cases = [
            {"enabled": "yes"},
            {"interval_seconds": 5},
            {"interval_seconds": True},
            {"interval_seconds": "900"},
            {"request_timeout_seconds": 0},
            {"request_timeout_seconds": 121},
            {"max_ticker_chars": 0},
            {"max_ticker_chars": 401},
            {"max_ticker_chars": True},
            {"schedule_file": 123},
            {"news": []},
            {"news": {"enabled": "yes"}},
            {"news": {"feeds": "x"}},
            {"news": {"feeds": ["https://a.example/x", "b", "c", "d", "e"]}},
            {"news": {"allow_hosts": []}},
            {"news": {"allow_hosts": ["bad host"]}},
            {"news": {"timeout_seconds": 0}},
            {"news": {"timeout_seconds": 31}},
            {"news": {"cache_ttl_seconds": -1}},
            {"news": {"max_items": 0}},
            {"news": {"max_items": 11}},
            {"news": {"item_max_chars": 9}},
            {"news": {"item_max_chars": 121}},
            {"relay_url": 123},
            {"metrics_path": "metrics"},
            {"metrics_path": "/../x"},
            {"metrics_path": "/a b"},
            {"ticker": []},
            {"queue": "x"},
            {"flags": []},
            {"allow_hosts": []},
            {"allow_hosts": ["bad host"]},
            {"allow_hosts": "workers.dev"},
        ]
        for bad in bad_cases:
            with self.assertRaises(sm.ModuleConfigError, msg=str(bad)):
                sm.load_module_config(bad)

    def test_module_disabled_by_default_and_metadata(self):
        module = sm.StatusMetricsModule()
        self.assertEqual(module.metadata.name, "status_metrics")
        self.assertEqual(module.metadata.default_interval_seconds, 900)
        self.assertIs(module.metadata.enabled_by_default, False)
        self.assertFalse(module.enabled({}, {}))
        self.assertTrue(module.enabled({"enabled": True}, {}))

    def test_config_example_block_matches_defaults(self):
        raw = json.loads((HERE / "config.example.json").read_text(encoding="utf-8"))
        block = raw["modules"]["status_metrics"]
        cfg = sm.load_module_config(block)
        self.assertIs(block["enabled"], False)
        self.assertEqual(block["interval_seconds"], 900)
        for key, value in sm.DEFAULTS.items():
            self.assertEqual(cfg[key], value, key)

    def test_worker_default_config_has_disabled_status_metrics(self):
        block = worker_mod.DEFAULT_CONFIG["modules"]["status_metrics"]
        self.assertIs(block["enabled"], False)
        self.assertEqual(block["interval_seconds"], 900)


# --------------------------------------------------------------------------- 시간대


class SlotTests(unittest.TestCase):
    def test_four_slots_all_hours(self):
        expected = {
            "morning": range(6, 11),
            "day": range(11, 19),
            "evening": range(19, 24),
            "night": (0, 1, 2, 3, 4, 5),
        }
        for slot, hours in expected.items():
            for hour in hours:
                self.assertEqual(sm.slot_for_hour(hour), slot, hour)
        # 24시간이 모두 정확히 하나의 슬롯에 속한다.
        self.assertEqual(sorted(h for hours in expected.values() for h in hours), list(range(24)))

    def test_slot_boundaries(self):
        self.assertEqual(sm.slot_for_hour(0), "night")
        self.assertEqual(sm.slot_for_hour(5), "night")
        self.assertEqual(sm.slot_for_hour(6), "morning")
        self.assertEqual(sm.slot_for_hour(10), "morning")
        self.assertEqual(sm.slot_for_hour(11), "day")
        self.assertEqual(sm.slot_for_hour(18), "day")
        self.assertEqual(sm.slot_for_hour(19), "evening")
        self.assertEqual(sm.slot_for_hour(23), "evening")

    def test_slot_for_timestamp_uses_kst(self):
        # KST 기준 경계를 UTC 타임스탬프로 넣어도 KST 로 판정한다.
        self.assertEqual(sm.slot_for_timestamp(kst_timestamp(2027, 1, 1, 5, 59, 59)), "night")
        self.assertEqual(sm.slot_for_timestamp(kst_timestamp(2027, 1, 1, 6, 0, 0)), "morning")
        self.assertEqual(sm.slot_for_timestamp(kst_timestamp(2027, 1, 1, 10, 59, 59)), "morning")
        self.assertEqual(sm.slot_for_timestamp(kst_timestamp(2027, 1, 1, 11, 0, 0)), "day")
        self.assertEqual(sm.slot_for_timestamp(kst_timestamp(2027, 1, 1, 18, 59, 59)), "day")
        self.assertEqual(sm.slot_for_timestamp(kst_timestamp(2027, 1, 1, 19, 0, 0)), "evening")
        self.assertEqual(sm.slot_for_timestamp(kst_timestamp(2027, 1, 1, 23, 59, 59)), "evening")
        self.assertEqual(sm.slot_for_timestamp(kst_timestamp(2027, 1, 2, 0, 0, 0)), "night")
        # 2026-12-31T15:50:01Z == 2027-01-01T00:50:01+09:00
        self.assertEqual(sm.slot_for_timestamp(NOW), "day")
        self.assertEqual(sm.kst_iso(kst_timestamp(2027, 1, 1, 0, 50, 1)), "2027-01-01T00:50:01+09:00")
        self.assertEqual(sm.kst_iso(NOW), "2027-01-15T17:00:00+09:00")

    def test_invalid_hour_raises(self):
        for bad in (-1, 24, True, "6", None, 6.0):
            with self.assertRaises(ValueError, msg=str(bad)):
                sm.slot_for_hour(bad)  # type: ignore[arg-type]


# --------------------------------------------------------------------------- 배터리


class BatteryTests(unittest.TestCase):
    def test_parse_normal(self):
        raw = json.dumps({"percent": 82, "status": "CHARGING", "temperature": 31.5})
        self.assertEqual(sm.parse_battery_status(raw),
                         {"battery_pct": 82, "charging": True, "temp_c": 31.5})

    def test_parse_status_variants(self):
        for status, expected in (("CHARGING", True), ("FULL", True),
                                 ("DISCHARGING", False), ("NOT_CHARGING", False),
                                 ("UNPLUGGED", False), ("charging", True), ("WEIRD", None)):
            out = sm.parse_battery_status({"percent": 50, "status": status, "temperature": 30})
            self.assertEqual(out["charging"], expected, status)

    def test_parse_invalid_or_failed_values_become_null(self):
        cases = [
            "not json",
            "",
            None,
            42,
            [],
            {"percent": 101, "status": "CHARGING", "temperature": 999},
            {"percent": -1},
            {"percent": "82"},
            {"percent": True},
            {"temperature": "hot"},
            {"temperature": 999},
        ]
        for raw in cases:
            out = sm.parse_battery_status(raw)
            self.assertIsNone(out["battery_pct"], repr(raw))
            self.assertIsNone(out["temp_c"], repr(raw))
        for raw in ("not json", "", None, 42, [], {"percent": 50}):
            self.assertIsNone(sm.parse_battery_status(raw)["charging"], repr(raw))
        # percent 만 범위 밖이어도 온도는 정상이면 살린다.
        self.assertEqual(sm.parse_battery_status({"percent": 101, "temperature": 31}),
                         {"battery_pct": None, "charging": None, "temp_c": 31.0})
        self.assertEqual(sm.parse_battery_status({"percent": 82.5, "temperature": -5.25}),
                         {"battery_pct": 82.5, "charging": None, "temp_c": -5.2})
        self.assertEqual(sm.parse_battery_status(b'{"percent": 40, "status": "DISCHARGING"}'),
                         {"battery_pct": 40, "charging": False, "temp_c": None})

    def test_read_termux_battery_subprocess_success(self):
        stdout = json.dumps({"percent": 64, "status": "DISCHARGING", "temperature": 29.4})
        with mock.patch.object(sm.subprocess, "run",
                               return_value=mock.Mock(returncode=0, stdout=stdout)) as run:
            out = sm.read_termux_battery()
        self.assertEqual(out, {"battery_pct": 64, "charging": False, "temp_c": 29.4})
        args, kwargs = run.call_args
        self.assertEqual(args[0], ["termux-battery-status"])
        self.assertNotIn("shell", kwargs)
        self.assertFalse(kwargs.get("shell", False))

    def test_read_termux_battery_subprocess_failures_become_null(self):
        missing = "/nonexistent-power-supply-battery"
        with mock.patch.object(sm, "DEFAULT_SYSFS_BATTERY_DIR", missing):
            with mock.patch.object(sm.subprocess, "run", return_value=mock.Mock(returncode=1, stdout="")):
                self.assertEqual(sm.read_termux_battery(), {"battery_pct": None, "charging": None, "temp_c": None})
            with mock.patch.object(sm.subprocess, "run", side_effect=FileNotFoundError("termux-api 없음")):
                self.assertEqual(sm.read_termux_battery(), {"battery_pct": None, "charging": None, "temp_c": None})
            with mock.patch.object(sm.subprocess, "run", side_effect=subprocess.TimeoutExpired("x", 5)):
                self.assertEqual(sm.read_termux_battery(), {"battery_pct": None, "charging": None, "temp_c": None})

    def test_read_sysfs_battery_fallback_when_termux_command_missing(self):
        import tempfile as _tempfile
        with _tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / "capacity").write_text("64\n", encoding="utf-8")
            (base / "status").write_text("Charging\n", encoding="utf-8")
            (base / "temp").write_text("305\n", encoding="utf-8")
            self.assertEqual(sm.read_sysfs_battery(base),
                             {"battery_pct": 64, "charging": True, "temp_c": 30.5})
            with mock.patch.object(sm.subprocess, "run", side_effect=FileNotFoundError("no termux-api")):
                self.assertEqual(sm.read_termux_battery(sysfs_dir=base),
                                 {"battery_pct": 64, "charging": True, "temp_c": 30.5})
            with mock.patch.object(sm.subprocess, "run", return_value=mock.Mock(returncode=1, stdout="")):
                self.assertEqual(sm.read_termux_battery(sysfs_dir=base)["battery_pct"], 64)
        self.assertEqual(sm.read_sysfs_battery("/nonexistent-power-supply-battery"),
                         {"battery_pct": None, "charging": None, "temp_c": None})

    def test_read_termux_battery_injected_runner(self):
        self.assertEqual(sm.read_termux_battery(lambda: {"percent": 10, "status": "CHARGING"})["battery_pct"], 10)

        def broken():
            raise RuntimeError("boom")

        self.assertEqual(sm.read_termux_battery(broken)["battery_pct"], None)

    def test_normalize_device_clamps(self):
        self.assertEqual(sm.normalize_device({"battery_pct": 100, "charging": False, "temp_c": 150}),
                         {"battery_pct": 100, "charging": False, "temp_c": 150})
        self.assertEqual(sm.normalize_device({"battery_pct": "x", "charging": "true", "temp_c": 151}),
                         {"battery_pct": None, "charging": None, "temp_c": None})
        self.assertEqual(sm.normalize_device(None), {"battery_pct": None, "charging": None, "temp_c": None})


# --------------------------------------------------------------------------- 워커·큐·플래그·AI


class WorkerStatsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)

    def test_disk_free_mb(self):
        self.assertEqual(sm.read_disk_free_mb(self.base, lambda _: DiskUsage(2048 * 1024 * 1024)), 2048.0)

        def broken(_):
            raise OSError("no disk")

        self.assertIsNone(sm.read_disk_free_mb(self.base, broken))

    def test_log_bytes(self):
        self.assertEqual(sm.read_log_bytes(self.base), 0)
        (self.base / "worker.log").write_bytes(b"x" * 1234)
        self.assertEqual(sm.read_log_bytes(self.base), 1234)

    def test_normalize_worker(self):
        out = sm.normalize_worker({"rss_mb": 12.345, "disk_free_mb": 99.96,
                                   "log_bytes": 10, "interval_seconds": 900})
        self.assertEqual(out, {"rss_mb": 12.3, "disk_free_mb": 100.0, "log_bytes": 10, "interval_seconds": 900})
        bad = sm.normalize_worker({"rss_mb": -1, "disk_free_mb": "x", "log_bytes": 1.5,
                                   "interval_seconds": 5})
        self.assertEqual(bad, {"rss_mb": None, "disk_free_mb": None, "log_bytes": None, "interval_seconds": None})

    def test_queue_counts_normalization_and_sources(self):
        self.assertEqual(sm.normalize_queue_counts(None), {"open": 0, "running": 0, "done": 0, "failed": 0})
        self.assertEqual(sm.normalize_queue_counts({"open": 2, "running": -1, "done": True, "failed": "3"}),
                         {"open": 2, "running": 0, "done": 0, "failed": 0})
        # 파일 우선
        (self.base / "queue.json").write_text(json.dumps({"open": 3, "running": 1, "done": 7, "failed": 1}),
                                              encoding="utf-8")
        self.assertEqual(sm.read_queue_counts("queue.json", {"open": 99}, self.base),
                         {"open": 3, "running": 1, "done": 7, "failed": 1})
        # 파일이 깨졌으면 inline 폴백
        (self.base / "queue.json").write_text("{broken", encoding="utf-8")
        self.assertEqual(sm.read_queue_counts("queue.json", {"open": 4}, self.base)["open"], 4)
        # 파일도 inline 도 없으면 0
        self.assertEqual(sm.read_queue_counts("", None, self.base)["open"], 0)

    def test_flags_only_bool_and_int(self):
        out = sm.normalize_flags({
            "issue_queue": True, "gw": False, "mini_coder.max_tasks_per_day": 20,
            "bad_string": "secret", "bad_float": 1.5, "BadKey": True, "__proto__": True, "n": None,
        })
        self.assertEqual(out, {"issue_queue": True, "gw": False, "mini_coder.max_tasks_per_day": 20})
        many = {f"f{i}": True for i in range(sm.MAX_FLAGS + 5)}
        self.assertEqual(len(sm.normalize_flags(many)), sm.MAX_FLAGS)

    def test_flags_from_worker_config(self):
        config = {
            "modules": {
                "github_watcher": {"enabled": True},
                "ddalkak_watcher": {"enabled": False},
                "weird": {"enabled": "yes"},
            },
            "issue_queue": {"enabled": True},
            "mini_coder": {"max_tasks_per_day": 20},
        }
        self.assertEqual(sm.flags_from_worker_config(config), {
            "github_watcher": True,
            "ddalkak_watcher": False,
            "issue_queue": True,
            "mini_coder.max_tasks_per_day": 20,
        })
        self.assertEqual(sm.flags_from_worker_config(None), {})

    def test_ai_summary_never_contains_key_material(self):
        env = {
            "LLM_PROVIDER": "gemini",
            "LLM_API_KEY": "sk-SUPERSECRETKEYVALUE0123456789",
            "GROQ_API_KEY": "gsk_SUPERSECRETGROQKEY012345",
            "OPENROUTER_API_KEY": "",
        }
        out = sm.build_ai_summary(env)
        self.assertEqual(out, {"provider": "gemini", "configured": True, "groq": True, "openrouter": False})
        dumped = json.dumps(out)
        self.assertNotIn("SUPERSECRET", dumped)
        self.assertNotIn("sk-", dumped)
        self.assertNotIn("gsk_", dumped)
        self.assertEqual(sm.build_ai_summary({"LLM_PROVIDER": "openai-compatible"})["provider"], "openai")
        self.assertEqual(sm.build_ai_summary({"LLM_PROVIDER": "google"})["provider"], "gemini")
        self.assertEqual(sm.build_ai_summary({"LLM_PROVIDER": "BAD PROVIDER!"})["provider"], "unknown")
        self.assertEqual(sm.build_ai_summary(None)["provider"], "openai")


# --------------------------------------------------------------------------- 티커


class TickerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.redactor = make_redactor({"RELAY_TOKEN": TOKEN})

    def test_default_ticker_has_four_slots(self):
        out = sm.build_ticker({}, redactor=self.redactor)
        self.assertEqual(set(out), set(sm.SLOTS))
        for slot in sm.SLOTS:
            self.assertEqual(set(out[slot]), set(sm.TICKER_FIELDS))
            self.assertEqual(out[slot]["title"], sm.SLOT_LABELS[slot])
            self.assertEqual(out[slot]["news"], "")

    def test_ticker_reads_from_source_and_limits_length(self):
        raw = {"morning": {"title": "월요일 아침", "news": "가" * 500, "schedule": "09:00  출근", "note": "줄1\n줄2"}}
        out = sm.build_ticker(raw, redactor=self.redactor, max_chars=20)
        self.assertEqual(out["morning"]["title"], "월요일 아침")
        self.assertEqual(len(out["morning"]["news"]), 20)
        self.assertEqual(out["morning"]["schedule"], "09:00 출근")
        self.assertEqual(out["morning"]["note"], "줄1 줄2")
        self.assertEqual(out["day"]["news"], "")

    def test_ticker_double_masks_secrets(self):
        token_text = f"Authorization: Bearer {TOKEN} api_key=abcdef123456"
        jwt = ("eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0."
               "SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c")
        raw = {
            "night": {
                "news": "ghp_ABCDEFGHIJKLMNOPQRSTUVWX 뉴스",
                "schedule": token_text,
                "note": "sk-ABCDEFGHIJKLMNOPQRSTUVWX",
            },
            "evening": {"news": f"{jwt} xoxb-1234567890-abcdefghij"},
        }
        out = sm.build_ticker(raw, redactor=self.redactor, max_chars=120)
        joined = json.dumps(out, ensure_ascii=False)
        for secret in ("ghp_ABCDEFGHIJKLMNOPQRSTUVWX", "sk-ABCDEFGHIJKLMNOPQRSTUVWX",
                       TOKEN, "abcdef123456", jwt, "xoxb-1234567890-abcdefghij"):
            self.assertNotIn(secret, joined)
        self.assertIn("***", joined)

    def test_ticker_file_and_inline_override(self):
        (self.base / "ticker.json").write_text(json.dumps({
            "morning": {"title": "파일 제목", "news": "파일 뉴스"},
            "day": {"news": "파일 낮 뉴스"},
        }, ensure_ascii=False), encoding="utf-8")
        cfg = sm.load_module_config({"ticker_file": "ticker.json",
                                     "ticker": {"morning": {"news": "인라인 뉴스"}}})
        source = sm.load_ticker_source(cfg, self.base)
        self.assertEqual(source["morning"]["title"], "파일 제목")
        self.assertEqual(source["morning"]["news"], "인라인 뉴스")
        self.assertEqual(source["day"]["news"], "파일 낮 뉴스")

    def test_ticker_file_invalid_or_too_large_is_ignored(self):
        (self.base / "bad.json").write_text("[1,2,3]", encoding="utf-8")
        cfg = sm.load_module_config({"ticker_file": "bad.json", "ticker": {"day": {"news": "ok"}}})
        self.assertEqual(sm.load_ticker_source(cfg, self.base)["day"]["news"], "ok")
        (self.base / "huge.json").write_text("x" * (sm.MAX_TICKER_FILE_BYTES + 1), encoding="utf-8")
        logs = []
        cfg = sm.load_module_config({"ticker_file": "huge.json"})
        self.assertEqual(sm.load_ticker_source(cfg, self.base, log=logs.append), {})
        self.assertTrue(any("too large" in line for line in logs))

    def test_ticker_example_file_is_valid_with_four_slots(self):
        example = json.loads((HERE / "ticker.example.json").read_text(encoding="utf-8"))
        out = sm.build_ticker(example, redactor=self.redactor)
        for slot in sm.SLOTS:
            for field in sm.TICKER_FIELDS:
                self.assertIsInstance(out[slot][field], str)
            self.assertTrue(out[slot]["news"])

    def test_ticker_removes_control_chars_and_respects_worker_utf16_limit(self):
        raw = {
            "day": {"news": "줄1\n줄2\x00\x7f 끝"},
            "night": {"news": "😀" * 300},
        }
        out = sm.build_ticker(raw, redactor=self.redactor, max_chars=sm.MAX_TICKER_CHARS_LIMIT)
        self.assertEqual(out["day"]["news"], "줄1 줄2 끝")
        self.assertIsNone(sm.re.search(r"[\x00-\x1f\x7f]", out["day"]["news"]))
        self.assertLessEqual(sm._utf16_units(out["night"]["news"]), sm.MAX_TICKER_UTF16_UNITS)


# --------------------------------------------------------------------------- 뉴스 자동 채움·휴무일정

NEWS_TITLES = [
    "첫 번째 헤드라인", "두 번째 헤드라인", "세 번째 헤드라인",
    "네 번째 헤드라인", "다섯 번째 헤드라인", "여섯 번째 헤드라인",
]


def rss_xml(titles, *, atom=False) -> bytes:
    if atom:
        entries = "".join(f"<entry><title>{t}</title></entry>" for t in titles)
        return ("<?xml version=\"1.0\" encoding=\"UTF-8\"?>"
                "<feed xmlns=\"http://www.w3.org/2005/Atom\">" + entries + "</feed>").encode("utf-8")
    items = "".join(
        f"<item><title>{t}</title><link>https://www.yna.co.kr/n/{i}</link></item>"
        for i, t in enumerate(titles)
    )
    return ("<?xml version=\"1.0\" encoding=\"UTF-8\"?>"
            "<rss version=\"2.0\"><channel><title>뉴스</title>" + items + "</channel></rss>").encode("utf-8")


class NewsTickerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.logs = []
        self.env = {"RELAY_TOKEN": TOKEN}
        self.clock = {"t": NOW}

    def resolver(self, host, port):
        return ["93.184.216.34"]

    def make_module(self, handler):
        return sm.StatusMetricsModule(
            self.env, base_dir=self.base,
            battery_reader=lambda: {"percent": 77, "status": "DISCHARGING", "temperature": 30.2},
            rss_fn=lambda: 40.0, disk_usage_fn=lambda _p: DiskUsage(2048 * 1024 * 1024),
            now_fn=lambda: self.clock["t"], log=self.logs.append,
            transport=RecordingTransport(handler), resolver=self.resolver,
        )

    def feed_and_metrics_handler(self, feed_body=None, feed_error=None, feed_status=200):
        def handler(method, url, headers, body, timeout):
            if url.endswith("/metrics"):
                return HttpResponse(200, None, {"ok": True})
            if "yna.co.kr" in url or "news.google.com" in url:
                if feed_error is not None:
                    raise feed_error
                return HttpResponse(feed_status, {"content-type": "application/xml"},
                                    feed_body if feed_body is not None else rss_xml(NEWS_TITLES))
            raise AssertionError(f"unexpected url: {url}")
        return handler

    def base_config(self, **overrides):
        cfg = {"enabled": True, "relay_url": RELAY_URL}
        cfg.update(overrides)
        return cfg

    def test_rss_headlines_fill_every_empty_slot_with_five_items_one_line(self):
        module = self.make_module(self.feed_and_metrics_handler())
        alerts, state = module.check(self.base_config(), {})
        self.assertEqual(alerts, [])
        self.assertIs(state["last_push_ok"], True)
        transport = module.transport
        feed_reqs = [r for r in transport.requests if "yna.co.kr" in r["url"]]
        metrics_reqs = [r for r in transport.requests if r["url"].endswith("/metrics")]
        self.assertEqual(len(feed_reqs), 1)
        self.assertEqual(len(metrics_reqs), 1)
        self.assertEqual(feed_reqs[0]["method"], "GET")
        self.assertEqual(feed_reqs[0]["timeout"], 5.0)
        body = json.loads(metrics_reqs[0]["body"].decode("utf-8"))
        expected = " · ".join(NEWS_TITLES[:5])
        for slot in sm.SLOTS:
            self.assertEqual(body["ticker"][slot]["news"], expected, slot)
            self.assertNotIn("\n", body["ticker"][slot]["news"])
            self.assertNotIn("여섯 번째", body["ticker"][slot]["news"])
        self.assertEqual(body["ticker"]["morning"]["title"], "아침")

    def test_rss_timeout_or_http_error_leaves_news_empty_and_push_still_succeeds(self):
        for handler in (
            self.feed_and_metrics_handler(feed_error=TimeoutError("slow rss")),
            self.feed_and_metrics_handler(feed_status=503),
        ):
            self.logs.clear()
            module = self.make_module(handler)
            alerts, state = module.check(self.base_config(), {})
            self.assertEqual(alerts, [])
            self.assertIs(state["last_push_ok"], True)
            metrics_reqs = [r for r in module.transport.requests if r["url"].endswith("/metrics")]
            self.assertEqual(len(metrics_reqs), 1)
            body = json.loads(metrics_reqs[0]["body"].decode("utf-8"))
            for slot in sm.SLOTS:
                self.assertEqual(body["ticker"][slot]["news"], "")
            self.assertTrue(any("news" in line for line in self.logs))

    def test_feed_host_not_in_allowlist_is_never_requested(self):
        module = self.make_module(self.feed_and_metrics_handler())
        cfg = self.base_config(news={"enabled": True, "feeds": ["https://evil.example/rss.xml"]})
        alerts, state = module.check(cfg, {})
        self.assertEqual(alerts, [])
        self.assertIs(state["last_push_ok"], True)
        self.assertFalse(any("evil.example" in r["url"] for r in module.transport.requests))
        metrics_reqs = [r for r in module.transport.requests if r["url"].endswith("/metrics")]
        body = json.loads(metrics_reqs[0]["body"].decode("utf-8"))
        self.assertEqual(body["ticker"]["day"]["news"], "")

    def test_manual_ticker_values_win_and_empty_slots_are_filled(self):
        (self.base / "ticker.json").write_text(json.dumps({
            "morning": {"news": "수동 뉴스", "schedule": "수동 일정"},
            "day": {"note": "수동 메모"},
        }, ensure_ascii=False), encoding="utf-8")
        (self.base / "schedule.json").write_text(json.dumps({
            "today": "오늘 휴무: 가나다", "tomorrow": "내일 휴무: 라마바",
        }, ensure_ascii=False), encoding="utf-8")
        module = self.make_module(self.feed_and_metrics_handler())
        alerts, state = module.check(self.base_config(ticker_file="ticker.json",
                                                      schedule_file="schedule.json"), {})
        self.assertIs(state["last_push_ok"], True)
        body = json.loads([r for r in module.transport.requests
                           if r["url"].endswith("/metrics")][0]["body"].decode("utf-8"))
        expected_news = " · ".join(NEWS_TITLES[:5])
        self.assertEqual(body["ticker"]["morning"]["news"], "수동 뉴스")
        self.assertEqual(body["ticker"]["morning"]["schedule"], "수동 일정")
        self.assertEqual(body["ticker"]["day"]["note"], "수동 메모")
        for slot in ("day", "evening", "night"):
            self.assertEqual(body["ticker"][slot]["news"], expected_news, slot)
            self.assertEqual(body["ticker"][slot]["schedule"],
                             "오늘 휴무: 가나다 · 내일 휴무: 라마바", slot)

    def test_ttl_cache_reuses_headlines_within_30_minutes_and_refetches_after(self):
        module = self.make_module(self.feed_and_metrics_handler())
        cfg = self.base_config()
        first = module.build_payload_now(cfg)
        self.assertTrue(first["ticker"]["day"]["news"].startswith("첫 번째 헤드라인"))
        feed_count = lambda: sum(1 for r in module.transport.requests if "yna.co.kr" in r["url"])
        self.assertEqual(feed_count(), 1)
        self.clock["t"] = NOW + 900  # 15분 뒤 push — 캐시 재사용
        module.build_payload_now(cfg)
        self.assertEqual(feed_count(), 1)
        self.clock["t"] = NOW + 1799
        module.build_payload_now(cfg)
        self.assertEqual(feed_count(), 1)
        self.clock["t"] = NOW + 1800  # 30분 TTL 경과 — 재조회
        module.build_payload_now(cfg)
        self.assertEqual(feed_count(), 2)

    def test_news_masking_length_limit_and_worker_safe_text(self):
        long_title = "가" * 100
        jwt = ("eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0."
               "SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c")
        titles = [
            f"Bearer {TOKEN} 기사",
            "ghp_ABCDEFGHIJKLMNOPQRSTUVWX 기사",
            jwt,
            "줄1\n줄2\t제목",
            long_title,
        ]
        module = self.make_module(self.feed_and_metrics_handler(feed_body=rss_xml(titles)))
        cfg = self.base_config(ticker_file="")  # 수동 값 없음
        payload = module.build_payload_now(cfg)
        for slot in sm.SLOTS:
            news = payload["ticker"][slot]["news"]
            self.assertNotIn(TOKEN, news)
            self.assertNotIn("ghp_ABCDEFGHIJKLMNOPQRSTUVWX", news)
            self.assertNotIn(jwt, news)
            self.assertIn("***", news)
            self.assertIsNone(sm.re.search(r"[\x00-\x1f\x7f]", news))
            self.assertLessEqual(len(news), 360)
            self.assertLessEqual(sm._utf16_units(news), 400)
            parts = news.split(" · ")
            self.assertEqual(len(parts), 5)
            for part in parts:
                self.assertLessEqual(len(part), 60)

    def test_schedule_file_date_keys_select_kst_today_and_tomorrow(self):
        # NOW = 2027-01-15T17:00:00+09:00 → 오늘 2027-01-15, 내일 2027-01-16
        (self.base / "schedule.json").write_text(json.dumps({
            "2027-01-15": "오늘 휴무: 가나다",
            "2027-01-16": "내일 휴무: 라마바",
            "2027-01-17": "모레 일정",
        }, ensure_ascii=False), encoding="utf-8")
        module = self.make_module(self.feed_and_metrics_handler())
        payload = module.build_payload_now(self.base_config(news={"enabled": False},
                                                          schedule_file="schedule.json"))
        for slot in sm.SLOTS:
            self.assertEqual(payload["ticker"][slot]["schedule"],
                             "오늘 휴무: 가나다 · 내일 휴무: 라마바")
            self.assertNotIn("모레", payload["ticker"][slot]["schedule"])

    def test_missing_schedule_file_never_invents_schedule_and_masks_secrets(self):
        module = self.make_module(self.feed_and_metrics_handler())
        payload = module.build_payload_now(self.base_config(news={"enabled": False},
                                                          schedule_file="missing.json"))
        for slot in sm.SLOTS:
            self.assertEqual(payload["ticker"][slot]["schedule"], "")
        (self.base / "schedule.json").write_text(json.dumps({
            "today": f"Bearer {TOKEN} 휴무", "tomorrow": "",
        }, ensure_ascii=False), encoding="utf-8")
        payload2 = module.build_payload_now(self.base_config(news={"enabled": False},
                                                           schedule_file="schedule.json"))
        for slot in sm.SLOTS:
            self.assertNotIn(TOKEN, payload2["ticker"][slot]["schedule"])
            self.assertIn("***", payload2["ticker"][slot]["schedule"])
            self.assertNotIn("·", payload2["ticker"][slot]["schedule"])

    def test_parse_news_titles_rejects_unsafe_doctype_and_handles_atom(self):
        unsafe = (b'<?xml version="1.0"?><!DOCTYPE rss [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>'
                  b'<rss><channel><item><title>&xxe;</title></item></channel></rss>')
        with self.assertRaises(ValueError):
            sm.parse_news_titles(unsafe)
        atom = rss_xml(["아톰 제목 하나", "아톰 제목 하나", "아톰 제목 둘"], atom=True)
        self.assertEqual(sm.parse_news_titles(atom), ["아톰 제목 하나", "아톰 제목 둘"])
        huge = b"<rss>" + b"x" * (sm.MAX_NEWS_FEED_BYTES + 1) + b"</rss>"
        with self.assertRaises(ValueError):
            sm.parse_news_titles(huge)

    def test_worker_ticker_field_limit_covers_news_five_headlines(self):
        import re as _re
        worker_src = HERE.parent.parent / "worker" / "src" / "metrics.ts"
        if not worker_src.exists():
            self.skipTest("worker/src/metrics.ts not present")
        match = _re.search(r"MAX_TICKER_FIELD_CHARS\s*=\s*(\d+)", worker_src.read_text(encoding="utf-8"))
        self.assertIsNotNone(match)
        worker_limit = int(match.group(1))
        self.assertGreaterEqual(worker_limit, sm.MAX_TICKER_CHARS_LIMIT)
        self.assertGreaterEqual(worker_limit, sm.MAX_TICKER_UTF16_UNITS)
        worst_case = ("가" * sm.DEFAULT_NEWS_ITEM_MAX_CHARS + sm.NEWS_SEPARATOR) * sm.DEFAULT_NEWS_MAX_ITEMS
        self.assertLessEqual(sm._utf16_units(worst_case.rstrip(sm.NEWS_SEPARATOR)), worker_limit)

    def test_schedule_example_file_is_valid_and_has_no_real_names(self):
        example = json.loads((HERE / "schedule.example.json").read_text(encoding="utf-8"))
        self.assertEqual(set(example), {"today", "tomorrow"})
        for value in example.values():
            self.assertIsInstance(value, str)
            self.assertTrue(value)


# --------------------------------------------------------------------------- payload·인코딩·마스킹


class PayloadTests(unittest.TestCase):
    def test_payload_schema_and_values(self):
        payload = sample_payload()
        self.assertEqual(list(payload), ["updated_at", "slot", "device", "worker", "queue", "flags", "ai", "ticker"])
        self.assertEqual(payload["updated_at"], "2027-01-15T17:00:00+09:00")
        self.assertEqual(payload["slot"], "day")
        self.assertEqual(payload["device"], {"battery_pct": 82, "charging": True, "temp_c": 31.5})
        self.assertEqual(payload["worker"], {"rss_mb": 45.2, "disk_free_mb": 12345.6,
                                             "log_bytes": 4096, "interval_seconds": 900})
        self.assertEqual(payload["queue"], {"open": 1, "running": 0, "done": 12, "failed": 2})
        self.assertEqual(payload["flags"], {"issue_queue": True, "mini_coder.max_tasks_per_day": 20})
        self.assertEqual(payload["ai"], {"provider": "gemini", "configured": True, "groq": True,
                                         "openrouter": False})
        self.assertEqual(payload["ticker"]["morning"]["news"], "아침 뉴스 한 줄")

    def test_payload_survives_untrusted_inputs(self):
        payload = sm.build_payload(now=NOW, device={"battery_pct": 999}, worker={"rss_mb": float("nan")},
                                   queue={"open": -5}, flags={"x": "str"}, ai={"provider": "BAD!"},
                                   ticker={"morning": {"news": 123}})
        self.assertEqual(payload["device"]["battery_pct"], None)
        self.assertEqual(payload["worker"]["rss_mb"], None)
        self.assertEqual(payload["queue"]["open"], 0)
        self.assertEqual(payload["flags"], {})
        self.assertEqual(payload["ai"]["provider"], None)
        self.assertEqual(payload["ticker"]["morning"]["news"], "")

    def test_encode_payload_size_limit(self):
        body = sm.encode_payload(sample_payload())
        self.assertLessEqual(len(body), sm.MAX_PAYLOAD_BYTES)
        self.assertEqual(json.loads(body.decode("utf-8"))["slot"], "day")
        huge = sample_payload()
        huge["ticker"]["morning"]["news"] = "가" * 7000
        with self.assertRaises(ValueError):
            sm.encode_payload(huge)

    def test_redact_payload_masks_every_string_twice(self):
        redactor = make_redactor({"RELAY_TOKEN": TOKEN})
        payload = sample_payload()
        payload["ticker"]["night"]["note"] = f"Bearer {TOKEN} ghp_ABCDEFGHIJKLMNOPQRSTUVWX"
        out = sm.redact_payload(payload, redactor)
        dumped = json.dumps(out, ensure_ascii=False)
        self.assertNotIn(TOKEN, dumped)
        self.assertNotIn("ghp_ABCDEFGHIJKLMNOPQRSTUVWX", dumped)
        self.assertIn("***", dumped)


# --------------------------------------------------------------------------- relay URL · push


class PushTests(unittest.TestCase):
    def test_validate_relay_url_accepts_workers_dev_https(self):
        self.assertEqual(sm.validate_relay_url(RELAY_URL + "/"), RELAY_URL)
        self.assertEqual(sm.validate_relay_url("https://relay.example.com", ["example.com"]),
                         "https://relay.example.com")

    def test_validate_relay_url_rejects_bad_urls(self):
        bad = [
            "http://kkabi-remote-web-relay.example.workers.dev",
            "https://user:pass@kkabi-remote-web-relay.example.workers.dev",
            "https://kkabi-remote-web-relay.example.workers.dev/path",
            "https://kkabi-remote-web-relay.example.workers.dev?x=1",
            "https://kkabi-remote-web-relay.example.workers.dev#frag",
            "https://kkabi-remote-web-relay.example.workers.dev:8443",
            "https://1.2.3.4",
            "https://127.0.0.1",
            "https://localhost",
            "https://evil.com",
            "https://workers.dev.evil.com",
            "https://evilworkers.dev",
            "https://kkabi-remote-web-relay.example.workers.dev.evil.com",
            "",
            None,
        ]
        for url in bad:
            with self.assertRaises(ValueError, msg=str(url)):
                sm.validate_relay_url(url)

    def test_push_success_request_shape(self):
        transport = RecordingTransport(lambda *a: HttpResponse(200, None, {"ok": True}))
        logs = []
        payload = sample_payload()
        result = sm.push_payload(payload, relay_url=RELAY_URL, token=TOKEN, timeout=7,
                                 transport=transport, log=logs.append)
        self.assertEqual(result, {"ok": True, "status": 200, "error": None})
        self.assertEqual(len(transport.requests), 1)
        req = transport.requests[0]
        self.assertEqual(req["method"], "POST")
        self.assertEqual(req["url"], RELAY_URL + "/metrics")
        self.assertEqual(req["headers"]["Authorization"], f"Bearer {TOKEN}")
        self.assertEqual(req["headers"]["Content-Type"], "application/json; charset=utf-8")
        self.assertEqual(req["timeout"], 7.0)
        self.assertEqual(json.loads(req["body"].decode("utf-8")), payload)
        self.assertTrue(any("pushed" in line for line in logs))
        self.assertFalse(any(TOKEN in line for line in logs))

    def test_push_http_error_is_swallowed(self):
        for status in (400, 401, 413, 500, 502, 302):
            transport = RecordingTransport(lambda *a, _s=status: HttpResponse(_s, None, {"ok": False}))
            logs = []
            result = sm.push_payload(sample_payload(), relay_url=RELAY_URL, token=TOKEN,
                                     transport=transport, log=logs.append)
            self.assertEqual(result, {"ok": False, "status": status, "error": "http_error"}, status)
            self.assertTrue(any(f"HTTP {status}" in line for line in logs))
            self.assertFalse(any(TOKEN in line for line in logs))

    def test_push_timeout_or_network_error_does_not_propagate(self):
        def boom(*_args):
            raise TimeoutError("timed out")

        logs = []
        result = sm.push_payload(sample_payload(), relay_url=RELAY_URL, token=TOKEN,
                                 transport=RecordingTransport(boom), log=logs.append)
        self.assertEqual(result, {"ok": False, "status": None, "error": "TimeoutError"})
        self.assertTrue(any("TimeoutError" in line for line in logs))
        self.assertFalse(any(TOKEN in line for line in logs))

        def boom2(*_args):
            raise OSError(f"failed with {TOKEN}")

        logs2 = []
        result2 = sm.push_payload(sample_payload(), relay_url=RELAY_URL, token=TOKEN,
                                  transport=RecordingTransport(boom2), log=logs2.append)
        self.assertEqual(result2["ok"], False)
        self.assertEqual(result2["error"], "OSError")
        self.assertFalse(any(TOKEN in line for line in logs2))

    def test_push_skips_when_token_or_url_missing_and_does_not_send(self):
        transport = RecordingTransport()
        r1 = sm.push_payload(sample_payload(), relay_url=RELAY_URL, token="", transport=transport)
        self.assertEqual(r1, {"ok": False, "status": None, "error": "missing_token"})
        r2 = sm.push_payload(sample_payload(), relay_url="", token=TOKEN, transport=transport)
        self.assertEqual(r2, {"ok": False, "status": None, "error": "missing_relay_url"})
        r3 = sm.push_payload(sample_payload(), relay_url="http://evil.example", token=TOKEN,
                             transport=transport)
        self.assertEqual(r3, {"ok": False, "status": None, "error": "invalid_relay_url"})
        self.assertEqual(transport.requests, [])

    def test_push_masks_body_with_redactor(self):
        transport = RecordingTransport(lambda *a: HttpResponse(200, None, {"ok": True}))
        redactor = make_redactor({"RELAY_TOKEN": TOKEN})
        payload = sample_payload()
        payload["ticker"]["night"]["note"] = f"Bearer {TOKEN} sk-ABCDEFGHIJKLMNOPQRSTUVWX"
        sm.push_payload(payload, relay_url=RELAY_URL, token=TOKEN, transport=transport,
                        redactor=redactor)
        body = transport.requests[0]["body"].decode("utf-8")
        self.assertNotIn(TOKEN, body)
        self.assertNotIn("sk-ABCDEFGHIJKLMNOPQRSTUVWX", body)


# --------------------------------------------------------------------------- 모듈 check


class ModuleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        (self.base / "worker.log").write_bytes(b"L" * 512)
        (self.base / "ticker.json").write_text(json.dumps(EXAMPLE_TICKER, ensure_ascii=False),
                                               encoding="utf-8")
        (self.base / "queue.json").write_text(json.dumps({"open": 2, "running": 1, "done": 5, "failed": 1}),
                                              encoding="utf-8")
        self.logs = []
        self.env = {"RELAY_TOKEN": TOKEN, "LLM_PROVIDER": "gemini", "LLM_API_KEY": "sk-SUPERSECRET0123456789",
                    "GROQ_API_KEY": "gsk_SUPERSECRET0123456789"}
        self.full_config = {
            "modules": {"github_watcher": {"enabled": True}, "site_health": {"enabled": False}},
            "issue_queue": {"enabled": True},
            "mini_coder": {"max_tasks_per_day": 20},
        }

    def module_config(self, **overrides):
        cfg = {
            "enabled": True,
            "interval_seconds": 900,
            "relay_url": RELAY_URL,
            "ticker_file": "ticker.json",
            "queue_file": "queue.json",
            # 기존 push 계약 테스트는 RSS 자동 채움을 끄고 ticker.json 만 검증한다.
            "news": {"enabled": False},
        }
        cfg.update(overrides)
        return cfg

    def build_module(self, transport=None):
        return sm.StatusMetricsModule(
            self.env,
            base_dir=self.base,
            config_provider=lambda: self.full_config,
            battery_reader=lambda: {"percent": 77, "status": "DISCHARGING", "temperature": 30.2},
            rss_fn=lambda: 52.34,
            disk_usage_fn=lambda _p: DiskUsage(4096 * 1024 * 1024),
            now_fn=lambda: NOW,
            log=self.logs.append,
            transport=transport or RecordingTransport(lambda *a: HttpResponse(200, None, {"ok": True})),
        )

    def test_build_payload_now_full_schema(self):
        module = self.build_module()
        payload = module.build_payload_now(self.module_config())
        self.assertEqual(payload["updated_at"], "2027-01-15T17:00:00+09:00")
        self.assertEqual(payload["slot"], "day")
        self.assertEqual(payload["device"], {"battery_pct": 77, "charging": False, "temp_c": 30.2})
        self.assertEqual(payload["worker"], {"rss_mb": 52.3, "disk_free_mb": 4096.0,
                                             "log_bytes": 512, "interval_seconds": 900})
        self.assertEqual(payload["queue"], {"open": 2, "running": 1, "done": 5, "failed": 1})
        self.assertEqual(payload["flags"], {
            "github_watcher": True, "site_health": False,
            "issue_queue": True, "mini_coder.max_tasks_per_day": 20,
        })
        self.assertEqual(payload["ai"], {"provider": "gemini", "configured": True,
                                         "groq": True, "openrouter": False})
        self.assertEqual(payload["ticker"], EXAMPLE_TICKER)
        self.assertLessEqual(len(sm.encode_payload(payload)), sm.MAX_PAYLOAD_BYTES)

    def test_check_pushes_and_updates_state_without_alerts(self):
        transport = RecordingTransport(lambda *a: HttpResponse(200, None, {"ok": True}))
        module = self.build_module(transport)
        alerts, state = module.check(self.module_config(), {})
        self.assertEqual(alerts, [])
        self.assertEqual(len(transport.requests), 1)
        req = transport.requests[0]
        self.assertEqual(req["url"], RELAY_URL + "/metrics")
        self.assertEqual(req["headers"]["Authorization"], f"Bearer {TOKEN}")
        body = json.loads(req["body"].decode("utf-8"))
        self.assertEqual(body["slot"], "day")
        self.assertEqual(body["device"]["battery_pct"], 77)
        self.assertNotIn("SUPERSECRET", req["body"].decode("utf-8"))
        self.assertIs(state["last_push_ok"], True)
        self.assertEqual(state["last_http_status"], 200)
        self.assertEqual(state["last_slot"], "day")
        self.assertEqual(state["last_updated_at"], "2027-01-15T17:00:00+09:00")
        self.assertEqual(state["push_count"], 1)
        self.assertIsNone(state["last_error"])
        self.assertEqual(state["last_push_at"], int(NOW))
        self.assertNotIn(TOKEN, json.dumps(state))

    def test_check_push_failure_is_non_fatal(self):
        def boom(*_args):
            raise TimeoutError("slow relay")

        module = self.build_module(RecordingTransport(boom))
        alerts, state = module.check(self.module_config(), {})
        self.assertEqual(alerts, [])
        self.assertIs(state["last_push_ok"], False)
        self.assertEqual(state["last_error"], "TimeoutError")
        self.assertEqual(state["fail_count"], 1)
        self.assertEqual(state["push_count"], 0)
        self.assertFalse(any(TOKEN in line for line in self.logs))

    def test_check_http_error_recorded(self):
        module = self.build_module(RecordingTransport(lambda *a: HttpResponse(401, None, {"ok": False})))
        alerts, state = module.check(self.module_config(), {})
        self.assertEqual(alerts, [])
        self.assertIs(state["last_push_ok"], False)
        self.assertEqual(state["last_http_status"], 401)
        self.assertEqual(state["last_error"], "http_error")

    def test_check_without_relay_config_skips_network(self):
        transport = RecordingTransport()
        module = self.build_module(transport)
        alerts, state = module.check(self.module_config(relay_url=""), {})
        self.assertEqual(alerts, [])
        self.assertEqual(transport.requests, [])
        self.assertEqual(state["last_error"], "missing_relay_url")

        env_backup = dict(module.env)
        module.env.pop("RELAY_TOKEN")
        alerts2, state2 = module.check(self.module_config(), {})
        self.assertEqual(transport.requests, [])
        self.assertEqual(state2["last_error"], "missing_token")
        module.env.update(env_backup)

    def test_check_battery_failure_falls_back_to_null_and_still_pushes(self):
        def broken_battery():
            raise RuntimeError("no termux-api")

        transport = RecordingTransport(lambda *a: HttpResponse(200, None, {"ok": True}))
        module = sm.StatusMetricsModule(
            self.env, base_dir=self.base, config_provider=lambda: self.full_config,
            battery_reader=broken_battery, rss_fn=lambda: None,
            disk_usage_fn=lambda _p: (_ for _ in ()).throw(OSError("disk fail")),
            now_fn=lambda: NOW, log=self.logs.append, transport=transport,
        )
        alerts, state = module.check(self.module_config(), {})
        self.assertEqual(alerts, [])
        body = json.loads(transport.requests[0]["body"].decode("utf-8"))
        self.assertEqual(body["device"], {"battery_pct": None, "charging": None, "temp_c": None})
        self.assertIsNone(body["worker"]["rss_mb"])
        self.assertIsNone(body["worker"]["disk_free_mb"])
        self.assertIs(state["last_push_ok"], True)

    def test_check_sanitizes_secret_ticker_before_push(self):
        (self.base / "ticker.json").write_text(json.dumps({
            "night": {"news": f"Bearer {TOKEN} 뉴스", "note": "ghp_ABCDEFGHIJKLMNOPQRSTUVWX"},
        }, ensure_ascii=False), encoding="utf-8")
        transport = RecordingTransport(lambda *a: HttpResponse(200, None, {"ok": True}))
        module = self.build_module(transport)
        alerts, state = module.check(self.module_config(news={"enabled": False}), {})
        body = transport.requests[0]["body"].decode("utf-8")
        self.assertNotIn(TOKEN, body)
        self.assertNotIn("ghp_ABCDEFGHIJKLMNOPQRSTUVWX", body)
        self.assertIn("***", body)
        self.assertNotIn(TOKEN, json.dumps(state, ensure_ascii=False))

    def test_digest_mentions_interval_and_no_secret(self):
        module = self.build_module()
        lines = module.digest(self.module_config())
        self.assertEqual(len(lines), 1)
        self.assertIn("900", lines[0])
        self.assertIn("/metrics", lines[0])
        self.assertNotIn(TOKEN, lines[0])


# --------------------------------------------------------------------------- relay URL 폴백·진단


class RelayUrlFallbackTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.logs = []

    def build(self, env, transport=None, state_provider=None):
        return sm.StatusMetricsModule(
            env, base_dir=self.base,
            battery_reader=lambda: {"percent": 80, "status": "CHARGING", "temperature": 30},
            rss_fn=lambda: 40.0,
            disk_usage_fn=lambda _p: DiskUsage(2048 * 1024 * 1024),
            now_fn=lambda: NOW, log=self.logs.append,
            transport=transport or RecordingTransport(lambda *a: HttpResponse(200, None, {"ok": True})),
            state_provider=state_provider,
        )

    def test_url_priority_config_then_relay_url_then_worker_base_url(self):
        env_all = {"RELAY_URL": "https://relay-env.example.workers.dev",
                   "WORKER_BASE_URL": "https://worker-base.example.workers.dev"}
        module = self.build(env_all)
        self.assertEqual(module._relay_url_info(sm.load_module_config({"relay_url": RELAY_URL})),
                         (RELAY_URL, "config"))
        self.assertEqual(module._relay_url_info(sm.load_module_config({})),
                         ("https://relay-env.example.workers.dev", "RELAY_URL"))
        module_env2 = self.build({"WORKER_BASE_URL": "https://worker-base.example.workers.dev"})
        self.assertEqual(module_env2._relay_url_info(sm.load_module_config({})),
                         ("https://worker-base.example.workers.dev", "WORKER_BASE_URL"))
        self.assertEqual(self.build({})._relay_url_info(sm.load_module_config({})), ("", ""))

    def test_config_url_wins_end_to_end_over_env_urls(self):
        transport = RecordingTransport()
        module = self.build({"RELAY_URL": "https://relay-env.example.workers.dev",
                             "WORKER_BASE_URL": "https://worker-base.example.workers.dev",
                             "RELAY_TOKEN": TOKEN}, transport)
        _, state = module.check({"enabled": True, "relay_url": RELAY_URL, "news": {"enabled": False}}, {})
        self.assertTrue(state["last_push_ok"])
        self.assertEqual(transport.requests[0]["url"], RELAY_URL + "/metrics")

    def test_worker_base_url_trailing_slash_and_spaces_normalize_and_push(self):
        transport = RecordingTransport()
        module = self.build({"WORKER_BASE_URL": "  https://worker-base.example.workers.dev/  ",
                             "RELAY_TOKEN": TOKEN}, transport)
        _, state = module.check({"enabled": True, "news": {"enabled": False}}, {})
        self.assertTrue(state["last_push_ok"])
        self.assertEqual(len(transport.requests), 1)
        self.assertEqual(transport.requests[0]["url"], "https://worker-base.example.workers.dev/metrics")
        self.assertEqual(transport.requests[0]["headers"]["Authorization"], f"Bearer {TOKEN}")
        self.assertEqual(sm.validate_relay_url(module._relay_url(sm.load_module_config({}))),
                         "https://worker-base.example.workers.dev")

    def test_invalid_worker_base_url_is_rejected_fail_closed(self):
        bad_urls = [
            "http://worker-base.example.workers.dev",
            "https://evil.com",
            "https://worker-base.example.workers.dev/api",
            "https://worker-base.example.workers.dev/?x=1",
            "https://user:pass@worker-base.example.workers.dev",
            "https://127.0.0.1",
        ]
        for bad in bad_urls:
            transport = RecordingTransport()
            module = self.build({"WORKER_BASE_URL": bad, "RELAY_TOKEN": TOKEN}, transport)
            alerts, state = module.check({"enabled": True, "news": {"enabled": False}}, {})
            self.assertEqual(alerts, [])
            self.assertEqual(transport.requests, [], bad)
            self.assertEqual(state["last_error"], "invalid_relay_url", bad)
            self.assertIs(state["last_push_ok"], False, bad)
            line = module.digest({"enabled": True})[0]
            self.assertIn("invalid_relay_url", line, bad)
            self.assertNotIn(TOKEN, line)
            self.assertNotIn(bad, line)

    def test_token_keys_only_relay_token_and_kkabi_alias(self):
        transport = RecordingTransport()
        module = self.build({"WORKER_BASE_URL": "https://worker-base.example.workers.dev",
                             "RELAY_TOKEN": TOKEN,
                             "KKABI_REMOTE_RELAY_TOKEN": "kkabi-alias-token-0123456789"}, transport)
        module.check({"enabled": True, "news": {"enabled": False}}, {})
        self.assertEqual(transport.requests[0]["headers"]["Authorization"], f"Bearer {TOKEN}")

        transport2 = RecordingTransport()
        module2 = self.build({"WORKER_BASE_URL": "https://worker-base.example.workers.dev",
                              "KKABI_REMOTE_RELAY_TOKEN": "kkabi-alias-token-0123456789"}, transport2)
        _, state2 = module2.check({"enabled": True, "news": {"enabled": False}}, {})
        self.assertTrue(state2["last_push_ok"])
        self.assertEqual(transport2.requests[0]["headers"]["Authorization"],
                         "Bearer kkabi-alias-token-0123456789")

        # 다른 서비스 토큰(GitHub·Telegram·LLM·Worker 서명 secret)은 절대 relay 토큰으로 쓰지 않는다.
        for key in ("GITHUB_TOKEN", "TELEGRAM_BOT_TOKEN", "LLM_API_KEY",
                    "WORKER_TRIGGER_SECRET", "OPENROUTER_API_KEY"):
            transport3 = RecordingTransport()
            module3 = self.build({"WORKER_BASE_URL": "https://worker-base.example.workers.dev", key: TOKEN}, transport3)
            _, state3 = module3.check({"enabled": True, "news": {"enabled": False}}, {})
            self.assertEqual(transport3.requests, [], key)
            self.assertEqual(state3["last_error"], "missing_token", key)
            self.assertIn("token 미설정", module3.digest({"enabled": True})[0])

    def test_digest_reports_url_source_and_token_presence_without_leaking_values(self):
        env = {"WORKER_BASE_URL": "https://worker-base.example.workers.dev/", "RELAY_TOKEN": TOKEN}
        module = self.build(env)
        line = module.digest({"enabled": True})[0]
        self.assertIn("relay_url 설정됨 (WORKER_BASE_URL)", line)
        self.assertIn("token 설정됨", line)
        self.assertNotIn(TOKEN, line)
        self.assertNotIn("worker-base", line)
        self.assertNotIn("https://", line)

        line_env = self.build({"RELAY_URL": "https://relay-env.example.workers.dev",
                               "WORKER_BASE_URL": "https://worker-base.example.workers.dev"}).digest({"enabled": True})[0]
        self.assertIn("relay_url 설정됨 (RELAY_URL)", line_env)
        self.assertIn("token 미설정", line_env)

        line_cfg = self.build({}).digest({"enabled": True, "relay_url": RELAY_URL})[0]
        self.assertIn("relay_url 설정됨 (config)", line_cfg)
        self.assertNotIn(RELAY_URL, line_cfg)

        line_none = self.build({}).digest({"enabled": True})[0]
        self.assertIn("relay_url 미설정", line_none)
        self.assertIn("token 미설정", line_none)

    def test_digest_shows_last_push_result_from_state_or_memory(self):
        module = self.build({})
        self.assertIn("마지막 전송: 아직 없음", module.digest({"enabled": True})[0])

        provider = {"value": {"last_push_ok": True, "last_http_status": 200, "last_error": None}}
        module2 = self.build({}, state_provider=lambda: provider["value"])
        self.assertIn("마지막 전송: OK (HTTP 200)", module2.digest({"enabled": True})[0])
        provider["value"] = {"last_push_ok": False, "last_http_status": 401, "last_error": "http_error"}
        self.assertIn("마지막 전송: 실패 (http_401)", module2.digest({"enabled": True})[0])
        provider["value"] = {"last_push_ok": False, "last_http_status": None, "last_error": "missing_relay_url"}
        self.assertIn("마지막 전송: 실패 (missing_relay_url)", module2.digest({"enabled": True})[0])

        # check() 직후에는 state_provider 없이도 메모리 기록으로 보인다.
        transport = RecordingTransport(lambda *a: HttpResponse(401, None, {"ok": False}))
        module3 = self.build({"WORKER_BASE_URL": "https://worker-base.example.workers.dev",
                              "RELAY_TOKEN": TOKEN}, transport)
        module3.check({"enabled": True, "news": {"enabled": False}}, {})
        self.assertIn("마지막 전송: 실패 (http_401)", module3.digest({"enabled": True})[0])

    def test_last_push_text_never_echoes_untrusted_error_or_secret(self):
        self.assertEqual(sm.last_push_text({}), "아직 없음")
        text = sm.last_push_text({"last_push_ok": False, "last_http_status": None,
                                  "last_error": f"boom {TOKEN} https://x.workers.dev"})
        self.assertEqual(text, "실패")
        self.assertNotIn(TOKEN, text)
        self.assertFalse(sm.last_push_text({"last_push_ok": False, "last_error": "missing_token"}).count("\n"))


# --------------------------------------------------------------------------- worker.py 배선


class WorkerWiringTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.logs = []
        self.env_path = self.base / ".env"
        self.env_path.write_text("", encoding="utf-8")
        os.chmod(self.env_path, 0o600)

    def write_config(self, status_metrics=None):
        modules = {name: {"enabled": False} for name in (
            "github_watcher", "ddalkak_watcher", "notion_watcher", "site_health", "web_qa",
            "junior_news", "gitbap_digest", "rate_watch", "mark_watch", "mark_diff",
            "kakao_place", "worker_health")}
        modules["status_metrics"] = status_metrics or {"enabled": False}
        cfg = {
            "modules": modules,
            "commands": {"enabled": False},
            "telegram_commands": {"enabled": False},
            "auto_update": {"enabled": False},
            "remote_config": {"enabled": False},
        }
        path = self.base / "config.json"
        path.write_text(json.dumps(cfg), encoding="utf-8")
        return worker_mod.load_worker_config(path)

    def make_worker(self, config, env, transport):
        return Worker(
            config, env, self.base, state_path=self.base / "state.json",
            env_path=self.env_path, commands_path=self.base / "commands.json",
            transport=transport, now_fn=lambda: NOW, log=self.logs.append,
        )

    def test_registered_disabled_by_default(self):
        config = self.write_config()
        worker = self.make_worker(config, {}, RecordingTransport())
        self.assertIn("status_metrics", worker.modules)
        self.assertIsInstance(worker.modules["status_metrics"], sm.StatusMetricsModule)
        self.assertNotIn("status_metrics", worker.enabled_module_names())
        self.assertEqual(worker.modules["status_metrics"].base_dir, self.base)

    def test_worker_digest_sees_persisted_module_state(self):
        config = self.write_config({"enabled": True, "interval_seconds": 900, "news": {"enabled": False}})
        transport = RecordingTransport(lambda *a: HttpResponse(200, None, {"ok": True}))
        env = {"WORKER_BASE_URL": RELAY_URL + "/", "RELAY_TOKEN": TOKEN}
        worker = self.make_worker(config, env, transport)
        worker.run_once(poll_telegram=False)
        lines = worker.modules["status_metrics"].digest(worker.module_cfg("status_metrics"))
        self.assertIn("(WORKER_BASE_URL)", lines[0])
        self.assertIn("token 설정됨", lines[0])
        self.assertIn("마지막 전송: OK (HTTP 200)", lines[0])
        self.assertNotIn(TOKEN, lines[0])

    def test_enabled_module_pushes_once_per_interval(self):
        config = self.write_config({"enabled": True, "interval_seconds": 900,
                                    "relay_url": RELAY_URL, "news": {"enabled": False}})
        transport = RecordingTransport(lambda *a: HttpResponse(200, None, {"ok": True}))
        env = {"RELAY_TOKEN": TOKEN}
        worker = self.make_worker(config, env, transport)
        self.assertIn("status_metrics", worker.enabled_module_names())

        summary = worker.run_once(poll_telegram=False)
        self.assertIn("status_metrics", summary["modules"])
        self.assertTrue(summary["modules"]["status_metrics"]["ok"])
        self.assertEqual(len(transport.requests), 1)
        self.assertEqual(transport.requests[0]["method"], "POST")
        self.assertEqual(transport.requests[0]["url"], RELAY_URL + "/metrics")
        self.assertEqual(transport.requests[0]["headers"]["Authorization"], f"Bearer {TOKEN}")
        self.assertIs(worker.state["modules"]["status_metrics"]["last_push_ok"], True)

        # 900초가 지나지 않으면 다시 실행하지 않는다.
        summary2 = worker.run_once(poll_telegram=False)
        self.assertNotIn("status_metrics", summary2["modules"])
        self.assertEqual(len(transport.requests), 1)

        # 시간이 지나면 다시 push (실패해도 워커는 계속 돈다).
        worker.now_fn = lambda: NOW + 901
        worker.modules["status_metrics"].now_fn = lambda: NOW + 901
        summary3 = worker.run_once(poll_telegram=False)
        self.assertIn("status_metrics", summary3["modules"])
        self.assertEqual(len(transport.requests), 2)


# --------------------------------------------------------------------------- AST 무해성


class SafetyAstTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source = MODULE_PATH.read_text(encoding="utf-8")
        cls.tree = ast.parse(cls.source, filename=str(MODULE_PATH))

    def _calls(self):
        for node in ast.walk(self.tree):
            if isinstance(node, ast.Call):
                yield node

    def _call_name(self, node: ast.Call) -> str:
        func = node.func
        if isinstance(func, ast.Name):
            return func.id
        if isinstance(func, ast.Attribute):
            parts = [func.attr]
            base = func.value
            while isinstance(base, ast.Attribute):
                parts.append(base.attr)
                base = base.value
            if isinstance(base, ast.Name):
                parts.append(base.id)
            return ".".join(reversed(parts))
        return ""

    def test_no_eval_exec_or_shell(self):
        banned = {"eval", "exec", "compile", "__import__", "os.system", "os.popen", "os.remove",
                  "os.unlink", "os.rmdir", "shutil.rmtree", "pickle.load", "pickle.loads"}
        for call in self._calls():
            name = self._call_name(call)
            self.assertNotIn(name, banned, name)
            for kw in call.keywords:
                if kw.arg == "shell":
                    self.assertNotEqual(getattr(kw.value, "value", False), True, "shell=True 금지")

    def test_only_allowed_subprocess_call_is_termux_battery_status(self):
        subprocess_calls = [c for c in self._calls() if self._call_name(c).startswith("subprocess.")]
        self.assertEqual(len(subprocess_calls), 1)
        call = subprocess_calls[0]
        self.assertEqual(self._call_name(call), "subprocess.run")
        first = call.args[0]
        self.assertIsInstance(first, ast.List)
        self.assertEqual([elt.value for elt in first.elts], ["termux-battery-status"])

    def test_no_file_writes_or_deletes(self):
        write_names = {"write_text", "write_bytes", "os.remove", "os.unlink", "Path.unlink",
                       "shutil.rmtree", "os.replace", "os.rename"}
        for node in ast.walk(self.tree):
            if isinstance(node, ast.Call):
                self.assertNotIn(self._call_name(node), write_names, self._call_name(node))
            if isinstance(node, ast.Name) and node.id == "open":
                self.fail("open() 직접 호출 금지")
        self.assertNotIn('mode="w"', self.source)
        self.assertNotIn("'w'", self.source)

    def test_network_only_through_transport_request(self):
        allowed = {"client.request", "transport.request"}
        for call in self._calls():
            name = self._call_name(call)
            if name.endswith(".request") or "urlopen" in name or "urlretrieve" in name:
                self.assertIn(name, allowed, name)
        self.assertNotIn("urlopen", self.source)
        self.assertNotIn("urlretrieve", self.source)
        self.assertNotIn("http.client", self.source)

    def test_no_hardcoded_secret_literals(self):
        import re
        patterns = [
            r"gh[pousr]_[A-Za-z0-9]{10,}",
            r"github_pat_[A-Za-z0-9_]{20,}",
            r"sk-[A-Za-z0-9_-]{16,}",
            r"AIza[0-9A-Za-z_-]{20,}",
            r"xox[baprs]-[A-Za-z0-9-]{10,}",
            r"\b\d{8,}:[A-Za-z0-9_-]{30,}\b",
        ]
        for pattern in patterns:
            self.assertIsNone(re.search(pattern, self.source), pattern)

    def test_payload_keys_match_worker_schema(self):
        # worker/src/metrics.ts 의 필수 최상위 8필드와 같은 순서·이름.
        self.assertEqual(
            list(sample_payload()),
            ["updated_at", "slot", "device", "worker", "queue", "flags", "ai", "ticker"],
        )
        self.assertEqual(set(sample_payload()["device"]), {"battery_pct", "charging", "temp_c"})
        self.assertEqual(set(sample_payload()["worker"]),
                         {"rss_mb", "disk_free_mb", "log_bytes", "interval_seconds"})
        self.assertEqual(set(sample_payload()["queue"]), {"open", "running", "done", "failed"})
        self.assertEqual(set(sample_payload()["ai"]), {"provider", "configured", "groq", "openrouter"})
        self.assertEqual(set(sample_payload()["ticker"]), set(sm.SLOTS))
        for slot in sm.SLOTS:
            self.assertEqual(set(sample_payload()["ticker"][slot]), set(sm.TICKER_FIELDS))


if __name__ == "__main__":
    unittest.main()

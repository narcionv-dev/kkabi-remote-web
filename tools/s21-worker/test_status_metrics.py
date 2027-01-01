"""modules/status_metrics.py — S21 지표 위젯(/metrics) 빌더·push 모듈 테스트.

검증 범위:
- 설정 기본값(enabled false · 900초)과 config.example.json 미러·잘못된 설정 거부
- KST 시간대 4슬롯 판정(경계 시각·타임스탬프 변환)과 ISO 8601 KST 문자열
- termux-battery-status 파싱(정상/실패/명령 없음/타임아웃)과 null 대체
- 워커 상태(RSS·디스크·로그) · 큐 카운트 · flags(bool/int만) · AI 요약(키 원문 0)
- ticker 로컬 JSON/설정 읽기 · 길이 제한 · SecretRedactor 이중 마스킹
- `/dinner/` 휴무 자동: 실제 페이지 HTML 스냅샷 파싱(2027-01-01/01-02 · 조퇴·반차·메모) · 6시간 TTL 캐시 · 수동/schedule_file 우선 ·
  실패·호스트 거부 시 빈 값 + push 정상 · Worker `metrics.ts` 제어문자·400자 검증 교차 확인
- payload 8필드 스키마 · 16KB 인코딩 상한
- push: 성공·HTTP 오류·타임아웃 삼킴(워커 비중단)·토큰/URL 거부 · 토큰 비노출
- worker.py 배선(기본 비활성 · enabled=true 일 때만 실행)
- AST 무해성 검사: eval/exec/os.system/shell=True/파일 쓰기 없음, subprocess 는 termux-battery-status 1개뿐
"""

from __future__ import annotations

import ast
import base64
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


# 2027-01-01 10:57 KST 실제 https://narcionv-dev.github.io/kkabi-office/dinner/ 페이지에서 그대로 떠 온
# `var DEFAULT_SCHEDULE = { ... };` 블록(2026-12-01~2027-01-31, 62일). 네트워크 없이 실데이터로 파싱을 검증한다.
DINNER_DEFAULT_SCHEDULE_SNAPSHOT = '''var DEFAULT_SCHEDULE = {
    "2026-12-01": d("춘옥:휴무,현석:휴무,은찬:휴무,동희:휴무,용준:휴무,도용:결혼연차", "호년:조퇴", ""),
    "2026-12-02": d("대원:휴무,준호:휴무,종형:휴무,규현:휴무,나현:휴무,민주:휴무,도용:결혼연차", "", ""),
    "2026-12-03": d("민균:휴무,종원:휴무,석현:휴무,승연:휴무,도용:결혼연차", "지은:조퇴,동희:오전반차,호년:반차", "에어컨청소"),
    "2026-12-04": d("민균:휴무,호년:휴무,지은:휴무,준섭:휴무,가빈:휴무,도용:결혼연차", "민주:7:30", ""),
    "2026-12-05": d("나현:휴무,준섭:휴무,현석:휴무,형묵:휴무,가빈:휴무,도용:연차", "은찬:반차,종형:조퇴,승연:조퇴,민주:7:30", ""),
    "2026-12-06": d("도용:휴무,승연:휴무,동희:휴무,종형:휴무,은찬:휴무,춘옥:휴무", "준호:조퇴,민주:7:30,가빈:7:30", ""),
    "2026-12-07": d("승연:휴무,도용:휴무,용준:휴무,준호:휴무,규현:휴무,민주:휴무", "대원:조퇴", ""),
    "2026-12-08": d("대원:휴무,종원:휴무,석현:휴무,형묵:휴무,용준:COO", "", "COO 워크숍 · 디케이수주회"),
    "2026-12-09": d("현석:휴무,호년:휴무,형묵:휴무,은찬:휴무,춘옥:휴무", "민주:07:30,가빈:07:30", ""),
    "2026-12-10": d("민균:휴무,종원:휴무,호년:휴무,지은:휴무,준섭:휴무,민주:휴무", "나현:조퇴,가빈:7:30", "까르띠에 담당자 방문"),
    "2026-12-11": d("종형:휴무,승연:휴무,나현:휴무,동희:휴무,용준:휴무,가빈:연차", "현석:반차(12일→),석현:반차", ""),
    "2026-12-12": d("준호:휴무,도용:휴무,대원:휴무,동희:휴무,현석:휴무", "규현:조퇴", ""),
    "2026-12-13": d("규현:휴무,준호:휴무,형묵:휴무,지은:휴무,석현:휴무,춘옥:휴무", "용준:반차,준섭:반차,가빈:반차(4개남음)", ""),
    "2026-12-14": d("춘옥:휴무,은찬:휴무,승연:휴무,용준:휴무,종원:휴무,민주:휴무", "동희:조퇴,가빈:07:30,규현:반차", ""),
    "2026-12-15": d("은찬:휴무,동희:휴무,호년:휴무,준섭:휴무,가빈:휴무,현석:경영자회의,규현:병가 시작", "", "경영자회의"),
    "2026-12-16": d("민균:휴무,현석:휴무,종형:휴무,지은:휴무,나현:휴무,규현:병가", "석현:조퇴,승연:반차", ""),
    "2026-12-17": d("도용:휴무,석현:휴무,형묵:휴무,대원:휴무,민주:휴무,규현:병가", "가빈:07:30", "홍보미팅"),
    "2026-12-18": d("종원:휴무,준호:휴무,호년:휴무,동희:휴무,대원:휴무,가빈:휴무,규현:병가", "현석:조퇴", ""),
    "2026-12-19": d("현석:휴무,준섭:휴무,지은:휴무,승연:휴무,민균:휴무,규현:병가", "용준:조퇴", ""),
    "2026-12-20": d("용준:휴무,나현:휴무,종형:휴무,지은:휴무,춘옥:휴무,규현:병가", "가빈:07:30,대원:반차,은찬:반차", ""),
    "2026-12-21": d("대원:휴무,도용:휴무,석현:휴무,형묵:휴무,은찬:휴무,가빈:휴무,규현:병가", "준호:반차", ""),
    "2026-12-22": d("민균:휴무,용준:휴무,준호:휴무,호년:휴무,승연:휴무,민주:휴무,규현:병가", "", "매장회식 · 하이스터 브랜드 담당자 방문(본사 브랜드)"),
    "2026-12-23": d("현석:휴무,종원:휴무,동희:휴무,준섭:휴무,종형:휴무,춘옥:휴무,규현:병가", "용준:반차", ""),
    "2026-12-24": d("석현:휴무,나현:휴무,은찬:휴무,종원:휴무,준혁:휴무,규현:병가", "민균:조퇴", "박나현생일"),
    "2026-12-25": d("석현:휴무,나현:휴무,도용:휴무,민균:휴무,가빈:휴무,규현:병가", "형묵:조퇴", "성탄절"),
    "2026-12-26": d("호년:휴무,형묵:휴무,용준:휴무,준섭:휴무,지은:휴무,가빈:휴무,규현:병가", "", ""),
    "2026-12-27": d("춘옥:휴무,종원:휴무,준호:휴무,종형:휴무,승연:휴무,민주:휴무,규현:병가", "", ""),
    "2026-12-28": d("대원:휴무,도용:휴무,준호:휴무,동희:휴무,준혁:휴무,현석:연차,규현:병가", "은찬:조퇴", "(도용실장님생일)"),
    "2026-12-29": d("민균:휴무,현석:휴무,석현:휴무,형묵:휴무,은찬:휴무,규현:병가", "종원:조퇴", ""),
    "2026-12-30": d("나현:휴무,준섭:휴무,종형:휴무,지은:휴무,가빈:휴무,준혁:휴무,규현:병가", "", ""),
    "2026-12-31": d("대원:휴무,도용:휴무,호년:휴무,용준:휴무,민주:휴무,지은:연차,규현:병가", "준섭:조퇴", ""),
    "2027-01-01": d("승연:휴무,가빈:휴무,현석:휴무,호년:휴무,형묵:휴무,도용:휴무", "", "신정"),
    "2027-01-02": d("현석:휴무,호년:휴무,민주:휴무,춘옥:휴무,동희:휴무,종원:휴무", "", ""),
    "2027-01-03": d("춘옥:휴무,준호:휴무,민균:휴무,종형:휴무,나현:휴무,준섭:휴무", "", ""),
    "2027-01-04": d("대원:휴무,준호:휴무,석현:휴무,승연:휴무,은찬:휴무,준혁:휴무", "", ""),
    "2027-01-05": d("가빈:휴무,현석:휴무,종원:휴무,석현:휴무,형묵:휴무,지은:휴무,규현:휴무", "", ""),
    "2027-01-06": d("민주:휴무,민균:휴무,승연:휴무,석현:휴무,동희:휴무,도용:휴무", "", "CLM대면"),
    "2027-01-07": d("대원:휴무,민주:휴무,종형:휴무,지은:휴무,준섭:휴무,준혁:휴무", "", "룩소티카"),
    "2027-01-08": d("춘옥:휴무,나현:휴무,호년:휴무,준호:휴무,동희:휴무,규현:휴무", "", ""),
    "2027-01-09": d("민균:휴무,현석:휴무,종원:휴무,지은:휴무,형묵:휴무,준혁:휴무", "준섭:조퇴", ""),
    "2027-01-10": d("가빈:휴무,은찬:휴무,도용:휴무,석현:휴무,형묵:휴무,승연:휴무", "", ""),
    "2027-01-11": d("도용:휴무,춘옥:휴무,종원:휴무,종형:휴무,나현:휴무,준섭:휴무", "", ""),
    "2027-01-12": d("민주:휴무,대원:휴무,호년:휴무,나현:휴무,준호:휴무,용준:COO,규현:휴무", "", "COO회의"),
    "2027-01-13": d("현석:휴무,종원:대전,석현:휴무,동희:휴무,은찬:휴무,준혁:휴무", "", ""),
    "2027-01-14": d("대원:휴무,종원:대전,종형:휴무,형묵:휴무,승연:휴무,규현:휴무", "", "케어링수주회"),
    "2027-01-15": d("가빈:휴무,민균:휴무,도용:휴무,호년:휴무,지은:휴무,나현:휴무,규현:휴무", "", ""),
    "2027-01-16": d("민주:휴무,춘옥:휴무,종원:휴무,은찬:휴무,석현:휴무,준섭:휴무", "", ""),
    "2027-01-17": d("준호:휴무,현석:휴무,호년:휴무,동희:휴무,은찬:휴무,준혁:휴무", "", ""),
    "2027-01-18": d("대원:휴무,춘옥:휴무,승연:휴무,동희:휴무,나현:휴무,준혁:휴무,현석:연차", "", "현석 연차"),
    "2027-01-19": d("가빈:휴무,종형:휴무,지은:휴무,준섭:휴무,규현:휴무,현석:경영자회의", "민균:반차", "민균 반차 · 경영자회의"),
    "2027-01-20": d("민균:휴무,준호:휴무,도용:휴무,형묵:휴무,종원:휴무", "", ""),
    "2027-01-21": d("민균:휴무,민주:휴무,종원:휴무,석현:휴무,지은:휴무,은찬:휴무", "", "봉사활동"),
    "2027-01-22": d("대원:휴무,승연:휴무,호년:휴무,동희:휴무,나현:휴무,준혁:휴무", "준섭:반차", "반차 이준섭"),
    "2027-01-23": d("가빈:휴무,춘옥:휴무,현석:휴무,도용:휴무,형묵:휴무,준섭:휴무,규현:휴무", "", ""),
    "2027-01-24": d("민주:휴무,민균:휴무,지은:휴무,종형:휴무,형묵:휴무,도용:휴무", "", ""),
    "2027-01-25": d("가빈:휴무,대원:휴무,석현:휴무,준호:휴무,동희:휴무,준혁:휴무", "", ""),
    "2027-01-26": d("종원:휴무,춘옥:휴무,호년:휴무,나현:휴무,은찬:휴무,규현:휴무", "", ""),
    "2027-01-27": d("승연:휴무,민균:휴무,현석:휴무,종형:휴무,준섭:휴무,준혁:휴무", "", ""),
    "2027-01-28": d("가빈:휴무,대원:휴무,준호:휴무,석현:휴무,동희:휴무,도용:휴무", "", ""),
    "2027-01-29": d("민주:휴무,종원:휴무,준호:휴무,호년:휴무,형묵:휴무,나현:휴무,규현:휴무", "민균:조퇴", ""),
    "2027-01-30": d("춘옥:휴무,현석:휴무,은찬:휴무,종형:휴무,지은:휴무,준섭:휴무", "", ""),
    "2027-01-31": d("가빈:휴무,대원:휴무,승연:휴무,종형:휴무,지은:휴무,은찬:휴무", "", "")
  };'''


# --------------------------------------------------------------------------- 저녁식사 /dinner/ 휴무 자동

DINNER_URL = "https://narcionv-dev.github.io/kkabi-office/dinner/"
DINNER_JAN1_TEXT = ("오늘(1/1) 휴무 승연·가빈·현석·호년·형묵·도용 · 메모 신정 | "
                    "내일(1/2) 휴무 현석·호년·민주·춘옥·동희·종원")

# worker/src/metrics.ts `validateMetricsPayload` 의 문자열 규칙을 Python 쪽에서 그대로 대조한다.
_WORKER_CONTROL_RE = sm.re.compile(r"[\x00-\x1f\x7f]")
_WORKER_CONTROL_CHAR_CLASS = "[\x00-\x1f\x7f]"
_WORKER_LONE_SURROGATE_RE = sm.re.compile(
    r"[\ud800-\udbff](?![\udc00-\udfff])|(?<![\ud800-\udbff])[\udc00-\udfff]")
_WORKER_SECRET_RES = (
    sm.re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"),
    sm.re.compile(r"\bgh[pousr]_[A-Za-z0-9]{10,}\b"),
    sm.re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
    sm.re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b"),
    sm.re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b"),
    sm.re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"),
    sm.re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b"),
    sm.re.compile(r"\b\d{8,}:[A-Za-z0-9_-]{30,}\b"),
    sm.re.compile(r"\bBearer\s+(?!\*\*\*)[A-Za-z0-9._~+/=-]{8,}", sm.re.IGNORECASE),
    sm.re.compile(r"(?:api[_-]?key|access[_-]?token|relay[_-]?token|auth[_-]?token|password|passwd|secret)"
                  r"\s*[:=]\s*(?!\*\*\*)\S+", sm.re.IGNORECASE),
    sm.re.compile(r"[?&](?:key|api_key|token|access_token|secret|password)=(?!\*\*\*)[^&\s]+", sm.re.IGNORECASE),
)


def dinner_html(block: str = DINNER_DEFAULT_SCHEDULE_SNAPSHOT) -> bytes:
    """실제 페이지와 같은 모양(평문 HTML + `<script>` 안 `var DEFAULT_SCHEDULE = {...};`)의 문서."""
    return ("<!DOCTYPE html><html lang=\"ko\"><head><meta charset=\"UTF-8\">"
            "<title>명동점 저녁식사 체크</title></head><body><script>\n"
            "  (function () {\n  function d(off, early, memo) { return { off: off, early: early, memo: memo }; }\n  "
            + block + "\n  })();\n</script></body></html>").encode("utf-8")


def assert_worker_ticker_text(test: unittest.TestCase, text: str, *, max_chars: int = 400) -> None:
    """Worker `validText` + `containsSecretLikeText` 규칙을 그대로 적용해 통과하는지 확인한다."""
    test.assertIsInstance(text, str)
    test.assertLessEqual(sm._utf16_units(text), max_chars, text)
    test.assertIsNone(_WORKER_CONTROL_RE.search(text), repr(text))
    test.assertIsNone(_WORKER_LONE_SURROGATE_RE.search(text), repr(text))
    for pattern in _WORKER_SECRET_RES:
        test.assertIsNone(pattern.search(text), f"{pattern.pattern} -> {text!r}")


class DinnerConfigTests(unittest.TestCase):
    def test_dinner_defaults_enabled_and_point_to_public_dinner_page(self):
        cfg = sm.load_module_config({})
        dinner = cfg["dinner_schedule"]
        self.assertIs(dinner["enabled"], True)
        self.assertEqual(dinner["url"], DINNER_URL)
        self.assertEqual(dinner["allow_hosts"], ["narcionv-dev.github.io"])
        self.assertEqual(dinner["cache_ttl_seconds"], 21600)
        self.assertEqual(dinner["timeout_seconds"], 5)
        self.assertEqual(dinner["max_bytes"], 262144)
        self.assertEqual(dinner, sm.DEFAULTS["dinner_schedule"])

    def test_unknown_keys_are_dropped_and_blank_url_is_allowed_when_disabled(self):
        cfg = sm.load_module_config({"dinner_schedule": {"enabled": False, "url": "  ", "unknown": 1}})
        self.assertIs(cfg["dinner_schedule"]["enabled"], False)
        self.assertEqual(cfg["dinner_schedule"]["url"], "")
        self.assertNotIn("unknown", cfg["dinner_schedule"])
        self.assertEqual(set(cfg["dinner_schedule"]), set(sm.DEFAULTS["dinner_schedule"]))

    def test_invalid_dinner_config_rejected(self):
        bad_cases = [
            "x",
            [],
            {"enabled": "yes"},
            {"url": 123},
            {"url": "http://narcionv-dev.github.io/kkabi-office/dinner/"},
            {"url": "https://narcionv-dev.github.io@evil.example/kkabi-office/dinner/"},
            {"url": "https://evil.example/kkabi-office/dinner/"},
            {"url": "https://sub.narcionv-dev.github.io/kkabi-office/dinner/"},
            {"url": "https://narcionv-dev.github.io:8443/kkabi-office/dinner/"},
            {"url": "https://narcionv-dev.github.io/kkabi office/dinner/"},
            {"allow_hosts": []},
            {"allow_hosts": ["bad host"]},
            {"allow_hosts": "narcionv-dev.github.io"},
            {"timeout_seconds": 0},
            {"timeout_seconds": 31},
            {"timeout_seconds": True},
            {"cache_ttl_seconds": -1},
            {"cache_ttl_seconds": 86401},
            {"max_bytes": 1023},
            {"max_bytes": 1_048_577},
            {"max_bytes": "262144"},
        ]
        for bad in bad_cases:
            with self.assertRaises(sm.ModuleConfigError, msg=str(bad)):
                sm.load_module_config({"dinner_schedule": bad})

    def test_config_example_mirrors_dinner_defaults(self):
        raw = json.loads((HERE / "config.example.json").read_text(encoding="utf-8"))
        block = raw["modules"]["status_metrics"]["dinner_schedule"]
        self.assertEqual(sm.load_module_config({"dinner_schedule": block})["dinner_schedule"],
                         sm.DEFAULTS["dinner_schedule"])


class DinnerScheduleParseTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.days = sm.parse_dinner_schedule(dinner_html())

    def test_real_snapshot_parses_all_62_days(self):
        self.assertEqual(len(self.days), 62)
        keys = sorted(self.days)
        self.assertEqual(keys[0], "2026-12-01")
        self.assertEqual(keys[-1], "2027-01-31")
        for key, day in self.days.items():
            self.assertEqual(set(day), {"off", "early", "memo"}, key)
            self.assertTrue(day["off"], key)
            for name, reason in day["off"] + day["early"]:
                self.assertTrue(name and reason, key)
                self.assertNotIn(":", name, key)

    def test_real_2027_01_01_and_01_02_match_site_data(self):
        self.assertEqual(self.days["2027-01-01"],
                         {"off": [("승연", "휴무"), ("가빈", "휴무"), ("현석", "휴무"),
                                  ("호년", "휴무"), ("형묵", "휴무"), ("도용", "휴무")],
                          "early": [], "memo": "신정"})
        self.assertEqual(self.days["2027-01-02"],
                         {"off": [("현석", "휴무"), ("호년", "휴무"), ("민주", "휴무"),
                                  ("춘옥", "휴무"), ("동희", "휴무"), ("종원", "휴무")],
                          "early": [], "memo": ""})
        self.assertEqual(sm.dinner_schedule_text(self.days, kst_timestamp(2027, 1, 1, 10)),
                         DINNER_JAN1_TEXT)
        self.assertEqual(sm.dinner_schedule_text(self.days, kst_timestamp(2027, 1, 2, 0, 0)),
                         "오늘(1/2) 휴무 현석·호년·민주·춘옥·동희·종원 | "
                         "내일(1/3) 휴무 춘옥·준호·민균·종형·나현·준섭")

    def test_kst_midnight_boundary_picks_kst_today_not_utc(self):
        # 2026-12-31 15:00 UTC == 2027-01-01 00:00 KST → 오늘은 1/1.
        start_of_day = datetime(2026, 12, 31, 15, 0, 0, tzinfo=timezone.utc).timestamp()
        self.assertEqual(sm.dinner_schedule_text(self.days, start_of_day), DINNER_JAN1_TEXT)
        # 2027-01-01 23:59:59 KST 도 아직 1/1.
        self.assertEqual(sm.dinner_schedule_text(self.days, kst_timestamp(2027, 1, 1, 23, 59, 59)),
                         DINNER_JAN1_TEXT)
        # 2027-01-01 15:00 UTC == 2027-01-02 00:00 KST → 오늘은 1/2.
        self.assertTrue(sm.dinner_schedule_text(self.days, kst_timestamp(2027, 1, 2, 0))
                        .startswith("오늘(1/2) 휴무 현석·호년·민주·춘옥·동희·종원"))

    def test_various_reasons_and_memo_formats(self):
        # 조퇴·오전반차·반차·7:30(조기출근)·결혼연차·메모
        self.assertEqual(
            sm.dinner_schedule_text(self.days, kst_timestamp(2026, 12, 3, 9)),
            "오늘(12/3) 휴무 민균·종원·석현·승연 · 도용 결혼연차 · 지은 조퇴 · 동희 오전반차 · "
            "호년 반차 · 메모 에어컨청소 | "
            "내일(12/4) 휴무 민균·호년·지은·준섭·가빈 · 도용 결혼연차 · 민주 조기출근")
        # 경영자회의·반차·메모
        self.assertEqual(
            sm.dinner_schedule_text(self.days, kst_timestamp(2027, 1, 19, 12)),
            "오늘(1/19) 휴무 가빈·종형·지은·준섭·규현 · 현석 경영자회의 · 민균 반차 · "
            "메모 민균 반차 · 경영자회의 | 내일(1/20) 휴무 민균·준호·도용·형묵·종원")
        # 대전(외근)·COO·긴 메모
        self.assertEqual(
            sm.dinner_schedule_text(self.days, kst_timestamp(2027, 1, 13, 0)),
            "오늘(1/13) 휴무 현석·석현·동희·은찬·준혁 · 종원 대전 | "
            "내일(1/14) 휴무 대원·종형·형묵·승연·규현 · 종원 대전 · 메모 케어링수주회")
        self.assertEqual(
            sm.dinner_schedule_text(self.days, kst_timestamp(2027, 1, 12, 18)),
            "오늘(1/12) 휴무 민주·대원·호년·나현·준호·규현 · 용준 COO · 메모 COO회의 | "
            "내일(1/13) 휴무 현석·석현·동희·은찬·준혁 · 종원 대전")
        self.assertIn("메모 매장회식 · 하이스터 브랜드 담당자 방문(본사 브랜드)",
                      sm.dinner_schedule_text(self.days, kst_timestamp(2026, 12, 22, 9)))

    def test_missing_date_is_silently_omitted_and_never_invented(self):
        # 2027-01-31 은 오늘만 있고 2/1 은 페이지에 없다 → 내일은 통째로 생략.
        self.assertEqual(sm.dinner_schedule_text(self.days, kst_timestamp(2027, 1, 31, 9)),
                         "오늘(1/31) 휴무 가빈·대원·승연·종형·지은·은찬")
        # 페이지 범위 밖(2027-02-01)·직전 모두 빈 문자열, 11/30 은 "내일(12/1)" 만 표시.
        self.assertEqual(sm.dinner_schedule_text(self.days, kst_timestamp(2027, 2, 1, 9)), "")
        self.assertEqual(sm.dinner_schedule_text(self.days, kst_timestamp(2026, 11, 29, 9)), "")
        self.assertTrue(sm.dinner_schedule_text(self.days, kst_timestamp(2026, 11, 30, 9)).startswith(
            "내일(12/1) 휴무 춘옥·현석·은찬·동희·용준 · 도용 결혼연차 · 호년 조퇴"))
        self.assertEqual(sm.dinner_schedule_text({}, kst_timestamp(2027, 1, 1, 9)), "")
        self.assertEqual(sm.dinner_schedule_text(None, kst_timestamp(2027, 1, 1, 9)), "")

    def test_day_without_off_or_memo_is_explicit_all_working(self):
        days = sm.parse_dinner_schedule('var DEFAULT_SCHEDULE = {\n  "2027-01-01": d("", "", "")\n};')
        self.assertEqual(sm.dinner_schedule_text(days, kst_timestamp(2027, 1, 1, 9)),
                         "오늘(1/1) 전원 출근")

    def test_missing_block_garbage_or_non_text_returns_empty_without_raising(self):
        for raw in (None, 123, [], b"", "", "<html>no schedule</html>",
                    "var DEFAULT_SCHEDULE = {", "DEFAULT_SCHEDULE = { };"):
            self.assertEqual(sm.parse_dinner_schedule(raw), {}, repr(raw))

    def test_broken_entries_are_skipped_and_valid_ones_kept(self):
        html = ("var DEFAULT_SCHEDULE = {\n"
                '  "2027-01-01": d("가나:휴무,콜론없음,다라:휴무,가나:반차,:빈이름,빈사유:", "빈: ", "메모"),\n'
                '  "2027-01-02": d(unquoted, "", ""),\n'
                '  "2027-01-03": d("사마:반차", "사마:조퇴,아자:7:30", ""),\n'
                '  "not-a-date": d("누군가:휴무", "", "")\n};\n')
        days = sm.parse_dinner_schedule(html)
        self.assertEqual(set(days), {"2027-01-01", "2027-01-03"})
        self.assertEqual(days["2027-01-01"]["off"], [("가나", "휴무"), ("다라", "휴무")])
        self.assertEqual(days["2027-01-01"]["memo"], "메모")
        # 쉬는 사람은 사이트(computeDay)와 같게 early 에서 빠진다. "7:30" 은 조기출근.
        self.assertEqual(days["2027-01-03"]["early"], [("아자", "7:30")])
        self.assertEqual(sm.dinner_schedule_text(days, kst_timestamp(2027, 1, 3, 9)),
                         "오늘(1/3) 사마 반차 · 아자 조기출근")

    def test_control_chars_and_separator_or_tag_injection_are_stripped(self):
        html = ('var DEFAULT_SCHEDULE = {\n'
                '  "2027-01-01": d("가나\x00:휴무,다\n라:휴무,마|바:휴무,사·아:휴무", "", '
                '"메모\x7f\t정리<script>x</script>"),\n};\n')
        days = sm.parse_dinner_schedule(html)
        self.assertEqual([name for name, _ in days["2027-01-01"]["off"]],
                         ["가나", "다 라", "마 바", "사 아"])
        text = sm.dinner_schedule_text(days, kst_timestamp(2027, 1, 1, 9))
        self.assertEqual(text, "오늘(1/1) 휴무 가나·다 라·마 바·사 아 · 메모 메모 정리 x")
        self.assertIsNone(_WORKER_CONTROL_RE.search(text))
        self.assertNotIn("<", text)
        self.assertEqual(text.count("|"), 0)

    def test_oversized_page_is_capped_and_long_names_truncated(self):
        many = ",".join(f"이름{i}:휴무" for i in range(80))
        base = datetime(2027, 1, 1)
        lines = [f'  "{(base + timedelta(days=i)).strftime("%Y-%m-%d")}": d("{many}", "", "")'
                 for i in range(sm.MAX_DINNER_DAYS + 20)]
        days = sm.parse_dinner_schedule("var DEFAULT_SCHEDULE = {\n" + ",\n".join(lines) + "\n};")
        self.assertEqual(len(days), sm.MAX_DINNER_DAYS)
        first = days["2027-01-01"]["off"]
        self.assertEqual(len(first), sm.MAX_DINNER_ENTRIES_PER_DAY)
        self.assertTrue(all(len(name) <= sm.DINNER_NAME_MAX_CHARS for name, _ in first))
        long_days = sm.parse_dinner_schedule(
            'var DEFAULT_SCHEDULE = {\n  "2027-01-01": d("' + "가" * 50 + ':휴무", "", "' + "메" * 200 + '")\n};')
        self.assertEqual([name[:5] for name, _ in long_days["2027-01-01"]["off"]], ["가가가가가"])
        self.assertTrue(all(len(name) <= sm.DINNER_NAME_MAX_CHARS
                            for name, _ in long_days["2027-01-01"]["off"]))
        self.assertEqual(len(long_days["2027-01-01"]["memo"]), sm.DINNER_MEMO_MAX_CHARS)

    def test_real_snapshot_text_is_worker_safe_for_every_day(self):
        base = datetime(2026, 12, 1)
        for offset in range(62):
            now_ts = kst_timestamp(2027 if offset >= 31 else 2026,
                                   12 if offset < 31 else 1,
                                   (base + timedelta(days=offset)).day, 10)
            text = sm.dinner_schedule_text(self.days, now_ts)
            self.assertTrue(text, offset)
            self.assertLessEqual(len(text), sm.DEFAULT_MAX_TICKER_CHARS, text)
            assert_worker_ticker_text(self, text, max_chars=400)


class DinnerScheduleTickerTests(unittest.TestCase):
    """모듈(check/push) 에서 `/dinner/` 페이지를 실제 HTML 스냅샷으로 읽어 ticker.schedule 에 채운다."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.logs = []
        self.env = {"RELAY_TOKEN": TOKEN, "LLM_API_KEY": "sk-SUPERSECRET0123456789"}
        self.clock = {"t": kst_timestamp(2027, 1, 1, 10)}

    def resolver(self, host, port):
        return ["93.184.216.34"]

    def make_module(self, handler, resolver=None):
        return sm.StatusMetricsModule(
            self.env, base_dir=self.base,
            battery_reader=lambda: {"percent": 77, "status": "DISCHARGING", "temperature": 30.2},
            rss_fn=lambda: 40.0, disk_usage_fn=lambda _p: DiskUsage(2048 * 1024 * 1024),
            now_fn=lambda: self.clock["t"], log=self.logs.append,
            transport=RecordingTransport(handler),
            resolver=self.resolver if resolver is None else resolver,
        )

    def dinner_handler(self, html_body=None, dinner_error=None, dinner_status=200):
        def handler(method, url, headers, body, timeout):
            if url.endswith("/metrics"):
                return HttpResponse(200, None, {"ok": True})
            if url == DINNER_URL:
                if dinner_error is not None:
                    raise dinner_error
                return HttpResponse(dinner_status, {"content-type": "text/html; charset=utf-8"},
                                    dinner_html() if html_body is None else html_body)
            raise AssertionError(f"unexpected url: {url}")
        return handler

    def base_config(self, **overrides):
        cfg = {"enabled": True, "relay_url": RELAY_URL, "news": {"enabled": False}}
        cfg.update(overrides)
        return cfg

    def dinner_requests(self, module):
        return [r for r in module.transport.requests if r["url"] == DINNER_URL]

    def metrics_body(self, module):
        reqs = [r for r in module.transport.requests if r["url"] == RELAY_URL + "/metrics"]
        self.assertEqual(len(reqs), 1)
        return json.loads(reqs[0]["body"].decode("utf-8"))

    def test_dinner_page_fills_every_empty_slot_schedule_as_one_worker_safe_line(self):
        module = self.make_module(self.dinner_handler())
        alerts, state = module.check(self.base_config(), {})
        self.assertEqual(alerts, [])
        self.assertIs(state["last_push_ok"], True)
        self.assertEqual(len(module.transport.requests), 2)
        dinner_req, metrics_req = module.transport.requests
        self.assertEqual(dinner_req["method"], "GET")
        self.assertEqual(dinner_req["url"], DINNER_URL)
        self.assertEqual(dinner_req["timeout"], 5.0)
        self.assertEqual(metrics_req["method"], "POST")
        body = self.metrics_body(module)
        for slot in sm.SLOTS:
            schedule = body["ticker"][slot]["schedule"]
            self.assertEqual(schedule, DINNER_JAN1_TEXT, slot)
            self.assertNotIn("\n", schedule)
            self.assertLessEqual(len(schedule), sm.DEFAULT_MAX_TICKER_CHARS)
            assert_worker_ticker_text(self, schedule, max_chars=400)
        self.assertEqual(body["ticker"]["morning"]["title"], "아침")
        self.assertEqual(body["ticker"]["day"]["news"], "")

    def test_manual_ticker_schedule_file_and_inline_still_win(self):
        # 1) ticker.json 이 4슬롯 schedule 을 모두 채우면 /dinner/ 를 아예 부르지 않는다.
        example = json.loads((HERE / "ticker.example.json").read_text(encoding="utf-8"))
        (self.base / "ticker.json").write_text(json.dumps(example, ensure_ascii=False), encoding="utf-8")
        module = self.make_module(self.dinner_handler())
        payload = module.build_payload_now(self.base_config(ticker_file="ticker.json"))
        self.assertEqual(self.dinner_requests(module), [])
        for slot in sm.SLOTS:
            self.assertEqual(payload["ticker"][slot]["schedule"], example[slot]["schedule"])

        # 2) schedule_file 이 있으면 그 값이 이기고 /dinner/ 는 부르지 않는다.
        (self.base / "schedule.json").write_text(json.dumps({
            "today": "오늘 휴무: 가나다", "tomorrow": "내일 휴무: 라마바",
        }, ensure_ascii=False), encoding="utf-8")
        (self.base / "partial.json").write_text(json.dumps({
            "morning": {"schedule": "수동 일정"},
        }, ensure_ascii=False), encoding="utf-8")
        module2 = self.make_module(self.dinner_handler())
        payload2 = module2.build_payload_now(self.base_config(ticker_file="partial.json",
                                                             schedule_file="schedule.json"))
        self.assertEqual(self.dinner_requests(module2), [])
        self.assertEqual(payload2["ticker"]["morning"]["schedule"], "수동 일정")
        for slot in ("day", "evening", "night"):
            self.assertEqual(payload2["ticker"][slot]["schedule"],
                             "오늘 휴무: 가나다 · 내일 휴무: 라마바", slot)

        # 3) 인라인 수동 슬롯만 남기고 나머지 빈 슬롯은 /dinner/ 로 채운다.
        module3 = self.make_module(self.dinner_handler())
        payload3 = module3.build_payload_now(self.base_config(
            ticker={"morning": {"schedule": "인라인 수동"}}))
        self.assertEqual(len(self.dinner_requests(module3)), 1)
        self.assertEqual(payload3["ticker"]["morning"]["schedule"], "인라인 수동")
        for slot in ("day", "evening", "night"):
            self.assertEqual(payload3["ticker"][slot]["schedule"], DINNER_JAN1_TEXT, slot)

    def test_six_hour_ttl_cache_reuses_page_and_refetches_after_ttl(self):
        module = self.make_module(self.dinner_handler())
        cfg = self.base_config()
        first = module.build_payload_now(cfg)
        self.assertEqual(first["ticker"]["day"]["schedule"], DINNER_JAN1_TEXT)
        self.assertEqual(len(self.dinner_requests(module)), 1)
        self.clock["t"] += 900  # 15분 뒤 push — 캐시 재사용
        module.build_payload_now(cfg)
        self.assertEqual(len(self.dinner_requests(module)), 1)
        self.clock["t"] = kst_timestamp(2027, 1, 1, 10) + 21599
        module.build_payload_now(cfg)
        self.assertEqual(len(self.dinner_requests(module)), 1)
        self.clock["t"] = kst_timestamp(2027, 1, 1, 10) + 21600  # 6시간 TTL 경과 — 재조회
        module.build_payload_now(cfg)
        self.assertEqual(len(self.dinner_requests(module)), 2)

    def test_cached_day_map_reselects_today_and_tomorrow_after_midnight(self):
        module = self.make_module(self.dinner_handler())
        cfg = self.base_config()
        self.clock["t"] = kst_timestamp(2027, 1, 1, 23, 0)
        payload = module.build_payload_now(cfg)
        self.assertEqual(payload["ticker"]["night"]["schedule"], DINNER_JAN1_TEXT)
        self.assertEqual(len(self.dinner_requests(module)), 1)
        # 자정이 지나도 6시간 TTL 안이면 재요청 없이 캐시된 날짜 map 에서 오늘/내일을 다시 고른다.
        self.clock["t"] = kst_timestamp(2027, 1, 2, 0, 30)
        payload2 = module.build_payload_now(cfg)
        self.assertEqual(len(self.dinner_requests(module)), 1)
        self.assertTrue(payload2["ticker"]["morning"]["schedule"].startswith(
            "오늘(1/2) 휴무 현석·호년·민주·춘옥·동희·종원 | 내일(1/3) 휴무 춘옥·준호·민균·종형·나현·준섭"))

    def test_fetch_failures_keep_schedule_empty_cache_failure_and_push_still_ok(self):
        oversized = b"<html>" + b"x" * (sm.DEFAULT_DINNER_MAX_BYTES + 10) + b"</html>"
        cases = [
            ("timeout", self.dinner_handler(dinner_error=TimeoutError("slow dinner"))),
            ("http503", self.dinner_handler(dinner_status=503)),
            ("garbage", self.dinner_handler(html_body=b"<html>not a schedule</html>")),
            ("oversized", self.dinner_handler(html_body=oversized)),
        ]
        for label, handler in cases:
            self.logs.clear()
            module = self.make_module(handler)
            cfg = self.base_config()
            alerts, state = module.check(cfg, {})
            self.assertEqual(alerts, [], label)
            self.assertIs(state["last_push_ok"], True, label)
            body = self.metrics_body(module)
            for slot in sm.SLOTS:
                self.assertEqual(body["ticker"][slot]["schedule"], "", (label, slot))
            self.assertEqual(len(self.dinner_requests(module)), 1, label)
            # 실패 결과도 TTL(6시간) 동안 캐시 — 다음 push 에서 다시 두드리지 않는다.
            self.clock["t"] += 900
            module.build_payload_now(cfg)
            self.assertEqual(len(self.dinner_requests(module)), 1, label)
            self.clock["t"] = kst_timestamp(2027, 1, 1, 10)
            self.assertTrue(any("dinner" in line for line in self.logs), label)

    def test_private_ip_resolution_or_redirect_is_blocked_before_transport(self):
        module = self.make_module(self.dinner_handler(), resolver=lambda host, port: ["10.0.0.5"])
        payload = module.build_payload_now(self.base_config())
        self.assertEqual(self.dinner_requests(module), [])
        for slot in sm.SLOTS:
            self.assertEqual(payload["ticker"][slot]["schedule"], "")
        self.assertTrue(any("dinner" in line for line in self.logs))

        # 허용 호스트 밖으로의 리다이렉트도 따라가지 않는다.
        def redirect_handler(method, url, headers, body, timeout):
            if url == DINNER_URL:
                return HttpResponse(302, {"location": "https://evil.example/dinner/"}, b"")
            raise AssertionError(f"unexpected url: {url}")

        module2 = self.make_module(redirect_handler)
        payload2 = module2.build_payload_now(self.base_config())
        self.assertEqual(len(module2.transport.requests), 1)
        self.assertEqual(payload2["ticker"]["day"]["schedule"], "")

        # 설정 단계에서도 허용 외 호스트·http 는 거부한다.
        with self.assertRaises(sm.ModuleConfigError):
            sm.load_module_config({"dinner_schedule": {"url": "https://evil.example/dinner/"}})
        with self.assertRaises(sm.ModuleConfigError):
            sm.load_module_config({"dinner_schedule": {"url": "http://narcionv-dev.github.io/kkabi-office/dinner/"}})

    def test_disabled_or_blank_url_skips_fetch(self):
        for dinner in ({"enabled": False}, {"enabled": True, "url": ""}):
            module = self.make_module(self.dinner_handler())
            payload = module.build_payload_now(self.base_config(dinner_schedule=dinner))
            self.assertEqual(self.dinner_requests(module), [], dinner)
            for slot in sm.SLOTS:
                self.assertEqual(payload["ticker"][slot]["schedule"], "", dinner)
        self.assertEqual(sm.fetch_dinner_page({"enabled": False}), "")
        self.assertEqual(sm.fetch_dinner_page({"enabled": True, "url": ""}), "")
        self.assertEqual(sm.fetch_dinner_page(None), "")

    def test_dinner_memo_and_names_are_masked_before_push(self):
        jwt = ("eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0."
               "SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c")
        html = ('var DEFAULT_SCHEDULE = {\n'
                '  "2027-01-01": d("가나:휴무,다라:ghp_ABCDEFGHIJKLMNOPQRSTUVWX", "", '
                f'"Bearer {TOKEN} 회식 xoxb-1234567890-abcdefghij"),\n'
                f'  "2027-01-02": d("사마:휴무", "{jwt}:반차", "sk-ABCDEFGHIJKLMNOPQRSTUVWX")\n'
                '};\n')
        module = self.make_module(self.dinner_handler(html_body=html.encode("utf-8")))
        alerts, state = module.check(self.base_config(), {})
        self.assertIs(state["last_push_ok"], True)
        body_text = json.dumps(self.metrics_body(module), ensure_ascii=False)
        for secret in (TOKEN, "ghp_ABCDEFGHIJKLMNOPQRSTUVWX", "xoxb-1234567890-abcdefghij",
                       jwt, "sk-ABCDEFGHIJKLMNOPQRSTUVWX"):
            self.assertNotIn(secret, body_text)
        self.assertIn("***", body_text)
        for slot in sm.SLOTS:
            assert_worker_ticker_text(self, self.metrics_body(module)["ticker"][slot]["schedule"])

    def test_dinner_output_matches_worker_metrics_ts_rules(self):
        worker_src = HERE.parent.parent / "worker" / "src" / "metrics.ts"
        if not worker_src.exists():
            self.skipTest("worker/src/metrics.ts not present")
        source = worker_src.read_text(encoding="utf-8")
        limit_match = sm.re.search(r"MAX_TICKER_FIELD_CHARS\s*=\s*(\d+)", source)
        self.assertIsNotNone(limit_match)
        worker_limit = int(limit_match.group(1))
        self.assertEqual(worker_limit, 400)
        control_match = sm.re.search(r"CONTROL_CHAR_PATTERN\s*=\s*/(.+?)/;", source)
        self.assertIsNotNone(control_match)
        control = sm.re.compile(control_match.group(1))
        # Worker 는 \n(0x0a) 도 제어문자로 거부한다 → schedule 은 반드시 한 줄이어야 한다(교차 확인).
        self.assertTrue(control.search("\n"))
        self.assertIsNone(control.search(DINNER_JAN1_TEXT))
        self.assertLessEqual(sm._utf16_units(DINNER_JAN1_TEXT), worker_limit)

        module = self.make_module(self.dinner_handler())
        module.check(self.base_config(), {})
        body_bytes = [r for r in module.transport.requests
                      if r["url"] == RELAY_URL + "/metrics"][0]["body"]
        self.assertLessEqual(len(body_bytes), sm.MAX_PAYLOAD_BYTES)
        body = json.loads(body_bytes.decode("utf-8"))
        for slot in sm.SLOTS:
            for field in sm.TICKER_FIELDS:
                text = body["ticker"][slot][field]
                self.assertIsInstance(text, str)
                self.assertLessEqual(sm._utf16_units(text), worker_limit)
                self.assertIsNone(control.search(text), (slot, field))
                self.assertIsNone(_WORKER_LONE_SURROGATE_RE.search(text), (slot, field))
                for pattern in _WORKER_SECRET_RES:
                    self.assertIsNone(pattern.search(text), (slot, field, pattern.pattern))

    def test_apply_auto_ticker_dinner_fetcher_priority_and_exception_safety(self):
        calls = []

        def fetcher(dinner_cfg, now_ts):
            calls.append((dinner_cfg.get("url"), now_ts))
            return "오늘(1/1) 휴무 가나"

        cfg = sm.load_module_config({})
        out = sm.apply_auto_ticker({}, cfg, base_dir=self.base, now_ts=NOW, dinner_fetcher=fetcher)
        for slot in sm.SLOTS:
            self.assertEqual(out[slot]["schedule"], "오늘(1/1) 휴무 가나")
        self.assertEqual(calls, [(DINNER_URL, NOW)])

        calls.clear()
        manual = {slot: {"schedule": "수동"} for slot in sm.SLOTS}
        out2 = sm.apply_auto_ticker(manual, cfg, base_dir=self.base, now_ts=NOW, dinner_fetcher=fetcher)
        self.assertEqual(calls, [])
        self.assertEqual(out2["day"]["schedule"], "수동")

        def boom(dinner_cfg, now_ts):
            raise RuntimeError("boom")

        logs = []
        out3 = sm.apply_auto_ticker({}, cfg, base_dir=self.base, now_ts=NOW,
                                    dinner_fetcher=boom, log=logs.append)
        self.assertEqual(out3["day"].get("schedule", ""), "")
        self.assertTrue(any("dinner" in line for line in logs))

        # dinner_schedule.enabled=false 면 fetcher 를 아예 부르지 않는다.
        calls.clear()
        cfg_off = sm.load_module_config({"dinner_schedule": {"enabled": False}})
        out4 = sm.apply_auto_ticker({}, cfg_off, base_dir=self.base, now_ts=NOW, dinner_fetcher=fetcher)
        self.assertEqual(calls, [])
        self.assertEqual(out4["day"].get("schedule", ""), "")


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
            # 기존 push 계약 테스트는 RSS·저녁식사 자동 채움을 끄고 ticker.json 만 검증한다.
            "news": {"enabled": False},
            "dinner_schedule": {"enabled": False},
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
        _, state = module.check({"enabled": True, "relay_url": RELAY_URL, "news": {"enabled": False},
                                 "dinner_schedule": {"enabled": False}}, {})
        self.assertTrue(state["last_push_ok"])
        self.assertEqual(transport.requests[0]["url"], RELAY_URL + "/metrics")

    def test_worker_base_url_trailing_slash_and_spaces_normalize_and_push(self):
        transport = RecordingTransport()
        module = self.build({"WORKER_BASE_URL": "  https://worker-base.example.workers.dev/  ",
                             "RELAY_TOKEN": TOKEN}, transport)
        _, state = module.check({"enabled": True, "news": {"enabled": False},
                                 "dinner_schedule": {"enabled": False}}, {})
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
            alerts, state = module.check({"enabled": True, "news": {"enabled": False},
                                         "dinner_schedule": {"enabled": False}}, {})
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
        module.check({"enabled": True, "news": {"enabled": False},
                      "dinner_schedule": {"enabled": False}}, {})
        self.assertEqual(transport.requests[0]["headers"]["Authorization"], f"Bearer {TOKEN}")

        transport2 = RecordingTransport()
        module2 = self.build({"WORKER_BASE_URL": "https://worker-base.example.workers.dev",
                              "KKABI_REMOTE_RELAY_TOKEN": "kkabi-alias-token-0123456789"}, transport2)
        _, state2 = module2.check({"enabled": True, "news": {"enabled": False},
                                   "dinner_schedule": {"enabled": False}}, {})
        self.assertTrue(state2["last_push_ok"])
        self.assertEqual(transport2.requests[0]["headers"]["Authorization"],
                         "Bearer kkabi-alias-token-0123456789")

        # 다른 서비스 토큰(GitHub·Telegram·LLM·Worker 서명 secret)은 절대 relay 토큰으로 쓰지 않는다.
        for key in ("GITHUB_TOKEN", "TELEGRAM_BOT_TOKEN", "LLM_API_KEY",
                    "WORKER_TRIGGER_SECRET", "OPENROUTER_API_KEY"):
            transport3 = RecordingTransport()
            module3 = self.build({"WORKER_BASE_URL": "https://worker-base.example.workers.dev", key: TOKEN}, transport3)
            # 선택 GitHub 모듈(news_status·gh_status)은 끔 — 이 테스트는 relay 토큰 선택만 본다.
            _, state3 = module3.check({"enabled": True, "news": {"enabled": False},
                                       "dinner_schedule": {"enabled": False},
                                       "news_status": {"enabled": False},
                                       "gh_status": {"enabled": False}}, {})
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
        module3.check({"enabled": True, "news": {"enabled": False},
                       "dinner_schedule": {"enabled": False}}, {})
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
        config = self.write_config({"enabled": True, "interval_seconds": 900, "news": {"enabled": False},
                                    "dinner_schedule": {"enabled": False}})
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
        config = self.write_config({"enabled": True, "interval_seconds": 900, "relay_url": RELAY_URL,
                                    "news": {"enabled": False}, "dinner_schedule": {"enabled": False}})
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


# --------------------------------------------------------------------------- 선택 모듈: news_status · gh_status


TODAY = "2027-01-15"  # NOW(KST) = 2027-01-15T17:00:00+09:00
GH_TOKEN = "gh-token-for-test-0123456789"


def contents_json(html_text: str) -> dict:
    return {
        "type": "file",
        "encoding": "base64",
        "content": base64.b64encode(html_text.encode("utf-8")).decode("ascii"),
    }


def published_html(issue_no: int) -> str:
    return (f'<!DOCTYPE html><html><head><meta name="issue-number" content="{issue_no}">'
            f'</head><body><h1>주니어 오늘 신문 제{issue_no}호</h1></body></html>')


class OptionalConfigTests(unittest.TestCase):
    def test_defaults_for_optional_modules(self):
        cfg = sm.load_module_config({})
        self.assertEqual(cfg["news_status"], {
            "enabled": True, "output_repo": "", "repo_dir": "",
            "timeout_seconds": 5, "cache_ttl_seconds": 900, "max_bytes": 262144,
        })
        self.assertEqual(cfg["gh_status"], {
            "enabled": True, "repos": [], "max_repos": 5,
            "timeout_seconds": 5, "cache_ttl_seconds": 900, "max_bytes": 262144,
        })

    def test_invalid_optional_config_rejected(self):
        bad_cases = [
            {"news_status": []},
            {"news_status": {"enabled": "yes"}},
            {"news_status": {"output_repo": "not-a-repo"}},
            {"news_status": {"output_repo": 123}},
            {"news_status": {"repo_dir": 123}},
            {"news_status": {"repo_dir": "bad\npath"}},
            {"news_status": {"timeout_seconds": 0}},
            {"news_status": {"timeout_seconds": 31}},
            {"news_status": {"cache_ttl_seconds": -1}},
            {"news_status": {"max_bytes": 100}},
            {"gh_status": []},
            {"gh_status": {"enabled": 1}},
            {"gh_status": {"repos": "a/b"}},
            {"gh_status": {"repos": ["not-a-repo"]}},
            {"gh_status": {"repos": ["a/b"] * 21}},
            {"gh_status": {"max_repos": 0}},
            {"gh_status": {"max_repos": 21}},
            {"gh_status": {"timeout_seconds": 0}},
            {"gh_status": {"max_bytes": 100}},
        ]
        for bad in bad_cases:
            with self.assertRaises(sm.ModuleConfigError, msg=str(bad)):
                sm.load_module_config(bad)

    def test_optional_config_merges_partial_and_drops_unknown_keys(self):
        cfg = sm.load_module_config({
            "news_status": {"enabled": False, "unknown": 1},
            "gh_status": {"repos": ["a/b", "a/b", "c/d"], "max_repos": 1},
        })
        self.assertIs(cfg["news_status"]["enabled"], False)
        self.assertNotIn("unknown", cfg["news_status"])
        self.assertEqual(cfg["news_status"]["timeout_seconds"], 5)
        self.assertEqual(cfg["gh_status"]["repos"], ["a/b", "c/d"])
        self.assertEqual(cfg["gh_status"]["max_repos"], 1)


class NewsStatusUnitTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.logs = []
        self.cfg = sm.load_module_config({})["news_status"]
        self.cfg["output_repo"] = "narcionv-dev/junior-news-web"

    def collect(self, **kwargs):
        params = dict(now_ts=NOW, news_cfg=self.cfg, base_dir=self.base, log=self.logs.append)
        params.update(kwargs)
        return sm.collect_news_status(**params)

    def test_helper_validation_and_clamping(self):
        self.assertEqual(sm.build_news_status(TODAY, 366, "published", None),
                         {"date": TODAY, "issue": 366, "state": "published", "pr": None})
        self.assertEqual(sm.build_news_status("2027-02-30", -1, "weird", 0),
                         {"date": None, "issue": None, "state": "unknown", "pr": None})
        self.assertEqual(sm.build_news_status(TODAY, 100000, "pr_open", 1000000)["issue"], None)
        self.assertEqual(sm.build_news_status(TODAY, True, "pr_open", True)["pr"], None)
        self.assertTrue(sm.is_valid_date_key("2027-01-15"))
        self.assertFalse(sm.is_valid_date_key("2027-02-30"))
        self.assertFalse(sm.is_valid_date_key("2027-1-5"))
        self.assertEqual(sm.parse_pr_number_from_url("https://github.com/o/r/pull/104"), 104)
        self.assertEqual(sm.parse_pr_number_from_url("https://github.com/o/r/issues/1"), None)
        self.assertEqual(sm.parse_pr_number_from_url(None), None)
        self.assertEqual(sm._issue_number_from_html(published_html(366)), 366)
        self.assertIsNone(sm._issue_number_from_html("<html></html>"))
        self.assertEqual(sm.build_gh_status(-1, 5, 1001, True),
                         {"open_prs": None, "ci_ok": 5, "ci_fail": None, "ci_pending": None})

    def test_local_published_html_is_highest_priority(self):
        issues = self.base / "site" / "issues"
        issues.mkdir(parents=True)
        (issues / f"{TODAY}.html").write_text(published_html(366), encoding="utf-8")
        self.cfg["repo_dir"] = "site"
        calls = []
        def getter(path):
            calls.append(path)
            return 404, {}
        result = self.collect(github_get=getter)
        self.assertEqual(result, {"date": TODAY, "issue": 366, "state": "published", "pr": None})
        self.assertEqual(calls, [])

    def test_local_issue_file_missing_or_empty_or_big(self):
        found, issue = sm.read_local_published_issue("site", TODAY, base_dir=self.base)
        self.assertEqual((found, issue), (False, None))
        issues = self.base / "site" / "issues"
        issues.mkdir(parents=True)
        (issues / f"{TODAY}.html").write_text("", encoding="utf-8")
        self.assertEqual(sm.read_local_published_issue("site", TODAY, base_dir=self.base), (False, None))
        (issues / f"{TODAY}.html").write_text(published_html(12), encoding="utf-8")
        self.assertEqual(sm.read_local_published_issue("site", TODAY, base_dir=self.base, max_bytes=1),
                         (True, None))
        self.assertEqual(sm.read_local_published_issue("site", "2027-02-30", base_dir=self.base),
                         (False, None))
        self.assertEqual(sm.read_local_published_issue("", TODAY, base_dir=self.base), (False, None))

    def test_local_state_today_pr_url_gives_pr_open(self):
        junior_state = {"last_issue": {"date": TODAY, "issue_no": 366, "dry_run": False,
                                      "url": "https://github.com/narcionv-dev/junior-news-web/pull/104"}}
        self.assertEqual(self.collect(junior_state=junior_state),
                         {"date": TODAY, "issue": 366, "state": "pr_open", "pr": 104})

    def test_local_state_pr_with_remote_published_html_is_published(self):
        junior_state = {"last_issue": {"date": TODAY, "issue_no": 366, "dry_run": False,
                                      "url": "https://github.com/narcionv-dev/junior-news-web/pull/104"}}
        def getter(path):
            self.assertTrue(path.endswith(f"/contents/issues/{TODAY}.html"))
            return 200, contents_json(published_html(366))
        self.assertEqual(self.collect(junior_state=junior_state, github_get=getter),
                         {"date": TODAY, "issue": 366, "state": "published", "pr": 104})

    def test_local_state_dry_run_is_draft(self):
        junior_state = {"last_issue": {"date": TODAY, "issue_no": 366, "dry_run": True, "url": None}}
        self.assertEqual(self.collect(junior_state=junior_state),
                         {"date": TODAY, "issue": 366, "state": "draft", "pr": None})

    def test_old_state_without_token_is_pending(self):
        junior_state = {"last_issue": {"date": "2027-01-14", "issue_no": 365, "dry_run": False, "url": None}}
        self.assertEqual(self.collect(junior_state=junior_state),
                         {"date": TODAY, "issue": None, "state": "pending", "pr": None})

    def test_old_state_remote_open_pr_for_today(self):
        junior_state = {"last_issue": {"date": "2027-01-14", "issue_no": 365}}
        def getter(path):
            if "/contents/issues/" in path:
                return 404, {"message": "Not Found"}
            return 200, [{"number": 105, "title": f"feat: 주니어 오늘 신문 {TODAY} 제367호 발행",
                          "head": {"ref": f"bot/junior-news-{TODAY}"}}]
        self.assertEqual(self.collect(junior_state=junior_state, github_get=getter),
                         {"date": TODAY, "issue": 367, "state": "pr_open", "pr": 105})

    def test_old_state_remote_nothing_today_is_pending(self):
        junior_state = {"last_issue": {"date": "2027-01-14"}}
        def getter(path):
            if "/contents/issues/" in path:
                return 404, {}
            return 200, [{"number": 9, "title": "feat: 내일 신문 2027-01-14 제365호", "head": {"ref": "x"}}]
        self.assertEqual(self.collect(junior_state=junior_state, github_get=getter),
                         {"date": TODAY, "issue": None, "state": "pending", "pr": None})

    def test_no_state_remote_published_from_base64(self):
        def getter(path):
            return 200, contents_json(published_html(366))
        self.assertEqual(self.collect(github_get=getter),
                         {"date": TODAY, "issue": 366, "state": "published", "pr": None})

    def test_no_state_and_no_sources_returns_none(self):
        self.assertIsNone(self.collect())

    def test_fetch_failures_are_swallowed(self):
        def boom(path):
            raise TimeoutError("slow")
        self.assertIsNone(self.collect(github_get=boom))
        self.assertIsNone(self.collect(github_get=lambda path: (500, {"message": "err"})))
        junior_state = {"last_issue": {"date": "2027-01-14"}}
        self.assertEqual(self.collect(junior_state=junior_state, github_get=boom),
                         {"date": TODAY, "issue": None, "state": "pending", "pr": None})
        self.assertTrue(any("news_status" in line for line in self.logs))

    def test_disabled_returns_none_without_requests(self):
        self.cfg["enabled"] = False
        calls = []
        self.assertIsNone(self.collect(github_get=lambda path: calls.append(path) or (200, {})))
        self.assertEqual(calls, [])

    def test_non_pr_url_in_state_is_unknown(self):
        junior_state = {"last_issue": {"date": TODAY, "issue_no": 366,
                                      "dry_run": False, "url": "https://example.test/page"}}
        self.assertEqual(self.collect(junior_state=junior_state),
                         {"date": TODAY, "issue": 366, "state": "unknown", "pr": None})


class GhStatusUnitTests(unittest.TestCase):
    def test_resolve_gh_repos_priority_dedupe_and_cap(self):
        self.assertEqual(sm.resolve_gh_repos({"repos": ["a/b", "c/d"], "max_repos": 5}), ["a/b", "c/d"])
        self.assertEqual(sm.resolve_gh_repos({"repos": "x"}, {"mini_coder": {"allowed_repos": {"r": "z/z"}}}),
                         ["z/z"])
        modules = {"mini_coder": {"allowed_repos": {
            "a": "o/a", "b": {"repo": "o/b"}, "c": {"owner": "o", "name": "c"}}}}
        self.assertEqual(sm.resolve_gh_repos({"max_repos": 2}, modules), ["o/a", "o/b"])
        watcher = {"github_watcher": {"repos": ["o/w1", {"owner": "o", "name": "w2"}, "bad repo"]}}
        self.assertEqual(sm.resolve_gh_repos({}, watcher), ["o/w1", "o/w2"])
        self.assertEqual(sm.resolve_gh_repos({}, {}), list(sm.DEFAULT_GH_REPOS))
        self.assertEqual(sm.resolve_gh_repos({"max_repos": 1, "repos": ["a/b", "c/d"]}), ["a/b"])

    def test_count_latest_workflow_runs_uses_latest_per_workflow(self):
        runs = [
            {"workflow_id": 1, "status": "completed", "conclusion": "success"},
            {"workflow_id": 1, "status": "completed", "conclusion": "failure"},  # 오래된 run — 무시
            {"workflow_id": 2, "status": "completed", "conclusion": "timed_out"},
            {"workflow_id": 3, "status": "in_progress", "conclusion": None},
            {"workflow_id": 4, "status": "completed", "conclusion": "cancelled"},
            {"workflow_id": 5, "status": "completed", "conclusion": "startup_failure"},
            "garbage",
        ]
        self.assertEqual(sm.count_latest_workflow_runs(runs),
                         {"ci_ok": 1, "ci_fail": 2, "ci_pending": 2})
        self.assertEqual(sm.count_latest_workflow_runs(None),
                         {"ci_ok": 0, "ci_fail": 0, "ci_pending": 0})

    def real_getter(self, responses):
        calls = []
        def getter(path):
            calls.append(path)
            for suffix, value in responses.items():
                if path.endswith(suffix):
                    if isinstance(value, Exception):
                        raise value
                    return value
            raise AssertionError(f"unexpected path: {path}")
        return getter, calls

    def test_collect_gh_status_sums_repos_and_ci(self):
        responses = {
            "o/a/pulls?state=open&per_page=50": (200, [{"number": 1}, {"number": 2}]),
            "o/a/actions/runs?per_page=20": (200, {"workflow_runs": [
                {"workflow_id": 1, "status": "completed", "conclusion": "success"},
                {"workflow_id": 2, "status": "completed", "conclusion": "failure"}]}),
            "o/b/pulls?state=open&per_page=50": (200, []),
            "o/b/actions/runs?per_page=20": (200, {"workflow_runs": [
                {"workflow_id": 1, "status": "completed", "conclusion": "success"},
                {"workflow_id": 3, "status": "in_progress", "conclusion": None}]}),
        }
        getter, calls = self.real_getter(responses)
        result = sm.collect_gh_status(gh_cfg={"max_repos": 5}, repos=["o/a", "o/b"], github_get=getter)
        self.assertEqual(result, {"open_prs": 2, "ci_ok": 2, "ci_fail": 1, "ci_pending": 1})
        self.assertEqual(len(calls), 4)

    def test_collect_gh_status_skips_failed_repo_and_returns_none_if_all_fail(self):
        responses = {
            "o/a/pulls?state=open&per_page=50": TimeoutError("slow"),
            "o/a/actions/runs?per_page=20": (500, {"message": "err"}),
            "o/b/pulls?state=open&per_page=50": (200, [{"number": 1}]),
            "o/b/actions/runs?per_page=20": (200, {"workflow_runs": [
                {"workflow_id": 1, "status": "completed", "conclusion": "success"}]}),
        }
        getter, _ = self.real_getter(responses)
        logs = []
        result = sm.collect_gh_status(gh_cfg={}, repos=["o/a", "o/b"], github_get=getter, log=logs.append)
        self.assertEqual(result, {"open_prs": 1, "ci_ok": 1, "ci_fail": 0, "ci_pending": 0})
        self.assertTrue(any("gh_status" in line for line in logs))

        all_bad = {
            "o/a/pulls?state=open&per_page=50": (500, None),
            "o/a/actions/runs?per_page=20": (500, None),
        }
        getter2, _ = self.real_getter(all_bad)
        self.assertIsNone(sm.collect_gh_status(gh_cfg={}, repos=["o/a"], github_get=getter2))
        self.assertIsNone(sm.collect_gh_status(gh_cfg={}, repos=[], github_get=getter2))
        self.assertIsNone(sm.collect_gh_status(gh_cfg={}, repos=["o/a"], github_get=None))

    def test_collect_gh_status_pulls_failed_but_runs_ok_sets_open_prs_null(self):
        responses = {
            "o/a/pulls?state=open&per_page=50": (500, None),
            "o/a/actions/runs?per_page=20": (200, {"workflow_runs": [
                {"workflow_id": 1, "status": "completed", "conclusion": "success"}]}),
        }
        getter, _ = self.real_getter(responses)
        result = sm.collect_gh_status(gh_cfg={}, repos=["o/a"], github_get=getter)
        self.assertEqual(result, {"open_prs": None, "ci_ok": 1, "ci_fail": 0, "ci_pending": 0})


class OptionalModulesIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.logs = []
        self.clock = {"t": kst_timestamp(2027, 1, 15, 10)}  # 2027-01-15 10:00 KST
        self.env = {"RELAY_TOKEN": TOKEN, "GITHUB_TOKEN": GH_TOKEN}
        self.worker_config = {"modules": {
            "github_watcher": {"repos": ["narcionv-dev/kkabi-remote-web", "narcionv-dev/junior-news-web"]},
            "junior_news": {"output_repo": "narcionv-dev/junior-news-web", "html_repo_dir": ""},
        }}
        self.junior_state = {"last_issue": {
            "date": TODAY, "issue_no": 366, "dry_run": False,
            "url": "https://github.com/narcionv-dev/junior-news-web/pull/104"}}

    def resolver(self, host, port):
        return ["140.82.112.6"]

    def gh_handler(self, fail_github=False):
        def handler(method, url, headers, body, timeout):
            if url == RELAY_URL + "/metrics":
                return HttpResponse(200, None, {"ok": True})
            if not url.startswith("https://api.github.com/"):
                raise AssertionError(f"unexpected url: {url}")
            if fail_github:
                raise TimeoutError("slow github")
            if "/junior-news-web/contents/issues/" in url:
                return HttpResponse(404, None, {"message": "Not Found"})
            if "/junior-news-web/pulls" in url:
                return HttpResponse(200, None, [{"number": 104, "title": f"feat: 주니어 오늘 신문 {TODAY} 제366호 발행",
                                                 "head": {"ref": f"bot/junior-news-{TODAY}"}}])
            if "/kkabi-remote-web/pulls" in url:
                return HttpResponse(200, None, [{"number": 102}])
            if "/kkabi-remote-web/actions/runs" in url:
                return HttpResponse(200, None, {"workflow_runs": [
                    {"workflow_id": 1, "status": "completed", "conclusion": "success"},
                    {"workflow_id": 2, "status": "completed", "conclusion": "failure"},
                    {"workflow_id": 3, "status": "queued", "conclusion": None}]})
            if "/junior-news-web/actions/runs" in url:
                return HttpResponse(200, None, {"workflow_runs": [
                    {"workflow_id": 1, "status": "completed", "conclusion": "success"}]})
            raise AssertionError(f"unexpected url: {url}")
        return handler

    def make_module(self, transport, env=None, worker_config=None):
        return sm.StatusMetricsModule(
            env if env is not None else self.env, base_dir=self.base,
            config_provider=lambda: (worker_config if worker_config is not None else self.worker_config),
            modules_state_provider=lambda: {"junior_news": self.junior_state},
            battery_reader=lambda: {"percent": 80, "status": "CHARGING", "temperature": 30},
            rss_fn=lambda: 40.0, disk_usage_fn=lambda _p: DiskUsage(2048 * 1024 * 1024),
            now_fn=lambda: self.clock["t"], log=self.logs.append,
            transport=transport, resolver=self.resolver,
        )

    def module_config(self, **overrides):
        cfg = {"enabled": True, "relay_url": RELAY_URL, "news": {"enabled": False},
               "dinner_schedule": {"enabled": False}}
        cfg.update(overrides)
        return cfg

    def test_check_pushes_both_optional_modules_with_separate_tokens(self):
        transport = RecordingTransport(self.gh_handler())
        module = self.make_module(transport)
        alerts, state = module.check(self.module_config(), {})
        self.assertEqual(alerts, [])
        self.assertIs(state["last_push_ok"], True)
        gadgets = [r for r in transport.requests if r["url"].startswith("https://api.github.com/")]
        relay = [r for r in transport.requests if r["url"] == RELAY_URL + "/metrics"]
        self.assertEqual(len(relay), 1)
        self.assertEqual(relay[0]["method"], "POST")
        self.assertEqual(relay[0]["headers"]["Authorization"], f"Bearer {TOKEN}")
        # 저장소 2곳 × (pulls + runs) = 4회 + news contents 1회 = 5회
        self.assertEqual(len(gadgets), 5)
        for req in gadgets:
            self.assertEqual(req["method"], "GET")
            self.assertEqual(req["headers"]["Authorization"], f"Bearer {GH_TOKEN}")
            self.assertNotEqual(req["url"], RELAY_URL + "/metrics")
        # open_prs = kkabi-remote-web 열린 PR 1 + junior-news-web 오늘자 PR 1 = 2
        # ci_ok 2 · ci_fail 1 · ci_pending 1
        body = json.loads(relay[0]["body"].decode("utf-8"))
        self.assertEqual(body["news_status"],
                         {"date": TODAY, "issue": 366, "state": "pr_open", "pr": 104})
        self.assertEqual(body["gh_status"],
                         {"open_prs": 2, "ci_ok": 2, "ci_fail": 1, "ci_pending": 1})
        # 비밀값·토큰은 payload·로그·상태 어디에도 남지 않는다.
        self.assertNotIn(GH_TOKEN, relay[0]["body"].decode("utf-8"))
        self.assertNotIn(GH_TOKEN, json.dumps(state, ensure_ascii=False))
        self.assertFalse(any(GH_TOKEN in line for line in self.logs))
        self.assertLessEqual(len(relay[0]["body"]), sm.MAX_PAYLOAD_BYTES)

    def test_ttl_cache_avoids_repeated_github_calls(self):
        transport = RecordingTransport(self.gh_handler())
        module = self.make_module(transport)
        cfg = self.module_config()
        module.build_payload_now(cfg)
        first = len(transport.requests)
        self.assertEqual(first, 5)
        self.clock["t"] += 60
        payload2 = module.build_payload_now(cfg)
        self.assertEqual(len(transport.requests), first)  # 캐시 적중 — 추가 호출 0
        self.assertIn("gh_status", payload2)
        self.clock["t"] += 900
        module.build_payload_now(cfg)
        self.assertEqual(len(transport.requests), first * 2)

    def test_no_github_token_skips_optional_modules_without_requests(self):
        self.junior_state = {}
        transport = RecordingTransport(lambda *a: HttpResponse(200, None, {"ok": True}))
        module = self.make_module(transport, env={"RELAY_TOKEN": TOKEN})
        payload = module.build_payload_now(self.module_config())
        self.assertNotIn("news_status", payload)
        self.assertNotIn("gh_status", payload)
        self.assertEqual(list(payload), ["updated_at", "slot", "device", "worker", "queue", "flags", "ai", "ticker"])
        self.assertEqual(transport.requests, [])

    def test_offline_news_status_from_local_state_without_token(self):
        transport = RecordingTransport(lambda *a: HttpResponse(200, None, {"ok": True}))
        module = self.make_module(transport, env={"RELAY_TOKEN": TOKEN})
        payload = module.build_payload_now(self.module_config())
        self.assertEqual(payload["news_status"],
                         {"date": TODAY, "issue": 366, "state": "pr_open", "pr": 104})
        self.assertNotIn("gh_status", payload)
        self.assertEqual(transport.requests, [])

    def test_github_failures_are_fail_safe_and_push_still_succeeds(self):
        self.junior_state = {}
        transport = RecordingTransport(self.gh_handler(fail_github=True))
        module = self.make_module(transport)
        alerts, state = module.check(self.module_config(), {})
        self.assertEqual(alerts, [])
        self.assertIs(state["last_push_ok"], True)
        relay = [r for r in transport.requests if r["url"] == RELAY_URL + "/metrics"]
        self.assertEqual(len(relay), 1)
        body = json.loads(relay[0]["body"].decode("utf-8"))
        self.assertNotIn("news_status", body)
        self.assertNotIn("gh_status", body)
        self.assertTrue(any("skipped" in line for line in self.logs))

    def test_optional_modules_can_be_disabled_individually(self):
        transport = RecordingTransport(self.gh_handler())
        module = self.make_module(transport)
        payload = module.build_payload_now(self.module_config(
            news_status={"enabled": False}, gh_status={"enabled": False}))
        self.assertNotIn("news_status", payload)
        self.assertNotIn("gh_status", payload)
        self.assertEqual(transport.requests, [])

    def test_news_repo_dir_from_junior_news_config_allows_offline_published(self):
        issues = self.base / "jn" / "issues"
        issues.mkdir(parents=True)
        (issues / f"{TODAY}.html").write_text(published_html(366), encoding="utf-8")
        worker_config = {"modules": {
            "junior_news": {"output_repo": "narcionv-dev/junior-news-web", "html_repo_dir": "jn"},
        }}
        transport = RecordingTransport(self.gh_handler())
        module = self.make_module(transport, worker_config=worker_config, env={"RELAY_TOKEN": TOKEN})
        self.junior_state = {}
        payload = module.build_payload_now(self.module_config(gh_status={"enabled": False}))
        self.assertEqual(payload["news_status"],
                         {"date": TODAY, "issue": 366, "state": "published", "pr": None})
        self.assertEqual(transport.requests, [])

    def test_old_worker_400_on_optional_fields_retries_with_8_field_payload(self):
        post_bodies = []
        def handler(method, url, headers, body, timeout):
            if url == RELAY_URL + "/metrics":
                data = json.loads(body.decode("utf-8"))
                post_bodies.append(data)
                if "news_status" in data or "gh_status" in data:
                    return HttpResponse(400, None, {"ok": False, "error": "unknown field"})
                return HttpResponse(200, None, {"ok": True})
            return self.gh_handler()(method, url, headers, body, timeout)
        transport = RecordingTransport(handler)
        module = self.make_module(transport)
        alerts, state = module.check(self.module_config(), {})
        self.assertEqual(alerts, [])
        self.assertIs(state["last_push_ok"], True)
        self.assertEqual(state["last_http_status"], 200)
        self.assertEqual(len(post_bodies), 2)
        self.assertIn("news_status", post_bodies[0])
        self.assertIn("gh_status", post_bodies[0])
        self.assertEqual(list(post_bodies[1]), [
            "updated_at", "slot", "device", "worker", "queue", "flags", "ai", "ticker"])
        self.assertTrue(any("legacy" in line for line in self.logs))

    def test_worker_wiring_passes_modules_state_provider(self):
        env_path = self.base / ".env"
        env_path.write_text("", encoding="utf-8")
        os.chmod(env_path, 0o600)
        cfg = {
            "modules": {"status_metrics": {"enabled": False}},
            "commands": {"enabled": False}, "telegram_commands": {"enabled": False},
            "auto_update": {"enabled": False}, "remote_config": {"enabled": False},
        }
        path = self.base / "config.json"
        path.write_text(json.dumps(cfg), encoding="utf-8")
        config = worker_mod.load_worker_config(path)
        worker = Worker(config, {}, self.base, state_path=self.base / "state.json",
                        env_path=env_path, commands_path=self.base / "commands.json",
                        transport=RecordingTransport(), now_fn=lambda: NOW, log=self.logs.append)
        worker.state["modules"]["junior_news"] = self.junior_state
        module = worker.modules["status_metrics"]
        self.assertIsInstance(module, sm.StatusMetricsModule)
        self.assertEqual(module._junior_news_state(), self.junior_state)
        self.assertIs(callable(module._modules_state_provider), True)


if __name__ == "__main__":
    unittest.main()

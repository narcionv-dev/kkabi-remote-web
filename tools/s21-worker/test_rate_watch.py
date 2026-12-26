"""modules/rate_watch.py 테스트 — 환산 정확도 · 상/하한 알림 · dedupe · 실패 폴백 · SSRF 거부."""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Optional

import fakes
from modules.base import ModuleConfigError
from modules.rate_watch import (
    DEFAULT_ALLOW_HOSTS,
    DEFAULT_URL,
    RateDataError,
    RateWatchModule,
    compute_krw_rates,
    load_module_config,
    parse_rates_payload,
)
import worker as worker_mod
from worker import Worker

KST = timezone(timedelta(hours=9))
HERE = Path(__file__).resolve().parent
API_URL = DEFAULT_URL


def kst_ts(year: int, month: int, day: int, hour: int = 9, minute: int = 0) -> float:
    return datetime(year, month, day, hour, minute, tzinfo=KST).timestamp()


def er_payload(usd: float = 0.0008, jpy: float = 0.12, cny: float = 0.005,
               **extra_rates: Any) -> Dict[str, Any]:
    """open.er-api.com/v6/latest/KRW 실측 응답 형태 (USD=0.0008 → 1 USD=1,250 KRW)."""
    rates: Dict[str, Any] = {"USD": usd, "JPY": jpy, "CNY": cny}
    rates.update(extra_rates)
    return {
        "result": "success",
        "provider": "https://www.exchangerate-api.com",
        "documentation": "https://www.exchangerate-api.com/docs/free",
        "terms_of_use": "https://www.exchangerate-api.com/terms",
        "time_last_update_unix": 1798243351,
        "time_last_update_utc": "Sat, 26 Dec 2026 00:02:31 +0000",
        "time_next_update_unix": 1798331021,
        "time_next_update_utc": "Sun, 27 Dec 2026 00:23:41 +0000",
        "time_eol_unix": 0,
        "base_code": "KRW",
        "rates": rates,
    }


class RateWatchTests(unittest.TestCase):
    def setUp(self):
        self.clock = [kst_ts(2026, 12, 26, 9, 17)]
        self.payload: Any = er_payload()
        self.mode = {"kind": "ok"}
        self.transport = fakes.FakeTransport(self._handler)
        self.logs = []
        self.module = RateWatchModule({}, transport=self.transport,
                                      now_fn=lambda: self.clock[0],
                                      log=self.logs.append, resolver=fakes.public_resolver)

    def _handler(self, method, url, headers, body, timeout):
        kind = self.mode["kind"]
        if kind == "timeout":
            raise TimeoutError("simulated timeout")
        if kind == "http503":
            return fakes.json_response("down", status=503)
        if kind == "badjson":
            return fakes.json_response(b"{not-json", status=200)
        if kind == "redirect":
            return fakes.json_response(b"", status=302,
                                       headers={"Location": "https://evil.example.com/"})
        return fakes.json_response(self.payload, status=200)

    def cfg(self, thresholds: Optional[Dict[str, Any]] = None, **extra: Any) -> Dict[str, Any]:
        base: Dict[str, Any] = {
            "enabled": True,
            "interval_seconds": 3600,
            "thresholds": thresholds if thresholds is not None else {
                "USD": {"below": 1300, "above": 1500},
                "JPY100": {"below": 900, "above": 1000},
            },
        }
        base.update(extra)
        return base

    # ------------------------------------------------------------------ 기본

    def test_metadata_and_defaults(self):
        self.assertEqual(self.module.metadata.name, "rate_watch")
        self.assertEqual(self.module.metadata.default_interval_seconds, 3600)
        self.assertFalse(self.module.metadata.enabled_by_default)
        self.assertFalse(self.module.enabled({}, {}))
        self.assertTrue(self.module.enabled({"enabled": True}, {}))
        self.assertEqual(self.module.interval_seconds({}), 3600)
        cfg = load_module_config({})
        self.assertFalse(cfg["enabled"])
        self.assertEqual(cfg["interval_seconds"], 3600)
        self.assertEqual(cfg["url"], "https://open.er-api.com/v6/latest/KRW")
        self.assertEqual(cfg["allow_hosts"], ["open.er-api.com"])
        self.assertEqual(cfg["thresholds"]["USD"], {"below": 1350.0, "above": 1500.0})
        self.assertEqual(cfg["thresholds"]["JPY100"], {"below": 900.0, "above": 1000.0})

    # ------------------------------------------------------------------ 환산 정확도

    def test_conversion_accuracy_with_verified_live_payload(self):
        # 2026-12-26 open.er-api.com/v6/latest/KRW 실측 rates (KRW 1원 기준 역수)
        payload = er_payload(usd=0.000749, jpy=0.121127, cny=0.005011)
        rates, updated = parse_rates_payload(payload)
        self.assertEqual(updated, 1798243351)
        values = compute_krw_rates(rates, ["USD", "JPY100", "CNY"])
        self.assertAlmostEqual(values["USD"], 1335.1134846, places=5)   # 1/0.000749
        self.assertAlmostEqual(values["JPY100"], 825.5797634, places=5)  # 100/0.121127
        self.assertAlmostEqual(values["CNY"], 199.5609659, places=5)     # 1/0.005011

    def test_check_converts_rates_and_stays_quiet_between_bounds(self):
        cfg = self.cfg({"USD": {"below": 1100, "above": 1300},
                        "JPY100": {"below": 700, "above": 900},
                        "CNY": {"below": 150, "above": 250}})
        alerts, state = self.module.check(cfg, {})
        self.assertEqual(alerts, [])
        self.assertAlmostEqual(state["last_rates"]["USD"], 1250.0, places=2)
        self.assertAlmostEqual(state["last_rates"]["JPY100"], 833.3333, places=3)
        self.assertAlmostEqual(state["last_rates"]["CNY"], 200.0, places=2)
        self.assertEqual(state["consecutive_failures"], 0)
        self.assertIsNone(state["last_error"])
        self.assertTrue(state["last_success_at"])
        self.assertEqual(state["last_summary"], {"date": "2026-12-26", "alerts": 0})
        self.assertEqual(self.transport.requests[0]["url"], API_URL)
        self.assertEqual(self.transport.requests[0]["method"], "GET")

    # ------------------------------------------------------------------ 상/하한 알림

    def test_below_threshold_alerts(self):
        alerts, state = self.module.check(self.cfg(), {})
        self.assertEqual(len(alerts), 2)
        by_key = {a.key: a for a in alerts}
        usd = by_key["rate_watch:USD:below:2026-12-26"]
        self.assertEqual(usd.module, "rate_watch")
        self.assertIn("USD 하한", usd.text)
        self.assertIn("≤ 1,300", usd.text)
        self.assertIn("1 USD = 1,250.00 KRW", usd.text)
        self.assertIn("확인 12/26 09:17 KST", usd.text)
        self.assertIn("고시 12/26 09:02 KST", usd.text)
        self.assertEqual(usd.meta["direction"], "below")
        self.assertEqual(usd.meta["threshold"], 1300.0)
        self.assertAlmostEqual(usd.meta["value"], 1250.0, places=2)
        jpy = by_key["rate_watch:JPY100:below:2026-12-26"]
        self.assertIn("JPY100 하한", jpy.text)
        self.assertIn("100 JPY = 833.33 KRW", jpy.text)
        self.assertEqual(state["alerted"]["USD"]["below"], "2026-12-26")
        self.assertEqual(state["alerted"]["JPY100"]["below"], "2026-12-26")
        self.assertEqual(state["last_summary"]["alerts"], 2)

    def test_above_threshold_alert(self):
        alerts, state = self.module.check(
            self.cfg({"USD": {"below": 1000, "above": 1200}}), {})
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0].key, "rate_watch:USD:above:2026-12-26")
        self.assertIn("USD 상한", alerts[0].text)
        self.assertIn("≥ 1,200", alerts[0].text)
        self.assertEqual(alerts[0].meta["direction"], "above")
        self.assertEqual(state["alerted"]["USD"]["above"], "2026-12-26")
        self.assertNotIn("below", state["alerted"]["USD"])

    def test_threshold_boundary_is_inclusive(self):
        # 1 USD = 1,250.0 KRW → below 1250 이하 / above 1250 이상 모두 경계 포함
        alerts, _ = self.module.check(self.cfg({"USD": {"below": 1250}}), {})
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0].meta["direction"], "below")
        alerts, _ = self.module.check(self.cfg({"USD": {"above": 1250}}), {})
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0].meta["direction"], "above")

    def test_below_and_above_optional_individually(self):
        alerts, state = self.module.check(self.cfg({"USD": {"above": 1500}}), {})
        self.assertEqual(alerts, [])   # 1250 은 above 1500 미만
        self.assertNotIn("USD", state["alerted"])
        alerts, state = self.module.check(self.cfg({"USD": {"below": 1300}}), {})
        self.assertEqual(len(alerts), 1)

    # ------------------------------------------------------------------ dedupe

    def test_dedupe_same_direction_same_kst_day(self):
        cfg = self.cfg({"USD": {"below": 1300}})
        alerts, state = self.module.check(cfg, {})
        self.assertEqual(len(alerts), 1)
        # 같은 날 다시 조건 충족 → 중복 알림 없음
        alerts, state = self.module.check(cfg, state)
        self.assertEqual(alerts, [])
        self.clock[0] += 3600 * 5  # 같은 날(KST) 14:17
        alerts, state = self.module.check(cfg, state)
        self.assertEqual(alerts, [])
        self.assertEqual(state["alerted"]["USD"]["below"], "2026-12-26")

    def test_dedupe_does_not_mutate_input_state(self):
        state_in = {"alerted": {"USD": {"below": "2026-12-25"}}}
        snapshot = json.loads(json.dumps(state_in))
        alerts, state_out = self.module.check(self.cfg({"USD": {"below": 1300}}), state_in)
        self.assertEqual(len(alerts), 1)
        self.assertEqual(state_in, snapshot)
        self.assertIsNot(state_out, state_in)

    def test_opposite_direction_same_day_alerts_again(self):
        cfg = self.cfg({"USD": {"below": 1200, "above": 1260}})
        self.payload = er_payload(usd=0.00085)  # 1 USD = 1,176.47 → below
        alerts, state = self.module.check(cfg, {})
        self.assertEqual([a.meta["direction"] for a in alerts], ["below"])
        self.payload = er_payload(usd=0.00078)  # 1 USD = 1,282.05 → above
        alerts, state = self.module.check(cfg, state)
        self.assertEqual([a.meta["direction"] for a in alerts], ["above"])
        self.assertEqual(state["alerted"]["USD"], {"below": "2026-12-26", "above": "2026-12-26"})
        # 다시 below 로 내려가도 오늘 같은 방향은 이미 알렸으므로 억제
        self.payload = er_payload(usd=0.00085)
        alerts, state = self.module.check(cfg, state)
        self.assertEqual(alerts, [])

    def test_next_kst_day_alerts_again_across_kst_midnight(self):
        cfg = self.cfg({"USD": {"below": 1300}})
        # KST 2026-12-26 23:59 (UTC 12-26 14:59)
        self.clock[0] = kst_ts(2026, 12, 26, 23, 59)
        alerts, state = self.module.check(cfg, {})
        self.assertEqual(len(alerts), 1)
        # KST 2026-12-27 00:30 (UTC 로는 아직 12-26 15:30) → KST 날짜가 바뀌어 다시 알림
        self.clock[0] = kst_ts(2026, 12, 27, 0, 30)
        alerts, state = self.module.check(cfg, state)
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0].key, "rate_watch:USD:below:2026-12-27")
        # 같은 KST 날 다시 → 억제
        alerts, state = self.module.check(cfg, state)
        self.assertEqual(alerts, [])

    # ------------------------------------------------------------------ 실패 폴백

    def test_network_failure_keeps_state_and_records_reason(self):
        cfg = self.cfg({"USD": {"below": 1300}})
        alerts, state = self.module.check(cfg, {})
        self.assertEqual(len(alerts), 1)
        rates_before = dict(state["last_rates"])
        alerted_before = json.loads(json.dumps(state["alerted"]))
        success_before = state["last_success_at"]

        self.mode["kind"] = "timeout"
        alerts, state2 = self.module.check(cfg, state)
        self.assertEqual(alerts, [])
        self.assertEqual(state2["last_rates"], rates_before)
        self.assertEqual(state2["alerted"], alerted_before)
        self.assertEqual(state2["last_success_at"], success_before)
        self.assertEqual(state2["consecutive_failures"], 1)
        self.assertTrue(state2["last_error"].startswith("network_error"))
        self.assertEqual(state2["last_failure_at"], int(self.clock[0]))

        alerts, state3 = self.module.check(cfg, state2)
        self.assertEqual(alerts, [])
        self.assertEqual(state3["consecutive_failures"], 2)

        # 복구 → last_error 초기화, 같은 날 같은 방향은 여전히 dedupe
        self.mode["kind"] = "ok"
        alerts, state4 = self.module.check(cfg, state3)
        self.assertEqual(alerts, [])
        self.assertIsNone(state4["last_error"])
        self.assertEqual(state4["consecutive_failures"], 0)
        self.assertEqual(state4["alerted"], alerted_before)

    def test_http_json_and_data_errors_fall_back_without_exception(self):
        cases = [
            ("http_status: 503", er_payload(), "http503"),
            ("invalid_json", b"{oops", "badjson"),
            ("rate_data_error", {"result": "error", "base_code": "KRW", "rates": {"USD": 0.0008}}, "ok"),
            ("rate_data_error", {"result": "success", "base_code": "USD", "rates": {"USD": 1}}, "ok"),
            ("missing_rate: USD", {"result": "success", "base_code": "KRW", "rates": {"JPY": 0.12}}, "ok"),
            ("missing_rate: USD", {"result": "success", "base_code": "KRW", "rates": {"USD": 0}}, "ok"),
        ]
        for expected, payload, kind in cases:
            with self.subTest(expected=expected, kind=kind):
                self.payload = payload
                self.mode["kind"] = kind
                alerts, state = self.module.check(self.cfg({"USD": {"below": 1300}}), {})
                self.assertEqual(alerts, [])
                self.assertIn(expected, state["last_error"])
                self.assertEqual(state["consecutive_failures"], 1)
                self.assertNotIn("last_rates", state)
                self.assertEqual(state.get("alerted", {}), {})
                self.assertTrue(self.logs[-1].startswith("[WARN]"))
        self.mode["kind"] = "ok"
        self.payload = er_payload()
        alerts, state = self.module.check(self.cfg({"USD": {"below": 1300}}), {})
        self.assertEqual(len(alerts), 1)

    def test_missing_currency_reported_by_compute(self):
        with self.assertRaises(RateDataError):
            compute_krw_rates({"USD": 0.0008}, ["USD", "JPY100"])
        with self.assertRaises(RateDataError):
            compute_krw_rates({"USD": "0.0008"}, ["USD"])

    # ------------------------------------------------------------------ SSRF 거부

    def test_ssrf_http_url_rejected_without_request(self):
        transport = fakes.FakeTransport(lambda *a: self.fail("network must not be called"))
        module = RateWatchModule({}, transport=transport, now_fn=lambda: self.clock[0],
                                 resolver=fakes.public_resolver, log=self.logs.append)
        alerts, state = module.check(self.cfg(url="http://open.er-api.com/v6/latest/KRW"), {})
        self.assertEqual(alerts, [])
        self.assertTrue(state["last_error"].startswith("ssrf_blocked"))
        self.assertEqual(transport.requests, [])

    def test_ssrf_host_not_in_allowlist_rejected(self):
        transport = fakes.FakeTransport(lambda *a: self.fail("network must not be called"))
        module = RateWatchModule({}, transport=transport, now_fn=lambda: self.clock[0],
                                 resolver=fakes.public_resolver, log=self.logs.append)
        alerts, state = module.check(self.cfg(url="https://evil.example.com/v6/latest/KRW"), {})
        self.assertEqual(alerts, [])
        self.assertTrue(state["last_error"].startswith("ssrf_blocked"))
        self.assertEqual(transport.requests, [])

    def test_ssrf_ip_literal_rejected(self):
        transport = fakes.FakeTransport(lambda *a: self.fail("network must not be called"))
        module = RateWatchModule({}, transport=transport, now_fn=lambda: self.clock[0],
                                 resolver=fakes.public_resolver, log=self.logs.append)
        for url in ("https://127.0.0.1/v6/latest/KRW", "https://169.254.169.254/latest/meta-data/"):
            alerts, state = module.check(self.cfg(url=url), {})
            self.assertEqual(alerts, [])
            self.assertTrue(state["last_error"].startswith("ssrf_blocked"))
        self.assertEqual(transport.requests, [])

    def test_ssrf_private_dns_resolution_rejected(self):
        transport = fakes.FakeTransport(lambda *a: self.fail("network must not be called"))
        module = RateWatchModule({}, transport=transport, now_fn=lambda: self.clock[0],
                                 resolver=fakes.private_resolver, log=self.logs.append)
        alerts, state = module.check(self.cfg(), {})
        self.assertEqual(alerts, [])
        self.assertTrue(state["last_error"].startswith("ssrf_blocked"))
        self.assertEqual(transport.requests, [])

    def test_redirect_to_foreign_host_blocked(self):
        self.mode["kind"] = "redirect"
        alerts, state = self.module.check(self.cfg(), {})
        self.assertEqual(alerts, [])
        self.assertTrue(state["last_error"].startswith("ssrf_blocked"))
        self.assertEqual(len(self.transport.requests), 1)

    # ------------------------------------------------------------------ 설정 검증

    def test_config_validation(self):
        bad_configs = [
            {"interval_seconds": 5},
            {"interval_seconds": True},
            {"interval_seconds": "3600"},
            {"thresholds": {}},
            {"thresholds": {"USD": {}}},
            {"thresholds": {"USD": {"below": 0}}},
            {"thresholds": {"USD": {"below": "1300"}}},
            {"thresholds": {"USD": {"below": True}}},
            {"thresholds": {"USD": {"below": 1500, "above": 1400}}},
            {"thresholds": {"USD": {"below": float("nan")}}},
            {"thresholds": {"usd": {"below": 1300}}},
            {"thresholds": {"US": {"below": 1300}}},
            {"thresholds": {"USD": 1300}},
            {"allow_hosts": []},
            {"url": ""},
            {"url": 123},
            {"request_timeout_seconds": 0},
            {"max_redirects": 9},
            {"max_response_bytes": 10},
        ]
        for bad in bad_configs:
            with self.subTest(bad=bad):
                with self.assertRaises(ModuleConfigError):
                    self.module.check(bad, {})

    # ------------------------------------------------------------------ 설정 예시 · worker 등록

    def test_config_example_has_rate_watch_disabled(self):
        example = json.loads((HERE / "config.example.json").read_text(encoding="utf-8"))
        rw = example["modules"]["rate_watch"]
        self.assertFalse(rw["enabled"])
        self.assertEqual(rw["interval_seconds"], 3600)
        self.assertEqual(rw["url"], "https://open.er-api.com/v6/latest/KRW")
        self.assertEqual(rw["allow_hosts"], DEFAULT_ALLOW_HOSTS)
        self.assertEqual(rw["thresholds"], {
            "USD": {"below": 1350, "above": 1500},
            "JPY100": {"below": 900, "above": 1000},
        })
        cfg = load_module_config(rw)
        self.assertFalse(cfg["enabled"])
        self.assertEqual(cfg["thresholds"]["USD"], {"below": 1350.0, "above": 1500.0})

    def test_worker_registers_rate_watch_disabled_by_default(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)

        def make_worker(rw_cfg: Dict[str, Any]) -> Worker:
            cfg = {
                "poll_slice_seconds": 1,
                "modules": {
                    "github_watcher": {"enabled": False},
                    "ddalkak_watcher": {"enabled": False},
                    "notion_watcher": {"enabled": False},
                    "site_health": {"enabled": False},
                    "web_qa": {"enabled": False},
                    "rate_watch": rw_cfg,
                },
                "commands": {"enabled": False},
                "telegram_commands": {"enabled": False},
                "auto_update": {"enabled": False},
                "handoff": {"enabled": False},
            }
            return Worker(cfg, {}, base, transport=self.transport,
                          now_fn=lambda: self.clock[0], sleep_fn=lambda s: None,
                          resolver=fakes.public_resolver, log=self.logs.append)

        worker = make_worker({"enabled": False})
        self.assertIsInstance(worker.modules["rate_watch"], RateWatchModule)
        self.assertNotIn("rate_watch", worker.enabled_module_names())

        worker_on = make_worker({
            "enabled": True, "interval_seconds": 3600,
            "thresholds": {"USD": {"below": 1300}},
        })
        self.assertIn("rate_watch", worker_on.enabled_module_names())
        summary = worker_on.run_once(poll_telegram=False)
        result = summary["modules"]["rate_watch"]
        self.assertTrue(result["ok"])
        self.assertEqual(result["alerts"], 1)
        self.assertEqual(worker_on.modules["rate_watch"].metadata.name, "rate_watch")
        self.assertEqual(worker_mod.RateWatchModule, RateWatchModule)


if __name__ == "__main__":
    unittest.main()

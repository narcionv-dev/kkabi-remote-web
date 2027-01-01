"""modules/ssl_cert_watch.py 테스트 — D-day 단계 알림 · 갱신 · 오류 경보 · SSRF 가드 · 설정."""

from __future__ import annotations

import json
import ssl
import unittest
from pathlib import Path

import fakes
from modules.base import ModuleConfigError
from modules.ssl_cert_watch import (
    SslCertWatchModule, compute_stage, default_cert_loader, extract_not_after,
    load_module_config,
)

WORKER_DIR = Path(__file__).resolve().parent
DAY = 86400.0


class CertWorld:
    def __init__(self):
        self.not_after = {}
        self.errors = {}
        self.loader_calls = []

    def loader(self, host, port, timeout):
        self.loader_calls.append((host, port, timeout))
        if host in self.errors:
            raise self.errors[host]()
        if host not in self.not_after:
            raise AssertionError(f"no cert configured for {host}")
        return {"not_after": self.not_after[host]}


class PureFunctionTests(unittest.TestCase):
    def test_compute_stage_boundaries(self):
        now = 1_800_000_000.0
        warn = [14, 7, 3, 1]
        self.assertEqual(compute_stage(now + 30 * DAY, now, warn), (None, 30))
        self.assertEqual(compute_stage(now + 14 * DAY, now, warn), (14, 14))
        self.assertEqual(compute_stage(now + 14.1 * DAY, now, warn), (None, 14))
        self.assertEqual(compute_stage(now + 10 * DAY, now, warn), (14, 10))
        self.assertEqual(compute_stage(now + 6 * DAY, now, warn), (7, 6))
        self.assertEqual(compute_stage(now + 2 * DAY, now, warn), (3, 2))
        self.assertEqual(compute_stage(now + 0.5 * DAY, now, warn), (1, 0))
        self.assertEqual(compute_stage(now, now, warn), ("expired", 0))
        self.assertEqual(compute_stage(now - 3600, now, warn), ("expired", -1))

    def test_extract_not_after_formats(self):
        self.assertEqual(extract_not_after(2030.5), 2030.5)
        self.assertEqual(extract_not_after({"not_after": 2031}), 2031.0)
        self.assertEqual(
            extract_not_after({"notAfter": "2030-01-01T00:00:00Z"}),
            extract_not_after("2030-01-01T00:00:00+00:00"),
        )
        ssl_date = "Jun 1 12:00:00 2028 GMT"
        expected = ssl.cert_time_to_seconds(ssl_date)
        self.assertEqual(extract_not_after({"notAfter": ssl_date}), float(expected))
        for bad in (None, True, {}, "", "not a date", float("nan")):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    extract_not_after(bad)

    def test_default_cert_loader_is_callable(self):
        self.assertTrue(callable(default_cert_loader))
        self.assertEqual(default_cert_loader.__code__.co_argcount, 3)


class SslCertWatchModuleTests(unittest.TestCase):
    def setUp(self):
        self.now = 1_800_000_000.0
        self.world = CertWorld()
        self.logs = []
        self.module = SslCertWatchModule(
            {}, cert_loader=self.world.loader, resolver=fakes.public_resolver,
            now_fn=lambda: self.now, log=self.logs.append,
        )
        self.cfg = {
            "enabled": True,
            "targets": [{"name": "site", "host": "example.com", "port": 443}],
            "warn_days": [14, 7, 3, 1],
        }

    def test_metadata(self):
        meta = self.module.metadata
        self.assertEqual(meta.name, "ssl_cert_watch")
        self.assertFalse(meta.enabled_by_default)
        self.assertEqual(meta.default_interval_seconds, 21600)

    def test_disabled_and_empty_config_no_loader_call(self):
        alerts, state = self.module.check({}, {"keep": 1})
        self.assertEqual(alerts, [])
        self.assertEqual(state, {"keep": 1})
        alerts, state = self.module.check({"enabled": True, "targets": []}, {})
        self.assertEqual(alerts, [])
        self.assertEqual(self.world.loader_calls, [])

    def test_far_expiry_records_state_without_alert(self):
        expiry = self.now + 30 * DAY
        self.world.not_after["example.com"] = expiry
        alerts, state = self.module.check(self.cfg, {})
        self.assertEqual(alerts, [])
        entry = state["targets"]["site"]
        self.assertEqual(entry["days_left"], 30)
        self.assertEqual(entry["alerted_stages"], [])
        self.assertEqual(entry["not_after"], int(round(expiry)))
        self.assertIsNone(entry["last_error"])
        self.assertIn("T", entry["expires"])

    def test_staged_alerts_escalate_without_duplicates(self):
        expiry = self.now + 30 * DAY
        self.world.not_after["example.com"] = expiry
        alerts, state = self.module.check(self.cfg, {})
        self.assertEqual(alerts, [])

        def advance(days_before_expiry):
            self.now = expiry - days_before_expiry * DAY
            return self.module.check(self.cfg, state)

        alerts, state = advance(10)
        self.assertEqual(len(alerts), 1)
        self.assertIn("⏰ SSL 만료임박", alerts[0].text)
        self.assertIn("site (example.com:443) — D-10", alerts[0].text)
        self.assertEqual(alerts[0].text.count("\n"), 1)
        self.assertEqual(alerts[0].meta["stage"], 14)
        self.assertEqual(state["targets"]["site"]["alerted_stages"], [14])

        # 같은 단계에서 반복 점검해도 중복 알림 없음
        self.now += 3600
        alerts, state = self.module.check(self.cfg, state)
        self.assertEqual(alerts, [])

        alerts, state = advance(6)
        self.assertEqual([a.meta["stage"] for a in alerts], [7])
        self.assertIn("D-6", alerts[0].text)

        alerts, state = advance(2)
        self.assertEqual([a.meta["stage"] for a in alerts], [3])
        alerts, state = advance(0.5)
        self.assertEqual([a.meta["stage"] for a in alerts], [1])
        self.assertIn("D-0", alerts[0].text)

        self.now = expiry + 3600
        alerts, state = self.module.check(self.cfg, state)
        self.assertEqual(len(alerts), 1)
        self.assertIn("🚨 SSL 만료", alerts[0].text)
        self.assertIn("기한 지남", alerts[0].text)
        self.assertEqual(alerts[0].meta["stage"], "expired")
        self.assertEqual(state["targets"]["site"]["alerted_stages"], [14, 7, 3, 1, "expired"])

        alerts, state = self.module.check(self.cfg, state)
        self.assertEqual(alerts, [])

    def test_renewal_resets_stages_and_notifies_once(self):
        expiry = self.now + 30 * DAY
        self.world.not_after["example.com"] = expiry
        alerts, state = self.module.check(self.cfg, {})
        self.assertEqual(alerts, [])
        self.now = expiry - 6 * DAY
        alerts, state = self.module.check(self.cfg, state)
        self.assertEqual([a.meta["stage"] for a in alerts], [7])

        new_expiry = self.now + 90 * DAY
        self.world.not_after["example.com"] = new_expiry
        alerts, state = self.module.check(self.cfg, state)
        self.assertEqual(len(alerts), 1)
        self.assertIn("✅ SSL 갱신", alerts[0].text)
        self.assertIn("D-90", alerts[0].text)
        entry = state["targets"]["site"]
        self.assertEqual(entry["alerted_stages"], [])
        self.assertEqual(entry["not_after"], int(round(new_expiry)))

        alerts, state = self.module.check(self.cfg, state)
        self.assertEqual(alerts, [])
        # 새 만료일 기준으로 다시 단계 알림
        self.now = new_expiry - 5 * DAY
        alerts, state = self.module.check(self.cfg, state)
        self.assertEqual([a.meta["stage"] for a in alerts], [7])
        self.assertIn("⏰ SSL 만료임박", alerts[0].text)
        self.assertIn("D-5", alerts[0].text)

    def test_renewal_without_prior_warnings_is_silent(self):
        self.world.not_after["example.com"] = self.now + 30 * DAY
        alerts, state = self.module.check(self.cfg, {})
        self.assertEqual(alerts, [])
        self.world.not_after["example.com"] = self.now + 90 * DAY
        alerts, state = self.module.check(self.cfg, state)
        self.assertEqual(alerts, [])
        self.assertEqual(state["targets"]["site"]["days_left"], 90)

    def test_invalid_host_and_ip_literal_blocked(self):
        for host in ("127.0.0.1", "::1", "bad host"):
            with self.subTest(host=host):
                cfg = {"enabled": True, "targets": [{"name": "x", "host": host, "port": 443}]}
                if " " in host:
                    with self.assertRaises(ModuleConfigError):
                        self.module.check(cfg, {})
                    continue
                alerts, state = self.module.check(cfg, {})
                self.assertEqual(len(alerts), 1)
                self.assertIn("invalid_host", alerts[0].text)
                self.assertEqual(state["targets"]["x"]["last_error"], "invalid_host")
        self.assertEqual(self.world.loader_calls, [])

    def test_localhost_name_blocked_even_with_public_resolver(self):
        cfg = {"enabled": True, "targets": [{"name": "local", "host": "localhost", "port": 443}]}
        alerts, state = self.module.check(cfg, {})
        self.assertEqual(len(alerts), 1)
        self.assertIn("blocked_host", alerts[0].text)
        self.assertEqual(self.world.loader_calls, [])

    def test_private_and_loopback_resolution_blocked(self):
        for resolver in (fakes.private_resolver, fakes.loopback_resolver,
                         fakes.linklocal_resolver):
            with self.subTest(resolver=resolver.__name__):
                module = SslCertWatchModule(
                    {}, cert_loader=self.world.loader, resolver=resolver,
                    now_fn=lambda: self.now, log=lambda m: None,
                )
                alerts, state = module.check(self.cfg, {})
                self.assertEqual(len(alerts), 1)
                self.assertIn("ssrf_blocked", alerts[0].text)
                self.assertEqual(state["targets"]["site"]["last_error"], "ssrf_blocked")
        self.assertEqual(self.world.loader_calls, [])

    def test_dns_failure_alerts_and_loads_no_cert(self):
        module = SslCertWatchModule(
            {}, cert_loader=self.world.loader, resolver=fakes.empty_resolver,
            now_fn=lambda: self.now, log=lambda m: None,
        )
        alerts, state = module.check(self.cfg, {})
        self.assertEqual(len(alerts), 1)
        self.assertIn("dns_failed", alerts[0].text)
        self.assertEqual(self.world.loader_calls, [])

    def test_tls_error_alerts_once_and_recovers(self):
        self.world.errors["example.com"] = ssl.SSLCertVerificationError
        alerts, state = self.module.check(self.cfg, {})
        self.assertEqual(len(alerts), 1)
        self.assertIn("🚨 SSL 오류", alerts[0].text)
        self.assertIn("SSLCertVerificationError", alerts[0].text)
        self.assertEqual(state["targets"]["site"]["last_error"],
                         "tls_error:SSLCertVerificationError")
        alerts, state = self.module.check(self.cfg, state)
        self.assertEqual(alerts, [])
        # 복구 후 다시 오류가 나면 재알림
        self.world.errors.pop("example.com")
        self.world.not_after["example.com"] = self.now + 30 * DAY
        alerts, state = self.module.check(self.cfg, state)
        self.assertEqual(alerts, [])
        self.assertIsNone(state["targets"]["site"]["last_error"])
        self.world.errors["example.com"] = ConnectionRefusedError
        self.world.not_after.pop("example.com")
        alerts, state = self.module.check(self.cfg, state)
        self.assertEqual(len(alerts), 1)
        self.assertIn("ConnectionRefusedError", alerts[0].text)

    def test_multi_target_fail_safe(self):
        self.world.errors["bad.example.com"] = TimeoutError
        self.world.not_after["good.example.com"] = self.now + 30 * DAY
        cfg = {"enabled": True, "targets": [
            {"name": "bad", "host": "bad.example.com", "port": 443},
            {"name": "good", "host": "good.example.com", "port": 8443},
        ]}
        alerts, state = self.module.check(cfg, {})
        self.assertEqual(len(alerts), 1)
        self.assertIn("bad", alerts[0].text)
        self.assertEqual(state["targets"]["good"]["days_left"], 30)
        self.assertEqual(state["targets"]["good"]["port"], 8443)
        self.assertEqual(state["targets"]["bad"]["last_error"], "tls_error:TimeoutError")

    def test_injected_cert_loader_string_not_after(self):
        def loader(host, port, timeout):
            return {"notAfter": "2030-01-01T00:00:00Z"}

        module = SslCertWatchModule({}, cert_loader=loader, resolver=fakes.public_resolver,
                                    now_fn=lambda: self.now, log=lambda m: None)
        alerts, state = module.check(self.cfg, {})
        self.assertEqual(alerts, [])
        self.assertEqual(state["targets"]["site"]["expires"], "2030-01-01T00:00:00Z")

    def test_config_validation_and_target_normalization(self):
        loaded = load_module_config({"enabled": True, "targets": [
            "example.com", "example.org:8443",
            {"name": "x", "host": "https://foo.com/path", "port": 9443},
            {"host": "bar.com"},
        ]})
        self.assertEqual([(t["name"], t["host"], t["port"]) for t in loaded["targets"]], [
            ("example.com", "example.com", 443),
            ("example.org", "example.org", 8443),
            ("x", "foo.com", 9443),
            ("bar.com", "bar.com", 443),
        ])
        self.assertEqual(loaded["warn_days"], [1, 3, 7, 14])

        bad_configs = [
            {"enabled": True, "warn_days": []},
            {"enabled": True, "warn_days": [0]},
            {"enabled": True, "warn_days": [400]},
            {"enabled": True, "warn_days": "14"},
            {"enabled": True, "targets": [{"name": "a", "host": "example.com", "port": 0}]},
            {"enabled": True, "targets": [{"name": "a", "host": "example.com", "port": 70000}]},
            {"enabled": True, "targets": [{"name": "a", "host": ""}]},
            {"enabled": True, "targets": [{"name": "a", "host": "example.com"},
                                          {"name": "a", "host": "example.org"}]},
            {"enabled": True, "targets": "example.com"},
            {"enabled": True, "interval_seconds": 1},
        ]
        for cfg in bad_configs:
            with self.subTest(cfg=cfg):
                with self.assertRaises(ModuleConfigError):
                    self.module.check(cfg, {})

    def test_config_example_block_is_disabled(self):
        example = json.loads((WORKER_DIR / "config.example.json").read_text(encoding="utf-8"))
        block = example["modules"]["ssl_cert_watch"]
        self.assertIs(block["enabled"], False)
        loaded = load_module_config(block)
        self.assertEqual(loaded["warn_days"], [1, 3, 7, 14])
        self.assertTrue(loaded["targets"])


if __name__ == "__main__":
    unittest.main()

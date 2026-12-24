"""modules/site_health.py 테스트 — 상태 코드/지연 · 연속 실패 알림 · 복구 · SSRF 가드."""

from __future__ import annotations

import unittest

import fakes
from modules.base import ModuleConfigError
from modules.site_health import SiteHealthModule, check_single_url


class SiteWorld:
    def __init__(self, statuses):
        self.statuses = dict(statuses)
        self.calls = []

    def handler(self, method, url, headers, body, timeout):
        self.calls.append(url)
        status = self.statuses.get(url, 200)
        if isinstance(status, list):
            status = status.pop(0)
        if status == "timeout":
            raise TimeoutError("simulated timeout")
        if isinstance(status, dict):
            return fakes.json_response(status.get("body", ""), status=status.get("status", 200),
                                       headers=status.get("headers"))
        return fakes.json_response("ok", status=status)


class SiteHealthTests(unittest.TestCase):
    def setUp(self):
        self.now = 1_800_000_000.0
        self.urls = [{"name": "option-pro", "url": "https://narcion-spec.github.io/option-pro/"},
                     {"name": "kkabi-office", "url": "https://narcionv-dev.github.io/kkabi-office/"}]
        self.world = SiteWorld({u["url"]: 200 for u in self.urls})
        self.transport = fakes.FakeTransport(self.world.handler)
        self.module = SiteHealthModule({}, transport=self.transport, now_fn=lambda: self.now,
                                       log=lambda m: None, resolver=fakes.public_resolver)
        self.cfg = {"enabled": True, "targets": self.urls,
                    "allow_hosts": ["narcion-spec.github.io", "narcionv-dev.github.io"],
                    "failure_threshold": 2}

    def test_metadata(self):
        self.assertEqual(self.module.metadata.name, "site_health")
        self.assertTrue(self.module.metadata.enabled_by_default)
        self.assertEqual(self.module.metadata.default_interval_seconds, 300)

    def test_all_healthy_records_status_and_latency(self):
        alerts, state = self.module.check(self.cfg, {})
        self.assertEqual(alerts, [])
        for target in self.urls:
            ts = state["targets"][target["name"]]
            self.assertEqual(ts["last_status"], 200)
            self.assertEqual(ts["consecutive_failures"], 0)
            self.assertIsInstance(ts["last_latency_ms"], float)
            self.assertTrue(ts["last_ok_at"])
        self.assertEqual(state["last_summary"]["alerts"], 0)

    def test_consecutive_failure_threshold_then_recovery(self):
        self.world.statuses[self.urls[0]["url"]] = 503
        alerts, state = self.module.check(self.cfg, {})
        self.assertEqual(alerts, [])
        self.assertEqual(state["targets"]["option-pro"]["consecutive_failures"], 1)
        alerts, state = self.module.check(self.cfg, state)
        self.assertEqual(len(alerts), 1)
        self.assertIn("사이트 장애 감지", alerts[0].text)
        self.assertIn("연속 실패 2회", alerts[0].text)
        self.assertIn("HTTP 503", alerts[0].text)
        # 기준을 넘어도 down_alerted 로 한 번만
        alerts, state = self.module.check(self.cfg, state)
        self.assertEqual(alerts, [])
        self.assertEqual(state["targets"]["option-pro"]["consecutive_failures"], 3)
        # 정상화 → 복구 알림
        self.world.statuses[self.urls[0]["url"]] = 200
        alerts, state = self.module.check(self.cfg, state)
        self.assertEqual(len(alerts), 1)
        self.assertIn("사이트 복구됨", alerts[0].text)
        self.assertFalse(state["targets"]["option-pro"]["down_alerted"])

    def test_network_exception_counts_as_failure(self):
        self.world.statuses[self.urls[1]["url"]] = "timeout"
        _, state = self.module.check(self.cfg, {})
        _, state = self.module.check(self.cfg, state)
        self.assertEqual(state["targets"]["kkabi-office"]["consecutive_failures"], 2)
        self.assertIn("network_error", state["targets"]["kkabi-office"]["last_error"])

    def test_ssrf_blocked_target_never_requests_network(self):
        transport = fakes.FakeTransport(lambda *a: self.fail("network must not be called"))
        module = SiteHealthModule({}, transport=transport, now_fn=lambda: self.now,
                                  resolver=fakes.public_resolver)
        cfg = {"enabled": True, "failure_threshold": 1,
               "allow_hosts": ["narcion-spec.github.io"],
               "targets": [{"name": "internal", "url": "https://127.0.0.1/admin"},
                           {"name": "other", "url": "https://evil.example.com/"}]}
        alerts, state = module.check(cfg, {})
        self.assertEqual(len(alerts), 2)
        self.assertIn("ssrf_blocked", state["targets"]["internal"]["last_error"])
        self.assertEqual(transport.requests, [])

    def test_private_dns_resolution_blocked(self):
        transport = fakes.FakeTransport(lambda *a: self.fail("network must not be called"))
        module = SiteHealthModule({}, transport=transport, now_fn=lambda: self.now,
                                  resolver=fakes.private_resolver)
        alerts, state = module.check(dict(self.cfg, failure_threshold=1), {})
        self.assertEqual(len(alerts), 2)
        self.assertTrue(all("ssrf_blocked" in state["targets"][n]["last_error"]
                            for n in ("option-pro", "kkabi-office")))

    def test_redirect_to_foreign_host_blocked(self):
        self.world.statuses[self.urls[0]["url"]] = {
            "status": 302, "headers": {"Location": "https://evil.example.com/"},
        }
        _, state = self.module.check(dict(self.cfg, failure_threshold=1), {})
        self.assertTrue(state["targets"]["option-pro"]["last_error"].startswith("ssrf_blocked"))

    def test_config_validation(self):
        with self.assertRaises(ModuleConfigError):
            self.module.check({"targets": []}, {})
        with self.assertRaises(ModuleConfigError):
            self.module.check({"targets": [{"name": "x", "url": 1}]}, {})
        with self.assertRaises(ModuleConfigError):
            self.module.check({"targets": self.urls, "timeout_seconds": 0}, {})

    def test_check_single_url_function(self):
        result = check_single_url("https://narcion-spec.github.io/option-pro/",
                                  allow_hosts=["narcion-spec.github.io"],
                                  transport=self.transport, resolver=fakes.public_resolver)
        self.assertTrue(result["ok"])
        result = check_single_url("http://narcion-spec.github.io/", allow_hosts=["narcion-spec.github.io"],
                                  transport=self.transport, resolver=fakes.public_resolver)
        self.assertEqual(result["error_type"], "ssrf")


if __name__ == "__main__":
    unittest.main()

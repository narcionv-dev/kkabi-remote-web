"""remote_config.py 테스트 — 기본 비활성 · 화이트리스트 적용 · 금지 키 거부 · 범위 밖 주기 거부 · SSRF 차단 · /toggle."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import fakes
import remote_config as rc
from modules.base import BaseModule, ModuleMetadata
from worker import Worker

REMOTE_URL = "https://raw.githubusercontent.com/narcionv-dev/kkabi-remote-web/main/tools/s21-worker/remote-config.json"
ALLOW = ["raw.githubusercontent.com"]


class DummyModule(BaseModule):
    metadata = ModuleMetadata(name="dummy", title="더미", default_interval_seconds=60,
                              enabled_by_default=True)

    def __init__(self, env=None, **kw):
        super().__init__(env, **kw)
        self.checks = 0

    def check(self, config, state):
        self.checks += 1
        return [], self.copy_state(state)


class RemoteConfigValidationTests(unittest.TestCase):
    def test_defaults_are_disabled(self):
        cfg = rc.load_remote_config_settings({})
        self.assertFalse(cfg["enabled"])
        self.assertEqual(cfg["url"], "")
        self.assertEqual(cfg["allow_hosts"], rc.DEFAULT_ALLOW_HOSTS)

    def test_invalid_settings_rejected(self):
        for bad in ({"enabled": "yes"}, {"check_interval_seconds": 5}, {"allow_hosts": []},
                    {"allow_hosts": ["*"]}, {"max_redirects": 99}, {"max_bytes": 10},
                    {"url": 123}):
            with self.subTest(bad=bad):
                with self.assertRaises(rc.RemoteConfigConfigError):
                    rc.load_remote_config_settings({"remote_config": bad})

    def test_whitelisted_keys_accepted_and_normalized(self):
        raw = {
            "version": 1, "updated_at": "2026-12-25", "notes": "ok",
            "modules": {"ddalkak_watcher": {"enabled": False, "interval_seconds": 600,
                                            "format_mode": "digest_2line"}},
            "alerts": {"format_mode": "compact", "dedupe_enabled": False,
                       "unchanged_suppression": False},
        }
        out = rc.validate_remote_payload(raw)
        self.assertEqual(out, {
            "modules": {"ddalkak_watcher": {"enabled": False, "interval_seconds": 600,
                                            "format_mode": "compact"}},
            "alerts": {"format_mode": "compact", "dedupe_enabled": False,
                       "unchanged_suppression": False},
        })

    def test_forbidden_keys_rejected(self):
        cases = [
            {"security": {"allow_hosts": ["evil.example"]}},
            {"auto_update": {"enabled": True, "manifest_url": "https://evil.example/m.json"}},
            {"commands": {"enabled": False}},
            {"telegram_commands": {"enabled": False}},
            {"handoff": {"enabled": True}},
            {"env": {"GITHUB_TOKEN": "x"}},
            {"tokens": {"TELEGRAM_BOT_TOKEN": "x"}},
            {"modules": {"shell": {"enabled": True}}},
            {"modules": {"dummy": {"enabled": True}}},  # 허용 목록 밖 모듈(기본 ALLOWED_MODULES)
            {"modules": {"ddalkak_watcher": {"url": "https://evil.example/x.json"}}},
            {"modules": {"ddalkak_watcher": {"allow_hosts": ["evil.example"]}}},
            {"modules": {"ddalkak_watcher": {"exclude_expired": False}}},
            {"alerts": {"allow_hosts": ["evil.example"]}},
            {"alerts": {"ai_summary": {"enabled": True}}},
        ]
        for raw in cases:
            with self.subTest(raw=raw):
                with self.assertRaises(rc.RemoteConfigValidationError):
                    rc.validate_remote_payload(raw)

    def test_interval_out_of_range_rejected(self):
        for value in (0, 9, 86401, -5, True, "600", 600.0, None):
            with self.subTest(value=value):
                with self.assertRaises(rc.RemoteConfigValidationError):
                    rc.validate_remote_payload(
                        {"modules": {"site_health": {"interval_seconds": value}}})

    def test_bad_types_and_format_mode_rejected(self):
        bad_docs = [
            {"version": 2}, {"version": True},
            {"modules": {"site_health": {"enabled": "true"}}},
            {"modules": {"site_health": {"format_mode": "fancy"}}},
            {"alerts": {"format_mode": "fancy"}},
            {"alerts": {"dedupe_enabled": 1}},
            {"modules": []}, {"alerts": "x"}, {"notes": 5},
            ["not", "object"],
        ]
        for raw in bad_docs:
            with self.subTest(raw=raw):
                with self.assertRaises(rc.RemoteConfigValidationError):
                    rc.validate_remote_payload(raw)

    def test_allowed_modules_parameter(self):
        raw = {"modules": {"dummy": {"enabled": True}}}
        with self.assertRaises(rc.RemoteConfigValidationError):
            rc.validate_remote_payload(raw)
        out = rc.validate_remote_payload(raw, allowed_modules=("dummy",))
        self.assertEqual(out["modules"]["dummy"]["enabled"], True)

    def test_apply_overrides_is_pure(self):
        base = {"modules": {"ddalkak_watcher": {"enabled": True, "interval_seconds": 1800}},
                "security": {"allow_hosts": ["ddalkak.work"]}}
        out = rc.apply_overrides(base, {
            "modules": {"ddalkak_watcher": {"enabled": False}},
            "alerts": {"format_mode": "compact"},
        })
        self.assertFalse(out["modules"]["ddalkak_watcher"]["enabled"])
        self.assertEqual(out["modules"]["ddalkak_watcher"]["interval_seconds"], 1800)
        self.assertEqual(out["alerts"]["format_mode"], "compact")
        self.assertTrue(base["modules"]["ddalkak_watcher"]["enabled"])  # 원본 불변

    def test_merge_overrides(self):
        merged = rc.merge_overrides(
            {"modules": {"dummy": {"enabled": False}}},
            {"modules": {"dummy": {"interval_seconds": 300}},
             "alerts": {"format_mode": "compact"}},
        )
        self.assertEqual(merged["modules"]["dummy"], {"enabled": False, "interval_seconds": 300})
        self.assertEqual(merged["alerts"], {"format_mode": "compact"})


class FetchRemoteConfigTests(unittest.TestCase):
    def payload_transport(self, payload):
        calls = []

        def handler(method, url, headers, body, timeout):
            calls.append((method, url))
            return fakes.json_response(payload)

        transport = fakes.FakeTransport(handler)
        transport.calls = calls
        return transport

    def test_fetch_returns_dict(self):
        t = self.payload_transport({"version": 1})
        data = rc.fetch_remote_config(REMOTE_URL, t, ALLOW, resolver=fakes.public_resolver)
        self.assertEqual(data, {"version": 1})
        self.assertEqual(t.requests[0]["method"], "GET")

    def test_ssrf_rejected_before_any_request(self):
        t = self.payload_transport({})
        bad_urls = [
            "http://raw.githubusercontent.com/x.json",
            "https://127.0.0.1/x.json",
            "https://localhost/x.json",
            "https://evil.example/x.json",
            "https://user@raw.githubusercontent.com/x.json",
            "https://raw.githubusercontent.com:8443/x.json",
        ]
        for url in bad_urls:
            with self.subTest(url=url):
                with self.assertRaises(rc.RemoteConfigError):
                    rc.fetch_remote_config(url, t, ALLOW, resolver=fakes.public_resolver)
        self.assertEqual(t.requests, [])

    def test_private_dns_resolution_blocked(self):
        t = self.payload_transport({})
        with self.assertRaises(rc.RemoteConfigError):
            rc.fetch_remote_config(REMOTE_URL, t, ALLOW, resolver=fakes.private_resolver)
        self.assertEqual(t.requests, [])

    def test_redirect_to_disallowed_host_blocked(self):
        def handler(method, url, headers, body, timeout):
            if url == REMOTE_URL:
                return fakes.HttpResponse(302, {"Location": "https://evil.example/x.json"}, b"")
            return fakes.json_response({"version": 1})

        t = fakes.FakeTransport(handler)
        with self.assertRaises(rc.RemoteConfigError):
            rc.fetch_remote_config(REMOTE_URL, t, ALLOW, resolver=fakes.public_resolver)
        self.assertEqual(len(t.requests), 1)

    def test_non_200_and_invalid_json_rejected(self):
        t = fakes.FakeTransport(lambda *a: fakes.HttpResponse(404, {}, b"{}"))
        with self.assertRaises(rc.RemoteConfigError):
            rc.fetch_remote_config(REMOTE_URL, t, ALLOW, resolver=fakes.public_resolver)
        t2 = fakes.FakeTransport(lambda *a: fakes.HttpResponse(200, {}, b"not json"))
        with self.assertRaises(rc.RemoteConfigError):
            rc.fetch_remote_config(REMOTE_URL, t2, ALLOW, resolver=fakes.public_resolver)


class WorkerRemoteConfigTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.now = 1_800_000_000.0
        self.logs = []
        self.calls = []
        self.payload = {"version": 1,
                        "modules": {"dummy": {"enabled": True, "interval_seconds": 600}},
                        "alerts": {"format_mode": "compact"}}

        def handler(method, url, headers, body, timeout):
            self.calls.append(url)
            return fakes.json_response(self.payload)

        self.transport = fakes.FakeTransport(handler)
        self.dummy = DummyModule({}, transport=self.transport, now_fn=lambda: self.now,
                                 log=self.logs.append)
        self.config = {
            "poll_slice_seconds": 1,
            "modules": {"dummy": {"enabled": True, "interval_seconds": 60}},
            "alerts": {"format_mode": "default"},
            "security": {"allow_hosts": ["raw.githubusercontent.com"]},
            "commands": {"enabled": False},
            "telegram_commands": {"enabled": False},
            "auto_update": {"enabled": False},
            "remote_config": {"enabled": False, "url": REMOTE_URL, "allow_hosts": list(ALLOW),
                              "check_interval_seconds": 300},
        }

    def tearDown(self):
        self.tmp.cleanup()

    def enabled_config(self, **overrides):
        rc_cfg = dict(self.config["remote_config"], enabled=True, **overrides)
        return dict(self.config, remote_config=rc_cfg)

    def build(self, config=None):
        return Worker(config or self.config, {}, self.base, modules={"dummy": self.dummy},
                      transport=self.transport, now_fn=lambda: self.now, sleep_fn=lambda s: None,
                      resolver=fakes.public_resolver, log=self.logs.append,
                      commands_path=self.base / "no-commands.json")

    def test_default_disabled_never_fetches(self):
        w = self.build()
        summary = w.run_once(poll_telegram=False)
        self.assertEqual(self.calls, [])
        self.assertIsNone(summary["remote_config"])
        self.assertIn("원격 설정: 비활성", w.status_text())

    def test_enabled_applies_whitelisted_overrides(self):
        cfg = self.enabled_config()
        w = self.build(cfg)
        self.assertIn("원격 설정: 활성", w.status_text())
        summary = w.run_once(poll_telegram=False)
        self.assertEqual(self.calls, [REMOTE_URL])
        self.assertEqual(summary["remote_config"], "applied")
        self.assertEqual(w.config["modules"]["dummy"]["interval_seconds"], 600)
        self.assertEqual(w.config["alerts"]["format_mode"], "compact")
        self.assertEqual(w.module_cfg("dummy")["interval_seconds"], 600)
        self.assertEqual(w.interval_for("dummy"), 600)
        self.assertEqual(w.state["remote_config"]["last_status"], "applied")
        # 로컬 config 원본은 건드리지 않는다
        self.assertEqual(cfg["modules"]["dummy"]["interval_seconds"], 60)

    def test_remote_switch_off_stops_module_in_same_pass(self):
        self.payload = {"version": 1, "modules": {"dummy": {"enabled": False}}}
        w = self.build(self.enabled_config())
        w.run_once(poll_telegram=False)
        self.assertEqual(w.enabled_module_names(), [])
        self.assertEqual(self.dummy.checks, 0)

    def test_forbidden_key_in_remote_doc_keeps_local_config(self):
        self.payload = {"version": 1,
                        "security": {"allow_hosts": ["evil.example"]},
                        "modules": {"dummy": {"enabled": False}}}
        w = self.build(self.enabled_config())
        summary = w.run_once(poll_telegram=False)
        self.assertEqual(summary["remote_config"], "error")
        self.assertEqual(w.config["security"]["allow_hosts"], ["raw.githubusercontent.com"])
        self.assertTrue(w.config["modules"]["dummy"]["enabled"])
        self.assertEqual(w.state["remote_config"]["last_status"], "error")
        self.assertIn("forbidden key: security", w.state["remote_config"]["last_error"])

    def test_ssrf_url_never_requests(self):
        w = self.build(self.enabled_config(url="https://127.0.0.1/remote-config.json"))
        summary = w.run_once(poll_telegram=False)
        self.assertEqual(self.calls, [])
        self.assertEqual(summary["remote_config"], "error")
        self.assertEqual(w.state["remote_config"]["last_status"], "error")

    def test_check_interval_respected(self):
        w = self.build(self.enabled_config())
        w.run_once(poll_telegram=False)
        w.run_once(poll_telegram=False)
        self.assertEqual(len(self.calls), 1)
        self.now += 301
        w.run_once(poll_telegram=False)
        self.assertEqual(len(self.calls), 2)

    def test_applied_overrides_restored_after_restart(self):
        w = self.build(self.enabled_config())
        w.run_once(poll_telegram=False)
        w2 = self.build(self.enabled_config())
        self.assertEqual(w2.config["modules"]["dummy"]["interval_seconds"], 600)
        self.assertEqual(w2.config["alerts"]["format_mode"], "compact")
        w2.run_once(poll_telegram=False)
        self.assertEqual(len(self.calls), 1)  # 주기 안이라 다시 받지 않는다

    def test_removed_key_reverts_to_local_config(self):
        w = self.build(self.enabled_config())
        w.run_once(poll_telegram=False)
        self.payload = {"version": 1, "alerts": {"format_mode": "compact"}}
        self.now += 301
        w.run_once(poll_telegram=False)
        self.assertEqual(w.config["modules"]["dummy"]["interval_seconds"], 60)
        self.assertEqual(w.config["alerts"]["format_mode"], "compact")

    def test_disabled_remote_config_does_not_apply_cached_overrides(self):
        w = self.build(self.enabled_config())
        w.run_once(poll_telegram=False)
        w2 = self.build(self.config)  # enabled=false
        self.assertEqual(w2.config["modules"]["dummy"]["interval_seconds"], 60)
        self.assertEqual(w2.config["alerts"]["format_mode"], "default")

    def test_toggle_command_switches_module_and_persists(self):
        w = self.build()
        handlers = w._bot_dispatchers()
        reply = handlers["toggle"]("dummy off")
        self.assertIn("꺼짐", reply)
        self.assertEqual(w.enabled_module_names(), [])
        self.assertEqual(w.state["module_toggles"]["dummy"], False)
        w2 = self.build()  # 같은 state.json 으로 재시작해도 유지
        self.assertEqual(w2.enabled_module_names(), [])
        reply = w2._bot_dispatchers()["toggle"]("dummy on")
        self.assertIn("켜짐", reply)
        self.assertEqual(w2.enabled_module_names(), ["dummy"])
        self.assertIn("사용법", w2._bot_dispatchers()["toggle"]("dummy"))
        self.assertIn("알 수 없는 모듈", w2._bot_dispatchers()["toggle"]("nope on"))

    def test_telegram_bot_allows_toggle_command(self):
        from telegram_bot import ALLOWED_BOT_COMMANDS, ARG_BOT_COMMANDS, parse_bot_command
        self.assertIn("toggle", ALLOWED_BOT_COMMANDS)
        self.assertIn("toggle", ARG_BOT_COMMANDS)
        self.assertEqual(parse_bot_command("/toggle ddalkak_watcher off"),
                         ("toggle", "ddalkak_watcher off"))


if __name__ == "__main__":
    unittest.main()

"""modules/widget_update.py — 위젯 1탭 원격 업데이트 폴링 모듈 테스트.

검증 범위:
- 설정 기본값(enabled false · 60초) · config.example.json/DEFAULT_CONFIG 미러 · 잘못된 설정 거부
- 폴링: GET /widget/update-apply/next · Bearer RELAY_TOKEN 헤더 · 204 무동작 ·
  200 + pending:true 만 apply_fn 호출 · 200 형식 불일치·401/429/5xx·타임아웃은 apply 없이 오류만
- 비활성(enabled=false) 이면 네트워크 요청 0회 · apply_fn 0회
- 토큰·URL 이 로그·상태·digest 어디에도 남지 않는다
- worker.py 배선: 기본 비활성 모듈 등록 · enabled=true + 대기 요청일 때만 self_update.apply 호출 ·
  self_update.enabled=false 면 아무 것도 하지 않음 · restart_required → restart_requested 전파
- AST 무해성 검사: eval/exec/os.system/subprocess/shell=True 없음
"""

from __future__ import annotations

import ast
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import worker as worker_mod
from fakes import json_response
from modules import widget_update as wu
from modules.self_update import SelfUpdate, UpdateResult
from security import HttpResponse
from worker import Worker

HERE = Path(__file__).resolve().parent
MODULE_PATH = HERE / "modules" / "widget_update.py"
NOW = 1_800_000_000.0
TOKEN = "relay-test-token-0123456789abcdef"
RELAY_URL = "https://kkabi-remote-web-relay.example.workers.dev"
PENDING_BODY = {"ok": True, "pending": True, "requested_at": 1_800_000_000_000,
                "consumed_at": 1_800_000_003_000}


class RecordingTransport:
    """transport.request 를 기록하는 fake. handler 로 응답/예외를 정한다."""

    def __init__(self, handler=None):
        self.handler = handler or (lambda *a: HttpResponse(204, None, b""))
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
        cfg = wu.load_module_config({})
        self.assertIs(cfg["enabled"], False)
        self.assertEqual(cfg["interval_seconds"], 60)
        self.assertEqual(cfg["relay_url"], "")
        self.assertEqual(cfg["request_timeout_seconds"], 10)
        self.assertEqual(cfg["allow_hosts"], ["workers.dev"])

    def test_input_dict_is_not_mutated(self):
        raw = {"enabled": True, "relay_url": RELAY_URL, "allow_hosts": ["workers.dev"]}
        before = json.dumps(raw, sort_keys=True)
        wu.load_module_config(raw)
        self.assertEqual(json.dumps(raw, sort_keys=True), before)

    def test_invalid_config_rejected(self):
        bad_cases = [
            "yes",
            [],
            {"enabled": "yes"},
            {"interval_seconds": 9},
            {"interval_seconds": 3601},
            {"interval_seconds": True},
            {"request_timeout_seconds": 0},
            {"request_timeout_seconds": 121},
            {"relay_url": 123},
            {"allow_hosts": []},
            {"allow_hosts": "workers.dev"},
            {"allow_hosts": ["https://bad host"]},
        ]
        for bad in bad_cases:
            with self.assertRaises(wu.ModuleConfigError, msg=str(bad)):
                wu.load_module_config(bad)

    def test_config_example_block_matches_defaults(self):
        raw = json.loads((HERE / "config.example.json").read_text(encoding="utf-8"))
        block = raw["modules"]["widget_update"]
        cfg = wu.load_module_config(block)
        self.assertIs(block["enabled"], False)
        self.assertEqual(block["interval_seconds"], 60)
        for key, value in wu.DEFAULTS.items():
            self.assertEqual(cfg[key], value, key)

    def test_worker_default_config_has_disabled_widget_update(self):
        block = worker_mod.DEFAULT_CONFIG["modules"]["widget_update"]
        self.assertIs(block["enabled"], False)
        self.assertEqual(block["interval_seconds"], 60)

    def test_module_disabled_by_default_and_metadata(self):
        module = wu.WidgetUpdateModule()
        self.assertEqual(module.metadata.name, "widget_update")
        self.assertEqual(module.metadata.default_interval_seconds, 60)
        self.assertIs(module.metadata.enabled_by_default, False)
        self.assertFalse(module.enabled({}, {}))
        self.assertTrue(module.enabled({"enabled": True}, {}))

    def test_relay_url_resolution_priority(self):
        cfg = wu.load_module_config({"enabled": True, "relay_url": RELAY_URL})
        self.assertEqual(wu.resolve_relay_url(cfg, {"RELAY_URL": "https://other.workers.dev"}),
                         (RELAY_URL, "config"))
        cfg2 = wu.load_module_config({"enabled": True})
        self.assertEqual(wu.resolve_relay_url(cfg2, {"RELAY_URL": "https://a.workers.dev/",
                                                     "WORKER_BASE_URL": "https://b.workers.dev"}),
                         ("https://a.workers.dev", "RELAY_URL"))
        self.assertEqual(wu.resolve_relay_url(cfg2, {"WORKER_BASE_URL": "https://b.workers.dev"}),
                         ("https://b.workers.dev", "WORKER_BASE_URL"))
        self.assertEqual(wu.resolve_relay_url(cfg2, {}), ("", ""))

    def test_relay_token_resolution(self):
        self.assertEqual(wu.resolve_relay_token({"RELAY_TOKEN": TOKEN}), TOKEN)
        self.assertEqual(wu.resolve_relay_token({"KKABI_REMOTE_RELAY_TOKEN": "legacy"}), "legacy")
        self.assertEqual(wu.resolve_relay_token({}), "")


# --------------------------------------------------------------------------- 폴링


class PollTests(unittest.TestCase):
    def test_poll_204_returns_none(self):
        transport = RecordingTransport(lambda *a: HttpResponse(204, None, b""))
        logs = []
        result = wu.poll_update_request(relay_url=RELAY_URL, token=TOKEN, transport=transport,
                                        log=logs.append)
        self.assertEqual(result, {"result": "none", "status": 204, "error": None})
        self.assertEqual(len(transport.requests), 1)
        req = transport.requests[0]
        self.assertEqual(req["method"], "GET")
        self.assertEqual(req["url"], RELAY_URL + "/widget/update-apply/next")
        self.assertEqual(req["headers"]["Authorization"], f"Bearer {TOKEN}")
        self.assertEqual(req["headers"]["Accept"], "application/json")
        self.assertIsNone(req["body"])
        self.assertEqual(req["timeout"], 10.0)
        self.assertFalse(any(TOKEN in line for line in logs))

    def test_poll_200_pending_true_returns_pending(self):
        transport = RecordingTransport(lambda *a: json_response(PENDING_BODY, 200))
        result = wu.poll_update_request(relay_url=RELAY_URL, token=TOKEN, transport=transport)
        self.assertEqual(result, {"result": "pending", "status": 200, "error": None})

    def test_poll_200_without_pending_true_is_not_pending(self):
        for body in ({"ok": True, "pending": False}, {"ok": True}, {"pending": "true"},
                     [1, 2], None, {}, {"ok": True, "pending": 1}):
            transport = RecordingTransport(lambda *a: json_response(body, 200))
            result = wu.poll_update_request(relay_url=RELAY_URL, token=TOKEN, transport=transport)
            self.assertEqual(result["result"], "error", str(body))
            self.assertEqual(result["error"], "unexpected_response", str(body))

    def test_poll_200_invalid_json_or_too_large_is_error(self):
        transport = RecordingTransport(lambda *a: HttpResponse(200, None, b"not json"))
        result = wu.poll_update_request(relay_url=RELAY_URL, token=TOKEN, transport=transport)
        self.assertEqual(result, {"result": "error", "status": 200, "error": "invalid_response"})

        huge = HttpResponse(200, None, b"x" * (wu.MAX_RESPONSE_BYTES + 1))
        transport = RecordingTransport(lambda *a: huge)
        result = wu.poll_update_request(relay_url=RELAY_URL, token=TOKEN, transport=transport)
        self.assertEqual(result, {"result": "error", "status": 200, "error": "response_too_large"})

        empty = RecordingTransport(lambda *a: HttpResponse(200, None, b""))
        result = wu.poll_update_request(relay_url=RELAY_URL, token=TOKEN, transport=empty)
        self.assertEqual(result["error"], "unexpected_response")

    def test_poll_http_errors_are_swallowed(self):
        for status in (401, 403, 429, 500, 503):
            transport = RecordingTransport(lambda *a, s=status: HttpResponse(s, None, b""))
            logs = []
            result = wu.poll_update_request(relay_url=RELAY_URL, token=TOKEN,
                                            transport=transport, log=logs.append)
            self.assertEqual(result, {"result": "error", "status": status, "error": "http_error"})
            self.assertTrue(any(f"HTTP {status}" in line for line in logs))
            self.assertFalse(any(TOKEN in line for line in logs))

    def test_poll_exception_is_swallowed_and_token_not_logged(self):
        def boom(*_a):
            raise TimeoutError("timed out talking to " + RELAY_URL)
        transport = RecordingTransport(boom)
        logs = []
        result = wu.poll_update_request(relay_url=RELAY_URL, token=TOKEN,
                                        transport=transport, log=logs.append)
        self.assertEqual(result, {"result": "error", "status": None, "error": "TimeoutError"})
        self.assertEqual(len(transport.requests), 1)
        self.assertFalse(any(TOKEN in line for line in logs))
        self.assertFalse(any(RELAY_URL in line for line in logs))

    def test_poll_missing_or_invalid_url_or_token_makes_no_request(self):
        cases = [
            ({"relay_url": "", "token": TOKEN}, "missing_relay_url"),
            ({"relay_url": RELAY_URL, "token": ""}, "missing_token"),
            ({"relay_url": "http://kkabi-remote-web-relay.example.workers.dev", "token": TOKEN},
             "invalid_relay_url"),
            ({"relay_url": "https://evil.example.com", "token": TOKEN}, "invalid_relay_url"),
            ({"relay_url": "https://1.2.3.4", "token": TOKEN}, "invalid_relay_url"),
            ({"relay_url": RELAY_URL + "/path", "token": TOKEN}, "invalid_relay_url"),
        ]
        for kwargs, error in cases:
            transport = RecordingTransport()
            logs = []
            result = wu.poll_update_request(transport=transport, log=logs.append, **kwargs)
            self.assertEqual(result["result"], "error", str(kwargs))
            self.assertEqual(result["error"], error, str(kwargs))
            self.assertEqual(transport.requests, [])
            self.assertFalse(any(TOKEN in line for line in logs))
            self.assertFalse(any(RELAY_URL in line for line in logs))


# --------------------------------------------------------------------------- 모듈


class ModuleTests(unittest.TestCase):
    def setUp(self):
        self.logs = []
        self.env = {"RELAY_TOKEN": TOKEN, "RELAY_URL": RELAY_URL}
        self.calls = []

    def make_module(self, transport, apply_result=None, env=None, apply_fn=None):
        if apply_fn is None:
            def apply_fn():
                self.calls.append("apply")
                return apply_result if apply_result is not None else {"status": "updated",
                                                                       "restart_required": True}
        return wu.WidgetUpdateModule(
            env if env is not None else self.env,
            transport=transport, now_fn=lambda: NOW, log=self.logs.append, apply_fn=apply_fn,
        )

    def test_disabled_makes_no_request_and_does_not_apply(self):
        transport = RecordingTransport()
        module = self.make_module(transport)
        alerts, state = module.check({"enabled": False}, {})
        self.assertEqual(alerts, [])
        self.assertEqual(transport.requests, [])
        self.assertEqual(self.calls, [])
        self.assertEqual(state["poll_count"], 0)

    def test_204_no_pending_does_nothing(self):
        transport = RecordingTransport(lambda *a: HttpResponse(204, None, b""))
        module = self.make_module(transport)
        alerts, state = module.check({"enabled": True}, {})
        self.assertEqual(alerts, [])
        self.assertEqual(len(transport.requests), 1)
        self.assertEqual(self.calls, [])
        self.assertEqual(state["last_result"], "none")
        self.assertEqual(state["last_http_status"], 204)
        self.assertIsNone(state["last_error"])
        self.assertEqual(state["poll_count"], 1)
        self.assertEqual(state["apply_count"], 0)

    def test_200_pending_calls_apply_fn_once(self):
        transport = RecordingTransport(lambda *a: json_response(PENDING_BODY, 200))
        module = self.make_module(transport)
        alerts, state = module.check({"enabled": True}, {"poll_count": 4, "apply_count": 1})
        self.assertEqual(alerts, [])
        self.assertEqual(len(transport.requests), 1)
        self.assertEqual(self.calls, ["apply"])
        self.assertEqual(state["last_result"], "pending")
        self.assertEqual(state["apply_count"], 2)
        self.assertEqual(state["last_apply_status"], "updated")
        self.assertEqual(state["poll_count"], 5)

    def test_200_not_pending_does_not_call_apply(self):
        transport = RecordingTransport(lambda *a: json_response({"ok": True, "pending": False}, 200))
        module = self.make_module(transport)
        _, state = module.check({"enabled": True}, {})
        self.assertEqual(self.calls, [])
        self.assertEqual(state["last_result"], "error")
        self.assertEqual(state["last_error"], "unexpected_response")

    def test_http_error_does_not_call_apply(self):
        transport = RecordingTransport(lambda *a: HttpResponse(401, None, b""))
        module = self.make_module(transport)
        _, state = module.check({"enabled": True}, {})
        self.assertEqual(self.calls, [])
        self.assertEqual(state["last_result"], "error")
        self.assertEqual(state["last_http_status"], 401)
        self.assertEqual(state["last_error"], "http_error")

    def test_transport_exception_is_safe(self):
        def boom(*_a):
            raise ConnectionError("network down " + TOKEN)
        transport = RecordingTransport(boom)
        module = self.make_module(transport)
        _, state = module.check({"enabled": True}, {})
        self.assertEqual(self.calls, [])
        self.assertEqual(state["last_error"], "ConnectionError")
        # 모듈이 직접 받은 log(레드액터 미통과)에도 토큰이 없다(메시지에 예외 원문을 넣지 않는다).
        self.assertFalse(any(TOKEN in line for line in self.logs))
        self.assertFalse(any(TOKEN in json.dumps(state, ensure_ascii=False) for _ in (0,)))

    def test_apply_fn_exception_is_safe(self):
        def bad_apply():
            raise RuntimeError("boom " + TOKEN)
        transport = RecordingTransport(lambda *a: json_response(PENDING_BODY, 200))
        module = self.make_module(transport, apply_fn=bad_apply)
        _, state = module.check({"enabled": True}, {})
        self.assertEqual(state["last_apply_status"], "error")
        self.assertEqual(state["last_result"], "pending")
        self.assertFalse(any(TOKEN in line for line in self.logs))
        self.assertNotIn(TOKEN, json.dumps(state, ensure_ascii=False))

    def test_missing_apply_fn_is_safe(self):
        transport = RecordingTransport(lambda *a: json_response(PENDING_BODY, 200))
        module = wu.WidgetUpdateModule(self.env, transport=transport, now_fn=lambda: NOW,
                                       log=self.logs.append)
        _, state = module.check({"enabled": True}, {})
        self.assertEqual(state["last_apply_status"], "unavailable")
        self.assertTrue(any("apply_fn not configured" in line for line in self.logs))

    def test_missing_token_or_url_makes_no_request(self):
        transport = RecordingTransport()
        module = self.make_module(transport, env={})
        _, state = module.check({"enabled": True}, {})
        self.assertEqual(transport.requests, [])
        self.assertEqual(self.calls, [])
        self.assertEqual(state["last_error"], "missing_token")

        transport = RecordingTransport()
        module = self.make_module(transport, env={"RELAY_TOKEN": TOKEN})
        _, state = module.check({"enabled": True}, {})
        self.assertEqual(transport.requests, [])
        self.assertEqual(state["last_error"], "missing_relay_url")

    def test_config_relay_url_wins_and_allow_hosts_applies(self):
        transport = RecordingTransport(lambda *a: HttpResponse(204, None, b""))
        module = self.make_module(transport)
        _, state = module.check({"enabled": True, "relay_url": RELAY_URL}, {})
        self.assertEqual(state["last_result"], "none")
        self.assertEqual(transport.requests[0]["url"], RELAY_URL + "/widget/update-apply/next")

        transport2 = RecordingTransport()
        module2 = self.make_module(transport2)
        _, state2 = module2.check({"enabled": True, "relay_url": "https://evil.example.com"}, {})
        self.assertEqual(transport2.requests, [])
        self.assertEqual(state2["last_error"], "invalid_relay_url")

    def test_state_and_logs_never_contain_token_or_url(self):
        transport = RecordingTransport(lambda *a: json_response(PENDING_BODY, 200))
        module = self.make_module(transport)
        _, state = module.check({"enabled": True}, {})
        serialized = json.dumps(state, ensure_ascii=False)
        self.assertNotIn(TOKEN, serialized)
        self.assertNotIn(RELAY_URL, serialized)
        self.assertFalse(any(TOKEN in line for line in self.logs))
        self.assertFalse(any(RELAY_URL in line for line in self.logs))

    def test_digest_is_one_line_without_secrets(self):
        module = self.make_module(RecordingTransport(lambda *a: HttpResponse(204, None, b"")))
        module.check({"enabled": True}, {})
        lines = module.digest({"enabled": True})
        self.assertEqual(len(lines), 1)
        self.assertIn("/widget/update-apply/next", lines[0])
        self.assertIn("마지막:", lines[0])
        self.assertNotIn(TOKEN, lines[0])
        self.assertNotIn(RELAY_URL, lines[0])

    def test_last_poll_text(self):
        self.assertEqual(wu.last_poll_text({}), "아직 없음")
        self.assertEqual(wu.last_poll_text({"last_result": "none", "last_http_status": 204}),
                         "대기 없음 (HTTP 204)")
        self.assertEqual(wu.last_poll_text({"last_result": "pending", "last_apply_status": "updated"}),
                         "요청 수신 → apply updated")
        self.assertEqual(wu.last_poll_text({"last_result": "error", "last_error": "http_error",
                                            "last_http_status": 429}),
                         "실패 (http_error) (HTTP 429)")
        self.assertEqual(wu.last_poll_text({"last_result": "error", "last_error": "x" * 100}),
                         "실패")


# --------------------------------------------------------------------------- worker.py 배선


class WorkerWiringTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.logs = []
        self.env_path = self.base / ".env"
        self.env_path.write_text("RELAY_TOKEN=" + TOKEN + "\nRELAY_URL=" + RELAY_URL + "\n",
                                 encoding="utf-8")
        os.chmod(self.env_path, 0o600)

    def build_worker(self, transport, widget_enabled=True, self_update_enabled=False):
        modules_cfg = {name: {"enabled": False} for name in (
            "github_watcher", "ddalkak_watcher", "notion_watcher", "site_health",
            "web_qa", "junior_news", "gitbap_digest", "rate_watch", "status_metrics",
        )}
        modules_cfg["widget_update"] = {"enabled": widget_enabled}
        cfg = {
            "modules": modules_cfg,
            "commands": {"enabled": False},
            "telegram_commands": {"enabled": False},
            "auto_update": {"enabled": False},
            "remote_config": {"enabled": False},
            "self_update": {"enabled": self_update_enabled, "repo_dir": ""},
        }
        path = self.base / "config.json"
        path.write_text(json.dumps(cfg), encoding="utf-8")
        config = worker_mod.load_worker_config(path)
        env = {"RELAY_TOKEN": TOKEN, "RELAY_URL": RELAY_URL}
        worker = Worker(
            config, env, self.base, state_path=self.base / "state.json",
            env_path=self.env_path, commands_path=self.base / "commands.json",
            transport=transport, now_fn=lambda: NOW, log=self.logs.append,
        )
        return worker

    def test_worker_registers_widget_update_module_default_disabled(self):
        transport = RecordingTransport(lambda *a: HttpResponse(204, None, b""))
        worker = self.build_worker(transport, widget_enabled=False)
        module = worker.modules["widget_update"]
        self.assertIsInstance(module, wu.WidgetUpdateModule)
        self.assertIn("widget_update", worker.modules)
        worker.run_once(poll_telegram=False, now=NOW)
        self.assertEqual(transport.requests, [])
        self.assertNotIn("widget_update", worker.enabled_module_names())

    def test_enabled_widget_update_polls_and_204_does_not_apply(self):
        transport = RecordingTransport(lambda *a: HttpResponse(204, None, b""))
        worker = self.build_worker(transport, widget_enabled=True, self_update_enabled=True)
        with mock.patch.object(SelfUpdate, "apply") as patched:
            worker.run_once(poll_telegram=False, now=NOW)
        self.assertEqual(len(transport.requests), 1)
        self.assertEqual(transport.requests[0]["method"], "GET")
        self.assertEqual(transport.requests[0]["url"], RELAY_URL + "/widget/update-apply/next")
        self.assertEqual(patched.call_count, 0)
        self.assertFalse(worker.restart_requested)

    def test_pending_request_calls_self_update_apply_and_sets_restart(self):
        transport = RecordingTransport(lambda *a: json_response(PENDING_BODY, 200))
        worker = self.build_worker(transport, widget_enabled=True, self_update_enabled=True)
        result = UpdateResult("updated", "✅ secret-message-with-token " + TOKEN,
                              restart_required=True, prev_head="1111111", new_head="2222222")
        with mock.patch.object(SelfUpdate, "apply", return_value=result) as patched:
            worker.run_once(poll_telegram=False, now=NOW)
        self.assertEqual(patched.call_count, 1)
        cfg_arg = patched.call_args[0][0]
        self.assertIs(cfg_arg["enabled"], True)
        self.assertTrue(worker.restart_requested)
        su_state = worker.state["self_update"]
        self.assertEqual(su_state["last_status"], "updated")
        self.assertEqual(su_state["last_source"], "widget")
        self.assertIs(su_state["restart_requested"], True)
        self.assertEqual(su_state["restart_pending"]["head"], "2222222")
        mod_state = worker.state["modules"]["widget_update"]
        self.assertEqual(mod_state["last_result"], "pending")
        self.assertEqual(mod_state["last_apply_status"], "updated")
        # apply 메시지 원문·토큰은 로그·상태에 남지 않는다
        self.assertFalse(any(TOKEN in line for line in self.logs))
        self.assertFalse(any("secret-message-with-token" in line for line in self.logs))
        self.assertNotIn(TOKEN, json.dumps(worker.state, ensure_ascii=False))
        saved = json.loads((self.base / "state.json").read_text(encoding="utf-8"))
        self.assertIs(saved["self_update"]["restart_requested"], True)

    def test_pending_request_is_skipped_when_self_update_disabled(self):
        transport = RecordingTransport(lambda *a: json_response(PENDING_BODY, 200))
        worker = self.build_worker(transport, widget_enabled=True, self_update_enabled=False)
        with mock.patch.object(SelfUpdate, "apply") as patched:
            worker.run_once(poll_telegram=False, now=NOW)
        self.assertEqual(patched.call_count, 0)
        self.assertFalse(worker.restart_requested)
        mod_state = worker.state["modules"]["widget_update"]
        self.assertEqual(mod_state["last_apply_status"], "disabled")
        self.assertTrue(any("self_update.enabled=false" in line for line in self.logs))

    def test_apply_exception_does_not_crash_worker(self):
        transport = RecordingTransport(lambda *a: json_response(PENDING_BODY, 200))
        worker = self.build_worker(transport, widget_enabled=True, self_update_enabled=True)
        with mock.patch.object(SelfUpdate, "apply", side_effect=RuntimeError("boom " + TOKEN)):
            worker.run_once(poll_telegram=False, now=NOW)
        mod_state = worker.state["modules"]["widget_update"]
        self.assertEqual(mod_state["last_apply_status"], "error")
        self.assertFalse(any(TOKEN in line for line in self.logs))

    def test_setkey_reload_syncs_widget_update_env(self):
        transport = RecordingTransport(lambda *a: HttpResponse(204, None, b""))
        worker = self.build_worker(transport, widget_enabled=True, self_update_enabled=False)
        worker.env["RELAY_TOKEN"] = "new-token-abcdefghijklmnop"
        worker._reload_after_setkey()
        self.assertEqual(worker.modules["widget_update"].env["RELAY_TOKEN"],
                         "new-token-abcdefghijklmnop")

    def test_widget_update_enabled_via_load_worker_config_default_merge(self):
        transport = RecordingTransport(lambda *a: HttpResponse(204, None, b""))
        cfg = {"modules": {"widget_update": {"enabled": True}},
               "commands": {"enabled": False}, "telegram_commands": {"enabled": False}}
        path = self.base / "min.json"
        path.write_text(json.dumps(cfg), encoding="utf-8")
        config = worker_mod.load_worker_config(path)
        self.assertEqual(config["modules"]["widget_update"]["interval_seconds"], 60)
        self.assertEqual(config["modules"]["widget_update"]["allow_hosts"], ["workers.dev"])


class ModuleSourceSafetyTests(unittest.TestCase):
    def test_module_source_never_uses_shell_subprocess_or_eval(self):
        source = MODULE_PATH.read_text(encoding="utf-8")
        tree = ast.parse(source)
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module.split(".")[0])
        for forbidden in ("subprocess", "os", "shutil", "socket"):
            self.assertNotIn(forbidden, imported)
        compact = source.replace(" ", "")
        self.assertNotIn("shell=True", compact)
        self.assertNotIn("eval(", compact)
        self.assertNotIn("exec(", compact)
        self.assertNotIn("os.system", compact)


if __name__ == "__main__":
    unittest.main()

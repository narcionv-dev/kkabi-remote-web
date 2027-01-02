"""worker.py — 신규 독립 모듈 5종(geo_audit·winner_watch·security_scan·ssl_cert_watch·release_watch) 배선 테스트.

검증 범위:
- 기본 enabled=false(미설정 포함) → 5종 import 0회 · check 0회 · 네트워크 0회 · 예외 0
- DEFAULT_CONFIG · config.example.json 정합성(5종 enabled false · 간격 일치 · 각 모듈 로더 검증 통과)
- worker.py AST: 5종 모듈 top-level import 없음(지연 import 계약)
- enabled=true 각 모듈 → 첫 check 때 지연 import·실행, 요약 ok · 신규 토글 대상 4종은 빈 targets 여도
  실제 기본 대상이 자동 보완되어 실행(winner_watch 는 그대로 빈 targets → 네트워크 0회)
- 한 모듈 오류(설정 오류 · import 실패 · 예기치 못한 예외)를 격리해 다른 모듈·메인 루프 계속
- 시크릿·토큰 원문은 로그·state 에 남지 않는다(기존 redactor 경유)
- /status 모듈 목록에 5종 활성/비활성 표시
- /setkey 등 env 변경 직후 프록시·로드된 실제 모듈 env 동기화
"""

from __future__ import annotations

import ast
import importlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import worker as worker_mod
from modules.base import Alert, BaseModule, ModuleMetadata
from security import HttpResponse
from worker import OPTIN_FIVE_MODULES, OptionalModuleProxy, Worker
import fakes

HERE = Path(__file__).resolve().parent
WORKER_PATH = HERE / "worker.py"
EXAMPLE_PATH = HERE / "config.example.json"
NOW = 1_800_000_000.0
TOKEN = "ghp_" + "A" * 30

OTHER_MODULES = (
    "github_watcher", "ddalkak_watcher", "notion_watcher", "site_health", "web_qa",
    "junior_news", "gitbap_digest", "rate_watch", "mark_watch", "mark_diff",
    "giveaway_watch", "kakao_place", "kakao_memo", "worker_health",
    "status_metrics", "widget_update",
)


class RecordingTransport:
    """transport.request 를 기록하고 항상 200 빈 응답을 돌려주는 fake."""

    def __init__(self):
        self.requests = []

    def request(self, method, url, headers=None, body=None, timeout=15):
        self.requests.append({"method": method, "url": url, "headers": dict(headers or {})})
        return HttpResponse(200, {}, b"")


class _ImportSpy:
    """importlib 대체 — 호출 기록 후 실제 import 는 위임한다."""

    def __init__(self, *, fail_names=()):
        self.names = []
        self.fail_names = set(fail_names)

    def import_module(self, name, *args, **kwargs):
        self.names.append(name)
        if name in self.fail_names:
            raise ImportError("simulated broken module " + TOKEN)
        return importlib.import_module(name, *args, **kwargs)


def _write_config(base: Path, overrides=None) -> Path:
    modules = {name: {"enabled": False} for name in OTHER_MODULES}
    for name, cfg in (overrides or {}).items():
        modules[name] = cfg
    cfg = {
        "modules": modules,
        "commands": {"enabled": False},
        "telegram_commands": {"enabled": False},
        "auto_update": {"enabled": False},
        "remote_config": {"enabled": False},
    }
    path = base / "config.json"
    path.write_text(json.dumps(cfg), encoding="utf-8")
    return path


class _BoomAfterAlert(BaseModule):
    metadata = ModuleMetadata(name="boom_module", title="boom", default_interval_seconds=60,
                              enabled_by_default=True)

    def check(self, config, state):
        return [Alert(key="boom:1", text="boom alert " + TOKEN, module="boom_module")], {"n": 1}

    def on_alerts_sent(self, state, alerts):
        raise RuntimeError("post-send failure " + TOKEN)


class _GoodModule(BaseModule):
    metadata = ModuleMetadata(name="good_module", title="good", default_interval_seconds=60,
                              enabled_by_default=True)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.ran = 0

    def check(self, config, state):
        self.ran += 1
        return [], {"ok": state.get("ok", 0) + 1}


# --------------------------------------------------------------------------- 기본 비활성


class DefaultDisabledTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.logs = []

    def _build(self, config_path: Path, env=None, spy=None):
        config = worker_mod.load_worker_config(config_path)
        transport = RecordingTransport()
        patches = []
        if spy is not None:
            patches.append(mock.patch.object(worker_mod, "importlib", spy))
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        worker = Worker(
            config, env or {}, self.base, state_path=self.base / "state.json",
            env_path=self.base / ".env", commands_path=self.base / "commands.json",
            transport=transport, now_fn=lambda: NOW, log=self.logs.append,
        )
        return worker, transport

    def test_missing_or_false_enabled_skips_import_run_and_network(self):
        path = _write_config(self.base)  # 5종 키 없음 → DEFAULT_CONFIG enabled=false
        spy = _ImportSpy()
        worker, transport = self._build(path, spy=spy)
        self.assertEqual(worker.enabled_module_names(), [])
        for name in OPTIN_FIVE_MODULES:
            self.assertIsInstance(worker.modules[name], OptionalModuleProxy)
            self.assertIsNone(worker.modules[name]._impl)
        summary = worker.run_once(poll_telegram=False, now=NOW)
        self.assertEqual(summary["modules"], {})
        self.assertEqual(transport.requests, [])
        self.assertEqual(spy.names, [])
        self.assertEqual(worker.state.get("error_log"), [])

    def test_non_bool_enabled_is_not_treated_as_enabled(self):
        path = _write_config(self.base, {name: {"enabled": "yes"} for name in OPTIN_FIVE_MODULES})
        spy = _ImportSpy()
        worker, transport = self._build(path, spy=spy)
        self.assertEqual(worker.enabled_module_names(), [])
        worker.run_once(poll_telegram=False, now=NOW)
        self.assertEqual(spy.names, [])
        self.assertEqual(transport.requests, [])

    def test_direct_check_and_run_module_on_disabled_proxy_do_not_import(self):
        path = _write_config(self.base)
        spy = _ImportSpy()
        worker, transport = self._build(path, spy=spy)
        for name in OPTIN_FIVE_MODULES:
            alerts, state = worker.modules[name].check({"enabled": False}, {"keep": 1})
            self.assertEqual(alerts, [])
            self.assertEqual(state, {"keep": 1})
            result = worker.run_module(name)
            self.assertTrue(result["ok"])
            self.assertEqual(result["alerts"], 0)
        self.assertEqual(spy.names, [])
        self.assertEqual(transport.requests, [])

    def test_status_lists_five_modules_as_inactive(self):
        path = _write_config(self.base)
        worker, _transport = self._build(path, spy=_ImportSpy())
        text = worker.status_text()
        for name, (_path, _cls, interval) in OPTIN_FIVE_MODULES.items():
            self.assertIn(f" - {name}: 비활성 · {interval}s · 아직 실행 안 함", text)


# --------------------------------------------------------------------------- 설정 정합성


class ConfigConsistencyTests(unittest.TestCase):
    def test_default_config_has_five_modules_disabled(self):
        for name, (_path, _cls, interval) in OPTIN_FIVE_MODULES.items():
            entry = worker_mod.DEFAULT_CONFIG["modules"][name]
            self.assertIs(entry["enabled"], False)
            self.assertEqual(entry["interval_seconds"], interval)

    def test_config_example_has_five_modules_disabled_and_valid(self):
        example = json.loads(EXAMPLE_PATH.read_text(encoding="utf-8"))
        for name, (module_path, class_name, interval) in OPTIN_FIVE_MODULES.items():
            self.assertIn(name, example["modules"])
            raw = example["modules"][name]
            self.assertIs(raw["enabled"], False)
            self.assertEqual(raw["interval_seconds"], interval)
            module = importlib.import_module(module_path)
            loaded = module.load_module_config(raw)
            self.assertIs(loaded["enabled"], False)
            self.assertEqual(loaded["interval_seconds"], interval)
            cls = getattr(module, class_name)
            self.assertEqual(cls.metadata.default_interval_seconds, interval)
            self.assertIs(cls.metadata.enabled_by_default, False)
            self.assertEqual(cls.metadata.name, name)

    def test_worker_has_no_top_level_import_of_five_modules(self):
        tree = ast.parse(WORKER_PATH.read_text(encoding="utf-8"))
        forbidden = {f"{path.split('.')[-1]}" for path, _cls, _i in OPTIN_FIVE_MODULES.values()}
        for node in tree.body:
            if isinstance(node, ast.ImportFrom) and node.module:
                self.assertNotIn(node.module.split(".")[-1], forbidden, ast.dump(node))
            if isinstance(node, ast.Import):
                for alias in node.names:
                    self.assertNotIn(alias.name.split(".")[-1], forbidden, ast.dump(node))


# --------------------------------------------------------------------------- enabled 시 지연 실행


class EnabledExecutionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.logs = []
        # ssl_cert_watch 는 기본 대상 자동 보완으로 3개 호스트를 검사한다 — 테스트에서는 실제 TLS 연결 대신
        # 가짜 인증서 로더를 쓴다(오프라인·CI 안정성).
        import modules.ssl_cert_watch as ssl_mod
        patcher = mock.patch.object(ssl_mod, "default_cert_loader",
                                    lambda host, port, timeout: {"notAfter": 1_900_000_000})
        patcher.start()
        self.addCleanup(patcher.stop)

    def _build(self, base: Path, name=None, module_cfg=None, env=None, spy=None):
        overrides = {}
        if name is not None:
            overrides[name] = module_cfg if module_cfg is not None else {"enabled": True}
        path = _write_config(base, overrides)
        config = worker_mod.load_worker_config(path)
        transport = RecordingTransport()
        if spy is not None:
            patcher = mock.patch.object(worker_mod, "importlib", spy)
            patcher.start()
            self.addCleanup(patcher.stop)
        worker = Worker(
            config, env or {}, base, state_path=base / "state.json",
            env_path=base / ".env", commands_path=base / "commands.json",
            transport=transport, now_fn=lambda: NOW, log=self.logs.append,
            resolver=fakes.public_resolver,
        )
        return worker, transport

    def test_each_enabled_module_is_lazily_imported_and_executed(self):
        for name, (module_path, class_name, _interval) in OPTIN_FIVE_MODULES.items():
            with self.subTest(module=name):
                base = Path(self.tmp.name) / name
                base.mkdir(parents=True, exist_ok=True)
                spy = _ImportSpy()
                worker, transport = self._build(base, name, spy=spy)
                # init 시점에는 import 하지 않는다.
                self.assertEqual(spy.names, [])
                self.assertEqual(worker.enabled_module_names(), [name])
                summary = worker.run_once(poll_telegram=False, now=NOW)
                self.assertEqual(spy.names, [module_path])
                self.assertTrue(summary["modules"][name]["ok"])
                self.assertEqual(summary["modules"][name]["alerts"], 0)
                impl = worker.modules[name]._impl
                self.assertIsNotNone(impl)
                self.assertEqual(type(impl).__name__, class_name)
                # /flag 1탭 토글 대상 4종은 config.json 에 대상이 비어 있어도 실제 기본 대상으로 실행된다.
                # winner_watch 는 그대로 빈 targets → 네트워크 요청 0회.
                if name == "geo_audit":
                    urls = [r["url"] for r in transport.requests]
                    self.assertIn("https://narcionv-dev.github.io/kkabi-office/", urls)
                    self.assertIn("https://narcion-spec.github.io/option-pro/", urls)
                elif name == "release_watch":
                    urls = [r["url"] for r in transport.requests]
                    self.assertIn("https://api.github.com/repos/narcionv-dev/kkabi-remote-web/releases/latest",
                                  urls)
                    self.assertIn("https://api.github.com/repos/narcionv-dev/kkabi-status-widget-android/releases/latest",
                                  urls)
                elif name == "ssl_cert_watch":
                    self.assertEqual(transport.requests, [])
                    self.assertEqual(worker.state["modules"]["ssl_cert_watch"]["last_summary"]["targets"], 3)
                else:
                    self.assertEqual(transport.requests, [])
                self.assertIn(f" - {name}: 활성 · ", worker.status_text())

    def test_enabled_module_without_valid_targets_runs_and_sets_state(self):
        worker, _transport = self._build(self.base, "winner_watch")
        worker.run_once(poll_telegram=False, now=NOW)
        mod_state = worker.state["modules"]["winner_watch"]
        self.assertIn("updated_at", mod_state)
        self.assertEqual(mod_state["seen_keys"], {})

    def test_module_config_error_is_captured_without_stopping_others(self):
        missing_root = str(self.base / "no-such-root")
        worker, transport = self._build(
            self.base, "security_scan",
            module_cfg={"enabled": True, "root": missing_root, "paths": ["a.py"]},
            env={"GITHUB_TOKEN": TOKEN},
        )
        # winner_watch 도 함께 켜서 오류 모듈 뒤에도 실행되는지 확인
        worker.config["modules"]["winner_watch"] = {"enabled": True}
        summary = worker.run_once(poll_telegram=False, now=NOW)
        self.assertFalse(summary["modules"]["security_scan"]["ok"])
        self.assertIn("root directory not found", summary["modules"]["security_scan"]["error"])
        self.assertTrue(summary["modules"]["winner_watch"]["ok"])
        self.assertEqual(transport.requests, [])
        self.assertTrue(any("security_scan" in line for line in self.logs))
        self.assertFalse(any(TOKEN in line for line in self.logs))
        self.assertNotIn(TOKEN, json.dumps(worker.state, ensure_ascii=False))

    def test_proxy_import_failure_is_isolated(self):
        path = _write_config(self.base, {"geo_audit": {"enabled": True},
                                         "winner_watch": {"enabled": True}})
        config = worker_mod.load_worker_config(path)
        transport = RecordingTransport()
        spy = _ImportSpy(fail_names={"modules.geo_audit"})
        with mock.patch.object(worker_mod, "importlib", spy):
            worker = Worker(
                config, {"GITHUB_TOKEN": TOKEN}, self.base, state_path=self.base / "state.json",
                env_path=self.base / ".env", commands_path=self.base / "commands.json",
                transport=transport, now_fn=lambda: NOW, log=self.logs.append,
            )
            summary = worker.run_once(poll_telegram=False, now=NOW)
        self.assertFalse(summary["modules"]["geo_audit"]["ok"])
        self.assertIn("optional module load failed: geo_audit: ImportError",
                      summary["modules"]["geo_audit"]["error"])
        self.assertTrue(summary["modules"]["winner_watch"]["ok"])
        self.assertFalse(any(TOKEN in line for line in self.logs))
        self.assertNotIn(TOKEN, json.dumps(worker.state, ensure_ascii=False))

    def test_unexpected_exception_outside_check_is_isolated_per_module(self):
        boom = _BoomAfterAlert({}, transport=RecordingTransport(), now_fn=lambda: NOW,
                               log=self.logs.append)
        good = _GoodModule({}, transport=RecordingTransport(), now_fn=lambda: NOW,
                           log=self.logs.append)
        config = worker_mod.load_worker_config(_write_config(self.base))
        worker = Worker(
            config, {"GITHUB_TOKEN": TOKEN}, self.base, state_path=self.base / "state.json",
            env_path=self.base / ".env", commands_path=self.base / "commands.json",
            modules={"boom_module": boom, "good_module": good},
            transport=RecordingTransport(), now_fn=lambda: NOW, log=self.logs.append,
        )
        summary = worker.run_once(poll_telegram=False, now=NOW)
        self.assertFalse(summary["modules"]["boom_module"]["ok"])
        self.assertEqual(summary["modules"]["boom_module"]["error"], "RuntimeError")
        self.assertTrue(summary["modules"]["good_module"]["ok"])
        self.assertEqual(good.ran, 1)
        self.assertFalse(any(TOKEN in line for line in self.logs))
        self.assertNotIn(TOKEN, json.dumps(worker.state, ensure_ascii=False))

    def test_env_sync_updates_proxy_and_loaded_impl(self):
        worker, _transport = self._build(self.base, "release_watch")
        proxy = worker.modules["release_watch"]
        worker.run_once(poll_telegram=False, now=NOW)
        self.assertIsNotNone(proxy._impl)
        worker.env["GITHUB_TOKEN"] = TOKEN
        worker._reload_after_setkey()
        self.assertEqual(proxy.env.get("GITHUB_TOKEN"), TOKEN)
        self.assertEqual(proxy._impl.env.get("GITHUB_TOKEN"), TOKEN)
        # 꺼져 있는 프록시는 env 만 맞추고 import 하지 않는다.
        disabled = worker.modules["geo_audit"]
        self.assertEqual(disabled.env.get("GITHUB_TOKEN"), TOKEN)
        self.assertIsNone(disabled._impl)


if __name__ == "__main__":
    unittest.main()

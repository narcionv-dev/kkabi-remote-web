"""worker.py APK 자동화 배관 테스트 — 기본 비활성 no-op · 옵트인 초기화 · task_state 재개 훅 · 회귀 0."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

import fakes
from modules.base import BaseModule, ModuleMetadata
from modules.build_pipeline import BuildPipeline
from modules.task_state import TaskStateStore
from worker import Worker, load_worker_config


class DummyModule(BaseModule):
    metadata = ModuleMetadata(name="dummy", title="더미", default_interval_seconds=60,
                              enabled_by_default=True)

    def __init__(self, env=None, **kw):
        super().__init__(env, **kw)
        self.checks = 0

    def check(self, config, state):
        self.checks += 1
        state = self.copy_state(state)
        state["count"] = state.get("count", 0) + 1
        return [], state

    def digest(self, config):
        return []


class WorkerBuildPipelineWiringTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.now = 1_800_000_000.0
        self.logs = []
        self.transport = fakes.FakeTransport(lambda *a: fakes.json_response({"ok": True}))
        self.dummy = DummyModule({}, transport=self.transport, now_fn=lambda: self.now,
                                 log=self.logs.append)
        self.base_config = {
            "poll_slice_seconds": 1,
            "modules": {"dummy": {"enabled": True, "interval_seconds": 60}},
            "commands": {"enabled": False},
            "telegram_commands": {"enabled": False},
            "auto_update": {"enabled": False},
            "remote_config": {"enabled": False},
        }

    def tearDown(self):
        self.tmp.cleanup()

    def build(self, config=None, env=None):
        return Worker(config if config is not None else self.base_config, env or {}, self.base,
                      modules={"dummy": self.dummy}, transport=self.transport,
                      now_fn=lambda: self.now, resolver=fakes.public_resolver,
                      log=self.logs.append)

    def _store(self):
        return TaskStateStore(self.base / "state" / "task_state.json", now_fn=lambda: self.now)

    # ------------------------------------------------------------------ 기본 비활성 no-op

    def test_disabled_by_default_is_noop(self):
        w = self.build()
        self.assertIsInstance(w.build_pipeline, BuildPipeline)
        self.assertFalse(w.build_pipeline.enabled)
        self.assertEqual(w.resume_pending_tasks(), [])
        summary = w.run_once(poll_telegram=False)
        self.assertNotIn("task_resume", summary)
        self.assertEqual(self.dummy.checks, 1)
        self.assertFalse((self.base / "state" / "task_state.json").exists())
        self.assertEqual(self.transport.requests, [])
        self.assertNotIn("APK 빌드 파이프라인", w.status_text())

        # 비활성 상태에서는 task_state 파일이 생겨도 읽지 않고 요약에 추가하지 않는다.
        store = self._store()
        store.create("t-pending", repo="narcionv-dev/kkabi-remote-web", description="d")
        store.transition("t-pending", "CODING")
        before = (self.base / "state" / "task_state.json").read_text(encoding="utf-8")
        self.now += 61
        summary = w.run_once(poll_telegram=False)
        self.assertNotIn("task_resume", summary)
        self.assertEqual(self.dummy.checks, 2)
        self.assertEqual(w.resume_pending_tasks(), [])
        self.assertFalse(any("task_state resume" in line for line in self.logs))
        after = (self.base / "state" / "task_state.json").read_text(encoding="utf-8")
        self.assertEqual(before, after)

    # ------------------------------------------------------------------ 옵트인 설정

    def test_enabled_flag_requires_exact_true_and_merges_default(self):
        path = self.base / "config.json"
        path.write_text("{}", encoding="utf-8")
        self.assertIs(load_worker_config(path)["build_pipeline"]["enabled"], False)

        path.write_text(json.dumps({"build_pipeline": {"enabled": "true"}}), encoding="utf-8")
        cfg = load_worker_config(path)
        cfg["commands"] = {"enabled": False}
        cfg["modules"] = {"dummy": {"enabled": True, "interval_seconds": 60}}
        self.assertFalse(self.build(cfg).build_pipeline.enabled)

        path.write_text(json.dumps({"build_pipeline": {"enabled": True, "mode": "full"}}),
                        encoding="utf-8")
        cfg = load_worker_config(path)
        cfg["commands"] = {"enabled": False}
        cfg["modules"] = {"dummy": {"enabled": True, "interval_seconds": 60}}
        w = self.build(cfg)
        self.assertTrue(w.build_pipeline.enabled)
        self.assertEqual(w.build_pipeline.settings["mode"], "full")

    def test_enabled_wiring_initializes_pipeline_and_request_builder(self):
        cfg = dict(self.base_config, build_pipeline={"enabled": True, "mode": "fast"})
        env = {"GITHUB_TOKEN": "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"}
        w = self.build(cfg, env)
        self.assertTrue(w.build_pipeline.enabled)
        self.assertIs(w.build_pipeline.transport, self.transport)
        self.assertEqual(w.build_pipeline.settings["mode"], "fast")
        self.assertIs(w.task_state.redactor, w.redactor)
        self.assertEqual(w.task_state.path, self.base / "state" / "task_state.json")
        req = w.build_request("narcionv-dev/kkabi-remote-web", "feat/x", pr_number=7,
                              commit_sha="abc123")
        self.assertEqual(req.repo, "narcionv-dev/kkabi-remote-web")
        self.assertEqual(req.branch, "feat/x")
        self.assertEqual(req.pr_number, 7)
        self.assertEqual(req.mode, "fast")
        # 초기화·요청 생성만으로는 네트워크 호출 0.
        self.assertEqual(self.transport.requests, [])

    # ------------------------------------------------------------------ task_state 재개 훅

    def test_task_state_resume_hook_returns_pending_actions(self):
        store = self._store()
        store.create("t-code", repo="narcionv-dev/kkabi-remote-web", description="coding")
        store.transition("t-code", "CODING")
        store.create("t-poll", repo="narcionv-dev/kkabi-remote-web", description="building")
        for status in ("CODING", "PATCHED", "VALIDATED", "PR_CREATED", "BUILDING"):
            store.transition("t-poll", status)
        store.update("t-poll", run_id=12345)
        store.create("t-done", repo="narcionv-dev/kkabi-remote-web", description="done")
        for status in ("CODING", "PATCHED", "VALIDATED", "PR_CREATED", "BUILDING",
                       "TESTING", "SUCCESS"):
            store.transition("t-done", status)

        cfg = dict(self.base_config, build_pipeline={"enabled": True})
        w = self.build(cfg)
        summary = w.run_once(poll_telegram=False)
        actions = {item["id"]: item["action"] for item in summary["task_resume"]}
        self.assertEqual(actions, {"t-code": "code", "t-poll": "poll"})
        self.assertTrue(any("task_state resume candidates: 2" in line for line in self.logs))
        self.assertIn("APK 빌드 파이프라인: 활성", w.status_text())
        self.assertEqual(store.get("t-done")["status"], "SUCCESS")
        self.assertEqual([p.name for p in (self.base / "state").iterdir()
                          if ".tmp" in p.name], [])

        # 비활성 워커는 같은 파일이 있어도 재개 훅을 돌리지 않는다.
        w2 = self.build()
        self.now += 61
        summary2 = w2.run_once(poll_telegram=False)
        self.assertNotIn("task_resume", summary2)

    def test_corrupt_task_state_does_not_crash_enabled_worker(self):
        state_file = self.base / "state" / "task_state.json"
        state_file.parent.mkdir(parents=True, exist_ok=True)
        state_file.write_text("{broken", encoding="utf-8")
        w = self.build(dict(self.base_config, build_pipeline={"enabled": True}))
        summary = w.run_once(poll_telegram=False)
        self.assertEqual(summary["task_resume"], [])

    # ------------------------------------------------------------------ 기존 동작 회귀 0

    def test_zero_regression_on_existing_tick_when_disabled(self):
        w = self.build()
        summary = w.run_once(poll_telegram=False)
        self.assertEqual(set(summary.keys()),
                         {"modules", "commands", "paused", "auto_update", "remote_config"})
        self.assertEqual(summary["modules"]["dummy"]["ok"], True)
        self.assertEqual(self.dummy.checks, 1)
        state = json.loads((self.base / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(state["modules"]["dummy"]["count"], 1)
        self.assertNotIn("build_pipeline", state)
        self.assertEqual(self.transport.requests, [])
        text = w.status_text()
        self.assertIn("dummy: 활성 · 60s", text)
        self.assertIn("미니 코더: 비활성", text)


if __name__ == "__main__":
    unittest.main()

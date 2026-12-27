"""PR 회귀 테스트 — 모듈 check 실패(ModuleError/일반 Exception) 시 last_run 갱신·저장으로 쿨다운 적용."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import fakes
from modules.base import BaseModule, Alert, ModuleError, ModuleMetadata
from storage import load_json_state
from worker import Worker, default_worker_state

NOW = 1_800_000_000.0


class FlakyModule(BaseModule):
    metadata = ModuleMetadata(name="flaky", title="flaky", default_interval_seconds=60,
                              enabled_by_default=True)

    def __init__(self, env=None, **kw):
        super().__init__(env, **kw)
        self.calls = 0
        # 각 호출의 동작: "module" → ModuleError, "error" → ValueError, "ok" → 성공
        self.plan = []

    def check(self, config, state):
        self.calls += 1
        action = self.plan.pop(0) if self.plan else "ok"
        if action == "module":
            raise ModuleError("boom-module")
        if action == "error":
            raise ValueError("boom-unexpected")
        return [Alert("k1", "알림", "flaky")], {"v": self.calls}


class WorkerErrorCooldownTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.clock = {"t": NOW}
        self.logs = []
        self.transport = fakes.FakeTransport(
            lambda method, url, headers, body, timeout: fakes.json_response({"ok": True}))
        self.env = {}

    def tearDown(self):
        self.tmp.cleanup()

    def _worker(self, interval=60):
        mod = FlakyModule(self.env, transport=self.transport,
                          now_fn=lambda: self.clock["t"], log=self.logs.append)
        cfg = {
            "poll_slice_seconds": 1,
            "modules": {"flaky": {"enabled": True, "interval_seconds": interval}},
            "commands": {"enabled": False},
            "telegram_commands": {"enabled": False},
            "auto_update": {"enabled": False},
            "handoff": {"enabled": False},
        }
        worker = Worker(cfg, self.env, self.base, modules={"flaky": mod},
                        transport=self.transport, now_fn=lambda: self.clock["t"],
                        sleep_fn=lambda s: None, log=self.logs.append)
        return worker, mod

    def _disk_state(self, worker):
        return load_json_state(worker.state_path, default_worker_state)

    def test_module_error_sets_last_run_and_saves_state(self):
        worker, mod = self._worker()
        mod.plan = ["module"]
        res = worker.run_module("flaky")
        self.assertFalse(res["ok"])
        self.assertEqual(res["error"], "boom-module")
        self.assertEqual(mod.calls, 1)
        self.assertEqual(worker.state["last_run"]["flaky"], NOW)
        self.assertEqual(len(worker.state["error_log"]), 1)
        # run_module 안에서 즉시 저장됨 (run_once 의 끝 저장에 기대지 않음)
        disk = self._disk_state(worker)
        self.assertEqual(disk["last_run"]["flaky"], NOW)
        self.assertEqual(len(disk["error_log"]), 1)

    def test_unexpected_exception_sets_last_run_and_saves_state(self):
        worker, mod = self._worker()
        mod.plan = ["error"]
        res = worker.run_module("flaky")
        self.assertFalse(res["ok"])
        self.assertEqual(res["error"], "ValueError")
        self.assertEqual(mod.calls, 1)
        self.assertEqual(worker.state["last_run"]["flaky"], NOW)
        disk = self._disk_state(worker)
        self.assertEqual(disk["last_run"]["flaky"], NOW)
        self.assertEqual(len(disk["error_log"]), 1)

    def test_failed_module_respects_cooldown_on_next_cycles(self):
        worker, mod = self._worker(interval=60)
        mod.plan = ["module", "module", "module"]
        # 첫 사이클 — 실패 1회
        r1 = worker.run_once(poll_telegram=False, now=NOW)
        self.assertEqual(mod.calls, 1)
        self.assertFalse(r1["modules"]["flaky"]["ok"])
        # ~26초 뒤 다음 루프 — 쿨다운 중이라 재호출 0회
        self.clock["t"] += 26
        r2 = worker.run_once(poll_telegram=False, now=self.clock["t"])
        self.assertEqual(mod.calls, 1)
        self.assertEqual(r2["modules"], {})
        self.assertEqual(worker.due_modules(self.clock["t"]), [])
        disk = self._disk_state(worker)
        self.assertEqual(disk["last_run"]["flaky"], NOW)
        # 60초 경과 후에는 다시 due → 재시도 1회, last_run 도 새 시각으로
        self.clock["t"] = NOW + 60
        r3 = worker.run_once(poll_telegram=False, now=self.clock["t"])
        self.assertEqual(mod.calls, 2)
        self.assertFalse(r3["modules"]["flaky"]["ok"])
        self.assertEqual(worker.state["last_run"]["flaky"], NOW + 60)
        self.assertEqual(self._disk_state(worker)["last_run"]["flaky"], NOW + 60)

    def test_unexpected_exception_cooldown_then_success_resumes(self):
        worker, mod = self._worker(interval=60)
        mod.plan = ["error", "ok"]
        worker.run_once(poll_telegram=False, now=NOW)
        self.assertEqual(mod.calls, 1)
        # 30초 뒤 쿨다운 중 — due 아님
        self.clock["t"] += 30
        self.assertEqual(worker.due_modules(self.clock["t"]), [])
        # 60초 경과 — 이번엔 성공, 정상 경로로 last_run 갱신·모듈 state 저장
        self.clock["t"] = NOW + 60
        res = worker.run_module("flaky")
        self.assertTrue(res["ok"])
        self.assertEqual(mod.calls, 2)
        self.assertEqual(worker.state["last_run"]["flaky"], NOW + 60)
        self.assertEqual(worker.state["modules"]["flaky"], {"v": 2})
        self.assertEqual(self._disk_state(worker)["modules"]["flaky"], {"v": 2})

    def test_due_modules_after_error_waits_full_interval(self):
        worker, mod = self._worker(interval=120)
        mod.plan = ["module"]
        worker.run_module("flaky")
        self.assertEqual(worker.due_modules(NOW + 119.9), [])
        self.assertEqual(worker.due_modules(NOW + 120), ["flaky"])


if __name__ == "__main__":
    unittest.main()

"""modules/task_state.py 테스트 — 상태 전이 · 원자적 저장 · SecretRedactor · crash recovery 조회."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from modules.formatting import make_redactor
from modules.task_state import (
    ALLOWED_TRANSITIONS, TERMINAL_STATUSES, TaskStateError, TaskStateStore,
    TASK_STATUSES, default_state, resume_action, validate_transition,
)

GITHUB_SECRET = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"


class TaskStateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "state" / "task_state.json"
        self.clock = {"now": 1798500000.0}
        self.store = TaskStateStore(self.path, redactor=make_redactor({"GITHUB_TOKEN": GITHUB_SECRET}),
                                    now_fn=lambda: self.clock["now"])

    def tearDown(self):
        self.tmp.cleanup()

    def test_missing_or_corrupt_file_returns_default(self):
        self.assertEqual(self.store.load(), default_state())
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text("{broken", encoding="utf-8")
        self.assertEqual(self.store.load(), default_state())
        self.assertEqual(self.store.pending(), [])

    def test_create_get_and_atomic_file(self):
        task = self.store.create("t-001", repo="narcionv-dev/kkabi-remote-web",
                                 description="다운로드 버튼 추가", files=["app/a.kt"])
        self.assertEqual(task["status"], "PLANNED")
        self.assertEqual(task["files"], ["app/a.kt"])
        self.assertEqual(task["history"][0]["to"], "PLANNED")
        saved = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(saved["tasks"]["t-001"]["description"], "다운로드 버튼 추가")
        self.assertEqual(self.store.get("t-001")["repo"], "narcionv-dev/kkabi-remote-web")
        with self.assertRaises(TaskStateError):
            self.store.create("t-001", repo="r", description="중복")
        for bad in ("../x", "a b", "", "a" * 65):
            with self.assertRaises(TaskStateError):
                self.store.create(bad, repo="r", description="x")

    def test_transition_validation_and_history(self):
        self.store.create("t-1", repo="r", description="d")
        self.assertEqual(self.store.transition("t-1", "CODING")["status"], "CODING")
        self.assertEqual(self.store.transition("t-1", "PATCHED")["status"], "PATCHED")
        self.assertEqual(self.store.transition("t-1", "VALIDATED")["status"], "VALIDATED")
        self.assertEqual(self.store.transition("t-1", "PR_CREATED")["status"], "PR_CREATED")
        self.assertEqual(self.store.transition("t-1", "BUILDING")["status"], "BUILDING")
        self.assertEqual(self.store.transition("t-1", "SUCCESS")["status"], "SUCCESS")
        task = self.store.get("t-1")
        self.assertEqual(len(task["history"]), 7)
        self.assertTrue(TERMINAL_STATUSES >= {"SUCCESS", "HUMAN_REVIEW", "CANCELLED"})
        self.assertEqual(ALLOWED_TRANSITIONS["SUCCESS"], frozenset())
        with self.assertRaises(TaskStateError):
            self.store.transition("t-1", "CODING")
        with self.assertRaises(TaskStateError):
            self.store.transition("missing", "CODING")

    def test_failed_retry_and_human_review_paths(self):
        self.store.create("t-2", repo="r", description="d")
        self.store.transition("t-2", "CODING")
        self.store.transition("t-2", "FAILED", note="LLM 실패")
        self.store.transition("t-2", "RETRYING")
        self.store.transition("t-2", "CODING")
        self.store.transition("t-2", "FAILED")
        self.assertEqual(self.store.transition("t-2", "HUMAN_REVIEW")["status"], "HUMAN_REVIEW")
        with self.assertRaises(TaskStateError):
            validate_transition("HUMAN_REVIEW", "CODING")
        with self.assertRaises(TaskStateError):
            validate_transition("PLANNED", "SUCCESS")
        with self.assertRaises(TaskStateError):
            validate_transition("PLANNED", "BOGUS")
        self.assertEqual(len(TASK_STATUSES), len(set(TASK_STATUSES)))

    def test_update_allowlist_and_pending_recovery_query(self):
        self.store.create("t-3", repo="r", description="d", files=[str(i) for i in range(9)])
        self.assertEqual(len(self.store.get("t-3")["files"]), 5)
        updated = self.store.update("t-3", pr_number=42, branch="bot/x", run_id=777, retries=1)
        self.assertEqual((updated["pr_number"], updated["run_id"], updated["retries"]), (42, 777, 1))
        with self.assertRaises(TaskStateError):
            self.store.update("t-3", status="SUCCESS")
        self.assertEqual([t["id"] for t in self.store.pending()], ["t-3"])
        self.store.create("t-4", repo="r", description="done")
        self.store.transition("t-4", "CANCELLED")
        self.clock["now"] += 5
        self.store.update("t-3", retries=2)
        self.assertEqual([t["id"] for t in self.store.pending()], ["t-3"])
        self.assertEqual([t["id"] for t in self.store.recent(2)], ["t-3", "t-4"])

    def test_secrets_redacted_before_write(self):
        self.store.create("t-5", repo="r", description=f"토큰 {GITHUB_SECRET} 노출")
        self.store.transition("t-5", "CODING", note=f"키 {GITHUB_SECRET}")
        self.store.transition("t-5", "FAILED")
        self.store.update("t-5", error=f"인증 실패 {GITHUB_SECRET}")
        raw = self.path.read_text(encoding="utf-8")
        self.assertNotIn(GITHUB_SECRET, raw)
        task = self.store.get("t-5")
        self.assertIn("***", task["description"])
        self.assertIn("***", task["history"][1]["note"])
        self.assertIn("***", task["error"])


class TaskStateResumeTests(unittest.TestCase):
    def test_resume_action_mapping(self):
        self.assertEqual(resume_action(None), "none")
        self.assertEqual(resume_action({"status": "SUCCESS"}), "none")
        self.assertEqual(resume_action({"status": "BUILDING", "run_id": 55}), "poll")
        self.assertEqual(resume_action({"status": "BUILDING", "run_id": None}), "trigger")
        self.assertEqual(resume_action({"status": "TESTING", "run_id": True}), "trigger")
        self.assertEqual(resume_action({"status": "PR_CREATED"}), "trigger")
        self.assertEqual(resume_action({"status": "PLANNED"}), "code")
        self.assertEqual(resume_action({"status": "FAILED"}), "code")
        self.assertEqual(resume_action({"status": "WHAT"}), "none")


if __name__ == "__main__":
    unittest.main()

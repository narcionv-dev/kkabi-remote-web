"""mini_coder 브랜치 자동 복귀 테스트.

`run_task` 가 `bot/s21-task-*` 브랜치를 만든 뒤 PR 성공·실패·예외 어느 경우에도
원래 브랜치(main 등)로 돌아오는지, 복귀가 실패하거나 작업 트리가 더러울 때는
파괴적 명령(reset --hard / clean -fd) 없이 경고만 남기고 원래 응답을 보존하는지 검증한다.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

import fakes
from modules.mini_coder import CommandResult, DraftPRResult, MiniCoder, Runner

KST = timezone(timedelta(hours=9))
NOW = datetime(2026, 12, 28, 16, 50, 0, tzinfo=KST).timestamp()  # → 20261228-165000
TODAY = "2026-12-28"
GITHUB_SECRET = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
LLM_SECRET = "sk-" + "testsecret0123456789abcdef"


class BranchRunner(Runner):
    """git 브랜치 상태를 흉내내는 목 Runner."""

    def __init__(self, branch="main", *, fail_push=False, fail_commit=False,
                 checkout_fail=False, raise_on_push=False, dirty_after_push=None):
        self.branch = branch
        self.branches = {branch}
        self.fail_push = fail_push
        self.fail_commit = fail_commit
        self.checkout_fail = checkout_fail
        self.raise_on_push = raise_on_push
        self.dirty_after_push = dirty_after_push
        self.dirty = ""
        self.calls = []

    @staticmethod
    def _sub(argv):
        if not argv or argv[0] != "git":
            return "", argv
        idx = 1
        while idx < len(argv) and argv[idx] in ("-C", "-c"):
            idx += 2
        if idx < len(argv):
            return argv[idx], argv[idx + 1:]
        return "", argv

    def run(self, argv, cwd, timeout):
        args = [str(a) for a in argv]
        self.calls.append(args)
        sub, rest = self._sub(args)
        if sub == "symbolic-ref":
            return CommandResult(0, self.branch + "\n", "")
        if sub == "status":
            return CommandResult(0, self.dirty, "")
        if sub == "checkout":
            if "-b" in rest or "-B" in rest:
                flag = "-b" if "-b" in rest else "-B"
                target = rest[rest.index(flag) + 1]
                self.branch = target
                self.branches.add(target)
                return CommandResult(0, "", "")
            target = rest[-1]
            if self.checkout_fail:
                return CommandResult(1, "", "error: checkout failed")
            self.branch = target
            return CommandResult(0, "", "")
        if sub == "commit" and self.fail_commit:
            return CommandResult(1, "", "fake commit failure")
        if sub == "push":
            if self.raise_on_push:
                raise RuntimeError("runner crashed")
            if self.fail_push:
                return CommandResult(1, "", "fake push failure")
            if self.dirty_after_push:
                self.dirty = self.dirty_after_push
            return CommandResult(0, "", "")
        return CommandResult(0, "ok", "")

    def destructive_calls(self):
        return [a for a in self.calls if any(x in a for x in ("reset", "clean"))
                or (a and a[0] == "git" and ("--hard" in a or "-fd" in a))]

    def checkouts_to(self, target):
        out = []
        for a in self.calls:
            sub, rest = self._sub(a)
            if sub == "checkout" and "-b" not in rest and "-B" not in rest and target in rest:
                out.append(a)
        return out


class FakeLLM:
    enabled = True

    def __init__(self, response="", error=None):
        self.response = response
        self.error = error

    def complete(self, prompt, *, system=None, max_tokens=None):
        if self.error is not None:
            raise self.error
        return self.response


class FakeGitHub:
    def __init__(self, error=None):
        self.error = error

    def create_draft_pr(self, repo, *, head, base, title, body):
        if self.error is not None:
            raise self.error
        return DraftPRResult(number=64, url=f"https://github.com/{repo}/pull/64", draft=True)


class BranchRestoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.work = self.base / "work"
        self.work.mkdir()
        (self.work / "app.py").write_text("print('hello')\n", encoding="utf-8")
        self.logs = []
        self.state = {"daily_count": {"date": None, "count": 0}, "last_task": None}
        self.env = {"GITHUB_TOKEN": GITHUB_SECRET, "LLM_API_KEY": LLM_SECRET}
        self.config = {
            "mini_coder": {
                "enabled": True,
                "allowed_repos": {
                    "demo": {"repo": "narcionv-dev/kkabi-remote-web",
                             "test_profile": "py_compile",
                             "work_dir": str(self.work)},
                },
                "max_files": 3,
                "max_patch_bytes": 16384,
                "max_tasks_per_day": 5,
                "open_draft_pr": True,
                "branch_prefix": "bot/s21-task-",
                "timeout_seconds": 120,
            }
        }
        self.llm = FakeLLM(response=json.dumps(
            {"summary": "인사말 수정", "edits": [
                {"path": "app.py", "search": "hello", "replace": "hi"}]}, ensure_ascii=False))

    def tearDown(self):
        self.tmp.cleanup()

    def build(self, runner, github=None, llm=None):
        return MiniCoder(
            self.env, self.config, base_dir=self.base, state=self.state,
            llm_client=self.llm if llm is None else llm,
            transport=fakes.FakeTransport(lambda *a: self.fail("network")),
            now_fn=lambda: NOW, log=self.logs.append, runner=runner,
            github_client=FakeGitHub() if github is None else github,
        )

    # 1) 성공 시 원래 브랜치(main)로 복귀
    def test_success_restores_original_branch_main(self):
        runner = BranchRunner("main")
        out = self.build(runner).handle_command("demo 인사말을 hi 로 바꿔")
        self.assertIn("✅ 미니 코더 완료", out.splitlines()[0], out)
        self.assertEqual(runner.branch, "main")
        restored = runner.checkouts_to("main")
        self.assertTrue(restored, runner.calls)
        # bot 브랜치 checkout(-b) 나중에 main 복귀 checkout 이 온다
        order = [a for a in runner.calls if "checkout" in a]
        self.assertIn("-b", order[1])
        self.assertTrue(any("main" in a for a in order[2:]), order)
        self.assertTrue(any("branch restored" in line for line in self.logs), self.logs)
        self.assertEqual(runner.destructive_calls(), [])

    def test_restores_non_main_original_branch(self):
        runner = BranchRunner("feature-x")
        out = self.build(runner).handle_command("demo 인사말을 hi 로 바꿔")
        self.assertIn("✅ 미니 코더 완료", out.splitlines()[0], out)
        # _prepare_workspace 가 base(main)로 옮긴 뒤 작업을 마치면 원래 브랜치로 돌아온다
        self.assertEqual(runner.branch, "feature-x")

    # 2) 푸시 실패 시에도 원래 브랜치(main)
    def test_push_failure_returns_to_main(self):
        runner = BranchRunner("main", fail_push=True)
        out = self.build(runner).handle_command("demo 인사말 수정")
        self.assertIn("브랜치 푸시 실패", out)
        self.assertEqual(runner.branch, "main")
        self.assertEqual(runner.destructive_calls(), [])

    # 3) LLM 실패 시 브랜치 변화 없음(원래 main 유지)
    def test_llm_failure_leaves_branch_main(self):
        runner = BranchRunner("main")
        llm = FakeLLM(error=RuntimeError("llm down"))
        out = self.build(runner, llm=llm).handle_command("demo 인사말 수정")
        self.assertIn("LLM 호출 실패", out)
        self.assertEqual(runner.branch, "main")
        self.assertFalse(any("-b" in a for a in runner.calls), runner.calls)

    # 4) PR 생성 실패(푸시는 성공) → bot 브랜치에 남지 않고 main 복귀
    def test_pr_creation_failure_restores_main(self):
        runner = BranchRunner("main")
        out = self.build(runner, github=FakeGitHub(error=RuntimeError("api down"))).handle_command(
            "demo 인사말 수정")
        self.assertIn("Draft PR 생성 실패", out)
        self.assertEqual(runner.branch, "main")
        self.assertTrue(runner.checkouts_to("main"))
        self.assertEqual(runner.destructive_calls(), [])

    # 5) 복귀 checkout 실패 → 파괴적 명령 없이 경고만 · 원래 성공 응답 보존
    def test_restore_checkout_failure_warns_only_and_preserves_result(self):
        runner = BranchRunner("main", checkout_fail=True)
        out = self.build(runner).handle_command("demo 인사말을 hi 로 바꿔")
        lines = out.splitlines()
        self.assertEqual(len(lines), 2, out)
        self.assertIn("✅ 미니 코더 완료 — demo", lines[0])
        self.assertIn("Draft PR #64", lines[1])
        self.assertEqual(runner.branch, "bot/s21-task-demo-20261228-165000")
        self.assertTrue(any("[WARN] mini_coder: 브랜치 복귀 실패" in line for line in self.logs),
                        self.logs)
        self.assertEqual(runner.destructive_calls(), [])

    # 6) 복귀 시점에 미커밋 변경이 남아 있으면 checkout 하지 않고 경고만
    def test_dirty_worktree_skips_restore_with_warning(self):
        runner = BranchRunner("main", dirty_after_push=" M app.py\n")
        out = self.build(runner).handle_command("demo 인사말을 hi 로 바꿔")
        self.assertIn("✅ 미니 코더 완료", out.splitlines()[0], out)
        self.assertEqual(runner.branch, "bot/s21-task-demo-20261228-165000")
        self.assertTrue(any("미커밋 변경" in line and "[WARN]" in line for line in self.logs),
                        self.logs)
        self.assertEqual(runner.destructive_calls(), [])

    # 7) 작업 중 예외가 빠져나와도 finally 가 원래 브랜치로 복귀
    def test_unexpected_exception_still_restores_main(self):
        runner = BranchRunner("main", raise_on_push=True)
        out = self.build(runner).handle_command("demo 인사말을 hi 로 바꿔")
        self.assertIn("❌ 미니 코더 실패", out.splitlines()[0], out)
        self.assertEqual(runner.branch, "main")
        self.assertTrue(runner.checkouts_to("main"))
        self.assertEqual(runner.destructive_calls(), [])

    # 8) 가드에서 일찍 거절되면 git 을 호출하지 않는다
    def test_early_reject_does_not_touch_git(self):
        runner = BranchRunner("main")
        out = self.build(runner).handle_command("nope 수정")
        self.assertIn("허용되지 않은 저장소 별칭", out)
        self.assertEqual(runner.calls, [])


if __name__ == "__main__":
    unittest.main()

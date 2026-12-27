"""modules/self_update.py — 텔레그램 `/update` 자체 업데이트·os.execv 재시작 테스트.

- enabled=false 차단 · TELEGRAM_CHAT_ID 불일치 무시(응답 없음)
- /update check : fetch → 새 커밋 수·최신 커밋 1줄 요약 (읽기 전용)
- /update apply : dirty worktree 거부 · ff-only 성공 → unittest → restart_required
                  테스트 실패 시 git reset --hard <prev_head> + 복사 파일 원복 롤백
- 워커 폴더 복사 시 .env · config.json · state.json · commands.json · remote-config.json ·
  *.log 보호 파일 절대 미변경
- shell=False (argv 리스트) 검증 · SecretRedactor 마스킹
- worker.py : restart_requested 플래그를 감지하면 os.execv(sys.executable, [*sys.argv])
  로 같은 인자·환경에서 스스로 재시작. execv 실패 시 안내 로그 + 텔레그램 + exit 75.
- update.sh : bash -n 문법 · ff-only/unittest/reset --hard/보호 파일 목록 정적 확인
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import fakes
import telegram_bot
import worker as worker_mod
from modules import self_update as su
from telegram_bot import ALLOWED_BOT_COMMANDS, TelegramCommandBot
from worker import EXIT_OK, EXIT_RESTART_REQUIRED, Worker

TOKEN = "123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi"
CHAT_ID = "777001"
PREV = "a" * 40
NEW = "b" * 40
NOW = 1_800_000_000.0

BASE_DIR = Path(__file__).resolve().parent


class RepoRunner:
    """git/python 명령을 받아 가짜 저장소 상태를 돌려주는 runner (shell 미사용)."""

    def __init__(self, *, head=PREV, upstream=NEW, count=2, ahead=0, dirty="",
                 branch="main", subject="feat(s21-worker): 새 기능", test_rc=0,
                 test_output="Ran 5 tests in 0.01s\n\nOK", pull_rc=0, reset_rc=0,
                 fetch_rc=0, error_output=""):
        self.head = head
        self.upstream = upstream
        self.count = count
        self.ahead = ahead
        self.dirty = dirty
        self.branch = branch
        self.subject = subject
        self.test_rc = test_rc
        self.test_output = test_output
        self.pull_rc = pull_rc
        self.reset_rc = reset_rc
        self.fetch_rc = fetch_rc
        self.error_output = error_output
        self.calls = []
        self.test_calls = []
        self.resets = []
        self.pulls = []

    def subcommands(self):
        return [c["argv"][3:] for c in self.calls if c["argv"][0] == "git"]

    def __call__(self, argv, *, cwd, timeout, env_extra=None):
        argv = list(argv)
        self.calls.append({"argv": argv, "cwd": Path(cwd), "timeout": timeout})
        if argv[0] != "git":
            self.test_calls.append({"argv": argv, "cwd": Path(cwd), "timeout": timeout})
            return su.CommandResult(self.test_rc, self.test_output)
        sub = argv[3:]
        cmd = sub[0]
        if cmd == "rev-parse":
            if "--is-inside-work-tree" in sub:
                return su.CommandResult(0, "true\n")
            if "--show-toplevel" in sub:
                return su.CommandResult(1, "")
            ref = sub[-1]
            if ref.startswith("HEAD"):
                return su.CommandResult(0, self.head + "\n")
            if "origin/main" in ref:
                return su.CommandResult(0, self.upstream + "\n")
            return su.CommandResult(128, "")
        if cmd == "status":
            return su.CommandResult(0, self.dirty)
        if cmd == "symbolic-ref":
            if not self.branch:
                return su.CommandResult(1, "")
            return su.CommandResult(0, self.branch + "\n")
        if cmd == "fetch":
            if self.fetch_rc != 0:
                return su.CommandResult(self.fetch_rc, self.error_output or "fatal: fetch failed\n")
            return su.CommandResult(0, "")
        if cmd == "pull":
            self.pulls.append(sub)
            if self.pull_rc != 0:
                return su.CommandResult(self.pull_rc, self.error_output or "fatal: Not possible to fast-forward\n")
            self.head = self.upstream
            self.count = 0
            return su.CommandResult(0, "Updating...\n")
        if cmd == "rev-list":
            left, right = sub[-1].split("..")
            if right.startswith("HEAD"):
                return su.CommandResult(0, f"{self.ahead}\n")
            return su.CommandResult(0, f"{self.count}\n")
        if cmd == "log":
            return su.CommandResult(0, self.subject + "\n")
        if cmd == "reset":
            self.resets.append(sub[-1])
            if self.reset_rc == 0:
                self.head = sub[-1]
            return su.CommandResult(self.reset_rc, "")
        return su.CommandResult(0, "")


def make_layout(tmp: Path):
    """워커 폴더(base) + 저장소(repo/tools/s21-worker) 가짜 배치."""
    base = tmp / "worker"
    (base / "modules").mkdir(parents=True)
    (base / ".env").write_text("TELEGRAM_BOT_TOKEN=fake-token-value\nTELEGRAM_CHAT_ID=777001\n", encoding="utf-8")
    os.chmod(base / ".env", 0o600)
    (base / "config.json").write_text('{"keep": "config"}', encoding="utf-8")
    (base / "state.json").write_text('{"keep": "state"}', encoding="utf-8")
    (base / "commands.json").write_text('{"commands": []}', encoding="utf-8")
    (base / "worker.log").write_text("old log line\n", encoding="utf-8")
    (base / "remote-config.json").write_text('{"keep": "remote"}', encoding="utf-8")
    (base / "worker.py").write_text("OLD WORKER\n", encoding="utf-8")
    (base / "modules" / "old.py").write_text("OLD MODULE\n", encoding="utf-8")

    repo = tmp / "repo"
    src = repo / "tools" / "s21-worker"
    (src / "modules").mkdir(parents=True)
    (src / "worker.py").write_text("NEW WORKER v2\n", encoding="utf-8")
    (src / "modules" / "old.py").write_text("NEW MODULE\n", encoding="utf-8")
    (src / "modules" / "added.py").write_text("ADDED MODULE\n", encoding="utf-8")
    (src / ".env.example").write_text("LLM_API_KEY=\n", encoding="utf-8")
    (src / "update.sh").write_text("#!/usr/bin/env bash\necho hi\n", encoding="utf-8")
    os.chmod(src / "update.sh", 0o755)
    # 저장소에 있어도 절대 워커 폴더로 복사하면 안 되는 보호 파일들
    (src / "config.json").write_text("REPO CONFIG — must not copy", encoding="utf-8")
    (src / "state.json").write_text("REPO STATE — must not copy", encoding="utf-8")
    (src / "worker.log").write_text("repo log — must not copy", encoding="utf-8")
    (src / "commands.json").write_text("REPO COMMANDS — must not copy", encoding="utf-8")
    # == worktree 어디에도 복사되지 않아야 할 캐시
    (src / "__pycache__").mkdir()
    (src / "__pycache__" / "worker.cpython-312.pyc").write_bytes(b"\x00\x01")
    return repo, base


def make_cfg(repo: Path, **overrides):
    cfg = {"self_update": {"enabled": True, "repo_dir": str(repo), "remote": "origin",
                           "branch": "main", "git_timeout_seconds": 30,
                           "test_timeout_seconds": 60}}
    cfg["self_update"].update(overrides)
    return cfg


def chat_message(chat_id=CHAT_ID, text="/update check"):
    return {"message_id": 1, "chat": {"id": int(chat_id) if str(chat_id).isdigit() else chat_id},
            "text": text}


class ConfigAndHelperTests(unittest.TestCase):
    def test_default_config_disabled(self):
        cfg = su.load_self_update_config({})
        self.assertIs(cfg["enabled"], False)
        self.assertIs(su.load_self_update_config({"self_update": {}})["enabled"], False)
        self.assertIs(worker_mod.DEFAULT_CONFIG["self_update"]["enabled"], False)
        example = json.loads((BASE_DIR / "config.example.json").read_text(encoding="utf-8"))
        self.assertIs(example["self_update"]["enabled"], False)
        self.assertEqual(example["self_update"]["branch"], "main")

    def test_invalid_config_rejected(self):
        for bad in ({"enabled": "true"}, {"branch": "-x"}, {"branch": "a..b"},
                    {"remote": "origin main"}, {"git_timeout_seconds": 0},
                    {"test_timeout_seconds": True}, {"repo_dir": 5}):
            with self.assertRaises(su.SelfUpdateConfigError):
                su.load_self_update_config({"self_update": bad})

    def test_protected_relative(self):
        for rel in (".env", ".env.local", "config.json", "state.json", "state.json.corrupt",
                    "commands.json", "auto_update_state.json", "worker.log", "worker.pid",
                    "remote-config.json", "modules/__pycache__/x.pyc", "modules/foo.pyc",
                    "run.log", ".update-staging-1/a.py"):
            self.assertTrue(su.is_protected_relative(rel), rel)
        for rel in ("worker.py", ".env.example", "config.example.json", "modules/self_update.py",
                    "update.sh", "test_self_update.py"):
            self.assertFalse(su.is_protected_relative(rel), rel)

    def test_limit_message_at_most_four_lines(self):
        text = "\n".join(f"line {i}" for i in range(10))
        out = su.limit_message(text)
        self.assertEqual(len(out.splitlines()), 4)
        self.assertTrue(len(su.limit_message("x" * 5000)) <= su.MAX_MESSAGE_CHARS)

    def test_default_runner_uses_shell_false_and_argv_list(self):
        completed = subprocess.CompletedProcess(["git"], 0, stdout="ok\n")
        with mock.patch.object(su.subprocess, "run", return_value=completed) as patched:
            result = su.default_runner(["git", "-C", "/tmp", "status"], cwd=Path("/tmp"), timeout=7)
        self.assertEqual(result.returncode, 0)
        args, kwargs = patched.call_args
        self.assertEqual(args[0], ["git", "-C", "/tmp", "status"])
        self.assertIs(kwargs["shell"], False)
        self.assertEqual(kwargs["timeout"], 7)
        self.assertEqual(kwargs["env"]["GIT_TERMINAL_PROMPT"], "0")

    def test_default_runner_timeout_and_oserror(self):
        with mock.patch.object(su.subprocess, "run", side_effect=subprocess.TimeoutExpired(["git"], 3)):
            self.assertEqual(su.default_runner(["git"], cwd=Path("/tmp"), timeout=3).returncode, 124)
        with mock.patch.object(su.subprocess, "run", side_effect=OSError("nope")):
            result = su.default_runner(["git"], cwd=Path("/tmp"), timeout=3)
        self.assertEqual(result.returncode, 127)
        self.assertIn("OSError", result.output)

    def test_module_source_never_uses_shell_true_or_eval(self):
        source = (BASE_DIR / "modules" / "self_update.py").read_text(encoding="utf-8")
        self.assertNotIn("shell=True", source.replace(" ", ""))
        self.assertIn("shell=False", source)
        self.assertNotIn("eval(", source)
        self.assertNotIn("os.system", source)


class GateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)
        self.repo, self.base = make_layout(self.tmp_path)
        self.runner = RepoRunner()
        self.logs = []

    def tearDown(self):
        self.tmp.cleanup()

    def build(self, cfg=None, env=None):
        return su.SelfUpdate(cfg if cfg is not None else make_cfg(self.repo),
                             env if env is not None else {"TELEGRAM_CHAT_ID": CHAT_ID},
                             self.base, log=self.logs.append, runner=self.runner)

    def test_disabled_blocks_check_and_apply(self):
        for cfg in ({}, {"self_update": {"enabled": False, "repo_dir": str(self.repo)}}):
            sv = self.build(cfg)
            for arg in ("check", "apply", ""):
                result = sv.handle_command(arg, chat_message())
                self.assertEqual(result.status, "disabled")
                self.assertIn("self_update.enabled", result.message)
        self.assertEqual(self.runner.calls, [])

    def test_unauthorized_chat_ignored(self):
        sv = self.build()
        for msg in (chat_message("999999"), {"chat": {"id": 1}}, {}, None, "nope"):
            result = sv.handle_command("apply", msg)
            self.assertEqual(result.status, "unauthorized")
            self.assertEqual(result.message, "")
        self.assertEqual(sv.unauthorized_ignored, 5)
        self.assertEqual(self.runner.calls, [])

    def test_missing_chat_id_env_denies(self):
        sv = self.build(env={})
        self.assertEqual(sv.handle_command("check", chat_message()).status, "unauthorized")

    def test_usage_for_unknown_action(self):
        sv = self.build()
        result = sv.handle_command("bogus", chat_message())
        self.assertEqual(result.status, "usage")
        self.assertEqual(self.runner.calls, [])

    def test_bare_update_defaults_to_check(self):
        sv = self.build()
        result = sv.handle_command("", chat_message())
        self.assertEqual(result.status, "check")
        self.assertTrue(any(c[0] == "fetch" for c in self.runner.subcommands()))

    def test_config_error_fails_closed(self):
        sv = self.build({"self_update": {"enabled": True, "branch": "-bad"}})
        result = sv.handle_command("apply", chat_message())
        self.assertEqual(result.status, "config_error")
        self.assertEqual(self.runner.calls, [])


class CheckTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)
        self.repo, self.base = make_layout(self.tmp_path)

    def tearDown(self):
        self.tmp.cleanup()

    def test_check_reports_new_commits_and_subject(self):
        runner = RepoRunner(count=2, subject="feat(s21-worker): 텔레그램 /update 추가")
        sv = su.SelfUpdate(make_cfg(self.repo), {"TELEGRAM_CHAT_ID": CHAT_ID}, self.base, runner=runner)
        result = sv.handle_command("check", chat_message())
        self.assertEqual(result.status, "check")
        self.assertIn("새 커밋 2개", result.message)
        self.assertIn(PREV[:7], result.message)
        self.assertIn(NEW[:7], result.message)
        self.assertIn("feat(s21-worker): 텔레그램 /update 추가", result.message)
        self.assertIn("/update apply", result.message)
        self.assertLessEqual(len(result.message.splitlines()), 4)
        self.assertFalse(result.restart_required)
        self.assertIn(["fetch", "--prune", "origin", "main"], runner.subcommands())
        self.assertEqual(runner.test_calls, [])
        self.assertEqual(runner.pulls, [])

    def test_check_up_to_date(self):
        runner = RepoRunner(head=PREV, upstream=PREV, count=0, ahead=0)
        sv = su.SelfUpdate(make_cfg(self.repo), {"TELEGRAM_CHAT_ID": CHAT_ID}, self.base, runner=runner)
        result = sv.handle_command("check", chat_message())
        self.assertEqual(result.status, "up_to_date")
        self.assertIn("이미 최신", result.message)

    def test_check_reports_local_ahead(self):
        runner = RepoRunner(count=0, ahead=3)
        sv = su.SelfUpdate(make_cfg(self.repo), {"TELEGRAM_CHAT_ID": CHAT_ID}, self.base, runner=runner)
        result = sv.handle_command("check", chat_message())
        self.assertEqual(result.status, "up_to_date")
        self.assertIn("3커밋 앞서", result.message)

    def test_fetch_error_is_redacted(self):
        secret = "ghp_abcdefghijklmnopqrstuvwxyz123456"
        runner = RepoRunner(fetch_rc=128,
                            error_output=f"fatal: unable to access 'https://x-access-token:{secret}@github.com/r.git'\n")
        sv = su.SelfUpdate(make_cfg(self.repo), {"TELEGRAM_CHAT_ID": CHAT_ID}, self.base, runner=runner)
        result = sv.handle_command("check", chat_message())
        self.assertEqual(result.status, "error")
        self.assertNotIn(secret, result.message)
        self.assertIn("git fetch 실패", result.message)
        self.assertEqual(len(result.message.splitlines()), 1)


class ApplyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)
        self.repo, self.base = make_layout(self.tmp_path)

    def tearDown(self):
        self.tmp.cleanup()

    def build(self, runner):
        return su.SelfUpdate(make_cfg(self.repo), {"TELEGRAM_CHAT_ID": CHAT_ID},
                             self.base, runner=runner)

    def protected_snapshot(self):
        names = (".env", "config.json", "state.json", "commands.json", "worker.log", "remote-config.json")
        return {n: (self.base / n).read_bytes() for n in names}

    def test_dirty_worktree_rejected(self):
        runner = RepoRunner(dirty=" M tools/s21-worker/worker.py\n")
        result = self.build(runner).handle_command("apply", chat_message())
        self.assertEqual(result.status, "dirty")
        self.assertIn("깨끗하지 않아", result.message)
        self.assertFalse(result.restart_required)
        self.assertEqual(runner.pulls, [])
        self.assertEqual(runner.test_calls, [])
        self.assertEqual((self.base / "worker.py").read_text(encoding="utf-8"), "OLD WORKER\n")

    def test_wrong_branch_rejected(self):
        runner = RepoRunner(branch="bot/s21-task-1")
        result = self.build(runner).handle_command("apply", chat_message())
        self.assertEqual(result.status, "wrong_branch")
        self.assertEqual(runner.pulls, [])

    def test_local_ahead_rejected(self):
        runner = RepoRunner(count=0, ahead=1)
        result = self.build(runner).handle_command("apply", chat_message())
        self.assertEqual(result.status, "ahead")
        self.assertEqual(runner.pulls, [])

    def test_pull_failure_reports_without_test(self):
        runner = RepoRunner(pull_rc=128)
        result = self.build(runner).handle_command("apply", chat_message())
        self.assertEqual(result.status, "error")
        self.assertIn("ff-only pull 실패", result.message)
        self.assertEqual(runner.test_calls, [])
        self.assertEqual(runner.resets, [])

    def test_apply_success_ff_only_tests_and_restart_flag(self):
        runner = RepoRunner(count=2, test_rc=0, test_output="Ran 5 tests in 0.01s\n\nOK\n")
        before = self.protected_snapshot()
        result = self.build(runner).handle_command("apply", chat_message())
        self.assertEqual(result.status, "updated")
        self.assertTrue(result.restart_required)
        self.assertEqual(result.prev_head, PREV)
        self.assertEqual(result.new_head, NEW)
        self.assertIn("업데이트 적용", result.message)
        self.assertIn("테스트 5개 통과", result.message)
        self.assertIn("재시작", result.message)
        self.assertLessEqual(len(result.message.splitlines()), 4)
        # ff-only pull + unittest 호출 확인
        self.assertEqual([p[:1] for p in runner.pulls], [["pull"]])
        self.assertEqual(runner.pulls[0], ["pull", "--ff-only", "origin", "main"])
        self.assertEqual(len(runner.test_calls), 1)
        test_argv = runner.test_calls[0]["argv"]
        self.assertEqual(test_argv[1:5], ["-m", "unittest", "discover", "-s"])
        self.assertEqual(Path(test_argv[5]), self.base.resolve())
        self.assertEqual(runner.test_calls[0]["cwd"], self.base.resolve())
        self.assertEqual(runner.test_calls[0]["timeout"], 60)
        # 코드 복사 + 보호 파일 불변
        self.assertEqual((self.base / "worker.py").read_text(encoding="utf-8"), "NEW WORKER v2\n")
        self.assertEqual((self.base / "modules" / "added.py").read_text(encoding="utf-8"), "ADDED MODULE\n")
        self.assertTrue((self.base / ".env.example").exists())
        self.assertTrue(os.access(self.base / "update.sh", os.X_OK))
        self.assertEqual(self.protected_snapshot(), before)
        self.assertFalse((self.base / "__pycache__").exists())
        self.assertNotIn("REPO CONFIG", (self.base / "config.json").read_text(encoding="utf-8"))

    def test_test_failure_rolls_back_head_and_files(self):
        runner = RepoRunner(count=2, test_rc=1,
                            test_output="ERROR: test_x (test_a.Bad)\nRan 5 tests in 0.01s\n\nFAILED (errors=1)\n")
        before = self.protected_snapshot()
        result = self.build(runner).handle_command("apply", chat_message())
        self.assertEqual(result.status, "rolled_back")
        self.assertFalse(result.restart_required)
        self.assertIn("롤백", result.message)
        self.assertIn("ERROR: test_x", result.message)
        self.assertLessEqual(len(result.message.splitlines()), 4)
        self.assertEqual(runner.resets, [PREV])
        # 복사한 파일 원복: 기존 파일은 옛 내용, 새로 추가된 파일은 삭제
        self.assertEqual((self.base / "worker.py").read_text(encoding="utf-8"), "OLD WORKER\n")
        self.assertEqual((self.base / "modules" / "old.py").read_text(encoding="utf-8"), "OLD MODULE\n")
        self.assertFalse((self.base / "modules" / "added.py").exists())
        self.assertFalse((self.base / "update.sh").exists())
        self.assertFalse((self.base / ".env.example").exists())
        self.assertEqual(self.protected_snapshot(), before)

    def test_test_timeout_rolls_back(self):
        runner = RepoRunner(count=1, test_rc=124, test_output="timeout after 60s\n")
        result = self.build(runner).handle_command("apply", chat_message())
        self.assertEqual(result.status, "rolled_back")
        self.assertIn("시간 초과", result.message)
        self.assertEqual(runner.resets, [PREV])

    def test_up_to_date_without_changes_skips_tests(self):
        runner = RepoRunner(head=PREV, upstream=PREV, count=0, ahead=0)
        # base_dir == repo/tools/s21-worker (저장소 안에서 직접 실행) — 복사할 파일 없음
        sv = su.SelfUpdate(make_cfg(self.repo), {"TELEGRAM_CHAT_ID": CHAT_ID},
                           self.repo / "tools" / "s21-worker", runner=runner)
        result = sv.handle_command("apply", chat_message())
        self.assertEqual(result.status, "up_to_date")
        self.assertFalse(result.restart_required)
        self.assertEqual(runner.test_calls, [])
        self.assertEqual(runner.resets, [])
        self.assertEqual(runner.pulls, [])

    def test_in_place_worker_skips_copy(self):
        runner = RepoRunner(count=1, test_rc=0, test_output="Ran 3 tests in 0.01s\n\nOK\n")
        sv = su.SelfUpdate(make_cfg(self.repo), {"TELEGRAM_CHAT_ID": CHAT_ID},
                           self.repo / "tools" / "s21-worker", runner=runner)
        result = sv.handle_command("apply", chat_message())
        self.assertEqual(result.status, "updated")
        self.assertTrue(result.restart_required)
        self.assertNotIn("파일", result.message)
        self.assertEqual(len(runner.test_calls), 1)
        self.assertEqual(runner.test_calls[0]["cwd"], (self.repo / "tools" / "s21-worker").resolve())

    def test_sync_refuses_symlink_target(self):
        runner = RepoRunner(count=1)
        victim = self.tmp_path / "victim.txt"
        victim.write_text("VICTIM", encoding="utf-8")
        (self.base / "worker.py").unlink()
        (self.base / "worker.py").symlink_to(victim)
        result = self.build(runner).handle_command("apply", chat_message())
        self.assertEqual(result.status, "rolled_back")
        self.assertIn("심볼릭 링크", result.message)
        self.assertIn("롤백 완료", result.message)
        self.assertFalse(result.restart_required)
        self.assertEqual(runner.resets, [PREV])
        self.assertEqual(victim.read_text(encoding="utf-8"), "VICTIM")
        self.assertEqual(runner.test_calls, [])
        # 부분 복사된 파일도 원복
        self.assertEqual((self.base / "modules" / "old.py").read_text(encoding="utf-8"), "OLD MODULE\n")
        self.assertFalse((self.base / "modules" / "added.py").exists())


class WorkerRestartTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)
        self.repo, self.base = make_layout(self.tmp_path)
        self.logs = []
        self.runner = RepoRunner(count=2, test_rc=0, test_output="Ran 9 tests in 0.01s\n\nOK\n")
        self.env = {"TELEGRAM_BOT_TOKEN": TOKEN, "TELEGRAM_CHAT_ID": CHAT_ID}
        self.config = {
            "poll_slice_seconds": 0.1,
            "modules": {},
            "commands": {"enabled": True, "commands_file": "commands.json"},
            "telegram_commands": {"enabled": True},
            "auto_update": {"enabled": False},
            "self_update": {"enabled": True, "repo_dir": str(self.repo),
                            "git_timeout_seconds": 30, "test_timeout_seconds": 60},
        }

    def tearDown(self):
        self.tmp.cleanup()

    def build(self, state=None):
        if state is not None:
            (self.base / "state.json").write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        transport = fakes.FakeTransport(lambda *a: fakes.json_response({"ok": True, "result": []}))
        w = Worker(self.config, self.env, self.base, modules={}, transport=transport,
                   now_fn=lambda: NOW, sleep_fn=lambda s: None, log=self.logs.append)
        w.self_update.runner = self.runner
        return w

    def read_state(self):
        return json.loads((self.base / "state.json").read_text(encoding="utf-8"))

    def test_handle_update_apply_sets_restart_flag_and_persists(self):
        w = self.build()
        reply = w.handle_update("apply", chat_message())
        self.assertIn("업데이트 적용", reply)
        self.assertTrue(w.restart_requested)
        state = self.read_state()
        self.assertIs(state["self_update"]["restart_requested"], True)
        self.assertEqual(state["self_update"]["restart_pending"]["head"], NEW)
        self.assertEqual(state["self_update"]["last_status"], "updated")
        # .env · config.json 은 손대지 않는다
        self.assertIn("fake-token-value", (self.base / ".env").read_text(encoding="utf-8"))
        self.assertNotIn("self_update", (self.base / "config.json").read_text(encoding="utf-8"))

    def test_handle_update_wrong_chat_returns_empty_and_does_nothing(self):
        w = self.build()
        reply = w.handle_update("apply", chat_message("999999"))
        self.assertEqual(reply, "")
        self.assertFalse(w.restart_requested)
        self.assertEqual(self.runner.calls, [])

    def test_handle_update_disabled_config(self):
        self.config["self_update"]["enabled"] = False
        w = self.build()
        reply = w.handle_update("apply", chat_message())
        self.assertIn("self_update.enabled", reply)
        self.assertFalse(w.restart_requested)
        self.assertEqual(self.runner.calls, [])

    def test_run_forever_execv_restarts_with_same_argv_after_apply(self):
        w = self.build()
        execv_calls = []
        w.execv_fn = lambda executable, argv: execv_calls.append((executable, list(argv)))
        once_calls = {"n": 0}

        def fake_once(**_kw):
            once_calls["n"] += 1
            if once_calls["n"] == 1:
                w.handle_update("apply", chat_message())
            return {}
        w.run_once = fake_once
        rc = w.run_forever(max_iterations=3)
        self.assertEqual(rc, EXIT_OK)
        self.assertEqual(once_calls["n"], 1)  # apply 직후 바로 재시작
        self.assertEqual(len(execv_calls), 1)
        executable, argv = execv_calls[0]
        self.assertEqual(executable, sys.executable or "python3")
        self.assertEqual(argv, [sys.executable or "python3", *sys.argv])
        # 재시작 직전 플래그를 지워 새 프로세스가 무한 재시작하지 않게 한다
        self.assertFalse(w.restart_requested)
        self.assertIs(self.read_state()["self_update"]["restart_requested"], False)
        self.assertEqual(self.logs.count("[INFO] /update restart requested — execv"), 1)

    def test_persisted_restart_flag_resumes_execv_on_new_worker(self):
        state = {"version": 2, "modules": {},
                 "self_update": {"restart_requested": True,
                                 "restart_pending": {"head": NEW, "at": NOW}}}
        w = self.build(state=state)
        self.assertTrue(w.restart_requested)
        execv_calls = []
        w.execv_fn = lambda executable, argv: execv_calls.append(argv)
        once_calls = {"n": 0}
        w.run_once = lambda **_kw: once_calls.__setitem__("n", once_calls["n"] + 1) or {}
        rc = w.run_forever(max_iterations=2)
        self.assertEqual(rc, EXIT_OK)
        self.assertEqual(once_calls["n"], 0)  # 첫 실행 대신 바로 os.execv
        self.assertEqual(len(execv_calls), 1)
        saved = self.read_state()["self_update"]
        self.assertIs(saved["restart_requested"], False)
        self.assertIsNone(saved["restart_pending"])
        self.assertTrue(any("self-update restart ok" in line for line in self.logs))
        self.assertTrue(any("재시작 완료" in text and NEW[:7] in text for text in w.emitted))

    def test_execv_failure_logs_guidance_and_returns_75(self):
        env_before = (self.base / ".env").read_bytes()
        config_before = (self.base / "config.json").read_bytes()
        w = self.build()

        def failing_execv(executable, argv):
            raise OSError("execv failed")
        w.execv_fn = failing_execv
        w.restart_requested = True
        rc = w.run_forever(max_iterations=1)
        self.assertEqual(rc, EXIT_RESTART_REQUIRED)
        self.assertTrue(any("self-update restart failed: OSError" in line for line in self.logs))
        self.assertTrue(any("다시 실행" in text for text in w.emitted))
        self.assertEqual((self.base / ".env").read_bytes(), env_before)
        self.assertEqual((self.base / "config.json").read_bytes(), config_before)
        # 실패 시에도 플래그는 지워 무한 루프하지 않는다
        self.assertFalse(w.restart_requested)

    def test_once_mode_returns_75_when_restart_requested(self):
        import contextlib
        import io
        cfg_path = self.tmp_path / "once-config.json"
        cfg = {"modules": {name: {"enabled": False} for name in (
            "github_watcher", "ddalkak_watcher", "notion_watcher", "site_health",
            "web_qa", "junior_news", "gitbap_digest", "rate_watch")},
            "commands": {"enabled": False}, "telegram_commands": {"enabled": False}}
        cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
        env_path = self.tmp_path / "once.env"
        env_path.write_text("", encoding="utf-8")
        os.chmod(env_path, 0o600)
        state_path = self.tmp_path / "once-state.json"
        state_path.write_text(json.dumps({"version": 2, "modules": {},
                                          "self_update": {"restart_requested": True}}),
                             encoding="utf-8")
        from unittest import mock
        tmp_lock = self.tmp_path / "worker.lock"
        buf = io.StringIO()
        with mock.patch.object(worker_mod, "lock_path_for", return_value=tmp_lock):
            with contextlib.redirect_stdout(buf):
                rc = worker_mod.main(["--config", str(cfg_path), "--env", str(env_path),
                                      "--state", str(state_path), "--once"])
            self.assertEqual(rc, EXIT_RESTART_REQUIRED, buf.getvalue())
            # restart_requested 가 없으면 --once 는 정상 종료(0)
            state_path.write_text(json.dumps({"version": 2, "modules": {}}), encoding="utf-8")
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(worker_mod.main(["--config", str(cfg_path), "--env", str(env_path),
                                                  "--state", str(state_path), "--once"]), EXIT_OK)

    def test_status_text_shows_self_update_state(self):
        w = self.build()
        text = w.status_text()
        self.assertIn("자기 업데이트(/update): 활성", text)
        self.config["self_update"]["enabled"] = False
        w2 = self.build()
        self.assertIn("자기 업데이트(/update): 비활성", w2.status_text())


class TelegramUpdateHookTests(unittest.TestCase):
    def build_bot(self, batches=None):
        world = {"requests": []}

        def handler(method, url, headers, body, timeout):
            from urllib import parse as urlparse
            action = urlparse.urlsplit(url).path.rsplit("/", 1)[-1]
            world["requests"].append({"action": action, "url": url, "body": body})
            if action == "getUpdates":
                return fakes.json_response({"ok": True, "result": list(batches or [])})
            return fakes.json_response({"ok": True, "result": {"message_id": 1}})
        return TelegramCommandBot(TOKEN, CHAT_ID, transport=fakes.FakeTransport(handler),
                                  log=lambda m: None), world

    def test_update_allowed_and_message_passed_to_handler(self):
        self.assertIn("update", ALLOWED_BOT_COMMANDS)
        self.assertIn("update", telegram_bot.ARG_BOT_COMMANDS)
        bot, _ = self.build_bot()
        self.assertIn("/update", bot._help_text())
        calls = []

        def handler(arg, message):
            calls.append((arg, message))
            return "update reply"

        msg = chat_message(text="/update apply")
        handled, reply = bot.dispatch(msg, {"update": handler})
        self.assertTrue(handled)
        self.assertEqual(reply, "update reply")
        self.assertEqual(calls[0][0], "apply")
        self.assertIs(calls[0][1], msg)
        handled, _ = bot.dispatch(chat_message(text="/update"), {"update": handler})
        self.assertTrue(handled)
        self.assertEqual(calls[1][0], "")

    def test_poll_once_ignores_update_from_other_chat(self):
        bot, world = self.build_bot([{"update_id": 1,
                                      "message": {"message_id": 1, "chat": {"id": 999},
                                                  "text": "/update apply"}}])
        calls = []
        bot.poll_once({}, {"update": lambda *a: calls.append(a) or "x"})
        self.assertEqual(calls, [])
        self.assertFalse(any(r["action"] == "sendMessage" for r in world["requests"]))

    def test_poll_once_dispatches_authorized_update(self):
        bot, world = self.build_bot([{"update_id": 7,
                                      "message": {"message_id": 7, "chat": {"id": int(CHAT_ID)},
                                                  "text": "/update check"}}])
        calls = []
        bot.poll_once({}, {"update": lambda arg, message: calls.append((arg, message)) or "✅ 최신"})
        self.assertEqual(calls[0][0], "check")
        self.assertEqual(calls[0][1]["chat"]["id"], int(CHAT_ID))
        sends = [r["body"]["text"] for r in world["requests"] if r["action"] == "sendMessage"]
        self.assertEqual(sends, ["✅ 최신"])


class UpdateShStaticTests(unittest.TestCase):
    def setUp(self):
        self.path = BASE_DIR / "update.sh"
        self.text = self.path.read_text(encoding="utf-8")

    def test_script_exists_and_executable(self):
        self.assertTrue(self.path.is_file())
        self.assertTrue(os.access(self.path, os.X_OK))
        self.assertTrue(self.text.startswith("#!/usr/bin/env bash"))

    def test_script_has_required_safety_steps(self):
        for needle in ("--ff-only", "git -C \"$REPO_DIR\" fetch", "unittest discover",
                       "reset --hard", "is_protected", ".env", "config.json", "state.json",
                       "commands.json", "worker.log", "remote-config.json",
                       "SIGTERM", "SIGKILL", "run_watchdog.py", "nohup python3 worker.py"):
            self.assertIn(needle, self.text, needle)
        self.assertNotIn("eval ", self.text)
        self.assertNotIn("eval(", self.text)
        self.assertNotIn("shell=True", self.text)

    def test_bash_syntax(self):
        bash = subprocess.run(["bash", "--version"], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if bash.returncode != 0:
            self.skipTest("bash not available")
        result = subprocess.run(["bash", "-n", str(self.path)], stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True, shell=False)
        self.assertEqual(result.returncode, 0, result.stdout)

    def test_branch_and_remote_reject_option_like_or_invalid_values(self):
        bash = subprocess.run(["bash", "--version"], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if bash.returncode != 0:
            self.skipTest("bash not available")
        bad_values = ["--upload-pack=evil", "-o", "main branch", "a..b", "main/", "a//b", "가나다"]
        for flag in ("--branch", "--remote"):
            for value in bad_values:
                with self.subTest(flag=flag, value=value):
                    result = subprocess.run(["bash", str(self.path), flag, value],
                                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                            text=True, shell=False)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("잘못된", result.stdout)
                    self.assertNotIn("git fetch", result.stdout)
        # 정상적인 ref(main·origin)은 검증을 통과한다(--help 로 즉시 종료)
        ok = subprocess.run(["bash", str(self.path), "--branch", "main", "--remote", "origin",
                             "--help"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, shell=False)
        self.assertEqual(ok.returncode, 0, ok.stdout)


if __name__ == "__main__":
    unittest.main()

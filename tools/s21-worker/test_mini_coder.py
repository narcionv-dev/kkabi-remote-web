"""modules/mini_coder.py 테스트 — 가드 fail-closed · 정확 치환 · 검증 게이트 · Draft PR · 비밀값 비노출.

외부 네트워크·실제 git 푸시 없음 — Runner / GitHubClient / LLMClient 를 전부 목(mock)으로 바꾼다.
"""

from __future__ import annotations

import copy
import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

import fakes
import worker as worker_mod
from modules.mini_coder import (
    CommandResult, DEFAULT_MINI_CODER_CONFIG, DraftPRResult, GitHubClient, MAX_PR_BODY_BYTES, MiniCoder,
    MiniCoderError, Runner, SubprocessRunner, TEST_PROFILES, USAGE_TEXT, Workspace,
    apply_plan, build_profile_command, build_settings, is_protected_branch,
    make_branch_name, parse_llm_plan, truncate_utf8, validate_edit_path,
)
from telegram_bot import ALLOWED_BOT_COMMANDS, TelegramCommandBot

KST = timezone(timedelta(hours=9))
NOW = datetime(2026, 12, 26, 7, 30, 0, tzinfo=KST).timestamp()  # → 20261226-073000
TODAY = "2026-12-26"
GITHUB_SECRET = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
LLM_SECRET = "sk-" + "testsecret0123456789abcdef"

_UNSET = object()


class FakeRunner(Runner):
    def __init__(self, fail=None):
        self.calls = []
        self.fail = fail or (lambda argv: False)

    def run(self, argv, cwd, timeout):
        args = [str(a) for a in argv]
        self.calls.append({"argv": args, "cwd": str(cwd), "timeout": timeout})
        if self.fail(args):
            return CommandResult(1, "", "fake failure")
        return CommandResult(0, "ok", "")

    def subcommands(self):
        out = []
        for call in self.calls:
            argv = call["argv"]
            if os.path.basename(argv[0]) != "git":
                out.append(os.path.basename(argv[0]))
                continue
            if len(argv) > 1 and argv[1] == "clone":
                out.append("clone")
                continue
            idx = 2
            while idx < len(argv) and argv[idx] in ("-C", "-c"):
                idx += 2
            out.append(argv[idx] if idx < len(argv) else "")
        return out

    def args_with(self, subcommand):
        found = []
        for call in self.calls:
            argv = call["argv"]
            if os.path.basename(argv[0]) == "git" and subcommand in argv[2:]:
                found.append(argv)
            elif os.path.basename(argv[0]) != "git" and subcommand in argv:
                found.append(argv)
        return found


class FakeLLM:
    def __init__(self, response="", *, enabled=True, error=None):
        self.enabled = enabled
        self.response = response
        self.error = error
        self.prompts = []

    def complete(self, prompt, *, system=None, max_tokens=None):
        self.prompts.append({"prompt": prompt, "system": system})
        if self.error is not None:
            raise self.error
        return self.response


class FakeGitHub:
    def __init__(self, number=7, draft=True):
        self.number = number
        self.draft = draft
        self.calls = []

    def create_draft_pr(self, repo, *, head, base, title, body):
        self.calls.append({"repo": repo, "head": head, "base": base,
                           "title": title, "body": body})
        return DraftPRResult(number=self.number,
                             url=f"https://github.com/{repo}/pull/{self.number}",
                             draft=self.draft)


class MiniCoderTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.work = self.base / "work"
        self.work.mkdir()
        (self.work / "app.py").write_text("print('hello')\n", encoding="utf-8")
        (self.work / "note.txt").write_text("alpha\nbeta\n", encoding="utf-8")
        self.logs = []
        self.save_calls = 0
        self.runner = FakeRunner()
        self.github = FakeGitHub()
        self.llm = FakeLLM()
        self.state = {"daily_count": {"date": None, "count": 0}, "last_task": None}
        self.env = {"GITHUB_TOKEN": GITHUB_SECRET, "LLM_API_KEY": LLM_SECRET}
        self.config = {
            "mini_coder": {
                "enabled": True,
                "allowed_repos": {
                    "demo": {"repo": "narcionv-dev/kkabi-remote-web",
                             "test_profile": "python_unittest",
                             "work_dir": str(self.work)},
                },
                "allowed_path_prefixes": [],
                "max_files": 3,
                "max_patch_bytes": 16384,
                "max_tasks_per_day": 5,
                "open_draft_pr": True,
                "branch_prefix": "bot/s21-task-",
                "timeout_seconds": 120,
            }
        }

    def tearDown(self):
        self.tmp.cleanup()

    def save(self):
        self.save_calls += 1

    def edit(self, path="app.py", search="hello", replace="hi"):
        return {"path": path, "search": search, "replace": replace}

    def plan_json(self, edits=None, summary="인사말 수정"):
        data = {"summary": summary,
                "edits": [self.edit()] if edits is None else edits}
        return json.dumps(data, ensure_ascii=False)

    def build(self, *, config=None, llm=_UNSET, no_llm=False, runner=None,
              github=None, env=None, state=None):
        if no_llm:
            llm_client = None
        elif llm is _UNSET:
            llm_client = self.llm
        else:
            self.llm = llm
            llm_client = llm
        cfg = self.config if config is None else config
        return MiniCoder(
            self.env if env is None else env, cfg,
            base_dir=self.base, state=self.state if state is None else state,
            llm_client=llm_client, transport=fakes.FakeTransport(lambda *a: self.fail("network")),
            now_fn=lambda: NOW, log=self.logs.append,
            runner=self.runner if runner is None else runner,
            github_client=self.github if github is None else github,
            save_fn=self.save,
        )

    def test_config_defaults(self):
        self.assertIs(DEFAULT_MINI_CODER_CONFIG["enabled"], False)
        self.assertEqual(DEFAULT_MINI_CODER_CONFIG["allowed_repos"], {})
        self.assertEqual(DEFAULT_MINI_CODER_CONFIG["allowed_path_prefixes"], [])
        self.assertEqual(DEFAULT_MINI_CODER_CONFIG["max_files"], 5)
        self.assertEqual(DEFAULT_MINI_CODER_CONFIG["max_patch_bytes"], 16384)
        self.assertEqual(DEFAULT_MINI_CODER_CONFIG["max_tasks_per_day"], 20)
        self.assertIs(DEFAULT_MINI_CODER_CONFIG["open_draft_pr"], True)
        self.assertEqual(DEFAULT_MINI_CODER_CONFIG["branch_prefix"], "bot/s21-task-")
        self.assertEqual(DEFAULT_MINI_CODER_CONFIG["timeout_seconds"], 120)
        self.assertEqual(set(TEST_PROFILES), {"python_unittest", "py_compile"})

    def test_usage_two_lines_when_no_args(self):
        coder = self.build()
        out = coder.handle_command("")
        self.assertEqual(out, USAGE_TEXT)
        self.assertEqual(len(out.splitlines()), 2)
        self.assertEqual(coder.handle_command("demo"), USAGE_TEXT)
        self.assertEqual(coder.handle_command("   "), USAGE_TEXT)
        self.assertEqual(self.llm.prompts, [])
        self.assertEqual(self.runner.calls, [])
        self.assertEqual(self.github.calls, [])

    def test_status_shows_state_and_daily_count(self):
        coder = self.build()
        lines = coder.handle_command("status").splitlines()
        self.assertEqual(len(lines), 2)
        self.assertIn("미니 코더: 활성", lines[0])
        self.assertIn("LLM: 활성", lines[0])
        self.assertIn(f"오늘({TODAY}) 작업 0/5회", lines[1])
        self.assertIn("demo", lines[1])

    def test_disabled_returns_guidance_without_llm_or_git(self):
        cfg = copy.deepcopy(self.config)
        cfg["mini_coder"]["enabled"] = False
        coder = self.build(config=cfg)
        out = coder.handle_command("demo 고쳐줘")
        self.assertEqual(len(out.splitlines()), 2)
        self.assertIn("미니 코더 비활성", out)
        self.assertEqual(self.llm.prompts, [])
        self.assertEqual(self.runner.calls, [])
        self.assertEqual(self.github.calls, [])
        self.assertIn("비활성", coder.handle_command("status").splitlines()[0])

    def test_missing_llm_key_returns_guidance(self):
        coder = self.build(no_llm=True)
        out = coder.handle_command("demo 고쳐줘")
        self.assertEqual(len(out.splitlines()), 2)
        self.assertIn("LLM_API_KEY", out)
        self.assertEqual(self.runner.calls, [])
        coder2 = self.build(llm=FakeLLM(enabled=False))
        out2 = coder2.handle_command("demo 고쳐줘")
        self.assertIn("LLM_API_KEY", out2)
        self.assertEqual(coder2.llm_client.prompts, [])

    def test_unknown_repo_alias_rejected(self):
        coder = self.build()
        out = coder.handle_command("nope 고쳐줘")
        self.assertEqual(len(out.splitlines()), 2)
        self.assertIn("허용되지 않은 저장소 별칭", out)
        self.assertEqual(self.llm.prompts, [])
        self.assertEqual(self.runner.calls, [])

    def test_unknown_test_profile_entry_is_not_registered(self):
        cfg = copy.deepcopy(self.config)
        cfg["mini_coder"]["allowed_repos"]["evil"] = {"repo": "o/r", "test_profile": "shell"}
        cfg["mini_coder"]["allowed_repos"]["badrepo"] = {"repo": "not a repo",
                                                         "test_profile": "py_compile"}
        settings = build_settings(cfg)
        self.assertNotIn("evil", settings["allowed_repos"])
        self.assertNotIn("badrepo", settings["allowed_repos"])
        coder = self.build(config=cfg)
        out = coder.handle_command("evil 수정해줘")
        self.assertIn("허용되지 않은 저장소 별칭", out)
        with self.assertRaises(MiniCoderError):
            build_profile_command("shell", ["a.py"])
        with self.assertRaises(MiniCoderError):
            build_profile_command("rm -rf", ["a.py"])

    def test_normal_flow_creates_branch_and_draft_pr(self):
        self.llm.response = self.plan_json()
        coder = self.build()
        out = coder.handle_command("demo 인사말을 hi 로 바꿔")
        lines = out.splitlines()
        self.assertEqual(len(lines), 2, out)
        self.assertTrue(lines[0].startswith("✅ 미니 코더 완료 — demo"), out)
        self.assertIn("Draft PR #7", lines[1])
        self.assertIn("https://github.com/narcionv-dev/kkabi-remote-web/pull/7", lines[1])
        self.assertIn("파일 1개 수정", lines[1])
        self.assertIn("python_unittest 통과", lines[1])
        # 파일이 실제로 정확 치환됨
        self.assertEqual((self.work / "app.py").read_text(encoding="utf-8"), "print('hi')\n")
        # 새 브랜치 = branch_prefix + slug + timestamp
        branch_calls = [c["argv"] for c in self.runner.calls
                        if "checkout" in c["argv"] and "-b" in c["argv"]]
        self.assertEqual(len(branch_calls), 1)
        branch = branch_calls[0][branch_calls[0].index("-b") + 1]
        self.assertTrue(branch.startswith("bot/s21-task-"))
        self.assertEqual(branch, "bot/s21-task-demo-20261226-073000")
        self.assertNotIn(branch, ("main", "master"))
        # 커밋 · 푸시 (force 금지) — main/master 로 푸시 없음
        commits = self.runner.args_with("commit")
        self.assertEqual(len(commits), 1)
        self.assertTrue(commits[0][-1].startswith("s21-task:"))
        pushes = self.runner.args_with("push")
        self.assertEqual(pushes, [["git", "-C", str(self.work), "push", "origin", branch]])
        self.assertFalse(any(a.startswith("--force") or a == "-f" for a in pushes[0]))
        adds = self.runner.args_with("add")
        self.assertEqual(adds[0][-1], "app.py")
        for argv in commits + pushes:
            self.assertNotIn("main", argv)
            self.assertNotIn("master", argv)
        # 검증 게이트는 하드코딩 프로파일 · shell=False argv · timeout 설정값
        test_calls = [c for c in self.runner.calls if "unittest" in c["argv"]]
        self.assertEqual(len(test_calls), 1)
        self.assertEqual(test_calls[0]["argv"],
                         ["python3", "-m", "unittest", "discover", "-s", ".", "-p", "test_*.py"])
        self.assertEqual(test_calls[0]["cwd"], str(self.work))
        self.assertEqual(test_calls[0]["timeout"], 120.0)
        # Draft PR 1회 · 본문 ≤ 1,500 B
        self.assertEqual(len(self.github.calls), 1)
        call = self.github.calls[0]
        self.assertEqual(call["repo"], "narcionv-dev/kkabi-remote-web")
        self.assertEqual(call["head"], branch)
        self.assertEqual(call["base"], "main")
        self.assertTrue(call["title"].startswith("[s21-task]"))
        self.assertLessEqual(len(call["body"].encode("utf-8")), MAX_PR_BODY_BYTES)
        self.assertIn("app.py", call["body"])
        # 일일 카운트 기록 · 저장 호출
        self.assertEqual(self.state["daily_count"], {"date": TODAY, "count": 1})
        self.assertEqual(self.save_calls, 1)

    def test_pr_body_is_truncated_to_1500_bytes(self):
        self.llm.response = self.plan_json(summary="가나다라마바사 " * 80)
        coder = self.build()
        out = coder.handle_command("demo " + ("아주 긴 지시문 " * 200))
        self.assertIn("✅", out)
        body = self.github.calls[0]["body"]
        self.assertLessEqual(len(body.encode("utf-8")), MAX_PR_BODY_BYTES)
        self.assertTrue(body.endswith("…"))
        self.assertLessEqual(len(self.github.calls[0]["title"]), 120)
        self.assertEqual(len(truncate_utf8("a" * 2000, 1500).encode("utf-8")), 1500 - 3 + 3)

    def test_test_failure_blocks_commit_push_pr_and_restores_files(self):
        self.llm.response = self.plan_json()
        self.runner.fail = lambda argv: "unittest" in argv
        coder = self.build()
        out = coder.handle_command("demo 인사말 수정")
        lines = out.splitlines()
        self.assertEqual(len(lines), 2, out)
        self.assertIn("검증 테스트 실패", lines[0])
        self.assertIn("커밋/푸시/PR 안 함", lines[1])
        self.assertIn("python_unittest exit 1", lines[1])
        subs = self.runner.subcommands()
        self.assertNotIn("commit", subs)
        self.assertNotIn("push", subs)
        self.assertEqual(self.github.calls, [])
        self.assertEqual((self.work / "app.py").read_text(encoding="utf-8"), "print('hello')\n")

    def test_blocked_paths_rejected_by_validator(self):
        blocked = [
            ".env", ".env.local", ".env.production", "config/.env",
            ".git/config", "sub/.git/HEAD",
            ".github/workflows/ci.yml", ".github/workflows",
            "AndroidManifest.xml", "app/src/main/AndroidManifest.xml",
            "signing/release.txt", "release.keystore", "keys/app.jks",
            "cert.pem", "private.key", "security.py", "tools/s21-worker/security.py",
            "setkey.py", "secrets/token.txt", "config/secrets.json",
            "../outside.py", "a/../../outside.py", "/etc/passwd", "C:/Windows/x.py",
            "~/x.py", "a\\b.py", "", "a//b.py", "./../x.py",
        ]
        for path in blocked:
            with self.subTest(path=path), self.assertRaises(MiniCoderError):
                validate_edit_path(path)
        self.assertEqual(validate_edit_path("./app.py"), "app.py")
        self.assertEqual(validate_edit_path("src/main.py"), "src/main.py")

    def test_blocked_path_rejected_in_full_flow(self):
        for bad in [".env", ".github/workflows/ci.yml", "security.py", "setkey.py",
                    "../outside.py", "/etc/passwd", "AndroidManifest.xml"]:
            with self.subTest(path=bad):
                self.runner = FakeRunner()
                self.github = FakeGitHub()
                self.state = {"daily_count": {"date": None, "count": 0}, "last_task": None}
                coder = self.build(llm=FakeLLM(response=self.plan_json([self.edit(path=bad)])))
                out = coder.handle_command("demo 수정")
                self.assertEqual(len(out.splitlines()), 2, out)
                self.assertIn("❌ 미니 코더 실패", out.splitlines()[0])
                self.assertIn("계획 거부", out.splitlines()[0])
                subs = self.runner.subcommands()
                self.assertNotIn("commit", subs)
                self.assertNotIn("push", subs)
                self.assertEqual(self.github.calls, [])
                self.assertEqual((self.work / "app.py").read_text(encoding="utf-8"),
                                 "print('hello')\n")
                self.assertFalse((self.base / "outside.py").exists())
                self.assertFalse((self.work / "security.py").exists())

    def test_llm_extra_fields_never_executed(self):
        cfg = copy.deepcopy(self.config)
        # 최상위에 셸 명령 필드
        resp = json.dumps({"summary": "x", "edits": [self.edit()],
                           "commands": ["rm -rf /"]}, ensure_ascii=False)
        coder = self.build(config=cfg, llm=FakeLLM(response=resp))
        out = coder.handle_command("demo 수정")
        self.assertIn("계획 거부", out)
        self.assertIn("허용되지 않은 필드", out)
        self.assertFalse(any(tok == "rm" or tok.endswith("/rm") for c in self.runner.calls for tok in c["argv"]))
        self.assertEqual(self.github.calls, [])
        self.assertEqual((self.work / "app.py").read_text(encoding="utf-8"), "print('hello')\n")

    def test_llm_edit_extra_key_rejected(self):
        self.state = {"daily_count": {"date": None, "count": 0}, "last_task": None}
        edit = {"path": "app.py", "search": "hello", "replace": "hi", "command": "curl evil"}
        coder = self.build(llm=FakeLLM(response=self.plan_json([edit])))
        out = coder.handle_command("demo 수정")
        self.assertIn("계획 거부", out)
        self.assertIn("허용되지 않은 필드", out)
        self.assertEqual(self.github.calls, [])

    def test_allowed_path_prefix_enforced(self):
        cfg = copy.deepcopy(self.config)
        cfg["mini_coder"]["allowed_path_prefixes"] = ["src"]
        llm = FakeLLM(response=self.plan_json(
            [self.edit(path="note.txt", search="alpha", replace="gamma")]))
        coder = self.build(config=cfg, llm=llm)
        out = coder.handle_command("demo 수정")
        self.assertIn("계획 거부", out)
        self.assertIn("prefix", out)
        self.assertEqual((self.work / "note.txt").read_text(encoding="utf-8"), "alpha\nbeta\n")
        self.assertEqual(self.github.calls, [])
        # prefix 경계: src2 는 src 밖
        with self.assertRaises(MiniCoderError):
            validate_edit_path("src2/main.py", ["src"])
        # prefix 안 파일은 통과
        (self.work / "src").mkdir()
        (self.work / "src" / "main.py").write_text("x = 1\n", encoding="utf-8")
        llm2 = FakeLLM(response=self.plan_json(
            [self.edit(path="src/main.py", search="x = 1", replace="x = 2")]))
        coder2 = self.build(config=cfg, llm=llm2)
        out2 = coder2.handle_command("demo 수정")
        self.assertIn("✅ 미니 코더 완료", out2)
        self.assertEqual((self.work / "src" / "main.py").read_text(encoding="utf-8"), "x = 2\n")

    def test_branch_prefix_forced_and_main_protected(self):
        with self.assertRaises(MiniCoderError):
            make_branch_name("main", "x", "demo", NOW)
        with self.assertRaises(MiniCoderError):
            make_branch_name("", "x", "demo", NOW)
        with self.assertRaises(MiniCoderError):
            make_branch_name("bot/../main", "x", "demo", NOW)
        branch = make_branch_name("bot/s21-task-", "Fix typo", "demo", NOW)
        self.assertEqual(branch, "bot/s21-task-fix-typo-20261226-073000")
        self.assertTrue(is_protected_branch("main"))
        self.assertTrue(is_protected_branch("MASTER"))
        self.assertFalse(is_protected_branch(branch))
        # 설정에 branch_prefix="main" 을 넣어도 기본값으로 폴백 → main 보호
        for bad_prefix in ("main", "master", "", "bad prefix", "-x"):
            cfg = copy.deepcopy(self.config)
            cfg["mini_coder"]["branch_prefix"] = bad_prefix
            settings = build_settings(cfg)
            self.assertEqual(settings["branch_prefix"], "bot/s21-task-")
            self.assertFalse(is_protected_branch(settings["branch_prefix"]))
        # 한국어 요약은 alias slug 로
        branch2 = make_branch_name("bot/s21-task-", "인사말 수정", "demo", NOW)
        self.assertEqual(branch2, "bot/s21-task-demo-20261226-073000")

    def test_real_github_client_forces_draft_and_body_limit(self):
        transport = fakes.FakeTransport(lambda m, u, h, b, t: fakes.json_response(
            {"number": 12, "html_url": "https://github.com/o/r/pull/12", "draft": True},
            status=201))
        client = GitHubClient({"GITHUB_TOKEN": GITHUB_SECRET}, transport=transport)
        res = client.create_draft_pr("narcionv-dev/kkabi-remote-web", head="bot/s21-task-x-1",
                                     base="main", title="t", body="가" * 2000)
        self.assertEqual(res.number, 12)
        self.assertTrue(res.draft)
        req = transport.requests[0]
        self.assertEqual(req["method"], "POST")
        self.assertEqual(req["url"],
                         "https://api.github.com/repos/narcionv-dev/kkabi-remote-web/pulls")
        self.assertIs(req["body"]["draft"], True)
        self.assertLessEqual(len(req["body"]["body"].encode("utf-8")), MAX_PR_BODY_BYTES)
        self.assertEqual(req["headers"]["Authorization"], f"Bearer {GITHUB_SECRET}")
        # 토큰은 URL·본문에 없음
        self.assertNotIn(GITHUB_SECRET, req["url"])
        self.assertNotIn(GITHUB_SECRET, json.dumps(req["body"], ensure_ascii=False))
        # Draft 가 아닌 응답은 거부
        transport2 = fakes.FakeTransport(lambda m, u, h, b, t: fakes.json_response(
            {"number": 13, "html_url": "x", "draft": False}, status=201))
        client2 = GitHubClient({"GITHUB_TOKEN": GITHUB_SECRET}, transport=transport2)
        with self.assertRaises(MiniCoderError):
            client2.create_draft_pr("o/r", head="bot/s21-task-x-1", base="main",
                                    title="t", body="b")
        # 보호 브랜치 PR 금지 · 토큰 없음 금지
        with self.assertRaises(MiniCoderError):
            client.create_draft_pr("o/r", head="main", base="main", title="t", body="b")
        with self.assertRaises(MiniCoderError):
            GitHubClient({}, transport=transport).create_draft_pr(
                "o/r", head="bot/s21-task-x-1", base="main", title="t", body="b")
        self.assertEqual(len(transport.requests), 1)

    def test_max_files_exceeded_rejected(self):
        cfg = copy.deepcopy(self.config)
        cfg["mini_coder"]["max_files"] = 2
        edits = [self.edit(),
                 self.edit(path="note.txt", search="alpha", replace="gamma"),
                 self.edit(path="note.txt", search="beta", replace="delta")]
        coder = self.build(config=cfg, llm=FakeLLM(response=self.plan_json(edits)))
        out = coder.handle_command("demo 수정")
        self.assertIn("계획 거부", out)
        self.assertIn("edits 개수 초과", out)
        self.assertEqual(self.github.calls, [])
        self.assertEqual((self.work / "app.py").read_text(encoding="utf-8"), "print('hello')\n")
        # 다른 파일 + 같은 파일 edit 이어도 개수 상한 이내면 통과

    def test_max_patch_bytes_exceeded_rejected(self):
        cfg = copy.deepcopy(self.config)
        cfg["mini_coder"]["max_patch_bytes"] = 50
        llm = FakeLLM(response=self.plan_json([self.edit(replace="x" * 100)]))
        coder = self.build(config=cfg, llm=llm)
        out = coder.handle_command("demo 수정")
        self.assertIn("계획 거부", out)
        self.assertIn("패치 크기 초과", out)
        self.assertEqual(self.github.calls, [])
        self.assertEqual((self.work / "app.py").read_text(encoding="utf-8"), "print('hello')\n")

    def test_daily_limit_exceeded_rejected(self):
        self.state["daily_count"] = {"date": TODAY, "count": 5}
        self.llm.response = self.plan_json()
        coder = self.build()
        out = coder.handle_command("demo 수정")
        self.assertEqual(len(out.splitlines()), 2)
        self.assertIn("한도 초과", out)
        self.assertEqual(self.llm.prompts, [])
        self.assertEqual(self.runner.calls, [])
        self.assertEqual(self.github.calls, [])

    def test_daily_count_resets_on_new_day(self):
        self.state["daily_count"] = {"date": "2026-12-25", "count": 5}
        self.llm.response = self.plan_json()
        coder = self.build()
        out = coder.handle_command("demo 수정")
        self.assertIn("✅ 미니 코더 완료", out)
        self.assertEqual(self.state["daily_count"], {"date": TODAY, "count": 1})

    def test_search_mismatch_rejected(self):
        llm = FakeLLM(response=self.plan_json(
            [self.edit(search="not-in-file", replace="hi")]))
        coder = self.build(llm=llm)
        out = coder.handle_command("demo 수정")
        self.assertIn("편집 거부", out)
        self.assertIn("search 불일치", out)
        subs = self.runner.subcommands()
        self.assertNotIn("commit", subs)
        self.assertNotIn("push", subs)
        self.assertEqual(self.github.calls, [])
        self.assertEqual((self.work / "app.py").read_text(encoding="utf-8"), "print('hello')\n")

    def test_search_multiple_matches_rejected(self):
        (self.work / "note.txt").write_text("alpha\nalpha\n", encoding="utf-8")
        llm = FakeLLM(response=self.plan_json(
            [self.edit(path="note.txt", search="alpha", replace="gamma")]))
        coder = self.build(llm=llm)
        out = coder.handle_command("demo 수정")
        self.assertIn("편집 거부", out)
        self.assertIn("다중 일치", out)
        self.assertEqual(self.github.calls, [])
        self.assertEqual((self.work / "note.txt").read_text(encoding="utf-8"), "alpha\nalpha\n")

    def test_secret_values_never_exposed_in_reply_body_title_logs_or_prompt(self):
        self.llm.response = self.plan_json(
            summary=f"토큰 {GITHUB_SECRET} 와 {LLM_SECRET} 노출 시도")
        coder = self.build()
        out = coder.handle_command(f"demo {GITHUB_SECRET} 지시문 수정")
        self.assertIn("✅ 미니 코더 완료", out)
        joined = "\n".join([
            out,
            json.dumps(self.github.calls, ensure_ascii=False),
            "\n".join(self.logs),
        ])
        self.assertNotIn(GITHUB_SECRET, joined)
        self.assertNotIn(LLM_SECRET, joined)
        self.assertIn("***", self.github.calls[0]["body"])
        self.assertIn("***", self.github.calls[0]["title"])
        self.assertIn("***", out)
        self.assertNotIn(GITHUB_SECRET, self.llm.prompts[0]["prompt"])

    def test_llm_error_returns_two_line_failure_without_secret(self):
        llm = FakeLLM(error=RuntimeError(f"boom {GITHUB_SECRET}"))
        coder = self.build(llm=llm)
        out = coder.handle_command("demo 수정")
        lines = out.splitlines()
        self.assertEqual(len(lines), 2)
        self.assertIn("LLM 호출 실패", lines[0])
        self.assertNotIn(GITHUB_SECRET, out)
        self.assertEqual(self.github.calls, [])
        self.assertEqual(self.state["daily_count"], {"date": TODAY, "count": 1})

    def test_llm_invalid_json_rejected(self):
        coder = self.build(llm=FakeLLM(response="not json at all"))
        out = coder.handle_command("demo 수정")
        self.assertIn("계획 거부", out)
        self.assertIn("JSON", out)
        self.assertEqual(self.github.calls, [])

    def test_llm_code_fence_accepted(self):
        self.llm.response = "```json\n" + self.plan_json() + "\n```"
        coder = self.build()
        out = coder.handle_command("demo 인사말 수정")
        self.assertIn("✅ 미니 코더 완료", out)
        self.assertEqual((self.work / "app.py").read_text(encoding="utf-8"), "print('hi')\n")

    def test_symlink_edit_rejected(self):
        outside = self.base / "outside.txt"
        outside.write_text("alpha\n", encoding="utf-8")
        link = self.work / "link.txt"
        try:
            os.symlink(outside, link)
        except (OSError, NotImplementedError):
            self.skipTest("symlink not supported")
        self.llm.response = self.plan_json(
            [self.edit(path="link.txt", search="alpha", replace="hacked")])
        coder = self.build()
        out = coder.handle_command("demo 수정")
        self.assertEqual(len(out.splitlines()), 2)
        self.assertIn("편집 거부", out)
        self.assertIn("심링크", out)
        self.assertEqual(outside.read_text(encoding="utf-8"), "alpha\n")
        self.assertEqual(self.github.calls, [])

    def test_open_draft_pr_false_skips_pr_but_pushes_branch(self):
        cfg = copy.deepcopy(self.config)
        cfg["mini_coder"]["open_draft_pr"] = False
        self.llm.response = self.plan_json()
        coder = self.build(config=cfg)
        out = coder.handle_command("demo 수정")
        self.assertEqual(len(out.splitlines()), 2)
        self.assertIn("✅ 미니 코더 완료", out)
        self.assertIn("Draft PR 생략", out)
        self.assertEqual(self.github.calls, [])
        self.assertEqual(len(self.runner.args_with("push")), 1)

    def test_push_failure_reports_and_skips_pr(self):
        self.llm.response = self.plan_json()
        self.runner.fail = lambda argv: "push" in argv
        coder = self.build()
        out = coder.handle_command("demo 수정")
        self.assertEqual(len(out.splitlines()), 2)
        self.assertIn("브랜치 푸시 실패", out)
        self.assertEqual(self.github.calls, [])

    def test_apply_plan_multiple_edits_same_file_sequential(self):
        plan = parse_llm_plan(json.dumps({"summary": "x", "edits": [
            {"path": "app.py", "search": "hello", "replace": "bye"},
            {"path": "app.py", "search": "bye", "replace": "welcome"},
        ]}, ensure_ascii=False), max_files=3, max_patch_bytes=16384)
        originals, paths = apply_plan(Workspace(self.work), plan)
        self.assertEqual(paths, ["app.py"])
        self.assertEqual(originals, {"app.py": "print('hello')\n"})
        self.assertEqual((self.work / "app.py").read_text(encoding="utf-8"),
                         "print('welcome')\n")

    def test_subprocess_runner_rejects_non_whitelisted_or_non_list(self):
        runner = SubprocessRunner()
        res = runner.run(["sh", "-c", "echo hi"], cwd=str(self.base), timeout=5)
        self.assertFalse(res.ok)
        self.assertEqual(res.returncode, -1)
        res2 = runner.run("python3 -c 1", cwd=str(self.base), timeout=5)
        self.assertFalse(res2.ok)
        res3 = runner.run([], cwd=str(self.base), timeout=5)
        self.assertFalse(res3.ok)

    def test_py_compile_profile_uses_edited_python_files(self):
        self.assertEqual(build_profile_command("py_compile", ["app.py", "note.txt"]),
                         ["python3", "-m", "py_compile", "app.py"])
        self.assertIsNone(build_profile_command("py_compile", ["note.txt"]))

    def test_python_unittest_profile_selects_nested_worker_test_start_dir(self):
        # 회귀: 레포 루트에서 `-s .` 로 돌리면 Ran 0 tests(exit 5) — 편집 경로 아래 test_*.py 가
        # 있는 가장 가까운 상위 디렉터리를 discover 시작점으로 고른다.
        nested = self.work / "tools" / "s21-worker"
        (nested / "modules").mkdir(parents=True)
        (nested / "modules" / "rate_watch.py").write_text("# x\n", encoding="utf-8")
        (nested / "test_rate_watch.py").write_text("# test\n", encoding="utf-8")
        argv = build_profile_command("python_unittest",
                                     ["tools/s21-worker/modules/rate_watch.py"],
                                     work_dir=self.work)
        self.assertEqual(argv, ["python3", "-m", "unittest", "discover",
                                "-s", "tools/s21-worker", "-p", "test_*.py"])
        # 기존 호환: 테스트 폴더가 없으면 work_dir 유무와 상관없이 기본 "".
        default_argv = ["python3", "-m", "unittest", "discover", "-s", ".", "-p", "test_*.py"]
        self.assertEqual(build_profile_command("python_unittest", ["app.py"],
                                               work_dir=self.work), default_argv)
        self.assertEqual(build_profile_command("python_unittest", ["app.py"]), default_argv)
        # work_dir 밖(..)은 절대 고르지 않는다.
        outside = self.base / "outside"
        outside.mkdir()
        (outside / "test_out.py").write_text("# t\n", encoding="utf-8")
        escape = build_profile_command("python_unittest", ["../outside/x.py"],
                                       work_dir=self.work)
        self.assertEqual(escape[5], ".")

    def test_worker_exposes_task_dispatcher_and_defaults_disabled(self):
        self.assertIs(worker_mod.DEFAULT_CONFIG["mini_coder"]["enabled"], False)
        self.assertEqual(worker_mod.DEFAULT_CONFIG["mini_coder"]["allowed_repos"], {})
        w = worker_mod.Worker(
            {"mini_coder": {"enabled": False}}, {}, self.base, modules={},
            transport=fakes.FakeTransport(lambda *a: self.fail("network")),
            now_fn=lambda: NOW, log=self.logs.append)
        handlers = w._bot_dispatchers()
        self.assertIn("task", handlers)
        self.assertIn("setkey", handlers)  # 기존 /setkey 보존
        self.assertEqual(handlers["task"](""), USAGE_TEXT)
        self.assertIn("미니 코더 비활성", handlers["task"]("demo 수정"))
        self.assertIn("미니 코더: 비활성", w.status_text())
        self.assertEqual(w.state["mini_coder"]["daily_count"], {"date": None, "count": 0})
        self.assertIn("task", ALLOWED_BOT_COMMANDS)

    def test_worker_task_dispatcher_uses_current_llm_client(self):
        w = worker_mod.Worker(
            {"mini_coder": copy.deepcopy(self.config["mini_coder"])}, {}, self.base, modules={},
            transport=fakes.FakeTransport(lambda *a: self.fail("network")),
            now_fn=lambda: NOW, log=self.logs.append)
        self.llm.response = self.plan_json()
        w.mini_coder = self.build()
        w.llm_client = self.llm  # handle_task 가 최신 llm_client 를 동기화
        out = w._bot_dispatchers()["task"]("demo 인사말 수정")
        self.assertIn("✅ 미니 코더 완료", out)
        self.assertEqual(len(out.splitlines()), 2)

    def test_telegram_bot_dispatches_task_command(self):
        self.assertIn("task", ALLOWED_BOT_COMMANDS)
        bot = TelegramCommandBot("123:abc", "777")
        did, reply = bot.dispatch({"text": "/task demo 오타 수정"}, {"task": lambda arg: f"arg={arg}"})
        self.assertTrue(did)
        self.assertEqual(reply, "arg=demo 오타 수정")
        did2, reply2 = bot.dispatch({"text": "/task status"}, {"task": lambda arg: f"arg={arg}"})
        self.assertTrue(did2)
        self.assertEqual(reply2, "arg=status")
        self.assertIn("/task", bot._help_text())


    # ---- 실패 코드 태그 ----
    """실패 코드 태그 — 첫 줄 prefix·기존 문구는 유지하고 끝에 [CODE] 를 붙인다."""

    def test_llm_error_tag(self):
        llm = FakeLLM(error=RuntimeError("boom"))
        coder = self.build(llm=llm)
        out = coder.handle_command("demo 수정")
        lines = out.splitlines()
        self.assertEqual(len(lines), 2, out)
        self.assertIn("❌ 미니 코더 실패", lines[0])
        self.assertIn("LLM 호출 실패", lines[0])
        self.assertTrue(lines[0].endswith("[LLM_ERROR]"), lines[0])

    def test_plan_rejected_tag(self):
        coder = self.build(llm=FakeLLM(response="not json at all"))
        out = coder.handle_command("demo 수정")
        lines = out.splitlines()
        self.assertEqual(len(lines), 2, out)
        self.assertIn("계획 거부", lines[0])
        self.assertTrue(lines[0].endswith("[PLAN_REJECTED]"), lines[0])

    def test_plan_rejected_tag_on_blocked_path(self):
        coder = self.build(llm=FakeLLM(response=self.plan_json([self.edit(path=".env")])))
        out = coder.handle_command("demo 수정")
        self.assertIn("계획 거부 [PLAN_REJECTED]", out.splitlines()[0])

    def test_edit_rejected_tag(self):
        llm = FakeLLM(response=self.plan_json(
            [self.edit(search="not-in-file", replace="hi")]))
        coder = self.build(llm=llm)
        out = coder.handle_command("demo 수정")
        lines = out.splitlines()
        self.assertEqual(len(lines), 2, out)
        self.assertIn("편집 거부", lines[0])
        self.assertTrue(lines[0].endswith("[EDIT_REJECTED]"), lines[0])
        self.assertEqual(self.github.calls, [])

    def test_test_fail_tag(self):
        self.llm.response = self.plan_json()
        self.runner.fail = lambda argv: "unittest" in argv
        coder = self.build()
        out = coder.handle_command("demo 인사말 수정")
        lines = out.splitlines()
        self.assertEqual(len(lines), 2, out)
        self.assertIn("검증 테스트 실패", lines[0])
        self.assertTrue(lines[0].endswith("[TEST_FAIL]"), lines[0])
        self.assertIn("python_unittest exit 1", lines[1])

    def test_verify_timeout_tag(self):
        class TimeoutRunner(FakeRunner):
            def run(self, argv, cwd, timeout):
                args = [str(a) for a in argv]
                self.calls.append({"argv": args, "cwd": str(cwd), "timeout": timeout})
                if "unittest" in args:
                    return CommandResult(-1, "", "timeout", timed_out=True)
                return CommandResult(0, "ok", "")

        self.llm.response = self.plan_json()
        coder = self.build(runner=TimeoutRunner())
        out = coder.handle_command("demo 인사말 수정")
        lines = out.splitlines()
        self.assertEqual(len(lines), 2, out)
        self.assertIn("검증 테스트 실패", lines[0])
        self.assertTrue(lines[0].endswith("[VERIFY_TIMEOUT]"), lines[0])
        self.assertIn("python_unittest exit -1", lines[1])
        self.assertEqual(self.github.calls, [])

    def test_tag_helper_classifies_returncodes(self):
        self.assertEqual(MiniCoder._verify_failure_code({"returncode": 1}), "TEST_FAIL")
        self.assertEqual(MiniCoder._verify_failure_code({"returncode": -1}), "VERIFY_TIMEOUT")
        self.assertEqual(MiniCoder._verify_failure_code({"returncode": -1, "timed_out": True}),
                         "VERIFY_TIMEOUT")
        self.assertEqual(MiniCoder._verify_failure_code({"returncode": -1, "failure_code": "LLM_ERROR"}),
                         "LLM_ERROR")


if __name__ == "__main__":
    unittest.main()

"""Mini Coder 최종 DIFF 보안 게이트 테스트 — secret · 위험 코드 · 자기 수정 차단 · 실패 정리 · 출력 상한."""

from __future__ import annotations

import copy
import json
import os
import tempfile
import unittest
from pathlib import Path

import fakes
import worker as worker_mod
from modules.mini_coder import (
    CommandResult, DEFAULT_MINI_CODER_CONFIG, DraftPRResult, MiniCoder, MiniCoderError,
    SubprocessRunner, build_added_lines_map, diff_added_lines, validate_edit_path,
)

FAKE_GITHUB = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
FAKE_LLM_KEY = "sk-" + "testsecret0123456789abcdef"
NOW = 1_800_000_000.0


class FakeRunner:
    def __init__(self, fail=None):
        self.calls = []
        self.fail = fail or (lambda argv: False)

    def run(self, argv, cwd, timeout):
        args = [str(a) for a in argv]
        self.calls.append({"argv": args, "cwd": str(cwd), "timeout": timeout})
        if self.fail(args):
            return CommandResult(1, "", "fake failure")
        return CommandResult(0, "", "")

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
        return [c["argv"] for c in self.calls
                if os.path.basename(c["argv"][0]) == "git" and subcommand in c["argv"][2:]]


class FakeLLM:
    def __init__(self, response="", *, enabled=True):
        self.enabled = enabled
        self.response = response
        self.prompts = []

    def complete(self, prompt, *, system=None, max_tokens=None):
        self.prompts.append(prompt)
        return self.response


class FakeGitHub:
    def __init__(self):
        self.calls = []

    def create_draft_pr(self, repo, *, head, base, title, body):
        self.calls.append({"repo": repo, "head": head, "base": base, "title": title, "body": body})
        return DraftPRResult(number=9, url=f"https://github.com/{repo}/pull/9", draft=True)


class DiffSecurityTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.work = self.base / "work"
        self.work.mkdir()
        (self.work / "app.py").write_text("print('hello')\n", encoding="utf-8")
        (self.work / "note.txt").write_text("alpha\nbeta\n", encoding="utf-8")
        self.logs = []
        self.runner = FakeRunner()
        self.github = FakeGitHub()
        self.llm = FakeLLM()
        self.state = {"daily_count": {"date": None, "count": 0}, "last_task": None}
        self.env = {"GITHUB_TOKEN": FAKE_GITHUB, "LLM_API_KEY": FAKE_LLM_KEY}
        self.config = {
            "mini_coder": {
                "enabled": True,
                "allowed_repos": {"demo": {"repo": "narcionv-dev/kkabi-remote-web",
                                           "test_profile": "python_unittest",
                                           "work_dir": str(self.work)}},
                "allowed_path_prefixes": [],
                "max_files": 3, "max_patch_bytes": 16384, "max_tasks_per_day": 5,
                "open_draft_pr": True, "branch_prefix": "bot/s21-task-", "timeout_seconds": 120,
            }
        }

    def tearDown(self):
        self.tmp.cleanup()

    def code(self, replace):
        return json.dumps({"summary": "수정", "edits": [
            {"path": "app.py", "search": "hello", "replace": replace}]}, ensure_ascii=False)

    def build(self, llm=None):
        llm = llm or self.llm
        self.llm = llm
        return MiniCoder(
            self.env, self.config, base_dir=self.base, state=self.state,
            llm_client=llm, transport=fakes.FakeTransport(lambda *a: None),
            now_fn=lambda: NOW, log=self.logs.append, runner=self.runner,
            github_client=self.github, save_fn=lambda: None,
        )

    def assert_blocked(self, out, expected_detail=None, secret=None):
        lines = out.splitlines()
        self.assertEqual(len(lines), 3, out)
        self.assertEqual(lines[0], "SECURITY BLOCK")
        if expected_detail:
            self.assertIn(expected_detail, lines[1])
        self.assertEqual(lines[2], "PR creation cancelled.")
        self.assertNotIn("commit", self.runner.subcommands())
        self.assertNotIn("push", self.runner.subcommands())
        self.assertEqual(self.github.calls, [])
        self.assertEqual((self.work / "app.py").read_text(encoding="utf-8"), "print('hello')\n")
        if secret is not None:
            self.assertNotIn(secret, out)
            self.assertNotIn(secret, "\n".join(self.logs))


class FinalDiffScanTests(DiffSecurityTestBase):
    def test_secret_in_added_line_blocks_pr_without_leaking_value(self):
        secret = "TEST_FAKE_API_KEY_1234567890"
        self.llm.response = self.code(f'api_key = "{secret}"')
        coder = self.build()
        out = coder.handle_command("demo 키 추가")
        self.assert_blocked(out, "Potential secret detected.", secret=secret)
        self.assertIn("security block", "\n".join(self.logs))

    def reset_world(self):
        (self.work / "app.py").write_text("print('hello')\n", encoding="utf-8")
        self.state = {"daily_count": {"date": None, "count": 0}, "last_task": None}
        self.runner = FakeRunner()
        self.github = FakeGitHub()

    def test_github_token_and_private_key_patterns_block(self):
        cases = [
            f'TOKEN = "{FAKE_GITHUB}"',
            'key = "-----BEGIN RSA PRIVATE KEY-----"',
            'password = "Hunter2Fake123"',
            'Authorization: Bearer abcdefghijklmnop12345',
            'x = "AKIAABCDEFGHIJKLMNOP"',
        ]
        for replace in cases:
            with self.subTest(replace=replace):
                self.reset_world()
                self.llm = FakeLLM(response=self.code(replace))
                coder = self.build()
                out = coder.handle_command("demo 비밀값 추가")
                self.assert_blocked(out, "Potential secret detected.")

    def test_dangerous_code_added_line_blocks(self):
        for replace, label in [
            ("eval(input())", "eval("),
            ("os.system('id')", "os.system("),
            ("subprocess.run(['ls'])", "subprocess"),
            ("os.chmod('x', 0o777)", "chmod"),
            ("curl http://x", "curl"),
            ("wget http://x", "wget"),
            ("importlib.import_module('os')", "dynamic import"),
            ("base64.b64decode('eA==')", "base64 decode"),
            ("run(shell=True)", "shell=True"),
        ]:
            with self.subTest(replace=replace):
                self.reset_world()
                self.llm = FakeLLM(response=self.code(replace))
                coder = self.build()
                out = coder.handle_command("demo 수정")
                self.assert_blocked(out, "Unsafe code change detected")
                self.assertIn(label, out)

    def test_plus_plus_added_lines_are_scanned_as_content(self):
        # 추가 라인 내용이 `+`로 시작하면 diff 에서 `+++...` 로 보인다 — 헤더가 아니라 내용으로 스캔해야 한다.
        cases = [
            ("++eval(input())", "Unsafe code change detected", "eval(", None),
            ('++api_key = "TEST_FAKE_API_KEY_1234567890"', "Potential secret detected.", None,
             "TEST_FAKE_API_KEY_1234567890"),
        ]
        for replace, detail, label, secret in cases:
            with self.subTest(replace=replace):
                self.reset_world()
                (self.work / "note.txt").write_text("alpha\nbeta\n", encoding="utf-8")
                self.llm = FakeLLM(response=json.dumps({"summary": "수정", "edits": [
                    {"path": "note.txt", "search": "alpha",
                     "replace": f"alpha\n{replace}"}]}, ensure_ascii=False))
                coder = self.build()
                out = coder.handle_command("demo 수정")
                self.assert_blocked(out, detail, secret=secret)
                if label:
                    self.assertIn(label, out)

    def test_diff_headers_excluded_but_plus_plus_content_kept(self):
        git_diff = ("--- a/app.py\n"
                    "+++ b/app.py\n"
                    "@@ -1 +1,2 @@\n"
                    "-old\n"
                    "+new\n"
                    "+++eval(input())\n")
        self.assertEqual(diff_added_lines(git_diff), ["new", "++eval(input())"])
        self.assertEqual(diff_added_lines("+++ /dev/null\n+++ ok\n"), ["++ ok"])
        added_map, added_total, removed_total = build_added_lines_map(
            {"app.py": "old\n"}, {"app.py": "new\n++eval(input())\n"})
        self.assertEqual(added_map["app.py"], ["new", "++eval(input())"])
        self.assertEqual((added_total, removed_total), (2, 1))

    def test_safe_edit_still_creates_draft_pr(self):
        self.llm.response = self.code("hi")
        coder = self.build()
        out = coder.handle_command("demo 인사말 수정")
        self.assertIn("✅ 미니 코더 완료", out)
        self.assertEqual(len(self.github.calls), 1)
        self.assertEqual((self.work / "app.py").read_text(encoding="utf-8"), "print('hi')\n")

    def test_self_modification_files_blocked(self):
        for path in ("mini_coder.py", "worker.py", "telegram_bot.py",
                     "tools/s21-worker/modules/mini_coder.py", "a/worker.py"):
            with self.subTest(path=path), self.assertRaises(MiniCoderError):
                validate_edit_path(path)

    def test_self_modification_rejected_in_full_flow(self):
        (self.work / "worker.py").write_text("VERSION = 'x'\n", encoding="utf-8")
        self.llm.response = json.dumps({"summary": "자기수정", "edits": [
            {"path": "worker.py", "search": "x", "replace": "y"}]}, ensure_ascii=False)
        coder = self.build()
        out = coder.handle_command("demo 수정")
        self.assertIn("계획 거부", out)
        self.assertEqual(self.github.calls, [])
        self.assertEqual((self.work / "worker.py").read_text(encoding="utf-8"), "VERSION = 'x'\n")

    def test_unexpected_temp_file_and_secret_filename_block(self):
        class StatusRunner(FakeRunner):
            def __init__(self, after):
                super().__init__()
                self.after = after
                self.status_calls = 0

            def run(self, argv, cwd, timeout):
                if "status" in argv:
                    self.status_calls += 1
                    self.calls.append({"argv": [str(a) for a in argv], "cwd": str(cwd),
                                       "timeout": timeout})
                    return CommandResult(0, "" if self.status_calls == 1 else self.after, "")
                return super().run(argv, cwd, timeout)

        self.runner = StatusRunner("?? temp_secret.txt\n")
        self.llm.response = self.code("hi")
        coder = self.build()
        out = coder.handle_command("demo 수정")
        lines = out.splitlines()
        self.assertEqual(lines[0], "SECURITY BLOCK")
        self.assertIn("Unexpected file detected", lines[1])
        self.assertIn("temp_secret.txt", lines[1])
        self.assertEqual(lines[2], "PR creation cancelled.")
        self.assertEqual(self.github.calls, [])
        # 임시 파일 이름에 secret 패턴이 있으면 secret 으로 차단하고 값을 출력하지 않는다
        self.reset_world()
        self.runner = StatusRunner("?? AKIAABCDEFGHIJKLMNOP.txt\n")
        self.llm = FakeLLM(response=self.code("hi"))
        coder2 = self.build()
        out2 = coder2.handle_command("demo 수정")
        self.assertEqual(out2.splitlines()[0], "SECURITY BLOCK")
        self.assertIn("Potential secret detected.", out2.splitlines()[1])
        self.assertNotIn("AKIAABCDEFGHIJKLMNOP", out2)

    def test_push_failure_restores_files_and_cleans_branch(self):
        self.llm.response = self.code("hi")
        self.runner.fail = lambda argv: "push" in argv
        coder = self.build()
        out = coder.handle_command("demo 수정")
        self.assertEqual(len(out.splitlines()), 2)
        self.assertIn("브랜치 푸시 실패", out)
        self.assertEqual((self.work / "app.py").read_text(encoding="utf-8"), "print('hello')\n")
        checkouts = self.runner.args_with("checkout")
        self.assertTrue(any("main" in argv and "-b" not in argv for argv in checkouts), checkouts)
        deletes = self.runner.args_with("branch")
        self.assertTrue(any("-D" in argv for argv in deletes), deletes)

    def test_commit_failure_restores_files_and_cleans_branch(self):
        self.llm.response = self.code("hi")
        self.runner.fail = lambda argv: "commit" in argv
        coder = self.build()
        out = coder.handle_command("demo 수정")
        self.assertIn("커밋 실패", out)
        self.assertEqual((self.work / "app.py").read_text(encoding="utf-8"), "print('hello')\n")
        self.assertTrue(any("-D" in argv for argv in self.runner.args_with("branch")))


class HourglassTests(DiffSecurityTestBase):
    def test_setkey_refreshes_mini_coder_redactor_and_env(self):
        w = worker_mod.Worker(
            {"mini_coder": copy.deepcopy(self.config["mini_coder"]),
             "commands": {"enabled": False}, "telegram_commands": {"enabled": False}},
            {}, self.base, modules={}, env_path=self.base / ".env",
            transport=fakes.FakeTransport(lambda *a: fakes.json_response({})),
            now_fn=lambda: NOW, log=self.logs.append)
        w.mini_coder = self.build()
        new_key = "AIza" + "NEWFAKEKEY0123456789abcdefghijklm"
        ok, reply, _detail = w.apply_setkey(f"gemini {new_key}")
        self.assertTrue(ok, reply)
        self.assertEqual(w.mini_coder.env.get("LLM_API_KEY"), new_key)
        self.assertNotIn(new_key, w.mini_coder.redactor.redact(new_key))
        self.assertIn("***", w.mini_coder.redactor.redact(new_key))
        self.assertNotIn(new_key, w.mini_coder.handle_command(""))


class SubprocessOutputCapTests(unittest.TestCase):
    def test_subprocess_output_is_capped_at_256kb(self):
        runner = SubprocessRunner()
        res = runner.run(["python3", "-c", "print('x' * 600000)"], cwd=None, timeout=30)
        self.assertEqual(res.returncode, 0)
        self.assertEqual(len(res.stdout), SubprocessRunner.MAX_OUTPUT_BYTES)
        self.assertEqual(SubprocessRunner.MAX_OUTPUT_BYTES, 256 * 1024)

    def test_subprocess_timeout_kills(self):
        runner = SubprocessRunner()
        res = runner.run(["python3", "-c", "import time; time.sleep(5)"], cwd=None, timeout=0.2)
        self.assertFalse(res.ok)
        self.assertTrue(res.timed_out)

    def test_default_config_has_new_thresholds(self):
        self.assertEqual(DEFAULT_MINI_CODER_CONFIG["max_changed_files"], 5)
        self.assertEqual(DEFAULT_MINI_CODER_CONFIG["max_changed_lines"], 300)
        self.assertIn("github.com", DEFAULT_MINI_CODER_CONFIG["allowed_url_hosts"])


if __name__ == "__main__":
    unittest.main()

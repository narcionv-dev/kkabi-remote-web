"""mini_coder 1단계 MVP 자기개선 테스트 — repo-map · lessons.jsonl · 자율 테스트-수정 루프."""

from __future__ import annotations

import copy
import json
import tempfile
import unittest
from pathlib import Path

from modules.formatting import make_redactor
from modules.lessons import LessonStore
from modules.mini_coder import (
    AUTO_FIX_MAX_ATTEMPTS, AUTO_FIX_TIMEOUT_SECONDS, CommandResult, DEFAULT_MINI_CODER_CONFIG,
    DraftPRResult, MiniCoder, MiniCoderError, REPO_MAP_MAX_CONTEXT_CHARS, Runner, Workspace,
    build_self_improve_commands, build_settings, error_signature,
    extract_error_excerpts, select_related_tests,
)

GITHUB_SECRET = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
LLM_SECRET = "sk-" + "testsecret0123456789abcdef"
NOW = 1_800_000_000.0

APP_SRC = 'def greet():\n    return "hello"\n'
TEST_APP_SRC = (
    "import unittest\n"
    "import app\n"
    "\n"
    "\n"
    "class AppTest(unittest.TestCase):\n"
    "    def test_greet(self):\n"
    '        self.assertEqual(app.greet(), "hi")\n'
)

FAIL_OUTPUT = (
    "FAIL: test_greet (test_app.AppTest)\n"
    "Traceback (most recent call last):\n"
    '  File "test_app.py", line 7, in test_greet\n'
    '    self.assertEqual(app.greet(), "hi")\n'
    "AssertionError: 'bye' != 'hi'\n"
)


class ScriptedRunner(Runner):
    def __init__(self):
        self.calls = []
        self.unittest_handler = None
        self.py_compile_handler = None
        self.unittest_runs = 0
        self.py_compile_runs = 0

    def run(self, argv, cwd, timeout):
        args = [str(a) for a in argv]
        self.calls.append({"argv": args, "cwd": str(cwd), "timeout": timeout})
        if "unittest" in args:
            self.unittest_runs += 1
            if self.unittest_handler is not None:
                return self.unittest_handler(self.unittest_runs, args, Path(cwd))
            return CommandResult(0, "OK", "")
        if "py_compile" in args:
            self.py_compile_runs += 1
            if self.py_compile_handler is not None:
                return self.py_compile_handler(self.py_compile_runs, args, Path(cwd))
            return CommandResult(0, "", "")
        return CommandResult(0, "ok", "")

    def subcommands(self):
        out = []
        for call in self.calls:
            argv = call["argv"]
            if argv and argv[0].endswith("git") or argv and "git" == Path(argv[0]).name:
                idx = 2
                while idx < len(argv) and argv[idx] in ("-C", "-c"):
                    idx += 2
                out.append(argv[idx] if idx < len(argv) else "")
            else:
                out.append(Path(argv[0]).name if argv else "")
        return out

    def args_with(self, needle):
        return [c["argv"] for c in self.calls if needle in c["argv"]]


class SeqLLM:
    def __init__(self, responses, *, enabled=True):
        self.enabled = enabled
        self.responses = list(responses)
        self.prompts = []

    def complete(self, prompt, *, system=None, max_tokens=None):
        self.prompts.append(prompt)
        if not self.responses:
            raise AssertionError("LLM response sequence exhausted")
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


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


def plan_json(edits, summary="수정"):
    return json.dumps({"summary": summary, "edits": edits}, ensure_ascii=False)


def edit(path, search, replace):
    return {"path": path, "search": search, "replace": replace}


class SelfImproveTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.work = self.base / "work"
        self.work.mkdir()
        (self.work / "app.py").write_text(APP_SRC, encoding="utf-8")
        (self.work / "test_app.py").write_text(TEST_APP_SRC, encoding="utf-8")
        self.env = {"GITHUB_TOKEN": GITHUB_SECRET, "LLM_API_KEY": LLM_SECRET}
        self.state = {"daily_count": {"date": None, "count": 0}, "last_task": None}
        self.logs = []
        self.runner = ScriptedRunner()
        self.github = FakeGitHub()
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
                "self_improve": {"enabled": True},
            }
        }

    def tearDown(self):
        self.tmp.cleanup()

    def build(self, llm, *, config=None, work_dir=None):
        cfg = self.config if config is None else config
        return MiniCoder(
            self.env, cfg, base_dir=self.base, state=self.state, llm_client=llm,
            now_fn=lambda: NOW, log=self.logs.append, runner=self.runner,
            github_client=self.github, save_fn=lambda: None,
        )

    def lessons_path(self):
        return self.base / "state" / "lessons.jsonl"

    def app_test_handler(self):
        def handler(_n, _args, _cwd):
            src = (self.work / "app.py").read_text(encoding="utf-8")
            if 'return "hi"' in src:
                return CommandResult(0, "OK", "")
            return CommandResult(1, "", FAIL_OUTPUT)
        return handler


class ConfigAndSelectionTests(SelfImproveTestBase):
    def test_self_improve_defaults_opt_in_and_hard_caps(self):
        default = DEFAULT_MINI_CODER_CONFIG["self_improve"]
        self.assertIs(default["enabled"], False)
        self.assertEqual(default["max_fix_attempts"], AUTO_FIX_MAX_ATTEMPTS)
        self.assertEqual(default["max_fix_attempts"], 2)
        self.assertEqual(default["verify_timeout_seconds"], AUTO_FIX_TIMEOUT_SECONDS)
        self.assertEqual(default["verify_timeout_seconds"], 60)
        self.assertEqual(default["lessons_max_records"], 200)
        self.assertEqual(default["lessons_max_inject"], 3)
        settings = build_settings({"mini_coder": {
            "self_improve": {
                "enabled": True,
                "max_fix_attempts": 99,
                "verify_timeout_seconds": 999,
                "lessons_max_records": 9999,
                "lessons_max_inject": 99,
                "slice_radius_lines": 500,
                "outline_max_lines": 500,
                "error_context_lines": 500,
                "lessons_path": "../escape.jsonl",
            }
        }})
        si = settings["self_improve"]
        self.assertIs(si["enabled"], True)
        self.assertEqual(si["max_fix_attempts"], 2)
        self.assertEqual(si["verify_timeout_seconds"], 60)
        self.assertEqual(si["lessons_max_records"], 200)
        self.assertEqual(si["lessons_max_inject"], 3)
        self.assertEqual(si["slice_radius_lines"], 60)
        self.assertEqual(si["outline_max_lines"], 60)
        self.assertEqual(si["error_context_lines"], 20)
        self.assertEqual(si["lessons_path"], "state/lessons.jsonl")
        # .jsonl 이 아니면 경로를 받지 않는다 (기존 저장소 파일 덮어쓰기 방지)
        bad_path = build_settings({"mini_coder": {"self_improve": {"lessons_path": "README.md"}}})
        self.assertEqual(bad_path["self_improve"]["lessons_path"], "state/lessons.jsonl")
        # 옵트인은 엄격히 True 만
        self.assertIs(build_settings({"mini_coder": {"self_improve": {"enabled": "yes"}}})
                      ["self_improve"]["enabled"], False)
        self.assertIs(build_settings({"mini_coder": {}})["self_improve"]["enabled"], False)

    def test_select_related_tests_only_matching_names(self):
        nested = self.work / "tools" / "w" / "modules"
        nested.mkdir(parents=True)
        (nested / "repo_map.py").write_text("# x\n", encoding="utf-8")
        top = self.work / "tools" / "w"
        (top / "test_repo_map.py").write_text("# t\n", encoding="utf-8")
        (top / "test_repo_map_extra.py").write_text("# t\n", encoding="utf-8")
        (top / "test_other.py").write_text("# t\n", encoding="utf-8")
        docs = self.work / "docs"
        docs.mkdir()
        (docs / "readme.md").write_text("# doc\n", encoding="utf-8")
        found = select_related_tests(["tools/w/modules/repo_map.py"], self.work)
        self.assertEqual(found, [("tools/w", ["test_repo_map", "test_repo_map_extra"])])
        # 테스트 파일 자체를 고치면 그 테스트만
        self.assertEqual(select_related_tests(["tools/w/test_repo_map.py"], self.work),
                         [("tools/w", ["test_repo_map"])])
        # 비-Python · 이탈 경로 · 관련 없는 파일은 선택하지 않는다
        self.assertEqual(select_related_tests(["docs/readme.md"], self.work), [])
        self.assertEqual(select_related_tests(["../outside/x.py"], self.work), [])
        self.assertEqual(select_related_tests(["tools/w/../../x.py"], self.work), [])
        self.assertEqual(select_related_tests(["tools/w/modules/nothing.py"], self.work), [])
        # 루트 테스트
        self.assertEqual(select_related_tests(["app.py"], self.work),
                         [("", ["test_app"])])

    def test_build_self_improve_commands(self):
        nested = self.work / "tools" / "w" / "modules"
        nested.mkdir(parents=True)
        (nested / "repo_map.py").write_text("# x\n", encoding="utf-8")
        (self.work / "tools" / "w" / "test_repo_map.py").write_text("# t\n", encoding="utf-8")
        cmds = build_self_improve_commands("python_unittest",
                                           ["tools/w/modules/repo_map.py"], work_dir=self.work)
        self.assertEqual(len(cmds), 2)
        self.assertEqual(cmds[0][0], ["python3", "-m", "py_compile", "tools/w/modules/repo_map.py"])
        self.assertEqual(cmds[0][1], str(self.work))
        self.assertEqual(cmds[1][0], ["python3", "-m", "unittest", "test_repo_map"])
        self.assertEqual(cmds[1][1], str(self.work / "tools" / "w"))
        only_compile = build_self_improve_commands("py_compile", ["app.py", "note.txt"],
                                                   work_dir=self.work)
        self.assertEqual([c[0] for c in only_compile],
                         [["python3", "-m", "py_compile", "app.py"]])
        self.assertEqual(build_self_improve_commands("python_unittest", ["note.txt"],
                                                     work_dir=self.work), [])
        with self.assertRaises(MiniCoderError):
            build_self_improve_commands("shell", ["app.py"], work_dir=self.work)

    def test_error_signature_and_excerpt(self):
        out_a = '  File "/tmp/x/test_a.py", line 12, in test_x\nAssertionError: 1 != 2\nFAIL: test_x (test_a.T)'
        out_b = out_a.replace("line 12", "line 99").replace("/tmp/x/test_a.py", "/tmp/y/test_a.py")
        out_c = out_a.replace("AssertionError: 1 != 2", "TypeError: bad")
        self.assertEqual(error_signature(out_a), error_signature(out_b))
        self.assertNotEqual(error_signature(out_a), error_signature(out_c))
        lines = [f"line {i}" for i in range(1, 61)]
        (self.work / "long.py").write_text("\n".join(lines) + "\n", encoding="utf-8")
        excerpt = extract_error_excerpts(
            'File "long.py", line 30',
            ["long.py"], self.work, radius=10, max_excerpts=1, max_chars=2000)
        self.assertIn("--- 오류 위치: long.py L20-40 ---", excerpt)
        self.assertIn("line 20", excerpt)
        self.assertIn("line 40", excerpt)
        self.assertNotIn("line 19\n", excerpt)
        self.assertNotIn("line 41", excerpt)


class RetryPromptRedactionTests(SelfImproveTestBase):
    def test_retry_prompt_redacts_error_excerpts_directly(self):
        llm = SeqLLM([])
        coder = self.build(llm)
        workspace = Workspace(self.work)
        excerpts = ("--- 오류 위치: app.py L1-2 ---\n"
                    f'GITHUB_TOKEN = "{GITHUB_SECRET}"\nLLM_API_KEY = "{LLM_SECRET}"\n')
        prompt = coder._build_retry_prompt(
            alias="demo", repo="narcionv-dev/kkabi-remote-web", instruction="고쳐줘",
            settings=coder.settings, workspace=workspace, edited_paths=["app.py"], attempt=1,
            error_label="unittest", error_output=f"FAIL {GITHUB_SECRET}",
            error_excerpts=excerpts, lessons_block="")
        self.assertNotIn(GITHUB_SECRET, prompt)
        self.assertNotIn(LLM_SECRET, prompt)
        self.assertIn("***", prompt)
        self.assertIn("--- 오류 위치: app.py L1-2 ---", prompt)
        self.assertIn("오류 요약", prompt)

    def test_retry_prompt_redacts_excerpts_in_full_auto_fix_loop(self):
        # 실행 중 실패 테스트 파일(발췌 원본)에 비밀값이 있어도 재시도 프롬프트에 새면 안 된다.
        leaky_test_src = (f'DEBUG_TOKEN = "{GITHUB_SECRET}"\n' + TEST_APP_SRC)
        (self.work / "test_app.py").write_text(leaky_test_src, encoding="utf-8")
        self.runner.unittest_handler = self.app_test_handler()
        llm = SeqLLM([
            plan_json([edit("app.py", "hello", "bye")], summary="잘못된 수정"),
            plan_json([edit("app.py", "bye", "hi")], summary="hi 로 수정"),
        ])
        coder = self.build(llm)
        out = coder.handle_command("demo app.py greet 함수가 hi 를 반환하도록 고쳐줘")
        self.assertIn("✅ 미니 코더 완료", out)
        self.assertEqual(len(llm.prompts), 2)
        retry_prompt = llm.prompts[1]
        self.assertIn("--- 오류 위치: test_app.py", retry_prompt)
        self.assertNotIn(GITHUB_SECRET, retry_prompt)
        self.assertIn("***", retry_prompt)


class AutoFixLoopTests(SelfImproveTestBase):
    def test_retry_success_flow(self):
        self.runner.unittest_handler = self.app_test_handler()
        llm = SeqLLM([
            plan_json([edit("app.py", "hello", "bye")], summary="잘못된 수정"),
            plan_json([edit("app.py", "bye", "hi")], summary="hi 로 수정"),
        ])
        coder = self.build(llm)
        out = coder.handle_command("demo app.py greet 함수가 hi 를 반환하도록 고쳐줘")
        lines = out.splitlines()
        self.assertEqual(len(lines), 2, out)
        self.assertTrue(lines[0].startswith("✅ 미니 코더 완료 — demo"), out)
        self.assertIn("Draft PR #7", lines[1])
        self.assertIn("파일 1개 수정", lines[1])
        # LLM 2회(초기 + 자율 수정 1회), 프롬프트에 오류 메시지·±10줄 발췌 포함
        self.assertEqual(len(llm.prompts), 2)
        retry_prompt = llm.prompts[1]
        self.assertIn("이전 수정 시도가 검증", retry_prompt)
        self.assertIn("AssertionError", retry_prompt)
        self.assertIn("--- 오류 위치: test_app.py L1-7 ---", retry_prompt)
        self.assertIn('self.assertEqual(app.greet(), "hi")', retry_prompt)
        # 검증은 py_compile → 관련 테스트(test_app)만, 실행당 60초 강제
        self.assertEqual(self.runner.py_compile_runs, 2)
        self.assertEqual(self.runner.unittest_runs, 2)
        unittests = self.runner.args_with("unittest")
        self.assertEqual(len(unittests), 2)
        for argv in unittests:
            self.assertEqual(argv, ["python3", "-m", "unittest", "test_app"])
        for call in self.runner.calls:
            if "unittest" in call["argv"] or "py_compile" in call["argv"]:
                self.assertEqual(call["timeout"], 60.0)
        self.assertEqual((self.work / "app.py").read_text(encoding="utf-8"),
                         'def greet():\n    return "hi"\n')
        # 커밋·푸시·Draft PR 1회 · 본문 ≤ 1,500 B · 자율 수정 기록
        self.assertEqual(len(self.runner.args_with("commit")), 1)
        self.assertEqual(len(self.runner.args_with("push")), 1)
        self.assertEqual(len(self.github.calls), 1)
        body = self.github.calls[0]["body"]
        self.assertLessEqual(len(body.encode("utf-8")), 1500)
        self.assertIn("자율 수정 1회 후 통과", body)
        # 일일 카운트는 1회만 소비
        self.assertEqual(self.state["daily_count"]["count"], 1)
        self.assertFalse(self.lessons_path().exists())

    def test_same_error_repeats_stops_immediately(self):
        self.runner.unittest_handler = self.app_test_handler()
        llm = SeqLLM([
            plan_json([edit("app.py", "hello", "bye1")], summary="첫 시도"),
            plan_json([edit("app.py", "bye1", "bye2")], summary="두 번째 시도"),
            plan_json([edit("app.py", "bye2", "bye3")], summary="세 번째 시도"),
        ])
        coder = self.build(llm)
        out = coder.handle_command("demo app.py greet 함수 수정")
        lines = out.splitlines()
        self.assertEqual(len(lines), 2, out)
        self.assertIn("검증 테스트 실패", lines[0])
        self.assertIn("커밋/푸시/PR 안 함", lines[1])
        self.assertIn("자율 수정 1회 시도", lines[1])
        # 동일 오류 시그니처 반복 → 두 번째 자율 수정(3번째 LLM 호출)은 하지 않는다
        self.assertEqual(len(llm.prompts), 2)
        self.assertEqual(self.runner.unittest_runs, 2)
        self.assertEqual((self.work / "app.py").read_text(encoding="utf-8"), APP_SRC)
        self.assertEqual(self.runner.args_with("commit"), [])
        self.assertEqual(self.runner.args_with("push"), [])
        self.assertEqual(self.github.calls, [])
        # 오답노트 자동 기록 (source=ci, 파일명 태그, 증상·수정 요약)
        self.assertTrue(self.lessons_path().exists())
        recs = LessonStore(self.lessons_path(), redactor=make_redactor(self.env)).load()
        self.assertGreaterEqual(len(recs), 1)
        rec = recs[-1]
        self.assertEqual(rec["source"], "ci")
        self.assertIn("app.py", rec["tags"])
        self.assertIn("app", rec["tags"])
        self.assertIn("assertionerror", rec["symptom"])
        self.assertEqual(rec["fix"], "두 번째 시도")
        self.assertNotIn(GITHUB_SECRET, self.lessons_path().read_text(encoding="utf-8"))

    def test_max_two_retries_with_different_errors(self):
        def handler(n, _args, _cwd):
            return CommandResult(1, "", (
                f"FAIL: test_case_{n} (test_app.AppTest)\n"
                f'  File "test_app.py", line {5 + n}, in test_case_{n}\n'
                f"AssertionError: case {n} failed\n"
            ))
        self.runner.unittest_handler = handler
        llm = SeqLLM([
            plan_json([edit("app.py", "hello", "a")], summary="초기"),
            plan_json([edit("app.py", "a", "b")], summary="수정 1"),
            plan_json([edit("app.py", "b", "c")], summary="수정 2"),
        ])
        coder = self.build(llm)
        out = coder.handle_command("demo app.py greet 함수 수정")
        lines = out.splitlines()
        self.assertEqual(len(lines), 2, out)
        self.assertIn("검증 테스트 실패", lines[0])
        self.assertIn("자율 수정 2회 시도", lines[1])
        self.assertEqual(len(llm.prompts), 3)
        self.assertEqual(self.runner.unittest_runs, 3)
        self.assertEqual((self.work / "app.py").read_text(encoding="utf-8"), APP_SRC)
        self.assertEqual(self.github.calls, [])
        recs = LessonStore(self.lessons_path(), redactor=make_redactor(self.env)).load()
        self.assertEqual(recs[-1]["fix"], "수정 2")

    def test_py_compile_failure_excerpt_then_retry_success(self):
        def compile_handler(n, _args, _cwd):
            src = (self.work / "app.py").read_text(encoding="utf-8")
            if "def greet(:" in src:
                return CommandResult(1, "", (
                    'File "app.py", line 1\n'
                    "    def greet(:\n"
                    "              ^\n"
                    "SyntaxError: invalid syntax\n"
                ))
            return CommandResult(0, "", "")
        self.runner.py_compile_handler = compile_handler
        self.runner.unittest_handler = self.app_test_handler()
        llm = SeqLLM([
            plan_json([edit("app.py", "def greet():", "def greet(:")], summary="문법 실수"),
            plan_json([edit("app.py", 'def greet(:\n    return "hello"',
                            'def greet():\n    return "hi"')], summary="문법 복구"),
        ])
        coder = self.build(llm)
        out = coder.handle_command("demo app.py greet 함수 수정")
        self.assertIn("✅ 미니 코더 완료", out)
        self.assertEqual(len(llm.prompts), 2)
        retry_prompt = llm.prompts[1]
        self.assertIn("SyntaxError", retry_prompt)
        self.assertIn("--- 오류 위치: app.py L1-2 ---", retry_prompt)
        self.assertIn("def greet(:", retry_prompt)
        self.assertEqual(self.runner.py_compile_runs, 2)
        self.assertEqual((self.work / "app.py").read_text(encoding="utf-8"),
                         'def greet():\n    return "hi"\n')

    def test_no_related_tests_runs_only_py_compile(self):
        (self.work / "test_app.py").unlink()
        llm = SeqLLM([plan_json([edit("app.py", "hello", "hi")], summary="hi 로")])
        coder = self.build(llm)
        out = coder.handle_command("demo app.py greet 수정")
        self.assertIn("✅ 미니 코더 완료", out)
        self.assertEqual(self.runner.py_compile_runs, 1)
        self.assertEqual(self.runner.unittest_runs, 0)
        self.assertIn("py_compile", out)

    def test_retry_security_block_restores_and_records_guard_lesson(self):
        self.runner.unittest_handler = self.app_test_handler()
        llm = SeqLLM([
            plan_json([edit("app.py", "hello", "bye")], summary="1차"),
            plan_json([edit("app.py", 'return "bye"', 'return os.system("id")')],
                      summary="위험한 재시도"),
        ])
        coder = self.build(llm)
        out = coder.handle_command("demo app.py greet 함수 수정")
        lines = out.splitlines()
        self.assertEqual(lines[0], "SECURITY BLOCK")
        self.assertIn("Unsafe code change detected", lines[1])
        self.assertEqual(lines[2], "PR creation cancelled.")
        self.assertEqual((self.work / "app.py").read_text(encoding="utf-8"), APP_SRC)
        self.assertEqual(self.runner.args_with("commit"), [])
        self.assertEqual(self.github.calls, [])
        recs = LessonStore(self.lessons_path(), redactor=make_redactor(self.env)).load()
        self.assertGreaterEqual(len(recs), 1)
        self.assertEqual(recs[-1]["source"], "guard")
        self.assertIn("app.py", recs[-1]["tags"])

    def test_lessons_injected_only_for_exact_tag_match(self):
        store = LessonStore(self.lessons_path(), redactor=make_redactor(self.env))
        store.record(repo="narcionv-dev/kkabi-remote-web", tags=["app.py"],
                     symptom="과거 실패 사례", fix="hi 로 바꾸면 됨", source="ci")
        store.record(repo="narcionv-dev/kkabi-remote-web", tags=["unrelated.py"],
                     symptom="노이즈 항목", fix="무시", source="ci")
        llm = SeqLLM([plan_json([edit("app.py", "hello", "hi")], summary="hi 로")])
        coder = self.build(llm)
        out = coder.handle_command("demo app.py greet 함수를 hi 로 고쳐줘")
        self.assertIn("✅ 미니 코더 완료", out)
        prompt = llm.prompts[0]
        self.assertIn("오답노트", prompt)
        self.assertIn("과거 실패 사례", prompt)
        self.assertNotIn("노이즈 항목", prompt)
        # 일치하는 태그가 없으면 오답노트 섹션 자체를 넣지 않는다
        other_cfg = copy.deepcopy(self.config)
        other_cfg["mini_coder"]["self_improve"]["lessons_path"] = "state2/lessons.jsonl"
        store2 = LessonStore(self.base / "state2" / "lessons.jsonl",
                             redactor=make_redactor(self.env))
        store2.record(repo="narcionv-dev/kkabi-remote-web", tags=["other.py"],
                      symptom="다른 파일 사례", fix="x", source="ci")
        llm2 = SeqLLM([plan_json([edit("app.py", "hello", "hi")], summary="hi 로")])
        coder2 = self.build(llm2, config=other_cfg)
        coder2.handle_command("demo app.py greet 함수를 hi 로 고쳐줘")
        self.assertNotIn("오답노트", llm2.prompts[0])
        self.assertNotIn("다른 파일 사례", llm2.prompts[0])

    def test_repo_map_prompt_reduces_more_than_50_percent(self):
        work2 = self.base / "work2"
        work2.mkdir()
        big_lines = []
        for i in range(80):
            big_lines.extend([
                f"def calc_{i}(value, factor=2):",
                f"    step = value * {i}",
                "    step += factor",
                "    if step > 100:",
                "        step = step % 100",
                "    return step",
                "",
            ])
        (work2 / "big.py").write_text("\n".join(big_lines) + "\n", encoding="utf-8")
        for name in ("other_a.py", "other_b.py", "other_c.py"):
            chunks = []
            for i in range(60):
                chunks.extend([f"def zeta_{i}(x):", f"    y = x + {i}", "    return y", ""])
            (work2 / name).write_text("\n".join(chunks) + "\n", encoding="utf-8")

        class DummyLLM:
            enabled = True

        instruction = "big.py calc_45 함수를 고쳐줘"
        legacy_cfg = copy.deepcopy(self.config)
        legacy_cfg["mini_coder"]["allowed_repos"]["demo"]["work_dir"] = str(work2)
        del legacy_cfg["mini_coder"]["self_improve"]
        legacy = MiniCoder(self.env, legacy_cfg, base_dir=self.base, state={},
                           llm_client=DummyLLM(), log=lambda m: None)
        legacy_prompt = legacy._build_prompt("demo", "narcionv-dev/kkabi-remote-web",
                                             instruction, legacy.settings, Workspace(work2))
        new_cfg = copy.deepcopy(self.config)
        new_cfg["mini_coder"]["allowed_repos"]["demo"]["work_dir"] = str(work2)
        new = MiniCoder(self.env, new_cfg, base_dir=self.base, state={},
                        llm_client=DummyLLM(), log=lambda m: None)
        new_prompt = new._build_prompt("demo", "narcionv-dev/kkabi-remote-web",
                                       instruction, new.settings, Workspace(work2))
        self.assertLess(len(new_prompt), len(legacy_prompt) * 0.5,
                        f"new={len(new_prompt)} legacy={len(legacy_prompt)}")
        self.assertIn("def calc_45(", new_prompt)
        self.assertIn("OUTLINE:", new_prompt)
        self.assertNotIn("def calc_45(", legacy_prompt)
        self.assertLessEqual(len([b for b in new_prompt.split("### FILE:")[1:]]), 3)

    def test_disabled_self_improve_keeps_legacy_gate(self):
        cfg = copy.deepcopy(self.config)
        del cfg["mini_coder"]["self_improve"]
        llm = SeqLLM([plan_json([edit("app.py", "hello", "hi")], summary="hi 로")])
        coder = self.build(llm, config=cfg)
        out = coder.handle_command("demo app.py 수정")
        self.assertIn("✅ 미니 코더 완료", out)
        self.assertEqual(len(llm.prompts), 1)
        unittests = self.runner.args_with("unittest")
        self.assertEqual(len(unittests), 1)
        self.assertEqual(unittests[0], ["python3", "-m", "unittest", "discover",
                                        "-s", ".", "-p", "test_*.py"])
        unittest_calls = [c for c in self.runner.calls if "unittest" in c["argv"]]
        self.assertEqual(unittest_calls[0]["timeout"], 120.0)
        self.assertFalse(self.lessons_path().exists())


class FailureCodeAutoFixTests(SelfImproveTestBase):
    """자율 수정 루프 각 실패 분기의 고정 실패 코드 태그 검증."""

    def test_timeout_emits_verify_timeout(self):
        def handler(_n, _args, _cwd):
            return CommandResult(-1, "", "timeout", timed_out=True)
        self.runner.unittest_handler = handler
        llm = SeqLLM([
            plan_json([edit("app.py", "hello", "bye")], summary="초기"),
            plan_json([edit("app.py", "bye", "hi")], summary="수정 1"),
        ])
        coder = self.build(llm)
        out = coder.handle_command("demo app.py greet 함수 수정")
        lines = out.splitlines()
        self.assertEqual(len(lines), 2, out)
        self.assertIn("검증 테스트 실패", lines[0])
        self.assertTrue(lines[0].endswith("[VERIFY_TIMEOUT]"), lines[0])
        self.assertIn("python_unittest exit -1", lines[1])
        self.assertIn("자율 수정 1회 시도", lines[1])
        self.assertNotIn("[TEST_FAIL]", out)
        self.assertEqual(self.github.calls, [])

    def test_retry_llm_error_emits_llm_error(self):
        self.runner.unittest_handler = self.app_test_handler()
        llm = SeqLLM([
            plan_json([edit("app.py", "hello", "bye")], summary="잘못된 수정"),
            RuntimeError("boom"),
        ])
        coder = self.build(llm)
        out = coder.handle_command("demo app.py greet 함수 수정")
        lines = out.splitlines()
        self.assertEqual(len(lines), 2, out)
        self.assertIn("검증 테스트 실패", lines[0])
        self.assertTrue(lines[0].endswith("[LLM_ERROR]"), lines[0])
        self.assertIn("LLM 호출 실패", lines[1])
        self.assertNotIn("exit -1", out)
        self.assertIn("자율 수정 1회 시도", lines[1])
        self.assertEqual(self.github.calls, [])

    def test_retry_plan_rejected_emits_plan_rejected(self):
        self.runner.unittest_handler = self.app_test_handler()
        llm = SeqLLM([
            plan_json([edit("app.py", "hello", "bye")], summary="잘못된 수정"),
            "not json at all",
            "still not json",
        ])
        coder = self.build(llm)
        out = coder.handle_command("demo app.py greet 함수 수정")
        lines = out.splitlines()
        self.assertEqual(len(lines), 2, out)
        self.assertIn("검증 테스트 실패", lines[0])
        self.assertTrue(lines[0].endswith("[PLAN_REJECTED]"), lines[0])
        self.assertIn("계획 거부", lines[1])
        self.assertNotIn("exit -1", out)
        self.assertEqual(self.github.calls, [])

    def test_retry_edit_rejected_emits_edit_rejected(self):
        self.runner.unittest_handler = self.app_test_handler()
        llm = SeqLLM([
            plan_json([edit("app.py", "hello", "bye")], summary="잘못된 수정"),
            plan_json([edit("app.py", "not-in-file", "hi")], summary="수정 1"),
            plan_json([edit("app.py", "not-in-file", "hi")], summary="수정 2"),
        ])
        coder = self.build(llm)
        out = coder.handle_command("demo app.py greet 함수 수정")
        lines = out.splitlines()
        self.assertEqual(len(lines), 2, out)
        self.assertIn("검증 테스트 실패", lines[0])
        self.assertTrue(lines[0].endswith("[EDIT_REJECTED]"), lines[0])
        self.assertIn("편집 거부", lines[1])
        self.assertNotIn("exit -1", out)
        self.assertEqual(self.github.calls, [])

    def test_test_failure_emits_test_fail(self):
        def handler(n, _args, _cwd):
            return CommandResult(1, "", (
                f"FAIL: test_case_{n} (test_app.AppTest)\n"
                f'  File "test_app.py", line {5 + n}, in test_case_{n}\n'
                f"AssertionError: case {n} failed\n"
            ))
        self.runner.unittest_handler = handler
        llm = SeqLLM([
            plan_json([edit("app.py", "hello", "a")], summary="초기"),
            plan_json([edit("app.py", "a", "b")], summary="수정 1"),
            plan_json([edit("app.py", "b", "c")], summary="수정 2"),
        ])
        coder = self.build(llm)
        out = coder.handle_command("demo app.py greet 함수 수정")
        lines = out.splitlines()
        self.assertEqual(len(lines), 2, out)
        self.assertTrue(lines[0].endswith("[TEST_FAIL]"), lines[0])
        self.assertIn("python_unittest exit 1", lines[1])
        self.assertIn("자율 수정 2회 시도", lines[1])


if __name__ == "__main__":
    unittest.main()

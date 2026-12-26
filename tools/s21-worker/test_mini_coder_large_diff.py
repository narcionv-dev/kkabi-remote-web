"""Mini Coder 변경량 상한 테스트 — 파일 수 > 5 · 추가+삭제 라인 > 300 (설정으로 조정 가능)."""

from __future__ import annotations

import copy
import json
import unittest

from test_mini_coder_diff_security import (
    DiffSecurityTestBase, FakeGitHub, FakeLLM, FakeRunner,
)


def edit(path, search, replace):
    return {"path": path, "search": search, "replace": replace}


class LargeDiffTests(DiffSecurityTestBase):
    def add_files(self, count):
        contents = {}
        for i in range(count):
            name = f"file{i}.txt"
            content = f"value{i}\n"
            (self.work / name).write_text(content, encoding="utf-8")
            contents[name] = content
        return contents

    def plan(self, edits):
        return json.dumps({"summary": "큰 변경", "edits": edits}, ensure_ascii=False)

    def cfg_with(self, **extra):
        cfg = copy.deepcopy(self.config)
        cfg["mini_coder"].update(extra)
        return cfg

    def test_too_many_files_blocks_by_default(self):
        files = self.add_files(6)
        edits = [edit(name, content.strip(), f"changed{i}") for i, (name, content) in enumerate(files.items())]
        cfg = self.cfg_with(max_files=10)
        self.config = cfg
        coder = self.build(llm=FakeLLM(response=self.plan(edits)))
        out = coder.handle_command("demo 여러 파일 수정")
        lines = out.splitlines()
        self.assertEqual(lines[0], "SECURITY BLOCK")
        self.assertIn("Change too large", lines[1])
        self.assertIn("files 6 > 5", lines[1])
        self.assertEqual(lines[2], "PR creation cancelled.")
        self.assertEqual(self.github.calls, [])
        self.assertNotIn("commit", self.runner.subcommands())
        for i, (name, content) in enumerate(files.items()):
            self.assertEqual((self.work / name).read_text(encoding="utf-8"), content)

    def test_five_files_is_allowed(self):
        files = self.add_files(5)
        edits = [edit(name, content.strip(), f"changed{i}") for i, (name, content) in enumerate(files.items())]
        self.config = self.cfg_with(max_files=10)
        coder = self.build(llm=FakeLLM(response=self.plan(edits)))
        out = coder.handle_command("demo 다섯 파일 수정")
        self.assertIn("✅ 미니 코더 완료", out)
        self.assertEqual(len(self.github.calls), 1)

    def test_too_many_changed_lines_blocks_by_default(self):
        big = "\n".join(f"line{i}" for i in range(320))
        self.llm.response = self.plan([edit("app.py", "hello", big)])
        coder = self.build()
        out = coder.handle_command("demo 긴 변경")
        lines = out.splitlines()
        self.assertEqual(lines[0], "SECURITY BLOCK")
        self.assertIn("Change too large", lines[1])
        self.assertIn("lines", lines[1])
        self.assertEqual(lines[2], "PR creation cancelled.")
        self.assertEqual(self.github.calls, [])
        self.assertEqual((self.work / "app.py").read_text(encoding="utf-8"), "print('hello')\n")

    def test_exactly_300_changed_lines_is_allowed(self):
        # added 299 (+ removed 1) = 300 → 허용 경계
        big = "\n".join(f"line{i}" for i in range(299))
        self.llm.response = self.plan([edit("app.py", "hello", big)])
        coder = self.build()
        out = coder.handle_command("demo 경계 변경")
        self.assertIn("✅ 미니 코더 완료", out)
        self.assertEqual(len(self.github.calls), 1)

    def test_thresholds_are_configurable(self):
        # 파일 상한 2
        files = self.add_files(3)
        edits = [edit(name, content.strip(), "x") for name, content in files.items()]
        self.config = self.cfg_with(max_files=10, max_changed_files=2)
        coder = self.build(llm=FakeLLM(response=self.plan(edits)))
        out = coder.handle_command("demo 세 파일 수정")
        self.assertEqual(out.splitlines()[0], "SECURITY BLOCK")
        self.assertIn("files 3 > 2", out.splitlines()[1])
        # 라인 상한 1000 → 320줄 통과
        self.runner = FakeRunner()
        self.github = FakeGitHub()
        self.config = self.cfg_with(max_changed_lines=1000)
        big = "\n".join(f"line{i}" for i in range(320))
        coder2 = self.build(llm=FakeLLM(response=self.plan([edit("app.py", "hello", big)])))
        out2 = coder2.handle_command("demo 긴 변경 허용")
        self.assertIn("✅ 미니 코더 완료", out2)

    def test_smaller_line_limit_blocks_small_change(self):
        self.config = self.cfg_with(max_changed_lines=1)
        self.llm.response = self.plan([edit("app.py", "hello", "hi")])
        coder = self.build()
        out = coder.handle_command("demo 작은 변경")
        self.assertEqual(out.splitlines()[0], "SECURITY BLOCK")
        self.assertIn("lines 2 > 1", out.splitlines()[1])


if __name__ == "__main__":
    unittest.main()

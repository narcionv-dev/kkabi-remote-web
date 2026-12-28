"""modules/repo_map.py 테스트 — ast 목차 · 정규식 폴백 · ±30줄 슬라이스 · 입력 절감."""

from __future__ import annotations

import unittest

from modules.repo_map import (
    DEFAULT_OUTLINE_MAX_LINES, DEFAULT_SLICE_RADIUS, Symbol, build_context_block,
    extract_focus_terms, extract_outline, extract_symbols, find_focus_ranges,
    measure_reduction, merge_ranges, select_outline_symbols, symbol_matches,
)


class RepoMapTests(unittest.TestCase):
    def test_ast_symbols_signatures_and_ranges(self):
        src = (
            "import os\n"
            "\n"
            "class Greeter:\n"
            "    def __init__(self, name: str):\n"
            "        self.name = name\n"
            "\n"
            "    async def greet(self, loud: bool = False) -> str:\n"
            "        return self.name\n"
            "\n"
            "def top_level(items: list[int], *, limit: int = 3) -> dict:\n"
            "    return {}\n"
        )
        syms = extract_symbols(src)
        names = [(s.kind, s.qualname, s.start, s.end) for s in syms]
        self.assertIn(("class", "Greeter", 3, 8), names)
        self.assertIn(("def", "Greeter.__init__", 4, 5), names)
        self.assertIn(("def", "Greeter.greet", 7, 8), names)
        self.assertIn(("def", "top_level", 10, 11), names)
        greet = next(s for s in syms if s.qualname == "Greeter.greet")
        self.assertTrue(greet.signature.startswith("async def greet("))
        self.assertIn("-> str:", greet.signature)
        top = next(s for s in syms if s.qualname == "top_level")
        self.assertIn("limit: int=3", top.signature)
        self.assertTrue(symbol_matches(top, ["top_level"]))
        self.assertFalse(symbol_matches(top, ["top"]))

    def test_ast_parse_failure_falls_back_to_regex_def_class(self):
        broken = (
            "def broken(:\n"
            "    pass\n"
            "\n"
            "class Good:\n"
            "    def method(self, x):\n"
            "        return x\n"
            "\n"
            "def after():\n"
            "    return 1\n"
        )
        syms = extract_symbols(broken)
        self.assertEqual([s.name for s in syms], ["broken", "Good", "method", "after"])
        self.assertEqual(syms[1].kind, "class")
        self.assertEqual(syms[1].qualname, "Good")
        self.assertEqual(syms[2].qualname, "Good.method")
        self.assertEqual(syms[0].start, 1)
        self.assertEqual(syms[0].end, 2)
        self.assertEqual(syms[3].start, 8)
        # 깨진 파일도 컨텍스트 블록을 예외 없이 만든다
        block = build_context_block("broken.py", broken, focus_terms=["method"])
        self.assertIn("def broken(", block)
        self.assertIn("def method", block)

    def test_non_python_headers_regex(self):
        src = (
            "class RepoModel {\n"
            "  fun load(repo: String): List<String> {\n"
            "    return emptyList()\n"
            "  }\n"
            "}\n"
            "function initApp() {\n"
            "  return 1\n"
            "}\n"
        )
        syms = extract_symbols(src)
        names = [s.name for s in syms]
        self.assertIn("RepoModel", names)
        self.assertIn("load", names)
        self.assertIn("initApp", names)

    def test_merge_ranges_radius_and_clamp(self):
        merged = merge_ranges([(100, 100)], DEFAULT_SLICE_RADIUS, 200)
        self.assertEqual(merged, [(70, 130)])
        merged2 = merge_ranges([(10, 12), (20, 22)], 5, 100)
        self.assertEqual(merged2, [(5, 27)])
        clamped = merge_ranges([(1, 2), (60, 120)], 30, 100)
        self.assertEqual(clamped, [(1, 100)])
        self.assertEqual(merge_ranges([(10, 10)], 30, 0), [])

    def test_focus_symbol_slice_plus_outline_only(self):
        lines = ["import math", ""]
        for i in range(1, 25):
            lines.extend([
                f"def helper_{i}(value):",
                f"    # helper {i} comment",
                "    result = value + 1",
                "    result2 = result * 2",
                "    return result2",
                "",
            ])
        target_line = None
        for idx, line in enumerate(lines, 1):
            if line.startswith("def helper_12("):
                target_line = idx
        src = "\n".join(lines) + "\n"
        block = build_context_block("app.py", src, focus_terms=["helper_12"])
        self.assertIn(f"--- lines {target_line - DEFAULT_SLICE_RADIUS}-"
                      f"{target_line + 5 + DEFAULT_SLICE_RADIUS - 1} ---", block)
        self.assertIn("def helper_12(value):", block)
        # ±30줄 밖 먼 코드 본문은 들어가지 않는다(목차 시그니처만 남음)
        self.assertNotIn("# helper 1 comment", block)
        self.assertNotIn("# helper 24 comment", block)
        # 목차에는 시그니처가 있다
        self.assertIn("OUTLINE:", block)
        self.assertIn("def helper_1(value):", block)
        self.assertGreater(block.count("\ndef helper_"), 0)

    def test_outline_cap_40_lines_and_focus_priority(self):
        src = "\n\n".join(f"def f{i}(x):\n    return x" for i in range(60))
        syms = extract_symbols(src)
        self.assertEqual(len(syms), 60)
        outline = extract_outline(src, max_lines=DEFAULT_OUTLINE_MAX_LINES)
        self.assertLessEqual(len(outline), DEFAULT_OUTLINE_MAX_LINES)
        self.assertTrue(any("생략" in line for line in outline))
        focused = extract_outline(src, max_lines=10, focus_terms=["f45"])
        self.assertLessEqual(len(focused), 10)
        self.assertTrue(any("def f45(" in line for line in focused))
        chosen = select_outline_symbols(syms, ["f45"], max_lines=10)
        self.assertIn("f45", [s.name for s in chosen])

    def test_small_file_whole_and_empty_file(self):
        small = "x = 1\ny = 2\n"
        block = build_context_block("tiny.py", small)
        self.assertIn("x = 1\ny = 2", block)
        self.assertNotIn("OUTLINE:", block)
        empty = build_context_block("empty.py", "")
        self.assertIn("0 lines", empty)

    def test_build_context_max_chars_respected(self):
        src = "\n".join(f"def f{i}(x):\n    return x + {i}" for i in range(200))
        for limit in (200, 1200, 2500):
            block = build_context_block("big.py", src, focus_terms=["f150"],
                                        max_chars=limit)
            self.assertLessEqual(len(block), limit)

    def test_focus_terms_paths_and_identifiers(self):
        terms = extract_focus_terms("modules/repo_map.py 의 validate_edit_path 함수")
        self.assertIn("modules/repo_map.py", terms)
        self.assertIn("repo_map.py", terms)
        self.assertIn("repo_map", terms)
        self.assertIn("validate_edit_path", terms)
        # 2글자 이하 토큰은 제외
        self.assertNotIn("의", extract_focus_terms("의 of"))

    def test_measure_reduction_over_50_percent_on_large_file(self):
        lines = []
        for i in range(120):
            lines.extend([
                f"def calc_{i}(value, factor=2):",
                f"    step = value * {i}",
                "    step += factor",
                "    if step > 100:",
                "        step = step % 100",
                "    return step",
                "",
            ])
        src = "\n".join(lines) + "\n"
        block = build_context_block("calc.py", src, focus_terms=["calc_60"],
                                    max_chars=2500)
        stats = measure_reduction(src, block)
        self.assertGreater(stats["reduction_pct"], 50.0)
        self.assertLess(stats["context_chars"], stats["original_chars"] // 2)
        self.assertIn("def calc_60(", block)

    def test_find_focus_ranges_line_fallback(self):
        src = "# marker KEYWORD here\n" + "x = 1\n" * 20
        ranges = find_focus_ranges(src, ["keyword"])
        self.assertEqual(ranges[:1], [(1, 1)])


if __name__ == "__main__":
    unittest.main()

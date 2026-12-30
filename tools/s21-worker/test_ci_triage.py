"""modules/ci_triage.py 테스트 — ANSI 제거 · 타임스탬프 정리 · 꼬리/하이라이트 추출 · 시크릿 마스킹 ·
줄/요약 길이 예산 · URL 가드 · 순수 함수(정적) 검사."""

from __future__ import annotations

import ast
import unittest
from pathlib import Path

from modules.ci_triage import (
    DEFAULT_MAX_LINE_CHARS, DEFAULT_TAIL_LINES, MAX_HIGHLIGHT_LINES, MAX_SUMMARY_CHARS,
    MAX_TAIL_LINES, extract_failure_tail, format_ci_triage, normalize_tail_lines, strip_ansi,
)
from modules.formatting import make_redactor

MODULE_PATH = Path(__file__).resolve().parent / "modules" / "ci_triage.py"
RESULT_KEYS = {"highlights", "tail", "total_lines", "tail_lines", "omitted_lines", "truncated"}


class StaticSafetyTests(unittest.TestCase):
    def test_module_is_stdlib_only_pure_functions(self):
        source = MODULE_PATH.read_text(encoding="utf-8")
        tree = ast.parse(source)

        imports = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    imports.add(alias.name.split(".")[0])
            elif isinstance(node, ast.ImportFrom):
                if node.level == 0 and node.module:
                    imports.add(node.module.split(".")[0])
        self.assertLessEqual(imports, {"__future__", "re", "typing", "modules"}, imports)

        forbidden_calls = {
            "open", "eval", "exec", "__import__", "system", "popen", "remove", "unlink",
            "rmtree", "write_text", "write_bytes", "urlopen",
        }
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            if isinstance(func, ast.Name):
                self.assertNotIn(func.id, forbidden_calls)
            elif isinstance(func, ast.Attribute):
                self.assertNotIn(func.attr, forbidden_calls)

        identifiers = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Name):
                identifiers.add(node.id)
            elif isinstance(node, ast.Attribute):
                identifiers.add(node.attr)
        for token in ("subprocess", "socket", "urllib", "requests", "urlopen", "system", "popen"):
            self.assertNotIn(token, identifiers)
        self.assertNotIn("http.client", imports)

    def test_public_constants(self):
        self.assertEqual(DEFAULT_TAIL_LINES, 30)
        self.assertEqual(MAX_TAIL_LINES, 100)
        self.assertEqual(MAX_SUMMARY_CHARS, 3500)
        self.assertEqual(MAX_HIGHLIGHT_LINES, 5)
        self.assertEqual(DEFAULT_MAX_LINE_CHARS, 240)


class StripAnsiTests(unittest.TestCase):
    def test_removes_sgr_colors_and_keeps_text(self):
        self.assertEqual(strip_ansi("\x1b[31mERROR\x1b[0m: boom \x1b[1;32mok\x1b[0m"), "ERROR: boom ok")

    def test_removes_cursor_and_erase_sequences(self):
        self.assertEqual(strip_ansi("step 1\x1b[2K done\x1b[1A!"), "step 1 done!")

    def test_removes_osc_hyperlink(self):
        self.assertEqual(strip_ansi("\x1b]8;;https://example.com\x07link\x1b]8;;\x07 text"), "link text")

    def test_unterminated_osc_does_not_swallow_next_line(self):
        self.assertEqual(strip_ansi("a\x1b]0;title\nnext"), "a\nnext")

    def test_none_and_plain_text(self):
        self.assertEqual(strip_ansi(None), "")
        self.assertEqual(strip_ansi("plain text"), "plain text")


class NormalizationTests(unittest.TestCase):
    def setUp(self):
        self.red = make_redactor({})

    def test_timestamp_prefix_and_blank_line_collapse(self):
        log = (
            "\n\n2026-12-30T22:33:41.1234567Z first\n"
            "2026-12-30T22:33:42.0000000Z \n\n\n"
            "2026-12-30T22:33:43.5Z second\n\n"
        )
        result = extract_failure_tail(log, redactor=self.red)
        self.assertEqual(set(result), RESULT_KEYS)
        self.assertEqual(result["tail"], ["first", "", "second"])
        self.assertEqual(result["total_lines"], 3)
        self.assertEqual(result["highlights"], [])

    def test_non_timestamp_line_kept(self):
        result = extract_failure_tail("2026-12-30 22:33:41 still here\nok", redactor=self.red)
        self.assertEqual(result["tail"], ["2026-12-30 22:33:41 still here", "ok"])

    def test_control_chars_tabs_and_crlf(self):
        result = extract_failure_tail("a\tb\x00c\r\nd\x07e", redactor=self.red)
        self.assertEqual(result["tail"], ["a  bc", "de"])

    def test_line_length_limit_appends_ellipsis(self):
        result = extract_failure_tail("x" * 500, max_line_chars=50, redactor=self.red)
        self.assertEqual(len(result["tail"]), 1)
        self.assertLessEqual(len(result["tail"][0]), 50)
        self.assertTrue(result["tail"][0].endswith("…"))
        self.assertTrue(result["truncated"])

    def test_default_max_line_chars_240(self):
        result = extract_failure_tail("y" * 300, redactor=self.red)
        self.assertEqual(len(result["tail"][0]), DEFAULT_MAX_LINE_CHARS)
        self.assertTrue(result["tail"][0].endswith("…"))

    def test_korean_emoji_line_truncation_is_utf8_safe(self):
        line = "한글🙂" * 30
        result = extract_failure_tail(line, max_line_chars=20, redactor=self.red)
        shown = result["tail"][0]
        self.assertLessEqual(len(shown), 20)
        self.assertTrue(shown.endswith("…"))
        shown.encode("utf-8")  # 서로게이트 없이 인코딩 가능해야 한다

    def test_accepts_utf8_bytes_log(self):
        result = extract_failure_tail("ERROR 한글 실패\n다음 줄".encode("utf-8"), redactor=self.red)
        self.assertEqual(result["highlights"], ["ERROR 한글 실패"])
        self.assertEqual(result["tail"], ["다음 줄"])

    def test_lone_surrogate_is_sanitized(self):
        result = extract_failure_tail("ERROR bad \ud800 char\nok", redactor=self.red)
        for line in result["highlights"] + result["tail"]:
            line.encode("utf-8")
        self.assertTrue(any("ERROR bad" in line for line in result["highlights"]))


class TailSelectionTests(unittest.TestCase):
    def setUp(self):
        self.red = make_redactor({})

    def test_default_tail_is_last_30_lines(self):
        log = "\n".join(f"line {i}" for i in range(1, 201))
        result = extract_failure_tail(log, redactor=self.red)
        self.assertEqual(len(result["tail"]), 30)
        self.assertEqual(result["tail"][0], "line 171")
        self.assertEqual(result["tail"][-1], "line 200")
        self.assertEqual(result["total_lines"], 200)
        self.assertEqual(result["tail_lines"], 30)
        self.assertEqual(result["omitted_lines"], 170)
        self.assertTrue(result["truncated"])

    def test_custom_tail_lines(self):
        log = "\n".join(f"line {i}" for i in range(1, 11))
        result = extract_failure_tail(log, tail_lines=3, redactor=self.red)
        self.assertEqual(result["tail"], ["line 8", "line 9", "line 10"])
        self.assertEqual(result["omitted_lines"], 7)
        self.assertTrue(result["truncated"])

    def test_short_log_not_truncated(self):
        result = extract_failure_tail("one\ntwo\nthree", redactor=self.red)
        self.assertEqual(result["tail"], ["one", "two", "three"])
        self.assertEqual(result["omitted_lines"], 0)
        self.assertFalse(result["truncated"])

    def test_tail_lines_normalization_and_clamp(self):
        self.assertEqual(normalize_tail_lines(MAX_TAIL_LINES + 50), MAX_TAIL_LINES)
        self.assertEqual(normalize_tail_lines(0), DEFAULT_TAIL_LINES)
        self.assertEqual(normalize_tail_lines(-5), DEFAULT_TAIL_LINES)
        self.assertEqual(normalize_tail_lines("abc"), DEFAULT_TAIL_LINES)
        self.assertEqual(normalize_tail_lines(None), DEFAULT_TAIL_LINES)
        self.assertEqual(normalize_tail_lines(True), DEFAULT_TAIL_LINES)
        self.assertEqual(normalize_tail_lines(3), 3)
        self.assertEqual(normalize_tail_lines("7"), 7)

        log = "\n".join(f"l{i}" for i in range(1, 151))
        result = extract_failure_tail(log, tail_lines=500, redactor=self.red)
        self.assertEqual(len(result["tail"]), MAX_TAIL_LINES)
        self.assertEqual(result["tail"][0], "l51")
        self.assertEqual(result["tail_lines"], 100)

        result_zero = extract_failure_tail(log, tail_lines=0, redactor=self.red)
        self.assertEqual(len(result_zero["tail"]), DEFAULT_TAIL_LINES)
        self.assertEqual(result_zero["tail"][-1], "l150")

    def test_empty_log(self):
        for raw in (None, "", "   \n\n  "):
            result = extract_failure_tail(raw, redactor=self.red)
            self.assertEqual(result["highlights"], [])
            self.assertEqual(result["tail"], [])
            self.assertEqual(result["total_lines"], 0)
            self.assertFalse(result["truncated"])


class HighlightTests(unittest.TestCase):
    def setUp(self):
        self.red = make_redactor({})

    def test_detects_all_failure_keywords(self):
        keywords = (
            "ERROR: boom",
            "FAIL test_alpha",
            "Traceback (most recent call last):",
            "AssertionError: expected 1 got 2",
            "RuntimeError: Exception raised",
            "##[error]Process completed with exit code 1.",
            "Process completed with exit code 1.",
            "error: lowercase",
            "step FAILED",
        )
        for keyword in keywords:
            result = extract_failure_tail(f"start\n{keyword}\nend", redactor=self.red)
            self.assertEqual(result["highlights"], [keyword], keyword)
            self.assertNotIn(keyword, result["tail"])

    def test_highlights_capped_at_5_most_recent(self):
        lines = [f"ERROR item {i}" for i in range(1, 9)] + ["ok", "ok", "ok"]
        result = extract_failure_tail("\n".join(lines), redactor=self.red)
        self.assertEqual(result["highlights"], [f"ERROR item {i}" for i in range(4, 9)])
        self.assertEqual(len(result["highlights"]), MAX_HIGHLIGHT_LINES)
        # 마지막 30줄 안에 남은 오래된 ERROR 줄은 꼬리에 그대로 남고, 하이라이트와 겹치지 않는다
        self.assertEqual(result["tail"][:3], ["ERROR item 1", "ERROR item 2", "ERROR item 3"])
        self.assertEqual(result["tail"][-3:], ["ok", "ok", "ok"])
        self.assertFalse(set(result["highlights"]) & set(result["tail"]))

    def test_duplicate_highlight_text_shown_once(self):
        log = "ERROR dup\nFAIL dup2\nERROR dup\nnormal"
        result = extract_failure_tail(log, redactor=self.red)
        self.assertEqual(result["highlights"], ["FAIL dup2", "ERROR dup"])
        self.assertEqual(result["tail"], ["normal"])

    def test_highlight_and_tail_have_no_duplicate_text(self):
        log = "ERROR top problem\nline a\nline b\nERROR top problem\nline c"
        result = extract_failure_tail(log, redactor=self.red)
        self.assertEqual(result["highlights"], ["ERROR top problem"])
        self.assertEqual(result["tail"], ["line a", "line b", "line c"])
        self.assertFalse(set(result["highlights"]) & set(result["tail"]))

    def test_highlight_found_far_before_tail_window(self):
        lines = ["setup"] * 50 + ["ERROR: early failure"] + ["noise"] * 100
        result = extract_failure_tail("\n".join(lines), redactor=self.red)
        self.assertEqual(result["highlights"], ["ERROR: early failure"])
        self.assertEqual(len(result["tail"]), 30)
        self.assertEqual(result["tail"][0], "noise")
        self.assertTrue(all("ERROR" not in line for line in result["tail"]))

    def test_normal_lines_are_not_highlighted(self):
        log = "collecting...\ncollected 12 items\n12 passed in 0.4s"
        result = extract_failure_tail(log, redactor=self.red)
        self.assertEqual(result["highlights"], [])
        self.assertEqual(result["tail"], log.split("\n"))


class RedactionTests(unittest.TestCase):
    def test_default_redactor_masks_token_patterns(self):
        log = "fatal: using ghp_abcdefghijklmnop1234 for push\nok"
        result = extract_failure_tail(log)
        joined = "\n".join(result["highlights"] + result["tail"])
        self.assertNotIn("ghp_abcdefghijklmnop1234", joined)
        self.assertIn("ghp_***", joined)

    def test_explicit_redactor_masks_env_secret(self):
        secret = "super-secret-value-42"
        red = make_redactor({"MY_TOKEN": secret})
        log = f"ERROR login with {secret}\nline with {secret} again\nplain"
        result = extract_failure_tail(log, tail_lines=2, redactor=red)
        for line in result["highlights"] + result["tail"]:
            self.assertNotIn(secret, line)
        self.assertIn("***", result["highlights"][0])
        self.assertIn("***", result["tail"][0])

    def test_secret_masked_before_line_truncation(self):
        secret = "tok" + "9" * 60
        red = make_redactor({"API_TOKEN": secret})
        line = "ERROR " + secret + " " + "z" * 300
        result = extract_failure_tail(line, max_line_chars=60, redactor=red)
        shown = result["highlights"][0]
        self.assertNotIn(secret[:20], shown)
        self.assertIn("***", shown)
        self.assertLessEqual(len(shown), 60)

    def test_private_key_block_redacted_across_lines(self):
        key = (
            "-----BEGIN RSA PRIVATE KEY-----\n"
            "MIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSjAgEAAoIBAQC7\n"
            "-----END RSA PRIVATE KEY-----"
        )
        result = extract_failure_tail("ERROR key leaked\n" + key + "\nend", redactor=make_redactor({}))
        joined = "\n".join(result["highlights"] + result["tail"])
        self.assertNotIn("MIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSjAgEAAoIBAQC7", joined)
        self.assertIn("[REDACTED]", joined)

    def test_callable_redactor_accepted(self):
        result = extract_failure_tail("ERROR bearer abc", redactor=lambda s: s.replace("abc", "***"))
        self.assertEqual(result["highlights"], ["ERROR bearer ***"])

    def test_invalid_redactor_rejected(self):
        with self.assertRaises(TypeError):
            extract_failure_tail("ERROR x", redactor="not-a-redactor")


class ExtractBudgetTests(unittest.TestCase):
    def setUp(self):
        self.red = make_redactor({})

    def test_extract_enforces_max_chars_dropping_oldest_tail_lines(self):
        log = "\n".join(f"line {i:03d} " + "x" * 30 for i in range(60)) + "\nERROR tail boom"
        result = extract_failure_tail(log, tail_lines=30, max_chars=400, redactor=self.red)
        total_chars = sum(len(line) + 1 for line in result["highlights"] + result["tail"])
        self.assertLessEqual(total_chars, 400)
        self.assertEqual(result["highlights"], ["ERROR tail boom"])
        self.assertEqual(len(result["tail"]), 9)
        self.assertEqual(result["tail"][0][:8], "line 051")
        self.assertEqual(result["tail"][-1][:8], "line 059")
        self.assertTrue(result["truncated"])

    def test_tiny_max_chars_still_bounded(self):
        log = "ERROR " + "q" * 500 + "\n" + "\n".join("tail " + "w" * 100 for _ in range(30))
        result = extract_failure_tail(log, max_chars=120, redactor=self.red)
        total_chars = sum(len(line) + 1 for line in result["highlights"] + result["tail"])
        self.assertLessEqual(total_chars, 120)
        self.assertTrue(result["truncated"])


class FormatCiTriageTests(unittest.TestCase):
    def setUp(self):
        self.red = make_redactor({})
        self.log = "\n".join(
            [f"2026-12-30T22:33:{i:02d}.0000000Z step {i}" for i in range(1, 49)]
            + [
                "2026-12-30T22:34:00.0000000Z AssertionError: expected 200 got 500",
                "2026-12-30T22:34:01.0000000Z ##[error]Process completed with exit code 1.",
            ]
        )
        self.url = "https://github.com/narcionv-dev/kkabi-remote-web/actions/runs/123456789"

    def test_summary_contains_identity_and_sections(self):
        out = format_ci_triage(
            "narcionv-dev/kkabi-remote-web", 123456789, "CI", "c27c4be1234567890abcdef",
            self.log, job_name="s21-worker", url=self.url, redactor=self.red,
        )
        self.assertTrue(out.startswith("❌ CI 실패 — CI\n"))
        self.assertIn("repo=narcionv-dev/kkabi-remote-web · run=123456789 · job=s21-worker", out)
        self.assertIn("commit=c27c4be\n", out)
        self.assertIn(self.url, out)
        self.assertIn("🔎 핵심 오류 2줄", out)
        self.assertIn("• AssertionError: expected 200 got 500", out)
        self.assertIn("• ##[error]Process completed with exit code 1.", out)
        self.assertIn("📄 마지막 28줄 (전체 50줄)", out)
        self.assertIn("step 21\n", out)
        self.assertTrue(out.endswith("step 48"))
        self.assertNotIn("step 20\n", out)
        self.assertNotIn("2026-12-30T22:33", out)
        self.assertLessEqual(len(out), MAX_SUMMARY_CHARS)

    def test_no_job_name_and_no_url(self):
        out = format_ci_triage("o/r", 1, "CI", "abcdef1234", "ok", redactor=self.red)
        self.assertIn("repo=o/r · run=1\n", out)
        self.assertNotIn("job=", out)
        self.assertNotIn("https://github.com/", out)
        self.assertIn("commit=abcdef1", out)

    def test_url_only_allowed_for_github_https_prefix(self):
        base = format_ci_triage("o/r", 1, "CI", "abc1234", "ok", redactor=self.red)
        allowed = "https://github.com/o/r/actions/runs/1"
        with_url = format_ci_triage("o/r", 1, "CI", "abc1234", "ok", url=allowed, redactor=self.red)
        self.assertIn(allowed, with_url)
        bad_urls = (
            "http://github.com/o/r/actions/runs/1",
            "https://github.com.evil.example/o/r",
            "https://evil.example/https://github.com/o/r",
            "javascript:alert(1)",
            "https://github.com/o/r/actions/runs/1 extra",
            "https://github.com/o/r\nnext",
            "https://github.com/",
            "https://github.com/o/r/actions/runs/1?x=" + "a" * 400,
            "",
            None,
        )
        for bad in bad_urls:
            out = format_ci_triage("o/r", 1, "CI", "abc1234", "ok", url=bad, redactor=self.red)
            self.assertEqual(out, base, f"bad url was accepted: {bad!r}")

    def test_url_secret_is_masked(self):
        url = "https://github.com/o/r/actions/runs/1?token=supersecret123456"
        out = format_ci_triage("o/r", 1, "CI", "abc1234", "ok", url=url, redactor=self.red)
        self.assertNotIn("supersecret123456", out)
        self.assertIn("token=***", out)

    def test_header_fields_are_redacted_and_single_line(self):
        out = format_ci_triage(
            "o/r", "12\n3", "CI ghp_abcdefghijklmnop1234", "c27c4be\n",
            "ERROR ghp_zzzzzzzzzzzzzzzz9999", job_name="job\x1b[31m red\nline", redactor=self.red,
        )
        self.assertNotIn("ghp_abcdefghijklmnop1234", out)
        self.assertNotIn("ghp_zzzzzzzzzzzzzzzz9999", out)
        self.assertIn("ghp_***", out)
        self.assertNotIn("\x1b", out)
        self.assertIn("run=12 3", out)
        self.assertIn("job=job red line", out)
        header = out.split("\n\n")[0]
        self.assertEqual(len(header.splitlines()), 3)  # 제목 · meta · commit

    def test_body_secrets_are_masked(self):
        secret = "very-private-env-value"
        red = make_redactor({"SERVICE_SECRET": secret})
        log = f"ERROR failed with {secret}\nplain {secret} line\nok"
        out = format_ci_triage("o/r", 1, "CI", "abc1234", log, redactor=red)
        self.assertNotIn(secret, out)
        self.assertIn("ERROR failed with ***", out)
        self.assertIn("plain *** line", out)

    def test_total_length_bounded_for_huge_log(self):
        big_log = "\n".join(
            [f"2026-12-30T00:00:00.0000000Z line {i} " + ("가" * 180) for i in range(400)]
            + ["2026-12-30T00:00:01.0000000Z ERROR final failure"]
        )
        out = format_ci_triage("o/r", 99, "CI", "deadbeef", big_log, tail_lines=100, redactor=self.red)
        self.assertLessEqual(len(out), MAX_SUMMARY_CHARS)
        self.assertLessEqual(len(out.encode("utf-16-le")) // 2, MAX_SUMMARY_CHARS)
        self.assertIn("ERROR final failure", out)
        self.assertIn("🔎 핵심 오류 1줄", out)

    def test_old_lines_dropped_and_latest_kept(self):
        small = "\n".join([f"noise {i}" for i in range(200)] + ["ERROR boom"])
        out = format_ci_triage("o/r", 7, "CI", "abc1234", small, redactor=self.red)
        self.assertIn("• ERROR boom", out)
        self.assertIn("noise 199", out)
        self.assertIn("noise 171", out)
        self.assertNotIn("noise 170", out)
        self.assertIn("📄 마지막 29줄 (전체 201줄)", out)

    def test_empty_or_blank_log(self):
        for raw in ("", None, "   \n\n  "):
            out = format_ci_triage("o/r", 1, "CI", "abc1234", raw, redactor=self.red)
            self.assertIn("(요약할 로그 없음)", out)
            self.assertLessEqual(len(out), MAX_SUMMARY_CHARS)

    def test_default_redactor_used_when_none(self):
        out = format_ci_triage("o/r", 1, "CI", "abc1234", "ERROR ghp_abcdefghijklmnop1234")
        self.assertNotIn("ghp_abcdefghijklmnop1234", out)
        self.assertIn("ghp_***", out)

    def test_lone_surrogate_output_is_utf8_safe(self):
        out = format_ci_triage("o/r", 1, "CI", "abc1234", "ERROR bad \ud800 char", redactor=self.red)
        out.encode("utf-8")
        self.assertIn("ERROR bad", out)

    def test_run_id_none_and_empty_workflow_defaults(self):
        out = format_ci_triage(None, None, "", None, "ok\n", redactor=self.red)
        self.assertTrue(out.startswith("❌ CI 실패 — CI\n"))
        self.assertIn("repo=- · run=-", out)
        self.assertIn("commit=-", out)


if __name__ == "__main__":
    unittest.main()

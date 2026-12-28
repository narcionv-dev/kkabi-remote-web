"""modules/lessons.py 테스트 — 스키마 · 200건 FIFO · SecretRedactor · 원자적 쓰기 · 태그 정확 일치 주입."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path

from modules.lessons import (
    LessonStore, MAX_FIX_CHARS, MAX_INJECT, MAX_RECORDS, MAX_SYMPTOM_CHARS,
    _redact_oneline, format_lessons, normalize_tags, query_lessons,
)
from modules.formatting import make_redactor

GITHUB_SECRET = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
LLM_SECRET = "sk-" + "testsecret0123456789abcdef"


class LessonsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.path = self.base / "state" / "lessons.jsonl"
        self.env = {"GITHUB_TOKEN": GITHUB_SECRET, "LLM_API_KEY": LLM_SECRET}
        self.redactor = make_redactor(self.env)
        self.store = LessonStore(self.path, redactor=self.redactor)

    def tearDown(self):
        self.tmp.cleanup()

    def test_record_schema_and_length_limits(self):
        rec = self.store.record(
            repo="narcionv-dev/kkabi-remote-web",
            tags=["Repo_Map.py", "validate_edit_path", "REPO_MAP.PY"],
            symptom="가" * 300,
            fix="나" * 300,
            source="ci",
            ts="2026-12-28T01:00:00Z",
        )
        self.assertIsNotNone(rec)
        self.assertEqual(rec["tags"], ["repo_map.py", "validate_edit_path"])
        self.assertEqual(rec["source"], "ci")
        self.assertEqual(rec["ts"], "2026-12-28T01:00:00Z")
        self.assertLessEqual(len(rec["symptom"]), MAX_SYMPTOM_CHARS)
        self.assertLessEqual(len(rec["fix"]), MAX_FIX_CHARS)
        lines = self.path.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 1)
        obj = json.loads(lines[0])
        self.assertEqual(set(obj.keys()), {"ts", "repo", "tags", "symptom", "fix", "source"})
        # 태그 없는 레코드는 저장하지 않는다
        self.assertIsNone(self.store.record(repo="r", tags=["!!!"], symptom="x", fix="y"))

    def test_fifo_rotation_keeps_latest_200(self):
        for i in range(MAX_RECORDS + 5):
            self.store.record(repo="r", tags=["tag"], symptom=f"증상 {i}", fix=f"수정 {i}")
        loaded = self.store.load()
        self.assertEqual(len(loaded), MAX_RECORDS)
        self.assertEqual(loaded[0]["symptom"], "증상 5")
        self.assertEqual(loaded[-1]["symptom"], f"증상 {MAX_RECORDS + 4}")
        # 파일 줄 수도 200
        self.assertEqual(len(self.path.read_text(encoding="utf-8").splitlines()), MAX_RECORDS)

    def test_secret_redactor_applied_before_write(self):
        self.store.record(
            repo="o/r",
            tags=["app.py"],
            symptom=f"토큰 노출 {GITHUB_SECRET} 오류",
            fix=f"키 {LLM_SECRET} 제거",
            source="guard",
        )
        raw = self.path.read_text(encoding="utf-8")
        self.assertNotIn(GITHUB_SECRET, raw)
        self.assertNotIn(LLM_SECRET, raw)
        rec = self.store.load()[0]
        self.assertIn("***", rec["symptom"])
        self.assertIn("***", rec["fix"])

    def test_query_exact_tag_match_only_and_max_3(self):
        for i in range(4):
            self.store.record(repo="o/r", tags=["repo_map.py", f"extra{i}"],
                              symptom=f"s{i}", fix=f"f{i}")
        self.store.record(repo="o/r", tags=["repo_map"], symptom="exact", fix="f")
        self.store.record(repo="o/r", tags=["repo"], symptom="noise", fix="f")
        hits = self.store.query(["repo_map"])
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["symptom"], "exact")
        # 파일명 태그 "repo_map.py" 는 "repo_map" 질의와 부분일치하지 않는다
        self.assertEqual(self.store.query(["rep"]), [])
        # 같은 태그 여러 건 → 최대 3건
        hits2 = self.store.query(["repo_map.py"])
        self.assertEqual(len(hits2), MAX_INJECT)
        self.assertEqual([h["symptom"] for h in hits2], ["s3", "s2", "s1"])
        # 일치 없으면 빈 목록 + 빈 문자열
        self.assertEqual(self.store.query(["nothing"]), [])
        self.assertEqual(self.store.format_for_prompt([]), "")
        self.assertEqual(format_lessons([]), "")

    def test_max_inject_hard_cap(self):
        store = LessonStore(self.path, redactor=self.redactor, max_inject=99,
                            max_records=9999)
        self.assertEqual(store.max_inject, MAX_INJECT)
        self.assertEqual(store.max_records, MAX_RECORDS)
        for i in range(5):
            store.record(repo="o/r", tags=["tag"], symptom=f"s{i}", fix="f")
        self.assertEqual(len(store.query(["tag"])), MAX_INJECT)
        self.assertEqual(len(store.query(["tag"], limit=99)), MAX_INJECT)

    def test_atomic_write_leaves_no_tmp_and_other_files_intact(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        sibling = self.path.parent / "keep.txt"
        sibling.write_text("keep\n", encoding="utf-8")
        self.store.record(repo="o/r", tags=["a"], symptom="s", fix="f")
        names = sorted(p.name for p in self.path.parent.iterdir())
        self.assertEqual(names, ["keep.txt", "lessons.jsonl"])
        self.assertEqual(sibling.read_text(encoding="utf-8"), "keep\n")
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)

    def test_corrupt_lines_skipped_without_losing_file(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        good = json.dumps({"ts": "t", "repo": "r", "tags": ["tag"], "symptom": "s",
                           "fix": "f", "source": "ci"}, ensure_ascii=False)
        self.path.write_text("not-json\n{}\n" + good + "\n", encoding="utf-8")
        loaded = self.store.load()
        self.assertEqual(len(loaded), 1)
        self.assertEqual(loaded[0]["tags"], ["tag"])

    def test_dedupe_and_repo_priority(self):
        self.store.record(repo="other/repo", tags=["app.py"], symptom="s1", fix="f1")
        self.store.record(repo="o/r", tags=["app.py"], symptom="s2", fix="f2")
        self.store.record(repo="o/r", tags=["app.py"], symptom="s2", fix="f2")  # 중복
        loaded = self.store.load()
        self.assertEqual(len(loaded), 2)
        hits = self.store.query(["app.py"], repo="o/r")
        self.assertEqual(hits[0]["symptom"], "s2")
        # 편의 함수
        self.assertEqual(len(query_lessons(self.path, ["app.py"], repo="o/r",
                                            redactor=self.redactor)), 2)

    def test_normalize_tags(self):
        self.assertEqual(normalize_tags([" ./App.py ", "repo_map", "", 123, "a b"]),
                         ["app.py", "repo_map"])
        self.assertEqual(normalize_tags("SINGLE"), ["single"])

    def test_redact_failure_is_fail_closed(self):
        class BrokenRedactor:
            def redact(self, _value):
                raise RuntimeError("redactor boom")

        # _redact_oneline 예외 시 원문 대신 빈 문자열
        self.assertEqual(_redact_oneline(BrokenRedactor(), f"키 {GITHUB_SECRET}", 80), "")
        store = LessonStore(self.path, redactor=BrokenRedactor())
        rec = store.record(repo="o/r", tags=["app.py"],
                           symptom=f"토큰 {GITHUB_SECRET} 오류", fix=f"키 {LLM_SECRET} 제거")
        self.assertIsNotNone(rec)
        self.assertEqual(rec["symptom"], "(unknown)")
        self.assertEqual(rec["fix"], "")
        raw = self.path.read_text(encoding="utf-8")
        self.assertNotIn(GITHUB_SECRET, raw)
        self.assertNotIn(LLM_SECRET, raw)
        # 주입 텍스트 포맷도 마스킹 실패 시 원문을 내보내지 않는다
        out = store.format_for_prompt([{"tags": ["app.py"],
                                        "symptom": f"증상 {GITHUB_SECRET}",
                                        "fix": f"해결 {LLM_SECRET}", "source": "ci"}])
        self.assertNotIn(GITHUB_SECRET, out)
        self.assertNotIn(LLM_SECRET, out)

    def test_max_inject_zero_returns_empty_string(self):
        self.store.record(repo="o/r", tags=["tag"], symptom="s", fix="f")
        entries = self.store.query(["tag"])
        self.assertEqual(len(entries), 1)
        zero = LessonStore(self.path, redactor=self.redactor, max_inject=0)
        self.assertEqual(zero.max_inject, 0)
        self.assertEqual(zero.query(["tag"]), [])
        self.assertEqual(zero.format_for_prompt(entries), "")
        # 명시 인자 max_inject=0 도 빈 문자열 · 상한 1 은 1건만
        self.assertEqual(self.store.format_for_prompt(entries, max_inject=0), "")
        self.assertEqual(format_lessons(entries, redactor=self.redactor, max_inject=0), "")
        self.assertIn("오답노트", self.store.format_for_prompt(entries))
        self.store.record(repo="o/r", tags=["tag"], symptom="s2", fix="f2")
        entries2 = self.store.query(["tag"])
        self.assertEqual(len(entries2), 2)
        one = self.store.format_for_prompt(entries2, max_inject=1)
        self.assertEqual(one.count("- [ci]"), 1)


if __name__ == "__main__":
    unittest.main()

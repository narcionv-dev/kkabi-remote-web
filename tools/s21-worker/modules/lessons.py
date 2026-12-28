#!/usr/bin/env python3
"""modules/lessons.py — 오답노트 lessons.jsonl (1단계 MVP 자기개선 스킬).

- 레코드: `{"ts","repo","tags":[...],"symptom":"<=80자","fix":"<=120자","source":"ci|review|guard"}`
- **최대 200건 FIFO 회전** (용량 상한 보호 — 파일이 무한히 커지지 않는다)
- **`SecretRedactor` 통과 필수** (토큰·비밀값·개인정보 저장 금지)
- **원자적 쓰기** (같은 폴더 `.tmp` → fsync → `os.replace`)
- 주입 조회: 전체 파일 대신 `tags` **정확 일치** 항목만 최대 3건. 없으면 빈 문자열.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence

try:  # 패키지 import · 최상위 import 모두 지원
    from .formatting import make_redactor
except ImportError:  # pragma: no cover
    from modules.formatting import make_redactor

MAX_RECORDS = 200
MAX_INJECT = 3
MAX_SYMPTOM_CHARS = 80
MAX_FIX_CHARS = 120
MAX_TAG_CHARS = 64
MAX_TAGS = 12
MAX_FILE_READ_BYTES = 2 * 1024 * 1024  # 200건 * 수백 B 상한 보호
VALID_SOURCES = ("ci", "review", "guard")
_TAG_RE = re.compile(r"^[a-z0-9][a-z0-9_.\-/]{0,63}$")


def normalize_tag(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    raw = value.strip().lower().strip("\"'`")
    while raw.startswith("./"):
        raw = raw[2:]
    raw = raw.strip(".,;:")
    if not raw or len(raw) > MAX_TAG_CHARS:
        return ""
    if not _TAG_RE.match(raw):
        return ""
    return raw


def normalize_tags(tags: Any) -> List[str]:
    if isinstance(tags, str):
        items: Sequence[Any] = [tags]
    elif isinstance(tags, (list, tuple, set, frozenset)):
        items = list(tags)
    else:
        return []
    out: List[str] = []
    for item in items:
        tag = normalize_tag(item)
        if tag and tag not in out:
            out.append(tag)
        if len(out) >= MAX_TAGS:
            break
    return out


def _redact_oneline(redactor: Any, value: Any, limit: int) -> str:
    text = "" if value is None else str(value)
    if redactor is not None:
        try:
            text = redactor.redact(text)
        except Exception:
            return ""  # fail-closed — 마스킹 실패 시 원문을 절대 내보내지 않는다
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) > limit:
        if limit <= 1:
            return text[:limit]
        text = text[: limit - 1].rstrip() + "…"
    return text


def _utc_stamp(ts: Optional[str] = None) -> str:
    if isinstance(ts, str) and ts.strip():
        return ts.strip()[:40]
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _coerce_record(raw: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(raw, dict):
        return None
    tags = normalize_tags(raw.get("tags"))
    if not tags:
        return None
    source = str(raw.get("source") or "ci").strip().lower()
    if source not in VALID_SOURCES:
        source = "ci"
    return {
        "ts": str(raw.get("ts") or "")[:40],
        "repo": str(raw.get("repo") or "")[:100],
        "tags": tags,
        "symptom": str(raw.get("symptom") or "")[: MAX_SYMPTOM_CHARS + 1],
        "fix": str(raw.get("fix") or "")[: MAX_FIX_CHARS + 1],
        "source": source,
    }


def _record_key(rec: Dict[str, Any]) -> tuple:
    return (
        str(rec.get("repo") or ""),
        tuple(rec.get("tags") or []),
        str(rec.get("symptom") or ""),
        str(rec.get("fix") or ""),
        str(rec.get("source") or ""),
    )


class LessonStore:
    """`lessons.jsonl` 읽기/추가/주입 조회 — 표준 라이브러리만."""

    def __init__(self, path: Any, *, redactor: Any = None,
                 max_records: int = MAX_RECORDS, max_inject: int = MAX_INJECT,
                 env: Optional[Dict[str, Any]] = None) -> None:
        self.path = Path(path)
        if redactor is None:
            redactor = make_redactor(env)
        self.redactor = redactor
        try:
            cap = int(max_records)
        except (TypeError, ValueError):
            cap = MAX_RECORDS
        self.max_records = max(1, min(cap, MAX_RECORDS))
        try:
            inject_cap = int(max_inject)
        except (TypeError, ValueError):
            inject_cap = MAX_INJECT
        self.max_inject = max(0, min(inject_cap, MAX_INJECT))

    # ------------------------------------------------------------------ 읽기

    def load(self) -> List[Dict[str, Any]]:
        try:
            raw = self.path.read_bytes()
        except OSError:
            return []
        if len(raw) > MAX_FILE_READ_BYTES:
            raw = raw[-MAX_FILE_READ_BYTES:]
        records: List[Dict[str, Any]] = []
        for line in raw.decode("utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except (ValueError, TypeError):
                continue  # 깨진 줄은 건너뛴다(파일 전체를 버리지 않음)
            rec = _coerce_record(obj)
            if rec is not None:
                records.append(rec)
        return records[-self.max_records:]

    # ------------------------------------------------------------------ 쓰기

    def record(self, *, repo: Any, tags: Any, symptom: Any, fix: Any,
               source: str = "ci", ts: Optional[str] = None) -> Optional[Dict[str, Any]]:
        """오답노트 1건 추가(SecretRedactor 통과 · 200건 FIFO · 원자적 쓰기)."""
        norm_tags = normalize_tags(tags)
        if not norm_tags:
            return None
        source_norm = str(source or "").strip().lower()
        if source_norm not in VALID_SOURCES:
            source_norm = "ci"
        record = {
            "ts": _utc_stamp(ts),
            "repo": _redact_oneline(self.redactor, repo, 100),
            "tags": norm_tags,
            "symptom": _redact_oneline(self.redactor, symptom, MAX_SYMPTOM_CHARS) or "(unknown)",
            "fix": _redact_oneline(self.redactor, fix, MAX_FIX_CHARS),
            "source": source_norm,
        }
        records = [r for r in self.load() if _record_key(r) != _record_key(record)]
        records.append(record)
        records = records[-self.max_records:]
        try:
            self._write_atomic(records)
        except OSError:
            return None
        return record

    def _write_atomic(self, records: Sequence[Dict[str, Any]]) -> None:
        payload = "".join(
            json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n"
            for rec in records
        )
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            prefix=self.path.name + ".", suffix=".tmp", dir=str(self.path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(payload)
                handle.flush()
                try:
                    os.fsync(handle.fileno())
                except OSError:
                    pass
            try:
                os.chmod(tmp_name, 0o600)
            except OSError:
                pass
            os.replace(tmp_name, self.path)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    # ------------------------------------------------------------------ 주입 조회

    def query(self, tags: Any, *, limit: Optional[int] = None,
              repo: Optional[str] = None) -> List[Dict[str, Any]]:
        """tags 정확 일치 항목만 최대 max_inject(≤3)건. 일치 없으면 빈 목록."""
        want = set(normalize_tags(tags))
        if not want or self.max_inject <= 0:
            return []
        cap = self.max_inject if limit is None else max(0, min(int(limit), self.max_inject))
        if cap <= 0:
            return []
        repo_text = str(repo or "").strip()
        scored = []
        for idx, rec in enumerate(self.load()):
            rec_tags = set(rec.get("tags") or [])
            matched = want & rec_tags
            if not matched:
                continue
            same_repo = 1 if repo_text and rec.get("repo") == repo_text else 0
            scored.append((same_repo, len(matched), idx, rec))
        scored.sort(key=lambda item: (item[0], item[1], item[2]), reverse=True)
        return [item[3] for item in scored[:cap]]

    def format_for_prompt(self, entries: Sequence[Dict[str, Any]], *,
                          max_inject: Optional[int] = None) -> str:
        """주입용 텍스트 — 항목이 없거나 주입 상한이 0이면 빈 문자열(프롬프트에 섹션 생략)."""
        try:
            cap = self.max_inject if max_inject is None else int(max_inject)
        except (TypeError, ValueError):
            cap = self.max_inject
        cap = max(0, min(cap, self.max_inject))
        if cap <= 0 or not entries:
            return ""
        lines = ["## 오답노트 (같은 태그의 과거 실패 — 참고만)"]
        for rec in list(entries)[:cap]:
            tags = ",".join(rec.get("tags") or [])[:80]
            symptom = _redact_oneline(self.redactor, rec.get("symptom") or "", MAX_SYMPTOM_CHARS)
            fix = _redact_oneline(self.redactor, rec.get("fix") or "", MAX_FIX_CHARS)
            source = rec.get("source") or "ci"
            lines.append(f"- [{source}] ({tags}) 증상: {symptom} → 해결: {fix}")
        return "\n".join(lines)


def query_lessons(path: Any, tags: Any, *, limit: int = MAX_INJECT,
                  repo: Optional[str] = None, redactor: Any = None,
                  env: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    """편의 함수 — 일회성 조회."""
    store = LessonStore(path, redactor=redactor, max_inject=limit, env=env)
    return store.query(tags, limit=limit, repo=repo)


def format_lessons(entries: Sequence[Dict[str, Any]], *, redactor: Any = None,
                   env: Optional[Dict[str, Any]] = None,
                   max_inject: Optional[int] = None) -> str:
    """편의 함수 — 주입 텍스트(없으면 빈 문자열). max_inject=0 이면 항상 빈 문자열."""
    if not entries:
        return ""
    store = LessonStore(
        Path(os.devnull), redactor=redactor, env=env,
        max_inject=MAX_INJECT if max_inject is None else max_inject,
    )
    return store.format_for_prompt(entries)

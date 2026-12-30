#!/usr/bin/env python3
"""modules/ci_triage.py — GitHub Actions CI 실패 로그 30줄 안전 요약기 (표준 라이브러리만).

목적: GitHub Actions 워크플로우가 실패했을 때 전체 로그(수천 줄)를 읽지 않아도 되도록,
실패 로그의 **에러/실패 키워드 라인(최대 5줄)** 과 **마지막 N줄(기본 30줄)** 을 골라
시크릿을 마스킹한 텔레그램용 짧은 요약 문자열로 만든다.

구성(모두 순수 함수):
- `strip_ansi(text)`: ANSI 색상·커서·하이퍼링크 제어 시퀀스 제거.
- `extract_failure_tail(raw_log, ...)`: 로그 정규화(타임스탬프 접두어 정리·ANSI 제거·빈 줄 축소·
  줄 길이 제한·마스킹) 후 하이라이트 라인 목록과 마지막 `tail_lines` 줄 목록을 돌려준다.
- `format_ci_triage(repo, run_id, workflow_name, head_sha, raw_log, ...)`: 텔레그램 전송용 요약 문자열.

안전 원칙(fail-closed):
- 네트워크 호출 · subprocess · 셸 실행 · 파일 쓰기 0건.
- 모든 출력 문자열은 `SecretRedactor`(기본은 `modules.formatting.make_redactor`)로 마스킹한다.
- 길이 제한(줄 240자 · 요약 3,500자)은 한글·이모지 경계를 깨지 않도록 코드포인트/UTF-16 안전 절단을 쓴다.
- `url` 은 `https://github.com/` 로 시작하고 공백·제어문자가 없는 경우에만 포함한다.
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional

try:
    from .formatting import make_redactor, sanitize_text, telegram_len, truncate_codepoints, truncate_utf16
except ImportError:  # pragma: no cover
    from modules.formatting import make_redactor, sanitize_text, telegram_len, truncate_codepoints, truncate_utf16

VERSION = "0.1.0"

DEFAULT_TAIL_LINES = 30
MAX_TAIL_LINES = 100
MAX_SUMMARY_CHARS = 3500
MAX_HIGHLIGHT_LINES = 5
DEFAULT_MAX_LINE_CHARS = 240
MAX_URL_CHARS = 300
MAX_WORKFLOW_CHARS = 120
MAX_REPO_CHARS = 120
MAX_JOB_CHARS = 80
MAX_RUN_ID_CHARS = 40
MAX_SHA_CHARS = 40

ALLOWED_URL_PREFIX = "https://github.com/"

# ANSI CSI · OSC(하이퍼링크) · 2바이트 escape · 8비트 CSI.
# OSC 는 같은 줄 안에서만 소비해, 종료 BEL/ST 가 없는 로그에서도 뒤 내용을 삼키지 않게 한다.
_ANSI_RE = re.compile(
    r"\x1b\[[0-?]*[ -/]*[@-~]"
    r"|\x1b\][^\x07\x1b\r\n]*(?:\x07|\x1b\\)?"
    r"|\x1b[@-Z\\-_]"
    r"|\x9b[0-?]*[ -/]*[@-~]"
)

# GitHub Actions 로그 타임스탬프 접두어: `2026-12-30T22:33:41.1234567Z `
_TIMESTAMP_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z[ \t]?")

# 줄바꿈(\x0a, \x0d)은 제외한 제어문자만 제거한다.
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

# 에러/실패 키워드: ##[error], ERROR, FAIL(FAILED/FAILURE 포함), Traceback, AssertionError, Exception, exit code.
_FAILURE_RE = re.compile(
    r"##\s*\[error\]"
    r"|\berrors?\b"
    r"|\bfail(?:ed|ure|ures|s|ing)?\b"
    r"|traceback"
    r"|assertionerror"
    r"|exception"
    r"|\bexit\s+code\b",
    re.IGNORECASE,
)

_URL_RE = re.compile(r"^https://github\.com/[^\s\x00-\x1f\x7f]+$")


def strip_ansi(text: Any) -> str:
    """ANSI 색상·커서 이동·하이퍼링크(OSC) 제어 시퀀스를 제거한다."""
    value = sanitize_text("" if text is None else text)
    return _ANSI_RE.sub("", value)


def _as_int(value: Any) -> Optional[int]:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and re.fullmatch(r"[+-]?\d+", value.strip()):
        return int(value.strip())
    return None


def normalize_tail_lines(value: Any = DEFAULT_TAIL_LINES) -> int:
    """`tail_lines` 를 1..MAX_TAIL_LINES 로 정규화한다. 잘못된 값은 기본 30줄."""
    number = _as_int(value)
    if number is None or number <= 0:
        return DEFAULT_TAIL_LINES
    return min(number, MAX_TAIL_LINES)


def _normalize_max_line_chars(value: Any) -> int:
    number = _as_int(value)
    if number is None or number <= 0:
        return DEFAULT_MAX_LINE_CHARS
    return number


def _normalize_max_chars(value: Any) -> int:
    number = _as_int(value)
    if number is None or number <= 0:
        return MAX_SUMMARY_CHARS
    return min(number, MAX_SUMMARY_CHARS)


def _mask(redactor: Any, text: str) -> str:
    """redactor(`redact()` 메서드 또는 호출 가능)로 문자열을 마스킹한다. 잘못된 redactor 는 거부한다."""
    if redactor is None:
        redactor = make_redactor()
    method = getattr(redactor, "redact", None)
    if callable(method):
        out = method(text)
    elif callable(redactor):
        out = redactor(text)
    else:
        raise TypeError("redactor must provide redact(text) or be callable")
    return sanitize_text(out)


def _coerce_log(raw_log: Any) -> str:
    if raw_log is None:
        return ""
    if isinstance(raw_log, (bytes, bytearray)):
        return bytes(raw_log).decode("utf-8", "replace")
    return sanitize_text(raw_log if isinstance(raw_log, str) else str(raw_log))


def _normalize_lines(raw_log: Any, redactor: Any, max_line_chars: int) -> tuple[List[str], bool]:
    """로그를 줄 목록으로 정규화한다.

    - CRLF/CR → LF, ANSI 제거, 탭 → 공백 2칸, 타임스탬프 접두어 제거, 제어문자 제거.
    - **마스킹을 먼저** 하고 그 뒤에 줄 길이를 잘라, 시크릿이 잘려 패턴을 벗어나는 일을 막는다.
    - 빈 줄은 연속 1줄로 축소하고 앞뒤 빈 줄은 버린다.
    """
    text = _coerce_log(raw_log)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = strip_ansi(text)
    # 여러 줄에 걸친 시크릿(예: PRIVATE KEY 블록)도 통째로 가리도록 줄을 나누기 전에 먼저 마스킹한다.
    text = _mask(redactor, text)
    text = text.replace("\t", "  ")

    lines: List[str] = []
    clipped = False
    for raw_line in text.split("\n"):
        line = _TIMESTAMP_RE.sub("", raw_line, count=1)
        line = _CONTROL_RE.sub("", line)
        line = _mask(redactor, line).rstrip()
        if not line.strip():
            if lines and lines[-1] != "":
                lines.append("")
            continue
        if len(line) > max_line_chars:
            line = truncate_codepoints(line, max_line_chars)
            clipped = True
        lines.append(line)
    while lines and lines[-1] == "":
        lines.pop()
    return lines, clipped


def extract_failure_tail(raw_log: Any, tail_lines: Any = DEFAULT_TAIL_LINES,
                         max_line_chars: Any = DEFAULT_MAX_LINE_CHARS,
                         max_chars: Any = MAX_SUMMARY_CHARS,
                         redactor: Any = None) -> Dict[str, Any]:
    """CI 실패 로그에서 하이라이트 라인(최대 5줄)과 마지막 `tail_lines` 줄을 뽑는다.

    반환 dict:
    - `highlights`: 실패 키워드가 있는 가장 최근 라인 최대 5줄(오래된 순, 중복 텍스트 제거).
    - `tail`: 정규화된 마지막 `tail_lines` 줄 중 하이라이트와 텍스트가 겹치는 줄은 뺀 목록.
    - `total_lines`: 정규화 후 전체 줄 수(빈 줄 축소 반영).
    - `tail_lines`: 정규화된 `tail_lines` 값.
    - `omitted_lines`: 전체 줄 수에서 표시되는 줄(하이라이트+꼬리)을 뺀 수.
    - `truncated`: 줄 길이 절단·줄 생략·글자 예산 초과로 무언가 잘렸으면 True.

    모든 줄은 `redactor` 로 마스킹된다. `redactor` 가 None 이면 `make_redactor()` 를 쓴다.
    """
    tail_n = normalize_tail_lines(tail_lines)
    line_limit = _normalize_max_line_chars(max_line_chars)
    char_limit = _normalize_max_chars(max_chars)
    red = redactor if redactor is not None else make_redactor()

    lines, line_clipped = _normalize_lines(raw_log, red, line_limit)
    total = len(lines)

    highlights: List[str] = []
    seen = set()
    for line in reversed(lines):
        if not line or line in seen:
            continue
        if _FAILURE_RE.search(line):
            seen.add(line)
            highlights.append(line)
            if len(highlights) >= MAX_HIGHLIGHT_LINES:
                break
    highlights.reverse()

    tail_start = max(0, total - tail_n)
    tail = [line for line in lines[tail_start:] if line not in seen]

    def content_len(hl: List[str], tl: List[str]) -> int:
        return sum(len(item) + 1 for item in hl) + sum(len(item) + 1 for item in tl)

    dropped_by_chars = 0
    while tail and content_len(highlights, tail) > char_limit:
        tail.pop(0)
        dropped_by_chars += 1
    while len(highlights) > 1 and content_len(highlights, []) > char_limit:
        highlights.pop(0)
    if highlights and content_len(highlights, []) > char_limit:
        highlights[-1] = truncate_codepoints(highlights[-1], max(1, char_limit - 1))
        line_clipped = True

    shown = len(highlights) + len(tail)
    omitted = max(0, total - shown)
    return {
        "highlights": highlights,
        "tail": tail,
        "total_lines": total,
        "tail_lines": tail_n,
        "omitted_lines": omitted,
        "truncated": bool(line_clipped or omitted > 0 or dropped_by_chars > 0),
    }


def _clean_field(value: Any, limit: int, redactor: Any) -> str:
    """제목·이름 같은 한 줄 메타 필드를 정리한다(ANSI 제거 · 제어문자/줄바꿈 공백화 · 마스킹 · 길이 제한)."""
    text = strip_ansi(sanitize_text("" if value is None else value))
    text = _CONTROL_RE.sub(" ", text)
    text = " ".join(text.split())
    text = " ".join(_mask(redactor, text).split())
    if len(text) > limit:
        text = truncate_codepoints(text, limit)
    return text


def _clean_url(url: Any, redactor: Any) -> str:
    """`https://github.com/` 로 시작하는 안전한 URL 만 돌려준다. 아니면 빈 문자열."""
    if url is None:
        return ""
    raw = sanitize_text(url if isinstance(url, str) else str(url)).strip()
    if not raw:
        return ""
    raw = strip_ansi(raw)
    if len(raw) > MAX_URL_CHARS:
        return ""
    if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw):
        return ""
    if not raw.startswith(ALLOWED_URL_PREFIX) or not _URL_RE.match(raw):
        return ""
    masked = _mask(redactor, raw)
    if not masked.startswith(ALLOWED_URL_PREFIX) or any(ch.isspace() for ch in masked):
        return ""
    return masked


def format_ci_triage(repo: Any, run_id: Any, workflow_name: Any, head_sha: Any,
                     raw_log: Any, *, job_name: Any = "",
                     tail_lines: Any = DEFAULT_TAIL_LINES, url: Any = "",
                     redactor: Any = None) -> str:
    """텔레그램 전송용 CI 실패 요약 문자열을 만든다(총 MAX_SUMMARY_CHARS 이하).

    - 제목·repo·run·job·commit·URL 은 한 줄로 정리하고 모두 마스킹한다.
    - `url` 은 `https://github.com/` 접두어이고 공백·제어문자가 없을 때만 넣는다.
    - 하이라이트(최대 5줄)와 마지막 `tail_lines` 줄을 붙이고, 예산을 넘으면 오래된 꼬리 줄부터 버린 뒤
      마지막 수단으로 UTF-16 안전 절단한다.
    """
    red = redactor if redactor is not None else make_redactor()

    title = _clean_field(workflow_name, MAX_WORKFLOW_CHARS, red) or "CI"
    repo_text = _clean_field(repo, MAX_REPO_CHARS, red) or "-"
    run_text = _clean_field(run_id, MAX_RUN_ID_CHARS, red) or "-"
    sha_text = _clean_field(head_sha, MAX_SHA_CHARS, red)
    sha_short = sha_text[:7] if sha_text else "-"
    job_text = _clean_field(job_name, MAX_JOB_CHARS, red)
    link = _clean_url(url, red)

    header: List[str] = [f"❌ CI 실패 — {title}"]
    meta = f"repo={repo_text} · run={run_text}"
    if job_text:
        meta += f" · job={job_text}"
    header.append(meta)
    header.append(f"commit={sha_short}")
    if link:
        header.append(link)

    result = extract_failure_tail(
        raw_log, tail_lines=tail_lines, max_chars=MAX_SUMMARY_CHARS, redactor=red,
    )
    highlights: List[str] = list(result["highlights"])
    tail: List[str] = list(result["tail"])
    total = result["total_lines"]

    def compose() -> str:
        out = list(header)
        if highlights:
            out.append("")
            out.append(f"🔎 핵심 오류 {len(highlights)}줄")
            out.extend(f"• {line}" for line in highlights)
        if tail:
            out.append("")
            out.append(f"📄 마지막 {len(tail)}줄 (전체 {total}줄)")
            out.extend(tail)
        if not highlights and not tail:
            out.append("")
            out.append("(요약할 로그 없음)")
        return "\n".join(out)

    text = compose()
    while telegram_len(text) > MAX_SUMMARY_CHARS and tail:
        tail.pop(0)
        text = compose()
    while telegram_len(text) > MAX_SUMMARY_CHARS and len(highlights) > 1:
        highlights.pop(0)
        text = compose()
    text = _mask(red, text)
    if telegram_len(text) > MAX_SUMMARY_CHARS:
        text = truncate_utf16(text, MAX_SUMMARY_CHARS)
    return sanitize_text(text)

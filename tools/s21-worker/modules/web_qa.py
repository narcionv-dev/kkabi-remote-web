#!/usr/bin/env python3
"""modules/web_qa.py — 0토큰 정적 웹 QA 모듈 (표준 라이브러리만, 기본 비활성).

고객에게 보여 주는 정적 사이트(option-pro / kkabi-office 등)를 읽기 전용으로 점검한다.
외부 유료 API·LLM 호출 0건 — HTTP 요청과 표준 라이브러리 파싱만 사용한다.

각 target (`name`, `url`, optional `forbidden_patterns`, optional `max_image_bytes`,
optional `check_assets`):
1. HTML 페이지 GET — `security.follow_safe_request` (HTTPS 전용 · allow_hosts ·
   DNS 검증 · 리다이렉트 매 홉 검증) + 응답 크기 상한(`max_html_bytes`) + timeout 상한.
   HTTP 400+ / 네트워크 오류 / SSRF 차단 시 이슈로 보고.
2. HTML 안의 `href`/`src` 중 **같은 allow_hosts** 안의 상대/절대 링크만(최대 `max_links`,
   중복 제거, fragment·mailto·javascript 등 제외) `HEAD` 로 점검 — 403/405 면 소량 GET
   폴백(`Range: bytes=0-0`) → 깨진 링크/이미지(404/5xx) 탐지.
3. 이미지(`img src`·`srcset`) 응답 크기(`Content-Length` 또는 `Content-Range` 총량)가
   `max_image_bytes`(기본 1,500,000B ≈ 1.5MB) 초과 시 과대 이미지 경고.
4. `forbidden_patterns`(예: 고객 화면에서 뺀 달러 표기 `\\$\\s*\\d`) 를 **실제 보이는 텍스트
   노드에서만** 검사한다. `<script>`·`<style>` 내부 코드, HTML 주석, 태그 속성은 제외해
   JS 템플릿 문자열의 `$` 같은 오탐을 막는다.
5. `format_mode=compact` → `formatting.two_line_alert` 2줄 고정 요약.
   알림 key 는 문제 집합 시그니처 + 시간 버킷으로 만든 **안정 dedupe_key**
   (`web_qa:<name>:issues:<sig>:<bucket>`) 라서 상태가 유실돼도 worker-level dedupe 가
   같은 키를 차단한다. 문제가 그대로면 알림 0건, 발송 성공은 `on_alerts_sent` 로 기록해
   미발송 알림은 같은 키로 재시도한다.

기본값 `enabled=false` — config 에서 명시적으로 켜야 한다.
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from datetime import datetime, timezone
from html.parser import HTMLParser
from typing import Any, Dict, List, Optional, Tuple
from urllib import error as urlerror
from urllib import parse as urlparse
from urllib import request as urlrequest

from security import (
    HttpResponse, NetworkError, SSRFBlocked, SecurityError, UrllibTransport,
    follow_safe_request, host_allowed, normalize_allow_hosts, validate_public_url,
)

try:
    from .base import Alert, BaseModule, ModuleConfigError, ModuleMetadata
    from .formatting import (
        FORMAT_MODE_COMPACT, make_redactor, mask_secrets, normalize_format_mode,
        two_line_alert,
    )
except ImportError:  # pragma: no cover
    from modules.base import Alert, BaseModule, ModuleConfigError, ModuleMetadata
    from modules.formatting import (
        FORMAT_MODE_COMPACT, make_redactor, mask_secrets, normalize_format_mode,
        two_line_alert,
    )

VERSION = "2.1.1"

# 공개 호스트 한정 — 사설/내부/임의 호스트는 기본 allow_hosts 에 넣지 않는다.
DEFAULT_ALLOW_HOSTS: List[str] = ["narcion-spec.github.io", "narcionv-dev.github.io"]
DEFAULT_MAX_IMAGE_BYTES = 1_500_000          # ≈ 1.5 MB
DEFAULT_MAX_HTML_BYTES = 2 * 1024 * 1024     # 2 MB
DEFAULT_MAX_LINKS = 20
DEFAULT_MAX_RESPONSE_TIME_MS = 5000          # 5초
MAX_RESPONSE_TIME_LIMIT_MS = 600_000
MAX_REQUIRED_TEXT_ITEMS = 50
MAX_REQUIRED_TEXT_LENGTH = 200
MAX_REQUIRED_SELECTORS = 50
MAX_SELECTOR_LENGTH = 100
MAX_LINKS_CAP = 100
MIN_HTML_BYTES = 1024
MAX_HTML_BYTES_CAP = 10 * 1024 * 1024
MAX_VISIBLE_TEXT_CHARS = 500_000
MAX_FORBIDDEN_MATCHES = 5
MAX_PATTERN_LENGTH = 200
MAX_PATTERN_QUANTIFIERS = 12
# 같은 frame 안에서 허용하는 변폭(unbounded, *·+·{m,}) atom quantifier 최대 개수.
# \d+\.\d+ 같은 2개까지는 허용하고, 인접(.*.*, \w+\w+)하거나 3개 이상이면 거부한다.
MAX_PATTERN_UNBOUNDED_QUANTIFIERS = 2
MAX_PATTERN_ALTERNATIONS = 8
MAX_PATTERN_GROUP_DEPTH = 5
MAX_PATTERN_REPEAT = 100
MAX_ALERT_DETAIL_LINES = 5
USER_AGENT = "s21-worker/web-qa"
# 에셋 GET 폴백의 실제 본문 수신 상한(절대값). 기본 limit+1(1.5MB)은 이보다 작다.
MAX_ASSET_BODY_BYTES = 4 * 1024 * 1024
READ_CHUNK_BYTES = 16 * 1024
# 알림 URL 에서 값이 가려지는 query parameter 이름(대소문자 무시).
SENSITIVE_QUERY_KEYS = frozenset({
    "token", "access_token", "auth", "authorization", "key", "api_key", "apikey",
    "secret", "password", "credential", "signature", "sig",
})
REDACTED = "[REDACTED]"
# 기존 알림의 `***` 표기와 병기한다(기존 테스트 계약 유지). mask_secrets 가 지우지 않도록 보호한다.
_REDACTED_MARK = REDACTED + "***"
_REDACTED_SENTINEL = "\ue000REDACTED\ue001"
_SENSITIVE_PAIR_RE = re.compile(
    r"((?:^|[?&])(?:" + "|".join(re.escape(k) for k in sorted(SENSITIVE_QUERY_KEYS)) + r")=)"
    + re.escape(_REDACTED_MARK),
    re.IGNORECASE,
)

DEFAULTS: Dict[str, Any] = {
    "enabled": False,
    "interval_seconds": 3600,
    "format_mode": "default",
    "timeout_seconds": 10,
    "max_redirects": 3,
    "max_html_bytes": DEFAULT_MAX_HTML_BYTES,
    "max_links": DEFAULT_MAX_LINKS,
    "max_image_bytes": DEFAULT_MAX_IMAGE_BYTES,
    "check_assets": True,
    "allow_hosts": list(DEFAULT_ALLOW_HOSTS),
    "targets": [],
    "dedupe_bucket_seconds": 3600,
    # §7 Web QA v2 — HTTP/HTML 보강 (기본값은 기존 페이지에 오탐 0)
    "max_response_time_ms": DEFAULT_MAX_RESPONSE_TIME_MS,
    "check_html": True,          # empty-page 검사
    "require_title": False,      # title 필수 검사 (opt-in — 대상 별로도 지정 가능)
    "forbid_redirect": False,    # 리다이렉트 발생 시 alert (opt-in; 항상 state 에 기록)
}
# §8 target 필수 요소 셀렉터 — 지원 문법: `tag`, `#id`, `.class`, `tag.class`, `tag#id`, `[attr]`, `[attr=value]`
SELECTOR_PATTERN = re.compile(
    r"^(?P<tag>[A-Za-z][A-Za-z0-9-]*)?"
    r"(?P<id>#[A-Za-z0-9_-]+)?"
    r"(?P<cls>\.[A-Za-z0-9_-]+)?"
    r"(?:\[(?P<attr>[A-Za-z_:][-A-Za-z0-9_:.]*)(?:=(?P<val>[^\]\s]+))?\])?$"
)

# 보이는 본문 텍스트가 아닌 태그 — script/style(코드), title(탭 제목), textarea(입력값),
# template(미렌더), noscript(JS 활성 시 비표시). 하위 참조도 요청하지 않는다(script/style 제외).
_SKIP_TEXT_TAGS = frozenset({"script", "style", "title", "textarea", "template", "noscript"})
_HIDDEN_REF_TAGS = frozenset({"title", "textarea", "template", "noscript"})
_SKIP_SCHEME_PREFIXES = (
    "#", "javascript:", "mailto:", "tel:", "data:", "blob:", "sms:", "about:",
)


# ---------------------------------------------------------------------------
# 설정 검증
# ---------------------------------------------------------------------------

def _require_int(cfg: Dict[str, Any], key: str, minimum: int, maximum: Optional[int] = None) -> int:
    value = cfg.get(key)
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ModuleConfigError(f"config value must be an integer >= {minimum}: {key}")
    if maximum is not None and value > maximum:
        raise ModuleConfigError(f"config value must be an integer <= {maximum}: {key}")
    return value


def _normalize_patterns(raw: Any, target_name: str) -> List[str]:
    if raw is None:
        return []
    if not isinstance(raw, list) or not all(isinstance(p, str) for p in raw):
        raise ModuleConfigError(f"forbidden_patterns must be a list of strings: {target_name}")
    out: List[str] = []
    for pattern in raw:
        text = pattern.strip()
        if not text:
            raise ModuleConfigError(f"forbidden_patterns contains an empty pattern: {target_name}")
        if len(text) > MAX_PATTERN_LENGTH:
            raise ModuleConfigError(f"forbidden pattern is too long (>{MAX_PATTERN_LENGTH}): {target_name}")
        reason = _pattern_risk_reason(text)
        if reason:
            raise ModuleConfigError(
                f"unsafe forbidden pattern for {target_name}: {text!r} ({reason})"
            )
        try:
            compiled = re.compile(text)
        except re.error as exc:
            raise ModuleConfigError(
                f"invalid forbidden pattern for {target_name}: {text!r} ({type(exc).__name__})"
            ) from None
        if compiled.match("") is not None:
            raise ModuleConfigError(f"forbidden pattern matches empty string: {target_name}: {text!r}")
        out.append(text)
    return out


def _normalize_required_text(raw: Any, target_name: str) -> List[str]:
    """`required_text` — 보이는 텍스트에 반드시 있어야 하는 문구 목록."""
    if raw is None:
        return []
    if not isinstance(raw, list) or not all(isinstance(item, str) for item in raw):
        raise ModuleConfigError(f"required_text must be a list of strings: {target_name}")
    if len(raw) > MAX_REQUIRED_TEXT_ITEMS:
        raise ModuleConfigError(f"required_text has too many items: {target_name}")
    out: List[str] = []
    for item in raw:
        text = " ".join(item.split())
        if not text:
            raise ModuleConfigError(f"required_text contains an empty string: {target_name}")
        if len(text) > MAX_REQUIRED_TEXT_LENGTH:
            raise ModuleConfigError(f"required_text item is too long: {target_name}")
        if text not in out:
            out.append(text)
    return out


def _normalize_selectors(raw: Any, target_name: str) -> List[str]:
    """`required_selectors` — 경량 CSS 셀렉터 목록 (`tag`·`#id`·`.class`·`[attr]`·`[attr=value]`)."""
    if raw is None:
        return []
    if not isinstance(raw, list) or not all(isinstance(item, str) for item in raw):
        raise ModuleConfigError(f"required_selectors must be a list of strings: {target_name}")
    if len(raw) > MAX_REQUIRED_SELECTORS:
        raise ModuleConfigError(f"required_selectors has too many items: {target_name}")
    out: List[str] = []
    for item in raw:
        selector = item.strip()
        if not selector or len(selector) > MAX_SELECTOR_LENGTH:
            raise ModuleConfigError(f"required_selectors item is empty or too long: {target_name}")
        if SELECTOR_PATTERN.match(selector) is None or selector in ("", "["):
            raise ModuleConfigError(
                f"unsupported selector syntax for {target_name}: {selector!r}")
        if selector not in out:
            out.append(selector)
    return out


def parse_selector(selector: str) -> Optional[Dict[str, Optional[str]]]:
    """경량 셀렉터를 tag/id/cls/attr/val 로 쪼갠다 (문법 밖이면 None)."""
    match = SELECTOR_PATTERN.match(str(selector or "").strip())
    if match is None:
        return None
    parts = match.groupdict()
    if not any((parts.get("tag"), parts.get("id"), parts.get("cls"), parts.get("attr"))):
        return None
    return {"tag": parts.get("tag", "").lower() if parts.get("tag") else None,
            "id": parts.get("id", "")[1:] if parts.get("id") else None,
            "cls": parts.get("cls", "")[1:] if parts.get("cls") else None,
            "attr": parts.get("attr").lower() if parts.get("attr") else None,
            "val": parts.get("val")}


def _is_unbounded_quantifier(quant: str) -> bool:
    """상한이 없거나(`*`·`+`·`{m,}`) 길이가 변하는(`{m,n}`, m != n, n > 1) quantifier 인지."""
    if quant in ("*", "+"):
        return True
    if quant == "?":
        return False
    m = re.fullmatch(r"\{(\d+)(?:,(\d*))?\}", quant)
    if m is None:
        return False
    low = int(m.group(1))
    upper = m.group(2)
    if upper is None:
        return False  # {m} 고정 반복
    if upper == "":
        return True  # {m,}
    high = int(upper)
    return high > low and high > 1


def _is_optional_quantifier(quant: str) -> bool:
    """min=0 선택 quantifier(`?`·`{0,n}`·`{0}`) 인지 — 변폭(unbounded)으로 세는 것은 제외.

    `*?`·`+?`·`??`·`{m,n}?` 같은 lazy modifier 의 `?` 는 호출 전에 걸러지므로 여기 오지 않는다.
    """
    if quant == "?":
        return True
    m = re.fullmatch(r"\{(\d+)(?:,(\d*))?\}", quant)
    if m is None:
        return False
    return int(m.group(1)) == 0


def _literal_matches_atom(ch: str, atom: str) -> bool:
    if atom == "esc:d":
        return ch.isdigit()
    if atom == "esc:w":
        return ch.isalnum() or ch == "_"
    if atom == "esc:s":
        return ch.isspace()
    if atom == "esc:D":
        return not ch.isdigit()
    if atom == "esc:W":
        return not (ch.isalnum() or ch == "_")
    if atom == "esc:S":
        return not ch.isspace()
    return True


def _unbounded_atoms_may_overlap(a: Optional[str], b: Optional[str]) -> bool:
    """인접한 변폭 quantifier 두 atom 이 같은 문자를 소비할 수 있는지(보수적 판정)."""
    if a is None or b is None:
        return True
    if a == "any" or b == "any":  # `.` 는 모든 문자와 겹친다
        return True
    if a == b or a == "class" or b == "class":
        return True
    if a.startswith("lit:") and b.startswith("lit:"):
        return a == b
    if a.startswith("lit:"):
        return _literal_matches_atom(a[4:], b)
    if b.startswith("lit:"):
        return _literal_matches_atom(b[4:], a)
    if {a, b} in ({"esc:d", "esc:s"}, {"esc:w", "esc:s"}):
        return False  # 서로소 문자 집합 — 겹칠 수 없다
    return True


def _pattern_risk_reason(pattern: str) -> Optional[str]:
    """ReDoS 위험이 높은 구조(중첩 quantifier·backreference·과도한 alternation/반복)면 사유.

    표준 라이브러리 `re` 만으로는 실행 timeout 을 걸 수 없어, 설정 단계에서 안전한 subset 만 허용한다.
    같은 frame 안의 변폭 atom quantifier 는 인접(`.*.*`, `\\w+\\w+`)하거나
    `MAX_PATTERN_UNBOUNDED_QUANTIFIERS` 개를 초과하면 거부한다(`.*.*.*.*.*x`, `.*a.*a.*a.*x` 우회 차단).
    내부에 변폭 quantifier 가 있는 그룹(`(?:.*)`, `(?=.*)`)은 부모 frame 에서 변폭 atom 처럼 취급해
    인접(`.*(?:.*)x`, `(?:a+)(?:a+)x`, `.*(?=.*)x`)을 거부하고, 가변 유한 반복(`a{0,100}`)도 변폭으로 센다.
    `|` 분기 안의 변폭 quantifier 는 `branch_max` 로 보존해 괄호 닫힘 시 그룹 전체의 변폭 여부를 판정한다(`(?:.*|a).*x` 거부).
    min=0 선택 quantifier(`?`·`{0,1}`)는 직전 변폭 atom/그룹의 인접 상태를 지우지 않고 통과시켜
    `.*a?.*x`·`\\w+a?.*x`·`(?:.*|a)a?.*x` 같은 우회도 거부한다.
    `\\$\\s*\\d` 같은 일반 패턴은 그대로 통과한다.
    """
    n = len(pattern)
    i = 0
    depth = 0
    frames: List[Dict[str, Any]] = [
        {"quantifiers": 0, "alternation": 0, "unbounded": 0, "branch_max": 0, "open_prev": None}]
    quantifiers = 0
    alternations = 0
    prev_kind = "start"  # start | atom | quant | group
    prev_group_quantified = False
    prev_group_alternation = False
    prev_atom_sig: Optional[str] = None        # 방금 읽은 atom 의 종류(any·class·esc:x·lit:x)
    prev_unbounded_sig: Optional[str] = None   # 직전 변폭 quantifier 가 적용된 atom 종류
    last_unbounded_sig: Optional[str] = None   # 직전 토큰이 변폭 atom quantifier 였으면 그 atom 종류
    atom_after_unbounded = False               # 방금 읽은 atom 이 변폭 quantifier 바로 뒤인지(인접 판정)
    in_class = False
    while i < n:
        ch = pattern[i]
        if in_class:
            if ch == "\\":
                i += 2  # 클래스 안 escape char class — prev_kind 상태 유지
                continue
            if ch == "]":
                in_class = False
            i += 1
            continue
        if ch == "\\":
            nxt = pattern[i + 1] if i + 1 < n else ""
            if nxt.isdigit() or nxt == "g":
                return "backreference is not allowed"
            atom_after_unbounded = last_unbounded_sig is not None
            prev_unbounded_sig = last_unbounded_sig
            last_unbounded_sig = None
            prev_atom_sig = ("esc:" + nxt) if nxt.isalnum() else ("lit:" + nxt)
            i += 2
            prev_kind = "atom"
            prev_group_quantified = False
            prev_group_alternation = False
            continue
        if ch == "[":
            in_class = True
            i += 1
            if i < n and pattern[i] in "^]":
                i += 1
            atom_after_unbounded = last_unbounded_sig is not None
            prev_unbounded_sig = last_unbounded_sig
            last_unbounded_sig = None
            prev_atom_sig = "class"
            prev_kind = "atom"
            prev_group_quantified = False
            prev_group_alternation = False
            continue
        if ch == "(":
            if pattern.startswith("(?P=", i):
                return "backreference is not allowed"
            depth += 1
            if depth > MAX_PATTERN_GROUP_DEPTH:
                return "group nesting is too deep"
            frames.append({"quantifiers": 0, "alternation": 0, "unbounded": 0,
                           "branch_max": 0, "open_prev": last_unbounded_sig})
            last_unbounded_sig = None
            atom_after_unbounded = False
            i += 1
            if i < n and pattern[i] == "?":
                if pattern.startswith("?P<", i):
                    j = pattern.find(">", i)
                    i = n if j == -1 else j + 1
                elif pattern.startswith(("?:", "?=", "?!"), i):
                    i += 2
                elif pattern.startswith(("?<=", "?<!"), i):
                    i += 3
                elif pattern.startswith("?#", i):
                    j = pattern.find(")", i)
                    i = n if j == -1 else j + 1
                    frames.pop()
                    depth -= 1
                else:
                    j = i + 1
                    while j < n and pattern[j] not in ":)":
                        j += 1
                    if j < n and pattern[j] == ":":
                        i = j + 1
                    elif j < n and pattern[j] == ")":
                        frames.pop()
                        depth -= 1
                        i = j + 1
                    else:
                        i = n
            prev_kind = "start"
            prev_group_quantified = False
            prev_group_alternation = False
            last_unbounded_sig = None
            atom_after_unbounded = False
            continue
        if ch == ")":
            if len(frames) > 1:
                frame = frames.pop()
                depth -= 1
                # `|` 로 여러 분기를 지나면 마지막 분기의 unbounded 는 0 일 수 있으므로
                # 분기별 최대치(branch_max)와 합쳐 그룹 전체의 변폭 여부를 판정한다.
                effective = max(frame["unbounded"], frame.get("branch_max", 0))
                frames[-1]["quantifiers"] += frame["quantifiers"]
                frames[-1]["alternation"] += frame["alternation"]
                frames[-1]["unbounded"] += effective
                if frames[-1]["unbounded"] > MAX_PATTERN_UNBOUNDED_QUANTIFIERS:
                    return "too many unbounded quantifiers"
                prev_kind = "group"
                prev_group_quantified = frame["quantifiers"] > 0
                prev_group_alternation = frame["alternation"] > 0
                prev_atom_sig = "group"
                open_prev = frame["open_prev"]
                if effective > 0:
                    # 내부에 변폭 quantifier 가 있는 그룹은 부모 frame 입장에서 변폭 atom(그룹 요약)이다.
                    # 직전 변폭 atom 과 인접하면(`(?:.*)(?:.*)x`, `.*(?=.*)x`) 거부하고 이후 판정에도 참여한다.
                    if open_prev is not None and _unbounded_atoms_may_overlap(open_prev, "group"):
                        return "adjacent unbounded quantifiers"
                    last_unbounded_sig = "group"
                    atom_after_unbounded = False
                else:
                    last_unbounded_sig = None
                    # 그룹 자체에 변폭 quantifier(`(?:ab)+`)가 붙을 때 직전 변폭 atom 과의 인접을 보도록 남긴다.
                    atom_after_unbounded = open_prev is not None
                    prev_unbounded_sig = open_prev
            else:
                last_unbounded_sig = None
                atom_after_unbounded = False
            i += 1
            continue
        if ch == "|":
            alternations += 1
            frames[-1]["alternation"] += 1
            # | 분기는 서로 배타적 — 분기별로 세되, 그룹 전체 판정을 위해 최대치를 보존한다.
            frames[-1]["branch_max"] = max(frames[-1].get("branch_max", 0), frames[-1]["unbounded"])
            frames[-1]["unbounded"] = 0
            if alternations > MAX_PATTERN_ALTERNATIONS:
                return "too many alternations"
            prev_kind = "start"
            last_unbounded_sig = None
            prev_unbounded_sig = None
            atom_after_unbounded = False
            i += 1
            continue
        quant = None
        if ch in "*+?":
            quant = ch
            step = 1
        elif ch == "{":
            m = re.match(r"\{(\d+)(?:,(\d*))?\}", pattern[i:])
            if m:
                upper = m.group(2)
                if upper is not None and upper != "" and int(upper) > MAX_PATTERN_REPEAT:
                    return "repetition count is too large"
                if upper is None and int(m.group(1)) > MAX_PATTERN_REPEAT:
                    return "repetition count is too large"
                quant = m.group(0)
                step = len(quant)
        if quant is not None:
            if prev_kind == "quant":
                if ch == "?":
                    i += 1  # lazy suffix
                    continue
                return "stacked quantifier"
            if prev_kind == "group" and prev_group_quantified:
                return "nested quantifier"
            if prev_kind == "group" and prev_group_alternation:
                return "quantified alternation"
            unbounded = prev_kind in ("atom", "group") and _is_unbounded_quantifier(quant)
            if unbounded:
                if atom_after_unbounded and _unbounded_atoms_may_overlap(
                        prev_unbounded_sig, prev_atom_sig):
                    return "adjacent unbounded quantifiers"
                frames[-1]["unbounded"] += 1
                if frames[-1]["unbounded"] > MAX_PATTERN_UNBOUNDED_QUANTIFIERS:
                    return "too many unbounded quantifiers"
            optional = (not unbounded and prev_kind in ("atom", "group")
                        and _is_optional_quantifier(quant))
            if optional and atom_after_unbounded and prev_unbounded_sig is not None:
                # min=0 선택 quantifier 는 직전 변폭 atom/그룹의 인접 상태를 지우지 않고 통과시킨다
                # (`.*a?.*x`, `\\w+a?.*x`, `.*(?:ab)?.*x` 우회 차단).
                last_unbounded_sig = prev_unbounded_sig
                atom_after_unbounded = True
            else:
                last_unbounded_sig = prev_atom_sig if unbounded else None
                atom_after_unbounded = False
            quantifiers += 1
            frames[-1]["quantifiers"] += 1
            if quantifiers > MAX_PATTERN_QUANTIFIERS:
                return "too many quantifiers"
            prev_kind = "quant"
            prev_group_quantified = False
            prev_group_alternation = False
            i += step
            continue
        atom_after_unbounded = last_unbounded_sig is not None
        prev_unbounded_sig = last_unbounded_sig
        last_unbounded_sig = None
        prev_atom_sig = "any" if ch == "." else ("lit:" + ch)
        prev_kind = "atom"
        prev_group_quantified = False
        prev_group_alternation = False
        i += 1
    return None


def sanitize_url_for_alert(url: Any) -> str:
    """알림 표시용 URL — 민감 query parameter 값은 가리고 fragment 는 제거한다.

    실제 HTTP 요청에는 원본 URL 을 그대로 사용하고, 사용자에게 보이는 알림에만 이 함수를 쓴다.
    """
    text = str(url or "").strip()
    if not text:
        return text
    try:
        parts = urlparse.urlsplit(text)
    except ValueError:
        return text
    query = parts.query
    if query:
        pairs = []
        for pair in query.split("&"):
            raw_key = pair.split("=", 1)[0]
            name = urlparse.unquote_plus(raw_key).strip().lower()
            if name in SENSITIVE_QUERY_KEYS:
                pairs.append(f"{raw_key}={_REDACTED_MARK}")
            else:
                pairs.append(pair)
        query = "&".join(pairs)
    return urlparse.urlunsplit((parts.scheme, parts.netloc, parts.path, query, ""))


def _mask_alert_text(text: str, redactor: Any) -> str:
    """알림 본문 비밀값 마스킹 — web_qa 가 먼저 가린 민감 query parameter 쌍은 보존한다."""
    protected = _SENSITIVE_PAIR_RE.sub(
        lambda m: m.group(1)[:-1] + _REDACTED_SENTINEL, text,
    )
    masked = mask_secrets(protected, redactor=redactor)
    return masked.replace(_REDACTED_SENTINEL, "=" + _REDACTED_MARK)


def load_module_config(raw: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    cfg: Dict[str, Any] = dict(DEFAULTS)
    cfg["allow_hosts"] = list(DEFAULT_ALLOW_HOSTS)
    if isinstance(raw, dict):
        cfg.update(raw)
    try:
        cfg["format_mode"] = normalize_format_mode(cfg.get("format_mode"))
    except ValueError as exc:
        raise ModuleConfigError(f"config value format_mode: {exc}") from None
    _require_int(cfg, "timeout_seconds", 1, 60)
    _require_int(cfg, "max_redirects", 0, 5)
    _require_int(cfg, "dedupe_bucket_seconds", 60)
    _require_int(cfg, "max_links", 1, MAX_LINKS_CAP)
    _require_int(cfg, "max_image_bytes", 1)
    _require_int(cfg, "max_html_bytes", MIN_HTML_BYTES, MAX_HTML_BYTES_CAP)
    _require_int(cfg, "max_response_time_ms", 0, MAX_RESPONSE_TIME_LIMIT_MS)
    if not isinstance(cfg.get("check_assets"), bool):
        raise ModuleConfigError("config value must be true/false: check_assets")
    for flag in ("check_html", "require_title", "forbid_redirect"):
        if not isinstance(cfg.get(flag), bool):
            raise ModuleConfigError(f"config value must be true/false: {flag}")

    allow = cfg.get("allow_hosts")
    if not isinstance(allow, list) or not allow or not all(isinstance(h, str) for h in allow):
        raise ModuleConfigError("config value allow_hosts must be a non-empty list of strings")
    try:
        cfg["allow_hosts"] = normalize_allow_hosts(list(allow))
    except SecurityError as exc:
        raise ModuleConfigError(f"config value allow_hosts: {exc}") from None

    targets = cfg.get("targets")
    if not isinstance(targets, list) or not targets:
        raise ModuleConfigError("config value targets must be a non-empty list")
    normalized: List[Dict[str, Any]] = []
    seen = set()
    for item in targets:
        if not isinstance(item, dict):
            raise ModuleConfigError("targets entries must be objects")
        name = str(item.get("name") or "").strip()
        url = item.get("url")
        if not name or not isinstance(url, str) or not url.strip():
            raise ModuleConfigError("targets entries need name and url")
        if name in seen:
            raise ModuleConfigError(f"duplicate target name: {name}")
        seen.add(name)
        entry: Dict[str, Any] = {
            "name": name,
            "url": url.strip(),
            "forbidden_patterns": _normalize_patterns(item.get("forbidden_patterns"), name),
            "required_text": _normalize_required_text(item.get("required_text"), name),
            "required_selectors": _normalize_selectors(item.get("required_selectors"), name),
            "forbidden_script_patterns": _normalize_patterns(
                item.get("forbidden_script_patterns"), name),
            "require_title": None,
            "max_image_bytes": None,
            "check_assets": None,
        }
        if item.get("require_title") is not None:
            if not isinstance(item.get("require_title"), bool):
                raise ModuleConfigError(f"target require_title must be true/false: {name}")
            entry["require_title"] = bool(item.get("require_title"))
        if item.get("max_image_bytes") is not None:
            value = item.get("max_image_bytes")
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ModuleConfigError(f"target max_image_bytes must be an integer >= 1: {name}")
            entry["max_image_bytes"] = value
        if item.get("check_assets") is not None:
            if not isinstance(item.get("check_assets"), bool):
                raise ModuleConfigError(f"target check_assets must be true/false: {name}")
            entry["check_assets"] = bool(item.get("check_assets"))
        normalized.append(entry)
    cfg["targets"] = normalized
    return cfg


# ---------------------------------------------------------------------------
# HTML 파싱 — 보이는 텍스트 노드와 href/src 만 뽑는다
# ---------------------------------------------------------------------------

class _PageParser(HTMLParser):
    """`<script>`·`<style>`·주석을 제외한 보이는 텍스트와 href/src 참조를 모은다.

    Web QA v2: `<title>` 텍스트, 태그·id·class·속성(required_selectors 검사용),
    인라인 `<script>` 본문(forbidden_script_patterns 검사용)도 함께 수집한다.
    """

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.text_chunks: List[str] = []
        self.refs: List[Tuple[str, str]] = []  # (raw_value, role) — role: image | link
        self.base_href: Optional[str] = None
        self._skip_stack: List[str] = []
        self.title_chunks: List[str] = []
        self.script_chunks: List[str] = []
        self._script_buf: List[str] = []
        self.elements: List[Dict[str, Any]] = []  # {tag, id, classes, attrs}
        self._in_head = False

    # HTMLParser 는 <script>/<style> 안을 raw text 로 넘긴다(태그로 해석하지 않음).
    def _handle_attrs(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        attr_map: Dict[str, str] = {}
        for key, value in attrs:
            attr_map[str(key).lower()] = value or ""
        if tag == "base" and attr_map.get("href") and self.base_href is None:
            self.base_href = attr_map["href"].strip()
        if tag in ("a", "area", "link") and attr_map.get("href"):
            self.refs.append((attr_map["href"].strip(), "link"))
        if attr_map.get("src"):
            role = "image" if tag == "img" else "link"
            self.refs.append((attr_map["src"].strip(), role))
        if tag in ("img", "source") and attr_map.get("srcset"):
            for candidate in attr_map["srcset"].split(","):
                parts = candidate.strip().split()
                if parts:
                    self.refs.append((parts[0].strip(), "image" if tag == "img" else "link"))
        # 셀렉터 검사용 구조 기록
        self.elements.append({
            "tag": tag,
            "id": attr_map.get("id", ""),
            "classes": [c for c in attr_map.get("class", "").split() if c],
            "attrs": attr_map,
        })

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        tag = tag.lower()
        suppress_refs = bool(self._skip_stack) and self._skip_stack[-1] in _HIDDEN_REF_TAGS
        if tag in _SKIP_TEXT_TAGS:
            self._skip_stack.append(tag)
            if tag == "script":
                self._script_buf = []
        if not suppress_refs:
            self._handle_attrs(tag, attrs)

    def handle_startendtag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        tag = tag.lower()
        suppress_refs = bool(self._skip_stack) and self._skip_stack[-1] in _HIDDEN_REF_TAGS
        if not suppress_refs:
            self._handle_attrs(tag, attrs)

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in _SKIP_TEXT_TAGS:
            if tag == "script" and self._skip_stack and self._skip_stack[-1] == "script":
                text = "".join(self._script_buf).strip()
                if text:
                    self.script_chunks.append(text[:MAX_VISIBLE_TEXT_CHARS])
                self._script_buf = []
            while self._skip_stack:
                top = self._skip_stack.pop()
                if top == tag:
                    break

    def handle_data(self, data: str) -> None:
        if self._skip_stack:
            top = self._skip_stack[-1]
            if top == "script":
                self._script_buf.append(data or "")
            elif top == "title":
                if data and data.strip():
                    self.title_chunks.append(data)
            return
        if data and data.strip():
            self.text_chunks.append(data)

    def handle_comment(self, data: str) -> None:  # 주석은 보이는 텍스트가 아니다
        return None

    def visible_text(self) -> str:
        text = " ".join(" ".join(self.text_chunks).split())
        return text[:MAX_VISIBLE_TEXT_CHARS]

    def title_text(self) -> str:
        return " ".join(" ".join(self.title_chunks).split())[:300]

    def inline_scripts(self) -> List[str]:
        return list(self.script_chunks)

    def matches_selector(self, selector: str) -> bool:
        """경량 셀렉터 매칭 — 요소 목록에서 하나라도 맞으면 True."""
        parsed = parse_selector(selector)
        if parsed is None:
            return False
        for element in self.elements:
            if parsed["tag"] and element["tag"] != parsed["tag"]:
                continue
            if parsed["id"] is not None and element["id"] != parsed["id"]:
                continue
            if parsed["cls"] is not None and parsed["cls"] not in element["classes"]:
                continue
            if parsed["attr"] is not None:
                attrs = element["attrs"]
                if parsed["attr"] not in attrs:
                    continue
                if parsed["val"] is not None and attrs.get(parsed["attr"]) != parsed["val"]:
                    continue
            return True
        return False


def resolve_refs(parser: _PageParser, page_url: str,
                 allow_hosts: List[str]) -> List[Dict[str, str]]:
    """같은 allow_hosts 안의 상대/절대 참조를 문서 순서대로 중복 제거해 돌려준다."""
    try:
        normalized_allow = normalize_allow_hosts(list(allow_hosts))
    except SecurityError:
        return []
    base = urlparse.urljoin(page_url, parser.base_href) if parser.base_href else page_url
    page_no_frag = urlparse.urldefrag(page_url)[0]
    order: List[str] = []
    roles: Dict[str, str] = {}
    for raw, role in parser.refs:
        if not raw:
            continue
        lower = raw.lower()
        if any(lower.startswith(prefix) for prefix in _SKIP_SCHEME_PREFIXES):
            continue
        try:
            absolute = urlparse.urljoin(base, raw)
            parts = urlparse.urlsplit(absolute)
        except ValueError:
            continue
        if parts.scheme.lower() != "https" or not parts.hostname:
            continue
        host = parts.hostname.strip().lower().rstrip(".")
        try:
            if not host_allowed(host, normalized_allow):
                continue
        except SecurityError:
            continue
        if parts.port not in (None, 443):
            continue
        clean = urlparse.urlunsplit((
            "https", parts.netloc, parts.path or "/", parts.query, "",
        ))
        if clean == page_no_frag:
            continue
        if clean not in roles:
            order.append(clean)
            roles[clean] = role
        elif role == "image":
            roles[clean] = "image"
    return [{"url": url, "role": roles[url]} for url in order]


# ---------------------------------------------------------------------------
# 이슈 생성·시그니처
# ---------------------------------------------------------------------------

def issue_signature(issue: Dict[str, Any]) -> str:
    """이슈 하나를 상태 해시·dedupe_key 용 결정적 문자열로 바꾼다."""
    kind = issue.get("kind")
    if kind == "http_error":
        return f"http_error:{issue.get('status')}"
    if kind == "page_too_large":
        return f"page_too_large:{issue.get('limit')}"
    if kind in ("ssrf_blocked", "network_error", "parse_error"):
        return f"{kind}:{issue.get('error')}"
    if kind == "broken_link":
        return (f"broken_link:{issue.get('role')}:{issue.get('url')}:"
                f"{issue.get('status')}:{issue.get('error')}")
    if kind == "oversize_image":
        return (f"oversize_image:{issue.get('url')}:{issue.get('bytes')}:"
                f"{issue.get('limit')}:{bool(issue.get('bytes_are_lower_bound'))}")
    if kind == "forbidden_pattern":
        return f"forbidden_pattern:{issue.get('pattern')}:{issue.get('match')}"
    # --- Web QA v2 (HTTP · HTML · JS 패턴) ---
    if kind == "timeout":
        return "timeout"
    if kind == "slow_response":
        return f"slow_response:>{issue.get('limit')}"
    if kind == "content_type_mismatch":
        return f"content_type_mismatch:{issue.get('content_type')}"
    if kind == "empty_page":
        return "empty_page"
    if kind == "missing_title":
        return "missing_title"
    if kind == "missing_required_text":
        return f"missing_required_text:{issue.get('text')}"
    if kind == "missing_required_selector":
        return f"missing_required_selector:{issue.get('selector')}"
    if kind == "script_pattern":
        return f"script_pattern:{issue.get('pattern')}:{issue.get('match')}"
    if kind == "unexpected_redirect":
        return f"unexpected_redirect:{issue.get('url')}"
    return repr(sorted(issue.items()))


def issues_signature(issues: List[Dict[str, Any]]) -> str:
    joined = "\n".join(sorted(issue_signature(issue) for issue in issues))
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()[:16]


def summarize_issues(issues: List[Dict[str, Any]]) -> Dict[str, int]:
    counts = {"broken": 0, "oversize": 0, "pattern": 0, "page": 0}
    for issue in issues:
        kind = issue.get("kind")
        if kind == "broken_link":
            counts["broken"] += 1
        elif kind == "oversize_image":
            counts["oversize"] += 1
        elif kind == "forbidden_pattern":
            counts["pattern"] += 1
        else:
            counts["page"] += 1
    return counts


def issue_label(issue: Dict[str, Any]) -> str:
    kind = issue.get("kind")
    if kind == "http_error":
        return f"HTTP {issue.get('status')}"
    if kind == "page_too_large":
        return f"HTML 크기 상한 초과(>{issue.get('limit')}B)"
    if kind == "ssrf_blocked":
        return f"SSRF 차단: {issue.get('error')}"
    if kind == "network_error":
        return f"네트워크 오류: {issue.get('error')}"
    if kind == "parse_error":
        return f"HTML 파싱 오류: {issue.get('error')}"
    if kind == "broken_link":
        role = "이미지" if issue.get("role") == "image" else "링크"
        shown = sanitize_url_for_alert(issue.get("url"))
        if issue.get("status") is not None:
            return f"깨진 {role} HTTP {issue.get('status')}: {shown}"
        return f"접근 실패 {role}: {shown} ({issue.get('error')})"
    if kind == "oversize_image":
        shown = sanitize_url_for_alert(issue.get("url"))
        if issue.get("bytes_are_lower_bound"):
            return (f"과대 이미지 {int(issue.get('limit') or 0):,}B 초과"
                    f"(수신 상한 {int(issue.get('bytes') or 0):,}B 도달): {shown}")
        return (f"과대 이미지 {int(issue.get('bytes') or 0):,}B > "
                f"{int(issue.get('limit') or 0):,}B: {shown}")
    if kind == "forbidden_pattern":
        return f"금지 패턴 /{issue.get('pattern')}/ → \"{issue.get('excerpt')}\""
    if kind == "timeout":
        return "응답 시간 초과(timeout)"
    if kind == "slow_response":
        return (f"응답 느림 {int(issue.get('ms') or 0):,}ms > "
                f"{int(issue.get('limit') or 0):,}ms")
    if kind == "content_type_mismatch":
        return f"Content-Type 이상: {issue.get('content_type')}"
    if kind == "empty_page":
        return "빈 페이지(보이는 텍스트·title 없음)"
    if kind == "missing_title":
        return "<title> 누락"
    if kind == "missing_required_text":
        return f"필수 문구 누락: \"{issue.get('text')}\""
    if kind == "missing_required_selector":
        return f"필수 요소 누락: {issue.get('selector')}"
    if kind == "script_pattern":
        return f"스크립트 금지 패턴 /{issue.get('pattern')}/ → \"{issue.get('excerpt')}\""
    if kind == "unexpected_redirect":
        return f"예상치 못한 리다이렉트: {sanitize_url_for_alert(issue.get('url'))}"
    return str(issue)[:120]


def _response_size(resp: Any) -> Optional[int]:
    headers = getattr(resp, "headers", None) or {}
    content_range = headers.get("content-range")
    if content_range and "/" in str(content_range):
        total = str(content_range).rsplit("/", 1)[1].strip()
        if total.isdigit():
            return int(total)
    content_length = headers.get("content-length")
    if content_length is not None:
        text = str(content_length).strip()
        if text.isdigit():
            return int(text)
    return None


# ---------------------------------------------------------------------------
# 응답 본문 상한(재사용: HttpResponse / UrllibTransport)
# ---------------------------------------------------------------------------

class _BoundedHttpResponse(HttpResponse):
    """`HttpResponse` + 실제 수신 바이트 수·상한 도달 여부."""

    __slots__ = ("bytes_received", "body_truncated")

    def __init__(self, status: int, headers: Optional[Dict[str, Any]] = None, body: Any = b"",
                 *, bytes_received: Optional[int] = None, body_truncated: bool = False) -> None:
        super().__init__(status, headers, body)
        self.bytes_received = len(self.body) if bytes_received is None else int(bytes_received)
        self.body_truncated = bool(body_truncated)


def _read_bounded(stream: Any, max_bytes: Optional[int], collect_body: bool = True
                  ) -> Tuple[bytes, int, bool]:
    """stream 에서 최대 max_bytes 만 읽는다 — 초과분은 읽지 않는다(메모리에 보관 안 함)."""
    if max_bytes is None:
        data = stream.read()
        return (data if collect_body else b""), len(data), False
    chunks: List[bytes] = []
    total = 0
    while total < max_bytes:
        chunk = stream.read(min(READ_CHUNK_BYTES, max_bytes - total))
        if not chunk:
            break
        if collect_body:
            chunks.append(chunk)
        total += len(chunk)
    # 상한에 닿으면 더 읽지 않는다(EOF 추가 확인도 하지 않는다) — 보수적으로 초과로 본다
    return b"".join(chunks), total, total >= max_bytes


class _BoundedUrllibTransport(UrllibTransport):
    """`UrllibTransport` 와 같은 요청/SSL/리다이렉트 미추적 동작 + 본문 수신 상한.

    Range 를 무시하고 200 대용량 본문을 보내는 서버에도 응답을 끝까지 읽지 않는다.
    """

    def __init__(self, default_max_body_bytes: Optional[int] = None) -> None:
        super().__init__()
        self.default_max_body_bytes = default_max_body_bytes

    def request(self, method: str, url: str, headers: Optional[Dict[str, str]] = None,
                body: Any = None, timeout: float = 15, *,
                max_body_bytes: Optional[int] = None, collect_body: bool = True) -> HttpResponse:
        limit = self.default_max_body_bytes if max_body_bytes is None else max_body_bytes
        hdrs = dict(headers or {})
        data = None
        if body is not None:
            if isinstance(body, bytes):
                data = body
            elif isinstance(body, str):
                data = body.encode("utf-8")
            else:
                data = json.dumps(body, ensure_ascii=False).encode("utf-8")
                hdrs.setdefault("Content-Type", "application/json")
        req = urlrequest.Request(url, data=data, headers=hdrs, method=method)
        try:
            with self._opener.open(req, timeout=timeout) as resp:
                status = getattr(resp, "status", 200)
                resp_headers = {k: v for k, v in resp.headers.items()}
                low = {str(k).lower(): str(v) for k, v in resp_headers.items()}
                if limit is not None and status == 200:
                    declared = low.get("content-length")
                    if declared and declared.strip().isdigit() and int(declared) > limit:
                        # 헤더만으로 상한 초과를 알 수 있으면 본문을 읽지 않는다
                        return _BoundedHttpResponse(status, resp_headers, b"",
                                                    bytes_received=0, body_truncated=True)
                payload, received, truncated = _read_bounded(resp, limit, collect_body)
                return _BoundedHttpResponse(status, resp_headers, payload,
                                            bytes_received=received, body_truncated=truncated)
        except urlerror.HTTPError as exc:
            try:
                resp_headers = {k: v for k, v in exc.headers.items()} if exc.headers is not None else {}
            except Exception:
                resp_headers = {}
            try:
                payload, received, truncated = _read_bounded(exc, limit, collect_body)
            except Exception:
                payload, received, truncated = b"", 0, False
            return _BoundedHttpResponse(exc.code, resp_headers, payload,
                                        bytes_received=received, body_truncated=truncated)
        except (urlerror.URLError, TimeoutError, OSError) as exc:
            # urllib 은 socket timeout 을 URLError(reason=TimeoutError) 로 감싸 올린다.
            # 이때 type 이름은 URLError 라서 timeout 분류("timeout" 문자열 검사)에 빠지므로 TimeoutError 로 남긴다.
            if isinstance(exc, TimeoutError) or isinstance(getattr(exc, "reason", None), TimeoutError):
                raise NetworkError("network error: TimeoutError") from None
            raise NetworkError(f"network error: {type(exc).__name__}") from None


def _bound_response(resp: Any, max_body_bytes: int) -> Any:
    """비-urllib(테스트 fake 등) 응답도 같은 상한으로 잘라 표시한다."""
    if not isinstance(resp, HttpResponse):
        return resp
    body = resp.body or b""
    if len(body) <= max_body_bytes:
        return _BoundedHttpResponse(resp.status, resp.headers, body,
                                    bytes_received=len(body), body_truncated=False)
    return _BoundedHttpResponse(resp.status, resp.headers, body[:max_body_bytes],
                                bytes_received=max_body_bytes, body_truncated=True)


def _issue_alert_key(name: str, sig: str, bucket: int, cycle: int) -> str:
    base = f"web_qa:{name}:issues:{sig}:{bucket}"
    return base if cycle <= 0 else f"{base}:c{cycle}"


def _recovered_alert_key(name: str, anchor: int, cycle: int) -> str:
    base = f"web_qa:{name}:recovered:{anchor}"
    return base if cycle <= 0 else f"{base}:c{cycle}"


class WebQaModule(BaseModule):
    metadata = ModuleMetadata(
        name="web_qa",
        title="정적 웹 QA (깨진 링크·과대 이미지·금지 문구)",
        default_interval_seconds=3600,
        enabled_by_default=False,
        description="라이브 정적 페이지를 0토큰으로 점검한다 (기본 비활성, 공개 호스트 한정).",
    )

    # ------------------------------------------------------------------ 요청

    def _bounded_transport_for(self, default_max_body_bytes: Optional[int] = None) -> Any:
        transport = self.transport
        if transport is None or isinstance(transport, UrllibTransport):
            return _BoundedUrllibTransport(default_max_body_bytes)
        return transport

    def _safe_request(self, url: str, *, allow_hosts: List[str], method: str,
                      timeout: float, max_redirects: int,
                      extra_headers: Optional[Dict[str, str]] = None,
                      max_body_bytes: Optional[int] = None,
                      collect_body: bool = True,
                      ) -> Tuple[str, HttpResponse]:
        """validate_public_url(매 홉) + UrllibTransport. HEAD·GET 모두 리다이렉트를 검증해 따른다.

        max_body_bytes 가 있으면 실제 응답 본문 수신량을 그 상한까지만 읽는다.
        """
        headers = {"Accept": "*/*", "User-Agent": USER_AGENT}
        if extra_headers:
            headers.update(extra_headers)
        current = validate_public_url(url, allow_hosts, resolver=self.resolver, check_dns=True)
        transport = self._bounded_transport_for()
        bounded = isinstance(transport, _BoundedUrllibTransport)
        for hop in range(max_redirects + 1):
            try:
                if bounded:
                    resp = transport.request(method, current, headers, None, timeout,
                                             max_body_bytes=max_body_bytes,
                                             collect_body=collect_body)
                else:
                    resp = transport.request(method, current, headers, None, timeout)
                    if max_body_bytes is not None:
                        resp = _bound_response(resp, max_body_bytes)
            except SecurityError:
                raise
            except Exception as exc:
                raise NetworkError(f"request failed: {type(exc).__name__}") from None
            status = int(getattr(resp, "status", 0))
            if status in (301, 302, 303, 307, 308):
                location = None
                try:
                    location = resp.headers.get("location") or resp.headers.get("Location")
                except Exception:
                    location = None
                if not location:
                    return current, resp
                if hop >= max_redirects:
                    raise SSRFBlocked("too many redirects")
                next_url = urlparse.urljoin(current, str(location).strip())
                current = validate_public_url(
                    next_url, allow_hosts, resolver=self.resolver, check_dns=True,
                )
                continue
            return current, resp
        raise SSRFBlocked("too many redirects")

    def _probe_asset(self, ref: Dict[str, str], target: Dict[str, Any],
                     cfg: Dict[str, Any], issues: List[Dict[str, Any]]) -> None:
        url = ref["url"]
        role = ref["role"]
        allow_hosts = cfg["allow_hosts"]
        timeout = float(cfg["timeout_seconds"])
        max_redirects = int(cfg["max_redirects"])
        limit = target.get("max_image_bytes")
        if not isinstance(limit, int) or isinstance(limit, bool):
            limit = int(cfg["max_image_bytes"])

        body_cap = min(int(limit) + 1, MAX_ASSET_BODY_BYTES)
        method = "HEAD"
        resp: Optional[HttpResponse] = None
        try:
            # HEAD 응답 본문은 읽지 않는다(→ 본문 상한 0)
            _final, resp = self._safe_request(
                url, allow_hosts=allow_hosts, method=method,
                timeout=timeout, max_redirects=max_redirects,
                max_body_bytes=0, collect_body=False,
            )
            status = int(resp.status)
            if status in (403, 405):
                # HEAD 를 막는 서버는 소량 GET(Range) 으로 폴백 — Range 를 무시하는
                # 200 대용량 응답도 body_cap 에서 수신을 중단한다.
                method = "GET"
                _final, resp = self._safe_request(
                    url, allow_hosts=allow_hosts, method="GET",
                    timeout=timeout, max_redirects=max_redirects,
                    extra_headers={"Range": "bytes=0-0"},
                    max_body_bytes=body_cap, collect_body=False,
                )
                status = int(resp.status)
        except SSRFBlocked as exc:
            issues.append({"kind": "broken_link", "role": role, "url": url, "status": None,
                           "error": f"ssrf_blocked: {str(exc)[:80]}"})
            return
        except NetworkError as exc:
            issues.append({"kind": "broken_link", "role": role, "url": url, "status": None,
                           "error": str(exc)[:100]})
            return
        if status >= 400:
            issues.append({"kind": "broken_link", "role": role, "url": url,
                           "status": status, "error": None})
            return
        if role == "image":
            size = _response_size(resp)
            lower_bound = False
            if size is None and method == "GET":
                received = (resp.bytes_received if isinstance(resp, _BoundedHttpResponse)
                            else len(resp.body or b""))
                if received > limit:
                    size = int(received)
                    lower_bound = bool(getattr(resp, "body_truncated", False))
            if size is not None and size > limit:
                issue: Dict[str, Any] = {"kind": "oversize_image", "url": url,
                                         "bytes": int(size), "limit": int(limit)}
                if lower_bound:
                    issue["bytes_are_lower_bound"] = True
                issues.append(issue)

    def _inspect_html(self, target: Dict[str, Any], cfg: Dict[str, Any],
                      final_url: str, html_text: str, status: int,
                      issues: List[Dict[str, Any]]) -> Tuple[int, Dict[str, Any]]:
        parser = _PageParser()
        try:
            parser.feed(html_text)
            parser.close()
        except Exception as exc:  # HTMLParser 는 거의 던지지 않지만 부분 파싱 결과는 살린다
            issues.append({"kind": "parse_error", "error": type(exc).__name__})
        visible = parser.visible_text()
        title = parser.title_text()

        # 7-2 HTML 기본 검사 — empty page (기본 on) · title 필수 (opt-in)
        if cfg.get("check_html", True):
            if not html_text.strip() or (not visible and not title):
                issues.append({"kind": "empty_page"})
        require_title = target.get("require_title")
        if require_title is None:
            require_title = bool(cfg.get("require_title", False))
        if require_title and not title:
            issues.append({"kind": "missing_title"})

        # 8) target 별 필수 문구·필수 요소
        for text in target.get("required_text") or []:
            if text not in visible:
                issues.append({"kind": "missing_required_text", "text": text})
        for selector in target.get("required_selectors") or []:
            if not parser.matches_selector(selector):
                issues.append({"kind": "missing_required_selector", "selector": selector})

        # 7-3 경량 JS 검사 — 인라인 <script> 금지 패턴(오류/칭입 패턴). 브라우저 없이 정적 검사만
        script_patterns = target.get("forbidden_script_patterns") or []
        if script_patterns:
            for script_text in parser.inline_scripts():
                script_hits = 0
                for pattern in script_patterns:
                    try:
                        compiled = re.compile(pattern)
                    except re.error:
                        continue
                    for found in compiled.finditer(script_text):
                        token = " ".join((found.group(0) or "").split())[:60]
                        start, end = found.span()
                        excerpt = script_text[max(0, start - 40):min(len(script_text), end + 40)].strip()
                        issues.append({"kind": "script_pattern", "pattern": pattern,
                                       "match": token, "excerpt": excerpt[:140]})
                        script_hits += 1
                        if script_hits >= MAX_FORBIDDEN_MATCHES:
                            break
                    if script_hits >= MAX_FORBIDDEN_MATCHES:
                        break

        # 4) forbidden_patterns — 보이는 텍스트 노드에서만 검사
        patterns = target.get("forbidden_patterns") or []
        if patterns:
            match_count = 0
            for pattern in patterns:
                try:
                    compiled = re.compile(pattern)
                except re.error:
                    continue  # 설정 검증에서 이미 걸러짐
                for found in compiled.finditer(visible):
                    token = " ".join((found.group(0) or "").split())[:60]
                    start, end = found.span()
                    excerpt = visible[max(0, start - 40):min(len(visible), end + 40)].strip()
                    issues.append({"kind": "forbidden_pattern", "pattern": pattern,
                                   "match": token, "excerpt": excerpt[:140]})
                    match_count += 1
                    if match_count >= MAX_FORBIDDEN_MATCHES:
                        break
                if match_count >= MAX_FORBIDDEN_MATCHES:
                    break

        # 2)~3) 같은 allow_hosts 안의 href/src 점검
        check_assets = target.get("check_assets")
        if check_assets is None:
            check_assets = bool(cfg["check_assets"])
        checked = 0
        if check_assets:
            refs = resolve_refs(parser, final_url, cfg["allow_hosts"])
            for ref in refs[: int(cfg["max_links"])]:
                self._probe_asset(ref, target, cfg, issues)
                checked += 1
        info = {"title_present": bool(title), "title": title[:120]}
        return checked, info

    def _inspect_target(self, target: Dict[str, Any], cfg: Dict[str, Any]) -> Dict[str, Any]:
        issues: List[Dict[str, Any]] = []
        status: Optional[int] = None
        started = time.perf_counter()
        try:
            final_url, resp = follow_safe_request(
                target["url"], allow_hosts=cfg["allow_hosts"],
                transport=self._bounded_transport_for(int(cfg["max_html_bytes"]) + 1),
                method="GET", headers={"Accept": "text/html,application/xhtml+xml,*/*;q=0.8"},
                timeout=float(cfg["timeout_seconds"]), max_redirects=int(cfg["max_redirects"]),
                resolver=self.resolver, max_bytes=int(cfg["max_html_bytes"]),
            )
            status = int(resp.status)
        except SSRFBlocked as exc:
            issues.append({"kind": "ssrf_blocked", "error": str(exc)[:160]})
            self.log(f"[WARN] web_qa {target['name']}: ssrf_blocked")
            return {"issues": issues, "status": None, "assets_checked": 0,
                    "response_time_ms": self._elapsed_ms(started)}
        except NetworkError as exc:
            message = str(exc)
            if "larger than allowed" in message:
                issues.append({"kind": "page_too_large", "limit": int(cfg["max_html_bytes"])})
            elif "timeout" in message.lower() or "timed out" in message.lower():
                issues.append({"kind": "timeout"})
            else:
                issues.append({"kind": "network_error", "error": message[:120]})
            self.log(f"[WARN] web_qa {target['name']}: {issues[-1].get('kind')}")
            return {"issues": issues, "status": None, "assets_checked": 0,
                    "response_time_ms": self._elapsed_ms(started)}
        except Exception as exc:
            issues.append({"kind": "network_error", "error": type(exc).__name__})
            self.log(f"[WARN] web_qa {target['name']}: network_error")
            return {"issues": issues, "status": None, "assets_checked": 0,
                    "response_time_ms": self._elapsed_ms(started)}
        response_time_ms = self._elapsed_ms(started)

        if not (200 <= status < 300):
            issues.append({"kind": "http_error", "status": status})
            return {"issues": issues, "status": status, "assets_checked": 0,
                    "response_time_ms": response_time_ms}

        # 7-1 HTTP 검사 — content-type · response time · redirect
        headers = getattr(resp, "headers", None) or {}
        content_type = str(headers.get("content-type") or headers.get("Content-Type") or "").strip()
        content_type_low = content_type.lower()
        if content_type_low and not any(t in content_type_low for t in ("text/html", "application/xhtml")):
            issues.append({"kind": "content_type_mismatch", "content_type": content_type[:80]})
        max_ms = int(cfg.get("max_response_time_ms") or 0)
        if max_ms > 0 and response_time_ms > max_ms:
            issues.append({"kind": "slow_response", "ms": response_time_ms, "limit": max_ms})
        redirected = bool(final_url and final_url != target["url"])
        if redirected and bool(cfg.get("forbid_redirect", False)):
            issues.append({"kind": "unexpected_redirect", "url": final_url})

        if getattr(resp, "body_truncated", False) or len(resp.body or b"") > int(cfg["max_html_bytes"]):
            # Content-Length 헤더만으로 상한 초과를 판정한 경우 body 는 0B·body_truncated=True 로
            # 돌아와 follow_safe_request 의 본문 길이 검사를 통과한다 → 여기서 반드시 이슈로 기록한다.
            # (2xx 응답에만 적용 — 404 등 오류 응답은 HTTP 오류로 보고한다.)
            issues.append({"kind": "page_too_large", "limit": int(cfg["max_html_bytes"])})
            self.log(f"[WARN] web_qa {target['name']}: page_too_large")
            return {"issues": issues, "status": status, "assets_checked": 0,
                    "response_time_ms": response_time_ms, "redirected": redirected,
                    "content_type": content_type}

        try:
            html_text = resp.text()
        except Exception:
            html_text = ""
        checked, info = self._inspect_html(target, cfg, final_url, html_text, status, issues)
        return {"issues": issues, "status": status, "assets_checked": checked,
                "response_time_ms": response_time_ms, "redirected": redirected,
                "content_type": content_type, "title_present": info.get("title_present")}

    @staticmethod
    def _elapsed_ms(started: float) -> float:
        return round((time.perf_counter() - started) * 1000.0, 1)

    # ------------------------------------------------------------------ 알림 문구

    def _format_issue_alert(self, name: str, url: str, issues: List[Dict[str, Any]],
                            status: Optional[int], stamp: str, *, compact: bool,
                            redactor: Any) -> str:
        shown_url = sanitize_url_for_alert(url)
        counts = summarize_issues(issues)
        if compact:
            label = issue_label(issues[0]) if issues else ""
            text = two_line_alert(
                "🧪 QA ISSUE", name,
                f"문제 {len(issues)}건 · {label}",
                shown_url,
                {"issues": len(issues), "broken": counts["broken"],
                 "image": counts["oversize"], "pattern": counts["pattern"],
                 "page": counts["page"]},
            )
            return _mask_alert_text(text, redactor)
        status_text = f"HTTP {status}" if status is not None else "HTTP 없음"
        lines = [
            f"🧪 웹 QA 문제 감지 — {name}",
            (f"상태: {status_text} · 문제 {len(issues)}건 "
             f"(깨진 {counts['broken']} · 과대이미지 {counts['oversize']} · "
             f"금지패턴 {counts['pattern']})"),
        ]
        for issue in issues[:MAX_ALERT_DETAIL_LINES]:
            lines.append(f"- {issue_label(issue)}")
        if len(issues) > MAX_ALERT_DETAIL_LINES:
            lines.append(f"- … 외 {len(issues) - MAX_ALERT_DETAIL_LINES}건")
        lines.append(shown_url)
        lines.append(f"확인: {stamp}")
        return _mask_alert_text("\n".join(lines), redactor)

    def _format_recovered_alert(self, name: str, url: str, status: Optional[int],
                                stamp: str, *, compact: bool, redactor: Any) -> str:
        shown_url = sanitize_url_for_alert(url)
        status_text = f"HTTP {status}" if status is not None else "HTTP 없음"
        if compact:
            text = two_line_alert(
                "✅ QA OK", name, f"{status_text} · 문제 0건", shown_url, {"issues": 0},
            )
            return _mask_alert_text(text, redactor)
        lines = [
            f"✅ 웹 QA 정상 — {name}",
            f"{status_text} · 문제 0건",
            shown_url,
            f"확인: {stamp}",
        ]
        return _mask_alert_text("\n".join(lines), redactor)

    # ------------------------------------------------------------------ check

    def check(self, config: Optional[Dict[str, Any]],
              state: Optional[Dict[str, Any]]) -> Tuple[List[Alert], Dict[str, Any]]:
        cfg = load_module_config(self.module_config(config))
        state = self.copy_state(state)
        state.setdefault("version", 1)
        targets_state = state.get("targets")
        if not isinstance(targets_state, dict):
            targets_state = {}
        state["targets"] = targets_state

        compact = cfg.get("format_mode") == FORMAT_MODE_COMPACT
        bucket_seconds = int(cfg["dedupe_bucket_seconds"])
        redactor = make_redactor(self.env)
        now_ts = self.now()
        stamp = datetime.fromtimestamp(now_ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

        alerts: List[Alert] = []
        for target in cfg["targets"]:
            name = target["name"]
            url = target["url"]
            prev = targets_state.get(name)
            ts: Dict[str, Any] = dict(prev) if isinstance(prev, dict) else {}
            prev_sig = ts.get("issue_sig")
            if not isinstance(prev_sig, str):
                prev_sig = None
            alert_sent = bool(ts.get("alert_sent", True))
            cycle = ts.get("issue_cycle")
            if isinstance(cycle, bool) or not isinstance(cycle, int) or cycle < 0:
                cycle = 0

            started = time.perf_counter()
            result = self._inspect_target(target, cfg)
            latency_ms = round((time.perf_counter() - started) * 1000.0, 1)
            issues: List[Dict[str, Any]] = result["issues"]
            status: Optional[int] = result["status"]

            ts["last_checked_at"] = int(now_ts)
            ts["last_latency_ms"] = latency_ms
            ts["last_http_status"] = status
            ts["assets_checked"] = int(result["assets_checked"])
            ts["last_issue_count"] = len(issues)
            if result.get("content_type") is not None:
                ts["content_type"] = str(result.get("content_type"))[:80]
            if result.get("title_present") is not None:
                ts["title_present"] = bool(result.get("title_present"))
            ts["redirected"] = bool(result.get("redirected"))

            if issues:
                sig = issues_signature(issues)
                if sig != prev_sig:
                    if prev_sig is None and ts.get("recovered_anchor") is not None:
                        # ISSUE → RECOVERED → 재발: 새로운 issue cycle → 새 alert key
                        cycle += 1
                        ts["recovered_anchor"] = None
                    ts["issue_cycle"] = cycle
                    if prev_sig is None or not isinstance(ts.get("issue_since"), int) \
                            or isinstance(ts.get("issue_since"), bool):
                        ts["issue_since"] = int(now_ts)
                    bucket = int(now_ts // bucket_seconds)
                    key = _issue_alert_key(name, sig, bucket, cycle)
                    text = self._format_issue_alert(
                        name, url, issues, status, stamp, compact=compact, redactor=redactor,
                    )
                    alerts.append(Alert(
                        key=key, text=text, module="web_qa",
                        meta={"target": name, "event": "issues", "issues": len(issues),
                              "sig": sig, "bucket": bucket},
                    ))
                    ts["issue_sig"] = sig
                    ts["alert_sent"] = False
                    ts["last_alert_key"] = key
                    ts["last_alert_kind"] = "issues"
                elif not alert_sent and ts.get("last_alert_key"):
                    # 같은 문제 집합인데 아직 발송 확인 전 → 같은 키로 재시도
                    text = self._format_issue_alert(
                        name, url, issues, status, stamp, compact=compact, redactor=redactor,
                    )
                    alerts.append(Alert(
                        key=str(ts["last_alert_key"]), text=text, module="web_qa",
                        meta={"target": name, "event": "issues", "issues": len(issues),
                              "sig": sig},
                    ))
                    ts["alert_sent"] = False
                ts["issue_sig"] = sig
            else:
                if prev_sig is not None:
                    anchor = ts.get("issue_since")
                    if isinstance(anchor, bool) or not isinstance(anchor, int):
                        anchor = int(now_ts)
                    key = _recovered_alert_key(name, anchor, cycle)
                    text = self._format_recovered_alert(
                        name, url, status, stamp, compact=compact, redactor=redactor,
                    )
                    alerts.append(Alert(
                        key=key, text=text, module="web_qa",
                        meta={"target": name, "event": "recovered", "anchor": anchor},
                    ))
                    ts["issue_sig"] = None
                    ts["issue_since"] = None
                    ts["recovered_anchor"] = anchor
                    ts["alert_sent"] = False
                    ts["last_alert_key"] = key
                    ts["last_alert_kind"] = "recovered"
                elif (ts.get("last_alert_kind") == "recovered" and not alert_sent
                      and ts.get("last_alert_key")):
                    text = self._format_recovered_alert(
                        name, url, status, stamp, compact=compact, redactor=redactor,
                    )
                    alerts.append(Alert(
                        key=str(ts["last_alert_key"]), text=text, module="web_qa",
                        meta={"target": name, "event": "recovered"},
                    ))
                    ts["alert_sent"] = False
            targets_state[name] = ts

        state["updated_at"] = int(now_ts)
        state["last_summary"] = {
            "targets": len(cfg["targets"]),
            "alerts": len(alerts),
        }
        self.log(f"[WEB_QA] targets={len(cfg['targets'])} alerts={len(alerts)}")
        return alerts, state

    def on_alerts_sent(self, state: Dict[str, Any], alerts: List[Alert]) -> None:
        """텔레그램 발송이 끝난 알림의 대상만 `alert_sent=True` 로 표시한다."""
        if not isinstance(state, dict) or not isinstance(state.get("targets"), dict):
            return
        for alert in alerts or []:
            meta = getattr(alert, "meta", None) or {}
            target_name = meta.get("target")
            if not target_name:
                continue
            ts = state["targets"].get(target_name)
            if not isinstance(ts, dict):
                continue
            key = getattr(alert, "key", None)
            if key and ts.get("last_alert_key") == key:
                ts["alert_sent"] = True

#!/usr/bin/env python3
"""modules/formatting.py — PR-T3 토큰 절약 공통 helper (표준 라이브러리만).

- **2줄 고정 포맷**(`two_line_alert`): 1줄 `[상태] 대상 — 핵심 변화 1줄`,
  2줄 `링크 | key=value 요약`. 항상 정확히 2줄(개행 1개).
- **코드포인트 안전 절단**(`truncate_codepoints` / `truncate_utf16`):
  한글·영어·日本語·中文·emoji(서로게이트 페어·ZWJ·조합문자·국기 쌍) 경계를 깨지 않는다.
- **비밀값 마스킹**(`mask_secrets`): `security.SecretRedactor` 를 재사용해 `***` 로 치환.
- **변경 판별 해시**(`stable_state_hash`·`alerts_hash`)와 **TTL/상한 캐시 정리**(`prune_cache`).
"""

from __future__ import annotations

import hashlib
import json
import unicodedata
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from security import SecretRedactor, collect_env_secrets

FORMAT_MODE_DEFAULT = "default"
FORMAT_MODE_COMPACT = "compact"
_DEFAULT_MODE_ALIASES = ("", "default", "legacy", "full")
_COMPACT_MODE_ALIASES = ("compact", "digest_2line", "2line", "two_line", "two-line")
TWO_LINE_LIMIT_LINE1 = 160
TWO_LINE_LIMIT_LINE2 = 260

# 모듈 상태 해시에서 제외하는 휘발성(매 polling 마다 바뀌는) 키.
# 상태가 실제로 바뀌었는지(unchanged suppression) 판단할 때만 쓰며, 저장 값은 그대로 둔다.
VOLATILE_STATE_KEYS = frozenset({
    "updated_at", "last_checked_at", "last_latency_ms", "last_ok_at",
})

_ZWJ = "\u200d"
_VARIATION_SELECTORS = frozenset({"\ufe0e", "\ufe0f"})
_KEYCAP = "\u20e3"
_REGIONAL_A_START, _REGIONAL_A_END = 0x1F1E6, 0x1F1FF
_SKIN_TONES = frozenset(chr(cp) for cp in range(0x1F3FB, 0x1F400))


def normalize_format_mode(value: Any) -> str:
    """`compact`/`digest_2line` → compact, 미지정·`default` → default. 그 외는 ValueError."""
    if value is None:
        return FORMAT_MODE_DEFAULT
    if not isinstance(value, str):
        raise ValueError("format_mode must be a string")
    key = value.strip().lower()
    if key in _DEFAULT_MODE_ALIASES:
        return FORMAT_MODE_DEFAULT
    if key in _COMPACT_MODE_ALIASES:
        return FORMAT_MODE_COMPACT
    raise ValueError(f"unsupported format_mode: {value!r}")


def is_compact_mode(value: Any) -> bool:
    try:
        return normalize_format_mode(value) == FORMAT_MODE_COMPACT
    except ValueError:
        return False


def sanitize_text(value: Any) -> str:
    """고아 서로게이트를 U+FFFD 로 바꿔 어떤 UTF-8 인코더에도 안전하게 만든다."""
    text = value if isinstance(value, str) else str(value if value is not None else "")
    if any(0xD800 <= ord(ch) <= 0xDFFF for ch in text):
        text = text.encode("utf-8", "replace").decode("utf-8", "replace")
    return text


def collapse_ws(value: Any) -> str:
    return " ".join(sanitize_text("" if value is None else value).split())


def telegram_len(value: Any) -> int:
    """텔레그램이 세는 UTF-16 코드 단위 길이."""
    return len(sanitize_text(value).encode("utf-16-le")) // 2


def _is_regional(ch: str) -> bool:
    return _REGIONAL_A_START <= ord(ch) <= _REGIONAL_A_END


def _unsafe_break(cut: str, next_ch: str) -> bool:
    """`cut` 경계에서 잘랐을 때 조합/이모지 시퀀스가 깨지면 True."""
    if not cut:
        return False
    last = cut[-1]
    if last == _ZWJ:
        return True
    if next_ch:
        if next_ch == _ZWJ or next_ch in _VARIATION_SELECTORS or next_ch == _KEYCAP:
            return True
        if next_ch in _SKIN_TONES:
            return True
        if unicodedata.combining(next_ch) != 0 or unicodedata.category(next_ch) in ("Mn", "Me"):
            return True
        if _is_regional(last) and _is_regional(next_ch):
            # 지역표시자 쌍(국기)을 반으로 자르지 않는다.
            run = 0
            for ch in reversed(cut):
                if _is_regional(ch):
                    run += 1
                else:
                    break
            if run % 2 == 1:
                return True
    return False


def truncate_codepoints(value: Any, limit: int, suffix: str = "…") -> str:
    """코드포인트 기준 `limit` 이내로 자른다(조합문자·ZWJ·국기 쌍 경계 보존)."""
    text = sanitize_text(value)
    if limit is None or limit <= 0:
        return ""
    if len(text) <= limit:
        return text
    suffix = "" if limit <= len(suffix) else suffix
    budget = max(0, limit - len(suffix))
    cut = text[:budget]
    rest = text[len(cut):]
    while cut and rest and _unsafe_break(cut, rest[0]):
        cut = cut[:-1]
        rest = text[len(cut):]
    return cut.rstrip() + suffix


def truncate_utf16(value: Any, limit: int, suffix: str = "…") -> str:
    """텔레그램 UTF-16 단위 기준 `limit` 이내로 자른다(코드포인트 경계·조합문자 보존)."""
    text = sanitize_text(value)
    if limit is None or limit <= 0:
        return ""
    if telegram_len(text) <= limit:
        return text
    suffix = "" if telegram_len(suffix) > limit else suffix
    budget = max(0, limit - telegram_len(suffix))
    out: List[str] = []
    used = 0
    for ch in text:
        units = telegram_len(ch)
        if used + units > budget:
            break
        out.append(ch)
        used += units
    cut = "".join(out)
    rest = text[len(cut):]
    while cut and rest and _unsafe_break(cut, rest[0]):
        cut = cut[:-1]
        rest = text[len(cut):]
    return cut.rstrip() + suffix


def make_redactor(env: Optional[Dict[str, Any]] = None,
                  extra: Optional[Iterable[Any]] = None) -> SecretRedactor:
    redactor = SecretRedactor(collect_env_secrets(env))
    for item in extra or ():
        redactor.add(item)
    return redactor


def mask_secrets(value: Any, *, env: Optional[Dict[str, Any]] = None,
                 redactor: Optional[SecretRedactor] = None) -> str:
    text = sanitize_text(value)
    red = redactor if redactor is not None else make_redactor(env)
    return red.redact(text)


def two_line_alert(state_label: Any, target: Any, summary: Any = "", link: Any = "",
                   meta: Optional[Dict[str, Any]] = None, *,
                   line1_limit: int = TWO_LINE_LIMIT_LINE1,
                   line2_limit: int = TWO_LINE_LIMIT_LINE2) -> str:
    """정확히 2줄 고정 알림.

    1줄: `[상태] 대상 — 핵심 변화 1줄`
    2줄: `링크 | key=value key=value`
    """
    label = collapse_ws(state_label) or "ALERT"
    tgt = collapse_ws(target) or "-"
    brief = collapse_ws(summary)
    line1 = f"[{label}] {tgt}" + (f" — {brief}" if brief else "")
    line1 = truncate_utf16(line1, line1_limit)
    link_text = collapse_ws(link)
    kv_parts: List[str] = []
    for key, value in (meta or {}).items():
        if value is None:
            continue
        text = collapse_ws(value)
        if not text:
            continue
        kv_parts.append(f"{collapse_ws(key)}={text}")
    kv = " ".join(kv_parts)
    if link_text and kv:
        line2 = f"{link_text} | {kv}"
    else:
        line2 = link_text or kv or "-"
    line2 = truncate_utf16(line2, line2_limit)
    return f"{line1}\n{line2}"


def alerts_hash(alerts: Sequence[Any]) -> str:
    """알림 묶음(key + text)의 결정적 SHA-256 — unchanged suppression 판별용."""
    payload = [[str(getattr(alert, "key", "")), str(getattr(alert, "text", ""))] for alert in alerts]
    data = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def _strip_volatile(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(k): _strip_volatile(v) for k, v in value.items()
                if str(k) not in VOLATILE_STATE_KEYS}
    if isinstance(value, (list, tuple)):
        return [_strip_volatile(v) for v in value]
    return value


def stable_state_hash(state: Any) -> str:
    """모듈 상태 변경 여부 판별용 해시 — 휘발성 timestamp 필드는 제외한다."""
    cleaned = _strip_volatile(state if isinstance(state, (dict, list)) else {})
    data = json.dumps(cleaned, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), default=str).encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def prune_cache(cache: Dict[str, Any], now: float, *, ttl_seconds: Optional[float] = None,
                max_entries: Optional[int] = None) -> int:
    """TTL 만료 + 상한 초과(오래된 것부터) 캐시 항목을 정리하고 지운 개수를 돌려준다."""
    if not isinstance(cache, dict):
        return 0
    removed = 0
    if ttl_seconds is not None and ttl_seconds > 0:
        for key in list(cache.keys()):
            ts = cache.get(key)
            if not isinstance(ts, (int, float)) or isinstance(ts, bool) or (now - float(ts)) >= ttl_seconds:
                cache.pop(key, None)
                removed += 1
    if max_entries is not None and max_entries >= 0 and len(cache) > max_entries:
        def _ts(item: Tuple[str, Any]) -> float:
            val = item[1]
            if isinstance(val, dict):
                val = val.get("updated_at", 0)
            return float(val) if isinstance(val, (int, float)) and not isinstance(val, bool) else 0.0
        ordered = sorted(cache.items(), key=_ts)
        for key, _val in ordered[: len(cache) - max_entries]:
            cache.pop(key, None)
            removed += 1
    return removed

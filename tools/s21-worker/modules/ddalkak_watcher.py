#!/usr/bin/env python3
"""modules/ddalkak_watcher.py — 딸깍(ddalkak.work) 경품 이벤트 감시 모듈 (독립형).

`tools-staging/s21-ddalkak-watcher/watch_ddalkak.py` 로직을 s21-worker 모듈 인터페이스로
옮겼다 (외부 파일 import 없음, 표준 라이브러리만).

- 공식 피드 `https://ddalkak.work/events.json` 만 읽는다 (SSRF 가드 + allow_hosts)
- `requires.*` 5종(login/identityVerification/captcha/snsAccount/appInstall) 모두 불필요,
  `exclude_expired` 로 마감 이벤트 제외
- 텔레그램 발송이 성공한 뒤에만 `seen_ids` 기록 (실패 시 다음 폴링에서 재시도)
- 응모 폼 제출·개인정보 입력은 하지 않는다 (읽기 전용 감시 + 알림)
"""

from __future__ import annotations

import re
import time
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from security import (
    HttpResponse, NetworkError, SSRFBlocked, UrllibTransport, follow_safe_request,
)

try:
    from .base import Alert, BaseModule, ModuleConfigError, ModuleError, ModuleMetadata
    from .formatting import (
        FORMAT_MODE_COMPACT, make_redactor, mask_secrets, normalize_format_mode,
        truncate_codepoints, truncate_utf16, two_line_alert,
    )
except ImportError:  # pragma: no cover
    from modules.base import Alert, BaseModule, ModuleConfigError, ModuleError, ModuleMetadata
    from modules.formatting import (
        FORMAT_MODE_COMPACT, make_redactor, mask_secrets, normalize_format_mode,
        truncate_codepoints, truncate_utf16, two_line_alert,
    )

VERSION = "2.1.0"
KST = timezone(timedelta(hours=9))
TELEGRAM_MAX_CHARS = 4096

REQUIREMENT_FILTERS: Tuple[Tuple[str, str, str], ...] = (
    ("require_no_login", "login", "로그인"),
    ("require_no_identity", "identityVerification", "본인인증"),
    ("require_no_captcha", "captcha", "캡차"),
    ("require_no_sns", "snsAccount", "SNS"),
    ("require_no_app", "appInstall", "앱설치"),
)
ENTRY_TYPE_LABELS = {"survey": "설문", "quiz": "퀴즈", "comment": "댓글", "follow": "팔로우",
                     "other": "기타"}
CHANNEL_LABELS = {"naver_form": "네이버폼", "google_form": "구글폼", "homepage": "홈페이지",
                  "other": "기타"}

DEFAULTS: Dict[str, Any] = {
    "url": "https://ddalkak.work/events.json",
    "allow_hosts": ["ddalkak.work"],
    "interval_seconds": 1800,
    "exclude_expired": True,
    "require_no_login": True,
    "require_no_identity": True,
    "require_no_captcha": True,
    "require_no_sns": True,
    "require_no_app": True,
    "only_one_click": False,
    "exclude_hosts": [],
    "max_alerts_per_poll": 10,
    "dedupe_ttl_seconds": 86400,
    "digest_max_events": 30,
    # PR-T3 compact digest 상위 표시 건수(0 = 메시지 예산만큼). 나머지는 `… 외 M건`
    "digest_compact_max_items": 15,
    "request_timeout_seconds": 15,
    "max_retries": 2,
    "backoff_base_seconds": 1.0,
    "max_redirects": 3,
    # PR-T3 (opt-in): "default" = 기존 포맷 그대로, "compact"/"digest_2line" = 2줄 알림 + 1메시지 digest
    "format_mode": "default",
}

BOOL_KEYS = ("exclude_expired", "require_no_login", "require_no_identity", "require_no_captcha",
             "require_no_sns", "require_no_app", "only_one_click")


class FetchError(ModuleError):
    """events.json 가져오기 실패."""


def normalize_host(value: Any) -> str:
    return " ".join(str(value or "").split()).casefold()


def to_kst_now(epoch: Optional[float] = None) -> datetime:
    ts = time.time() if epoch is None else float(epoch)
    return datetime.fromtimestamp(ts, tz=timezone.utc).astimezone(KST)


def load_module_config(raw: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    cfg: Dict[str, Any] = dict(DEFAULTS)
    if isinstance(raw, dict):
        cfg.update(raw)
    for key in BOOL_KEYS:
        if not isinstance(cfg.get(key), bool):
            raise ModuleConfigError(f"config value must be true/false: {key}")
    for key in ("interval_seconds", "max_alerts_per_poll", "dedupe_ttl_seconds",
                "digest_max_events", "digest_compact_max_items", "request_timeout_seconds",
                "max_retries", "max_redirects"):
        value = cfg.get(key)
        if isinstance(value, bool) or not isinstance(value, int):
            raise ModuleConfigError(f"config value must be an integer: {key}")
        if key in ("interval_seconds", "request_timeout_seconds") and value < 1:
            raise ModuleConfigError(f"config value must be >= 1: {key}")
        if key in ("max_alerts_per_poll", "dedupe_ttl_seconds", "digest_max_events",
                   "digest_compact_max_items", "max_retries", "max_redirects") and value < 0:
            raise ModuleConfigError(f"config value must be >= 0: {key}")
    hosts = cfg.get("exclude_hosts")
    if not isinstance(hosts, list) or not all(isinstance(h, str) for h in hosts):
        raise ModuleConfigError("config value exclude_hosts must be a list of strings")
    cfg["exclude_hosts"] = [normalize_host(h) for h in hosts if normalize_host(h)]
    allow = cfg.get("allow_hosts")
    if not isinstance(allow, list) or not allow or not all(isinstance(h, str) for h in allow):
        raise ModuleConfigError("config value allow_hosts must be a non-empty list of strings")
    try:
        cfg["format_mode"] = normalize_format_mode(cfg.get("format_mode"))
    except ValueError as exc:
        raise ModuleConfigError(f"config value format_mode: {exc}") from None
    return cfg


# ---------------------------------------------------------------------------
# 이벤트 파싱 / 필터
# ---------------------------------------------------------------------------

def parse_events_payload(payload: Any) -> Tuple[List[Dict[str, Any]], int, Dict[str, Any]]:
    meta: Dict[str, Any] = {}
    if isinstance(payload, dict):
        raw_events = payload.get("events")
        meta = {"name": payload.get("name"), "asOf": payload.get("asOf"),
                "sheet": payload.get("sheet"), "count": payload.get("count")}
    elif isinstance(payload, list):
        raw_events = payload
    else:
        raise ValueError("feed payload must be an object with an 'events' list")
    if not isinstance(raw_events, list):
        raise ValueError("feed payload has no 'events' list")
    events: List[Dict[str, Any]] = []
    invalid = 0
    seen_ids = set()
    for raw in raw_events:
        if not isinstance(raw, dict):
            invalid += 1
            continue
        eid = raw.get("id")
        if not isinstance(eid, str) or not eid.strip():
            invalid += 1
            continue
        eid = eid.strip()
        if eid in seen_ids:
            invalid += 1
            continue
        seen_ids.add(eid)
        events.append(raw)
    return events, invalid, meta


def event_id(event: Dict[str, Any]) -> str:
    value = event.get("id")
    return value.strip() if isinstance(value, str) else ""


def event_title(event: Dict[str, Any]) -> str:
    value = event.get("title")
    text = " ".join(str(value).split()) if isinstance(value, str) else ""
    return text or "(제목 없음)"


def event_host_name(event: Dict[str, Any]) -> str:
    host = event.get("host")
    if isinstance(host, dict):
        name = host.get("name")
        if isinstance(name, str):
            return " ".join(name.split())
    if isinstance(host, str):
        return " ".join(host.split())
    return ""


def event_page(event: Dict[str, Any]) -> str:
    page = event.get("page")
    if isinstance(page, str) and re.match(r"^https?://\S+$", page.strip()):
        return page.strip()
    eid = event_id(event)
    return f"https://ddalkak.work/events/{eid}" if eid else ""


def requirement_state(event: Dict[str, Any], key: str) -> Optional[bool]:
    requires = event.get("requires")
    if not isinstance(requires, dict):
        return None
    value = requires.get(key)
    if isinstance(value, bool):
        return value
    return None


def deadline_of(event: Dict[str, Any]) -> Optional[datetime]:
    ends_at = event.get("endsAt")
    if not isinstance(ends_at, str) or len(ends_at.strip()) < 10:
        return None
    try:
        day = date.fromisoformat(ends_at.strip()[:10])
    except ValueError:
        return None
    hour, minute, second = 23, 59, 59
    ends_time = event.get("endsAtTime")
    if isinstance(ends_time, str) and ends_time.strip():
        parts = ends_time.strip().split(":")
        try:
            h = int(parts[0])
            m = int(parts[1]) if len(parts) > 1 else 0
        except (ValueError, IndexError):
            h, m = -1, -1
        if 0 <= h <= 23 and 0 <= m <= 59:
            hour, minute, second = h, m, 0
    return datetime(day.year, day.month, day.day, hour, minute, second, tzinfo=KST)


def is_expired(event: Dict[str, Any], now_kst: datetime) -> bool:
    days_left = event.get("daysLeft")
    if isinstance(days_left, (int, float)) and not isinstance(days_left, bool) and days_left < 0:
        return True
    deadline = deadline_of(event)
    if deadline is not None and deadline < now_kst:
        return True
    return False


def event_matches(event: Dict[str, Any], config: Dict[str, Any], now_kst: datetime) -> bool:
    """필터 조건(마감·5개 requires.*·원클릭·제외 호스트)을 모두 통과하면 True."""
    if config.get("exclude_expired", True) and is_expired(event, now_kst):
        return False
    for cfg_key, req_key, _label in REQUIREMENT_FILTERS:
        if config.get(cfg_key, True) and requirement_state(event, req_key) is not False:
            return False
    if config.get("only_one_click", False) and event.get("oneClick") is not True:
        return False
    excluded_hosts = config.get("exclude_hosts") or []
    if excluded_hosts:
        host = normalize_host(event_host_name(event))
        if host and host in excluded_hosts:
            return False
    return True


def filter_events(events: List[Dict[str, Any]], config: Dict[str, Any],
                  now_kst: datetime) -> List[Dict[str, Any]]:
    return [event for event in events if event_matches(event, config, now_kst)]


def _deadline_sort_key(event: Dict[str, Any]) -> Tuple[float, str, str]:
    deadline = deadline_of(event)
    ts = deadline.timestamp() if deadline is not None else float("inf")
    ends_at = event.get("endsAt")
    ends_at_text = ends_at if isinstance(ends_at, str) else "9999-99-99"
    return (ts, ends_at_text, event_id(event))


def sort_by_deadline(events: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return sorted(events, key=_deadline_sort_key)


def _as_epoch(value: Any) -> Optional[float]:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str) and value.strip():
        text = value.strip()
        try:
            return float(text)
        except ValueError:
            pass
        try:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    return None


def prune_seen_ids(seen: Dict[str, Any], present_ids: set, now_ts: float,
                   ttl_seconds: int) -> List[str]:
    removed: List[str] = []
    for eid in list(seen.keys()):
        if eid in present_ids:
            continue
        ts = _as_epoch(seen.get(eid))
        if ts is None or (now_ts - ts) >= ttl_seconds:
            del seen[eid]
            removed.append(eid)
    return removed


# ---------------------------------------------------------------------------
# 메시지 포맷 (텔레그램 4096자 제한 대응)
# ---------------------------------------------------------------------------

def telegram_len(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def _take_prefix(text: str, limit: int) -> Tuple[str, str]:
    lo, hi = 1, len(text)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if telegram_len(text[:mid]) <= limit:
            lo = mid
        else:
            hi = mid - 1
    return text[:lo], text[lo:]


def truncate_text(text: str, limit: int) -> str:
    text = str(text)
    if telegram_len(text) <= limit:
        return text
    suffix = "…"
    budget = max(1, limit - telegram_len(suffix))
    piece, _ = _take_prefix(text, budget)
    return piece.rstrip() + suffix


def chunk_text(text: str, limit: int = TELEGRAM_MAX_CHARS) -> List[str]:
    text = str(text)
    if telegram_len(text) <= limit:
        return [text]
    chunks: List[str] = []
    current = ""

    def flush() -> None:
        nonlocal current
        if current:
            chunks.append(current)
            current = ""

    for line in text.splitlines(keepends=True):
        while telegram_len(line) > limit:
            piece, rest = _take_prefix(line, limit)
            flush()
            chunks.append(piece)
            line = rest
        if current and telegram_len(current) + telegram_len(line) > limit:
            flush()
        current += line
    flush()
    return chunks or [text]


def _clean_value_text(value: Any, limit: int) -> str:
    if not isinstance(value, str):
        return ""
    text = " ".join(value.split())
    if len(text) > limit:
        text = text[: max(1, limit - 1)].rstrip() + "…"
    return text


def format_deadline(event: Dict[str, Any], now_kst: datetime) -> str:
    deadline = deadline_of(event)
    if deadline is None:
        ends_at = _clean_value_text(event.get("endsAt"), 20)
        base = ends_at or "마감 미상"
        days_left = event.get("daysLeft")
        if isinstance(days_left, int) and not isinstance(days_left, bool):
            if days_left > 0:
                return f"{base} (D-{days_left})"
            if days_left == 0:
                return f"{base} (D-DAY)"
        return base
    has_time = isinstance(event.get("endsAtTime"), str) and bool(event.get("endsAtTime").strip())
    base = deadline.strftime("%Y-%m-%d %H:%M") if has_time else deadline.strftime("%Y-%m-%d")
    days = (deadline.date() - now_kst.date()).days
    dday = f"D-{days}" if days > 0 else ("D-DAY" if days == 0 else "마감")
    return f"{base} ({dday})"


def format_prize_summary(event: Dict[str, Any]) -> str:
    prizes = event.get("prizes")
    items: List[str] = []
    has_per_prize_count = False
    if isinstance(prizes, list):
        for prize in prizes[:4]:
            if isinstance(prize, dict):
                name = _clean_value_text(prize.get("name"), 60)
                winners = prize.get("winners")
                if name and isinstance(winners, int) and not isinstance(winners, bool) and winners > 0:
                    items.append(f"{name} ×{winners}명")
                    has_per_prize_count = True
                elif name:
                    items.append(name)
            elif isinstance(prize, str) and prize.strip():
                items.append(_clean_value_text(prize, 60))
        if len(prizes) > 4:
            items.append(f"외 {len(prizes) - 4}종")
    text = ", ".join(item for item in items if item) or "경품 정보 없음"
    total = event.get("totalWinners")
    if (isinstance(total, int) and not isinstance(total, bool) and total > 0
            and (not has_per_prize_count or len(items) > 1)):
        text += f" (총 {total}명)"
    return _clean_value_text(text, 140)


def format_entry_type(event: Dict[str, Any]) -> str:
    entry = _clean_value_text(event.get("entryType"), 24) or "미상"
    entry_label = ENTRY_TYPE_LABELS.get(entry, entry)
    channel = _clean_value_text(event.get("channel"), 24)
    channel_text = f"{CHANNEL_LABELS.get(channel, channel)}({channel})" if channel else "채널 미상"
    one_click = " · ⚡ 원클릭" if event.get("oneClick") is True else ""
    return f"{entry_label}({entry}) · {channel_text}{one_click}"


def format_requirements(event: Dict[str, Any]) -> str:
    parts: List[str] = []
    for _cfg_key, req_key, label in REQUIREMENT_FILTERS:
        state = requirement_state(event, req_key)
        if state is None:
            parts.append(f"{label} ?")
        elif state:
            parts.append(f"{label} 필요")
        else:
            parts.append(f"{label} 불필요")
    return " · ".join(parts)


def format_eligibility(event: Dict[str, Any]) -> str:
    text = _clean_value_text(event.get("eligibility"), 100)
    return text or "제한 없음(미표기)"


def format_pii_warning(event: Dict[str, Any], *, compact: bool = False) -> str:
    pii = event.get("piiFields")
    fields: List[str] = []
    if isinstance(pii, list):
        for item in pii:
            if isinstance(item, str) and item.strip():
                fields.append(_clean_value_text(item, 30))
    if not fields:
        return "개인정보 입력 항목: 없음"
    shown = ", ".join(fields[:8])
    if len(fields) > 8:
        shown += f" 외 {len(fields) - 8}개"
    shown = _clean_value_text(shown, 140)
    if compact:
        return f"⚠️ 입력: {shown}"
    return f"⚠️ 개인정보 입력 필요: {shown}"


def format_event_alert(event: Dict[str, Any], now_kst: datetime,
                       format_mode: str = "default", redactor: Any = None) -> str:
    """기본(기존) 포맷 또는 compact 2줄 고정 포맷(format_mode)."""
    if normalize_format_mode(format_mode) == FORMAT_MODE_COMPACT:
        return format_event_alert_compact(event, now_kst, redactor=redactor)
    host = _clean_value_text(event_host_name(event), 40) or "주최 미상"
    title = _clean_value_text(event_title(event), 90)
    lines = [
        "🔔 새 딸깍 이벤트",
        f"[{host}] {title}",
        f"• 마감: {format_deadline(event, now_kst)}",
        f"• 경품: {format_prize_summary(event)}",
        f"• 방식: {format_entry_type(event)}",
        f"• 조건: {format_requirements(event)}",
        f"• 대상: {format_eligibility(event)}",
        f"• {format_pii_warning(event)}",
    ]
    est = event.get("estMinutes")
    if isinstance(est, int) and not isinstance(est, bool) and est > 0:
        lines.append(f"• 예상 소요: 약 {est}분")
    if event.get("agentPolicy") == "forbidden":
        lines.append("• ⚠️ 이벤트 페이지에 에이전트 응모 금지 표기(agentPolicy=forbidden)")
    page = event_page(event)
    if page:
        lines.append(page)
    lines.append("※ 알림만 보냅니다 — 응모 폼 제출·개인정보 처리는 하지 않아요.")
    return truncate_text("\n".join(lines), TELEGRAM_MAX_CHARS)


def _clip(value: Any, limit: int) -> str:
    """공백 정리 + 코드포인트 안전 절단(compact 포맷용)."""
    text = " ".join(str(value if value is not None else "").split())
    return truncate_codepoints(text, limit)


def _entry_label_short(event: Dict[str, Any]) -> str:
    raw = _clip(event.get("entryType"), 24) or "미상"
    label = ENTRY_TYPE_LABELS.get(raw, raw)
    if event.get("oneClick") is True:
        label += "⚡"
    return label


def format_requirements_compact(event: Dict[str, Any]) -> str:
    required: List[str] = []
    unknown: List[str] = []
    for _cfg_key, req_key, label in REQUIREMENT_FILTERS:
        state = requirement_state(event, req_key)
        if state is True:
            required.append(label)
        elif state is None:
            unknown.append(label)
    if not required and not unknown:
        return "로그인·인증·캡차·SNS·앱 불필요"
    parts: List[str] = []
    if required:
        parts.append("필요=" + ",".join(required))
    if unknown:
        parts.append("미상=" + ",".join(unknown))
    return " ".join(parts)


def format_pii_compact(event: Dict[str, Any]) -> str:
    pii = event.get("piiFields")
    fields: List[str] = []
    if isinstance(pii, list):
        for item in pii:
            if isinstance(item, str) and item.strip():
                fields.append(_clip(item, 20))
    if not fields:
        return ""
    shown = ",".join(fields[:6])
    if len(fields) > 6:
        shown += f" 외{len(fields) - 6}"
    return _clip(shown, 60)


def format_event_alert_compact(event: Dict[str, Any], now_kst: datetime,
                               redactor: Any = None) -> str:
    """1줄 `[🔔 새 이벤트] 주최자 — 제목` / 2줄 `link | key=value 요약`."""
    host = _clip(event_host_name(event), 40) or "주최 미상"
    title = _clip(event_title(event), 70)
    meta: Dict[str, Any] = {
        "마감": format_deadline(event, now_kst),
        "경품": format_prize_summary(event),
        "방식": _entry_label_short(event),
        "조건": format_requirements_compact(event),
        "대상": _clip(format_eligibility(event), 48),
    }
    pii = format_pii_compact(event)
    if pii:
        meta["입력"] = pii
    est = event.get("estMinutes")
    if isinstance(est, int) and not isinstance(est, bool) and est > 0:
        meta["소요"] = f"{est}분"
    if event.get("agentPolicy") == "forbidden":
        meta["agentPolicy"] = "forbidden"
    text = two_line_alert("🔔 새 이벤트", host, title, event_page(event), meta)
    return mask_secrets(text, redactor=redactor)


def format_digest_item(index: int, event: Dict[str, Any], now_kst: datetime,
                       format_mode: str = "default") -> str:
    if normalize_format_mode(format_mode) == FORMAT_MODE_COMPACT:
        return format_digest_item_compact(index, event, now_kst)
    host = _clean_value_text(event_host_name(event), 40) or "주최 미상"
    title = _clean_value_text(event_title(event), 80)
    lines = [
        f"{index}) [{host}] {title}",
        f"   마감: {format_deadline(event, now_kst)} · {format_entry_type(event)}",
        f"   경품: {format_prize_summary(event)}",
        f"   대상: {format_eligibility(event)}",
        f"   {format_pii_warning(event, compact=True)}",
    ]
    page = event_page(event)
    if page:
        lines.append(f"   {page}")
    return truncate_text("\n".join(lines), 1200)


def format_digest_item_compact(index: int, event: Dict[str, Any], now_kst: datetime) -> str:
    """한 건을 1줄로: `1) [주최] 제목 — 마감 · 경품 · 유형 · 링크` (코드포인트 안전 절단)."""
    host = _clip(event_host_name(event), 14) or "주최미상"
    title = _clip(event_title(event), 34)
    deadline = format_deadline(event, now_kst)
    prize = _clip(format_prize_summary(event), 28)
    entry = _entry_label_short(event)
    page = event_page(event)
    head = f"{index}) [{host}] {title} — {deadline} · {prize} · {entry}"
    line = f"{head} · {page}" if page else head
    return truncate_codepoints(line, 132)


def _entry_type_counts(events: List[Dict[str, Any]]) -> str:
    counts: Dict[str, int] = {}
    order: List[str] = []
    for event in events:
        label = _entry_label_short(event)
        if label not in counts:
            counts[label] = 0
            order.append(label)
        counts[label] += 1
    return " · ".join(f"{label} {counts[label]}" for label in order)


def build_compact_digest_messages(events_sorted: List[Dict[str, Any]], *, total: int,
                                  meta: Optional[Dict[str, Any]], now_kst: datetime,
                                  limit: int = TELEGRAM_MAX_CHARS,
                                  max_events: int = 30, max_items: int = 15,
                                  redactor: Any = None) -> List[str]:
    """compact digest — 텔레그램 1메시지(< 4,096) 이내. 동일 유형 묶음 + 상위 N건 + `… 외 M건`."""
    matched_count = len(events_sorted)
    if max_events and max_events > 0:
        shown = events_sorted[:max_events]
    else:
        shown = list(events_sorted)
    if max_items and max_items > 0:
        shown = shown[:max_items]
    as_of = _clip((meta or {}).get("asOf"), 20) or "-"
    header = f"📋 딸깍 요약 {matched_count}건/전체 {total}건 · {as_of} · 마감임박순"
    if not shown:
        text = header + "\n조건에 맞는 열린 이벤트 없음"
        return [truncate_utf16(mask_secrets(text, redactor=redactor), limit)]
    lines = [header]
    counts = _entry_type_counts(events_sorted)
    if counts:
        lines.append(truncate_utf16("유형: " + counts, 200))
    items: List[str] = []
    reserve = 16  # "… 외 N건" 꼬리 여유
    for i, event in enumerate(shown):
        item = format_digest_item_compact(i + 1, event, now_kst)
        candidate = "\n".join(lines + items + [item])
        if telegram_len(candidate) + reserve > limit:
            break
        items.append(item)
    remaining = matched_count - len(items)
    out_lines = lines + items
    if remaining > 0:
        out_lines.append(f"… 외 {remaining}건")
    text = mask_secrets("\n".join(out_lines), redactor=redactor)
    return [truncate_utf16(text, limit)]


def build_digest_messages(events_sorted: List[Dict[str, Any]], *, total: int,
                          meta: Optional[Dict[str, Any]], now_kst: datetime,
                          limit: int = TELEGRAM_MAX_CHARS,
                          max_events: int = 30,
                          format_mode: str = "default",
                          redactor: Any = None,
                          max_items: int = 15) -> List[str]:
    if normalize_format_mode(format_mode) == FORMAT_MODE_COMPACT:
        return build_compact_digest_messages(
            events_sorted, total=total, meta=meta, now_kst=now_kst,
            limit=limit, max_events=max_events, max_items=max_items, redactor=redactor,
        )
    matched_count = len(events_sorted)
    if max_events and max_events > 0:
        shown = events_sorted[:max_events]
    else:
        shown = list(events_sorted)
    as_of = _clean_value_text((meta or {}).get("asOf"), 20) or "-"
    header = (
        f"📋 딸깍 이벤트 요약 — 조건 충족 {matched_count}건 / 전체 {total}건\n"
        f"기준일 {as_of} · 마감 임박 순"
    )
    if len(shown) < matched_count:
        header += f" · 상위 {len(shown)}건만 표시"
    if not shown:
        return [truncate_text(header + "\n\n조건에 맞는 열린 이벤트가 없어요.", limit)]
    items = [format_digest_item(i + 1, event, now_kst) for i, event in enumerate(shown)]
    cont_header = "📋 딸깍 이벤트 요약 (계속)"
    reserve = 12
    body_limit = max(200, limit - reserve)
    chunks: List[str] = []
    current = header
    for item in items:
        candidate = current + "\n\n" + item
        if telegram_len(candidate) <= body_limit:
            current = candidate
        else:
            if current not in (header, cont_header):
                chunks.append(current)
            current = cont_header + "\n\n" + item
    chunks.append(current)
    if len(chunks) > 1:
        chunks = [f"({i + 1}/{len(chunks)})\n{chunk}" for i, chunk in enumerate(chunks)]
    final: List[str] = []
    for chunk in chunks:
        if telegram_len(chunk) <= limit:
            final.append(chunk)
        else:
            final.extend(chunk_text(chunk, limit))
    return final


def _parse_retry_after(headers: Dict[str, Any]) -> Optional[float]:
    value = headers.get("retry-after")
    if value is None:
        return None
    try:
        seconds = float(str(value).strip())
    except ValueError:
        return None
    if seconds < 0:
        return None
    return min(seconds, 60.0)


def _default_transport(transport: Any) -> Any:
    return transport or UrllibTransport()


def fetch_events(config: Dict[str, Any], transport: Any, *,
                 sleep_fn: Any = time.sleep,
                 log: Any = None,
                 resolver: Any = None) -> Any:
    """공식 events.json 을 SSRF 가드와 함께 GET. 429/5xx/네트워크 오류는 backoff 재시도."""
    log = log or (lambda msg: None)
    url = config["url"]
    allow_hosts = config.get("allow_hosts") or ["ddalkak.work"]
    timeout = float(config.get("request_timeout_seconds", 15))
    max_retries = max(0, int(config.get("max_retries", 2)))
    backoff = float(config.get("backoff_base_seconds", 1.0))
    max_redirects = int(config.get("max_redirects", 3))
    headers = {"Accept": "application/json", "User-Agent": f"s21-worker-ddalkak/{VERSION}"}
    attempts = max_retries + 1
    last_error = "fetch failed"
    for attempt in range(attempts):
        retry_after: Optional[float] = None
        try:
            _final, resp = follow_safe_request(
                url, allow_hosts=allow_hosts, transport=_default_transport(transport),
                method="GET", headers=headers, timeout=timeout,
                max_redirects=max_redirects, resolver=resolver,
            )
        except SSRFBlocked as exc:
            raise FetchError(f"ssrf blocked: {exc}") from None
        except NetworkError as exc:
            last_error = f"network error ({type(exc).__name__})"
        except Exception as exc:
            raise FetchError(f"request failed: {type(exc).__name__}") from None
        else:
            if 200 <= resp.status < 300:
                try:
                    return resp.json()
                except (ValueError, UnicodeDecodeError):
                    raise FetchError("events.json response is not valid JSON") from None
            if resp.status == 429 or 500 <= resp.status <= 599:
                last_error = f"HTTP {resp.status}"
                retry_after = _parse_retry_after(resp.headers)
            else:
                raise FetchError(f"HTTP {resp.status}")
        if attempt < attempts - 1:
            delay = retry_after if retry_after is not None else backoff * (2 ** attempt)
            log(f"[WARN] fetch retry {attempt + 1}/{max_retries} after {delay:.1f}s ({last_error})")
            if delay > 0 and sleep_fn is not None:
                sleep_fn(delay)
    raise FetchError(f"{last_error} (after {attempts} attempt(s))")


class DdalkakWatcherModule(BaseModule):
    metadata = ModuleMetadata(
        name="ddalkak_watcher",
        title="딸깍 경품 이벤트 감시",
        default_interval_seconds=1800,
        enabled_by_default=True,
        description="공식 events.json 에서 마찰 없는 새 경품 이벤트만 골라 알린다.",
    )

    def _to_kst(self) -> datetime:
        return to_kst_now(self.now())

    def check(self, config: Optional[Dict[str, Any]],
              state: Optional[Dict[str, Any]]) -> Tuple[List[Alert], Dict[str, Any]]:
        cfg = load_module_config(self.module_config(config))
        now_kst = self._to_kst()
        now_ts = now_kst.timestamp()
        state = self.copy_state(state)
        seen = state.setdefault("seen_ids", {})
        if not isinstance(seen, dict):
            seen = {}
            state["seen_ids"] = seen

        try:
            payload = fetch_events(cfg, self.transport, log=self.log, resolver=self.resolver)
            events, invalid, _meta = parse_events_payload(payload)
        except (FetchError, ValueError) as exc:
            self.log(f"[ERROR] ddalkak: {exc}")
            state["last_error"] = str(exc)
            state["updated_at"] = now_kst.isoformat(timespec="seconds")
            raise ModuleError(str(exc)) from None

        matched = sort_by_deadline(filter_events(events, cfg, now_kst))
        all_ids = {event_id(event) for event in events}
        candidates = [event for event in matched if event_id(event) not in seen]
        cap = int(cfg.get("max_alerts_per_poll", 10))
        to_alert = candidates[:cap] if cap > 0 else candidates
        if len(candidates) > len(to_alert):
            self.log(f"[WARN] max_alerts_per_poll={cap}: "
                     f"{len(candidates) - len(to_alert)} new event(s) deferred to next poll")

        redactor = make_redactor(self.env)
        alerts = [
            Alert(
                key=f"ddalkak:{event_id(event)}",
                text=format_event_alert(event, now_kst, format_mode=cfg["format_mode"],
                                        redactor=redactor),
                module="ddalkak_watcher",
                meta={"event_id": event_id(event)},
            )
            for event in to_alert
        ]

        removed = prune_seen_ids(seen, all_ids, now_ts,
                                 int(cfg.get("dedupe_ttl_seconds", 86400)))
        if removed:
            self.log(f"[CLEANUP] pruned {len(removed)} stale seen id(s)")
        state["updated_at"] = now_kst.isoformat(timespec="seconds")
        state["last_error"] = None
        state["last_summary"] = {
            "total": len(events), "matched": len(matched), "invalid": invalid,
            "new": len(candidates), "alerts": len(alerts),
        }
        self.log(f"{now_kst.strftime('%Y-%m-%d %H:%M')} KST | ddalkak total={len(events)} "
                 f"matched={len(matched)} new={len(candidates)} alerts={len(alerts)}")
        return alerts, state

    def on_alerts_sent(self, state: Dict[str, Any], alerts: List[Alert]) -> None:
        seen = state.setdefault("seen_ids", {})
        if not isinstance(seen, dict):
            seen = {}
            state["seen_ids"] = seen
        ts = int(self.now())
        for alert in alerts:
            eid = alert.meta.get("event_id")
            if eid:
                seen[str(eid)] = ts

    def digest(self, config: Optional[Dict[str, Any]]) -> List[str]:
        cfg = load_module_config(self.module_config(config))
        now_kst = self._to_kst()
        try:
            payload = fetch_events(cfg, self.transport, log=self.log, resolver=self.resolver)
            events, _invalid, meta = parse_events_payload(payload)
        except (FetchError, ValueError) as exc:
            self.log(f"[ERROR] ddalkak digest: {exc}")
            raise ModuleError(str(exc)) from None
        matched = sort_by_deadline(filter_events(events, cfg, now_kst))
        return build_digest_messages(
            matched, total=len(events), meta=meta, now_kst=now_kst,
            limit=TELEGRAM_MAX_CHARS, max_events=int(cfg.get("digest_max_events", 30)),
            format_mode=cfg["format_mode"], redactor=make_redactor(self.env),
            max_items=int(cfg.get("digest_compact_max_items", 15)),
        )

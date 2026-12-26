#!/usr/bin/env python3
"""modules/gitbap_digest.py — 깃밥(gitbap.com) 오늘의 오픈소스 TOP N 아침 요약 모듈.

- `https://www.gitbap.com/?depth=mild` 를 GET 해서 서버 렌더링 HTML(Next.js SSR)에서
  '오늘의 메인'(`.he-hero-card`) 1건 + '오늘의 반찬'(`.he-side-item`, 번호순) 목록을 파싱한다.
  (2026-12-26 실측 응답 HTML: `.he-hero-title` / `.he-meta-repo` / `.he-meta-stat` /
   `.he-meta-rise` / `.he-side-item` / `.he-side-no` / `.he-side-repo` / `.he-side-one` /
   `.he-side-stars` / `.he-side-rise` / `.he-side-lang` / `<time datetime=...>` 이 그대로 존재.
   브라우저(JS) 실행 없이 HTMLParser(표준 라이브러리)만으로 충분하다.)
- KST 지정 시각(`schedule_time_kst`, 기본 08:00) 이후이고 `last_success_date != 오늘` 일 때만
  하루 1회 실행한다.
- TOP N(`max_items`, 기본 3)을 텔레그램용 짧은 요약 알림 1건으로 만든다 (LLM 0토큰).
- 네트워크 오류·빈 결과 등은 예외 없이 기존 상태를 유지하고 실패 사유만 기록한다.
- 모든 요청은 security.py 의 SSRF 가드(HTTPS·allow_hosts·DNS·리다이렉트 매 홉 검증)를 통과한다.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from typing import Any, Dict, List, Optional, Tuple

from security import NetworkError, SSRFBlocked, follow_safe_request

try:
    from .base import Alert, BaseModule, ModuleConfigError, ModuleMetadata
    from .formatting import collapse_ws, make_redactor, mask_secrets, truncate_codepoints, truncate_utf16
except ImportError:  # pragma: no cover
    from modules.base import Alert, BaseModule, ModuleConfigError, ModuleMetadata
    from modules.formatting import collapse_ws, make_redactor, mask_secrets, truncate_codepoints, truncate_utf16

VERSION = "0.1.0"
KST = timezone(timedelta(hours=9))
TELEGRAM_MAX_CHARS = 4096

DEFAULT_URL = "https://www.gitbap.com/?depth=mild"
DEFAULT_ALLOW_HOSTS = ["www.gitbap.com", "gitbap.com"]
DEFAULT_SCHEDULE_TIME_KST = "08:00"
DEFAULT_MAX_ITEMS = 3

DEFAULTS: Dict[str, Any] = {
    "enabled": False,
    "interval_seconds": 300,
    "url": DEFAULT_URL,
    "allow_hosts": list(DEFAULT_ALLOW_HOSTS),
    "schedule_time_kst": DEFAULT_SCHEDULE_TIME_KST,
    "max_items": DEFAULT_MAX_ITEMS,
    "request_timeout_seconds": 15,
    "max_redirects": 3,
    "max_response_bytes": 2000000,
    "max_one_liner_chars": 90,
}

_SCHEDULE_RE = re.compile(r"^(\d{1,2}):(\d{2})$")
_INT_RE = re.compile(r"[+-]?\d[\d,]*")
_VOID_TAGS = frozenset({
    "area", "base", "br", "col", "embed", "hr", "img", "input",
    "link", "meta", "param", "source", "track", "wbr",
})

# 깃밥 SSR HTML 의 클래스 → 파싱 필드 매핑 (실측 응답 기준).
_FIELD_CLASSES: Dict[str, str] = {
    "he-meta-repo": "full_name",      # 히어로: NVlabs/nanolize
    "he-side-repo": "full_name",      # 반찬: rtk-ai/rtk
    "he-hero-title": "one_liner",     # 히어로 제목(= 한줄 설명)
    "he-side-one": "one_liner",       # 반찬 한줄 설명
    "he-meta-stat": "stars",          # 히어로 별 수 (예: 3,135)
    "he-side-stars": "stars",         # 반찬 별 수
    "he-meta-rise": "weekly_delta",   # 히어로 이번 주 증가 (+1,486)
    "he-side-rise": "weekly_delta",   # 반찬 이번 주 증가
    "he-side-lang": "language",       # 반찬 언어
    "he-side-cat": "category",        # 반찬 카테고리
    "he-badge": "category",           # 히어로 카테고리 배지
    "he-side-no": "rank",             # 반찬 번호 (01..05)
    "he-edition": "edition",          # 제 325호
}


def parse_schedule_time(value: Any) -> Tuple[int, int]:
    """`HH:MM` (KST) 문자열을 (시, 분)으로 검증·변환한다."""
    if not isinstance(value, str):
        raise ModuleConfigError("config value schedule_time_kst must be a HH:MM string")
    match = _SCHEDULE_RE.match(value.strip())
    if not match:
        raise ModuleConfigError("config value schedule_time_kst must be HH:MM")
    hour, minute = int(match.group(1)), int(match.group(2))
    if hour > 23 or minute > 59:
        raise ModuleConfigError("config value schedule_time_kst out of range (00:00..23:59)")
    return hour, minute


def load_module_config(raw: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    cfg: Dict[str, Any] = dict(DEFAULTS)
    if isinstance(raw, dict):
        cfg.update(raw)
    hour, minute = parse_schedule_time(cfg.get("schedule_time_kst"))
    cfg["schedule_time_kst"] = f"{hour:02d}:{minute:02d}"
    cfg["_schedule_minutes"] = hour * 60 + minute

    for key, minimum, maximum in (
        ("interval_seconds", 10, None),
        ("max_items", 1, 20),
        ("max_redirects", 0, 5),
        ("max_response_bytes", 1024, None),
        ("max_one_liner_chars", 10, 500),
    ):
        value = cfg.get(key)
        if isinstance(value, bool) or not isinstance(value, int):
            raise ModuleConfigError(f"config value must be an integer: {key}")
        if value < minimum or (maximum is not None and value > maximum):
            raise ModuleConfigError(f"config value out of range: {key}")

    timeout = cfg.get("request_timeout_seconds")
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or timeout < 1:
        raise ModuleConfigError("config value must be >= 1: request_timeout_seconds")

    url = cfg.get("url")
    if not isinstance(url, str) or not url.strip():
        raise ModuleConfigError("config value url must be a non-empty string")
    cfg["url"] = url.strip()

    allow = cfg.get("allow_hosts")
    if not isinstance(allow, list) or not allow or not all(isinstance(h, str) and h.strip() for h in allow):
        raise ModuleConfigError("config value allow_hosts must be a non-empty list of strings")
    return cfg


# ---------------------------------------------------------------------------
# HTML 파싱 (표준 라이브러리 html.parser)
# ---------------------------------------------------------------------------

def _parse_int(value: Any) -> Optional[int]:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if not isinstance(value, str):
        return None
    match = _INT_RE.search(value)
    if not match:
        return None
    try:
        return int(match.group(0).replace(",", ""))
    except ValueError:
        return None


class _GitbapHTMLParser(HTMLParser):
    """깃밥 홈 SSR HTML 에서 히어로(.he-hero-card)와 반찬(.he-side-item)을 뽑는다."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.items: List[Dict[str, Any]] = []
        self.updated_at: Optional[str] = None

        self._depth = 0
        self._active: Optional[Dict[str, Any]] = None
        self._active_end_depth = 0
        self._active_end_tag = ""
        self._capture: Optional[Dict[str, Any]] = None
        self._meta_row_depth: Optional[int] = None

    # -- 내부 도우미 --------------------------------------------------------
    def _new_item(self, kind: str) -> Dict[str, Any]:
        return {"kind": kind}

    @staticmethod
    def _has_value(item: Dict[str, Any], field: str) -> bool:
        value = item.get(field)
        return isinstance(value, str) and bool(value.strip())

    def _start_capture(self, field: str, tag: str, depth: int) -> None:
        self._capture = {"field": field, "tag": tag, "depth": depth, "parts": []}

    def _finish_capture(self) -> None:
        capture = self._capture
        self._capture = None
        if capture is None or self._active is None:
            return
        text = collapse_ws("".join(capture.get("parts") or []))
        if text:
            self._active[capture["field"]] = text

    def _finish_item(self) -> None:
        item = self._active
        self._active = None
        self._capture = None
        self._meta_row_depth = None
        if not isinstance(item, dict):
            return
        full_name = collapse_ws(item.get("full_name") or "")
        href = str(item.get("href") or "").strip()
        if not full_name and href.startswith("/r/"):
            full_name = href[3:].strip("/")
        if not full_name or "/" not in full_name:
            return
        item["full_name"] = full_name
        item["rank"] = _parse_int(item.get("rank"))
        item["one_liner"] = collapse_ws(item.get("one_liner") or "")
        item["stars"] = _parse_int(item.get("stars"))
        item["weekly_delta"] = _parse_int(item.get("weekly_delta"))
        item["language"] = collapse_ws(item.get("language") or "")
        item["category"] = collapse_ws(item.get("category") or "")
        item["url"] = "https://www.gitbap.com/r/" + full_name
        self.items.append(item)

    # -- HTMLParser 콜백 ----------------------------------------------------
    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        tag = tag.lower()
        if tag in _VOID_TAGS:
            return
        attr_map = {str(k).lower(): (v or "") for k, v in attrs}
        classes = set(attr_map.get("class", "").split())
        self._depth += 1

        if self._active is None:
            if tag == "article" and "he-hero-card" in classes:
                self._active = self._new_item("hero")
                self._active_end_depth = self._depth
                self._active_end_tag = tag
            elif tag == "a" and "he-side-item" in classes:
                self._active = self._new_item("side")
                self._active_end_depth = self._depth
                self._active_end_tag = tag
                href = attr_map.get("href")
                if href.startswith("/r/"):
                    self._active["href"] = href
            if tag == "time" and self.updated_at is None:
                dt = attr_map.get("datetime")
                if dt:
                    self.updated_at = dt.strip()
            return

        # 활성 아이템 내부
        if tag == "a" and self._active.get("href") is None:
            href = attr_map.get("href")
            if href.startswith("/r/"):
                self._active["href"] = href
        if tag == "time" and self.updated_at is None and self._active.get("kind") == "hero":
            dt = attr_map.get("datetime")
            if dt:
                self.updated_at = dt.strip()
        if "he-meta-row" in classes and self._meta_row_depth is None:
            self._meta_row_depth = self._depth

        if self._capture is not None:
            return
        for cls in classes:
            field = _FIELD_CLASSES.get(cls)
            if field and not self._has_value(self._active, field):
                self._start_capture(field, tag, self._depth)
                return
        # 히어로 메타행의 클래스 없는 <span> 첫 번째는 언어 (예: Python).
        if (tag == "span" and not classes and self._meta_row_depth is not None
                and self._active.get("kind") == "hero"
                and not self._has_value(self._active, "language")):
            self._start_capture("language", tag, self._depth)

    def handle_startendtag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        tag = tag.lower()
        if tag in _VOID_TAGS:
            return
        self.handle_starttag(tag, attrs)
        self.handle_endtag(tag)

    def handle_data(self, data: str) -> None:
        if self._capture is not None and data:
            self._capture["parts"].append(data)

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in _VOID_TAGS:
            return
        capture = self._capture
        if capture is not None and capture["depth"] == self._depth and capture["tag"] == tag:
            self._finish_capture()
        if self._meta_row_depth == self._depth:
            self._meta_row_depth = None
        if (self._active is not None and self._active_end_depth == self._depth
                and self._active_end_tag == tag):
            self._finish_item()
        self._depth = max(0, self._depth - 1)


def parse_gitbap_html(html_text: str) -> Dict[str, Any]:
    """깃밥 홈 HTML → {'items': [...], 'updated_at': str|None, 'edition': str|None}.

    순서: 히어로('오늘의 메인') 1건 + 반찬('오늘의 반찬', he-side-no 번호순) 목록.
    같은 리포(full_name)는 처음 1건만 남긴다.
    """
    parser = _GitbapHTMLParser()
    parser.feed(html_text or "")
    parser.close()

    heroes = [i for i in parser.items if i.get("kind") == "hero"]
    sides = [i for i in parser.items if i.get("kind") == "side"]
    sides.sort(key=lambda i: (i.get("rank") if isinstance(i.get("rank"), int) else 999))
    ordered: List[Dict[str, Any]] = []
    seen = set()
    for item in heroes + sides:
        name = item["full_name"]
        if name in seen:
            continue
        seen.add(name)
        ordered.append(item)
    edition = None
    if heroes:
        edition = collapse_ws(heroes[0].get("edition") or "") or None
    return {"items": ordered, "updated_at": parser.updated_at, "edition": edition}


# ---------------------------------------------------------------------------
# 요약 메시지
# ---------------------------------------------------------------------------

def _parse_iso_kst(value: Any) -> Optional[datetime]:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    try:
        return parsed.astimezone(KST)
    except (OverflowError, ValueError):
        return None


def format_digest(items: List[Dict[str, Any]], *, now_kst: datetime,
                  updated_at: Optional[str] = None,
                  max_one_liner_chars: int = 90, max_items: int = 3,
                  redactor: Any = None) -> str:
    """TOP N 리포를 텔레그램용 짧은 요약 1건으로 조립한다."""
    weekday = "월화수목금토일"[now_kst.weekday()]
    lines: List[str] = [f"🍚 오늘의 깃밥 아침 요약 ({now_kst.month}/{now_kst.day} {weekday})"]
    for idx, item in enumerate(items[:max_items], 1):
        name = collapse_ws(item.get("full_name") or "")
        one_liner = collapse_ws(item.get("one_liner") or "")
        if one_liner:
            one_liner = truncate_codepoints(one_liner, max_one_liner_chars)
        lines.append(f"{idx}. {name}" + (f" — {one_liner}" if one_liner else ""))
        parts: List[str] = []
        stars = item.get("stars")
        if isinstance(stars, int):
            parts.append(f"⭐ {stars:,}")
        delta = item.get("weekly_delta")
        if isinstance(delta, int):
            parts.append(f"주간 {delta:+,}")
        language = collapse_ws(item.get("language") or "")
        if language:
            parts.append(language)
        url = item.get("url") or (f"https://www.gitbap.com/r/{name}" if name else "")
        if url:
            parts.append(url)
        if parts:
            lines.append("   " + " · ".join(parts))
    when = _parse_iso_kst(updated_at)
    if when is not None:
        lines.append(f"별 수 기준 {when.month}/{when.day} {when:%H:%M} KST")
    text = "\n".join(lines)
    text = truncate_utf16(text, TELEGRAM_MAX_CHARS)
    if redactor is not None:
        text = mask_secrets(text, redactor=redactor)
    return text


# ---------------------------------------------------------------------------
# 모듈
# ---------------------------------------------------------------------------

class GitbapDigestModule(BaseModule):
    metadata = ModuleMetadata(
        name="gitbap_digest",
        title="깃밥 아침 요약",
        default_interval_seconds=300,
        enabled_by_default=False,
        description="매일 아침 지정 KST 시각 이후 gitbap.com 오늘의 TOP N을 짧은 요약 1건으로 알린다 (LLM 0토큰).",
    )

    def _now_kst(self) -> datetime:
        return datetime.fromtimestamp(self.now(), tz=timezone.utc).astimezone(KST)

    def _record_failure(self, state: Dict[str, Any], error: str, now_kst: datetime,
                        redactor: Any) -> Tuple[List[Alert], Dict[str, Any]]:
        prev = state.get("consecutive_failures")
        failures = prev + 1 if isinstance(prev, int) and not isinstance(prev, bool) else 1
        state["consecutive_failures"] = failures
        state["last_failure_date"] = now_kst.date().isoformat()
        state["last_error"] = mask_secrets(error, redactor=redactor)[:300]
        state["updated_at"] = int(self.now())
        self.log(f"[WARN] gitbap_digest: {state['last_error']}")
        return [], state

    def check(self, config: Optional[Dict[str, Any]],
              state: Optional[Dict[str, Any]]) -> Tuple[List[Alert], Dict[str, Any]]:
        cfg = load_module_config(self.module_config(config))
        state = self.copy_state(state)
        state.setdefault("version", 1)

        now_kst = self._now_kst()
        today = now_kst.date().isoformat()
        now_minutes = now_kst.hour * 60 + now_kst.minute
        if now_minutes < int(cfg["_schedule_minutes"]):
            return [], state
        if state.get("last_success_date") == today:
            return [], state

        redactor = make_redactor(self.env)
        now_ts = int(self.now())
        state["last_attempt_at"] = now_ts

        try:
            _final, resp = follow_safe_request(
                cfg["url"],
                allow_hosts=list(cfg["allow_hosts"]),
                transport=self.transport,
                method="GET",
                headers={"Accept": "text/html,application/xhtml+xml,*/*;q=0.8"},
                timeout=float(cfg["request_timeout_seconds"]),
                max_redirects=int(cfg["max_redirects"]),
                max_bytes=int(cfg["max_response_bytes"]),
                resolver=self.resolver,
            )
            status = int(resp.status)
            if not 200 <= status < 300:
                return self._record_failure(state, f"http_status: {status}", now_kst, redactor)
            parsed = parse_gitbap_html(resp.text())
            items = parsed.get("items") or []
            if not items:
                return self._record_failure(state, "empty_result: no gitbap items parsed",
                                            now_kst, redactor)
        except SSRFBlocked as exc:
            return self._record_failure(state, f"ssrf_blocked: {exc}", now_kst, redactor)
        except NetworkError as exc:
            return self._record_failure(state, f"network_error: {exc}", now_kst, redactor)
        except Exception as exc:  # 파싱 실패 등도 예외를 밖으로 던지지 않는다
            return self._record_failure(state, f"error: {type(exc).__name__}", now_kst, redactor)

        max_items = int(cfg["max_items"])
        top = items[:max_items]
        text = format_digest(
            top, now_kst=now_kst, updated_at=parsed.get("updated_at"),
            max_one_liner_chars=int(cfg["max_one_liner_chars"]), max_items=max_items,
            redactor=redactor,
        )
        alert = Alert(
            key=f"gitbap_digest:{today}",
            text=text,
            module="gitbap_digest",
            meta={"date": today, "items": [item["full_name"] for item in top]},
        )

        state["last_success_date"] = today
        state["last_success_at"] = now_ts
        state["last_error"] = None
        state["consecutive_failures"] = 0
        state["last_items"] = [
            {"full_name": item["full_name"], "stars": item.get("stars"), "url": item["url"]}
            for item in top
        ]
        state["last_summary"] = {"date": today, "items": len(top), "alerts": 1}
        state["updated_at"] = now_ts
        self.log(f"[GITBAP] digest date={today} items={len(top)} alerts=1")
        return [alert], state

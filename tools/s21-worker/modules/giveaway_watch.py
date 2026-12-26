#!/usr/bin/env python3
"""modules/giveaway_watch.py — 정기 경품·이벤트 4곳 통합 감시 모듈 (기본 비활성 · 읽기 전용).

대상 4곳 (2026-12-27 실측, 모두 로그인 없이 200):
1. today_radar    https://today-radar.github.io/
   HTML 안 인라인 스크립트 `const EVENTS = [ { id, title, dday, url, ... } ]` (JS 객체 배열).
2. daily_ssalmeok https://recon987.github.io/daily-ssalmeok/data/events.json
   페이지가 assets/app.js 로 불러오는 JSON (`events[]` = 진행 중, `expired[]` = 제외).
3. utilpick       https://utilpick.com/api/events
   `/events` 페이지가 링크하는 JSON (`events[]` 에 slug·title·url·deadline_kst 포함, `ended[]` = 제외).
4. silsuryung     https://silsuryung.com/events
   서버 렌더링 HTML `ul.event-list > li` 정적 목록 (h3 제목 · time[datetime] 마감 · a[href] 링크).

원칙:
- 허용 호스트 화이트리스트(ALLOWED_HOSTS) 외 호스트는 설정·리다이렉트 모두 차단한다.
  `triedit.kr` 은 크롤링 금지 대상이라 화이트리스트에 없으며 설정으로도 넣을 수 없다.
- 소스별 독립 파서: 한 곳이 403/500/구조 변경으로 실패해도 나머지 3곳은 정상 처리한다.
  (4곳 모두 실패할 때만 ModuleError.)
- 응답 크기 상한(기본 2MB)·timeout·리다이렉트 매 홉 검증은 security.follow_safe_request 를 쓴다.
- `state.seen_ids` 는 소스별 ID 목록(소스당 최대 400개). 첫 실행(소스별 기준선)은 현재 ID 저장만 하고
  알림 0건, 이후 새 항목만 텔레그램 요약 1건(신규 항목당 2줄, 최대 10건, 나머지는 `… 외 N건`).
- 새 ID 는 텔레그램 발송이 성공한 뒤 `on_alerts_sent` 에서만 `seen_ids` 에 넣는다(실패 시 재시도).
- LLM 호출 없음. 응모·개인정보 입력 없음(알림만).
"""

from __future__ import annotations

import hashlib
import html as html_lib
import json
import re
from collections import Counter
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple
from urllib.parse import urlsplit

from security import NetworkError, SSRFBlocked, follow_safe_request

try:
    from .base import Alert, BaseModule, ModuleConfigError, ModuleError, ModuleMetadata
    from .formatting import make_redactor, mask_secrets, truncate_utf16
except ImportError:  # pragma: no cover
    from modules.base import Alert, BaseModule, ModuleConfigError, ModuleError, ModuleMetadata
    from modules.formatting import make_redactor, mask_secrets, truncate_utf16

VERSION = "0.1.0"
KST = timezone(timedelta(hours=9))

# 허용 호스트 화이트리스트 — 설정으로도 확장할 수 없다 (triedit.kr 등 허용 외 호스트 엄격 차단).
ALLOW_HOSTS: Tuple[str, ...] = (
    "today-radar.github.io",
    "recon987.github.io",
    "utilpick.com",
    "silsuryung.com",
)
ALLOWED_HOSTS = frozenset(ALLOW_HOSTS)

SOURCE_ORDER: Tuple[str, ...] = ("today_radar", "daily_ssalmeok", "utilpick", "silsuryung")
DEFAULT_SOURCES: Dict[str, Dict[str, str]] = {
    "today_radar": {"label": "오늘의 공짜 레이더", "url": "https://today-radar.github.io/"},
    "daily_ssalmeok": {
        "label": "매일 쌀먹",
        "url": "https://recon987.github.io/daily-ssalmeok/data/events.json",
    },
    "utilpick": {"label": "유틸픽", "url": "https://utilpick.com/api/events"},
    "silsuryung": {"label": "머니디데이", "url": "https://silsuryung.com/events"},
}

MIN_INTERVAL_SECONDS = 10800          # 3시간 하한
MAX_RESPONSE_BYTES = 2_000_000        # 2MB 상한
SEEN_IDS_LIMIT = 400                  # 소스당 seen_ids 상한
DEFAULT_MAX_ALERTS = 10
TELEGRAM_MAX_CHARS = 4096

DEFAULTS: Dict[str, Any] = {
    "enabled": False,
    "interval_seconds": MIN_INTERVAL_SECONDS,
    "request_timeout_seconds": 15,
    "max_redirects": 3,
    "max_response_bytes": MAX_RESPONSE_BYTES,
    "max_alerts_per_poll": DEFAULT_MAX_ALERTS,
    "allow_hosts": list(ALLOW_HOSTS),
    "sources": {key: dict(spec) for key, spec in DEFAULT_SOURCES.items()},
}


class FetchError(ModuleError):
    """소스 1곳의 요청·해석 실패."""


def _clean_text(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    return " ".join(value.split())


def _clean_url(value: Any) -> str:
    text = _clean_text(value)
    if not text:
        return ""
    try:
        parts = urlsplit(text)
    except ValueError:
        return ""
    if parts.scheme.lower() not in ("http", "https") or not parts.netloc:
        return ""
    return text


def _clean_deadline(value: Any) -> str:
    """`D-2` · `2026-12-31` · `2026-12-27 23:00` · `2026-12-27T23:00:00+09:00` → 표시용 짧은 문자열."""
    text = _clean_text(value)
    if not text:
        return ""
    match = re.match(r"^(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2})", text)
    if match:
        return f"{match.group(1)} {match.group(2)}"
    return text[:40]


def _stable_id(source_key: str, *parts: str) -> str:
    raw = "\n".join([source_key, *parts])
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


def _dedupe_items(items: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    seen = set()
    for item in items:
        ident = item.get("id")
        if not ident or ident in seen:
            continue
        seen.add(ident)
        out.append(item)
    return out


def _validate_source_url(url: Any, source_key: str, allow_hosts: Sequence[str]) -> str:
    if not isinstance(url, str) or not url.strip():
        raise ModuleConfigError(f"source url must be a non-empty string: {source_key}")
    text = url.strip()
    try:
        parts = urlsplit(text)
    except ValueError:
        raise ModuleConfigError(f"source url is invalid: {source_key}") from None
    if parts.scheme.lower() != "https":
        raise ModuleConfigError(f"source url must be https: {source_key}")
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise ModuleConfigError(f"source url must not contain userinfo: {source_key}")
    host = (parts.hostname or "").strip().lower().rstrip(".")
    if not host or host not in ALLOWED_HOSTS:
        raise ModuleConfigError(f"source host is not allowed: {host or '(none)'}")
    try:
        port = parts.port
    except ValueError:
        raise ModuleConfigError(f"source url has an invalid port: {source_key}") from None
    if port is not None and port != 443:
        raise ModuleConfigError(f"source url must use the default https port: {source_key}")
    if host not in allow_hosts:
        raise ModuleConfigError(f"source host is not in allow_hosts: {host}")
    return text


def load_module_config(raw: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    cfg: Dict[str, Any] = dict(DEFAULTS)
    cfg["allow_hosts"] = list(DEFAULTS["allow_hosts"])
    cfg["sources"] = {key: dict(spec) for key, spec in DEFAULTS["sources"].items()}
    if isinstance(raw, dict):
        cfg.update(raw)

    if not isinstance(cfg.get("enabled"), bool):
        raise ModuleConfigError("config value must be true/false: enabled")

    enabled_sources: Optional[Dict[str, Any]] = None
    if isinstance(raw, dict) and isinstance(raw.get("sources"), dict):
        enabled_sources = raw["sources"]

    allow = cfg.get("allow_hosts")
    if (not isinstance(allow, list) or not allow
            or not all(isinstance(host, str) and host.strip() for host in allow)):
        raise ModuleConfigError("config value allow_hosts must be a non-empty list of strings")
    normalized_allow: List[str] = []
    for host in allow:
        norm = host.strip().lower().rstrip(".")
        if norm not in ALLOWED_HOSTS:
            raise ModuleConfigError(f"host is not allowed: {norm or host!r}")
        if norm not in normalized_allow:
            normalized_allow.append(norm)
    cfg["allow_hosts"] = normalized_allow

    # interval_seconds 는 3시간(10800초) 하한으로 클램프한다.
    interval = cfg.get("interval_seconds")
    if isinstance(interval, bool) or not isinstance(interval, int):
        raise ModuleConfigError("config value must be an integer: interval_seconds")
    cfg["interval_seconds"] = max(interval, MIN_INTERVAL_SECONDS)

    timeout = cfg.get("request_timeout_seconds")
    if (isinstance(timeout, bool) or not isinstance(timeout, (int, float))
            or not (1 <= float(timeout) <= 120)):
        raise ModuleConfigError("config value must be a number 1..120: request_timeout_seconds")

    for key, minimum, maximum in (
        ("max_redirects", 0, 5),
        ("max_response_bytes", 1024, MAX_RESPONSE_BYTES),
        ("max_alerts_per_poll", 0, 50),
    ):
        value = cfg.get(key)
        if isinstance(value, bool) or not isinstance(value, int):
            raise ModuleConfigError(f"config value must be an integer: {key}")
        if value < minimum or value > maximum:
            raise ModuleConfigError(f"config value out of range ({minimum}..{maximum}): {key}")

    sources: Dict[str, Dict[str, str]] = {}
    if enabled_sources is not None:
        unknown = [key for key in enabled_sources if key not in DEFAULT_SOURCES]
        if unknown:
            raise ModuleConfigError(f"unknown source: {unknown[0]}")
        for key, override in enabled_sources.items():
            if not isinstance(override, dict):
                raise ModuleConfigError(f"config value sources.{key} must be an object")
            merged = dict(DEFAULT_SOURCES[key])
            for field in ("url", "label"):
                if field in override:
                    merged[field] = override[field]
            if "label" in override and (not isinstance(merged["label"], str)
                                        or not merged["label"].strip()):
                raise ModuleConfigError(f"config value sources.{key}.label must be a non-empty string")
            merged["label"] = merged["label"].strip()
            merged["url"] = _validate_source_url(merged["url"], key, normalized_allow)
            sources[key] = merged
    for key in SOURCE_ORDER:
        if key not in sources:
            spec = dict(DEFAULT_SOURCES[key])
            spec["url"] = _validate_source_url(spec["url"], key, normalized_allow)
            sources[key] = spec
    cfg["sources"] = sources
    return cfg


# ---------------------------------------------------------------------------
# 소스별 파서 (2026-12-27 실제 응답 구조로 검증)
# ---------------------------------------------------------------------------

def _js_unescape(text: str) -> str:
    def repl(match: "re.Match[str]") -> str:
        token = match.group(1)
        if token.startswith("u") and len(token) == 5:
            try:
                return chr(int(token[1:], 16))
            except ValueError:
                return token
        return {"n": "\n", "r": "\r", "t": "\t", '"': '"', "'": "'",
                "\\": "\\", "/": "/", "b": "\b", "f": "\f"}.get(token, token)
    return re.sub(r"\\(u[0-9a-fA-F]{4}|.)", repl, text)


_JS_FIELD_RE = re.compile(r'([A-Za-z_][A-Za-z0-9_]*)\s*:\s*"((?:[^"\\]|\\.)*)"')


def _find_matching(text: str, start: int, opener: str, closer: str) -> Optional[int]:
    """`start` 위치의 opener 에 대응하는 closer 인덱스 (JS 문자열 안은 건너뛴다)."""
    depth = 0
    quote: Optional[str] = None
    i = start
    while i < len(text):
        ch = text[i]
        if quote is not None:
            if ch == "\\":
                i += 2
                continue
            if ch == quote:
                quote = None
        elif ch in ('"', "'", "`"):
            quote = ch
        elif ch == opener:
            depth += 1
        elif ch == closer:
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return None


def _iter_js_objects(body: str) -> Iterable[str]:
    i = 0
    n = len(body)
    while i < n:
        if body[i] != "{":
            i += 1
            continue
        end = _find_matching(body, i, "{", "}")
        if end is None:
            return
        yield body[i:end + 1]
        i = end + 1


def parse_today_radar(text: str) -> List[Dict[str, Any]]:
    """오늘의 공짜 레이더 — HTML 안 `const EVENTS = [ ... ]` JS 객체 배열."""
    match = re.search(r"const\s+EVENTS\s*=\s*\[", text or "")
    if not match:
        raise ValueError("EVENTS array not found")
    arr_start = match.end() - 1
    arr_end = _find_matching(text, arr_start, "[", "]")
    if arr_end is None:
        raise ValueError("EVENTS array is not closed")
    body = text[arr_start + 1:arr_end]
    items: List[Dict[str, Any]] = []
    for block in _iter_js_objects(body):
        fields = {k: _js_unescape(v) for k, v in _JS_FIELD_RE.findall(block)}
        ident = _clean_text(fields.get("id"))
        title = _clean_text(html_lib.unescape(fields.get("title", "")))
        if not ident or not title:
            continue
        url = _clean_url(html_lib.unescape(fields.get("url", "")))
        deadline = _clean_deadline(html_lib.unescape(fields.get("dday", "")))
        items.append({"id": ident, "title": title, "url": url, "deadline": deadline})
    return _dedupe_items(items)


def parse_daily_ssalmeok(text: str) -> List[Dict[str, Any]]:
    """매일 쌀먹 — data/events.json (`events[]` 만, `expired[]` 제외)."""
    try:
        payload = json.loads(text)
    except (ValueError, TypeError):
        raise ValueError("events.json is not valid JSON") from None
    if not isinstance(payload, dict):
        raise ValueError("events.json must be a JSON object")
    events = payload.get("events")
    if not isinstance(events, list):
        raise ValueError("events.json has no 'events' list")
    items: List[Dict[str, Any]] = []
    for raw in events:
        if not isinstance(raw, dict):
            continue
        title = _clean_text(raw.get("name") or raw.get("title"))
        url = _clean_url(raw.get("url"))
        if not title:
            continue
        ident = _stable_id("daily_ssalmeok", url or title)
        items.append({
            "id": ident,
            "title": title,
            "url": url,
            "deadline": _clean_deadline(raw.get("deadline")),
        })
    return _dedupe_items(items)


def parse_utilpick(text: str) -> List[Dict[str, Any]]:
    """유틸픽 — /api/events JSON (`events[]` 중 expired 제외, `ended[]` 무시)."""
    try:
        payload = json.loads(text)
    except (ValueError, TypeError):
        raise ValueError("utilpick response is not valid JSON") from None
    if not isinstance(payload, dict):
        raise ValueError("utilpick response must be a JSON object")
    events = payload.get("events")
    if not isinstance(events, list):
        raise ValueError("utilpick response has no 'events' list")
    items: List[Dict[str, Any]] = []
    for raw in events:
        if not isinstance(raw, dict) or raw.get("expired") is True:
            continue
        title = _clean_text(raw.get("title"))
        url = _clean_url(raw.get("url"))
        if not title:
            continue
        slug = _clean_text(raw.get("slug"))
        ident = slug or _stable_id("utilpick", url or title)
        deadline = _clean_deadline(raw.get("deadline_kst") or raw.get("deadline_at"))
        items.append({"id": ident, "title": title, "url": url, "deadline": deadline})
    return _dedupe_items(items)


_UL_EVENT_LIST_RE = re.compile(
    r"<ul\b[^>]*class\s*=\s*[\"'][^\"']*\bevent-list\b[^\"']*[\"'][^>]*>", re.I)
_LI_RE = re.compile(r"<li\b[^>]*>(.*?)</li>", re.S | re.I)
_H3_RE = re.compile(r"<h3\b[^>]*>(.*?)</h3>", re.S | re.I)
_TIME_RE = re.compile(r"<time\b[^>]*datetime\s*=\s*[\"']([^\"']+)[\"']", re.I)
_HREF_RE = re.compile(r"<a\b[^>]*href\s*=\s*[\"']([^\"']+)[\"']", re.I)
_TAG_RE = re.compile(r"<[^>]+>")


def _html_text(fragment: str) -> str:
    return _clean_text(html_lib.unescape(_TAG_RE.sub(" ", fragment or "")))


def parse_silsuryung(text: str) -> List[Dict[str, Any]]:
    """머니디데이 — /events 서버 렌더링 HTML `ul.event-list > li` 정적 목록."""
    source = text or ""
    match = _UL_EVENT_LIST_RE.search(source)
    if not match:
        raise ValueError("event-list not found")
    end = source.lower().find("</ul>", match.end())
    if end < 0:
        raise ValueError("event-list is not closed")
    segment = source[match.end():end]
    items: List[Dict[str, Any]] = []
    for li in _LI_RE.finditer(segment):
        block = li.group(1)
        title_match = _H3_RE.search(block)
        if not title_match:
            continue
        title = _html_text(title_match.group(1))
        if not title:
            continue
        deadline_match = _TIME_RE.search(block)
        deadline = _clean_deadline(html_lib.unescape(deadline_match.group(1))) if deadline_match else ""
        url = ""
        for href_match in _HREF_RE.finditer(block):
            candidate = _clean_url(html_lib.unescape(href_match.group(1)))
            if candidate:
                url = candidate
                break
        ident = _stable_id("silsuryung", url or title)
        items.append({"id": ident, "title": title, "url": url, "deadline": deadline})
    return _dedupe_items(items)


PARSERS: Dict[str, Callable[[str], List[Dict[str, Any]]]] = {
    "today_radar": parse_today_radar,
    "daily_ssalmeok": parse_daily_ssalmeok,
    "utilpick": parse_utilpick,
    "silsuryung": parse_silsuryung,
}


# ---------------------------------------------------------------------------
# 가져오기 (SSRF 가드 · 허용 호스트 · 크기 상한 · timeout)
# ---------------------------------------------------------------------------

def fetch_source_text(url: str, cfg: Dict[str, Any], *, transport: Any = None,
                      resolver: Any = None,
                      fetcher: Optional[Callable[[str, Dict[str, Any]], Any]] = None,
                      source_key: str = "") -> str:
    if fetcher is not None:
        try:
            raw = fetcher(url, cfg)
        except FetchError:
            raise
        except Exception as exc:
            raise FetchError(f"fetcher failed ({type(exc).__name__})") from None
        text = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else raw
        if not isinstance(text, str):
            raise FetchError("fetcher must return str or bytes")
        if len(text.encode("utf-8")) > int(cfg["max_response_bytes"]):
            raise FetchError("response larger than allowed")
        return text

    headers = {
        "Accept": "text/html,application/json;q=0.9,*/*;q=0.5",
        "User-Agent": f"s21-worker-giveaway-watch/{VERSION} (read-only; low-rate)",
    }
    try:
        _final, resp = follow_safe_request(
            url, allow_hosts=cfg["allow_hosts"], transport=transport,
            method="GET", headers=headers,
            timeout=float(cfg["request_timeout_seconds"]),
            max_redirects=int(cfg["max_redirects"]),
            resolver=resolver, max_bytes=int(cfg["max_response_bytes"]),
        )
    except SSRFBlocked as exc:
        raise FetchError(f"ssrf blocked: {exc}") from None
    except NetworkError as exc:
        raise FetchError(f"network error ({exc})") from None
    except Exception as exc:
        raise FetchError(f"request failed: {type(exc).__name__}") from None
    status = int(resp.status)
    if not (200 <= status < 300):
        raise FetchError(f"HTTP {status}")
    return resp.text()


# ---------------------------------------------------------------------------
# 텔레그램 요약 포맷 (신규 항목당 2줄 · 최대 10건 · 나머지 `… 외 N건`)
# ---------------------------------------------------------------------------

def _truncate(text: str, limit: int) -> str:
    text = _clean_text(text)
    if len(text) <= limit:
        return text
    return text[: max(1, limit - 1)].rstrip() + "…"


def format_new_items_alert(shown: List[Dict[str, Any]], *, total_new: int,
                           counts: Optional[Counter] = None,
                           labels: Optional[Dict[str, str]] = None,
                           redactor: Any = None, limit: int = TELEGRAM_MAX_CHARS) -> str:
    """새 경품·이벤트 요약 1건. 항목마다 2줄(제목 / 마감·링크), 최대 10건 + `… 외 N건`."""
    labels = labels or {}
    if counts is None:
        counts = Counter(str(item.get("source_key") or "") for item in shown)
    order = [key for key in SOURCE_ORDER if counts.get(key)] + [
        key for key in counts if key and key not in SOURCE_ORDER]
    parts = [f"{labels.get(key) or DEFAULT_SOURCES.get(key, {}).get('label') or key} {counts[key]}"
             for key in order]
    header = f"🎁 새 경품·이벤트 {total_new}건"
    if parts:
        header += f" ({' · '.join(parts)})"
    lines = [header]
    for index, item in enumerate(shown, 1):
        label = item.get("source_label") or labels.get(item.get("source_key")) or item.get("source_key") or "출처"
        title = _truncate(str(item.get("title") or "(제목 없음)"), 90)
        lines.append(f"{index}) [{label}] {title}")
        tail: List[str] = []
        deadline = _clean_deadline(item.get("deadline"))
        if deadline:
            tail.append(f"마감 {deadline}")
        url = _clean_url(item.get("url"))
        if url:
            tail.append(_truncate(url, 200))
        if tail:
            lines.append(" · ".join(tail))
    remaining = int(total_new) - len(shown)
    if remaining > 0:
        lines.append(f"… 외 {remaining}건")
    text = mask_secrets("\n".join(lines), redactor=redactor)
    return truncate_utf16(text, limit)


def _sanitize_seen_map(raw: Any) -> Dict[str, List[str]]:
    out: Dict[str, List[str]] = {}
    if not isinstance(raw, dict):
        return out
    for key, values in raw.items():
        if key not in DEFAULT_SOURCES or not isinstance(values, list):
            continue
        cleaned: List[str] = []
        seen = set()
        for value in values:
            if isinstance(value, str) and value and value not in seen:
                seen.add(value)
                cleaned.append(value)
        out[key] = cleaned[:SEEN_IDS_LIMIT]
    return out


class GiveawayWatchModule(BaseModule):
    metadata = ModuleMetadata(
        name="giveaway_watch",
        title="정기 경품·이벤트 4곳 통합 감시",
        default_interval_seconds=MIN_INTERVAL_SECONDS,
        enabled_by_default=False,
        description="오늘의 공짜 레이더·매일 쌀먹·유틸픽·머니디데이의 새 경품 이벤트를 모아 알린다"
                    " (기본 비활성 · 3시간 하한 · 허용 4개 호스트만).",
    )

    def __init__(self, env: Optional[Dict[str, Any]] = None, *,
                 transport: Any = None,
                 now_fn: Optional[Callable[[], float]] = None,
                 log: Optional[Callable[[str], None]] = None,
                 resolver: Optional[Callable[[str, int], List[str]]] = None,
                 fetcher: Optional[Callable[[str, Dict[str, Any]], Any]] = None) -> None:
        super().__init__(env, transport=transport, now_fn=now_fn, log=log, resolver=resolver)
        self.fetcher = fetcher

    def interval_seconds(self, config: Optional[Dict[str, Any]],
                         override: Optional[int] = None) -> int:
        """3시간(10800초) 하한은 `interval_overrides` 로도 낮출 수 없다."""
        base = super().interval_seconds(config, override)
        return max(int(base), MIN_INTERVAL_SECONDS)

    def check(self, config: Optional[Dict[str, Any]],
              state: Optional[Dict[str, Any]]) -> Tuple[List[Alert], Dict[str, Any]]:
        cfg = load_module_config(self.module_config(config))
        state = self.copy_state(state)
        seen_map = _sanitize_seen_map(state.get("seen_ids"))
        initialized: List[str] = []
        raw_init = state.get("initialized")
        if isinstance(raw_init, list):
            for key in raw_init:
                if isinstance(key, str) and key in DEFAULT_SOURCES and key not in initialized:
                    initialized.append(key)
        # 이전 상태가 seen_ids 만 들고 있으면(손으로 넣은 상태 등) 비어 있지 않은 소스는 기준선 완료로 본다.
        for key, ids in seen_map.items():
            if ids and key not in initialized:
                initialized.append(key)

        now = self.now()
        labels = {key: spec.get("label", DEFAULT_SOURCES[key]["label"])
                  for key, spec in cfg["sources"].items()}
        per_source: Dict[str, Dict[str, Any]] = {}
        errors: Dict[str, str] = {}
        new_items: List[Dict[str, Any]] = []

        for key in SOURCE_ORDER:
            spec = cfg["sources"].get(key)
            if not spec:
                continue
            url = spec["url"]
            try:
                text = fetch_source_text(
                    url, cfg, transport=self.transport, resolver=self.resolver,
                    fetcher=self.fetcher, source_key=key,
                )
                items = PARSERS[key](text)
                if not items:
                    raise ValueError("no events parsed (layout changed?)")
            except (FetchError, ValueError) as exc:
                errors[key] = str(exc)
                per_source[key] = {"ok": False, "error": str(exc)}
                self.log(f"[ERROR] giveaway_watch:{key}: {exc}")
                continue

            present_ids = [item["id"] for item in items]
            prev = seen_map.get(key) or []
            baseline = (key not in initialized) and not prev
            if baseline:
                seen_map[key] = present_ids[:SEEN_IDS_LIMIT]
                if key not in initialized:
                    initialized.append(key)
                per_source[key] = {"ok": True, "events": len(items), "new": 0, "baseline": True}
                self.log(f"[GIVEAWAY_WATCH] {key} baseline {len(items)} event(s) — alerts=0")
                continue

            if key not in initialized:
                initialized.append(key)
            present_set = set(present_ids)
            # 사이트에서 사라진 ID(마감·삭제)는 먼저 정리하고, 새 항목만 골라낸다.
            kept = [ident for ident in prev if ident in present_set][:SEEN_IDS_LIMIT]
            seen_map[key] = kept
            seen_set = set(kept)
            fresh = [item for item in items if item["id"] not in seen_set]
            for item in fresh:
                new_items.append({
                    "id": item["id"],
                    "title": item["title"],
                    "url": item.get("url", ""),
                    "deadline": item.get("deadline", ""),
                    "source_key": key,
                    "source_label": labels.get(key) or DEFAULT_SOURCES[key]["label"],
                })
            per_source[key] = {"ok": True, "events": len(items), "new": len(fresh), "baseline": False}
            self.log(f"[GIVEAWAY_WATCH] {key} events={len(items)} new={len(fresh)}")

        configured = [key for key in SOURCE_ORDER if cfg["sources"].get(key)]
        if configured and len(errors) == len(configured):
            raise ModuleError("all sources failed: " + "; ".join(
                f"{key}={errors[key]}" for key in configured))

        cap = int(cfg.get("max_alerts_per_poll", DEFAULT_MAX_ALERTS))
        total_new = len(new_items)
        alerts: List[Alert] = []
        if new_items:
            shown = new_items[:cap] if cap > 0 else list(new_items)
            counts = Counter(str(item.get("source_key") or "") for item in new_items)
            text = format_new_items_alert(shown, total_new=total_new, counts=counts,
                                          labels=labels, redactor=make_redactor(self.env))
            new_ids: Dict[str, List[str]] = {}
            for item in new_items:
                new_ids.setdefault(item["source_key"], []).append(item["id"])
            seed = "|".join(f"{key}:{ident}" for key in SOURCE_ORDER
                            for ident in new_ids.get(key, []))
            alert_key = "giveaway_watch:" + hashlib.sha1(seed.encode("utf-8")).hexdigest()[:16]
            alerts.append(Alert(
                key=alert_key, text=text, module="giveaway_watch",
                meta={"new_ids": new_ids, "new": total_new},
            ))

        state["seen_ids"] = {key: seen_map[key] for key in SOURCE_ORDER if seen_map.get(key)}
        state["initialized"] = [key for key in SOURCE_ORDER if key in initialized]
        state["last_summary"] = {
            "sources": per_source,
            "new": total_new,
            "alerts": len(alerts),
        }
        state["last_error"] = "; ".join(f"{key}: {errors[key]}" for key in configured if key in errors) or None
        state["updated_at"] = datetime.fromtimestamp(now, tz=KST).isoformat(timespec="seconds")
        return alerts, state

    def on_alerts_sent(self, state: Dict[str, Any], alerts: List[Alert]) -> None:
        """발송 성공한 요약의 신규 ID(10건 + `외 N건` 포함)를 소스별 `seen_ids` 에 추가."""
        seen_map = _sanitize_seen_map(state.get("seen_ids"))
        for alert in alerts or []:
            new_ids = (getattr(alert, "meta", None) or {}).get("new_ids")
            if not isinstance(new_ids, dict):
                continue
            for key, ids in new_ids.items():
                if key not in DEFAULT_SOURCES or not isinstance(ids, list):
                    continue
                current = list(seen_map.get(key) or [])
                existing = set(current)
                for ident in ids:
                    if isinstance(ident, str) and ident and ident not in existing:
                        current.append(ident)
                        existing.add(ident)
                if len(current) > SEEN_IDS_LIMIT:
                    current = current[-SEEN_IDS_LIMIT:]
                seen_map[key] = current
        state["seen_ids"] = seen_map


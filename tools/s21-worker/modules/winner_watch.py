#!/usr/bin/env python3
"""modules/winner_watch.py — 경품 당첨 발표 페이지 자동 감시 모듈 (표준 라이브러리만, 기본 비활성).

설정된 `targets`(이름·공지 목록 URL·키워드·allow_hosts)를 순회하며 공지 목록 HTML 의
링크 제목에서 키워드(기본 "당첨", "발표", "선정")가 매칭되는 항목을 감지한다.
- 이미 알린 발표 글은 state 의 `seen_keys`(키 → 마지막 관측 시각)에 저장해 중복 알림을 막는다.
  `seen_ttl_seconds`·`seen_max_entries` 로 TTL/상한을 관리한다(formatting.prune_cache).
- 같은 페이지에 남아 있는 동안에는 관측 시각을 갱신하고, 목록에서 사라진 뒤 TTL 이 지나면 정리된다.
- 첫 성공 관측은 기본적으로 기준선만 기록한다(`notify_on_initial: false`). true 면 첫 관측부터 알린다.
- HTTP 오류·타임아웃·SSRF 차단 시 그 타깃만 기록하고 다음 타깃을 계속 점검한다(fail-safe).
  실패한 타깃의 기존 `seen_keys` 는 그대로 보존한다.
- 모든 요청은 security.py 의 SSRF 가드(HTTPS·allow_hosts·DNS·리다이렉트 매 홉 검증)를 따른다.
"""

from __future__ import annotations

import copy
import hashlib
from html.parser import HTMLParser
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple
from urllib import parse as urlparse

from security import (
    NetworkError, SSRFBlocked, SecurityError, follow_safe_request, validate_public_url,
)

try:
    from .base import Alert, BaseModule, ModuleConfigError, ModuleMetadata
    from .formatting import (
        collapse_ws, make_redactor, mask_secrets, normalize_format_mode,
        prune_cache, truncate_codepoints, two_line_alert,
    )
except ImportError:  # pragma: no cover
    from modules.base import Alert, BaseModule, ModuleConfigError, ModuleMetadata
    from modules.formatting import (
        collapse_ws, make_redactor, mask_secrets, normalize_format_mode,
        prune_cache, truncate_codepoints, two_line_alert,
    )

VERSION = "0.1.0"

DEFAULT_KEYWORDS: Tuple[str, ...] = ("당첨", "발표", "선정")
DEFAULT_MAX_ALERTS_PER_POLL = 10
DEFAULT_SEEN_TTL_SECONDS = 60 * 24 * 3600
DEFAULT_SEEN_MAX_ENTRIES = 2000
MIN_INTERVAL_SECONDS = 10

DEFAULTS: Dict[str, Any] = {
    "enabled": False,
    "interval_seconds": 600,
    "format_mode": "compact",
    "targets": [],
    "keywords": list(DEFAULT_KEYWORDS),
    "allow_hosts": [],
    "timeout_seconds": 15,
    "max_redirects": 3,
    "max_response_bytes": 2_000_000,
    "max_alerts_per_poll": DEFAULT_MAX_ALERTS_PER_POLL,
    "seen_ttl_seconds": DEFAULT_SEEN_TTL_SECONDS,
    "seen_max_entries": DEFAULT_SEEN_MAX_ENTRIES,
    "notify_on_initial": False,
}

Fetcher = Callable[..., Any]


class WinnerWatchError(Exception):
    """당첨 감시 오류 (비밀값을 메시지에 담지 않는다)."""


class WinnerWatchFetchError(WinnerWatchError):
    """대상 목록 페이지 HTTP 상태 오류 (예: http_503)."""


# --------------------------------------------------------------------------- 설정

def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _normalize_keywords(value: Any, *, field: str) -> List[str]:
    if not isinstance(value, list) or not value or not all(isinstance(k, str) and k.strip() for k in value):
        raise ModuleConfigError(f"config value must be a non-empty list of strings: {field}")
    out: List[str] = []
    for item in value:
        text = item.strip()
        if text not in out:
            out.append(text)
    return out


def _normalize_hosts(value: Any, *, field: str) -> List[str]:
    if not isinstance(value, list) or not all(isinstance(h, str) and h.strip() for h in value):
        raise ModuleConfigError(f"config value must be a list of hostnames: {field}")
    return [h.strip().lower() for h in value]


def load_module_config(raw: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """modules.winner_watch 설정을 기본값과 병합·검증한다(입력 dict 는 변경하지 않는다)."""
    if raw is not None and not isinstance(raw, dict):
        raise ModuleConfigError("winner_watch config must be an object")
    cfg: Dict[str, Any] = copy.deepcopy(DEFAULTS)
    if isinstance(raw, dict):
        for key, value in raw.items():
            cfg[key] = copy.deepcopy(value)

    if not isinstance(cfg.get("enabled"), bool):
        raise ModuleConfigError("config value must be a boolean: enabled")
    interval = cfg.get("interval_seconds")
    if isinstance(interval, bool) or not isinstance(interval, int) or interval < MIN_INTERVAL_SECONDS:
        raise ModuleConfigError("config value must be an integer >= 10: interval_seconds")
    try:
        cfg["format_mode"] = normalize_format_mode(cfg.get("format_mode"))
    except ValueError as exc:
        raise ModuleConfigError(f"config value format_mode: {exc}") from None
    timeout = cfg.get("timeout_seconds")
    if not _is_number(timeout) or float(timeout) < 1:
        raise ModuleConfigError("config value must be a number >= 1: timeout_seconds")
    for key, minimum, maximum in (
        ("max_redirects", 0, 5),
        ("max_response_bytes", 1024, None),
        ("max_alerts_per_poll", 1, 100),
        ("seen_ttl_seconds", 60, None),
        ("seen_max_entries", 10, 100000),
    ):
        value = cfg.get(key)
        if isinstance(value, bool) or not isinstance(value, int):
            raise ModuleConfigError(f"config value must be an integer: {key}")
        if value < minimum or (maximum is not None and value > maximum):
            raise ModuleConfigError(f"config value out of range: {key}")
    if not isinstance(cfg.get("notify_on_initial"), bool):
        raise ModuleConfigError("config value must be a boolean: notify_on_initial")

    cfg["keywords"] = _normalize_keywords(cfg.get("keywords"), field="keywords")
    cfg["allow_hosts"] = _normalize_hosts(cfg.get("allow_hosts"), field="allow_hosts")

    targets = cfg.get("targets")
    if not isinstance(targets, list):
        raise ModuleConfigError("config value must be a list: targets")
    normalized: List[Dict[str, Any]] = []
    seen_names = set()
    for item in targets:
        if not isinstance(item, dict):
            raise ModuleConfigError("targets entries must be objects")
        name = str(item.get("name") or "").strip()
        url = item.get("url")
        if not name or not isinstance(url, str) or not url.strip():
            raise ModuleConfigError("targets entries need name and url")
        if name in seen_names:
            raise ModuleConfigError(f"duplicate target name: {name}")
        seen_names.add(name)
        entry: Dict[str, Any] = {"name": name, "url": url.strip()}
        if "keywords" in item and item.get("keywords") is not None:
            entry["keywords"] = _normalize_keywords(item.get("keywords"), field=f"targets.{name}.keywords")
        else:
            entry["keywords"] = list(cfg["keywords"])
        if "allow_hosts" in item and item.get("allow_hosts") is not None:
            entry["allow_hosts"] = _normalize_hosts(item.get("allow_hosts"), field=f"targets.{name}.allow_hosts")
        else:
            entry["allow_hosts"] = list(cfg["allow_hosts"])
        if not entry["allow_hosts"]:
            host = (urlparse.urlsplit(entry["url"]).hostname or "").strip().lower()
            if host:
                entry["allow_hosts"] = [host]
        normalized.append(entry)
    cfg["targets"] = normalized
    return cfg


# --------------------------------------------------------------------------- HTML 링크 추출

class _AnchorParser(HTMLParser):
    """공지 목록 HTML 에서 `<a href>` 링크와 텍스트를 모은다(script/style 내용 무시)."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self._captures: List[Dict[str, Any]] = []
        self.anchors: List[Dict[str, str]] = []

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        name = tag.lower()
        if name in ("script", "style"):
            self._skip_depth += 1
            return
        if name != "a":
            return
        attr_map = {str(k).lower(): (v or "") for k, v in attrs}
        self._captures.append({
            "href": attr_map.get("href", "").strip(),
            "title": attr_map.get("title", "").strip(),
            "parts": [],
        })

    def handle_startendtag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        # self-closing 태그는 내용이 없으므로 anchor 캡처에 영향이 없다.
        return

    def handle_data(self, data: str) -> None:
        if self._skip_depth or not data:
            return
        for cap in self._captures:
            cap["parts"].append(data)

    def handle_endtag(self, tag: str) -> None:
        name = tag.lower()
        if name in ("script", "style"):
            if self._skip_depth:
                self._skip_depth -= 1
            return
        if name != "a" or not self._captures:
            return
        cap = self._captures.pop()
        text = collapse_ws("".join(cap["parts"])) or collapse_ws(cap.get("title", ""))
        self.anchors.append({"href": cap.get("href", ""), "text": text})


def _clean_url(base_url: str, href: str) -> Optional[str]:
    raw = (href or "").strip()
    if not raw or raw.startswith(("#", "javascript:", "mailto:", "tel:", "data:")):
        return None
    try:
        absolute = urlparse.urljoin(base_url, raw)
    except ValueError:
        return None
    parts = urlparse.urlsplit(absolute)
    if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
        return None
    # fragment 는 같은 글의 다른 위치라 중복 판정에서 제외한다.
    return urlparse.urlunsplit((parts.scheme, parts.netloc, parts.path or "/", parts.query, ""))


def extract_notice_items(html: Any, base_url: str, keywords: Sequence[str], *,
                         max_items: int = 500) -> List[Dict[str, str]]:
    """공지 목록 HTML 에서 키워드가 제목에 매칭되는 링크 항목을 추출한다."""
    if isinstance(html, bytes):
        text = html.decode("utf-8", errors="replace")
    elif html is None:
        text = ""
    else:
        text = str(html)
    parser = _AnchorParser()
    try:
        parser.feed(text)
        parser.close()
    except Exception:
        pass

    kw_list = [str(k).strip() for k in (keywords or []) if str(k).strip()]
    items: List[Dict[str, str]] = []
    seen_urls: Dict[str, int] = {}
    for anchor in parser.anchors:
        url = _clean_url(base_url, anchor.get("href", ""))
        title = collapse_ws(anchor.get("text", ""))
        if not url or not title:
            continue
        lowered = title.lower()
        matched: Optional[str] = None
        for keyword in kw_list:
            if keyword.lower() in lowered:
                matched = keyword
                break
        if matched is None:
            continue
        if url in seen_urls:
            # 같은 URL 이 여러 번 보이면 더 긴 제목을 유지한다.
            idx = seen_urls[url]
            if len(title) > len(items[idx]["title"]):
                items[idx]["title"] = truncate_codepoints(title, 200)
            continue
        if len(items) >= max_items:
            break
        seen_urls[url] = len(items)
        items.append({
            "title": truncate_codepoints(title, 200),
            "url": url,
            "keyword": matched,
        })
    return items


def item_key(target_name: str, item: Dict[str, str]) -> str:
    """대상+발표 글 URL 기반의 안정 해시 키(원문 URL 은 키에 그대로 넣지 않는다)."""
    basis = f"{target_name}\n{item.get('url', '')}\n{item.get('title', '')}"
    digest = hashlib.sha256(basis.encode("utf-8", errors="replace")).hexdigest()[:24]
    return f"{target_name}:{digest}"


def _response_text(resp: Any) -> str:
    text_fn = getattr(resp, "text", None)
    if callable(text_fn):
        try:
            return str(text_fn())
        except Exception:
            pass
    body = getattr(resp, "body", b"")
    if isinstance(body, bytes):
        return body.decode("utf-8", errors="replace")
    return "" if body is None else str(body)


def _make_default_fetcher(*, allow_hosts: Sequence[str], transport: Any = None,
                          resolver: Any = None, timeout: float = 15,
                          max_redirects: int = 3, max_response_bytes: int = 2_000_000,
                          ) -> Fetcher:
    def fetch(url: str, headers: Optional[Dict[str, str]] = None) -> Any:
        _final, resp = follow_safe_request(
            url, allow_hosts=list(allow_hosts), transport=transport, method="GET",
            headers=headers or {}, timeout=float(timeout),
            max_redirects=int(max_redirects), max_bytes=int(max_response_bytes),
            resolver=resolver,
        )
        return resp
    return fetch


def _describe_error(exc: BaseException) -> str:
    if isinstance(exc, SSRFBlocked):
        return f"ssrf_blocked: {exc}"
    if isinstance(exc, WinnerWatchFetchError):
        return str(exc)
    if isinstance(exc, (NetworkError, SecurityError)):
        return f"network_error: {type(exc).__name__}"
    return f"error: {type(exc).__name__}"


# --------------------------------------------------------------------------- 모듈

class WinnerWatchModule(BaseModule):
    metadata = ModuleMetadata(
        name="winner_watch",
        title="경품 당첨 발표 페이지 감시",
        default_interval_seconds=600,
        enabled_by_default=False,
        description="공지 목록에서 '당첨·발표·선정' 키워드 글을 감지해 중복 없이 알린다.",
    )

    def __init__(self, env: Optional[Dict[str, Any]] = None, *,
                 transport: Any = None, now_fn: Any = None, log: Any = None,
                 resolver: Any = None, fetcher: Optional[Fetcher] = None) -> None:
        super().__init__(env, transport=transport, now_fn=now_fn, log=log, resolver=resolver)
        self._fetcher = fetcher

    def check(self, config: Optional[Dict[str, Any]],
              state: Optional[Dict[str, Any]]) -> Tuple[List[Alert], Dict[str, Any]]:
        if not self.enabled(config):
            return [], self.copy_state(state)
        cfg = load_module_config(self.module_config(config))
        state = self.copy_state(state)
        state.setdefault("version", 1)
        seen = state.get("seen_keys")
        if not isinstance(seen, dict):
            seen = {}
        diag = state.get("targets")
        if not isinstance(diag, dict):
            diag = {}
            state["targets"] = diag

        alerts: List[Alert] = []
        if not cfg["targets"]:
            state["updated_at"] = int(self.now())
            state["seen_keys"] = seen
            return alerts, state

        now_ts = self.now()
        prune_cache(seen, now_ts, ttl_seconds=float(cfg["seen_ttl_seconds"]),
                    max_entries=int(cfg["seen_max_entries"]))
        redactor = make_redactor(self.env)
        max_alerts = int(cfg["max_alerts_per_poll"])
        notify_initial = bool(cfg["notify_on_initial"])

        for target in cfg["targets"]:
            name = target["name"]
            url = target["url"]
            keywords = target["keywords"]
            hosts = target["allow_hosts"]
            previous = diag.get(name)
            previous = dict(previous) if isinstance(previous, dict) else {}
            was_initialized = bool(previous.get("initialized"))

            # 대상별 SSRF 가드 검증(타깃 allow_hosts 비어 있으면 요청 자체가 거부된다).
            try:
                validate_public_url(url, hosts, resolver=self.resolver)
                if self._fetcher is not None:
                    resp = self._fetcher(
                        url, headers={"Accept": "text/html,application/xhtml+xml",
                                      "User-Agent": "s21-worker-winner-watch"},
                    )
                else:
                    resp = _make_default_fetcher(
                        allow_hosts=hosts, transport=self.transport, resolver=self.resolver,
                        timeout=float(cfg["timeout_seconds"]),
                        max_redirects=int(cfg["max_redirects"]),
                        max_response_bytes=int(cfg["max_response_bytes"]),
                    )(url, headers={"Accept": "text/html,application/xhtml+xml",
                                    "User-Agent": "s21-worker-winner-watch"})
                status = int(getattr(resp, "status", 0) or 0)
                if not (200 <= status < 300):
                    raise WinnerWatchFetchError(f"http_{status}")
                items = extract_notice_items(_response_text(resp), url, keywords)
            except Exception as exc:
                code = _describe_error(exc)
                # fail-safe: 실패 타깃은 기록만 하고 기존 seen_keys·initialized 를 보존한다.
                entry = dict(previous)
                entry["last_checked_at"] = int(now_ts)
                entry["last_error"] = code
                diag[name] = entry
                self.log(f"[WARN] winner_watch {name}: {redactor.redact(code)}")
                continue

            new_items: List[Tuple[str, Dict[str, str]]] = []
            for item in items:
                key = item_key(name, item)
                if key in seen:
                    seen[key] = int(now_ts)  # 아직 목록에 보이는 동안 TTL 갱신
                    continue
                new_items.append((key, item))

            is_baseline = not was_initialized and not notify_initial
            for key, _item in new_items:
                seen[key] = int(now_ts)

            if not is_baseline:
                for key, item in new_items[:max_alerts]:
                    title = truncate_codepoints(item["title"], 90)
                    text = two_line_alert(
                        "🎁 당첨발표", f"{name} — {title}", "", item["url"],
                        {"keyword": item["keyword"]},
                    )
                    text = mask_secrets(text, redactor=redactor)
                    alerts.append(Alert(
                        key=f"winner_watch:{key}",
                        text=text,
                        module="winner_watch",
                        meta={"target": name, "keyword": item["keyword"], "url": item["url"]},
                    ))
                overflow = len(new_items) - max_alerts
                if overflow > 0:
                    skipped = new_items[max_alerts:]
                    digest = hashlib.sha256(
                        ",".join(k for k, _ in skipped).encode("utf-8")
                    ).hexdigest()[:12]
                    text = two_line_alert(
                        "🎁 당첨발표", f"{name} — 신규 {overflow}건 더(알림 상한 초과)",
                        "", url, {"skipped": overflow},
                    )
                    text = mask_secrets(text, redactor=redactor)
                    alerts.append(Alert(
                        key=f"winner_watch:{name}:overflow:{digest}",
                        text=text,
                        module="winner_watch",
                        meta={"target": name, "skipped": overflow},
                    ))

            diag[name] = {
                "last_checked_at": int(now_ts),
                "last_ok_at": int(now_ts),
                "last_error": None,
                "matched": len(items),
                "initialized": True,
            }

        state["seen_keys"] = seen
        state["updated_at"] = int(now_ts)
        state["last_summary"] = {"targets": len(cfg["targets"]), "alerts": len(alerts),
                                 "seen_keys": len(seen)}
        self.log(f"[WINNER_WATCH] targets={len(cfg['targets'])} alerts={len(alerts)} seen={len(seen)}")
        return alerts, state

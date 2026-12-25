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
import re
import time
from datetime import datetime, timezone
from html.parser import HTMLParser
from typing import Any, Dict, List, Optional, Tuple
from urllib import parse as urlparse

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

VERSION = "1.0.0"

# 공개 호스트 한정 — 사설/내부/임의 호스트는 기본 allow_hosts 에 넣지 않는다.
DEFAULT_ALLOW_HOSTS: List[str] = ["narcion-spec.github.io", "narcionv-dev.github.io"]
DEFAULT_MAX_IMAGE_BYTES = 1_500_000          # ≈ 1.5 MB
DEFAULT_MAX_HTML_BYTES = 2 * 1024 * 1024     # 2 MB
DEFAULT_MAX_LINKS = 20
MAX_LINKS_CAP = 100
MIN_HTML_BYTES = 1024
MAX_HTML_BYTES_CAP = 10 * 1024 * 1024
MAX_VISIBLE_TEXT_CHARS = 500_000
MAX_FORBIDDEN_MATCHES = 5
MAX_PATTERN_LENGTH = 200
MAX_ALERT_DETAIL_LINES = 5
USER_AGENT = "s21-worker/web-qa"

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
}

_SKIP_TEXT_TAGS = frozenset({"script", "style"})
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
    if not isinstance(cfg.get("check_assets"), bool):
        raise ModuleConfigError("config value must be true/false: check_assets")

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
            "max_image_bytes": None,
            "check_assets": None,
        }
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
    """`<script>`·`<style>`·주석을 제외한 보이는 텍스트와 href/src 참조를 모은다."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.text_chunks: List[str] = []
        self.refs: List[Tuple[str, str]] = []  # (raw_value, role) — role: image | link
        self.base_href: Optional[str] = None
        self._skip_stack: List[str] = []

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

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        tag = tag.lower()
        if tag in _SKIP_TEXT_TAGS:
            self._skip_stack.append(tag)
        self._handle_attrs(tag, attrs)

    def handle_startendtag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        self._handle_attrs(tag.lower(), attrs)

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in _SKIP_TEXT_TAGS:
            while self._skip_stack:
                top = self._skip_stack.pop()
                if top == tag:
                    break

    def handle_data(self, data: str) -> None:
        if self._skip_stack:
            return
        if data and data.strip():
            self.text_chunks.append(data)

    def handle_comment(self, data: str) -> None:  # 주석은 보이는 텍스트가 아니다
        return None

    def visible_text(self) -> str:
        text = " ".join(" ".join(self.text_chunks).split())
        return text[:MAX_VISIBLE_TEXT_CHARS]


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
        return f"oversize_image:{issue.get('url')}:{issue.get('bytes')}:{issue.get('limit')}"
    if kind == "forbidden_pattern":
        return f"forbidden_pattern:{issue.get('pattern')}:{issue.get('match')}"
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
        if issue.get("status") is not None:
            return f"깨진 {role} HTTP {issue.get('status')}: {issue.get('url')}"
        return f"접근 실패 {role}: {issue.get('url')} ({issue.get('error')})"
    if kind == "oversize_image":
        return (f"과대 이미지 {int(issue.get('bytes') or 0):,}B > "
                f"{int(issue.get('limit') or 0):,}B: {issue.get('url')}")
    if kind == "forbidden_pattern":
        return f"금지 패턴 /{issue.get('pattern')}/ → \"{issue.get('excerpt')}\""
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


class WebQaModule(BaseModule):
    metadata = ModuleMetadata(
        name="web_qa",
        title="정적 웹 QA (깨진 링크·과대 이미지·금지 문구)",
        default_interval_seconds=3600,
        enabled_by_default=False,
        description="라이브 정적 페이지를 0토큰으로 점검한다 (기본 비활성, 공개 호스트 한정).",
    )

    # ------------------------------------------------------------------ 요청

    def _safe_request(self, url: str, *, allow_hosts: List[str], method: str,
                      timeout: float, max_redirects: int,
                      extra_headers: Optional[Dict[str, str]] = None
                      ) -> Tuple[str, HttpResponse]:
        """validate_public_url(매 홉) + UrllibTransport. HEAD·GET 모두 리다이렉트를 검증해 따른다."""
        headers = {"Accept": "*/*", "User-Agent": USER_AGENT}
        if extra_headers:
            headers.update(extra_headers)
        current = validate_public_url(url, allow_hosts, resolver=self.resolver, check_dns=True)
        transport = self.transport or UrllibTransport()
        for hop in range(max_redirects + 1):
            try:
                resp = transport.request(method, current, headers, None, timeout)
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

        method = "HEAD"
        resp: Optional[HttpResponse] = None
        try:
            _final, resp = self._safe_request(
                url, allow_hosts=allow_hosts, method=method,
                timeout=timeout, max_redirects=max_redirects,
            )
            status = int(resp.status)
            if status in (403, 405):
                # HEAD 를 막는 서버는 소량 GET(Range) 으로 폴백
                method = "GET"
                _final, resp = self._safe_request(
                    url, allow_hosts=allow_hosts, method="GET",
                    timeout=timeout, max_redirects=max_redirects,
                    extra_headers={"Range": "bytes=0-0"},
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
            if size is None and method == "GET":
                try:
                    size = len(resp.body or b"")
                except Exception:
                    size = None
            if size is not None and size > limit:
                issues.append({"kind": "oversize_image", "url": url,
                               "bytes": int(size), "limit": int(limit)})

    def _inspect_html(self, target: Dict[str, Any], cfg: Dict[str, Any],
                      final_url: str, html_text: str, status: int,
                      issues: List[Dict[str, Any]]) -> int:
        parser = _PageParser()
        try:
            parser.feed(html_text)
            parser.close()
        except Exception as exc:  # HTMLParser 는 거의 던지지 않지만 부분 파싱 결과는 살린다
            issues.append({"kind": "parse_error", "error": type(exc).__name__})

        # 4) forbidden_patterns — 보이는 텍스트 노드에서만 검사
        patterns = target.get("forbidden_patterns") or []
        if patterns:
            visible = parser.visible_text()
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
        return checked

    def _inspect_target(self, target: Dict[str, Any], cfg: Dict[str, Any]) -> Dict[str, Any]:
        issues: List[Dict[str, Any]] = []
        status: Optional[int] = None
        try:
            final_url, resp = follow_safe_request(
                target["url"], allow_hosts=cfg["allow_hosts"], transport=self.transport,
                method="GET", headers={"Accept": "text/html,application/xhtml+xml,*/*;q=0.8"},
                timeout=float(cfg["timeout_seconds"]), max_redirects=int(cfg["max_redirects"]),
                resolver=self.resolver, max_bytes=int(cfg["max_html_bytes"]),
            )
            status = int(resp.status)
        except SSRFBlocked as exc:
            issues.append({"kind": "ssrf_blocked", "error": str(exc)[:160]})
            self.log(f"[WARN] web_qa {target['name']}: ssrf_blocked")
            return {"issues": issues, "status": None, "assets_checked": 0}
        except NetworkError as exc:
            message = str(exc)
            if "larger than allowed" in message:
                issues.append({"kind": "page_too_large", "limit": int(cfg["max_html_bytes"])})
            else:
                issues.append({"kind": "network_error", "error": message[:120]})
            self.log(f"[WARN] web_qa {target['name']}: {issues[-1].get('kind')}")
            return {"issues": issues, "status": None, "assets_checked": 0}
        except Exception as exc:
            issues.append({"kind": "network_error", "error": type(exc).__name__})
            self.log(f"[WARN] web_qa {target['name']}: network_error")
            return {"issues": issues, "status": None, "assets_checked": 0}

        if not (200 <= status < 300):
            issues.append({"kind": "http_error", "status": status})
            return {"issues": issues, "status": status, "assets_checked": 0}

        try:
            html_text = resp.text()
        except Exception:
            html_text = ""
        checked = self._inspect_html(target, cfg, final_url, html_text, status, issues)
        return {"issues": issues, "status": status, "assets_checked": checked}

    # ------------------------------------------------------------------ 알림 문구

    def _format_issue_alert(self, name: str, url: str, issues: List[Dict[str, Any]],
                            status: Optional[int], stamp: str, *, compact: bool,
                            redactor: Any) -> str:
        counts = summarize_issues(issues)
        if compact:
            label = issue_label(issues[0]) if issues else ""
            text = two_line_alert(
                "🧪 QA ISSUE", name,
                f"문제 {len(issues)}건 · {label}",
                url,
                {"issues": len(issues), "broken": counts["broken"],
                 "image": counts["oversize"], "pattern": counts["pattern"],
                 "page": counts["page"]},
            )
            return mask_secrets(text, redactor=redactor)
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
        lines.append(url)
        lines.append(f"확인: {stamp}")
        return mask_secrets("\n".join(lines), redactor=redactor)

    def _format_recovered_alert(self, name: str, url: str, status: Optional[int],
                                stamp: str, *, compact: bool, redactor: Any) -> str:
        status_text = f"HTTP {status}" if status is not None else "HTTP 없음"
        if compact:
            text = two_line_alert(
                "✅ QA OK", name, f"{status_text} · 문제 0건", url, {"issues": 0},
            )
            return mask_secrets(text, redactor=redactor)
        lines = [
            f"✅ 웹 QA 정상 — {name}",
            f"{status_text} · 문제 0건",
            url,
            f"확인: {stamp}",
        ]
        return mask_secrets("\n".join(lines), redactor=redactor)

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

            if issues:
                sig = issues_signature(issues)
                if sig != prev_sig:
                    if prev_sig is None or not isinstance(ts.get("issue_since"), int) \
                            or isinstance(ts.get("issue_since"), bool):
                        ts["issue_since"] = int(now_ts)
                    bucket = int(now_ts // bucket_seconds)
                    key = f"web_qa:{name}:issues:{sig}:{bucket}"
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
                    key = f"web_qa:{name}:recovered:{anchor}"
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

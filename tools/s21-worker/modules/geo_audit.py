#!/usr/bin/env python3
"""modules/geo_audit.py — GEO/SEO 경량 감사 모듈 (표준 라이브러리만, 기본 비활성).

대상 페이지를 한 번 GET 해서 다음을 점검하고 구조화 JSON 결과를 돌려준다.
- robots.txt: 주요 AI 크롤러(GPTBot·ClaudeBot·PerplexityBot·Google-Extended·CCBot)의
  루트(`/`) 허용/차단 현황. `mode: "public"`(공개 노출 — 크롤러 허용 권장)과
  `mode: "blocked"`(내부 차단 — 크롤러 차단 권장)를 지원한다.
- meta_seo: title·description·canonical·robots meta·OpenGraph(og:title/description/image).
- schema: `<script type="application/ld+json">` 존재·JSON 문법·`@type` 검증.
- llms_txt: `/llms.txt` 존재 여부, 없으면 생성용 초안 텍스트.
- content_structure: h1 단일성, h2/h3 계층, 이미지 alt 누락 수, 문단 단어 수 분포(130~170단어 참고).
- links: `./`·`../` 로컬 상대경로 패턴과 기본 URL(base/canonical/og:url/요청 URL) 추출.

결과는 HTML 원문을 담지 않는다(짧은 title/description 발췌와 수치·불리언·URL 만 기록).
네트워크 호출은 주입 가능한 `fetcher(url, headers=None) -> HttpResponse 유사 객체` 로
설계했고, 기본 fetcher 는 security.py 의 SSRF 가드(follow_safe_request)를 통과한다.
`check(config, state)` 는 대상별 결과 해시가 바뀐 경우에만 2줄 알림을 낸다.
"""

from __future__ import annotations

import copy
import json
import re
import statistics
from html.parser import HTMLParser
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple
from urllib import parse as urlparse

from security import (
    NetworkError, SSRFBlocked, SecurityError, follow_safe_request, validate_public_url,
)

try:
    from .base import Alert, BaseModule, ModuleConfigError, ModuleMetadata
    from .formatting import (
        collapse_ws, make_redactor, mask_secrets,
        normalize_format_mode, stable_state_hash, truncate_codepoints, two_line_alert,
    )
except ImportError:  # pragma: no cover
    from modules.base import Alert, BaseModule, ModuleConfigError, ModuleMetadata
    from modules.formatting import (
        collapse_ws, make_redactor, mask_secrets,
        normalize_format_mode, stable_state_hash, truncate_codepoints, two_line_alert,
    )

VERSION = "0.1.0"

DEFAULT_AI_CRAWLERS: Tuple[str, ...] = (
    "GPTBot", "ClaudeBot", "PerplexityBot", "Google-Extended", "CCBot",
)
DEFAULT_ALLOW_HOSTS: List[str] = ["narcionv-dev.github.io"]
QUOTE_WORD_RANGE = (130, 170)
SCORE_CRITICAL_PENALTY = 15
SCORE_WARNING_PENALTY = 5
MAX_EVIDENCE_LINKS = 20
MIN_TITLE_LEN = 10
MAX_TITLE_LEN = 60
MIN_DESCRIPTION_LEN = 50
MAX_DESCRIPTION_LEN = 160

DEFAULTS: Dict[str, Any] = {
    "enabled": False,
    "interval_seconds": 21600,
    "format_mode": "compact",
    "mode": "public",
    "targets": [],
    "allow_hosts": [],
    "crawlers": list(DEFAULT_AI_CRAWLERS),
    "timeout_seconds": 15,
    "max_redirects": 3,
    "max_response_bytes": 2_000_000,
    "notify_on_initial": True,
}

Fetcher = Callable[..., Any]

_VOID_TAGS = frozenset({
    "area", "base", "br", "col", "embed", "hr", "img", "input", "link",
    "meta", "param", "source", "track", "wbr",
})
_RELATIVE_LINK_RE = re.compile(r"^(?:\.\.?/|[A-Za-z0-9_%-][^:]*$)")
_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")
_BROKEN_RELATIVE_RE = re.compile(
    r"^(?:\.\.?/)?(?:manifest\.(?:webmanifest|json)|icons?/|assets?/|images?/|favicon)",
    re.IGNORECASE,
)


class GeoAuditError(Exception):
    """GEO 감사 실패 (비밀값을 메시지에 담지 않는다)."""


class GeoAuditFetchError(GeoAuditError):
    """대상 페이지 HTTP 상태 오류 (예: http_404)."""


# --------------------------------------------------------------------------- 설정

def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def load_module_config(raw: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """modules.geo_audit 설정을 기본값과 병합·검증한다(입력 dict 는 변경하지 않는다)."""
    if raw is not None and not isinstance(raw, dict):
        raise ModuleConfigError("geo_audit config must be an object")
    cfg: Dict[str, Any] = copy.deepcopy(DEFAULTS)
    if isinstance(raw, dict):
        for key, value in raw.items():
            cfg[key] = copy.deepcopy(value)

    if not isinstance(cfg.get("enabled"), bool):
        raise ModuleConfigError("config value must be a boolean: enabled")
    interval = cfg.get("interval_seconds")
    if isinstance(interval, bool) or not isinstance(interval, int) or interval < 10:
        raise ModuleConfigError("config value must be an integer >= 10: interval_seconds")
    try:
        cfg["format_mode"] = normalize_format_mode(cfg.get("format_mode"))
    except ValueError as exc:
        raise ModuleConfigError(f"config value format_mode: {exc}") from None
    mode = cfg.get("mode")
    if mode not in ("public", "blocked"):
        raise ModuleConfigError("config value mode must be 'public' or 'blocked'")
    timeout = cfg.get("timeout_seconds")
    if not _is_number(timeout) or float(timeout) < 1:
        raise ModuleConfigError("config value must be a number >= 1: timeout_seconds")
    max_redirects = cfg.get("max_redirects")
    if isinstance(max_redirects, bool) or not isinstance(max_redirects, int) or not (0 <= max_redirects <= 5):
        raise ModuleConfigError("config value must be an integer 0..5: max_redirects")
    max_bytes = cfg.get("max_response_bytes")
    if isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or max_bytes < 1024:
        raise ModuleConfigError("config value must be an integer >= 1024: max_response_bytes")
    if not isinstance(cfg.get("notify_on_initial"), bool):
        raise ModuleConfigError("config value must be a boolean: notify_on_initial")

    crawlers = cfg.get("crawlers")
    if (not isinstance(crawlers, list) or not crawlers
            or not all(isinstance(c, str) and c.strip() for c in crawlers)):
        raise ModuleConfigError("config value must be a non-empty list of strings: crawlers")
    cfg["crawlers"] = [c.strip() for c in crawlers]

    allow = cfg.get("allow_hosts")
    if not isinstance(allow, list) or not all(isinstance(h, str) and h.strip() for h in allow):
        raise ModuleConfigError("config value must be a list of hostnames: allow_hosts")
    cfg["allow_hosts"] = [h.strip().lower() for h in allow]

    targets = cfg.get("targets")
    if not isinstance(targets, list):
        raise ModuleConfigError("config value must be a list: targets")
    normalized: List[Dict[str, str]] = []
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
        normalized.append({"name": name, "url": url.strip()})
    cfg["targets"] = normalized

    # allow_hosts 가 비어 있으면 대상 URL 의 호스트로 채운다(명시 allowlist 와 동등하게 엄격).
    if normalized and not cfg["allow_hosts"]:
        derived: List[str] = []
        for target in normalized:
            host = (urlparse.urlsplit(target["url"]).hostname or "").strip().lower()
            if host and host not in derived:
                derived.append(host)
        cfg["allow_hosts"] = derived
    return cfg


# --------------------------------------------------------------------------- robots.txt

def parse_robots_rules(text: str) -> Dict[str, List[Tuple[str, str]]]:
    """robots.txt 를 `{user-agent 소문자: [(필드, 경로), ...]}` 로 파싱한다."""
    groups: Dict[str, List[Tuple[str, str]]] = {}
    current_agents: List[str] = []
    last_was_agent = False
    for raw_line in (text or "").splitlines():
        line = raw_line.split("#", 1)[0].strip()
        if not line or ":" not in line:
            continue
        field, _, value = line.partition(":")
        field = field.strip().lower()
        value = value.strip()
        if field == "user-agent":
            if not last_was_agent:
                current_agents = []
            agent = value.lower()
            if agent and agent not in current_agents:
                current_agents.append(agent)
            last_was_agent = True
            continue
        last_was_agent = False
        if field in ("allow", "disallow"):
            for agent in current_agents:
                groups.setdefault(agent, []).append((field, value))
    return groups


def _evaluate_root(rules: Sequence[Tuple[str, str]]) -> str:
    """루트 경로 `/` 기준 허용/차단. (긴 규칙 우선, 같은 길이는 Allow 우선)"""
    candidates: List[Tuple[int, str]] = []
    for field, path in rules:
        if field == "disallow":
            if path in ("",):
                continue  # 빈 Disallow 는 전체 허용
            if path in ("/", "/*"):
                candidates.append((1, "disallow"))
        else:  # allow
            if path == "":
                candidates.append((0, "allow"))
            elif path in ("/", "/*"):
                candidates.append((1, "allow"))
    if not candidates:
        return "allowed"
    best = max(length for length, _ in candidates)
    decisions = [decision for length, decision in candidates if length == best]
    return "blocked" if all(d == "disallow" for d in decisions) else "allowed"


def analyze_robots(robots_txt: Optional[str], *, mode: str = "public",
                   crawlers: Optional[Sequence[str]] = None) -> Dict[str, Any]:
    """AI 크롤러별 robots.txt 허용/차단 현황과 모드별 문제를 돌려준다."""
    names = [str(c).strip() for c in (crawlers or DEFAULT_AI_CRAWLERS) if str(c).strip()]
    text = robots_txt if isinstance(robots_txt, str) else ""
    present = bool(text.strip())
    groups = parse_robots_rules(text)
    wildcard_rules = groups.get("*", [])

    crawler_status: Dict[str, Dict[str, str]] = {}
    blocked: List[str] = []
    allowed: List[str] = []
    unspecified: List[str] = []
    for bot in names:
        key = bot.lower()
        if key in groups:
            rules = groups[key]
            source = "specific"
            status = _evaluate_root(rules)
        elif wildcard_rules:
            source = "wildcard"
            status = _evaluate_root(wildcard_rules)
        else:
            source = "none"
            status = "unspecified"
        crawler_status[bot] = {"status": status, "source": source}
        if status == "blocked":
            blocked.append(bot)
        elif status == "allowed":
            allowed.append(bot)
        else:
            unspecified.append(bot)

    issues: List[Dict[str, str]] = []
    if mode == "public":
        if not present:
            issues.append({
                "id": "robots_missing",
                "severity": "warning",
                "message": "robots.txt 없음 — AI 크롤러 허용을 명시하지 않음(기본 허용)",
                "action": "robots.txt 를 추가해 주요 AI 크롤러에 Allow: / 를 명시",
            })
        else:
            wildcard_blocked = [b for b in blocked if crawler_status[b]["source"] == "wildcard"]
            if wildcard_blocked:
                issues.append({
                    "id": "robots_wildcard_block",
                    "severity": "critical",
                    "message": "robots.txt 의 * 규칙(Disallow: /)이 모든 AI 크롤러를 차단",
                    "action": "공개 노출이 목적이면 * 그룹의 Disallow: / 를 제거하거나 주요 봇에 Allow: / 추가",
                })
            else:
                for bot in blocked:
                    issues.append({
                        "id": f"robots_blocked_{bot.lower()}",
                        "severity": "warning",
                        "message": f"robots.txt 가 {bot} 크롤링을 차단",
                        "action": f"User-agent: {bot} 그룹에 Allow: / 추가(또는 Disallow: / 제거)",
                    })
    else:  # blocked 모드 (내부 차단)
        not_blocked = allowed + unspecified
        if not present:
            issues.append({
                "id": "robots_missing_blocked",
                "severity": "warning",
                "message": "robots.txt 없음 — AI 크롤러 차단 규칙이 없음(전체 허용 상태)",
                "action": "robots.txt 에 주요 AI 크롤러별 Disallow: / 규칙 추가",
            })
        elif not blocked:
            issues.append({
                "id": "robots_no_ai_block",
                "severity": "warning",
                "message": "robots.txt 가 AI 크롤러 " + ", ".join(not_blocked) + " 를 차단하지 않음",
                "action": "각 AI 크롤러 User-agent 그룹에 Disallow: / 추가(또는 * 그룹 Disallow: /)",
            })
        else:
            for bot in not_blocked:
                issues.append({
                    "id": f"robots_open_{bot.lower()}",
                    "severity": "warning",
                    "message": f"차단 모드인데 {bot} 크롤링이 허용됨",
                    "action": f"User-agent: {bot}\nDisallow: / 추가",
                })

    return {
        "present": present,
        "mode": mode,
        "crawlers": crawler_status,
        "blocked": blocked,
        "allowed": allowed,
        "unspecified": unspecified,
        "issues": issues,
    }


# --------------------------------------------------------------------------- HTML 파싱

def _word_count(text: str) -> int:
    return len(text.split())


class _AuditHTMLParser(HTMLParser):
    """title·meta·link·img·heading·문단·JSON-LD·anchor 를 수집하는 경량 파서."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.title_parts: List[str] = []
        self._in_title = False
        self.metas: List[Dict[str, str]] = []
        self.link_tags: List[Dict[str, str]] = []
        self.base_href: Optional[str] = None
        self.images: List[Dict[str, str]] = []
        self.headings: List[Tuple[str, str]] = []
        self.paragraphs: List[str] = []
        self.jsonld_blocks: List[str] = []
        self.anchors: List[Tuple[str, str]] = []
        self._captures: List[Dict[str, Any]] = []
        self._in_jsonld = False
        self._jsonld_parts: List[str] = []

    # -- 시작 태그 ---------------------------------------------------------
    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        tag = tag.lower()
        attr_map = {str(k).lower(): (v or "") for k, v in attrs}
        if tag == "meta":
            self.metas.append(attr_map)
            return
        if tag == "link":
            self.link_tags.append(attr_map)
            return
        if tag == "base":
            if self.base_href is None and attr_map.get("href"):
                self.base_href = attr_map["href"].strip()
            return
        if tag == "img":
            self.images.append(attr_map)
            return
        if tag in _VOID_TAGS:
            return
        if tag == "script":
            script_type = (attr_map.get("type") or "").split(";")[0].strip().lower()
            if script_type == "application/ld+json":
                self._in_jsonld = True
                self._jsonld_parts = []
                self._captures.append({"tag": tag, "kind": "jsonld", "parts": []})
            return
        if tag == "title":
            self._in_title = True
            self._captures.append({"tag": tag, "kind": "title", "parts": []})
            return
        if tag in ("h1", "h2", "h3", "h4", "h5", "h6"):
            if not any(c["kind"] == "heading" for c in self._captures):
                self._captures.append({"tag": tag, "kind": "heading", "level": tag, "parts": []})
            return
        if tag in ("p", "li", "blockquote"):
            if not any(c["kind"] == "para" for c in self._captures):
                self._captures.append({"tag": tag, "kind": "para", "parts": []})
            return
        if tag == "a":
            href = (attr_map.get("href") or "").strip()
            self._captures.append({"tag": tag, "kind": "anchor", "href": href, "parts": []})

    def handle_startendtag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        self.handle_starttag(tag, attrs)
        tag = tag.lower()
        if tag not in _VOID_TAGS:
            self.handle_endtag(tag)

    # -- 데이터 ------------------------------------------------------------
    def handle_data(self, data: str) -> None:
        if not data:
            return
        if self._in_jsonld:
            self._jsonld_parts.append(data)
        for cap in self._captures:
            cap["parts"].append(data)

    # -- 종료 태그 ---------------------------------------------------------
    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag == "script" and self._in_jsonld:
            self._in_jsonld = False
            block = "".join(self._jsonld_parts).strip()
            self.jsonld_blocks.append(block)
            self._jsonld_parts = []
        if tag == "title":
            self._in_title = False
        # 스택 맨 위가 같은 태그일 때만 캡처를 닫는다(중첩/불일치 태그에 안전).
        for idx in range(len(self._captures) - 1, -1, -1):
            cap = self._captures[idx]
            if cap["tag"] != tag:
                continue
            del self._captures[idx:]
            kind = cap["kind"]
            text = collapse_ws("".join(cap["parts"]))
            if kind == "title":
                self.title_parts.append(text)
            elif kind == "jsonld":
                # jsonld 는 위에서 이미 블록으로 옮겼다.
                pass
            elif kind == "heading":
                if text:
                    self.headings.append((cap["level"], text))
            elif kind == "para":
                if text:
                    self.paragraphs.append(text)
            elif kind == "anchor":
                self.anchors.append((cap.get("href", ""), text))
            break

    # -- 결과 --------------------------------------------------------------
    @property
    def title(self) -> str:
        return collapse_ws(" ".join(self.title_parts))

    def meta_content(self, *, name: Optional[str] = None,
                     prop: Optional[str] = None) -> Optional[str]:
        for meta in self.metas:
            if name is not None and (meta.get("name") or "").strip().lower() == name.lower():
                return (meta.get("content") or "").strip()
            if prop is not None and (meta.get("property") or "").strip().lower() == prop.lower():
                return (meta.get("content") or "").strip()
        return None

    def canonical(self) -> Optional[str]:
        for link in self.link_tags:
            rels = (link.get("rel") or "").lower().split()
            if "canonical" in rels and (link.get("href") or "").strip():
                return link["href"].strip()
        return None

    def og_url(self) -> Optional[str]:
        value = self.meta_content(prop="og:url")
        return value or None

    def resource_links(self) -> List[str]:
        """href/src 성격의 로컬 상대경로 후보(anchor·link·script·img)."""
        found: List[str] = []
        for href, _text in self.anchors:
            if href:
                found.append(href)
        for link in self.link_tags:
            href = (link.get("href") or "").strip()
            if href:
                found.append(href)
        for img in self.images:
            src = (img.get("src") or "").strip()
            if src:
                found.append(src)
        return found


def _is_local_relative_link(value: str) -> bool:
    text = (value or "").strip()
    if not text:
        return False
    if text.startswith(("#", "?", "//")):
        return False
    if text.startswith("/"):
        return False
    if _SCHEME_RE.match(text):
        return False
    return bool(_RELATIVE_LINK_RE.match(text))


def _normalize_link(value: str) -> str:
    text = (value or "").strip()
    if text.startswith("./"):
        text = text[2:]
    return text


def _schema_types(obj: Any, out: List[str]) -> None:
    if isinstance(obj, dict):
        type_value = obj.get("@type")
        if isinstance(type_value, str) and type_value.strip():
            out.append(type_value.strip())
        elif isinstance(type_value, list):
            for item in type_value:
                if isinstance(item, str) and item.strip():
                    out.append(item.strip())
        graph = obj.get("@graph")
        if isinstance(graph, list):
            for item in graph:
                _schema_types(item, out)
    elif isinstance(obj, list):
        for item in obj:
            _schema_types(item, out)


def analyze_schema(blocks: Sequence[str]) -> Dict[str, Any]:
    types: List[str] = []
    errors: List[Dict[str, Any]] = []
    missing_type_blocks = 0
    for index, block in enumerate(blocks):
        if not str(block or "").strip():
            errors.append({"block": index, "error": "empty"})
            continue
        try:
            payload = json.loads(block)
        except ValueError as exc:
            errors.append({"block": index, "error": f"invalid_json:{type(exc).__name__}"})
            continue
        block_types: List[str] = []
        _schema_types(payload, block_types)
        if not block_types:
            missing_type_blocks += 1
        for item in block_types:
            if item not in types:
                types.append(item)
    return {
        "blocks": len(blocks),
        "valid": len(blocks) - len(errors),
        "errors": errors,
        "types": types,
        "missing_type_blocks": missing_type_blocks,
    }


def build_llms_txt_draft(*, title: str = "", description: str = "",
                         url: str = "") -> str:
    """`/llms.txt` 가 없을 때 쓸 수 있는 최소 초안 텍스트."""
    parsed = urlparse.urlsplit(url or "")
    host = parsed.netloc or ""
    heading = collapse_ws(title) or host or "Site"
    summary = collapse_ws(description) or "사이트의 주요 내용을 한두 문장으로 요약합니다."
    link = url or (f"https://{host}/" if host else "")
    lines = [f"# {heading}", "", f"> {summary}", "", "## 주요 페이지"]
    if link:
        lines.append(f"- [{heading}]({link})")
    lines.extend([
        "",
        "## 안내",
        "- 이 파일은 AI 어시스턴트가 사이트 구조와 핵심 내용을 빠르게 이해하도록 돕습니다.",
        "- 주요 페이지와 요약을 이 목록에 계속 추가하세요.",
        "",
    ])
    return "\n".join(lines)


# --------------------------------------------------------------------------- 감사

def audit_html(html: Any, *, url: str = "", robots_txt: Optional[str] = None,
               llms_txt: Optional[str] = None, mode: str = "public",
               crawlers: Optional[Sequence[str]] = None) -> Dict[str, Any]:
    """HTML 문자열을 감사해 구조화 JSON 결과를 돌려준다(HTML 원문 미포함)."""
    if mode not in ("public", "blocked"):
        raise GeoAuditError("mode must be 'public' or 'blocked'")
    if isinstance(html, bytes):
        html_text = html.decode("utf-8", errors="replace")
    elif html is None:
        html_text = ""
    else:
        html_text = str(html)

    parser = _AuditHTMLParser()
    try:
        parser.feed(html_text)
        parser.close()
    except Exception:  # 망가진 HTML 도 가능한 만큼만 분석한다.
        pass

    issues: List[Dict[str, str]] = []

    def add_issue(issue_id: str, severity: str, message: str, action: str = "") -> None:
        issues.append({
            "id": issue_id, "severity": severity, "message": message, "action": action,
        })

    # --- robots.txt -------------------------------------------------------
    robots = analyze_robots(robots_txt, mode=mode, crawlers=crawlers)
    issues.extend(robots["issues"])

    # --- meta_seo ---------------------------------------------------------
    title = parser.title
    description = parser.meta_content(name="description") or ""
    robots_meta = parser.meta_content(name="robots") or ""
    canonical = parser.canonical() or ""
    og_values = {
        "og:title": parser.meta_content(prop="og:title") or "",
        "og:description": parser.meta_content(prop="og:description") or "",
        "og:image": parser.meta_content(prop="og:image") or "",
    }

    if not title:
        add_issue("meta_title_missing", "critical",
                  "title 태그가 없음", "<title> 추가(10~60자)")
    elif len(title) > MAX_TITLE_LEN:
        add_issue("meta_title_long", "warning",
                  f"title 이 {len(title)}자로 김(권장 {MAX_TITLE_LEN}자 이하)",
                  "title 을 60자 이내로 축약")
    elif len(title) < MIN_TITLE_LEN:
        add_issue("meta_title_short", "warning",
                  f"title 이 {len(title)}자로 짧음(권장 {MIN_TITLE_LEN}자 이상)",
                  "title 을 10자 이상으로 구체화")

    if not description:
        add_issue("meta_description_missing", "warning",
                  "meta description 이 없음", "50~160자 meta description 추가")
    elif len(description) < MIN_DESCRIPTION_LEN or len(description) > MAX_DESCRIPTION_LEN:
        add_issue("meta_description_length", "warning",
                  f"meta description 이 {len(description)}자(권장 {MIN_DESCRIPTION_LEN}~{MAX_DESCRIPTION_LEN}자)",
                  "meta description 길이를 50~160자로 조정")

    if not canonical:
        add_issue("meta_canonical_missing", "warning",
                  "canonical 링크가 없음", "<link rel=\"canonical\" href=\"절대 URL\"> 추가")
    elif not urlparse.urlsplit(canonical).scheme.lower() in ("http", "https"):
        add_issue("meta_canonical_relative", "warning",
                  "canonical 이 절대 URL 이 아님", "canonical 을 https 절대 URL 로 수정")

    robots_tokens = set(re.split(r"[,\s]+", robots_meta.lower()))
    if mode == "public" and ("noindex" in robots_tokens or "none" in robots_tokens):
        add_issue("meta_robots_noindex", "warning",
                  f"meta robots 에 noindex 설정({robots_meta[:40]}) — 검색 노출 차단",
                  "공개 노출이 목적이면 meta robots noindex 제거")

    missing_og = [key for key, value in og_values.items() if not value]
    if missing_og:
        add_issue("meta_og_missing", "warning",
                  "OpenGraph 누락: " + ", ".join(missing_og),
                  "og:title·og:description·og:image 메타 태그 추가")

    # --- schema -----------------------------------------------------------
    schema = analyze_schema(parser.jsonld_blocks)
    if schema["blocks"] == 0:
        add_issue("schema_missing", "warning",
                  "JSON-LD 구조화 데이터(application/ld+json) 없음",
                  "Organization·WebSite·Article 등 JSON-LD 추가")
    if schema["errors"]:
        add_issue("schema_invalid_json", "critical",
                  f"JSON-LD {len(schema['errors'])}개 블록의 JSON 문법 오류",
                  "application/ld+json 블록의 JSON 문법 수정")
    if schema["missing_type_blocks"]:
        add_issue("schema_missing_type", "warning",
                  f"JSON-LD {schema['missing_type_blocks']}개 블록에 @type 없음",
                  "JSON-LD 최상위에 @type 추가(예: WebSite)")

    # --- llms_txt ---------------------------------------------------------
    llms_text = llms_txt if isinstance(llms_txt, str) else ""
    llms_present = bool(llms_text.strip())
    llms_draft: Optional[str] = None
    if not llms_present:
        llms_draft = build_llms_txt_draft(title=title, description=description, url=url)
        add_issue("llms_txt_missing", "warning",
                  "/llms.txt 없음", "llms.txt 초안(llms_txt_draft)을 사이트 루트에 추가")

    # --- content_structure ------------------------------------------------
    headings = parser.headings
    h1s = [text for level, text in headings if level == "h1"]
    h2_count = sum(1 for level, _ in headings if level == "h2")
    h3_count = sum(1 for level, _ in headings if level == "h3")
    if not h1s:
        add_issue("content_h1_missing", "critical",
                  "h1 헤딩이 없음", "페이지 주제를 나타내는 h1 하나 추가")
    elif len(h1s) > 1:
        add_issue("content_multiple_h1", "warning",
                  f"h1 이 {len(h1s)}개(단일 권장)", "h1 을 하나만 남기고 나머지는 h2 로 변경")

    outline_ok = True
    seen_h2 = False
    for level, _text in headings:
        if level == "h2":
            seen_h2 = True
        elif level == "h3" and not seen_h2:
            outline_ok = False
    if h3_count and not outline_ok:
        add_issue("content_heading_order", "warning",
                  "h2 없이 h3 가 먼저 나옴(헤딩 계층 어긋남)", "h2 아래에 h3 를 배치")
    elif h2_count == 0 and parser.paragraphs:
        add_issue("content_h2_missing", "warning",
                  "h2 섹션 헤딩이 없음", "내용을 h2 섹션으로 나누기")

    images_total = len(parser.images)
    images_missing_alt = sum(
        1 for img in parser.images if not (img.get("alt") or "").strip()
    )
    if images_missing_alt:
        add_issue("images_missing_alt", "warning",
                  f"이미지 {images_missing_alt}/{images_total}개에 alt 누락",
                  "모든 <img> 에 설명적인 alt 텍스트 추가")

    paragraph_word_counts = [_word_count(p) for p in parser.paragraphs]
    if paragraph_word_counts:
        in_range = sum(
            1 for count in paragraph_word_counts
            if QUOTE_WORD_RANGE[0] <= count <= QUOTE_WORD_RANGE[1]
        )
        word_stats = {
            "paragraphs": len(paragraph_word_counts),
            "min": min(paragraph_word_counts),
            "median": float(statistics.median(paragraph_word_counts)),
            "max": max(paragraph_word_counts),
            "in_quote_range": in_range,
            "quote_ratio": round(in_range / len(paragraph_word_counts), 3),
            "range": list(QUOTE_WORD_RANGE),
        }
    else:
        word_stats = {
            "paragraphs": 0, "min": 0, "median": 0.0, "max": 0,
            "in_quote_range": 0, "quote_ratio": 0.0, "range": list(QUOTE_WORD_RANGE),
        }
        add_issue("content_no_paragraphs", "warning",
                  "본문 문단(p/li/blockquote)이 없음", "핵심 내용을 문단으로 작성")

    # --- links ------------------------------------------------------------
    base_href = parser.base_href or ""
    base_url = base_href or canonical or parser.og_url() or url or ""
    relative_links: List[str] = []
    broken_relative: List[str] = []
    for link in parser.resource_links():
        if not _is_local_relative_link(link):
            continue
        normalized = _normalize_link(link)
        if link not in relative_links and normalized not in relative_links:
            relative_links.append(link)
        if _BROKEN_RELATIVE_RE.match(link) or _BROKEN_RELATIVE_RE.match(normalized):
            if link not in broken_relative:
                broken_relative.append(link)
    if broken_relative:
        add_issue("links_broken_relative", "warning",
                  f"하위 경로에서 깨질 수 있는 로컬 상대경로 {len(broken_relative)}개(예: {broken_relative[0][:60]})",
                  "manifest·icons 등 정적 자원 경로를 사이트 루트 기준 절대경로(/...)로 수정")
    elif relative_links:
        add_issue("links_relative", "warning",
                  f"로컬 상대경로 링크 {len(relative_links)}개(예: {relative_links[0][:60]})",
                  "상대경로를 루트 기준 절대경로(/...) 또는 절대 URL 로 수정")

    # --- 점수/결과 --------------------------------------------------------
    critical_ids = [i for i in issues if i["severity"] == "critical"]
    warning_ids = [i for i in issues if i["severity"] == "warning"]
    score = 100 - SCORE_CRITICAL_PENALTY * len(critical_ids) - SCORE_WARNING_PENALTY * len(warning_ids)
    score = max(0, min(100, score))

    critical = [f"{i['id']}: {i['message']}" for i in critical_ids]
    warnings = [f"{i['id']}: {i['message']}" for i in warning_ids]
    actions: List[str] = []
    for issue in issues:
        action = issue.get("action") or ""
        if action and action not in actions:
            actions.append(action)

    return {
        "url": url,
        "mode": mode,
        "score": score,
        "critical": critical,
        "warnings": warnings,
        "actions": actions,
        "issues": issues,
        "llms_txt_draft": llms_draft,
        "evidence": {
            "html_bytes": len(html_text.encode("utf-8", errors="replace")),
            "robots": robots,
            "meta_seo": {
                "title": {"present": bool(title), "length": len(title),
                          "excerpt": truncate_codepoints(title, 120)},
                "description": {"present": bool(description), "length": len(description),
                                "excerpt": truncate_codepoints(description, 160)},
                "canonical": canonical or None,
                "robots_meta": robots_meta or None,
                "open_graph": {k: bool(v) for k, v in og_values.items()},
            },
            "schema": schema,
            "llms_txt": {"present": llms_present, "length": len(llms_text)},
            "content_structure": {
                "h1_count": len(h1s),
                "h1": [truncate_codepoints(t, 80) for t in h1s[:5]],
                "h2_count": h2_count,
                "h3_count": h3_count,
                "outline_ok": outline_ok,
                "images": images_total,
                "images_missing_alt": images_missing_alt,
                "paragraph_words": word_stats,
            },
            "links": {
                "base_url": base_url or None,
                "relative_links": relative_links[:MAX_EVIDENCE_LINKS],
                "relative_links_count": len(relative_links),
                "broken_relative_patterns": broken_relative[:MAX_EVIDENCE_LINKS],
                "broken_relative_count": len(broken_relative),
            },
        },
    }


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
    if body is None:
        return ""
    return str(body)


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


def audit_url(url: str, *, fetcher: Optional[Fetcher] = None,
              allow_hosts: Optional[Sequence[str]] = None, resolver: Any = None,
              transport: Any = None, mode: str = "public", timeout: float = 15,
              max_redirects: int = 3, crawlers: Optional[Sequence[str]] = None,
              max_response_bytes: int = 2_000_000,
              robots_txt: Optional[str] = None, llms_txt: Optional[str] = None,
              fetch_robots: bool = True, fetch_llms_txt: bool = True) -> Dict[str, Any]:
    """대상 URL 을 안전하게 가져와 audit_html 로 감사한다(SSRF 가드 기본 적용)."""
    if not isinstance(url, str) or not url.strip():
        raise GeoAuditError("url must be a non-empty string")
    target_url = url.strip()
    host = (urlparse.urlsplit(target_url).hostname or "").strip().lower()
    hosts = [str(h).strip().lower() for h in (allow_hosts or []) if str(h).strip()]
    if not hosts and host:
        hosts = [host]
    # SSRF 가드: HTTPS·공용 호스트·(hosts allowlist)·DNS 검증.
    validate_public_url(target_url, hosts, resolver=resolver)

    fetch = fetcher or _make_default_fetcher(
        allow_hosts=hosts, transport=transport, resolver=resolver, timeout=timeout,
        max_redirects=max_redirects, max_response_bytes=max_response_bytes,
    )

    resp = fetch(target_url, headers={"Accept": "text/html,application/xhtml+xml",
                                      "User-Agent": "s21-worker-geo-audit"})
    status = int(getattr(resp, "status", 0) or 0)
    if not (200 <= status < 300):
        raise GeoAuditFetchError(f"http_{status}")
    html = _response_text(resp)

    sub_errors: Dict[str, str] = {}

    if robots_txt is None and fetch_robots:
        robots_url = urlparse.urljoin(target_url, "/robots.txt")
        try:
            validate_public_url(robots_url, hosts, resolver=resolver)
            rresp = fetch(robots_url, headers={"Accept": "text/plain"})
            rstatus = int(getattr(rresp, "status", 0) or 0)
            if 200 <= rstatus < 300:
                robots_txt = _response_text(rresp)
            else:
                robots_txt = ""
        except Exception as exc:
            robots_txt = ""
            sub_errors["robots"] = type(exc).__name__

    if llms_txt is None and fetch_llms_txt:
        llms_url = urlparse.urljoin(target_url, "/llms.txt")
        try:
            validate_public_url(llms_url, hosts, resolver=resolver)
            lresp = fetch(llms_url, headers={"Accept": "text/plain"})
            lstatus = int(getattr(lresp, "status", 0) or 0)
            if 200 <= lstatus < 300:
                llms_txt = _response_text(lresp)
            else:
                llms_txt = ""
        except Exception as exc:
            llms_txt = ""
            sub_errors["llms_txt"] = type(exc).__name__

    result = audit_html(
        html, url=target_url, robots_txt=robots_txt, llms_txt=llms_txt,
        mode=mode, crawlers=crawlers,
    )
    if sub_errors:
        result["evidence"]["fetch_errors"] = sub_errors
    return result


def _describe_error(exc: BaseException) -> str:
    if isinstance(exc, SSRFBlocked):
        return f"ssrf_blocked: {exc}"
    if isinstance(exc, GeoAuditFetchError):
        return str(exc)
    if isinstance(exc, (NetworkError, SecurityError)):
        return f"network_error: {type(exc).__name__}"
    return f"error: {type(exc).__name__}"


# --------------------------------------------------------------------------- 모듈

class GeoAuditModule(BaseModule):
    metadata = ModuleMetadata(
        name="geo_audit",
        title="GEO/SEO 경량 감사",
        default_interval_seconds=21600,
        enabled_by_default=False,
        description="robots.txt AI 크롤러 정책·meta·JSON-LD·llms.txt·본문 구조·상대경로를 감사한다.",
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
        targets_state = state.get("targets")
        if not isinstance(targets_state, dict):
            targets_state = {}
            state["targets"] = targets_state

        alerts: List[Alert] = []
        if not cfg["targets"]:
            state["updated_at"] = int(self.now())
            return alerts, state

        redactor = make_redactor(self.env)
        now_ts = self.now()
        notify_initial = bool(cfg["notify_on_initial"])
        allow_hosts = list(cfg["allow_hosts"])
        fetcher = self._fetcher

        for target in cfg["targets"]:
            name = target["name"]
            url = target["url"]
            ts = targets_state.get(name)
            ts = dict(ts) if isinstance(ts, dict) else {}
            prev_hash = ts.get("last_hash")

            error: Optional[str] = None
            try:
                if fetcher is not None:
                    result = audit_url(
                        url, fetcher=fetcher, allow_hosts=allow_hosts, resolver=self.resolver,
                        mode=cfg["mode"], timeout=float(cfg["timeout_seconds"]),
                        max_redirects=int(cfg["max_redirects"]), crawlers=cfg["crawlers"],
                    )
                else:
                    result = audit_url(
                        url, allow_hosts=allow_hosts, resolver=self.resolver,
                        transport=self.transport, mode=cfg["mode"],
                        timeout=float(cfg["timeout_seconds"]),
                        max_redirects=int(cfg["max_redirects"]), crawlers=cfg["crawlers"],
                        max_response_bytes=int(cfg["max_response_bytes"]),
                    )
            except Exception as exc:  # 대상별 실패는 다음 대상에 영향을 주지 않는다.
                error = _describe_error(exc)
                result = {"url": url, "mode": cfg["mode"], "error": error}

            digest = stable_state_hash({"result": result})
            ts["last_checked_at"] = int(now_ts)
            ts["last_hash"] = digest
            ts["last_error"] = error
            if error is None:
                ts["score"] = result.get("score")
                ts["critical_count"] = len(result.get("critical") or [])
                ts["warnings_count"] = len(result.get("warnings") or [])
                ts["last_ok_at"] = int(now_ts)
            else:
                self.log(f"[WARN] geo_audit {name}: {redactor.redact(error)}")

            should_alert = (digest != prev_hash) and (prev_hash is not None or notify_initial)
            if should_alert:
                if error is not None:
                    text = two_line_alert("⚠️ GEO 감사 실패", name, error, url,
                                          {"mode": cfg["mode"]})
                    meta = {"target": name, "error": error}
                else:
                    score = int(result.get("score") or 0)
                    n_critical = len(result.get("critical") or [])
                    n_warnings = len(result.get("warnings") or [])
                    text = two_line_alert(
                        "📊 GEO", name,
                        f"점수 {score}/100 · critical {n_critical} · warnings {n_warnings}",
                        url,
                        {"score": score, "critical": n_critical, "warnings": n_warnings},
                    )
                    meta = {"target": name, "score": score,
                            "critical": n_critical, "warnings": n_warnings}
                text = mask_secrets(text, redactor=redactor)
                alerts.append(Alert(
                    key=f"geo_audit:{name}:{digest[:12]}",
                    text=text,
                    module="geo_audit",
                    meta=meta,
                ))
            targets_state[name] = ts

        state["updated_at"] = int(now_ts)
        state["last_summary"] = {"targets": len(cfg["targets"]), "alerts": len(alerts)}
        self.log(f"[GEO_AUDIT] targets={len(cfg['targets'])} alerts={len(alerts)}")
        return alerts, state

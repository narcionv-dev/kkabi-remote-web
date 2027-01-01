#!/usr/bin/env python3
"""modules/junior_news_html.py — 「주니어 오늘 신문」 정적 HTML 렌더링·아카이브 (2단계).

순수 Python 표준 라이브러리만 사용한다(S21 Termux 구동, 외부 네트워크·패키지 의존 없음).
`junior-news-web` 저장소의 정적 사이트(`index.html` + `issues/YYYY-MM-DD.html`)를
공개 이슈(정답지 제외)로부터 결정적으로 렌더링하고, 전날 호를 아카이브로 옮긴다.

안전 원칙:
  - 모든 외부 문자열은 `html.escape` 로 이스케이프(XSS 차단).
  - 기사 출처 링크는 공개 `https://` URL 만 허용(`is_valid_public_url`).
  - 복습 퀴즈는 문제·보기 라벨만 싣고 정답·해설·점수는 절대 넣지 않는다.
  - 생성 HTML 은 `check_public_html` 자체 검사(answer_key·개인정보·학교명·금칙어)를 통과해야 한다.
"""

from __future__ import annotations

import html
import ipaddress
import re
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple
from urllib.parse import urlsplit

MAX_PUBLIC_TEXT = 1000
MAX_ARCHIVE_LINKS = 10
KOREAN_WEEKDAYS = ("월", "화", "수", "목", "금", "토", "일")
SUNDAY_REVIEW_EDITION = "sunday_review"
ISSUE_PATH_RE = re.compile(r"^(?:issues/)?(\d{4}-\d{2}-\d{2})\.html$")
ARCHIVE_HREF_RE = re.compile(r"^issues/(\d{4}-\d{2}-\d{2})\.html$")
# 학교명 패턴 — '초등학교' 같은 일반어 단독은 막지 않고(수집률 보호), 앞에 이름이 붙은
# 실제 학교명(예: '햇살초등학교')만 차단한다. 특정 학교명은 blocked_terms 로도 막는다.
SCHOOL_TERM_PATTERN = re.compile(r"[가-힣]{2,}(?:초등학교|중학교|고등학교|유치원|어린이집)")
FORBIDDEN_TOKENS = ("answer_key", "answer_index", "answer_text", "correct_answer",
                    "correct_index", "explanation")
# 'explanation' 은 평범한 영어 산문(예: "a clear explanation")에도 쓰이므로,
# JS/JSON 키·속성("explanation": ..., explanation: ..., explanation=...)으로 쓰일 때만 막는다.
_EXPLANATION_KEY_RE = re.compile(r"""["']?explanation["']?\s*[:=]""")
_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_NON_WORD_RE = re.compile(r"[\W_]+", re.UNICODE)
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_PHONE_RE = re.compile(r"(?<!\d)0\d{1,2}[-.\s]?\d{3,4}[-.\s]?\d{4}(?!\d)")
_RRN_RE = re.compile(r"(?<!\d)\d{6}-\d{7}(?!\d)")
_ISO_DATE_RE = re.compile(r"(?<!\d)(\d{4})-(\d{2})-(\d{2})(?!\d)")

# 입력 살균(공개 출력 전) — check_public_html 의 fail-closed 검사(_EMAIL_RE·_PHONE_RE·_RRN_RE)는
# 그대로 두고, 렌더링·정규화 단계에서 개인정보 패턴과 그 주변 라벨/괄호/구두점 잔여물을 미리 제거한다.
_LABELED_EMAIL_RE = re.compile(
    r"(?i)(?<![A-Za-z])(?:e-?mail|mail|contact|contacts?|tips?|press|문의|연락처|이메일|메일|제보)"
    r"\s*[.:：]?\s*[\(\[]?\s*" + _EMAIL_RE.pattern + r"\s*[\)\]]?")
_LABELED_PHONE_RE = re.compile(
    r"(?i)(?<![A-Za-z])(?:tel|phone|mobile|cell|전화|전화번호|휴대폰|연락처)"
    r"\s*[.:：]?\s*[\(\[]?\s*" + _PHONE_RE.pattern + r"\s*[\)\]]?")
_LABELED_RRN_RE = re.compile(
    r"(?i)(?<![A-Za-z])(?:주민번호|주민등록번호|rrn)"
    r"\s*[.:：]?\s*[\(\[]?\s*" + _RRN_RE.pattern + r"\s*[\)\]]?")
_WRAPPED_EMAIL_RE = re.compile(r"[\(\[\{<]\s*" + _EMAIL_RE.pattern + r"\s*[\)\]\}>]")
_WRAPPED_PHONE_RE = re.compile(r"[\(\[\{<]\s*" + _PHONE_RE.pattern + r"\s*[\)\]\}>]")
_WRAPPED_RRN_RE = re.compile(r"[\(\[\{<]\s*" + _RRN_RE.pattern + r"\s*[\)\]\}>]")
_EMPTY_BRACKETS_RE = re.compile(r"\(\s*\)|\[\s*\]|\{\s*\}|<\s*>")

SECTION_META: Dict[str, Tuple[str, str, str]] = {
    # id: (배지 영문, 배지 한글 색, 설명)
    "society": ("soc", "#0b4ea2", "사회와 경제, 두 눈으로 세상을 읽어요."),
    "science": ("sci", "#4c2c92", "우주와 자연의 신비를 함께 풀어 봐요."),
    "sports": ("spt", "#b33a0b", "스포츠와 문화 소식을 만나 봐요."),
    "history": ("his", "#76501a", "오늘과 닮은 역사 속 이야기."),
    "it": ("it", "#0d6b5c", "생활 속 IT와 디지털 이야기."),
    "language": ("lang", "#155e9c", "오늘의 영어·어휘 한 조각."),
}


class PublicHtmlError(ValueError):
    """공개 HTML 생성·검증·아카이브 중 안전 검사를 통과하지 못했을 때."""


# ---------------------------------------------------------------------------
# 공통 유틸
# ---------------------------------------------------------------------------

def is_valid_public_url(value: Any) -> bool:
    """공개 http(s) URL 인지(스킴·호스트·사설/로컬 호스트 거부, DNS 없음)."""
    if not isinstance(value, str):
        return False
    url = value.strip()
    if not url or any(ch.isspace() for ch in url):
        return False
    if any(ch in url for ch in ('"', "'", "<", ">", "\\")):
        return False
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
    except ValueError:
        return False
    if parts.scheme.lower() not in ("http", "https"):
        return False
    if parts.username or parts.password or not host or "." not in host:
        return False
    if host == "localhost" or host.endswith(".local") or host.endswith(".localhost"):
        return False
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None
    if ip is not None and (ip.is_private or ip.is_loopback or ip.is_link_local
                           or ip.is_reserved or ip.is_unspecified or ip.is_multicast):
        return False
    return True


def _safe_public_https(value: Any) -> Optional[str]:
    """공개 https:// URL 일 때만 정규화된 문자열을 돌려준다."""
    if not is_valid_public_url(value):
        return None
    url = str(value).strip()
    try:
        scheme = urlsplit(url).scheme.lower()
    except ValueError:
        return None
    return url if scheme == "https" else None


def _valid_date_str(value: Any) -> Optional[str]:
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        return None
    try:
        datetime.strptime(value, "%Y-%m-%d")
    except ValueError:
        return None
    return value


def _weekday_kr(date_str: str) -> str:
    return KOREAN_WEEKDAYS[datetime.strptime(date_str, "%Y-%m-%d").weekday()]


def _is_sunday(date_str: str) -> bool:
    return datetime.strptime(date_str, "%Y-%m-%d").weekday() == 6


def _date_label(date_str: str) -> str:
    dt = datetime.strptime(date_str, "%Y-%m-%d")
    return f"{dt.year}년 {dt.month}월 {dt.day}일 {_weekday_kr(date_str)}요일"


def strip_private_info(text: str) -> str:
    """공개 출력 전 입력 살균 — 이메일·전화번호·주민등록번호와 주변 잔여물을 제거한다.

    `check_public_html` 의 차단 검사는 그대로 두고, RSS 제목·요약·본문·바이라인을
    정규화·렌더링하기 전에 패턴 자체를 지운다. 라벨(`Email:`·`문의:`·`Tel:` 등)과
    감싸던 괄호(`( )`·`[ ]`·`< >`)가 남으면 함께 지우고, 빈 괄호·중복 구두점을 정리한다.
    """
    if not isinstance(text, str) or not text:
        return text if isinstance(text, str) else ""
    out = _LABELED_EMAIL_RE.sub(" ", text)
    out = _LABELED_PHONE_RE.sub(" ", out)
    out = _LABELED_RRN_RE.sub(" ", out)
    out = _WRAPPED_EMAIL_RE.sub(" ", out)
    out = _WRAPPED_PHONE_RE.sub(" ", out)
    out = _WRAPPED_RRN_RE.sub(" ", out)
    out = _EMAIL_RE.sub(" ", out)
    out = _RRN_RE.sub(" ", out)
    out = _PHONE_RE.sub(" ", out)
    for _ in range(3):
        prev = out
        out = _EMPTY_BRACKETS_RE.sub(" ", out)
        out = re.sub(r"([\(\[])\s*[,;:]\s*", r"\1", out)
        out = re.sub(r"\s*[,;:]\s*([\)\]])", r"\1", out)
        out = re.sub(r"[ \t]+([,.;:!?])", r"\1", out)
        out = re.sub(r",\s*([.!?])", r"\1", out)
        out = re.sub(r"([,;:])(?:\s*[,;:])+", r"\1", out)
        if out == prev:
            break
    out = re.sub(r"^[\s,;:·•|–—-]+", "", out)
    out = re.sub(r"[\s,;:·•|–—-]+$", "", out)
    return out


def _text(value: Any, *, max_length: int = MAX_PUBLIC_TEXT) -> str:
    """표시용 평문 정리(제어문자·개인정보 제거·공백 정리·길이 제한). HTML 이스케이프는 하지 않는다."""
    if value is None or isinstance(value, (dict, list, tuple, set, bool)):
        return ""
    try:
        text = str(value)
    except Exception:  # noqa: BLE001 — 표시 불가 값은 빈 문자열
        return ""
    text = _CTRL_RE.sub(" ", text)
    text = strip_private_info(text)
    text = re.sub(r"\s+", " ", text).strip()
    if max_length and len(text) > max_length:
        text = text[: max(0, max_length - 1)].rstrip() + "…"
    return text


def _esc(value: Any, *, max_length: int = MAX_PUBLIC_TEXT) -> str:
    return html.escape(_text(value, max_length=max_length), quote=True)


def _attr_esc(value: Any) -> str:
    return html.escape(str(value), quote=True)


def _normalize_blocked_text(value: Any) -> str:
    return _NON_WORD_RE.sub("", str(value).casefold())


def _visible_text(html_text: str) -> str:
    """태그·스크립트·스타일을 걷어낸 화면에 보이는 평문."""
    text = re.sub(r"<script\b[^>]*>.*?</script>", " ", html_text, flags=re.S | re.I)
    text = re.sub(r"<style\b[^>]*>.*?</style>", " ", text, flags=re.S | re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    return html.unescape(text)


# ---------------------------------------------------------------------------
# 기존 index.html 메타 추출
# ---------------------------------------------------------------------------

def _meta_content(html_text: str, name: str) -> Optional[str]:
    for tag in re.findall(r"<meta\b[^>]*>", html_text, flags=re.I):
        if not re.search(r'\bname\s*=\s*["\']' + re.escape(name) + r'["\']', tag, flags=re.I):
            continue
        match = re.search(r'\bcontent\s*=\s*["\']([^"\']*)["\']', tag, flags=re.I)
        if match:
            return match.group(1).strip()
    return None


def extract_issue_date(html_text: Any) -> Optional[str]:
    """기존 `index.html` 에서 발행 날짜(`YYYY-MM-DD`)를 추출한다. 없으면 None."""
    if not isinstance(html_text, str) or not html_text.strip():
        return None
    # 1) meta name="issue-date"
    meta = _meta_content(html_text, "issue-date")
    if meta and _valid_date_str(meta):
        return meta
    # 2) 호 아카이브 바의 현재 호(aria-current="page") 문구
    for match in re.finditer(r'<([a-zA-Z][a-zA-Z0-9]*)\b[^>]*\baria-current\s*=\s*["\']page["\'][^>]*>(.*?)</\1\s*>',
                             html_text, flags=re.S | re.I):
        found = _ISO_DATE_RE.search(match.group(2))
        if found and _valid_date_str(found.group(0)):
            return found.group(0)
    # 3) data-issue-date 속성
    attr = re.search(r'\bdata-issue-date\s*=\s*["\'](\d{4}-\d{2}-\d{2})["\']', html_text, flags=re.I)
    if attr and _valid_date_str(attr.group(1)):
        return attr.group(1)
    # 4) <time datetime="YYYY-MM-DD">
    for match in re.finditer(r'<time\b[^>]*\bdatetime\s*=\s*["\'](\d{4}-\d{2}-\d{2})', html_text, flags=re.I):
        if _valid_date_str(match.group(1)):
            return match.group(1)
    # 5) 인라인 퀴즈 스크립트의 id: 'YYYY-MM-DD'
    quiz = re.search(r"const\s+QUIZ\s*=\s*\{[^}]*?\bid\s*:\s*['\"](\d{4}-\d{2}-\d{2})['\"]", html_text, flags=re.S)
    if quiz and _valid_date_str(quiz.group(1)):
        return quiz.group(1)
    # 6) 문서 안의 첫 유효 날짜(폴백)
    for match in _ISO_DATE_RE.finditer(html_text):
        if _valid_date_str(match.group(0)):
            return match.group(0)
    return None


def extract_issue_number(html_text: Any) -> Optional[int]:
    """기존 `index.html` 에서 호수(제NNN호)를 추출한다. 없으면 None."""
    if not isinstance(html_text, str) or not html_text.strip():
        return None
    meta = _meta_content(html_text, "issue-number")
    if meta and re.fullmatch(r"\d{1,6}", meta):
        return int(meta)
    match = re.search(r"제\s*(\d{1,6})\s*호", html_text)
    if match:
        return int(match.group(1))
    return None


def _extract_archive_entries(html_text: str) -> List[Dict[str, Any]]:
    """기존 index.html 호 아카이브 바의 지난 호 링크(`issues/YYYY-MM-DD.html`)를 모은다."""
    entries: Dict[str, Dict[str, Any]] = {}
    for match in re.finditer(
            r'<a\b[^>]*\bhref\s*=\s*["\']\.?/?issues/(\d{4}-\d{2}-\d{2})\.html(?:#[^"\']*)?["\'][^>]*>(.*?)</a>',
            html_text, flags=re.S | re.I):
        date_str = match.group(1)
        if not _valid_date_str(date_str) or date_str in entries:
            continue
        label = html.unescape(re.sub(r"<[^>]+>", " ", match.group(2)))
        num = re.search(r"제\s*(\d{1,6})\s*호", label)
        entries[date_str] = {"date": date_str, "issue_no": int(num.group(1)) if num else None,
                             "href": f"issues/{date_str}.html"}
    return sorted(entries.values(), key=lambda e: e["date"], reverse=True)


# ---------------------------------------------------------------------------
# 전날 호 아카이브 변환
# ---------------------------------------------------------------------------

def _rewrite_asset_path(val: str) -> str:
    """루트 정적 자원 상대 경로를 `../...` 로 바꾼다(중복 변환·외부 URL 금지)."""
    raw = val.strip()
    if not raw or raw.startswith(("#", "/", "//", "http://", "https://", "mailto:", "tel:", "data:", "javascript:")):
        return val
    lower = raw.lower()
    if lower.startswith("../") or lower.startswith("../../"):
        return val
    for prefix in ("assets/", "icons/", "manifest.webmanifest", "sw.js"):
        if lower.startswith("./" + prefix):
            return "../" + raw[2:]
        if lower.startswith(prefix):
            return "../" + raw
    return val


_URL_ATTR_RE = re.compile(r'(?P<lead>\b(?:src|href|poster|data-src)\s*=\s*)(?P<q>["\'])(?P<val>[^"\']*)(?P=q)', re.I)
_SRCSET_RE = re.compile(r'(?P<lead>\b(?:srcset|imagesrcset)\s*=\s*)(?P<q>["\'])(?P<val>[^"\']*)(?P=q)', re.I)
_CSS_URL_RE = re.compile(r'url\(\s*(?P<q>["\']|&quot;|&#39;|)(?P<val>\.?/?assets/[^)"\'&]+)(?P=q)\s*\)', re.I)
_CURRENT_ANCHOR_RE = re.compile(
    r'<a\b[^>]*\baria-current\s*=\s*["\']page["\'][^>]*>.*?</a\s*>', re.S | re.I)


def archive_issue_html(prev_html: str, prev_date: str, latest_href: str = "../index.html") -> str:
    """전날 호 `index.html` 을 `issues/{prev_date}.html` 용 HTML 로 변환한다.

    - `assets/...` → `../assets/...` (이미 `../assets/`·외부 URL 이면 그대로)
    - `issues/X.html` → `./X.html`, `index.html` → `latest_href`(기본 `../index.html`)
    - 현재 호 표시(aria-current="page")는 최신 호 링크로 바꾼다.
    - 같은 입력을 두 번 돌려도 결과가 같은 idempotent 변환이다.
    """
    if not isinstance(prev_html, str):
        raise PublicHtmlError("prev_html must be a string")
    if not _valid_date_str(prev_date):
        raise PublicHtmlError("prev_date must be YYYY-MM-DD")
    href = str(latest_href or "../index.html").strip()
    if not href or any(ch in href for ch in ('"', "'", "<", ">", " ", "\n", "\r", "\t")):
        raise PublicHtmlError("latest_href is not a safe relative link")
    escaped_href = _attr_esc(href)

    out = prev_html

    # 1) 현재 호(aria-current) 링크 → 최신 호 링크
    out = _CURRENT_ANCHOR_RE.sub(
        lambda _m: f'<a class="arc-latest" href="{escaped_href}">← 최신 호 보기</a>', out)

    # 2) 일반 속성(href/src/poster/data-src) 경로 변환
    def _rewrite_attr(match: "re.Match[str]") -> str:
        val = match.group("val")
        stripped = val.strip()
        new = _rewrite_asset_path(val)
        if new == val and not stripped.startswith(("http://", "https://", "//", "#", "mailto:", "tel:", "data:", "javascript:")):
            idx_match = re.fullmatch(r"(?:\./)?index\.html(#[^\s]*)?", stripped)
            issue_match = re.fullmatch(r"(?:\./)?issues/([^#\s]+\.html)(#[^\s]*)?", stripped)
            if idx_match:
                new = href + (idx_match.group(1) or "")
            elif issue_match:
                new = "./" + issue_match.group(1) + (issue_match.group(2) or "")
        return f'{match.group("lead")}{match.group("q")}{new}{match.group("q")}'

    out = _URL_ATTR_RE.sub(_rewrite_attr, out)

    # 3) srcset 경로 변환
    def _rewrite_srcset(match: "re.Match[str]") -> str:
        parts = []
        for candidate in match.group("val").split(","):
            bits = candidate.strip().split()
            if bits:
                bits[0] = _rewrite_asset_path(bits[0])
            parts.append(" ".join(bits))
        return f'{match.group("lead")}{match.group("q")}{", ".join(parts)}{match.group("q")}'

    out = _SRCSET_RE.sub(_rewrite_srcset, out)

    # 4) CSS url(...) 자산 경로 변환
    def _rewrite_css_url(match: "re.Match[str]") -> str:
        val = match.group("val")
        new = val
        if val.lower().startswith("./assets/"):
            new = "../" + val[2:]
        elif val.lower().startswith("assets/"):
            new = "../" + val
        return f"url({match.group('q')}{new}{match.group('q')})"

    out = _CSS_URL_RE.sub(_rewrite_css_url, out)

    # 5) 날짜 메타 보강
    if not _meta_content(out, "issue-date"):
        meta = f'<meta name="issue-date" content="{_attr_esc(prev_date)}">'
        if re.search(r"</head\s*>", out, flags=re.I):
            out = re.sub(r"</head\s*>", lambda m: meta + "\n" + m.group(0), out, count=1, flags=re.I)
        else:
            out = meta + "\n" + out

    # 6) 최신 호로 돌아가는 링크가 보장되지 않으면 상단에 아카이브 바를 넣는다
    if f'href="{escaped_href}"' not in out:
        bar = (f'<div class="archive-bar" role="navigation" aria-label="호 아카이브" '
               f'style="display:flex;flex-wrap:wrap;gap:8px;align-items:center;padding:8px 0;">'
               f'<a class="arc-latest" href="{escaped_href}">← 최신 호 보기</a>'
               f'<span class="arc-note">지난 호 보관함 — {_esc(prev_date)} 발행</span></div>')
        body_match = re.search(r"<body\b[^>]*>", out, flags=re.I)
        if body_match:
            out = out[:body_match.end()] + "\n" + bar + out[body_match.end():]
        else:
            out = bar + "\n" + out
    return out


# ---------------------------------------------------------------------------
# 공개 HTML 렌더링
# ---------------------------------------------------------------------------

_CSS = """\
*,*::before,*::after{box-sizing:border-box}
html{-webkit-text-size-adjust:100%}
body{margin:0;background:#f3eee3;color:#15140f;font-family:"Noto Serif KR","Nanum Myeongjo",Batang,Georgia,serif;line-height:1.7;word-break:keep-all;overflow-wrap:anywhere}
a{color:#073a7c}
.paper{width:100%;max-width:1100px;margin:0 auto;background:#fffdf7;border-top:4px solid #1b1a15;padding:0 clamp(14px,4vw,46px) 28px}
.topline{display:flex;justify-content:space-between;gap:8px 16px;flex-wrap:wrap;padding:12px 0;border-bottom:1px solid #d9d1c0;font:600 12px/1.4 system-ui,sans-serif;color:#6d6659}
.masthead{margin:14px 0 4px;text-align:center;font:900 clamp(30px,8vw,70px)/1.05 "Noto Serif KR",Batang,serif;letter-spacing:-.04em}
.dateline{display:flex;justify-content:space-between;align-items:center;gap:8px 18px;flex-wrap:wrap;border-top:2px solid #1b1a15;border-bottom:1px solid #1b1a15;padding:8px 2px;font:700 14px/1.5 system-ui,sans-serif}
.dateline .badge{display:inline-block;padding:3px 10px;border-radius:999px;background:#073a7c;color:#fff;font-size:12.5px;font-weight:800}
.dateline .badge.sunday{background:#b33a0b}
.archive-bar{display:flex;align-items:center;gap:8px;flex-wrap:wrap;padding:8px 0;border-bottom:1px solid #d9d1c0;font:700 12.5px/1.4 system-ui,sans-serif;color:#6d6659}
.archive-bar .arc-label{font-weight:900;color:#3c382f}
.archive-bar a{display:inline-flex;align-items:center;max-width:100%;padding:4px 10px;border:1px solid #d9d1c0;background:#fff;color:#3c382f;text-decoration:none;font-weight:700;overflow-wrap:anywhere}
.archive-bar a:hover{border-color:#c6d8f0;background:#eaf2fc;color:#073a7c}
.archive-bar a.is-current{background:#15140f;border-color:#15140f;color:#fff}
.paper-nav{display:flex;justify-content:center;gap:6px;flex-wrap:wrap;padding:8px 0;border-bottom:1px solid #d9d1c0}
.paper-nav a{display:inline-flex;align-items:center;padding:6px 12px;border:1px solid #d9d1c0;border-radius:999px;background:#fff;font:700 12.5px/1.2 system-ui,sans-serif;color:#3c382f;text-decoration:none}
.paper-nav a:hover{background:#eaf2fc;border-color:#c6d8f0;color:#073a7c}
main{display:block}
.section{margin:24px 0 0}
.section-head{display:flex;align-items:baseline;gap:10px 14px;flex-wrap:wrap;padding-bottom:6px;border-bottom:2px solid #1b1a15}
.section-head h2{margin:0;font:900 24px/1.25 "Noto Serif KR",Batang,serif}
.section-head .sec-desc{margin:0;font:500 13px/1.5 system-ui,sans-serif;color:#6d6659}
.sec-dot{display:inline-block;width:10px;height:10px;border-radius:50%;margin-right:6px}
.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,290px),1fr));gap:14px;margin-top:14px}
.story{min-width:0;padding:14px 16px;border:1px solid #d9d1c0;border-top:3px solid var(--sec,#15140f);background:#fff}
.story h3{margin:0 0 6px;font:800 19px/1.35 "Noto Serif KR",Batang,serif;overflow-wrap:anywhere}
.story .summary{margin:0 0 8px;font:600 14.5px/1.7 sans-serif;color:#3c382f}
.story .body{margin:0 0 8px;font:400 14px/1.75 serif;color:#3c382f}
.story .src{margin:0;font:600 12px/1.5 system-ui,sans-serif;color:#6d6659;overflow-wrap:anywhere}
.story .src a{word-break:break-all}
.empty{margin:12px 0 0;font:500 13.5px/1.6 system-ui,sans-serif;color:#6d6659}
.joke{margin:24px 0 0;padding:16px 18px;border:2px solid #e5cd8c;background:#fff8e6}
.joke h2{margin:0 0 6px;font:900 21px/1.3 "Noto Serif KR",Batang,serif}
.joke .joke-q{margin:0;font:700 16px/1.6 sans-serif}
.joke .joke-a{margin:6px 0 0;font:900 22px/1.45 "Noto Serif KR",Batang,serif;color:#b33a0b}
.quiz{margin:24px 0 0;padding:16px 18px;border:2px solid #073a7c;background:#eaf2fc}
.quiz h2{margin:0 0 4px;font:900 22px/1.3 "Noto Serif KR",Batang,serif}
.quiz .quiz-note{margin:0 0 10px;font:600 13px/1.6 system-ui,sans-serif;color:#3c382f}
.question{margin:14px 0 0;padding:12px 14px;border:1px solid #c6d8f0;background:#fff;min-width:0}
.question legend{padding:0;font-weight:800}
.q-line{display:inline-flex;gap:8px;flex-wrap:wrap;align-items:center;margin-right:6px;font:700 12px/1.4 system-ui,sans-serif;color:#073a7c}
.q-no{display:inline-flex;align-items:center;justify-content:center;width:22px;height:22px;border-radius:50%;background:#073a7c;color:#fff;font-weight:800}
.q-text{display:block;margin-top:4px;font:700 16px/1.55 sans-serif;overflow-wrap:anywhere}
.options{display:grid;gap:6px;margin-top:8px}
.option{display:flex;align-items:flex-start;gap:8px;padding:6px 8px;border:1px solid #d9d1c0;background:#fff;font:500 14px/1.55 sans-serif;overflow-wrap:anywhere}
.option input{margin-top:4px;flex:none}
.thought{margin:14px 0 0;font:600 14px/1.6 sans-serif}
.thought textarea{display:block;width:100%;max-width:100%;min-height:70px;margin-top:6px;padding:8px;border:1px solid #c6d8f0;font:inherit}
.sources{margin:24px 0 0;padding:12px 0 0;border-top:1px solid #d9d1c0;font:500 12.5px/1.7 system-ui,sans-serif;color:#6d6659}
.sources ul{margin:6px 0 0;padding-left:18px}
.sources a{word-break:break-all}
.footer{margin:18px 0 0;padding:10px 0 0;border-top:1px solid #d9d1c0;font:500 12px/1.6 system-ui,sans-serif;color:#6d6659;text-align:center}
@media (max-width:390px){
  .paper{padding-left:14px;padding-right:14px}
  .masthead{font-size:30px}
  .section-head h2{font-size:21px}
  .story{padding:12px}
  .joke,.quiz{padding:12px}
  .question{padding:10px}
}
@media print{body{background:#fff}.paper{border-top:0;padding:0}.paper-nav,.archive-bar{display:none}}
"""


def _normalize_archive_entries(entries: Optional[Sequence[Any]], current_date: str,
                               max_links: int = MAX_ARCHIVE_LINKS) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    seen = set()
    for entry in entries or ():
        if isinstance(entry, str):
            entry = {"date": entry}
        if not isinstance(entry, dict):
            continue
        date_str = _valid_date_str(entry.get("date"))
        if not date_str or date_str == current_date or date_str in seen:
            continue
        raw_no = entry.get("issue_no", entry.get("issue_number"))
        issue_no: Optional[int] = None
        if isinstance(raw_no, int) and not isinstance(raw_no, bool) and raw_no > 0:
            issue_no = raw_no
        elif isinstance(raw_no, str) and raw_no.strip().isdigit():
            issue_no = int(raw_no.strip())
        href = entry.get("href", entry.get("url"))
        if not isinstance(href, str) or not ARCHIVE_HREF_RE.fullmatch(href.strip()):
            href = f"issues/{date_str}.html"
        else:
            href = href.strip()
        seen.add(date_str)
        out.append({"date": date_str, "issue_no": issue_no, "href": href})
    out.sort(key=lambda e: e["date"], reverse=True)
    return out[: max(0, int(max_links))]


def _render_archive_bar(issue_date: str, issue_number: Optional[int],
                        archive_entries: List[Dict[str, Any]]) -> str:
    current_label = f"오늘 · 제{issue_number}호 ({issue_date} {_weekday_kr(issue_date)}요일)" \
        if issue_number else f"오늘 · {issue_date} {_weekday_kr(issue_date)}요일"
    parts = ['<div class="archive-bar" role="navigation" aria-label="호 아카이브">',
             '<span class="arc-label">📚 호 아카이브</span>',
             f'<a href="index.html" class="is-current" aria-current="page">{_esc(current_label, max_length=80)}</a>']
    for entry in archive_entries:
        d = entry["date"]
        no = entry.get("issue_no")
        label = (f"지난 호 · 제{no}호 ({d} {_weekday_kr(d)}요일) →" if no
                 else f"지난 호 · {d} {_weekday_kr(d)}요일 →")
        parts.append(f'<a href="{_attr_esc(entry["href"])}">{_esc(label, max_length=80)}</a>')
    if not archive_entries:
        parts.append('<span class="arc-note">첫 호예요</span>')
    parts.append("</div>")
    return "\n".join(parts)


def _render_article(art: Dict[str, Any], section_color: str) -> str:
    headline = _esc(art.get("headline") or art.get("title"), max_length=200)
    summary = _esc(art.get("summary"), max_length=MAX_PUBLIC_TEXT)
    body_raw = art.get("body")
    body = _esc(body_raw, max_length=MAX_PUBLIC_TEXT)
    out = [f'<article class="story" style="--sec:{section_color}">',
           f"<h3>{headline}</h3>"]
    if summary:
        out.append(f'<p class="summary">{summary}</p>')
    if body and body != summary:
        out.append(f'<p class="body">{body}</p>')
    urls: List[str] = []
    raw_urls = art.get("source_urls")
    candidates: List[Any] = []
    if isinstance(raw_urls, (list, tuple)):
        candidates.extend(raw_urls)
    if art.get("source_url"):
        candidates.append(art.get("source_url"))
    for cand in candidates:
        safe = _safe_public_https(cand)
        if safe and safe not in urls:
            urls.append(safe)
    if urls:
        source_name = _esc(art.get("source_name"), max_length=60) or "출처"
        links = " · ".join(
            f'<a href="{_attr_esc(u)}" target="_blank" rel="noopener noreferrer nofollow">원문 보기</a>'
            for u in urls[:2])
        out.append(f'<p class="src">{source_name} {links}</p>')
    out.append("</article>")
    return "\n".join(out)


def _render_quiz(quiz: Dict[str, Any], sunday_review: bool) -> str:
    questions = quiz.get("questions") if isinstance(quiz.get("questions"), list) else []
    title = "🏆 일요일 주간 복습 — 가족과 함께 맞혀 보기" if sunday_review else "오늘의 퀴즈 — 가족과 함께 풀어 보기"
    heading_id = "quizTitle"
    parts = ['<section id="quiz" class="quiz" aria-labelledby="quizTitle">',
             f'<h2 id="{heading_id}">{_esc(title, max_length=80)}</h2>',
             '<p class="quiz-note">보기를 고르고 가족과 함께 기사를 다시 읽으며 맞혀 보세요.</p>']
    for i, q in enumerate(questions):
        if not isinstance(q, dict):
            continue
        qid_raw = str(q.get("id") or f"q{i + 1}")
        qid = re.sub(r"[^a-zA-Z0-9_-]", "", qid_raw) or f"q{i + 1}"
        qtype = str(q.get("type") or "")
        type_label = "객관식" if qtype == "multiple_choice" else ("OX" if qtype == "ox" else "질문")
        prompt = _esc(q.get("prompt"), max_length=MAX_PUBLIC_TEXT)
        parts.append(f'<fieldset class="question" data-qid="{_attr_esc(qid)}">')
        parts.append(f'<legend><span class="q-line"><span class="q-no">{i + 1}</span>'
                     f'<span class="q-type">{type_label}</span></span>'
                     f'<span class="q-text">{prompt}</span></legend>')
        parts.append('<div class="options">')
        if qtype == "multiple_choice":
            choices = q.get("choices") if isinstance(q.get("choices"), list) else []
            for j, choice in enumerate(choices[:6]):
                parts.append(
                    f'<label class="option"><input type="radio" name="{_attr_esc(qid)}" value="{j}">'
                    f'<span>{_esc(choice, max_length=200)}</span></label>')
        elif qtype == "ox":
            for val, label in (("O", "맞아요"), ("X", "아니에요")):
                parts.append(
                    f'<label class="option"><input type="radio" name="{_attr_esc(qid)}" value="{val}">'
                    f'<span>{val} · {label}</span></label>')
        parts.append("</div>")
        parts.append("</fieldset>")
    thought = quiz.get("thought")
    if isinstance(thought, dict) and thought.get("prompt"):
        max_len = thought.get("max_length")
        max_attr = f' maxlength="{int(max_len)}"' if isinstance(max_len, int) and max_len > 0 else ""
        parts.append('<label class="thought">' + _esc(thought.get("prompt"), max_length=300)
                     + f'<textarea rows="3"{max_attr} aria-label="생각 적기"></textarea></label>')
    parts.append("</section>")
    return "\n".join(parts)


def render_issue_html(public_issue: Dict[str, Any], *, issue_number: Optional[int] = None,
                      archive_entries: Optional[Sequence[Any]] = None,
                      max_archive_links: int = MAX_ARCHIVE_LINKS,
                      blocked_terms: Sequence[str] = ()) -> str:
    """공개 이슈(정답지 제외)로 `junior-news-web/index.html` 전체 HTML 을 만든다.

    - 모든 외부 문자열은 `html.escape` 로 이스케이프한다.
    - 출처 링크는 공개 https:// URL 만 싣는다.
    - 복습 퀴즈는 라벨만 싣고 정답·해설·점수는 넣지 않는다.
    - 생성 결과는 `check_public_html` 자체 검사를 통과하지 못하면 `PublicHtmlError`.
    """
    if not isinstance(public_issue, dict):
        raise PublicHtmlError("public_issue must be an object")
    issue_date = _valid_date_str(public_issue.get("date"))
    if not issue_date:
        raise PublicHtmlError("public_issue.date must be YYYY-MM-DD")
    if issue_number is not None:
        if isinstance(issue_number, bool) or not isinstance(issue_number, int) or issue_number <= 0:
            raise PublicHtmlError("issue_number must be a positive integer")
    sunday = _is_sunday(issue_date)
    sunday_review = sunday and (public_issue.get("edition") == SUNDAY_REVIEW_EDITION
                                or bool(public_issue.get("sunday_review")))
    date_label = _date_label(issue_date)
    weekday = _weekday_kr(issue_date)
    entries = _normalize_archive_entries(archive_entries, issue_date, max_archive_links)

    title_bits = ["주니어 오늘 신문", date_label]
    if issue_number:
        title_bits.append(f"제{issue_number}호")
    page_title = " · ".join(title_bits)
    summary_lines = [s for s in (public_issue.get("summary_lines") or [])
                     if isinstance(s, str) and s.strip()] if isinstance(public_issue.get("summary_lines"), list) else []
    description = _text(" ".join(summary_lines[:2]) or public_issue.get("title") or page_title, max_length=180)

    badge = ("🏆 일요일 주간 복습 특별판" if sunday_review
             else ("일요일 주간 복습" if sunday else f"{weekday}요일 아침판"))
    badge_cls = "badge sunday" if sunday else "badge"

    parts: List[str] = [
        "<!doctype html>",
        '<html lang="ko">',
        "<head>",
        '<meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">',
        '<meta name="theme-color" content="#fffdf7">',
        f'<meta name="issue-date" content="{issue_date}">',
        (f'<meta name="issue-number" content="{issue_number}">' if issue_number else ""),
        f'<meta name="description" content="{_esc(description, max_length=200)}">',
        f"<title>{_esc(page_title, max_length=120)}</title>",
        "<style>",
        _CSS,
        "</style>",
        "</head>",
        "<body>",
        '<a class="skip-link" href="#quiz" style="position:absolute;left:-9999px">퀴즈로 바로가기</a>',
        '<div class="paper">',
        '<header>',
        '<div class="topline"><span>우리 가족이 함께 만드는 초등 종합 아침 신문</span>'
        f'<span>{_esc(date_label, max_length=40)} · {_esc(badge, max_length=30)}</span></div>',
        f'<h1 class="masthead">주니어 오늘 신문</h1>',
        '<div class="dateline">'
        f'<span class="date"><time datetime="{issue_date}">{_esc(date_label, max_length=40)}</time></span>'
        + (f"<span>제{issue_number}호</span>" if issue_number else "")
        + f'<span class="{badge_cls}">{_esc(badge, max_length=30)}</span>'
        "</div>",
        _render_archive_bar(issue_date, issue_number, entries),
        '<nav class="paper-nav" aria-label="지면 바로가기"><a href="#top">전체</a>'
        + "".join(
            f'<a href="#sec-{_attr_esc(str(sec.get("id") or ""))}">{_esc(sec.get("name") or sec.get("id"), max_length=20)}</a>'
            for sec in (public_issue.get("sections") or []) if isinstance(sec, dict))
        + '<a href="#game">🎮 게임</a><a href="#quiz">퀴즈</a></nav>',
        "</header>",
        '<main id="top">',
    ]

    sections = public_issue.get("sections") if isinstance(public_issue.get("sections"), list) else []
    for sec in sections:
        if not isinstance(sec, dict):
            continue
        sid_raw = str(sec.get("id") or "")
        sid = re.sub(r"[^a-zA-Z0-9_-]", "", sid_raw) or "section"
        name = _esc(sec.get("name") or sid, max_length=40)
        _cls, color, desc = SECTION_META.get(sid_raw, ("", "#15140f", ""))
        parts.append(f'<section id="sec-{_attr_esc(sid)}" class="section">')
        parts.append(f'<div class="section-head"><h2><span class="sec-dot" style="background:{color}"></span>{name}</h2>'
                     + (f'<p class="sec-desc">{_esc(desc, max_length=80)}</p>' if desc else "")
                     + "</div>")
        articles = sec.get("articles") if isinstance(sec.get("articles"), list) else []
        if articles:
            parts.append('<div class="cards">')
            for art in articles:
                if isinstance(art, dict) and (art.get("headline") or art.get("title")):
                    parts.append(_render_article(art, color))
            parts.append("</div>")
        else:
            parts.append('<p class="empty">오늘은 이 분야 기사가 없어요.</p>')
        parts.append("</section>")

    # 게임 코너
    game = public_issue.get("game_news") if isinstance(public_issue.get("game_news"), dict) else {}
    game_items = [it for it in (game.get("items") or []) if isinstance(it, dict) and it.get("headline")] \
        if isinstance(game.get("items"), list) else []
    if game_items:
        parts.append('<section id="game" class="section">')
        parts.append(f'<div class="section-head"><h2><span class="sec-dot" style="background:#0d6b5c"></span>'
                     f'{_esc(game.get("title") or "게임 정보", max_length=40)}</h2></div>')
        parts.append('<div class="cards">')
        for item in game_items:
            parts.append(_render_article(item, "#0d6b5c"))
        parts.append("</div></section>")

    # 오늘의 아재개그 (질문·답 모두 웃음 코너 — 퀴즈 정답과 무관)
    joke = public_issue.get("daily_joke") if isinstance(public_issue.get("daily_joke"), dict) else {}
    joke_q = _esc(joke.get("question"), max_length=200)
    joke_a = _esc(joke.get("answer"), max_length=200)
    if joke_q or joke_a:
        parts.append('<section id="joke" class="joke">')
        parts.append("<h2>😄 오늘의 아재개그</h2>")
        if joke_q:
            parts.append(f'<p class="joke-q">Q. {joke_q}</p>')
        if joke_a:
            parts.append(f'<p class="joke-a">A. {joke_a}</p>')
        parts.append("</section>")

    # 가족 복습 퀴즈 — 라벨만, 정답·해설·점수 없음
    quiz = public_issue.get("quiz") if isinstance(public_issue.get("quiz"), dict) else None
    if quiz is not None:
        parts.append(_render_quiz(quiz, sunday_review))

    # 출처
    sources = [s for s in (public_issue.get("sources") or []) if isinstance(s, dict)] \
        if isinstance(public_issue.get("sources"), list) else []
    source_lines = []
    for src in sources:
        url = _safe_public_https(src.get("url"))
        name = _esc(src.get("name"), max_length=60)
        if url and name:
            source_lines.append(
                f'<li>{name} — <a href="{_attr_esc(url)}" target="_blank" rel="noopener noreferrer nofollow">'
                f"{_esc(url, max_length=200)}</a></li>")
    if source_lines:
        parts.append('<aside class="sources"><b>오늘 기사를 모은 곳</b><ul>' + "".join(source_lines) + "</ul></aside>")

    parts.append(f'<footer class="footer">주니어 오늘 신문 · {_esc(date_label, max_length=40)}'
                 + (f" · 제{issue_number}호" if issue_number else "") + "</footer>")
    parts.append("</main>")
    parts.append("</div>")
    parts.append("</body>")
    parts.append("</html>")
    parts = [p for p in parts if p]
    out = "\n".join(parts) + "\n"

    problems = check_public_html(out, blocked_terms=blocked_terms)
    if problems:
        raise PublicHtmlError("; ".join(problems[:3]))
    return out


# ---------------------------------------------------------------------------
# 공개 HTML 안전 검사
# ---------------------------------------------------------------------------

def check_public_html(html_text: Any, *, answer_key: Optional[Dict[str, Any]] = None,
                      blocked_terms: Sequence[str] = (), private_terms: Sequence[str] = ()) -> List[str]:
    """생성된 공개 HTML 에 answer_key·정답 해설·개인정보·학교명·금칙어가 없는지 검사한다.

    반환값은 문제 목록(빈 목록이면 통과).
    """
    problems: List[str] = []
    if not isinstance(html_text, str):
        return ["html must be a string"]
    lowered = html_text.lower()
    for idx, token in enumerate(FORBIDDEN_TOKENS, 1):
        if token == "explanation":
            if _EXPLANATION_KEY_RE.search(lowered):
                problems.append(f"forbidden token: {token} [#{idx}:{token[:3]}]")
        elif token in lowered:
            problems.append(f"forbidden token: {token} [#{idx}:{token[:3]}]")

    visible = _visible_text(html_text)
    if isinstance(answer_key, dict):
        answers = answer_key.get("answers") if isinstance(answer_key.get("answers"), dict) else {}
        for qid, item in answers.items():
            if isinstance(item, dict):
                explanation = item.get("explanation")
                if isinstance(explanation, str):
                    text = _text(explanation, max_length=400)
                    if len(text) >= 8 and (text in visible or html.escape(text) in html_text):
                        problems.append(f"answer explanation leaked: {qid}")

    folded_visible = _normalize_blocked_text(visible)
    for raw_term in blocked_terms or ():
        if isinstance(raw_term, str) and raw_term.strip():
            norm = _normalize_blocked_text(raw_term)
            if norm and norm in folded_visible:
                problems.append(f"blocked term: {raw_term.strip()}")
    for match in SCHOOL_TERM_PATTERN.finditer(visible):
        problems.append(f"school name pattern: {match.group(0)}")

    if _EMAIL_RE.search(visible):
        problems.append("private info: email")
    if _PHONE_RE.search(visible):
        problems.append("private info: phone")
    if _RRN_RE.search(visible):
        problems.append("private info: resident number")
    for term in private_terms or ():
        if isinstance(term, str) and term.strip() and term.strip() in visible:
            problems.append("private info: private term")
    # 중복 제거(순서 유지)
    deduped: List[str] = []
    for p in problems:
        if p not in deduped:
            deduped.append(p)
    return deduped


# ---------------------------------------------------------------------------
# 저장소 디렉터리에 호 적용(아카이브 이동 포함)
# ---------------------------------------------------------------------------

def _scan_issue_files(repo: Path, max_links: int) -> List[Dict[str, Any]]:
    issues_dir = repo / "issues"
    if not issues_dir.is_dir():
        return []
    found: List[Dict[str, Any]] = []
    for path in issues_dir.glob("*.html"):
        date_str = _valid_date_str(path.stem)
        if not date_str:
            continue
        no: Optional[int] = None
        try:
            no = extract_issue_number(path.read_text(encoding="utf-8", errors="replace"))
        except OSError:
            no = None
        found.append({"date": date_str, "issue_no": no, "href": f"issues/{date_str}.html"})
    found.sort(key=lambda e: e["date"], reverse=True)
    return found[: max(0, int(max_links))]


def apply_issue_to_repo_dir(repo_dir: Any, public_issue: Dict[str, Any], *,
                            issue_number: Optional[int] = None,
                            max_archive_links: int = MAX_ARCHIVE_LINKS,
                            blocked_terms: Sequence[str] = ()) -> Dict[str, Any]:
    """저장소 디렉터리의 `index.html` 을 새 호로 바꾸고, 전날 호는 `issues/` 로 옮긴다.

    - 기존 index.html 날짜가 새 호보다 이전이면 `issues/{prev_date}.html` 로 아카이브(이미 있으면 덮어쓰지 않음).
    - 같은 날짜면 아카이브하지 않고, 내용이 같으면 아무것도 쓰지 않는다(idempotent).
    - 기존 index.html 이 새 호보다 미래 날짜면 건드리지 않고 skipped_older 로 돌려준다.
    """
    if not isinstance(public_issue, dict):
        raise PublicHtmlError("public_issue must be an object")
    issue_date = _valid_date_str(public_issue.get("date"))
    if not issue_date:
        raise PublicHtmlError("public_issue.date must be YYYY-MM-DD")
    if isinstance(max_archive_links, bool) or not isinstance(max_archive_links, int) or not (1 <= max_archive_links <= 50):
        raise PublicHtmlError("max_archive_links must be an integer 1..50")
    repo = Path(repo_dir)
    if not repo.is_dir():
        raise PublicHtmlError("repo_dir does not exist")

    index_path = repo / "index.html"
    prev_html: Optional[str] = None
    prev_date: Optional[str] = None
    prev_no: Optional[int] = None
    prev_entries: List[Dict[str, Any]] = []
    if index_path.exists():
        prev_html = index_path.read_text(encoding="utf-8", errors="strict")
        prev_date = extract_issue_date(prev_html)
        if prev_date is None:
            raise PublicHtmlError("existing index.html 에서 발행 날짜를 찾지 못했습니다")
        prev_no = extract_issue_number(prev_html)
        prev_entries = _extract_archive_entries(prev_html)

    if issue_number is not None:
        if isinstance(issue_number, bool) or not isinstance(issue_number, int) or issue_number <= 0:
            raise PublicHtmlError("issue_number must be a positive integer")
        resolved_no = issue_number
    elif prev_no is not None and prev_date != issue_date:
        resolved_no = prev_no + 1
    elif prev_no is not None:
        resolved_no = prev_no
    else:
        resolved_no = 1

    base_result: Dict[str, Any] = {
        "changed": False, "status": "unchanged", "issue_date": issue_date,
        "issue_number": resolved_no, "prev_date": prev_date,
        "index_path": str(index_path), "archived": None,
        "archive_entries": [], "files": [],
    }

    if prev_html is not None and prev_date is not None and prev_date > issue_date:
        return {**base_result, "status": "skipped_older",
                "archive_entries": _normalize_archive_entries(prev_entries, issue_date, max_archive_links)}

    files: List[str] = []
    archived: Optional[Dict[str, Any]] = None
    entries_source: List[Dict[str, Any]] = list(prev_entries)

    if prev_html is not None and prev_date is not None and prev_date < issue_date:
        issues_dir = repo / "issues"
        issues_dir.mkdir(parents=True, exist_ok=True)
        archive_rel = f"issues/{prev_date}.html"
        archive_path = repo / archive_rel
        created = False
        if not archive_path.exists():
            archived_html = archive_issue_html(prev_html, prev_date, latest_href="../index.html")
            problems = check_public_html(archived_html, blocked_terms=blocked_terms)
            # 아카이브 원문은 이미 공개돼 있던 이전 호 — answer_key 금지 토큰만 엄격히 확인한다.
            strict = [p for p in problems if p.startswith("forbidden token:")]
            if strict:
                raise PublicHtmlError("; ".join(strict[:3]))
            archive_path.write_text(archived_html, encoding="utf-8")
            files.append(archive_rel)
            created = True
        archived = {"date": prev_date, "path": archive_rel, "created": created}
        entries_source.append({"date": prev_date, "issue_no": prev_no, "href": archive_rel})
    elif prev_html is None:
        entries_source = _scan_issue_files(repo, max_archive_links)

    entries = _normalize_archive_entries(entries_source, issue_date, max_archive_links)
    new_html = render_issue_html(public_issue, issue_number=resolved_no, archive_entries=entries,
                                 max_archive_links=max_archive_links, blocked_terms=blocked_terms)

    if prev_html is not None and new_html == prev_html:
        return {**base_result, "archive_entries": entries, "archived": archived}

    index_path.write_text(new_html, encoding="utf-8")
    files.append("index.html")
    status = "updated" if (prev_html is not None and prev_date == issue_date) else "written"
    return {**base_result, "changed": True, "status": status,
            "archive_entries": entries, "archived": archived, "files": files}

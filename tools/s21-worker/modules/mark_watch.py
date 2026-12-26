#!/usr/bin/env python3
"""modules/mark_watch.py — 아이옵트 누진마크 게시판(eyeopt.co.kr/xe/pal2) 새 글 감시 모듈.

약관·개인정보 원칙 (eyeopt.co.kr 이용약관 제21조 · 2026-12-26 팀 합의):
- 목록 페이지에서 **글 번호(ID) · 각인 코드 후보(제목의 짧은 ASCII 토큰) · 출처 URL · 작성일**만 뽑는다.
- 게시글 본문 · 작성자 닉네임 · 사진은 읽지도, 저장하지도, 알림에 싣지도 않는다.
  (`td.author` 는 파서가 아예 수집하지 않는다.)
- 폴링 1회에 목록 GET 1번(재시도 없음). 기본 간격 21600초(6시간) 미만은 설정 오류로 거부하고,
  `interval_overrides` 로도 6시간 아래로 낮출 수 없으며, `state.last_fetch_at` 기준 6시간 하드 쿨다운을 건다.
- `state` 에는 이미 본 글 ID 목록(`seen_ids`, 최근 200개 상한)과 마지막 GET 시각(`last_fetch_at`, UTC epoch)만 보관한다.
- 첫 실행(baseline)은 현재 목록 ID만 기록하고 알림 0건. 이후 새 글만 `확인 필요` 1줄 알림.
- 새 글 ID 는 텔레그램 발송이 성공한 뒤 `on_alerts_sent` 에서 `seen_ids` 에 추가한다(실패 시 다음 폴링 재시도).
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

from security import NetworkError, SSRFBlocked, follow_safe_request

try:
    from .base import Alert, BaseModule, ModuleConfigError, ModuleError, ModuleMetadata
    from .formatting import make_redactor, mask_secrets
except ImportError:  # pragma: no cover
    from modules.base import Alert, BaseModule, ModuleConfigError, ModuleError, ModuleMetadata
    from modules.formatting import make_redactor, mask_secrets

VERSION = "0.1.0"
KST = timezone(timedelta(hours=9))

DEFAULT_URL = "https://www.eyeopt.co.kr/xe/pal2"
DEFAULT_ALLOW_HOSTS: List[str] = ["www.eyeopt.co.kr", "eyeopt.co.kr"]
CANONICAL_BASE_URL = "https://www.eyeopt.co.kr/xe/pal2/"
HREF_ALLOWED_HOSTS = frozenset({"www.eyeopt.co.kr", "eyeopt.co.kr"})

SEEN_IDS_LIMIT = 200
MIN_INTERVAL_SECONDS = 21600
MAX_CANDIDATES = 5
MAX_CANDIDATE_CHARS = 6
MAX_RESPONSE_BYTES = 2_000_000

DEFAULTS: Dict[str, Any] = {
    "enabled": False,
    "url": DEFAULT_URL,
    "allow_hosts": list(DEFAULT_ALLOW_HOSTS),
    "interval_seconds": MIN_INTERVAL_SECONDS,
    "request_timeout_seconds": 15,
    "max_redirects": 3,
    "max_alerts_per_poll": 10,
    "max_response_bytes": MAX_RESPONSE_BYTES,
}

_ID_PATH_RE = re.compile(r"^/xe/pal2/(\d{1,20})/?$")
_DATE_RE = re.compile(r"^\d{4}\.\d{2}\.\d{2}$")
# 제목에서 각인 코드 후보가 될 수 있는 짧은 ASCII 토큰(한글에 바로 붙어 있어도 분리).
_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9])[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*(?![A-Za-z0-9])")


class FetchError(ModuleError):
    """목록 페이지 가져오기·해석 실패."""


def load_module_config(raw: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    cfg: Dict[str, Any] = dict(DEFAULTS)
    cfg["allow_hosts"] = list(DEFAULTS["allow_hosts"])
    if isinstance(raw, dict):
        cfg.update(raw)

    url = cfg.get("url")
    if not isinstance(url, str) or not url.strip():
        raise ModuleConfigError("config value url must be a non-empty string")
    cfg["url"] = url.strip()

    allow = cfg.get("allow_hosts")
    if (not isinstance(allow, list) or not allow
            or not all(isinstance(host, str) and host.strip() for host in allow)):
        raise ModuleConfigError("config value allow_hosts must be a non-empty list of strings")
    cfg["allow_hosts"] = [host.strip() for host in allow]

    for key, minimum in (("request_timeout_seconds", 1), ("max_alerts_per_poll", 0),
                         ("max_response_bytes", 1024)):
        value = cfg.get(key)
        if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
            raise ModuleConfigError(f"config value must be an integer >= {minimum}: {key}")

    interval = cfg.get("interval_seconds")
    if isinstance(interval, bool) or not isinstance(interval, int) or interval < MIN_INTERVAL_SECONDS:
        raise ModuleConfigError(
            f"config value interval_seconds must be an integer >= {MIN_INTERVAL_SECONDS} "
            "(저속 감시 — 6시간 미만 금지)")

    max_redirects = cfg.get("max_redirects")
    if isinstance(max_redirects, bool) or not isinstance(max_redirects, int) \
            or not (0 <= max_redirects <= 5):
        raise ModuleConfigError("config value max_redirects must be an integer 0..5")

    if "enabled" in cfg and not isinstance(cfg.get("enabled"), bool):
        raise ModuleConfigError("config value must be true/false: enabled")
    return cfg


# ---------------------------------------------------------------------------
# 파서 (2026-12-26 https://www.eyeopt.co.kr/xe/pal2 실제 HTML 로 검증한 구조)
# ---------------------------------------------------------------------------
# XpressEngine 게시판 목록 표:
#   <table class="bd_lst bd_tb_lst bd_tb">
#     <tbody>
#       <tr class="notice"> … 고정 공지(제외) … </tr>
#       <tr>
#         <td class="no">36</td>
#         <td class="cate">마크</td>
#         <td class="title">
#           <a href="https://www.eyeopt.co.kr/xe/pal2/4156592" class="hx"> 제목 </a>
#           <a href="https://www.eyeopt.co.kr/xe/pal2/4156592#4156592_comment" class="replyNum">1</a>
#         </td>
#         <td class="author">…</td>   ← 수집하지 않음
#         <td class="time" title="12:53">2026.12.22</td>
#         <td class="m_no">27</td>
#       </tr>
#     </tbody>
#   </table>

def _doc_id_from_href(href: str) -> Optional[str]:
    """게시글 링크에서 글 번호(document_srl)만 뽑는다. 댓글(#fragment)·쿼리·외부 호스트는 거부."""
    if not href:
        return None
    try:
        parts = urlsplit(href)
    except ValueError:
        return None
    if parts.fragment or parts.query:
        return None
    if parts.scheme or parts.netloc:
        if parts.scheme.lower() != "https":
            return None
        if (parts.hostname or "").lower() not in HREF_ALLOWED_HOSTS:
            return None
    match = _ID_PATH_RE.match(parts.path or "")
    return match.group(1) if match else None


class _Pal2ListParser(HTMLParser):
    """`table.bd_lst` 안의 게시글 행에서 번호·제목(후보 추출용)·작성일만 읽는다."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.rows: List[Dict[str, Any]] = []
        self._table_stack: List[bool] = []
        self._row: Optional[Dict[str, Any]] = None
        self._cell_tokens: frozenset = frozenset()
        self._in_title_link = False
        self._title_buf: List[str] = []

    # -- HTMLParser hooks ---------------------------------------------------
    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        attr = {str(k).lower(): (v or "") for k, v in attrs}
        if tag == "table":
            self._table_stack.append("bd_lst" in attr.get("class", "").split())
            return
        if tag == "tr":
            self._finish_row()
            if self._table_stack and self._table_stack[-1]:
                self._row = {
                    "notice": "notice" in attr.get("class", "").split(),
                    "no": "",
                    "date": "",
                    "doc_id": None,
                    "title": "",
                }
            return
        row = self._row
        if row is None:
            return
        if tag == "td":
            self._cell_tokens = frozenset(attr.get("class", "").split())
            return
        if (tag == "a" and not row["notice"] and row["doc_id"] is None
                and "title" in self._cell_tokens):
            doc_id = _doc_id_from_href(attr.get("href", "").strip())
            if doc_id:
                row["doc_id"] = doc_id
                self._in_title_link = True
                self._title_buf = []

    def handle_endtag(self, tag: str) -> None:
        if tag == "table":
            if self._table_stack:
                self._table_stack.pop()
            return
        if tag == "tr":
            self._finish_row()
            return
        row = self._row
        if row is None:
            return
        if tag == "a" and self._in_title_link:
            self._in_title_link = False
            row["title"] = " ".join("".join(self._title_buf).split())
            self._title_buf = []
            return
        if tag == "td":
            self._cell_tokens = frozenset()

    def handle_data(self, data: str) -> None:
        row = self._row
        if row is None:
            return
        if self._in_title_link:
            self._title_buf.append(data)
            return
        if "no" in self._cell_tokens:
            row["no"] += data
        elif "time" in self._cell_tokens:
            row["date"] += data
        # td.author 등 나머지 칸은 읽지 않는다.

    def close(self) -> None:
        super().close()
        self._finish_row()

    # -- 내부 ---------------------------------------------------------------
    def _finish_row(self) -> None:
        row = self._row
        self._row = None
        self._in_title_link = False
        self._title_buf = []
        self._cell_tokens = frozenset()
        if not row or row["notice"] or not row["doc_id"]:
            return
        if " ".join(row["no"].split()) == "공지":
            return
        date_text = " ".join(row["date"].split())
        date = date_text if _DATE_RE.match(date_text) else ""
        doc_id = row["doc_id"]
        self.rows.append({
            "id": doc_id,
            "url": f"{CANONICAL_BASE_URL}{doc_id}",
            "date": date,
            "candidates": extract_mark_candidates(row["title"]),
        })


def extract_mark_candidates(title: Any, *, limit: int = MAX_CANDIDATES) -> List[str]:
    """제목에서 각인 코드로 보일 수 있는 짧은 ASCII 토큰만 추출한다(순서 유지·중복 제거).

    - 숫자만 있는 토큰(도수·두께 등)은 제외, ASCII 영문자를 하나 이상 포함해야 한다.
    - 길이 MAX_CANDIDATE_CHARS 초과 토큰은 제외, 최대 limit 개.
    """
    out: List[str] = []
    seen = set()
    for match in _TOKEN_RE.finditer(str(title or "")):
        token = match.group(0)
        if not token or len(token) > MAX_CANDIDATE_CHARS:
            continue
        if not any(ch.isascii() and ch.isalpha() for ch in token):
            continue
        key = token.casefold()
        if key in seen:
            continue
        seen.add(key)
        out.append(token)
        if len(out) >= limit:
            break
    return out


def parse_articles(html: Any) -> List[Dict[str, Any]]:
    """목록 HTML 에서 게시글 요약 목록(`id`·`url`·`date`·`candidates` 만)을 돌려준다."""
    parser = _Pal2ListParser()
    parser.feed(str(html or ""))
    parser.close()
    out: List[Dict[str, Any]] = []
    seen = set()
    for row in parser.rows:
        if row["id"] in seen:
            continue
        seen.add(row["id"])
        out.append(row)
    return out


# ---------------------------------------------------------------------------
# 가져오기 (1회 GET · 재시도 없음 · SSRF 가드)
# ---------------------------------------------------------------------------

def fetch_list_html(config: Dict[str, Any], transport: Any, *,
                    resolver: Any = None) -> str:
    headers = {
        "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.5",
        "User-Agent": f"s21-worker-mark-watch/{VERSION} (read-only; low-rate)",
    }
    try:
        _final, resp = follow_safe_request(
            config["url"], allow_hosts=config["allow_hosts"], transport=transport,
            method="GET", headers=headers, timeout=float(config["request_timeout_seconds"]),
            max_redirects=int(config["max_redirects"]), resolver=resolver,
            max_bytes=int(config["max_response_bytes"]),
        )
    except SSRFBlocked as exc:
        raise FetchError(f"ssrf blocked: {exc}") from None
    except NetworkError as exc:
        raise FetchError(f"network error ({type(exc).__name__})") from None
    except Exception as exc:
        raise FetchError(f"request failed: {type(exc).__name__}") from None
    status = int(resp.status)
    if not (200 <= status < 300):
        raise FetchError(f"HTTP {status}")
    return resp.text()


def normalize_doc_id(value: Any) -> str:
    if isinstance(value, bool):
        return ""
    if isinstance(value, int):
        return str(value) if 0 < value < 10 ** 20 else ""
    if isinstance(value, str):
        text = value.strip()
        if text.isdigit() and len(text) <= 20:
            return text
    return ""


def format_article_alert(article: Dict[str, Any], redactor: Any = None) -> str:
    """`확인 필요` 1줄 알림 — 번호·작성일·각인 후보·출처 URL 만 담는다(본문·닉네임·사진 없음)."""
    doc_id = normalize_doc_id(article.get("id"))
    date = str(article.get("date") or "").strip() or "날짜 미상"
    candidates = [str(c) for c in (article.get("candidates") or []) if str(c).strip()]
    candidate_text = ", ".join(candidates) if candidates else "없음"
    url = article.get("url") or f"{CANONICAL_BASE_URL}{doc_id}"
    text = (
        f"[확인 필요] 🔎 누진마크 새 글 #{doc_id} · {date} · "
        f"각인 후보: {candidate_text} · {url} · 본문·닉네임·사진 미수집"
    )
    return mask_secrets(text, redactor=redactor)


class MarkWatchModule(BaseModule):
    metadata = ModuleMetadata(
        name="mark_watch",
        title="아이옵트 누진마크 게시판 새 글 감시",
        default_interval_seconds=MIN_INTERVAL_SECONDS,
        enabled_by_default=False,
        description="eyeopt.co.kr/xe/pal2 새 글의 ID·각인 후보·작성일·URL 만 확인 필요 알림으로 알린다"
                    "(본문·닉네임·사진 미수집, 기본 비활성).",
    )

    def interval_seconds(self, config: Optional[Dict[str, Any]],
                         override: Optional[int] = None) -> int:
        """6시간(21600초) 하한은 `interval_overrides` 로도 낮출 수 없다."""
        return max(int(super().interval_seconds(config, override)), MIN_INTERVAL_SECONDS)

    def check(self, config: Optional[Dict[str, Any]],
              state: Optional[Dict[str, Any]]) -> Tuple[List[Alert], Dict[str, Any]]:
        cfg = load_module_config(self.module_config(config))
        state = self.copy_state(state)
        now = self.now()

        # 하드 쿨다운: 오버라이드 등 간격 설정과 무관하게 마지막 실제 GET 에서
        # 6시간(21600초) 미만이면 네트워크 GET 0회 · 기존 state 그대로.
        last_fetch = state.get("last_fetch_at")
        if (isinstance(last_fetch, (int, float)) and not isinstance(last_fetch, bool)
                and last_fetch > 0):
            elapsed = now - float(last_fetch)
            if elapsed < MIN_INTERVAL_SECONDS:
                remaining = int(MIN_INTERVAL_SECONDS - max(0.0, elapsed))
                self.log(f"[MARK_WATCH] cooldown — next fetch in {remaining}s (no request)")
                return [], state

        seen: List[str] = []
        prev_seen = state.get("seen_ids")
        if isinstance(prev_seen, list):
            for item in prev_seen:
                doc_id = normalize_doc_id(item)
                if doc_id and doc_id not in seen:
                    seen.append(doc_id)
            seen = seen[:SEEN_IDS_LIMIT]
        # seen_ids 가 없거나 비어 있으면 baseline: 현재 목록만 기록하고 알림 0건(폭탄 방지).
        baseline = not seen

        state["last_fetch_at"] = now  # 실제 HTTP GET 시도 시각(UTC epoch)
        try:
            html = fetch_list_html(cfg, self.transport, resolver=self.resolver)
            articles = parse_articles(html)
            if not articles:
                raise FetchError("no article rows parsed (pal2 list layout changed?)")
        except (FetchError, ValueError) as exc:
            self.log(f"[ERROR] mark_watch: {exc}")
            raise ModuleError(str(exc)) from None

        page_ids = [row["id"] for row in articles]
        if baseline:
            state["seen_ids"] = page_ids[:SEEN_IDS_LIMIT]
            self.log(f"[MARK_WATCH] baseline {len(page_ids)} article(s) — alerts=0")
            return [], state

        seen_set = set(seen)
        new_articles = [row for row in articles if row["id"] not in seen_set]
        cap = int(cfg["max_alerts_per_poll"])
        to_alert = new_articles[:cap] if cap > 0 else new_articles
        if len(new_articles) > len(to_alert):
            self.log(f"[WARN] mark_watch max_alerts_per_poll={cap}: "
                     f"{len(new_articles) - len(to_alert)} new article(s) deferred to next poll")

        redactor = make_redactor(self.env)
        alerts = [
            Alert(
                key=f"mark_watch:{row['id']}",
                text=format_article_alert(row, redactor=redactor),
                module="mark_watch",
                meta={"doc_id": row["id"], "date": row.get("date", ""),
                      "candidates": list(row.get("candidates") or [])},
            )
            for row in to_alert
        ]
        # 새 글 ID 는 아직 seen_ids 에 넣지 않는다 — 텔레그램 발송 성공 시 on_alerts_sent 에서 추가.
        state["seen_ids"] = seen
        stamp = datetime.fromtimestamp(self.now(), tz=KST).strftime("%Y-%m-%d %H:%M")
        self.log(f"{stamp} KST | mark_watch articles={len(articles)} "
                 f"new={len(new_articles)} alerts={len(alerts)}")
        return alerts, state

    def on_alerts_sent(self, state: Dict[str, Any], alerts: List[Alert]) -> None:
        """발송이 끝난 알림의 글 ID 만 `seen_ids` 앞쪽에 추가한다(최근 200개 상한)."""
        merged: List[str] = []
        for alert in alerts or []:
            doc_id = normalize_doc_id((getattr(alert, "meta", None) or {}).get("doc_id"))
            if doc_id and doc_id not in merged:
                merged.append(doc_id)
        prev = state.get("seen_ids")
        if isinstance(prev, list):
            for item in prev:
                doc_id = normalize_doc_id(item)
                if doc_id and doc_id not in merged:
                    merged.append(doc_id)
        state["seen_ids"] = merged[:SEEN_IDS_LIMIT]

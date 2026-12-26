#!/usr/bin/env python3
"""modules/mark_diff.py — 아이옵트 누진마크 새 글의 각인 후보를 `/mark/` 공개 데이터와 자동 대조하는 모듈.

- 입력: `mark_watch` 와 같은 아이옵트 게시판(pal2) 목록에서 **글 번호 · 작성일 · 각인 후보(제목의 짧은 ASCII 토큰) ·
  URL** 만 `modules/mark_watch.parse_articles` 로 받는다(본문·닉네임·사진은 읽지도, 저장하지도 않는다).
- 대조: `https://narcionv-dev.github.io/kkabi-office/mark/` 의 공개 JS 데이터(2026-12-27 라이브 확인)
  - `markings.js` (국내 3,883 · 해외 11,093 · 공식 확인 2,228)
  - `dio-official-2026.js` · `hoya-2026-kr.js` · `hoya-amplitude-20260401.js` · `essilor-nikon-2026-kr.js`
  의 각인 코드를 정규화(NFKC · 소문자 · `0`↔`O` · `1`↔`I` · 공백/기호 제거)한 집합과 후보를 맞춰
  `registered`(등재) / `unregistered_candidate`(미등록 후보) 로 나눈다.
- 알림: **신규 미등록 후보만** 2줄 알림. 이미 본 후보 코드(`state.seen_ids`, 최근 200개)와
  등재된 후보는 알림하지 않는다. 새 미등록 후보 코드는 텔레그램 발송이 성공한 뒤 `on_alerts_sent` 에서 기록한다.
- 부담 최소화:
  - 최소 주기 6시간(21600초) 하한(`interval_seconds` 클램프 · `interval_overrides` 도 무시)과
    `state.last_fetch_at` 기준 6시간 하드 쿨다운.
  - 새 후보가 없으면 `/mark/` 데이터는 받지 않는다(목록 GET 1회만).
  - `/mark/` 데이터는 소스별 `ETag`/`Last-Modified` 조건부 GET(304)과 SHA-256 비교로 다시 파싱하지 않으며,
    마지막으로 받은 코드 집합을 zlib+base64 로 압축해 `state.sources[url].z` 에 보관한다(304 면 그것을 사용).
  - 모든 요청은 security.py SSRF 가드(HTTPS · allow_hosts · DNS · 리다이렉트 매 홉 · 응답 크기 상한 <= 8MB)를 통과한다.
- 외부 호출 없이 테스트할 수 있도록 `fetcher(url, headers, *, timeout, allow_hosts, max_redirects, max_bytes,
  resolver) -> HttpResponse` 를 주입할 수 있다.
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
import unicodedata
import zlib
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional, Set, Tuple
from urllib.parse import urlsplit

from security import NetworkError, SSRFBlocked, follow_safe_request

try:
    from .base import Alert, BaseModule, ModuleConfigError, ModuleError, ModuleMetadata
    from .formatting import make_redactor, mask_secrets
    from .mark_watch import parse_articles
except ImportError:  # pragma: no cover
    from modules.base import Alert, BaseModule, ModuleConfigError, ModuleError, ModuleMetadata
    from modules.formatting import make_redactor, mask_secrets
    from modules.mark_watch import parse_articles

VERSION = "0.1.0"
KST = timezone(timedelta(hours=9))

MARK_BASE_URL = "https://narcionv-dev.github.io/kkabi-office/mark/"
DEFAULT_LIST_URL = "https://www.eyeopt.co.kr/xe/pal2"
CANONICAL_LIST_URL = "https://www.eyeopt.co.kr/xe/pal2/"
DEFAULT_DATA_URLS: List[str] = [
    MARK_BASE_URL + name
    for name in (
        "markings.js",
        "dio-official-2026.js",
        "hoya-2026-kr.js",
        "hoya-amplitude-20260401.js",
        "essilor-nikon-2026-kr.js",
    )
]
DEFAULT_ALLOW_HOSTS: List[str] = ["narcionv-dev.github.io", "www.eyeopt.co.kr", "eyeopt.co.kr"]

MIN_INTERVAL_SECONDS = 21600
SEEN_IDS_LIMIT = 200
MAX_RESPONSE_BYTES_LIMIT = 8 * 1024 * 1024
DEFAULT_MAX_RESPONSE_BYTES = MAX_RESPONSE_BYTES_LIMIT
MAX_CACHED_REGISTRY_BYTES = 2 * 1024 * 1024

DEFAULTS: Dict[str, Any] = {
    "enabled": False,
    "interval_seconds": MIN_INTERVAL_SECONDS,
    "list_url": DEFAULT_LIST_URL,
    "data_urls": list(DEFAULT_DATA_URLS),
    "allow_hosts": list(DEFAULT_ALLOW_HOSTS),
    "request_timeout_seconds": 15,
    "max_redirects": 3,
    "max_alerts_per_poll": 10,
    "max_response_bytes": DEFAULT_MAX_RESPONSE_BYTES,
    "baseline_alerts": False,
}


class FetchError(ModuleError):
    """목록·`/mark/` 데이터 가져오기·해석 실패."""


def load_module_config(raw: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    cfg: Dict[str, Any] = dict(DEFAULTS)
    cfg["data_urls"] = list(DEFAULTS["data_urls"])
    cfg["allow_hosts"] = list(DEFAULTS["allow_hosts"])
    if isinstance(raw, dict):
        cfg.update(raw)

    list_url = cfg.get("list_url")
    if not isinstance(list_url, str) or not list_url.strip():
        raise ModuleConfigError("config value list_url must be a non-empty string")
    cfg["list_url"] = list_url.strip()

    data_urls = cfg.get("data_urls")
    if (not isinstance(data_urls, list) or not data_urls
            or not all(isinstance(url, str) and url.strip() for url in data_urls)):
        raise ModuleConfigError("config value data_urls must be a non-empty list of strings")
    cfg["data_urls"] = [url.strip() for url in data_urls]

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
    if cfg["max_response_bytes"] > MAX_RESPONSE_BYTES_LIMIT:
        raise ModuleConfigError(
            f"config value max_response_bytes must be <= {MAX_RESPONSE_BYTES_LIMIT} (8MB)")

    interval = cfg.get("interval_seconds")
    if isinstance(interval, bool) or not isinstance(interval, int) or interval < MIN_INTERVAL_SECONDS:
        raise ModuleConfigError(
            f"config value interval_seconds must be an integer >= {MIN_INTERVAL_SECONDS} "
            "(저속 감시 — 6시간 미만 금지)")

    max_redirects = cfg.get("max_redirects")
    if isinstance(max_redirects, bool) or not isinstance(max_redirects, int) \
            or not (0 <= max_redirects <= 5):
        raise ModuleConfigError("config value max_redirects must be an integer 0..5")

    for key in ("enabled", "baseline_alerts"):
        if not isinstance(cfg.get(key), bool):
            raise ModuleConfigError(f"config value must be true/false: {key}")
    return cfg


# ---------------------------------------------------------------------------
# 각인 코드 정규화 · `/mark/` 데이터 파서
# ---------------------------------------------------------------------------

_LOOKALIKE = str.maketrans({"0": "o", "1": "i"})
_NON_CODE_RE = re.compile(r"[^0-9a-z]+")
_MULTI_CODE_RE = re.compile(r"[,/]")
_ASSIGN_RE = re.compile(r"window\.([A-Z][A-Z0-9_]*)\s*=\s*")


def normalize_code(value: Any) -> str:
    """각인 코드 비교용 최소 정규화 — NFKC(전각→반각) · 소문자 · 0↔O · 1↔I · 공백/기호 제거."""
    if value is None or isinstance(value, bool):
        return ""
    text = unicodedata.normalize("NFKC", str(value)).strip().lower()
    return _NON_CODE_RE.sub("", text.translate(_LOOKALIKE))


def _add_codes(value: Any, out: Set[str]) -> None:
    """`RC1, RC2` 처럼 쉼표·슬래시로 여러 코드가 적힌 값도 낱개로 나눠 넣는다."""
    if value is None:
        return
    for part in _MULTI_CODE_RE.split(str(value)):
        key = normalize_code(part)
        if key:
            out.add(key)


def _collect_mark_fields(item: Any, out: Set[str]) -> None:
    if not isinstance(item, dict):
        return
    for field in ("ns", "ax"):
        values = item.get(field)
        if isinstance(values, list):
            for value in values:
                _add_codes(value, out)
    for field in ("tx", "mk", "mark"):
        _add_codes(item.get(field), out)


def _collect_codes(name: str, obj: Any, out: Set[str]) -> None:
    if name == "OPTICIAN_MARKINGS_KR" and isinstance(obj, dict):
        for row in obj.get("r") or []:
            if isinstance(row, list) and len(row) > 5:
                _add_codes(row[5], out)          # r = [브랜드, 제품명, 굴절률, 가격, 누진대, 각인]
        return
    if name == "OPTICIAN_MARKINGS" and isinstance(obj, list):
        for item in obj:
            _collect_mark_fields(item, out)
        return
    if name == "OPTICIAN_MARKINGS_OFFICIAL" and isinstance(obj, dict):
        for key in obj.keys():                    # `출처|제조사|제품명|비측각인`
            _add_codes(str(key).rsplit("|", 1)[-1], out)
        return
    if isinstance(obj, dict):
        rows = obj.get("rows")
        if isinstance(rows, list):
            for row in rows:
                _collect_mark_fields(row, out)
        adds = obj.get("adds")
        if isinstance(adds, list):
            for row in adds:
                if not isinstance(row, dict):
                    continue
                key = row.get("key")              # 호야 앰플리튜드 카탈로그 key[4] = 각인
                if isinstance(key, list) and key:
                    _add_codes(key[-1], out)
                _collect_mark_fields(row, out)


def extract_registry_codes(text: Any) -> Set[str]:
    """`/mark/` 공개 JS(`window.NAME = {...}`) 에서 각인 코드 정규화 키 집합을 뽑는다."""
    source = str(text or "")
    out: Set[str] = set()
    for match in _ASSIGN_RE.finditer(source):
        idx = match.end()
        while idx < len(source) and source[idx].isspace():
            idx += 1
        try:
            obj, _end = json.JSONDecoder().raw_decode(source, idx)
        except ValueError:
            continue
        _collect_codes(match.group(1), obj, out)
    return out


def encode_codes(codes: Set[str]) -> str:
    """코드 집합을 state 에 보관할 zlib+base64 문자열로 줄인다."""
    blob = "\n".join(sorted(codes)).encode("utf-8")
    return base64.b64encode(zlib.compress(blob, 9)).decode("ascii")


def decode_codes(token: Any) -> Optional[Set[str]]:
    if not isinstance(token, str) or not token:
        return None
    try:
        raw = base64.b64decode(token.encode("ascii"), validate=True)
        decoder = zlib.decompressobj()
        blob = decoder.decompress(raw, MAX_CACHED_REGISTRY_BYTES + 1)
        if len(blob) > MAX_CACHED_REGISTRY_BYTES or not decoder.eof:
            return None
        text = blob.decode("utf-8")
    except Exception:
        return None
    codes = {line for line in text.split("\n") if line}
    return codes or None


# ---------------------------------------------------------------------------
# 후보 · 알림 문구
# ---------------------------------------------------------------------------

def collect_candidates(articles: List[Dict[str, Any]]) -> List[Dict[str, str]]:
    """`parse_articles` 결과에서 (글 번호 · 후보 코드 · URL · 작성일) 만 꺼낸다(후보 코드 기준 중복 제거)."""
    out: List[Dict[str, str]] = []
    seen: Set[str] = set()
    for row in articles or []:
        doc_id = str(row.get("id") or "")
        url = str(row.get("url") or "")
        date = str(row.get("date") or "")
        for code in row.get("candidates") or []:
            key = normalize_code(code)
            if not key or key in seen:
                continue
            seen.add(key)
            out.append({"doc_id": doc_id, "code": str(code).strip(), "key": key,
                        "date": date, "url": url})
    return out


def classify_candidates(candidates: List[Dict[str, str]],
                        registry: Set[str]) -> Tuple[List[Tuple[Dict[str, str], str]], List[Dict[str, str]]]:
    """각 후보를 `registered`(등재) 와 `unregistered_candidate`(미등록 후보) 로 나눈다."""
    registered: List[Tuple[Dict[str, str], str]] = []
    unregistered: List[Dict[str, str]] = []
    for candidate in candidates:
        if candidate["key"] in registry:
            registered.append((candidate, "registered"))
        else:
            unregistered.append(candidate)
    return registered, unregistered


def format_candidate_alert(candidate: Dict[str, Any], redactor: Any = None) -> str:
    """2줄 알림 — 미등록 후보 코드 · 글 번호 · 작성일 · URL 만 담는다(본문·닉네임·사진 없음)."""
    code = str(candidate.get("code") or "").strip() or "?"
    doc_id = str(candidate.get("doc_id") or "").strip()
    date = str(candidate.get("date") or "").strip() or "날짜 미상"
    url = str(candidate.get("url") or "").strip() or f"{CANONICAL_LIST_URL}{doc_id}"
    text = (
        f"[확인 필요] 🔎 누진마크 미등록 후보 {code} — /mark/ 미등재\n"
        f"아이옵트 #{doc_id} · {date} · {url} · 본문·닉네임·사진 미수집"
    )
    return mask_secrets(text, redactor=redactor)


def _header(resp: Any, name: str) -> str:
    headers = getattr(resp, "headers", None)
    if not isinstance(headers, dict):
        return ""
    lower = name.lower()
    for key, value in headers.items():
        if str(key).lower() == lower and value is not None:
            return str(value).strip()
    return ""


def _body_bytes(resp: Any) -> bytes:
    body = getattr(resp, "body", b"")
    if isinstance(body, (bytes, bytearray)):
        return bytes(body)
    if isinstance(body, str):
        return body.encode("utf-8")
    return b""


def _url_allowed(url: str, allow_hosts: List[str]) -> bool:
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    if parts.scheme.lower() != "https" or parts.port not in (None, 443):
        return False
    allowed = {host.strip().lower() for host in allow_hosts}
    return (parts.hostname or "").lower() in allowed


def _clean_seen(value: Any) -> List[str]:
    out: List[str] = []
    if isinstance(value, list):
        for item in value:
            key = normalize_code(item)
            if key and key not in out:
                out.append(key)
    return out[:SEEN_IDS_LIMIT]


def _merge_seen(prev: Any, new_keys: Any) -> List[str]:
    """새 키를 앞에 두고 최근 SEEN_IDS_LIMIT(200) 개만 남긴다."""
    merged: List[str] = []
    for item in list(new_keys or []) + list(prev or []):
        key = normalize_code(item)
        if key and key not in merged:
            merged.append(key)
        if len(merged) >= SEEN_IDS_LIMIT:
            break
    return merged


class MarkDiffModule(BaseModule):
    metadata = ModuleMetadata(
        name="mark_diff",
        title="아이옵트 누진마크 후보 /mark/ 자동 대조",
        default_interval_seconds=MIN_INTERVAL_SECONDS,
        enabled_by_default=False,
        description="아이옵트 누진마크 게시판의 새 각인 후보를 /mark/ 공개 데이터와 대조해 "
                    "미등록 후보만 알린다(본문·닉네임·사진 미수집, 기본 비활성).",
    )

    def __init__(self, env: Optional[Dict[str, Any]] = None, *,
                 transport: Any = None, now_fn: Optional[Callable[[], float]] = None,
                 log: Optional[Callable[[str], None]] = None,
                 resolver: Optional[Callable[[str, int], List[str]]] = None,
                 fetcher: Optional[Callable[..., Any]] = None) -> None:
        super().__init__(env, transport=transport, now_fn=now_fn, log=log, resolver=resolver)
        self.fetcher = fetcher

    def interval_seconds(self, config: Optional[Dict[str, Any]],
                         override: Optional[int] = None) -> int:
        """6시간(21600초) 하한은 `interval_overrides` 로도 낮출 수 없다."""
        return max(int(super().interval_seconds(config, override)), MIN_INTERVAL_SECONDS)

    # ---------------------------------------------------------------- 요청
    def _default_fetch(self, url: str, headers: Dict[str, str], *, timeout: float,
                       allow_hosts: List[str], max_redirects: int, max_bytes: int,
                       resolver: Any) -> Any:
        _final, resp = follow_safe_request(
            url, allow_hosts=allow_hosts, transport=self.transport, method="GET",
            headers=headers, timeout=timeout, max_redirects=max_redirects,
            max_bytes=max_bytes, resolver=resolver,
        )
        return resp

    def _request(self, url: str, headers: Dict[str, str], cfg: Dict[str, Any]) -> Any:
        if not _url_allowed(url, cfg["allow_hosts"]):
            raise FetchError("ssrf blocked: url must be https and host in allow_hosts")
        fetcher = self.fetcher or self._default_fetch
        try:
            return fetcher(
                url, headers, timeout=float(cfg["request_timeout_seconds"]),
                allow_hosts=list(cfg["allow_hosts"]),
                max_redirects=int(cfg["max_redirects"]),
                max_bytes=int(cfg["max_response_bytes"]),
                resolver=self.resolver,
            )
        except ModuleError:
            raise
        except SSRFBlocked as exc:
            raise FetchError(f"ssrf blocked: {exc}") from None
        except NetworkError as exc:
            raise FetchError(f"network error ({type(exc).__name__})") from None
        except Exception as exc:
            raise FetchError(f"request failed: {type(exc).__name__}") from None

    def _fetch_list(self, cfg: Dict[str, Any]) -> str:
        headers = {
            "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.5",
            "User-Agent": f"s21-worker-mark-diff/{VERSION} (read-only; low-rate)",
        }
        resp = self._request(cfg["list_url"], headers, cfg)
        status = int(resp.status)
        if not (200 <= status < 300):
            raise FetchError(f"HTTP {status}")
        body = _body_bytes(resp)
        if len(body) > cfg["max_response_bytes"]:
            raise FetchError("response larger than allowed")
        return body.decode("utf-8", errors="replace")

    def _fetch_source(self, url: str, entry: Dict[str, str], cfg: Dict[str, Any],
                      *, conditional: bool = True) -> Any:
        headers = {
            "Accept": "application/javascript,text/javascript;q=0.9,*/*;q=0.5",
            "User-Agent": f"s21-worker-mark-diff/{VERSION} (read-only; low-rate)",
        }
        if conditional:
            if entry.get("etag"):
                headers["If-None-Match"] = entry["etag"]
            if entry.get("last_modified"):
                headers["If-Modified-Since"] = entry["last_modified"]
        return self._request(url, headers, cfg)

    @staticmethod
    def _apply_validators(entry: Dict[str, str], resp: Any, *, keep_missing: bool) -> None:
        etag = _header(resp, "etag")
        last_modified = _header(resp, "last-modified")
        if etag:
            entry["etag"] = etag
        elif not keep_missing:
            entry.pop("etag", None)
        if last_modified:
            entry["last_modified"] = last_modified
        elif not keep_missing:
            entry.pop("last_modified", None)

    def _load_registry(self, cfg: Dict[str, Any],
                       state: Dict[str, Any]) -> Tuple[Set[str], Dict[str, Dict[str, str]]]:
        """`/mark/` 소스들을 조건부 GET 으로 받아 등재 코드 정규화 키 집합을 돌려준다."""
        prev_sources = state.get("sources") if isinstance(state.get("sources"), dict) else {}
        sources: Dict[str, Dict[str, str]] = {}
        registry: Set[str] = set()
        for url in cfg["data_urls"]:
            prev = prev_sources.get(url) if isinstance(prev_sources.get(url), dict) else {}
            entry: Dict[str, str] = {
                key: prev[key] for key in ("etag", "last_modified", "sha256", "z")
                if isinstance(prev.get(key), str) and prev.get(key)
            }
            resp = self._fetch_source(url, entry, cfg)
            status = int(resp.status)
            if status == 304:
                codes = decode_codes(entry.get("z"))
                if codes is not None:
                    self._apply_validators(entry, resp, keep_missing=True)
                    sources[url] = entry
                    registry |= codes
                    continue
                # 조건부 304 인데 캐시가 없으면 조건 헤더 없이 1회 다시 받는다.
                resp = self._fetch_source(url, {}, cfg, conditional=False)
                status = int(resp.status)
            if not (200 <= status < 300):
                raise FetchError(f"HTTP {status}")
            body = _body_bytes(resp)
            if len(body) > cfg["max_response_bytes"]:
                raise FetchError("response larger than allowed")
            sha = hashlib.sha256(body).hexdigest()
            codes = decode_codes(entry.get("z")) if entry.get("sha256") == sha else None
            if codes is None:
                codes = extract_registry_codes(body.decode("utf-8", errors="replace"))
                if not codes:
                    raise FetchError(f"no mark codes parsed: {url.rsplit('/', 1)[-1]}")
                entry["z"] = encode_codes(codes)
            self._apply_validators(entry, resp, keep_missing=False)
            entry["sha256"] = sha
            sources[url] = entry
            registry |= codes
        if not registry:
            raise FetchError("empty mark registry")
        return registry, sources

    # ---------------------------------------------------------------- 실행
    def check(self, config: Optional[Dict[str, Any]],
              state: Optional[Dict[str, Any]]) -> Tuple[List[Alert], Dict[str, Any]]:
        cfg = load_module_config(self.module_config(config))
        state = self.copy_state(state)
        now = self.now()

        # 하드 쿨다운: 간격 설정·오버라이드와 무관하게 마지막 실제 GET 에서
        # 6시간(21600초) 미만이면 네트워크 요청 0회 · 기존 state 그대로.
        last_fetch = state.get("last_fetch_at")
        if (isinstance(last_fetch, (int, float)) and not isinstance(last_fetch, bool)
                and last_fetch > 0):
            elapsed = now - float(last_fetch)
            if elapsed < MIN_INTERVAL_SECONDS:
                remaining = int(MIN_INTERVAL_SECONDS - max(0.0, elapsed))
                self.log(f"[MARK_DIFF] cooldown — next fetch in {remaining}s (no request)")
                return [], state

        seen = _clean_seen(state.get("seen_ids"))
        baseline = not seen and not state.get("baseline_done")

        state["last_fetch_at"] = now  # 실제 HTTP GET 시도 시각(UTC epoch)
        try:
            html = self._fetch_list(cfg)
            articles = parse_articles(html)
            if not articles:
                raise FetchError("no article rows parsed (pal2 list layout changed?)")
            candidates = collect_candidates(articles)
        except (FetchError, ValueError) as exc:
            self.log(f"[ERROR] mark_diff: {exc}")
            raise ModuleError(str(exc)) from None

        if baseline and not cfg["baseline_alerts"]:
            state["baseline_done"] = True
            state["seen_ids"] = _merge_seen([], [c["key"] for c in candidates])
            self.log(f"[MARK_DIFF] baseline {len(candidates)} candidate(s) — alerts=0")
            return [], state

        state["baseline_done"] = True
        seen_set = set(seen)
        fresh: List[Dict[str, str]] = []
        for candidate in candidates:
            if candidate["key"] in seen_set:
                continue
            seen_set.add(candidate["key"])
            fresh.append(candidate)
        if not fresh:
            state["seen_ids"] = seen
            self.log(f"[MARK_DIFF] candidates={len(candidates)} new=0 alerts=0")
            return [], state

        try:
            registry, sources = self._load_registry(cfg, state)
        except FetchError as exc:
            self.log(f"[ERROR] mark_diff: {exc}")
            raise ModuleError(str(exc)) from None

        state["sources"] = sources
        state["registry_count"] = len(registry)

        registered, unregistered = classify_candidates(fresh, registry)
        registered_keys = [candidate["key"] for candidate, _status in registered]
        seen = _merge_seen(seen, registered_keys)

        cap = int(cfg["max_alerts_per_poll"])
        to_alert = unregistered[:cap] if cap > 0 else unregistered
        if len(unregistered) > len(to_alert):
            self.log(f"[WARN] mark_diff max_alerts_per_poll={cap}: "
                     f"{len(unregistered) - len(to_alert)} unregistered candidate(s) deferred")

        redactor = make_redactor(self.env)
        alerts = [
            Alert(
                key=f"mark_diff:{candidate['key']}",
                text=format_candidate_alert(candidate, redactor=redactor),
                module="mark_diff",
                meta={"code": candidate["code"], "key": candidate["key"],
                      "status": "unregistered_candidate",
                      "doc_id": candidate["doc_id"], "date": candidate["date"],
                      "url": candidate["url"]},
            )
            for candidate in to_alert
        ]
        # 미등록 후보 키는 아직 seen_ids 에 넣지 않는다 — 텔레그램 발송 성공 시 on_alerts_sent 에서 추가.
        state["seen_ids"] = seen
        stamp = datetime.fromtimestamp(self.now(), tz=KST).strftime("%Y-%m-%d %H:%M")
        self.log(f"{stamp} KST | mark_diff candidates={len(candidates)} new={len(fresh)} "
                 f"registered={len(registered_keys)} unregistered={len(unregistered)} "
                 f"alerts={len(alerts)} registry={len(registry)}")
        return alerts, state

    def on_alerts_sent(self, state: Dict[str, Any], alerts: List[Alert]) -> None:
        """발송이 끝난 미등록 후보 키만 `seen_ids` 앞쪽에 추가한다(최근 200개 상한)."""
        keys = [str((getattr(alert, "meta", None) or {}).get("key") or "") for alert in alerts or []]
        keys = [key for key in keys if key]
        if keys:
            state["seen_ids"] = _merge_seen(state.get("seen_ids"), keys)

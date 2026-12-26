#!/usr/bin/env python3
"""modules/kakao_place.py — 카카오맵 장소 검색 모듈 (온디맨드 `/place` 전용 · 기본 비활성).

- `https://dapi.kakao.com/v2/local/search/keyword.json` 를 GET 해서 카카오맵 장소를 검색한다.
  헤더 `Authorization: KakaoAK <KAKAO_REST_API_KEY>` · timeout 기본 8초 · `size` 기본 5(최대 15).
  표준 라이브러리만 사용(외부 의존성 0개 · HTTPS/allow_hosts SSRF 가드 경유).
- API 키는 `.env` 의 `KAKAO_REST_API_KEY`(`/setkey kakao <REST_API_KEY>`)에서 읽는다.
- 정기 `check()` 는 네트워크 0회 no-op — 감시/알림 없음. 텔레그램 `/place <검색어>` 온디맨드 명령 전용이며,
  모듈 토글(`enabled`)과 무관하게 키가 설정돼 있으면 `/place` 가 동작한다.
- 키 미설정·HTTP 401/403/429·timeout·network 오류는 예외 없이 안내 문자열로 돌려준다.
- API 키(`KakaoAK ...` 포함)는 로그·예외·응답 어디에도 남기지 않는다(SecretRedactor + 마스킹).

`enrich_place_dict(place, items)` 는 맛아(food-archive-android) 백업 JSON 항목의 빈 필드만
카카오 검색 결과로 채우는 순수 함수다(기존 값은 절대 덮어쓰지 않는다).
"""

from __future__ import annotations

import difflib
import re
from typing import Any, Callable, Dict, List, Optional
from urllib import parse as urlparse

from security import NetworkError, SSRFBlocked, follow_safe_request

try:
    from .base import BaseModule, ModuleConfigError, ModuleError, ModuleMetadata
    from .formatting import make_redactor, mask_secrets
except ImportError:  # pragma: no cover
    from modules.base import BaseModule, ModuleConfigError, ModuleError, ModuleMetadata
    from modules.formatting import make_redactor, mask_secrets

VERSION = "0.1.0"
KEY_ENV = "KAKAO_REST_API_KEY"
KAKAO_KEYWORD_URL = "https://dapi.kakao.com/v2/local/search/keyword.json"
DEFAULT_ALLOW_HOSTS: List[str] = ["dapi.kakao.com"]
DEFAULT_TIMEOUT_SECONDS = 8.0
DEFAULT_SIZE = 5
MAX_SIZE = 15
MAX_QUERY_CHARS = 100
MAX_RESPONSE_BYTES = 200_000
MAX_FORMAT_ITEMS = 5
# 2건 이상일 때 `enrich_place_dict` 이름 매칭 최소 유사도(0.0~1.0).
MATCH_SIMILARITY_THRESHOLD = 0.6

DEFAULTS: Dict[str, Any] = {
    "enabled": False,
    "timeout_seconds": DEFAULT_TIMEOUT_SECONDS,
    "default_size": DEFAULT_SIZE,
}

GUIDE_MISSING_KEY = "🔑 Kakao REST API 키가 없어요 — /setkey kakao <REST_API_KEY> 로 등록해 주세요."
PLACE_USAGE = "사용법: /place <검색어>"

# 응답 documents 에서 정규화해 남기는 필드 순서.
PLACE_FIELDS = ("place_name", "road_address_name", "address_name", "phone",
                "category_name", "x", "y", "place_url", "id")

_HTTP_ERRORS: Dict[int, str] = {
    401: "카카오 API 인증 실패(401) — /setkey kakao <REST_API_KEY> 로 키를 다시 확인해 주세요.",
    403: "카카오 API 접근 거부(403) — 카카오 디벨로퍼스 앱의 카카오맵 사용 설정을 확인해 주세요.",
    429: "카카오 API 호출 한도 초과(429) — 잠시 뒤 다시 시도해 주세요.",
}


class KakaoPlaceError(ModuleError):
    """카카오 장소 검색 오류 — `code` 로 분류, 메시지에 API 키 원문을 담지 않는다."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def load_module_config(raw: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    cfg: Dict[str, Any] = dict(DEFAULTS)
    if isinstance(raw, dict):
        cfg.update(raw)
    if "enabled" in cfg and not isinstance(cfg.get("enabled"), bool):
        raise ModuleConfigError("config value must be true/false: enabled")
    timeout = cfg.get("timeout_seconds")
    if (isinstance(timeout, bool) or not isinstance(timeout, (int, float))
            or not (1 <= float(timeout) <= 30)):
        raise ModuleConfigError("config value timeout_seconds must be a number 1..30")
    size = cfg.get("default_size")
    if isinstance(size, bool) or not isinstance(size, int) or not (1 <= size <= MAX_SIZE):
        raise ModuleConfigError(f"config value default_size must be an integer 1..{MAX_SIZE}")
    return cfg


def clamp_size(value: Any) -> int:
    """`size` 를 1..15 정수로 보정한다(기본 5 · 최대 15)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return DEFAULT_SIZE
    try:
        number = int(value)
    except (OverflowError, ValueError):
        return DEFAULT_SIZE
    return max(1, min(number, MAX_SIZE))


def _clean_query(query: Any) -> str:
    text = "".join(" " if (ord(ch) < 0x20 or ord(ch) == 0x7F) else ch for ch in str(query or ""))
    return " ".join(text.split())


def normalize_place(doc: Any) -> Optional[Dict[str, str]]:
    """카카오 `documents[i]` 에서 필요한 9개 필드만 문자열로 정규화한다."""
    if not isinstance(doc, dict):
        return None
    item: Dict[str, str] = {}
    for field in PLACE_FIELDS:
        value = doc.get(field)
        if isinstance(value, bool) or value is None:
            item[field] = ""
        elif isinstance(value, (str, int, float)):
            item[field] = str(value).strip()
        else:
            item[field] = ""
    if not item["place_name"] and not item["id"]:
        return None
    return item


def classify_http_status(status: int) -> KakaoPlaceError:
    """HTTP 상태 코드를 한국어 오류로 분류한다(응답 본문·키는 담지 않는다)."""
    text = _HTTP_ERRORS.get(int(status))
    if text:
        code = {401: "auth", 403: "forbidden", 429: "rate_limit"}[int(status)]
        return KakaoPlaceError(code, text)
    if int(status) >= 500:
        return KakaoPlaceError("server", f"카카오 장소 검색 서버 오류(HTTP {status}) — 잠시 뒤 다시 시도해 주세요.")
    return KakaoPlaceError("http", f"카카오 장소 검색 실패(HTTP {status}).")


def search_places(query: Any, *, api_key: Optional[str] = None, size: Any = DEFAULT_SIZE,
                  transport: Any = None, timeout: float = DEFAULT_TIMEOUT_SECONDS,
                  resolver: Optional[Callable[[str, int], List[str]]] = None) -> List[Dict[str, str]]:
    """카카오 로컬 키워드 검색 → 정규화된 장소 리스트.

    - `Authorization: KakaoAK <api_key>` 헤더로 `keyword.json` 을 GET 한다(리다이렉트 미추적).
    - 키 미설정·빈 검색어·HTTP 401/403/429·timeout·network·JSON 오류는 `KakaoPlaceError` 로 던진다
      (메시지에 키·요청 URL 원문을 담지 않는다).
    """
    q = _clean_query(query)
    if not q:
        raise KakaoPlaceError("bad_query", f"검색어가 비어 있어요 — {PLACE_USAGE}")
    if len(q) > MAX_QUERY_CHARS:
        raise KakaoPlaceError("bad_query", f"검색어가 너무 길어요(최대 {MAX_QUERY_CHARS}자).")
    key = str(api_key or "").strip()
    if not key:
        raise KakaoPlaceError("key_missing", GUIDE_MISSING_KEY)

    params = urlparse.urlencode({"query": q, "size": clamp_size(size)})
    url = f"{KAKAO_KEYWORD_URL}?{params}"
    headers = {"Authorization": f"KakaoAK {key}", "Accept": "application/json"}
    try:
        _final, resp = follow_safe_request(
            url,
            allow_hosts=DEFAULT_ALLOW_HOSTS,
            transport=transport,
            method="GET",
            headers=headers,
            timeout=float(timeout),
            max_redirects=0,
            max_bytes=MAX_RESPONSE_BYTES,
            resolver=resolver,
        )
    except SSRFBlocked:
        raise KakaoPlaceError("blocked", "카카오 API 주소 검증을 통과하지 못해 요청하지 않았어요.") from None
    except NetworkError as exc:
        if "timeout" in str(exc).lower():
            raise KakaoPlaceError("timeout", "카카오 장소 검색 시간 초과 — 잠시 뒤 다시 시도해 주세요.") from None
        raise KakaoPlaceError("network", "카카오 장소 검색 네트워크 오류 — 연결을 확인해 주세요.") from None
    except KakaoPlaceError:
        raise
    except Exception as exc:  # 예상 밖 오류도 키·URL 없이 타입 이름만
        raise KakaoPlaceError("error", f"카카오 장소 검색 실패({type(exc).__name__}).") from None

    status = int(resp.status)
    if not (200 <= status < 300):
        raise classify_http_status(status)
    try:
        payload = resp.json()
    except Exception:
        raise KakaoPlaceError("bad_json", "카카오 장소 검색 응답을 해석하지 못했어요.") from None
    if not isinstance(payload, dict):
        raise KakaoPlaceError("bad_json", "카카오 장소 검색 응답 형식이 올바르지 않아요.")
    documents = payload.get("documents")
    if documents is None:
        documents = []
    if not isinstance(documents, list):
        raise KakaoPlaceError("bad_json", "카카오 장소 검색 응답 형식이 올바르지 않아요.")
    items: List[Dict[str, str]] = []
    for doc in documents:
        item = normalize_place(doc)
        if item is not None:
            items.append(item)
    return items


def format_places(query: Any, items: Any, *, max_items: int = MAX_FORMAT_ITEMS) -> str:
    """텔레그램용 간결한 한국어 목록(최대 5건) — 가게명 / 도로명(없으면 지번) / 전화 / 카테고리 / 카카오맵 링크."""
    q = _clean_query(query)
    rows = [it for it in (items or []) if isinstance(it, dict)][:max(1, int(max_items))]
    if not rows:
        return f"🔎 카카오맵 '{q}' — 검색 결과가 없어요."
    lines = [f"🔎 카카오맵 '{q}' — {len(rows)}건"]
    for index, item in enumerate(rows, 1):
        name = str(item.get("place_name") or "").strip() or "(이름 없음)"
        address = (str(item.get("road_address_name") or "").strip()
                   or str(item.get("address_name") or "").strip() or "주소 없음")
        phone = str(item.get("phone") or "").strip() or "전화 없음"
        category = str(item.get("category_name") or "").strip()
        link = str(item.get("place_url") or "").strip()
        detail = [address, phone]
        if category:
            detail.append(category)
        if link:
            detail.append(link)
        lines.append(f"{index}. {name}")
        lines.append("   " + " · ".join(detail))
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 맛아(food-archive-android) 백업 JSON 빈 필드 채우기 (순수 함수)
# ---------------------------------------------------------------------------

_NAME_NOISE_RE = re.compile(r"[^0-9a-z가-힣]+")
_AREA_GA_RE = re.compile(r"\d+가$")


def _norm_name(value: Any) -> str:
    return _NAME_NOISE_RE.sub("", str(value or "").lower())


def name_similarity(a: Any, b: Any) -> float:
    """가게명 유사도 0.0~1.0 — 공백·기호 제거 후 정확 일치 1.0, 부분 포함 0.9×(짧은쪽/긴쪽), 그 외 SequenceMatcher."""
    left, right = _norm_name(a), _norm_name(b)
    if not left or not right:
        return 0.0
    if left == right:
        return 1.0
    if left in right or right in left:
        short, long_ = sorted((len(left), len(right)))
        return 0.9 * short / long_
    return difflib.SequenceMatcher(None, left, right).ratio()


def _place_name_of(place: Dict[str, Any]) -> str:
    """맛아 백업 항목은 `name`, 카카오 정규화 항목은 `place_name` 을 쓴다."""
    return str(place.get("name") or place.get("place_name") or "").strip()


def find_best_match(place: Any, items: Any) -> Optional[Dict[str, Any]]:
    """백업 항목 1건에 대응하는 카카오 검색 결과 1건 선택 기준.

    - 결과가 **정확히 1건**이면 이름이 비어 있어도 그 1건을 그대로 매칭한다(1건 매칭 기준).
    - 결과가 2건 이상이면 가게명 정규화 유사도(`name_similarity`)가
      `MATCH_SIMILARITY_THRESHOLD`(0.6) 이상인 것 중 가장 높은 1건만 고른다.
      동점이면 검색 결과에서 먼저 나온 항목. 기준 미만이면 매칭 없음(None).
    """
    docs = [it for it in (items or []) if isinstance(it, dict)]
    if not docs:
        return None
    if len(docs) == 1:
        return docs[0]
    if not isinstance(place, dict):
        return None
    target = _place_name_of(place)
    if not target:
        return None
    best_item: Optional[Dict[str, Any]] = None
    best_score = -1.0
    for item in docs:
        score = name_similarity(target, item.get("place_name"))
        if score > best_score:  # 동점이면 앞서 나온 항목 유지(> 비교)
            best_score = score
            best_item = item
    if best_item is not None and best_score >= MATCH_SIMILARITY_THRESHOLD:
        return best_item
    return None


def derive_area(item: Dict[str, Any]) -> str:
    """지번 주소(`address_name`)에서 동네 이름을 뽑는다 — 예: '서울 성동구 성수동2가 1' → '성수동'.

    - 토큰 끝의 숫자+가(성수동2가·명동1가)는 떼어 동 이름(성수동·명동)으로 맞춘다.
    - 동/읍/면 토큰이 없으면 마지막 구/군 토큰(예: '마포구')을 쓴다. 없으면 빈 문자열.
    """
    address = str(item.get("address_name") or "").strip()
    tokens = address.split()
    for token in reversed(tokens):
        cleaned = _AREA_GA_RE.sub("", token)
        if cleaned.endswith(("동", "읍", "면")) and len(cleaned) > 1:
            return cleaned
    for token in reversed(tokens):
        if token.endswith(("구", "군")) and len(token) > 1:
            return token
    return ""


def _is_blank(value: Any) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


def enrich_place_dict(place: Dict[str, Any], items: Any) -> Dict[str, Any]:
    """맛아 백업 JSON 항목의 **빈 필드만** 카카오 검색 결과로 채운 순수 함수.

    - 채우는 필드: `address`(도로명 주소 우선, 없으면 지번) · `phone` · `area` · `kakaoUrl`(place_url)
    - 기존 값이 비어 있지 않으면(공백 아님) 절대 덮어쓰지 않는다. 입력 dict 는 바꾸지 않고 복사본을 돌려준다.
    - 매칭은 `find_best_match` 기준(1건이면 그 1건 · 2건 이상이면 이름 유사도 0.6 이상 최고 1건).
    - 카카오 쪽 값이 비어 있으면 그 필드는 채우지 않는다.
    """
    out: Dict[str, Any] = dict(place) if isinstance(place, dict) else {}
    match = find_best_match(out, items)
    if match is None:
        return out
    address = (str(match.get("road_address_name") or "").strip()
               or str(match.get("address_name") or "").strip())
    fills = {
        "address": address,
        "phone": str(match.get("phone") or "").strip(),
        "area": derive_area(match),
        "kakaoUrl": str(match.get("place_url") or "").strip(),
    }
    for field, value in fills.items():
        if value and _is_blank(out.get(field)):
            out[field] = value
    return out


# ---------------------------------------------------------------------------
# 온디맨드 `/place` 응답 (예외 없이 안내/결과 문자열)
# ---------------------------------------------------------------------------

def search_text(query: Any, *, env: Optional[Dict[str, Any]] = None,
                transport: Any = None, resolver: Optional[Callable[[str, int], List[str]]] = None,
                timeout: float = DEFAULT_TIMEOUT_SECONDS, size: Any = DEFAULT_SIZE,
                redactor: Any = None) -> str:
    """`/place <검색어>` 응답 문자열 — 어떤 오류에도 예외를 던지지 않는다.

    키 미설정이면 `/setkey kakao <REST_API_KEY>` 안내, 설정됐으면 최대 5건 목록.
    응답은 항상 SecretRedactor 로 마스킹해 `KakaoAK ...`·키 원문이 섞이지 않는다.
    """
    red = redactor if redactor is not None else make_redactor(env or {})
    q = _clean_query(query)
    if not q:
        return mask_secrets(PLACE_USAGE, redactor=red)
    key = str((env or {}).get(KEY_ENV) or "").strip()
    if not key:
        return mask_secrets(GUIDE_MISSING_KEY, redactor=red)
    try:
        items = search_places(q, api_key=key, size=size, transport=transport,
                              timeout=timeout, resolver=resolver)
    except KakaoPlaceError as exc:
        return mask_secrets(f"❌ {exc}", redactor=red)
    except Exception as exc:  # 예상 밖 오류도 예외 없이 타입 이름만 안내
        return mask_secrets(f"❌ 카카오 장소 검색 실패({type(exc).__name__}).", redactor=red)
    return mask_secrets(format_places(q, items), redactor=red)


class KakaoPlaceModule(BaseModule):
    metadata = ModuleMetadata(
        name="kakao_place",
        title="카카오맵 장소 검색 (온디맨드 /place)",
        default_interval_seconds=300,
        enabled_by_default=False,
        description="텔레그램 /place <검색어> 로 카카오맵 장소를 검색한다 "
                    "(온디맨드 전용 · 정기 check 는 네트워크 0회 · 기본 비활성).",
    )

    def check(self, config: Optional[Dict[str, Any]],
              state: Optional[Dict[str, Any]]) -> Any:
        """온디맨드 전용 — 정기 실행은 네트워크 0회 · 알림 0건 no-op(비활성/활성 무관)."""
        return [], self.copy_state(state)

    def handle_command(self, arg: str = "", config: Optional[Dict[str, Any]] = None) -> str:
        """텔레그램 `/place <검색어>` 처리 — 설정의 timeout·default_size 를 반영한다."""
        try:
            cfg = load_module_config(self.module_config(config))
        except ModuleConfigError:
            cfg = dict(DEFAULTS)
        return search_text(
            arg,
            env=self.env,
            transport=self.transport,
            resolver=self.resolver,
            timeout=float(cfg["timeout_seconds"]),
            size=int(cfg["default_size"]),
        )


def get_config_defaults() -> Dict[str, Any]:
    """config.example.json 에 넣는 기본 설정 사본."""
    return dict(DEFAULTS)

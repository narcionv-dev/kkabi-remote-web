#!/usr/bin/env python3
"""modules/kakao_memo.py — 카카오톡 '나에게 보내기' 모듈 (온디맨드 `/memo` 전용 · 기본 비활성).

- 카카오 공식 Memo API `POST https://kapi.kakao.com/v2/api/talk/memo/default/send` 로
  기본 `text` 템플릿(object_type=text · text 최대 200자 · link 공개 https://)을 '나와의 채팅'으로 보낸다.
- 허용 호스트는 `kapi.kakao.com`(전송) · `kauth.kakao.com`(리프레시 토큰 갱신) 두 개 뿐이다.
  리다이렉트 미추적(max_redirects=0) · timeout 전송 4초/갱신 6초 · 응답 크기 상한(16KB).
- 토큰: `.env` 의 `KAKAO_MEMO_ACCESS_TOKEN`(`/setkey kakao_memo <ACCESS_TOKEN>`).
  `KAKAO_REST_API_KEY` 와 `KAKAO_MEMO_REFRESH_TOKEN`(`/setkey kakao_memo_refresh`)이 있으면
  HTTP 401 일 때 `refresh_access_token` 으로 1회 자동 갱신 후 재전송한다(메모리 + 선택적 env 저장 훅).
- 오류 분류: NO_TOKEN · UNAUTHORIZED(401/-401) · SCOPE_MISSING(403/-402) · RATE_LIMIT(429/-10) ·
  TIMEOUT · NETWORK · BAD_RESPONSE. 토큰·키 원문은 로그·예외·반환 문자열 어디에도 남기지 않는다
  (SecretRedactor · 응답 본문 미노출).
- 주입형 `transport` 로 오프라인 테스트가 가능하다(외부 의존성 0개 · 표준 라이브러리만).
- 정기 `check()` 는 네트워크 0회 no-op — 텔레그램 `/memo <텍스트>` 온디맨드 명령 전용.
"""

from __future__ import annotations

import json
from typing import Any, Callable, Dict, List, Optional
from urllib import parse as urlparse

from security import NetworkError, SSRFBlocked, follow_safe_request, validate_public_url

try:
    from .base import BaseModule, ModuleConfigError, ModuleError, ModuleMetadata
    from .formatting import make_redactor, mask_secrets, truncate_codepoints
except ImportError:  # pragma: no cover
    from modules.base import BaseModule, ModuleConfigError, ModuleError, ModuleMetadata
    from modules.formatting import make_redactor, mask_secrets, truncate_codepoints

VERSION = "0.1.0"

# .env 키 이름
ACCESS_TOKEN_ENV = "KAKAO_MEMO_ACCESS_TOKEN"
REFRESH_TOKEN_ENV = "KAKAO_MEMO_REFRESH_TOKEN"
REST_API_KEY_ENV = "KAKAO_REST_API_KEY"
CLIENT_SECRET_ENV = "KAKAO_MEMO_CLIENT_SECRET"

# 허용 호스트 — 이 두 호스트 외에는 요청하지 않는다(리다이렉트 미추적).
KAKAO_MEMO_SEND_URL = "https://kapi.kakao.com/v2/api/talk/memo/default/send"
KAKAO_TOKEN_URL = "https://kauth.kakao.com/oauth/token"
ALLOWED_HOSTS: List[str] = ["kapi.kakao.com", "kauth.kakao.com"]

DEFAULT_SEND_TIMEOUT_SECONDS = 4.0
DEFAULT_REFRESH_TIMEOUT_SECONDS = 6.0
MAX_RESPONSE_BYTES = 16_384
MAX_TEXT_CHARS = 200
MAX_BUTTON_TITLE_CHARS = 20
DEFAULT_BUTTON_TITLE = "자세히 보기"
# 텍스트 템플릿의 link 는 필수 — web_url 을 따로 주지 않으면 이 공개 https 주소를 쓴다.
DEFAULT_WEB_URL = "https://developers.kakao.com"

DEFAULTS: Dict[str, Any] = {
    "enabled": False,
    "timeout_seconds": DEFAULT_SEND_TIMEOUT_SECONDS,
    "refresh_timeout_seconds": DEFAULT_REFRESH_TIMEOUT_SECONDS,
    "default_web_url": DEFAULT_WEB_URL,
}

USAGE_TEXT = "사용법: /memo <보낼 텍스트>"

GUIDE_MISSING_TOKEN = (
    "🔑 카카오 메모 액세스 토큰이 없어요 — /setkey kakao_memo <ACCESS_TOKEN> 로 등록해 주세요."
)
GUIDE_MISSING_REFRESH = (
    "🔑 카카오 토큰 자동 갱신 정보가 없어요 — KAKAO_REST_API_KEY(/setkey kakao <REST_API_KEY>)와 "
    "KAKAO_MEMO_REFRESH_TOKEN(/setkey kakao_memo_refresh <REFRESH_TOKEN>)을 등록해 주세요."
)
_MSG_UNAUTHORIZED = (
    "카카오 메모 토큰이 만료되었거나 유효하지 않아요(401) — "
    "/setkey kakao_memo <ACCESS_TOKEN> 로 다시 등록해 주세요."
)
_MSG_REFRESH_INVALID = (
    "카카오 리프레시 토큰이 만료되었거나 유효하지 않아요 — "
    "/setkey kakao_memo_refresh <REFRESH_TOKEN> 로 다시 등록해 주세요."
)
_MSG_SCOPE_MISSING = (
    "카카오 메모 권한이 없어요(403 · -402) — 카카오 디벨로퍼스 동의항목에서 "
    "talk_message 를 설정하고 다시 동의받아 주세요."
)
_MSG_RATE_LIMIT = "카카오 메모 호출 한도 초과(429) — 잠시 뒤 다시 시도해 주세요."
_MSG_TIMEOUT = "카카오 메모 요청 시간 초과 — 잠시 뒤 다시 시도해 주세요."
_MSG_NETWORK = "카카오 메모 네트워크 오류 — 연결을 확인해 주세요."
_MSG_BAD_LINK = "링크는 공개 https:// 주소만 쓸 수 있어요."


class KakaoMemoError(ModuleError):
    """카카오 메모 오류 — `code` 로 분류, 메시지에 토큰·키 원문을 담지 않는다."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def load_module_config(raw: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    cfg: Dict[str, Any] = dict(DEFAULTS)
    if isinstance(raw, dict):
        cfg.update(raw)
    if "enabled" in cfg and not isinstance(cfg.get("enabled"), bool):
        raise ModuleConfigError("config value must be true/false: enabled")
    for name in ("timeout_seconds", "refresh_timeout_seconds"):
        value = cfg.get(name)
        if (isinstance(value, bool) or not isinstance(value, (int, float))
                or not (1 <= float(value) <= 30)):
            raise ModuleConfigError(f"config value {name} must be a number 1..30")
    if not isinstance(cfg.get("default_web_url"), str):
        raise ModuleConfigError("config value default_web_url must be a string")
    return cfg


# ---------------------------------------------------------------------------
# 템플릿 구성 (순수 함수)
# ---------------------------------------------------------------------------

def _clean_text(value: Any) -> str:
    """줄바꿈은 보존하고 제어문자만 공백으로 바꾼다."""
    raw = str(value if value is not None else "")
    raw = raw.replace("\r\n", "\n").replace("\r", "\n")
    raw = "".join(
        ch if (ch == "\n" or ord(ch) >= 0x20) and ord(ch) != 0x7F else " "
        for ch in raw
    )
    return raw.strip()


def _clean_button_title(value: Any) -> str:
    raw = str(value if value is not None else "")
    raw = "".join(" " if (ord(ch) < 0x20 or ord(ch) == 0x7F) else ch for ch in raw)
    return " ".join(raw.split())


def public_https_url(value: Any, *, resolver: Optional[Callable[[str, int], List[str]]] = None,
                     check_dns: bool = True) -> str:
    """공개 `https://` URL 만 통과시킨다 — http·javascript·비공개 IP·localhost·userinfo·타 포트 차단.

    - `check_dns=False`: 설정 상수 링크용 정적 검증만(오프라인에서도 DNS 조회로 막히지 않는다).
      IP 리터럴·localhost·userinfo·비https·443 외 포트 차단은 그대로 유지한다.
    - `check_dns=True`: DNS 해석 결과까지 검사하고, 해석 실패(빈 목록)는 링크 오류(BAD_LINK)가
      아니라 네트워크 오류(NETWORK)로 안내한다.
    """
    raw = str(value if value is not None else "").strip()
    try:
        normalized = validate_public_url(
            raw, None, resolver=resolver, require_allowlist=False, check_dns=False,
        )
    except SSRFBlocked:
        raise KakaoMemoError("BAD_LINK", _MSG_BAD_LINK) from None
    if not check_dns:
        return normalized
    try:
        return validate_public_url(
            normalized, None, resolver=resolver, require_allowlist=False, check_dns=True,
        )
    except SSRFBlocked as exc:
        if str(exc).startswith("could not resolve host"):
            raise KakaoMemoError("NETWORK", _MSG_NETWORK) from None
        raise KakaoMemoError("BAD_LINK", _MSG_BAD_LINK) from None


def build_text_template(text: Any, *, web_url: Optional[str] = None,
                        button_title: Any = DEFAULT_BUTTON_TITLE,
                        resolver: Optional[Callable[[str, int], List[str]]] = None,
                        default_web_url: Any = DEFAULT_WEB_URL) -> Dict[str, Any]:
    """카카오 기본 템플릿의 `text` 객체 — text 200자 안전 절단(줄바꿈 보존) · link 공개 https 만.

    호출자가 준 `web_url` 은 DNS 결과까지 검증하고, 설정 상수 링크(default_web_url·
    DEFAULT_WEB_URL)는 정적 검증만 한다 — 매 `/memo` 마다 developers.kakao.com DNS 를
    조회해 오프라인에서 BAD_LINK 로 오안내되지 않도록.
    """
    cleaned = _clean_text(text)
    if not cleaned:
        raise KakaoMemoError("EMPTY_TEXT", USAGE_TEXT)
    explicit = str(web_url or "").strip()
    if explicit:
        link_url = public_https_url(explicit, resolver=resolver)
    else:
        configured = str(default_web_url or "").strip() or DEFAULT_WEB_URL
        link_url = public_https_url(configured, resolver=resolver, check_dns=False)
    template: Dict[str, Any] = {
        "object_type": "text",
        "text": truncate_codepoints(cleaned, MAX_TEXT_CHARS),
        "link": {"web_url": link_url, "mobile_web_url": link_url},
    }
    title = _clean_button_title(button_title)
    if title:
        template["button_title"] = truncate_codepoints(title, MAX_BUTTON_TITLE_CHARS)
    return template


# ---------------------------------------------------------------------------
# HTTP (공통 POST form · 허용 호스트 외 차단 · 리다이렉트 미추적)
# ---------------------------------------------------------------------------

def _post_form(url: str, *, headers: Dict[str, str], form: Dict[str, str],
               transport: Any, timeout: float, resolver: Any) -> Any:
    body = urlparse.urlencode(form)
    try:
        _final, resp = follow_safe_request(
            url,
            allow_hosts=ALLOWED_HOSTS,
            transport=transport,
            method="POST",
            headers=headers,
            body=body,
            timeout=float(timeout),
            max_redirects=0,
            max_bytes=MAX_RESPONSE_BYTES,
            resolver=resolver,
        )
    except SSRFBlocked as exc:
        if str(exc).startswith("could not resolve host"):
            raise KakaoMemoError("NETWORK", _MSG_NETWORK) from None
        raise KakaoMemoError("NETWORK", "카카오 API 주소 검증을 통과하지 못해 요청하지 않았어요.") from None
    except NetworkError as exc:
        lowered = str(exc).lower()
        if "timeout" in lowered:
            raise KakaoMemoError("TIMEOUT", _MSG_TIMEOUT) from None
        if "larger than allowed" in lowered:
            raise KakaoMemoError("BAD_RESPONSE", "카카오 응답이 너무 커서 중단했어요.") from None
        raise KakaoMemoError("NETWORK", _MSG_NETWORK) from None
    except KakaoMemoError:
        raise
    except Exception as exc:  # 예상 밖 오류도 토큰·본문 없이 타입 이름만
        raise KakaoMemoError("NETWORK", f"카카오 메모 요청 실패({type(exc).__name__}).") from None
    return resp


def _parse_json(resp: Any) -> Any:
    try:
        return resp.json()
    except Exception:
        return None


def _body_code(payload: Any) -> Optional[int]:
    if not isinstance(payload, dict):
        return None
    for key in ("code", "result_code"):
        value = payload.get(key)
        if isinstance(value, int) and not isinstance(value, bool) and value != 0:
            return value
    return None


def _classify_send_error(status: int, payload: Any) -> KakaoMemoError:
    """응답 본문(msg 등)을 섞지 않고 HTTP 상태·숫자 코드만으로 분류한다."""
    code = _body_code(payload)
    if status == 401 or code == -401:
        return KakaoMemoError("UNAUTHORIZED", _MSG_UNAUTHORIZED)
    if status == 403 or code == -402:
        return KakaoMemoError("SCOPE_MISSING", _MSG_SCOPE_MISSING)
    if status == 429 or code == -10:
        return KakaoMemoError("RATE_LIMIT", _MSG_RATE_LIMIT)
    if 200 <= status < 300:
        return KakaoMemoError("BAD_RESPONSE", "카카오 메모 응답 형식이 올바르지 않아요.")
    return KakaoMemoError("BAD_RESPONSE", f"카카오 메모 전송 실패(HTTP {status}).")


def _send_once(template: Dict[str, Any], token: str, *, transport: Any,
               timeout: float, resolver: Any) -> Dict[str, Any]:
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/x-www-form-urlencoded;charset=utf-8",
        "Accept": "application/json",
    }
    form = {"template_object": json.dumps(template, ensure_ascii=False, separators=(",", ":"))}
    resp = _post_form(KAKAO_MEMO_SEND_URL, headers=headers, form=form,
                      transport=transport, timeout=timeout, resolver=resolver)
    status = int(resp.status)
    payload = _parse_json(resp)
    if 200 <= status < 300 and isinstance(payload, dict) and payload.get("result_code") == 0:
        return payload
    raise _classify_send_error(status, payload)


# ---------------------------------------------------------------------------
# 리프레시 토큰으로 액세스 토큰 자동 갱신 (kauth.kakao.com)
# ---------------------------------------------------------------------------

def _classify_token_error(status: int, payload: Any) -> KakaoMemoError:
    error = str(payload.get("error") or "").lower() if isinstance(payload, dict) else ""
    if status == 429:
        return KakaoMemoError("RATE_LIMIT", _MSG_RATE_LIMIT)
    if status == 403:
        return KakaoMemoError("SCOPE_MISSING", _MSG_SCOPE_MISSING)
    if status == 401 or error in ("invalid_grant", "invalid_token", "invalid_client",
                                   "unauthorized_client"):
        return KakaoMemoError("UNAUTHORIZED", _MSG_REFRESH_INVALID)
    return KakaoMemoError("BAD_RESPONSE", f"카카오 토큰 갱신 실패(HTTP {status}).")


def refresh_access_token(*, rest_api_key: Optional[str] = None,
                         refresh_token: Optional[str] = None,
                         env: Optional[Dict[str, Any]] = None,
                         client_secret: Optional[str] = None,
                         transport: Any = None,
                         timeout: float = DEFAULT_REFRESH_TIMEOUT_SECONDS,
                         resolver: Optional[Callable[[str, int], List[str]]] = None) -> Dict[str, Any]:
    """`kauth.kakao.com/oauth/token` 으로 액세스 토큰을 갱신한다(401 자동 갱신용).

    - `grant_type=refresh_token` · `client_id=<KAKAO_REST_API_KEY>` · `refresh_token=<KAKAO_MEMO_REFRESH_TOKEN>`.
    - 반환: {"access_token": str, "refresh_token": str, "expires_in": Optional[int]}
      (응답에 새 refresh_token 이 없으면 입력값을 그대로 돌려준다.)
    - 토큰·키 원문은 예외 메시지·로그 어디에도 담지 않는다.
    """
    source = env if isinstance(env, dict) else {}
    key = str(rest_api_key if rest_api_key is not None else source.get(REST_API_KEY_ENV) or "").strip()
    token = str(refresh_token if refresh_token is not None else source.get(REFRESH_TOKEN_ENV) or "").strip()
    if not key or not token:
        raise KakaoMemoError("NO_TOKEN", GUIDE_MISSING_REFRESH)
    secret = str(client_secret if client_secret is not None else source.get(CLIENT_SECRET_ENV) or "").strip()
    form: Dict[str, str] = {"grant_type": "refresh_token", "client_id": key, "refresh_token": token}
    if secret:
        form["client_secret"] = secret
    headers = {"Content-Type": "application/x-www-form-urlencoded;charset=utf-8",
               "Accept": "application/json"}
    resp = _post_form(KAKAO_TOKEN_URL, headers=headers, form=form, transport=transport,
                      timeout=timeout, resolver=resolver)
    status = int(resp.status)
    payload = _parse_json(resp)
    if 200 <= status < 300 and isinstance(payload, dict):
        access = payload.get("access_token")
        if isinstance(access, str) and access.strip():
            new_refresh = payload.get("refresh_token")
            expires_in = payload.get("expires_in")
            return {
                "access_token": access.strip(),
                "refresh_token": (new_refresh.strip()
                                  if isinstance(new_refresh, str) and new_refresh.strip() else token),
                "expires_in": (expires_in if isinstance(expires_in, int)
                               and not isinstance(expires_in, bool) else None),
            }
        raise KakaoMemoError("BAD_RESPONSE", "카카오 토큰 갱신 응답에 access_token 이 없어요.")
    raise _classify_token_error(status, payload)


def _refresh_and_store(env: Dict[str, Any], *, transport: Any, timeout: float,
                       resolver: Any, save_env: Any) -> Dict[str, Any]:
    """401 뒤 1회 자동 갱신 — 새 토큰을 메모리(env)와 선택적 저장 훅(save_env)에 반영한다."""
    result = refresh_access_token(env=env, transport=transport, timeout=timeout, resolver=resolver)
    updates: Dict[str, str] = {ACCESS_TOKEN_ENV: result["access_token"]}
    if result.get("refresh_token") and result["refresh_token"] != str(env.get(REFRESH_TOKEN_ENV) or ""):
        updates[REFRESH_TOKEN_ENV] = result["refresh_token"]
    env.update(updates)
    saved = False
    if callable(save_env):
        try:
            save_env(dict(updates))
            saved = True
        except Exception:  # 저장 실패로 전송 자체를 막지 않는다(토큰 원문 미노출).
            saved = False
    return {"refreshed": True, "saved": saved}


# ---------------------------------------------------------------------------
# 공개 API — send_memo
# ---------------------------------------------------------------------------

def send_memo(text: Any, *, web_url: Optional[str] = None,
              button_title: str = DEFAULT_BUTTON_TITLE,
              access_token: Optional[str] = None,
              env: Optional[Dict[str, Any]] = None,
              transport: Any = None,
              timeout: float = DEFAULT_SEND_TIMEOUT_SECONDS,
              refresh_timeout: float = DEFAULT_REFRESH_TIMEOUT_SECONDS,
              resolver: Optional[Callable[[str, int], List[str]]] = None,
              allow_refresh: bool = True,
              save_env: Optional[Callable[[Dict[str, str]], Any]] = None,
              default_web_url: Any = DEFAULT_WEB_URL) -> Dict[str, Any]:
    """카카오톡 '나에게 보내기' 기본 text 템플릿 전송.

    - 토큰은 `access_token` > `env["KAKAO_MEMO_ACCESS_TOKEN"]` 순으로 읽는다(없으면 NO_TOKEN · 무호출).
    - HTTP 401 이고 `KAKAO_REST_API_KEY` + `KAKAO_MEMO_REFRESH_TOKEN` 이 있으면
      1회 자동 갱신(`refresh_access_token`) 후 같은 템플릿을 한 번 더 보낸다.
    - 반환: {"ok": True, "result_code": 0, "refreshed": bool, "saved": bool}
    - 실패는 `KakaoMemoError(code)` 로 던진다 — 메시지에 토큰·키·응답 본문을 담지 않는다.
    """
    source = env if isinstance(env, dict) else {}
    token = str(access_token if access_token is not None
                else source.get(ACCESS_TOKEN_ENV) or "").strip()
    if not token:
        raise KakaoMemoError("NO_TOKEN", GUIDE_MISSING_TOKEN)
    template = build_text_template(
        text, web_url=web_url, button_title=button_title,
        resolver=resolver, default_web_url=default_web_url,
    )
    try:
        _send_once(template, token, transport=transport, timeout=timeout, resolver=resolver)
        return {"ok": True, "result_code": 0, "refreshed": False, "saved": False}
    except KakaoMemoError as exc:
        if exc.code != "UNAUTHORIZED" or not allow_refresh:
            raise
        rest_key = str(source.get(REST_API_KEY_ENV) or "").strip()
        refresh_tok = str(source.get(REFRESH_TOKEN_ENV) or "").strip()
        if not rest_key or not refresh_tok:
            raise
    stored = _refresh_and_store(source, transport=transport, timeout=refresh_timeout,
                                resolver=resolver, save_env=save_env)
    new_token = str(source.get(ACCESS_TOKEN_ENV) or "").strip()
    _send_once(template, new_token, transport=transport, timeout=timeout, resolver=resolver)
    return {"ok": True, "result_code": 0, "refreshed": bool(stored.get("refreshed")),
            "saved": bool(stored.get("saved"))}


# ---------------------------------------------------------------------------
# 온디맨드 `/memo` 응답 (예외 없이 안내/결과 문자열)
# ---------------------------------------------------------------------------

def send_memo_text(arg: Any, *, env: Optional[Dict[str, Any]] = None,
                   transport: Any = None, resolver: Any = None,
                   timeout: float = DEFAULT_SEND_TIMEOUT_SECONDS,
                   refresh_timeout: float = DEFAULT_REFRESH_TIMEOUT_SECONDS,
                   default_web_url: Any = DEFAULT_WEB_URL,
                   save_env: Any = None, redactor: Any = None) -> str:
    """`/memo <텍스트>` 응답 문자열 — 어떤 오류에도 예외를 던지지 않는다.

    빈 인자면 사용법 1줄. 응답은 항상 SecretRedactor 로 마스킹해 토큰·키 원문이 섞이지 않는다.
    """
    source = env if isinstance(env, dict) else {}
    text = str(arg if arg is not None else "").strip()
    if not text:
        return mask_secrets(USAGE_TEXT, redactor=redactor or make_redactor(source))
    try:
        result = send_memo(
            text, env=source, transport=transport, timeout=timeout,
            refresh_timeout=refresh_timeout, resolver=resolver,
            save_env=save_env, default_web_url=default_web_url,
        )
    except KakaoMemoError as exc:
        out = f"❌ {exc}"
    except Exception as exc:  # 예상 밖 오류도 예외 없이 타입 이름만 안내
        out = f"❌ 카카오 메모 전송 실패({type(exc).__name__})."
    else:
        out = "💬 카카오톡 나에게 보내기 완료" + (" (토큰 자동 갱신)" if result.get("refreshed") else "")
    # 갱신된 토큰까지 포함해 항상 최신 env 로 마스킹한다.
    red = redactor if redactor is not None else make_redactor(source)
    return mask_secrets(out, redactor=red)


class KakaoMemoModule(BaseModule):
    metadata = ModuleMetadata(
        name="kakao_memo",
        title="카카오톡 나에게 보내기 (온디맨드 /memo)",
        default_interval_seconds=300,
        enabled_by_default=False,
        description="텔레그램 /memo <텍스트> 로 카카오톡 나와의 채팅에 메시지를 보낸다 "
                    "(온디맨드 전용 · 정기 check 는 네트워크 0회 · 기본 비활성).",
    )

    def __init__(self, env: Optional[Dict[str, Any]] = None, *,
                 transport: Any = None, now_fn: Optional[Callable[[], float]] = None,
                 log: Optional[Callable[[str], None]] = None,
                 resolver: Optional[Callable[[str, int], List[str]]] = None,
                 save_env: Optional[Callable[[Dict[str, str]], Any]] = None) -> None:
        super().__init__(env, transport=transport, now_fn=now_fn, log=log, resolver=resolver)
        self.save_env = save_env

    def check(self, config: Optional[Dict[str, Any]],
              state: Optional[Dict[str, Any]]) -> Any:
        """온디맨드 전용 — 정기 실행은 네트워크 0회 · 알림 0건 no-op(비활성/활성 무관)."""
        return [], self.copy_state(state)

    def handle_command(self, arg: str = "", config: Optional[Dict[str, Any]] = None) -> str:
        """텔레그램 `/memo <텍스트>` 처리 — 설정의 timeout·default_web_url 을 반영한다."""
        try:
            cfg = load_module_config(self.module_config(config))
        except ModuleConfigError:
            cfg = dict(DEFAULTS)
        return send_memo_text(
            arg,
            env=self.env,
            transport=self.transport,
            resolver=self.resolver,
            timeout=float(cfg["timeout_seconds"]),
            refresh_timeout=float(cfg["refresh_timeout_seconds"]),
            default_web_url=str(cfg["default_web_url"]),
            save_env=self.save_env,
        )


def get_config_defaults() -> Dict[str, Any]:
    """config.example.json 에 넣는 기본 설정 사본."""
    return dict(DEFAULTS)

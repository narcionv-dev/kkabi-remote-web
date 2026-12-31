#!/usr/bin/env python3
"""setkey.py — 텔레그램 `/setkey` 명령용 LLM·서비스 키 설정 (표준 라이브러리만).

- 허용 provider: `gemini` · `openai` · `openai-compatible` (소문자 정규화)
- 서비스 키(모델 인자 없음): `kakao` → `KAKAO_REST_API_KEY` · `kakao_memo` → `KAKAO_MEMO_ACCESS_TOKEN`
  · `kakao_memo_refresh` → `KAKAO_MEMO_REFRESH_TOKEN` · `openrouter` → `OPENROUTER_API_KEY`
  · `relay` → `RELAY_TOKEN` (`/setkey <provider> <키>`)
- 기본 모델: `gemini` → `gemini-2.5-flash`, `openai` → `gpt-4o-mini`
  (`openai-compatible` 은 지정 모델 > 기존 `LLM_MODEL` > `gpt-4o-mini`)
- `.env` 는 같은 디렉터리의 임시 파일(`os.O_CREAT | os.O_EXCL | os.O_WRONLY`, mode `0o600`)에
  쓰고 `os.replace()` 로 원자적 교체한다.
- `LLM_PROVIDER` · `LLM_MODEL` · `LLM_API_KEY` 줄만 갱신하고 다른 모든 줄(주석·토큰·chat_id 등)은
  원문 그대로 보존한다.
- 텔레그램 `/setrelay <https://...workers.dev>` 용 `normalize_relay_url_arg()` · `save_relay_url()` 은
  `.env` 의 `RELAY_URL` 한 줄만 원자적으로 갱신한다(스킴·호스트 검증은 호출자가
  status_metrics.validate_relay_url() 로 fail-closed 수행).
- 반환값·예외 메시지·로그에 API 키 원문을 담지 않는다.
"""

from __future__ import annotations

import os
import re
import secrets
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Optional
from urllib import parse as urlparse

ALLOWED_PROVIDERS = ("gemini", "openai", "openai-compatible")
DEFAULT_MODELS = {"gemini": "gemini-2.5-flash", "openai": "gpt-4o-mini"}
FALLBACK_MODEL = DEFAULT_MODELS["openai"]
ENV_KEYS = ("LLM_PROVIDER", "LLM_MODEL", "LLM_API_KEY")
# 서비스별 API 키 (LLM 이 아닌 외부 API — 모델 인자 없음)
KAKAO_PROVIDER = "kakao"
KAKAO_ENV_KEY = "KAKAO_REST_API_KEY"
KAKAO_LABEL = "Kakao REST API"
KAKAO_MEMO_PROVIDER = "kakao_memo"
KAKAO_MEMO_ENV_KEY = "KAKAO_MEMO_ACCESS_TOKEN"
KAKAO_MEMO_LABEL = "Kakao Memo"
KAKAO_MEMO_REFRESH_PROVIDER = "kakao_memo_refresh"
KAKAO_MEMO_REFRESH_ENV_KEY = "KAKAO_MEMO_REFRESH_TOKEN"
KAKAO_MEMO_REFRESH_LABEL = "Kakao Memo Refresh"
# OpenRouter :free 무료 폴백 키 — LLM 주 프로바이더(LLM_PROVIDER/LLM_MODEL/LLM_API_KEY)는 건드리지 않고
# OPENROUTER_API_KEY 한 줄만 갱신한다.
OPENROUTER_PROVIDER = "openrouter"
OPENROUTER_ENV_KEY = "OPENROUTER_API_KEY"
OPENROUTER_LABEL = "OpenRouter"
# Relay(지표 위젯 push) — Worker RELAY_TOKEN 한 줄만 갱신한다(다른 토큰·LLM 설정은 건드리지 않는다).
RELAY_PROVIDER = "relay"
RELAY_ENV_KEY = "RELAY_TOKEN"
RELAY_LABEL = "Relay"
# Relay URL(지표 위젯 push 대상) — `/setrelay <https://...workers.dev>` 가 RELAY_URL 한 줄만 갱신한다.
RELAY_URL_ENV_KEY = "RELAY_URL"
MAX_RELAY_URL_LENGTH = 512
SETRELAY_USAGE_TEXT = ("사용법: /setrelay <https://<이름>.workers.dev>\n"
                       "예: /setrelay https://my-relay.example.workers.dev")
SERVICE_ENV_KEYS = {
    KAKAO_PROVIDER: KAKAO_ENV_KEY,
    KAKAO_MEMO_PROVIDER: KAKAO_MEMO_ENV_KEY,
    KAKAO_MEMO_REFRESH_PROVIDER: KAKAO_MEMO_REFRESH_ENV_KEY,
    OPENROUTER_PROVIDER: OPENROUTER_ENV_KEY,
    RELAY_PROVIDER: RELAY_ENV_KEY,
}
KNOWN_SERVICE_ENV_KEYS = frozenset(SERVICE_ENV_KEYS.values())
# 서비스 키 설정 완료 응답에 붙일 (라벨, 사용처 안내)
SERVICE_REPLY = {
    KAKAO_PROVIDER: (KAKAO_LABEL, "/place 사용 가능"),
    KAKAO_MEMO_PROVIDER: (KAKAO_MEMO_LABEL, "/memo 사용 가능"),
    KAKAO_MEMO_REFRESH_PROVIDER: (KAKAO_MEMO_REFRESH_LABEL, "/memo 자동 갱신 활성"),
    OPENROUTER_PROVIDER: (OPENROUTER_LABEL, "무료 AI 폴백(:free) 사용 가능"),
    RELAY_PROVIDER: (RELAY_LABEL, "지표 위젯(/metrics) push 사용 가능"),
}
SERVICE_PROVIDERS_TEXT = "gemini, openai, openai-compatible, kakao, kakao_memo, kakao_memo_refresh, openrouter, relay"
MAX_KEY_LENGTH = 512
MAX_MODEL_LENGTH = 128
ENV_PERMISSION_MODE = 0o600
BACKUP_SUFFIX = ".bak"
PROVIDER_LABELS = (("Gemini", "gemini"), ("OpenAI", "openai"),
                   ("OpenAI-compatible", "openai-compatible"))
INSECURE_ENV_WARNING = "WARNING: .env permissions are not secure"
DELETE_FAILED_LOG = "setkey: source message deletion failed"
# API 키·모델 이름은 공백/개행/제어문자/따옴표 없이 이 문자들만 허용한다.
API_KEY_PATTERN = re.compile(r"^[A-Za-z0-9._+\-=/]+$")
MODEL_PATTERN = re.compile(r"^[A-Za-z0-9._:/\-]+$")

USAGE_TEXT = (
    "사용법: /setkey <provider> <api_key> [model]\n"
    "/setkey off — LLM 키 비활성화 · /setkey status — 설정 상태 "
    "(provider: gemini, openai, openai-compatible · kakao: /setkey kakao <REST_API_KEY> · "
    "kakao_memo: /setkey kakao_memo <ACCESS_TOKEN> · "
    "kakao_memo_refresh: /setkey kakao_memo_refresh <REFRESH_TOKEN> · "
    "openrouter: /setkey openrouter <API_KEY> · "
    "relay: /setkey relay <RELAY_TOKEN>)"
)


class SetKeyError(Exception):
    """`/setkey` 입력/저장 오류. 메시지에 API 키 원문을 담지 않는다."""


@dataclass
class SetKeyRequest:
    action: str  # "usage" | "off" | "set"
    provider: str = ""
    api_key: str = ""
    model: Optional[str] = None


def mask_key(api_key: Any) -> str:
    """API 키를 끝 4자리만 남기고 가린다 — 전체 키·앞자리 절대 비노출.

    길이가 8자 미만이면 끝자리도 노출하지 않고 `****` 만 돌려준다.
    """
    text = str(api_key or "").strip()
    if not text:
        return ""
    if len(text) >= 8:
        return "****" + text[-4:]
    return "****"


def normalize_provider(value: Any) -> str:
    """LLM_PROVIDER 원문(openai-compatible / google / 대문자 등)을 표시용 3종 중 하나로 정규화."""
    raw = str(value or "").strip().lower()
    if raw in ("openai-compatible", "openai_compatible", "compatible"):
        return "openai-compatible"
    if raw in ("google", "gemini"):
        return "gemini"
    if raw == "openai":
        return "openai"
    return ""


def setkey_status_text(env: Optional[Dict[str, Any]] = None) -> str:
    """`/setkey status` 응답 — provider 별 configured 여부와 마스킹된 끝 4자리만 (전체 키 금지)."""
    source = env if isinstance(env, dict) else {}
    api_key = str(source.get("LLM_API_KEY") or "").strip()
    provider = normalize_provider(source.get("LLM_PROVIDER") or "openai") or "openai"
    lines = ["LLM keys", ""]
    for label, name in PROVIDER_LABELS:
        if api_key and provider == name:
            lines.append(f"{label}: configured {mask_key(api_key)}")
        else:
            lines.append(f"{label}: not configured")
    # 서비스 키(kakao·kakao_memo) — 기존 3개 provider 의 "not configured" 개수 계약을 건드리지 않도록 문구를 분리한다.
    for env_key, label, guide in (
        (KAKAO_ENV_KEY, KAKAO_LABEL, "/setkey kakao <REST_API_KEY>"),
        (KAKAO_MEMO_ENV_KEY, KAKAO_MEMO_LABEL, "/setkey kakao_memo <ACCESS_TOKEN>"),
        (KAKAO_MEMO_REFRESH_ENV_KEY, KAKAO_MEMO_REFRESH_LABEL,
         "/setkey kakao_memo_refresh <REFRESH_TOKEN>"),
        (OPENROUTER_ENV_KEY, OPENROUTER_LABEL, "/setkey openrouter <API_KEY>"),
        (RELAY_ENV_KEY, RELAY_LABEL, "/setkey relay <RELAY_TOKEN>"),
    ):
        service_key = str(source.get(env_key) or "").strip()
        if service_key:
            lines.append(f"{label}: configured {mask_key(service_key)}")
        else:
            lines.append(f"{label}: 미설정 ({guide})")
    return "\n".join(lines)


def _has_control_chars(value: str) -> bool:
    return any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value)


def _has_whitespace(value: str) -> bool:
    return any(ch.isspace() for ch in value)


def parse_setkey_args(arg: Any) -> SetKeyRequest:
    """`/setkey` 뒤 인자 문자열을 검증한다. 잘못된 입력은 SetKeyError(비밀값 미포함)."""
    raw = arg if isinstance(arg, str) else ""
    if _has_control_chars(raw):
        raise SetKeyError("개행·제어문자는 사용할 수 없습니다.")
    stripped = raw.strip()
    if not stripped:
        return SetKeyRequest(action="usage")
    parts = stripped.split(" ")
    first = parts[0].lower()
    if first == "off":
        if len(parts) != 1:
            raise SetKeyError("사용법이 올바르지 않습니다.\n" + USAGE_TEXT)
        return SetKeyRequest(action="off")
    if len(parts) == 1 and first == "status":
        return SetKeyRequest(action="status")
    if len(parts) == 1:
        if first in ALLOWED_PROVIDERS or first in SERVICE_ENV_KEYS:
            raise SetKeyError("API 키가 비어 있습니다.")
        raise SetKeyError(f"지원하지 않는 provider 입니다. 허용: {SERVICE_PROVIDERS_TEXT}")
    if len(parts) > 3:
        raise SetKeyError("인자가 너무 많습니다.\n" + USAGE_TEXT)
    provider = first
    if provider not in ALLOWED_PROVIDERS and provider not in SERVICE_ENV_KEYS:
        raise SetKeyError(f"지원하지 않는 provider 입니다. 허용: {SERVICE_PROVIDERS_TEXT}")
    if provider in SERVICE_ENV_KEYS and len(parts) != 2:
        raise SetKeyError(f"{provider} 는 모델 인자가 없습니다. /setkey {provider} <api_key>")
    api_key = parts[1]
    if (not api_key or _has_whitespace(api_key) or _has_control_chars(api_key)
            or not API_KEY_PATTERN.match(api_key) or len(api_key) > MAX_KEY_LENGTH):
        raise SetKeyError("API 키 형식이 올바르지 않습니다 (공백·개행·제어문자 불가).")
    model = parts[2] if len(parts) == 3 else None
    if model is not None:
        if (not model or _has_whitespace(model) or _has_control_chars(model)
                or not MODEL_PATTERN.match(model) or len(model) > MAX_MODEL_LENGTH):
            raise SetKeyError("모델 이름 형식이 올바르지 않습니다.")
    return SetKeyRequest(action="set", provider=provider, api_key=api_key, model=model)


def resolve_model(provider: str, model: Optional[str],
                  existing_env: Optional[Dict[str, Any]] = None) -> str:
    """지정 모델 > provider 기본 모델 > (openai-compatible) 기존 LLM_MODEL > gpt-4o-mini."""
    if model:
        return model
    if provider in DEFAULT_MODELS:
        return DEFAULT_MODELS[provider]
    existing = str((existing_env or {}).get("LLM_MODEL") or "").strip()
    if (existing and not _has_whitespace(existing) and not _has_control_chars(existing)
            and MODEL_PATTERN.match(existing) and len(existing) <= MAX_MODEL_LENGTH):
        return existing
    return FALLBACK_MODEL


def env_line_key(line: str) -> Optional[str]:
    """KEY=VALUE 줄에서 KEY 를 뽑는다. 주석·빈 줄·형식 밖 줄은 None."""
    stripped = line.strip()
    if not stripped or stripped.startswith("#"):
        return None
    if stripped.startswith("export "):
        stripped = stripped[len("export "):].lstrip()
    if "=" not in stripped:
        return None
    key = stripped.split("=", 1)[0].strip()
    return key or None


def update_env_text(text: str, updates: Dict[str, str], *, append_missing: bool = True) -> str:
    """updates 에 있는 KEY 줄만 바꾸고 나머지 줄은 원문 그대로 둔다(중복 KEY 줄은 하나로)."""
    if not text:
        if not append_missing:
            return ""
        return "".join(f"{key}={value}\n" for key, value in updates.items())
    default_eol = "\n"
    for line in text.splitlines(keepends=True):
        if line.endswith("\r\n"):
            default_eol = "\r\n"
        break
    out = []
    seen = set()
    for line in text.splitlines(keepends=True):
        body = line.rstrip("\r\n")
        ending = line[len(body):]
        key = env_line_key(body)
        if key is not None and key in updates:
            if key in seen:
                continue
            seen.add(key)
            out.append(f"{key}={updates[key]}{ending or default_eol}")
        else:
            out.append(line)
    missing = [key for key in updates if key not in seen]
    if append_missing and missing:
        if out and not out[-1].endswith(("\n", "\r")):
            out[-1] = out[-1] + default_eol
        for key in missing:
            out.append(f"{key}={updates[key]}{default_eol}")
    return "".join(out)


def read_env_text(path: Any) -> str:
    target = Path(path)
    try:
        if not target.exists():
            return ""
        return target.read_text(encoding="utf-8")
    except (OSError, ValueError) as exc:
        raise SetKeyError(f".env 읽기 실패: {type(exc).__name__}") from None


def _write_private_file(parent: Path, name: str, content: str) -> Path:
    """같은 디렉터리 임시 파일(O_EXCL·0o600) 작성 → chmod 0o600 → fsync → os.replace.

    예외 시 임시 파일을 지우고 SetKeyError 로 바꾼다(키 내용은 메시지에 담지 않는다).
    """
    target = parent / name
    tmp: Optional[Path] = None
    fd = -1
    for _ in range(8):
        candidate = parent / f".{name}.tmp.{os.getpid()}.{secrets.token_hex(6)}"
        try:
            fd = os.open(str(candidate), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            tmp = candidate
            break
        except FileExistsError:
            continue
        except OSError as exc:
            raise SetKeyError(f".env 임시 파일 생성 실패: {type(exc).__name__}") from None
    if tmp is None or fd < 0:
        raise SetKeyError(".env 임시 파일 생성 실패")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            fd = -1
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.chmod(tmp, ENV_PERMISSION_MODE)
        except OSError:
            pass
        os.replace(tmp, target)
        try:
            os.chmod(target, ENV_PERMISSION_MODE)
        except OSError:
            pass
    except OSError as exc:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass
        raise SetKeyError(f".env 저장 실패: {type(exc).__name__}") from None
    return target


def _backup_env(target: Path) -> None:
    """교체 전 `.env` 를 `.env.bak`(0o600) 으로 best-effort 백업한다(실패해도 저장은 계속)."""
    try:
        if not target.is_file():
            return
        previous = target.read_text(encoding="utf-8")
    except (OSError, ValueError):
        return
    try:
        _write_private_file(target.parent, target.name + BACKUP_SUFFIX, previous)
    except SetKeyError:
        pass


def atomic_write_env(path: Any, content: str, *, backup: bool = True) -> None:
    """같은 디렉터리 임시 파일(O_EXCL, 0o600)에 쓰고 os.replace 로 교체한다.

    1) 백업(0o600) → 2) 임시 파일 작성 → 3) chmod 0o600 → 4) fsync → 5) atomic rename.
    """
    target = Path(path)
    parent = target.parent if str(target.parent) not in ("", ".") else Path(".")
    try:
        parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise SetKeyError(f".env 디렉터리 생성 실패: {type(exc).__name__}") from None
    if backup:
        _backup_env(target)
    _write_private_file(parent, target.name, content)


def check_env_permissions(path: Any, *, fix: bool = True) -> Dict[str, Any]:
    """`.env` 권한 검사 — != 0600 이면 자동으로 0600 으로 고치고 결과를 돌려준다.

    반환: {"exists": bool, "mode": int|None, "secure": bool, "fixed": bool}
    파일 내용은 읽지 않는다(키 절대 비노출).
    """
    target = Path(path)
    try:
        st = target.stat()
    except OSError:
        return {"exists": False, "mode": None, "secure": True, "fixed": False}
    if not target.is_file():
        return {"exists": False, "mode": None, "secure": True, "fixed": False}
    mode = stat.S_IMODE(st.st_mode)
    if mode == ENV_PERMISSION_MODE:
        return {"exists": True, "mode": mode, "secure": True, "fixed": False}
    fixed = False
    if fix:
        try:
            os.chmod(target, ENV_PERMISSION_MODE)
            fixed = stat.S_IMODE(target.stat().st_mode) == ENV_PERMISSION_MODE
        except OSError:
            fixed = False
    return {"exists": True, "mode": mode, "secure": fixed, "fixed": fixed}


def save_llm_config(env_path: Any, provider: str, api_key: str, model: str) -> None:
    """LLM_PROVIDER · LLM_MODEL · LLM_API_KEY 만 갱신한다(다른 줄 원문 보존)."""
    if provider not in ALLOWED_PROVIDERS:
        raise SetKeyError("지원하지 않는 provider 입니다. 허용: gemini, openai, openai-compatible")
    text = read_env_text(env_path)
    updates = {"LLM_PROVIDER": provider, "LLM_MODEL": model, "LLM_API_KEY": api_key}
    atomic_write_env(env_path, update_env_text(text, updates))


def _validate_service_value(api_key: Any) -> str:
    key = str(api_key or "").strip()
    if (not key or _has_whitespace(key) or _has_control_chars(key)
            or not API_KEY_PATTERN.match(key) or len(key) > MAX_KEY_LENGTH):
        raise SetKeyError("API 키 형식이 올바르지 않습니다 (공백·개행·제어문자 불가).")
    return key


def save_service_values(env_path: Any, updates: Dict[str, str]) -> None:
    """서비스 env 키 여러 개(예: KAKAO_MEMO_ACCESS_TOKEN·KAKAO_MEMO_REFRESH_TOKEN)를 한 번에 원자적 갱신한다.

    - 알려진 서비스 env 키만 허용 · 형식 검증 실패·저장 실패는 SetKeyError (메시지에 키 원문 없음).
    - 다른 `.env` 줄은 원문 그대로 보존하고 `.env` 는 0600 으로 원자적 교체한다.
    """
    if not isinstance(updates, dict) or not updates:
        raise SetKeyError("저장할 서비스 키가 없습니다.")
    cleaned: Dict[str, str] = {}
    for env_key, value in updates.items():
        if str(env_key) not in KNOWN_SERVICE_ENV_KEYS:
            raise SetKeyError("지원하지 않는 서비스 env 키입니다.")
        cleaned[str(env_key)] = _validate_service_value(value)
    text = read_env_text(env_path)
    atomic_write_env(env_path, update_env_text(text, cleaned))


def normalize_relay_url_arg(arg: Any) -> str:
    """`/setrelay` 인자 정규화 — 앞뒤 공백·끝 `/` 제거, 정확한 `/metrics` 경로만 떼어낸다.

    여기서는 형식만 다듬는다. https 스킴·허용 호스트(`allow_hosts`)·포트 443·경로/쿼리/조각 금지는
    호출자(worker.apply_setrelay)가 status_metrics.validate_relay_url() 로 fail-closed 검증한다.
    """
    raw = arg if isinstance(arg, str) else ""
    text = raw.strip()
    if not text:
        raise SetKeyError("relay URL 이 비어 있습니다.")
    if len(text) > MAX_RELAY_URL_LENGTH:
        raise SetKeyError("relay URL 이 너무 깁니다.")
    if _has_whitespace(text) or _has_control_chars(text):
        raise SetKeyError("relay URL 에 공백·개행·제어문자는 사용할 수 없습니다.")
    try:
        parsed = urlparse.urlsplit(text)
    except ValueError:
        raise SetKeyError("relay URL 형식이 올바르지 않습니다.") from None
    if parsed.path in ("/metrics", "/metrics/") and not parsed.query and not parsed.fragment:
        # 붙여 넣은 Worker 지표 경로(/metrics)는 정확히 그 접미사일 때만 떼어낸다.
        text = text[: -len(parsed.path)]
    text = text.rstrip("/")
    try:
        parsed = urlparse.urlsplit(text)
    except ValueError:
        raise SetKeyError("relay URL 형식이 올바르지 않습니다.") from None
    if parsed.netloc and not parsed.path and not parsed.query and not parsed.fragment:
        # 오리진만 있는 경우 scheme·host 대소문자를 소문자로 정규화한다(경로·쿼리가 있으면 그대로 두고 검증에서 거부).
        return f"{parsed.scheme.lower()}://{parsed.netloc.lower()}"
    return text


def save_relay_url(env_path: Any, relay_url: Any) -> str:
    """`/setrelay` — `.env` 의 `RELAY_URL` 한 줄만 원자적으로 갱신한다(0o600 · `.env.bak` 0o600).

    - 값은 호출자가 status_metrics.validate_relay_url() 로 이미 검증한 https 오리진이어야 하며,
      여기서도 개행·공백·제어문자와 `https://` 스킴을 한 번 더 확인한다(fail-closed).
    - 다른 모든 `.env` 줄(RELAY_TOKEN·WORKER_BASE_URL·LLM_API_KEY·주석 등)은 원문 그대로 보존한다.
    - 형식 오류·저장 실패는 SetKeyError (메시지에 값 원문 없음).
    """
    value = str(relay_url or "").strip()
    if (not value or len(value) > MAX_RELAY_URL_LENGTH or _has_whitespace(value)
            or _has_control_chars(value) or not value.startswith("https://")):
        raise SetKeyError("relay URL 형식이 올바르지 않습니다.")
    text = read_env_text(env_path)
    atomic_write_env(env_path, update_env_text(text, {RELAY_URL_ENV_KEY: value}))
    return value


def save_service_key(env_path: Any, provider: str, api_key: str) -> None:
    """서비스 API 키(예: kakao → KAKAO_REST_API_KEY) 한 줄만 원자적으로 갱신한다.

    - 형식 검증 실패·저장 실패는 SetKeyError (메시지에 키 원문 없음).
    - 다른 `.env` 줄은 원문 그대로 보존하고 `.env` 는 0600 으로 원자적 교체한다.
    """
    env_key = SERVICE_ENV_KEYS.get(provider)
    if not env_key:
        raise SetKeyError("지원하지 않는 서비스 provider 입니다.")
    save_service_values(env_path, {env_key: api_key})


def disable_llm_key(env_path: Any) -> bool:
    """LLM_API_KEY 줄만 비운다. 줄이 없으면 파일을 건드리지 않는다."""
    text = read_env_text(env_path)
    if not text:
        return False
    new_text = update_env_text(text, {"LLM_API_KEY": ""}, append_missing=False)
    if new_text == text:
        return False
    atomic_write_env(env_path, new_text)
    return True

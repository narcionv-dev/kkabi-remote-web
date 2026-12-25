#!/usr/bin/env python3
"""remote_config.py — s21-worker 원격 스위치 (공개 remote-config.json 검증·적용, 표준 라이브러리만).

Termux 복붙 없이 설정을 바꾸기 위해, 공개 URL(HTTPS)의 `remote-config.json` 에서
**허용된 키 화이트리스트**만 읽어 검증·적용한다.

- 기본 비활성(`remote_config.enabled=false`). 켜지 않으면 네트워크 요청을 전혀 하지 않는다.
- HTTPS + `allow_hosts` + SSRF 가드(`security.follow_safe_request`, DNS·리다이렉트 매 홉 검증)를
  통과한 공개 URL 만 읽는다.
- 문서에 허용 키 외의 키가 **하나라도** 있으면 문서 전체를 거부한다(fail-closed).

config.json 예:
  "remote_config": {
    "enabled": false,
    "url": "",
    "allow_hosts": ["raw.githubusercontent.com", "github.com", "objects.githubusercontent.com"],
    "check_interval_seconds": 300,
    "request_timeout_seconds": 15,
    "max_redirects": 3,
    "max_bytes": 32768
  }

remote-config.json 에서 허용되는 키 (ONLY):
  version                          정수 1 (선택)
  notes / updated_at               문자열 메타데이터 (읽기만, 적용 안 함)
  modules.<name>.enabled           true/false
  modules.<name>.interval_seconds  정수 10..86400
  modules.<name>.format_mode       "default" | "compact" | "digest_2line"
  alerts.format_mode               "default" | "compact" | "digest_2line"
  alerts.dedupe_enabled            true/false
  alerts.unchanged_suppression     true/false

절대 바꿀 수 없는 것: `.env`·토큰, `security.allow_hosts`, `auto_update.*`, `commands`,
`telegram_commands`, `handoff`, 임의 셸/명령, 모듈의 URL·allow_hosts 등.
"""

from __future__ import annotations

import copy
import json
from typing import Any, Callable, Dict, List, Optional, Sequence

from modules.formatting import normalize_format_mode
from security import (
    NetworkError, SSRFBlocked, SecurityError, follow_safe_request, normalize_allow_hosts,
)

REMOTE_CONFIG_VERSION = "1.0.0"
MAX_REMOTE_CONFIG_BYTES = 32 * 1024

DEFAULT_ALLOW_HOSTS: List[str] = [
    "raw.githubusercontent.com",
    "github.com",
    "objects.githubusercontent.com",
]

DEFAULT_REMOTE_CONFIG: Dict[str, Any] = {
    "enabled": False,
    "url": "",
    "allow_hosts": list(DEFAULT_ALLOW_HOSTS),
    "check_interval_seconds": 300,
    "request_timeout_seconds": 15,
    "max_redirects": 3,
    "max_bytes": MAX_REMOTE_CONFIG_BYTES,
}

ALLOWED_MODULES: tuple = ("github_watcher", "ddalkak_watcher", "notion_watcher", "site_health")
ALLOWED_TOP_KEYS: tuple = ("version", "modules", "alerts", "notes", "updated_at")
ALLOWED_MODULE_KEYS: tuple = ("enabled", "interval_seconds", "format_mode")
ALLOWED_ALERTS_KEYS: tuple = ("format_mode", "dedupe_enabled", "unchanged_suppression")
MIN_INTERVAL_SECONDS = 10
MAX_INTERVAL_SECONDS = 86400


class RemoteConfigError(Exception):
    """원격 설정 처리 공통 오류. 비밀값을 메시지에 담지 않는다."""


class RemoteConfigConfigError(RemoteConfigError):
    """config.json 의 remote_config 섹션 오류."""


class RemoteConfigValidationError(RemoteConfigError):
    """공개 remote-config.json 문서 검증 실패 (금지 키 · 범위 밖 값 · 잘못된 형식)."""


# ---------------------------------------------------------------------------
# config.json 쪽 설정
# ---------------------------------------------------------------------------

def load_remote_config_settings(config: Dict[str, Any]) -> Dict[str, Any]:
    """config.json `remote_config` 섹션을 검증해 기본값과 합쳐 돌려준다 (기본 비활성)."""
    raw = config.get("remote_config") if isinstance(config, dict) else None
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise RemoteConfigConfigError("config.remote_config must be an object")
    cfg: Dict[str, Any] = dict(DEFAULT_REMOTE_CONFIG)
    cfg["allow_hosts"] = list(DEFAULT_ALLOW_HOSTS)
    cfg.update(raw)

    if not isinstance(cfg.get("enabled"), bool):
        raise RemoteConfigConfigError("remote_config.enabled must be true/false")
    if not isinstance(cfg.get("url"), str):
        raise RemoteConfigConfigError("remote_config.url must be a string")
    cfg["url"] = cfg["url"].strip()

    for key, minimum, maximum in (
        ("check_interval_seconds", 10, 86400),
        ("request_timeout_seconds", 1, 120),
        ("max_redirects", 0, 10),
        ("max_bytes", 1024, 1024 * 1024),
    ):
        value = cfg.get(key)
        if isinstance(value, bool) or not isinstance(value, int) or not (minimum <= value <= maximum):
            raise RemoteConfigConfigError(
                f"remote_config.{key} must be an integer {minimum}..{maximum}")
    hosts = cfg.get("allow_hosts")
    if not isinstance(hosts, list) or not hosts:
        raise RemoteConfigConfigError("remote_config.allow_hosts must be a non-empty list of hostnames")
    try:
        cfg["allow_hosts"] = normalize_allow_hosts(hosts)
    except SecurityError as exc:
        raise RemoteConfigConfigError(f"remote_config.allow_hosts: {exc}") from None
    return cfg


# ---------------------------------------------------------------------------
# 공개 remote-config.json 문서 검증 (화이트리스트 ONLY)
# ---------------------------------------------------------------------------

def _normalize_mode(value: Any, field: str) -> str:
    try:
        return normalize_format_mode(value)
    except ValueError as exc:
        raise RemoteConfigValidationError(f"{field}: {exc}") from None


def _require_bool(value: Any, field: str) -> bool:
    if not isinstance(value, bool):
        raise RemoteConfigValidationError(f"{field} must be true/false")
    return value


def _require_interval(value: Any, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise RemoteConfigValidationError(f"{field} must be an integer")
    if not (MIN_INTERVAL_SECONDS <= value <= MAX_INTERVAL_SECONDS):
        raise RemoteConfigValidationError(
            f"{field} must be between {MIN_INTERVAL_SECONDS} and {MAX_INTERVAL_SECONDS}")
    return value


def validate_remote_payload(raw: Any,
                            allowed_modules: Optional[Sequence[str]] = None) -> Dict[str, Any]:
    """공개 remote-config.json 문서를 검증하고 정규화된 overrides 만 돌려준다.

    허용 키 화이트리스트 밖의 키가 하나라도 있으면 RemoteConfigValidationError 로 전체 거부.
    반환: {"modules": {<name>: {<허용 키>...}}, "alerts": {<허용 키>...}} (빈 섹션은 생략)
    """
    if not isinstance(raw, dict):
        raise RemoteConfigValidationError("remote-config must be a JSON object")
    modules_allowed = tuple(allowed_modules) if allowed_modules is not None else ALLOWED_MODULES
    for key in raw:
        if key not in ALLOWED_TOP_KEYS:
            raise RemoteConfigValidationError(f"forbidden key: {key}")

    if "version" in raw:
        version = raw.get("version")
        if isinstance(version, bool) or version != 1:
            raise RemoteConfigValidationError("remote-config version must be 1")
    for meta in ("notes", "updated_at"):
        if meta in raw and not isinstance(raw.get(meta), str):
            raise RemoteConfigValidationError(f"{meta} must be a string")

    out: Dict[str, Any] = {}

    if "modules" in raw:
        modules = raw.get("modules")
        if not isinstance(modules, dict):
            raise RemoteConfigValidationError("modules must be an object")
        out_modules: Dict[str, Dict[str, Any]] = {}
        for name, spec in modules.items():
            if name not in modules_allowed:
                raise RemoteConfigValidationError(f"forbidden module: {name}")
            if not isinstance(spec, dict):
                raise RemoteConfigValidationError(f"modules.{name} must be an object")
            clean: Dict[str, Any] = {}
            for key, value in spec.items():
                field = f"modules.{name}.{key}"
                if key not in ALLOWED_MODULE_KEYS:
                    raise RemoteConfigValidationError(f"forbidden key: {field}")
                if key == "enabled":
                    clean[key] = _require_bool(value, field)
                elif key == "interval_seconds":
                    clean[key] = _require_interval(value, field)
                elif key == "format_mode":
                    clean[key] = _normalize_mode(value, field)
            if clean:
                out_modules[name] = clean
        if out_modules:
            out["modules"] = out_modules

    if "alerts" in raw:
        alerts = raw.get("alerts")
        if not isinstance(alerts, dict):
            raise RemoteConfigValidationError("alerts must be an object")
        clean_alerts: Dict[str, Any] = {}
        for key, value in alerts.items():
            field = f"alerts.{key}"
            if key not in ALLOWED_ALERTS_KEYS:
                raise RemoteConfigValidationError(f"forbidden key: {field}")
            if key == "format_mode":
                clean_alerts[key] = _normalize_mode(value, field)
            else:
                clean_alerts[key] = _require_bool(value, field)
        if clean_alerts:
            out["alerts"] = clean_alerts

    return out


# ---------------------------------------------------------------------------
# 적용 (원본 config 는 건드리지 않는다)
# ---------------------------------------------------------------------------

def merge_overrides(base: Optional[Dict[str, Any]],
                    extra: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """검증된 overrides 두 개를 섹션별로 깊게 합친다 (뒤의 extra 가 우선)."""
    out: Dict[str, Any] = {}
    for source in (base or {}, extra or {}):
        if not isinstance(source, dict):
            continue
        for section in ("modules", "alerts"):
            chunk = source.get(section)
            if not isinstance(chunk, dict):
                continue
            if section == "alerts":
                out.setdefault("alerts", {}).update(chunk)
                continue
            target = out.setdefault("modules", {})
            for name, spec in chunk.items():
                if not isinstance(spec, dict):
                    continue
                target.setdefault(name, {}).update(spec)
    return out


def apply_overrides(config: Dict[str, Any], overrides: Dict[str, Any]) -> Dict[str, Any]:
    """config 의 깊은 복사본에 검증된 overrides 만 적용해 돌려준다."""
    result = copy.deepcopy(config) if isinstance(config, dict) else {}
    for name, spec in (overrides.get("modules") or {}).items():
        modules = result.get("modules")
        if not isinstance(modules, dict):
            modules = {}
            result["modules"] = modules
        module_cfg = modules.get(name)
        if not isinstance(module_cfg, dict):
            module_cfg = {}
            modules[name] = module_cfg
        module_cfg.update(copy.deepcopy(spec))
    alerts_spec = overrides.get("alerts") or {}
    if alerts_spec:
        alerts = result.get("alerts")
        if not isinstance(alerts, dict):
            alerts = {}
            result["alerts"] = alerts
        alerts.update(copy.deepcopy(alerts_spec))
    return result


# ---------------------------------------------------------------------------
# 공개 URL 다운로드 (HTTPS + allow_hosts + SSRF 가드)
# ---------------------------------------------------------------------------

def fetch_remote_config(url: Any, transport: Any = None,
                        allow_hosts: Optional[Sequence[str]] = None, *,
                        timeout: float = 15, max_redirects: int = 3,
                        max_bytes: int = MAX_REMOTE_CONFIG_BYTES,
                        resolver: Optional[Callable[[str, int], List[str]]] = None,
                        check_dns: bool = True) -> Dict[str, Any]:
    """SSRF 가드를 통과한 HTTPS 공개 URL 에서 remote-config.json 을 읽어 dict 로 돌려준다."""
    try:
        _final, resp = follow_safe_request(
            url, allow_hosts=list(allow_hosts or []), transport=transport, method="GET",
            headers={"Accept": "application/json",
                     "User-Agent": f"s21-worker-remote-config/{REMOTE_CONFIG_VERSION}"},
            timeout=timeout, max_redirects=max_redirects, max_bytes=max_bytes,
            resolver=resolver, check_dns=check_dns,
        )
    except SSRFBlocked as exc:
        raise RemoteConfigError(f"URL rejected: {exc}") from None
    except NetworkError as exc:
        raise RemoteConfigError(str(exc)) from None
    if int(resp.status) != 200:
        raise RemoteConfigError(f"HTTP {resp.status}")
    try:
        data = json.loads(bytes(resp.body or b"").decode("utf-8-sig"))
    except (ValueError, UnicodeDecodeError):
        raise RemoteConfigError("remote-config is not valid JSON") from None
    if not isinstance(data, dict):
        raise RemoteConfigError("remote-config must be a JSON object")
    return data

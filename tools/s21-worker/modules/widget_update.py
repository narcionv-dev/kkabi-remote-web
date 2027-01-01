#!/usr/bin/env python3
"""modules/widget_update.py — 위젯 1탭 원격 업데이트 폴링 모듈 (기본 비활성 · opt-in).

갤럭시 S26 Ultra 홈 화면 위젯이 Worker `POST /widget/update-apply` 로 넣은 **고정 요청 1건**을
`GET /widget/update-apply/next` 로 폴링해 가져오고, 대기 요청(`pending: true`)이 있을 때만
주입된 `apply_fn`(= worker.py 가 기존 `modules/self_update.py` 의 안전한 apply 경로를 연결)을
호출한다. apply 는 ff-only pull → unittest 통과 후에만 재시작, 실패 시 롤백을 그대로 따른다.

- 기본 **비활성**(`config.json modules.widget_update.enabled=false`) — 꺼져 있으면 네트워크 요청 0회.
- 기본 간격 60초 · `GET {relay_url}/widget/update-apply/next` (Worker 가 고정 경로).
  · 204 → 대기 요청 없음(무동작).
  · 200 + 본문 `pending: true` → apply_fn 1회 호출.
  · 그 밖의 200 본문(형식 불일치)·401·429·5xx·타임아웃 → apply_fn 호출 없이 오류만 기록.
- `relay_url` 우선순위: `modules.widget_update.relay_url` → `.env RELAY_URL` → `.env WORKER_BASE_URL`,
  `status_metrics.validate_relay_url()` 로 https + `allow_hosts`(기본 `workers.dev`)만 허용한다.
- 토큰은 `RELAY_TOKEN`(또는 구 키 `KKABI_REMOTE_RELAY_TOKEN`)만 쓴다. 토큰·URL·응답 본문·명령 출력은
  로그·상태 어디에도 남기지 않는다(HTTP 상태·예외 타입명만 기록).
- 외부 패키지 없음(표준 라이브러리만) · 셸 실행 없음 · 요청 실패는 예외를 삼키고 로그만 남긴다.
"""

from __future__ import annotations

import copy
import json
import re
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from security import UrllibTransport

try:
    from .base import BaseModule, ModuleConfigError, ModuleMetadata
    from .status_metrics import validate_relay_url
except ImportError:  # pragma: no cover
    from modules.base import BaseModule, ModuleConfigError, ModuleMetadata
    from modules.status_metrics import validate_relay_url

VERSION = "0.1.0"

DEFAULT_INTERVAL_SECONDS = 60
MIN_INTERVAL_SECONDS = 10
MAX_INTERVAL_SECONDS = 3600
DEFAULT_TIMEOUT_SECONDS = 10
MIN_TIMEOUT_SECONDS = 1
MAX_TIMEOUT_SECONDS = 120
# Worker 고정 엔드포인트 — 설정으로 바꿀 수 없다.
POLL_PATH = "/widget/update-apply/next"
MAX_RESPONSE_BYTES = 4096
DEFAULT_ALLOW_HOSTS: Tuple[str, ...] = ("workers.dev",)
# relay_url 우선순위: config.modules.widget_update.relay_url → .env RELAY_URL → .env WORKER_BASE_URL.
RELAY_URL_ENV_KEYS: Tuple[str, ...] = ("RELAY_URL", "WORKER_BASE_URL")
# Worker RELAY_TOKEN 전용 키(다른 서비스 토큰은 절대 쓰지 않는다).
RELAY_TOKEN_ENV_KEYS: Tuple[str, ...] = ("RELAY_TOKEN", "KKABI_REMOTE_RELAY_TOKEN")
HOSTNAME_PATTERN = re.compile(
    r"^(?=.{1,253}$)[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
    r"(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*$"
)
LAST_ERROR_PATTERN = re.compile(r"^[A-Za-z0-9_]{1,40}$")
LAST_STATUS_PATTERN = re.compile(r"^[a-z_]{1,40}$")

DEFAULTS: Dict[str, Any] = {
    "enabled": False,
    "interval_seconds": DEFAULT_INTERVAL_SECONDS,
    "relay_url": "",
    "request_timeout_seconds": DEFAULT_TIMEOUT_SECONDS,
    "allow_hosts": list(DEFAULT_ALLOW_HOSTS),
}


# --------------------------------------------------------------------------- 설정


def _valid_host_pattern(host: Any) -> bool:
    return isinstance(host, str) and bool(HOSTNAME_PATTERN.match(host.strip().lower()))


def load_module_config(raw: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """modules.widget_update 설정을 기본값과 병합·검증한다(입력 dict 는 변경하지 않는다)."""
    if raw is not None and not isinstance(raw, dict):
        raise ModuleConfigError("widget_update config must be an object")
    cfg: Dict[str, Any] = copy.deepcopy(DEFAULTS)
    if isinstance(raw, dict):
        for key, value in raw.items():
            cfg[key] = copy.deepcopy(value)
    if not isinstance(cfg.get("enabled"), bool):
        raise ModuleConfigError("config value must be a boolean: enabled")
    interval = cfg.get("interval_seconds")
    if (isinstance(interval, bool) or not isinstance(interval, int)
            or not (MIN_INTERVAL_SECONDS <= interval <= MAX_INTERVAL_SECONDS)):
        raise ModuleConfigError("config value must be an integer in range: interval_seconds")
    timeout = cfg.get("request_timeout_seconds")
    if (isinstance(timeout, bool) or not isinstance(timeout, int)
            or not (MIN_TIMEOUT_SECONDS <= timeout <= MAX_TIMEOUT_SECONDS)):
        raise ModuleConfigError("config value must be an integer in range: request_timeout_seconds")
    relay_url = cfg.get("relay_url")
    if not isinstance(relay_url, str):
        raise ModuleConfigError("config value must be a string: relay_url")
    cfg["relay_url"] = relay_url.strip()
    allow_hosts = cfg.get("allow_hosts")
    if (not isinstance(allow_hosts, (list, tuple)) or not allow_hosts
            or len(allow_hosts) > 16 or not all(_valid_host_pattern(h) for h in allow_hosts)):
        raise ModuleConfigError("config value must be a list of hostnames: allow_hosts")
    cfg["allow_hosts"] = [str(h).strip().lower() for h in allow_hosts]
    return cfg


def resolve_relay_url(cfg: Dict[str, Any], env: Optional[Dict[str, Any]]) -> Tuple[str, str]:
    """(relay_url, 출처) — config 우선, 없으면 .env RELAY_URL → WORKER_BASE_URL 순 폴백.

    반환한 URL 은 poll_update_request 안에서 validate_relay_url() 로 그대로 엄격 검증된다.
    """
    configured = str(cfg.get("relay_url") or "").strip()
    if configured:
        return configured, "config"
    source = env or {}
    for key in RELAY_URL_ENV_KEYS:
        value = str(source.get(key) or "").strip().rstrip("/")
        if value:
            return value, key
    return "", ""


def resolve_relay_token(env: Optional[Dict[str, Any]]) -> str:
    source = env or {}
    for key in RELAY_TOKEN_ENV_KEYS:
        value = str(source.get(key) or "").strip()
        if value:
            return value
    return ""


# --------------------------------------------------------------------------- 폴링


def poll_update_request(*, relay_url: Any, token: Any,
                        timeout: float = DEFAULT_TIMEOUT_SECONDS,
                        transport: Any = None,
                        log: Optional[Callable[[str], None]] = None,
                        allow_hosts: Sequence[str] = DEFAULT_ALLOW_HOSTS) -> Dict[str, Any]:
    """`GET /widget/update-apply/next` 1회. 어떤 실패도 예외로 올리지 않는다.

    반환: `{"result": "pending"|"none"|"error", "status": int|None, "error": str|None}`.
    `pending` 는 HTTP 200 + JSON 본문 `pending: true` 를 확인했을 때만이다.
    로그에는 HTTP 상태·예외 타입명만 남기고 토큰·URL·본문은 절대 넣지 않는다.
    """
    def _log(message: str) -> None:
        if callable(log):
            log(message)

    try:
        token_text = str(token or "").strip()
        if not token_text:
            _log("[WARN] widget_update: RELAY_TOKEN missing — skip poll")
            return {"result": "error", "status": None, "error": "missing_token"}
        if not isinstance(relay_url, str) or not relay_url.strip():
            _log("[WARN] widget_update: relay_url missing — skip poll")
            return {"result": "error", "status": None, "error": "missing_relay_url"}
        try:
            base = validate_relay_url(relay_url, allow_hosts)
        except ValueError as exc:
            _log(f"[WARN] widget_update: relay_url rejected ({exc})")
            return {"result": "error", "status": None, "error": "invalid_relay_url"}
        headers = {
            "Authorization": f"Bearer {token_text}",
            "Accept": "application/json",
            "User-Agent": "s21-worker/widget_update",
        }
        client = transport if transport is not None else UrllibTransport()
        response = client.request("GET", base + POLL_PATH, headers, None, float(timeout))
        status = int(getattr(response, "status", 0) or 0)
        if status == 204:
            _log("[WIDGET_UPDATE] poll none (HTTP 204)")
            return {"result": "none", "status": 204, "error": None}
        if status == 200:
            body = getattr(response, "body", b"") or b""
            if isinstance(body, str):
                body = body.encode("utf-8")
            if len(body) > MAX_RESPONSE_BYTES:
                _log("[WARN] widget_update: response too large")
                return {"result": "error", "status": 200, "error": "response_too_large"}
            try:
                payload = json.loads(body.decode("utf-8")) if body else None
            except (UnicodeDecodeError, ValueError):
                _log("[WARN] widget_update: invalid JSON response")
                return {"result": "error", "status": 200, "error": "invalid_response"}
            if not isinstance(payload, dict) or payload.get("pending") is not True:
                _log("[WARN] widget_update: unexpected response — ignored")
                return {"result": "error", "status": 200, "error": "unexpected_response"}
            _log("[WIDGET_UPDATE] pending request received")
            return {"result": "pending", "status": 200, "error": None}
        _log(f"[WARN] widget_update: poll failed (HTTP {status})")
        return {"result": "error", "status": status, "error": "http_error"}
    except Exception as exc:  # 타임아웃·네트워크·인코딩 — 워커를 중단시키지 않는다
        _log(f"[WARN] widget_update: poll failed ({type(exc).__name__})")
        return {"result": "error", "status": None, "error": type(exc).__name__}


def last_poll_text(state: Any) -> str:
    """마지막 폴링 결과를 짧은 진단 문구로 만든다 — 토큰·URL 원문은 절대 넣지 않는다."""
    if not isinstance(state, dict) or "last_result" not in state:
        return "아직 없음"
    result = state.get("last_result")
    raw_status = state.get("last_http_status")
    status = raw_status if isinstance(raw_status, int) and not isinstance(raw_status, bool) else None
    suffix = f" (HTTP {status})" if status is not None else ""
    if result == "none":
        return f"대기 없음{suffix}"
    if result == "pending":
        applied = state.get("last_apply_status")
        status_text = applied if isinstance(applied, str) and LAST_STATUS_PATTERN.match(applied) else "?"
        return f"요청 수신 → apply {status_text}"
    error = state.get("last_error")
    code = error if isinstance(error, str) and LAST_ERROR_PATTERN.match(error) else ""
    if code:
        return f"실패 ({code}){suffix}"
    return f"실패{suffix}"


# --------------------------------------------------------------------------- 모듈


class WidgetUpdateModule(BaseModule):
    metadata = ModuleMetadata(
        name="widget_update",
        title="위젯 원격 업데이트(/widget/update-apply)",
        default_interval_seconds=DEFAULT_INTERVAL_SECONDS,
        enabled_by_default=False,
        description="위젯 1탭 원격 업데이트 요청을 폴링해 대기 요청이 있을 때만 self_update apply 를 호출(opt-in).",
    )

    def __init__(self, env: Optional[Dict[str, Any]] = None, *,
                 apply_fn: Optional[Callable[[], Any]] = None,
                 **kwargs: Any) -> None:
        super().__init__(env, **kwargs)
        self.apply_fn = apply_fn
        self._last_result_state: Dict[str, Any] = {}

    def _apply(self) -> str:
        """대기 요청 확인 뒤에만 호출 — 주입된 self_update apply 경로를 부른다."""
        if not callable(self.apply_fn):
            self.log("[WARN] widget_update: apply_fn not configured — skipped")
            return "unavailable"
        try:
            outcome = self.apply_fn()
        except Exception as exc:
            self.log(f"[WARN] widget_update: apply failed ({type(exc).__name__})")
            return "error"
        if isinstance(outcome, dict):
            status = outcome.get("status")
        else:
            status = getattr(outcome, "status", None)
        if isinstance(status, str) and LAST_STATUS_PATTERN.match(status):
            return status
        return "unknown"

    def check(self, config: Optional[Dict[str, Any]],
              state: Optional[Dict[str, Any]]) -> Tuple[List[Any], Dict[str, Any]]:
        cfg = load_module_config(self.module_config(config))
        state = self.copy_state(state)
        state.setdefault("version", 1)
        state["poll_count"] = int(state.get("poll_count") or 0)
        state["apply_count"] = int(state.get("apply_count") or 0)
        if not cfg["enabled"]:
            return [], state

        now = int(self.now())
        state["last_poll_at"] = now
        relay_url, _source = resolve_relay_url(cfg, self.env)
        result = poll_update_request(
            relay_url=relay_url,
            token=resolve_relay_token(self.env),
            timeout=float(cfg["request_timeout_seconds"]),
            transport=self.transport,
            log=self.log,
            allow_hosts=tuple(cfg["allow_hosts"]),
        )
        state["poll_count"] += 1
        state["last_result"] = result["result"]
        state["last_http_status"] = result["status"]
        state["last_error"] = result["error"]
        if result["result"] == "pending":
            state["last_pending_at"] = now
            state["apply_count"] += 1
            applied = self._apply()
            state["last_apply_status"] = applied
            self.log(f"[INFO] widget_update: pending request → apply {applied}")
        self._last_result_state = {
            "last_result": state["last_result"],
            "last_http_status": state["last_http_status"],
            "last_error": state["last_error"],
            "last_apply_status": state.get("last_apply_status"),
        }
        return [], state

    def digest(self, config: Optional[Dict[str, Any]] = None) -> List[str]:
        cfg = load_module_config(self.module_config(config))
        relay_url, source = resolve_relay_url(cfg, self.env)
        relay_text = f"설정됨 ({source})" if relay_url else "미설정"
        token_text = "설정됨" if resolve_relay_token(self.env) else "미설정"
        last_text = last_poll_text(self._last_result_state)
        return [
            f"🔁 위젯 원격 업데이트 — {cfg['interval_seconds']}초마다 GET {POLL_PATH} · "
            f"relay_url {relay_text} · token {token_text} · 마지막: {last_text}"
        ]

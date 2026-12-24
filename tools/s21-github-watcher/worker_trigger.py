#!/usr/bin/env python3
"""Termux → kkabi-remote-web Worker 서명 요청 헬퍼 (선택 모듈, 기본 비활성).

설계 지시서 §10~13 요약:
- 기본 WORKER_TRIGGER_ENABLED=false. 켜지 않으면 어떤 요청도 보내지 않는다.
- 허용 명령은 open / state / screenshot 3개뿐. 그 외는 즉시 ValueError 로 거부.
- 페이로드: {device_id, command, timestamp, nonce, request_id}
- 헤더: X-Signature: sha256=<HMAC-SHA256(secret, method + path + timestamp + nonce + body)>
- nonce · request_id 는 매 요청마다 새로 만든다.

주의: 현재 kkabi-remote-web Worker 의 /cmd 엔드포인트는 이 서명 규격이 아니다.
Worker 측에 서명 검증 엔드포인트(기본 경로 /command)가 준비되기 전까지는
WORKER_TRIGGER_ENABLED=false 로 두고, 켤 때는 경로(--path)와 비밀값을 맞춘다.
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import re
import secrets
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Set

ALLOWED_COMMANDS = frozenset({"open", "state", "screenshot"})
DEFAULT_PATH = "/command"
DEFAULT_DEVICE_ID = "s21-01"

_SEEN_NONCES: Set[str] = set()
_SEEN_REQUEST_IDS: Set[str] = set()
_SEEN_LIMIT = 4096

_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


class WorkerTriggerError(RuntimeError):
    """Worker 트리거 설정/요청 오류. 비밀값을 메시지에 넣지 않는다."""


class WorkerTriggerDisabled(WorkerTriggerError):
    """WORKER_TRIGGER_ENABLED 가 false 일 때."""


class _HttpResult:
    __slots__ = ("status", "headers", "body")

    def __init__(self, status: int, body: Any = b"", headers: Optional[Dict[str, Any]] = None) -> None:
        self.status = int(status)
        self.headers = {str(k).lower(): str(v) for k, v in (headers or {}).items()}
        if isinstance(body, bytes):
            self.body = body
        elif body is None:
            self.body = b""
        elif isinstance(body, str):
            self.body = body.encode("utf-8")
        else:
            self.body = json.dumps(body, ensure_ascii=False).encode("utf-8")

    def json(self) -> Any:
        if not self.body:
            return None
        return json.loads(self.body.decode("utf-8", errors="replace"))

    def text(self) -> str:
        return self.body.decode("utf-8", errors="replace")


class _UrllibTransport:
    """stdlib urllib 기반 기본 전송 계층 (self-contained)."""

    def request(self, method: str, url: str, headers: Optional[Dict[str, str]] = None,
                body: Any = None, timeout: float = 15) -> _HttpResult:
        from urllib import error as urlerror
        from urllib import request as urlrequest

        hdrs = dict(headers or {})
        data = None
        if body is not None:
            if isinstance(body, bytes):
                data = body
            elif isinstance(body, str):
                data = body.encode("utf-8")
            else:
                data = json.dumps(body, ensure_ascii=False).encode("utf-8")
                hdrs.setdefault("Content-Type", "application/json")
        req = urlrequest.Request(url, data=data, headers=hdrs, method=method)
        try:
            with urlrequest.urlopen(req, timeout=timeout) as resp:
                status = getattr(resp, "status", 200)
                resp_headers = {k: v for k, v in resp.headers.items()}
                return _HttpResult(status, resp.read(), resp_headers)
        except urlerror.HTTPError as exc:
            try:
                payload = exc.read()
            except Exception:
                payload = b""
            resp_headers = {}
            if exc.headers is not None:
                try:
                    resp_headers = {k: v for k, v in exc.headers.items()}
                except Exception:
                    resp_headers = {}
            return _HttpResult(exc.code, payload, resp_headers)
        except Exception as exc:
            # URL 에 비밀값이 들어갈 수 있으므로 예외 문자열을 전달하지 않는다.
            raise WorkerTriggerError(f"network error: {type(exc).__name__}") from None


def effective_allowed(allowed: Optional[Iterable[str]] = None) -> frozenset:
    """화이트리스트는 항상 ALLOWED_COMMANDS 의 부분집합으로만 좁힐 수 있다(넓힐 수 없음)."""
    if allowed is None:
        return ALLOWED_COMMANDS
    if isinstance(allowed, str):
        allowed = [allowed]
    narrowed = {str(c) for c in allowed}
    return frozenset(ALLOWED_COMMANDS & narrowed)


def validate_command(command: Any, allowed: Optional[Iterable[str]] = None) -> str:
    """허용 명령이 아니면 즉시 ValueError."""
    allowed_set = effective_allowed(allowed)
    if not isinstance(command, str) or command not in allowed_set:
        raise ValueError(f"command not allowed: {command!r} (allowed: {sorted(allowed_set)})")
    return command


def _unique_generated(factory: Callable[[], str], seen: Set[str]) -> str:
    for _ in range(32):
        value = factory()
        if value and value not in seen:
            seen.add(value)
            if len(seen) > _SEEN_LIMIT:
                for old in list(seen)[: _SEEN_LIMIT // 2]:
                    seen.discard(old)
            return value
    raise WorkerTriggerError("could not generate a unique value")


def new_nonce() -> str:
    return secrets.token_hex(16)  # 32 hex chars


def new_request_id() -> str:
    return str(uuid.uuid4())


def canonical_body(payload: Dict[str, Any]) -> str:
    """서명·전송에 함께 쓰는 결정적 JSON 직렬화."""
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def build_payload(device_id: str, command: str, *, now: Optional[float] = None,
                  nonce: Optional[str] = None, request_id: Optional[str] = None,
                  allowed: Optional[Iterable[str]] = None) -> Dict[str, Any]:
    """{device_id, command, timestamp, nonce, request_id} 페이로드를 만든다."""
    validate_command(command, allowed)
    device = str(device_id or "").strip()
    if not device:
        raise ValueError("device_id is required")
    timestamp = int(time.time() if now is None else now)
    nonce_value = str(nonce) if nonce is not None else _unique_generated(new_nonce, _SEEN_NONCES)
    request_id_value = str(request_id) if request_id is not None else _unique_generated(new_request_id, _SEEN_REQUEST_IDS)
    if not nonce_value:
        raise ValueError("nonce must not be empty")
    if not request_id_value:
        raise ValueError("request_id must not be empty")
    return {
        "device_id": device,
        "command": command,
        "timestamp": timestamp,
        "nonce": nonce_value,
        "request_id": request_id_value,
    }


def _body_bytes(body: Any) -> bytes:
    if isinstance(body, bytes):
        return body
    if isinstance(body, str):
        return body.encode("utf-8")
    if isinstance(body, (dict, list)):
        return canonical_body(body).encode("utf-8") if isinstance(body, dict) else json.dumps(
            body, ensure_ascii=False, separators=(",", ":"), sort_keys=True
        ).encode("utf-8")
    raise TypeError("body must be a dict, list, str, or bytes")


def sign_request(secret: Any, method: str, path: str, timestamp: Any, nonce: Any, body: Any) -> str:
    """HMAC-SHA256(secret, METHOD + path + timestamp + nonce + body) → 'sha256=<hex>'."""
    if isinstance(secret, bytes):
        key = secret
    else:
        key = str(secret or "").encode("utf-8")
    if not key:
        raise ValueError("secret is required")
    if not isinstance(path, str) or not path:
        raise ValueError("path is required")
    prefix = (str(method).upper() + path + str(timestamp) + str(nonce)).encode("utf-8")
    digest = hmac.new(key, prefix + _body_bytes(body), hashlib.sha256).hexdigest()
    return "sha256=" + digest


def verify_signature(secret: Any, method: str, path: str, timestamp: Any, nonce: Any,
                     body: Any, signature: Any) -> bool:
    """테스트/Worker 검증용 서명 비교 (상수 시간 비교)."""
    try:
        expected = sign_request(secret, method, path, timestamp, nonce, body)
    except (TypeError, ValueError):
        return False
    return hmac.compare_digest(str(expected), str(signature))


class WorkerTrigger:
    """서명된 Worker POST 요청을 만든다. 기본 비활성."""

    def __init__(self, base_url: str, secret: str, device_id: str = DEFAULT_DEVICE_ID, *,
                 enabled: bool = False, path: str = DEFAULT_PATH, timeout: float = 15,
                 transport: Any = None, allowed_commands: Optional[Iterable[str]] = None,
                 clock: Callable[[], float] = time.time,
                 nonce_factory: Optional[Callable[[], str]] = None,
                 request_id_factory: Optional[Callable[[], str]] = None) -> None:
        self.base_url = str(base_url or "").strip().rstrip("/")
        self._secret = str(secret or "")
        self.device_id = str(device_id or "").strip() or DEFAULT_DEVICE_ID
        self.enabled = bool(enabled)
        path_text = str(path or DEFAULT_PATH)
        self.path = path_text if path_text.startswith("/") else "/" + path_text
        self.timeout = timeout
        self.transport = transport or _UrllibTransport()
        self.allowed_commands = effective_allowed(allowed_commands)
        self._clock = clock
        self._nonce_factory = nonce_factory or new_nonce
        self._request_id_factory = request_id_factory or new_request_id

    @classmethod
    def from_env(cls, env: Dict[str, Any], **kwargs: Any) -> "WorkerTrigger":
        raw_enabled = str(env.get("WORKER_TRIGGER_ENABLED") or "").strip().lower()
        enabled = raw_enabled in ("1", "true", "yes", "on")
        allowed = kwargs.pop("allowed_commands", None)
        return cls(
            base_url=str(env.get("WORKER_BASE_URL") or ""),
            secret=str(env.get("WORKER_TRIGGER_SECRET") or ""),
            device_id=str(env.get("WORKER_DEVICE_ID") or DEFAULT_DEVICE_ID),
            enabled=enabled,
            allowed_commands=allowed,
            **kwargs,
        )

    def build_signed_request(self, command: str, *, now: Optional[float] = None,
                             nonce: Optional[str] = None, request_id: Optional[str] = None) -> Dict[str, Any]:
        # 명령 화이트리스트 검사는 비활성 상태에서도 가장 먼저 한다.
        validate_command(command, self.allowed_commands)
        if not self.enabled:
            raise WorkerTriggerDisabled("WORKER_TRIGGER_ENABLED is false")
        if not self.base_url:
            raise WorkerTriggerError("WORKER_BASE_URL is not set")
        if not self._secret:
            raise WorkerTriggerError("WORKER_TRIGGER_SECRET is not set")

        timestamp = int(self._clock() if now is None else now)
        nonce_value = str(nonce) if nonce is not None else _unique_generated(self._nonce_factory, _SEEN_NONCES)
        request_id_value = str(request_id) if request_id is not None else _unique_generated(
            self._request_id_factory, _SEEN_REQUEST_IDS
        )
        payload = build_payload(
            self.device_id,
            command,
            now=timestamp,
            nonce=nonce_value,
            request_id=request_id_value,
            allowed=self.allowed_commands,
        )
        body = canonical_body(payload)
        signature = sign_request(
            self._secret, "POST", self.path, payload["timestamp"], payload["nonce"], body
        )
        url = self.base_url + self.path
        headers = {
            "Content-Type": "application/json",
            "X-Signature": signature,
        }
        return {
            "method": "POST",
            "url": url,
            "path": self.path,
            "headers": headers,
            "body": body,
            "payload": payload,
            "signature": signature,
        }

    def trigger(self, command: str, *, now: Optional[float] = None,
                nonce: Optional[str] = None, request_id: Optional[str] = None) -> Any:
        req = self.build_signed_request(command, now=now, nonce=nonce, request_id=request_id)
        try:
            resp = self.transport.request(req["method"], req["url"], req["headers"], req["body"], self.timeout)
        except WorkerTriggerError:
            raise
        except Exception as exc:
            raise WorkerTriggerError(f"worker request failed: {type(exc).__name__}") from None
        status = int(getattr(resp, "status", 0))
        if not (200 <= status < 300):
            raise WorkerTriggerError(f"worker HTTP {status}")
        return resp


def _load_env(env_path: Any = ".env") -> Dict[str, str]:
    """환경변수 우선, 없으면 .env 값 (watch_github.py 와 같은 규칙)."""
    env: Dict[str, str] = {}
    path = Path(env_path)
    if path.exists():
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except OSError:
            lines = []
        for raw_line in lines:
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("export "):
                line = line[len("export "):].lstrip()
            if "=" not in line:
                continue
            key, value = line.split("=", 1)
            key = key.strip()
            if not _ENV_KEY_RE.match(key):
                continue
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
                value = value[1:-1]
            env[key] = value
    env.update(os.environ)
    return env


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="worker_trigger.py",
        description="Termux → kkabi-remote-web Worker 서명 요청 (기본 비활성; open/state/screenshot 만 허용)",
    )
    parser.add_argument("--env", default=".env", help="토큰 .env 경로 (기본 .env)")
    parser.add_argument("--config", default=None, help="config.json 경로 (allowed_worker_commands 와 교집합)")
    parser.add_argument("--command", required=True, help="open | state | screenshot")
    parser.add_argument("--path", default=DEFAULT_PATH, help=f"Worker 엔드포인트 경로 (기본 {DEFAULT_PATH})")
    args = parser.parse_args(argv)

    env = _load_env(args.env)
    allowed: Optional[List[str]] = None
    if args.config:
        try:
            cfg = json.loads(Path(args.config).read_text(encoding="utf-8"))
            raw_allowed = cfg.get("allowed_worker_commands") if isinstance(cfg, dict) else None
            if isinstance(raw_allowed, list):
                allowed = [str(c) for c in raw_allowed]
        except (OSError, ValueError):
            allowed = None

    trigger = WorkerTrigger.from_env(env, path=args.path, allowed_commands=allowed)
    try:
        resp = trigger.trigger(args.command)
    except ValueError as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 2
    except WorkerTriggerDisabled as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 3
    except WorkerTriggerError as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 1
    print(f"OK status={getattr(resp, 'status', 0)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

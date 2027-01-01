#!/usr/bin/env python3
"""modules/ssl_cert_watch.py — HTTPS 인증서 만료·응답 감시 모듈 (표준 라이브러리만, 기본 비활성).

`ssl` + `socket` 표준 라이브러리로 대상 호스트의 TLS 인증서 `notAfter` 를 조회해 D-day 를 계산한다.
- `warn_days`(기본 [14, 7, 3, 1]) 단계별로 D-day 알림을 한 번씩 보낸다(같은 단계 중복 알림 방지).
- 인증서 만료(expired)·검증 오류·연결 오류·DNS 실패는 즉시 2줄 경보를 낸다.
- SSRF 가드: `security.normalize_host` 로 IP 리터럴·잘못된 호스트를 차단하고, DNS 해석 결과가
  사설/루프백/링크로컬 등 비공용 IP 면 연결하지 않고 차단 경보를 낸다.
- 테스트용으로 `cert_loader(host, port, timeout) -> {"not_after": epoch|ISO 문자열}` 를 주입할 수 있고,
  DNS 해석은 `resolver(host, port) -> [ip, ...]` 로 주입할 수 있다(오프라인 단위 테스트 100%).
- 인증서가 갱신되면(`notAfter` 증가) 단계 기록을 초기화하고, 이전에 경고했던 경우 갱신 알림을 1회 보낸다.
"""

from __future__ import annotations

import copy
import math
import socket
import ssl
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple
from urllib import parse as urlparse

from security import (
    BLOCKED_HOST_SUFFIXES, BLOCKED_HOSTNAMES, SecurityError, default_resolver,
    is_forbidden_ip, normalize_host,
)

try:
    from .base import Alert, BaseModule, ModuleConfigError, ModuleMetadata
    from .formatting import (
        make_redactor, mask_secrets, normalize_format_mode, two_line_alert,
    )
except ImportError:  # pragma: no cover
    from modules.base import Alert, BaseModule, ModuleConfigError, ModuleMetadata
    from modules.formatting import (
        make_redactor, mask_secrets, normalize_format_mode, two_line_alert,
    )

VERSION = "0.1.0"

DEFAULT_PORT = 443
DEFAULT_WARN_DAYS: Tuple[int, ...] = (14, 7, 3, 1)
DEFAULT_INTERVAL_SECONDS = 21600
DEFAULT_TIMEOUT_SECONDS = 10

DEFAULTS: Dict[str, Any] = {
    "enabled": False,
    "interval_seconds": DEFAULT_INTERVAL_SECONDS,
    "format_mode": "compact",
    "targets": [],
    "warn_days": list(DEFAULT_WARN_DAYS),
    "timeout_seconds": DEFAULT_TIMEOUT_SECONDS,
}

CertLoader = Callable[[str, int, float], Any]
Resolver = Callable[[str, int], List[str]]

_ERROR_LABELS: Dict[str, str] = {
    "invalid_host": "호스트 형식 오류 또는 IP 리터럴(차단)",
    "blocked_host": "내부/로컬 호스트명 차단(SSRF)",
    "dns_failed": "DNS 조회 실패",
    "ssrf_blocked": "사설/루프백 IP 로 해석되어 차단(SSRF)",
}


class SslCertWatchError(Exception):
    """인증서 감시 오류 (비밀값을 메시지에 담지 않는다)."""


# --------------------------------------------------------------------------- 설정

def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _normalize_target(item: Any, index: int) -> Dict[str, Any]:
    if isinstance(item, str):
        text = item.strip()
        if not text:
            raise ModuleConfigError("targets entries must not be empty")
        host_text = text
        port_value: Any = DEFAULT_PORT
        if "://" in text:
            parsed = urlparse.urlsplit(text)
            host_text = parsed.hostname or ""
            if parsed.port is not None:
                port_value = parsed.port
        elif text.count(":") == 1 and not text.startswith("["):
            left, right = text.rsplit(":", 1)
            if right.isdigit():
                host_text, port_value = left, int(right)
        host_text = host_text.strip()
        name = host_text
    elif isinstance(item, dict):
        host_text = str(item.get("host") or "").strip()
        if "://" in host_text:
            parsed = urlparse.urlsplit(host_text)
            host_text = (parsed.hostname or "").strip()
            if "port" not in item and parsed.port is not None:
                item = dict(item, port=parsed.port)
        port_value = item.get("port", DEFAULT_PORT)
        name = str(item.get("name") or host_text or f"target-{index}").strip()
    else:
        raise ModuleConfigError("targets entries must be strings or objects")

    if not host_text or any(ch.isspace() or ord(ch) < 0x21 for ch in host_text):
        raise ModuleConfigError("targets entries need a valid host")
    if isinstance(port_value, bool) or not isinstance(port_value, int) or not (1 <= port_value <= 65535):
        raise ModuleConfigError("targets port must be an integer 1..65535")
    if not name:
        name = host_text
    return {"name": name, "host": host_text.lower(), "port": port_value}


def load_module_config(raw: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """modules.ssl_cert_watch 설정을 기본값과 병합·검증한다(입력 dict 는 변경하지 않는다)."""
    if raw is not None and not isinstance(raw, dict):
        raise ModuleConfigError("ssl_cert_watch config must be an object")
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
    timeout = cfg.get("timeout_seconds")
    if not _is_number(timeout) or float(timeout) < 1:
        raise ModuleConfigError("config value must be a number >= 1: timeout_seconds")

    warn_days = cfg.get("warn_days")
    if (not isinstance(warn_days, list) or not warn_days
            or any(isinstance(d, bool) or not isinstance(d, int) or not (1 <= d <= 365)
                   for d in warn_days)):
        raise ModuleConfigError("config value must be a non-empty list of ints 1..365: warn_days")
    cfg["warn_days"] = sorted(set(int(d) for d in warn_days))

    targets = cfg.get("targets")
    if not isinstance(targets, list):
        raise ModuleConfigError("config value must be a list: targets")
    normalized: List[Dict[str, Any]] = []
    seen_names = set()
    for index, item in enumerate(targets):
        entry = _normalize_target(item, index)
        if entry["name"] in seen_names:
            raise ModuleConfigError(f"duplicate target name: {entry['name']}")
        seen_names.add(entry["name"])
        normalized.append(entry)
    cfg["targets"] = normalized
    return cfg


# --------------------------------------------------------------------------- 인증서 조회

def default_cert_loader(host: str, port: int, timeout: float) -> Dict[str, Any]:
    """표준 라이브러리 ssl+socket 으로 인증서를 검증·조회해 `notAfter` 를 돌려준다."""
    context = ssl.create_default_context()
    with socket.create_connection((host, int(port)), timeout=float(timeout)) as sock:
        with context.wrap_socket(sock, server_hostname=host) as tls_sock:
            cert = tls_sock.getpeercert()
    if not isinstance(cert, dict) or not cert.get("notAfter"):
        raise ValueError("certificate missing notAfter")
    return {"notAfter": cert["notAfter"]}


def _parse_not_after(value: Any) -> float:
    """epoch 숫자·SSL 날짜 문자열·ISO 문자열을 epoch 초로 변환한다."""
    if isinstance(value, bool):
        raise ValueError("invalid not_after")
    if isinstance(value, (int, float)):
        epoch = float(value)
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            raise ValueError("invalid not_after")
        try:
            epoch = float(text)
        except ValueError:
            try:
                epoch = float(ssl.cert_time_to_seconds(text))
            except ValueError:
                try:
                    epoch = datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
                except ValueError:
                    raise ValueError("invalid not_after") from None
    else:
        raise ValueError("invalid not_after")
    if not math.isfinite(epoch):
        raise ValueError("invalid not_after")
    return epoch


def extract_not_after(cert_info: Any) -> float:
    """cert_loader 반환값(dict/숫자/문자열)에서 notAfter epoch 를 뽑는다."""
    if isinstance(cert_info, dict):
        for key in ("not_after", "notAfter"):
            if key in cert_info:
                return _parse_not_after(cert_info[key])
        raise ValueError("cert info missing not_after")
    return _parse_not_after(cert_info)


def compute_stage(not_after: float, now: float,
                  warn_days: Sequence[int]) -> Tuple[Optional[Any], int]:
    """(stage, days_left) — stage 는 `"expired"` 또는 경고 임계값(int), 경고 전이면 None."""
    days_exact = (float(not_after) - float(now)) / 86400.0
    if not_after <= now:
        return "expired", int(math.floor(days_exact))
    days_left = int(math.floor(days_exact))
    for threshold in sorted(set(int(d) for d in warn_days)):
        if days_exact <= threshold:
            return threshold, days_left
    return None, days_left


def _describe_error_code(code: str) -> str:
    if code in _ERROR_LABELS:
        return _ERROR_LABELS[code]
    if code.startswith("tls_error:"):
        return f"인증서/연결 오류({code.split(':', 1)[1]})"
    return "오류"


# --------------------------------------------------------------------------- 모듈

class SslCertWatchModule(BaseModule):
    metadata = ModuleMetadata(
        name="ssl_cert_watch",
        title="HTTPS 인증서 만료·응답 감시",
        default_interval_seconds=DEFAULT_INTERVAL_SECONDS,
        enabled_by_default=False,
        description="호스트 TLS 인증서 만료 D-day 를 단계별로 알리고 오류·만료를 즉시 경보한다.",
    )

    def __init__(self, env: Optional[Dict[str, Any]] = None, *,
                 transport: Any = None, now_fn: Any = None, log: Any = None,
                 resolver: Optional[Resolver] = None,
                 cert_loader: Optional[CertLoader] = None) -> None:
        super().__init__(env, transport=transport, now_fn=now_fn, log=log, resolver=resolver)
        self._cert_loader: CertLoader = cert_loader or default_cert_loader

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
        now_ts = self.now()
        if not cfg["targets"]:
            state["updated_at"] = int(now_ts)
            return alerts, state

        redactor = make_redactor(self.env)
        warn_days = list(cfg["warn_days"])
        timeout = float(cfg["timeout_seconds"])
        resolver = self.resolver or default_resolver

        for target in cfg["targets"]:
            name = target["name"]
            raw_host = target["host"]
            port = int(target["port"])
            entry = targets_state.get(name)
            entry = dict(entry) if isinstance(entry, dict) else {}

            def record_error(code: str) -> None:
                entry["host"] = raw_host
                entry["port"] = port
                entry["last_checked_at"] = int(now_ts)
                entry["last_error"] = code
                if entry.get("last_alerted_error") != code:
                    entry["last_alerted_error"] = code
                    text = two_line_alert(
                        "🚨 SSL 오류", f"{name} ({raw_host}:{port})",
                        _describe_error_code(code), "",
                        {"error": code},
                    )
                    text = mask_secrets(text, redactor=redactor)
                    alerts.append(Alert(
                        key=f"ssl_cert_watch:{name}:error:{code}",
                        text=text,
                        module="ssl_cert_watch",
                        meta={"target": name, "host": raw_host, "port": port, "error": code},
                    ))
                self.log(f"[WARN] ssl_cert_watch {name}: {code}")
                targets_state[name] = entry

            # 1) SSRF 가드 — 호스트 형식/IP 리터럴/로컬 호스트명 차단
            try:
                host = normalize_host(raw_host)
            except SecurityError:
                record_error("invalid_host")
                continue
            if host in BLOCKED_HOSTNAMES or any(host.endswith(suffix) for suffix in BLOCKED_HOST_SUFFIXES):
                record_error("blocked_host")
                continue

            # 2) DNS 해석 결과 검증 — 사설/루프백/링크로컬 차단
            try:
                addresses = list(resolver(host, port) or [])
            except Exception:
                addresses = []
            if not addresses:
                record_error("dns_failed")
                continue
            if any(is_forbidden_ip(address) for address in addresses):
                record_error("ssrf_blocked")
                continue

            # 3) 인증서 조회
            try:
                cert_info = self._cert_loader(host, port, timeout)
                not_after = extract_not_after(cert_info)
            except Exception as exc:  # ssl.SSLError·TimeoutError·ValueError 등
                record_error(f"tls_error:{type(exc).__name__}")
                continue

            # 4) 성공 — 만료일·단계 계산
            expires_dt = datetime.fromtimestamp(not_after, tz=timezone.utc)
            expires_date = expires_dt.strftime("%Y-%m-%d")
            expires_iso = expires_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
            stage, days_left = compute_stage(not_after, now_ts, warn_days)

            prev_not_after = entry.get("not_after")
            prev_alerted = entry.get("alerted_stages")
            prev_alerted = (prev_alerted if isinstance(prev_alerted, list) else [])
            prev_alerted = [s for s in prev_alerted if isinstance(s, (int, str))]
            not_after_changed = (
                isinstance(prev_not_after, (int, float))
                and not isinstance(prev_not_after, bool)
                and abs(float(prev_not_after) - not_after) > 1.0
            )
            if not_after_changed and not_after > float(prev_not_after) and prev_alerted:
                text = two_line_alert(
                    "✅ SSL 갱신", f"{name} ({host}:{port})",
                    f"새 만료 {expires_date} · D-{days_left}", "",
                    {"expires": expires_date, "d_day": days_left},
                )
                text = mask_secrets(text, redactor=redactor)
                alerts.append(Alert(
                    key=f"ssl_cert_watch:{name}:renewed:{expires_date}",
                    text=text,
                    module="ssl_cert_watch",
                    meta={"target": name, "host": host, "port": port,
                          "event": "renewed", "expires": expires_date, "d_day": days_left},
                ))

            alerted_stages = [] if not_after_changed else list(prev_alerted)
            if stage is not None and stage not in alerted_stages:
                alerted_stages.append(stage)
                if stage == "expired":
                    label = "🚨 SSL 만료"
                    summary = f"만료 {expires_date} · 기한 지남"
                else:
                    label = "⏰ SSL 만료임박"
                    summary = f"D-{days_left} · 만료 {expires_date}"
                text = two_line_alert(
                    label, f"{name} ({host}:{port})", summary, "",
                    {"expires": expires_date, "d_day": days_left},
                )
                text = mask_secrets(text, redactor=redactor)
                alerts.append(Alert(
                    key=f"ssl_cert_watch:{name}:{stage}:{expires_date}",
                    text=text,
                    module="ssl_cert_watch",
                    meta={"target": name, "host": host, "port": port,
                          "stage": stage, "expires": expires_date, "d_day": days_left},
                ))

            entry.update({
                "host": host,
                "port": port,
                "not_after": int(round(not_after)),
                "expires": expires_iso,
                "days_left": days_left,
                "alerted_stages": alerted_stages,
                "last_checked_at": int(now_ts),
                "last_error": None,
            })
            entry.pop("last_alerted_error", None)
            targets_state[name] = entry

        state["updated_at"] = int(now_ts)
        state["last_summary"] = {"targets": len(cfg["targets"]), "alerts": len(alerts)}
        self.log(f"[SSL_CERT_WATCH] targets={len(cfg['targets'])} alerts={len(alerts)}")
        return alerts, state

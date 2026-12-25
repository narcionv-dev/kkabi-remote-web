#!/usr/bin/env python3
"""modules/site_health.py — 라이브 URL HTTPS 상태 점검 모듈 (SSRF 가드 적용).

option-pro / kkabi-office / rx-receipt / contact 등 손님에게 보여주는 라이브 페이지의
HTTP 상태 코드와 응답 지연을 주기적으로 확인하고, 연속 실패가 기준을 넘으면 알린다.
모든 요청은 security.py 의 SSRF 가드(HTTPS 전용, allow_hosts, IP/사설망 차단,
리다이렉트 매 홉 검증)를 통과해야 한다.
"""

from __future__ import annotations

import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from security import (
    SSRFBlocked, follow_safe_request, safe_check_url,
)

try:
    from .base import Alert, BaseModule, ModuleConfigError, ModuleMetadata
    from .formatting import (
        FORMAT_MODE_COMPACT, make_redactor, mask_secrets, normalize_format_mode,
        two_line_alert,
    )
except ImportError:  # pragma: no cover
    from modules.base import Alert, BaseModule, ModuleConfigError, ModuleMetadata
    from modules.formatting import (
        FORMAT_MODE_COMPACT, make_redactor, mask_secrets, normalize_format_mode,
        two_line_alert,
    )

VERSION = "2.1.0"

DEFAULT_TARGETS: List[Dict[str, str]] = [
    {"name": "option-pro", "url": "https://narcion-spec.github.io/option-pro/"},
    {"name": "kkabi-office", "url": "https://narcionv-dev.github.io/kkabi-office/"},
    {"name": "rx-receipt", "url": "https://narcion-spec.github.io/option-pro/rx-receipt/"},
    {"name": "contact", "url": "https://narcionv-dev.github.io/kkabi-office/contact/"},
]
DEFAULT_ALLOW_HOSTS = ["narcion-spec.github.io", "narcionv-dev.github.io"]

DEFAULTS: Dict[str, Any] = {
    "enabled": True,
    "interval_seconds": 300,
    "targets": DEFAULT_TARGETS,
    "allow_hosts": DEFAULT_ALLOW_HOSTS,
    "timeout_seconds": 10,
    "max_redirects": 3,
    "failure_threshold": 2,
    # PR-T3 (opt-in): "default" = 기존 포맷 그대로, "compact"/"digest_2line" = 2줄 고정 포맷
    "format_mode": "default",
    # PR-T3: down/recovered dedupe_key 의 시간 버킷(초). 같은 버킷 안에서는 키가 안정적이다.
    "dedupe_bucket_seconds": 3600,
}


def load_module_config(raw: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    cfg: Dict[str, Any] = dict(DEFAULTS)
    if isinstance(raw, dict):
        cfg.update(raw)
    for key, minimum in (("timeout_seconds", 1), ("failure_threshold", 1)):
        value = cfg.get(key)
        if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
            raise ModuleConfigError(f"config value must be an integer >= {minimum}: {key}")
    max_redirects = cfg.get("max_redirects")
    if isinstance(max_redirects, bool) or not isinstance(max_redirects, int) or not (0 <= max_redirects <= 5):
        raise ModuleConfigError("config value max_redirects must be an integer 0..5")
    try:
        cfg["format_mode"] = normalize_format_mode(cfg.get("format_mode"))
    except ValueError as exc:
        raise ModuleConfigError(f"config value format_mode: {exc}") from None
    bucket = cfg.get("dedupe_bucket_seconds")
    if isinstance(bucket, bool) or not isinstance(bucket, int) or bucket < 60:
        raise ModuleConfigError("config value dedupe_bucket_seconds must be an integer >= 60")
    targets = cfg.get("targets")
    if not isinstance(targets, list) or not targets:
        raise ModuleConfigError("config value targets must be a non-empty list")
    normalized: List[Dict[str, str]] = []
    seen = set()
    for item in targets:
        if not isinstance(item, dict):
            raise ModuleConfigError("targets entries must be objects")
        name = str(item.get("name") or "").strip()
        url = item.get("url")
        if not name or not isinstance(url, str) or not url.strip():
            raise ModuleConfigError("targets entries need name and url")
        if name in seen:
            raise ModuleConfigError(f"duplicate target name: {name}")
        seen.add(name)
        normalized.append({"name": name, "url": url.strip()})
    cfg["targets"] = normalized
    allow = cfg.get("allow_hosts")
    if not isinstance(allow, list) or not allow or not all(isinstance(h, str) for h in allow):
        raise ModuleConfigError("config value allow_hosts must be a non-empty list of strings")
    return cfg


def check_single_url(url: str, *, allow_hosts: List[str], transport: Any = None,
                     timeout: float = 10, max_redirects: int = 3,
                     resolver: Any = None) -> Dict[str, Any]:
    """명령용 단일 URL 점검 (SSRF 가드 포함)."""
    return safe_check_url(url, allow_hosts=allow_hosts, transport=transport,
                          timeout=timeout, max_redirects=max_redirects, resolver=resolver)


class SiteHealthModule(BaseModule):
    metadata = ModuleMetadata(
        name="site_health",
        title="라이브 사이트 HTTPS 상태 점검",
        default_interval_seconds=300,
        enabled_by_default=True,
        description="option-pro·kkabi-office·rx-receipt·contact 응답 코드/지연/연속 실패를 감시한다.",
    )

    def check(self, config: Optional[Dict[str, Any]],
              state: Optional[Dict[str, Any]]) -> Tuple[List[Alert], Dict[str, Any]]:
        cfg = load_module_config(self.module_config(config))
        state = self.copy_state(state)
        state.setdefault("version", 1)
        targets_state = state.setdefault("targets", {})
        if not isinstance(targets_state, dict):
            targets_state = {}
            state["targets"] = targets_state

        threshold = int(cfg["failure_threshold"])
        timeout = float(cfg["timeout_seconds"])
        max_redirects = int(cfg["max_redirects"])
        allow_hosts = list(cfg["allow_hosts"])
        bucket_seconds = int(cfg.get("dedupe_bucket_seconds", 3600))
        compact = cfg.get("format_mode") == FORMAT_MODE_COMPACT
        redactor = make_redactor(self.env)
        now_ts = self.now()
        stamp = datetime.fromtimestamp(now_ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

        alerts: List[Alert] = []
        for target in cfg["targets"]:
            name = target["name"]
            url = target["url"]
            ts = targets_state.get(name)
            ts = dict(ts) if isinstance(ts, dict) else {}
            prev_failures = int(ts.get("consecutive_failures") or 0)
            down_alerted = bool(ts.get("down_alerted"))

            started = time.perf_counter()
            error: Optional[str] = None
            status_code: Optional[int] = None
            ok = False
            try:
                _final, resp = follow_safe_request(
                    url, allow_hosts=allow_hosts, transport=self.transport,
                    method="GET", headers={"Accept": "text/html,*/*"},
                    timeout=timeout, max_redirects=max_redirects,
                    resolver=self.resolver,
                )
                status_code = int(resp.status)
                ok = 200 <= status_code < 300
                if not ok:
                    error = f"HTTP {status_code}"
            except SSRFBlocked as exc:
                error = f"ssrf_blocked: {exc}"
                self.log(f"[WARN] site_health {name}: {error}")
            except Exception as exc:
                error = f"network_error: {type(exc).__name__}"
                self.log(f"[WARN] site_health {name}: {error}")
            latency_ms = round((time.perf_counter() - started) * 1000.0, 1)

            ts["last_checked_at"] = int(now_ts)
            ts["last_status"] = status_code
            ts["last_latency_ms"] = latency_ms
            ts["last_error"] = error
            ts["checked"] = True

            if ok:
                was_down = down_alerted
                ts["consecutive_failures"] = 0
                ts["down_alerted"] = False
                ts["last_ok_at"] = int(now_ts)
                if was_down:
                    # 안정 dedupe_key: 복구된 장애 에피소드의 시작(down_since)을 revision 으로 쓴다.
                    # (같은 에피소드에서 재생성돼도 키가 같아 중복 억제가 가능)
                    anchor = ts.get("down_since")
                    if isinstance(anchor, bool) or not isinstance(anchor, int):
                        anchor = ts.get("failure_since")
                    if isinstance(anchor, bool) or not isinstance(anchor, int):
                        anchor = int(now_ts // bucket_seconds)
                    key = f"site_health:{name}:recovered:{anchor}"
                    if compact:
                        text = two_line_alert(
                            "✅ RECOVERED", name,
                            f"HTTP {status_code} · {latency_ms} ms",
                            url,
                            {"event": "recovered", "latency_ms": latency_ms},
                        )
                        text = mask_secrets(text, redactor=redactor)
                    else:
                        text = "\n".join([
                            "✅ 사이트 복구됨",
                            f"{name} — HTTP {status_code} · {latency_ms} ms",
                            url,
                            f"확인: {stamp}",
                        ])
                    alerts.append(Alert(
                        key=key,
                        text=text,
                        module="site_health",
                        meta={"target": name, "event": "recovered", "episode": anchor},
                    ))
                ts.pop("down_since", None)
                ts.pop("failure_since", None)
            else:
                failures = prev_failures + 1
                ts["consecutive_failures"] = failures
                if prev_failures == 0 or not isinstance(ts.get("failure_since"), int):
                    ts["failure_since"] = int(now_ts)
                if failures >= threshold and not down_alerted:
                    ts["down_alerted"] = True
                    ts["down_since"] = ts.get("failure_since") or int(now_ts)
                    ts["last_down_alert_at"] = int(now_ts)
                    # 안정 dedupe_key: `source:event:objectID:bucket` — 현재 시각(now_ts) 원값을
                    # 키에 그대로 넣지 않고, 시간 버킷으로 안정화해 같은 down 지속 중 재발송을 억제.
                    bucket = int(now_ts // bucket_seconds)
                    key = f"site_health:{name}:down:{bucket}"
                    if compact:
                        text = two_line_alert(
                            "🚨 DOWN", name,
                            f"연속 실패 {failures}회 · {error or 'unknown'}",
                            url,
                            {"event": "down", "latency_ms": latency_ms},
                        )
                        text = mask_secrets(text, redactor=redactor)
                    else:
                        lines = [
                            "🚨 사이트 장애 감지",
                            f"{name} — 연속 실패 {failures}회",
                            f"상태: {error or 'unknown'}",
                            f"지연: {latency_ms} ms",
                            url,
                            f"확인: {stamp}",
                        ]
                        text = "\n".join(lines)
                    alerts.append(Alert(
                        key=key,
                        text=text,
                        module="site_health",
                        meta={"target": name, "event": "down", "bucket": bucket},
                    ))
            targets_state[name] = ts

        state["updated_at"] = int(now_ts)
        state["last_summary"] = {"targets": len(cfg["targets"]), "alerts": len(alerts)}
        self.log(f"[SITE_HEALTH] targets={len(cfg['targets'])} alerts={len(alerts)}")
        return alerts, state

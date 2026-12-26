#!/usr/bin/env python3
"""modules/rate_watch.py — 환율 기준선 알림 모듈 (open.er-api.com, API 키 불필요, 기본 비활성).

- `https://open.er-api.com/v6/latest/KRW` (무료 공개 API)를 GET 해서 KRW 기준 `rates`
  (1 KRW = x 외화)를 받아 역수로 환산한다: `1 USD = N KRW`, `100 JPY = N KRW`.
  (2026-12-26 실측 응답: `result: "success"`, `base_code: "KRW"`,
   `rates.USD: 0.000749` → 1 USD = 1,335.11 KRW,
   `rates.JPY: 0.121127` → 100 JPY = 825.58 KRW,
   `rates.CNY: 0.005011` → 1 CNY = 199.56 KRW.)
- `thresholds` 로 통화별 하한(`below`)·상한(`above`) 기준선을 둔다.
  예: `{"USD": {"below": 1350, "above": 1500}, "JPY100": {"below": 900, "above": 1000}}`
  - `below`: 값이 기준선 **이하**(<=)일 때, `above`: 값이 기준선 **이상**(>=)일 때 알린다.
  - 기호는 `USD` = 1 단위, `JPY100` = 100 단위(`<코드>100`). 값은 원(KRW) 단위다.
- 같은 통화·같은 방향·같은 날짜(KST)에는 한 번만 알린다(dedupe).
  같은 날 반대 방향(하한→상한 등)이나 다음 날(KST) 다시 조건을 만족하면 다시 알린다.
- 네트워크·HTTP·JSON·환산 오류는 예외 없이 기존 상태를 유지하고 실패 사유만 기록한다.
- 모든 요청은 security.py 의 SSRF 가드(HTTPS·allow_hosts·DNS·리다이렉트 매 홉 검증)를 통과한다.
"""

from __future__ import annotations

import math
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional, Tuple

from security import NetworkError, SSRFBlocked, follow_safe_request

try:
    from .base import Alert, BaseModule, ModuleConfigError, ModuleMetadata
    from .formatting import make_redactor, mask_secrets
except ImportError:  # pragma: no cover
    from modules.base import Alert, BaseModule, ModuleConfigError, ModuleMetadata
    from modules.formatting import make_redactor, mask_secrets

VERSION = "0.1.0"
KST = timezone(timedelta(hours=9))

DEFAULT_URL = "https://open.er-api.com/v6/latest/KRW"
DEFAULT_ALLOW_HOSTS = ["open.er-api.com"]
DEFAULT_THRESHOLDS: Dict[str, Dict[str, float]] = {
    "USD": {"below": 1350, "above": 1500},
    "JPY100": {"below": 900, "above": 1000},
}

DEFAULTS: Dict[str, Any] = {
    "enabled": False,
    "interval_seconds": 3600,
    "url": DEFAULT_URL,
    "allow_hosts": list(DEFAULT_ALLOW_HOSTS),
    "thresholds": DEFAULT_THRESHOLDS,
    "request_timeout_seconds": 15,
    "max_redirects": 3,
    "max_response_bytes": 200000,
}

_SYMBOL_RE = re.compile(r"^(?P<code>[A-Z]{3})(?P<mult>100)?$")


class RateDataError(ValueError):
    """환율 응답/환산 데이터 오류 (예외를 밖으로 던지지 않고 사유로만 기록한다)."""


def parse_symbol(symbol: Any) -> Tuple[str, int]:
    """`USD` → ('USD', 1), `JPY100` → ('JPY', 100). 잘못된 기호는 ModuleConfigError."""
    match = _SYMBOL_RE.match(symbol) if isinstance(symbol, str) else None
    if not match:
        raise ModuleConfigError(f"invalid threshold symbol: {symbol!r} (use e.g. USD or JPY100)")
    code = match.group("code")
    multiplier = 100 if match.group("mult") else 1
    return code, multiplier


def load_module_config(raw: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    cfg: Dict[str, Any] = dict(DEFAULTS)
    cfg["allow_hosts"] = list(DEFAULT_ALLOW_HOSTS)
    cfg["thresholds"] = {k: dict(v) for k, v in DEFAULT_THRESHOLDS.items()}
    if isinstance(raw, dict):
        cfg.update(raw)

    for key, minimum, maximum in (
        ("interval_seconds", 10, None),
        ("max_redirects", 0, 5),
        ("max_response_bytes", 1024, None),
    ):
        value = cfg.get(key)
        if isinstance(value, bool) or not isinstance(value, int):
            raise ModuleConfigError(f"config value must be an integer: {key}")
        if value < minimum or (maximum is not None and value > maximum):
            raise ModuleConfigError(f"config value out of range: {key}")

    timeout = cfg.get("request_timeout_seconds")
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or timeout < 1:
        raise ModuleConfigError("config value must be >= 1: request_timeout_seconds")

    url = cfg.get("url")
    if not isinstance(url, str) or not url.strip():
        raise ModuleConfigError("config value url must be a non-empty string")
    cfg["url"] = url.strip()

    allow = cfg.get("allow_hosts")
    if not isinstance(allow, list) or not allow or not all(isinstance(h, str) and h.strip() for h in allow):
        raise ModuleConfigError("config value allow_hosts must be a non-empty list of strings")

    thresholds = cfg.get("thresholds")
    if not isinstance(thresholds, dict) or not thresholds:
        raise ModuleConfigError("config value thresholds must be a non-empty object")
    normalized: Dict[str, Dict[str, float]] = {}
    for symbol, spec in thresholds.items():
        parse_symbol(symbol)
        if not isinstance(spec, dict):
            raise ModuleConfigError(f"thresholds.{symbol} must be an object")
        entry: Dict[str, float] = {}
        for bound in ("below", "above"):
            val = spec.get(bound)
            if val is None:
                continue
            if (isinstance(val, bool) or not isinstance(val, (int, float))
                    or not math.isfinite(float(val)) or float(val) <= 0):
                raise ModuleConfigError(f"thresholds.{symbol}.{bound} must be a positive number")
            entry[bound] = float(val)
        if not entry:
            raise ModuleConfigError(f"thresholds.{symbol} needs below and/or above")
        if "below" in entry and "above" in entry and entry["below"] >= entry["above"]:
            raise ModuleConfigError(f"thresholds.{symbol}.below must be less than above")
        normalized[symbol] = entry
    cfg["thresholds"] = normalized
    return cfg


def parse_rates_payload(payload: Any) -> Tuple[Dict[str, Any], Any]:
    """open.er-api.com 응답 JSON 을 검증하고 (rates, time_last_update_unix) 를 돌려준다."""
    if not isinstance(payload, dict):
        raise RateDataError("JSON root is not an object")
    result = payload.get("result")
    if result != "success":
        raise RateDataError(f"API result is not success: {str(result)[:40]!r}")
    base = str(payload.get("base_code") or "").strip().upper()
    if base != "KRW":
        raise RateDataError(f"unexpected base_code: {base[:10]!r}")
    rates = payload.get("rates")
    if not isinstance(rates, dict) or not rates:
        raise RateDataError("rates object is missing")
    return rates, payload.get("time_last_update_unix")


def compute_krw_rates(rates: Dict[str, Any], symbols: Iterable[str]) -> Dict[str, float]:
    """KRW 기준 rates(1 KRW = x 외화)를 통화 단위당 원(KRW)으로 역수 환산한다.

    예: rates.USD=0.000749 → `USD` = 1 USD = 1,335.11 KRW,
        rates.JPY=0.121127 → `JPY100` = 100 JPY = 825.58 KRW.
    """
    out: Dict[str, float] = {}
    for symbol in symbols:
        code, multiplier = parse_symbol(symbol)
        raw = rates.get(code)
        if (isinstance(raw, bool) or not isinstance(raw, (int, float))
                or not math.isfinite(float(raw)) or float(raw) <= 0):
            raise RateDataError(f"missing_rate: {code}")
        out[symbol] = float(multiplier) / float(raw)
    return out


def _unix_to_kst(value: Any) -> Optional[datetime]:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
        return None
    try:
        return datetime.fromtimestamp(float(value), tz=timezone.utc).astimezone(KST)
    except (OverflowError, OSError, ValueError):
        return None


def _fmt_number(value: float) -> str:
    number = float(value)
    return f"{number:,.0f}" if number.is_integer() else f"{number:,.2f}"


def format_rate_alert(symbol: str, direction: str, value: float, threshold: float, *,
                      now_kst: datetime, updated_kst: Optional[datetime] = None,
                      redactor: Any = None) -> str:
    """기준선 도달 알림 문구를 만든다."""
    code, multiplier = parse_symbol(symbol)
    label = "하한" if direction == "below" else "상한"
    sign = "≤" if direction == "below" else "≥"
    amount = f"{multiplier} {code}"
    lines = [
        f"💱 환율 기준선 도달 — {symbol} {label} ({sign} {_fmt_number(threshold)})",
        f"{amount} = {value:,.2f} KRW",
    ]
    stamp = f"확인 {now_kst.month}/{now_kst.day} {now_kst:%H:%M} KST"
    if updated_kst is not None:
        stamp += f" · 고시 {updated_kst.month}/{updated_kst.day} {updated_kst:%H:%M} KST"
    lines.append(stamp)
    text = "\n".join(lines)
    if redactor is not None:
        text = mask_secrets(text, redactor=redactor)
    return text


class RateWatchModule(BaseModule):
    metadata = ModuleMetadata(
        name="rate_watch",
        title="환율 기준선 알림",
        default_interval_seconds=3600,
        enabled_by_default=False,
        description="open.er-api.com KRW 환율로 USD·100 JPY 등 기준선(하한/상한) 도달을 하루 1회 알린다.",
    )

    def _record_failure(self, state: Dict[str, Any], reason: str, now_ts: int,
                        redactor: Any) -> Tuple[List[Alert], Dict[str, Any]]:
        prev = state.get("consecutive_failures")
        state["consecutive_failures"] = (prev + 1 if isinstance(prev, int) and not isinstance(prev, bool) else 1)
        state["last_error"] = mask_secrets(reason, redactor=redactor)[:300]
        state["last_failure_at"] = now_ts
        state["updated_at"] = now_ts
        self.log(f"[WARN] rate_watch: {state['last_error']}")
        return [], state

    def check(self, config: Optional[Dict[str, Any]],
              state: Optional[Dict[str, Any]]) -> Tuple[List[Alert], Dict[str, Any]]:
        cfg = load_module_config(self.module_config(config))
        state = self.copy_state(state)
        state.setdefault("version", 1)

        now_ts = int(self.now())
        now_kst = datetime.fromtimestamp(self.now(), tz=timezone.utc).astimezone(KST)
        today = now_kst.date().isoformat()
        redactor = make_redactor(self.env)
        state["last_checked_at"] = now_ts

        try:
            _final, resp = follow_safe_request(
                cfg["url"],
                allow_hosts=list(cfg["allow_hosts"]),
                transport=self.transport,
                method="GET",
                headers={"Accept": "application/json"},
                timeout=float(cfg["request_timeout_seconds"]),
                max_redirects=int(cfg["max_redirects"]),
                max_bytes=int(cfg["max_response_bytes"]),
                resolver=self.resolver,
            )
            status = int(resp.status)
            if not 200 <= status < 300:
                return self._record_failure(state, f"http_status: {status}", now_ts, redactor)
            try:
                payload = resp.json()
            except Exception:
                return self._record_failure(state, "invalid_json: response is not valid JSON",
                                            now_ts, redactor)
            rates, updated_raw = parse_rates_payload(payload)
            values = compute_krw_rates(rates, list(cfg["thresholds"].keys()))
        except SSRFBlocked as exc:
            return self._record_failure(state, f"ssrf_blocked: {exc}", now_ts, redactor)
        except NetworkError as exc:
            return self._record_failure(state, f"network_error: {exc}", now_ts, redactor)
        except RateDataError as exc:
            return self._record_failure(state, f"rate_data_error: {exc}", now_ts, redactor)
        except Exception as exc:  # 예상 밖 오류도 밖으로 던지지 않는다
            return self._record_failure(state, f"error: {type(exc).__name__}", now_ts, redactor)

        alerted = state.get("alerted")
        if not isinstance(alerted, dict):
            alerted = {}
        state["alerted"] = alerted
        updated_kst = _unix_to_kst(updated_raw)

        alerts: List[Alert] = []
        for symbol, spec in cfg["thresholds"].items():
            value = values[symbol]
            hits: List[Tuple[str, float]] = []
            if "below" in spec and value <= spec["below"]:
                hits.append(("below", spec["below"]))
            if "above" in spec and value >= spec["above"]:
                hits.append(("above", spec["above"]))
            for direction, threshold in hits:
                symbol_hist = alerted.get(symbol)
                if not isinstance(symbol_hist, dict):
                    symbol_hist = {}
                    alerted[symbol] = symbol_hist
                if symbol_hist.get(direction) == today:
                    continue  # 같은 방향·같은 날짜(KST) 중복 알림 방지
                symbol_hist[direction] = today
                text = format_rate_alert(
                    symbol, direction, value, threshold,
                    now_kst=now_kst, updated_kst=updated_kst, redactor=redactor,
                )
                alerts.append(Alert(
                    key=f"rate_watch:{symbol}:{direction}:{today}",
                    text=text,
                    module="rate_watch",
                    meta={
                        "symbol": symbol,
                        "direction": direction,
                        "value": round(value, 4),
                        "threshold": threshold,
                        "date": today,
                    },
                ))

        state["last_rates"] = {symbol: round(value, 4) for symbol, value in values.items()}
        state["last_success_at"] = now_ts
        state["last_error"] = None
        state["consecutive_failures"] = 0
        state["updated_at"] = now_ts
        state["last_summary"] = {"date": today, "alerts": len(alerts)}
        self.log(f"[RATE_WATCH] checked={len(values)} alerts={len(alerts)} date={today}")
        return alerts, state

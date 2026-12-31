#!/usr/bin/env python3
"""modules/status_metrics.py — S21 상태 지표(/metrics) 빌더 + 15분 push 모듈 (기본 비활성 · opt-in).

갤럭시 S26 Ultra 홈 화면 KWGT 위젯이 Cloudflare Worker 의 `GET /metrics` 를 읽어
배터리·RSS·디스크·큐·플래그·AI 상태와 시간대별(아침·낮·저녁·밤) 뉴스·일정 문구를 띄운다.
이 모듈은 그 최신 지표 1건을 만들어 Worker `POST /metrics` 로 덮어쓰기 push 한다.

- 기본 간격 **900초(15분)** = 하루 96 write → KV 무료 한도(1,000 write/일) 안에서 여유를 남긴다.
- payload 필드(Worker `worker/src/metrics.ts` 가 같은 스키마를 엄격 검증):
  - `updated_at` ISO 8601 KST (`+09:00`)
  - `slot` 현재 KST 시각 기준 자동 판정 — morning 06~11 · day 11~19 · evening 19~24 · night 00~06
  - `device` `battery_pct` · `charging` · `temp_c` (`termux-battery-status` 파서, 미지원 환경은 null)
  - `worker` `rss_mb`(worker_health.read_rss_mb 재사용) · `disk_free_mb` · `log_bytes` · `interval_seconds`
  - `queue` `open` · `running` · `done` · `failed` (s21-task-queue 카운트 구조, 로컬 JSON/설정에서 읽기)
  - `flags` 요약 dict (bool/int 값만, 최대 32개)
  - `ai` provider 상태 요약 (`provider`·`configured`·`groq`·`openrouter` — 키 원문 절대 금지)
  - `ticker` 시간대별 문구 4슬롯 × `title`·`news`·`schedule`·`note`
    (로컬 JSON 파일/설정에서 읽기 · 최대 길이 제한 · `SecretRedactor` 이중 마스킹)
- push 실패(HTTP 오류·타임아웃·URL 거부)는 예외를 삼키고 로그만 남긴다 — 워커를 중단시키지 않는다.
- 외부 패키지 없음(표준 라이브러리만) · 셸 실행은 `termux-battery-status` 1개뿐 ·
  relay_url 은 https + `allow_hosts`(기본 `workers.dev`)만 허용해 토큰이 다른 호스트로 나가지 않는다.
"""

from __future__ import annotations

import copy
import ipaddress
import json
import math
import re
import shutil
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple
from urllib import parse as urlparse

from security import UrllibTransport

try:
    from .base import BaseModule, ModuleConfigError, ModuleMetadata
    from .formatting import make_redactor, mask_secrets, truncate_codepoints
    from .worker_health import read_rss_mb
except ImportError:  # pragma: no cover
    from modules.base import BaseModule, ModuleConfigError, ModuleMetadata
    from modules.formatting import make_redactor, mask_secrets, truncate_codepoints
    from modules.worker_health import read_rss_mb

VERSION = "0.1.0"

KST = timezone(timedelta(hours=9))
DEFAULT_INTERVAL_SECONDS = 900
METRICS_PATH = "/metrics"
MAX_PAYLOAD_BYTES = 16 * 1024
MAX_TICKER_FILE_BYTES = 64 * 1024
MAX_JSON_FILE_BYTES = 64 * 1024
DEFAULT_MAX_TICKER_CHARS = 120
MAX_TICKER_CHARS_LIMIT = 200
MAX_FLAGS = 32
MAX_QUEUE_COUNT = 1_000_000
DEFAULT_ALLOW_HOSTS: Tuple[str, ...] = ("workers.dev",)
# relay_url 우선순위: config.modules.status_metrics.relay_url → .env RELAY_URL → .env WORKER_BASE_URL.
RELAY_URL_ENV_KEYS: Tuple[str, ...] = ("RELAY_URL", "WORKER_BASE_URL")
# Worker /metrics push 토큰 키(둘 다 Worker RELAY_TOKEN 전용 — 다른 서비스 토큰은 절대 쓰지 않는다).
RELAY_TOKEN_ENV_KEYS: Tuple[str, ...] = ("RELAY_TOKEN", "KKABI_REMOTE_RELAY_TOKEN")
LAST_ERROR_PATTERN = re.compile(r"^[A-Za-z0-9_]{1,40}$")

SLOTS: Tuple[str, ...] = ("morning", "day", "evening", "night")
SLOT_LABELS: Dict[str, str] = {"morning": "아침", "day": "낮", "evening": "저녁", "night": "밤"}
TICKER_FIELDS: Tuple[str, ...] = ("title", "news", "schedule", "note")
QUEUE_KEYS: Tuple[str, ...] = ("open", "running", "done", "failed")

HOSTNAME_PATTERN = re.compile(
    r"^(?=.{1,253}$)[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
    r"(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*$"
)
FLAG_KEY_PATTERN = re.compile(r"^[a-z][a-z0-9_.-]{0,63}$")
PROVIDER_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
METRICS_PATH_PATTERN = re.compile(r"^/[A-Za-z0-9_./-]{0,64}$")

# SecretRedactor(security.py)에는 없지만 Worker `/metrics` 비밀값 검사가 거부하는 패턴(JWT·xox).
# 이중 마스킹 뒤에 적용해, 마스킹된 문구가 Worker 400 거부로 push 자체가 실패하지 않게 한다.
_EXTRA_WORKER_SECRET_PATTERNS: Tuple[Tuple[re.Pattern, str], ...] = (
    (re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b"), "***"),
    (re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"), "xox***"),
)


def _mask_extra_secrets(text: str) -> str:
    out = text
    for pattern, replacement in _EXTRA_WORKER_SECRET_PATTERNS:
        out = pattern.sub(replacement, out)
    return out

DEFAULTS: Dict[str, Any] = {
    "enabled": False,
    "interval_seconds": DEFAULT_INTERVAL_SECONDS,
    "relay_url": "",
    "metrics_path": METRICS_PATH,
    "request_timeout_seconds": 10,
    "ticker": {},
    "ticker_file": "",
    "max_ticker_chars": DEFAULT_MAX_TICKER_CHARS,
    "queue": {},
    "queue_file": "",
    "flags": {},
    "flags_file": "",
    "allow_hosts": ["workers.dev"],
}

# (필드, 최소값, 최대값) — int 가 아니거나 범위 밖이면 ModuleConfigError
_INT_FIELDS: Tuple[Tuple[str, int, Optional[int]], ...] = (
    ("interval_seconds", 10, 86_400),
    ("request_timeout_seconds", 1, 120),
    ("max_ticker_chars", 1, MAX_TICKER_CHARS_LIMIT),
)

_STRING_FIELDS: Tuple[str, ...] = (
    "relay_url", "metrics_path", "ticker_file", "queue_file", "flags_file",
)

_DICT_FIELDS: Tuple[str, ...] = ("ticker", "queue", "flags")


# --------------------------------------------------------------------------- 설정


def _valid_host_pattern(host: Any) -> bool:
    return isinstance(host, str) and bool(HOSTNAME_PATTERN.match(host.strip().lower()))


def load_module_config(raw: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """modules.status_metrics 설정을 기본값과 병합하고 검증한다(입력 dict 는 변경하지 않는다)."""
    if raw is not None and not isinstance(raw, dict):
        raise ModuleConfigError("status_metrics config must be an object")
    cfg: Dict[str, Any] = copy.deepcopy(DEFAULTS)
    if isinstance(raw, dict):
        for key, value in raw.items():
            cfg[key] = copy.deepcopy(value)
    if not isinstance(cfg.get("enabled"), bool):
        raise ModuleConfigError("config value must be a boolean: enabled")
    for key, minimum, maximum in _INT_FIELDS:
        value = cfg.get(key)
        if isinstance(value, bool) or not isinstance(value, int):
            raise ModuleConfigError(f"config value must be an integer: {key}")
        if value < minimum or (maximum is not None and value > maximum):
            raise ModuleConfigError(f"config value out of range: {key}")
    for key in _STRING_FIELDS:
        value = cfg.get(key)
        if not isinstance(value, str):
            raise ModuleConfigError(f"config value must be a string: {key}")
        cfg[key] = value.strip()
    metrics_path = str(cfg["metrics_path"])
    if (not METRICS_PATH_PATTERN.match(metrics_path) or ".." in metrics_path
            or "//" in metrics_path):
        raise ModuleConfigError("config value is invalid: metrics_path")
    for key in _DICT_FIELDS:
        if not isinstance(cfg.get(key), dict):
            raise ModuleConfigError(f"config value must be an object: {key}")
    allow_hosts = cfg.get("allow_hosts")
    if (not isinstance(allow_hosts, (list, tuple)) or not allow_hosts
            or len(allow_hosts) > 16 or not all(_valid_host_pattern(h) for h in allow_hosts)):
        raise ModuleConfigError("config value must be a list of hostnames: allow_hosts")
    cfg["allow_hosts"] = [str(h).strip().lower() for h in allow_hosts]
    return cfg


# --------------------------------------------------------------------------- 시간대


def slot_for_hour(hour: int) -> str:
    """KST 시(0~23)로 위젯 시간대를 정한다 — morning 06~11 · day 11~19 · evening 19~24 · night 00~06."""
    if isinstance(hour, bool) or not isinstance(hour, int) or not 0 <= hour <= 23:
        raise ValueError("hour must be an integer 0..23")
    if 6 <= hour < 11:
        return "morning"
    if 11 <= hour < 19:
        return "day"
    if 19 <= hour < 24:
        return "evening"
    return "night"


def slot_for_timestamp(now_ts: float) -> str:
    """epoch 초를 KST 로 바꿔 현재 시간대 슬롯을 돌려준다."""
    return slot_for_hour(datetime.fromtimestamp(float(now_ts), tz=KST).hour)


def kst_iso(now_ts: float) -> str:
    """epoch 초 → ISO 8601 KST 문자열(`2027-01-01T00:50:01+09:00`)."""
    return datetime.fromtimestamp(float(now_ts), tz=KST).isoformat(timespec="seconds")


# --------------------------------------------------------------------------- 배터리


def _empty_device() -> Dict[str, Any]:
    return {"battery_pct": None, "charging": None, "temp_c": None}


def parse_battery_status(raw: Any) -> Dict[str, Any]:
    """`termux-battery-status` JSON(또는 dict)을 `{battery_pct, charging, temp_c}` 로 파싱한다.

    - percent 0~100 숫자만 battery_pct (아니면 None)
    - status: CHARGING·FULL → True / DISCHARGING·NOT_CHARGING·UNPLUGGED → False / 그 밖은 None
    - temperature -50~150 숫자만 temp_c (아니면 None)
    - 문자열이 깨졌거나 dict 가 아니면 전부 None
    """
    out = _empty_device()
    data: Any = raw
    if isinstance(raw, (bytes, bytearray)):
        raw = raw.decode("utf-8", errors="replace")
    if isinstance(raw, str):
        try:
            data = json.loads(raw)
        except (ValueError, TypeError):
            return out
    if not isinstance(data, dict):
        return out

    percent = data.get("percent")
    if (isinstance(percent, (int, float)) and not isinstance(percent, bool)
            and math.isfinite(float(percent)) and 0 <= float(percent) <= 100):
        value = float(percent)
        out["battery_pct"] = int(value) if value.is_integer() else round(value, 1)

    status = data.get("status")
    if isinstance(status, str):
        word = status.strip().upper()
        if word in ("CHARGING", "FULL"):
            out["charging"] = True
        elif word in ("DISCHARGING", "NOT_CHARGING", "UNPLUGGED"):
            out["charging"] = False

    temp = data.get("temperature")
    if (isinstance(temp, (int, float)) and not isinstance(temp, bool)
            and math.isfinite(float(temp)) and -50 <= float(temp) <= 150):
        out["temp_c"] = round(float(temp), 1)
    return out


def read_termux_battery(runner: Optional[Callable[[], Any]] = None, *,
                        timeout: float = 5.0) -> Dict[str, Any]:
    """`termux-battery-status` 를 실행해 파싱한다. 명령이 없거나 실패하면 전부 None."""
    try:
        if runner is not None:
            raw = runner()
        else:
            proc = subprocess.run(
                ["termux-battery-status"], capture_output=True, text=True,
                timeout=float(timeout), check=False,
            )
            if getattr(proc, "returncode", 1) != 0:
                return _empty_device()
            raw = proc.stdout
    except Exception:  # 명령 없음·타임아웃·OS 오류 — 모두 null 로 대체
        return _empty_device()
    return parse_battery_status(raw)


def normalize_device(raw: Any) -> Dict[str, Any]:
    """device dict 를 Worker 스키마 범위로 정규화한다(잘못된 값은 None)."""
    out = _empty_device()
    if not isinstance(raw, dict):
        return out
    pct = raw.get("battery_pct")
    if (isinstance(pct, (int, float)) and not isinstance(pct, bool)
            and math.isfinite(float(pct)) and 0 <= float(pct) <= 100):
        value = float(pct)
        out["battery_pct"] = int(value) if value.is_integer() else round(value, 1)
    charging = raw.get("charging")
    if isinstance(charging, bool):
        out["charging"] = charging
    temp = raw.get("temp_c")
    if (isinstance(temp, (int, float)) and not isinstance(temp, bool)
            and math.isfinite(float(temp)) and -50 <= float(temp) <= 150):
        out["temp_c"] = round(float(temp), 1)
    return out


# --------------------------------------------------------------------------- 워커 상태


def _optional_number(value: Any, *, digits: int = 1, minimum: float = 0.0,
                     maximum: float = 1e12) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if not math.isfinite(number) or number < minimum or number > maximum:
        return None
    return round(number, digits)


def normalize_worker(raw: Any, interval_seconds: Optional[int] = None) -> Dict[str, Any]:
    """worker dict 를 Worker 스키마 범위로 정규화한다."""
    source = raw if isinstance(raw, dict) else {}
    interval = source.get("interval_seconds", interval_seconds)
    if (isinstance(interval, bool) or not isinstance(interval, int)
            or not 10 <= interval <= 86_400):
        interval = None
    log_bytes = source.get("log_bytes")
    if (isinstance(log_bytes, bool) or not isinstance(log_bytes, int)
            or not 0 <= log_bytes <= 1_000_000_000_000):
        log_bytes = None
    return {
        "rss_mb": _optional_number(source.get("rss_mb"), maximum=10_000_000),
        "disk_free_mb": _optional_number(source.get("disk_free_mb"), maximum=1_000_000_000),
        "log_bytes": log_bytes,
        "interval_seconds": interval,
    }


def read_disk_free_mb(base_dir: Any, disk_usage_fn: Optional[Callable[[Any], Any]] = None) -> Optional[float]:
    usage_fn = disk_usage_fn or shutil.disk_usage
    try:
        usage = usage_fn(str(base_dir))
        return round(float(usage.free) / (1024 * 1024), 1)
    except Exception:
        return None


def read_log_bytes(base_dir: Any, filename: str = "worker.log") -> int:
    try:
        return int((Path(base_dir) / filename).stat().st_size)
    except OSError:
        return 0


# --------------------------------------------------------------------------- 큐·플래그·AI


def normalize_queue_counts(raw: Any) -> Dict[str, int]:
    """queue dict 를 `{open, running, done, failed}` 0 이상 정수로 정규화한다(없으면 0)."""
    out: Dict[str, int] = {key: 0 for key in QUEUE_KEYS}
    if not isinstance(raw, dict):
        return out
    for key in QUEUE_KEYS:
        value = raw.get(key)
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
            out[key] = min(value, MAX_QUEUE_COUNT)
    return out


def _resolve_path(base_dir: Any, raw_path: str) -> Path:
    path = Path(raw_path)
    return path if path.is_absolute() else Path(base_dir) / path


def _read_json_object(path: Path, *, max_bytes: int, log: Optional[Callable[[str], None]] = None,
                      label: str = "json") -> Dict[str, Any]:
    try:
        if path.stat().st_size > max_bytes:
            if callable(log):
                log(f"[WARN] status_metrics: {label} too large — ignored")
            return {}
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return {}
    if not isinstance(data, dict):
        if callable(log):
            log(f"[WARN] status_metrics: {label} must be a JSON object — ignored")
        return {}
    return data


def read_queue_counts(queue_file: Any, inline: Any, base_dir: Any,
                      log: Optional[Callable[[str], None]] = None) -> Dict[str, int]:
    """queue_file(JSON 객체) 우선, 없거나 깨졌으면 설정의 queue dict, 그것도 없으면 전부 0."""
    if isinstance(queue_file, str) and queue_file.strip():
        data = _read_json_object(_resolve_path(base_dir, queue_file.strip()),
                                 max_bytes=MAX_JSON_FILE_BYTES, log=log, label="queue_file")
        if data:
            return normalize_queue_counts(data)
    return normalize_queue_counts(inline)


def normalize_flags(raw: Any) -> Dict[str, Any]:
    """flags 요약 — 안전한 키(소문자·숫자·_·.·-)와 bool/int 값만 남긴다(최대 32개)."""
    out: Dict[str, Any] = {}
    if not isinstance(raw, dict):
        return out
    for key, value in raw.items():
        if len(out) >= MAX_FLAGS:
            break
        if not isinstance(key, str) or not FLAG_KEY_PATTERN.match(key):
            continue
        if isinstance(value, bool):
            out[key] = value
        elif isinstance(value, int) and not isinstance(value, bool) and abs(value) <= 1_000_000_000:
            out[key] = value
    return out


def flags_from_worker_config(config: Any) -> Dict[str, Any]:
    """워커 config 전체에서 요약 플래그(모듈 on/off·issue_queue·코더 일일한도)를 뽑는다."""
    flags: Dict[str, Any] = {}
    if not isinstance(config, dict):
        return flags
    modules = config.get("modules")
    if isinstance(modules, dict):
        for name, block in modules.items():
            if (isinstance(name, str) and isinstance(block, dict)
                    and isinstance(block.get("enabled"), bool)):
                flags[name] = block["enabled"]
    issue_queue = config.get("issue_queue")
    if isinstance(issue_queue, dict) and isinstance(issue_queue.get("enabled"), bool):
        flags["issue_queue"] = issue_queue["enabled"]
    mini = config.get("mini_coder")
    if isinstance(mini, dict):
        limit = mini.get("max_tasks_per_day")
        if isinstance(limit, int) and not isinstance(limit, bool):
            flags["mini_coder.max_tasks_per_day"] = limit
    return normalize_flags(flags)


_AI_PROVIDER_ALIASES = {
    "openai-compatible": "openai",
    "openai_compatible": "openai",
    "compatible": "openai",
    "google": "gemini",
}


def build_ai_summary(env: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """AI provider 상태 요약 — 키가 있는지(불리언)만 담고 키 원문은 절대 넣지 않는다."""
    source = env if isinstance(env, dict) else {}
    raw_provider = str(source.get("LLM_PROVIDER") or "openai").strip().lower()
    provider = _AI_PROVIDER_ALIASES.get(raw_provider, raw_provider)
    if not PROVIDER_PATTERN.match(provider):
        provider = "unknown"
    return {
        "provider": provider,
        "configured": bool(str(source.get("LLM_API_KEY") or "").strip()),
        "groq": bool(str(source.get("GROQ_API_KEY") or "").strip()),
        "openrouter": bool(str(source.get("OPENROUTER_API_KEY") or "").strip()),
    }


# --------------------------------------------------------------------------- 티커


def default_ticker() -> Dict[str, Dict[str, str]]:
    return {
        slot: {"title": SLOT_LABELS[slot], "news": "", "schedule": "", "note": ""}
        for slot in SLOTS
    }


def _mask_ticker_text(value: Any, max_chars: int, redactor: Any) -> str:
    """비밀값 마스킹 → 공백 정리 → 길이 절단 → 다시 마스킹(이중 마스킹)."""
    if not isinstance(value, str):
        return ""
    masked = _mask_extra_secrets(mask_secrets(value, redactor=redactor))
    collapsed = " ".join(masked.split())
    truncated = truncate_codepoints(collapsed, max(0, int(max_chars)))
    return _mask_extra_secrets(redactor.redact(truncated))


def build_ticker(raw: Any, *, redactor: Any, max_chars: int = DEFAULT_MAX_TICKER_CHARS) -> Dict[str, Dict[str, str]]:
    """ticker 원본 dict 를 4슬롯×4필드로 정규화한다 — 길이 제한 + SecretRedactor 이중 마스킹."""
    out = default_ticker()
    if not isinstance(raw, dict):
        return out
    limit = max(0, min(int(max_chars), MAX_TICKER_CHARS_LIMIT))
    for slot in SLOTS:
        source = raw.get(slot)
        if not isinstance(source, dict):
            continue
        for field in TICKER_FIELDS:
            cleaned = _mask_ticker_text(source.get(field), limit, redactor)
            if cleaned:
                out[slot][field] = cleaned
    return out


def _merge_ticker(base: Dict[str, Any], overlay: Dict[str, Any]) -> Dict[str, Any]:
    merged = copy.deepcopy(base)
    for slot in SLOTS:
        entry = overlay.get(slot)
        if isinstance(entry, dict):
            target = merged.setdefault(slot, {})
            if isinstance(target, dict):
                for field in TICKER_FIELDS:
                    if isinstance(entry.get(field), str):
                        target[field] = entry[field]
    return merged


def load_ticker_source(cfg: Dict[str, Any], base_dir: Any,
                       log: Optional[Callable[[str], None]] = None) -> Dict[str, Any]:
    """ticker_file(JSON) → 설정의 ticker dict 순서로 덮어써 원본 ticker dict 를 만든다."""
    raw: Dict[str, Any] = {}
    ticker_file = cfg.get("ticker_file")
    if isinstance(ticker_file, str) and ticker_file.strip():
        raw = _read_json_object(_resolve_path(base_dir, ticker_file.strip()),
                                max_bytes=MAX_TICKER_FILE_BYTES, log=log, label="ticker_file")
    inline = cfg.get("ticker")
    if isinstance(inline, dict):
        raw = _merge_ticker(raw, inline)
    return raw


# --------------------------------------------------------------------------- payload


def build_payload(*, now: float, device: Any, worker: Any, queue: Any, flags: Any,
                  ai: Any, ticker: Any) -> Dict[str, Any]:
    """Worker `/metrics` 계약과 같은 8필드 payload 를 만든다(모든 값 범위 정규화)."""
    ai_raw = ai if isinstance(ai, dict) else {}
    provider = ai_raw.get("provider")
    if not isinstance(provider, str) or not PROVIDER_PATTERN.match(provider):
        provider = None
    ticker_out: Dict[str, Dict[str, str]] = {}
    ticker_raw = ticker if isinstance(ticker, dict) else {}
    for slot in SLOTS:
        entry = ticker_raw.get(slot) if isinstance(ticker_raw.get(slot), dict) else {}
        default = default_ticker()[slot]
        ticker_out[slot] = {
            field: entry.get(field) if isinstance(entry.get(field), str) else default[field]
            for field in TICKER_FIELDS
        }
    return {
        "updated_at": kst_iso(now),
        "slot": slot_for_timestamp(now),
        "device": normalize_device(device),
        "worker": normalize_worker(worker),
        "queue": normalize_queue_counts(queue),
        "flags": normalize_flags(flags),
        "ai": {
            "provider": provider,
            "configured": bool(ai_raw.get("configured")),
            "groq": bool(ai_raw.get("groq")),
            "openrouter": bool(ai_raw.get("openrouter")),
        },
        "ticker": ticker_out,
    }


def redact_payload(value: Any, redactor: Any) -> Any:
    """payload 안의 모든 문자열에 SecretRedactor 를 두 번 적용한다(이중 마스킹)."""
    if isinstance(value, str):
        return _mask_extra_secrets(redactor.redact(redactor.redact(value)))
    if isinstance(value, dict):
        return {key: redact_payload(item, redactor) for key, item in value.items()}
    if isinstance(value, list):
        return [redact_payload(item, redactor) for item in value]
    return value


def encode_payload(payload: Any) -> bytes:
    """compact UTF-8 JSON bytes. Worker 상한(16KB)을 넘으면 ValueError."""
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
    if len(body) > MAX_PAYLOAD_BYTES:
        raise ValueError("metrics payload exceeds 16KB")
    return body


# --------------------------------------------------------------------------- push


def validate_relay_url(url: Any, allow_hosts: Sequence[str] = DEFAULT_ALLOW_HOSTS) -> str:
    """relay_url 은 https + 허용 호스트(기본 *.workers.dev) + userinfo/쿼리 없음만 허용한다."""
    if not isinstance(url, str) or not url.strip():
        raise ValueError("relay_url is empty")
    text = url.strip().rstrip("/")
    parsed = urlparse.urlsplit(text)
    if parsed.scheme != "https":
        raise ValueError("relay_url must use https")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("relay_url must not contain userinfo")
    if parsed.query or parsed.fragment:
        raise ValueError("relay_url must not contain query or fragment")
    if parsed.path:
        raise ValueError("relay_url must be an origin without a path")
    try:
        port = parsed.port
    except ValueError:
        raise ValueError("relay_url has an invalid port") from None
    if port not in (None, 443):
        raise ValueError("relay_url must use port 443")
    host = (parsed.hostname or "").lower()
    if not host or not HOSTNAME_PATTERN.match(host):
        raise ValueError("relay_url host is invalid")
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        raise ValueError("relay_url host must be a hostname, not an IP address")
    allowed = [str(item).strip().lower() for item in allow_hosts if str(item).strip()]
    if not any(host == item or host.endswith("." + item) for item in allowed):
        raise ValueError("relay_url host is not allowed")
    return text


def push_payload(payload: Any, *, relay_url: Any, token: Any,
                 path: str = METRICS_PATH, timeout: float = 10.0,
                 transport: Any = None, log: Optional[Callable[[str], None]] = None,
                 allow_hosts: Sequence[str] = DEFAULT_ALLOW_HOSTS,
                 redactor: Any = None) -> Dict[str, Any]:
    """payload 를 Worker `POST /metrics` 로 push 한다. 어떤 실패도 예외로 올리지 않는다.

    반환: `{"ok": bool, "status": int|None, "error": str|None}` (error 는 상수/예외 타입명만).
    HTTP 오류·타임아웃·URL 거부·토큰 없음은 로그만 남기고 ok=False.
    """
    def _log(message: str) -> None:
        if callable(log):
            log(message)

    try:
        token_text = str(token or "").strip()
        if not token_text:
            _log("[WARN] status_metrics: RELAY_TOKEN missing — skip push")
            return {"ok": False, "status": None, "error": "missing_token"}
        if not isinstance(relay_url, str) or not relay_url.strip():
            _log("[WARN] status_metrics: relay_url missing — skip push")
            return {"ok": False, "status": None, "error": "missing_relay_url"}
        try:
            base = validate_relay_url(relay_url, allow_hosts)
        except ValueError as exc:
            _log(f"[WARN] status_metrics: relay_url rejected ({exc})")
            return {"ok": False, "status": None, "error": "invalid_relay_url"}
        safe_path = path if isinstance(path, str) and METRICS_PATH_PATTERN.match(path) else METRICS_PATH
        prepared = redact_payload(payload, redactor) if redactor is not None else payload
        body = encode_payload(prepared)
        headers = {
            "Authorization": f"Bearer {token_text}",
            "Content-Type": "application/json; charset=utf-8",
            "Accept": "application/json",
            "User-Agent": "s21-worker/status_metrics",
        }
        client = transport if transport is not None else UrllibTransport()
        response = client.request("POST", base + safe_path, headers, body, float(timeout))
        status = int(getattr(response, "status", 0) or 0)
        if 200 <= status < 300:
            _log(f"[STATUS_METRICS] pushed bytes={len(body)} status={status}")
            return {"ok": True, "status": status, "error": None}
        _log(f"[WARN] status_metrics: push failed (HTTP {status})")
        return {"ok": False, "status": status, "error": "http_error"}
    except Exception as exc:  # 타임아웃·네트워크·인코딩 — 워커를 중단시키지 않는다
        _log(f"[WARN] status_metrics: push failed ({type(exc).__name__})")
        return {"ok": False, "status": None, "error": type(exc).__name__}


# --------------------------------------------------------------------------- 모듈


def last_push_text(state: Any) -> str:
    """마지막 push 결과를 짧은 진단 문구로 만든다 — 비밀값·URL 원문은 절대 넣지 않는다."""
    if not isinstance(state, dict) or "last_push_ok" not in state:
        return "아직 없음"
    raw_status = state.get("last_http_status")
    status = raw_status if isinstance(raw_status, int) and not isinstance(raw_status, bool) else None
    if state.get("last_push_ok") is True:
        return f"OK (HTTP {status})" if status is not None else "OK"
    error = state.get("last_error")
    code = error if isinstance(error, str) and LAST_ERROR_PATTERN.match(error) else ""
    if code == "http_error" and status is not None:
        return f"실패 (http_{status})"
    if code:
        return f"실패 ({code})"
    if status is not None:
        return f"실패 (http_{status})"
    return "실패"


class StatusMetricsModule(BaseModule):
    metadata = ModuleMetadata(
        name="status_metrics",
        title="S21 지표 위젯(/metrics)",
        default_interval_seconds=DEFAULT_INTERVAL_SECONDS,
        enabled_by_default=False,
        description="배터리·RSS·디스크·큐·플래그·시간대별 위젯 문구를 15분마다 Worker /metrics 로 push(opt-in).",
    )

    def __init__(self, env: Optional[Dict[str, Any]] = None, *,
                 base_dir: Any = None,
                 config_provider: Optional[Callable[[], Any]] = None,
                 battery_reader: Optional[Callable[[], Any]] = None,
                 rss_fn: Optional[Callable[[], Optional[float]]] = None,
                 disk_usage_fn: Optional[Callable[[Any], Any]] = None,
                 state_provider: Optional[Callable[[], Any]] = None,
                 **kwargs: Any) -> None:
        super().__init__(env, **kwargs)
        self.base_dir: Path = Path(base_dir) if base_dir is not None else Path.cwd()
        self._config_provider = config_provider
        self._battery_reader = battery_reader
        self._rss_fn = rss_fn
        self._disk_usage_fn = disk_usage_fn
        self._state_provider = state_provider
        self._last_result_state: Dict[str, Any] = {}

    def _read_battery(self) -> Dict[str, Any]:
        try:
            if self._battery_reader is not None:
                return normalize_device(parse_battery_status(self._battery_reader()))
            return read_termux_battery()
        except Exception as exc:
            self.log(f"[WARN] status_metrics: battery read failed ({type(exc).__name__})")
            return _empty_device()

    def _measure_rss_mb(self) -> Optional[float]:
        reader = self._rss_fn or read_rss_mb
        try:
            value = reader()
        except Exception as exc:
            self.log(f"[WARN] status_metrics: rss read failed ({type(exc).__name__})")
            return None
        return _optional_number(value, maximum=10_000_000)

    def _flags_summary(self, cfg: Dict[str, Any]) -> Dict[str, Any]:
        flags: Dict[str, Any] = {}
        if callable(self._config_provider):
            try:
                flags.update(flags_from_worker_config(self._config_provider()))
            except Exception:
                pass
        flags_file = cfg.get("flags_file")
        if isinstance(flags_file, str) and flags_file.strip():
            data = _read_json_object(_resolve_path(self.base_dir, flags_file.strip()),
                                     max_bytes=MAX_JSON_FILE_BYTES, log=self.log, label="flags_file")
            flags.update(normalize_flags(data))
        flags.update(normalize_flags(cfg.get("flags")))
        return normalize_flags(flags)

    def build_payload_now(self, config: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """현재 시각·기기·워커 상태로 payload 1건을 만든다(네트워크 0회)."""
        cfg = load_module_config(self.module_config(config))
        now = self.now()
        redactor = make_redactor(self.env)
        device = self._read_battery()
        worker = {
            "rss_mb": self._measure_rss_mb(),
            "disk_free_mb": read_disk_free_mb(self.base_dir, self._disk_usage_fn),
            "log_bytes": read_log_bytes(self.base_dir),
            "interval_seconds": int(cfg["interval_seconds"]),
        }
        queue = read_queue_counts(cfg.get("queue_file"), cfg.get("queue"), self.base_dir, log=self.log)
        flags = self._flags_summary(cfg)
        ai = build_ai_summary(self.env)
        ticker_source = load_ticker_source(cfg, self.base_dir, log=self.log)
        ticker = build_ticker(ticker_source, redactor=redactor, max_chars=int(cfg["max_ticker_chars"]))
        payload = build_payload(
            now=now, device=device, worker=worker, queue=queue, flags=flags, ai=ai, ticker=ticker,
        )
        return redact_payload(payload, redactor)

    def _relay_token(self) -> str:
        for key in RELAY_TOKEN_ENV_KEYS:
            value = str(self.env.get(key) or "").strip()
            if value:
                return value
        return ""

    def _relay_url_info(self, cfg: Dict[str, Any]) -> Tuple[str, str]:
        """(relay_url, 출처) — config 우선, 없으면 .env RELAY_URL → WORKER_BASE_URL 순 폴백.

        반환한 URL 은 push_payload 의 validate_relay_url() 로 그대로 엄격 검증된다(fail-closed).
        """
        configured = str(cfg.get("relay_url") or "").strip()
        if configured:
            return configured, "config"
        for key in RELAY_URL_ENV_KEYS:
            value = str(self.env.get(key) or "").strip().rstrip("/")
            if value:
                return value, key
        return "", ""

    def _relay_url(self, cfg: Dict[str, Any]) -> str:
        return self._relay_url_info(cfg)[0]

    def _last_state(self) -> Dict[str, Any]:
        if callable(self._state_provider):
            try:
                value = self._state_provider()
            except Exception:
                value = None
            if isinstance(value, dict) and "last_push_ok" in value:
                return value
        return dict(self._last_result_state)

    def check(self, config: Optional[Dict[str, Any]],
              state: Optional[Dict[str, Any]]) -> Tuple[List[Any], Dict[str, Any]]:
        cfg = load_module_config(self.module_config(config))
        state = self.copy_state(state)
        state.setdefault("version", 1)
        state["push_count"] = int(state.get("push_count") or 0)
        state["fail_count"] = int(state.get("fail_count") or 0)
        now = int(self.now())
        state["last_checked_at"] = now
        try:
            payload = self.build_payload_now(config)
        except Exception as exc:
            self.log(f"[WARN] status_metrics: payload build failed ({type(exc).__name__})")
            state["last_push_ok"] = False
            state["last_error"] = type(exc).__name__
            return [], state

        result = push_payload(
            payload,
            relay_url=self._relay_url(cfg),
            token=self._relay_token(),
            path=str(cfg["metrics_path"]),
            timeout=float(cfg["request_timeout_seconds"]),
            transport=self.transport,
            log=self.log,
            allow_hosts=tuple(cfg["allow_hosts"]),
            redactor=make_redactor(self.env),
        )
        state["last_slot"] = payload["slot"]
        state["last_updated_at"] = payload["updated_at"]
        state["last_push_ok"] = bool(result["ok"])
        state["last_http_status"] = result["status"]
        state["last_error"] = result["error"]
        self._last_result_state = {
            "last_push_ok": state["last_push_ok"],
            "last_http_status": state["last_http_status"],
            "last_error": state["last_error"],
        }
        if result["ok"]:
            state["last_push_at"] = now
            state["push_count"] += 1
        else:
            state["fail_count"] += 1
        return [], state

    def digest(self, config: Optional[Dict[str, Any]]) -> List[str]:
        cfg = load_module_config(self.module_config(config))
        relay_url, url_source = self._relay_url_info(cfg)
        relay_text = f"설정됨 ({url_source})" if relay_url else "미설정"
        token_text = "설정됨" if self._relay_token() else "미설정"
        last_text = last_push_text(self._last_state())
        return [
            f"📊 S21 지표 위젯 — {cfg['interval_seconds']}초마다 POST {cfg['metrics_path']} · "
            f"relay_url {relay_text} · token {token_text} · 마지막 전송: {last_text} · "
            f"티커 {cfg['max_ticker_chars']}자"
        ]

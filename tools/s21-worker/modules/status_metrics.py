#!/usr/bin/env python3
"""modules/status_metrics.py — S21 상태 지표(/metrics) 빌더 + 15분 push 모듈 (기본 비활성 · opt-in).

갤럭시 S26 Ultra 홈 화면 KWGT 위젯이 Cloudflare Worker 의 `GET /metrics` 를 읽어
배터리·RSS·디스크·큐·플래그·AI 상태와 시간대별(아침·낮·저녁·밤) 뉴스·일정 문구를 띄운다.
이 모듈은 그 최신 지표 1건을 만들어 Worker `POST /metrics` 로 덮어쓰기 push 한다.

- 기본 간격 **900초(15분)** = 하루 96 write → KV 무료 한도(1,000 write/일) 안에서 여유를 남긴다.
- payload 필드(Worker `worker/src/metrics.ts` 가 같은 스키마를 엄격 검증):
  - `updated_at` ISO 8601 KST (`+09:00`)
  - `slot` 현재 KST 시각 기준 자동 판정 — morning 06~11 · day 11~19 · evening 19~24 · night 00~06
  - `device` `battery_pct` · `charging` · `temp_c` (`termux-battery-status` 파서, 미지원 환경은
    `/sys/class/power_supply/battery` 읽기 전용 폴백, 그래도 없으면 null)
  - `worker` `rss_mb`(worker_health.read_rss_mb 재사용) · `disk_free_mb` · `log_bytes` · `interval_seconds`
  - `queue` `open` · `running` · `done` · `failed` (s21-task-queue 카운트 구조, 로컬 JSON/설정에서 읽기)
  - `flags` 요약 dict (bool/int 값만, 최대 32개)
  - `ai` provider 상태 요약 (`provider`·`configured`·`groq`·`openrouter` — 키 원문 절대 금지)
  - `ticker` 시간대별 문구 4슬롯 × `title`·`news`·`schedule`·`note`
    (로컬 JSON 파일/설정에서 읽기 · 최대 길이 제한 · `SecretRedactor` 이중 마스킹)
    · 빈 `news` 칸은 무료 공개 한국 뉴스 RSS(기본 연합뉴스·Google 뉴스, 키 불필요)에서
      최신 헤드라인 최대 5개를 `" · "` 한 줄로 채운다(30분 TTL 캐시 · 실패/오프라인 시 빈 문자열 유지).
    · 빈 `schedule` 칸은 선택 `schedule_file`(오늘/내일 휴무일정 JSON)로 채운다(지어낸 일정 없음).
    · `schedule_file` 이 없으면 `dinner_schedule` 이 `enabled: true`(기본)일 때 명동점 저녁식사 체크
      공개 페이지(`https://narcionv-dev.github.io/kkabi-office/dinner/`)의 `DEFAULT_SCHEDULE` 에서
      KST 오늘·내일 `d("off", "early", "memo")` 를 방어적으로 정규식 파싱해 한 줄(`" · "` 항목 구분 · `" | "` 오늘/내일 구분)로 채운다
      (6시간 TTL 캐시 · 실패·타임아웃·날짜 미존재는 조용히 빈 값 유지 · Worker 400 제어문자 금지 때문에 `\n` 없음).
    · 수동 `ticker_file`/`ticker` 값은 항상 자동 채움보다 우선한다.
- push 실패(HTTP 오류·타임아웃·URL 거부)는 예외를 삼키고 로그만 남긴다 — 워커를 중단시키지 않는다.
- 외부 패키지 없음(표준 라이브러리만) · 셸 실행은 `termux-battery-status` 1개뿐 ·
  relay_url 은 https + `allow_hosts`(기본 `workers.dev`)만 허용해 토큰이 다른 호스트로 나가지 않는다.
- RSS 요청도 `news.allow_hosts` 화이트리스트 + `security.follow_safe_request`(SSRF 가드·리다이렉트 검증)
  + 5초 타임아웃 + 크기 제한으로만 보내고, XML 은 DOCTYPE/ENTITY 를 거부한 뒤 ElementTree 로 파싱한다.
"""

from __future__ import annotations

import copy
import html
import ipaddress
import json
import math
import re
import shutil
import subprocess
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple
from urllib import parse as urlparse

from security import UrllibTransport, follow_safe_request

try:
    from .base import BaseModule, ModuleConfigError, ModuleMetadata
    from .formatting import make_redactor, mask_secrets, truncate_codepoints
    from .worker_health import read_rss_mb
except ImportError:  # pragma: no cover
    from modules.base import BaseModule, ModuleConfigError, ModuleMetadata
    from modules.formatting import make_redactor, mask_secrets, truncate_codepoints
    from modules.worker_health import read_rss_mb

VERSION = "0.2.0"

KST = timezone(timedelta(hours=9))
DEFAULT_INTERVAL_SECONDS = 900
METRICS_PATH = "/metrics"
MAX_PAYLOAD_BYTES = 16 * 1024
MAX_TICKER_FILE_BYTES = 64 * 1024
MAX_JSON_FILE_BYTES = 64 * 1024
# 뉴스 헤드라인 5개(항목당 60자 + " · " 구분자)가 기본 360자, Worker 상한 400자(UTF-16) 안에 들어간다.
DEFAULT_MAX_TICKER_CHARS = 360
MAX_TICKER_CHARS_LIMIT = 400
MAX_TICKER_UTF16_UNITS = 400
DEFAULT_SYSFS_BATTERY_DIR = "/sys/class/power_supply/battery"
MAX_NEWS_FEED_BYTES = 512 * 1024
MAX_NEWS_FEEDS = 4
DEFAULT_NEWS_MAX_ITEMS = 5
DEFAULT_NEWS_ITEM_MAX_CHARS = 60
DEFAULT_NEWS_TIMEOUT_SECONDS = 5
DEFAULT_NEWS_CACHE_TTL_SECONDS = 1800
NEWS_SEPARATOR = " · "
DEFAULT_NEWS_ALLOW_HOSTS: Tuple[str, ...] = ("www.yna.co.kr", "news.google.com")
# 명동점 저녁식사 체크(공개 GitHub Pages) — DEFAULT_SCHEDULE 의 오늘·내일 휴무·조퇴·메모를 토큰 0원으로 읽는다.
DEFAULT_DINNER_URL = "https://narcionv-dev.github.io/kkabi-office/dinner/"
DEFAULT_DINNER_ALLOW_HOSTS: Tuple[str, ...] = ("narcionv-dev.github.io",)
DEFAULT_DINNER_TIMEOUT_SECONDS = 5
DEFAULT_DINNER_CACHE_TTL_SECONDS = 21600
DEFAULT_DINNER_MAX_BYTES = 262144
MIN_DINNER_MAX_BYTES = 1024
MAX_DINNER_MAX_BYTES = 1_048_576
MAX_DINNER_DAYS = 400
MAX_DINNER_ENTRIES_PER_DAY = 40
DINNER_NAME_MAX_CHARS = 12
DINNER_REASON_MAX_CHARS = 24
DINNER_MEMO_MAX_CHARS = 80
DINNER_DAY_SEPARATOR = " | "
DEFAULT_NEWS_FEEDS: Tuple[str, ...] = (
    "https://www.yna.co.kr/rss/news.xml",
    "https://news.google.com/rss?hl=ko&gl=KR&ceid=KR:ko",
)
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

# Worker `/metrics` 가 거부하는 제어문자(\x00-\x1f, \x7f)와 고아 서로게이트를 공백으로 바꾼다.
_TICKER_CONTROL_PATTERN = re.compile(r"[\x00-\x1f\x7f\ud800-\udfff]")
_XML_TAG_PATTERN = re.compile(r"<[^>]{0,300}>")
_SCHEDULE_DATE_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}$")
# `var DEFAULT_SCHEDULE = {` 블록과 그 안의 `"YYYY-MM-DD": d("off", "early", "memo"),` 줄만 뽑는다(방어적 정규식).
_DINNER_BLOCK_PATTERN = re.compile(r"DEFAULT_SCHEDULE\s*=\s*\{")
_DINNER_ENTRY_PATTERN = re.compile(
    r'"(\d{4}-\d{2}-\d{2})"\s*:\s*d\(\s*"((?:[^"\\]|\\.)*)"\s*,\s*"((?:[^"\\]|\\.)*)"\s*,\s*"((?:[^"\\]|\\.)*)"\s*\)'
)
_DINNER_TIME_PATTERN = re.compile(r"^([01]?\d|2[0-3]):[0-5]\d$")
_DINNER_NAME_STRIP_PATTERN = re.compile(r"[|·]")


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
    "schedule_file": "",
    "max_ticker_chars": DEFAULT_MAX_TICKER_CHARS,
    "dinner_schedule": {
        "enabled": True,
        "url": DEFAULT_DINNER_URL,
        "allow_hosts": list(DEFAULT_DINNER_ALLOW_HOSTS),
        "cache_ttl_seconds": DEFAULT_DINNER_CACHE_TTL_SECONDS,
        "timeout_seconds": DEFAULT_DINNER_TIMEOUT_SECONDS,
        "max_bytes": DEFAULT_DINNER_MAX_BYTES,
    },
    "news": {
        "enabled": True,
        "feeds": list(DEFAULT_NEWS_FEEDS),
        "allow_hosts": list(DEFAULT_NEWS_ALLOW_HOSTS),
        "timeout_seconds": DEFAULT_NEWS_TIMEOUT_SECONDS,
        "cache_ttl_seconds": DEFAULT_NEWS_CACHE_TTL_SECONDS,
        "max_items": DEFAULT_NEWS_MAX_ITEMS,
        "item_max_chars": DEFAULT_NEWS_ITEM_MAX_CHARS,
    },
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
    "relay_url", "metrics_path", "ticker_file", "schedule_file", "queue_file", "flags_file",
)

_DICT_FIELDS: Tuple[str, ...] = ("ticker", "news", "dinner_schedule", "queue", "flags")


# --------------------------------------------------------------------------- 설정


def _valid_host_pattern(host: Any) -> bool:
    return isinstance(host, str) and bool(HOSTNAME_PATTERN.match(host.strip().lower()))


def _normalize_news_config(raw: Any) -> Dict[str, Any]:
    """`news` 설정을 기본값과 병합하고 범위를 검증한다(모르는 키는 버린다)."""
    out: Dict[str, Any] = copy.deepcopy(DEFAULTS["news"])
    if isinstance(raw, dict):
        for key in out:
            if key in raw:
                out[key] = copy.deepcopy(raw[key])
    if not isinstance(out.get("enabled"), bool):
        raise ModuleConfigError("config value must be a boolean: news.enabled")
    feeds = out.get("feeds")
    if (not isinstance(feeds, (list, tuple)) or len(feeds) > MAX_NEWS_FEEDS
            or not all(isinstance(feed, str) and feed.strip() for feed in feeds)):
        raise ModuleConfigError("config value must be a list of feed URLs: news.feeds")
    out["feeds"] = [str(feed).strip() for feed in feeds]
    hosts = out.get("allow_hosts")
    if (not isinstance(hosts, (list, tuple)) or not hosts or len(hosts) > 16
            or not all(_valid_host_pattern(h) for h in hosts)):
        raise ModuleConfigError("config value must be a list of hostnames: news.allow_hosts")
    out["allow_hosts"] = [str(h).strip().lower() for h in hosts]
    for key, minimum, maximum in (
        ("timeout_seconds", 1, 30),
        ("cache_ttl_seconds", 0, 86_400),
        ("max_items", 1, 10),
        ("item_max_chars", 10, 120),
    ):
        value = out.get(key)
        if isinstance(value, bool) or not isinstance(value, int) or not minimum <= value <= maximum:
            raise ModuleConfigError(f"config value out of range: news.{key}")
    return out


def _normalize_dinner_config(raw: Any) -> Dict[str, Any]:
    """`dinner_schedule` 설정을 기본값과 병합하고 범위를 검증한다(모르는 키는 버린다).

    url 은 https + `dinner_schedule.allow_hosts` 에 정확히 등록된 호스트만 허용한다(SSRF 가드는 요청 때 한 번 더).
    """
    out: Dict[str, Any] = copy.deepcopy(DEFAULTS["dinner_schedule"])
    if isinstance(raw, dict):
        for key in out:
            if key in raw:
                out[key] = copy.deepcopy(raw[key])
    if not isinstance(out.get("enabled"), bool):
        raise ModuleConfigError("config value must be a boolean: dinner_schedule.enabled")
    hosts = out.get("allow_hosts")
    if (not isinstance(hosts, (list, tuple)) or not hosts or len(hosts) > 16
            or not all(_valid_host_pattern(h) for h in hosts)):
        raise ModuleConfigError("config value must be a list of hostnames: dinner_schedule.allow_hosts")
    out["allow_hosts"] = [str(h).strip().lower() for h in hosts]
    url = out.get("url")
    if not isinstance(url, str):
        raise ModuleConfigError("config value must be a string: dinner_schedule.url")
    url = url.strip()
    if url:
        if len(url) > 512 or any(ord(ch) < 0x21 or ord(ch) == 0x7F for ch in url):
            raise ModuleConfigError("config value is invalid: dinner_schedule.url")
        parsed = urlparse.urlsplit(url)
        host = (parsed.hostname or "").strip().lower()
        try:
            port = parsed.port
        except ValueError:
            raise ModuleConfigError("config value is invalid: dinner_schedule.url") from None
        if (parsed.scheme != "https" or parsed.username is not None or parsed.password is not None
                or port not in (None, 443) or not host or not HOSTNAME_PATTERN.match(host)):
            raise ModuleConfigError("config value is invalid: dinner_schedule.url")
        if host not in out["allow_hosts"]:
            raise ModuleConfigError(
                "dinner_schedule.url host must be listed in dinner_schedule.allow_hosts")
    out["url"] = url
    for key, minimum, maximum in (
        ("timeout_seconds", 1, 30),
        ("cache_ttl_seconds", 0, 86_400),
        ("max_bytes", MIN_DINNER_MAX_BYTES, MAX_DINNER_MAX_BYTES),
    ):
        value = out.get(key)
        if isinstance(value, bool) or not isinstance(value, int) or not minimum <= value <= maximum:
            raise ModuleConfigError(f"config value out of range: dinner_schedule.{key}")
    return out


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
    cfg["news"] = _normalize_news_config(cfg.get("news"))
    cfg["dinner_schedule"] = _normalize_dinner_config(cfg.get("dinner_schedule"))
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


def read_sysfs_battery(base_dir: Any = None) -> Dict[str, Any]:
    """표준 리눅스/안드로이드 sysfs 배터리 노드 읽기 전용 폴백(없으면 전부 None).

    - `capacity`(0~100) → battery_pct
    - `status`(Charging/Full/Discharging/Not charging) → charging
    - `temp`(1/10 ℃ 단위) → temp_c
    """
    base = Path(base_dir) if base_dir else Path(DEFAULT_SYSFS_BATTERY_DIR)
    out = _empty_device()
    try:
        capacity = (base / "capacity").read_text(encoding="utf-8", errors="ignore").strip()
        value = float(capacity)
        if math.isfinite(value) and 0 <= value <= 100:
            out["battery_pct"] = int(value) if value.is_integer() else round(value, 1)
    except (OSError, ValueError):
        pass
    try:
        status = (base / "status").read_text(encoding="utf-8", errors="ignore").strip().lower()
        if status in ("charging", "full"):
            out["charging"] = True
        elif status in ("discharging", "not charging"):
            out["charging"] = False
    except OSError:
        pass
    try:
        raw_temp = float((base / "temp").read_text(encoding="utf-8", errors="ignore").strip())
        temp_c = raw_temp / 10.0
        if math.isfinite(temp_c) and -50 <= temp_c <= 150:
            out["temp_c"] = round(temp_c, 1)
    except (OSError, ValueError):
        pass
    return out


def read_termux_battery(runner: Optional[Callable[[], Any]] = None, *,
                        timeout: float = 5.0,
                        sysfs_dir: Any = None) -> Dict[str, Any]:
    """`termux-battery-status` 를 실행해 파싱한다. 명령이 없거나 실패하면 sysfs 폴백, 그래도 없으면 None."""
    out = _empty_device()
    try:
        if runner is not None:
            raw = runner()
        else:
            proc = subprocess.run(
                ["termux-battery-status"], capture_output=True, text=True,
                timeout=float(timeout), check=False,
            )
            if getattr(proc, "returncode", 1) != 0:
                raw = ""
            else:
                raw = proc.stdout
        out = parse_battery_status(raw)
    except Exception:  # 명령 없음·타임아웃·OS 오류 — 모두 null 로 대체
        out = _empty_device()
    if runner is None and out.get("battery_pct") is None:
        fallback = read_sysfs_battery(sysfs_dir)
        for key, value in fallback.items():
            if out.get(key) is None and value is not None:
                out[key] = value
    return out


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


def _utf16_units(text: str) -> int:
    return len(text.encode("utf-16-le", errors="ignore")) // 2


def _truncate_utf16(text: str, max_units: int) -> str:
    """Worker(JS UTF-16 length) 상한을 넘지 않도록 코드 유닛 단위로만 자른다."""
    if max_units <= 0:
        return ""
    if _utf16_units(text) <= max_units:
        return text
    out: List[str] = []
    total = 0
    for ch in text:
        units = 2 if ord(ch) > 0xFFFF else 1
        if total + units > max_units:
            break
        out.append(ch)
        total += units
    return "".join(out)


def _mask_ticker_text(value: Any, max_chars: int, redactor: Any) -> str:
    """비밀값 마스킹 → 제어문자 제거·공백 정리 → 길이 절단(UTF-16 상한 포함) → 다시 마스킹."""
    if not isinstance(value, str):
        return ""
    masked = _mask_extra_secrets(mask_secrets(value, redactor=redactor))
    cleaned = _TICKER_CONTROL_PATTERN.sub(" ", masked)
    collapsed = " ".join(cleaned.split())
    truncated = truncate_codepoints(collapsed, max(0, int(max_chars)))
    truncated = _truncate_utf16(truncated, MAX_TICKER_UTF16_UNITS)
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


def read_schedule_entries(schedule_file: Any, base_dir: Any, now_ts: float,
                          log: Optional[Callable[[str], None]] = None) -> Dict[str, str]:
    """`schedule_file`(JSON)에서 KST 오늘·내일 휴무일정을 읽는다(없으면 빈 문자열).

    허용 두 가지 형식(둘 다 문자열 값):
    - 날짜 키: `{"2027-01-01": "오늘 휴무: 홍길동", "2027-01-02": "내일 휴무: 김철수"}` (KST 날짜로 자동 선택)
    - 고정 키: `{"today": "오늘 휴무: 홍길동", "tomorrow": "내일 휴무: 김철수"}`
    지어낸 일정은 절대 만들지 않는다 — 파일이 없거나 비어 있으면 빈 값이 그대로 남는다.
    """
    empty = {"today": "", "tomorrow": ""}
    if not isinstance(schedule_file, str) or not schedule_file.strip():
        return empty
    data = _read_json_object(_resolve_path(base_dir, schedule_file.strip()),
                             max_bytes=MAX_JSON_FILE_BYTES, log=log, label="schedule_file")
    if not data:
        return empty
    today_dt = datetime.fromtimestamp(float(now_ts), tz=KST).date()
    today_key = today_dt.isoformat()
    tomorrow_key = (today_dt + timedelta(days=1)).isoformat()

    def pick(date_key: str, fixed_key: str) -> str:
        for key in (date_key, fixed_key):
            value = data.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        return ""

    return {"today": pick(today_key, "today"), "tomorrow": pick(tomorrow_key, "tomorrow")}


# --------------------------------------------------------------------------- 저녁식사 휴무 자동


def _dinner_plain_text(raw: Any) -> str:
    """HTML/JS 에서 뽑은 문자열 조각을 제어문자·태그·과잉 공백 없이 정리한다(전부 평문으로 본다)."""
    if not isinstance(raw, str):
        return ""
    text = _TICKER_CONTROL_PATTERN.sub(" ", _XML_TAG_PATTERN.sub(" ", raw))
    return " ".join(text.split()).strip()


def _js_string_unescape(raw: str) -> str:
    """JS 문자열 리터럴의 최소 이스케이프(`\\\"`·`\\\\`·`\\n` 등)만 풀어낸다."""
    if "\\" not in raw:
        return raw
    return re.sub(r"\\(.)", lambda m: " " if m.group(1) in "ntr" else m.group(1), raw)


def _parse_dinner_pairs(raw: Any, name_max: int = DINNER_NAME_MAX_CHARS,
                        reason_max: int = DINNER_REASON_MAX_CHARS) -> List[Tuple[str, str]]:
    """`이름:사유,이름:사유` 를 `[(이름, 사유)]` 로 방어적으로 파싱한다(콜론 없는 조각·빈 값은 버림)."""
    if not isinstance(raw, str) or not raw:
        return []
    out: List[Tuple[str, str]] = []
    seen = set()
    for piece in raw.split(","):
        if len(out) >= MAX_DINNER_ENTRIES_PER_DAY:
            break
        if ":" not in piece:
            continue
        name_raw, reason_raw = piece.split(":", 1)
        name = _DINNER_NAME_STRIP_PATTERN.sub(" ", _dinner_plain_text(name_raw))
        name = _dinner_plain_text(name)
        if name:
            name = truncate_codepoints(name, name_max).strip()
        reason = truncate_codepoints(_dinner_plain_text(reason_raw), reason_max).strip()
        if not name or not reason or name in seen:
            continue
        seen.add(name)
        out.append((name, reason))
    return out


def parse_dinner_schedule(html_text: Any) -> Dict[str, Dict[str, Any]]:
    """저녁식사 체크 페이지 HTML 의 `DEFAULT_SCHEDULE` 에서 날짜별 `{off, early, memo}` 를 뽑는다.

    - `var DEFAULT_SCHEDULE = { ... };` 블록 안의 `"YYYY-MM-DD": d("off", "early", "memo")` 만 본다.
    - 실패(블록 없음·깨진 값·비문자열)해도 예외를 올리지 않고 빈 dict/빈 목록만 남긴다(지어내지 않는다).
    - 사이트의 `computeDay` 와 같게, 쉬는 사람(`off`)은 `early` 에서 제외한다.
    - 날짜·개수·길이 상한으로 거대하거나 악의적인 페이지도 상한 안에서만 처리한다.
    """
    if isinstance(html_text, (bytes, bytearray)):
        html_text = bytes(html_text).decode("utf-8", errors="replace")
    if not isinstance(html_text, str) or not html_text:
        return {}
    match = _DINNER_BLOCK_PATTERN.search(html_text)
    if not match:
        return {}
    end = html_text.find("};", match.end())
    if end < 0:
        return {}
    block = html_text[match.end():end]
    out: Dict[str, Dict[str, Any]] = {}
    for entry in _DINNER_ENTRY_PATTERN.finditer(block):
        if len(out) >= MAX_DINNER_DAYS:
            break
        date_key = entry.group(1)
        if not _SCHEDULE_DATE_PATTERN.match(date_key):
            continue
        off = _parse_dinner_pairs(_js_string_unescape(entry.group(2)))
        off_names = {name for name, _reason in off}
        early = [(name, reason) for name, reason in
                 _parse_dinner_pairs(_js_string_unescape(entry.group(3))) if name not in off_names]
        memo = truncate_codepoints(
            _dinner_plain_text(_js_string_unescape(entry.group(4))), DINNER_MEMO_MAX_CHARS).strip()
        out[date_key] = {"off": off, "early": early, "memo": memo}
    return out


def fetch_dinner_page(dinner_cfg: Any, *, transport: Any = None, resolver: Any = None,
                      log: Optional[Callable[[str], None]] = None) -> str:
    """저녁식사 체크 페이지 HTML 을 SSRF 가드(`follow_safe_request`)로만 가져온다.

    허용 호스트 밖·타임아웃·HTTP 오류·크기 초과·비텍스트 응답은 모두 조용히 빈 문자열을 돌려준다.
    """
    if not isinstance(dinner_cfg, dict) or not dinner_cfg.get("enabled"):
        return ""
    url = str(dinner_cfg.get("url") or "").strip()
    if not url:
        return ""
    allow_hosts = tuple(str(h).strip().lower() for h in (dinner_cfg.get("allow_hosts") or ()) if str(h).strip())
    try:
        timeout = float(dinner_cfg.get("timeout_seconds") or DEFAULT_DINNER_TIMEOUT_SECONDS)
    except (TypeError, ValueError):
        timeout = float(DEFAULT_DINNER_TIMEOUT_SECONDS)
    try:
        max_bytes = int(dinner_cfg.get("max_bytes") or DEFAULT_DINNER_MAX_BYTES)
    except (TypeError, ValueError):
        max_bytes = DEFAULT_DINNER_MAX_BYTES
    max_bytes = max(MIN_DINNER_MAX_BYTES, min(max_bytes, MAX_DINNER_MAX_BYTES))

    def _log(message: str) -> None:
        if callable(log):
            log(message)

    try:
        _, resp = follow_safe_request(
            url, allow_hosts=allow_hosts or DEFAULT_DINNER_ALLOW_HOSTS, transport=transport,
            timeout=timeout, max_bytes=max_bytes, resolver=resolver,
            headers={"Accept": "text/html, application/xhtml+xml;q=0.9, */*;q=0.1"},
        )
        status = int(getattr(resp, "status", 0) or 0)
        if not 200 <= status < 300:
            _log(f"[WARN] status_metrics: dinner schedule HTTP {status}")
            return ""
        body = getattr(resp, "body", b"")
        if isinstance(body, (bytes, bytearray)):
            return bytes(body).decode("utf-8", errors="replace")
        if isinstance(body, str):
            return body
        return ""
    except Exception as exc:
        _log(f"[WARN] status_metrics: dinner schedule fetch skipped ({type(exc).__name__})")
        return ""


def _dinner_date_label(date_key: str) -> str:
    """`2027-01-01` → `1/1` (앞자리 0 없이)."""
    parts = str(date_key).split("-")
    if len(parts) == 3 and all(part.isdigit() for part in parts):
        return f"{int(parts[1])}/{int(parts[2])}"
    return str(date_key)


def _dinner_early_label(reason: str) -> str:
    """사이트의 `earlyLabelOf` 와 같게 `7:30` 같은 시각은 `조기출근` 으로 바꾼다."""
    if _DINNER_TIME_PATTERN.match(reason):
        return "조기출근"
    return reason


def _format_dinner_day(prefix: str, date_key: str, day: Dict[str, Any]) -> str:
    """하루치를 `오늘(1/1) 휴무 승연·가빈 · 현석 경영자회의 · 민균 반차 · 메모 신정` 한 줄 조각으로 만든다."""
    head = f"{prefix}({_dinner_date_label(date_key)})"
    off = day.get("off") if isinstance(day.get("off"), list) else []
    early = day.get("early") if isinstance(day.get("early"), list) else []
    memo = _dinner_plain_text(day.get("memo"))
    parts: List[str] = []
    free_names = [str(name) for name, reason in off if reason == "휴무"]
    if free_names:
        parts.append("휴무 " + "·".join(free_names))
    for name, reason in off:
        if reason != "휴무":
            parts.append(f"{name} {reason}")
    for name, reason in early:
        parts.append(f"{name} {_dinner_early_label(str(reason))}")
    if memo:
        parts.append(f"메모 {memo}")
    if not parts:
        return f"{head} 전원 출근"
    return head + " " + " · ".join(parts)


def dinner_schedule_text(schedule_map: Any, now_ts: float) -> str:
    """파싱해 둔 날짜별 map 에서 KST 오늘·내일만 골라 한 줄 문구로 만든다(없는 날은 조용히 생략)."""
    if not isinstance(schedule_map, dict) or not schedule_map:
        return ""
    today_dt = datetime.fromtimestamp(float(now_ts), tz=KST).date()
    today_key = today_dt.isoformat()
    tomorrow_key = (today_dt + timedelta(days=1)).isoformat()
    pieces: List[str] = []
    for prefix, date_key in (("오늘", today_key), ("내일", tomorrow_key)):
        day = schedule_map.get(date_key)
        if isinstance(day, dict):
            pieces.append(_format_dinner_day(prefix, date_key, day))
    return DINNER_DAY_SEPARATOR.join(pieces)


def _reject_unsafe_feed_xml(data: bytes) -> None:
    """RSS prolog 의 DOCTYPE 내부 서브셋(ENTITY)·외부 DTD(SYSTEM/PUBLIC) 참조를 거부한다."""
    i = 3 if data[:3] == b"\xef\xbb\xbf" else 0
    n = len(data)
    while i < n:
        while i < n and data[i:i + 1] in b" \t\r\n":
            i += 1
        if data[i:i + 2] == b"<?":
            end = data.find(b"?>", i + 2)
            i = n if end < 0 else end + 2
            continue
        if data[i:i + 4] == b"<!--":
            end = data.find(b"-->", i + 4)
            i = n if end < 0 else end + 3
            continue
        if data[i:i + 9].upper() == b"<!DOCTYPE":
            end = data.find(b">", i)
            doctype = data[i:(n if end < 0 else end + 1)].upper()
            if (b"[" in doctype or b"<!ENTITY" in doctype
                    or b"SYSTEM" in doctype or b"PUBLIC" in doctype):
                raise ValueError("unsafe XML DOCTYPE")
            return
        return


def _clean_news_title(raw: Any, max_chars: int) -> str:
    if not isinstance(raw, str):
        return ""
    text = html.unescape(_XML_TAG_PATTERN.sub(" ", raw[:1000]))
    text = _TICKER_CONTROL_PATTERN.sub(" ", text)
    text = " ".join(text.split()).strip()
    return truncate_codepoints(text, max_chars).strip()


def parse_news_titles(xml_bytes: Any, *, max_items: int = DEFAULT_NEWS_MAX_ITEMS,
                      item_max_chars: int = DEFAULT_NEWS_ITEM_MAX_CHARS,
                      max_bytes: int = MAX_NEWS_FEED_BYTES) -> List[str]:
    """RSS 2.0 / Atom XML 에서 헤드라인 제목만 안전하게 추출한다.

    - 크기 제한 · DOCTYPE/ENTITY 거부 · ElementTree 파싱(외부 엔티티 미해석)
    - 태그·제어문자 제거, 공백 정리, 항목당 길이 제한, 중복 제거
    """
    if not isinstance(xml_bytes, (bytes, bytearray)):
        raise ValueError("RSS body must be bytes")
    data = bytes(xml_bytes)
    if len(data) > max_bytes:
        raise ValueError("RSS body too large")
    _reject_unsafe_feed_xml(data)
    try:
        root = ET.fromstring(data)
    except ET.ParseError as exc:
        raise ValueError("RSS XML parse failed") from exc

    raw_titles: List[str] = []
    if root.tag == "rss" or root.find("channel") is not None:
        for item in root.findall(".//item"):
            raw_titles.append(item.findtext("title") or "")
    else:
        atom = "{http://www.w3.org/2005/Atom}"
        for entry in root.iter(atom + "entry"):
            raw_titles.append(entry.findtext(atom + "title") or "")

    out: List[str] = []
    seen = set()
    for raw in raw_titles:
        if len(out) >= max_items:
            break
        title = _clean_news_title(raw, item_max_chars)
        if not title:
            continue
        key = title.casefold()
        if key in seen:
            continue
        seen.add(key)
        out.append(title)
    return out


def fetch_news_headlines(news_cfg: Any, *, transport: Any = None, resolver: Any = None,
                         log: Optional[Callable[[str], None]] = None) -> str:
    """공개 RSS 에서 최신 헤드라인 최대 N개를 모아 `" · "` 한 줄로 돌려준다.

    모든 실패(타임아웃·HTTP 오류·파싱 실패·호스트 거부)는 조용히 건너뛰고 빈 문자열/부분 결과만 돌려준다.
    """
    if not isinstance(news_cfg, dict):
        return ""
    feeds = news_cfg.get("feeds") or []
    allow_hosts = tuple(news_cfg.get("allow_hosts") or ())
    max_items = int(news_cfg.get("max_items") or DEFAULT_NEWS_MAX_ITEMS)
    item_max_chars = int(news_cfg.get("item_max_chars") or DEFAULT_NEWS_ITEM_MAX_CHARS)
    timeout = float(news_cfg.get("timeout_seconds") or DEFAULT_NEWS_TIMEOUT_SECONDS)

    def _log(message: str) -> None:
        if callable(log):
            log(message)

    collected: List[str] = []
    seen = set()
    for feed_url in feeds:
        if len(collected) >= max_items:
            break
        if not isinstance(feed_url, str) or not feed_url.strip():
            continue
        try:
            _, resp = follow_safe_request(
                feed_url.strip(), allow_hosts=allow_hosts, transport=transport,
                timeout=timeout, max_bytes=MAX_NEWS_FEED_BYTES, resolver=resolver,
                headers={"Accept": "application/rss+xml, application/xml, text/xml;q=0.9, */*;q=0.1"},
            )
            status = int(getattr(resp, "status", 0) or 0)
            if not 200 <= status < 300:
                _log(f"[WARN] status_metrics: news feed HTTP {status}")
                continue
            titles = parse_news_titles(resp.body, max_items=max_items,
                                       item_max_chars=item_max_chars)
        except Exception as exc:
            _log(f"[WARN] status_metrics: news fetch skipped ({type(exc).__name__})")
            continue
        for title in titles:
            if len(collected) >= max_items:
                break
            key = title.casefold()
            if key in seen:
                continue
            seen.add(key)
            collected.append(title)
    return NEWS_SEPARATOR.join(collected)


def apply_auto_ticker(ticker_source: Any, cfg: Dict[str, Any], *, base_dir: Any, now_ts: float,
                      news_fetcher: Optional[Callable[[Dict[str, Any], float], str]] = None,
                      dinner_fetcher: Optional[Callable[[Dict[str, Any], float], str]] = None,
                      log: Optional[Callable[[str], None]] = None) -> Dict[str, Any]:
    """수동 ticker 값은 그대로 두고, 빈 news/schedule 칸만 자동으로 채운다.

    schedule 우선순위: 수동 `ticker_file`/`ticker` > 로컬 `schedule_file` > `/dinner/` 자동 fetch.
    """
    out: Dict[str, Any] = copy.deepcopy(ticker_source) if isinstance(ticker_source, dict) else {}
    for slot in SLOTS:
        if not isinstance(out.get(slot), dict):
            out[slot] = {}

    def _is_blank(value: Any) -> bool:
        return not (isinstance(value, str) and value.strip())

    needs_news = any(_is_blank(out[slot].get("news")) for slot in SLOTS)
    if needs_news and callable(news_fetcher):
        try:
            news_text = news_fetcher(cfg.get("news") or {}, now_ts)
        except Exception as exc:
            if callable(log):
                log(f"[WARN] status_metrics: news fetch failed ({type(exc).__name__})")
            news_text = ""
        if isinstance(news_text, str) and news_text.strip():
            for slot in SLOTS:
                if _is_blank(out[slot].get("news")):
                    out[slot]["news"] = news_text.strip()

    entries = read_schedule_entries(cfg.get("schedule_file"), base_dir, now_ts, log=log)
    schedule_text = " · ".join(part for part in (entries.get("today", "").strip(),
                                                 entries.get("tomorrow", "").strip()) if part)
    needs_schedule = any(_is_blank(out[slot].get("schedule")) for slot in SLOTS)
    want_dinner = bool(not schedule_text and needs_schedule and callable(dinner_fetcher)
                       and isinstance(cfg.get("dinner_schedule"), dict)
                       and cfg["dinner_schedule"].get("enabled"))
    if want_dinner:
        try:
            dinner_text = dinner_fetcher(cfg.get("dinner_schedule") or {}, now_ts)
        except Exception as exc:
            if callable(log):
                log(f"[WARN] status_metrics: dinner schedule failed ({type(exc).__name__})")
            dinner_text = ""
        if isinstance(dinner_text, str) and dinner_text.strip():
            schedule_text = dinner_text.strip()
    if schedule_text:
        for slot in SLOTS:
            if _is_blank(out[slot].get("schedule")):
                out[slot]["schedule"] = schedule_text
    return out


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
        self._news_cache_text: Optional[str] = None
        self._news_cache_at: Optional[float] = None
        # 저녁식사 페이지 캐시는 "파싱한 날짜별 map" 을 둔다 — 자정이 지나도 오늘/내일 선택은 매번 새 KST 날짜로 한다.
        self._dinner_cache_map: Optional[Dict[str, Any]] = None
        self._dinner_cache_at: Optional[float] = None
        self._dinner_cache_url: Optional[str] = None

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

    def _cached_news(self, news_cfg: Dict[str, Any], now_ts: float) -> str:
        """RSS 헤드라인을 TTL 캐시와 함께 읽는다(기본 30분 · 실패 결과도 TTL 동안 캐시해 매 push 마다 두드리지 않는다)."""
        if not isinstance(news_cfg, dict) or not news_cfg.get("enabled"):
            return ""
        ttl = int(news_cfg.get("cache_ttl_seconds") or 0)
        if (self._news_cache_text is not None and self._news_cache_at is not None
                and ttl > 0 and 0 <= float(now_ts) - self._news_cache_at < ttl):
            return self._news_cache_text
        text = fetch_news_headlines(news_cfg, transport=self.transport,
                                    resolver=self.resolver, log=self.log)
        self._news_cache_text = text
        self._news_cache_at = float(now_ts)
        return text

    def _cached_dinner_schedule(self, dinner_cfg: Dict[str, Any], now_ts: float) -> str:
        """`/dinner/` 페이지를 6시간 TTL 캐시로 읽어 오늘·내일 한 줄로 돌려준다(실패 결과도 TTL 동안 캐시)."""
        if not isinstance(dinner_cfg, dict) or not dinner_cfg.get("enabled"):
            return ""
        url = str(dinner_cfg.get("url") or "").strip()
        if not url:
            return ""
        ttl = int(dinner_cfg.get("cache_ttl_seconds") or 0)
        cache_fresh = (
            self._dinner_cache_map is not None and self._dinner_cache_url == url
            and self._dinner_cache_at is not None and ttl > 0
            and 0 <= float(now_ts) - self._dinner_cache_at < ttl
        )
        if not cache_fresh:
            html_text = fetch_dinner_page(dinner_cfg, transport=self.transport,
                                          resolver=self.resolver, log=self.log)
            self._dinner_cache_map = parse_dinner_schedule(html_text)
            if html_text and not self._dinner_cache_map:
                self.log("[WARN] status_metrics: dinner schedule not found in page")
            self._dinner_cache_at = float(now_ts)
            self._dinner_cache_url = url
        return dinner_schedule_text(self._dinner_cache_map, now_ts)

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
        ticker_source = apply_auto_ticker(
            ticker_source, cfg, base_dir=self.base_dir, now_ts=now,
            news_fetcher=self._cached_news,
            dinner_fetcher=self._cached_dinner_schedule, log=self.log,
        )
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

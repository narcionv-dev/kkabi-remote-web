#!/usr/bin/env python3
"""modules/flag_store.py — 텔레그램 `/flag` 안전 플래그 저장소.

- **명시적 allowlist 의 boolean 플래그 13종만** 조회·변경할 수 있다.
  - `junior_news.html_enabled`        → `modules.junior_news.html_enabled`
  - `junior_news.dry_run`             → `modules.junior_news.dry_run`
  - `giveaway_watch.enabled`          → `modules.giveaway_watch.enabled`
  - `mini_coder.self_improve.enabled` → `modules.mini_coder.self_improve.enabled`
  - `issue_queue.enabled`             → `issue_queue.enabled` (s21-task Issue 큐 ON/OFF)
  - `mini_coder.allow_ai_office`      → `mini_coder.allow_ai_office` (기본 false ·
    ON 이면 런타임 `mini_coder.allowed_repos["ai-office"] = "narcionv-dev/ai-office"` 1개만 보강)
  - `mini_coder.allow_status_widget`  → `mini_coder.allow_status_widget` (기본 false ·
    ON 이면 런타임 `mini_coder.allowed_repos["status-widget"] = "narcionv-dev/kkabi-status-widget-android"`
    1개만 보강)
  - `status_metrics.enabled`          → `modules.status_metrics.enabled` (기본 false ·
    ON 이면 15분 지표 위젯 모듈(`modules/status_metrics.py`)이 즉시 첫 `POST /metrics` 를 보낸다)
  - `widget_update.enabled`           → `modules.widget_update.enabled` (기본 false ·
    ON 이면 60초 위젯 원격 업데이트 폴링(`modules/widget_update.py`)이 즉시 다음 사이클부터 폴링한다)
  - `geo_audit.enabled`               → `modules.geo_audit.enabled` (기본 false ·
    ON 이면 GEO/SEO 감사(`modules/geo_audit.py`)가 다음 사이클부터 즉시 실행된다)
  - `release_watch.enabled`           → `modules.release_watch.enabled` (기본 false ·
    ON 이면 GitHub 릴리스 감시(`modules/release_watch.py`)가 다음 사이클부터 즉시 실행된다)
  - `ssl_cert_watch.enabled`          → `modules.ssl_cert_watch.enabled` (기본 false ·
    ON 이면 HTTPS 인증서 만료 감시(`modules/ssl_cert_watch.py`)가 다음 사이클부터 즉시 실행된다)
  - `security_scan.enabled`           → `modules.security_scan.enabled` (기본 false ·
    ON 이면 시크릿·위험 패턴 스캔(`modules/security_scan.py`)이 다음 사이클부터 즉시 실행된다)
- 숫자 플래그 `mini_coder.max_tasks_per_day` (1탭 5↔20 토글)만 별도 allowlist 로 변경할 수 있다.
  값은 아래 허용 상수 `LIMIT_VALUES = (5, 20)` 만 가능 — 그 밖의 숫자 입력은 전부 거부한다.
- `auto_merge` · `allowed_repos` · `allow_hosts` · `telegram` · API 키·토큰·경로·명령어·비밀값·
  알 수 없는 키는 **무조건 거부**한다. 저장 경로는 코드에 고정된 allowlist 뿐이라 임의 JSON 경로
  쓰기 자체가 불가능하다.
- 저장: 같은 디렉터리 `.tmp` → fsync → `os.replace` 원자적 쓰기 + `chmod 0o600`.
  기존 config JSON 의 다른 키·구조는 그대로 보존한다.
- 감사: 타임스탬프·키·이전값·새값(비밀값 없음)을 `state/flag_audit.jsonl` 에 추가, 200건 FIFO 회전.
"""

from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

# s21-task Issue 큐 ON/OFF — config.json 최상위 `issue_queue.enabled` (기본 false · opt-in).
ISSUE_QUEUE_FLAG_KEY = "issue_queue.enabled"
# 미니 코더 ai-office 저장소 허용 ON/OFF — config.json `mini_coder.allow_ai_office` (기본 false).
# 토글은 아래 고정 alias 1개만 런타임 `allowed_repos` 에 보강/제거한다(원문 config.json 의 allowed_repos 는 불변).
AI_OFFICE_FLAG_KEY = "mini_coder.allow_ai_office"
AI_OFFICE_ALIAS = "ai-office"
AI_OFFICE_REPO = "narcionv-dev/ai-office"
# 미니 코더 status-widget 저장소 허용 ON/OFF — config.json `mini_coder.allow_status_widget` (기본 false).
# 토글은 아래 고정 alias 1개만 런타임 `allowed_repos` 에 보강/제거한다(원문 config.json 의 allowed_repos 는 불변).
STATUS_WIDGET_FLAG_KEY = "mini_coder.allow_status_widget"
STATUS_WIDGET_ALIAS = "status-widget"
STATUS_WIDGET_REPO = "narcionv-dev/kkabi-status-widget-android"
# S21 지표 위젯 ON/OFF — config.json `modules.status_metrics.enabled` (기본 false · opt-in).
# ON 이면 런타임에서 스케줄을 비워 15분 대기 없이 다음 사이클에 첫 push 가 나간다.
STATUS_METRICS_FLAG_KEY = "status_metrics.enabled"
# 위젯 1탭 원격 업데이트 ON/OFF — config.json `modules.widget_update.enabled` (기본 false · opt-in).
# ON 이면 런타임에서 스케줄을 비워 60초 대기 없이 다음 사이클에 첫 폴링이 나간다.
WIDGET_UPDATE_FLAG_KEY = "widget_update.enabled"
# 신규 독립 모듈 4종 1탭 ON/OFF — config.json `modules.<name>.enabled` (기본 false · opt-in).
# 기존 9종(index 0..8) 순서는 그대로 두고 새 키는 맨 끝(index 9..12)에만 붙인다.
GEO_AUDIT_FLAG_KEY = "geo_audit.enabled"
RELEASE_WATCH_FLAG_KEY = "release_watch.enabled"
SSL_CERT_WATCH_FLAG_KEY = "ssl_cert_watch.enabled"
SECURITY_SCAN_FLAG_KEY = "security_scan.enabled"
OPTIN_MODULE_FLAG_KEYS: Tuple[str, ...] = (
    GEO_AUDIT_FLAG_KEY, RELEASE_WATCH_FLAG_KEY, SSL_CERT_WATCH_FLAG_KEY, SECURITY_SCAN_FLAG_KEY,
)
# 미설정(None)도 기본 false 로 보는 키 — 버튼 라벨 ⚪ OFF · `read_flag` 원문은 그대로 None.
DEFAULT_FALSE_FLAGS: Tuple[str, ...] = (
    STATUS_METRICS_FLAG_KEY, WIDGET_UPDATE_FLAG_KEY, *OPTIN_MODULE_FLAG_KEYS,
)
# 관리형 저장소 토글 키 → (allowed_repos alias, repo). 여기의 키는 미설정도 기본 false 로 본다.
MANAGED_REPO_FLAGS: Dict[str, Tuple[str, str]] = {
    AI_OFFICE_FLAG_KEY: (AI_OFFICE_ALIAS, AI_OFFICE_REPO),
    STATUS_WIDGET_FLAG_KEY: (STATUS_WIDGET_ALIAS, STATUS_WIDGET_REPO),
}
# 허용 플래그 → config.json 안의 고정 경로. 여기 없는 키는 전부 거부한다.
# ※ real config.json 에서는 `mini_coder` 섹션이 최상위(`mini_coder`)에 있고 MiniCoder 도 거기를 읽는다.
#   `modules.mini_coder` 아래에 두는 예전/별칭 배치는 둘째 경로로 함께 지원한다.
FLAG_ALLOWLIST: Dict[str, Tuple[str, ...]] = {
    "junior_news.html_enabled": ("modules", "junior_news", "html_enabled"),
    "junior_news.dry_run": ("modules", "junior_news", "dry_run"),
    "giveaway_watch.enabled": ("modules", "giveaway_watch", "enabled"),
    "mini_coder.self_improve.enabled": ("mini_coder", "self_improve", "enabled"),
    ISSUE_QUEUE_FLAG_KEY: ("issue_queue", "enabled"),
    # mini_coder 저장소 허용 토글 — boolean 1개만 저장하고 allowed_repos 보강은 런타임에서 파생.
    AI_OFFICE_FLAG_KEY: ("mini_coder", "allow_ai_office"),
    STATUS_WIDGET_FLAG_KEY: ("mini_coder", "allow_status_widget"),
    # S21 지표 위젯 토글 — 기존 7종(index 0..6) 순서는 그대로, index 7.
    STATUS_METRICS_FLAG_KEY: ("modules", "status_metrics", "enabled"),
    # 위젯 원격 업데이트 토글 — 기존 8종(index 0..7) 순서는 그대로, index 8.
    WIDGET_UPDATE_FLAG_KEY: ("modules", "widget_update", "enabled"),
    # 신규 독립 모듈 4종 토글 — 기존 9종(index 0..8) 순서는 그대로, 새 키는 맨 끝(index 9..12).
    GEO_AUDIT_FLAG_KEY: ("modules", "geo_audit", "enabled"),
    RELEASE_WATCH_FLAG_KEY: ("modules", "release_watch", "enabled"),
    SSL_CERT_WATCH_FLAG_KEY: ("modules", "ssl_cert_watch", "enabled"),
    SECURITY_SCAN_FLAG_KEY: ("modules", "security_scan", "enabled"),
}
# 예전 배치 경로 — config 에 이미 존재할 때만 같이 읽고 같이 갱신한다(없는 경로는 새로 만들지 않음).
FLAG_LEGACY_PATHS: Dict[str, Tuple[str, ...]] = {
    "mini_coder.self_improve.enabled": ("modules", "mini_coder", "self_improve", "enabled"),
}
FLAG_KEYS: Tuple[str, ...] = tuple(FLAG_ALLOWLIST.keys())
# 숫자 플래그 — 1탭 한도 토글용. 키 1종·값은 LIMIT_VALUES 두 개만 허용(임의 숫자 입력 불가).
LIMIT_FLAG_KEY = "mini_coder.max_tasks_per_day"
LIMIT_ALLOWLIST: Dict[str, Tuple[str, ...]] = {
    LIMIT_FLAG_KEY: ("mini_coder", "max_tasks_per_day"),
}
# 예전 배치 경로 — config 에 이미 존재할 때만 같이 읽고 같이 갱신한다(없는 경로는 새로 만들지 않음).
LIMIT_LEGACY_PATHS: Dict[str, Tuple[str, ...]] = {
    LIMIT_FLAG_KEY: ("modules", "mini_coder", "max_tasks_per_day"),
}
LIMIT_VALUES: Tuple[int, ...] = (5, 20)
LIMIT_TEXT_VALUES: Tuple[str, ...] = tuple(str(v) for v in LIMIT_VALUES)
DEFAULT_LIMIT_VALUE = 20
MAX_AUDIT_ENTRIES = 200
AUDIT_RELATIVE_PATH = Path("state") / "flag_audit.jsonl"
TRUE_WORDS = ("on", "true")
FALSE_WORDS = ("off", "false")
FILE_MODE = 0o600


class FlagError(Exception):
    """허용되지 않은 플래그 · 잘못된 config 등 /flag 오류."""


def parse_bool_word(value: Any) -> Optional[bool]:
    """on/off/true/false 만 boolean 으로 해석한다(그 밖은 None)."""
    word = str(value or "").strip().lower()
    if word in TRUE_WORDS:
        return True
    if word in FALSE_WORDS:
        return False
    return None


def format_bool(value: Any) -> str:
    if value is True:
        return "on"
    if value is False:
        return "off"
    return "미설정"


def validate_flag_key(key: Any) -> str:
    """allowlist 에 정확히 일치하는 키만 통과 — 대소문자·경로 우회 없음."""
    if not isinstance(key, str) or key not in FLAG_ALLOWLIST:
        raise FlagError("허용되지 않은 플래그")
    return key


def validate_limit_key(key: Any) -> str:
    """숫자 플래그 allowlist 에 정확히 일치하는 키만 통과."""
    if not isinstance(key, str) or key not in LIMIT_ALLOWLIST:
        raise FlagError("허용되지 않은 플래그")
    return key


def parse_limit_word(value: Any) -> Optional[int]:
    """'5' 또는 '20' 만 int 로 해석한다 — bool·앞자리 0·여분 문자·허용 외 숫자는 None."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value in LIMIT_VALUES else None
    if not isinstance(value, str):
        return None
    word = value.strip()
    if word not in LIMIT_TEXT_VALUES:
        return None
    return int(word)


def format_limit(value: Any) -> str:
    if isinstance(value, int) and not isinstance(value, bool):
        return f"{value}회"
    return "미설정"


def get_path_value(config: Any, path_tuple: Tuple[str, ...]) -> Any:
    cur = config
    for part in path_tuple:
        if not isinstance(cur, dict) or part not in cur:
            return None
        cur = cur[part]
    return cur


def set_path_value(config: Dict[str, Any], path_tuple: Tuple[str, ...], value: Any) -> None:
    """allowlist 에 고정된 경로만 제자리에서 수정한다(중간 dict 가 없으면 만든다)."""
    cur: Dict[str, Any] = config
    for part in path_tuple[:-1]:
        nxt = cur.get(part)
        if not isinstance(nxt, dict):
            nxt = {}
            cur[part] = nxt
        cur = nxt
    cur[path_tuple[-1]] = value


def candidate_paths(key: str) -> List[Tuple[str, ...]]:
    """허용 키 → 읽기 후보 경로 목록(primary 먼저, 예전 경로가 있으면 그 다음)."""
    key = validate_flag_key(key)
    primary = FLAG_ALLOWLIST[key]
    legacy = FLAG_LEGACY_PATHS.get(key)
    return [primary] if legacy is None else [primary, legacy]


def resolve_update_paths(config: Any, key: str) -> List[Tuple[str, ...]]:
    """쓰기 대상 경로 — primary 는 항상, 예전 경로가 config 에 이미 있으면 함께 갱신."""
    paths = candidate_paths(key)
    if len(paths) == 1:
        return paths
    out = [paths[0]]
    if get_path_value(config, paths[1]) is not None:
        out.append(paths[1])
    return out


def read_flag(config: Any, key: str) -> Optional[bool]:
    """유효 config 에서 허용 플래그의 boolean 값 — 없거나 boolean 이 아니면 None."""
    for path in candidate_paths(key):
        value = get_path_value(config, path)
        if isinstance(value, bool):
            return value
    return None


def limit_candidate_paths(key: str) -> List[Tuple[str, ...]]:
    """숫자 플래그 키 → 읽기 후보 경로 목록(primary 먼저, 예전 경로가 있으면 그 다음)."""
    key = validate_limit_key(key)
    primary = LIMIT_ALLOWLIST[key]
    legacy = LIMIT_LEGACY_PATHS.get(key)
    return [primary] if legacy is None else [primary, legacy]


def resolve_limit_update_paths(config: Any, key: str) -> List[Tuple[str, ...]]:
    """쓰기 대상 경로 — primary 는 항상, 예전 경로가 config 에 이미 있으면 함께 갱신."""
    paths = limit_candidate_paths(key)
    if len(paths) == 1:
        return paths
    out = [paths[0]]
    if get_path_value(config, paths[1]) is not None:
        out.append(paths[1])
    return out


def read_limit(config: Any, key: str = LIMIT_FLAG_KEY) -> Optional[int]:
    """유효 config 에서 허용 한도 플래그의 int 값 — 없거나 int(≠bool) 가 아니면 None."""
    for path in limit_candidate_paths(key):
        value = get_path_value(config, path)
        if isinstance(value, int) and not isinstance(value, bool):
            return value
    return None


def _repo_target(entry: Any) -> str:
    """allowed_repos 항목(str 또는 dict)이 가리키는 repo 문자열 — 형식이 아니면 ""."""
    if isinstance(entry, str):
        return entry.strip()
    if isinstance(entry, dict) and isinstance(entry.get("repo"), str):
        return entry["repo"].strip()
    return ""


def apply_managed_repo(config: Any, alias: str, repo: str, enabled: bool, *,
                       persisted: Any = None) -> str:
    """관리형 저장소 토글을 config 사본의 `mini_coder.allowed_repos[alias]` 에 반영.

    - ON: `alias` 가 없으면 문자열 `repo` 를 추가한다.
      이미 값이 있으면(사용자 지정 repo·dict 항목) 덮어쓰지 않고 그대로 존중한다.
    - OFF: 이 토글이 넣을 수 있는 값(문자열 `repo`)과 정확히 같고,
      원문 config.json(`persisted`)의 allowed_repos 에 `alias` 키가 없을 때만 제거한다.
      사용자가 직접 둔 alias·다른 값은 건드리지 않는다.
    반환: "added" | "present" | "kept" | "removed" | "absent" (감사·로그용 상태 문자열).
    """
    if not isinstance(config, dict) or not isinstance(alias, str) or not alias or not isinstance(repo, str):
        return "absent"
    section = config.get("mini_coder")
    repos = section.get("allowed_repos") if isinstance(section, dict) else None
    if not isinstance(repos, dict):
        repos = None
    if enabled is True:
        if repos is None:
            if not isinstance(section, dict):
                section = {}
                config["mini_coder"] = section
            repos = {}
            section["allowed_repos"] = repos
        if alias in repos:
            return "present" if _repo_target(repos[alias]) == repo else "kept"
        repos[alias] = repo
        return "added"
    if repos is None or alias not in repos:
        return "absent"
    persisted_repos = None
    if isinstance(persisted, dict):
        p_section = persisted.get("mini_coder")
        if isinstance(p_section, dict):
            persisted_repos = p_section.get("allowed_repos")
    if isinstance(persisted_repos, dict) and alias in persisted_repos:
        return "kept"
    if repos.get(alias) != repo:
        return "kept"
    repos.pop(alias, None)
    return "removed"


def apply_flag_repo(config: Any, key: str, enabled: bool, *, persisted: Any = None) -> str:
    """관리형 저장소 토글 키(`MANAGED_REPO_FLAGS`)를 반영 — 관리형 키가 아니면 아무 것도 하지 않는다."""
    target = MANAGED_REPO_FLAGS.get(key)
    if target is None:
        return "absent"
    return apply_managed_repo(config, target[0], target[1], enabled, persisted=persisted)


def apply_ai_office_repo(config: Any, enabled: bool, *, persisted: Any = None) -> str:
    """`mini_coder.allow_ai_office` 토글 반영 — `ai-office` alias 1개만 보강/제거."""
    return apply_managed_repo(config, AI_OFFICE_ALIAS, AI_OFFICE_REPO, enabled, persisted=persisted)


def apply_status_widget_repo(config: Any, enabled: bool, *, persisted: Any = None) -> str:
    """`mini_coder.allow_status_widget` 토글 반영 — `status-widget` alias 1개만 보강/제거."""
    return apply_managed_repo(config, STATUS_WIDGET_ALIAS, STATUS_WIDGET_REPO, enabled,
                              persisted=persisted)


def atomic_write_text(path: Path, text: str) -> None:
    """같은 디렉터리 `.tmp` → fsync → `os.replace` + chmod 0o600."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            try:
                os.fsync(handle.fileno())
            except OSError:
                pass
        try:
            os.chmod(tmp_name, FILE_MODE)
        except OSError:
            pass
        os.replace(tmp_name, path)
        try:
            os.chmod(path, FILE_MODE)
        except OSError:
            pass
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


class FlagStore:
    """config.json 의 allowlist boolean 플래그 조회·원자적 저장·감사 기록."""

    def __init__(self, config_path: Any, audit_path: Any = None) -> None:
        self.config_path = Path(config_path)
        self.audit_path = (Path(audit_path) if audit_path
                           else self.config_path.parent / AUDIT_RELATIVE_PATH)

    # ------------------------------------------------------------------ config

    def load_config_document(self) -> Dict[str, Any]:
        """config.json 원문(다른 키 보존 대상). 파일이 없으면 {}, 깨진 JSON 이면 FlagError."""
        try:
            raw = self.config_path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return {}
        except OSError as exc:
            raise FlagError(f"config 읽기 실패: {type(exc).__name__}") from exc
        if not raw.strip():
            return {}
        try:
            data = json.loads(raw)
        except ValueError as exc:
            raise FlagError("config.json 이 올바른 JSON 이 아님") from exc
        if not isinstance(data, dict):
            raise FlagError("config.json 최상위가 객체가 아님")
        return data

    def current_values(self, effective_config: Any = None) -> Dict[str, Optional[bool]]:
        """유효 config(없으면 파일) 기준 허용 플래그 현재값(미설정은 None · DEFAULT_FALSE_FLAGS 는 False)."""
        if isinstance(effective_config, dict):
            source = effective_config
        else:
            try:
                source = self.load_config_document()
            except FlagError:
                source = {}
        out: Dict[str, Optional[bool]] = {}
        for key in FLAG_KEYS:
            value = get_path_value(source, FLAG_ALLOWLIST[key])
            if not isinstance(value, bool) and key in FLAG_LEGACY_PATHS:
                legacy = get_path_value(source, FLAG_LEGACY_PATHS[key])
                value = legacy if isinstance(legacy, bool) else value
            if isinstance(value, bool):
                out[key] = value
            else:
                out[key] = False if key in DEFAULT_FALSE_FLAGS else None
        return out

    def set_flag(self, key: Any, value: Any, *, ts: Optional[str] = None) -> Dict[str, Any]:
        """허용 키 하나를 boolean 으로 저장. 금지 키는 파일을 읽기도 전에 거부한다."""
        key = validate_flag_key(key)
        if not isinstance(value, bool):
            raise FlagError("값은 boolean 이어야 함")
        doc = self.load_config_document()
        paths = resolve_update_paths(doc, key)
        old_values = [get_path_value(doc, path) for path in paths]
        old_bool = next((v for v in old_values if isinstance(v, bool)), None)
        changed = any(v != value for v in old_values) or old_bool is None
        if changed:
            for path in paths:
                set_path_value(doc, path, value)
            payload = json.dumps(doc, ensure_ascii=False, indent=2) + "\n"
            atomic_write_text(self.config_path, payload)
            self.append_audit(key=key, old=old_bool, new=value, ts=ts)
        return {"key": key, "old": old_bool, "new": value, "changed": changed,
                "paths": tuple(paths)}

    def set_limit(self, key: Any, value: Any, *, ts: Optional[str] = None) -> Dict[str, Any]:
        """허용 한도 키 하나를 LIMIT_VALUES(5|20) 정수로 저장. 금지 키·값은 파일을 읽기 전에 거부."""
        key = validate_limit_key(key)
        if isinstance(value, bool) or not isinstance(value, int) or value not in LIMIT_VALUES:
            raise FlagError("한도 값은 5 또는 20 만 허용됨")
        doc = self.load_config_document()
        paths = resolve_limit_update_paths(doc, key)
        old_values = [get_path_value(doc, path) for path in paths]
        old_int = next((v for v in old_values
                        if isinstance(v, int) and not isinstance(v, bool)), None)
        changed = any(v != value for v in old_values) or old_int is None
        if changed:
            for path in paths:
                set_path_value(doc, path, value)
            payload = json.dumps(doc, ensure_ascii=False, indent=2) + "\n"
            atomic_write_text(self.config_path, payload)
            self.append_audit(key=key, old=old_int, new=value, ts=ts)
        return {"key": key, "old": old_int, "new": value, "changed": changed,
                "paths": tuple(paths)}

    # ------------------------------------------------------------------ 감사

    def _read_audit_lines(self) -> List[str]:
        try:
            text = self.audit_path.read_text(encoding="utf-8")
        except OSError:
            return []
        return [line for line in text.splitlines() if line.strip()]

    def append_audit(self, *, key: str, old: Any, new: Any,
                     ts: Optional[str] = None) -> Dict[str, Any]:
        """변경 전/후 1건을 추가하고 200건 FIFO 로 회전한다(비밀값 없음)."""
        if isinstance(key, str) and key in LIMIT_ALLOWLIST:
            validate_limit_key(key)
            old_value: Any = old if isinstance(old, int) and not isinstance(old, bool) else None
            new_value: Any = new if isinstance(new, int) and not isinstance(new, bool) else None
        else:
            validate_flag_key(key)
            old_value = old if isinstance(old, bool) else None
            new_value = bool(new)
        entry = {
            "ts": ts or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "key": key,
            "old": old_value,
            "new": new_value,
        }
        lines = self._read_audit_lines()
        lines.append(json.dumps(entry, ensure_ascii=False, separators=(",", ":")))
        lines = lines[-MAX_AUDIT_ENTRIES:]
        atomic_write_text(self.audit_path, "".join(line + "\n" for line in lines))
        return entry

    def load_audit(self) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        for line in self._read_audit_lines():
            try:
                item = json.loads(line)
            except ValueError:
                continue
            if isinstance(item, dict):
                out.append(item)
        return out

#!/usr/bin/env python3
"""storage.py — .env 파싱, 원자적 JSON 상태 저장 (표준 라이브러리만)."""

from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Optional

ENV_KEY_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


class StorageError(Exception):
    """설정/상태 파일 오류. 비밀값을 메시지에 담지 않는다."""


def parse_env_file(path: Any) -> Dict[str, str]:
    """KEY=VALUE 형식의 .env 파일을 파싱한다. 없으면 빈 dict."""
    env_path = Path(path)
    result: Dict[str, str] = {}
    if not env_path.exists():
        return result
    try:
        content = env_path.read_text(encoding="utf-8")
    except OSError:
        return result
    for raw_line in content.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].lstrip()
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if not ENV_KEY_PATTERN.match(key):
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        result[key] = value
    return result


def load_env(env_path: Any = ".env", environ: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    """환경변수 우선, 없으면 .env 값. (process env > .env)"""
    env = parse_env_file(env_path)
    source = os.environ if environ is None else environ
    env.update({str(k): str(v) for k, v in source.items() if v is not None})
    return env


def load_config_file(path: Any) -> Dict[str, Any]:
    config_path = Path(path)
    if not config_path.exists():
        raise StorageError(f"config not found: {config_path} (cp config.example.json config.json)")
    try:
        raw = json.loads(config_path.read_text(encoding="utf-8"))
    except (ValueError, OSError) as exc:
        raise StorageError(f"config is not valid JSON: {config_path}: {type(exc).__name__}") from None
    if not isinstance(raw, dict):
        raise StorageError(f"config root must be an object: {config_path}")
    return raw


def atomic_write_json(path: Any, data: Any, *, sort_keys: bool = True) -> None:
    """임시 파일에 쓰고 fsync 후 os.replace 로 원자적으로 교체한다."""
    target = Path(path)
    if target.parent and str(target.parent) not in ("", "."):
        target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.tmp.{os.getpid()}")
    payload = json.dumps(data, ensure_ascii=False, indent=2, sort_keys=sort_keys)
    try:
        with open(tmp, "w", encoding="utf-8") as handle:
            handle.write(payload)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, target)
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass


def _quarantine(path: Path) -> None:
    backup = path.with_suffix(path.suffix + ".corrupt")
    try:
        os.replace(path, backup)
    except OSError:
        pass


def load_json_state(path: Any, default_factory: Callable[[], Dict[str, Any]]) -> Dict[str, Any]:
    """state.json 을 읽는다. 없으면 기본값, 깨졌으면 .corrupt 로 보존 후 기본값."""
    state_path = Path(path)
    if not state_path.exists():
        return default_factory()
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        _quarantine(state_path)
        return default_factory()
    if not isinstance(data, dict):
        _quarantine(state_path)
        return default_factory()
    return data


def save_state(path: Any, state: Dict[str, Any]) -> None:
    atomic_write_json(path, state, sort_keys=True)


def now_utc_iso(ts: Optional[float] = None) -> str:
    if ts is None:
        dt = datetime.now(timezone.utc)
    else:
        dt = datetime.fromtimestamp(ts, tz=timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")

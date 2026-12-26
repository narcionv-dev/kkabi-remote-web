#!/usr/bin/env python3
"""modules/worker_health.py — 워커 건강·로그 자동 정리 모듈 (기본 비활성 · 0토큰 · 네트워크 0회).

- `worker.log` 가 `log_max_bytes`(기본 5 MB = 5242880)를 **초과하면** copytruncate 방식으로
  회전한다. `nohup python3 worker.py >> worker.log` 처럼 열려 있는 append 핸들과도 호환되도록
  rename 이 아니라 내용 복사 후 원본을 비운다. 백업 `worker.log.1` ~ `worker.log.N` 을
  최대 `log_keep_backups`(기본 3)개까지 유지한다.
- 디스크 여유 공간(`shutil.disk_usage(base_dir).free`) < `disk_min_free_mb`(기본 500 MB) 이면
  텔레그램 경고 알림을 만든다.
- 현재 프로세스 RSS(`/proc/self/status` 의 `VmRSS`) > `mem_max_mb`(기본 200 MB) 이면
  텔레그램 경고 알림을 만든다. (RSS 를 읽을 수 없는 환경이면 메모리 경고는 건너뛴다.)
- 경고는 종류별(디스크/메모리) 쿨다운(기본 6시간 = 21600초) 동안 중복 발송하지 않는다.
  알림 key 에 쿨다운 구간(bucket)을 붙여 worker-level dedupe(TTL 24h)와도 충돌하지 않는다.
- 외부 네트워크 호출 0회 · 비밀값 없음 · 표준 라이브러리만 사용.
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

try:
    from .base import Alert, BaseModule, ModuleConfigError, ModuleMetadata
    from .formatting import make_redactor, mask_secrets
except ImportError:  # pragma: no cover
    from modules.base import Alert, BaseModule, ModuleConfigError, ModuleMetadata
    from modules.formatting import make_redactor, mask_secrets

VERSION = "0.1.0"

DEFAULTS: Dict[str, Any] = {
    "enabled": False,
    "interval_seconds": 3600,
    "log_max_bytes": 5242880,      # 5 MB
    "log_keep_backups": 3,
    "disk_min_free_mb": 500,
    "mem_max_mb": 200,
    "cooldown_seconds": 21600,     # 6시간
}

LOG_FILENAME = "worker.log"

# (필드, 최소값, 최대값) — int 가 아니거나 범위 밖이면 ModuleConfigError
_INT_FIELDS: Tuple[Tuple[str, int, Optional[int]], ...] = (
    ("interval_seconds", 10, None),
    ("log_max_bytes", 1, None),
    ("log_keep_backups", 0, 50),
    ("disk_min_free_mb", 0, None),
    ("mem_max_mb", 1, None),
    ("cooldown_seconds", 0, None),
)


def load_module_config(raw: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """modules.worker_health 설정을 기본값과 병합하고 검증한다."""
    cfg: Dict[str, Any] = dict(DEFAULTS)
    if isinstance(raw, dict):
        cfg.update(raw)
    for key, minimum, maximum in _INT_FIELDS:
        value = cfg.get(key)
        if isinstance(value, bool) or not isinstance(value, int):
            raise ModuleConfigError(f"config value must be an integer: {key}")
        if value < minimum or (maximum is not None and value > maximum):
            raise ModuleConfigError(f"config value out of range: {key}")
    return cfg


def read_rss_mb(proc_status_path: Any = "/proc/self/status") -> Optional[float]:
    """`/proc/self/status` 의 `VmRSS` 를 읽어 현재 프로세스 RSS(MB) 를 돌려준다."""
    try:
        text = Path(proc_status_path).read_text(encoding="utf-8")
    except OSError:
        return None
    for line in text.splitlines():
        if line.startswith("VmRSS:"):
            parts = line.split()
            if len(parts) < 2:
                return None
            try:
                kb = float(parts[1])
            except ValueError:
                return None
            if kb < 0:
                return None
            return kb / 1024.0
    return None


def _backup_path(log_path: Path, index: int) -> Path:
    return log_path.with_name(f"{log_path.name}.{index}")


def _prune_extra_backups(log_path: Path, keep_backups: int) -> None:
    """keep_backups 보다 큰 번호의 오래된 백업(`worker.log.{n}`)을 정리한다."""
    prefix = log_path.name + "."
    try:
        candidates = list(log_path.parent.glob(prefix + "*"))
    except OSError:
        return
    for candidate in candidates:
        suffix = candidate.name[len(prefix):]
        if not suffix.isdigit():
            continue
        if int(suffix) > keep_backups:
            try:
                candidate.unlink()
            except OSError:
                pass


def rotate_log_file(log_path: Any, *, max_bytes: int, keep_backups: int,
                    log: Optional[Callable[[str], None]] = None) -> Optional[Dict[str, Any]]:
    """`worker.log` 가 `max_bytes` 를 초과하면 copytruncate 로 회전한다.

    회전했으면 `{"bytes": 회전 전 크기, "backups": 유지 백업 수}` 를, 아니면 None 을 돌려준다.
    rename 을 쓰지 않고 내용을 `.1` 로 복사한 뒤 원본을 truncate 하므로,
    `nohup >> worker.log` 처럼 파일이 열린 채로 append 하는 핸들과도 호환된다.
    파일 오류는 예외 없이 로그만 남기고 None 을 돌려준다.
    """
    path = Path(log_path)
    try:
        size = path.stat().st_size
    except OSError:
        return None
    if size <= max_bytes:
        return None
    try:
        if keep_backups > 0:
            for index in range(keep_backups, 1, -1):
                src = _backup_path(path, index - 1)
                dst = _backup_path(path, index)
                if src.exists():
                    os.replace(str(src), str(dst))
            shutil.copyfile(str(path), str(_backup_path(path, 1)))
        with open(path, "r+b") as handle:
            handle.truncate(0)
        if keep_backups == 0:
            _prune_extra_backups(path, 0)
        else:
            _prune_extra_backups(path, keep_backups)
    except OSError as exc:
        if callable(log):
            log(f"[WARN] worker_health: log rotation failed ({type(exc).__name__})")
        return None
    if callable(log):
        log(f"[WORKER_HEALTH] rotated {path.name} — {size} bytes, backups={keep_backups}")
    return {"bytes": size, "backups": keep_backups}


def _in_cooldown(last_alert_at: Any, now_ts: int, cooldown: int) -> bool:
    if cooldown <= 0:
        return False
    if isinstance(last_alert_at, bool) or not isinstance(last_alert_at, (int, float)):
        return False
    elapsed = now_ts - float(last_alert_at)
    return 0 <= elapsed < cooldown


def _bucket(now_ts: int, cooldown: int) -> int:
    return now_ts // max(1, int(cooldown))


class WorkerHealthModule(BaseModule):
    metadata = ModuleMetadata(
        name="worker_health",
        title="워커 건강·로그 정리",
        default_interval_seconds=3600,
        enabled_by_default=False,
        description="worker.log copytruncate 회전 + 디스크 여유/메모리 RSS 경고(쿨다운 6시간, 0토큰·네트워크 0회).",
    )

    def __init__(self, env: Optional[Dict[str, Any]] = None, *, base_dir: Any = None,
                 disk_usage_fn: Optional[Callable[[Any], Any]] = None,
                 rss_fn: Optional[Callable[[], Optional[float]]] = None,
                 **kwargs: Any) -> None:
        super().__init__(env, **kwargs)
        self.base_dir: Optional[Path] = Path(base_dir) if base_dir is not None else None
        self._disk_usage_fn = disk_usage_fn
        self._rss_fn = rss_fn

    def _measure_free_mb(self, base_dir: Path) -> Optional[float]:
        usage_fn = self._disk_usage_fn or shutil.disk_usage
        try:
            usage = usage_fn(str(base_dir))
            return float(usage.free) / (1024 * 1024)
        except Exception as exc:
            self.log(f"[WARN] worker_health: disk_usage failed ({type(exc).__name__})")
            return None

    def _measure_rss_mb(self) -> Optional[float]:
        reader = self._rss_fn or read_rss_mb
        try:
            value = reader()
        except Exception as exc:
            self.log(f"[WARN] worker_health: rss read failed ({type(exc).__name__})")
            return None
        if value is None or isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        return float(value)

    def check(self, config: Optional[Dict[str, Any]],
              state: Optional[Dict[str, Any]]) -> Tuple[List[Alert], Dict[str, Any]]:
        cfg = load_module_config(self.module_config(config))
        state = self.copy_state(state)
        state.setdefault("version", 1)
        now_ts = int(self.now())
        cooldown = int(cfg["cooldown_seconds"])
        base_dir = self.base_dir if self.base_dir is not None else Path.cwd()
        log_path = base_dir / LOG_FILENAME
        redactor = make_redactor(self.env)
        state["last_checked_at"] = now_ts

        # 1) 로그 크기 초과 시 copytruncate 회전 (텔레그램 알림 없음 · 로그만)
        rotation = rotate_log_file(
            log_path,
            max_bytes=int(cfg["log_max_bytes"]),
            keep_backups=int(cfg["log_keep_backups"]),
            log=self.log,
        )
        if rotation is not None:
            state["last_rotation_at"] = now_ts
            state["last_rotation_bytes"] = int(rotation["bytes"])
            prev_count = state.get("rotation_count")
            count = prev_count if isinstance(prev_count, int) and not isinstance(prev_count, bool) else 0
            state["rotation_count"] = count + 1
        try:
            state["last_log_size"] = log_path.stat().st_size
        except OSError:
            state["last_log_size"] = 0

        alerts: List[Alert] = []

        # 2) 디스크 여유 공간 경고 (쿨다운 6시간)
        free_mb = self._measure_free_mb(base_dir)
        if free_mb is not None:
            state["last_free_mb"] = round(free_mb, 1)
            if free_mb < float(cfg["disk_min_free_mb"]):
                if not _in_cooldown(state.get("last_disk_alert_at"), now_ts, cooldown):
                    state["last_disk_alert_at"] = now_ts
                    text = mask_secrets(
                        "⚠️ 워커 디스크 여유 부족 — 남은 공간 "
                        f"{free_mb:,.0f} MB (< {cfg['disk_min_free_mb']} MB)\n"
                        f"경로: {base_dir}",
                        redactor=redactor,
                    )
                    alerts.append(Alert(
                        key=f"worker_health:disk_low:{_bucket(now_ts, cooldown)}",
                        text=text,
                        module="worker_health",
                        meta={
                            "kind": "disk_low",
                            "free_mb": round(free_mb, 1),
                            "disk_min_free_mb": cfg["disk_min_free_mb"],
                        },
                    ))

        # 3) 프로세스 RSS 메모리 경고 (쿨다운 6시간)
        rss_mb = self._measure_rss_mb()
        if rss_mb is not None:
            state["last_rss_mb"] = round(rss_mb, 1)
            if rss_mb > float(cfg["mem_max_mb"]):
                if not _in_cooldown(state.get("last_mem_alert_at"), now_ts, cooldown):
                    state["last_mem_alert_at"] = now_ts
                    text = mask_secrets(
                        "⚠️ 워커 메모리 사용량 높음 — RSS "
                        f"{rss_mb:,.0f} MB (> {cfg['mem_max_mb']} MB)",
                        redactor=redactor,
                    )
                    alerts.append(Alert(
                        key=f"worker_health:mem_high:{_bucket(now_ts, cooldown)}",
                        text=text,
                        module="worker_health",
                        meta={
                            "kind": "mem_high",
                            "rss_mb": round(rss_mb, 1),
                            "mem_max_mb": cfg["mem_max_mb"],
                        },
                    ))

        state["updated_at"] = now_ts
        self.log(
            f"[WORKER_HEALTH] log={state.get('last_log_size', 0)}B "
            f"free={state.get('last_free_mb', '-')}MB rss={state.get('last_rss_mb', '-')}MB "
            f"alerts={len(alerts)}"
        )
        return alerts, state

    def digest(self, config: Optional[Dict[str, Any]]) -> List[str]:
        cfg = load_module_config(self.module_config(config))
        return [
            "🩺 워커 건강 — "
            f"로그 기준 {cfg['log_max_bytes'] // 1024} KB · 백업 {cfg['log_keep_backups']}개 · "
            f"디스크 경고 < {cfg['disk_min_free_mb']} MB · 메모리 경고 > {cfg['mem_max_mb']} MB"
        ]

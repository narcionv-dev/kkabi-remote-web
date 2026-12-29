#!/usr/bin/env python3
"""modules/task_state.py — APK 자동화 작업 상태 저장소 (PR-1 스켈레톤 · 표준 라이브러리만).

설계 원문(S21-WORKER APK AUTOMATION) §16 · §38 · §39 대응:
- `lessons.jsonl`(오답노트)과 충돌하지 않는 별도 상태 파일 `state/task_state.json`.
- 상태는 `TASK_STATUSES` 만 허용하고 전이는 `ALLOWED_TRANSITIONS` 로 검증한다(fail-closed).
- 원자적 쓰기: 같은 폴더 `.tmp` → fsync → os.replace(mkstemp 기본 0600).
- 자유 텍스트(설명·메모)는 저장 전에 `SecretRedactor` 로 마스킹한다.
- 프로세스가 죽어도 다음 실행에서 이어갈 수 있도록 `pending()` · `get()` 로 재개 대상을 찾는다.
- PR-1 에서는 저장·전이·조회까지. worker.py · telegram_bot.py 연결은 후속 PR.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence

try:  # 패키지로 import 될 때와 최상위 모듈로 import 될 때 모두 지원
    from .formatting import make_redactor
except ImportError:  # pragma: no cover
    from modules.formatting import make_redactor

VERSION = "0.1.0"
STATE_RELATIVE_PATH = Path("state") / "task_state.json"
TASK_ID_PATTERN = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
MAX_NOTE_CHARS = 200
MAX_DESCRIPTION_CHARS = 500
MAX_HISTORY = 20

TASK_STATUSES: tuple = (
    "PLANNED", "CODING", "PATCHED", "VALIDATED", "PR_CREATED",
    "BUILDING", "TESTING", "SUCCESS", "FAILED", "RETRYING",
    "HUMAN_REVIEW", "CANCELLED",
)
TERMINAL_STATUSES = frozenset({"SUCCESS", "HUMAN_REVIEW", "CANCELLED"})
ALLOWED_TRANSITIONS: Dict[str, frozenset] = {
    "PLANNED": frozenset({"CODING", "FAILED", "CANCELLED"}),
    "CODING": frozenset({"PATCHED", "FAILED", "CANCELLED"}),
    "PATCHED": frozenset({"VALIDATED", "FAILED", "CANCELLED"}),
    "VALIDATED": frozenset({"PR_CREATED", "FAILED", "CANCELLED"}),
    "PR_CREATED": frozenset({"BUILDING", "FAILED", "CANCELLED"}),
    "BUILDING": frozenset({"TESTING", "SUCCESS", "FAILED", "CANCELLED"}),
    "TESTING": frozenset({"SUCCESS", "FAILED", "CANCELLED"}),
    "FAILED": frozenset({"RETRYING", "HUMAN_REVIEW", "CANCELLED"}),
    "RETRYING": frozenset({"CODING", "HUMAN_REVIEW", "CANCELLED"}),
    "SUCCESS": frozenset(),
    "HUMAN_REVIEW": frozenset(),
    "CANCELLED": frozenset(),
}
UPDATABLE_FIELDS = frozenset({"pr_number", "branch", "run_id", "retries", "error", "artifacts"})


class TaskStateError(Exception):
    """작업 상태 저장소 오류 — 비밀값을 메시지에 담지 않는다."""


def utc_stamp(ts: float) -> str:
    return datetime.fromtimestamp(float(ts), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def default_state() -> Dict[str, Any]:
    return {"version": 1, "tasks": {}}


def resume_action(task: Any) -> str:
    """재시작 후 이어갈 동작을 돌려준다(§39 crash recovery)."""
    if not isinstance(task, dict):
        return "none"
    status = task.get("status")
    if status in TERMINAL_STATUSES:
        return "none"
    if status in ("BUILDING", "TESTING"):
        run_id = task.get("run_id")
        if isinstance(run_id, int) and not isinstance(run_id, bool) and run_id > 0:
            return "poll"
        return "trigger"
    if status == "PR_CREATED":
        return "trigger"
    if status in ("PLANNED", "CODING", "PATCHED", "VALIDATED", "FAILED", "RETRYING"):
        return "code"
    return "none"


def validate_transition(current: Any, new: Any) -> str:
    """허용된 상태 전이인지 검증하고 new 를 돌려준다(실패 시 TaskStateError)."""
    if current not in TASK_STATUSES:
        raise TaskStateError(f"알 수 없는 현재 상태: {current}")
    if new not in TASK_STATUSES:
        raise TaskStateError(f"알 수 없는 다음 상태: {new}")
    if new in ALLOWED_TRANSITIONS[current]:
        return new
    raise TaskStateError(f"허용되지 않은 상태 전이: {current} -> {new}")


class TaskStateStore:
    """`state/task_state.json` 한 파일에 작업 여러 건을 보관하는 원자적 저장소."""

    def __init__(self, path: Any, *, redactor: Any = None,
                 now_fn: Optional[Callable[[], float]] = None,
                 env: Optional[Dict[str, Any]] = None) -> None:
        self.path = Path(path)
        self.redactor = redactor if redactor is not None else make_redactor(env)
        self.now_fn = now_fn or time.time

    def _now(self) -> float:
        return float(self.now_fn())

    def _clean(self, value: Any, limit: int) -> str:
        text = str(value if value is not None else "")
        return self.redactor.redact(text).replace("\n", " ")[:limit]

    # ------------------------------------------------------------------ 읽기/쓰기

    def load(self) -> Dict[str, Any]:
        """깨진 파일·없는 파일이어도 예외 없이 기본 구조를 돌려준다(복구 우선)."""
        try:
            raw = self.path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return default_state()
        try:
            data = json.loads(raw)
        except (ValueError, TypeError):
            return default_state()
        if not isinstance(data, dict) or not isinstance(data.get("tasks"), dict):
            return default_state()
        return data

    def _save(self, data: Dict[str, Any]) -> None:
        payload = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            prefix=self.path.name + ".", suffix=".tmp", dir=str(self.path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(payload)
                handle.flush()
                try:
                    os.fsync(handle.fileno())
                except OSError:
                    pass
            os.replace(tmp_name, self.path)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    # ------------------------------------------------------------------ 작업 API

    def create(self, task_id: Any, *, repo: Any, description: Any,
               files: Optional[Sequence[Any]] = None, risk: str = "low") -> Dict[str, Any]:
        if not isinstance(task_id, str) or not TASK_ID_PATTERN.match(task_id):
            raise TaskStateError("작업 id 형식 오류")
        data = self.load()
        if task_id in data["tasks"]:
            raise TaskStateError(f"이미 있는 작업 id: {task_id}")
        ts = utc_stamp(self._now())
        file_list = [self._clean(item, 200) for item in list(files or [])[:5]]
        task = {
            "id": task_id,
            "repo": self._clean(repo, 100),
            "description": self._clean(description, MAX_DESCRIPTION_CHARS),
            "status": "PLANNED",
            "files": file_list,
            "risk": self._clean(risk, 20) or "low",
            "pr_number": None,
            "branch": "",
            "run_id": None,
            "retries": 0,
            "error": "",
            "created_at": ts,
            "updated_at": ts,
            "history": [{"ts": ts, "from": None, "to": "PLANNED", "note": ""}],
        }
        data["tasks"][task_id] = task
        self._save(data)
        return task

    def get(self, task_id: Any) -> Optional[Dict[str, Any]]:
        task = self.load()["tasks"].get(str(task_id))
        return task if isinstance(task, dict) else None

    def transition(self, task_id: Any, new_status: str, *, note: Any = "") -> Dict[str, Any]:
        data = self.load()
        task = data["tasks"].get(str(task_id))
        if not isinstance(task, dict):
            raise TaskStateError(f"없는 작업: {task_id}")
        current = task.get("status")
        validate_transition(current, new_status)
        ts = utc_stamp(self._now())
        history = task.get("history") if isinstance(task.get("history"), list) else []
        history.append({"ts": ts, "from": current, "to": new_status,
                        "note": self._clean(note, MAX_NOTE_CHARS)})
        task["history"] = history[-MAX_HISTORY:]
        task["status"] = new_status
        task["updated_at"] = ts
        self._save(data)
        return task

    def update(self, task_id: Any, **fields: Any) -> Dict[str, Any]:
        extra = set(fields) - UPDATABLE_FIELDS
        if extra:
            raise TaskStateError(f"허용되지 않은 필드: {', '.join(sorted(extra))}")
        data = self.load()
        task = data["tasks"].get(str(task_id))
        if not isinstance(task, dict):
            raise TaskStateError(f"없는 작업: {task_id}")
        for key, value in fields.items():
            if isinstance(value, str):
                value = self._clean(value, MAX_DESCRIPTION_CHARS)
            task[key] = value
        task["updated_at"] = utc_stamp(self._now())
        self._save(data)
        return task

    def pending(self) -> List[Dict[str, Any]]:
        """종료 상태가 아닌 작업 — 재시작 후 이어갈 후보(§39 crash recovery)."""
        tasks = [t for t in self.load()["tasks"].values()
                 if isinstance(t, dict) and t.get("status") not in TERMINAL_STATUSES]
        return sorted(tasks, key=lambda t: str(t.get("updated_at") or ""), reverse=True)

    def recent(self, limit: int = 10) -> List[Dict[str, Any]]:
        tasks = [t for t in self.load()["tasks"].values() if isinstance(t, dict)]
        tasks.sort(key=lambda t: str(t.get("updated_at") or ""), reverse=True)
        return tasks[:max(0, int(limit))]

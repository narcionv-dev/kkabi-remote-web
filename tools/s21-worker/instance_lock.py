#!/usr/bin/env python3
"""instance_lock.py — s21-worker 단일 실행 락 (POSIX `fcntl.flock`, Termux 호환).

- `base_dir / "worker.lock"` 파일에 non-blocking 배타 락(`fcntl.flock(LOCK_EX | LOCK_NB)`)을
  잡는다. 이미 다른 프로세스가 락을 잡고 있으면 락을 잡은 PID 를 읽어 안내 로그만 남기고
  즉시 끝낸다 — 텔레그램 `getUpdates` 409(중복 응답)와 state.json 동시 쓰기를 영구 차단한다.
- 락을 잡은 프로세스는 자기 PID 를 `worker.lock` 에 써 둔다. 두 번째 프로세스는 그 PID 를 읽어
  `[WARN] another s21-worker instance is running (pid=...) — exiting` 로그만 남긴다.
- 락 FD 는 CLOEXEC(Python 3.4+ 기본 non-inheritable) 이라 `os.execv` 자기 재시작 때
  커널이 자동으로 닫아 락을 해제한다. `worker.restart_self()` 는 execv 직전에 명시적으로
  `release()` 하고, execv 실패(또는 테스트 fake 가 돌아온 경우)에는 다시 획득한다 —
  자기 자신과 데드락이 나지 않는다.
- `fcntl` 이 없는 환경(비 POSIX)에서는 PID 파일 기반의 graceful fallback 으로 동작한다
  (파일이 없거나 PID 가 살아 있지 않으면 획득, 살아 있으면 중복으로 판단).
- 표준 라이브러리만 사용 · 외부 네트워크 0회 · 비밀값 없음.
"""

from __future__ import annotations

import errno
import os
from pathlib import Path
from typing import Any, Callable, Optional

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX
    fcntl = None  # type: ignore[assignment]

LOCK_FILENAME = "worker.lock"
BUSY_LOG_TEMPLATE = "[WARN] another s21-worker instance is running (pid={pid}) — exiting"

_UNSET = object()


def lock_path_for(base_dir: Any) -> Path:
    """워커 `base_dir` 의 단일 실행 락 파일 경로 (`base_dir/worker.lock`)."""
    return Path(base_dir) / LOCK_FILENAME


def busy_message(pid: Any) -> str:
    """두 번째 인스턴스가 남기는 안내 로그 한 줄."""
    valid = isinstance(pid, int) and not isinstance(pid, bool) and pid > 0
    return BUSY_LOG_TEMPLATE.format(pid=str(pid) if valid else "?")


def read_lock_pid(path: Any) -> Optional[int]:
    """`worker.lock` 에 적힌 첫 번째 양의 정수 PID 를 돌려준다 (없으면 None)."""
    try:
        text = Path(path).read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return None
    for line in text.splitlines():
        parts = line.split()
        if not parts:
            continue
        token = parts[0]
        if token.isdigit():
            pid = int(token)
            if pid > 0:
                return pid
        return None
    return None


def _pid_alive(pid: int) -> bool:
    """PID 가 살아 있는지 best-effort 확인 (fallback 전용)."""
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    if pid == os.getpid():
        return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


class InstanceLock:
    """`base_dir/worker.lock` 에 배타 락을 잡는 핸들 (context manager 지원)."""

    def __init__(self, path: Any, *, log: Optional[Callable[[str], None]] = None,
                 fcntl_mod: Any = _UNSET) -> None:
        self.path = Path(path)
        self._log = log
        self._fcntl = fcntl if fcntl_mod is _UNSET else fcntl_mod
        self.acquired = False
        self.fallback = False
        self.owner_pid: Optional[int] = None
        self.fd: Optional[int] = None

    def _log_msg(self, message: str) -> None:
        if callable(self._log):
            self._log(message)

    # ------------------------------------------------------------------ 획득

    def acquire(self) -> bool:
        """non-blocking 으로 락을 잡는다. 성공하면 True, 다른 인스턴스가 잡고 있으면 False."""
        if self.acquired:
            return True
        self.owner_pid = None
        if self._fcntl is None:
            return self._acquire_fallback()
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
        flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_CLOEXEC", 0)
        try:
            fd = os.open(str(self.path), flags, 0o644)
        except OSError as exc:
            # 락 파일을 열 수 없으면 워커를 막지 않는다(graceful fallback).
            self._log_msg(
                f"[WARN] instance_lock: cannot open {self.path.name} "
                f"({type(exc).__name__}) — lock skipped")
            self.fallback = True
            self.acquired = True
            self.owner_pid = os.getpid()
            return True
        try:
            # os.execv 때 커널이 FD 를 닫아 락이 해제되도록 명시적으로 비상속 표시(방어적).
            os.set_inheritable(fd, False)
        except (AttributeError, OSError):
            pass
        try:
            self._fcntl.flock(fd, self._fcntl.LOCK_EX | self._fcntl.LOCK_NB)
        except OSError as exc:
            os.close(fd)
            busy_errnos = {errno.EACCES, errno.EAGAIN, getattr(errno, "EWOULDBLOCK", errno.EAGAIN)}
            if isinstance(exc, BlockingIOError) or exc.errno in busy_errnos:
                self.acquired = False
                self.owner_pid = read_lock_pid(self.path)
                return False
            # 예상 밖 flock 오류 — 워커를 막지 않고 PID 파일 fallback 으로 진행.
            self._log_msg(
                f"[WARN] instance_lock: flock failed ({type(exc).__name__}) — pid-file fallback")
            return self._acquire_fallback()
        try:
            self._write_pid(fd)
        except OSError:
            pass
        self.fd = fd
        self.acquired = True
        self.owner_pid = os.getpid()
        return True

    def _write_pid(self, fd: int) -> None:
        os.lseek(fd, 0, os.SEEK_SET)
        os.ftruncate(fd, 0)
        os.write(fd, f"{os.getpid()}\n".encode("ascii"))

    def _acquire_fallback(self) -> bool:
        """fcntl 이 없거나 flock 이 실패했을 때 PID 파일 기반으로 중복을 막는다."""
        self.fallback = True
        existing = read_lock_pid(self.path)
        if existing is not None and _pid_alive(existing):
            self.acquired = False
            self.owner_pid = existing
            return False
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(f"{os.getpid()}\n", encoding="ascii")
        except OSError:
            pass
        self.fd = None
        self.acquired = True
        self.owner_pid = os.getpid()
        return True

    # ------------------------------------------------------------------ 해제

    def release(self) -> None:
        """락 FD 를 닫고 해제한다 (재시작 직전·정상 종료 시)."""
        fd = self.fd
        was_acquired = self.acquired
        self.fd = None
        self.acquired = False
        if fd is not None:
            fcntl_mod = self._fcntl
            try:
                os.ftruncate(fd, 0)
            except OSError:
                pass
            if fcntl_mod is not None:
                try:
                    fcntl_mod.flock(fd, fcntl_mod.LOCK_UN)
                except OSError:
                    pass
            try:
                os.close(fd)
            except OSError:
                pass
        elif was_acquired and self.fallback:
            try:
                if read_lock_pid(self.path) == os.getpid():
                    self.path.write_text("", encoding="ascii")
            except OSError:
                pass
        self.owner_pid = None

    # ------------------------------------------------------------------ context manager

    def __enter__(self) -> "InstanceLock":
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.release()

#!/usr/bin/env python3
"""run_watchdog.py — s21-worker watchdog (Termux, 표준 라이브러리만).

worker 프로세스가 끝나면 `restart_delay`(기본 5초) 기다렸다가 다시 띄운다.
짧게 끝나는 실패가 연속 `max_consecutive_restarts`(기본 3회)에 도달하면
무한 재시작을 멈추고 텔레그램으로 알린다:

    ⚠️ S21 Worker stopped repeatedly.
    Manual check required.

사용:
  python3 run_watchdog.py                    # worker.py 상시 감시 (foreground)
  python3 run_watchdog.py --restart-delay 5 --max-restarts 3
  python3 run_watchdog.py --command "python3 worker.py --config config.json"
  python3 run_watchdog.py --once             # 1회만 띄우고 종료(테스트/수동)
  python3 run_watchdog.py --version
"""

from __future__ import annotations

import argparse
import shlex
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence

VERSION = "1.0.0"

DEFAULT_RESTART_DELAY_SECONDS = 5.0
DEFAULT_MAX_CONSECUTIVE_RESTARTS = 3
DEFAULT_STABLE_SECONDS = 60.0
STOPPED_ALERT_TEXT = "⚠️ S21 Worker stopped repeatedly.\nManual check required."

BASE_DIR = Path(__file__).resolve().parent


def default_command() -> List[str]:
    return [sys.executable or "python3", str(BASE_DIR / "worker.py")]


def telegram_notifier(base_dir: Optional[Path] = None) -> Optional[Callable[[str], bool]]:
    """`.env` 의 TELEGRAM_BOT_TOKEN · TELEGRAM_CHAT_ID 로 알림을 보내는 함수 (미설정이면 None)."""
    try:
        from storage import parse_env_file
        from telegram_bot import TelegramCommandBot
    except Exception:
        return None
    env_path = (base_dir or BASE_DIR) / ".env"
    try:
        env = parse_env_file(env_path)
    except Exception:
        return None
    token = str(env.get("TELEGRAM_BOT_TOKEN") or "").strip()
    chat_id = str(env.get("TELEGRAM_CHAT_ID") or "").strip()
    if not token or not chat_id:
        return None
    bot = TelegramCommandBot(token, chat_id)

    def notify(text: str) -> bool:
        try:
            return bool(bot.send_message(text))
        except Exception:
            return False

    return notify


class Watchdog:
    """worker 프로세스 재시작 감독기 — spawn/sleep/notify 를 주입해 단위 테스트한다."""

    def __init__(self, command: Optional[Sequence[str]] = None, *,
                 restart_delay: float = DEFAULT_RESTART_DELAY_SECONDS,
                 max_consecutive_restarts: int = DEFAULT_MAX_CONSECUTIVE_RESTARTS,
                 stable_seconds: float = DEFAULT_STABLE_SECONDS,
                 spawn_fn: Optional[Callable[[List[str]], int]] = None,
                 sleep_fn: Optional[Callable[[float], None]] = None,
                 now_fn: Optional[Callable[[], float]] = None,
                 notify_fn: Optional[Callable[[str], Any]] = None,
                 log_fn: Optional[Callable[[str], None]] = None) -> None:
        self.command = list(command) if command else default_command()
        self.restart_delay = max(0.0, float(restart_delay))
        self.max_consecutive_restarts = max(1, int(max_consecutive_restarts))
        self.stable_seconds = max(0.0, float(stable_seconds))
        self._spawn_fn = spawn_fn or self._default_spawn
        self._sleep_fn = sleep_fn or time.sleep
        self._now_fn = now_fn or time.time
        self._notify_fn = notify_fn
        self._log_fn = log_fn or (lambda msg: print(msg, flush=True))
        self.consecutive_failures = 0
        self.starts = 0
        self.notified = False
        self.stopped = False

    def _default_spawn(self, command: List[str]) -> int:
        try:
            proc = subprocess.Popen(command, cwd=str(BASE_DIR))
        except OSError as exc:
            self._log_fn(f"[watchdog] spawn failed: {type(exc).__name__}")
            return 127
        try:
            return int(proc.wait())
        except KeyboardInterrupt:
            try:
                proc.terminate()
                proc.wait(timeout=10)
            except Exception:
                pass
            return 130

    def notify(self, text: str = STOPPED_ALERT_TEXT) -> bool:
        if self._notify_fn is None:
            return False
        try:
            return bool(self._notify_fn(text))
        except Exception:
            return False

    def _is_stable(self, started_at: float, exit_code: int) -> bool:
        uptime = self._now_fn() - started_at
        if exit_code == 75:
            return False  # 자동 업데이트 적용 → 재시작 필요(정상이지만 곧바로 다시 뜬다)
        return uptime >= self.stable_seconds and exit_code in (0, 1, 2)

    def run_once(self) -> int:
        """worker 를 한 번 띄우고 리턴코드를 돌려준다."""
        self.starts += 1
        started_at = self._now_fn()
        exit_code = int(self._spawn_fn(list(self.command)))
        stable = self._is_stable(started_at, exit_code)
        if stable:
            self.consecutive_failures = 0
            self._log_fn(f"[watchdog] worker exited code={exit_code} (stable) — restarting")
        else:
            self.consecutive_failures += 1
            self._log_fn(f"[watchdog] worker exited code={exit_code} "
                         f"(consecutive_failures={self.consecutive_failures}"
                         f"/{self.max_consecutive_restarts})")
        return exit_code

    def run_loop(self, *, max_starts: Optional[int] = None) -> Dict[str, Any]:
        """종료 → restart_delay 대기 → 재시작 반복. 연속 실패 상한이면 중지 + 알림."""
        while True:
            self.run_once()
            if self.consecutive_failures >= self.max_consecutive_restarts:
                self.stopped = True
                self.notified = self.notify(STOPPED_ALERT_TEXT)
                self._log_fn(f"[watchdog] stopped after {self.consecutive_failures} "
                             f"consecutive failures — manual check required")
                break
            if max_starts is not None and self.starts >= max_starts:
                break
            self._log_fn(f"[watchdog] restart in {self.restart_delay:g}s")
            self._sleep_fn(self.restart_delay)
        return {"starts": self.starts, "consecutive_failures": self.consecutive_failures,
                "stopped": self.stopped, "notified": self.notified}


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="run_watchdog.py",
        description="s21-worker watchdog — worker 종료 시 5초 뒤 재시작, 3회 연속 실패 시 중지·텔레그램 알림",
    )
    parser.add_argument("--command", default=None,
                        help="worker 실행 명령 (기본: python3 worker.py)")
    parser.add_argument("--restart-delay", type=float, default=DEFAULT_RESTART_DELAY_SECONDS,
                        help="재시작 전 대기 초 (기본 5)")
    parser.add_argument("--max-restarts", type=int, default=DEFAULT_MAX_CONSECUTIVE_RESTARTS,
                        help="연속 실패 허용 횟수 (기본 3) — 도달 시 중지 + 알림")
    parser.add_argument("--stable-seconds", type=float, default=DEFAULT_STABLE_SECONDS,
                        help="이 시간 이상 살아 있었으면 연속 실패 카운트 초기화 (기본 60)")
    parser.add_argument("--once", action="store_true", help="worker 를 1회만 띄우고 종료")
    parser.add_argument("--version", action="store_true", help="버전 출력")
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    args = build_arg_parser().parse_args(argv)
    if args.version:
        print(f"s21-worker watchdog {VERSION}")
        return 0
    command = shlex.split(args.command) if args.command else default_command()
    if args.once:
        wd = Watchdog(command, restart_delay=args.restart_delay,
                      max_consecutive_restarts=args.max_restarts,
                      stable_seconds=args.stable_seconds)
        return wd.run_once()
    watchdog = Watchdog(
        command, restart_delay=args.restart_delay,
        max_consecutive_restarts=args.max_restarts,
        stable_seconds=args.stable_seconds,
        notify_fn=telegram_notifier(),
    )
    result = watchdog.run_loop()
    return 1 if result.get("stopped") else 0


if __name__ == "__main__":
    sys.exit(main())

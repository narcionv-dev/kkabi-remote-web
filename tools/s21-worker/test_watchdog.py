"""Worker Watchdog 테스트 — 종료 후 5초 대기 재시작 · 연속 실패 3회 중지 + Telegram 알림."""

from __future__ import annotations

import unittest

import run_watchdog
from run_watchdog import (
    DEFAULT_MAX_CONSECUTIVE_RESTARTS, DEFAULT_RESTART_DELAY_SECONDS, STOPPED_ALERT_TEXT, Watchdog,
)

STOPPED_TEXT = "⚠️ S21 Worker stopped repeatedly.\nManual check required."


class WatchdogTests(unittest.TestCase):
    def make(self, script, **kwargs):
        """script: spawn 이 호출될 때마다 (exit_code, uptime_seconds) 를 돌려주는 리스트."""
        self.clock = {"t": 0.0}
        self.sleeps = []
        self.notifications = []
        self.logs = []
        self.spawn_count = {"n": 0}
        queue = list(script)

        def spawn(command):
            self.spawn_count["n"] += 1
            code, uptime = queue.pop(0) if queue else (1, 0.0)
            self.clock["t"] += uptime
            return code

        def sleep(seconds):
            self.sleeps.append(seconds)
            self.clock["t"] += seconds

        def notify(text):
            self.notifications.append(text)
            return True

        notify_fn = kwargs.pop("notify_fn", notify)
        return Watchdog(["python3", "worker.py"], spawn_fn=spawn, sleep_fn=sleep,
                        now_fn=lambda: self.clock["t"], notify_fn=notify_fn,
                        log_fn=self.logs.append, **kwargs)

    def test_defaults(self):
        self.assertEqual(DEFAULT_RESTART_DELAY_SECONDS, 5.0)
        self.assertEqual(DEFAULT_MAX_CONSECUTIVE_RESTARTS, 3)
        self.assertEqual(STOPPED_ALERT_TEXT, STOPPED_TEXT)
        wd = Watchdog()
        self.assertEqual(wd.restart_delay, 5.0)
        self.assertEqual(wd.max_consecutive_restarts, 3)

    def test_three_consecutive_failures_stop_and_notify(self):
        wd = self.make([(1, 0.0), (1, 0.0), (1, 0.0)])
        result = wd.run_loop()
        self.assertEqual(result["starts"], 3)
        self.assertTrue(result["stopped"])
        self.assertTrue(result["notified"])
        self.assertEqual(self.notifications, [STOPPED_TEXT])
        # 실패 1→2, 2→3 사이에만 5초 대기 (3회째에는 중지라서 대기 없음)
        self.assertEqual(self.sleeps, [5.0, 5.0])
        self.assertEqual(result["consecutive_failures"], 3)

    def test_successful_long_run_resets_consecutive_count(self):
        # 1회차: 120초 살다 종료 → stable → 카운트 초기화
        # 2~4회: 빠른 실패 3연속 → 중지
        wd = self.make([(0, 120.0), (1, 0.0), (1, 0.0), (1, 0.0)])
        result = wd.run_loop(max_starts=10)
        self.assertTrue(result["stopped"])
        self.assertEqual(result["starts"], 4)
        self.assertTrue(wd.notified)

    def test_worker_restarts_forever_when_stable(self):
        wd = self.make([(75, 1.0), (0, 120.0), (0, 120.0), (0, 120.0)])
        result = wd.run_loop(max_starts=4)
        self.assertFalse(result["stopped"])
        self.assertEqual(result["starts"], 4)
        self.assertEqual(self.notifications, [])
        self.assertEqual(self.sleeps, [5.0, 5.0, 5.0])

    def test_exit_75_counts_as_quick_restart(self):
        wd = self.make([(75, 1.0), (75, 1.0), (75, 1.0)])
        result = wd.run_loop()
        self.assertTrue(result["stopped"])

    def test_notify_failure_does_not_crash(self):
        self.clock = {"t": 0.0}
        queue = [(1, 0.0), (1, 0.0), (1, 0.0)]

        def spawn(command):
            self.clock["t"] += queue.pop(0)[1]
            return 1

        def notify(text):
            raise RuntimeError("telegram down")

        wd = Watchdog(["python3", "worker.py"], spawn_fn=spawn,
                      sleep_fn=lambda s: None, now_fn=lambda: self.clock["t"],
                      notify_fn=notify, log_fn=lambda m: None)
        result = wd.run_loop()
        self.assertTrue(result["stopped"])
        self.assertFalse(result["notified"])

    def test_notify_disabled_without_telegram_config(self):
        wd = self.make([(1, 0.0), (1, 0.0), (1, 0.0)], notify_fn=None)
        result = wd.run_loop()
        self.assertTrue(result["stopped"])
        self.assertFalse(result["notified"])

    def test_custom_delay_and_max_restarts(self):
        wd = self.make([(1, 0.0), (1, 0.0)], restart_delay=2.0, max_consecutive_restarts=2)
        result = wd.run_loop()
        self.assertTrue(result["stopped"])
        self.assertEqual(self.sleeps, [2.0])
        self.assertEqual(result["starts"], 2)

    def test_cli_version(self):
        import contextlib
        import io
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = run_watchdog.main(["--version"])
        self.assertEqual(code, 0)
        self.assertIn("s21-worker watchdog", out.getvalue())


if __name__ == "__main__":
    unittest.main()

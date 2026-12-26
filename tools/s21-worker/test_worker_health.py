"""instance_lock.py(단일 실행 락) + modules/worker_health.py(로그 회전·건강 경고) 테스트.

- flock 단일 실행 락: 획득/중복 차단(같은 프로세스 · 다른 프로세스 서브프로세스)/
  해제 후 재획득/CLOEXEC 비상속/fcntl 없는 환경 PID 파일 fallback/오래된 PID 덮어쓰기.
- worker.py main(): 두 번째 인스턴스는 `[WARN] another s21-worker instance is running
  (pid=...) — exiting` 로그만 남기고 즉시 exit 0(state.json 미변경 · 텔레그램 0회),
  `--status` 는 락 없이 비차단, `--once` 종료 후 락 해제,
  `os.execv` 자기 재시작 직전 락 해제 → 새 프로세스 재획득 가능(자기 데드락 없음) + 실패 시 재획득.
- worker_health 모듈: 크기 미만/같으면 미회전 · 초과 시 copytruncate 회전(열린 append 핸들 호환) +
  백업 <= log_keep_backups 유지 · 디스크 부족/메모리 RSS 초과 경고 + 6시간 쿨다운 중복 억제 ·
  외부 네트워크 0회 · 비밀값 비노출.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import fakes
import instance_lock
import worker as worker_mod
from instance_lock import InstanceLock, busy_message, lock_path_for
from modules import worker_health as wh
from worker import EXIT_OK, EXIT_RESTART_REQUIRED, Worker

BASE_DIR = Path(__file__).resolve().parent
NOW = 1_800_000_000.0
TELEGRAM_TOKEN = "123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi"

MINIMAL_MODULES = ("github_watcher", "ddalkak_watcher", "notion_watcher", "site_health",
                   "web_qa", "junior_news", "gitbap_digest", "rate_watch", "mark_watch")


def write_minimal_config(base: Path, worker_health=None):
    """모든 모듈을 끈 최소 config.json + 빈 .env(0600) 를 만든다."""
    modules = {name: {"enabled": False} for name in MINIMAL_MODULES}
    modules["worker_health"] = dict(worker_health) if isinstance(worker_health, dict) \
        else {"enabled": False}
    cfg = {
        "modules": modules,
        "commands": {"enabled": False},
        "telegram_commands": {"enabled": False},
        "auto_update": {"enabled": False},
        "remote_config": {"enabled": False},
    }
    config_path = base / "config.json"
    config_path.write_text(json.dumps(cfg), encoding="utf-8")
    env_path = base / ".env"
    env_path.write_text("", encoding="utf-8")
    os.chmod(env_path, 0o600)
    return config_path, env_path


def network_forbidden_transport(testcase):
    def handler(*_args):
        testcase.fail("network call is forbidden")
    return fakes.FakeTransport(handler)


class DiskUsage:
    def __init__(self, free_bytes: int):
        self.total = 16 * 1024 ** 3
        self.free = int(free_bytes)
        self.used = self.total - self.free


# --------------------------------------------------------------------------- 락

class InstanceLockTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.path = lock_path_for(self.base)
        self.logs = []

    def _lock(self) -> InstanceLock:
        lock = InstanceLock(self.path, log=self.logs.append)
        self.addCleanup(lock.release)
        return lock

    def test_acquire_writes_pid_and_blocks_second_instance(self):
        first = self._lock()
        self.assertTrue(first.acquire())
        self.assertTrue(first.acquired)
        self.assertEqual(first.owner_pid, os.getpid())
        self.assertEqual(instance_lock.read_lock_pid(self.path), os.getpid())
        self.assertEqual(self.path.read_text(encoding="utf-8").strip(), str(os.getpid()))

        second = self._lock()
        self.assertFalse(second.acquire())
        self.assertFalse(second.acquired)
        self.assertEqual(second.owner_pid, os.getpid())

    def test_release_allows_reacquire(self):
        first = self._lock()
        self.assertTrue(first.acquire())
        first.release()
        self.assertFalse(first.acquired)
        self.assertEqual(self.path.read_text(encoding="utf-8"), "")
        second = self._lock()
        self.assertTrue(second.acquire())
        self.assertEqual(second.owner_pid, os.getpid())

    def test_busy_message_has_required_format(self):
        self.assertEqual(
            busy_message(4321),
            "[WARN] another s21-worker instance is running (pid=4321) — exiting")
        self.assertEqual(
            busy_message(None),
            "[WARN] another s21-worker instance is running (pid=?) — exiting")

    def test_second_process_rejected_then_allowed_after_release(self):
        first = self._lock()
        self.assertTrue(first.acquire())
        script = (
            "import sys\n"
            "import instance_lock\n"
            "lock = instance_lock.InstanceLock(instance_lock.lock_path_for(sys.argv[1]))\n"
            "ok = lock.acquire()\n"
            "print('ACQUIRED' if ok else 'BUSY:' + str(lock.owner_pid))\n"
            "lock.release()\n"
        )
        proc = subprocess.run([sys.executable, "-c", script, str(self.base)],
                              cwd=str(BASE_DIR), capture_output=True, text=True, timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), f"BUSY:{os.getpid()}")

        first.release()
        proc2 = subprocess.run([sys.executable, "-c", script, str(self.base)],
                               cwd=str(BASE_DIR), capture_output=True, text=True, timeout=30)
        self.assertEqual(proc2.returncode, 0, proc2.stderr)
        self.assertEqual(proc2.stdout.strip(), "ACQUIRED")

    def test_lock_fd_is_not_inheritable(self):
        first = self._lock()
        self.assertTrue(first.acquire())
        if first.fd is None:
            self.skipTest("fcntl unavailable")
        self.assertFalse(os.get_inheritable(first.fd))

    def test_fallback_when_fcntl_missing_uses_pid_file(self):
        with mock.patch.object(instance_lock, "fcntl", None):
            first = self._lock()
            self.assertTrue(first.acquire())
            self.assertTrue(first.fallback)
            self.assertIsNone(first.fd)
            second = self._lock()
            self.assertFalse(second.acquire())
            self.assertEqual(second.owner_pid, os.getpid())
            first.release()
            self.assertEqual(self.path.read_text(encoding="utf-8").strip(), "")
            third = self._lock()
            self.assertTrue(third.acquire())
            self.assertTrue(third.fallback)

    def test_stale_pid_file_is_overwritten(self):
        self.path.write_text("999999\n", encoding="utf-8")
        lock = self._lock()
        self.assertTrue(lock.acquire())
        self.assertEqual(instance_lock.read_lock_pid(self.path), os.getpid())

    def test_read_lock_pid_variants(self):
        self.assertIsNone(instance_lock.read_lock_pid(self.base / "missing.lock"))
        self.path.write_text("이상한 값\n", encoding="utf-8")
        self.assertIsNone(instance_lock.read_lock_pid(self.path))
        self.path.write_text("  12345 extra\n", encoding="utf-8")
        self.assertEqual(instance_lock.read_lock_pid(self.path), 12345)


class WorkerMainLockTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.config_path, self.env_path = write_minimal_config(self.base)
        self.state_path = self.base / "state.json"
        patcher = mock.patch.object(worker_mod, "__file__", str(self.base / "worker.py"))
        patcher.start()
        self.addCleanup(patcher.stop)

    def _argv(self, *extra):
        return ["--config", str(self.config_path), "--env", str(self.env_path),
                "--state", str(self.state_path), *extra]

    def test_second_instance_exits_zero_without_touching_state(self):
        holder = InstanceLock(lock_path_for(self.base))
        self.assertTrue(holder.acquire())
        self.addCleanup(holder.release)
        self.state_path.write_text('{"version": 2, "marker": "keep"}', encoding="utf-8")
        before = self.state_path.read_bytes()

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = worker_mod.main(self._argv("--once"))
        self.assertEqual(rc, EXIT_OK)
        out = buf.getvalue()
        self.assertIn(
            f"[WARN] another s21-worker instance is running (pid={os.getpid()}) — exiting", out)
        self.assertEqual(self.state_path.read_bytes(), before)
        self.assertEqual(lock_path_for(self.base).read_text(encoding="utf-8").strip(),
                         str(os.getpid()))

    def test_once_acquires_and_releases_lock(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = worker_mod.main(self._argv("--once"))
        self.assertEqual(rc, EXIT_OK, buf.getvalue())
        self.assertNotIn("another s21-worker", buf.getvalue())
        self.assertTrue(self.state_path.exists())
        self.assertTrue(lock_path_for(self.base).exists())
        again = InstanceLock(lock_path_for(self.base))
        self.assertTrue(again.acquire())
        again.release()

    def test_status_is_non_blocking_without_lock(self):
        holder = InstanceLock(lock_path_for(self.base))
        self.assertTrue(holder.acquire())
        self.addCleanup(holder.release)
        pid_before = lock_path_for(self.base).read_text(encoding="utf-8")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = worker_mod.main(self._argv("--status"))
        self.assertEqual(rc, EXIT_OK)
        text = buf.getvalue()
        self.assertIn("s21-worker v", text)
        self.assertIn("worker_health: 비활성", text)
        self.assertNotIn("another s21-worker", text)
        self.assertEqual(lock_path_for(self.base).read_text(encoding="utf-8"), pid_before)
        self.assertFalse(self.state_path.exists())

    def test_status_does_not_create_lock_file(self):
        self.assertFalse(lock_path_for(self.base).exists())
        with contextlib.redirect_stdout(io.StringIO()):
            rc = worker_mod.main(self._argv("--status"))
        self.assertEqual(rc, EXIT_OK)
        self.assertFalse(lock_path_for(self.base).exists())


class RestartLockTests(unittest.TestCase):
    """os.execv 자기 재시작 — 락 FD 를 먼저 닫아 새 프로세스가 재획득(자기 데드락 없음)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.config_path, self.env_path = write_minimal_config(self.base)
        self.config = worker_mod.load_worker_config(self.config_path)
        self.state_path = self.base / "state.json"
        self.logs = []
        self.lock = InstanceLock(lock_path_for(self.base))
        self.assertTrue(self.lock.acquire())
        self.addCleanup(self.lock.release)
        self.worker = Worker(
            self.config, {}, self.base, state_path=self.state_path, env_path=self.env_path,
            commands_path=self.base / "commands.json",
            transport=network_forbidden_transport(self), now_fn=lambda: NOW,
            log=self.logs.append, dry_run=True, instance_lock=self.lock,
        )

    def test_restart_self_releases_lock_before_execv_then_reacquires(self):
        seen = {}

        def fake_execv(executable, argv):
            seen["argv"] = list(argv)
            seen["lock_acquired_during_execv"] = self.lock.acquired
            other = InstanceLock(lock_path_for(self.base))
            seen["other_acquired"] = other.acquire()
            if seen["other_acquired"]:
                other.release()

        self.worker.execv_fn = fake_execv
        rc = self.worker.restart_self()
        self.assertEqual(rc, EXIT_OK)
        self.assertFalse(seen["lock_acquired_during_execv"])
        self.assertTrue(seen["other_acquired"])   # 새 프로세스가 바로 재획득 가능
        self.assertTrue(self.lock.acquired)       # fake execv 가 돌아온 뒤 재획득

    def test_restart_self_execv_failure_reacquires_lock(self):
        def failing_execv(executable, argv):
            raise OSError("execv failed")

        self.worker.execv_fn = failing_execv
        rc = self.worker.restart_self()
        self.assertEqual(rc, EXIT_RESTART_REQUIRED)
        self.assertTrue(self.lock.acquired)
        self.assertTrue(any("self-update restart failed: OSError" in line for line in self.logs))
        other = InstanceLock(lock_path_for(self.base))
        self.assertFalse(other.acquire())


# --------------------------------------------------------------------------- worker_health

class WorkerHealthBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.clock = {"t": NOW}
        self.logs = []
        self.world = {"free_mb": 10_000.0, "rss_mb": 10.0, "disk_error": None}

    def disk_usage(self, _path):
        if self.world["disk_error"] is not None:
            raise OSError(self.world["disk_error"])
        return DiskUsage(self.world["free_mb"] * 1024 * 1024)

    def rss(self):
        return self.world["rss_mb"]

    def module(self) -> wh.WorkerHealthModule:
        return wh.WorkerHealthModule(
            {"TELEGRAM_BOT_TOKEN": TELEGRAM_TOKEN},
            base_dir=self.base,
            now_fn=lambda: self.clock["t"],
            log=self.logs.append,
            disk_usage_fn=self.disk_usage,
            rss_fn=self.rss,
            transport=network_forbidden_transport(self),
        )


class WorkerHealthConfigTests(WorkerHealthBase):
    def test_default_config_values(self):
        cfg = wh.load_module_config({})
        self.assertIs(cfg["enabled"], False)
        self.assertEqual(cfg["interval_seconds"], 3600)
        self.assertEqual(cfg["log_max_bytes"], 5242880)
        self.assertEqual(cfg["log_keep_backups"], 3)
        self.assertEqual(cfg["disk_min_free_mb"], 500)
        self.assertEqual(cfg["mem_max_mb"], 200)
        self.assertEqual(cfg["cooldown_seconds"], 21600)

    def test_invalid_config_rejected(self):
        for bad in ({"log_max_bytes": "5mb"}, {"log_max_bytes": 0},
                    {"log_keep_backups": -1}, {"log_keep_backups": 51},
                    {"disk_min_free_mb": True}, {"mem_max_mb": 0},
                    {"interval_seconds": 5}, {"cooldown_seconds": "6h"}):
            with self.assertRaises(wh.ModuleConfigError):
                wh.load_module_config(bad)

    def test_config_example_block_matches_defaults(self):
        raw = json.loads((BASE_DIR / "config.example.json").read_text(encoding="utf-8"))
        block = raw["modules"]["worker_health"]
        self.assertIs(block["enabled"], False)
        self.assertEqual(block["interval_seconds"], 3600)
        self.assertEqual(block["log_max_bytes"], 5242880)
        self.assertEqual(block["log_keep_backups"], 3)
        self.assertEqual(block["disk_min_free_mb"], 500)
        self.assertEqual(block["mem_max_mb"], 200)
        self.assertEqual(block["cooldown_seconds"], 21600)

    def test_module_defaults_disabled(self):
        module = self.module()
        self.assertIs(module.enabled({}, {}), False)
        self.assertIs(module.enabled({"enabled": True}, {}), True)


class WorkerHealthRotationTests(WorkerHealthBase):
    def test_log_at_or_below_threshold_is_not_rotated(self):
        log = self.base / "worker.log"
        content = b"x" * 100
        log.write_bytes(content)
        alerts, state = self.module().check({"log_max_bytes": 100}, {})
        self.assertEqual(alerts, [])
        self.assertEqual(log.read_bytes(), content)
        self.assertFalse((self.base / "worker.log.1").exists())
        self.assertEqual(state["last_log_size"], 100)
        self.assertNotIn("last_rotation_at", state)
        self.assertEqual(state.get("rotation_count", 0), 0)

    def test_over_threshold_rotates_copytruncate_with_backup_limit(self):
        log = self.base / "worker.log"
        module = self.module()
        cfg = {"log_max_bytes": 100, "log_keep_backups": 3}
        state = {}
        contents = []
        for round_no in range(1, 6):
            content = f"round-{round_no}-".encode() + b"z" * 120
            contents.append(content)
            log.write_bytes(content)
            alerts, state = module.check(cfg, state)
            self.assertEqual(alerts, [])
            self.assertEqual(log.stat().st_size, 0)
            self.assertEqual((self.base / "worker.log.1").read_bytes(), content)
        self.assertEqual((self.base / "worker.log.2").read_bytes(), contents[-2])
        self.assertEqual((self.base / "worker.log.3").read_bytes(), contents[-3])
        self.assertFalse((self.base / "worker.log.4").exists())
        backups = sorted(p.name for p in self.base.glob("worker.log.*"))
        self.assertEqual(backups, ["worker.log.1", "worker.log.2", "worker.log.3"])
        self.assertEqual(state["rotation_count"], 5)
        self.assertEqual(state["last_rotation_bytes"], len(contents[-1]))
        self.assertEqual(state["last_log_size"], 0)
        self.assertEqual(state["last_rotation_at"], int(NOW))

    def test_keep_backups_zero_only_truncates(self):
        log = self.base / "worker.log"
        log.write_bytes(b"a" * 200)
        alerts, state = self.module().check({"log_max_bytes": 100, "log_keep_backups": 0}, {})
        self.assertEqual(alerts, [])
        self.assertEqual(log.stat().st_size, 0)
        self.assertFalse((self.base / "worker.log.1").exists())
        self.assertEqual(state["rotation_count"], 1)

    def test_rotation_removes_backups_above_limit(self):
        log = self.base / "worker.log"
        (self.base / "worker.log.5").write_bytes(b"old")
        log.write_bytes(b"b" * 200)
        self.module().check({"log_max_bytes": 100, "log_keep_backups": 2}, {})
        self.assertFalse((self.base / "worker.log.5").exists())
        self.assertFalse((self.base / "worker.log.3").exists())
        self.assertEqual((self.base / "worker.log.1").read_bytes(), b"b" * 200)

    def test_open_append_handle_stays_compatible(self):
        # `nohup python3 worker.py >> worker.log` 처럼 열려 있는 append 핸들과 호환(copytruncate)
        log = self.base / "worker.log"
        handle = open(log, "ab")
        self.addCleanup(handle.close)
        handle.write(b"old-log-" * 20)
        handle.flush()
        alerts, _state = self.module().check({"log_max_bytes": 20, "log_keep_backups": 2}, {})
        self.assertEqual(alerts, [])
        self.assertEqual((self.base / "worker.log.1").read_bytes(), b"old-log-" * 20)
        handle.write(b"NEW-LINE\n")
        handle.flush()
        self.assertEqual(log.read_bytes(), b"NEW-LINE\n")

    def test_missing_log_file_is_noop(self):
        alerts, state = self.module().check({}, {})
        self.assertEqual(alerts, [])
        self.assertFalse((self.base / "worker.log").exists())
        self.assertEqual(state["last_log_size"], 0)
        self.assertNotIn("rotation_count", state)


class WorkerHealthAlertTests(WorkerHealthBase):
    def test_disk_low_alert_and_six_hour_cooldown(self):
        self.world["free_mb"] = 120.0
        module = self.module()
        cfg = {"disk_min_free_mb": 500}
        alerts, state = module.check(cfg, {})
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0].module, "worker_health")
        self.assertTrue(alerts[0].key.startswith("worker_health:disk_low:"))
        self.assertIn("120 MB", alerts[0].text)
        self.assertIn("500 MB", alerts[0].text)
        first_key = alerts[0].key
        self.assertEqual(state["last_disk_alert_at"], int(NOW))

        self.clock["t"] += 3600  # 쿨다운(6시간) 안에는 중복 경고 없음
        alerts, state = module.check(cfg, state)
        self.assertEqual(alerts, [])
        self.assertEqual(state["last_disk_alert_at"], int(NOW))

        self.clock["t"] = NOW + 21600  # 6시간 지나면 다시 경고 (새 bucket key)
        alerts, state = module.check(cfg, state)
        self.assertEqual(len(alerts), 1)
        self.assertNotEqual(alerts[0].key, first_key)

    def test_disk_ok_no_alert(self):
        self.world["free_mb"] = 500.0  # 같은 값은 부족(<)이 아니다
        alerts, state = self.module().check({"disk_min_free_mb": 500}, {})
        self.assertEqual(alerts, [])
        self.assertEqual(state["last_free_mb"], 500.0)

    def test_disk_usage_error_does_not_crash_or_alert(self):
        self.world["disk_error"] = "boom"
        alerts, state = self.module().check({}, {})
        self.assertEqual(alerts, [])
        self.assertNotIn("last_free_mb", state)
        self.assertTrue(any("disk_usage failed" in line for line in self.logs))

    def test_memory_high_alert_and_six_hour_cooldown(self):
        self.world["rss_mb"] = 250.0
        module = self.module()
        cfg = {"mem_max_mb": 200}
        alerts, state = module.check(cfg, {})
        self.assertEqual(len(alerts), 1)
        self.assertTrue(alerts[0].key.startswith("worker_health:mem_high:"))
        self.assertIn("250 MB", alerts[0].text)
        self.assertIn("200 MB", alerts[0].text)
        self.assertEqual(state["last_rss_mb"], 250.0)

        self.clock["t"] += 21600 - 1
        alerts, state = module.check(cfg, state)
        self.assertEqual(alerts, [])
        self.clock["t"] += 1
        alerts, state = module.check(cfg, state)
        self.assertEqual(len(alerts), 1)

    def test_memory_exactly_at_limit_is_ok(self):
        self.world["rss_mb"] = 200.0
        alerts, _state = self.module().check({"mem_max_mb": 200}, {})
        self.assertEqual(alerts, [])

    def test_memory_unavailable_skips_alert(self):
        self.world["rss_mb"] = None
        alerts, state = self.module().check({"mem_max_mb": 1}, {})
        self.assertEqual(alerts, [])
        self.assertNotIn("last_rss_mb", state)

    def test_disk_and_memory_alert_together_have_distinct_keys(self):
        self.world["free_mb"] = 10.0
        self.world["rss_mb"] = 400.0
        alerts, _state = self.module().check({"disk_min_free_mb": 500, "mem_max_mb": 200}, {})
        self.assertEqual(len(alerts), 2)
        self.assertEqual(len({a.key for a in alerts}), 2)

    def test_read_rss_mb_parses_proc_status(self):
        status = self.base / "status.txt"
        status.write_text("Name:\tpython3\nVmRSS:\t   204800 kB\nThreads:\t1\n", encoding="utf-8")
        self.assertAlmostEqual(wh.read_rss_mb(status), 200.0)
        self.assertIsNone(wh.read_rss_mb(self.base / "missing.txt"))
        status.write_text("Name:\tpython3\n", encoding="utf-8")
        self.assertIsNone(wh.read_rss_mb(status))

    def test_check_makes_zero_network_calls_and_leaks_no_secret(self):
        self.world["free_mb"] = 10.0
        self.world["rss_mb"] = 400.0
        module = self.module()
        alerts, _state = module.check({}, {})
        self.assertEqual(len(alerts), 2)
        self.assertEqual(module.transport.requests, [])
        for alert in alerts:
            self.assertNotIn(TELEGRAM_TOKEN, alert.text)

    def test_rotation_and_alert_in_same_run(self):
        self.world["free_mb"] = 100.0
        self.world["rss_mb"] = 300.0
        log = self.base / "worker.log"
        log.write_bytes(b"q" * 250)
        alerts, state = self.module().check({"log_max_bytes": 100}, {})
        self.assertEqual(len(alerts), 2)
        self.assertEqual(log.stat().st_size, 0)
        self.assertEqual((self.base / "worker.log.1").read_bytes(), b"q" * 250)
        self.assertEqual(state["rotation_count"], 1)


class WorkerWiringTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.clock = {"t": NOW}
        self.logs = []
        self.transport = network_forbidden_transport(self)
        self.env_path = self.base / ".env"
        self.env_path.write_text("", encoding="utf-8")
        os.chmod(self.env_path, 0o600)

    def _worker(self, config):
        return Worker(
            config, {}, self.base, state_path=self.base / "state.json",
            env_path=self.env_path, commands_path=self.base / "commands.json",
            transport=self.transport, now_fn=lambda: self.clock["t"],
            log=self.logs.append,
        )

    def test_worker_registers_worker_health_disabled_by_default(self):
        cfg_path, _ = write_minimal_config(self.base)
        config = worker_mod.load_worker_config(cfg_path)
        worker = self._worker(config)
        self.assertIn("worker_health", worker.modules)
        self.assertNotIn("worker_health", worker.enabled_module_names())
        self.assertEqual(worker.modules["worker_health"].base_dir, self.base)

    def test_run_once_rotates_worker_log_through_worker_health_module(self):
        cfg_path, _ = write_minimal_config(
            self.base, worker_health={"enabled": True, "interval_seconds": 3600,
                                      "log_max_bytes": 100, "log_keep_backups": 2})
        config = worker_mod.load_worker_config(cfg_path)
        log_path = self.base / "worker.log"
        log_path.write_bytes(b"L" * 300)
        worker = self._worker(config)
        self.assertIn("worker_health", worker.enabled_module_names())

        summary = worker.run_once(poll_telegram=False)
        self.assertIn("worker_health", summary["modules"])
        self.assertTrue(summary["modules"]["worker_health"]["ok"])
        self.assertEqual(log_path.stat().st_size, 0)
        self.assertEqual((self.base / "worker.log.1").read_bytes(), b"L" * 300)
        self.assertEqual(self.transport.requests, [])

        self.clock["t"] += 60  # 1시간 간격이 안 지났으므로 다음 사이클엔 실행하지 않는다
        summary2 = worker.run_once(poll_telegram=False)
        self.assertNotIn("worker_health", summary2["modules"])


class WorkerHealthProtectionTests(unittest.TestCase):
    def test_self_update_and_update_sh_protect_lock_and_log_backups(self):
        from modules import self_update as su
        self.assertTrue(su.is_protected_relative("worker.lock"))
        self.assertTrue(su.is_protected_relative("worker.log.1"))
        self.assertTrue(su.is_protected_relative("worker.log.3"))
        self.assertFalse(su.is_protected_relative("worker.lock.py"))
        update_sh = (BASE_DIR / "update.sh").read_text(encoding="utf-8")
        self.assertIn("worker.lock", update_sh)
        self.assertIn("worker.log.*", update_sh)
        gitignore = (BASE_DIR / ".gitignore").read_text(encoding="utf-8")
        self.assertIn("worker.lock", gitignore)
        self.assertIn("worker.log.*", gitignore)


if __name__ == "__main__":
    unittest.main()

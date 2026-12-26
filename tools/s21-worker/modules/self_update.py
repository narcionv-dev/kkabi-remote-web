#!/usr/bin/env python3
"""modules/self_update.py — 텔레그램 `/update` 자체 업데이트 핸들러 (기본 비활성).

- `/update` · `/update check` : `git fetch <remote> <branch>` 뒤 현재 HEAD 와
  `<remote>/<branch>` 를 비교해 새 커밋 수·최신 커밋 1줄 요약을 답한다 (읽기 전용).
- `/update apply` : `self_update.enabled=true` 일 때만 동작한다.
    1. 작업 트리가 dirty 이거나 현재 브랜치가 `<branch>` 가 아니거나
       로컬이 `<remote>/<branch>` 보다 앞서 있으면 거부한다.
    2. `git pull --ff-only <remote> <branch>`
    3. 워커 실행 폴더(base_dir)가 저장소의 `tools/s21-worker` 와 다르면(예: Termux
       `~/s21-worker` 에 zip 으로 설치된 경우) 그 폴더의 추적 파일만 복사한다.
       `.env` · `config.json` · `state.json` · `commands.json` · `remote-config.json` ·
       `*.log` 는 절대 쓰거나 지우지 않는다.
    4. `python3 -m unittest discover -s <base_dir>` 로 검증한다 (`shell=False`, 기본 120s).
       실패하면 `git reset --hard <prev_head>` + 복사한 파일 원복으로 롤백하고 알린다.
    5. 통과하면 `restart_required=True` — 워커가 `os.execv` 로 같은 인자·환경에서
       스스로 재시작한다.
- 모든 외부 실행은 argv 리스트 + `shell=False` (임의 셸 문자열 없음).
- `TELEGRAM_CHAT_ID` 와 메시지의 `chat.id` 가 다르면 조용히 무시한다 (빈 응답).
- 모든 출력은 `SecretRedactor` 를 거치고 텔레그램 답장은 최대 4줄이다.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, NamedTuple, Optional, Sequence, Tuple

from security import SecretRedactor, collect_env_secrets

VERSION = "0.1.0"

DEFAULT_REMOTE = "origin"
DEFAULT_BRANCH = "main"
DEFAULT_GIT_TIMEOUT_SECONDS = 60
DEFAULT_TEST_TIMEOUT_SECONDS = 120
MIN_TIMEOUT_SECONDS = 5
MAX_TIMEOUT_SECONDS = 600
MAX_MESSAGE_LINES = 4
MAX_MESSAGE_CHARS = 1200

# 절대 쓰거나 지우지 않는 파일 (워커 런타임·비밀값).
PROTECTED_NAMES = frozenset({
    ".env",
    "config.json",
    "state.json",
    "state.json.corrupt",
    "commands.json",
    "auto_update_state.json",
    "worker.log",
    "worker.pid",
    "worker.lock",
    "remote-config.json",
})
PROTECTED_SUFFIXES = (".log", ".pyc")

DEFAULTS: Dict[str, Any] = {
    "enabled": False,
    "repo_dir": "",
    "remote": DEFAULT_REMOTE,
    "branch": DEFAULT_BRANCH,
    "git_timeout_seconds": DEFAULT_GIT_TIMEOUT_SECONDS,
    "test_timeout_seconds": DEFAULT_TEST_TIMEOUT_SECONDS,
}

_REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,63}$")
_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")
_TEST_COUNT_RE = re.compile(r"Ran (\d+) tests?")


class SelfUpdateConfigError(ValueError):
    """self_update 설정 오류. 비밀값을 담지 않는다."""


class SelfUpdateError(Exception):
    """자체 업데이트 실행 오류. 비밀값을 담지 않는다."""


class CommandResult(NamedTuple):
    returncode: int
    output: str


@dataclass
class UpdateResult:
    status: str
    message: str
    restart_required: bool = False
    prev_head: str = ""
    new_head: str = ""


def load_self_update_config(config: Any) -> Dict[str, Any]:
    """config['self_update'] 를 검증해 기본값과 합친다. 기본값 enabled=false."""
    raw = config.get("self_update") if isinstance(config, dict) else None
    cfg: Dict[str, Any] = dict(DEFAULTS)
    if isinstance(raw, dict):
        cfg.update(raw)
    if not isinstance(cfg.get("enabled"), bool):
        raise SelfUpdateConfigError("self_update.enabled must be true or false")
    if not isinstance(cfg.get("repo_dir"), str):
        raise SelfUpdateConfigError("self_update.repo_dir must be a string")
    cfg["repo_dir"] = cfg["repo_dir"].strip()
    for key in ("remote", "branch"):
        value = cfg.get(key)
        if (not isinstance(value, str) or not _REF_RE.match(value)
                or ".." in value or value.endswith("/") or "//" in value):
            raise SelfUpdateConfigError(f"self_update.{key} is invalid")
    for key in ("git_timeout_seconds", "test_timeout_seconds"):
        value = cfg.get(key)
        if (isinstance(value, bool) or not isinstance(value, int)
                or not (MIN_TIMEOUT_SECONDS <= value <= MAX_TIMEOUT_SECONDS)):
            raise SelfUpdateConfigError(
                f"self_update.{key} must be an integer {MIN_TIMEOUT_SECONDS}..{MAX_TIMEOUT_SECONDS}")
    return cfg


def default_runner(argv: Sequence[str], *, cwd: Any, timeout: float,
                   env_extra: Optional[Dict[str, str]] = None) -> CommandResult:
    """argv 리스트를 shell=False 로 실행한다 (임의 셸 문자열 실행 없음)."""
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    if env_extra:
        env.update({str(k): str(v) for k, v in env_extra.items()})
    try:
        completed = subprocess.run(
            list(argv), cwd=str(cwd), env=env, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
            timeout=timeout, shell=False,
        )
    except subprocess.TimeoutExpired:
        return CommandResult(124, f"timeout after {timeout}s")
    except OSError as exc:
        return CommandResult(127, f"could not run command: {type(exc).__name__}")
    return CommandResult(int(completed.returncode), completed.stdout or "")


def short_sha(value: Any) -> str:
    text = str(value or "").strip()
    return text[:7].lower() if _SHA_RE.match(text) else ""


def clean_subject(value: Any, limit: int = 80) -> str:
    text = " ".join(str(value or "").split())
    return text[:limit] if text else "(제목 없음)"


def last_line(value: Any, limit: int = 120) -> str:
    lines = [ln.strip() for ln in str(value or "").splitlines() if ln.strip()]
    return (lines[-1] if lines else "")[:limit]


def limit_message(text: Any, max_lines: int = MAX_MESSAGE_LINES,
                  max_chars: int = MAX_MESSAGE_CHARS) -> str:
    lines = [ln.rstrip() for ln in str(text or "").splitlines() if ln.strip()]
    out = "\n".join(lines[:max_lines])
    if len(out) > max_chars:
        out = out[: max(1, max_chars - 1)].rstrip() + "…"
    return out


def is_protected_relative(rel_posix: str) -> bool:
    """워커 폴더에서 절대 덮어쓰거나 지우지 않는 파일인가."""
    parts = rel_posix.split("/")
    name = parts[-1]
    if name in PROTECTED_NAMES:
        return True
    if name.startswith(".env.") and name != ".env.example":
        return True
    if name.endswith(PROTECTED_SUFFIXES):
        return True
    # worker.log.1 · worker.log.2 … (워커 건강 모듈의 copytruncate 백업)
    if name.startswith("worker.log.") and name[len("worker.log."):].isdigit():
        return True
    if any(part == "__pycache__" or part.startswith(".update-") for part in parts):
        return True
    return False


class SelfUpdate:
    """/update 명령 처리기. runner·python 실행파일을 주입해 단위 테스트한다."""

    def __init__(self, config: Any, env: Optional[Dict[str, Any]], base_dir: Any, *,
                 log: Optional[Callable[[str], None]] = None,
                 runner: Optional[Callable[..., CommandResult]] = None,
                 redactor: Optional[SecretRedactor] = None,
                 python_executable: Optional[str] = None) -> None:
        self.config_raw = config if isinstance(config, dict) else {}
        self.env: Dict[str, Any] = dict(env or {})
        self.base_dir = Path(base_dir)
        self._log = log or (lambda msg: None)
        self.runner = runner or default_runner
        self.redactor = redactor or SecretRedactor(collect_env_secrets(self.env))
        self.python_executable = python_executable or sys.executable or "python3"
        self.unauthorized_ignored = 0

    # ------------------------------------------------------------------ 설정/권한

    def log(self, message: Any) -> None:
        self._log(self.redactor.redact(str(message)))

    def load_config(self) -> Dict[str, Any]:
        return load_self_update_config(self.config_raw)

    def enabled(self) -> bool:
        try:
            return bool(self.load_config()["enabled"])
        except SelfUpdateConfigError:
            return False

    def allowed_chat_id(self) -> str:
        return str(self.env.get("TELEGRAM_CHAT_ID") or "").strip()

    def is_authorized_message(self, message: Any) -> bool:
        """TELEGRAM_CHAT_ID 와 message.chat.id 가 정확히 같을 때만 True."""
        if not isinstance(message, dict):
            return False
        chat = message.get("chat")
        if not isinstance(chat, dict):
            return False
        allowed = self.allowed_chat_id()
        chat_id = str(chat.get("id") if chat.get("id") is not None else "").strip()
        return bool(allowed) and bool(chat_id) and chat_id == allowed

    # ------------------------------------------------------------------ 진입점

    def handle_command(self, arg: Any, message: Any) -> UpdateResult:
        if not self.is_authorized_message(message):
            self.unauthorized_ignored += 1
            self.log("[WARN] unauthorized /update ignored")
            return UpdateResult("unauthorized", "")
        try:
            cfg = self.load_config()
        except SelfUpdateConfigError as exc:
            return UpdateResult("config_error", f"⚠️ self_update 설정 오류 — {exc}")
        if not cfg["enabled"]:
            return UpdateResult(
                "disabled",
                "⛔ /update 꺼짐 — config.json 의 self_update.enabled=true 로 켜면 쓸 수 있어요.")
        action = str(arg or "").strip().lower() or "check"
        if action not in ("check", "apply"):
            return UpdateResult("usage", "사용법: /update (확인) · /update apply (적용)")
        try:
            result = self.check(cfg) if action == "check" else self.apply(cfg)
        except SelfUpdateError as exc:
            result = UpdateResult("error", f"❌ {self.redactor.redact(str(exc))}")
        except Exception as exc:  # 예상 못 한 오류 — 타입만 노출
            self.log(f"[ERROR] self_update: {type(exc).__name__}")
            result = UpdateResult("error", f"❌ 업데이트 처리 실패: {type(exc).__name__}")
        result.message = limit_message(self.redactor.redact(result.message))
        return result

    # ------------------------------------------------------------------ 체크 (읽기 전용)

    def check(self, cfg: Dict[str, Any]) -> UpdateResult:
        repo = self.resolve_repo_dir(cfg)
        if repo is None:
            return UpdateResult("error", "❌ git 저장소를 찾지 못했어요 — self_update.repo_dir 설정을 확인해 주세요.")
        timeout = int(cfg["git_timeout_seconds"])
        remote, branch = cfg["remote"], cfg["branch"]
        err = self._check_worktree(repo, timeout)
        if err is not None:
            return UpdateResult("error", err)
        fetch = self._git(repo, ["fetch", "--prune", remote, branch], timeout)
        if fetch.returncode != 0:
            return UpdateResult("error", f"❌ git fetch 실패 — {last_line(fetch.output)}")
        head = self._rev_parse(repo, "HEAD", timeout)
        upstream = self._rev_parse(repo, f"{remote}/{branch}", timeout)
        if not head or not upstream:
            return UpdateResult("error", "❌ HEAD 또는 원격 브랜치를 확인하지 못했어요.")
        newer, err = self._count_commits(repo, "HEAD", f"{remote}/{branch}", timeout)
        if err is not None:
            return UpdateResult("error", err)
        ahead, err = self._count_commits(repo, f"{remote}/{branch}", "HEAD", timeout)
        if err is not None:
            return UpdateResult("error", err)
        if newer == 0 and ahead == 0:
            return UpdateResult("up_to_date", f"✅ 이미 최신이에요 ({short_sha(head)}).")
        if newer == 0:
            return UpdateResult(
                "up_to_date",
                f"ℹ️ 로컬이 {remote}/{branch} 보다 {ahead}커밋 앞서 있어요 ({short_sha(head)}).")
        subject = self._git_text(repo, ["log", "-1", "--format=%s", upstream], timeout)[1]
        return UpdateResult(
            "check",
            f"🔄 업데이트 확인: 새 커밋 {newer}개 ({short_sha(head)} → {short_sha(upstream)})\n"
            f"최신: {short_sha(upstream)} {clean_subject(subject)}\n"
            f"적용: /update apply",
            prev_head=head, new_head=upstream,
        )

    # ------------------------------------------------------------------ 적용

    def apply(self, cfg: Dict[str, Any]) -> UpdateResult:
        repo = self.resolve_repo_dir(cfg)
        if repo is None:
            return UpdateResult("error", "❌ git 저장소를 찾지 못했어요 — self_update.repo_dir 설정을 확인해 주세요.")
        timeout = int(cfg["git_timeout_seconds"])
        remote, branch = cfg["remote"], cfg["branch"]
        err = self._check_worktree(repo, timeout)
        if err is not None:
            return UpdateResult("error", err)

        status = self._git(repo, ["status", "--porcelain"], timeout)
        if status.returncode != 0:
            return UpdateResult("error", f"❌ git status 실패 — {last_line(status.output)}")
        if status.output.strip():
            return UpdateResult(
                "dirty",
                "⚠️ 작업 트리가 깨끗하지 않아 중단했어요 (dirty) — git status 확인 후 다시 시도해 주세요.")

        branch_rc, current_branch = self._git_text(repo, ["symbolic-ref", "--short", "HEAD"], timeout)
        current_branch = current_branch.strip()
        if branch_rc != 0 or current_branch != branch:
            return UpdateResult(
                "wrong_branch",
                f"⚠️ 현재 브랜치가 '{current_branch or '?'}' 라서 중단했어요 (필요: {branch}).")
        prev_head = self._rev_parse(repo, "HEAD", timeout)
        if not prev_head:
            return UpdateResult("error", "❌ 현재 HEAD 를 읽지 못했어요.")

        fetch = self._git(repo, ["fetch", "--prune", remote, branch], timeout)
        if fetch.returncode != 0:
            return UpdateResult("error", f"❌ git fetch 실패 — {last_line(fetch.output)}")
        upstream = self._rev_parse(repo, f"{remote}/{branch}", timeout)
        if not upstream:
            return UpdateResult("error", f"❌ {remote}/{branch} 를 확인하지 못했어요.")
        newer, err = self._count_commits(repo, "HEAD", f"{remote}/{branch}", timeout)
        if err is not None:
            return UpdateResult("error", err)
        ahead, err = self._count_commits(repo, f"{remote}/{branch}", "HEAD", timeout)
        if err is not None:
            return UpdateResult("error", err)
        if ahead > 0:
            return UpdateResult(
                "ahead",
                f"⚠️ 로컬이 {remote}/{branch} 보다 {ahead}커밋 앞서 있어 ff-only 로 받을 수 없어요.")

        new_head = prev_head
        if newer > 0:
            pull = self._git(repo, ["pull", "--ff-only", remote, branch], timeout)
            if pull.returncode != 0:
                return UpdateResult("error", f"❌ ff-only pull 실패 — {last_line(pull.output)}")
            new_head = self._rev_parse(repo, "HEAD", timeout) or prev_head
            if new_head == prev_head:
                return UpdateResult("error", "❌ pull 후에도 HEAD 가 그대로예요.")

        # 워커 폴더가 저장소 밖이면 추적 코드 파일만 복사 (보호 파일은 절대 미변경).
        try:
            copied, backup = self.sync_worker_dir(repo)
        except SelfUpdateError as exc:
            rolled = True
            if new_head != prev_head:
                rolled = self.rollback(repo, prev_head, {}, timeout)
            status_name = "rolled_back" if rolled else "error"
            suffix = " → 롤백 완료" if rolled else ""
            return UpdateResult(status_name, f"❌ 코드 복사 실패{suffix} — {exc}", False,
                                prev_head=prev_head, new_head=prev_head if rolled else new_head)
        if newer == 0 and copied == 0:
            return UpdateResult("up_to_date", f"✅ 이미 최신이에요 ({short_sha(prev_head)}) — 재시작 불필요.")

        tests_ok, tests_text = self.run_tests(cfg)
        if not tests_ok:
            rolled = self.rollback(repo, prev_head, backup, timeout)
            if rolled:
                status_name = "rolled_back"
                msg = f"❌ 테스트 실패 → 롤백 완료 ({short_sha(prev_head)})\n{tests_text}"
            else:
                status_name = "rollback_failed"
                msg = f"❌ 테스트 실패 → 롤백 실패 — 수동 확인 필요 ({short_sha(prev_head)})\n{tests_text}"
            return UpdateResult(status_name, msg, False, prev_head=prev_head, new_head=prev_head)

        head_text = (f"{short_sha(prev_head)} → {short_sha(new_head)}"
                     if new_head != prev_head else short_sha(new_head))
        sync_text = f" · 파일 {copied}개 반영" if copied else ""
        return UpdateResult(
            "updated",
            f"✅ 업데이트 적용: {head_text} · {tests_text}{sync_text}\n🔄 새 코드로 재시작 중…",
            restart_required=True, prev_head=prev_head, new_head=new_head,
        )

    def rollback(self, repo: Path, prev_head: str, backup: Optional[Dict[str, Any]],
                 timeout: int) -> bool:
        """git reset --hard <prev_head> + 복사한 워커 파일 원복."""
        ok = True
        reset = self._git(repo, ["reset", "--hard", prev_head], int(timeout))
        if reset.returncode != 0:
            ok = False
            self.log(f"[ERROR] self_update rollback reset failed: {last_line(reset.output)}")
        if backup:
            try:
                self.restore_worker_backup(backup)
            except (OSError, SelfUpdateError) as exc:
                ok = False
                self.log(f"[ERROR] self_update rollback restore failed: {type(exc).__name__}")
        return ok

    # ------------------------------------------------------------------ 테스트

    def run_tests(self, cfg: Dict[str, Any]) -> Tuple[bool, str]:
        timeout = int(cfg["test_timeout_seconds"])
        argv = [self.python_executable, "-m", "unittest", "discover", "-s", str(self.base_dir), "-v"]
        result = self._run(argv, cwd=self.base_dir, timeout=timeout)
        output = result.output or ""
        match = _TEST_COUNT_RE.search(output)
        ran = match.group(1) if match else "?"
        if result.returncode == 0:
            return True, f"테스트 {ran}개 통과"
        if result.returncode == 124:
            return False, f"테스트 시간 초과 ({timeout}s)"
        detail = ""
        for line in output.splitlines():
            stripped = line.strip()
            if stripped.startswith(("FAIL:", "ERROR:")):
                detail = stripped[:120]
                break
        if not detail:
            detail = last_line(output) or f"exit {result.returncode}"
        return False, f"테스트 실패 (Ran {ran}) — {detail}"

    # ------------------------------------------------------------------ 워커 폴더 동기화

    def sync_worker_dir(self, repo_dir: Path) -> Tuple[int, Dict[str, Any]]:
        """저장소 `tools/s21-worker` → 워커 폴더(base_dir) 코드 복사.

        같은 폴더면 아무 것도 하지 않는다(0, {}). 보호 파일은 건너뛴다.
        반환: (복사한 파일 수, 롤백용 백업 {rel: (old_bytes, mode) | None}).
        """
        src = (Path(repo_dir) / "tools" / "s21-worker").resolve()
        base = self.base_dir.resolve()
        if src == base:
            return 0, {}
        if not src.is_dir():
            raise SelfUpdateError("저장소에 tools/s21-worker 폴더가 없어요.")
        backup: Dict[str, Any] = {}
        copied = 0
        try:
            for path in sorted(src.rglob("*")):
                if path.is_symlink() or not path.is_file():
                    continue
                rel = path.relative_to(src).as_posix()
                if is_protected_relative(rel):
                    continue
                dst = base / rel
                if dst.is_symlink():
                    raise SelfUpdateError(f"심볼릭 링크 대상은 덮어쓰지 않아요: {rel}")
                try:
                    dst.parent.resolve().relative_to(base)
                except ValueError:
                    raise SelfUpdateError(f"워커 폴더 밖 경로는 쓰지 않아요: {rel}")
                data = path.read_bytes()
                if dst.exists():
                    if not dst.is_file():
                        raise SelfUpdateError(f"파일이 아닌 대상: {rel}")
                    old_bytes = dst.read_bytes()
                    if old_bytes == data:
                        continue
                    backup[rel] = (old_bytes, dst.stat().st_mode & 0o777)
                else:
                    backup[rel] = None
                dst.parent.mkdir(parents=True, exist_ok=True)
                self._atomic_write(dst, data, path.stat().st_mode & 0o777)
                copied += 1
        except (OSError, SelfUpdateError) as exc:
            # 부분 복사 실패 — 이미 바꾼 파일을 원래 내용으로 되돌린다.
            try:
                self.restore_worker_backup(backup)
            except Exception:
                self.log("[ERROR] self_update partial restore failed")
            if isinstance(exc, SelfUpdateError):
                raise
            raise SelfUpdateError(f"코드 복사 실패: {type(exc).__name__}")
        return copied, backup

    def restore_worker_backup(self, backup: Dict[str, Any]) -> None:
        base = self.base_dir.resolve()
        for rel, saved in backup.items():
            dst = base / rel
            if dst.is_symlink():
                raise SelfUpdateError(f"심볼릭 링크 대상은 쓰지 않아요: {rel}")
            if saved is None:
                if dst.exists():
                    dst.unlink()
                continue
            data, mode = saved
            dst.parent.mkdir(parents=True, exist_ok=True)
            self._atomic_write(dst, data, mode)

    @staticmethod
    def _atomic_write(dst: Path, data: bytes, mode: int) -> None:
        tmp = dst.with_name(f".{dst.name}.selfupdate.tmp.{os.getpid()}")
        try:
            with open(tmp, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            try:
                os.chmod(tmp, mode)
            except OSError:
                pass
            os.replace(tmp, dst)
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass

    # ------------------------------------------------------------------ git 도우미

    def resolve_repo_dir(self, cfg: Dict[str, Any]) -> Optional[Path]:
        raw = str(cfg.get("repo_dir") or "").strip()
        if raw:
            path = Path(raw).expanduser()
            if not path.is_absolute():
                path = self.base_dir / path
            return path.resolve() if path.exists() else None
        # 1) base_dir 이 git 저장소 안이면 그 최상위
        result = self._run(["git", "-C", str(self.base_dir), "rev-parse", "--show-toplevel"],
                           cwd=self.base_dir, timeout=10)
        if result.returncode == 0 and result.output.strip():
            top = Path(result.output.strip().splitlines()[0])
            if top.exists():
                return top
        # 2) Termux 기본 클론 위치 (~/repos/kkabi-remote-web)
        candidate = Path.home() / "repos" / "kkabi-remote-web"
        if (candidate / ".git").exists():
            return candidate.resolve()
        return None

    def _run(self, argv: Sequence[str], *, cwd: Path, timeout: float) -> CommandResult:
        try:
            result = self.runner(list(argv), cwd=Path(cwd), timeout=timeout, env_extra=None)
        except Exception as exc:  # runner 예외 → 실패 결과로 변환
            return CommandResult(127, f"runner error: {type(exc).__name__}")
        if isinstance(result, CommandResult):
            return result
        return CommandResult(int(getattr(result, "returncode", 127)),
                             str(getattr(result, "output", "") or ""))

    def _git(self, repo: Path, args: Sequence[str], timeout: int) -> CommandResult:
        return self._run(["git", "-C", str(repo), *args], cwd=repo, timeout=timeout)

    def _git_text(self, repo: Path, args: Sequence[str], timeout: int) -> Tuple[int, str]:
        result = self._git(repo, args, timeout)
        return result.returncode, result.output.strip()

    def _rev_parse(self, repo: Path, ref: str, timeout: int) -> str:
        rc, out = self._git_text(repo, ["rev-parse", "--verify", f"{ref}^{{commit}}"], timeout)
        return out.strip() if rc == 0 and _SHA_RE.match(out.strip()) else ""

    def _count_commits(self, repo: Path, left: str, right: str,
                       timeout: int) -> Tuple[int, Optional[str]]:
        rc, out = self._git_text(repo, ["rev-list", "--count", f"{left}..{right}"], timeout)
        text = out.strip()
        if rc != 0 or not text.isdigit():
            return 0, f"❌ 커밋 수를 세지 못했어요 — {last_line(out)}"
        return int(text), None

    def _check_worktree(self, repo: Path, timeout: int) -> Optional[str]:
        rc, out = self._git_text(repo, ["rev-parse", "--is-inside-work-tree"], timeout)
        if rc != 0 or out.strip() != "true":
            return "❌ git 작업 트리가 아니에요 — self_update.repo_dir 설정을 확인해 주세요."
        return None

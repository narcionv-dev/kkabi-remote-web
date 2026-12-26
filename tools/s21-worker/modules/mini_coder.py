#!/usr/bin/env python3
"""modules/mini_coder.py — 안전한 미니 코더 모드 (기본 비활성 · 텔레그램 `/task`).

목적: 까비·까바 토큰이 부족하거나 한도가 끝났을 때, S21 이 밤새
"작은 수정 → 검증 테스트 → Draft PR" 만 안전하게 수행하는 기반.

명령어:
  /task <repo_alias> <지시문>   — 허용 저장소의 작은 수정 1건 시도
  /task status                  — 활성 여부 · 오늘 작업 수 · 허용 저장소
  /task                         — 2줄 사용법

보안 가드 (fail-closed — 실패하면 아무 것도 바꾸지 않는다):
- `mini_coder.enabled=false`(기본) 또는 `LLM_API_KEY` 미설정 → 안내만 반환(예외 없음).
- `allowed_repos` 에 등록된 alias 만 허용. `test_profile` 은 하드코딩된
  `python_unittest` / `py_compile` 만 허용.
- LLM 응답 계약은 `{"summary": "...", "edits": [{"path", "search", "replace"}]}` 뿐.
  LLM 이 뱉은 셸 명령·코드·다른 필드는 절대 실행하지 않는다(허용 외 필드는 거부).
  edits 는 `search` 가 파일에서 정확히 1회 일치할 때만 그 자리를 `replace` 로 바꾼다.
- 차단 경로(하드코딩, 설정으로 우회 불가): `.env`, `.env.*`, `.git/`,
  `.github/workflows/`, `AndroidManifest.xml`, `signing/`, `*.keystore`, `*.jks`,
  `*.pem`, `*.key`, `security.py`, `setkey.py`, `secrets`, 절대 경로, `..`, 심링크.
- `allowed_path_prefixes` 가 비어 있지 않으면 그 prefix 안의 파일만 허용.
- `main`/`master` 직접 커밋·푸시 금지. 항상 `branch_prefix + slug + timestamp`
  새 브랜치 → 항상 Draft PR(`draft: true`)만 생성. PR 본문 ≤ 1,500 B.
- 검증 게이트: 하드코딩 프로파일을 `shell=False`(argv 목록)로만 실행.
  실패하면 커밋·푸시·PR 0회, 수정 원복, 2줄 실패 요약.
- 일일 상한: `state["mini_coder"]["daily_count"]` 에 날짜별 기록(KST) · 날짜가 바뀌면 리셋.
- 모든 응답·PR 본문·로그는 `SecretRedactor` 로 비밀값 마스킹.
- 실제 git/GitHub 호출은 `Runner` / `GitHubClient` 인터페이스로 분리 —
  단위 테스트는 전부 목(mock)으로 검증한다.
"""

from __future__ import annotations

import difflib
import json
import os
import re
import subprocess
import tempfile
import time
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple
from urllib import parse as urlparse

from security import UrllibTransport

try:  # 패키지로 import 될 때와 최상위 모듈로 import 될 때 모두 지원
    from .formatting import make_redactor
except ImportError:  # pragma: no cover
    from modules.formatting import make_redactor

VERSION = "1.1.1"
KST = timezone(timedelta(hours=9))

MAX_PR_BODY_BYTES = 1500
MAX_TITLE_CHARS = 120
MAX_PROMPT_CHARS = 11800          # llm_client.MAX_PROMPT_CHARS(12000) 안쪽
MAX_CONTEXT_CHARS = 9000
MAX_CONTEXT_FILES = 30
MAX_FILE_READ_BYTES = 200_000
PER_FILE_CHARS = 2500
MAX_INSTRUCTION_CHARS = 2000
# §4·§5 보안 게이트 기본값
DEFAULT_MAX_CHANGED_FILES = 5
DEFAULT_MAX_CHANGED_LINES = 300
DEFAULT_ALLOWED_URL_HOSTS: Tuple[str, ...] = (
    "github.com", "raw.githubusercontent.com", "api.github.com",
    "narcion-spec.github.io", "narcionv-dev.github.io",
)
# §4-1 민감정보 패턴 — 이름만 보고하고 실제 값은 절대 출력하지 않는다.
SECRET_PATTERNS: Tuple[Tuple[str, re.Pattern], ...] = (
    ("private_key_block", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
    ("AWS_ACCESS_KEY", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("GITHUB_TOKEN", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{10,}\b|\bgithub_pat_[A-Za-z0-9_]{20,}\b")),
    ("OPENAI_KEY", re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b")),
    ("GOOGLE_API_KEY", re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b")),
    ("SLACK_TOKEN", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b")),
    ("TELEGRAM_BOT_TOKEN", re.compile(r"(?i)\bTELEGRAM_BOT_TOKEN\b\s*[:=]\s*['\"]?\d{5,}:[A-Za-z0-9_-]{10,}")),
    ("TELEGRAM_BOT_TOKEN", re.compile(r"(?<![A-Za-z0-9_])bot\d{5,}:[A-Za-z0-9_-]{10,}")),
    ("API_KEY", re.compile(r"(?i)\b(?:api[_-]?key|apikey|GITHUB_TOKEN|TELEGRAM_BOT_TOKEN)\b\s*[:=]\s*['\"]?[A-Za-z0-9._\-+/=]{8,}")),
    ("SECRET", re.compile(r"(?i)\b(?:secret|client[_-]?secret|PRIVATE_KEY)\b\s*[:=]\s*['\"]?[A-Za-z0-9._\-+/=]{8,}")),
    ("TOKEN", re.compile(r"(?i)\b(?:token|access[_-]?token|refresh[_-]?token)\b\s*[:=]\s*['\"]?[A-Za-z0-9._\-+/=]{8,}")),
    ("PASSWORD", re.compile(r"(?i)\b(?:password|passwd|pwd)\b\s*[:=]\s*['\"]?[^\s'\"]{4,}")),
    ("AUTHORIZATION", re.compile(r"(?i)\bauthorization\b\s*[:=]\s*['\"]?(?:bearer|basic|token)?\s*[A-Za-z0-9._\-+/=]{8,}")),
    ("BEARER", re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._\-+/=]{10,}")),
)
# §4-2 위험 코드 패턴 — 신규 추가 라인에서 엄격 차단
DANGEROUS_CODE_PATTERNS: Tuple[Tuple[str, re.Pattern], ...] = (
    ("eval(", re.compile(r"\beval\s*\(")),
    ("exec(", re.compile(r"\bexec\s*\(")),
    ("os.system(", re.compile(r"\bos\.system\s*\(")),
    ("subprocess", re.compile(r"\bsubprocess\b")),
    ("shell=True", re.compile(r"\bshell\s*=\s*True")),
    ("chmod", re.compile(r"\bchmod\b")),
    ("curl", re.compile(r"\bcurl\b")),
    ("wget", re.compile(r"\bwget\b")),
    ("powershell", re.compile(r"(?i)\bpowershell\b")),
    ("base64 decode", re.compile(r"base64\.(?:b64decode|decodebytes|urlsafe_b64decode)\s*\(|base64\s+(?:-d|--decode)\b")),
    ("dynamic import", re.compile(r"\b__import__\s*\(|\bimportlib\b|\bimport_module\s*\(")),
)
URL_PATTERN = re.compile(r"(?i)https?://[^\s'\"<>)\]}`]+")

SECURITY_BLOCK_TITLE = "SECURITY BLOCK"
SECURITY_BLOCK_FOOTER = "PR creation cancelled."

PROTECTED_BRANCHES = frozenset({"main", "master"})
REPO_PATTERN = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
ALIAS_PATTERN = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
BRANCH_PATTERN = re.compile(r"^[A-Za-z0-9._/-]+$")

# 하드코딩 검증 프로파일 (설정으로 새 프로파일을 추가할 수 없다)
TEST_PROFILES: Tuple[str, ...] = ("python_unittest", "py_compile")

DEFAULT_MINI_CODER_CONFIG: Dict[str, Any] = {
    "enabled": False,
    "allowed_repos": {},
    "allowed_path_prefixes": [],
    "max_files": 3,
    "max_patch_bytes": 16384,
    "max_tasks_per_day": 5,
    "open_draft_pr": True,
    "branch_prefix": "bot/s21-task-",
    "timeout_seconds": 120,
    # §4-4 변경량 이상 탐지 (설정으로 조정 가능)
    "max_changed_files": DEFAULT_MAX_CHANGED_FILES,
    "max_changed_lines": DEFAULT_MAX_CHANGED_LINES,
    # §4-3 신규 외부 URL 허용 도메인
    "allowed_url_hosts": list(DEFAULT_ALLOWED_URL_HOSTS),
}

DEFAULT_MINI_CODER_STATE: Dict[str, Any] = {
    "daily_count": {"date": None, "count": 0},
    "last_task": None,
}

USAGE_TEXT = (
    "사용법: /task <repo_alias> <지시문>  (예: /task kkabi-remote-web 오타 하나 고쳐줘)\n"
    "/task status — 활성 여부 · 오늘 작업 수 · 허용 저장소 확인"
)

SYSTEM_PROMPT = (
    "당신은 s21-worker 의 미니 코더입니다. 요청된 최소 수정만 정확한 문자열 "
    "search/replace 로 제안하세요. 출력은 지정된 JSON 객체 하나만(코드펜스·설명 금지). "
    "셸 명령을 제안하거나 실행하지 말고, 비밀값(토큰·키)을 출력하지 마세요."
)

# 차단 경로 (하드코딩 — allowed_path_prefixes·다른 설정으로도 풀 수 없다)
# self-protection: 미니 코더·워커·텔레그램 봇 자신도 수정하지 못한다(권한 상승·가드 우회 방지).
BLOCKED_BASENAME_EXACT = frozenset({
    ".env", "androidmanifest.xml", "security.py", "setkey.py",
    "mini_coder.py", "worker.py", "telegram_bot.py",
})
BLOCKED_BASENAME_SUFFIXES = (".keystore", ".jks", ".pem", ".key")
BLOCKED_SEGMENTS = frozenset({".git", "secrets"})

SKIP_DIRS = frozenset({
    ".git", "__pycache__", "node_modules", ".venv", "venv", "build", "dist", ".idea",
})

_EXECUTABLES = frozenset({"git", "python3", "python"})
# §보완: SubprocessRunner 출력 상한 (stdout/stderr 각각 256KB)
MAX_SUBPROCESS_OUTPUT_BYTES = 256 * 1024


class MiniCoderError(Exception):
    """미니 코더 가드가 작업을 거부했을 때. 비밀값을 메시지에 담지 않는다."""


# ---------------------------------------------------------------------------
# 공통 헬퍼
# ---------------------------------------------------------------------------

def one_line(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value if value is not None else "")).strip()


def _short(value: Any, limit: int) -> str:
    text = one_line(value)
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)].rstrip() + "…"


def truncate_utf8(value: Any, max_bytes: int, suffix: str = "…") -> str:
    """UTF-8 바이트 기준으로 코드포인트 경계를 지키며 자른다."""
    text = str(value if value is not None else "")
    if len(text.encode("utf-8")) <= max_bytes:
        return text
    budget = max(0, int(max_bytes) - len(suffix.encode("utf-8")))
    out: List[str] = []
    used = 0
    for ch in text:
        size = len(ch.encode("utf-8"))
        if used + size > budget:
            break
        out.append(ch)
        used += size
    return "".join(out).rstrip() + suffix


def _tail(value: Any, limit: int) -> str:
    text = one_line(value)
    if len(text) <= limit:
        return text
    return "…" + text[-(limit - 1):].lstrip()


def is_protected_branch(name: Any) -> bool:
    return str(name or "").strip().lower() in PROTECTED_BRANCHES


def _clamp_int(value: Any, default: int, low: int, high: int) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    num = int(value)
    return max(low, min(high, num))


def _normalize_prefix(item: Any) -> str:
    if not isinstance(item, str):
        return ""
    text = item.strip().replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    if not text or text.startswith("/") or "\x00" in text or "\n" in text:
        return ""
    if any(seg in ("", ".", "..") for seg in text.split("/")):
        return ""
    return text.rstrip("/")


def _path_in_prefix(path: str, prefix: str) -> bool:
    return path == prefix or path.startswith(prefix + "/")


def validate_edit_path(path: Any, allowed_prefixes: Sequence[str] = ()) -> str:
    """편집 경로 1개를 검사해 정규화된 상대 경로를 돌려준다 (실패 시 MiniCoderError).

    하드코딩 차단 규칙은 설정과 무관하게 항상 적용된다.
    """
    if not isinstance(path, str):
        raise MiniCoderError("경로는 문자열이어야 함")
    raw = path.strip()
    if not raw:
        raise MiniCoderError("빈 경로 금지")
    if "\x00" in raw or "\n" in raw or "\r" in raw:
        raise MiniCoderError("경로에 제어문자 금지")
    if "\\" in raw:
        raise MiniCoderError("역슬래시 경로 금지")
    if raw.startswith("/") or raw.startswith("~") or re.match(r"^[A-Za-z]:", raw):
        raise MiniCoderError(f"절대 경로 금지: {raw}")
    while raw.startswith("./"):
        raw = raw[2:]
    if not raw:
        raise MiniCoderError("빈 경로 금지")
    parts = raw.split("/")
    if any(seg == "" for seg in parts):
        raise MiniCoderError(f"경로 세그먼트 오류: {raw}")
    if any(seg in (".", "..") for seg in parts):
        raise MiniCoderError(f"경로 이탈(..) 금지: {raw}")
    lowered = [seg.lower() for seg in parts]
    base = lowered[-1]
    if base == ".env" or base.startswith(".env."):
        raise MiniCoderError(f"차단 경로(.env): {raw}")
    if ".git" in lowered:
        raise MiniCoderError(f"차단 경로(.git): {raw}")
    if len(lowered) >= 2 and lowered[0] == ".github" and lowered[1] == "workflows":
        raise MiniCoderError(f"차단 경로(.github/workflows): {raw}")
    if base == "androidmanifest.xml":
        raise MiniCoderError(f"차단 경로(AndroidManifest.xml): {raw}")
    if lowered[0] == "signing":
        raise MiniCoderError(f"차단 경로(signing/): {raw}")
    if base.endswith(BLOCKED_BASENAME_SUFFIXES):
        raise MiniCoderError(f"차단 경로(키·인증서 파일): {raw}")
    if base in BLOCKED_BASENAME_EXACT:
        raise MiniCoderError(f"차단 경로: {raw}")
    if "secrets" in lowered or base.startswith("secrets."):
        raise MiniCoderError(f"차단 경로(secrets): {raw}")
    normalized = "/".join(parts)
    if allowed_prefixes:
        if not any(_path_in_prefix(normalized, p) for p in allowed_prefixes):
            raise MiniCoderError(f"허용 경로 prefix 밖: {raw}")
    return normalized


# ---------------------------------------------------------------------------
# 설정
# ---------------------------------------------------------------------------

SECTION_KEYS = frozenset({
    "allowed_repos", "allowed_path_prefixes", "branch_prefix",
    "max_files", "max_patch_bytes", "max_tasks_per_day",
    "max_changed_files", "max_changed_lines", "allowed_url_hosts",
})


def _config_section(config: Any) -> Dict[str, Any]:
    if not isinstance(config, dict):
        return {}
    if isinstance(config.get("mini_coder"), dict):
        return dict(config["mini_coder"])
    if SECTION_KEYS & set(config.keys()):
        return dict(config)
    return {}


def _parse_repo_entry(entry: Any) -> Optional[Dict[str, Any]]:
    if isinstance(entry, str):
        repo, profile, base_branch, work_dir = entry, "python_unittest", "main", ""
    elif isinstance(entry, dict):
        repo = entry.get("repo")
        profile = entry.get("test_profile") or "python_unittest"
        base_branch = entry.get("base_branch") or "main"
        work_dir = entry.get("work_dir") or ""
    else:
        return None
    if not isinstance(repo, str) or not REPO_PATTERN.match(repo.strip()):
        return None
    repo = repo.strip()
    if not isinstance(profile, str) or profile not in TEST_PROFILES:
        return None
    if (not isinstance(base_branch, str) or not BRANCH_PATTERN.match(base_branch.strip())
            or base_branch.strip().startswith(("-", "/")) or ".." in base_branch):
        return None
    if not isinstance(work_dir, str) or "\x00" in work_dir:
        work_dir = ""
    return {"repo": repo, "test_profile": profile,
            "base_branch": base_branch.strip(), "work_dir": work_dir.strip()}


def build_settings(config: Any) -> Dict[str, Any]:
    """worker config(또는 mini_coder 섹션) → 검증된 미니 코더 설정."""
    section = _config_section(config)
    settings = dict(DEFAULT_MINI_CODER_CONFIG)
    settings["enabled"] = section.get("enabled") is True
    settings["open_draft_pr"] = section.get("open_draft_pr") is not False
    settings["max_files"] = _clamp_int(section.get("max_files"), 3, 1, 20)
    settings["max_patch_bytes"] = _clamp_int(section.get("max_patch_bytes"), 16384, 1, 131072)
    settings["max_tasks_per_day"] = _clamp_int(section.get("max_tasks_per_day"), 5, 0, 100)
    settings["timeout_seconds"] = _clamp_int(section.get("timeout_seconds"), 120, 5, 600)
    settings["max_changed_files"] = _clamp_int(section.get("max_changed_files"),
                                                DEFAULT_MAX_CHANGED_FILES, 1, 50)
    settings["max_changed_lines"] = _clamp_int(section.get("max_changed_lines"),
                                                DEFAULT_MAX_CHANGED_LINES, 1, 20000)
    hosts: List[str] = []
    raw_hosts = section.get("allowed_url_hosts")
    if isinstance(raw_hosts, list):
        for item in raw_hosts:
            if not isinstance(item, str):
                continue
            host = item.strip().lower().rstrip(".")
            if host.startswith("*."):
                host = host[2:]
            if host and re.match(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*$", host):
                if host not in hosts:
                    hosts.append(host)
    settings["allowed_url_hosts"] = hosts if isinstance(raw_hosts, list) else list(DEFAULT_ALLOWED_URL_HOSTS)

    prefix = section.get("branch_prefix")
    if (not isinstance(prefix, str) or not BRANCH_PATTERN.match(prefix.strip())
            or ".." in prefix or is_protected_branch(prefix.strip())
            or prefix.strip().startswith(("-", "/"))):
        prefix = DEFAULT_MINI_CODER_CONFIG["branch_prefix"]
    settings["branch_prefix"] = prefix.strip()

    prefixes: List[str] = []
    raw_prefixes = section.get("allowed_path_prefixes")
    if isinstance(raw_prefixes, list):
        for item in raw_prefixes:
            norm = _normalize_prefix(item)
            if norm and norm not in prefixes:
                prefixes.append(norm)
    settings["allowed_path_prefixes"] = prefixes

    repos: Dict[str, Dict[str, Any]] = {}
    raw_repos = section.get("allowed_repos")
    if isinstance(raw_repos, dict):
        for alias, entry in raw_repos.items():
            if not isinstance(alias, str) or not ALIAS_PATTERN.match(alias):
                continue
            parsed = _parse_repo_entry(entry)
            if parsed is not None:
                repos[alias] = parsed
    settings["allowed_repos"] = repos
    return settings


# ---------------------------------------------------------------------------
# git / 테스트 실행기 인터페이스 (테스트는 Runner 를 목으로 바꾼다)
# ---------------------------------------------------------------------------

@dataclass
class CommandResult:
    returncode: int
    stdout: str = ""
    stderr: str = ""
    timed_out: bool = False

    @property
    def ok(self) -> bool:
        return self.returncode == 0 and not self.timed_out


class Runner:
    """git·검증 테스트 실행 인터페이스. argv 목록만 받고 shell 은 절대 쓰지 않는다."""

    def run(self, argv: Sequence[str], cwd: Any, timeout: float) -> CommandResult:
        raise NotImplementedError


class SubprocessRunner(Runner):
    """기본 실행기 — `git`/`python3`/`python` 만, `shell=False` 로만 실행.

    출력은 파일로 받아 각각 `MAX_SUBPROCESS_OUTPUT_BYTES`(256KB)까지만 읽어
    메모리 폭주(로그 폭탄)를 막는다.
    """

    ALLOWED_EXECUTABLES = _EXECUTABLES
    MAX_OUTPUT_BYTES = MAX_SUBPROCESS_OUTPUT_BYTES

    def _read_capped(self, handle: Any) -> str:
        handle.seek(0)
        data = handle.read(self.MAX_OUTPUT_BYTES)
        return data.decode("utf-8", errors="replace")

    def run(self, argv: Sequence[str], cwd: Any, timeout: float) -> CommandResult:
        if not isinstance(argv, (list, tuple)) or not argv:
            return CommandResult(-1, "", "empty command")
        args = [str(a) for a in argv]
        exe = os.path.basename(args[0])
        if exe not in self.ALLOWED_EXECUTABLES:
            return CommandResult(-1, "", f"executable not allowed: {exe}")
        try:
            with tempfile.TemporaryFile() as out_file, tempfile.TemporaryFile() as err_file:
                proc = subprocess.Popen(
                    args, cwd=str(cwd) if cwd is not None else None, shell=False,
                    stdin=subprocess.DEVNULL, stdout=out_file, stderr=err_file,
                )
                try:
                    proc.wait(timeout=float(timeout))
                except subprocess.TimeoutExpired:
                    try:
                        proc.kill()
                        proc.wait(timeout=5)
                    except Exception:
                        pass
                    return CommandResult(-1, "", "timeout", timed_out=True)
                stdout = self._read_capped(out_file)
                stderr = self._read_capped(err_file)
                return CommandResult(int(proc.returncode), stdout, stderr)
        except subprocess.TimeoutExpired:
            return CommandResult(-1, "", "timeout", timed_out=True)
        except OSError as exc:
            return CommandResult(-1, "", type(exc).__name__)


def _pick_unittest_start_dir(edited_paths: Sequence[str], work_dir: Any) -> str:
    """편집 경로의 상위 디렉터리 중 `test_*.py` 가 있는 곳을 `unittest discover -s` 시작점으로.

    예: `tools/s21-worker/modules/rate_watch.py` 를 고쳤고 `tools/s21-worker/test_*.py` 가 있으면
    `tools/s21-worker` 를 돌려준다(레포 루트에서 `-s .` 로 돌리면 `Ran 0 tests` exit 5 로 거부되던 것 보완).
    기본은 `.` (기존 동작 유지). 상대 경로만 계산하고 `work_dir` 밖(심볼릭 링크 포함)은 거부한다.
    """
    if work_dir is None:
        return "."
    try:
        root = Path(work_dir).resolve()
    except OSError:
        return "."
    for raw in edited_paths or ():
        if not isinstance(raw, str):
            continue
        parts = [part for part in raw.strip().replace("\\", "/").split("/") if part and part != "."]
        if not parts or ".." in parts:
            continue
        # 파일이 있는 폴더부터 루트 쪽으로 올라가며 test_*.py 가 있는 가장 가까운 디렉터리.
        for depth in range(len(parts) - 1, 0, -1):
            rel_dir = "/".join(parts[:depth])
            try:
                candidate = (root / rel_dir).resolve()
                candidate.relative_to(root)
            except (OSError, ValueError):
                continue
            try:
                if candidate.is_dir() and any(candidate.glob("test_*.py")):
                    return rel_dir
            except OSError:
                continue
    return "."


def build_profile_command(profile: str, edited_paths: Sequence[str], *,
                          work_dir: Any = None) -> Optional[List[str]]:
    """하드코딩된 안전 프로파일의 argv 를 만든다 (알 수 없으면 거부, 실행할 것 없으면 None)."""
    if profile == "python_unittest":
        start_dir = _pick_unittest_start_dir(edited_paths, work_dir)
        return ["python3", "-m", "unittest", "discover", "-s", start_dir, "-p", "test_*.py"]
    if profile == "py_compile":
        py_files = [p for p in edited_paths if p.endswith(".py")]
        if not py_files:
            return None
        return ["python3", "-m", "py_compile", *py_files]
    raise MiniCoderError(f"알 수 없는 test_profile: {profile}")


# ---------------------------------------------------------------------------
# GitHub Draft PR 클라이언트
# ---------------------------------------------------------------------------

@dataclass
class DraftPRResult:
    number: Optional[int]
    url: str
    draft: bool = True


class GitHubClient:
    """GitHub REST 로 Draft PR 만 만드는 최소 클라이언트 (GITHUB_TOKEN 필요)."""

    def __init__(self, env: Optional[Dict[str, Any]] = None, *,
                 transport: Any = None, log: Optional[Callable[[str], None]] = None,
                 api_base: str = "https://api.github.com") -> None:
        self.env = dict(env or {})
        self.token = str(self.env.get("GITHUB_TOKEN") or "").strip()
        self.transport = transport or UrllibTransport()
        self.log = log or (lambda msg: None)
        self.api_base = str(api_base or "https://api.github.com").rstrip("/")
        self.redactor = make_redactor(self.env)

    def create_draft_pr(self, repo: str, *, head: str, base: str, title: str, body: str) -> DraftPRResult:
        if not self.token:
            raise MiniCoderError("GITHUB_TOKEN 미설정 — Draft PR 을 만들 수 없음")
        repo = str(repo or "").strip()
        if not REPO_PATTERN.match(repo):
            raise MiniCoderError("저장소 형식 오류")
        if is_protected_branch(head):
            raise MiniCoderError("보호 브랜치(main/master)로 PR 금지")
        safe_body = truncate_utf8(self.redactor.redact(str(body or "")), MAX_PR_BODY_BYTES)
        safe_title = self.redactor.redact(one_line(title))[:MAX_TITLE_CHARS]
        payload = {
            "title": safe_title,
            "head": str(head),
            "base": str(base),
            "body": safe_body,
            "draft": True,  # 항상 Draft — 이 값은 바꿀 수 없다
        }
        headers = {
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/vnd.github+json",
            "Content-Type": "application/json",
            "User-Agent": f"s21-worker-mini-coder/{VERSION}",
        }
        url = f"{self.api_base}/repos/{repo}/pulls"
        try:
            resp = self.transport.request("POST", url, headers, payload, 20)
        except Exception as exc:  # 토큰·URL 이 섞일 수 있어 타입만
            raise MiniCoderError(f"GitHub API 네트워크 오류: {type(exc).__name__}") from None
        if not (200 <= int(resp.status) < 300):
            raise MiniCoderError(f"GitHub PR 생성 HTTP {int(resp.status)}")
        try:
            data = resp.json()
        except ValueError:
            raise MiniCoderError("GitHub PR 응답이 JSON 이 아님") from None
        if not isinstance(data, dict):
            raise MiniCoderError("GitHub PR 응답 형식 오류")
        if data.get("draft") is not True:
            raise MiniCoderError("Draft PR 이 아닌 응답 — 중단")
        number = data.get("number") if isinstance(data.get("number"), int) else None
        return DraftPRResult(number=number, url=str(data.get("html_url") or ""), draft=True)


# ---------------------------------------------------------------------------
# 저장소 파일 접근 (경로 가둠 · 심링크 차단)
# ---------------------------------------------------------------------------

class Workspace:
    """작업 폴더(root) 안으로 경로를 가두는 파일 접근기."""

    def __init__(self, root: Any) -> None:
        self.root = Path(root).resolve()

    def _resolve(self, relpath: str) -> Path:
        current = self.root
        for part in relpath.split("/"):
            current = current / part
            if current.is_symlink():
                raise MiniCoderError(f"심링크 경로 금지: {relpath}")
        try:
            resolved = current.resolve()
        except OSError as exc:
            raise MiniCoderError(f"경로 확인 실패: {relpath}: {type(exc).__name__}") from None
        if resolved != self.root and self.root not in resolved.parents:
            raise MiniCoderError(f"경로 이탈 금지: {relpath}")
        return resolved

    def read_text(self, relpath: str) -> str:
        target = self._resolve(relpath)
        if not target.is_file():
            raise MiniCoderError(f"파일 없음: {relpath}")
        try:
            data = target.read_bytes()
        except OSError as exc:
            raise MiniCoderError(f"파일 읽기 실패: {relpath}: {type(exc).__name__}") from None
        if b"\x00" in data[:4096]:
            raise MiniCoderError(f"바이너리 파일 편집 금지: {relpath}")
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError:
            raise MiniCoderError(f"UTF-8 텍스트가 아님: {relpath}") from None

    def write_text(self, relpath: str, content: str) -> None:
        target = self._resolve(relpath)
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
        except OSError as exc:
            raise MiniCoderError(f"파일 쓰기 실패: {relpath}: {type(exc).__name__}") from None


# ---------------------------------------------------------------------------
# LLM 계획 계약 파싱
# ---------------------------------------------------------------------------

@dataclass
class Edit:
    path: str
    search: str
    replace: str


@dataclass
class TaskPlan:
    summary: str
    edits: List[Edit]
    patch_bytes: int


def parse_llm_plan(raw_text: Any, *, max_files: int, max_patch_bytes: int,
                   allowed_prefixes: Sequence[str] = ()) -> TaskPlan:
    """LLM 응답 JSON 을 엄격 검증한다. 허용 외 필드·경로·크기는 전부 거부."""
    text = str(raw_text if raw_text is not None else "").strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if lines and lines[0].strip().startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip().startswith("```"):
            lines = lines[:-1]
        text = "\n".join(lines).strip()
    try:
        data = json.loads(text)
    except (ValueError, TypeError):
        raise MiniCoderError("LLM 응답이 JSON 이 아님") from None
    if not isinstance(data, dict):
        raise MiniCoderError("LLM 응답은 JSON 객체여야 함")
    extra = set(data.keys()) - {"summary", "edits"}
    if extra:
        raise MiniCoderError(f"허용되지 않은 필드: {', '.join(sorted(str(k) for k in extra))}")
    summary_raw = data.get("summary", "")
    if not isinstance(summary_raw, str):
        raise MiniCoderError("summary 는 문자열이어야 함")
    edits_raw = data.get("edits")
    if not isinstance(edits_raw, list) or not edits_raw:
        raise MiniCoderError("edits 가 비어 있음")
    if len(edits_raw) > max_files:
        raise MiniCoderError(f"edits 개수 초과: {len(edits_raw)} > max_files {max_files}")

    edits: List[Edit] = []
    paths = set()
    total = 0
    for idx, item in enumerate(edits_raw):
        if not isinstance(item, dict):
            raise MiniCoderError(f"edits[{idx}] 형식 오류")
        extra_keys = set(item.keys()) - {"path", "search", "replace"}
        if extra_keys:
            raise MiniCoderError(
                f"edits[{idx}] 허용되지 않은 필드: {', '.join(sorted(str(k) for k in extra_keys))}")
        path, search, replace = item.get("path"), item.get("search"), item.get("replace")
        if not isinstance(path, str) or not isinstance(search, str) or not isinstance(replace, str):
            raise MiniCoderError(f"edits[{idx}] path/search/replace 는 문자열이어야 함")
        if not search:
            raise MiniCoderError(f"edits[{idx}] search 가 비어 있음")
        normalized = validate_edit_path(path, allowed_prefixes)
        paths.add(normalized)
        if len(paths) > max_files:
            raise MiniCoderError(f"수정 파일 수 초과: {len(paths)} > max_files {max_files}")
        total += len(search.encode("utf-8")) + len(replace.encode("utf-8"))
        if total > max_patch_bytes:
            raise MiniCoderError(
                f"패치 크기 초과: {total} B > max_patch_bytes {max_patch_bytes} B")
        edits.append(Edit(path=normalized, search=search, replace=replace))
    return TaskPlan(summary=_short(summary_raw, 200), edits=edits, patch_bytes=total)


def apply_plan(workspace: Workspace, plan: TaskPlan) -> Tuple[Dict[str, str], List[str]]:
    """모든 edit 를 먼저 검증(정확히 1회 일치)한 뒤 한꺼번에 쓴다.

    반환: (원본 내용 map, 수정한 경로 목록).
    """
    originals: Dict[str, str] = {}
    updated: Dict[str, str] = {}
    for edit in plan.edits:
        path = edit.path
        if path not in updated:
            content = workspace.read_text(path)
            originals[path] = content
            updated[path] = content
        current = updated[path]
        occurrences = current.count(edit.search)
        if occurrences == 0:
            raise MiniCoderError(f"search 불일치(0회): {path}")
        if occurrences > 1:
            raise MiniCoderError(f"search 다중 일치({occurrences}회): {path}")
        updated[path] = current.replace(edit.search, edit.replace, 1)

    written: List[str] = []
    try:
        for path, content in updated.items():
            workspace.write_text(path, content)
            written.append(path)
    except MiniCoderError:
        for path in written:
            try:
                workspace.write_text(path, originals[path])
            except Exception:
                pass
        raise
    return originals, list(updated.keys())


def restore_files(workspace: Workspace, originals: Dict[str, str]) -> None:
    for path, content in originals.items():
        try:
            workspace.write_text(path, content)
        except Exception:
            pass


# ---------------------------------------------------------------------------
# §4·§5 최종 DIFF 보안 게이트 + Secret Leak 스캔 (값 미출력 · 카테고리만)
# ---------------------------------------------------------------------------

def scan_text_for_secrets(text: Any) -> List[str]:
    """문자열에서 민감정보 패턴 이름 목록을 돌려준다 — 실제 값은 절대 반환하지 않는다."""
    raw = str(text if text is not None else "")
    hits: List[str] = []
    for name, pattern in SECRET_PATTERNS:
        if pattern.search(raw) and name not in hits:
            hits.append(name)
    return hits


def scan_added_lines_for_dangerous_code(lines: Sequence[str]) -> List[str]:
    """새로 추가된 라인에서 위험 코드 패턴 이름 목록을 돌려준다."""
    names: List[str] = []
    for line in lines:
        for name, pattern in DANGEROUS_CODE_PATTERNS:
            if name not in names and pattern.search(line):
                names.append(name)
    return names


def host_is_allowed(host: str, allowed_hosts: Sequence[str]) -> bool:
    host = str(host or "").strip().lower().rstrip(".")
    if not host:
        return True
    for entry in allowed_hosts or ():
        allowed = str(entry or "").strip().lower().rstrip(".")
        if allowed.startswith("*."):
            allowed = allowed[2:]
        if allowed and (host == allowed or host.endswith("." + allowed)):
            return True
    return False


def scan_added_lines_for_urls(lines: Sequence[str],
                              allowed_hosts: Sequence[str]) -> List[str]:
    """추가 라인의 새 http(s) URL 중 허용 도메인 밖의 호스트 목록을 돌려준다(값 아님, 호스트만)."""
    blocked: List[str] = []
    for line in lines:
        for match in URL_PATTERN.finditer(line):
            try:
                host = (urlparse.urlsplit(match.group(0)).hostname or "").lower()
            except ValueError:
                continue
            if host and not host_is_allowed(host, allowed_hosts) and host not in blocked:
                blocked.append(host)
    return blocked


def _is_diff_file_header(line: str) -> bool:
    """unified diff 파일 헤더(`+++ b/` · `+++ /dev/null` · `--- a/`)만 헤더로 본다.

    추가 라인 내용이 `+`로 시작하면 diff 에서 `+++...` 가 된다(예: `++eval(input())`
    → `+++eval(input())`). `+++` 전체를 헤더로 제외하면 이런 라인이 스캔에서 빠진다.
    """
    return (line.startswith("+++ b/") or line.startswith("+++ /dev/null")
            or line.startswith("--- a/"))


def diff_added_lines(diff_text: Any) -> List[str]:
    """unified diff 문자열에서 추가(`+`) 라인만 뽑는다(파일 헤더만 제외)."""
    lines: List[str] = []
    for line in str(diff_text or "").splitlines():
        if _is_diff_file_header(line):
            continue
        if line.startswith("+"):
            lines.append(line[1:])
    return lines


def build_added_lines_map(originals: Dict[str, str],
                          updated: Dict[str, str]) -> Tuple[Dict[str, List[str]], int, int]:
    """원본 vs 수정본의 unified diff(difflib) → 파일별 추가 라인 + (added, removed) 개수."""
    added_map: Dict[str, List[str]] = {}
    added_total = 0
    removed_total = 0
    for path, before in originals.items():
        after = updated.get(path, before)
        diff = list(difflib.unified_diff(str(before).splitlines(), str(after).splitlines(),
                                         fromfile=f"a/{path}", tofile=f"b/{path}",
                                         lineterm="", n=0))
        file_added: List[str] = []
        for line in diff:
            if _is_diff_file_header(line):
                continue
            if line.startswith("+"):
                file_added.append(line[1:])
                added_total += 1
            elif line.startswith("-"):
                removed_total += 1
        added_map[path] = file_added
    return added_map, added_total, removed_total


def run_diff_security_scan(findings: List[Dict[str, Any]], *, originals: Dict[str, str],
                           updated: Dict[str, str], edited_paths: Sequence[str],
                           git_diff_text: Any = None,
                           allowed_hosts: Sequence[str] = DEFAULT_ALLOWED_URL_HOSTS,
                           max_changed_files: int = DEFAULT_MAX_CHANGED_FILES,
                           max_changed_lines: int = DEFAULT_MAX_CHANGED_LINES,
                           stage: str = "final") -> List[Dict[str, Any]]:
    """최종 DIFF 보안 스캔 — 민감정보 · 위험 코드 · 신규 외부 URL · 변경량 상한.

    findings 를 제자리(in-place)로 보충해서 돌려준다. 항목에는 카테고리와 패턴 이름만 담는다.
    """
    added_map, added_total, removed_total = build_added_lines_map(originals, updated)
    all_added: List[str] = []
    for path in originals:
        all_added.extend(added_map.get(path, []))
    # git diff 출력이 함께 있으면 그것도 추가 라인으로 간주해 스캔한다(중복은 무시).
    git_added = diff_added_lines(git_diff_text)
    for line in git_added:
        if line not in all_added:
            all_added.append(line)
    changed_paths = list(dict.fromkeys(list(edited_paths) + list(originals.keys())))
    changed = len(changed_paths)
    if changed > max_changed_files:
        findings.append({"category": "change_size", "stage": stage,
                         "detail": f"files {changed} > {max_changed_files}"})
    if (added_total + removed_total) > max_changed_lines:
        findings.append({"category": "change_size", "stage": stage,
                         "detail": f"lines {added_total + removed_total} > {max_changed_lines}"})
    secret_names: List[str] = []
    for line in all_added:
        for name in scan_text_for_secrets(line):
            if name not in secret_names:
                secret_names.append(name)
    if secret_names:
        findings.append({"category": "secret", "stage": stage, "patterns": secret_names})
    danger_names = scan_added_lines_for_dangerous_code(all_added)
    if danger_names:
        findings.append({"category": "dangerous_code", "stage": stage,
                         "patterns": danger_names})
    blocked_hosts = scan_added_lines_for_urls(all_added, allowed_hosts)
    if blocked_hosts:
        findings.append({"category": "external_url", "stage": stage,
                         "hosts": blocked_hosts})
    return findings


def scan_outputs_for_secrets(outputs: Dict[str, Any]) -> List[Dict[str, Any]]:
    """§5 GitHub 작업 전 검사 대상(PR 본문·제목·커밋 메시지·LLM 출력·로그)의 secret 스캔."""
    findings: List[Dict[str, Any]] = []
    for label, text in (outputs or {}).items():
        names = scan_text_for_secrets(text)
        if names:
            findings.append({"category": "secret", "stage": "output",
                             "patterns": names, "target": str(label)})
    return findings


def security_block_message(findings: Sequence[Dict[str, Any]]) -> str:
    """차단 메시지 — 실제 secret 값 없이 카테고리만. 항상 3줄 형식."""
    if not findings:
        return ""
    first = findings[0]
    category = first.get("category")
    if category == "secret":
        detail = "Potential secret detected."
    elif category == "external_url":
        hosts = first.get("hosts") or []
        detail = "Unknown external URL detected" + (f": {_short(', '.join(hosts), 80)}" if hosts else ".")
    elif category == "dangerous_code":
        names = first.get("patterns") or []
        detail = "Unsafe code change detected" + (f": {_short(', '.join(names), 80)}" if names else ".")
    elif category == "change_size":
        detail = f"Change too large: {_short(first.get('detail', ''), 80)}"
    elif category == "unexpected_file":
        detail = f"Unexpected file detected: {_short(first.get('detail', ''), 80)}"
    else:
        detail = "Potential secret detected."
    return f"{SECURITY_BLOCK_TITLE}\n{detail}\n{SECURITY_BLOCK_FOOTER}"


# ---------------------------------------------------------------------------
# 브랜치 이름 · PR 본문
# ---------------------------------------------------------------------------

def _slugify(value: Any, limit: int = 24) -> str:
    text = unicodedata.normalize("NFKD", str(value or ""))
    ascii_text = text.encode("ascii", "ignore").decode("ascii").lower()
    slug = re.sub(r"[^a-z0-9]+", "-", ascii_text).strip("-")
    return slug[:limit].strip("-")


def make_branch_name(prefix: str, summary: Any, alias: Any, now_ts: float) -> str:
    prefix = str(prefix or "").strip()
    if (not prefix or not BRANCH_PATTERN.match(prefix) or ".." in prefix
            or is_protected_branch(prefix) or prefix.startswith(("-", "/"))):
        raise MiniCoderError("branch_prefix 설정 오류")
    slug = _slugify(summary) or _slugify(alias) or "task"
    stamp = datetime.fromtimestamp(float(now_ts), KST).strftime("%Y%m%d-%H%M%S")
    branch = f"{prefix}{slug}-{stamp}"
    if len(branch) > 120:
        branch = branch[:120].rstrip("-./")
    if is_protected_branch(branch) or not branch.startswith(prefix) or ".." in branch:
        raise MiniCoderError("생성된 브랜치 이름이 허용 범위를 벗어남")
    return branch


def build_pr_body(*, repo: str, alias: str, instruction: Any, summary: Any,
                  edited_paths: Sequence[str], profile: str, branch: str) -> str:
    files = ", ".join(f"`{p}`" for p in edited_paths)
    lines = [
        "## s21-worker 미니 코더 (Draft)",
        "",
        f"- 저장소: `{repo}` (별칭 `{alias}`)",
        f"- 지시문: {_short(instruction, 300)}",
        f"- 요약: {_short(summary, 200)}",
        f"- 수정 파일 ({len(edited_paths)}): {files}",
        f"- 검증: `{profile}` 통과",
        f"- 브랜치: `{branch}`",
        "",
        "🤖 s21-worker mini coder — 사람 검토 후 병합하세요.",
    ]
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# MiniCoder
# ---------------------------------------------------------------------------

class MiniCoder:
    """`/task` 명령 처리기 — 가드 검증 · LLM 계획 · 편집 · 테스트 · Draft PR."""

    def __init__(self, env: Optional[Dict[str, Any]] = None, config: Any = None, *,
                 base_dir: Any = None, state: Optional[Dict[str, Any]] = None,
                 llm_client: Any = None, transport: Any = None,
                 now_fn: Optional[Callable[[], float]] = None,
                 log: Optional[Callable[[str], None]] = None,
                 runner: Optional[Runner] = None,
                 github_client: Any = None,
                 save_fn: Optional[Callable[[], None]] = None) -> None:
        self.env: Dict[str, Any] = dict(env or {})
        self.base_dir = Path(base_dir) if base_dir else Path.cwd()
        self.state: Dict[str, Any] = state if isinstance(state, dict) else {}
        self.llm_client = llm_client
        self.transport = transport
        self.now_fn = now_fn or time.time
        self.log = log or (lambda msg: None)
        self.runner: Runner = runner or SubprocessRunner()
        self.github_client = github_client or GitHubClient(
            self.env, transport=transport, log=self.log)
        self.save_fn = save_fn or (lambda: None)
        self.redactor = make_redactor(self.env)
        api_key = getattr(getattr(llm_client, "config", None), "api_key", None)
        if api_key:
            self.redactor.add(api_key)
        self.settings = build_settings(config)
        self._ensure_state()

    # ------------------------------------------------------------------ 상태

    def _ensure_state(self) -> None:
        dc = self.state.get("daily_count")
        if not isinstance(dc, dict):
            self.state["daily_count"] = {"date": None, "count": 0}
        elif not isinstance(dc.get("count"), int) or isinstance(dc.get("count"), bool):
            dc["count"] = 0
        if "last_task" not in self.state:
            self.state["last_task"] = None

    def _now(self) -> float:
        return float(self.now_fn())

    def _today(self) -> str:
        return datetime.fromtimestamp(self._now(), KST).strftime("%Y-%m-%d")

    def _daily_count(self, today: str) -> int:
        dc = self.state.get("daily_count")
        if not isinstance(dc, dict) or dc.get("date") != today:
            return 0
        count = dc.get("count")
        if isinstance(count, bool) or not isinstance(count, int) or count < 0:
            return 0
        return count

    def _record_daily_count(self, today: str, count: int) -> None:
        self.state["daily_count"] = {"date": today, "count": int(count)}
        self.state["last_task"] = {"date": today, "count": int(count)}
        try:
            self.save_fn()
        except Exception:
            pass

    # ------------------------------------------------------------------ 유틸

    def redact(self, value: Any) -> str:
        return self.redactor.redact(str(value if value is not None else ""))

    def sync_context(self, *, env: Optional[Dict[str, Any]] = None,
                     log: Optional[Callable[[str], None]] = None,
                     llm_client: Any = None) -> None:
        """`/setkey`·`handle_task` 뒤 최신 env·log·LLM 클라이언트로 redactor 를 재구성한다."""
        if env is not None:
            self.env = dict(env)
        if log is not None:
            self.log = log
        if llm_client is not None:
            self.llm_client = llm_client
        self.redactor = make_redactor(self.env)
        api_key = getattr(getattr(self.llm_client, "config", None), "api_key", None)
        if api_key:
            self.redactor.add(api_key)
        client = self.github_client
        if isinstance(client, GitHubClient):
            if env is not None:
                client.env = dict(self.env)
                client.token = str(self.env.get("GITHUB_TOKEN") or "").strip()
            if log is not None:
                client.log = log
            client.redactor = make_redactor(self.env)
            if client.token:
                client.redactor.add(client.token)

    def is_enabled(self) -> bool:
        return bool(self.settings.get("enabled"))

    def _llm_available(self) -> bool:
        client = self.llm_client
        if client is None:
            return False
        try:
            return bool(client.enabled)
        except Exception:
            return False

    @staticmethod
    def _two(line1: Any, line2: Any) -> str:
        return f"{one_line(line1)}\n{one_line(line2)}"

    def _fail(self, alias: Any, stage: Any, reason: Any) -> str:
        return self._two(
            f"❌ 미니 코더 실패 — {_short(alias, 40)}: {one_line(stage)}",
            f"{_short(reason, 220)} · 커밋/푸시/PR 안 함",
        )

    # ------------------------------------------------------------------ 명령

    def handle_command(self, arg: Any) -> str:
        """텔레그램 `/task <인자 전체>` → 응답 텍스트(2줄 사용법/상태/결과)."""
        text = str(arg or "").strip()
        if not text:
            return self.redact(USAGE_TEXT)
        if text.lower() == "status":
            return self.redact(self.status_text())
        parts = text.split(None, 1)
        if len(parts) < 2 or not parts[1].strip():
            return self.redact(USAGE_TEXT)
        alias = parts[0]
        instruction = parts[1].strip()
        try:
            reply = self.run_task(alias, instruction)
        except MiniCoderError as exc:
            reply = self._fail(alias, "차단", str(exc))
        except Exception as exc:  # 어떤 경우에도 봇 핸들러가 크래시하지 않게
            self.log(f"[WARN] mini_coder: {type(exc).__name__}")
            reply = self._fail(alias, "오류", type(exc).__name__)
        return self.redact(reply)

    def status_text(self) -> str:
        s = self.settings
        today = self._today()
        count = self._daily_count(today)
        state1 = "활성" if s["enabled"] else "비활성"
        llm = "활성" if self._llm_available() else "비활성"
        repos = ", ".join(sorted(s["allowed_repos"].keys())) or "없음"
        line1 = (f"🤖 미니 코더: {state1} (mini_coder.enabled="
                 f"{'true' if s['enabled'] else 'false'}) · LLM: {llm}")
        line2 = f"오늘({today}) 작업 {count}/{s['max_tasks_per_day']}회 · 허용 저장소: {repos}"
        return self._two(line1, line2)

    # ------------------------------------------------------------------ 작업

    def _work_dir(self, alias: str, repo_entry: Dict[str, Any]) -> Path:
        raw = str(repo_entry.get("work_dir") or "").strip()
        if raw:
            path = Path(raw)
            return path if path.is_absolute() else (self.base_dir / path)
        return self.base_dir / "mini_coder_work" / alias

    def _prepare_workspace(self, work_dir: Path, repo: str, base_branch: str,
                           timeout: float) -> Optional[str]:
        """작업 폴더를 기준 브랜치 상태로 맞춘다. 문제가 있으면 사유 문자열."""
        if not work_dir.exists():
            try:
                work_dir.parent.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                return f"작업 폴더 생성 실패: {type(exc).__name__}"
            clone = ["git", "clone", "--quiet", "--depth", "1", "--branch", base_branch,
                     f"https://github.com/{repo}.git", str(work_dir)]
            res = self.runner.run(clone, cwd=str(work_dir.parent), timeout=timeout)
            if not res.ok:
                return f"git clone exit {res.returncode}"
            if not work_dir.is_dir():
                return "작업 폴더 없음"
            return None
        if not work_dir.is_dir():
            return "작업 폴더가 디렉터리가 아님"
        res = self.runner.run(
            ["git", "-C", str(work_dir), "fetch", "--quiet", "origin", base_branch],
            cwd=str(work_dir), timeout=timeout)
        if not res.ok:
            return f"git fetch exit {res.returncode}"
        res = self.runner.run(
            ["git", "-C", str(work_dir), "checkout", "--quiet", "-B", base_branch,
             f"origin/{base_branch}"],
            cwd=str(work_dir), timeout=timeout)
        if not res.ok:
            return f"기준 브랜치 checkout exit {res.returncode}"
        return None

    def _git_status_lines(self, work_dir: Path, timeout: float) -> List[str]:
        """`git status --porcelain` 결과 줄 목록 (실패 시 빈 목록)."""
        try:
            res = self.runner.run(["git", "-C", str(work_dir), "status", "--porcelain"],
                                  cwd=str(work_dir), timeout=timeout)
        except Exception:
            return []
        if not res.ok:
            return []
        return [line for line in str(res.stdout or "").splitlines() if line.strip()]

    def _cleanup_branch(self, work_dir: Path, branch: str, base_branch: str,
                        timeout: float) -> None:
        """커밋·푸시 실패 시 임시 브랜치 정리 — 기준 브랜치로 돌아가고 만든 브랜치를 지운다."""
        if is_protected_branch(branch) or not branch.startswith(self.settings.get("branch_prefix", "")):
            return
        try:
            self.runner.run(
                ["git", "-C", str(work_dir), "checkout", "--quiet", base_branch],
                cwd=str(work_dir), timeout=timeout)
            self.runner.run(
                ["git", "-C", str(work_dir), "branch", "-D", branch],
                cwd=str(work_dir), timeout=timeout)
        except Exception:
            pass

    def _collect_context(self, workspace: Workspace, prefixes: Sequence[str]) -> str:
        root = workspace.root
        blocks: List[str] = []
        total = 0
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)
            for name in sorted(filenames):
                fp = Path(dirpath) / name
                rel = fp.relative_to(root).as_posix()
                try:
                    validate_edit_path(rel, prefixes)
                except MiniCoderError:
                    continue
                if fp.is_symlink():
                    continue
                try:
                    if fp.stat().st_size > MAX_FILE_READ_BYTES:
                        continue
                    data = fp.read_bytes()
                except OSError:
                    continue
                if b"\x00" in data[:4096]:
                    continue
                try:
                    content = data.decode("utf-8")
                except UnicodeDecodeError:
                    continue
                content = self.redact(content)[:PER_FILE_CHARS]
                block = f"### FILE: {rel}\n{content}\n"
                remaining = MAX_CONTEXT_CHARS - total
                if remaining <= 200:
                    return "".join(blocks)
                if len(block) > remaining:
                    block = block[:remaining]
                blocks.append(block)
                total += len(block)
                if len(blocks) >= MAX_CONTEXT_FILES or total >= MAX_CONTEXT_CHARS:
                    return "".join(blocks)
        return "".join(blocks) if blocks else "(표시할 텍스트 파일 없음)\n"

    def _build_prompt(self, alias: str, repo: str, instruction: str,
                      settings: Dict[str, Any], workspace: Workspace) -> str:
        prefixes = settings["allowed_path_prefixes"]
        context = self._collect_context(workspace, prefixes)
        prefix_note = ", ".join(prefixes) if prefixes else "(제한 없음 — 단, 차단 경로는 항상 금지)"
        prompt = (
            f"저장소: {repo} (별칭 {alias})\n"
            f"지시문: {self.redact(_short(instruction, MAX_INSTRUCTION_CHARS))}\n\n"
            "아래 스키마의 JSON 객체 하나만 출력하세요(코드펜스·설명 금지):\n"
            '{"summary": "한 줄 요약", "edits": [{"path": "상대경로", '
            '"search": "원문에서 정확히 한 번 일치하는 문자열", "replace": "바꿀 문자열"}]}\n'
            "규칙:\n"
            f"- edits 최대 {settings['max_files']}개, search+replace 합계 최대 "
            f"{settings['max_patch_bytes']} 바이트\n"
            f"- 허용 경로 prefix: {prefix_note}\n"
            "- 금지 경로: .env, .env.*, .git/, .github/workflows/, AndroidManifest.xml, "
            "signing/, *.keystore, *.jks, *.pem, *.key, security.py, setkey.py, mini_coder.py, "
            "worker.py, telegram_bot.py, secrets, 절대 경로, .., 심링크\n"
            "- 셸 명령·실행 코드(eval/exec/subprocess/shell=True/curl/wget/chmod/base64/동적 import) "
            "추가 금지. 허용 도메인 밖의 새 외부 URL 추가 금지. 정확한 문자열 치환만 허용합니다.\n"
            "- 비밀값(토큰·키)을 출력하거나 파일에 넣지 마세요.\n\n"
            "현재 파일:\n"
            f"{context}"
        )
        return prompt[:MAX_PROMPT_CHARS]

    def run_task(self, alias: str, instruction: str) -> str:
        settings = self.settings
        alias = str(alias or "").strip()
        instruction = _short(instruction, MAX_INSTRUCTION_CHARS)

        # 1) 활성 · LLM · 허용 저장소 · 일일 상한 (모두 fail-closed)
        if not settings["enabled"]:
            return self._two(
                "⚠️ 미니 코더 비활성 — 아직 켜지 않았습니다 (기본 enabled=false).",
                "켜려면 config.json 의 mini_coder.enabled=true · allowed_repos 등록 · "
                ".env LLM_API_KEY 설정.",
            )
        if not self._llm_available():
            return self._two(
                "⚠️ 미니 코더 대기 — LLM_API_KEY 가 없어 LLM 을 호출하지 않았습니다.",
                ".env 에 LLM_API_KEY 를 넣으면 /task <repo_alias> <지시문> 이 동작합니다.",
            )
        repo_entry = settings["allowed_repos"].get(alias)
        if repo_entry is None:
            return self._two(
                f"⛔ 미니 코더 거부 — 허용되지 않은 저장소 별칭: {_short(alias, 40)}",
                "config.json mini_coder.allowed_repos 에 등록된 별칭만 허용합니다.",
            )
        today = self._today()
        used = self._daily_count(today)
        if used >= settings["max_tasks_per_day"]:
            return self._two(
                f"⛔ 미니 코더 한도 초과 — 오늘({today}) "
                f"{used}/{settings['max_tasks_per_day']}회 사용.",
                "내일(KST 00:00) 자동 리셋됩니다. max_tasks_per_day 로 조정할 수 있습니다.",
            )

        repo = repo_entry["repo"]
        profile = repo_entry["test_profile"]
        base_branch = repo_entry["base_branch"]
        work_dir = self._work_dir(alias, repo_entry)
        timeout = float(settings["timeout_seconds"])

        # 2) 작업 폴더 준비 (전용 work_dir, 기준 브랜치로 맞춤)
        prep_error = self._prepare_workspace(work_dir, repo, base_branch, timeout)
        if prep_error:
            return self._fail(alias, "작업 폴더 준비 실패", prep_error)
        workspace = Workspace(work_dir)
        baseline_status = self._git_status_lines(work_dir, timeout)

        # 3) 프롬프트 작성 + 일일 카운트 소비(LLM 호출 직전)
        prompt = self._build_prompt(alias, repo, instruction, settings, workspace)
        self._record_daily_count(today, used + 1)

        # 4) LLM 호출 (coding budget — complete_with_task 가 있으면 적용, 테스트 목은 legacy 경로)
        try:
            complete_with_task = getattr(self.llm_client, "complete_with_task", None)
            if callable(complete_with_task):
                raw = complete_with_task("coding", prompt, system=SYSTEM_PROMPT)
            else:
                raw = self.llm_client.complete(prompt, system=SYSTEM_PROMPT)
        except Exception as exc:
            exc_message = self.redact(str(exc))
            detail = f"{type(exc).__name__}: {exc_message}" if exc_message else type(exc).__name__
            self.log(f"[mini_coder] llm failed: {alias}: {type(exc).__name__}")
            return self._fail(alias, "LLM 호출 실패", detail)

        # 5) 계획 엄격 검증 (허용 외 필드·차단 경로·크기 초과 거부)
        try:
            plan = parse_llm_plan(
                raw, max_files=settings["max_files"],
                max_patch_bytes=settings["max_patch_bytes"],
                allowed_prefixes=settings["allowed_path_prefixes"])
        except MiniCoderError as exc:
            return self._fail(alias, "계획 거부", str(exc))
        summary = plan.summary or _short(instruction, 120)

        # 6) 편집 적용 (전 edits 검증 후 일괄 쓰기)
        try:
            originals, edited_paths = apply_plan(workspace, plan)
        except MiniCoderError as exc:
            return self._fail(alias, "편집 거부", str(exc))

        # 6.5) FINAL SECURITY SCAN — git diff 생성 → 민감정보·위험코드·신규 외부 URL·변경량 검사
        def _current_contents() -> Dict[str, str]:
            out: Dict[str, str] = {}
            for path in edited_paths:
                try:
                    out[path] = workspace.read_text(path)
                except MiniCoderError:
                    out[path] = originals.get(path, "")
            return out

        def _scan(stage: str) -> List[Dict[str, Any]]:
            git_res = self.runner.run(
                ["git", "-C", str(work_dir), "diff", "--no-color", "--unified=0"],
                cwd=str(work_dir), timeout=timeout)
            git_diff = git_res.stdout if git_res.ok else ""
            findings = run_diff_security_scan(
                [], originals=originals, updated=_current_contents(),
                edited_paths=edited_paths, git_diff_text=git_diff,
                allowed_hosts=settings.get("allowed_url_hosts") or DEFAULT_ALLOWED_URL_HOSTS,
                max_changed_files=int(settings.get("max_changed_files", DEFAULT_MAX_CHANGED_FILES)),
                max_changed_lines=int(settings.get("max_changed_lines", DEFAULT_MAX_CHANGED_LINES)),
                stage=stage)
            # git status — 편집 대상 외 새 변경·임시 파일(generated/temporary files) 검사
            unexpected: List[str] = []
            for line in self._git_status_lines(work_dir, timeout):
                if line in baseline_status:
                    continue
                path = line[3:].strip() if len(line) > 3 else ""
                if not path or path in edited_paths:
                    continue
                unexpected.append(line)
            if unexpected:
                names: List[str] = []
                for line in unexpected:
                    for name in scan_text_for_secrets(line):
                        if name not in names:
                            names.append(name)
                if names:
                    findings.append({"category": "secret", "stage": stage, "patterns": names})
                else:
                    findings.append({"category": "unexpected_file", "stage": stage,
                                     "detail": _short(unexpected[0], 80)})
            return findings

        def _block(findings: List[Dict[str, Any]], stage: str) -> str:
            restore_files(workspace, originals)
            kinds = ",".join(sorted({str(f.get("category")) for f in findings}))
            self.log(f"[mini_coder] security block: {alias}: stage={stage} kinds={kinds}")
            return security_block_message(findings)

        final_findings = _scan("final")
        if final_findings:
            return _block(final_findings, "final")

        # 7) 검증 게이트 (하드코딩 프로파일만, shell=False)
        argv = build_profile_command(profile, edited_paths, work_dir=work_dir)
        test_note = profile if argv is not None else "py_compile(대상 없음)"
        if argv is not None:
            result = self.runner.run(argv, cwd=str(work_dir), timeout=timeout)
            if not result.ok:
                restore_files(workspace, originals)
                combined = f"{result.stdout or ''}\n{result.stderr or ''}"
                tail = _tail(self.redact(combined), 220)
                reason = f"{profile} exit {result.returncode}" + (f" · {tail}" if tail else "")
                self.log(
                    f"[mini_coder] verification failed: {alias}: {profile} exit {result.returncode}")
                return self._two(
                    f"❌ 미니 코더 실패 — {alias}: 검증 테스트 실패",
                    f"{reason} · 커밋/푸시/PR 안 함 (수정 원복)",
                )

        # 7.5) SECOND SECURITY SCAN — 테스트 실행 뒤 다시 DIFF 검사 (변조·부산물 차단)
        second_findings = _scan("second")
        if second_findings:
            return _block(second_findings, "second")

        # 8) 새 브랜치 → 커밋 → 푸시 (main/master 직접 금지)
        try:
            branch = make_branch_name(settings["branch_prefix"], summary, alias, self._now())
        except MiniCoderError as exc:
            restore_files(workspace, originals)
            return self._fail(alias, "브랜치 이름 거부", str(exc))
        if is_protected_branch(branch) or not branch.startswith(settings["branch_prefix"]):
            restore_files(workspace, originals)
            return self._fail(alias, "브랜치 보호", "보호 브랜치(main/master)에는 커밋·푸시하지 않습니다.")

        commit_msg = _short(self.redact(f"s21-task: {summary}"), 120)
        steps = [
            ("브랜치 생성 실패",
             ["git", "-C", str(work_dir), "checkout", "--quiet", "-b", branch]),
            ("스테이징 실패",
             ["git", "-C", str(work_dir), "add", "--", *edited_paths]),
            ("커밋 실패",
             ["git", "-C", str(work_dir), "-c", "user.name=s21-worker",
              "-c", "user.email=s21-worker@users.noreply.github.com",
              "commit", "--quiet", "-m", commit_msg]),
        ]
        for stage, git_argv in steps:
            res = self.runner.run(git_argv, cwd=str(work_dir), timeout=timeout)
            if not res.ok:
                tail = _tail(self.redact(f"{res.stdout or ''}\n{res.stderr or ''}"), 200)
                restore_files(workspace, originals)
                self._cleanup_branch(work_dir, branch, base_branch, timeout)
                return self._fail(alias, stage, f"exit {res.returncode}" + (f" · {tail}" if tail else ""))

        # 푸시 직전 하드 가드 재확인
        if is_protected_branch(branch) or not branch.startswith(settings["branch_prefix"]):
            restore_files(workspace, originals)
            self._cleanup_branch(work_dir, branch, base_branch, timeout)
            return self._fail(alias, "브랜치 보호", "보호 브랜치(main/master) 푸시 금지")
        res = self.runner.run(
            ["git", "-C", str(work_dir), "push", "origin", branch],
            cwd=str(work_dir), timeout=timeout)
        if not res.ok:
            tail = _tail(self.redact(f"{res.stdout or ''}\n{res.stderr or ''}"), 200)
            restore_files(workspace, originals)
            self._cleanup_branch(work_dir, branch, base_branch, timeout)
            return self._fail(alias, "브랜치 푸시 실패", f"exit {res.returncode}" + (f" · {tail}" if tail else ""))

        files_note = f"파일 {len(edited_paths)}개 수정 · 테스트 {test_note} 통과"
        if not settings["open_draft_pr"]:
            return self._two(
                f"✅ 미니 코더 완료 — {alias}: {_short(summary, 120)}",
                f"브랜치 {branch} 푸시 완료 · {files_note} · Draft PR 생략(open_draft_pr=false)",
            )

        # 9) 항상 Draft PR 만 (본문 ≤ 1,500 B) — 생성 전 최종 Secret Leak 스캔
        title = self.redact(_short(f"[s21-task] {summary} ({alias})", MAX_TITLE_CHARS))
        body = build_pr_body(
            repo=repo, alias=alias, instruction=instruction, summary=summary,
            edited_paths=edited_paths, profile=profile, branch=branch)
        body = truncate_utf8(self.redact(body), MAX_PR_BODY_BYTES)
        output_findings = scan_outputs_for_secrets({
            "pr_body": body, "pr_title": title, "commit_message": commit_msg,
            "llm_output": self.redact(raw),
        })
        if output_findings:
            restore_files(workspace, originals)
            self._cleanup_branch(work_dir, branch, base_branch, timeout)
            self.log(f"[mini_coder] security block: {alias}: stage=output")
            return security_block_message(output_findings)
        try:
            pr = self.github_client.create_draft_pr(
                repo=repo, head=branch, base=base_branch, title=title, body=body)
        except Exception as exc:
            self.log(f"[mini_coder] pr failed: {alias}: {type(exc).__name__}")
            detail = " ".join(p for p in (type(exc).__name__, one_line(exc)) if p)
            return self._two(
                f"⚠️ 미니 코더 부분 완료 — {alias}: 브랜치 {branch} 푸시됨 · Draft PR 생성 실패",
                f"{_short(self.redact(detail), 200)} · 수동으로 PR 을 확인하세요.",
            )
        if getattr(pr, "draft", False) is not True:
            return self._two(
                f"⚠️ 미니 코더 부분 완료 — {alias}: 브랜치 {branch} 푸시됨 · Draft 가 아닌 PR 응답",
                "Draft PR 만 허용합니다 — 수동 확인 후 닫으세요.",
            )
        number = getattr(pr, "number", None)
        url = str(getattr(pr, "url", "") or "")
        pr_label = f"Draft PR #{number}" if isinstance(number, int) else "Draft PR"
        self.log(f"[mini_coder] done: {alias} branch={branch} pr={number}")
        return self._two(
            f"✅ 미니 코더 완료 — {alias}: {_short(summary, 120)}",
            f"{pr_label} {url} · {files_note}",
        )

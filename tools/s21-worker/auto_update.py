#!/usr/bin/env python3
"""auto_update.py — s21-worker 안전 자동 업데이트 (표준 라이브러리만, pip 0).

까비 2026-12-25 04:19 검수 요구 3종을 모두 반영했다.
1. 기본값 `auto_update.enabled=false` — 켜지 않으면 아무 것도 하지 않는다.
2. 매니페스트의 고정 릴리스 태그/커밋 SHA(`ref`)를 **항상 필수**로 검증한다
   (`pinned_ref` 설정 여부와 무관). `zip_url` 경로에 그 ref 가 실제로 들어 있는지도 확인하고,
   `pinned_ref` 를 설정하면 manifest.ref 와 정확히 같아야 한다.
3. 버전 다운그레이드 차단 — 원격 버전이 현재보다 낮으면 `force` 여도 적용하지 않는다.
4. 업그레이드 실패/롤백 후 1시간 재시도 쿨다운(`rollback_cooldown_seconds: 3600`).
5. zip 내부 `VERSION` 파일(루트 또는 단일 최상위 폴더)이 있으면 앞뒤 공백을 제거한 값이
   `manifest.version` 과 정확히 같아야 한다. 없으면 기존(legacy) zip 호환을 위해 허용하지만,
   불일치는 적용 전에 거부하고 실패 쿨다운을 기록한다.

공통 보호 장치
- HTTPS + allow_hosts + SSRF 가드(DNS 포함) + 리다이렉트 매 홉 검증(최대 3회)
- zip SHA-256 정확 일치 필수
- 임시 폴더에서 `python -m unittest` 통과 후에만 교체 (비밀 환경변수 제거)
- 원자적 교체(tmp → os.replace) + 실패 시 롤백
- `.env`, `config.json`, `state.json`, `auto_update_state.json`(+`commands.json`)은
  zip 에 들어 있어도 절대 덮어쓰지 않는다.
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple
from urllib import parse as urlparse

from security import (
    SSRFBlocked, SecurityError, UrllibTransport, normalize_allow_hosts,
    validate_public_url,
)
from storage import atomic_write_json, load_json_state

AUTOUPDATE_VERSION = "2.0.0"

DEFAULT_ALLOW_HOSTS: List[str] = [
    "raw.githubusercontent.com",
    "github.com",
    "objects.githubusercontent.com",
    "narcion-spec.github.io",
    "narcionv-dev.github.io",
]

DEFAULT_AUTO_UPDATE: Dict[str, Any] = {
    "enabled": False,
    "manifest_url": "",
    "pinned_ref": "",
    "check_interval_seconds": 300,
    "allow_hosts": list(DEFAULT_ALLOW_HOSTS),
    "verify_tests": True,
    "test_timeout_seconds": 120,
    "request_timeout_seconds": 30,
    "max_redirects": 3,
    "rollback_cooldown_seconds": 3600,
}

# zip 에 포함되어 있더라도 절대 덮어쓰지 않는 파일 (사용자 설정·비밀값·상태·제어판)
PROTECTED_FILES: Tuple[str, ...] = (
    ".env",
    "config.json",
    "state.json",
    "state.json.corrupt",
    "auto_update_state.json",
    "commands.json",
)

AUTO_UPDATE_STATE_FILE = "auto_update_state.json"
ENTRY_VERSION_FILE = "worker.py"

MAX_MANIFEST_BYTES = 256 * 1024
MAX_ZIP_BYTES = 20 * 1024 * 1024
MAX_EXTRACT_BYTES = 40 * 1024 * 1024
MAX_EXTRACT_FILES = 400
SHA256_PATTERN = re.compile(r"^[0-9a-fA-F]{64}$")
COMMIT_SHA_PATTERN = re.compile(r"^[0-9a-fA-F]{7,40}$")
TAG_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


class UpdateError(Exception):
    """자동 업데이트 실패. 민감한 정보를 메시지에 담지 않는다."""


class UpdateConfigError(Exception):
    """auto_update 설정 오류."""


@dataclass
class UpdateResult:
    status: str
    message: str
    current_version: str
    remote_version: Optional[str] = None
    applied: bool = False
    changed_files: List[str] = field(default_factory=list)
    cooldown_until: Optional[float] = None


# ---------------------------------------------------------------------------
# 설정 / 버전 / ref / URL 검증
# ---------------------------------------------------------------------------

def parse_version(text: Any) -> Tuple[int, ...]:
    if not isinstance(text, str):
        raise ValueError("version must be a string")
    value = text.strip()
    if value.lower().startswith("v"):
        value = value[1:]
    parts = value.split(".")
    if not (1 <= len(parts) <= 4) or not all(part.isdigit() for part in parts):
        raise ValueError(f"invalid version: {text!r}")
    return tuple(int(part) for part in parts)


def compare_versions(a: Any, b: Any) -> int:
    pa = list(parse_version(a))
    pb = list(parse_version(b))
    width = max(len(pa), len(pb))
    pa.extend([0] * (width - len(pa)))
    pb.extend([0] * (width - len(pb)))
    if pa > pb:
        return 1
    if pa < pb:
        return -1
    return 0


def normalize_version(text: Any) -> str:
    value = str(text).strip()
    if value.lower().startswith("v"):
        value = value[1:]
    return value


def validate_ref(value: Any, *, field_name: str = "ref") -> str:
    """고정 릴리스 태그 또는 커밋 SHA(7~40 hex)를 검증한다."""
    if not isinstance(value, str):
        raise UpdateError(f"manifest.{field_name} must be a string")
    text = value.strip()
    if not text:
        raise UpdateError(f"manifest.{field_name} is empty")
    if COMMIT_SHA_PATTERN.match(text):
        return text.lower()
    if ".." not in text and TAG_PATTERN.match(text):
        return text
    raise UpdateError(f"manifest.{field_name} is not a valid tag or commit SHA")


def load_auto_update_config(config: Dict[str, Any]) -> Dict[str, Any]:
    raw = config.get("auto_update", {})
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise UpdateConfigError("config.auto_update must be an object")
    cfg: Dict[str, Any] = dict(DEFAULT_AUTO_UPDATE)
    cfg.update(raw)

    if not isinstance(cfg.get("enabled"), bool):
        raise UpdateConfigError("auto_update.enabled must be true/false")
    if not isinstance(cfg.get("manifest_url"), str):
        raise UpdateConfigError("auto_update.manifest_url must be a string")
    cfg["manifest_url"] = cfg["manifest_url"].strip()

    pinned_ref = cfg.get("pinned_ref", "")
    if pinned_ref is None:
        pinned_ref = ""
    if not isinstance(pinned_ref, str):
        raise UpdateConfigError("auto_update.pinned_ref must be a string")
    cfg["pinned_ref"] = pinned_ref.strip()

    for key, minimum in (("check_interval_seconds", 10), ("test_timeout_seconds", 1),
                         ("request_timeout_seconds", 1), ("rollback_cooldown_seconds", 0)):
        value = cfg.get(key)
        if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
            raise UpdateConfigError(f"auto_update.{key} must be an integer >= {minimum}")
    max_redirects = cfg.get("max_redirects")
    if isinstance(max_redirects, bool) or not isinstance(max_redirects, int) or not (0 <= max_redirects <= 10):
        raise UpdateConfigError("auto_update.max_redirects must be an integer 0..10")
    for key in ("verify_tests",):
        if not isinstance(cfg.get(key), bool):
            raise UpdateConfigError(f"auto_update.{key} must be true/false")

    hosts = cfg.get("allow_hosts")
    if not isinstance(hosts, list) or not hosts:
        raise UpdateConfigError("auto_update.allow_hosts must be a non-empty list of hostnames")
    try:
        cfg["allow_hosts"] = normalize_allow_hosts(hosts)
    except SecurityError as exc:
        raise UpdateConfigError(f"auto_update.allow_hosts: {exc}") from None
    return cfg


def validate_update_url(url: Any, allow_hosts: Sequence[str], *,
                        resolver: Any = None, check_dns: bool = True) -> str:
    """HTTPS + allow_hosts + SSRF 가드(IP 리터럴/사설망/DNS) 검증."""
    try:
        return validate_public_url(
            url, list(allow_hosts), resolver=resolver, require_allowlist=True,
            check_dns=check_dns,
        )
    except SSRFBlocked as exc:
        raise UpdateError(f"URL rejected: {exc}") from None


def _path_segments(url: str) -> List[str]:
    path = urlparse.urlsplit(url).path or ""
    return [urlparse.unquote(seg) for seg in path.split("/") if seg]


def _ref_in_url(url: str, ref: str) -> bool:
    segments = _path_segments(url)
    if ref in segments:
        return True
    if COMMIT_SHA_PATTERN.match(ref):
        prefix = ref.lower()
        for seg in segments:
            if COMMIT_SHA_PATTERN.match(seg) and seg.lower().startswith(prefix):
                return True
    return False


def validate_manifest(raw: Any, allow_hosts: Sequence[str], *,
                      current_python: Optional[Tuple[int, ...]] = None,
                      pinned_ref: Optional[str] = None,
                      require_ref_in_url: bool = True,
                      resolver: Any = None, check_dns: bool = True) -> Dict[str, Any]:
    if not isinstance(raw, dict):
        raise UpdateError("manifest must be a JSON object")
    version_text = raw.get("version")
    try:
        parse_version(version_text)
    except ValueError:
        raise UpdateError("manifest.version is missing or invalid") from None
    version = normalize_version(version_text)

    zip_url = validate_update_url(raw.get("zip_url"), allow_hosts,
                                  resolver=resolver, check_dns=check_dns)
    sha = raw.get("sha256")
    if not isinstance(sha, str) or not SHA256_PATTERN.match(sha.strip()):
        raise UpdateError("manifest.sha256 must be exactly 64 hex characters")

    raw_ref = raw.get("ref")
    if raw_ref is None:
        raise UpdateError("manifest.ref is required (release tag or commit SHA)")
    ref = validate_ref(raw_ref)
    pinned = pinned_ref.strip() if isinstance(pinned_ref, str) and pinned_ref.strip() else None
    if pinned is not None:
        pinned_norm = validate_ref(pinned, field_name="pinned_ref")
        if ref.lower() != pinned_norm.lower():
            raise UpdateError(f"manifest.ref does not match pinned_ref ({pinned_norm})")
    if require_ref_in_url and not _ref_in_url(zip_url, ref):
        raise UpdateError("zip_url does not point at manifest.ref")

    min_python = raw.get("min_python")
    if min_python is not None:
        try:
            required_python = parse_version(min_python)
        except ValueError:
            raise UpdateError("manifest.min_python is invalid") from None
        have = tuple(current_python or sys.version_info[:3])
        if have < required_python:
            raise UpdateError(
                f"Python {'.'.join(map(str, required_python))}+ required "
                f"(current {'.'.join(map(str, have))})"
            )
    return {
        "version": version,
        "ref": ref,
        "zip_url": zip_url,
        "sha256": sha.strip().lower(),
        "min_python": min_python,
        "notes": raw.get("notes") if isinstance(raw.get("notes"), str) else "",
    }


# ---------------------------------------------------------------------------
# 다운로드 / SHA-256
# ---------------------------------------------------------------------------

def http_get_bytes(url: str, transport: Any, allow_hosts: Sequence[str], *,
                   timeout: float = 30, max_redirects: int = 3,
                   max_bytes: int = MAX_ZIP_BYTES, resolver: Any = None,
                   check_dns: bool = True) -> bytes:
    """허용 호스트 HTTPS 만 따라가며 GET. 모든 리다이렉트 홉을 다시 검증한다."""
    from security import NetworkError, follow_safe_request

    try:
        _final, resp = follow_safe_request(
            url, allow_hosts=allow_hosts, transport=transport, method="GET",
            headers={"User-Agent": f"s21-worker-autoupdate/{AUTOUPDATE_VERSION}"},
            timeout=timeout, max_redirects=max_redirects, max_bytes=max_bytes,
            resolver=resolver, check_dns=check_dns,
        )
    except SSRFBlocked as exc:
        raise UpdateError(f"URL rejected: {exc}") from None
    except NetworkError as exc:
        raise UpdateError(str(exc)) from None
    if int(resp.status) != 200:
        raise UpdateError(f"HTTP {resp.status}")
    return bytes(resp.body or b"")


def fetch_manifest(manifest_url: str, transport: Any, allow_hosts: Sequence[str], *,
                   timeout: float = 30, max_redirects: int = 3,
                   resolver: Any = None, check_dns: bool = True) -> Dict[str, Any]:
    body = http_get_bytes(manifest_url, transport, allow_hosts, timeout=timeout,
                          max_redirects=max_redirects, max_bytes=MAX_MANIFEST_BYTES,
                          resolver=resolver, check_dns=check_dns)
    try:
        data = json.loads(body.decode("utf-8-sig"))
    except (ValueError, UnicodeDecodeError):
        raise UpdateError("manifest is not valid JSON") from None
    if not isinstance(data, dict):
        raise UpdateError("manifest must be a JSON object")
    return data


def download_package(zip_url: str, transport: Any, allow_hosts: Sequence[str], *,
                     timeout: float = 60, max_redirects: int = 3,
                     resolver: Any = None, check_dns: bool = True) -> bytes:
    return http_get_bytes(zip_url, transport, allow_hosts, timeout=timeout,
                          max_redirects=max_redirects, max_bytes=MAX_ZIP_BYTES,
                          resolver=resolver, check_dns=check_dns)


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def verify_sha256(data: bytes, expected_hex: str) -> str:
    computed = sha256_hex(data)
    expected = str(expected_hex or "").strip().lower()
    if not SHA256_PATTERN.match(expected) or not hmac.compare_digest(computed, expected):
        raise UpdateError(f"SHA-256 mismatch (expected {expected[:8]}…, got {computed[:8]}…)")
    return computed


def read_local_version(base_dir: Path) -> str:
    path = Path(base_dir) / ENTRY_VERSION_FILE
    try:
        content = path.read_text(encoding="utf-8")
    except OSError:
        return "0.0.0"
    match = re.search(r"^VERSION\s*=\s*[\"']([^\"']+)[\"']", content, re.MULTILINE)
    return match.group(1).strip() if match else "0.0.0"


# ---------------------------------------------------------------------------
# zip 안전 해제
# ---------------------------------------------------------------------------

def _safe_zip_parts(name: str) -> List[str]:
    if not isinstance(name, str) or not name or "\x00" in name:
        raise UpdateError("zip contains an invalid entry name")
    if "\\" in name:
        raise UpdateError("zip entry uses backslash path")
    parts = [part for part in name.split("/") if part not in ("", ".")]
    if not parts:
        raise UpdateError("zip contains an empty entry path")
    if name.startswith("/") or any(part == ".." for part in parts):
        raise UpdateError("zip entry attempts path traversal")
    if re.match(r"^[A-Za-z]:", parts[0]):
        raise UpdateError("zip entry has a drive letter")
    return parts


def extract_zip_bytes(zip_bytes: bytes, dest_dir: Path, *,
                      max_files: int = MAX_EXTRACT_FILES,
                      max_total_bytes: int = MAX_EXTRACT_BYTES) -> Path:
    dest = Path(dest_dir)
    dest.mkdir(parents=True, exist_ok=True)
    dest_root = dest.resolve()
    try:
        archive = zipfile.ZipFile(io.BytesIO(zip_bytes))
    except zipfile.BadZipFile:
        raise UpdateError("downloaded file is not a valid zip") from None
    with archive:
        infos = archive.infolist()
        if len(infos) > max_files:
            raise UpdateError("zip contains too many entries")
        if sum(max(0, info.file_size) for info in infos) > max_total_bytes:
            raise UpdateError("zip expands larger than allowed")
        bad = archive.testzip()
        if bad is not None:
            raise UpdateError("zip is corrupt")
        for info in infos:
            parts = _safe_zip_parts(info.filename)
            mode = (info.external_attr >> 16) & 0o170000
            if mode == stat.S_IFLNK:
                raise UpdateError("zip contains a symlink")
            if mode and mode not in (stat.S_IFREG, stat.S_IFDIR):
                raise UpdateError("zip contains a special file")
            target = dest.joinpath(*parts)
            resolved = target.resolve()
            try:
                common = os.path.commonpath([str(dest_root), str(resolved)])
            except ValueError:
                raise UpdateError("zip entry escapes destination") from None
            if common != str(dest_root):
                raise UpdateError("zip entry escapes destination")
            if info.is_dir() or info.filename.endswith("/"):
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(info, "r") as src, open(target, "wb") as dst:
                remaining = max_total_bytes
                while True:
                    block = src.read(64 * 1024)
                    if not block:
                        break
                    remaining -= len(block)
                    if remaining < 0:
                        raise UpdateError("zip expands larger than allowed")
                    dst.write(block)
    if (dest / ENTRY_VERSION_FILE).is_file():
        return dest
    candidates = [child for child in dest.iterdir()
                  if child.is_dir() and (child / ENTRY_VERSION_FILE).is_file()]
    if len(candidates) == 1:
        return candidates[0]
    raise UpdateError(f"archive has no {ENTRY_VERSION_FILE} at its root")


def read_package_version(staged_root: Path) -> Optional[str]:
    """zip 에 포함된 VERSION 파일의 앞뒤 공백을 제거한 내용을 돌려준다 (없으면 None).

    zip 루트 또는 단일 최상위 폴더 안의 VERSION 을 본다. VERSION 이 없는 기존 zip 은
    호환을 위해 허용하고, 파일이 있으면 run_update_check 가 manifest.version 과 대조한다.
    """
    root = Path(staged_root)
    candidates: List[Path] = [root / "VERSION"]
    parent = root.parent
    if parent.name.startswith(".update-staging-"):
        candidates.append(parent / "VERSION")
    for path in candidates:
        if path.is_file():
            try:
                with open(path, "r", encoding="utf-8", errors="replace") as handle:
                    return handle.read(256).strip()
            except OSError:
                raise UpdateError("could not read VERSION from package") from None
    return None


# ---------------------------------------------------------------------------
# 스테이징 테스트 / 적용(원자적 교체 + 롤백)
# ---------------------------------------------------------------------------

def _staged_test_env() -> Dict[str, str]:
    env = os.environ.copy()
    for key in list(env.keys()):
        upper = key.upper()
        if any(marker in upper for marker in ("TOKEN", "SECRET", "PASSWORD", "CHAT_ID", "API_KEY")):
            env.pop(key, None)
        elif upper.startswith(("TELEGRAM_", "GITHUB_", "NOTION_", "LLM_", "HANDOFF_", "WORKER_")):
            env.pop(key, None)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["LLM_API_KEY"] = ""
    env["HANDOFF_ENABLED"] = "false"
    return env


def run_staged_tests(staged_root: Path, *, timeout: int = 120,
                     python_executable: Optional[str] = None) -> Tuple[bool, str]:
    python_exe = python_executable or sys.executable or "python3"
    cmd = [python_exe, "-m", "unittest", "discover", "-s", str(staged_root), "-v"]
    try:
        completed = subprocess.run(
            cmd, cwd=str(staged_root), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            timeout=timeout, env=_staged_test_env(), text=True,
        )
    except subprocess.TimeoutExpired:
        return False, f"staged tests timed out after {timeout}s"
    except OSError as exc:
        return False, f"could not run staged tests: {type(exc).__name__}"
    output = completed.stdout or ""
    return completed.returncode == 0, output[-4000:]


def _is_ignored_relative(rel_posix: str, preserve: set) -> bool:
    if rel_posix in preserve:
        return True
    parts = rel_posix.split("/")
    if any(part == "__pycache__" or part.startswith(".update-staging-")
           or part.startswith(".update-backup-") for part in parts):
        return True
    name = parts[-1]
    if name.endswith((".pyc", ".log")):
        return True
    if name.startswith(".") and (".tmp." in name or ".upd." in name or ".restore." in name):
        return True
    return False


def collect_staged_files(staged_root: Path, preserve: Sequence[str] = PROTECTED_FILES) -> List[str]:
    root = Path(staged_root)
    if not (root / ENTRY_VERSION_FILE).is_file():
        raise UpdateError(f"staged folder has no {ENTRY_VERSION_FILE}")
    preserve_set = set(preserve)
    out: List[str] = []
    for path in sorted(root.rglob("*")):
        if path.is_dir():
            continue
        if path.is_symlink():
            raise UpdateError("staged folder contains a symlink")
        rel = path.relative_to(root).as_posix()
        if _is_ignored_relative(rel, preserve_set):
            continue
        out.append(rel)
    if not out:
        raise UpdateError("staged folder has no installable files")
    return out


def _is_within(base: Path, target: Path) -> bool:
    try:
        return os.path.commonpath([str(base), str(target)]) == str(base)
    except ValueError:
        return False


def _restore_file(backup: Path, target: Path) -> None:
    tmp = target.with_name(f".{target.name}.restore.{os.getpid()}")
    shutil.copy2(backup, tmp)
    os.replace(tmp, target)


def apply_staged_update(staged_root: Path, base_dir: Path, *,
                        preserve: Sequence[str] = PROTECTED_FILES,
                        dry_run: bool = False,
                        log: Optional[Callable[[str], None]] = None) -> List[str]:
    log = log or (lambda msg: None)
    staged = Path(staged_root).resolve()
    base = Path(base_dir).resolve()
    preserve_set = set(preserve)
    rel_paths = collect_staged_files(staged, preserve)

    targets: List[Tuple[str, Path, Path]] = []
    for rel in rel_paths:
        target = (base / rel).resolve()
        if not _is_within(base, target):
            raise UpdateError(f"refusing to write outside base dir: {rel}")
        targets.append((rel, staged / rel, target))

    if dry_run:
        return [rel for rel, _src, _dst in targets]

    backup_dir = Path(tempfile.mkdtemp(prefix=".update-backup-", dir=str(base)))
    existed: Dict[str, bool] = {}
    placed: List[str] = []
    try:
        for rel, _src, target in targets:
            if target.exists():
                if target.is_dir():
                    raise UpdateError(f"target is a directory: {rel}")
                backup = backup_dir / rel
                backup.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(target, backup)
                existed[rel] = True
            else:
                existed[rel] = False
        for rel, src, target in targets:
            target.parent.mkdir(parents=True, exist_ok=True)
            tmp_target = target.with_name(f".{target.name}.upd.{os.getpid()}")
            try:
                shutil.copy2(src, tmp_target)
                os.replace(tmp_target, target)
            finally:
                try:
                    if tmp_target.exists():
                        tmp_target.unlink()
                except OSError:
                    pass
            placed.append(rel)
    except Exception as exc:
        for rel, _src, target in targets:
            if rel in placed:
                backup = backup_dir / rel
                try:
                    if existed.get(rel):
                        _restore_file(backup, target)
                    elif target.exists():
                        target.unlink()
                except OSError:
                    log(f"[UPDATE][WARN] rollback failed for {rel}")
        log(f"[UPDATE][WARN] apply failed and rolled back: {type(exc).__name__}")
        if isinstance(exc, UpdateError):
            raise
        raise UpdateError(f"apply failed and rolled back: {type(exc).__name__}") from None
    finally:
        shutil.rmtree(backup_dir, ignore_errors=True)
    return [rel for rel, _src, _dst in targets]


# ---------------------------------------------------------------------------
# 업데이트 상태 (재시도 쿨다운)
# ---------------------------------------------------------------------------

def default_update_state() -> Dict[str, Any]:
    return {
        "version": 1,
        "last_attempt_at": None,
        "last_failure_at": None,
        "last_success_at": None,
        "cooldown_until": None,
        "installed_version": None,
        "last_status": None,
        "last_message": "",
    }


def update_state_path(base_dir: Path) -> Path:
    return Path(base_dir) / AUTO_UPDATE_STATE_FILE


def load_update_state(base_dir: Path) -> Dict[str, Any]:
    data = load_json_state(update_state_path(base_dir), default_update_state)
    for key, value in default_update_state().items():
        data.setdefault(key, value)
    return data


def save_update_state(base_dir: Path, state: Dict[str, Any]) -> None:
    atomic_write_json(update_state_path(base_dir), state, sort_keys=True)


def _record_failure(base_dir: Path, update_state: Dict[str, Any], now: float,
                    cooldown_seconds: int, status: str, message: str) -> float:
    cooldown_until = now + max(0, int(cooldown_seconds))
    update_state["last_failure_at"] = now
    update_state["cooldown_until"] = cooldown_until
    update_state["last_status"] = status
    update_state["last_message"] = message[:300]
    save_update_state(base_dir, update_state)
    return cooldown_until


def run_update_check(config: Dict[str, Any], *, base_dir: Optional[Path] = None,
                     transport: Any = None, current_version: Optional[str] = None,
                     test_runner: Optional[Callable[[Path, int], Tuple[bool, str]]] = None,
                     apply_fn: Optional[Callable[..., List[str]]] = None,
                     dry_run: bool = False, force: bool = False,
                     python_executable: Optional[str] = None,
                     resolver: Any = None, now_fn: Optional[Callable[[], float]] = None,
                     log: Optional[Callable[[str], None]] = None) -> UpdateResult:
    """매니페스트 확인 → 쿨다운/다운그레이드 차단 → 다운로드 → SHA-256 → 스테이징 테스트 → 교체."""
    log = log or (lambda msg: None)
    base = Path(base_dir).resolve() if base_dir else Path(__file__).resolve().parent
    cur = current_version or read_local_version(base)
    now = float((now_fn or time.time)())
    try:
        upd = load_auto_update_config(config)
    except UpdateConfigError as exc:
        log(f"[UPDATE] config error: {exc}")
        return UpdateResult("error", str(exc), cur)

    if not upd["enabled"]:
        return UpdateResult("disabled", "auto_update.enabled=false", cur)
    if not upd["manifest_url"]:
        log("[UPDATE] auto_update.manifest_url is empty — nothing to check")
        return UpdateResult("not_configured", "manifest_url is empty", cur)

    update_state = load_update_state(base)
    cooldown_until = update_state.get("cooldown_until")
    if isinstance(cooldown_until, (int, float)) and now < float(cooldown_until):
        remaining = int(float(cooldown_until) - now)
        log(f"[UPDATE] retry cooldown active for {remaining}s")
        return UpdateResult(
            "cooldown",
            f"retry cooldown active ({remaining}s remaining)",
            cur, cooldown_until=float(cooldown_until),
        )

    transport = transport or UrllibTransport()
    allow_hosts = upd["allow_hosts"]
    cooldown_seconds = int(upd["rollback_cooldown_seconds"])

    def fail(status: str, message: str) -> UpdateResult:
        until = _record_failure(base, update_state, now, cooldown_seconds, status, message)
        log(f"[UPDATE] {status}: {message} (retry cooldown {cooldown_seconds}s)")
        return UpdateResult(status, message, cur, cooldown_until=until)

    try:
        manifest_url = validate_update_url(upd["manifest_url"], allow_hosts, resolver=resolver)
        raw_manifest = fetch_manifest(
            manifest_url, transport, allow_hosts,
            timeout=float(upd["request_timeout_seconds"]),
            max_redirects=int(upd["max_redirects"]),
            resolver=resolver,
        )
        manifest = validate_manifest(
            raw_manifest, allow_hosts, pinned_ref=upd["pinned_ref"], resolver=resolver,
        )
        remote = manifest["version"]
        cmp = compare_versions(remote, cur)
        if cmp < 0:
            msg = f"downgrade blocked (local={cur}, remote={remote})"
            log(f"[UPDATE] {msg}")
            update_state["last_status"] = "downgrade_blocked"
            update_state["last_message"] = msg
            save_update_state(base, update_state)
            return UpdateResult("downgrade_blocked", msg, cur, remote)
        if cmp == 0 and not force:
            log(f"[UPDATE] up to date (local={cur}, remote={remote})")
            update_state["last_status"] = "up_to_date"
            update_state["last_message"] = f"local={cur} remote={remote}"
            save_update_state(base, update_state)
            return UpdateResult("up_to_date", f"local={cur} remote={remote}", cur, remote)

        update_state["last_attempt_at"] = now
        save_update_state(base, update_state)
        log(f"[UPDATE] new version {remote} available (local={cur}); downloading")
        zip_bytes = download_package(
            manifest["zip_url"], transport, allow_hosts,
            timeout=max(30.0, float(upd["request_timeout_seconds"])),
            max_redirects=int(upd["max_redirects"]), resolver=resolver,
        )
        verify_sha256(zip_bytes, manifest["sha256"])

        staging_parent = Path(tempfile.mkdtemp(prefix=".update-staging-", dir=str(base)))
        try:
            staged_root = extract_zip_bytes(zip_bytes, staging_parent)
            package_version = read_package_version(staged_root)
            if package_version is not None and package_version != remote:
                return fail(
                    "version_mismatch",
                    f"zip VERSION {package_version[:40]!r} does not match "
                    f"manifest.version {remote!r}",
                )
            if upd["verify_tests"]:
                log("[UPDATE] running staged unittest before applying")
                if test_runner is not None:
                    passed, output = test_runner(staged_root, int(upd["test_timeout_seconds"]))
                else:
                    passed, output = run_staged_tests(
                        staged_root, timeout=int(upd["test_timeout_seconds"]),
                        python_executable=python_executable,
                    )
                if not passed:
                    tail = (output or "").strip().splitlines()
                    if tail:
                        log(f"[UPDATE] test output: {tail[-1]}")
                    return fail("tests_failed", "staged tests failed; current version kept")

            if dry_run:
                log(f"[UPDATE] dry-run: {remote} staged tests passed; not applying")
                update_state["last_status"] = "dry_run_ok"
                update_state["last_message"] = f"dry_run {cur} -> {remote}"
                save_update_state(base, update_state)
                return UpdateResult("dry_run_ok",
                                    "staged tests passed (dry-run, nothing applied)", cur, remote)

            applier = apply_fn or apply_staged_update
            changed = applier(staged_root, base, log=log)
            update_state["last_success_at"] = now
            update_state["cooldown_until"] = None
            update_state["installed_version"] = remote
            update_state["last_status"] = "updated"
            update_state["last_message"] = f"updated {cur} -> {remote}"
            save_update_state(base, update_state)
            log(f"[UPDATE] applied {remote}: {len(changed)} file(s) — {', '.join(changed)}")
            return UpdateResult("updated", f"updated {cur} -> {remote}", cur, remote,
                                applied=True, changed_files=changed)
        finally:
            shutil.rmtree(staging_parent, ignore_errors=True)
    except UpdateError as exc:
        return fail("error", str(exc))
    except Exception as exc:
        return fail("error", f"unexpected error: {type(exc).__name__}")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="auto_update.py",
        description="s21-worker 안전 자동 업데이트 (manifest → SHA-256 → 스테이징 테스트 → 교체)",
    )
    parser.add_argument("--config", default="config.json", help="설정 파일 (auto_update 섹션 사용)")
    parser.add_argument("--base-dir", default=None, help="키트 폴더 (기본: 이 스크립트가 있는 폴더)")
    parser.add_argument("--dry-run", action="store_true", help="다운로드·스테이징 테스트까지만")
    parser.add_argument("--force", action="store_true", help="같은 버전이면 재적용 (다운그레이드는 불가)")
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    args = build_arg_parser().parse_args(argv)
    base = Path(args.base_dir).expanduser().resolve() if args.base_dir else Path(__file__).resolve().parent
    config_path = Path(args.config).expanduser()
    if not config_path.is_absolute():
        config_path = Path.cwd() / config_path
    try:
        config = json.loads(config_path.read_text(encoding="utf-8"))
    except OSError:
        print(f"[UPDATE] config not found: {config_path}", flush=True)
        return 2
    except ValueError as exc:
        print(f"[UPDATE] config is not valid JSON: {exc}", flush=True)
        return 2
    if not isinstance(config, dict):
        print("[UPDATE] config root must be an object", flush=True)
        return 2
    result = run_update_check(config, base_dir=base, transport=UrllibTransport(),
                              dry_run=args.dry_run, force=args.force,
                              log=lambda msg: print(msg, flush=True))
    if result.status in ("updated", "dry_run_ok", "up_to_date", "disabled", "not_configured",
                         "downgrade_blocked"):
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())

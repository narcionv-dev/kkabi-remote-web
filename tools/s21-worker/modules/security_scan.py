#!/usr/bin/env python3
"""modules/security_scan.py — 시크릿·위험 패턴 상시 스캔 모듈 (표준 라이브러리만, 기본 비활성).

로컬 디렉토리/파일 텍스트(`scan_paths`) 또는 주입된 텍스트·diff(`scan_text`·`scan_diff`)에서
- 시크릿 패턴: GitHub 토큰(ghp_/gho_/ghu_/ghs_/ghr_, github_pat_), Google API 키(AIza+35자),
  OpenAI 형식 키(sk-), Slack 봇 토큰(xoxb-), 텔레그램 봇 토큰(숫자:영숫자), private key 헤더
- 위험 코드 패턴: 동적 eval/exec 호출, subprocess shell 옵션 True, innerHTML 대입
을 탐지한다.

원칙
- **비밀값 원문은 결과·상태·알림·로그 어디에도 남기지 않는다.** 파일 경로·줄 번호·규칙 이름만 보고한다.
- `ignore_patterns`(경로 glob/정규식)와 `ignore_rules`(규칙 id), 줄 단위 `# nosec` 주석으로
  의도된 오탐을 건너뛸 수 있다(`allow_nosec: true` 기본).
- `paths` 는 `root` 기준 상대경로만 허용하고 `..`·절대경로·심볼릭 링크로 root 밖을 벗어나지 않는다.
- state 에 본 finding 키(path:line:rule)를 `seen_findings` 로 저장해 같은 finding 의 중복 알림을 막고,
  `seen_ttl_seconds`·`seen_max_entries` 로 정리한다.
"""

from __future__ import annotations

import copy
import fnmatch
import hashlib
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

try:
    from .base import Alert, BaseModule, ModuleConfigError, ModuleMetadata
    from .formatting import (
        make_redactor, mask_secrets, normalize_format_mode, prune_cache,
        truncate_codepoints, two_line_alert,
    )
except ImportError:  # pragma: no cover
    from modules.base import Alert, BaseModule, ModuleConfigError, ModuleMetadata
    from modules.formatting import (
        make_redactor, mask_secrets, normalize_format_mode, prune_cache,
        truncate_codepoints, two_line_alert,
    )

VERSION = "0.1.0"

DEFAULT_INTERVAL_SECONDS = 21600
DEFAULT_MAX_FILE_BYTES = 262144
DEFAULT_MAX_FINDINGS = 200
DEFAULT_MAX_ALERTS_PER_POLL = 10
DEFAULT_SEEN_TTL_SECONDS = 7 * 24 * 3600
DEFAULT_SEEN_MAX_ENTRIES = 2000
SKIP_DIRS = frozenset({".git", "__pycache__", "node_modules", ".venv", "venv", ".mypy_cache"})

DEFAULTS: Dict[str, Any] = {
    "enabled": False,
    "interval_seconds": DEFAULT_INTERVAL_SECONDS,
    "format_mode": "compact",
    "root": "",
    "paths": [],
    "ignore_patterns": [],
    "ignore_rules": [],
    "allow_nosec": True,
    "max_file_bytes": DEFAULT_MAX_FILE_BYTES,
    "max_findings": DEFAULT_MAX_FINDINGS,
    "max_alerts_per_poll": DEFAULT_MAX_ALERTS_PER_POLL,
    "seen_ttl_seconds": DEFAULT_SEEN_TTL_SECONDS,
    "seen_max_entries": DEFAULT_SEEN_MAX_ENTRIES,
}


@dataclass(frozen=True)
class ScanRule:
    """스캔 규칙 하나. `pattern` 은 줄 단위로 검사한다."""

    id: str
    kind: str  # "secret" | "danger"
    severity: str  # "critical" | "warning"
    pattern: re.Pattern


# 규칙 순서는 결과 정렬에 영향을 준다(결정적).
RULES: Tuple[ScanRule, ...] = (
    ScanRule("github_token", "secret", "critical",
             re.compile(r"\bgh[pousr]_[A-Za-z0-9]{10,}\b")),
    ScanRule("github_pat", "secret", "critical",
             re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b")),
    ScanRule("google_api_key", "secret", "critical",
             re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b")),
    ScanRule("openai_key", "secret", "critical",
             re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b")),
    ScanRule("slack_bot_token", "secret", "critical",
             re.compile(r"\bxoxb-[0-9A-Za-z-]{10,}\b")),
    ScanRule("telegram_bot_token", "secret", "critical",
             re.compile(r"(?<![0-9A-Za-z_])\d{8,10}:[A-Za-z0-9_-]{30,}\b")),
    ScanRule("private_key_header", "secret", "critical",
             re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
    ScanRule("danger_eval", "danger", "warning",
             re.compile(r"\beval\s*\(")),
    ScanRule("danger_exec", "danger", "warning",
             re.compile(r"\bexec\s*\(")),
    ScanRule("danger_shell_true", "danger", "warning",
             re.compile(r"\bshell\s*=\s*True\b")),
    ScanRule("danger_innerhtml", "danger", "warning",
             re.compile(r"\binnerHTML\s*\+?=")),
)

_NOSEC_RE = re.compile(r"#\s*nosec\b", re.IGNORECASE)
_HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")


class SecurityScanError(Exception):
    """보안 스캔 오류 (비밀값·파일 내용을 메시지에 담지 않는다)."""


# --------------------------------------------------------------------------- 설정

def load_module_config(raw: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """modules.security_scan 설정을 기본값과 병합·검증한다(입력 dict 는 변경하지 않는다)."""
    if raw is not None and not isinstance(raw, dict):
        raise ModuleConfigError("security_scan config must be an object")
    cfg: Dict[str, Any] = copy.deepcopy(DEFAULTS)
    if isinstance(raw, dict):
        for key, value in raw.items():
            cfg[key] = copy.deepcopy(value)

    if not isinstance(cfg.get("enabled"), bool):
        raise ModuleConfigError("config value must be a boolean: enabled")
    interval = cfg.get("interval_seconds")
    if isinstance(interval, bool) or not isinstance(interval, int) or interval < 10:
        raise ModuleConfigError("config value must be an integer >= 10: interval_seconds")
    try:
        cfg["format_mode"] = normalize_format_mode(cfg.get("format_mode"))
    except ValueError as exc:
        raise ModuleConfigError(f"config value format_mode: {exc}") from None
    if not isinstance(cfg.get("root"), str):
        raise ModuleConfigError("config value must be a string: root")
    cfg["root"] = cfg["root"].strip()

    for key, minimum, maximum in (
        ("max_file_bytes", 1024, 50 * 1024 * 1024),
        ("max_findings", 1, 5000),
        ("max_alerts_per_poll", 1, 100),
        ("seen_ttl_seconds", 60, None),
        ("seen_max_entries", 10, 100000),
    ):
        value = cfg.get(key)
        if isinstance(value, bool) or not isinstance(value, int):
            raise ModuleConfigError(f"config value must be an integer: {key}")
        if value < minimum or (maximum is not None and value > maximum):
            raise ModuleConfigError(f"config value out of range: {key}")

    for key in ("ignore_patterns", "ignore_rules"):
        value = cfg.get(key)
        if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
            raise ModuleConfigError(f"config value must be a list of strings: {key}")
        cfg[key] = [v for v in (v.strip() for v in value) if v]
    if not isinstance(cfg.get("allow_nosec"), bool):
        raise ModuleConfigError("config value must be a boolean: allow_nosec")

    paths = cfg.get("paths")
    if not isinstance(paths, list):
        raise ModuleConfigError("config value must be a list: paths")
    normalized: List[str] = []
    for entry in paths:
        if not isinstance(entry, str) or not entry.strip():
            raise ModuleConfigError("paths entries must be non-empty relative path strings")
        text = entry.strip().replace("\\", "/")
        candidate = Path(text)
        if candidate.is_absolute() or text.startswith("/") or text.startswith("~"):
            raise ModuleConfigError("paths must be relative to root")
        if any(part == ".." for part in candidate.parts):
            raise ModuleConfigError("paths must not contain '..'")
        if text not in normalized:
            normalized.append(text)
    cfg["paths"] = normalized
    return cfg


# --------------------------------------------------------------------------- 패턴 스캔

def scan_text(text: Any, filename: str = "<text>", *, rules: Optional[Sequence[ScanRule]] = None,
              ignore_rules: Optional[Iterable[str]] = None, allow_nosec: bool = True,
              max_findings: int = DEFAULT_MAX_FINDINGS) -> List[Dict[str, Any]]:
    """텍스트 한 덩어리를 줄 단위로 스캔한다. 결과에는 경로·줄·규칙만 담는다(원문 금지)."""
    findings: List[Dict[str, Any]] = []
    if text is None or max_findings <= 0:
        return findings
    if isinstance(text, bytes):
        content = text.decode("utf-8", errors="replace")
    else:
        content = str(text)
    rule_list = list(rules) if rules is not None else list(RULES)
    ignored = {str(r) for r in (ignore_rules or ())}
    seen = set()
    for lineno, line in enumerate(content.splitlines(), start=1):
        if allow_nosec and _NOSEC_RE.search(line):
            continue
        for rule in rule_list:
            if rule.id in ignored:
                continue
            if rule.pattern.search(line):
                signature = (filename, lineno, rule.id)
                if signature in seen:
                    continue
                seen.add(signature)
                findings.append({
                    "path": str(filename),
                    "line": lineno,
                    "rule": rule.id,
                    "kind": rule.kind,
                    "severity": rule.severity,
                })
                if len(findings) >= max_findings:
                    return findings
    return findings


def scan_diff(diff_text: Any, *, rules: Optional[Sequence[ScanRule]] = None,
              ignore_rules: Optional[Iterable[str]] = None, allow_nosec: bool = True,
              max_findings: int = DEFAULT_MAX_FINDINGS) -> List[Dict[str, Any]]:
    """unified diff 텍스트의 **추가된 줄(+)** 만 파일명·새 줄 번호와 함께 스캔한다."""
    findings: List[Dict[str, Any]] = []
    if diff_text is None or max_findings <= 0:
        return findings
    if isinstance(diff_text, bytes):
        diff = diff_text.decode("utf-8", errors="replace")
    else:
        diff = str(diff_text)
    current_file: Optional[str] = None
    new_line = 0
    for raw in diff.splitlines():
        if raw.startswith("+++ "):
            target = raw[4:].strip().split("\t", 1)[0].strip()
            if target.startswith('"') and target.endswith('"') and len(target) >= 2:
                target = target[1:-1]
            if target.startswith("b/"):
                target = target[2:]
            current_file = None if target == "/dev/null" or not target else target
            continue
        if raw.startswith("--- "):
            continue
        match = _HUNK_RE.match(raw)
        if match:
            new_line = int(match.group(1))
            continue
        if current_file is None:
            continue
        if raw.startswith("+"):
            content = raw[1:]
            remaining = max_findings - len(findings)
            hits = scan_text(content, current_file, rules=rules, ignore_rules=ignore_rules,
                             allow_nosec=allow_nosec, max_findings=remaining)
            for hit in hits:
                item = dict(hit)
                item["line"] = new_line  # diff 줄 번호가 아니라 새 파일의 줄 번호
                findings.append(item)
                if len(findings) >= max_findings:
                    return findings
            new_line += 1
        elif raw.startswith(" "):
            new_line += 1
        # '-' 로 시작하는 삭제 줄과 "\ No newline" 줄은 건너뛴다.
    return findings


def is_ignored_path(rel_path: str, patterns: Optional[Sequence[str]]) -> bool:
    """경로가 ignore_patterns(glob 또는 정규식)에 걸리는지 검사한다."""
    if not patterns:
        return False
    text = str(rel_path).replace("\\", "/")
    base = text.rsplit("/", 1)[-1]
    for raw in patterns:
        if not isinstance(raw, str) or not raw.strip():
            continue
        pattern = raw.strip()
        candidates = [pattern]
        if pattern.startswith("**/"):
            candidates.append(pattern[3:])
        if pattern.startswith("./"):
            candidates.append(pattern[2:])
        for candidate in candidates:
            if (fnmatch.fnmatch(text, candidate) or fnmatch.fnmatch(base, candidate)
                    or fnmatch.fnmatch(text, candidate.lstrip("/"))):
                return True
        try:
            if re.search(pattern, text):
                return True
        except re.error:
            pass
    return False


def _resolve_scan_path(root: Path, rel: Any) -> Path:
    if not isinstance(rel, str) or not rel.strip():
        raise ModuleConfigError("paths entries must be non-empty relative path strings")
    text = rel.strip().replace("\\", "/")
    candidate = Path(text)
    if candidate.is_absolute() or text.startswith("~"):
        raise ModuleConfigError("paths must be relative to root")
    if any(part == ".." for part in candidate.parts):
        raise ModuleConfigError("paths must not contain '..'")
    resolved = (root / candidate).resolve()
    try:
        resolved.relative_to(root)
    except ValueError:
        raise ModuleConfigError("paths must stay inside root") from None
    return resolved


def scan_paths(paths: Sequence[str], *, root: Optional[str] = None,
               ignore_patterns: Optional[Sequence[str]] = None,
               ignore_rules: Optional[Iterable[str]] = None, allow_nosec: bool = True,
               max_file_bytes: int = DEFAULT_MAX_FILE_BYTES,
               rules: Optional[Sequence[ScanRule]] = None,
               max_findings: int = DEFAULT_MAX_FINDINGS) -> Dict[str, Any]:
    """root 기준 상대경로 목록(파일/디렉토리)을 스캔해 보고서 dict 를 돌려준다.

    반환: {"findings": [...], "files_scanned": int, "ignored_files": int,
           "skipped_files": int, "missing": [...], "truncated": bool}
    """
    root_path = Path(root).expanduser().resolve() if root else Path(".").resolve()
    if not root_path.is_dir():
        raise ModuleConfigError("root directory not found")
    report: Dict[str, Any] = {
        "findings": [], "files_scanned": 0, "ignored_files": 0,
        "skipped_files": 0, "missing": [], "truncated": False,
    }
    findings: List[Dict[str, Any]] = report["findings"]
    for rel in paths or []:
        target = _resolve_scan_path(root_path, rel)
        if not target.exists():
            report["missing"].append(str(rel))
            continue
        files: List[Path] = []
        if target.is_symlink():
            report["skipped_files"] += 1
            continue
        if target.is_file():
            files = [target]
        elif target.is_dir():
            for dirpath, dirnames, filenames in os.walk(target, followlinks=False):
                dirnames[:] = [
                    d for d in sorted(dirnames)
                    if d not in SKIP_DIRS and not (Path(dirpath) / d).is_symlink()
                ]
                for filename in sorted(filenames):
                    files.append(Path(dirpath) / filename)
        else:
            report["skipped_files"] += 1
            continue

        for fpath in files:
            try:
                rel_path = fpath.relative_to(root_path).as_posix()
            except ValueError:
                report["skipped_files"] += 1
                continue
            if is_ignored_path(rel_path, ignore_patterns):
                report["ignored_files"] += 1
                continue
            if fpath.is_symlink():
                report["skipped_files"] += 1
                continue
            try:
                if fpath.stat().st_size > max_file_bytes:
                    report["skipped_files"] += 1
                    continue
                data = fpath.read_bytes()
            except OSError:
                report["skipped_files"] += 1
                continue
            if b"\x00" in data[:1024]:  # 바이너리 파일 건너뜀
                report["skipped_files"] += 1
                continue
            report["files_scanned"] += 1
            if len(findings) >= max_findings:
                report["truncated"] = True
                continue
            remaining = max_findings - len(findings)
            hits = scan_text(
                data.decode("utf-8", errors="replace"), rel_path, rules=rules,
                ignore_rules=ignore_rules, allow_nosec=allow_nosec, max_findings=remaining,
            )
            findings.extend(hits)
            if len(findings) >= max_findings:
                report["truncated"] = True
    return report


def finding_key(finding: Dict[str, Any]) -> str:
    """finding 중복 판별 키 — 경로·줄·규칙 이름만으로 만든 안정 해시."""
    basis = f"{finding.get('path', '')}:{finding.get('line', '')}:{finding.get('rule', '')}"
    return hashlib.sha256(basis.encode("utf-8", errors="replace")).hexdigest()[:24]


# --------------------------------------------------------------------------- 모듈

class SecurityScanModule(BaseModule):
    metadata = ModuleMetadata(
        name="security_scan",
        title="시크릿·위험 패턴 상시 스캔",
        default_interval_seconds=DEFAULT_INTERVAL_SECONDS,
        enabled_by_default=False,
        description="로컬 텍스트에서 API 키·토큰·private key 헤더와 위험 코드 패턴을 원문 노출 없이 탐지한다.",
    )

    def check(self, config: Optional[Dict[str, Any]],
              state: Optional[Dict[str, Any]]) -> Tuple[List[Alert], Dict[str, Any]]:
        if not self.enabled(config):
            return [], self.copy_state(state)
        cfg = load_module_config(self.module_config(config))
        state = self.copy_state(state)
        state.setdefault("version", 1)
        seen = state.get("seen_findings")
        if not isinstance(seen, dict):
            seen = {}

        alerts: List[Alert] = []
        now_ts = self.now()
        if not cfg["paths"]:
            state["seen_findings"] = seen
            state["updated_at"] = int(now_ts)
            return alerts, state

        root_text = cfg["root"]
        root_path = Path(root_text).expanduser() if root_text else Path(".")
        if root_text and not root_path.is_dir():
            raise ModuleConfigError("root directory not found")

        report = scan_paths(
            cfg["paths"], root=str(root_path.resolve()),
            ignore_patterns=cfg["ignore_patterns"], ignore_rules=cfg["ignore_rules"],
            allow_nosec=bool(cfg["allow_nosec"]), max_file_bytes=int(cfg["max_file_bytes"]),
            max_findings=int(cfg["max_findings"]),
        )

        prune_cache(seen, now_ts, ttl_seconds=float(cfg["seen_ttl_seconds"]),
                    max_entries=int(cfg["seen_max_entries"]))
        redactor = make_redactor(self.env)
        max_alerts = int(cfg["max_alerts_per_poll"])
        new_findings = [f for f in report["findings"] if finding_key(f) not in seen]

        for finding in new_findings:
            if len(alerts) >= max_alerts:
                break
            key = finding_key(finding)
            path = truncate_codepoints(finding.get("path", ""), 120)
            line = finding.get("line", 0)
            rule = str(finding.get("rule", ""))
            kind = str(finding.get("kind", ""))
            severity = str(finding.get("severity", ""))
            text = two_line_alert(
                "🔐 보안스캔", f"{path}:{line} — {rule}",
                "", "", {"kind": kind, "severity": severity},
            )
            text = mask_secrets(text, redactor=redactor)
            alerts.append(Alert(
                key=f"security_scan:{key}",
                text=text,
                module="security_scan",
                meta={"path": path, "line": line, "rule": rule,
                      "kind": kind, "severity": severity},
            ))
            seen[key] = int(now_ts)

        state["seen_findings"] = seen
        state["updated_at"] = int(now_ts)
        state["last_error"] = None
        state["last_summary"] = {
            "files_scanned": report["files_scanned"],
            "findings": len(report["findings"]),
            "alerts": len(alerts),
            "ignored_files": report["ignored_files"],
            "skipped_files": report["skipped_files"],
            "missing": report["missing"][:10],
            "truncated": report["truncated"],
        }
        self.log(
            f"[SECURITY_SCAN] files={report['files_scanned']} findings={len(report['findings'])} "
            f"alerts={len(alerts)}"
        )
        return alerts, state

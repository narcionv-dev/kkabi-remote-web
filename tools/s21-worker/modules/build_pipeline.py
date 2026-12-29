#!/usr/bin/env python3
"""modules/build_pipeline.py — GitHub Actions APK 빌드 파이프라인 (PR-1 스켈레톤).

설계 원문(S21-WORKER APK AUTOMATION) §3 · §5 · §33 · §40 대응. 기본 비활성(enabled=false) · fail-closed.
- 상태: QUEUED → RUNNING → TESTING → BUILDING → SUCCESS | FAILED | CANCELLED | TIMEOUT
- PR-1 에서는 상태 상수 · 설정 검증 · 백오프/종료 판정 · 결과 dataclass · 미구현 껍데기 메서드만 둔다.
  GitHub API 호출(trigger/poll) · artifact 검증 · telegram 문구는 후속 PR 에서 채운다.
- 기존 mini_coder 의 transport · make_redactor 구조를 그대로 따른다.
- 이 모듈은 아직 worker.py 에서 import 되지 않는다(기존 동작 변경 0 · 네트워크 요청 0).
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any, Callable, Dict, Optional, Sequence

try:  # 패키지로 import 될 때와 최상위 모듈로 import 될 때 모두 지원
    from .formatting import make_redactor
except ImportError:  # pragma: no cover
    from modules.formatting import make_redactor

VERSION = "0.1.0-skeleton"
BUILD_STATUSES = ("QUEUED", "RUNNING", "TESTING", "BUILDING", "SUCCESS", "FAILED", "CANCELLED", "TIMEOUT")
TERMINAL_BUILD_STATUSES = frozenset({"SUCCESS", "FAILED", "CANCELLED", "TIMEOUT"})
DEFAULT_POLL_SCHEDULE = (10, 20, 30, 60)   # §40: 10 → 20 → 30 → 60초, 이후 60초 유지
DEFAULT_TIMEOUT_SECONDS = 30 * 60          # §33: 기본 30분 → TIMEOUT
DEFAULT_ARTIFACT_RETENTION_DAYS = 7        # §6: 5~7일
BUILD_MODES = ("fast", "normal", "full")
DEFAULT_BUILD_CONFIG: Dict[str, Any] = {
    "enabled": False,                      # 옵트인 — 기본 false(기존 동작 유지)
    "workflow_file": "android-build.yml",
    "mode": "normal",
    "poll_schedule_seconds": list(DEFAULT_POLL_SCHEDULE),
    "timeout_seconds": DEFAULT_TIMEOUT_SECONDS,
    "artifact_retention_days": DEFAULT_ARTIFACT_RETENTION_DAYS,
}


class BuildPipelineError(Exception):
    """빌드 파이프라인 거부·미구현 오류 — 비밀값을 메시지에 담지 않는다."""


@dataclass
class BuildRequest:
    repo: str
    branch: str
    pr_number: Optional[int] = None
    commit_sha: str = ""
    mode: str = "normal"


@dataclass
class BuildResult:
    status: str = "QUEUED"
    workflow_run_id: Optional[int] = None
    run_url: str = ""
    apk_name: str = ""
    apk_size: int = 0
    sha256: str = ""
    artifact_url: str = ""
    error: str = ""


def _clamp_int(value: Any, default: int, low: int, high: int) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    return max(low, min(int(value), high))


def _validate_repo(repo: Any) -> str:
    """'owner/repo' 형식만 허용 — 빈 조각 · 경로 이동 · 개행/쿼리/조각 주입 차단."""
    value = str(repo or "").strip()
    parts = value.split("/")
    if (len(parts) != 2 or not parts[0] or not parts[1] or ".." in value
            or any(ch.isspace() or ch in "?#" for ch in value)):
        raise BuildPipelineError("저장소 형식 오류")
    return value


def build_settings(config: Any) -> Dict[str, Any]:
    """config(또는 build_pipeline 섹션) → 검증된 설정. `enabled` 는 정확히 True 일 때만 켜진다."""
    section = config if isinstance(config, dict) else {}
    if isinstance(section.get("build_pipeline"), dict):
        section = section["build_pipeline"]
    settings = dict(DEFAULT_BUILD_CONFIG)
    settings["enabled"] = section.get("enabled") is True
    wf = section.get("workflow_file")
    if isinstance(wf, str) and wf.strip().endswith(".yml") and "/" not in wf and ".." not in wf:
        settings["workflow_file"] = wf.strip()
    mode = str(section.get("mode") or "").strip().lower()
    settings["mode"] = mode if mode in BUILD_MODES else "normal"
    schedule: Sequence[Any] = section.get("poll_schedule_seconds") or ()
    if isinstance(schedule, (list, tuple)) and schedule:
        cleaned = [max(1, min(int(s), 600)) for s in schedule if isinstance(s, (int, float))
                   and not isinstance(s, bool) and s > 0]
        if cleaned:
            settings["poll_schedule_seconds"] = cleaned
    settings["timeout_seconds"] = _clamp_int(section.get("timeout_seconds"),
                                               DEFAULT_TIMEOUT_SECONDS, 60, 120 * 60)
    settings["artifact_retention_days"] = _clamp_int(section.get("artifact_retention_days"),
                                                      DEFAULT_ARTIFACT_RETENTION_DAYS, 1, 30)
    return settings


def is_terminal(status: Any) -> bool:
    return status in TERMINAL_BUILD_STATUSES


def next_poll_delay(attempt: Any, schedule: Sequence[int] = DEFAULT_POLL_SCHEDULE) -> float:
    """attempt(0부터) → 지연 초. 스케줄을 넘으면 마지막 값 유지(무한 대기 아님)."""
    steps = list(schedule) or list(DEFAULT_POLL_SCHEDULE)
    if isinstance(attempt, bool) or not isinstance(attempt, int) or attempt < 0:
        attempt = 0
    return float(steps[min(attempt, len(steps) - 1)])


def remaining_seconds(started_at: float, now: float,
                      timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS) -> float:
    """남은 대기 시간(초). 0 이하면 TIMEOUT 판정."""
    return max(0.0, float(timeout_seconds) - max(0.0, float(now) - float(started_at)))


def build_dedupe_key(request: BuildRequest) -> str:
    sha = str(request.commit_sha or "").strip().lower() or str(request.branch or "").strip()
    return f"{request.repo}::{sha}::mode-{request.mode}"


def should_skip_build(last_built_at: Any, now: float, *, cooldown_seconds: int = 1800, force: bool = False) -> bool:
    if force:
        return False
    if not isinstance(last_built_at, (int, float)) or isinstance(last_built_at, bool):
        return False
    delta = float(now) - float(last_built_at)
    return 0 <= delta < max(0, int(cooldown_seconds))


def can_retry(retries: Any, *, max_retries: int = 2, force: bool = False) -> bool:
    if force:
        return True
    if not isinstance(retries, int) or isinstance(retries, bool) or retries < 0:
        return False
    limit = max(0, min(int(max_retries), 2))
    return retries < limit


def extract_build_error(log_text: Any, *, max_chars: int = 800, redactor: Any = None) -> str:
    text = redactor.redact(str(log_text or "")) if redactor is not None else str(log_text or "")
    picked = []
    for line in text.splitlines():
        clean = line.strip()
        if not clean:
            continue
        if "FAILED" in clean or clean.startswith(("FAILURE:", "e: ", "error:", "Caused by:")) or "Unresolved reference" in clean or "Exception" in clean:
            if clean not in picked:
                picked.append(clean[:200])
                if len(picked) >= 12:
                    break
    return "\n".join(picked)[:max(0, int(max_chars))]


class BuildPipeline:
    """APK 빌드 파이프라인 껍데기 — 모든 외부 동작은 후속 PR 에서 구현한다."""

    def __init__(self, env: Optional[Dict[str, Any]] = None, config: Any = None, *,
                 transport: Any = None, now_fn: Optional[Callable[[], float]] = None,
                 sleep_fn: Optional[Callable[[float], None]] = None,
                 log: Optional[Callable[[str], None]] = None, api_base: str = "https://api.github.com") -> None:
        self.env: Dict[str, Any] = dict(env or {})
        self.settings = build_settings(config)
        self.transport = transport
        self.now_fn = now_fn or time.time
        self.sleep_fn = sleep_fn or time.sleep
        self.log = log or (lambda msg: None)
        self.api_base = str(api_base or "https://api.github.com").rstrip("/")
        self.redactor = make_redactor(self.env)
        token = str(self.env.get("GITHUB_TOKEN") or "").strip()
        if token:
            self.redactor.add(token)

    @property
    def enabled(self) -> bool:
        return self.settings["enabled"] is True

    def _request(self, method: str, path: str, payload: Any = None) -> Any:
        if not self.enabled:
            raise BuildPipelineError("build_pipeline 비활성")
        if not self.env.get("GITHUB_TOKEN"):
            raise BuildPipelineError("GITHUB_TOKEN 미설정")
        if self.transport is None:
            raise BuildPipelineError("transport 미설정")
        url = self.api_base + path
        headers = {
            "Authorization": f"Bearer {self.env.get('GITHUB_TOKEN')}",
            "Accept": "application/vnd.github+json",
            "Content-Type": "application/json",
            "User-Agent": f"s21-worker-build-pipeline/{VERSION}",
        }
        try:
            resp = self.transport.request(method, url, headers, payload, 20)
        except Exception as exc:
            raise BuildPipelineError(f"GitHub API 네트워크 오류: {type(exc).__name__}")
        status = int(resp.status)
        if not (200 <= status <= 299):
            raise BuildPipelineError(f"GitHub API HTTP {status}")
        if status == 204:
            return {}
        try:
            return resp.json()
        except (ValueError, AttributeError):
            raise BuildPipelineError("GitHub API 응답이 JSON 이 아님")

    def trigger(self, request: BuildRequest) -> BuildResult:
        if not self.enabled:
            raise BuildPipelineError("build_pipeline 비활성")
        repo = _validate_repo(request.repo)
        branch = str(request.branch or "").strip()
        if not branch or ".." in branch or " " in branch or branch.startswith("-") or branch.startswith("/"):
            raise BuildPipelineError("브랜치 형식 오류")
        wf = self.settings["workflow_file"]
        mode = request.mode if request.mode in BUILD_MODES else self.settings["mode"]
        self._request("POST", f"/repos/{repo}/actions/workflows/{wf}/dispatches", {"ref": branch, "inputs": {"mode": mode}})
        data = self._request("GET", f"/repos/{repo}/actions/workflows/{wf}/runs?event=workflow_dispatch&branch={branch}&per_page=1")
        runs = data.get("workflow_runs") if isinstance(data, dict) else None
        if not runs or not isinstance(runs, list):
            return BuildResult(status="QUEUED", workflow_run_id=None, run_url="")
        run = runs[0]
        run_id = int(run["id"]) if run.get("id") is not None else None
        run_url = str(run.get("html_url") or "")
        return BuildResult(status="QUEUED", workflow_run_id=run_id, run_url=run_url)

    def poll_once(self, request: BuildRequest, run_id: int) -> BuildResult:
        """workflow run 상태 1회 조회 → QUEUED/BUILDING/SUCCESS/FAILED/CANCELLED/TIMEOUT 매핑."""
        repo = _validate_repo(request.repo)
        if isinstance(run_id, bool) or not isinstance(run_id, int) or run_id <= 0:
            raise BuildPipelineError("run id 형식 오류")
        data = self._request("GET", f"/repos/{repo}/actions/runs/{run_id}")
        if not isinstance(data, dict):
            raise BuildPipelineError("GitHub run 응답 형식 오류")
        raw_status = str(data.get("status") or "").lower()
        conclusion = str(data.get("conclusion") or "").lower()
        if raw_status in ("queued", "waiting", "pending", "requested"):
            status = "QUEUED"
        elif raw_status == "in_progress":
            status = "BUILDING"
        elif raw_status == "completed":
            if conclusion == "success":
                status = "SUCCESS"
            elif conclusion == "cancelled":
                status = "CANCELLED"
            elif conclusion == "timed_out":
                status = "TIMEOUT"
            else:
                status = "FAILED"
        else:
            status = "BUILDING"
        return BuildResult(status=status, workflow_run_id=run_id, run_url=str(data.get("html_url") or ""), error="" if status == "SUCCESS" else conclusion)

    def wait(self, request: BuildRequest, *, on_update: Any = None, max_polls: int = 60) -> BuildResult:
        """trigger → poll_once 를 next_poll_delay 로 반복, timeout_seconds 초과 시 TIMEOUT."""
        started_at = float(self.now_fn())
        kicked = self.trigger(request)
        if kicked.status != "QUEUED" or kicked.workflow_run_id is None:
            return kicked
        run_id = kicked.workflow_run_id
        result = kicked
        attempt = 0
        while attempt < max_polls:
            result = self.poll_once(request, run_id)
            if is_terminal(result.status):
                return result
            if callable(on_update):
                try:
                    on_update(result)
                except Exception:
                    pass
            if remaining_seconds(started_at, float(self.now_fn()), float(self.settings["timeout_seconds"])) <= 0:
                return BuildResult(status="TIMEOUT", workflow_run_id=run_id, run_url=result.run_url, error="build timeout")
            self.sleep_fn(next_poll_delay(attempt, self.settings["poll_schedule_seconds"]))
            attempt += 1
        return BuildResult(status="TIMEOUT", workflow_run_id=run_id, run_url=result.run_url, error="poll limit reached")

    def validate_artifact(self, result: BuildResult, *, expected_path: str = "") -> BuildResult:
        name = str(result.apk_name or "").strip()
        if not name or "/" in name or "\\" in name or ".." in name or not name.endswith(".apk"):
            return BuildResult(status="FAILED", workflow_run_id=result.workflow_run_id, run_url=result.run_url, error="APK 검증 실패: 이름/확장자")
        if not isinstance(result.apk_size, int) or isinstance(result.apk_size, bool) or result.apk_size <= 0:
            return BuildResult(status="FAILED", workflow_run_id=result.workflow_run_id, run_url=result.run_url, error="APK 검증 실패: 크기")
        if expected_path:
            if not expected_path.endswith(".apk") or name != expected_path.rsplit("/", 1)[-1]:
                return BuildResult(status="FAILED", workflow_run_id=result.workflow_run_id, run_url=result.run_url, error="APK 검증 실패: 예상 경로")
        sha = str(result.sha256 or "").strip().lower()
        if sha:
            if len(sha) != 64 or not all(c in "0123456789abcdef" for c in sha):
                return BuildResult(status="FAILED", workflow_run_id=result.workflow_run_id, run_url=result.run_url, error="APK 검증 실패: SHA-256")
        return result

    def format_result(self, result: BuildResult, *, repo: str = "", branch: str = "", pr_number: Optional[int] = None) -> str:
        if result.status == "SUCCESS":
            lines = [
                "✅ APK BUILD SUCCESS",
                "",
                f"Repo: {repo}",
                f"Branch: {branch}",
                (f"PR: #{pr_number}" if pr_number else "PR: -"),
                "",
                f"APK: {result.apk_name}",
                f"Size: {result.apk_size} bytes",
            ]
            if result.sha256:
                lines.append(f"SHA256: {result.sha256}")
            if result.artifact_url:
                lines.append(f"Artifact: {result.artifact_url}")
        else:
            lines = [
                "❌ TASK FAILED",
                "",
                f"Repo: {repo}",
                f"Status: {result.status}",
            ]
            if result.error:
                lines.append(f"Error: {result.error[:300]}")
        return self.redactor.redact("\n".join(lines))[:3000]

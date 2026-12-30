#!/usr/bin/env python3
"""modules/issue_queue.py — GitHub Issue 기반 s21-task 작업 큐 (기본 비활성 · fail-closed).

흐름: 비공개 저장소의 `s21-task` 라벨 Issue 를 S21 워커가 폴링해 1건 선점 →
`mini_coder` 실행(후속 배선) → `s21-running` / `s21-done` / `s21-failed` 라벨 갱신.

보안 조건 (전부 fail-closed — 하나라도 확인 불가면 아무 것도 실행하지 않는다):
1. **비공개 저장소 한정**: `GET /repos/{repo}` 의 `private` 가 정확히 `True` 일 때만 진행.
2. **작성자 + 라벨 부착 주체 검증**: Issue `user.login` 과 `s21-task` `labeled` 이벤트의
   `actor.login` 이 모두 `allowed_actors`(기본 `narcion-spec`, `narcionv-dev`) 안에 있어야 한다.
3. **댓글 제외 · 본문만 파싱 · 32KB 상한 · 선점 락**:
   - Issue `body` 만 읽는다(댓글 API 는 호출하지 않는다).
   - UTF-8 바이트 기준 32KB(`MAX_BODY_BYTES`) 초과·빈 본문·None 은 거부.
   - 본문은 기존 `.txt` 첨부와 같은 `/task <repo_alias> <지시문>` 명령만 허용
     (`telegram_bot.parse_bot_command` · `mini_coder.ALIAS_PATTERN` 재사용, 셸 실행 없음).
   - `s21-running` 라벨이 이미 있으면 건너뛰고, 없을 때만 라벨을 부착해 선점한다.
   - 모든 로그·반환 문자열은 `SecretRedactor` 로 마스킹.
4. **`ETag` / `If-None-Match` 조건부 폴링**: 저장된 ETag 로 조건부 GET, `304 Not Modified` 면
   추가 요청·처리 없이 no-op. ETag 는 설정된 상태 파일에 원자적으로 저장한다.

`worker.py` 는 `issue_queue.enabled=true` 일 때만 이 모듈을 초기화·폴링한다
(기본 비활성 · 네트워크 요청 0).
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib import parse as urlparse

from security import UrllibTransport

try:  # 패키지로 import 될 때와 최상위 모듈로 import 될 때 모두 지원
    from .formatting import make_redactor
except ImportError:  # pragma: no cover
    from modules.formatting import make_redactor

try:
    from modules.mini_coder import ALIAS_PATTERN
except ImportError:  # pragma: no cover
    ALIAS_PATTERN = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")

try:
    from telegram_bot import parse_bot_command
except ImportError:  # pragma: no cover
    def parse_bot_command(text: Any) -> Tuple[str, str]:
        if not isinstance(text, str):
            return "", ""
        stripped = text.strip()
        if not stripped.startswith("/"):
            return "", ""
        first, _, rest = stripped.partition(" ")
        return first.split("@", 1)[0].lstrip("/").lower(), rest.strip()

VERSION = "0.1.0"
TASK_LABEL = "s21-task"
RUNNING_LABEL = "s21-running"
DONE_LABEL = "s21-done"
FAILED_LABEL = "s21-failed"
DEFAULT_ALLOWED_ACTORS: Tuple[str, ...] = ("narcion-spec", "narcionv-dev")
MAX_BODY_BYTES = 32 * 1024
MAX_LABEL_LENGTH = 50
MAX_ETAG_LENGTH = 200
LOGIN_PATTERN = re.compile(r"^[a-z0-9][a-z0-9-]{0,38}$")
LABEL_PATTERN = re.compile(r"^[A-Za-z0-9_.-]{1,50}$")
STATE_VERSION = 1

DEFAULT_POLL_INTERVAL_SECONDS = 60
DEFAULT_QUEUE_CONFIG: Dict[str, Any] = {
    "enabled": False,
    "repo": "",
    "poll_interval_seconds": DEFAULT_POLL_INTERVAL_SECONDS,
    "task_label": TASK_LABEL,
    "running_label": RUNNING_LABEL,
    "done_label": DONE_LABEL,
    "failed_label": FAILED_LABEL,
    "allowed_actors": list(DEFAULT_ALLOWED_ACTORS),
    "max_body_bytes": MAX_BODY_BYTES,
    "per_page": 20,
    "state_file": "",
}


class IssueQueueError(Exception):
    """Issue 큐 설정·검증·API 오류 — 비밀값을 메시지에 담지 않는다."""


@dataclass
class QueueTask:
    """선점한 Issue 1건에서 뽑은 작업 지시(댓글 제외 · 본문만)."""

    repo: str
    issue_number: int
    title: str
    alias: str
    instruction: str
    author: str
    issue_url: str
    labels: Tuple[str, ...] = ()


@dataclass
class PollResult:
    """폴링 1회 결과. status: disabled|error|rejected|not_modified|no_task|claimed."""

    status: str = "disabled"
    reason: str = ""
    task: Optional[QueueTask] = None
    etag: str = ""


# ---------------------------------------------------------------------------
# 설정
# ---------------------------------------------------------------------------

def _config_section(config: Any) -> Dict[str, Any]:
    """worker config(`mini_coder.issue_queue`) · `issue_queue` 섹션 · 섹션 원문 모두 허용."""
    if not isinstance(config, dict):
        return {}
    mini = config.get("mini_coder")
    if isinstance(mini, dict) and isinstance(mini.get("issue_queue"), dict):
        return dict(mini["issue_queue"])
    if isinstance(config.get("issue_queue"), dict):
        return dict(config["issue_queue"])
    return dict(config)


def _clamp_int(value: Any, default: int, low: int, high: int) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    return max(low, min(int(value), high))


def _valid_label(value: Any, default: str) -> str:
    if isinstance(value, str):
        text = value.strip()
        if LABEL_PATTERN.match(text):
            return text
    return default


def _safe_state_file(value: Any) -> str:
    """state_file 은 상대 경로만 허용한다 — 절대경로·드라이브·`..` 탈출·NUL·빈 값은 거부(기본 경로 사용)."""
    if not isinstance(value, str) or "\x00" in value:
        return ""
    candidate = value.strip()[:300]
    if not candidate:
        return ""
    if os.path.isabs(candidate) or candidate.startswith(("/", "\\")):
        return ""
    if len(candidate) >= 2 and candidate[0].isalpha() and candidate[1] == ":":
        return ""
    if ".." in candidate.replace("\\", "/").split("/"):
        return ""
    return candidate


def build_settings(config: Any) -> Dict[str, Any]:
    """config → 검증된 설정. `enabled` 는 정확히 True 일 때만 켜진다. 32KB 상한은 설정으로도 못 올린다."""
    section = _config_section(config)
    settings = dict(DEFAULT_QUEUE_CONFIG)
    settings["allowed_actors"] = list(DEFAULT_ALLOWED_ACTORS)
    settings["enabled"] = section.get("enabled") is True
    raw_repo = section.get("repo")
    settings["repo"] = ""
    if isinstance(raw_repo, str) and raw_repo.strip():
        try:
            settings["repo"] = validate_repo(raw_repo)
        except IssueQueueError:
            settings["repo"] = ""
    settings["poll_interval_seconds"] = _clamp_int(
        section.get("poll_interval_seconds"), DEFAULT_POLL_INTERVAL_SECONDS, 10, 3600)
    settings["task_label"] = _valid_label(section.get("task_label"), TASK_LABEL)
    settings["running_label"] = _valid_label(section.get("running_label"), RUNNING_LABEL)
    settings["done_label"] = _valid_label(section.get("done_label"), DONE_LABEL)
    settings["failed_label"] = _valid_label(section.get("failed_label"), FAILED_LABEL)
    raw_actors = section.get("allowed_actors")
    if isinstance(raw_actors, list):
        actors: List[str] = []
        for item in raw_actors:
            if not isinstance(item, str):
                continue
            login = item.strip().lower().lstrip("@")
            if LOGIN_PATTERN.match(login) and login not in actors:
                actors.append(login)
        # 명시적으로 준 목록은 빈 목록도 그대로 존중한다(fail-closed).
        settings["allowed_actors"] = actors
    settings["max_body_bytes"] = _clamp_int(section.get("max_body_bytes"),
                                            MAX_BODY_BYTES, 1, MAX_BODY_BYTES)
    settings["per_page"] = _clamp_int(section.get("per_page"), 20, 1, 100)
    settings["state_file"] = _safe_state_file(section.get("state_file"))
    return settings


# ---------------------------------------------------------------------------
# 검증 헬퍼
# ---------------------------------------------------------------------------

def validate_repo(repo: Any) -> str:
    """'owner/repo' 형식만 허용 — 빈 조각 · 경로 이동 · 개행/쿼리/조각 주입 차단."""
    value = str(repo or "").strip()
    parts = value.split("/")
    if (len(parts) != 2 or not parts[0] or not parts[1] or ".." in value
            or any(ch.isspace() or ch in "?#" for ch in value)):
        raise IssueQueueError("저장소 형식 오류")
    return value


def parse_task_body(body: Any, *, max_bytes: int = MAX_BODY_BYTES) -> Tuple[str, str]:
    """Issue 본문에서 `/task <repo_alias> <지시문>` 만 파싱한다(실패 시 IssueQueueError).

    - 본문은 문자열이어야 하고 UTF-8 바이트 기준 상한(기본·최대 32KB)을 넘으면 거부.
    - `/task` 외의 명령(`/update`, `/setkey` 등)과 셸 제어문자는 거부한다.
    - 지시문은 데이터로만 다뤄지며 어떤 셸 명령도 실행하지 않는다.
    """
    if not isinstance(body, str):
        raise IssueQueueError("본문 없음")
    limit = min(int(max_bytes), MAX_BODY_BYTES)
    if len(body.encode("utf-8", "replace")) > limit:
        raise IssueQueueError(f"본문이 {limit}바이트 상한 초과")
    raw = body.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not raw:
        raise IssueQueueError("본문 비어 있음")
    if "\x00" in raw or any(ord(ch) < 32 and ch not in "\n\t" for ch in raw):
        raise IssueQueueError("본문에 제어문자 포함")
    command, rest = parse_bot_command(raw)
    if command != "task":
        raise IssueQueueError("허용되지 않은 명령( /task 만 허용)")
    parts = rest.split(None, 1)
    if len(parts) < 2 or not parts[1].strip():
        raise IssueQueueError("/task 저장소별칭 지시문 형식 오류")
    alias, instruction = parts[0].strip(), parts[1].strip()
    if not ALIAS_PATTERN.match(alias):
        raise IssueQueueError("저장소 별칭 형식 오류")
    return alias, instruction


def _norm_login(value: Any) -> str:
    return str(value or "").strip().lower()


def _label_list(raw: Any) -> List[str]:
    """라벨 목록 응답([{"name": ...}] 또는 ["..."]) → 이름 목록."""
    if not isinstance(raw, list):
        return []
    out: List[str] = []
    for item in raw:
        if isinstance(item, dict) and isinstance(item.get("name"), str):
            out.append(item["name"].strip())
        elif isinstance(item, str):
            out.append(item.strip())
    return [name for name in out if name]


def _label_names(issue: Dict[str, Any]) -> List[str]:
    return _label_list(issue.get("labels"))


def _header(resp: Any, name: str) -> str:
    headers = getattr(resp, "headers", None)
    if not isinstance(headers, dict):
        return ""
    target = name.lower()
    for key, value in headers.items():
        if str(key).lower() == target:
            return str(value or "").strip()
    return ""


def _safe_etag(value: Any) -> str:
    etag = str(value or "").strip()
    if not etag or len(etag) > MAX_ETAG_LENGTH or any(ch in etag for ch in "\r\n\x00"):
        return ""
    return etag


# ---------------------------------------------------------------------------
# Issue 큐
# ---------------------------------------------------------------------------

class IssueQueue:
    """GitHub Issue `s21-task` 큐 — 기본 비활성, 켜져도 모든 보안 조건을 fail-closed 로 강제한다."""

    def __init__(self, env: Optional[Dict[str, Any]] = None, config: Any = None, *,
                 transport: Any = None, now_fn: Optional[Callable[[], float]] = None,
                 log: Optional[Callable[[str], None]] = None,
                 state_path: Any = None, api_base: str = "https://api.github.com") -> None:
        self.env: Dict[str, Any] = dict(env or {})
        self.settings = build_settings(config)
        self.transport = transport or UrllibTransport()
        self.now_fn = now_fn or time.time
        self.log = log or (lambda msg: None)
        self.api_base = str(api_base or "https://api.github.com").rstrip("/")
        self.redactor = make_redactor(self.env)
        token = str(self.env.get("GITHUB_TOKEN") or "").strip()
        self.token = token
        if token:
            self.redactor.add(token)
        raw_state_path = Path(state_path) if state_path else None
        if raw_state_path is None and self.settings.get("state_file"):
            raw_state_path = Path(self.settings["state_file"])
        self.state_path: Optional[Path] = raw_state_path
        self._memory_state: Dict[str, Any] = {"version": STATE_VERSION, "repos": {}}

    @property
    def enabled(self) -> bool:
        return self.settings["enabled"] is True

    # ------------------------------------------------------------------ 상태 저장 (ETag)

    def _load_state(self) -> Dict[str, Any]:
        if self.state_path is None:
            return json.loads(json.dumps(self._memory_state))
        try:
            raw = self.state_path.read_text(encoding="utf-8")
            data = json.loads(raw)
        except (OSError, ValueError, UnicodeDecodeError):
            return {"version": STATE_VERSION, "repos": {}}
        if not isinstance(data, dict) or not isinstance(data.get("repos"), dict):
            return {"version": STATE_VERSION, "repos": {}}
        return data

    def _save_state(self, data: Dict[str, Any]) -> None:
        if self.state_path is None:
            self._memory_state = json.loads(json.dumps(data))
            return
        payload = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
        parent = self.state_path.parent
        parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            prefix=self.state_path.name + ".", suffix=".tmp", dir=str(parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(payload)
                handle.flush()
                try:
                    os.fsync(handle.fileno())
                except OSError:
                    pass
            os.replace(tmp_name, self.state_path)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    def _repo_state(self, data: Dict[str, Any], repo: str) -> Dict[str, Any]:
        repos = data.setdefault("repos", {})
        entry = repos.get(repo)
        if not isinstance(entry, dict):
            entry = {}
            repos[repo] = entry
        return entry

    def _update_state(self, repo: str, *, etag: str, status: str) -> None:
        data = self._load_state()
        entry = self._repo_state(data, repo)
        if etag:
            entry["etag"] = etag
        entry["last_status"] = status
        entry["last_polled_at"] = float(self.now_fn())
        try:
            self._save_state(data)
        except OSError as exc:
            self.log(f"[WARN] issue_queue: state save failed: {type(exc).__name__}")

    # ------------------------------------------------------------------ GitHub API

    def _request(self, method: str, path: str, payload: Any = None, *,
                 headers: Optional[Dict[str, str]] = None,
                 allow_304: bool = False) -> Tuple[int, Any, Any]:
        if not self.token:
            raise IssueQueueError("GITHUB_TOKEN 미설정")
        url = self.api_base + path
        req_headers = {
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/vnd.github+json",
            "User-Agent": f"s21-worker-issue-queue/{VERSION}",
        }
        if payload is not None:
            req_headers["Content-Type"] = "application/json"
        if headers:
            req_headers.update(headers)
        try:
            resp = self.transport.request(method, url, req_headers, payload, 20)
        except Exception as exc:  # 토큰·URL 이 섞일 수 있어 타입만
            raise IssueQueueError(f"GitHub API 네트워크 오류: {type(exc).__name__}")
        status = int(resp.status)
        if allow_304 and status == 304:
            return 304, None, resp
        if not (200 <= status <= 299):
            raise IssueQueueError(f"GitHub API HTTP {status}")
        if status == 204:
            return status, {}, resp
        try:
            data = resp.json()
        except (ValueError, AttributeError):
            raise IssueQueueError("GitHub API 응답이 JSON 이 아님")
        return status, data, resp

    def _is_private_repo(self, repo: str) -> bool:
        _status, data, _resp = self._request("GET", f"/repos/{repo}")
        if not isinstance(data, dict):
            return False
        return data.get("private") is True

    def _list_issues(self, repo: str, etag: str) -> Tuple[int, Any, str]:
        label = urlparse.quote(self.settings["task_label"], safe="")
        path = (f"/repos/{repo}/issues?labels={label}&state=open"
                f"&per_page={int(self.settings['per_page'])}&sort=created&direction=asc")
        headers = {"If-None-Match": etag} if etag else None
        status, data, resp = self._request("GET", path, headers=headers, allow_304=True)
        if status == 304:
            return 304, None, etag
        if not isinstance(data, list):
            raise IssueQueueError("이슈 목록 응답 형식 오류")
        new_etag = _safe_etag(_header(resp, "etag"))
        return status, data, new_etag

    def _labeler_login(self, repo: str, number: int) -> str:
        """`s21-task` 라벨을 마지막으로 부착한 `labeled` 이벤트 actor.login (없으면 '')."""
        _status, events, _resp = self._request(
            "GET", f"/repos/{repo}/issues/{number}/timeline?per_page=100")
        if not isinstance(events, list):
            return ""
        target = self.settings["task_label"].lower()
        last_actor = ""
        for event in events:
            if not isinstance(event, dict) or event.get("event") != "labeled":
                continue
            label = event.get("label")
            name = label.get("name") if isinstance(label, dict) else ""
            if str(name or "").strip().lower() != target:
                continue
            actor = event.get("actor")
            login = actor.get("login") if isinstance(actor, dict) else ""
            last_actor = _norm_login(login)
        return last_actor

    def _add_label(self, repo: str, number: int, label: str) -> bool:
        """이슈에 라벨을 부착하고 응답에 그 라벨이 확인될 때만 True."""
        _status, data, _resp = self._request(
            "POST", f"/repos/{repo}/issues/{number}/labels", {"labels": [label]})
        labels = _label_list(data)
        return label.lower() in {name.lower() for name in labels}

    def _claim(self, repo: str, number: int) -> bool:
        """`s21-running` 라벨 부착으로 선점한다. 응답에 라벨이 확인될 때만 True."""
        return self._add_label(repo, number, self.settings["running_label"])

    def finish_task(self, task: Any, *, success: bool) -> bool:
        """선점한 작업에 결과 라벨(`s21-done`/`s21-failed`)을 부착한다.

        비활성 · 잘못된 작업 · API 오류 · 응답 미확인은 모두 False(fail-closed).
        """
        if not self.enabled or not self.token:
            return False
        try:
            repo = validate_repo(getattr(task, "repo", None))
        except IssueQueueError:
            return False
        number = getattr(task, "issue_number", None)
        if isinstance(number, bool) or not isinstance(number, int) or number <= 0:
            return False
        label = self.settings["done_label"] if success else self.settings["failed_label"]
        try:
            confirmed = self._add_label(repo, number, label)
        except IssueQueueError as exc:
            reason = self.redactor.redact(str(exc))[:200]
            self.log(f"[WARN] issue_queue: label update failed: {reason}")
            return False
        if not confirmed:
            self.log(f"[WARN] issue_queue: label unconfirmed: {repo}#{number}")
        return confirmed

    # ------------------------------------------------------------------ 폴링

    def poll_once(self, repo: Any) -> PollResult:
        """Issue 큐 1회 폴링 — 최대 1건 선점. 기본 비활성이면 아무 것도 하지 않는다."""
        if not self.enabled:
            return PollResult(status="disabled", reason="issue_queue 비활성")
        if not self.token:
            return PollResult(status="error", reason="GITHUB_TOKEN 미설정")
        try:
            repo_name = validate_repo(repo)
        except IssueQueueError as exc:
            return PollResult(status="rejected", reason=str(exc))
        try:
            return self._poll(repo_name)
        except IssueQueueError as exc:
            reason = self.redactor.redact(str(exc))[:200]
            self.log(f"[WARN] issue_queue: {reason}")
            return PollResult(status="error", reason=reason)

    def _poll(self, repo: str) -> PollResult:
        state = self._load_state()
        etag = _safe_etag(self._repo_state(state, repo).get("etag"))
        status, issues, new_etag = self._list_issues(repo, etag)
        if status == 304:
            # 304 Not Modified — 본문 0 · 추가 요청 0 · 처리 0 (GitHub 무료 한도 소모 없음).
            return PollResult(status="not_modified", etag=etag)

        # 1) 비공개 저장소 한정 — 확인 전에는 어떤 Issue 도 처리하지 않는다(fail-closed).
        if not self._is_private_repo(repo):
            return PollResult(status="rejected", reason="비공개 저장소 아님(또는 확인 불가)")

        allowed = set(self.settings["allowed_actors"])
        running_label = self.settings["running_label"].lower()
        done_label = self.settings["done_label"].lower()
        failed_label = self.settings["failed_label"].lower()
        last_reason = "대상 없음"
        candidates = sorted(
            (item for item in issues if isinstance(item, dict) and "pull_request" not in item),
            key=lambda it: it.get("number") if isinstance(it.get("number"), int) else 0,
        )
        for issue in candidates:
            number = issue.get("number")
            if isinstance(number, bool) or not isinstance(number, int) or number <= 0:
                last_reason = "Issue 번호 오류"
                continue

            labels = _label_names(issue)
            lowered = {name.lower() for name in labels}
            if running_label in lowered:
                last_reason = "이미 선점됨(s21-running)"
                continue
            if done_label in lowered or failed_label in lowered:
                last_reason = "이미 처리 완료 라벨"
                continue

            # 2) 작성자 검증
            user = issue.get("user")
            author = _norm_login(user.get("login") if isinstance(user, dict) else "")
            if not author or author not in allowed:
                last_reason = "작성자 미허용"
                continue

            # 3) 본문만 파싱(댓글 제외) · 32KB 상한 · /task 명령 검증
            try:
                alias, instruction = parse_task_body(
                    issue.get("body"), max_bytes=int(self.settings["max_body_bytes"]))
            except IssueQueueError as exc:
                last_reason = f"본문 거부: {exc}"
                continue

            # 2) 라벨 부착 주체(labeled 이벤트 actor) 검증
            labeler = self._labeler_login(repo, number)
            if not labeler or labeler not in allowed:
                last_reason = "라벨 부착 주체 미허용"
                continue

            # 3) 선점 락 — s21-running 라벨 부착 성공 시에만 작업 반환
            if not self._claim(repo, number):
                last_reason = "선점 실패"
                continue

            task = QueueTask(
                repo=repo,
                issue_number=number,
                title=self.redactor.redact(str(issue.get("title") or ""))[:200],
                alias=alias,
                instruction=self.redactor.redact(instruction),
                author=author,
                issue_url=str(issue.get("html_url") or ""),
                labels=tuple(labels),
            )
            self._update_state(repo, etag=new_etag, status="claimed")
            self.log(f"[INFO] issue_queue: claimed {repo}#{number}")
            return PollResult(status="claimed", reason="선점 완료", task=task, etag=new_etag)

        self._update_state(repo, etag=new_etag, status="no_task")
        return PollResult(status="no_task", reason=self.redactor.redact(last_reason)[:200],
                          etag=new_etag)

#!/usr/bin/env python3
"""s21-github-watcher — 갤럭시 S21 Termux용 GitHub PR/CI 감시 키트.

공유 GitHub 저장소(기본 7곳)의 새 커밋 · PR 상태 변화 · CI 완료 결과를
주기적으로 확인하고, 변화가 있을 때만 텔레그램으로 알린다.

- Python 표준 라이브러리만 사용 (Termux `pkg install python` 후 pip 불필요)
- 저장소 목록/간격/상한은 모두 config.json 에서 읽는다 (코드 하드코딩 없음)
- 토큰은 환경변수 또는 .env 에서만 읽고 로그에 절대 출력하지 않는다
- 상태는 state.json 에 atomic write (임시 파일 → os.replace)
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib import error as urlerror
from urllib import parse as urlparse
from urllib import request as urlrequest

VERSION = "1.0.0"
KST = timezone(timedelta(hours=9))

# CI run conclusion → 알림 제목. 여기 없는 결론(skipped/neutral 등)은 알림하지 않는다.
CI_ALERT_CONCLUSIONS = ("success", "failure", "cancelled", "timed_out", "startup_failure")
CI_LABEL_BY_CONCLUSION = {
    "success": "CI SUCCESS",
    "failure": "CI FAILED",
    "timed_out": "CI FAILED",
    "startup_failure": "CI FAILED",
    "cancelled": "CI CANCELLED",
}

DEFAULTS: Dict[str, Any] = {
    "repos": [],
    "default_branch": "main",
    "poll_seconds": 120,
    "dedupe_ttl_seconds": 600,
    "max_alerts_per_run": 8,
    "allowed_worker_commands": ["open", "state", "screenshot"],
    "github_api_base": "https://api.github.com",
    "telegram_api_base": "https://api.telegram.org",
    "request_timeout_seconds": 15,
    "rate_limit_warn_threshold": 50,
    "max_retries": 2,
    "backoff_base_seconds": 1.0,
}

REPO_PATTERN = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
ENV_KEY_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


class ConfigError(Exception):
    """설정/환경변수 오류."""


class NetworkError(Exception):
    """네트워크 연결 실패. 메시지에 URL/토큰을 남기지 않는다."""


class GitHubApiError(Exception):
    """GitHub API 오류 응답."""

    def __init__(self, status: Optional[int] = None, message: str = "") -> None:
        self.status = status
        text = message or "github api error"
        if status is not None:
            text = f"GitHub API error (status={status}): {text}"
        super().__init__(text)


# ---------------------------------------------------------------------------
# 비밀값 가리기 / 안전 로그
# ---------------------------------------------------------------------------

class Redactor:
    """토큰과 Authorization 헤더 값을 로그 문자열에서 지운다."""

    _AUTH_RE = re.compile(r"(?i)(authorization\s*[:=]\s*)(?:bearer\s+)?\S+")
    _BEARER_RE = re.compile(r"(?i)(bearer\s+)\S+")

    def __init__(self, secrets: Optional[List[Any]] = None) -> None:
        values = []
        for secret in secrets or []:
            if secret is None:
                continue
            text = str(secret).strip()
            if text:
                values.append(text)
        # 긴 값부터 치환해야 부분 문자열 문제를 피할 수 있다.
        self._secrets = sorted(set(values), key=len, reverse=True)

    def __call__(self, text: Any) -> str:
        out = str(text)
        for secret in self._secrets:
            out = out.replace(secret, "***")
        out = self._AUTH_RE.sub(r"\1***", out)
        out = self._BEARER_RE.sub(r"\1***", out)
        return out


def make_safe_logger(sink: Optional[Callable[[str], Any]] = None, env: Optional[Dict[str, Any]] = None) -> Callable[[str], None]:
    """모든 로그를 Redactor 로 거른 뒤 sink 로 보낸다."""
    sink = sink or (lambda msg: print(msg))
    env = env or {}
    redactor = Redactor([
        env.get("GITHUB_TOKEN"),
        env.get("TELEGRAM_BOT_TOKEN"),
        env.get("WORKER_TRIGGER_SECRET"),
    ])

    def safe_log(message: Any) -> None:
        sink(redactor(str(message)))

    return safe_log


# ---------------------------------------------------------------------------
# 설정 / 환경변수 / 상태 저장
# ---------------------------------------------------------------------------

def normalize_repos(raw: Any, default_branch: str = "main") -> List[Dict[str, str]]:
    """repos 목록을 [{'repo': 'owner/name', 'branch': 'main'}] 형태로 정규화한다.

    지원 형식:
      - "owner/name"
      - {"repo": "owner/name", "branch": "main"}
      - {"owner": "owner", "repo": "name"}
      - {"repo": "name", "owner": "owner", ...}  (owner 키가 따로 있는 경우)
    """
    if raw is None:
        return []
    if isinstance(raw, dict):
        raw = list(raw.values()) if all(isinstance(v, dict) for v in raw.values()) else []
    if not isinstance(raw, list):
        raise ConfigError("repos must be a list")

    out: List[Dict[str, str]] = []
    seen = set()
    for item in raw:
        branch = None
        if isinstance(item, str):
            repo = item.strip()
        elif isinstance(item, dict):
            owner = item.get("owner")
            name = item.get("repo") or item.get("name") or ""
            name = str(name).strip()
            if owner and "/" not in name:
                repo = f"{str(owner).strip()}/{name}"
            else:
                repo = name
            branch = item.get("branch")
        else:
            raise ConfigError(f"invalid repo entry: {item!r}")

        if not REPO_PATTERN.match(repo):
            raise ConfigError(f"invalid repo name: {repo!r} (expected owner/name)")
        if repo in seen:
            continue
        seen.add(repo)
        branch_text = str(branch).strip() if branch else ""
        out.append({"repo": repo, "branch": branch_text or default_branch})
    return out


def config_repos(config: Dict[str, Any]) -> List[Dict[str, str]]:
    raw = config.get("repos")
    if raw is None:
        raw = config.get("repositories")
    default_branch = str(config.get("default_branch") or "main").strip() or "main"
    repos = normalize_repos(raw if raw is not None else [], default_branch)
    return repos


def load_config(path: Any) -> Dict[str, Any]:
    """config.json 을 읽어 기본값과 합치고 repos 를 정규화한다."""
    config_path = Path(path)
    if not config_path.exists():
        raise ConfigError(f"config not found: {config_path} (cp config.example.json config.json)")
    try:
        raw = json.loads(config_path.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise ConfigError(f"config is not valid JSON: {config_path}: {exc}") from None
    if not isinstance(raw, dict):
        raise ConfigError(f"config root must be an object: {config_path}")

    cfg: Dict[str, Any] = dict(DEFAULTS)
    cfg.update(raw)
    cfg["repos"] = config_repos(cfg)

    for key in ("poll_seconds", "dedupe_ttl_seconds", "max_alerts_per_run", "request_timeout_seconds",
                "rate_limit_warn_threshold", "max_retries"):
        try:
            cfg[key] = int(cfg.get(key, DEFAULTS[key]))
        except (TypeError, ValueError):
            raise ConfigError(f"config value must be an integer: {key}") from None
    try:
        cfg["backoff_base_seconds"] = float(cfg.get("backoff_base_seconds", 1.0))
    except (TypeError, ValueError):
        raise ConfigError("config value must be a number: backoff_base_seconds") from None

    allowed = cfg.get("allowed_worker_commands")
    if not isinstance(allowed, list) or not all(isinstance(c, str) for c in allowed):
        raise ConfigError("allowed_worker_commands must be a list of strings")
    return cfg


def parse_env_file(path: Any) -> Dict[str, str]:
    """KEY=VALUE 형식의 .env 파일을 파싱한다. 없으면 빈 dict."""
    env_path = Path(path)
    result: Dict[str, str] = {}
    if not env_path.exists():
        return result
    try:
        content = env_path.read_text(encoding="utf-8")
    except OSError:
        return result
    for raw_line in content.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].lstrip()
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if not ENV_KEY_PATTERN.match(key):
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        result[key] = value
    return result


def load_env(env_path: Any = ".env", environ: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    """환경변수 우선, 없으면 .env 값. (process env > .env)"""
    env = parse_env_file(env_path)
    source = os.environ if environ is None else environ
    env.update(source)
    return env


def load_state(path: Any) -> Dict[str, Any]:
    """state.json 을 읽는다. 없거나 깨졌으면 새 상태로 시작한다."""
    state_path = Path(path)
    if not state_path.exists():
        return {"version": 1, "repos": {}}
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("repos", {}), dict):
            data.setdefault("version", 1)
            data.setdefault("repos", {})
            return data
    except (ValueError, OSError):
        pass
    # 깨진 상태 파일은 지우지 않고 .corrupt 로 보존한다.
    backup = state_path.with_suffix(state_path.suffix + ".corrupt")
    try:
        os.replace(state_path, backup)
    except OSError:
        pass
    return {"version": 1, "repos": {}}


def save_state(path: Any, state: Dict[str, Any]) -> None:
    """임시 파일에 쓰고 os.replace 로 원자적으로 교체한다."""
    state_path = Path(path)
    if state_path.parent and str(state_path.parent) not in ("", "."):
        state_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = state_path.with_name(f".{state_path.name}.tmp.{os.getpid()}")
    payload = json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True)
    try:
        with open(tmp, "w", encoding="utf-8") as handle:
            handle.write(payload)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, state_path)
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass


# ---------------------------------------------------------------------------
# HTTP 전송 계층 (테스트에서는 transport 를 주입)
# ---------------------------------------------------------------------------

class HttpResponse:
    __slots__ = ("status", "headers", "body")

    def __init__(self, status: int, headers: Optional[Dict[str, Any]] = None, body: Any = b"") -> None:
        self.status = int(status)
        self.headers = {str(k).lower(): str(v) for k, v in (headers or {}).items()}
        if isinstance(body, bytes):
            self.body = body
        elif isinstance(body, str):
            self.body = body.encode("utf-8")
        elif body is None:
            self.body = b""
        else:
            self.body = json.dumps(body, ensure_ascii=False).encode("utf-8")

    def json(self) -> Any:
        if not self.body:
            return None
        return json.loads(self.body.decode("utf-8", errors="replace"))

    def text(self) -> str:
        return self.body.decode("utf-8", errors="replace")


class UrllibTransport:
    """표준 라이브러리 urllib 기반 전송 계층."""

    def request(self, method: str, url: str, headers: Optional[Dict[str, str]] = None,
                body: Any = None, timeout: float = 15) -> HttpResponse:
        hdrs = dict(headers or {})
        data = None
        if body is not None:
            if isinstance(body, bytes):
                data = body
            elif isinstance(body, str):
                data = body.encode("utf-8")
            else:
                data = json.dumps(body, ensure_ascii=False).encode("utf-8")
                hdrs.setdefault("Content-Type", "application/json")
        req = urlrequest.Request(url, data=data, headers=hdrs, method=method)
        try:
            with urlrequest.urlopen(req, timeout=timeout) as resp:
                status = getattr(resp, "status", 200)
                resp_headers = {k: v for k, v in resp.headers.items()}
                return HttpResponse(status, resp_headers, resp.read())
        except urlerror.HTTPError as exc:
            try:
                payload = exc.read()
            except Exception:
                payload = b""
            resp_headers = {}
            if exc.headers is not None:
                try:
                    resp_headers = {k: v for k, v in exc.headers.items()}
                except Exception:
                    resp_headers = {}
            return HttpResponse(exc.code, resp_headers, payload)
        except (urlerror.URLError, TimeoutError, OSError) as exc:
            # URL 에 토큰(텔레그램 봇)이 들어갈 수 있으므로 예외 문자열을 그대로 전달하지 않는다.
            raise NetworkError(f"network error: {type(exc).__name__}") from None


# ---------------------------------------------------------------------------
# 텔레그램
# ---------------------------------------------------------------------------

class TelegramSender:
    """텔레그램 Bot API sendMessage. 토큰이 포함된 URL 을 로그에 남기지 않는다."""

    def __init__(self, bot_token: str, chat_id: str, *, api_base: str = "https://api.telegram.org",
                 timeout: float = 15, transport: Any = None,
                 log: Optional[Callable[[str], None]] = None) -> None:
        self._bot_token = str(bot_token or "").strip()
        self._chat_id = str(chat_id or "").strip()
        self.api_base = str(api_base).rstrip("/")
        self.timeout = timeout
        self.transport = transport or UrllibTransport()
        self.log = log or (lambda msg: None)

    def send(self, text: str) -> bool:
        if not self._bot_token or not self._chat_id:
            self.log("[WARN] TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID is not set")
            return False
        url = f"{self.api_base}/bot{self._bot_token}/sendMessage"
        body = {
            "chat_id": self._chat_id,
            "text": text,
            "disable_web_page_preview": True,
        }
        headers = {"Content-Type": "application/json"}
        try:
            resp = self.transport.request("POST", url, headers, body, self.timeout)
        except Exception as exc:  # URL/토큰이 섞인 예외 메시지는 버리고 타입만 남긴다.
            self.log(f"[WARN] telegram request failed: {type(exc).__name__}")
            return False
        if not (200 <= resp.status < 300):
            self.log(f"[WARN] telegram HTTP {resp.status}")
            return False
        try:
            data = resp.json()
        except ValueError:
            self.log("[WARN] telegram response is not valid JSON")
            return False
        if isinstance(data, dict) and data.get("ok"):
            return True
        self.log("[WARN] telegram send failed (ok!=true)")
        return False


# ---------------------------------------------------------------------------
# GitHub API 클라이언트
# ---------------------------------------------------------------------------

class GitHubClient:
    """GitHub REST API GET + rate limit 경고 + 403/429 backoff."""

    def __init__(self, token: str, *, api_base: str = "https://api.github.com",
                 timeout: float = 15, transport: Any = None,
                 sleep_fn: Callable[[float], Any] = time.sleep,
                 max_retries: int = 2, backoff_base: float = 1.0,
                 rate_limit_warn_threshold: int = 50,
                 log: Optional[Callable[[str], None]] = None) -> None:
        self._token = str(token or "").strip()
        self.api_base = str(api_base).rstrip("/")
        self.timeout = timeout
        self.transport = transport or UrllibTransport()
        self.sleep_fn = sleep_fn
        self.max_retries = max(0, int(max_retries))
        self.backoff_base = float(backoff_base)
        self.rate_limit_warn_threshold = int(rate_limit_warn_threshold)
        self.log = log or (lambda msg: None)
        self._rate_warned = False

    def _headers(self) -> Dict[str, str]:
        return {
            "Authorization": f"Bearer {self._token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": f"s21-github-watcher/{VERSION}",
        }

    def _sanitize(self, text: Any) -> str:
        out = str(text)
        if self._token:
            out = out.replace(self._token, "***")
        out = re.sub(r"(?i)bearer\s+\S+", "Bearer ***", out)
        return out

    def _check_rate_limit(self, headers: Dict[str, str]) -> None:
        raw = headers.get("x-ratelimit-remaining")
        if raw is None:
            return
        try:
            remaining = int(raw)
        except ValueError:
            return
        if remaining < self.rate_limit_warn_threshold:
            if not self._rate_warned:
                reset_txt = ""
                reset_raw = headers.get("x-ratelimit-reset", "")
                if str(reset_raw).isdigit():
                    try:
                        reset_dt = datetime.fromtimestamp(int(reset_raw), tz=timezone.utc).astimezone(KST)
                        reset_txt = f" reset={reset_dt.strftime('%H:%M KST')}"
                    except (OverflowError, OSError, ValueError):
                        reset_txt = ""
                self.log(f"[WARN] GitHub rate limit low: remaining={remaining}{reset_txt}")
                self._rate_warned = True
        else:
            self._rate_warned = False

    def _retry_delay(self, resp: HttpResponse, attempt: int) -> float:
        retry_after = resp.headers.get("retry-after")
        if retry_after:
            try:
                return min(max(0.0, float(retry_after)), 60.0)
            except ValueError:
                pass
        if resp.status == 403 and resp.headers.get("x-ratelimit-remaining") == "0":
            reset_raw = resp.headers.get("x-ratelimit-reset", "")
            if str(reset_raw).isdigit():
                wait = int(reset_raw) - int(time.time())
                if wait > 0:
                    return min(float(wait), 60.0)
        return min(self.backoff_base * (2 ** attempt), 60.0)

    def _error_message(self, resp: HttpResponse) -> str:
        message = ""
        try:
            data = resp.json()
            if isinstance(data, dict):
                message = str(data.get("message") or "")
        except Exception:
            message = ""
        if not message:
            message = resp.text()[:200]
        return self._sanitize(message.strip())[:200]

    def get_json(self, path: str) -> Any:
        if not path.startswith("/"):
            path = "/" + path
        url = self.api_base + path
        attempt = 0
        while True:
            try:
                resp = self.transport.request("GET", url, self._headers(), None, self.timeout)
            except NetworkError:
                raise
            except Exception as exc:
                raise NetworkError(f"network error: {type(exc).__name__}") from None

            self._check_rate_limit(resp.headers)

            if 200 <= resp.status < 300:
                try:
                    return resp.json()
                except ValueError:
                    raise GitHubApiError(resp.status, "invalid JSON response") from None

            if resp.status in (403, 429) and attempt < self.max_retries:
                wait = self._retry_delay(resp, attempt)
                self.log(f"[WARN] GitHub HTTP {resp.status} backoff {wait:.1f}s (retry {attempt + 1}/{self.max_retries})")
                self.sleep_fn(wait)
                attempt += 1
                continue

            raise GitHubApiError(resp.status, self._error_message(resp))


# ---------------------------------------------------------------------------
# GitHub 응답 → 스냅샷/알림
# ---------------------------------------------------------------------------

@dataclass
class Alert:
    key: str
    text: str
    repo: str
    kind: str


@dataclass
class WatchResult:
    total_repos: int = 0
    repos_checked: int = 0
    errors: int = 0
    baseline_repos: int = 0
    sent_alerts: int = 0
    preview_alerts: int = 0
    failed_alerts: int = 0
    deduped: int = 0
    suppressed: int = 0
    alerts: List[Alert] = field(default_factory=list)
    summary_line: str = ""

    @property
    def baseline(self) -> bool:
        return self.baseline_repos > 0


def iso_now(now: datetime) -> str:
    return now.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _id_sort_key(value: str) -> Tuple[int, Any]:
    text = str(value)
    return (0, int(text)) if text.isdigit() else (1, text)


def _display_name(full: str) -> str:
    return full.split("/", 1)[1] if "/" in full else full


def extract_latest_commit(data: Any) -> Optional[Dict[str, str]]:
    if isinstance(data, list):
        if not data:
            return None
        item = data[0]
    elif isinstance(data, dict) and data.get("sha"):
        item = data
    else:
        return None
    if not isinstance(item, dict) or not item.get("sha"):
        return None
    sha = str(item["sha"])
    commit = item.get("commit") if isinstance(item.get("commit"), dict) else {}
    message = str(commit.get("message") or "").strip()
    first_line = message.splitlines()[0] if message else ""
    author = commit.get("author") if isinstance(commit.get("author"), dict) else {}
    return {
        "sha": sha,
        "short_sha": sha[:7],
        "message": first_line[:120],
        "date": str(author.get("date") or ""),
        "url": str(item.get("html_url") or ""),
    }


def extract_pulls(data: Any) -> Dict[str, Dict[str, Any]]:
    out: Dict[str, Dict[str, Any]] = {}
    if not isinstance(data, list):
        return out
    for pr in data[:10]:
        if not isinstance(pr, dict) or pr.get("number") is None:
            continue
        number = pr.get("number")
        head = pr.get("head") if isinstance(pr.get("head"), dict) else {}
        user = pr.get("user") if isinstance(pr.get("user"), dict) else {}
        out[str(number)] = {
            "number": number,
            "title": str(pr.get("title") or "")[:140],
            "state": str(pr.get("state") or "").lower(),
            "merged": bool(pr.get("merged_at")),
            "merged_at": pr.get("merged_at"),
            "merge_commit_sha": str(pr.get("merge_commit_sha") or ""),
            "updated_at": str(pr.get("updated_at") or ""),
            "head_sha": str(head.get("sha") or ""),
            "user": str(user.get("login") or ""),
            "url": str(pr.get("html_url") or ""),
            "draft": bool(pr.get("draft")),
        }
    return out


def extract_runs(data: Any) -> Dict[str, Dict[str, Any]]:
    out: Dict[str, Dict[str, Any]] = {}
    if isinstance(data, dict):
        runs = data.get("workflow_runs")
    else:
        runs = data
    if not isinstance(runs, list):
        return out
    for run in runs[:5]:
        if not isinstance(run, dict) or run.get("id") is None:
            continue
        run_id = run.get("id")
        conclusion = run.get("conclusion")
        out[str(run_id)] = {
            "id": run_id,
            "name": str(run.get("name") or run.get("display_title") or "workflow")[:100],
            "status": str(run.get("status") or "").lower(),
            "conclusion": str(conclusion).lower() if conclusion else None,
            "head_sha": str(run.get("head_sha") or ""),
            "head_branch": str(run.get("head_branch") or ""),
            "url": str(run.get("html_url") or ""),
            "updated_at": str(run.get("updated_at") or ""),
            "run_number": run.get("run_number"),
            "event": str(run.get("event") or ""),
        }
    return out


def pr_transition(prev: Dict[str, Any], cur: Dict[str, Any]) -> Optional[str]:
    """이전 PR 스냅샷과 현재 스냅샷을 비교해 opened/updated/merged/closed 중 하나를 돌려준다."""
    prev_state = str(prev.get("state") or "").lower()
    cur_state = str(cur.get("state") or "").lower()
    prev_merged = bool(prev.get("merged"))
    cur_merged = bool(cur.get("merged"))

    if cur_merged and not prev_merged:
        return "merged"
    if cur_state == "closed" and prev_state != "closed":
        return "closed"
    if cur_state == "open" and prev_state == "closed":
        return "updated"  # 다시 열린 PR
    if cur_state == "open" and prev_state == "open":
        if (cur.get("updated_at") != prev.get("updated_at")
                or cur.get("head_sha") != prev.get("head_sha")
                or cur.get("title") != prev.get("title")
                or bool(cur.get("draft")) != bool(prev.get("draft"))):
            return "updated"
    return None


def build_commit_alert(display: str, full: str, branch: str, latest: Dict[str, str]) -> Alert:
    sha = latest["sha"]
    url = latest.get("url") or f"https://github.com/{full}/commit/{sha}"
    line = f"{latest.get('short_sha') or sha[:7]} {latest.get('message') or ''}".rstrip()
    text = "\n".join([
        f"[{display}]",
        "NEW COMMIT",
        line,
        f"Branch: {branch}",
        url,
    ])
    return Alert(key=f"{full}:commit:{sha}:new", text=text, repo=full, kind="commit")


def build_pr_alert(display: str, full: str, label: str, cur: Dict[str, Any]) -> Alert:
    title_map = {
        "opened": "PR OPENED",
        "updated": "PR UPDATED",
        "merged": "PR MERGED",
        "closed": "PR CLOSED",
    }
    lines = [f"[{display}]", title_map.get(label, f"PR {label.upper()}")]
    lines.append(f"#{cur.get('number')} {cur.get('title') or ''}".rstrip())
    if label == "merged":
        merge_sha = str(cur.get("merge_commit_sha") or "")[:7]
        if merge_sha:
            lines.append(f"Merge commit: {merge_sha}")
    elif label == "updated":
        lines.append(f"State: {str(cur.get('state') or '').upper()}")
        if cur.get("head_sha"):
            lines.append(f"Commit: {str(cur['head_sha'])[:7]}")
    elif label == "closed":
        lines.append("State: CLOSED")
    elif label == "opened":
        if cur.get("user"):
            lines.append(f"Author: {cur['user']}")
    url = cur.get("url") or f"https://github.com/{full}/pull/{cur.get('number')}"
    lines.append(url)
    return Alert(key=f"{full}:pr:{cur.get('number')}:{label}", text="\n".join(lines), repo=full, kind="pr")


def ci_label(conclusion: Optional[str]) -> str:
    if not conclusion:
        return "CI COMPLETED"
    return CI_LABEL_BY_CONCLUSION.get(conclusion, f"CI {conclusion.upper()}")


def build_ci_alert(display: str, full: str, run: Dict[str, Any], kst_now: datetime) -> Alert:
    lines = [f"[{display}]", ci_label(run.get("conclusion"))]
    lines.append(f"Workflow: {run.get('name') or 'workflow'}")
    if run.get("head_sha"):
        lines.append(f"Commit: {str(run['head_sha'])[:7]}")
    if run.get("head_branch"):
        lines.append(f"Branch: {run['head_branch']}")
    lines.append(f"시간: {kst_now.strftime('%H:%M')} KST")
    url = run.get("url") or f"https://github.com/{full}/actions/runs/{run.get('id')}"
    lines.append(url)
    key = f"{full}:ci:{run.get('id')}:{run.get('conclusion')}"
    return Alert(key=key, text="\n".join(lines), repo=full, kind="ci")


# ---------------------------------------------------------------------------
# 핵심 감시 1회 실행
# ---------------------------------------------------------------------------

def watch_once(config: Dict[str, Any], env: Dict[str, Any], state: Dict[str, Any], *,
               now: Optional[datetime] = None, transport: Any = None, sender: Any = None,
               dry_run: bool = False, init_baseline: bool = False,
               sleep_fn: Callable[[float], Any] = time.sleep,
               log: Optional[Callable[[str], None]] = None) -> WatchResult:
    """저장소 전체를 한 번 점검한다.

    - state 를 제자리에서 갱신한다. 저장(save_state)은 호출자(main)가 한다.
    - init_baseline=True 이면 현재 상태를 기준선으로만 저장하고 알림 0건.
    - dry_run=True 이면 텔레그램 발송 없이 알림 본문만 로그로 출력한다.
    """
    sink = log or (lambda msg: print(msg))
    env = env or {}
    safe_log = make_safe_logger(sink, env)

    if now is None:
        now = datetime.now(timezone.utc)
    elif now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    now_ts = now.timestamp()
    kst_now = now.astimezone(KST)

    cfg: Dict[str, Any] = dict(DEFAULTS)
    cfg.update(config or {})
    try:
        repos = config_repos(cfg)
    except ConfigError as exc:
        safe_log(f"[ERROR] {exc}")
        raise

    dedupe_ttl = float(cfg.get("dedupe_ttl_seconds", 600))
    try:
        max_alerts = int(cfg.get("max_alerts_per_run", 8))
        timeout = float(cfg.get("request_timeout_seconds", 15))
        max_retries = int(cfg.get("max_retries", 2))
        backoff_base = float(cfg.get("backoff_base_seconds", 1.0))
        rate_warn = int(cfg.get("rate_limit_warn_threshold", 50))
    except (TypeError, ValueError):
        raise ConfigError("invalid numeric config value") from None

    token = str(env.get("GITHUB_TOKEN") or "").strip()
    if not token:
        raise ConfigError("GITHUB_TOKEN is not set (put it in .env or environment)")

    transport = transport or UrllibTransport()
    client = GitHubClient(
        token,
        api_base=str(cfg.get("github_api_base") or DEFAULTS["github_api_base"]),
        timeout=timeout,
        transport=transport,
        sleep_fn=sleep_fn,
        max_retries=max_retries,
        backoff_base=backoff_base,
        rate_limit_warn_threshold=rate_warn,
        log=safe_log,
    )

    if sender is None and not dry_run:
        bot_token = str(env.get("TELEGRAM_BOT_TOKEN") or "").strip()
        chat_id = str(env.get("TELEGRAM_CHAT_ID") or "").strip()
        if not bot_token or not chat_id:
            raise ConfigError("TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID is not set")
        sender = TelegramSender(
            bot_token,
            chat_id,
            api_base=str(cfg.get("telegram_api_base") or DEFAULTS["telegram_api_base"]),
            timeout=timeout,
            transport=transport,
            log=safe_log,
        )

    if not isinstance(state, dict):
        state = {"version": 1, "repos": {}}
    state.setdefault("version", 1)
    state_repos = state.setdefault("repos", {})
    if not isinstance(state_repos, dict):
        state_repos = {}
        state["repos"] = state_repos

    result = WatchResult(total_repos=len(repos))
    pending: List[Tuple[str, Alert]] = []

    for entry in repos:
        full = entry["repo"]
        branch = entry["branch"]
        display = _display_name(full)
        try:
            commit_data = client.get_json(f"/repos/{full}/commits/{urlparse.quote(branch, safe='')}?per_page=1")
            pr_data = client.get_json(f"/repos/{full}/pulls?state=all&sort=updated&direction=desc&per_page=10")
            runs_data = client.get_json(f"/repos/{full}/actions/runs?per_page=5")

            latest = extract_latest_commit(commit_data)
            cur_prs = extract_pulls(pr_data)
            cur_runs = extract_runs(runs_data)

            existing = state_repos.get(full)
            rs: Dict[str, Any] = dict(existing) if isinstance(existing, dict) else {}
            is_baseline = bool(init_baseline) or not rs.get("initialized")
            result.repos_checked += 1

            if is_baseline:
                # 첫 관찰(또는 --init-baseline): 조용히 기준선만 저장한다.
                state_repos[full] = {
                    "initialized": True,
                    "last_branch": branch,
                    "last_commit": latest["sha"] if latest else None,
                    "last_pr_state": cur_prs,
                    "last_workflow_state": cur_runs,
                    "last_sent_keys": {} if init_baseline else (
                        rs.get("last_sent_keys") if isinstance(rs.get("last_sent_keys"), dict) else {}
                    ),
                    "updated_at": iso_now(now),
                }
                result.baseline_repos += 1
                continue

            prev_prs = rs.get("last_pr_state") if isinstance(rs.get("last_pr_state"), dict) else {}
            prev_runs = rs.get("last_workflow_state") if isinstance(rs.get("last_workflow_state"), dict) else {}
            prev_sha = rs.get("last_commit")
            sent_keys = rs.get("last_sent_keys") if isinstance(rs.get("last_sent_keys"), dict) else {}
            sent_keys = {str(k): v for k, v in sent_keys.items()}

            # TTL 이 지난 중복 방지 키는 정리한다.
            for key in [k for k, ts in sent_keys.items()
                        if not isinstance(ts, (int, float)) or (now_ts - float(ts)) >= dedupe_ttl]:
                sent_keys.pop(key, None)

            repo_alerts: List[Alert] = []

            # 1) 기본 브랜치 최신 커밋
            if latest and prev_sha and latest["sha"] != prev_sha:
                repo_alerts.append(build_commit_alert(display, full, branch, latest))

            # 2) PR 상태 변화
            for num_key in sorted(cur_prs.keys(), key=_id_sort_key):
                cur = cur_prs[num_key]
                prev = prev_prs.get(num_key)
                if not isinstance(prev, dict):
                    if cur.get("merged"):
                        label = "merged"
                    elif cur.get("state") == "closed":
                        label = "closed"
                    else:
                        label = "opened"
                else:
                    label = pr_transition(prev, cur)
                if label:
                    repo_alerts.append(build_pr_alert(display, full, label, cur))

            # 3) CI workflow runs 완료 결과 변화
            for rid in sorted(cur_runs.keys(), key=_id_sort_key):
                cur = cur_runs[rid]
                if cur.get("status") != "completed":
                    continue
                conclusion = cur.get("conclusion")
                if conclusion not in CI_ALERT_CONCLUSIONS:
                    continue
                prev = prev_runs.get(rid)
                if isinstance(prev, dict) and prev.get("status") == "completed" and prev.get("conclusion") == conclusion:
                    continue
                repo_alerts.append(build_ci_alert(display, full, cur, kst_now))

            # 쿨다운/중복 방지: 같은 이벤트 키는 dedupe_ttl_seconds 내 재발송하지 않는다.
            for alert in repo_alerts:
                if alert.key in sent_keys:
                    result.deduped += 1
                    safe_log(f"[DEDUPE] {alert.key}")
                    continue
                pending.append((full, alert))

            # 발송 여부와 무관하게 스냅샷은 최신으로 갱신한다.
            rs["initialized"] = True
            rs["last_branch"] = branch
            rs["last_commit"] = latest["sha"] if latest else prev_sha
            rs["last_pr_state"] = cur_prs
            rs["last_workflow_state"] = cur_runs
            rs["last_sent_keys"] = sent_keys
            rs["updated_at"] = iso_now(now)
            state_repos[full] = rs
        except Exception as exc:
            # 한 저장소 실패가 나머지 저장소 점검을 막지 않게 격리한다.
            result.errors += 1
            safe_log(f"[WARN] {full}: {type(exc).__name__}: {exc}")
            continue

    # 한 번에 너무 많은 알림이 가지 않도록 상한을 둔다.
    if max_alerts > 0 and len(pending) > max_alerts:
        result.suppressed = len(pending) - max_alerts
        pending = pending[:max_alerts]
        safe_log(f"[WARN] suppressed {result.suppressed} alert(s): max_alerts_per_run={max_alerts}")

    for full, alert in pending:
        rs_out = state_repos.get(full)
        if not isinstance(rs_out, dict):
            rs_out = {}
            state_repos[full] = rs_out
        sent_keys = rs_out.setdefault("last_sent_keys", {})
        if alert.key in sent_keys:
            result.deduped += 1
            safe_log(f"[DEDUPE] {alert.key}")
            continue
        if dry_run:
            result.preview_alerts += 1
            result.alerts.append(alert)
            safe_log("[DRY-RUN]\n" + alert.text)
            continue
        ok = False
        try:
            if hasattr(sender, "send"):
                ok = bool(sender.send(alert.text))
            elif callable(sender):
                ok = bool(sender(alert.text))
            else:
                safe_log("[WARN] no telegram sender configured")
                ok = False
        except Exception as exc:
            safe_log(f"[WARN] telegram send error: {type(exc).__name__}")
            ok = False
        if ok:
            sent_keys[alert.key] = now_ts
            result.sent_alerts += 1
            result.alerts.append(alert)
            safe_log(f"[SENT] {alert.key}")
        else:
            result.failed_alerts += 1
            safe_log(f"[WARN] alert not sent: {alert.key}")

    state["updated_at"] = iso_now(now)

    result.summary_line = (
        f"{kst_now.strftime('%Y-%m-%d %H:%M KST')} | repos={result.repos_checked}/{result.total_repos}"
        f" errors={result.errors} alerts={result.sent_alerts + result.preview_alerts}"
        f" deduped={result.deduped} baseline={result.baseline_repos}"
    )
    safe_log(result.summary_line)
    return result


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="watch_github.py",
        description="갤럭시 S21 Termux용 GitHub PR/CI 감시 (변화가 있을 때만 텔레그램 알림)",
    )
    parser.add_argument("--config", default="config.json", help="저장소/간격 설정 파일 (기본 config.json)")
    parser.add_argument("--state", default="state.json", help="상태 저장 파일 (기본 state.json)")
    parser.add_argument("--env", default=".env", help="토큰 .env 경로 (기본 .env)")
    parser.add_argument("--once", action="store_true", help="1회 실행 후 종료 (cron 용)")
    parser.add_argument("--dry-run", action="store_true", help="텔레그램 실제 발송 없이 출력만")
    parser.add_argument("--init-baseline", action="store_true",
                        help="현재 상태를 기준선으로만 저장하고 알림 0건 발송 후 종료")
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    args = build_arg_parser().parse_args(argv)

    env = load_env(args.env)

    def raw_log(message: str) -> None:
        print(message, flush=True)

    safe_log = make_safe_logger(raw_log, env)

    try:
        config = load_config(args.config)
    except ConfigError as exc:
        safe_log(f"[ERROR] {exc}")
        return 2

    if not str(env.get("GITHUB_TOKEN") or "").strip():
        safe_log("[ERROR] GITHUB_TOKEN is not set (check .env or environment)")
        return 2

    if not args.dry_run and not args.init_baseline:
        if not str(env.get("TELEGRAM_BOT_TOKEN") or "").strip() or not str(env.get("TELEGRAM_CHAT_ID") or "").strip():
            safe_log("[ERROR] TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID is not set (use --dry-run to preview)")
            return 2

    state_path = Path(args.state)
    state = load_state(state_path)
    transport = UrllibTransport()

    def run_cycle() -> WatchResult:
        result = watch_once(
            config,
            env,
            state,
            transport=transport,
            dry_run=args.dry_run,
            init_baseline=args.init_baseline,
            log=raw_log,
        )
        # --init-baseline 은 --dry-run 과 함께 써도 기준선 state 를 저장한다.
        # 일반 --dry-run 은 state 를 변경하지 않는다.
        if args.init_baseline or not args.dry_run:
            save_state(state_path, state)
        return result

    if args.init_baseline or args.once or args.dry_run:
        try:
            run_cycle()
        except ConfigError as exc:
            safe_log(f"[ERROR] {exc}")
            return 2
        except Exception as exc:
            safe_log(f"[ERROR] {type(exc).__name__}: {exc}")
            return 1
        return 0

    poll_seconds = max(10, int(config.get("poll_seconds", 120)))
    safe_log(f"[START] s21-github-watcher v{VERSION} polling every {poll_seconds}s "
             f"({len(config.get('repos', []))} repos). Ctrl+C to stop.")
    try:
        while True:
            try:
                run_cycle()
            except Exception as exc:
                safe_log(f"[WARN] cycle failed: {type(exc).__name__}: {exc}")
            time.sleep(poll_seconds)
    except KeyboardInterrupt:
        safe_log("[STOP] interrupted")
    return 0


if __name__ == "__main__":
    sys.exit(main())

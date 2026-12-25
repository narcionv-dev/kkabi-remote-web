#!/usr/bin/env python3
"""modules/github_watcher.py — GitHub PR/CI/커밋 감시 모듈 (독립형).

`tools/s21-github-watcher/watch_github.py` 로직을 s21-worker 모듈 인터페이스에 맞춰
독립적으로 담았다 (외부 파일 import 없음, 표준 라이브러리만).

- GITHUB_TOKEN 이 있을 때 기본 활성 (enabled_by_default=True)
- 저장소별 최신 커밋 · PR 상태 변화 · CI 완료 결과를 감지
- 첫 관찰은 기준선만 저장(알림 0건), 변화가 있을 때만 Alert 생성
- 같은 이벤트 키는 dedupe_ttl_seconds 내 재알림하지 않음 (발송 성공 후 기록)
"""

from __future__ import annotations

import json
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple
from urllib import parse as urlparse

from security import HttpResponse, NetworkError, UrllibTransport, make_safe_logger
from storage import now_utc_iso

try:  # 패키지로 import 될 때와 최상위 모듈로 import 될 때 모두 지원
    from .base import Alert, BaseModule, ModuleConfigError, ModuleMetadata
    from .formatting import (
        FORMAT_MODE_COMPACT, make_redactor, mask_secrets, normalize_format_mode,
        two_line_alert,
    )
except ImportError:  # pragma: no cover
    from modules.base import Alert, BaseModule, ModuleConfigError, ModuleMetadata
    from modules.formatting import (
        FORMAT_MODE_COMPACT, make_redactor, mask_secrets, normalize_format_mode,
        two_line_alert,
    )

VERSION = "2.1.0"
KST = timezone(timedelta(hours=9))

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
    "interval_seconds": 120,
    "dedupe_ttl_seconds": 600,
    "max_alerts_per_run": 8,
    "github_api_base": "https://api.github.com",
    "request_timeout_seconds": 15,
    "rate_limit_warn_threshold": 50,
    "max_retries": 2,
    "backoff_base_seconds": 1.0,
    "max_backoff_seconds": 30.0,
    "init_baseline": False,
    # PR-T3 (opt-in): "default" = 기존 포맷 그대로, "compact"/"digest_2line" = 2줄 고정 포맷
    "format_mode": "default",
}

HARD_MAX_BACKOFF_SECONDS = 60.0

REPO_PATTERN = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


class GitHubApiError(Exception):
    def __init__(self, status: Optional[int] = None, message: str = "") -> None:
        self.status = status
        text = message or "github api error"
        if status is not None:
            text = f"GitHub API error (status={status}): {text}"
        super().__init__(text)


def normalize_repos(raw: Any, default_branch: str = "main") -> List[Dict[str, str]]:
    if raw is None:
        return []
    if isinstance(raw, dict):
        raw = list(raw.values()) if all(isinstance(v, dict) for v in raw.values()) else []
    if not isinstance(raw, list):
        raise ModuleConfigError("repos must be a list")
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
            raise ModuleConfigError(f"invalid repo entry: {item!r}")
        if not REPO_PATTERN.match(repo):
            raise ModuleConfigError(f"invalid repo name: {repo!r} (expected owner/name)")
        if repo in seen:
            continue
        seen.add(repo)
        branch_text = str(branch).strip() if branch else ""
        out.append({"repo": repo, "branch": branch_text or default_branch})
    return out


class GitHubClient:
    """GitHub REST API GET + rate limit 경고 + 403/429 backoff."""

    def __init__(self, token: str, *, api_base: str = "https://api.github.com",
                 timeout: float = 15, transport: Any = None,
                 sleep_fn: Any = time.sleep, max_retries: int = 2,
                 backoff_base: float = 1.0, rate_limit_warn_threshold: int = 50,
                 log: Any = None) -> None:
        self._token = str(token or "").strip()
        self.api_base = str(api_base).rstrip("/")
        self.timeout = float(timeout)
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
            "User-Agent": f"s21-worker-github/{VERSION}",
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
                self.log(f"[WARN] GitHub rate limit low: remaining={remaining}")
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
                self.log(f"[WARN] GitHub HTTP {resp.status} backoff {wait:.1f}s "
                         f"(retry {attempt + 1}/{self.max_retries})")
                self.sleep_fn(wait)
                attempt += 1
                continue
            raise GitHubApiError(resp.status, self._error_message(resp))


# ---------------------------------------------------------------------------
# 응답 파싱 / 알림 생성
# ---------------------------------------------------------------------------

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
            "event": str(run.get("event") or ""),
        }
    return out


def pr_transition(prev: Dict[str, Any], cur: Dict[str, Any]) -> Optional[str]:
    prev_state = str(prev.get("state") or "").lower()
    cur_state = str(cur.get("state") or "").lower()
    prev_merged = bool(prev.get("merged"))
    cur_merged = bool(cur.get("merged"))
    if cur_merged and not prev_merged:
        return "merged"
    if cur_state == "closed" and prev_state != "closed":
        return "closed"
    if cur_state == "open" and prev_state == "closed":
        return "updated"
    if cur_state == "open" and prev_state == "open":
        if (cur.get("updated_at") != prev.get("updated_at")
                or cur.get("head_sha") != prev.get("head_sha")
                or cur.get("title") != prev.get("title")
                or bool(cur.get("draft")) != bool(prev.get("draft"))):
            return "updated"
    return None


def build_commit_alert(display: str, full: str, branch: str, latest: Dict[str, str], *,
                       format_mode: str = "default", redactor: Any = None) -> Alert:
    sha = latest["sha"]
    url = latest.get("url") or f"https://github.com/{full}/commit/{sha}"
    short = latest.get("short_sha") or sha[:7]
    line = f"{short} {latest.get('message') or ''}".rstrip()
    if normalize_format_mode(format_mode) == FORMAT_MODE_COMPACT:
        text = two_line_alert("NEW COMMIT", display, line, url, {"branch": branch})
        return Alert(key=f"{full}:commit:{sha}:new",
                     text=mask_secrets(text, redactor=redactor), module="github_watcher",
                     meta={"repo": full})
    text = "\n".join([f"[{display}]", "NEW COMMIT", line, f"Branch: {branch}", url])
    return Alert(key=f"{full}:commit:{sha}:new", text=text, module="github_watcher",
                 meta={"repo": full})


def build_pr_alert(display: str, full: str, label: str, cur: Dict[str, Any], *,
                   format_mode: str = "default", redactor: Any = None) -> Alert:
    title_map = {"opened": "PR OPENED", "updated": "PR UPDATED", "merged": "PR MERGED",
                 "closed": "PR CLOSED"}
    state_label = title_map.get(label, f"PR {label.upper()}")
    url = cur.get("url") or f"https://github.com/{full}/pull/{cur.get('number')}"
    if normalize_format_mode(format_mode) == FORMAT_MODE_COMPACT:
        summary = f"#{cur.get('number')} {cur.get('title') or ''}".rstrip()
        meta: Dict[str, Any] = {"state": str(cur.get("state") or "").upper()}
        if label == "merged":
            merge_sha = str(cur.get("merge_commit_sha") or "")[:7]
            if merge_sha:
                meta["merge"] = merge_sha
        elif label == "updated" and cur.get("head_sha"):
            meta["commit"] = str(cur["head_sha"])[:7]
        elif label == "opened" and cur.get("user"):
            meta["author"] = cur["user"]
        text = two_line_alert(state_label, display, summary, url, meta)
        return Alert(key=f"{full}:pr:{cur.get('number')}:{label}",
                     text=mask_secrets(text, redactor=redactor), module="github_watcher",
                     meta={"repo": full})
    lines = [f"[{display}]", state_label]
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
    elif label == "opened" and cur.get("user"):
        lines.append(f"Author: {cur['user']}")
    lines.append(url)
    return Alert(key=f"{full}:pr:{cur.get('number')}:{label}", text="\n".join(lines),
                 module="github_watcher", meta={"repo": full})


def ci_label(conclusion: Optional[str]) -> str:
    if not conclusion:
        return "CI COMPLETED"
    return CI_LABEL_BY_CONCLUSION.get(conclusion, f"CI {conclusion.upper()}")


def build_ci_alert(display: str, full: str, run: Dict[str, Any], kst_now: datetime, *,
                   format_mode: str = "default", redactor: Any = None) -> Alert:
    url = run.get("url") or f"https://github.com/{full}/actions/runs/{run.get('id')}"
    key = f"{full}:ci:{run.get('id')}:{run.get('conclusion')}"
    if normalize_format_mode(format_mode) == FORMAT_MODE_COMPACT:
        summary = f"{run.get('name') or 'workflow'}"
        if run.get("head_branch"):
            summary += f" @{run['head_branch']}"
        if run.get("head_sha"):
            summary += f" {str(run['head_sha'])[:7]}"
        meta = {"run": run.get("id"), "conclusion": run.get("conclusion") or "none",
                "time": kst_now.strftime("%H:%M") + "KST"}
        text = two_line_alert(ci_label(run.get("conclusion")), display, summary, url, meta)
        return Alert(key=key, text=mask_secrets(text, redactor=redactor),
                     module="github_watcher", meta={"repo": full})
    lines = [f"[{display}]", ci_label(run.get("conclusion"))]
    lines.append(f"Workflow: {run.get('name') or 'workflow'}")
    if run.get("head_sha"):
        lines.append(f"Commit: {str(run['head_sha'])[:7]}")
    if run.get("head_branch"):
        lines.append(f"Branch: {run['head_branch']}")
    lines.append(f"시간: {kst_now.strftime('%H:%M')} KST")
    lines.append(url)
    return Alert(key=key, text="\n".join(lines), module="github_watcher",
                 meta={"repo": full})


class GitHubWatcherModule(BaseModule):
    metadata = ModuleMetadata(
        name="github_watcher",
        title="GitHub PR/CI/커밋 감시",
        default_interval_seconds=120,
        enabled_by_default=True,
        description="공유 저장소의 새 커밋·PR 상태·CI 결과 변화를 감지해 알린다.",
        required_env=("GITHUB_TOKEN",),
    )

    def __init__(self, env: Optional[Dict[str, Any]] = None, *,
                 sleep_fn: Optional[Any] = None, **kwargs: Any) -> None:
        super().__init__(env, **kwargs)
        # None 이면 실제 time.sleep 사용. 테스트에서는 가짜 sleep_fn 을 넣어 즉시 실행한다.
        self.sleep_fn = sleep_fn

    def enabled(self, config: Optional[Dict[str, Any]],
                env: Optional[Dict[str, Any]] = None) -> bool:
        source = self.env if env is None else env
        if not str(source.get("GITHUB_TOKEN") or "").strip():
            return False
        cfg = self.module_config(config)
        explicit = cfg.get("enabled")
        if isinstance(explicit, bool):
            return explicit
        return self.metadata.enabled_by_default

    def check(self, config: Optional[Dict[str, Any]],
              state: Optional[Dict[str, Any]]) -> Tuple[List[Alert], Dict[str, Any]]:
        cfg = dict(DEFAULTS)
        cfg.update(self.module_config(config))
        try:
            repos = normalize_repos(cfg.get("repos"),
                                    str(cfg.get("default_branch") or "main").strip() or "main")
        except ModuleConfigError:
            raise

        token = str(self.env.get("GITHUB_TOKEN") or "").strip()
        if not token:
            raise ModuleConfigError("GITHUB_TOKEN is not set (put it in .env or environment)")
        try:
            dedupe_ttl = float(cfg.get("dedupe_ttl_seconds", 600))
            max_alerts = int(cfg.get("max_alerts_per_run", 8))
            timeout = float(cfg.get("request_timeout_seconds", 15))
            max_retries = int(cfg.get("max_retries", 2))
            backoff_base = float(cfg.get("backoff_base_seconds", 1.0))
            max_backoff = float(cfg.get("max_backoff_seconds", DEFAULTS["max_backoff_seconds"]))
            rate_warn = int(cfg.get("rate_limit_warn_threshold", 50))
        except (TypeError, ValueError):
            raise ModuleConfigError("invalid numeric config value") from None
        if max_backoff < 0:
            raise ModuleConfigError("max_backoff_seconds must be >= 0")
        max_backoff = min(max_backoff, HARD_MAX_BACKOFF_SECONDS)
        try:
            format_mode = normalize_format_mode(cfg.get("format_mode"))
        except ValueError as exc:
            raise ModuleConfigError(f"format_mode: {exc}") from None
        alert_redactor = make_redactor(self.env)

        sleep_impl = self.sleep_fn or time.sleep

        def capped_sleep(seconds: float) -> None:
            """backoff 대기를 상한(max_backoff_seconds)으로 자른다."""
            try:
                wait = float(seconds)
            except (TypeError, ValueError):
                wait = 0.0
            wait = max(0.0, min(wait, max_backoff))
            if wait > 0:
                sleep_impl(wait)

        safe_log = make_safe_logger(self.log, self.env)
        now_ts = self.now()
        now = datetime.fromtimestamp(now_ts, tz=timezone.utc)
        kst_now = now.astimezone(KST)
        state = self.copy_state(state)
        state.setdefault("version", 1)
        state_repos = state.setdefault("repos", {})
        if not isinstance(state_repos, dict):
            state_repos = {}
            state["repos"] = state_repos

        client = GitHubClient(
            token,
            api_base=str(cfg.get("github_api_base") or DEFAULTS["github_api_base"]),
            timeout=timeout, transport=self.transport, sleep_fn=capped_sleep,
            max_retries=max_retries, backoff_base=backoff_base,
            rate_limit_warn_threshold=rate_warn, log=safe_log,
        )

        init_baseline = bool(cfg.get("init_baseline"))
        pending: List[Alert] = []
        checked = 0
        errors = 0
        baseline_repos = 0
        deduped = 0

        for entry in repos:
            full = entry["repo"]
            branch = entry["branch"]
            display = _display_name(full)
            try:
                commit_data = client.get_json(
                    f"/repos/{full}/commits/{urlparse.quote(branch, safe='')}?per_page=1")
                pr_data = client.get_json(
                    f"/repos/{full}/pulls?state=all&sort=updated&direction=desc&per_page=10")
                runs_data = client.get_json(f"/repos/{full}/actions/runs?per_page=5")
                latest = extract_latest_commit(commit_data)
                cur_prs = extract_pulls(pr_data)
                cur_runs = extract_runs(runs_data)

                existing = state_repos.get(full)
                rs: Dict[str, Any] = dict(existing) if isinstance(existing, dict) else {}
                is_baseline = init_baseline or not rs.get("initialized")
                checked += 1

                if is_baseline:
                    state_repos[full] = {
                        "initialized": True,
                        "last_branch": branch,
                        "last_commit": latest["sha"] if latest else None,
                        "last_pr_state": cur_prs,
                        "last_workflow_state": cur_runs,
                        "last_sent_keys": {},
                        "updated_at": now_utc_iso(now_ts),
                    }
                    baseline_repos += 1
                    continue

                prev_prs = rs.get("last_pr_state") if isinstance(rs.get("last_pr_state"), dict) else {}
                prev_runs = (rs.get("last_workflow_state")
                             if isinstance(rs.get("last_workflow_state"), dict) else {})
                prev_sha = rs.get("last_commit")
                sent_keys = rs.get("last_sent_keys") if isinstance(rs.get("last_sent_keys"), dict) else {}
                sent_keys = {str(k): v for k, v in sent_keys.items()}
                for key in [k for k, ts in sent_keys.items()
                            if not isinstance(ts, (int, float)) or (now_ts - float(ts)) >= dedupe_ttl]:
                    sent_keys.pop(key, None)

                repo_alerts: List[Alert] = []
                if latest and prev_sha and latest["sha"] != prev_sha:
                    repo_alerts.append(build_commit_alert(
                        display, full, branch, latest, format_mode=format_mode,
                        redactor=alert_redactor))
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
                        repo_alerts.append(build_pr_alert(
                            display, full, label, cur, format_mode=format_mode,
                            redactor=alert_redactor))
                for rid in sorted(cur_runs.keys(), key=_id_sort_key):
                    cur = cur_runs[rid]
                    if cur.get("status") != "completed":
                        continue
                    conclusion = cur.get("conclusion")
                    if conclusion not in CI_ALERT_CONCLUSIONS:
                        continue
                    prev = prev_runs.get(rid)
                    if (isinstance(prev, dict) and prev.get("status") == "completed"
                            and prev.get("conclusion") == conclusion):
                        continue
                    repo_alerts.append(build_ci_alert(
                        display, full, cur, kst_now, format_mode=format_mode,
                        redactor=alert_redactor))

                for alert in repo_alerts:
                    if alert.key in sent_keys:
                        deduped += 1
                        safe_log(f"[DEDUPE] {alert.key}")
                        continue
                    pending.append(alert)

                rs["initialized"] = True
                rs["last_branch"] = branch
                rs["last_commit"] = latest["sha"] if latest else prev_sha
                rs["last_pr_state"] = cur_prs
                rs["last_workflow_state"] = cur_runs
                rs["last_sent_keys"] = sent_keys
                rs["updated_at"] = now_utc_iso(now_ts)
                state_repos[full] = rs
            except Exception as exc:
                errors += 1
                safe_log(f"[WARN] {full}: {type(exc).__name__}: {exc}")
                continue

        suppressed = 0
        if max_alerts > 0 and len(pending) > max_alerts:
            suppressed = len(pending) - max_alerts
            pending = pending[:max_alerts]
            safe_log(f"[WARN] suppressed {suppressed} alert(s): max_alerts_per_run={max_alerts}")

        state["updated_at"] = now_utc_iso(now_ts)
        state["last_summary"] = {
            "checked": checked, "total": len(repos), "errors": errors,
            "baseline": baseline_repos, "alerts": len(pending),
            "deduped": deduped, "suppressed": suppressed,
        }
        safe_log(
            f"{kst_now.strftime('%Y-%m-%d %H:%M KST')} | github repos={checked}/{len(repos)}"
            f" errors={errors} alerts={len(pending)} deduped={deduped} baseline={baseline_repos}"
        )
        return pending, state

    def on_alerts_sent(self, state: Dict[str, Any], alerts: List[Alert]) -> None:
        ts = self.now()
        repos = state.setdefault("repos", {})
        for alert in alerts:
            repo = alert.meta.get("repo")
            if not repo:
                continue
            rs = repos.setdefault(repo, {})
            sent_keys = rs.setdefault("last_sent_keys", {})
            sent_keys[alert.key] = ts

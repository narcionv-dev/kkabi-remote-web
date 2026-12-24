#!/usr/bin/env python3
"""s21-github-watcher 오프라인 단위 테스트 (완전 mock HTTP, 실제 API 호출 없음)."""

from __future__ import annotations

import copy
import hashlib
import hmac
import io
import json
import sys
import tempfile
import unittest
import uuid
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path

KIT_DIR = Path(__file__).resolve().parent
if str(KIT_DIR) not in sys.path:
    sys.path.insert(0, str(KIT_DIR))

import watch_github as wg  # noqa: E402
import worker_trigger as wt  # noqa: E402

FULL = "narcionv-dev/kkabi-remote-web"
OTHER = "narcionv-dev/kkabi-office"

# 테스트용 가짜 비밀값 (실제 토큰 아님)
SECRET_GH = "dummy-github-token-for-tests-only"
SECRET_TG_BOT = "dummy-telegram-bot-token-for-tests-only"
SECRET_TG_CHAT = "10001"
SECRET_WORKER = "dummy-worker-hmac-secret-for-tests-only"

NOW0 = datetime(2026, 12, 24, 11, 15, 0, tzinfo=timezone.utc)  # 20:15 KST

ENV = {
    "GITHUB_TOKEN": SECRET_GH,
    "TELEGRAM_BOT_TOKEN": SECRET_TG_BOT,
    "TELEGRAM_CHAT_ID": SECRET_TG_CHAT,
    "WORKER_TRIGGER_ENABLED": "false",
    "WORKER_TRIGGER_SECRET": SECRET_WORKER,
}

REQUIRED_REPOS = [
    "narcionv-dev/kkabi-remote-web",
    "narcionv-dev/kkabi-office",
    "narcionv-dev/food-archive-android",
    "narcionv-dev/comic-viewer-android",
    "narcionv-dev/kkabi-workcam-android",
    "narcionv-dev/kkabi-translator-android",
    "narcionv-dev/ai-office",
]


# ---------------------------------------------------------------------------
# 테스트 도구
# ---------------------------------------------------------------------------

class FakeWorld:
    """가짜 GitHub + 텔레그램 HTTP transport. 실제 네트워크를 타지 않는다."""

    def __init__(self):
        self.repos = {}
        self.calls = []
        self.telegram = []
        self.fail = {}            # full -> (status, message)
        self.raise_for = set()    # full -> RuntimeError
        self.raise_telegram = False
        self.rate_remaining = "4999"

    def add_repo(self, full, sha="4f3f47d0000000000000000000000000000000aa", message="v0.8.4",
                 pulls=None, runs=None, branch="main"):
        self.repos[full] = {
            "branch": branch,
            "commit": {"sha": sha, "message": message},
            "pulls": list(pulls or []),
            "runs": list(runs or []),
        }

    def set_commit(self, full, sha, message="update"):
        self.repos[full]["commit"] = {"sha": sha, "message": message}

    def request(self, method, url, headers=None, body=None, timeout=15):
        self.calls.append({"method": method, "url": url, "headers": dict(headers or {}), "body": body})
        if "api.telegram.org" in url:
            if self.raise_telegram:
                raise RuntimeError("simulated telegram failure for " + url)
            data = json.loads(body) if isinstance(body, str) else body
            self.telegram.append({"url": url, "headers": dict(headers or {}), "data": data})
            payload = json.dumps({"ok": True, "result": {"message_id": len(self.telegram)}}).encode("utf-8")
            return wg.HttpResponse(200, {}, payload)

        import re
        match = re.match(r"https://api\.github\.com/repos/([^/]+/[^/]+)(/.*)$", url)
        if not match:
            return wg.HttpResponse(404, {}, b'{"message":"not found"}')
        full, rest = match.group(1), match.group(2)
        if full in self.raise_for:
            raise RuntimeError("simulated network down for " + url)
        if full in self.fail:
            status, message = self.fail[full]
            headers_out = {"x-ratelimit-remaining": "0" if status in (403, 429) else "4999"}
            return wg.HttpResponse(status, headers_out, json.dumps({"message": message}).encode("utf-8"))
        repo = self.repos.get(full)
        if repo is None:
            return wg.HttpResponse(404, {"x-ratelimit-remaining": "4999"}, b'{"message":"Not Found"}')
        headers_out = {"x-ratelimit-remaining": self.rate_remaining}
        if "/commits/" in rest:
            entry = repo["commit"]
            data = [{
                "sha": entry["sha"],
                "commit": {"message": entry["message"], "author": {"date": "2026-12-24T10:00:00Z"}},
                "html_url": f"https://github.com/{full}/commit/{entry['sha']}",
                "author": {"login": "narcionv-dev"},
            }]
            return wg.HttpResponse(200, headers_out, json.dumps(data).encode("utf-8"))
        if "/pulls" in rest:
            return wg.HttpResponse(200, headers_out, json.dumps(repo["pulls"]).encode("utf-8"))
        if "/actions/runs" in rest:
            data = {"total_count": len(repo["runs"]), "workflow_runs": repo["runs"]}
            return wg.HttpResponse(200, headers_out, json.dumps(data).encode("utf-8"))
        return wg.HttpResponse(404, {}, b'{"message":"Not Found"}')

    def telegram_texts(self):
        return [item["data"]["text"] for item in self.telegram]


def make_pr(number, title, *, state="open", merged_at=None, updated_at="2026-12-24T10:00:00Z",
            head_sha="aaaaaaa1111111", merge_commit_sha=None, user="narcionv-dev", full=FULL):
    return {
        "number": number,
        "title": title,
        "state": state,
        "merged_at": merged_at,
        "merge_commit_sha": merge_commit_sha,
        "updated_at": updated_at,
        "head": {"sha": head_sha},
        "user": {"login": user},
        "html_url": f"https://github.com/{full}/pull/{number}",
        "draft": False,
    }


def make_run(run_id, *, name="Android CI", status="completed", conclusion="success",
             head_sha="4f3f47d0000000000000000000000000000000aa", head_branch="main", full=FULL):
    return {
        "id": run_id,
        "name": name,
        "status": status,
        "conclusion": conclusion,
        "head_sha": head_sha,
        "head_branch": head_branch,
        "html_url": f"https://github.com/{full}/actions/runs/{run_id}",
        "updated_at": "2026-12-24T10:00:00Z",
        "run_number": run_id,
        "event": "pull_request",
    }


def make_config(repos=None, **overrides):
    cfg = {
        "repos": list(repos) if repos is not None else [FULL],
        "default_branch": "main",
        "poll_seconds": 120,
        "dedupe_ttl_seconds": 600,
        "max_alerts_per_run": 8,
        "allowed_worker_commands": ["open", "state", "screenshot"],
        "github_api_base": "https://api.github.com",
        "telegram_api_base": "https://api.telegram.org",
        "request_timeout_seconds": 5,
        "rate_limit_warn_threshold": 50,
        "max_retries": 1,
        "backoff_base_seconds": 1.0,
    }
    cfg.update(overrides)
    return cfg


class WatcherTests(unittest.TestCase):
    def setUp(self):
        self.world = FakeWorld()
        self.state = {"version": 1, "repos": {}}
        self.logs = []
        self.sleeps = []

    def watch(self, *, config=None, now=NOW0, env=None, **kwargs):
        cfg = config if config is not None else make_config()
        env_values = dict(ENV) if env is None else env
        return wg.watch_once(
            cfg, env_values, self.state,
            now=now,
            transport=self.world,
            sleep_fn=self.sleeps.append,
            log=self.logs.append,
            **kwargs,
        )

    # ---- 기준선 / 무음 ----

    def test_init_baseline_saves_state_with_zero_alerts(self):
        self.world.add_repo(FULL, sha="aaaa0001", pulls=[make_pr(1, "기존 PR")], runs=[make_run(100)])
        result = self.watch(init_baseline=True)

        self.assertEqual(result.sent_alerts, 0)
        self.assertEqual(result.preview_alerts, 0)
        self.assertEqual(result.alerts, [])
        self.assertEqual(result.baseline_repos, 1)
        self.assertEqual(self.world.telegram, [])
        self.assertEqual(len(self.logs), 1, "기준선 실행은 요약 1줄만 남겨야 함")
        self.assertIn("alerts=0", self.logs[0])

        rs = self.state["repos"][FULL]
        self.assertTrue(rs["initialized"])
        self.assertEqual(rs["last_commit"], "aaaa0001")
        self.assertIn("1", rs["last_pr_state"])
        self.assertEqual(rs["last_pr_state"]["1"]["state"], "open")
        self.assertIn("100", rs["last_workflow_state"])
        self.assertEqual(rs["last_sent_keys"], {})

    def test_no_change_keeps_silence_single_line_and_zero_alerts(self):
        self.world.add_repo(FULL, sha="aaaa0001", pulls=[make_pr(1, "기존 PR")], runs=[make_run(100)])
        self.watch(init_baseline=True)
        self.logs.clear()
        self.world.telegram.clear()

        result = self.watch(now=NOW0 + timedelta(minutes=2))
        self.assertEqual(result.sent_alerts, 0)
        self.assertEqual(result.alerts, [])
        self.assertEqual(self.world.telegram, [])
        self.assertEqual(len(self.logs), 1)
        self.assertIn("alerts=0", self.logs[0])
        self.assertIn("repos=1/1", self.logs[0])

    def test_first_run_without_baseline_flag_silently_baselines(self):
        self.world.add_repo(FULL, sha="aaaa0001", pulls=[make_pr(1, "기존 PR")], runs=[make_run(100)])
        result = self.watch()
        self.assertEqual(result.sent_alerts, 0)
        self.assertEqual(self.world.telegram, [])
        self.assertEqual(result.baseline_repos, 1)
        self.assertTrue(self.state["repos"][FULL]["initialized"])

    # ---- PR 상태 변화 ----

    def test_pr_opened_detected_and_formatted(self):
        self.world.add_repo(FULL, sha="aaaa0001")
        self.watch(init_baseline=True)
        self.world.repos[FULL]["pulls"] = [make_pr(21, "기기 내 Pause 기능 추가")]
        result = self.watch(now=NOW0 + timedelta(minutes=2))

        self.assertEqual(result.sent_alerts, 1)
        self.assertEqual(len(self.world.telegram), 1)
        text = self.world.telegram_texts()[0]
        self.assertEqual(
            text,
            "[kkabi-remote-web]\nPR OPENED\n#21 기기 내 Pause 기능 추가\nAuthor: narcionv-dev\n"
            "https://github.com/narcionv-dev/kkabi-remote-web/pull/21",
        )
        self.assertIn(f"{FULL}:pr:21:opened", self.state["repos"][FULL]["last_sent_keys"])

    def test_pr_updated_detected(self):
        self.world.add_repo(FULL, pulls=[make_pr(21, "기기 내 Pause 기능 추가", head_sha="1111111aaaa")])
        self.watch(init_baseline=True)
        self.world.repos[FULL]["pulls"] = [make_pr(
            21, "기기 내 Pause 기능 추가 (검증 보강)",
            updated_at="2026-12-24T10:05:00Z", head_sha="2222222bbbb",
        )]
        result = self.watch(now=NOW0 + timedelta(minutes=2))

        self.assertEqual(result.sent_alerts, 1)
        text = self.world.telegram_texts()[0]
        self.assertEqual(
            text,
            "[kkabi-remote-web]\nPR UPDATED\n#21 기기 내 Pause 기능 추가 (검증 보강)\n"
            "State: OPEN\nCommit: 2222222\n"
            "https://github.com/narcionv-dev/kkabi-remote-web/pull/21",
        )

    def test_pr_merged_detected_and_formatted(self):
        self.world.add_repo(FULL, pulls=[make_pr(21, "기기 내 Pause 기능 추가")])
        self.watch(init_baseline=True)
        self.world.repos[FULL]["pulls"] = [make_pr(
            21, "기기 내 Pause 기능 추가", state="closed",
            merged_at="2026-12-24T10:30:00Z", merge_commit_sha="deadbeef1234567890",
            updated_at="2026-12-24T10:30:00Z",
        )]
        result = self.watch(now=NOW0 + timedelta(minutes=2))

        self.assertEqual(result.sent_alerts, 1)
        text = self.world.telegram_texts()[0]
        self.assertEqual(
            text,
            "[kkabi-remote-web]\nPR MERGED\n#21 기기 내 Pause 기능 추가\n"
            "Merge commit: deadbee\n"
            "https://github.com/narcionv-dev/kkabi-remote-web/pull/21",
        )
        self.assertIn(f"{FULL}:pr:21:merged", self.state["repos"][FULL]["last_sent_keys"])

    def test_pr_closed_detected(self):
        self.world.add_repo(FULL, pulls=[make_pr(21, "기기 내 Pause 기능 추가")])
        self.watch(init_baseline=True)
        self.world.repos[FULL]["pulls"] = [make_pr(
            21, "기기 내 Pause 기능 추가", state="closed", updated_at="2026-12-24T10:30:00Z",
        )]
        result = self.watch(now=NOW0 + timedelta(minutes=2))

        self.assertEqual(result.sent_alerts, 1)
        text = self.world.telegram_texts()[0]
        self.assertEqual(
            text,
            "[kkabi-remote-web]\nPR CLOSED\n#21 기기 내 Pause 기능 추가\nState: CLOSED\n"
            "https://github.com/narcionv-dev/kkabi-remote-web/pull/21",
        )

    # ---- CI / 커밋 ----

    def test_ci_success_to_failure_detected_and_formatted(self):
        sha = "4f3f47d0000000000000000000000000000000aa"
        self.world.add_repo(FULL, sha=sha, runs=[make_run(100, conclusion="success", head_sha=sha)])
        self.watch(init_baseline=True)
        self.world.repos[FULL]["runs"] = [
            make_run(101, conclusion="failure", head_sha=sha),
            make_run(100, conclusion="success", head_sha=sha),
        ]
        result = self.watch(now=NOW0 + timedelta(minutes=2))  # 20:17 KST

        self.assertEqual(result.sent_alerts, 1)
        text = self.world.telegram_texts()[0]
        self.assertEqual(
            text,
            "[kkabi-remote-web]\nCI FAILED\nWorkflow: Android CI\nCommit: 4f3f47d\n"
            "Branch: main\n시간: 20:17 KST\n"
            "https://github.com/narcionv-dev/kkabi-remote-web/actions/runs/101",
        )

    def test_ci_in_progress_is_silent_until_completed(self):
        sha = "4f3f47d0000000000000000000000000000000aa"
        self.world.add_repo(FULL, sha=sha, runs=[make_run(100, conclusion="success", head_sha=sha)])
        self.watch(init_baseline=True)

        self.world.repos[FULL]["runs"] = [
            make_run(102, status="in_progress", conclusion=None, head_sha=sha),
            make_run(100, conclusion="success", head_sha=sha),
        ]
        first = self.watch(now=NOW0 + timedelta(minutes=2))
        self.assertEqual(first.sent_alerts, 0)
        self.assertEqual(self.world.telegram, [])
        self.assertEqual(self.state["repos"][FULL]["last_workflow_state"]["102"]["status"], "in_progress")

        self.world.repos[FULL]["runs"][0] = make_run(102, status="completed", conclusion="failure", head_sha=sha)
        second = self.watch(now=NOW0 + timedelta(minutes=4))
        self.assertEqual(second.sent_alerts, 1)
        self.assertIn("CI FAILED", self.world.telegram_texts()[0])

    def test_ci_same_run_conclusion_change_detected(self):
        sha = "4f3f47d0000000000000000000000000000000aa"
        self.world.add_repo(FULL, sha=sha, runs=[make_run(100, conclusion="failure", head_sha=sha)])
        self.watch(init_baseline=True)
        self.world.repos[FULL]["runs"] = [make_run(100, conclusion="success", head_sha=sha)]
        result = self.watch(now=NOW0 + timedelta(minutes=2))
        self.assertEqual(result.sent_alerts, 1)
        self.assertIn("CI SUCCESS", self.world.telegram_texts()[0])

    def test_ci_cancelled_and_success_labels(self):
        sha = "4f3f47d0000000000000000000000000000000aa"
        self.world.add_repo(FULL, sha=sha, runs=[make_run(100, conclusion="success", head_sha=sha)])
        self.watch(init_baseline=True)
        self.world.repos[FULL]["runs"] = [
            make_run(101, conclusion="cancelled", head_sha=sha),
            make_run(100, conclusion="success", head_sha=sha),
        ]
        result = self.watch(now=NOW0 + timedelta(minutes=2))
        self.assertEqual(result.sent_alerts, 1)
        self.assertIn("CI CANCELLED", self.world.telegram_texts()[0])

    def test_new_commit_detected(self):
        self.world.add_repo(FULL, sha="aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", message="old")
        self.watch(init_baseline=True)
        self.world.set_commit(FULL, "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb", "fix: pause guard\n\nbody")
        result = self.watch(now=NOW0 + timedelta(minutes=2))

        self.assertEqual(result.sent_alerts, 1)
        text = self.world.telegram_texts()[0]
        self.assertEqual(
            text,
            "[kkabi-remote-web]\nNEW COMMIT\nbbbbbbb fix: pause guard\nBranch: main\n"
            "https://github.com/narcionv-dev/kkabi-remote-web/commit/bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
        )
        self.assertEqual(
            self.state["repos"][FULL]["last_commit"],
            "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
        )

    # ---- 중복 방지 / 상한 / 격리 ----

    def test_dedupe_ttl_blocks_resend_then_allows_after_ttl(self):
        self.world.add_repo(FULL, pulls=[make_pr(21, "기기 내 Pause 기능 추가")])
        self.watch(init_baseline=True)

        merged_pr = make_pr(
            21, "기기 내 Pause 기능 추가", state="closed",
            merged_at="2026-12-24T10:30:00Z", merge_commit_sha="deadbeef000",
            updated_at="2026-12-24T10:30:00Z",
        )
        self.world.repos[FULL]["pulls"] = [merged_pr]
        t0 = NOW0 + timedelta(minutes=1)
        first = self.watch(now=t0)
        self.assertEqual(first.sent_alerts, 1)
        self.assertEqual(len(self.world.telegram), 1)
        self.assertIn(f"{FULL}:pr:21:merged", self.state["repos"][FULL]["last_sent_keys"])

        def revert_snapshot_to_open():
            prev = self.state["repos"][FULL]["last_pr_state"]["21"]
            prev["state"] = "open"
            prev["merged"] = False
            prev["merged_at"] = None
            prev["merge_commit_sha"] = ""
            prev["updated_at"] = "2026-12-24T10:00:00Z"
            prev["head_sha"] = "aaaaaaa1111111"

        # TTL(600초) 이내: 같은 이벤트 키는 재발송 차단, 스냅샷은 최신으로 갱신
        revert_snapshot_to_open()
        second = self.watch(now=t0 + timedelta(seconds=120))
        self.assertEqual(second.sent_alerts, 0)
        self.assertEqual(second.deduped, 1)
        self.assertEqual(len(self.world.telegram), 1)
        self.assertTrue(self.state["repos"][FULL]["last_pr_state"]["21"]["merged"])

        # TTL 경과(601초): 다시 발송 허용
        revert_snapshot_to_open()
        third = self.watch(now=t0 + timedelta(seconds=601))
        self.assertEqual(third.sent_alerts, 1)
        self.assertEqual(third.deduped, 0)
        self.assertEqual(len(self.world.telegram), 2)

    def test_max_alerts_per_run_caps_bursts(self):
        self.world.add_repo(FULL, sha="aaaa0001")
        self.world.add_repo(OTHER, sha="cccc0001")
        cfg = make_config(repos=[FULL, OTHER], max_alerts_per_run=1)
        self.watch(config=cfg, init_baseline=True)

        self.world.set_commit(FULL, "bbbb0001", "first change")
        self.world.set_commit(OTHER, "dddd0001", "second change")
        result = self.watch(config=cfg, now=NOW0 + timedelta(minutes=2))

        self.assertEqual(result.sent_alerts, 1)
        self.assertEqual(result.suppressed, 1)
        self.assertEqual(len(self.world.telegram), 1)
        # 상한으로 건너뛴 저장소도 스냅샷은 최신으로 갱신되어야 함
        self.assertEqual(self.state["repos"][OTHER]["last_commit"], "dddd0001")

    def test_one_repo_http_error_does_not_block_others(self):
        self.world.add_repo(FULL, sha="aaaa0001")
        self.world.add_repo(OTHER, sha="cccc0001")
        cfg = make_config(repos=[FULL, OTHER])
        self.watch(config=cfg, init_baseline=True)

        self.world.fail[FULL] = (500, "server exploded")
        self.world.set_commit(OTHER, "dddd0001", "other fix")
        self.logs.clear()
        result = self.watch(config=cfg, now=NOW0 + timedelta(minutes=2))

        self.assertEqual(result.errors, 1)
        self.assertEqual(result.sent_alerts, 1)
        self.assertEqual(len(self.world.telegram), 1)
        self.assertIn("[kkabi-office]", self.world.telegram_texts()[0])
        self.assertIn("NEW COMMIT", self.world.telegram_texts()[0])
        self.assertEqual(self.state["repos"][FULL]["last_commit"], "aaaa0001")
        self.assertTrue(any("[WARN] narcionv-dev/kkabi-remote-web" in line for line in self.logs))

    def test_one_repo_network_exception_does_not_block_others(self):
        self.world.add_repo(FULL, sha="aaaa0001")
        self.world.add_repo(OTHER, sha="cccc0001")
        cfg = make_config(repos=[FULL, OTHER])
        self.watch(config=cfg, init_baseline=True)

        self.world.raise_for.add(FULL)
        self.world.set_commit(OTHER, "dddd0001", "other fix")
        result = self.watch(config=cfg, now=NOW0 + timedelta(minutes=2))

        self.assertEqual(result.errors, 1)
        self.assertEqual(result.sent_alerts, 1)
        self.assertIn("[kkabi-office]", self.world.telegram_texts()[0])

    # ---- 보안 / 토큰 미노출 ----

    def test_tokens_never_appear_in_logs_state_or_exceptions(self):
        self.world.add_repo(FULL, sha="aaaa0001")
        self.watch(init_baseline=True)

        # GitHub 오류 본문에 토큰·Authorization 이 섞여 있어도 마스킹되어야 함
        self.world.fail[FULL] = (500, f"bad credentials {SECRET_GH} Authorization: Bearer {SECRET_GH}")
        self.logs.clear()
        result = self.watch(now=NOW0 + timedelta(minutes=2))
        self.assertEqual(result.errors, 1)

        # 텔레그램 전송 실패 예외 메시지에 봇 토큰 URL 이 섞여도 노출 금지
        self.world.fail.clear()
        self.world.repos[FULL]["pulls"] = [make_pr(21, "제목")]
        self.world.raise_telegram = True
        result2 = self.watch(now=NOW0 + timedelta(minutes=4))
        self.assertEqual(result2.failed_alerts, 1)
        self.assertEqual(result2.sent_alerts, 0)

        joined = "\n".join(self.logs)
        self.assertNotIn(SECRET_GH, joined)
        self.assertNotIn(SECRET_TG_BOT, joined)
        self.assertNotIn("dummy-github-token", joined)
        self.assertNotIn("dummy-telegram-bot-token", joined)
        self.assertNotIn("api.telegram.org/bot", joined)
        self.assertNotIn("Authorization: Bearer", joined)

        saved = json.dumps(self.state, ensure_ascii=False)
        self.assertNotIn(SECRET_GH, saved)
        self.assertNotIn(SECRET_TG_BOT, saved)

        # 기록된 요청 헤더에는 토큰이 실제로 들어가지만(정상), 로그에는 남지 않는다
        auth_headers = [c["headers"].get("Authorization") for c in self.world.calls if "api.github.com" in c["url"]]
        self.assertTrue(any(SECRET_GH in str(h) for h in auth_headers))
        self.assertNotIn(SECRET_GH, joined)

    def test_dry_run_prints_and_never_sends_or_records(self):
        self.world.add_repo(FULL, pulls=[make_pr(21, "제목")])
        self.watch(init_baseline=True)
        self.world.repos[FULL]["pulls"] = [make_pr(
            21, "제목", state="closed", merged_at="2026-12-24T10:30:00Z",
            merge_commit_sha="deadbeef000", updated_at="2026-12-24T10:30:00Z",
        )]
        self.logs.clear()
        result = self.watch(now=NOW0 + timedelta(minutes=2), dry_run=True)

        self.assertEqual(result.preview_alerts, 1)
        self.assertEqual(result.sent_alerts, 0)
        self.assertEqual(self.world.telegram, [])
        self.assertTrue(any("[DRY-RUN]" in line and "PR MERGED" in line for line in self.logs))
        self.assertNotIn(f"{FULL}:pr:21:merged", self.state["repos"][FULL]["last_sent_keys"])

    # ---- rate limit / backoff ----

    def test_rate_limit_backoff_retry_and_low_remaining_warning(self):
        class QueueTransport:
            def __init__(self, responses):
                self.responses = list(responses)
                self.calls = []

            def request(self, method, url, headers=None, body=None, timeout=15):
                self.calls.append({"method": method, "url": url, "headers": dict(headers or {}), "body": body})
                item = self.responses.pop(0)
                if isinstance(item, Exception):
                    raise item
                return item

        queue = QueueTransport([
            wg.HttpResponse(429, {"retry-after": "2", "x-ratelimit-remaining": "10"},
                            b'{"message":"secondary rate limit"}'),
            wg.HttpResponse(200, {"x-ratelimit-remaining": "10"}, b'{"ok": true}'),
        ])
        logs, sleeps = [], []
        client = wg.GitHubClient(
            SECRET_GH, transport=queue, sleep_fn=sleeps.append,
            max_retries=2, rate_limit_warn_threshold=50, log=logs.append,
        )
        data = client.get_json("/repos/x/y/pulls")
        self.assertEqual(data, {"ok": True})
        self.assertEqual(sleeps, [2.0])
        joined = "\n".join(logs)
        self.assertIn("backoff", joined)
        self.assertIn("rate limit low: remaining=10", joined)
        self.assertNotIn(SECRET_GH, joined)
        self.assertIn(SECRET_GH, queue.calls[0]["headers"]["Authorization"])

    def test_http_403_exhausts_retries_and_raises_sanitized_error(self):
        class QueueTransport:
            def request(self, method, url, headers=None, body=None, timeout=15):
                return wg.HttpResponse(403, {"x-ratelimit-remaining": "0"},
                                       json.dumps({"message": f"forbidden {SECRET_GH}"}).encode())

        logs, sleeps = [], []
        client = wg.GitHubClient(
            SECRET_GH, transport=QueueTransport(), sleep_fn=sleeps.append,
            max_retries=2, backoff_base=1.0, log=logs.append,
        )
        with self.assertRaises(wg.GitHubApiError) as ctx:
            client.get_json("/repos/x/y/pulls")
        self.assertEqual(ctx.exception.status, 403)
        self.assertNotIn(SECRET_GH, str(ctx.exception))
        self.assertEqual(len(sleeps), 2)

    def test_low_rate_limit_warning_is_logged_once_until_recovery(self):
        responses = [
            wg.HttpResponse(200, {"x-ratelimit-remaining": "5"}, b"{}"),
            wg.HttpResponse(200, {"x-ratelimit-remaining": "4"}, b"{}"),
            wg.HttpResponse(200, {"x-ratelimit-remaining": "5000"}, b"{}"),
            wg.HttpResponse(200, {"x-ratelimit-remaining": "3"}, b"{}"),
        ]

        class QueueTransport:
            def request(self, method, url, headers=None, body=None, timeout=15):
                return responses.pop(0)

        logs = []
        client = wg.GitHubClient(SECRET_GH, transport=QueueTransport(), log=logs.append,
                                 rate_limit_warn_threshold=50)
        for _ in range(4):
            client.get_json("/x")
        warnings = [line for line in logs if "rate limit low" in line]
        self.assertEqual(len(warnings), 2)
        self.assertNotIn(SECRET_GH, "\n".join(logs))

    # ---- 설정 / 환경 / 상태 ----

    def test_config_example_has_seven_repos_and_required_keys(self):
        cfg = wg.load_config(KIT_DIR / "config.example.json")
        repos = [entry["repo"] for entry in cfg["repos"]]
        self.assertEqual(len(repos), 7)
        self.assertEqual(set(repos), set(REQUIRED_REPOS))
        self.assertEqual(cfg["allowed_worker_commands"], ["open", "state", "screenshot"])
        for key in ("poll_seconds", "dedupe_ttl_seconds", "max_alerts_per_run"):
            self.assertIn(key, cfg)
        self.assertEqual(cfg["dedupe_ttl_seconds"], 600)
        self.assertGreater(cfg["poll_seconds"], 0)

    def test_config_supports_owner_repo_objects_and_branch_override(self):
        cfg = wg.load_config(KIT_DIR / "config.example.json")
        normalized = wg.normalize_repos([
            "narcionv-dev/kkabi-remote-web",
            {"owner": "narcionv-dev", "repo": "kkabi-office"},
            {"repo": "narcionv-dev/ai-office", "branch": "develop"},
        ], "main")
        self.assertEqual(normalized, [
            {"repo": "narcionv-dev/kkabi-remote-web", "branch": "main"},
            {"repo": "narcionv-dev/kkabi-office", "branch": "main"},
            {"repo": "narcionv-dev/ai-office", "branch": "develop"},
        ])
        self.assertEqual(len(cfg["repos"]), 7)
        with self.assertRaises(wg.ConfigError):
            wg.normalize_repos(["not-a-repo"])

    def test_env_file_parsing_and_environ_precedence(self):
        with tempfile.TemporaryDirectory() as tmp:
            env_path = Path(tmp) / ".env"
            env_path.write_text(
                "# comment\nGITHUB_TOKEN=from_file\nTELEGRAM_CHAT_ID=\"123\"\n"
                "export WORKER_DEVICE_ID='s21-01'\nINVALID LINE\n",
                encoding="utf-8",
            )
            env = wg.load_env(env_path, environ={"GITHUB_TOKEN": "from_env"})
            self.assertEqual(env["GITHUB_TOKEN"], "from_env")
            self.assertEqual(env["TELEGRAM_CHAT_ID"], "123")
            self.assertEqual(env["WORKER_DEVICE_ID"], "s21-01")

    def test_env_example_is_placeholder_only(self):
        parsed = wg.parse_env_file(KIT_DIR / ".env.example")
        self.assertEqual(parsed.get("GITHUB_TOKEN"), "")
        self.assertEqual(parsed.get("TELEGRAM_BOT_TOKEN"), "")
        self.assertEqual(parsed.get("TELEGRAM_CHAT_ID"), "")
        self.assertEqual(parsed.get("WORKER_TRIGGER_ENABLED"), "false")
        self.assertEqual(parsed.get("WORKER_BASE_URL"), "")
        self.assertEqual(parsed.get("WORKER_TRIGGER_SECRET"), "")
        self.assertEqual(parsed.get("WORKER_DEVICE_ID"), "s21-01")

    def test_save_state_is_atomic_and_roundtrips(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            state = {"version": 1, "repos": {FULL: {"initialized": True, "last_commit": "abc1234"}}}
            wg.save_state(path, state)
            self.assertEqual(wg.load_state(path), state)
            leftovers = [p.name for p in Path(tmp).iterdir() if p.name != "state.json"]
            self.assertEqual(leftovers, [])

    def test_corrupt_state_is_backed_up_and_reset(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            path.write_text("{broken json", encoding="utf-8")
            state = wg.load_state(path)
            self.assertEqual(state["repos"], {})
            self.assertTrue((Path(tmp) / "state.json.corrupt").exists())

    def test_missing_github_token_raises_config_error(self):
        env = dict(ENV)
        env["GITHUB_TOKEN"] = ""
        with self.assertRaises(wg.ConfigError):
            wg.watch_once(make_config(), env, {"version": 1, "repos": {}}, transport=self.world,
                          log=self.logs.append)

    def test_cli_dry_run_once_with_missing_config_returns_2(self):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = wg.main(["--config", "/nonexistent/config.json", "--env", "/nonexistent/.env", "--dry-run"])
        self.assertEqual(code, 2)
        self.assertIn("config not found", out.getvalue())

    def test_cli_missing_github_token_returns_2_without_network(self):
        with tempfile.TemporaryDirectory() as tmp:
            env_path = Path(tmp) / ".env"
            env_path.write_text("GITHUB_TOKEN=\n", encoding="utf-8")
            state_path = Path(tmp) / "state.json"
            out, err = io.StringIO(), io.StringIO()
            saved_token = __import__("os").environ.pop("GITHUB_TOKEN", None)
            try:
                with redirect_stdout(out), redirect_stderr(err):
                    code = wg.main([
                        "--config", str(KIT_DIR / "config.example.json"),
                        "--env", str(env_path),
                        "--state", str(state_path),
                        "--once", "--dry-run",
                    ])
            finally:
                if saved_token is not None:
                    __import__("os").environ["GITHUB_TOKEN"] = saved_token
            self.assertEqual(code, 2)
            self.assertIn("GITHUB_TOKEN is not set", out.getvalue())
            self.assertFalse(state_path.exists())


# ---------------------------------------------------------------------------
# worker_trigger.py 테스트
# ---------------------------------------------------------------------------

class RecordingTransport:
    def __init__(self, status=200, body=b'{"ok":true}'):
        self.status = status
        self.body = body
        self.calls = []

    def request(self, method, url, headers=None, body=None, timeout=15):
        self.calls.append({
            "method": method,
            "url": url,
            "headers": dict(headers or {}),
            "body": body,
            "timeout": timeout,
        })
        return wg.HttpResponse(self.status, {}, self.body)


class WorkerTriggerTests(unittest.TestCase):
    def test_whitelist_allows_only_open_state_screenshot(self):
        for command in ("open", "state", "screenshot"):
            payload = wt.build_payload("s21-01", command, now=1790000000)
            self.assertEqual(set(payload.keys()), {"device_id", "command", "timestamp", "nonce", "request_id"})
            self.assertEqual(payload["command"], command)
            self.assertEqual(payload["device_id"], "s21-01")
            self.assertEqual(payload["timestamp"], 1790000000)

        for bad in ("eval", "shell", "upload_file", "DELETE", "OPEN", "open ", "", None, 123):
            with self.assertRaises(ValueError, msg=f"command {bad!r} must be rejected"):
                wt.build_payload("s21-01", bad, now=1790000000)

    def test_trigger_rejects_non_whitelisted_before_any_request(self):
        transport = RecordingTransport()
        trigger = wt.WorkerTrigger("https://worker.example", SECRET_WORKER, enabled=True, transport=transport)
        for bad in ("eval", "shell", "upload_file", "rm -rf /", "python x.py"):
            with self.assertRaises(ValueError):
                trigger.trigger(bad)
        self.assertEqual(transport.calls, [])

    def test_disabled_by_default_blocks_request(self):
        transport = RecordingTransport()
        env = {
            "WORKER_TRIGGER_ENABLED": "false",
            "WORKER_BASE_URL": "https://worker.example",
            "WORKER_TRIGGER_SECRET": SECRET_WORKER,
            "WORKER_DEVICE_ID": "s21-01",
        }
        trigger = wt.WorkerTrigger.from_env(env, transport=transport)
        self.assertFalse(trigger.enabled)
        with self.assertRaises(wt.WorkerTriggerDisabled):
            trigger.trigger("state")
        self.assertEqual(transport.calls, [])
        # 비활성이어도 허용 외 명령은 즉시 ValueError
        with self.assertRaises(ValueError):
            trigger.trigger("eval")
        self.assertEqual(transport.calls, [])

        # env 에 아무 값도 없으면 여전히 비활성
        trigger2 = wt.WorkerTrigger.from_env({}, transport=transport)
        self.assertFalse(trigger2.enabled)
        with self.assertRaises(wt.WorkerTriggerDisabled):
            trigger2.trigger("open")

    def test_hmac_sha256_signature_and_request_shape(self):
        transport = RecordingTransport()
        trigger = wt.WorkerTrigger(
            "https://worker.example.workers.dev/", SECRET_WORKER,
            device_id="s21-01", enabled=True, transport=transport, clock=lambda: 1790000000,
        )
        resp = trigger.trigger("state")
        self.assertEqual(resp.status, 200)
        self.assertEqual(len(transport.calls), 1)

        call = transport.calls[0]
        self.assertEqual(call["method"], "POST")
        self.assertEqual(call["url"], "https://worker.example.workers.dev/command")
        self.assertEqual(call["headers"]["Content-Type"], "application/json")

        body_text = call["body"]
        payload = json.loads(body_text)
        self.assertEqual(set(payload.keys()), {"device_id", "command", "timestamp", "nonce", "request_id"})
        self.assertEqual(payload["device_id"], "s21-01")
        self.assertEqual(payload["command"], "state")
        self.assertEqual(payload["timestamp"], 1790000000)
        self.assertTrue(payload["nonce"])
        uuid.UUID(payload["request_id"])  # valid UUID

        signature = call["headers"]["X-Signature"]
        self.assertTrue(signature.startswith("sha256="))
        self.assertEqual(len(signature), len("sha256=") + 64)

        # HMAC-SHA256(secret, method + path + timestamp + nonce + body) 를 테스트에서 독립 계산
        message = (
            b"POST" + b"/command" + str(payload["timestamp"]).encode()
            + payload["nonce"].encode() + body_text.encode("utf-8")
        )
        expected = hmac.new(SECRET_WORKER.encode("utf-8"), message, hashlib.sha256).hexdigest()
        self.assertEqual(signature, "sha256=" + expected)

        # 모듈의 검증 헬퍼로도 통과, 변조 시 실패
        self.assertTrue(wt.verify_signature(
            SECRET_WORKER, "POST", "/command", payload["timestamp"], payload["nonce"], body_text, signature,
        ))
        self.assertFalse(wt.verify_signature(
            SECRET_WORKER, "POST", "/command", payload["timestamp"], payload["nonce"], body_text + "x", signature,
        ))
        self.assertFalse(wt.verify_signature(
            "wrong-secret", "POST", "/command", payload["timestamp"], payload["nonce"], body_text, signature,
        ))

    def test_nonce_and_request_id_are_unique(self):
        payloads = [wt.build_payload("s21-01", "open", now=1790000000) for _ in range(50)]
        nonces = [p["nonce"] for p in payloads]
        request_ids = [p["request_id"] for p in payloads]
        self.assertEqual(len(set(nonces)), 50)
        self.assertEqual(len(set(request_ids)), 50)
        for request_id in request_ids:
            uuid.UUID(request_id)

        transport = RecordingTransport()
        trigger = wt.WorkerTrigger("https://worker.example", SECRET_WORKER, enabled=True,
                                   transport=transport, clock=lambda: 1790000000)
        trigger.trigger("open")
        trigger.trigger("open")
        first = json.loads(transport.calls[0]["body"])
        second = json.loads(transport.calls[1]["body"])
        self.assertNotEqual(first["nonce"], second["nonce"])
        self.assertNotEqual(first["request_id"], second["request_id"])

    def test_from_env_enabled_and_allowed_intersection(self):
        transport = RecordingTransport()
        env = {
            "WORKER_TRIGGER_ENABLED": "true",
            "WORKER_BASE_URL": "https://worker.example/",
            "WORKER_TRIGGER_SECRET": SECRET_WORKER,
            "WORKER_DEVICE_ID": "s21-01",
        }
        trigger = wt.WorkerTrigger.from_env(env, transport=transport, allowed_commands=["open", "eval"])
        self.assertTrue(trigger.enabled)
        trigger.trigger("open")
        self.assertEqual(len(transport.calls), 1)
        # config 허용목록은 화이트리스트와 교집합 → state 는 좁혀져 거부, eval 은 원래 화이트리스트 밖
        with self.assertRaises(ValueError):
            trigger.trigger("state")
        with self.assertRaises(ValueError):
            trigger.trigger("eval")
        self.assertEqual(len(transport.calls), 1)

    def test_worker_http_error_does_not_leak_secret(self):
        trigger = wt.WorkerTrigger("https://worker.example", SECRET_WORKER, enabled=True,
                                   transport=RecordingTransport(status=500))
        with self.assertRaises(wt.WorkerTriggerError) as ctx:
            trigger.trigger("state")
        self.assertIn("500", str(ctx.exception))
        self.assertNotIn(SECRET_WORKER, str(ctx.exception))

    def test_network_error_does_not_leak_secret_or_url(self):
        class BoomTransport:
            def request(self, method, url, headers=None, body=None, timeout=15):
                raise RuntimeError(f"failed {url} {SECRET_WORKER}")

        trigger = wt.WorkerTrigger("https://worker.example", SECRET_WORKER, enabled=True,
                                   transport=BoomTransport())
        with self.assertRaises(wt.WorkerTriggerError) as ctx:
            trigger.trigger("screenshot")
        text = str(ctx.exception)
        self.assertNotIn(SECRET_WORKER, text)
        self.assertNotIn("worker.example", text)

    def test_missing_base_url_or_secret_raises_error(self):
        trigger = wt.WorkerTrigger("", SECRET_WORKER, enabled=True, transport=RecordingTransport())
        with self.assertRaises(wt.WorkerTriggerError):
            trigger.trigger("state")
        trigger2 = wt.WorkerTrigger("https://worker.example", "", enabled=True, transport=RecordingTransport())
        with self.assertRaises(wt.WorkerTriggerError):
            trigger2.trigger("state")

    def test_worker_cli_rejects_non_whitelisted_command(self):
        with tempfile.TemporaryDirectory() as tmp:
            env_path = Path(tmp) / ".env"
            env_path.write_text(
                "WORKER_TRIGGER_ENABLED=true\nWORKER_BASE_URL=https://worker.example\n"
                f"WORKER_TRIGGER_SECRET={SECRET_WORKER}\nWORKER_DEVICE_ID=s21-01\n",
                encoding="utf-8",
            )
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                code = wt.main(["--env", str(env_path), "--command", "shell"])
            self.assertEqual(code, 2)
            self.assertIn("not allowed", err.getvalue())
            self.assertNotIn(SECRET_WORKER, err.getvalue())

            # 비활성 상태에서 허용 명령은 네트워크 없이 exit 3
            env_path.write_text(
                "WORKER_TRIGGER_ENABLED=false\nWORKER_BASE_URL=https://worker.example\n"
                f"WORKER_TRIGGER_SECRET={SECRET_WORKER}\n",
                encoding="utf-8",
            )
            out2, err2 = io.StringIO(), io.StringIO()
            with redirect_stdout(out2), redirect_stderr(err2):
                code2 = wt.main(["--env", str(env_path), "--command", "state"])
            self.assertEqual(code2, 3)
            self.assertNotIn(SECRET_WORKER, err2.getvalue())


if __name__ == "__main__":
    unittest.main()

"""modules/issue_queue.py 테스트 — s21-task GitHub Issue 큐 보안 조건 4종 · fail-closed."""

from __future__ import annotations

import json
import re
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from urllib import parse as urlparse

import fakes
from modules.issue_queue import (
    DEFAULT_ALLOWED_ACTORS, IssueQueue, MAX_BODY_BYTES, build_settings, parse_task_body,
)
from security import HttpResponse

REPO = "narcionv-dev/kkabi-remote-web"
TOKEN = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"


class FakeGitHub:
    """GitHub REST 최소 목 — 댓글 엔드포인트를 부르면 즉시 실패한다."""

    def __init__(self, repo=REPO):
        self.repo = repo
        self.private = True
        self.issues = []
        self.etag = '"list-1"'
        self.timeline = {}
        self.calls = []
        self.claim_posts = []
        self.claim_fail = None
        self.claim_returns = None
        self.repo_error = None
        self.issues_error = None
        self.timeline_error = None

    def request(self, method, url, headers, body, timeout):
        parsed = urlparse.urlparse(url)
        path = parsed.path
        self.calls.append({
            "method": method, "url": url, "path": path, "query": parsed.query,
            "headers": dict(headers or {}), "body": body, "timeout": timeout,
        })
        if "/comments" in path:
            raise AssertionError("comments endpoint must never be called")
        if method == "GET" and path == f"/repos/{self.repo}":
            if self.repo_error:
                return HttpResponse(self.repo_error, {}, b"{}")
            payload = {"full_name": self.repo}
            if self.private is not None:
                payload["private"] = self.private
            return fakes.json_response(payload, status=200)
        if method == "GET" and path == f"/repos/{self.repo}/issues":
            if self.issues_error:
                return HttpResponse(self.issues_error, {}, b"{}")
            inm = headers.get("If-None-Match") or headers.get("if-none-match")
            if inm and self.etag and inm == self.etag:
                return fakes.json_response("", status=304, headers={"ETag": self.etag})
            hdrs = {"ETag": self.etag} if self.etag else {}
            return fakes.json_response(self.issues, status=200, headers=hdrs)
        match = re.match(rf"^/repos/{re.escape(self.repo)}/issues/(\d+)/timeline$", path)
        if method == "GET" and match:
            if self.timeline_error:
                return HttpResponse(self.timeline_error, {}, b"{}")
            return fakes.json_response(self.timeline.get(int(match.group(1)), []), status=200)
        match = re.match(rf"^/repos/{re.escape(self.repo)}/issues/(\d+)/labels$", path)
        if method == "POST" and match:
            number = int(match.group(1))
            self.claim_posts.append({"number": number, "body": body,
                                     "headers": dict(headers or {})})
            if self.claim_fail:
                return HttpResponse(self.claim_fail, {}, b"{}")
            if self.claim_returns is not None:
                return fakes.json_response(self.claim_returns, status=200)
            labels = body.get("labels", []) if isinstance(body, dict) else []
            issue = next((it for it in self.issues if it.get("number") == number), None)
            if issue is not None:
                existing = issue.setdefault("labels", [])
                for label in labels:
                    existing.append({"name": label})
                return fakes.json_response(
                    [{"name": l["name"] if isinstance(l, dict) else l} for l in existing],
                    status=200)
            return fakes.json_response([{"name": label} for label in labels], status=200)
        raise AssertionError(f"unexpected request: {method} {url}")


def make_issue(number=42, *, body="/task remote README 오타 하나 고쳐줘",
               author="narcion-spec", labels=("s21-task",), title="오타 수정"):
    return {
        "number": number,
        "title": title,
        "body": body,
        "user": {"login": author} if author is not None else None,
        "labels": [{"name": name} for name in labels],
        "html_url": f"https://github.com/{REPO}/issues/{number}",
    }


def labeled_event(actor="narcion-spec", label="s21-task"):
    return {"event": "labeled", "label": {"name": label}, "actor": {"login": actor}}


class IssueQueueTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.state_path = self.base / "state" / "issue_queue.json"
        self.now = 1_800_000_000.0
        self.logs = []
        self.gh = FakeGitHub()
        self.gh.issues = [make_issue()]
        self.gh.timeline = {42: [labeled_event()]}

    def tearDown(self):
        self.tmp.cleanup()

    def build(self, config=None, env=None, *, transport=None, state_path="default"):
        cfg = {"enabled": True} if config is None else config
        env_map = {"GITHUB_TOKEN": TOKEN} if env is None else env
        sp = self.state_path if state_path == "default" else state_path
        return IssueQueue(env_map, cfg, transport=transport or self.gh,
                          now_fn=lambda: self.now, log=self.logs.append, state_path=sp)

    # ------------------------------------------------------------------ 기본 비활성 / 설정

    def test_disabled_by_default_and_no_network(self):
        def boom(*_args):
            raise AssertionError("disabled queue must not call network")

        settings = build_settings({})
        self.assertFalse(settings["enabled"])
        self.assertEqual(settings["allowed_actors"], list(DEFAULT_ALLOWED_ACTORS))
        self.assertEqual(settings["max_body_bytes"], MAX_BODY_BYTES)
        self.assertFalse(build_settings({"enabled": "true"})["enabled"])
        self.assertFalse(build_settings({"enabled": 1})["enabled"])
        self.assertTrue(build_settings({"enabled": True})["enabled"])
        self.assertTrue(build_settings({"mini_coder": {"issue_queue": {"enabled": True}}})["enabled"])
        self.assertTrue(build_settings({"issue_queue": {"enabled": True}})["enabled"])
        self.assertFalse(build_settings({"mini_coder": {"enabled": True}})["enabled"])

        q = IssueQueue({"GITHUB_TOKEN": TOKEN}, {}, transport=boom)
        self.assertFalse(q.enabled)
        result = q.poll_once(REPO)
        self.assertEqual(result.status, "disabled")
        self.assertIsNone(result.task)

    def test_settings_are_clamped_and_fail_closed(self):
        huge = build_settings({"enabled": True, "max_body_bytes": 999999, "per_page": 500,
                               "task_label": "../bad label", "running_label": "ok-label"})
        self.assertEqual(huge["max_body_bytes"], MAX_BODY_BYTES)
        self.assertEqual(huge["per_page"], 100)
        self.assertEqual(huge["task_label"], "s21-task")
        self.assertEqual(huge["running_label"], "ok-label")
        empty = build_settings({"enabled": True, "allowed_actors": []})
        self.assertEqual(empty["allowed_actors"], [])

    def test_state_file_allows_only_relative_paths_without_traversal(self):
        self.assertEqual(build_settings({"state_file": " state/queue.json "})["state_file"],
                         "state/queue.json")
        self.assertEqual(build_settings({"state_file": "state" + chr(92) + "queue.json"})["state_file"],
                         "state" + chr(92) + "queue.json")
        self.assertEqual(build_settings({"state_file": "x" * 400})["state_file"], "x" * 300)
        for bad in ("/etc/passwd", "/tmp/queue.json", chr(92) + "etc" + chr(92) + "passwd",
                    "C:" + chr(92) + "queue.json", "c:/queue.json", "../queue.json",
                    "state/../../queue.json", ".." + chr(92) + "queue.json", "state/..",
                    "state/queue\x00.json", "", "   ", None, 123, ["state/queue.json"]):
            self.assertEqual(build_settings({"state_file": bad})["state_file"], "", repr(bad))
        self.assertEqual(build_settings({})["state_file"], "")

    # ------------------------------------------------------------------ 조건 1: 비공개 저장소 한정

    def test_public_repo_rejected(self):
        self.gh.private = False
        q = self.build()
        result = q.poll_once(REPO)
        self.assertEqual(result.status, "rejected")
        self.assertIsNone(result.task)
        self.assertEqual(self.gh.claim_posts, [])
        self.assertEqual(self.gh.calls[0]["path"], f"/repos/{REPO}/issues")
        paths = [c["path"] for c in self.gh.calls]
        self.assertIn(f"/repos/{REPO}", paths)
        self.assertFalse(any("/timeline" in p or p.endswith("/labels") for p in paths))

    def test_unknown_private_flag_or_repo_error_rejected(self):
        self.gh.private = None
        result = self.build().poll_once(REPO)
        self.assertEqual(result.status, "rejected")
        self.gh.private = "true"  # bool True 가 아니면 거부
        self.assertEqual(self.build().poll_once(REPO).status, "rejected")
        self.gh.private = True
        self.gh.repo_error = 404
        self.assertEqual(self.build().poll_once(REPO).status, "error")
        self.assertEqual(self.gh.claim_posts, [])

    # ------------------------------------------------------------------ 조건 2: 작성자 + 라벨러 검증

    def test_non_allowlisted_author_rejected(self):
        self.gh.issues = [make_issue(author="mallory")]
        result = self.build().poll_once(REPO)
        self.assertEqual(result.status, "no_task")
        self.assertIn("작성자", result.reason)
        self.assertEqual(self.gh.claim_posts, [])
        self.assertFalse(any("/timeline" in c["path"] for c in self.gh.calls))

    def test_missing_author_rejected(self):
        self.gh.issues = [make_issue(author=None)]
        result = self.build().poll_once(REPO)
        self.assertEqual(result.status, "no_task")
        self.assertEqual(self.gh.claim_posts, [])

    def test_non_allowlisted_labeler_rejected(self):
        self.gh.timeline = {42: [labeled_event(actor="mallory")]}
        result = self.build().poll_once(REPO)
        self.assertEqual(result.status, "no_task")
        self.assertIn("라벨 부착 주체", result.reason)
        self.assertEqual(self.gh.claim_posts, [])

    def test_missing_or_other_label_event_rejected(self):
        for events in ([], [labeled_event(actor="narcion-spec", label="bug")],
                       [{"event": "labeled", "label": {"name": "s21-task"}}],
                       [{"event": "unlabeled", "label": {"name": "s21-task"},
                         "actor": {"login": "narcion-spec"}}]):
            self.gh.timeline = {42: events}
            result = self.build(state_path=None).poll_once(REPO)
            self.assertEqual(result.status, "no_task")
        self.assertEqual(self.gh.claim_posts, [])

    def test_last_labeled_event_must_be_allowlisted(self):
        self.gh.timeline = {42: [labeled_event(actor="narcion-spec"),
                                 labeled_event(actor="mallory")]}
        result = self.build().poll_once(REPO)
        self.assertEqual(result.status, "no_task")
        self.assertEqual(self.gh.claim_posts, [])

    def test_empty_explicit_allowlist_rejects_everyone(self):
        q = self.build({"enabled": True, "allowed_actors": []})
        self.assertEqual(q.poll_once(REPO).status, "no_task")
        self.assertEqual(self.gh.claim_posts, [])

    # ------------------------------------------------------------------ 조건 3: 본문만 · 32KB · 선점 락

    def test_comments_ignored_and_never_fetched(self):
        issue = make_issue()
        issue["comments"] = 3
        issue["comments_payload"] = [{"body": "/task remote 악성 댓글 지시"}]
        self.gh.issues = [issue]
        result = self.build().poll_once(REPO)
        self.assertEqual(result.status, "claimed")
        self.assertEqual(result.task.instruction, "README 오타 하나 고쳐줘")
        self.assertNotIn("악성 댓글", result.task.instruction)
        for call in self.gh.calls:
            self.assertNotIn("/comments", call["path"])
            self.assertNotIn("comments", call["query"])

    def test_body_over_32kb_rejected_and_exact_limit_accepted(self):
        prefix = "/task remote "
        over = prefix + "a" * (MAX_BODY_BYTES - len(prefix) + 1)
        self.assertGreater(len(over.encode("utf-8")), MAX_BODY_BYTES)
        self.gh.issues = [make_issue(body=over)]
        result = self.build(state_path=None).poll_once(REPO)
        self.assertEqual(result.status, "no_task")
        self.assertIn("상한", result.reason)
        self.assertEqual(self.gh.claim_posts, [])
        self.assertFalse(any("/timeline" in c["path"] for c in self.gh.calls))

        # 멀티바이트(한글)도 UTF-8 바이트 기준으로 막는다.
        self.gh.issues = [make_issue(body=prefix + "가" * (MAX_BODY_BYTES // 3))]
        self.assertEqual(self.build(state_path=None).poll_once(REPO).status, "no_task")

        exact = prefix + "b" * (MAX_BODY_BYTES - len(prefix))
        self.assertEqual(len(exact.encode("utf-8")), MAX_BODY_BYTES)
        self.gh.issues = [make_issue(body=exact)]
        self.assertEqual(self.build(state_path=None).poll_once(REPO).status, "claimed")

    def test_missing_or_empty_body_rejected(self):
        for body in (None, "", "   "):
            self.gh.issues = [make_issue(body=body)]
            self.gh.claim_posts.clear()
            self.assertEqual(self.build(state_path=None).poll_once(REPO).status, "no_task")
            self.assertEqual(self.gh.claim_posts, [])

    def test_only_task_command_accepted(self):
        bad_bodies = [
            "/update apply",
            "/setkey groq xyz",
            "README 오타 고쳐줘",          # 명령 아님
            "/task",                        # 별칭/지시문 없음
            "/task remote",                 # 지시문 없음
            "/task ../evil 오타",
            "/task remote 지시\x00문",
            "/task remote 지시\x01문",
        ]
        for body in bad_bodies:
            self.gh.issues = [make_issue(body=body)]
            self.gh.claim_posts.clear()
            self.gh.calls.clear()
            result = self.build(state_path=None).poll_once(REPO)
            self.assertEqual(result.status, "no_task", body)
            self.assertEqual(self.gh.claim_posts, [], body)
            self.assertFalse(any("/timeline" in c["path"] for c in self.gh.calls), body)
        alias, instruction = parse_task_body("  /task remote  오타 고쳐줘  \n")
        self.assertEqual((alias, instruction), ("remote", "오타 고쳐줘"))
        self.assertEqual(parse_task_body("/task@kkabiapbot remote 오타")[0], "remote")

    def test_running_label_duplicate_skipped(self):
        self.gh.issues = [make_issue(labels=("s21-task", "s21-running"))]
        result = self.build().poll_once(REPO)
        self.assertEqual(result.status, "no_task")
        self.assertIn("선점", result.reason)
        self.assertEqual(self.gh.claim_posts, [])
        self.assertFalse(any("/timeline" in c["path"] for c in self.gh.calls))

    def test_done_or_failed_label_skipped(self):
        for label in ("s21-done", "s21-failed"):
            self.gh.issues = [make_issue(labels=("s21-task", label))]
            self.gh.claim_posts.clear()
            self.assertEqual(self.build(state_path=None).poll_once(REPO).status, "no_task")
            self.assertEqual(self.gh.claim_posts, [])

    def test_pr_items_and_invalid_numbers_skipped(self):
        pr = make_issue(number=99)
        pr["pull_request"] = {"url": "https://api.github.com/repos/x/y/pulls/99"}
        self.gh.issues = [pr, {"number": True, "body": "/task remote x",
                               "user": {"login": "narcion-spec"},
                               "labels": [{"name": "s21-task"}]}]
        result = self.build().poll_once(REPO)
        self.assertEqual(result.status, "no_task")
        self.assertEqual(self.gh.claim_posts, [])

    # ------------------------------------------------------------------ 조건 3: 선점 락 · 결과

    def test_valid_task_claimed_and_returned(self):
        self.gh.timeline = {42: [labeled_event(actor="narcionv-dev")]}
        result = self.build().poll_once(REPO)
        self.assertEqual(result.status, "claimed")
        task = result.task
        self.assertEqual(task.repo, REPO)
        self.assertEqual(task.issue_number, 42)
        self.assertEqual(task.alias, "remote")
        self.assertEqual(task.instruction, "README 오타 하나 고쳐줘")
        self.assertEqual(task.author, "narcion-spec")
        self.assertEqual(task.title, "오타 수정")
        self.assertEqual(task.issue_url, f"https://github.com/{REPO}/issues/42")
        self.assertEqual(task.labels, ("s21-task",))
        self.assertEqual(len(self.gh.claim_posts), 1)
        claim = self.gh.claim_posts[0]
        self.assertEqual(claim["body"], {"labels": ["s21-running"]})
        self.assertEqual(claim["headers"]["Authorization"], f"Bearer {TOKEN}")
        self.assertNotIn(TOKEN, json.dumps(self.logs))
        # 상태 파일에는 ETag 가 원자적으로 저장되고 .tmp 가 남지 않는다.
        saved = json.loads(self.state_path.read_text(encoding="utf-8"))
        self.assertEqual(saved["repos"][REPO]["etag"], '"list-1"')
        self.assertEqual(saved["repos"][REPO]["last_status"], "claimed")
        self.assertEqual([p.name for p in self.state_path.parent.iterdir()
                          if ".tmp" in p.name], [])

        # 다음 폴링: 목록이 바뀌지 않아 304 → 중복 실행 0.
        calls_before = len(self.gh.calls)
        second = self.build().poll_once(REPO)
        self.assertEqual(second.status, "not_modified")
        self.assertEqual(len(self.gh.calls), calls_before + 1)
        self.assertEqual(len(self.gh.claim_posts), 1)

    def test_claim_failure_or_unconfirmed_label_fails_closed(self):
        self.gh.claim_fail = 500
        self.assertEqual(self.build().poll_once(REPO).status, "error")
        self.gh.claim_fail = None
        self.gh.claim_returns = [{"name": "other"}]
        result = self.build().poll_once(REPO)
        self.assertEqual(result.status, "no_task")
        self.assertIsNone(result.task)

    # ------------------------------------------------------------------ 조건 4: ETag / 304

    def test_etag_conditional_poll_and_304_noop(self):
        # 1차: 작성자 미허용 → no_task 지만 ETag 는 저장.
        self.gh.issues = [make_issue(author="mallory")]
        first = self.build().poll_once(REPO)
        self.assertEqual(first.status, "no_task")
        saved = json.loads(self.state_path.read_text(encoding="utf-8"))
        self.assertEqual(saved["repos"][REPO]["etag"], '"list-1"')
        self.assertEqual(len(self.gh.calls), 2)  # issues, repo (작성자 거부 → timeline 없음)

        # 2차: If-None-Match 전송 → 304 → 추가 요청·처리·상태 쓰기 0.
        before = self.state_path.read_text(encoding="utf-8")
        self.gh.calls.clear()
        self.now += 120
        second = self.build().poll_once(REPO)
        self.assertEqual(second.status, "not_modified")
        self.assertEqual(second.etag, '"list-1"')
        self.assertEqual(len(self.gh.calls), 1)
        self.assertEqual(self.gh.calls[0]["path"], f"/repos/{REPO}/issues")
        self.assertEqual(self.gh.calls[0]["headers"].get("If-None-Match"), '"list-1"')
        self.assertEqual(self.state_path.read_text(encoding="utf-8"), before)
        self.assertEqual([p.name for p in self.state_path.parent.iterdir()
                          if ".tmp" in p.name], [])

    def test_etag_updated_on_new_list_and_in_memory_mode(self):
        self.gh.issues = [make_issue(author="mallory")]
        q = self.build(state_path=None)
        self.assertEqual(q.poll_once(REPO).status, "no_task")
        self.gh.calls.clear()
        self.assertEqual(q.poll_once(REPO).status, "not_modified")
        self.assertEqual(self.gh.calls[0]["headers"].get("If-None-Match"), '"list-1"')

        # 목록이 바뀌면(ETag 변경) 새 목록을 처리하고 새 ETag 로 교체한다.
        self.gh.etag = '"list-2"'
        self.gh.issues = [make_issue()]
        self.gh.calls.clear()
        self.assertEqual(q.poll_once(REPO).status, "claimed")
        self.gh.issues = [make_issue(labels=("s21-task", "s21-running"))]
        self.gh.calls.clear()
        self.assertEqual(q.poll_once(REPO).status, "not_modified")
        self.assertEqual(self.gh.calls[0]["headers"].get("If-None-Match"), '"list-2"')

    # ------------------------------------------------------------------ 공통 fail-closed · 보안

    def test_secret_redactor_masks_token_in_task_and_logs(self):
        self.gh.issues = [make_issue(title=f"제목 {TOKEN}",
                                     body=f"/task remote 토큰 {TOKEN} 고쳐줘")]
        result = self.build().poll_once(REPO)
        self.assertEqual(result.status, "claimed")
        self.assertNotIn(TOKEN, result.task.instruction)
        self.assertNotIn(TOKEN, result.task.title)
        self.assertIn("***", result.task.instruction)
        self.assertNotIn(TOKEN, "\n".join(self.logs))

    def test_repo_format_and_api_errors_fail_closed(self):
        q = self.build()
        for bad in ("", "../x", "a/b/c", "a b/c", "owner/repo?x=1"):
            self.assertEqual(q.poll_once(bad).status, "rejected", bad)
        self.assertEqual(self.gh.calls, [])
        self.gh.issues_error = 502
        result = q.poll_once(REPO)
        self.assertEqual(result.status, "error")
        self.assertIsNone(result.task)
        self.assertNotIn(TOKEN, result.reason)

    def test_missing_token_fails_closed(self):
        q = self.build(env={})
        result = q.poll_once(REPO)
        self.assertEqual(result.status, "error")
        self.assertIn("GITHUB_TOKEN", result.reason)
        self.assertEqual(self.gh.calls, [])

    def test_multiple_issues_only_one_claimed_per_poll(self):
        self.gh.issues = [make_issue(number=1), make_issue(number=2)]
        self.gh.timeline = {1: [labeled_event()], 2: [labeled_event()]}
        result = self.build().poll_once(REPO)
        self.assertEqual(result.status, "claimed")
        self.assertEqual(result.task.issue_number, 1)
        self.assertEqual([p["number"] for p in self.gh.claim_posts], [1])
        self.assertFalse(any("/issues/2/" in c["path"] for c in self.gh.calls))

    # ------------------------------------------------------------------ worker 배선용 설정 · 결과 라벨

    def test_settings_repo_and_poll_interval_validation(self):
        defaults = build_settings({})
        self.assertEqual(defaults["repo"], "")
        self.assertEqual(defaults["poll_interval_seconds"], 60)
        self.assertEqual(build_settings({"repo": "narcionv-dev/s21-task-queue"})["repo"],
                         "narcionv-dev/s21-task-queue")
        for bad in ("../x", "a/b/c", "a b/c", "", "owner/repo?x=1", 123, None):
            self.assertEqual(build_settings({"repo": bad})["repo"], "", str(bad))
        self.assertEqual(build_settings({"poll_interval_seconds": 1})["poll_interval_seconds"], 10)
        self.assertEqual(build_settings({"poll_interval_seconds": 99999})["poll_interval_seconds"], 3600)
        self.assertEqual(build_settings({"poll_interval_seconds": "30"})["poll_interval_seconds"], 60)
        self.assertEqual(build_settings({"poll_interval_seconds": True})["poll_interval_seconds"], 60)

    def test_finish_task_adds_done_or_failed_label(self):
        q = self.build()
        result = q.poll_once(REPO)
        self.assertEqual(result.status, "claimed")
        task = result.task
        self.assertTrue(q.finish_task(task, success=True))
        self.assertEqual(self.gh.claim_posts[-1]["number"], 42)
        self.assertEqual(self.gh.claim_posts[-1]["body"], {"labels": ["s21-done"]})
        self.assertEqual(self.gh.claim_posts[-1]["headers"]["Authorization"], f"Bearer {TOKEN}")
        self.assertTrue(q.finish_task(task, success=False))
        self.assertEqual(self.gh.claim_posts[-1]["body"], {"labels": ["s21-failed"]})
        self.assertNotIn(TOKEN, "\n".join(self.logs))

    def test_finish_task_fail_closed_on_disabled_bad_task_or_api_error(self):
        q = self.build()
        result = q.poll_once(REPO)
        self.assertEqual(result.status, "claimed")
        task = result.task
        posts_before = len(self.gh.claim_posts)
        disabled = self.build({"enabled": False})
        self.assertFalse(disabled.finish_task(task, success=True))
        self.assertEqual(len(self.gh.claim_posts), posts_before)
        for bad_task in (None, SimpleNamespace(repo="../x", issue_number=1),
                         SimpleNamespace(repo=REPO, issue_number=0),
                         SimpleNamespace(repo=REPO, issue_number=True),
                         SimpleNamespace(repo=REPO, issue_number="42")):
            self.assertFalse(q.finish_task(bad_task, success=True), repr(bad_task))
        self.assertEqual(len(self.gh.claim_posts), posts_before)
        self.gh.claim_fail = 500
        self.assertFalse(q.finish_task(task, success=False))
        self.assertNotIn(TOKEN, "\n".join(self.logs))
        self.gh.claim_fail = None
        self.gh.claim_returns = [{"name": "other"}]
        self.assertFalse(q.finish_task(task, success=True))
        self.assertFalse(self.build(env={}).finish_task(task, success=True))
        self.gh.claim_fail = 302
        self.assertFalse(q.finish_task(task, success=True))
        self.assertNotIn(TOKEN, "\n".join(self.logs))


if __name__ == "__main__":
    unittest.main()

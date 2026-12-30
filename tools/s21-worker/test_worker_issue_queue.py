"""worker.py s21-task Issue 큐 배선 테스트 — 기본 비활성 no-op · 옵트인 폴링 · 라벨 전이 · 오류 격리."""

from __future__ import annotations

import json
import re
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from urllib import parse as urlparse

import fakes
import worker as worker_mod
from modules.base import BaseModule, ModuleMetadata
from modules.issue_queue import IssueQueue, PollResult, QueueTask
from security import HttpResponse
from worker import DEFAULT_CONFIG, Worker, load_worker_config

QUEUE_REPO = "narcionv-dev/s21-task-queue"
TOKEN = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"


class DummyModule(BaseModule):
    metadata = ModuleMetadata(name="dummy", title="더미", default_interval_seconds=60,
                              enabled_by_default=True)

    def __init__(self, env=None, **kw):
        super().__init__(env, **kw)
        self.checks = 0

    def check(self, config, state):
        self.checks += 1
        state = self.copy_state(state)
        state["count"] = state.get("count", 0) + 1
        return [], state

    def digest(self, config):
        return []


class QueueGitHub:
    """GitHub REST 최소 목 — 댓글 엔드포인트를 부르면 즉시 실패한다."""

    def __init__(self):
        self.repo = QUEUE_REPO
        self.private = True
        self.issues = []
        self.etag = '"list-1"'
        self.timeline = {}
        self.calls = []
        self.label_posts = []

    def __call__(self, method, url, headers, body, timeout):
        parsed = urlparse.urlparse(url)
        path = parsed.path
        self.calls.append({
            "method": method, "path": path, "query": parsed.query,
            "headers": dict(headers or {}), "body": body,
        })
        if "/comments" in path or "comments" in parsed.query:
            raise AssertionError("comments endpoint must never be called")
        if method == "GET" and path == f"/repos/{self.repo}":
            return fakes.json_response({"full_name": self.repo, "private": self.private})
        if method == "GET" and path == f"/repos/{self.repo}/issues":
            inm = headers.get("If-None-Match") or headers.get("if-none-match")
            if inm and inm == self.etag:
                return fakes.json_response("", status=304, headers={"ETag": self.etag})
            return fakes.json_response(self.issues, status=200, headers={"ETag": self.etag})
        match = re.match(rf"^/repos/{re.escape(self.repo)}/issues/(\d+)/timeline$", path)
        if method == "GET" and match:
            return fakes.json_response(self.timeline.get(int(match.group(1)), []), status=200)
        match = re.match(rf"^/repos/{re.escape(self.repo)}/issues/(\d+)/labels$", path)
        if method == "POST" and match:
            number = int(match.group(1))
            self.label_posts.append({"number": number, "body": body,
                                     "headers": dict(headers or {})})
            labels = body.get("labels", []) if isinstance(body, dict) else []
            issue = next((it for it in self.issues if it.get("number") == number), None)
            if issue is not None:
                existing = issue.setdefault("labels", [])
                for label in labels:
                    existing.append({"name": label})
                return fakes.json_response(existing, status=200)
            return fakes.json_response([{"name": label} for label in labels], status=200)
        raise AssertionError(f"unexpected request: {method} {url}")


def make_issue(number=42, *, body="/task demo README 오타 하나 고쳐줘",
               author="narcion-spec", labels=("s21-task",), title="오타 수정"):
    return {
        "number": number,
        "title": title,
        "body": body,
        "user": {"login": author} if author is not None else None,
        "labels": [{"name": name} for name in labels],
        "html_url": f"https://github.com/{QUEUE_REPO}/issues/{number}",
    }


def labeled_event(actor="narcion-spec", label="s21-task"):
    return {"event": "labeled", "label": {"name": label}, "actor": {"login": actor}}


class WorkerIssueQueueWiringTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.now = 1_800_000_000.0
        self.logs = []
        self.github = QueueGitHub()
        self.transport = fakes.FakeTransport(self.github)
        self.dummy = DummyModule({}, transport=self.transport, now_fn=lambda: self.now,
                                 log=self.logs.append)
        self.env = {"GITHUB_TOKEN": TOKEN}
        self.base_config = {
            "poll_slice_seconds": 1,
            "modules": {"dummy": {"enabled": True, "interval_seconds": 60}},
            "commands": {"enabled": False},
            "telegram_commands": {"enabled": False},
            "auto_update": {"enabled": False},
            "remote_config": {"enabled": False},
        }

    def tearDown(self):
        self.tmp.cleanup()

    def enabled_config(self, **overrides):
        section = {"enabled": True, "repo": QUEUE_REPO, "poll_interval_seconds": 60}
        section.update(overrides)
        return dict(self.base_config, issue_queue=section)

    def build(self, config=None, env=None):
        return Worker(config if config is not None else self.base_config,
                      self.env if env is None else env, self.base,
                      modules={"dummy": self.dummy}, transport=self.transport,
                      now_fn=lambda: self.now, resolver=fakes.public_resolver,
                      log=self.logs.append)

    # ------------------------------------------------------------------ 기본 비활성 no-op

    def test_disabled_by_default_does_not_initialize_or_poll(self):
        self.assertIs(DEFAULT_CONFIG["issue_queue"]["enabled"], False)
        self.assertEqual(DEFAULT_CONFIG["issue_queue"]["repo"], QUEUE_REPO)
        path = self.base / "config.json"
        path.write_text("{}", encoding="utf-8")
        merged = load_worker_config(path)
        self.assertIs(merged["issue_queue"]["enabled"], False)
        self.assertEqual(merged["issue_queue"]["repo"], QUEUE_REPO)

        example = json.loads((Path(__file__).with_name("config.example.json"))
                             .read_text(encoding="utf-8"))
        self.assertIs(example["issue_queue"]["enabled"], False)
        self.assertEqual(example["issue_queue"]["repo"], QUEUE_REPO)

        w = self.build()
        self.assertIsNone(w.issue_queue)
        summary = w.run_once(poll_telegram=False)
        self.assertNotIn("issue_queue", summary)
        self.assertEqual(set(summary.keys()),
                         {"modules", "commands", "paused", "auto_update", "remote_config"})
        self.assertEqual(self.dummy.checks, 1)
        self.assertEqual(self.github.calls, [])
        self.assertEqual(self.transport.requests, [])
        self.assertFalse((self.base / "state" / "issue_queue.json").exists())
        self.assertNotIn("Issue 큐", w.status_text())

    # ------------------------------------------------------------------ 옵트인 설정 · 초기화

    def test_enabled_requires_exact_true_and_initializes_queue(self):
        w_str = self.build(dict(self.base_config,
                                issue_queue={"enabled": "true", "repo": QUEUE_REPO}))
        self.assertIsNone(w_str.issue_queue)

        w = self.build(self.enabled_config())
        self.assertIsInstance(w.issue_queue, IssueQueue)
        self.assertTrue(w.issue_queue.enabled)
        self.assertIs(w.issue_queue.transport, self.transport)
        self.assertEqual(w.issue_queue.settings["repo"], QUEUE_REPO)
        self.assertEqual(w.issue_queue.state_path, self.base / "state" / "issue_queue.json")
        self.assertEqual(self.transport.requests, [])
        self.assertIn("Issue 큐(s21-task): 활성", w.status_text())

    def test_enabled_without_token_fails_closed_without_network(self):
        w = self.build(self.enabled_config(), env={})
        self.assertIsNotNone(w.issue_queue)
        summary = w.run_once(poll_telegram=False)
        self.assertEqual(summary["issue_queue"]["status"], "error")
        self.assertEqual(self.github.calls, [])

    def test_issue_queue_init_error_is_logged_and_worker_still_runs(self):
        with mock.patch.object(worker_mod, "IssueQueue", side_effect=RuntimeError("bad")):
            w = self.build(self.enabled_config())
        self.assertIsNone(w.issue_queue)
        summary = w.run_once(poll_telegram=False)
        self.assertNotIn("issue_queue", summary)
        self.assertEqual(self.dummy.checks, 1)
        self.assertTrue(any("issue_queue init failed: RuntimeError" in line
                            for line in self.logs))

    def test_enabled_with_explicit_empty_repo_skips_polling(self):
        w = self.build(dict(self.base_config, issue_queue={"enabled": True, "repo": ""}))
        summary = w.run_once(poll_telegram=False)
        self.assertEqual(summary["issue_queue"]["status"], "no_repo")
        self.assertEqual(self.github.calls, [])

    # ------------------------------------------------------------------ 기본 repo (config.json 에 repo 키 없음)

    def test_config_json_enabled_without_repo_uses_default_queue_repo(self):
        # S21 실제 시나리오: config.json 에 issue_queue 섹션이 없고 /flag ON 이 enabled 만 저장한 상태.
        path = self.base / "config.json"
        path.write_text(json.dumps({"issue_queue": {"enabled": True}}), encoding="utf-8")
        merged = load_worker_config(path)
        self.assertEqual(merged["issue_queue"]["repo"], QUEUE_REPO)
        w = self.build(merged)
        self.assertIsInstance(w.issue_queue, IssueQueue)
        self.assertEqual(w.issue_queue.settings["repo"], QUEUE_REPO)
        summary = w.run_once(poll_telegram=False)
        self.assertEqual(summary["issue_queue"]["status"], "no_task")
        paths = [c["path"] for c in self.github.calls]
        self.assertIn(f"/repos/{QUEUE_REPO}/issues", paths)
        self.assertIn(f"/repos/{QUEUE_REPO}", paths)

    def test_config_json_explicit_invalid_repo_stays_fail_closed(self):
        path = self.base / "config.json"
        for bad in ("", "../evil", "bad/repo/extra"):
            with self.subTest(repo=bad):
                path.write_text(json.dumps({"issue_queue": {"enabled": True, "repo": bad}}),
                                encoding="utf-8")
                merged = load_worker_config(path)
                self.assertEqual(merged["issue_queue"]["repo"], bad)
                w = self.build(merged)
                summary = w.run_once(poll_telegram=False)
                self.assertEqual(summary["issue_queue"]["status"], "no_repo")
                self.assertEqual(self.github.calls, [])

    # ------------------------------------------------------------------ 선점 → mini_coder → 완료 라벨

    def test_enabled_polls_claims_runs_mini_coder_and_marks_done(self):
        self.github.issues = [make_issue(body=f"/task demo README 고쳐줘 {TOKEN}")]
        self.github.timeline = {42: [labeled_event()]}
        w = self.build(self.enabled_config())
        calls = []

        def fake_handle(arg):
            calls.append(arg)
            return ("✅ 미니 코더 완료 — demo: README 수정\n"
                    "Draft PR #7 https://github.com/narcionv-dev/kkabi-remote-web/pull/7"
                    " · 파일 1개 수정 · python_unittest 통과")

        with mock.patch.object(w.mini_coder, "handle_command", side_effect=fake_handle):
            summary = w.run_once(poll_telegram=False)

        iq = summary["issue_queue"]
        self.assertEqual(iq["status"], "claimed")
        self.assertEqual(iq["issue_number"], 42)
        self.assertIs(iq["ok"], True)
        self.assertIs(iq["labelled"], True)
        self.assertEqual(len(calls), 1)
        self.assertTrue(calls[0].startswith("demo README 고쳐줘 "))
        self.assertNotIn(TOKEN, calls[0])
        self.assertIn("***", calls[0])
        self.assertEqual(self.github.label_posts[0]["body"], {"labels": ["s21-running"]})
        self.assertEqual(self.github.label_posts[-1]["number"], 42)
        self.assertEqual(self.github.label_posts[-1]["body"], {"labels": ["s21-done"]})
        self.assertEqual(len(self.github.label_posts), 2)
        self.assertEqual(w.state["issue_queue"]["last_status"], "claimed")
        self.assertEqual(w.state["issue_queue"]["last_poll_at"], self.now)
        self.assertFalse(any("/comments" in c["path"] for c in self.github.calls))
        self.assertNotIn(TOKEN, "\n".join(self.logs))
        self.assertNotIn(TOKEN, "\n".join(w.emitted))
        self.assertTrue(any("미니 코더 완료" in e for e in w.emitted))

        # 폴링 주기 전 틱: 요청 0
        before = len(self.github.calls)
        self.now += 10
        summary2 = w.run_once(poll_telegram=False)
        self.assertNotIn("issue_queue", summary2)
        self.assertEqual(len(self.github.calls), before)

        # 주기(60초) 도달: ETag 조건부 폴링 → 304 no-op
        self.now += 50
        summary3 = w.run_once(poll_telegram=False)
        self.assertEqual(summary3["issue_queue"]["status"], "not_modified")
        self.assertEqual(len(self.github.label_posts), 2)

    def test_failure_reply_marks_failed_label(self):
        self.github.issues = [make_issue()]
        self.github.timeline = {42: [labeled_event()]}
        w = self.build(self.enabled_config())
        with mock.patch.object(w.mini_coder, "handle_command",
                               return_value="❌ 미니 코더 실패 — demo: 계획 거부\nbad json"):
            summary = w.run_once(poll_telegram=False)
        self.assertEqual(summary["issue_queue"]["status"], "claimed")
        self.assertIs(summary["issue_queue"]["ok"], False)
        self.assertIs(summary["issue_queue"]["labelled"], True)
        self.assertEqual(self.github.label_posts[-1]["body"], {"labels": ["s21-failed"]})

    def test_handler_exception_marks_failed_and_does_not_crash(self):
        self.github.issues = [make_issue()]
        self.github.timeline = {42: [labeled_event()]}
        w = self.build(self.enabled_config())
        with mock.patch.object(w.mini_coder, "handle_command",
                               side_effect=RuntimeError("boom")):
            summary = w.run_once(poll_telegram=False)
        self.assertEqual(summary["issue_queue"]["status"], "claimed")
        self.assertIs(summary["issue_queue"]["ok"], False)
        self.assertEqual(self.github.label_posts[-1]["body"], {"labels": ["s21-failed"]})
        self.assertTrue(any("mini_coder: RuntimeError" in line for line in self.logs))
        self.assertEqual(self.dummy.checks, 1)

    def test_invalid_payload_never_reaches_mini_coder(self):
        w = self.build(self.enabled_config())
        bad = QueueTask(repo=QUEUE_REPO, issue_number=7, title="t", alias="../evil",
                        instruction="x", author="narcion-spec", issue_url="")
        w.issue_queue.poll_once = mock.Mock(
            return_value=PollResult(status="claimed", reason="선점", task=bad))
        handler = mock.Mock(return_value="✅ 미니 코더 완료 — demo: x\ny")
        with mock.patch.object(w.mini_coder, "handle_command", handler):
            summary = w.run_once(poll_telegram=False)
        self.assertIs(summary["issue_queue"]["ok"], False)
        self.assertIs(summary["issue_queue"]["labelled"], True)
        handler.assert_not_called()
        self.assertEqual(self.github.label_posts[-1]["body"], {"labels": ["s21-failed"]})

    # ------------------------------------------------------------------ 예외 격리

    def test_poll_once_exception_is_logged_and_worker_continues(self):
        w = self.build(self.enabled_config())
        w.issue_queue.poll_once = mock.Mock(side_effect=RuntimeError(f"boom {TOKEN}"))
        summary = w.run_once(poll_telegram=False)
        self.assertEqual(summary["issue_queue"]["status"], "error")
        self.assertEqual(summary["modules"]["dummy"]["ok"], True)
        self.assertEqual(self.dummy.checks, 1)
        self.assertTrue(any("[ERROR] issue_queue: RuntimeError" in line
                            for line in self.logs))
        self.assertNotIn(TOKEN, "\n".join(self.logs))
        self.assertTrue(w.state["error_log"])
        # 오류 직후 주기 전 틱에서는 다시 호출하지 않는다(매 틱 재시도 방지).
        before = w.issue_queue.poll_once.call_count
        self.now += 10
        w.run_once(poll_telegram=False)
        self.assertEqual(w.issue_queue.poll_once.call_count, before)


if __name__ == "__main__":
    unittest.main()

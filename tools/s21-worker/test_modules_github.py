"""modules/github_watcher.py 테스트 — 기준선 · 커밋/PR/CI 알림 · 중복 방지 · 활성화 규칙."""

from __future__ import annotations

import unittest
from unittest import mock

import fakes
from modules.base import ModuleConfigError
from modules.github_watcher import GitHubWatcherModule


def commit(sha: str, message: str = "msg") -> dict:
    return {"sha": sha, "html_url": f"https://github.com/o/r/commit/{sha}",
            "commit": {"message": message, "author": {"date": "2026-12-25T00:00:00Z"}}}


def pr(number: int, state: str = "open", merged: bool = False, updated: str = "t1",
       sha: str = "abc1234") -> dict:
    return {"number": number, "title": f"PR {number}", "state": state,
            "merged_at": "2026-12-25T00:00:00Z" if merged else None,
            "merge_commit_sha": "merge1234" if merged else "",
            "updated_at": updated, "head": {"sha": sha},
            "user": {"login": "narcion-spec"},
            "html_url": f"https://github.com/o/r/pull/{number}", "draft": False}


def run(run_id: int, status: str = "completed", conclusion: str = "success") -> dict:
    return {"id": run_id, "name": "CI", "status": status, "conclusion": conclusion,
            "head_sha": "abc1234", "head_branch": "main",
            "html_url": f"https://github.com/o/r/actions/runs/{run_id}",
            "updated_at": "t", "event": "push"}


class World:
    def __init__(self):
        self.repos = {}

    def set(self, repo: str, sha="a" * 40, prs=None, runs=None, status=200):
        self.repos[repo] = {
            "commit": commit(sha),
            "pulls": prs if prs is not None else [],
            "runs": {"workflow_runs": runs if runs is not None else []},
            "status": status,
        }

    def handler(self, method, url, headers, body, timeout):
        for repo, data in self.repos.items():
            if f"/repos/{repo}/" in url:
                if data["status"] != 200:
                    return fakes.json_response({"message": "boom"}, status=data["status"])
                if "/commits/" in url:
                    return fakes.json_response(data["commit"])
                if "/pulls" in url:
                    return fakes.json_response(data["pulls"])
                if "/actions/runs" in url:
                    return fakes.json_response(data["runs"])
        return fakes.json_response({"message": "not found"}, status=404)


class GitHubWatcherTests(unittest.TestCase):
    def setUp(self):
        self.now = 1_700_000_000.0
        self.world = World()
        self.transport = fakes.FakeTransport(self.world.handler)
        self.logs = []
        self.module = GitHubWatcherModule(
            {"GITHUB_TOKEN": "ghp_testtoken0123456789"},
            transport=self.transport, now_fn=lambda: self.now, log=self.logs.append,
        )
        self.cfg = {"enabled": True, "interval_seconds": 120,
                    "repos": ["o/r"], "dedupe_ttl_seconds": 600}

    def test_metadata_and_default_enabled(self):
        self.assertEqual(self.module.metadata.name, "github_watcher")
        self.assertTrue(self.module.metadata.enabled_by_default)
        self.assertEqual(self.module.metadata.default_interval_seconds, 120)
        self.assertTrue(self.module.enabled({"repos": []}, {"GITHUB_TOKEN": "x"}))
        self.assertFalse(self.module.enabled({"repos": []}, {}))

    def test_disabled_explicitly_or_without_token(self):
        no_token = GitHubWatcherModule({}, transport=self.transport)
        self.assertFalse(no_token.enabled({}, {}))
        self.assertFalse(self.module.enabled({"enabled": False}, {"GITHUB_TOKEN": "x"}))

    def test_first_run_is_baseline_only(self):
        self.world.set("o/r", sha="1" * 40, prs=[pr(1)], runs=[run(10)])
        alerts, state = self.module.check(self.cfg, {})
        self.assertEqual(alerts, [])
        self.assertTrue(state["repos"]["o/r"]["initialized"])
        self.assertEqual(state["last_summary"]["baseline"], 1)

    def test_new_commit_alert(self):
        self.world.set("o/r", sha="1" * 40)
        _, state = self.module.check(self.cfg, {})
        self.world.set("o/r", sha="2" * 40)
        alerts, state = self.module.check(self.cfg, state)
        self.assertEqual(len(alerts), 1)
        self.assertIn("NEW COMMIT", alerts[0].text)
        self.assertIn("2222222", alerts[0].text)
        self.assertEqual(alerts[0].key, f"o/r:commit:{'2'*40}:new")

    def test_pr_opened_updated_merged_closed(self):
        self.world.set("o/r", sha="1" * 40)
        _, state = self.module.check(self.cfg, {})
        self.world.set("o/r", sha="1" * 40, prs=[pr(5, state="open", updated="t1")])
        alerts, state = self.module.check(self.cfg, state)
        self.assertEqual([a.key for a in alerts], ["o/r:pr:5:opened"])
        self.world.set("o/r", sha="1" * 40, prs=[pr(5, state="open", updated="t2")])
        alerts, state = self.module.check(self.cfg, state)
        self.assertEqual([a.key for a in alerts], ["o/r:pr:5:updated"])
        self.world.set("o/r", sha="1" * 40, prs=[pr(5, state="closed", merged=True, updated="t3")])
        alerts, state = self.module.check(self.cfg, state)
        self.assertEqual([a.key for a in alerts], ["o/r:pr:5:merged"])
        self.assertIn("PR MERGED", alerts[0].text)
        self.world.set("o/r", sha="1" * 40, prs=[pr(6, state="closed", merged=False, updated="t1")])
        alerts, state = self.module.check(self.cfg, state)
        keys = {a.key for a in alerts}
        self.assertIn("o/r:pr:6:closed", keys)

    def test_ci_alerts_for_completed_runs_only(self):
        self.world.set("o/r", sha="1" * 40)
        _, state = self.module.check(self.cfg, {})
        self.world.set("o/r", sha="1" * 40, runs=[run(20, status="in_progress", conclusion=None)])
        alerts, state = self.module.check(self.cfg, state)
        self.assertEqual(alerts, [])
        self.world.set("o/r", sha="1" * 40, runs=[run(20, conclusion="failure")])
        alerts, state = self.module.check(self.cfg, state)
        self.assertEqual(len(alerts), 1)
        self.assertIn("CI FAILED", alerts[0].text)
        self.assertEqual(alerts[0].key, "o/r:ci:20:failure")

    def test_dedupe_and_on_alerts_sent(self):
        self.world.set("o/r", sha="1" * 40)
        _, state = self.module.check(self.cfg, {})
        self.world.set("o/r", sha="2" * 40)
        alerts, state = self.module.check(self.cfg, state)
        self.assertEqual(len(alerts), 1)
        self.module.on_alerts_sent(state, alerts)
        self.assertIn(alerts[0].key, state["repos"]["o/r"]["last_sent_keys"])
        # 같은 스냅샷을 다시 넣어도(상태가 되돌아간 경우) TTL 내에는 재알림하지 않는다
        old = state["repos"]["o/r"]["last_sent_keys"]
        replay_state = {"repos": {"o/r": {
            "initialized": True, "last_branch": "main", "last_commit": "1" * 40,
            "last_pr_state": {}, "last_workflow_state": {}, "last_sent_keys": old,
        }}}
        alerts2, _ = self.module.check(self.cfg, replay_state)
        self.assertEqual(alerts2, [])
        self.assertTrue(any("DEDUPE" in line for line in self.logs))

    def test_dedupe_ttl_expiry(self):
        self.world.set("o/r", sha="1" * 40)
        _, state = self.module.check(self.cfg, {})
        self.world.set("o/r", sha="2" * 40)
        alerts, state = self.module.check(self.cfg, state)
        self.module.on_alerts_sent(state, alerts)
        self.now += 601
        replay_state = {"repos": {"o/r": {
            "initialized": True, "last_branch": "main", "last_commit": "1" * 40,
            "last_pr_state": {}, "last_workflow_state": {},
            "last_sent_keys": dict(state["repos"]["o/r"]["last_sent_keys"]),
        }}}
        alerts2, _ = self.module.check(self.cfg, replay_state)
        self.assertEqual(len(alerts2), 1)

    def test_failed_repo_does_not_block_others(self):
        self.world.set("o/r", sha="1" * 40, status=500)
        self.world.set("o/ok", sha="1" * 40)
        cfg = dict(self.cfg, repos=["o/r", "o/ok"])
        alerts, state = self.module.check(cfg, {})
        self.assertEqual(state["last_summary"]["errors"], 1)
        self.assertEqual(state["last_summary"]["baseline"], 1)
        self.assertIn("o/ok", state["repos"])

    def test_missing_token_raises(self):
        module = GitHubWatcherModule({}, transport=self.transport)
        with self.assertRaises(ModuleConfigError):
            module.check(self.cfg, {})

    def test_max_alerts_per_run_cap(self):
        self.world.set("o/r", sha="1" * 40)
        _, state = self.module.check(self.cfg, {})
        self.world.set("o/r", sha="2" * 40, prs=[pr(1)], runs=[run(1)])
        cfg = dict(self.cfg, max_alerts_per_run=1)
        alerts, state = self.module.check(cfg, state)
        self.assertEqual(len(alerts), 1)
        self.assertEqual(state["last_summary"]["suppressed"], 2)

    def test_token_not_leaked_in_logs(self):
        world = World()
        world.set("o/r", sha="1" * 40, status=401)
        module = GitHubWatcherModule({"GITHUB_TOKEN": "ghp_supersecrettoken123"},
                                     transport=fakes.FakeTransport(world.handler),
                                     now_fn=lambda: self.now, log=self.logs.append)
        module.check(self.cfg, {})
        joined = "\n".join(self.logs)
        self.assertNotIn("ghp_supersecrettoken123", joined)

    # ------------------------------------------------------------------ backoff sleep

    def test_backoff_uses_injected_sleep_fn(self):
        sleeps = []
        self.world.set("o/r", sha="1" * 40, status=429)
        module = GitHubWatcherModule(
            {"GITHUB_TOKEN": "ghp_testtoken0123456789"},
            transport=self.transport, now_fn=lambda: self.now, log=self.logs.append,
            sleep_fn=sleeps.append,
        )
        _, state = module.check(self.cfg, {})
        self.assertEqual(state["last_summary"]["errors"], 1)
        # backoff_base=1.0, max_retries=2 → 1.0s, 2.0s 대기를 실제로 호출한다
        self.assertEqual(sleeps, [1.0, 2.0])

    def test_backoff_sleep_is_capped(self):
        sleeps = []
        self.world.set("o/r", sha="1" * 40, status=429)
        module = GitHubWatcherModule(
            {"GITHUB_TOKEN": "ghp_testtoken0123456789"},
            transport=self.transport, now_fn=lambda: self.now, log=self.logs.append,
            sleep_fn=sleeps.append,
        )
        cfg = dict(self.cfg, backoff_base_seconds=100.0, max_backoff_seconds=5.0)
        module.check(cfg, {})
        self.assertEqual(sleeps, [5.0, 5.0])

    def test_backoff_defaults_to_time_sleep(self):
        self.world.set("o/r", sha="1" * 40, status=429)
        module = GitHubWatcherModule(
            {"GITHUB_TOKEN": "ghp_testtoken0123456789"},
            transport=self.transport, now_fn=lambda: self.now, log=self.logs.append,
        )
        with mock.patch("modules.github_watcher.time.sleep") as fake_sleep:
            module.check(self.cfg, {})
        self.assertEqual([c.args[0] for c in fake_sleep.call_args_list], [1.0, 2.0])

    def test_negative_max_backoff_rejected(self):
        self.world.set("o/r", sha="1" * 40)
        cfg = dict(self.cfg, max_backoff_seconds=-1)
        with self.assertRaises(ModuleConfigError):
            self.module.check(cfg, {})


if __name__ == "__main__":
    unittest.main()

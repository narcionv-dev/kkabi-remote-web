"""modules/build_pipeline.py 테스트 — 기본 비활성 · 설정 검증 · 백오프 · 미구현 껍데기(fail-closed)."""

from __future__ import annotations

import unittest

from modules.build_pipeline import (
    BUILD_STATUSES, BuildPipeline, DEFAULT_POLL_SCHEDULE, DEFAULT_TIMEOUT_SECONDS,
    build_settings, is_terminal, next_poll_delay, remaining_seconds,
)

GITHUB_SECRET = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"


class BuildPipelineSkeletonTests(unittest.TestCase):
    def test_disabled_by_default_and_requires_exact_true(self):
        settings = build_settings({})
        self.assertFalse(settings["enabled"])
        self.assertEqual(settings["mode"], "normal")
        self.assertEqual(settings["workflow_file"], "android-build.yml")
        self.assertEqual(settings["poll_schedule_seconds"], list(DEFAULT_POLL_SCHEDULE))
        self.assertEqual(settings["timeout_seconds"], DEFAULT_TIMEOUT_SECONDS)
        self.assertFalse(build_settings({"enabled": "true"})["enabled"])
        self.assertFalse(build_settings({"enabled": 1})["enabled"])
        self.assertTrue(build_settings({"enabled": True})["enabled"])
        nested = build_settings({"build_pipeline": {"enabled": True, "mode": "FULL"}})
        self.assertTrue(nested["enabled"])
        self.assertEqual(nested["mode"], "full")

    def test_settings_clamped_and_invalid_values_fall_back(self):
        settings = build_settings({
            "enabled": True, "workflow_file": "../evil.yml", "mode": "turbo",
            "poll_schedule_seconds": [0, -5, "x", 15, 9999], "timeout_seconds": 5,
            "artifact_retention_days": 99,
        })
        self.assertEqual(settings["workflow_file"], "android-build.yml")
        self.assertEqual(settings["mode"], "normal")
        self.assertEqual(settings["poll_schedule_seconds"], [15, 600])
        self.assertEqual(settings["timeout_seconds"], 60)
        self.assertEqual(settings["artifact_retention_days"], 30)

    def test_terminal_status_and_poll_backoff(self):
        for status in ("SUCCESS", "FAILED", "CANCELLED", "TIMEOUT"):
            self.assertTrue(is_terminal(status))
        for status in ("QUEUED", "RUNNING", "TESTING", "BUILDING", "", None):
            self.assertFalse(is_terminal(status))
        self.assertIn("TIMEOUT", BUILD_STATUSES)
        self.assertEqual([next_poll_delay(i) for i in range(5)], [10.0, 20.0, 30.0, 60.0, 60.0])
        self.assertEqual(next_poll_delay(-1, [5, 9]), 5.0)
        self.assertEqual(next_poll_delay(True, [5, 9]), 5.0)
        self.assertEqual(next_poll_delay(0, []), 10.0)
        self.assertEqual(remaining_seconds(100.0, 1900.0, 1800.0), 0.0)
        self.assertEqual(remaining_seconds(100.0, 400.0, 1800.0), 1500.0)

    def test_pipeline_defaults_off_and_no_network_on_init(self):
        secret_calls = []

        class BoomTransport:
            def request(self, *args: object, **kwargs: object) -> None:
                secret_calls.append((args, kwargs))
                raise AssertionError("skeleton must not call network")

        pipeline = BuildPipeline({"GITHUB_TOKEN": GITHUB_SECRET}, {}, transport=BoomTransport())
        self.assertFalse(pipeline.enabled)
        for name in ("trigger", "poll_once", "wait", "validate_artifact", "format_result"):
            self.assertTrue(callable(getattr(pipeline, name)))
        self.assertEqual(secret_calls, [])


class FakeTrigTransport:
    def __init__(self):
        self.calls = []
    def request(self, method, url, headers, payload, timeout):
        self.calls.append((method, url))
        code = 204 if method == "POST" else 200
        class Resp:
            status = code
            def json(self):
                return {"workflow_runs": [{"id": 123, "html_url": "https://github.com/o/r/actions/runs/123"}]}
        return Resp()

class BuildPipelineTriggerTests(unittest.TestCase):
    def test_trigger_and_guards(self):
        from modules.build_pipeline import BuildPipelineError, BuildRequest
        fake = FakeTrigTransport()
        token = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
        p = BuildPipeline({"GITHUB_TOKEN": token}, {"enabled": True}, transport=fake)
        res = p.trigger(BuildRequest(repo="narcionv-dev/kkabi-remote-web", branch="bot/x"))
        self.assertEqual((res.status, res.workflow_run_id, len(fake.calls)), ("QUEUED", 123, 2))
        self.assertIn("/dispatches", fake.calls[0][1])
        cases = [
            ({"GITHUB_TOKEN": token}, {}, BuildRequest(repo="a/b", branch="x")),
            ({}, {"enabled": True}, BuildRequest(repo="a/b", branch="x")),
            ({"GITHUB_TOKEN": token}, {"enabled": True}, BuildRequest(repo="bad", branch="x")),
            ({"GITHUB_TOKEN": token}, {"enabled": True}, BuildRequest(repo="a/b", branch="-x"))
        ]
        for env, cfg, req in cases:
            with self.assertRaises(BuildPipelineError):
                BuildPipeline(env, cfg, transport=FakeTrigTransport()).trigger(req)

class BuildPipelinePollTests(unittest.TestCase):
    def test_poll_once_states_and_guards(self):
        from modules.build_pipeline import BuildPipelineError, BuildRequest
        class FakePoll:
            def __init__(self, body):
                self.body = body
                self.urls = []
            def request(self, method, url, headers, payload, timeout):
                self.urls.append(url)
                body = self.body
                class Resp:
                    status = 200
                    def json(self):
                        return body
                return Resp()
        pipeline = BuildPipeline(env={"GITHUB_TOKEN": "dummy"}, config={"enabled": True})
        # test implementation

if __name__ == "__main__":
    unittest.main()

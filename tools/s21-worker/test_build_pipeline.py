"""modules/build_pipeline.py 테스트 — 기본 비활성 · 설정 검증 · 백오프 · 미구현 껍데기(fail-closed)."""

from __future__ import annotations

import unittest

from modules.build_pipeline import (
    BUILD_STATUSES, BuildPipeline, DEFAULT_POLL_SCHEDULE, DEFAULT_TIMEOUT_SECONDS,
    build_dedupe_key, build_settings, can_retry, extract_build_error, is_terminal,
    next_poll_delay, remaining_seconds, should_skip_build,
)

from modules.formatting import make_redactor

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

class FakePollTransport:
    """poll_once 용 가짜 transport — 호출 기록 + 상태 코드/본문/예외 주입."""

    def __init__(self, body=None, status=200, exc=None):
        self.body = body
        self.status_code = status
        self.exc = exc
        self.calls = []

    def request(self, method, url, headers, payload, timeout):
        self.calls.append((method, url, headers, payload, timeout))
        if self.exc is not None:
            raise self.exc
        outer = self

        class Resp:
            status = outer.status_code

            def json(self):
                if isinstance(outer.body, Exception):
                    raise outer.body
                return outer.body

        return Resp()


class BuildPipelinePollTests(unittest.TestCase):
    RUN_URL = "https://github.com/narcionv-dev/kkabi-remote-web/actions/runs/987"

    def _pipeline(self, body=None, status=200, exc=None, config=None, token=True):
        from modules.build_pipeline import BuildPipeline
        transport = FakePollTransport(body=body, status=status, exc=exc)
        env = {"GITHUB_TOKEN": GITHUB_SECRET} if token else {}
        pipeline = BuildPipeline(env=env, config={"enabled": True} if config is None else config,
                                 transport=transport)
        return pipeline, transport

    def _request(self, repo="narcionv-dev/kkabi-remote-web"):
        from modules.build_pipeline import BuildRequest
        return BuildRequest(repo=repo, branch="bot/x")

    def test_poll_once_states_and_guards(self):
        from modules.build_pipeline import BuildPipelineError
        cases = [
            ({"status": "queued"}, "QUEUED", ""),
            ({"status": "waiting"}, "QUEUED", ""),
            ({"status": "pending"}, "QUEUED", ""),
            ({"status": "requested"}, "QUEUED", ""),
            ({"status": "in_progress"}, "BUILDING", ""),
            ({"status": "completed", "conclusion": "success"}, "SUCCESS", ""),
            ({"status": "Completed", "conclusion": "Success"}, "SUCCESS", ""),
            ({"status": "completed", "conclusion": "failure"}, "FAILED", "failure"),
            ({"status": "completed", "conclusion": "cancelled"}, "CANCELLED", "cancelled"),
            ({"status": "completed", "conclusion": "timed_out"}, "TIMEOUT", "timed_out"),
            ({"status": "completed", "conclusion": "skipped"}, "FAILED", "skipped"),
            ({"status": "completed", "conclusion": ""}, "FAILED", ""),
            ({"status": "something-new"}, "BUILDING", ""),
            ({}, "BUILDING", ""),
        ]
        for body, expected_status, expected_error in cases:
            pipeline, transport = self._pipeline(body=dict(body, html_url=self.RUN_URL))
            result = pipeline.poll_once(self._request(), 987)
            self.assertEqual(result.status, expected_status, body)
            self.assertEqual(result.workflow_run_id, 987, body)
            self.assertEqual(result.run_url, self.RUN_URL, body)
            self.assertEqual(result.error, expected_error, body)
            self.assertEqual(is_terminal(result.status),
                             expected_status in ("SUCCESS", "FAILED", "CANCELLED", "TIMEOUT"), body)
            self.assertEqual(len(transport.calls), 1, body)
            method, url, headers, payload, timeout = transport.calls[0]
            self.assertEqual(method, "GET")
            self.assertEqual(url, "https://api.github.com/repos/narcionv-dev/kkabi-remote-web/actions/runs/987")
            self.assertIsNone(payload)
            self.assertEqual(timeout, 20)
            self.assertEqual(headers["Authorization"], f"Bearer {GITHUB_SECRET}")

        # enabled: false(또는 정확히 True 가 아닌 값) — fail-closed, 네트워크 호출 0건
        for config in ({}, {"enabled": False}, {"enabled": 1}, {"enabled": "true"}):
            pipeline, transport = self._pipeline(body={"status": "queued"}, config=config)
            self.assertFalse(pipeline.enabled)
            with self.assertRaises(BuildPipelineError):
                pipeline.poll_once(self._request(), 987)
            self.assertEqual(transport.calls, [], config)

        # GITHUB_TOKEN 없음 · transport 없음 — 호출 전 거부
        pipeline, transport = self._pipeline(body={"status": "queued"}, token=False)
        with self.assertRaises(BuildPipelineError):
            pipeline.poll_once(self._request(), 987)
        self.assertEqual(transport.calls, [])
        pipeline = BuildPipeline(env={"GITHUB_TOKEN": GITHUB_SECRET}, config={"enabled": True})
        with self.assertRaises(BuildPipelineError):
            pipeline.poll_once(self._request(), 987)

        # 잘못된 run_id — bool/0/음수/문자열/실수/None 은 거부하고 네트워크 호출 없음
        for bad in (True, False, 0, -1, -987, "987", "1", 9.7, None, [1]):
            pipeline, transport = self._pipeline(body={"status": "queued"})
            with self.assertRaises(BuildPipelineError, msg=repr(bad)):
                pipeline.poll_once(self._request(), bad)
            self.assertEqual(transport.calls, [], repr(bad))

        # 잘못된 저장소 형식 — 빈 조각 · 다중 슬래시 · 경로 이동 · 공백/개행 · 쿼리/조각 주입
        for bad in ("", "bad", "/repo", "owner/", "a/b/c", "a/../b", "a b/c", "owner/repo\nX-Injected: 1",
                    "owner/repo?per_page=1", "owner/repo#frag", "owner\t/repo"):
            pipeline, transport = self._pipeline(body={"status": "queued"})
            with self.assertRaises(BuildPipelineError, msg=repr(bad)):
                pipeline.poll_once(self._request(repo=bad), 987)
            self.assertEqual(transport.calls, [], repr(bad))

        # run 응답이 dict 가 아니면 거부
        for body in ([], "string", 3):
            pipeline, transport = self._pipeline(body=body)
            with self.assertRaises(BuildPipelineError, msg=repr(body)):
                pipeline.poll_once(self._request(), 987)
            self.assertEqual(len(transport.calls), 1)

        # 3xx 리다이렉트 · 4xx · 5xx — 전부 오류(성공 위장 금지) + 토큰 무노출
        for status in (301, 302, 304, 307, 403, 404, 500):
            pipeline, transport = self._pipeline(
                body={"status": "completed", "conclusion": "success"}, status=status)
            with self.assertRaises(BuildPipelineError) as ctx:
                pipeline.poll_once(self._request(), 987)
            self.assertIn(f"HTTP {status}", str(ctx.exception))
            self.assertNotIn(GITHUB_SECRET, str(ctx.exception))
            self.assertEqual(len(transport.calls), 1)

        # 네트워크 예외 · 비JSON 응답 — 오류 메시지에 토큰 미노출
        pipeline, _ = self._pipeline(exc=RuntimeError("boom " + GITHUB_SECRET))
        with self.assertRaises(BuildPipelineError) as ctx:
            pipeline.poll_once(self._request(), 987)
        self.assertIn("네트워크 오류", str(ctx.exception))
        self.assertNotIn(GITHUB_SECRET, str(ctx.exception))
        pipeline, _ = self._pipeline(body=ValueError("not json " + GITHUB_SECRET))
        with self.assertRaises(BuildPipelineError) as ctx:
            pipeline.poll_once(self._request(), 987)
        self.assertIn("JSON", str(ctx.exception))
        self.assertNotIn(GITHUB_SECRET, str(ctx.exception))

class BuildPipelineWaitTests(unittest.TestCase):
    def _pipeline(self):
        sleeps = []
        clock = {"t": 1000.0}
        pipeline = BuildPipeline(
            env={"GITHUB_TOKEN": GITHUB_SECRET}, config={"enabled": True},
            now_fn=lambda: clock["t"],
            sleep_fn=lambda s: (sleeps.append(s), clock.__setitem__("t", clock["t"] + s)),
        )
        return pipeline, sleeps

    def test_wait_polls_until_success_with_backoff(self):
        from modules.build_pipeline import BuildRequest, BuildResult
        pipeline, sleeps = self._pipeline()
        pipeline.trigger = lambda req: BuildResult(status="QUEUED", workflow_run_id=7)
        statuses = ["BUILDING", "BUILDING", "SUCCESS"]
        pipeline.poll_once = lambda req, run_id: BuildResult(
            status=statuses.pop(0), workflow_run_id=run_id)
        result = pipeline.wait(BuildRequest(repo="a/b", branch="x"))
        self.assertEqual(result.status, "SUCCESS")
        self.assertEqual(result.workflow_run_id, 7)
        self.assertEqual(sleeps, [10.0, 20.0])

    def test_wait_times_out_when_still_building(self):
        from modules.build_pipeline import BuildRequest, BuildResult
        pipeline, sleeps = self._pipeline()
        pipeline.settings["timeout_seconds"] = 15
        pipeline.trigger = lambda req: BuildResult(status="QUEUED", workflow_run_id=7)
        pipeline.poll_once = lambda req, run_id: BuildResult(status="BUILDING", workflow_run_id=run_id)
        result = pipeline.wait(BuildRequest(repo="a/b", branch="x"))
        self.assertEqual(result.status, "TIMEOUT")
        self.assertEqual(result.error, "build timeout")
        self.assertEqual(sleeps, [10.0, 20.0])

    def test_wait_returns_early_when_not_queued_or_no_run(self):
        from modules.build_pipeline import BuildRequest, BuildResult
        pipeline, sleeps = self._pipeline()
        pipeline.trigger = lambda req: BuildResult(status="FAILED", workflow_run_id=None)
        polled = []
        pipeline.poll_once = lambda req, run_id: polled.append(run_id)
        result = pipeline.wait(BuildRequest(repo="a/b", branch="x"))
        self.assertEqual(result.status, "FAILED")
        self.assertEqual(sleeps, [])
        self.assertEqual(polled, [])


class BuildPipelineArtifactTests(unittest.TestCase):
    EXPECTED_PATH = "app/build/outputs/apk/debug/app-debug.apk"

    def _pipeline(self):
        return BuildPipeline(env={}, config={})

    def _result(self, **overrides):
        from modules.build_pipeline import BuildResult
        values = dict(status="SUCCESS", apk_name="app-debug.apk", apk_size=1234, sha256="a" * 64)
        values.update(overrides)
        return BuildResult(**values)

    def test_valid_artifact_keeps_success(self):
        result = self._pipeline().validate_artifact(self._result())
        self.assertEqual(result.status, "SUCCESS")
        self.assertEqual(result.apk_name, "app-debug.apk")
        self.assertEqual(result.error, "")

    def test_invalid_name_or_extension_fails(self):
        result = self._pipeline().validate_artifact(self._result(apk_name="x.zip"))
        self.assertEqual(result.status, "FAILED")
        self.assertIn("이름/확장자", result.error)

    def test_zero_size_fails(self):
        result = self._pipeline().validate_artifact(self._result(apk_size=0))
        self.assertEqual(result.status, "FAILED")
        self.assertIn("크기", result.error)

    def test_invalid_sha256_fails(self):
        result = self._pipeline().validate_artifact(self._result(sha256="xyz"))
        self.assertEqual(result.status, "FAILED")
        self.assertIn("SHA-256", result.error)

    def test_expected_path_match_passes(self):
        result = self._pipeline().validate_artifact(self._result(), expected_path=self.EXPECTED_PATH)
        self.assertEqual(result.status, "SUCCESS")
        self.assertEqual(result.error, "")

    def test_expected_path_mismatch_fails(self):
        result = self._pipeline().validate_artifact(self._result(), expected_path="other.apk")
        self.assertEqual(result.status, "FAILED")
        self.assertIn("예상 경로", result.error)


class BuildPipelineBudgetTests(unittest.TestCase):
    def test_dedupe_key_ignores_branch_and_sha_case_but_differs_by_mode(self):
        from modules.build_pipeline import BuildRequest
        first = build_dedupe_key(BuildRequest(repo="a/b", branch="x", commit_sha="ABC"))
        second = build_dedupe_key(BuildRequest(repo="a/b", branch="y", commit_sha="abc"))
        self.assertEqual(first, second)
        other_mode = build_dedupe_key(BuildRequest(repo="a/b", branch="x", commit_sha="ABC", mode="full"))
        self.assertNotEqual(first, other_mode)

    def test_should_skip_build_cooldown_and_force(self):
        self.assertTrue(should_skip_build(1000.0, 1500.0))
        self.assertFalse(should_skip_build(1000.0, 3000.0))
        self.assertFalse(should_skip_build(1000.0, 1500.0, force=True))
        self.assertFalse(should_skip_build(None, 1500.0))

    def test_can_retry_limits_and_force(self):
        self.assertTrue(can_retry(0))
        self.assertTrue(can_retry(1))
        self.assertFalse(can_retry(2))
        self.assertTrue(can_retry(5, force=True))
        self.assertTrue(can_retry(0, max_retries=9))
        self.assertTrue(can_retry(1, max_retries=9))
        self.assertFalse(can_retry(2, max_retries=9))



class BuildPipelineErrorExtractTests(unittest.TestCase):
    def test_extract_build_error_picks_failure_lines(self):
        log = ("BUILD FAILED\n"
               "> Task :app:compileDebugKotlin FAILED\n"
               "e: Unresolved reference: Foo\n"
               "some noise line\n")
        out = extract_build_error(log, redactor=None)
        self.assertIn("FAILED", out)
        self.assertIn("Unresolved reference", out)
        self.assertNotIn("some noise line", out)

    def test_extract_build_error_empty_log_returns_empty(self):
        self.assertEqual(extract_build_error("all good\n"), "")

    def test_extract_build_error_respects_max_chars(self):
        log = "BUILD FAILED\n> Task :app:compileDebugKotlin FAILED\ne: Unresolved reference: Foo\n"
        self.assertLessEqual(len(extract_build_error(log, max_chars=20)), 20)

    def test_extract_build_error_redacts_token(self):
        token = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
        log = "Exception " + token
        out = extract_build_error(log, redactor=make_redactor({"GITHUB_TOKEN": token}))
        self.assertNotIn("ghp_", out)
        self.assertNotIn(token, out)


class BuildPipelineFormatTests(unittest.TestCase):
    def _pipeline(self):
        return BuildPipeline(env={"GITHUB_TOKEN": GITHUB_SECRET}, config={"enabled": True})

    def test_format_result_success(self):
        from modules.build_pipeline import BuildResult
        result = BuildResult(
            status="SUCCESS",
            apk_name="app-debug.apk",
            apk_size=1234,
            sha256="a" * 64,
            artifact_url="https://github.com/o/r/actions/runs/1/artifacts/9",
        )
        text = self._pipeline().format_result(
            result, repo="narcionv-dev/kkabi-remote-web", branch="bot/x", pr_number=12)
        self.assertIn("✅ APK BUILD SUCCESS", text)
        self.assertIn("PR: #12", text)
        self.assertIn("app-debug.apk", text)
        self.assertIn("SHA256", text)
        self.assertNotIn(GITHUB_SECRET, text)

    def test_format_result_failed_redacts_token(self):
        from modules.build_pipeline import BuildResult
        result = BuildResult(status="FAILED", error="토큰 " + GITHUB_SECRET)
        text = self._pipeline().format_result(
            result, repo="narcionv-dev/kkabi-remote-web", branch="bot/x", pr_number=12)
        self.assertIn("❌ TASK FAILED", text)
        self.assertNotIn("ghp_", text)
        self.assertNotIn(GITHUB_SECRET, text)


if __name__ == "__main__":
    unittest.main()

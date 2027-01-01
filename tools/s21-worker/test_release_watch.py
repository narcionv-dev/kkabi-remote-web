"""modules/release_watch.py 테스트 — 릴리스/태그 폴백 · 기준선/변경 알림 · 토큰 비노출 · SSRF · 설정."""

from __future__ import annotations

import json
import unittest
from pathlib import Path

import fakes
from modules.base import ModuleConfigError
from modules.release_watch import (
    ReleaseWatchModule, fetch_latest_release, load_module_config,
)

WORKER_DIR = Path(__file__).resolve().parent
TOKEN = "ghp_" + "T" * 36


def release_url(repo: str) -> str:
    return f"https://api.github.com/repos/{repo}/releases/latest"


def tags_url(repo: str) -> str:
    return f"https://api.github.com/repos/{repo}/tags?per_page=1"


def release_payload(tag: str, repo: str = "acme/app", **extra):
    payload = {
        "tag_name": tag,
        "name": tag,
        "html_url": f"https://github.com/{repo}/releases/tag/{tag}",
        "prerelease": False,
        "draft": False,
    }
    payload.update(extra)
    return payload


class GitHubWorld:
    def __init__(self):
        self.responses = {}

    def handler(self, method, url, headers, body, timeout):
        response = self.responses.get(url)
        if response is None:
            return fakes.json_response({"message": "Not Found"}, status=404)
        if isinstance(response, Exception):
            raise response
        if callable(response):
            return response(method, url, headers)
        return response


class ReleaseWatchModuleTests(unittest.TestCase):
    def setUp(self):
        self.now = 1_800_000_000.0
        self.world = GitHubWorld()
        self.transport = fakes.FakeTransport(self.world.handler)
        self.logs = []
        self.module = ReleaseWatchModule(
            {"GITHUB_TOKEN": TOKEN}, transport=self.transport,
            now_fn=lambda: self.now, log=self.logs.append, resolver=fakes.public_resolver,
        )
        self.cfg = {"enabled": True, "repos": ["acme/app"]}

    def test_metadata(self):
        meta = self.module.metadata
        self.assertEqual(meta.name, "release_watch")
        self.assertFalse(meta.enabled_by_default)
        self.assertEqual(meta.default_interval_seconds, 3600)

    def test_disabled_and_empty_config_no_requests(self):
        alerts, state = self.module.check({}, {"keep": 1})
        self.assertEqual(alerts, [])
        self.assertEqual(state, {"keep": 1})
        alerts, state = self.module.check({"enabled": False, "repos": ["bad"]}, {})
        self.assertEqual(alerts, [])
        alerts, state = self.module.check({"enabled": True, "repos": []}, {})
        self.assertEqual(alerts, [])
        self.assertEqual(self.transport.requests, [])

    def test_baseline_silent_then_new_release_alerts_once(self):
        self.world.responses[release_url("acme/app")] = fakes.json_response(
            release_payload("v1.2.0")
        )
        alerts, state = self.module.check(self.cfg, {})
        self.assertEqual(alerts, [])
        self.assertEqual(state["seen_versions"]["acme/app"]["version"], "v1.2.0")
        self.assertEqual(state["seen_versions"]["acme/app"]["source"], "release")
        request = self.transport.requests[0]
        self.assertEqual(request["method"], "GET")
        self.assertEqual(request["url"], release_url("acme/app"))
        self.assertEqual(request["headers"]["Authorization"], f"Bearer {TOKEN}")

        # 같은 버전이면 반복해도 조용하다.
        alerts, state = self.module.check(self.cfg, state)
        self.assertEqual(alerts, [])

        self.world.responses[release_url("acme/app")] = fakes.json_response(
            release_payload("v1.3.0")
        )
        alerts, state = self.module.check(self.cfg, state)
        self.assertEqual(len(alerts), 1)
        alert = alerts[0]
        self.assertEqual(alert.module, "release_watch")
        self.assertIn("[🚀 새 릴리스] acme/app — v1.3.0", alert.text)
        self.assertIn("https://github.com/acme/app/releases/tag/v1.3.0", alert.text)
        self.assertIn("prev=v1.2.0", alert.text)
        self.assertEqual(alert.text.count("\n"), 1)
        self.assertEqual(alert.key, "release_watch:acme/app:v1.3.0")
        self.assertEqual(state["seen_versions"]["acme/app"]["version"], "v1.3.0")
        self.assertNotIn(TOKEN, json.dumps(state, ensure_ascii=False))
        self.assertNotIn(TOKEN, "\n".join(a.text for a in alerts))
        self.assertNotIn(TOKEN, "\n".join(self.logs))

        alerts, state = self.module.check(self.cfg, state)
        self.assertEqual(alerts, [])

    def test_notify_on_initial_true_alerts_baseline(self):
        self.world.responses[release_url("acme/app")] = fakes.json_response(
            release_payload("v1.0.0")
        )
        cfg = dict(self.cfg, notify_on_initial=True)
        alerts, state = self.module.check(cfg, {})
        self.assertEqual(len(alerts), 1)
        self.assertIn("[🚀 릴리스] acme/app — v1.0.0 (기준선)", alerts[0].text)
        self.assertTrue(alerts[0].meta["baseline"])

    def test_tags_fallback_when_no_release(self):
        self.world.responses[tags_url("acme/app")] = fakes.json_response([{"name": "v2.0.0"}])
        cfg = dict(self.cfg, notify_on_initial=True)
        alerts, state = self.module.check(cfg, {})
        self.assertEqual(len(alerts), 1)
        self.assertIn("v2.0.0", alerts[0].text)
        self.assertEqual(state["seen_versions"]["acme/app"]["source"], "tags")
        self.assertEqual(state["seen_versions"]["acme/app"]["url"],
                         "https://github.com/acme/app/releases/tag/v2.0.0")
        urls = [r["url"] for r in self.transport.requests]
        self.assertEqual(urls, [release_url("acme/app"), tags_url("acme/app")])

    def test_tags_fallback_disabled_records_error(self):
        cfg = dict(self.cfg, use_tags_fallback=False)
        alerts, state = self.module.check(cfg, {})
        self.assertEqual(alerts, [])
        self.assertEqual(state["targets"]["acme/app"]["last_error"], "no_release")
        self.assertEqual(len(self.transport.requests), 1)
        self.assertEqual(state["seen_versions"], {})

    def test_prerelease_and_draft_handling(self):
        self.world.responses[release_url("acme/app")] = fakes.json_response(
            release_payload("v3.0.0-rc1", prerelease=True)
        )
        self.world.responses[tags_url("acme/app")] = fakes.json_response([{"name": "v2.9.0"}])
        alerts, state = self.module.check(self.cfg, {})
        self.assertEqual(alerts, [])
        self.assertEqual(state["seen_versions"]["acme/app"]["version"], "v2.9.0")
        self.assertEqual(state["seen_versions"]["acme/app"]["source"], "tags")

        # include_prerelease=True 면 프리릴리스를 그대로 쓴다.
        module = ReleaseWatchModule({}, transport=fakes.FakeTransport(self.world.handler),
                                    now_fn=lambda: self.now, log=lambda m: None,
                                    resolver=fakes.public_resolver)
        alerts, state = module.check(dict(self.cfg, include_prerelease=True), {})
        self.assertEqual(alerts, [])
        self.assertEqual(state["seen_versions"]["acme/app"]["version"], "v3.0.0-rc1")
        self.assertEqual(state["seen_versions"]["acme/app"]["source"], "release")

        # draft 는 폴백
        self.world.responses[release_url("acme/app")] = fakes.json_response(
            release_payload("v4.0.0", draft=True)
        )
        alerts, state = module.check(self.cfg, {})
        self.assertEqual(state["seen_versions"]["acme/app"]["version"], "v2.9.0")

    def test_errors_are_fail_safe_across_repos(self):
        cfg = {"enabled": True, "repos": ["acme/bad", "acme/good"]}
        self.world.responses[release_url("acme/bad")] = fakes.json_response("boom", status=500)
        self.world.responses[release_url("acme/good")] = fakes.json_response(
            release_payload("v1.0.0", repo="acme/good")
        )
        alerts, state = self.module.check(cfg, {})
        self.assertEqual(alerts, [])
        self.assertEqual(state["targets"]["acme/bad"]["last_error"], "http_500")
        self.assertEqual(state["seen_versions"]["acme/good"]["version"], "v1.0.0")

        self.world.responses[release_url("acme/good")] = fakes.json_response(
            release_payload("v1.1.0", repo="acme/good")
        )
        alerts, state = self.module.check(cfg, state)
        self.assertEqual(len(alerts), 1)
        self.assertIn("acme/good", alerts[0].text)
        self.assertIn("v1.1.0", alerts[0].text)
        self.assertEqual(state["seen_versions"]["acme/bad"] if "acme/bad" in state["seen_versions"] else None, None)
        self.assertEqual(state["targets"]["acme/bad"]["last_error"], "http_500")

        # 타임아웃도 다음 저장소에 영향 없음
        self.world.responses[release_url("acme/bad")] = TimeoutError("simulated")
        alerts, state = self.module.check(cfg, state)
        self.assertEqual(alerts, [])
        self.assertTrue(state["targets"]["acme/bad"]["last_error"].startswith("network_error:"))
        self.assertEqual(state["seen_versions"]["acme/good"]["version"], "v1.1.0")

    def test_bad_json_and_rate_limit(self):
        self.world.responses[release_url("acme/app")] = fakes.json_response("not-json", status=200)
        alerts, state = self.module.check(self.cfg, {})
        self.assertEqual(alerts, [])
        self.assertEqual(state["targets"]["acme/app"]["last_error"], "bad_json")

        self.world.responses[release_url("acme/app")] = fakes.json_response(["list"], status=200)
        alerts, state = self.module.check(self.cfg, {})
        self.assertEqual(state["targets"]["acme/app"]["last_error"], "bad_json")

        self.world.responses[release_url("acme/app")] = fakes.json_response({"message": "rate"}, status=403)
        alerts, state = self.module.check(self.cfg, {})
        self.assertEqual(state["targets"]["acme/app"]["last_error"], "http_403")

    def test_ssrf_private_resolution_blocked_before_request(self):
        for resolver in (fakes.private_resolver, fakes.empty_resolver):
            with self.subTest(resolver=resolver.__name__):
                transport = fakes.FakeTransport(lambda *a: self.fail("network must not be called"))
                module = ReleaseWatchModule({}, transport=transport, now_fn=lambda: self.now,
                                            log=lambda m: None, resolver=resolver)
                alerts, state = module.check(self.cfg, {})
                self.assertEqual(alerts, [])
                self.assertEqual(state["targets"]["acme/app"]["last_error"], "ssrf_blocked")
                self.assertEqual(transport.requests, [])

    def test_token_never_leaks_from_error_body_or_exception(self):
        self.world.responses[release_url("acme/app")] = fakes.json_response(
            f"server error token={TOKEN}", status=502
        )
        alerts, state = self.module.check(self.cfg, {})
        self.assertEqual(alerts, [])
        self.assertEqual(state["targets"]["acme/app"]["last_error"], "http_502")
        self.assertNotIn(TOKEN, json.dumps(state, ensure_ascii=False))
        self.assertNotIn(TOKEN, "\n".join(self.logs))

        self.world.responses[release_url("acme/app")] = RuntimeError(f"bad {TOKEN}")
        alerts, state = self.module.check(self.cfg, state)
        self.assertNotIn(TOKEN, json.dumps(state, ensure_ascii=False))
        self.assertNotIn(TOKEN, "\n".join(self.logs))

    def test_no_token_env_means_no_authorization_header(self):
        module = ReleaseWatchModule({}, transport=self.transport, now_fn=lambda: self.now,
                                    log=lambda m: None, resolver=fakes.public_resolver)
        self.world.responses[release_url("acme/app")] = fakes.json_response(
            release_payload("v1.0.0")
        )
        module.check(self.cfg, {})
        self.assertNotIn("Authorization", self.transport.requests[0]["headers"])

    def test_seen_versions_pruned_for_removed_repos(self):
        cfg = {"enabled": True, "repos": ["acme/a", "acme/b"]}
        self.world.responses[release_url("acme/a")] = fakes.json_response(
            release_payload("v1.0.0", repo="acme/a"))
        self.world.responses[release_url("acme/b")] = fakes.json_response(
            release_payload("v2.0.0", repo="acme/b"))
        alerts, state = self.module.check(cfg, {})
        self.assertEqual(set(state["seen_versions"]), {"acme/a", "acme/b"})
        alerts, state = self.module.check({"enabled": True, "repos": ["acme/a"]}, state)
        self.assertEqual(set(state["seen_versions"]), {"acme/a"})

    def test_injected_fetcher_direct_and_module(self):
        calls = []

        def fetcher(url, *, headers=None):
            calls.append((url, headers))
            return fakes.json_response(release_payload("v9.9.9"))

        info = fetch_latest_release("acme/app", fetcher=fetcher)
        self.assertTrue(info["ok"])
        self.assertEqual(info["version"], "v9.9.9")
        self.assertEqual(info["source"], "release")
        self.assertEqual(calls[0][0], release_url("acme/app"))

        module = ReleaseWatchModule({}, fetcher=fetcher, now_fn=lambda: self.now,
                                    log=lambda m: None, resolver=fakes.public_resolver)
        alerts, state = module.check({"enabled": True, "repos": ["acme/app"],
                                      "notify_on_initial": True}, {})
        self.assertEqual(len(alerts), 1)

    def test_fetch_latest_release_error_codes(self):
        def not_found(url, *, headers=None):
            return fakes.json_response("{}", status=404)

        info = fetch_latest_release("acme/app", fetcher=not_found, use_tags_fallback=False)
        self.assertEqual(info, {"ok": False, "error": "no_release"})

        def bad_tags(url, *, headers=None):
            if url.endswith("/releases/latest"):
                return fakes.json_response("{}", status=404)
            return fakes.json_response("{}", status=500)

        info = fetch_latest_release("acme/app", fetcher=bad_tags)
        self.assertEqual(info, {"ok": False, "error": "http_500"})

        def empty_tags(url, *, headers=None):
            if url.endswith("/releases/latest"):
                return fakes.json_response("{}", status=404)
            return fakes.json_response([], status=200)

        info = fetch_latest_release("acme/app", fetcher=empty_tags)
        self.assertEqual(info, {"ok": False, "error": "no_release"})

    def test_config_validation(self):
        loaded = load_module_config({"enabled": True, "repos": ["acme/app", "acme/app", "a/b_c.d"]})
        self.assertEqual(loaded["repos"], ["acme/app", "a/b_c.d"])
        bad_configs = [
            {"enabled": True, "repos": ["acme"]},
            {"enabled": True, "repos": ["a/b/c"]},
            {"enabled": True, "repos": ["../evil"]},
            {"enabled": True, "repos": [""]},
            {"enabled": True, "repos": "acme/app"},
            {"enabled": True, "interval_seconds": 1},
            {"enabled": True, "include_prerelease": "no"},
            {"enabled": True, "use_tags_fallback": 1},
            {"enabled": True, "timeout_seconds": 0},
        ]
        for cfg in bad_configs:
            with self.subTest(cfg=cfg):
                with self.assertRaises(ModuleConfigError):
                    self.module.check(cfg, {})

    def test_config_example_block_is_disabled(self):
        example = json.loads((WORKER_DIR / "config.example.json").read_text(encoding="utf-8"))
        block = example["modules"]["release_watch"]
        self.assertIs(block["enabled"], False)
        loaded = load_module_config(block)
        self.assertFalse(loaded["notify_on_initial"])
        self.assertTrue(loaded["use_tags_fallback"])
        self.assertTrue(loaded["repos"])


if __name__ == "__main__":
    unittest.main()

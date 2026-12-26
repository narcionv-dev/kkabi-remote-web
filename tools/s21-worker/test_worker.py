"""worker.py 테스트 — 모듈 스케줄 · 제어판 명령 · 일시정지 · 알림 발송 · 텔레그램 폴링 · 상태 저장."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from urllib import parse as urlparse

import fakes
import worker as worker_mod
from modules.base import Alert, BaseModule, ModuleMetadata
from worker import (
    EXIT_CONFIG, EXIT_OK, EXIT_RESTART_REQUIRED, Worker, load_worker_config, main,
)

TELEGRAM_TOKEN = "123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi"


class DummyModule(BaseModule):
    metadata = ModuleMetadata(name="dummy", title="더미", default_interval_seconds=60,
                              enabled_by_default=True)

    def __init__(self, env=None, **kw):
        super().__init__(env, **kw)
        self.checks = 0
        self.alert_batches = []
        self.sent_batches = []
        self.digest_messages = ["📋 더미 요약"]

    def check(self, config, state):
        self.checks += 1
        state = self.copy_state(state)
        state["count"] = state.get("count", 0) + 1
        alerts = list(self.alert_batches.pop(0)) if self.alert_batches else []
        return alerts, state

    def on_alerts_sent(self, state, alerts):
        self.sent_batches.append([a.key for a in alerts])

    def digest(self, config):
        return list(self.digest_messages)


class WorkerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.now = 1_800_000_000.0
        self.logs = []
        self.emitted_transport_requests = []

        def handler(method, url, headers, body, timeout):
            self.emitted_transport_requests.append({"method": method, "url": url, "body": body})
            if url.startswith("https://narcion-spec.github.io/"):
                return fakes.json_response("ok", status=200)
            return fakes.json_response({"ok": True, "result": []})

        self.transport = fakes.FakeTransport(handler)
        self.dummy = DummyModule({}, transport=self.transport, now_fn=lambda: self.now,
                                 log=self.logs.append)
        self.config = {
            "poll_slice_seconds": 1,
            "modules": {"dummy": {"enabled": True, "interval_seconds": 60}},
            "security": {"allow_hosts": ["narcion-spec.github.io"]},
            "commands": {"enabled": True, "commands_file": "commands.json"},
            "telegram_commands": {"enabled": True},
            "auto_update": {"enabled": False},
        }
        self.env = {}
        self.worker = self.build()

    def tearDown(self):
        self.tmp.cleanup()

    def build(self, env=None, config=None):
        return Worker(config or self.config, env if env is not None else self.env, self.base,
                      modules={"dummy": self.dummy}, transport=self.transport,
                      now_fn=lambda: self.now, sleep_fn=lambda s: None,
                      resolver=fakes.public_resolver, log=self.logs.append)

    def write_commands(self, commands):
        (self.base / "commands.json").write_text(
            json.dumps({"commands": commands}, ensure_ascii=False), encoding="utf-8")

    # ------------------------------------------------------------------ 스케줄

    def test_first_run_then_interval(self):
        summary = self.worker.run_once(poll_telegram=False)
        self.assertEqual(self.dummy.checks, 1)
        self.assertIn("dummy", summary["modules"])
        self.worker.run_once(poll_telegram=False)
        self.assertEqual(self.dummy.checks, 1)  # 60초 안이라 건너뜀
        self.now += 61
        self.worker.run_once(poll_telegram=False)
        self.assertEqual(self.dummy.checks, 2)
        self.assertEqual(self.worker.state["modules"]["dummy"]["count"], 2)

    def test_disabled_module_not_run(self):
        cfg = dict(self.config, modules={"dummy": {"enabled": False}})
        w = self.build(config=cfg)
        w.run_once(poll_telegram=False)
        self.assertEqual(self.dummy.checks, 0)
        self.assertEqual(w.enabled_module_names(), [])

    def test_alerts_logged_and_marked_sent_without_telegram(self):
        self.dummy.alert_batches.append([Alert("k1", "알림 본문", "dummy")])
        self.worker.run_once(poll_telegram=False)
        self.assertIn("알림 본문", self.worker.emitted[0])
        self.assertEqual(self.dummy.sent_batches, [["k1"]])
        self.assertEqual(self.worker.state["modules"]["dummy"]["count"], 1)

    def test_dry_run_does_not_mark_sent_or_send(self):
        w = Worker(self.config, self.env, self.base, modules={"dummy": self.dummy},
                   transport=self.transport, now_fn=lambda: self.now, dry_run=True,
                   resolver=fakes.public_resolver, log=self.logs.append)
        self.dummy.alert_batches.append([Alert("k1", "미리보기 알림", "dummy")])
        w.run_once(poll_telegram=False)
        self.assertEqual(self.dummy.sent_batches, [])
        self.assertTrue(any("DRY-RUN" in line for line in self.logs))
        self.assertEqual(self.emitted_transport_requests, [])

    # ------------------------------------------------------------------ 일시정지

    def test_pause_and_resume_commands(self):
        self.write_commands([{"id": "p1", "command": "pause", "args": {"minutes": 10}}])
        self.worker.run_once(poll_telegram=False)
        self.assertTrue(self.worker.state["control"]["paused"])
        self.assertEqual(self.dummy.checks, 0)
        self.write_commands([{"id": "r1", "command": "resume", "args": {}}])
        self.now += 10
        self.worker.run_once(poll_telegram=False)
        self.assertFalse(self.worker.state["control"]["paused"])
        self.assertEqual(self.dummy.checks, 1)

    def test_pause_expires_automatically(self):
        self.write_commands([{"id": "p1", "command": "pause", "args": {"minutes": 5}}])
        self.worker.run_once(poll_telegram=False)
        self.assertEqual(self.dummy.checks, 0)
        self.now += 301
        self.worker.run_once(poll_telegram=False)
        self.assertFalse(self.worker.state["control"]["paused"])
        self.assertEqual(self.dummy.checks, 1)

    # ------------------------------------------------------------------ 제어판 명령

    def test_commands_idempotent_across_runs(self):
        self.write_commands([{"id": "c1", "command": "digest", "args": {"module": "dummy"}}])
        r1 = self.worker.run_once(poll_telegram=False)
        self.assertEqual(r1["commands"], ["ok"])
        self.assertTrue(any("더미 요약" in e for e in self.worker.emitted))
        r2 = self.worker.run_once(poll_telegram=False)
        self.assertEqual(r2["commands"], ["duplicate"])
        self.assertEqual(sum("더미 요약" in e for e in self.worker.emitted), 1)

    def test_set_interval_command(self):
        self.write_commands([{"id": "s1", "command": "set_interval",
                              "args": {"module": "dummy", "seconds": 300}}])
        self.worker.run_once(poll_telegram=False)
        self.assertEqual(self.worker.state["interval_overrides"]["dummy"], 300)
        self.assertEqual(self.worker.interval_for("dummy"), 300)
        self.now += 61
        self.worker.run_once(poll_telegram=False)
        self.assertEqual(self.dummy.checks, 1)  # 61초로는 아직
        self.now += 240
        self.worker.run_once(poll_telegram=False)
        self.assertEqual(self.dummy.checks, 2)

    def test_run_module_command(self):
        self.write_commands([{"id": "rm1", "command": "run_module", "args": {"module": "dummy"}}])
        self.worker.run_once(poll_telegram=False)
        self.assertEqual(self.dummy.checks, 1)

    def test_unknown_command_rejected(self):
        self.write_commands([{"id": "bad1", "command": "shell", "args": {"cmd": "id"}}])
        self.worker.run_once(poll_telegram=False)
        self.assertTrue(any("rejected" in e for e in self.worker.emitted))
        # unknown command 는 어떤 모듈 실행도 추가로 유발하지 않는다 (정상 due 스케줄 1회만)
        self.assertEqual(self.dummy.checks, 1)

    def test_check_url_command_ok_and_ssrf_blocked(self):
        self.write_commands([
            {"id": "u1", "command": "check_url",
             "args": {"url": "https://narcion-spec.github.io/option-pro/"}},
            {"id": "u2", "command": "check_url", "args": {"url": "https://127.0.0.1/admin"}},
        ])
        self.worker.run_once(poll_telegram=False)
        replies = [e for e in self.worker.emitted if "HTTP" in e or "차단" in e]
        self.assertTrue(any("200" in r for r in replies), replies)
        self.assertTrue(any("차단" in r for r in replies), replies)
        # SSRF URL 은 네트워크로 나가지 않는다
        urls = [r["url"] for r in self.emitted_transport_requests]
        self.assertFalse(any("127.0.0.1" in u for u in urls))

    def test_self_update_command_disabled(self):
        self.write_commands([{"id": "su1", "command": "self_update", "args": {}}])
        self.worker.run_once(poll_telegram=False)
        self.assertTrue(any("disabled" in e for e in self.worker.emitted))

    def test_self_update_applied_sets_restart_required(self):
        import auto_update
        result = auto_update.UpdateResult("updated", "updated 2.0.0 -> 2.1.0", "2.0.0", "2.1.0",
                                          applied=True, changed_files=["worker.py"])
        self.write_commands([{"id": "su2", "command": "self_update", "args": {}}])
        with mock.patch.object(auto_update, "run_update_check", return_value=result) as patched:
            self.worker.run_once(poll_telegram=False)
        patched.assert_called_once()
        self.assertTrue(self.worker.restart_required)

    def test_corrupt_commands_file_does_not_crash(self):
        (self.base / "commands.json").write_text("{broken", encoding="utf-8")
        self.worker.run_once(poll_telegram=False)
        self.assertEqual(self.dummy.checks, 1)

    # ------------------------------------------------------------------ 자동 업데이트 스케줄

    def test_auto_update_disabled_never_calls(self):
        with mock.patch("auto_update.run_update_check") as patched:
            self.worker.run_once(poll_telegram=False)
        patched.assert_not_called()

    def test_auto_update_respects_interval(self):
        import auto_update
        cfg = json.loads(json.dumps(self.config))
        cfg["auto_update"] = {"enabled": True, "manifest_url": "https://raw.githubusercontent.com/x/y/v1/m.json",
                              "allow_hosts": ["raw.githubusercontent.com"], "check_interval_seconds": 300}
        w = self.build(config=cfg)
        result = auto_update.UpdateResult("up_to_date", "same", "2.0.0", "2.0.0")
        with mock.patch.object(auto_update, "run_update_check", return_value=result) as patched:
            w.maybe_run_auto_update(self.now)
            w.maybe_run_auto_update(self.now + 100)
            self.assertEqual(patched.call_count, 1)
            w.maybe_run_auto_update(self.now + 301)
            self.assertEqual(patched.call_count, 2)

    # ------------------------------------------------------------------ 텔레그램 2-way

    def test_telegram_polling_authorized_and_unauthorized(self):
        def handler(method, url, headers, body, timeout):
            self.emitted_transport_requests.append({"url": url, "body": body})
            if "/getUpdates" in url:
                return fakes.json_response({"ok": True, "result": [
                    {"update_id": 1, "message": {"chat": {"id": 999}, "text": "/pause"}},
                    {"update_id": 2, "message": {"chat": {"id": 555}, "text": "/status"}},
                ]})
            return fakes.json_response({"ok": True, "result": []})
        transport = fakes.FakeTransport(handler)
        env = {"TELEGRAM_BOT_TOKEN": "123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi",
               "TELEGRAM_CHAT_ID": "555"}
        w = Worker(self.config, env, self.base, modules={"dummy": self.dummy},
                   transport=transport, now_fn=lambda: self.now,
                   resolver=fakes.public_resolver, log=self.logs.append)
        w.run_once(poll_telegram=True)
        sends = [r["body"] for r in self.emitted_transport_requests if "/sendMessage" in r["url"]]
        self.assertEqual(len(sends), 1)
        self.assertIn("s21-worker v", sends[0]["text"])
        # 비인가 /pause 는 무시되어 일시정지되지 않는다
        self.assertFalse(w.state["control"]["paused"])

    def test_telegram_poll_timeout_configured_and_clamped(self):
        polls = []

        def handler(method, url, headers, body, timeout):
            if "/getUpdates" in url:
                polls.append((body, timeout))
            return fakes.json_response({"ok": True, "result": []})

        env = {"TELEGRAM_BOT_TOKEN": TELEGRAM_TOKEN, "TELEGRAM_CHAT_ID": "555"}
        cases = ((30, 30), (999, 50), (-5, 0), ("bad", 25), (None, 25))
        for configured, expected in cases:
            with self.subTest(configured=configured):
                cfg = dict(self.config, telegram_commands={
                    "enabled": True, "poll_timeout_seconds": configured})
                w = Worker(cfg, env, self.base, modules={"dummy": self.dummy},
                           transport=fakes.FakeTransport(handler), now_fn=lambda: self.now,
                           resolver=fakes.public_resolver, log=self.logs.append)
                self.assertEqual(w.telegram_poll_timeout(), expected)
                w.run_once(poll_telegram=True)
                self.assertEqual(polls[-1][0]["timeout"], expected)
                self.assertEqual(polls[-1][1], max(25.0, expected + 5.0))

    def test_default_config_poll_timeout_enables_long_polling(self):
        self.assertEqual(worker_mod.DEFAULT_CONFIG["telegram_commands"]["poll_timeout_seconds"], 25)

    # ------------------------------------------------------------------ 선택 AI 브리지 경로

    def test_ai_bridge_helpers_disabled_by_default(self):
        self.assertFalse(self.worker.llm_enabled())
        self.assertFalse(self.worker.handoff_enabled())
        ok, message = self.worker.ask_llm("질문")
        self.assertFalse(ok)
        self.assertIn("비활성", message)
        ok2, message2 = self.worker.post_handoff("내용")
        self.assertFalse(ok2)
        self.assertIn("비활성", message2)
        self.assertEqual(self.emitted_transport_requests, [])

    def test_telegram_ask_and_handoff_disabled_by_default_no_network(self):
        reqs = []

        def handler(method, url, headers, body, timeout):
            reqs.append({"method": method, "url": url, "body": body})
            if "/getUpdates" in url:
                return fakes.json_response({"ok": True, "result": [
                    {"update_id": 100, "message": {"chat": {"id": 555}, "text": "/ask hello"}},
                    {"update_id": 101, "message": {"chat": {"id": 555}, "text": "/handoff hello"}},
                ]})
            return fakes.json_response({"ok": True, "result": []})

        env = {"TELEGRAM_BOT_TOKEN": TELEGRAM_TOKEN, "TELEGRAM_CHAT_ID": "555"}
        w = Worker(self.config, env, self.base, modules={"dummy": self.dummy},
                   transport=fakes.FakeTransport(handler), now_fn=lambda: self.now,
                   resolver=fakes.public_resolver, log=self.logs.append)
        w.run_once(poll_telegram=True)
        sends = [r["body"]["text"] for r in reqs if "/sendMessage" in r["url"]]
        self.assertEqual(len(sends), 2)
        self.assertTrue(all("비활성" in s for s in sends), sends)
        urls = [r["url"] for r in reqs]
        self.assertFalse(any(("api.openai.com" in u or "api.github.com" in u
                              or "api.notion.com" in u) for u in urls))

    def test_llm_call_path_enabled_via_telegram_and_command(self):
        reqs = []

        def handler(method, url, headers, body, timeout):
            reqs.append({"method": method, "url": url, "headers": headers, "body": body})
            if url.endswith("/chat/completions"):
                prompt = body["messages"][-1]["content"]
                return fakes.json_response({"choices": [{"message": {"content": f"답:{prompt}"}}]})
            if "/getUpdates" in url:
                return fakes.json_response({"ok": True, "result": [
                    {"update_id": 200,
                     "message": {"chat": {"id": 555}, "text": "/ask 질문A"}}]})
            return fakes.json_response({"ok": True, "result": []})

        env = {"TELEGRAM_BOT_TOKEN": TELEGRAM_TOKEN, "TELEGRAM_CHAT_ID": "555",
               "LLM_API_KEY": "sk-testsecretkey0123456789abcdef"}
        w = Worker(self.config, env, self.base, modules={"dummy": self.dummy},
                   transport=fakes.FakeTransport(handler), now_fn=lambda: self.now,
                   resolver=fakes.public_resolver, log=self.logs.append)
        self.assertTrue(w.llm_enabled())
        w.run_once(poll_telegram=True)
        sends = [r["body"]["text"] for r in reqs if "/sendMessage" in r["url"]]
        self.assertEqual(sends, ["답:질문A"])
        llm_calls = [r for r in reqs if r["url"].endswith("/chat/completions")]
        self.assertEqual(len(llm_calls), 1)
        self.assertEqual(llm_calls[0]["url"], "https://api.openai.com/v1/chat/completions")
        self.assertIn("Bearer sk-testsecretkey", llm_calls[0]["headers"]["Authorization"])
        # 제어판 commands.json 경로
        self.write_commands([{"id": "ai1", "command": "ask_llm", "args": {"prompt": "질문B"}}])
        w.run_once(poll_telegram=False)
        self.assertTrue(any("답:질문B" in e for e in w.emitted))
        self.assertEqual(len([r for r in reqs if r["url"].endswith("/chat/completions")]), 2)

    def test_handoff_call_path_enabled_via_telegram_and_command(self):
        reqs = []
        issue_url = "https://api.github.com/repos/narcionv-dev/kkabi-remote-web/issues/42/comments"

        def handler(method, url, headers, body, timeout):
            reqs.append({"method": method, "url": url, "headers": headers, "body": body})
            if url == issue_url:
                return fakes.json_response({"id": 1}, status=201)
            if "/getUpdates" in url:
                return fakes.json_response({"ok": True, "result": [
                    {"update_id": 300,
                     "message": {"chat": {"id": 555}, "text": "/handoff 텔레그램지시"}}]})
            return fakes.json_response({"ok": True, "result": []})

        env = {"TELEGRAM_BOT_TOKEN": TELEGRAM_TOKEN, "TELEGRAM_CHAT_ID": "555",
               "HANDOFF_ENABLED": "true", "GITHUB_TOKEN": "ghp_githubtoken0123456789abcdef"}
        cfg = dict(self.config)
        cfg["handoff"] = {"enabled": True, "github_repo": "narcionv-dev/kkabi-remote-web",
                          "github_issue_number": 42, "cooldown_seconds": 0}
        w = Worker(cfg, env, self.base, modules={"dummy": self.dummy},
                   transport=fakes.FakeTransport(handler), now_fn=lambda: self.now,
                   resolver=fakes.public_resolver, log=self.logs.append)
        self.assertTrue(w.handoff_enabled())
        w.run_once(poll_telegram=True)
        comments = [r for r in reqs if r["url"] == issue_url]
        self.assertEqual(len(comments), 1)
        self.assertTrue(comments[0]["body"]["body"].startswith("[S21일꾼] "))
        self.assertIn("텔레그램지시", comments[0]["body"]["body"])
        self.assertEqual(w.state["handoff"]["last_post_at"], self.now)
        # 제어판 commands.json 경로 (idempotency key 포함)
        self.write_commands([{"id": "h1", "command": "handoff",
                              "args": {"text": "커맨드지시", "key": "key-1"}}])
        w.run_once(poll_telegram=False)
        comments = [r for r in reqs if r["url"] == issue_url]
        self.assertEqual(len(comments), 2)
        self.assertIn("커맨드지시", comments[1]["body"]["body"])
        self.assertIn("key-1", w.state["handoff"]["sent_keys"])

    # ------------------------------------------------------------------ 상태 저장 / 상태 텍스트

    def test_state_persisted_atomically_and_reloaded(self):
        self.worker.run_once(poll_telegram=False)
        state_path = self.base / "state.json"
        self.assertTrue(state_path.exists())
        data = json.loads(state_path.read_text(encoding="utf-8"))
        self.assertEqual(data["modules"]["dummy"]["count"], 1)
        leftovers = [p.name for p in self.base.iterdir() if ".tmp." in p.name]
        self.assertEqual(leftovers, [])
        w2 = self.build()
        self.assertEqual(w2.state["modules"]["dummy"]["count"], 1)

    def test_corrupt_state_quarantined(self):
        (self.base / "state.json").write_text("{corrupt", encoding="utf-8")
        w = self.build()
        self.assertTrue((self.base / "state.json.corrupt").exists())
        self.assertEqual(w.state["version"], 2)

    def test_status_text(self):
        text = self.worker.status_text()
        self.assertIn("s21-worker v", text)
        self.assertIn("dummy: 활성 · 60s", text)
        self.assertIn("자동 업데이트: 비활성", text)
        self.assertIn("AI 브리지(LLM): 비활성", text)
        self.assertIn("AI 핸드오프([S21일꾼]): 비활성", text)

    def test_run_forever_stops_and_restart_code(self):
        calls = {"n": 0}
        w = self.build()
        w.restart_required = True

        def fake_once(**_kw):
            calls["n"] += 1
            return {}
        w.run_once = fake_once
        self.assertEqual(w.run_forever(max_iterations=3), EXIT_RESTART_REQUIRED)
        self.assertEqual(calls["n"], 1)
        w.restart_required = False
        self.assertEqual(w.run_forever(max_iterations=3), EXIT_OK)
        self.assertEqual(calls["n"], 4)

    # ------------------------------------------------------------------ 기본 레지스트리 / CLI

    def test_default_registry_and_enable_rules(self):
        cfg = json.loads(json.dumps(self.config))
        cfg["modules"] = {
            "github_watcher": {"enabled": True, "repos": []},
            "ddalkak_watcher": {"enabled": True},
            "notion_watcher": {"enabled": False, "page_ids": []},
            "site_health": {"enabled": True, "targets": [
                {"name": "option-pro", "url": "https://narcion-spec.github.io/option-pro/"}],
                "allow_hosts": ["narcion-spec.github.io"]},
        }
        env = {"GITHUB_TOKEN": "ghp_x", "NOTION_TOKEN": ""}
        w = Worker(cfg, env, self.base, transport=self.transport, now_fn=lambda: self.now,
                   resolver=fakes.public_resolver, log=self.logs.append)
        names = w.enabled_module_names()
        self.assertIn("github_watcher", names)
        self.assertIn("ddalkak_watcher", names)
        self.assertIn("site_health", names)
        self.assertNotIn("notion_watcher", names)
        w2 = Worker(cfg, {}, self.base, transport=self.transport, now_fn=lambda: self.now,
                    resolver=fakes.public_resolver, log=self.logs.append)
        self.assertNotIn("github_watcher", w2.enabled_module_names())

    def test_cli_version_and_config_error(self):
        from unittest import mock
        import worker as worker_mod
        self.assertEqual(main(["--version"]), EXIT_OK)
        with mock.patch.object(worker_mod, "lock_path_for", return_value=self.base / "worker.lock"):
            self.assertEqual(main(["--config", str(self.base / "missing.json")]), EXIT_CONFIG)

    def test_load_worker_config_merges_defaults(self):
        path = self.base / "config.json"
        path.write_text(json.dumps({"modules": {"ddalkak_watcher": {"interval_seconds": 600}}}),
                        encoding="utf-8")
        cfg = load_worker_config(path)
        self.assertEqual(cfg["auto_update"]["enabled"], False)
        self.assertIn("site_health", cfg["modules"])
        self.assertEqual(cfg["modules"]["ddalkak_watcher"]["interval_seconds"], 600)
        self.assertEqual(cfg["poll_slice_seconds"], 1)


if __name__ == "__main__":
    unittest.main()

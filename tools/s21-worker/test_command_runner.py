"""command_runner.py 테스트 — 화이트리스트 · 인자 검증 · idempotent 처리 기록."""

from __future__ import annotations

import unittest

from command_runner import (
    ALLOWED_COMMANDS, CommandRunner, CommandValidationError, validate_command,
)


class RunnerTests(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.now = 1_800_000_000.0
        self.handlers = {}
        for name in ALLOWED_COMMANDS:
            def make(n):
                def handler(args):
                    self.calls.append((n, args))
                    if n == "check_url" and "blocked" in args.get("url", ""):
                        return False, "blocked"
                    return True, f"{n} ok"
                return handler
            self.handlers[name] = make(name)
        self.runner = CommandRunner(self.handlers, now_fn=lambda: self.now, log=lambda m: None)

    def payload(self, *commands):
        return {"commands": list(commands)}

    def test_allowed_commands_exact_set(self):
        self.assertEqual(set(ALLOWED_COMMANDS), {
            "digest", "check_url", "pause", "resume", "set_interval", "self_update", "run_module",
            "ask_llm", "handoff"})

    def test_each_allowed_command_dispatches(self):
        payload = self.payload(
            {"id": "c1", "command": "digest", "args": {"module": "ddalkak_watcher"}},
            {"id": "c2", "command": "check_url", "args": {"url": "https://narcion-spec.github.io/"}},
            {"id": "c3", "command": "pause", "args": {"minutes": 10}},
            {"id": "c4", "command": "resume", "args": {}},
            {"id": "c5", "command": "set_interval", "args": {"module": "site_health", "seconds": 600}},
            {"id": "c6", "command": "self_update", "args": {"dry_run": True}},
            {"id": "c7", "command": "run_module", "args": {"module": "github_watcher"}},
            {"id": "c8", "command": "ask_llm", "args": {"prompt": "질문"}},
            {"id": "c9", "command": "handoff", "args": {"text": "메시지", "key": "k1"}},
        )
        results, state = self.runner.run_payload(payload, {})
        self.assertEqual([r.status for r in results], ["ok"] * 9)
        self.assertEqual([c[0] for c in self.calls],
                         ["digest", "check_url", "pause", "resume", "set_interval",
                          "self_update", "run_module", "ask_llm", "handoff"])
        self.assertEqual(self.calls[2][1], {"minutes": 10})
        self.assertEqual(self.calls[5][1], {"dry_run": True, "force": False})
        self.assertEqual(self.calls[7][1], {"prompt": "질문"})
        self.assertEqual(self.calls[8][1], {"text": "메시지", "key": "k1"})
        self.assertEqual(len(state["processed_commands"]), 9)

    def test_unknown_command_rejected_not_executed(self):
        payload = self.payload({"id": "x1", "command": "exec_shell",
                                "args": {"cmd": "rm -rf /"}})
        results, state = self.runner.run_payload(payload, {})
        self.assertEqual(results[0].status, "rejected")
        self.assertFalse(results[0].ok)
        self.assertIn("not in allowlist", results[0].message)
        self.assertEqual(self.calls, [])
        self.assertIn("x1", state["processed_commands"])

    def test_unknown_args_rejected(self):
        payload = self.payload({"id": "x2", "command": "resume", "args": {"force": True}})
        results, _ = self.runner.run_payload(payload, {})
        self.assertEqual(results[0].status, "rejected")
        self.assertEqual(self.calls, [])

    def test_argument_validation(self):
        bad_cases = [
            ("check_url", {"url": ""}),
            ("check_url", {"url": 123}),
            ("check_url", {"url": "https://a/" + "x" * 3000}),
            ("pause", {"minutes": 0}),
            ("pause", {"minutes": 5000}),
            ("set_interval", {"module": "github_watcher", "seconds": 5}),
            ("set_interval", {"module": "unknown_module", "seconds": 60}),
            ("set_interval", {"module": "github_watcher", "seconds": "60"}),
            ("run_module", {"module": "evil"}),
            ("run_module", {}),
            ("digest", {"module": "evil"}),
            ("self_update", {"dry_run": "yes"}),
            ("resume", "not-an-object"),
            ("ask_llm", {}),
            ("ask_llm", {"prompt": "   "}),
            ("ask_llm", {"prompt": 123}),
            ("ask_llm", {"prompt": "x" * 4001}),
            ("ask_llm", {"prompt": "ok", "extra": 1}),
            ("handoff", {}),
            ("handoff", {"text": "   "}),
            ("handoff", {"text": "x" * 1801}),
            ("handoff", {"text": "ok", "key": ""}),
            ("handoff", {"text": "ok", "key": 5}),
            ("handoff", {"text": "ok", "key": "k", "extra": 1}),
        ]
        for command, args in bad_cases:
            with self.subTest(command=command, args=args):
                with self.assertRaises(CommandValidationError):
                    validate_command(command, args, ("github_watcher", "ddalkak_watcher",
                                                     "notion_watcher", "site_health"))

    def test_duplicate_id_is_idempotent(self):
        payload = self.payload({"id": "dup-1", "command": "digest", "args": {}})
        results1, state = self.runner.run_payload(payload, {})
        self.assertEqual(results1[0].status, "ok")
        self.assertEqual(len(self.calls), 1)
        # 같은 ID 를 다시 넣으면(새 페이로드) 실행하지 않는다
        results2, state = self.runner.run_payload(
            self.payload({"id": "dup-1", "command": "digest", "args": {}},
                         {"id": "new-1", "command": "resume", "args": {}}), state)
        self.assertEqual([r.status for r in results2], ["duplicate", "ok"])
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(self.calls[-1][0], "resume")

    def test_handler_exception_isolated(self):
        def boom(_args):
            raise RuntimeError("boom")
        handlers = dict(self.handlers)
        handlers["resume"] = boom
        runner = CommandRunner(handlers, now_fn=lambda: self.now)
        results, state = runner.run_payload(self.payload(
            {"id": "a", "command": "resume", "args": {}},
            {"id": "b", "command": "digest", "args": {}},
        ), {})
        self.assertEqual([r.status for r in results], ["error", "ok"])
        self.assertIn("handler error", results[0].message)

    def test_invalid_command_ids_rejected(self):
        payload = self.payload({"id": "bad id with spaces", "command": "resume", "args": {}},
                               {"command": "resume", "args": {}})
        results, _ = self.runner.run_payload(payload, {})
        self.assertEqual([r.status for r in results], ["rejected", "rejected"])

    def test_processed_commands_pruned_after_ttl(self):
        _, state = self.runner.run_payload(self.payload(
            {"id": "old-1", "command": "resume", "args": {}}), {})
        self.now += 31 * 86400
        results, state = self.runner.run_payload(self.payload(
            {"id": "old-1", "command": "resume", "args": {}}), state)
        self.assertEqual(results[0].status, "ok")
        self.assertEqual(len(self.calls), 2)

    def test_max_commands_per_run(self):
        runner = CommandRunner(self.handlers, now_fn=lambda: self.now, max_commands_per_run=2)
        payload = self.payload(*[{"id": f"m{i}", "command": "resume", "args": {}} for i in range(5)])
        results, _ = runner.run_payload(payload, {})
        self.assertEqual(len(results), 2)

    def test_list_payload_supported(self):
        results, _ = self.runner.run_payload(
            [{"id": "l1", "command": "resume", "args": {}}], {})
        self.assertEqual(results[0].status, "ok")

    def test_requires_all_handlers(self):
        with self.assertRaises(ValueError):
            CommandRunner({"digest": lambda a: (True, "")})


if __name__ == "__main__":
    unittest.main()

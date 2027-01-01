"""modules/security_scan.py 테스트 — 시크릿/위험 패턴 탐지 · 원문 비노출 · diff · ignore/nosec · 경로 안전."""

from __future__ import annotations

import json
import shutil
import tempfile
import unittest
from pathlib import Path

from modules.base import ModuleConfigError
from modules.security_scan import (
    RULES, SecurityScanModule, finding_key, is_ignored_path, load_module_config,
    scan_diff, scan_paths, scan_text,
)

WORKER_DIR = Path(__file__).resolve().parent

# 테스트 파일 자체가 시크릿 정적 패턴을 포함하지 않도록 조립한다.
GH = "ghp_" + "A" * 36
PAT = "github_pat_" + "B" * 36
GOOGLE = "AIza" + "C" * 35
SK = "sk-" + "d" * 32
SLACK = "xoxb-" + "1234567890-" + "abcdefghij"
TG = "1234567890:" + "E" * 35
PRIV = "-----BEGIN " + "RSA PRIVATE KEY-----"


def sample_text() -> str:
    return "\n".join([
        'token = "' + GH + '"',
        'pat = "' + PAT + '"',
        'g = "' + GOOGLE + '"',
        'openai = "' + SK + '"',
        'slack = "' + SLACK + '"',
        'tg = "' + TG + '"',
        'key = "' + PRIV + '\\n..."',
        'value = ev' + 'al(user_input)',
        'ex' + 'ec(code)',
        'run(cmd, shel' + 'l=True)',
        'el.inner' + 'HTML = html',
    ])


class ScanTextTests(unittest.TestCase):
    def test_detects_all_rules_with_only_path_line_rule(self):
        findings = scan_text(sample_text(), "app.py")
        expected = [
            ("github_token", 1), ("github_pat", 2), ("google_api_key", 3),
            ("openai_key", 4), ("slack_bot_token", 5), ("telegram_bot_token", 6),
            ("private_key_header", 7), ("danger_eval", 8), ("danger_exec", 9),
            ("danger_shell_true", 10), ("danger_innerhtml", 11),
        ]
        self.assertEqual([(f["rule"], f["line"]) for f in findings], expected)
        self.assertEqual(set(findings[0].keys()),
                         {"path", "line", "rule", "kind", "severity"})
        for finding in findings:
            self.assertEqual(finding["path"], "app.py")
            self.assertTrue(finding["kind"] in ("secret", "danger"))
        self.assertEqual(findings[0]["severity"], "critical")
        self.assertEqual(findings[7]["severity"], "warning")

        dumped = json.dumps(findings, ensure_ascii=False)
        for secret in (GH, PAT, GOOGLE, SK, SLACK, TG, "RSA PRIVATE KEY"):
            self.assertNotIn(secret, dumped)
        self.assertNotIn("ev" + "al(", dumped)
        self.assertNotIn("ex" + "ec(", dumped)
        self.assertNotIn("shell" + "=True", dumped)
        self.assertNotIn("innerHTML", dumped)

    def test_nosec_skips_line_unless_disabled(self):
        text = 'key = "' + GH + '"\nother = "' + SK + '"  # nosec\n'
        self.assertEqual([f["rule"] for f in scan_text(text, "x.py")], ["github_token"])
        both = scan_text(text, "x.py", allow_nosec=False)
        self.assertEqual([f["rule"] for f in both], ["github_token", "openai_key"])

    def test_ignore_rules(self):
        text = 'x = "' + GH + '"\ny = ev' + 'al(z)'
        findings = scan_text(text, "x.py", ignore_rules=["github_token"])
        self.assertEqual([f["rule"] for f in findings], ["danger_eval"])

    def test_max_findings_and_clean_text(self):
        text = (GH + "\n") * 10
        findings = scan_text(text, "x.py", max_findings=3)
        self.assertEqual(len(findings), 3)
        self.assertEqual(scan_text("hello world\nprint('ok')\n", "x.py"), [])

    def test_rule_catalog_ids_unique(self):
        ids = [rule.id for rule in RULES]
        self.assertEqual(len(ids), len(set(ids)))
        for required in ("github_token", "github_pat", "google_api_key", "openai_key",
                         "slack_bot_token", "telegram_bot_token", "private_key_header",
                         "danger_eval", "danger_exec", "danger_shell_true", "danger_innerhtml"):
            self.assertIn(required, ids)


class ScanDiffTests(unittest.TestCase):
    def test_added_lines_only_with_new_line_numbers(self):
        diff = "\n".join([
            "diff --git a/app.py b/app.py",
            "--- a/app.py",
            "+++ b/app.py",
            "@@ -1,3 +1,4 @@",
            " context",
            "-old = '" + GH + "'",
            "+new = '" + GH + "'",
            "+print('ok')",
            " tail",
            "+++ b/test_x.py",
            "@@ -0,0 +1 @@",
            "+x = ev" + "al(y)",
        ])
        findings = scan_diff(diff)
        self.assertEqual(
            [(f["path"], f["line"], f["rule"]) for f in findings],
            [("app.py", 2, "github_token"), ("test_x.py", 1, "danger_eval")],
        )
        dumped = json.dumps(findings, ensure_ascii=False)
        self.assertNotIn(GH, dumped)

    def test_deleted_or_devnull_lines_ignored(self):
        diff = "\n".join([
            "--- a/app.py",
            "+++ /dev/null",
            "@@ -1 +0,0 @@",
            "+" + GH,
        ])
        self.assertEqual(scan_diff(diff), [])


class ScanPathsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="s21_scan_")
        self.root = Path(self.tmp)
        (self.root / "sub").mkdir()
        (self.root / "app.py").write_text(
            "ok = 1\nkey = \"" + GH + "\"\n", encoding="utf-8"
        )
        (self.root / "sub" / "danger.py").write_text(
            "ex" + "ec(cmd)\n", encoding="utf-8"
        )
        (self.root / "test_app.py").write_text(
            'key = "' + PAT + '"\n', encoding="utf-8"
        )
        (self.root / "bin.dat").write_bytes(b"\x00\x01" + GH.encode())
        git_dir = self.root / ".git"
        git_dir.mkdir()
        (git_dir / "config.py").write_text('k = "' + GH + '"\n', encoding="utf-8")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_scan_directory_with_ignore_and_skips(self):
        report = scan_paths(["."], root=self.tmp, ignore_patterns=["**/test_*.py"])
        found = sorted((f["path"], f["line"], f["rule"]) for f in report["findings"])
        self.assertEqual(found, [
            ("app.py", 2, "github_token"),
            ("sub/danger.py", 1, "danger_exec"),
        ])
        self.assertEqual(report["files_scanned"], 2)
        self.assertEqual(report["ignored_files"], 1)
        self.assertGreaterEqual(report["skipped_files"], 1)  # bin.dat
        self.assertEqual(report["missing"], [])
        dumped = json.dumps(report, ensure_ascii=False)
        self.assertNotIn(GH, dumped)
        self.assertNotIn(PAT, dumped)

    def test_scan_single_file_missing_and_size_limit(self):
        report = scan_paths(["app.py"], root=self.tmp)
        self.assertEqual([f["rule"] for f in report["findings"]], ["github_token"])
        missing = scan_paths(["nope.py"], root=self.tmp)
        self.assertEqual(missing["missing"], ["nope.py"])
        small = scan_paths(["app.py"], root=self.tmp, max_file_bytes=5)
        self.assertEqual(small["findings"], [])
        self.assertEqual(small["skipped_files"], 1)

    def test_ignore_rules_and_nosec_in_paths(self):
        (self.root / "app.py").write_text(
            'key = "' + GH + '"  # nosec\nrun(cmd, shell=True)\n', encoding="utf-8"
        )
        report = scan_paths(["app.py"], root=self.tmp)
        self.assertEqual([f["rule"] for f in report["findings"]], ["danger_shell_true"])
        ignored = scan_paths(["app.py"], root=self.tmp, ignore_rules=["danger_shell_true"],
                             allow_nosec=False)
        self.assertEqual([f["rule"] for f in ignored["findings"]], ["github_token"])

    def test_path_escape_rejected(self):
        for bad in ("../outside.txt", "/etc/passwd", "sub/../../x"):
            with self.subTest(path=bad):
                with self.assertRaises(ModuleConfigError):
                    scan_paths([bad], root=self.tmp)

    def test_symlink_escape_blocked(self):
        outside = tempfile.mkdtemp(prefix="s21_scan_out_")
        try:
            target = Path(outside) / "secret.py"
            target.write_text('k = "' + GH + '"\n', encoding="utf-8")
            link = self.root / "link_out.py"
            try:
                link.symlink_to(target)
            except OSError:
                self.skipTest("symlink not supported")
            with self.assertRaises(ModuleConfigError):
                scan_paths(["link_out.py"], root=self.tmp)
            # 디렉토리 스캔에서는 심볼릭 링크 파일을 건너뛴다.
            report = scan_paths(["."], root=self.tmp)
            self.assertNotIn("link_out.py", [f["path"] for f in report["findings"]])
            self.assertGreaterEqual(report["skipped_files"], 1)
        finally:
            shutil.rmtree(outside, ignore_errors=True)

    def test_missing_root_raises(self):
        with self.assertRaises(ModuleConfigError):
            scan_paths(["a.py"], root=str(self.root / "no-such-dir"))


class HelpersTests(unittest.TestCase):
    def test_ignore_patterns(self):
        self.assertTrue(is_ignored_path("a/test_x.py", ["**/test_*.py"]))
        self.assertTrue(is_ignored_path("test_x.py", ["**/test_*.py"]))
        self.assertFalse(is_ignored_path("a/app.py", ["**/test_*.py"]))
        self.assertTrue(is_ignored_path("a/test_x.py", [r"test_.*\.py$"]))
        self.assertFalse(is_ignored_path("a/app.py", []))

    def test_finding_key_is_stable_hash(self):
        finding = {"path": "app.py", "line": 2, "rule": "github_token"}
        key = finding_key(finding)
        self.assertEqual(key, finding_key(dict(finding)))
        self.assertEqual(len(key), 24)
        self.assertNotIn("app.py", key)


class SecurityScanModuleTests(unittest.TestCase):
    def setUp(self):
        self.now = 1_800_000_000.0
        self.tmp = tempfile.mkdtemp(prefix="s21_scan_mod_")
        self.root = Path(self.tmp)
        (self.root / "app.py").write_text(
            "x = 1\nkey = \"" + GH + "\"\nrun(cmd, shel" + "l=True)\n", encoding="utf-8"
        )
        self.logs = []
        self.module = SecurityScanModule({}, now_fn=lambda: self.now, log=self.logs.append)
        self.cfg = {"enabled": True, "root": self.tmp, "paths": ["app.py"]}

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_metadata(self):
        meta = self.module.metadata
        self.assertEqual(meta.name, "security_scan")
        self.assertFalse(meta.enabled_by_default)
        self.assertEqual(meta.default_interval_seconds, 21600)

    def test_disabled_and_empty_config(self):
        alerts, state = self.module.check({}, {"keep": 1})
        self.assertEqual(alerts, [])
        self.assertEqual(state, {"keep": 1})
        alerts, state = self.module.check(
            {"enabled": False, "root": "/no/such/dir", "paths": ["../bad"]}, {}
        )
        self.assertEqual(alerts, [])
        alerts, state = self.module.check({"enabled": True, "paths": []}, {})
        self.assertEqual(alerts, [])

    def test_alerts_once_per_finding_and_masks_secret(self):
        alerts, state = self.module.check(self.cfg, {})
        self.assertEqual(len(alerts), 2)
        self.assertEqual([a.meta["rule"] for a in alerts], ["github_token", "danger_shell_true"])
        self.assertIn("[🔐 보안스캔] app.py:2 — github_token", alerts[0].text)
        self.assertIn("kind=secret severity=critical", alerts[0].text)
        self.assertEqual(alerts[0].text.count("\n"), 1)
        self.assertEqual(alerts[0].module, "security_scan")
        self.assertEqual(state["last_summary"]["findings"], 2)
        self.assertEqual(len(state["seen_findings"]), 2)
        dumped_state = json.dumps(state, ensure_ascii=False)
        joined = "\n".join(a.text for a in alerts) + dumped_state + "\n".join(self.logs)
        self.assertNotIn(GH, joined)
        self.assertNotIn("shell" + "=True", joined)

        # 같은 finding 은 다시 알리지 않는다.
        alerts, state = self.module.check(self.cfg, state)
        self.assertEqual(alerts, [])

        # 새 줄에 새 시크릿이 생기면 그 finding 만 알린다.
        with (self.root / "app.py").open("a", encoding="utf-8") as fh:
            fh.write('openai = "' + SK + '"\n')
        alerts, state = self.module.check(self.cfg, state)
        self.assertEqual(len(alerts), 1)
        self.assertIn("app.py:4 — openai_key", alerts[0].text)
        self.assertNotIn(SK, alerts[0].text)

    def test_max_alerts_per_poll_spreads_across_runs(self):
        cfg = dict(self.cfg, max_alerts_per_poll=1)
        alerts1, state = self.module.check(cfg, {})
        self.assertEqual(len(alerts1), 1)
        self.assertEqual(alerts1[0].meta["rule"], "github_token")
        alerts2, state = self.module.check(cfg, state)
        self.assertEqual(len(alerts2), 1)
        self.assertEqual(alerts2[0].meta["rule"], "danger_shell_true")
        alerts3, state = self.module.check(cfg, state)
        self.assertEqual(alerts3, [])

    def test_missing_root_raises_module_config_error(self):
        cfg = {"enabled": True, "root": str(self.root / "missing"), "paths": ["a.py"]}
        with self.assertRaises(ModuleConfigError):
            self.module.check(cfg, {})

    def test_config_validation(self):
        bad_configs = [
            {"enabled": True, "paths": "app.py"},
            {"enabled": True, "paths": ["../etc/passwd"]},
            {"enabled": True, "paths": ["/etc/passwd"]},
            {"enabled": True, "paths": [""]},
            {"enabled": True, "max_file_bytes": 1},
            {"enabled": True, "max_findings": 0},
            {"enabled": True, "ignore_patterns": "test_*"},
            {"enabled": True, "allow_nosec": "yes"},
            {"enabled": True, "interval_seconds": 1},
        ]
        for cfg in bad_configs:
            with self.subTest(cfg=cfg):
                with self.assertRaises(ModuleConfigError):
                    self.module.check(cfg, {})

    def test_config_example_block_is_disabled(self):
        example = json.loads((WORKER_DIR / "config.example.json").read_text(encoding="utf-8"))
        block = example["modules"]["security_scan"]
        self.assertIs(block["enabled"], False)
        loaded = load_module_config(block)
        self.assertEqual(loaded["paths"], [])
        self.assertTrue(loaded["allow_nosec"])
        self.assertIn("**/test_*.py", loaded["ignore_patterns"])


if __name__ == "__main__":
    unittest.main()

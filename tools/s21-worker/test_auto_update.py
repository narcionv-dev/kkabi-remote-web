"""auto_update.py 테스트 — 기본 비활성 · ref 고정 · 다운그레이드 차단 · 1시간 쿨다운 · 원자적 롤백."""

from __future__ import annotations

import hashlib
import io
import json
import os
import tempfile
import unittest
import zipfile
from pathlib import Path

import fakes
import auto_update as au
from security import SSRFBlocked

ALLOW = ["raw.githubusercontent.com"]
MANIFEST_URL = "https://raw.githubusercontent.com/narcionv-dev/kkabi-remote-web/v2.1.0/manifest.json"
ZIP_URL = "https://raw.githubusercontent.com/narcionv-dev/kkabi-remote-web/v2.1.0/dist/s21-worker.zip"


def make_zip(files):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, content in files.items():
            zf.writestr(name, content)
    return buf.getvalue()


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class AutoUpdateWorld:
    def __init__(self, version="2.1.0", ref="v2.1.0", zip_url=ZIP_URL, files=None):
        self.files = files or {"worker.py": 'VERSION = "2.1.0"\n', "new_module.py": "# new\n"}
        self.zip_bytes = make_zip(self.files)
        self.manifest = {"version": version, "ref": ref, "zip_url": zip_url,
                         "sha256": sha(self.zip_bytes), "min_python": "3.8"}
        self.requests = []
        self.manifest_override = None

    def handler(self, method, url, headers, body, timeout):
        self.requests.append(url)
        if url == MANIFEST_URL:
            payload = self.manifest_override if self.manifest_override is not None else self.manifest
            return fakes.json_response(payload)
        if url == self.manifest["zip_url"]:
            return fakes.HttpResponse(200, {}, self.zip_bytes)
        return fakes.json_response({"message": "not found"}, status=404)


class AutoUpdateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        (self.base / "worker.py").write_text('VERSION = "2.0.0"\n', encoding="utf-8")
        (self.base / ".env").write_text("SECRET=keep\n", encoding="utf-8")
        (self.base / "config.json").write_text('{"keep": true}\n', encoding="utf-8")
        (self.base / "state.json").write_text('{"state": 1}\n', encoding="utf-8")
        (self.base / "auto_update_state.json").write_text('{"old": 1}\n', encoding="utf-8")
        (self.base / "commands.json").write_text('{"commands": []}\n', encoding="utf-8")
        self.now = 1_800_000_000.0
        self.world = AutoUpdateWorld()
        self.transport = fakes.FakeTransport(self.world.handler)
        self.logs = []
        self.config = self.make_config()

    def tearDown(self):
        self.tmp.cleanup()

    def make_config(self, **upd_overrides):
        upd = {
            "enabled": True,
            "manifest_url": MANIFEST_URL,
            "pinned_ref": "",
            "allow_hosts": list(ALLOW),
            "verify_tests": False,
            "rollback_cooldown_seconds": 3600,
            "check_interval_seconds": 300,
            "test_timeout_seconds": 30,
            "request_timeout_seconds": 30,
            "max_redirects": 3,
        }
        upd.update(upd_overrides)
        return {"auto_update": upd}

    def run_check(self, config=None, **kw):
        kw.setdefault("resolver", fakes.public_resolver)
        kw.setdefault("now_fn", lambda: self.now)
        kw.setdefault("log", self.logs.append)
        kw.setdefault("transport", self.transport)
        return au.run_update_check(config or self.config, base_dir=self.base, **kw)

    # ------------------------------------------------------------------ 기본값

    def test_defaults_disabled_and_cooldown_3600(self):
        self.assertFalse(au.DEFAULT_AUTO_UPDATE["enabled"])
        self.assertEqual(au.DEFAULT_AUTO_UPDATE["rollback_cooldown_seconds"], 3600)
        cfg = au.load_auto_update_config({})
        self.assertFalse(cfg["enabled"])
        self.assertEqual(cfg["rollback_cooldown_seconds"], 3600)

    def test_disabled_does_nothing(self):
        cfg = {"auto_update": {"enabled": False, "manifest_url": MANIFEST_URL,
                               "allow_hosts": ALLOW}}
        result = self.run_check(cfg)
        self.assertEqual(result.status, "disabled")
        self.assertEqual(self.world.requests, [])
        self.assertEqual((self.base / "worker.py").read_text(), 'VERSION = "2.0.0"\n')

    def test_not_configured_without_manifest_url(self):
        result = self.run_check(self.make_config(manifest_url=""))
        self.assertEqual(result.status, "not_configured")

    def test_config_validation(self):
        with self.assertRaises(au.UpdateConfigError):
            au.load_auto_update_config({"auto_update": {"enabled": "yes"}})
        with self.assertRaises(au.UpdateConfigError):
            au.load_auto_update_config({"auto_update": {"allow_hosts": []}})
        with self.assertRaises(au.UpdateConfigError):
            au.load_auto_update_config({"auto_update": {"rollback_cooldown_seconds": -1}})

    # ------------------------------------------------------------------ 정상 업데이트

    def test_applies_update_and_preserves_protected_files(self):
        self.world.files["worker.py"] = 'VERSION = "2.1.0"\n'
        self.world.files[".env"] = "HACKED=1\n"
        self.world.files["config.json"] = '{"hacked": true}\n'
        self.world.files["state.json"] = "{}"
        self.world.files["auto_update_state.json"] = "{}"
        self.world.files["commands.json"] = "{}"
        self.world.zip_bytes = make_zip(self.world.files)
        self.world.manifest["sha256"] = sha(self.world.zip_bytes)

        result = self.run_check()
        self.assertEqual(result.status, "updated", result.message)
        self.assertTrue(result.applied)
        self.assertEqual((self.base / "worker.py").read_text(), 'VERSION = "2.1.0"\n')
        self.assertTrue((self.base / "new_module.py").exists())
        self.assertEqual((self.base / ".env").read_text(), "SECRET=keep\n")
        self.assertEqual((self.base / "config.json").read_text(), '{"keep": true}\n')
        self.assertEqual((self.base / "state.json").read_text(), '{"state": 1}\n')
        self.assertEqual((self.base / "commands.json").read_text(), '{"commands": []}\n')
        # auto_update_state.json 은 우리가 쓴 업데이트 상태로 남는다 (zip 내용이 아님)
        st = json.loads((self.base / "auto_update_state.json").read_text(encoding="utf-8"))
        self.assertEqual(st["last_status"], "updated")
        self.assertEqual(st["installed_version"], "2.1.0")
        self.assertIsNone(st["cooldown_until"])
        leftovers = [p.name for p in self.base.iterdir()
                     if p.name.startswith(".update-") or ".tmp." in p.name or ".upd." in p.name]
        self.assertEqual(leftovers, [])

    def test_up_to_date_without_force(self):
        self.world.manifest["version"] = "2.0.0"
        self.world.manifest["ref"] = "v2.0.0"
        self.world.manifest["zip_url"] = ZIP_URL.replace("v2.1.0", "v2.0.0")
        result = self.run_check()
        self.assertEqual(result.status, "up_to_date")
        self.assertEqual((self.base / "worker.py").read_text(), 'VERSION = "2.0.0"\n')

    def test_force_reapplies_same_version(self):
        self.world.manifest["version"] = "2.0.0"
        self.world.manifest["ref"] = "v2.0.0"
        self.world.manifest["zip_url"] = ZIP_URL.replace("v2.1.0", "v2.0.0")
        files = {"worker.py": 'VERSION = "2.0.0"\n# patched\n'}
        self.world.zip_bytes = make_zip(files)
        self.world.manifest["sha256"] = sha(self.world.zip_bytes)
        result = self.run_check(force=True)
        self.assertEqual(result.status, "updated")
        self.assertIn("# patched", (self.base / "worker.py").read_text())

    # ------------------------------------------------------------------ 다운그레이드 차단

    def test_downgrade_blocked_even_with_force(self):
        self.world.manifest["version"] = "1.9.9"
        self.world.manifest["ref"] = "v1.9.9"
        self.world.manifest["zip_url"] = ZIP_URL.replace("v2.1.0", "v1.9.9")
        result = self.run_check(force=True)
        self.assertEqual(result.status, "downgrade_blocked")
        self.assertFalse(result.applied)
        self.assertEqual((self.base / "worker.py").read_text(), 'VERSION = "2.0.0"\n')
        # zip 은 받지 않는다
        self.assertEqual(len(self.world.requests), 1)
        st = json.loads((self.base / "auto_update_state.json").read_text(encoding="utf-8"))
        self.assertIsNone(st.get("cooldown_until"))

    # ------------------------------------------------------------------ ref 고정 / 매니페스트

    def test_pinned_ref_must_match(self):
        cfg = self.make_config(pinned_ref="v2.1.0")
        result = self.run_check(cfg)
        self.assertEqual(result.status, "updated")
        # 다른 ref 는 거부 + 쿨다운
        self.world.manifest["ref"] = "v2.2.0"
        self.world.manifest["version"] = "2.2.0"
        result2 = self.run_check(self.make_config(pinned_ref="v2.1.0"))
        self.assertEqual(result2.status, "error")
        self.assertIn("pinned_ref", result2.message)

    def test_zip_url_without_ref_rejected(self):
        self.world.manifest["zip_url"] = "https://raw.githubusercontent.com/narcionv-dev/kkabi-remote-web/main/dist/s21-worker.zip"
        result = self.run_check()
        self.assertEqual(result.status, "error")
        self.assertIn("ref", result.message)

    def test_commit_sha_ref_supported(self):
        sha_ref = "a" * 40
        zip_url = f"https://raw.githubusercontent.com/narcionv-dev/kkabi-remote-web/{sha_ref}/dist/s21-worker.zip"
        self.world.manifest["ref"] = sha_ref
        self.world.manifest["zip_url"] = zip_url
        result = self.run_check(self.make_config(pinned_ref=sha_ref))
        self.assertEqual(result.status, "updated", result.message)

    def test_short_sha_ref_supported_when_url_has_full_sha(self):
        full = "abcdef0123456789" * 2 + "abcdef01"
        zip_url = f"https://raw.githubusercontent.com/narcionv-dev/kkabi-remote-web/{full}/dist/s21-worker.zip"
        manifest = {"version": "2.1.0", "ref": full[:12], "zip_url": zip_url,
                    "sha256": self.world.manifest["sha256"]}
        validated = au.validate_manifest(manifest, ALLOW, resolver=fakes.public_resolver)
        self.assertEqual(validated["ref"], full[:12])

    def test_manifest_rejects_bad_inputs(self):
        valid = dict(self.world.manifest)
        cases = [
            ({"zip_url": "http://raw.githubusercontent.com/x.zip"}, "HTTPS"),
            ({"zip_url": "https://evil.example.com/x.zip"}, "allow_hosts"),
            ({"zip_url": "https://127.0.0.1/x.zip"}, "rejected"),
            ({"sha256": "abc"}, "sha256"),
            ({"version": "not-a-version"}, "version"),
            ({"ref": None}, "ref"),
            ({"ref": "   "}, "ref"),
            ({"ref": "../evil"}, "ref"),
            ({"ref": "v2.1.0", "zip_url": "https://raw.githubusercontent.com/x/main/z.zip"}, "ref"),
            ({"min_python": "99.0"}, "Python"),
        ]
        for override, needle in cases:
            with self.subTest(override=override):
                raw = dict(valid)
                raw.update(override)
                with self.assertRaises(au.UpdateError) as ctx:
                    au.validate_manifest(raw, ALLOW, resolver=fakes.public_resolver)
                self.assertIn(needle, str(ctx.exception))

    def test_missing_ref_rejected_without_pinned_ref_and_sets_cooldown(self):
        raw = dict(self.world.manifest)
        raw.pop("ref")
        with self.assertRaises(au.UpdateError) as ctx:
            au.validate_manifest(raw, ALLOW, resolver=fakes.public_resolver)
        self.assertIn("manifest.ref is required", str(ctx.exception))
        # run_update_check 전체 경로: 매니페스트에 ref 가 없으면 zip 을 받지 않고 실패 쿨다운
        self.world.manifest_override = raw
        result = self.run_check()
        self.assertEqual(result.status, "error")
        self.assertIn("manifest.ref is required", result.message)
        self.assertEqual(result.cooldown_until, self.now + 3600)
        self.assertEqual(len(self.world.requests), 1)  # 매니페스트만 요청, zip 은 안 받음
        self.assertEqual((self.base / "worker.py").read_text(), 'VERSION = "2.0.0"\n')

    def test_manifest_private_dns_rejected(self):
        with self.assertRaises(au.UpdateError):
            au.validate_manifest(self.world.manifest, ALLOW, resolver=fakes.private_resolver)

    # ------------------------------------------------------------------ SHA / zip 보안

    def test_sha_mismatch_blocks_and_sets_cooldown(self):
        self.world.manifest["sha256"] = "0" * 64
        result = self.run_check()
        self.assertEqual(result.status, "error")
        self.assertIn("SHA-256", result.message)
        self.assertEqual(result.cooldown_until, self.now + 3600)
        st = json.loads((self.base / "auto_update_state.json").read_text(encoding="utf-8"))
        self.assertEqual(st["cooldown_until"], self.now + 3600)
        self.assertEqual(st["last_status"], "error")
        self.assertEqual((self.base / "worker.py").read_text(), 'VERSION = "2.0.0"\n')

    def test_zip_path_traversal_blocked(self):
        bad_zip = make_zip({"worker.py": 'VERSION = "2.1.0"\n', "../evil.txt": "x"})
        self.world.zip_bytes = bad_zip
        self.world.manifest["sha256"] = sha(bad_zip)
        result = self.run_check()
        self.assertEqual(result.status, "error")
        self.assertFalse((self.base.parent / "evil.txt").exists())

    def test_zip_without_entry_file_rejected(self):
        bad_zip = make_zip({"other.txt": "x"})
        self.world.zip_bytes = bad_zip
        self.world.manifest["sha256"] = sha(bad_zip)
        result = self.run_check()
        self.assertEqual(result.status, "error")
        self.assertIn("worker.py", result.message)

    def test_redirect_to_foreign_host_blocked(self):
        def handler(method, url, headers, body, timeout):
            if url == MANIFEST_URL:
                return fakes.HttpResponse(302, {"Location": "https://evil.example.com/manifest.json"}, b"")
            return fakes.json_response({}, status=404)
        result = self.run_check(transport=fakes.FakeTransport(handler))
        self.assertEqual(result.status, "error")
        self.assertIn("rejected", result.message.lower())

    # ------------------------------------------------------------------ 스테이징 테스트 + 쿨다운

    def test_tests_failed_sets_one_hour_cooldown(self):
        result = self.run_check(self.make_config(verify_tests=True),
                                test_runner=lambda root, timeout: (False, "FAILED (failures=1)"))
        self.assertEqual(result.status, "tests_failed")
        self.assertEqual(result.cooldown_until, self.now + 3600)
        self.assertEqual((self.base / "worker.py").read_text(), 'VERSION = "2.0.0"\n')
        count_requests = len(self.world.requests)
        # 30분 뒤: 매니페스트도 다시 받지 않고 cooldown
        self.now += 1800
        result2 = self.run_check(self.make_config(verify_tests=True),
                                 test_runner=lambda root, timeout: (True, "ok"))
        self.assertEqual(result2.status, "cooldown")
        self.assertEqual(len(self.world.requests), count_requests)
        # 1시간 경과 후: 재시도 가능
        self.now += 1801
        result3 = self.run_check(self.make_config(verify_tests=True),
                                 test_runner=lambda root, timeout: (True, "ok"))
        self.assertEqual(result3.status, "updated")
        st = json.loads((self.base / "auto_update_state.json").read_text(encoding="utf-8"))
        self.assertIsNone(st["cooldown_until"])
        self.assertEqual(st["last_status"], "updated")

    def test_rollback_failure_sets_cooldown(self):
        def failing_apply(staged_root, base_dir, log=None):
            raise au.UpdateError("apply failed and rolled back: OSError")
        result = self.run_check(apply_fn=failing_apply)
        self.assertEqual(result.status, "error")
        self.assertIn("rolled back", result.message)
        self.assertEqual(result.cooldown_until, self.now + 3600)
        result2 = self.run_check()
        self.assertEqual(result2.status, "cooldown")

    def test_apply_rolls_back_placed_files_on_failure(self):
        self.world.files = {"worker.py": 'VERSION = "2.1.0"\n', "a.txt": "new",
                            "sub": "conflict-file"}
        self.world.zip_bytes = make_zip(self.world.files)
        self.world.manifest["sha256"] = sha(self.world.zip_bytes)
        # base/sub 를 파일이 아니라 폴더로 존재하게 해 sub/… 쓰기가 실패하도록 만든다
        (self.base / "sub").mkdir()
        (self.base / "sub" / "keep.txt").write_text("keep", encoding="utf-8")
        # staged 의 "sub" 는 파일이고 base/sub 는 디렉터리 → 교체 시 파일 대신 디렉터리라 실패
        result = self.run_check()
        self.assertEqual(result.status, "error")
        self.assertEqual((self.base / "worker.py").read_text(), 'VERSION = "2.0.0"\n')
        self.assertFalse((self.base / "a.txt").exists())
        self.assertTrue((self.base / "sub" / "keep.txt").exists())

    def test_staged_tests_actually_run_and_strip_secrets(self):
        staged = self.base / "staged"
        staged.mkdir()
        (staged / "worker.py").write_text('VERSION = "2.1.0"\n', encoding="utf-8")
        (staged / "test_env.py").write_text(
            "import os, unittest\n"
            "class T(unittest.TestCase):\n"
            "    def test_env(self):\n"
            "        self.assertNotIn('GITHUB_TOKEN', os.environ)\n"
            "        self.assertNotIn('TELEGRAM_BOT_TOKEN', os.environ)\n"
            "        self.assertEqual(os.environ.get('LLM_API_KEY'), '')\n"
            "        self.assertEqual(os.environ.get('HANDOFF_ENABLED'), 'false')\n",
            encoding="utf-8")
        old = os.environ.copy()
        os.environ["GITHUB_TOKEN"] = "ghp_shouldnotleak0123456789"
        os.environ["TELEGRAM_BOT_TOKEN"] = "123:abcdefghijklmnop"
        try:
            passed, output = au.run_staged_tests(staged, timeout=30)
        finally:
            os.environ.clear()
            os.environ.update(old)
        self.assertTrue(passed, output)
        self.assertNotIn("ghp_shouldnotleak0123456789", output)

    def test_full_run_with_real_staged_tests(self):
        self.world.files = {"worker.py": 'VERSION = "2.1.0"\n',
                            "test_ok.py": "import unittest\nclass T(unittest.TestCase):\n"
                                          "    def test_ok(self): self.assertTrue(True)\n"}
        self.world.zip_bytes = make_zip(self.world.files)
        self.world.manifest["sha256"] = sha(self.world.zip_bytes)
        result = self.run_check(self.make_config(verify_tests=True))
        self.assertEqual(result.status, "updated", result.message)

    def test_read_local_version(self):
        self.assertEqual(au.read_local_version(self.base), "2.0.0")
        self.assertEqual(au.read_local_version(self.base / "missing"), "0.0.0")

    # ------------------------------------------------------------------ zip VERSION 대조

    def test_zip_version_file_match_applies(self):
        files = {"worker.py": 'VERSION = "2.1.0"\n', "VERSION": "2.1.0\n"}
        self.world.zip_bytes = make_zip(files)
        self.world.manifest["sha256"] = sha(self.world.zip_bytes)
        result = self.run_check()
        self.assertEqual(result.status, "updated", result.message)
        self.assertEqual((self.base / "worker.py").read_text(), 'VERSION = "2.1.0"\n')
        self.assertTrue((self.base / "VERSION").exists())

    def test_zip_version_file_inside_top_folder_match(self):
        files = {"s21-worker/worker.py": 'VERSION = "2.1.0"\n',
                 "s21-worker/VERSION": "  2.1.0  \n"}
        self.world.zip_bytes = make_zip(files)
        self.world.manifest["sha256"] = sha(self.world.zip_bytes)
        result = self.run_check()
        self.assertEqual(result.status, "updated", result.message)
        self.assertEqual((self.base / "worker.py").read_text(), 'VERSION = "2.1.0"\n')

    def test_zip_version_mismatch_rejected_with_cooldown(self):
        files = {"worker.py": 'VERSION = "2.1.0"\n', "new_module.py": "# new\n",
                 "VERSION": "2.0.9\n"}
        self.world.zip_bytes = make_zip(files)
        self.world.manifest["sha256"] = sha(self.world.zip_bytes)
        result = self.run_check()
        self.assertEqual(result.status, "version_mismatch", result.message)
        self.assertIn("VERSION", result.message)
        self.assertFalse(result.applied)
        self.assertEqual(result.cooldown_until, self.now + 3600)
        # 적용 전에 거부되므로 기존 파일은 그대로이고 새 파일도 생기지 않는다
        self.assertEqual((self.base / "worker.py").read_text(), 'VERSION = "2.0.0"\n')
        self.assertFalse((self.base / "new_module.py").exists())
        self.assertFalse((self.base / "VERSION").exists())
        st = json.loads((self.base / "auto_update_state.json").read_text(encoding="utf-8"))
        self.assertEqual(st["last_status"], "version_mismatch")
        self.assertEqual(st["cooldown_until"], self.now + 3600)
        # 쿨다운 중에는 다시 매니페스트조차 받지 않는다
        requests_before = len(self.world.requests)
        result2 = self.run_check()
        self.assertEqual(result2.status, "cooldown")
        self.assertEqual(len(self.world.requests), requests_before)

    def test_zip_without_version_file_is_allowed_for_legacy_zips(self):
        files = {"worker.py": 'VERSION = "2.1.0"\n'}
        self.world.zip_bytes = make_zip(files)
        self.world.manifest["sha256"] = sha(self.world.zip_bytes)
        result = self.run_check()
        self.assertEqual(result.status, "updated", result.message)
        self.assertFalse((self.base / "VERSION").exists())

    def test_read_package_version_helper(self):
        root = self.base / ".update-staging-test"
        root.mkdir()
        self.assertIsNone(au.read_package_version(root))
        (root / "VERSION").write_text(" 2.1.0 \n", encoding="utf-8")
        self.assertEqual(au.read_package_version(root), "2.1.0")
        # 최상위 폴더가 따로 있고 zip 루트에 VERSION 이 있는 경우
        top = root / "s21-worker"
        top.mkdir()
        self.assertEqual(au.read_package_version(top), "2.1.0")

    def test_compare_and_parse_versions(self):
        self.assertEqual(au.compare_versions("2.0.0", "2.0"), 0)
        self.assertEqual(au.compare_versions("v2.1.0", "2.0.9"), 1)
        self.assertEqual(au.compare_versions("2.0.0", "2.0.1"), -1)
        with self.assertRaises(ValueError):
            au.parse_version("abc")


if __name__ == "__main__":
    unittest.main()

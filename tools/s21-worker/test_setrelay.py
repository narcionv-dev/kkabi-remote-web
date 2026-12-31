"""/setrelay <https://...workers.dev> — 텔레그램 1줄 명령 테스트.

- 허용된 `TELEGRAM_CHAT_ID` 전용(비인가 chat_id 는 무시·거부) · `/setkey` 와 같은 채팅 재검증.
- `status_metrics.validate_relay_url()` 로 fail-closed 검증: https · `allow_hosts`(기본 `workers.dev`,
  `*.narcionv.workers.dev` 같은 중첩 서브도메인 허용) · 443 포트 · 경로/쿼리/fragment/userinfo/IP 거부.
- 정규화: 앞뒤 공백·끝 `/` 제거, **정확한 `/metrics` 경로 접미사만** 제거(그 외 경로는 거부).
- `.env` 의 `RELAY_URL` 한 줄만 0o600 원자 저장(`.env.bak` 0o600 · 임시 파일 없음 · 다른 줄 원문 보존,
  `RELAY_TOKEN`·LLM 키·주석 절대 불변).
- hot-reload: `worker.env["RELAY_URL"]` + `status_metrics.env["RELAY_URL"]` 즉시 갱신.
- `state.last_run["status_metrics"]` 예약을 비워 다음 틱에 곧바로 `POST /metrics`
  (`Authorization: Bearer <RELAY_TOKEN>` → HTTP 200) + `/status` 진단이 `relay_url 설정됨 (RELAY_URL)` 로 전환.
"""

from __future__ import annotations

import os
import stat
import tempfile
import unittest
from pathlib import Path
from urllib import parse as urlparse

import fakes
import setkey
import telegram_bot
from modules import status_metrics as sm
from storage import parse_env_file
from worker import Worker

TOKEN = "123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi"
CHAT_ID = "777001"
NOW = 1_800_000_000.0
OLD_RELAY_URL = "https://kkabi-relay-old.example.workers.dev"
NEW_RELAY_URL = "https://kkabi-relay-new.narcionv.workers.dev"
NEW_HOST = "kkabi-relay-new.narcionv.workers.dev"
RELAY_TOKEN = "relay-token-0123456789abcdefXY"      # 합성 토큰 (실제 아님)
GEMINI_KEY = "AIza" + "x" * 35
KAKAO_KEY = "kakao-rest-key-0123456789abcdef"

# RELAY_URL 은 일부러 없다 — /setrelay 가 새로 추가하는지 본다.
ORIGINAL_ENV = (
    "# s21-worker env\n"
    f"TELEGRAM_BOT_TOKEN={TOKEN}\n"
    f"TELEGRAM_CHAT_ID={CHAT_ID}\n"
    f"RELAY_TOKEN={RELAY_TOKEN}\n"
    f"WORKER_BASE_URL={OLD_RELAY_URL}\n"
    f"KAKAO_REST_API_KEY={KAKAO_KEY}\n"
    "LLM_PROVIDER=\n"
    "LLM_API_KEY=\n"
    "# trailing comment\n"
)

# 기본 활성 모듈(ddalkak·github·site_health)은 이 테스트에서 끈다 — status_metrics 만 검증한다.
DEFAULT_OFF_MODULES = ("github_watcher", "ddalkak_watcher", "site_health")


def make_config(status_metrics=None, telegram=True):
    modules = {name: {"enabled": False} for name in DEFAULT_OFF_MODULES}
    modules["status_metrics"] = (status_metrics if status_metrics is not None
                                 else {"enabled": True, "interval_seconds": 900})
    return {
        "version": 1,
        "poll_slice_seconds": 1,
        "modules": modules,
        "security": {"allow_hosts": ["narcion-spec.github.io"]},
        "commands": {"enabled": False},
        "telegram_commands": {"enabled": bool(telegram)},
        "auto_update": {"enabled": False},
        "remote_config": {"enabled": False},
    }


def update(update_id: int, text: str, chat_id=CHAT_ID):
    return {"update_id": update_id,
            "message": {"message_id": update_id,
                        "chat": {"id": int(chat_id) if str(chat_id).isdigit() else chat_id},
                        "text": text}}


class World:
    """텔레그램 getUpdates/sendMessage/deleteMessage + Worker POST /metrics 최소 목."""

    def __init__(self, update_batches=None):
        self.batches = [list(batch) for batch in (update_batches or [])]
        self.telegram = []
        self.metrics = []
        self.metrics_status = 200
        self.document_body = b""

    def handler(self, method, url, headers, body, timeout):
        parsed = urlparse.urlsplit(url)
        if "api.telegram.org" in parsed.netloc:
            if "/file/bot" in parsed.path:
                return fakes.json_response(self.document_body)
            action = parsed.path.rsplit("/", 1)[-1]
            self.telegram.append({"action": action, "body": body})
            if action == "getUpdates":
                batch = self.batches.pop(0) if self.batches else []
                return fakes.json_response({"ok": True, "result": batch})
            if action == "getFile":
                return fakes.json_response({"ok": True, "result": {
                    "file_id": "F1", "file_path": "documents/relay.txt",
                    "file_size": len(self.document_body)}})
            if action == "sendMessage":
                return fakes.json_response({"ok": True, "result": {"message_id": 1}})
            if action == "deleteMessage":
                return fakes.json_response({"ok": True, "result": True})
            return fakes.json_response({"ok": False}, status=404)
        if (parsed.hostname or "").endswith(".workers.dev") and parsed.path == "/metrics":
            self.metrics.append({"method": method, "url": url,
                                 "headers": dict(headers or {}), "body": body})
            return fakes.json_response(None, status=self.metrics_status)
        raise AssertionError(f"unexpected request: {method} {url}")

    def sends(self):
        return [r["body"]["text"] for r in self.telegram if r["action"] == "sendMessage"]

    def deletes(self):
        return [r["body"] for r in self.telegram if r["action"] == "deleteMessage"]


# --------------------------------------------------------------------------- 등록 계약


class RegistrationTests(unittest.TestCase):
    def test_setrelay_registered_in_telegram_bot(self):
        self.assertIn("setrelay", telegram_bot.ALLOWED_BOT_COMMANDS)
        self.assertIn("setrelay", telegram_bot.ARG_BOT_COMMANDS)
        self.assertNotIn("setrelay", telegram_bot.MENU_COMMANDS)
        self.assertNotIn("setrelay", telegram_bot.ALLOWED_CALLBACK_COMMANDS)
        help_text = telegram_bot.TelegramCommandBot("t", "c")._help_text()
        self.assertIn("/setrelay", help_text)
        self.assertEqual(telegram_bot.parse_bot_command(f"/setrelay {NEW_RELAY_URL}"),
                         ("setrelay", NEW_RELAY_URL))
        self.assertEqual(telegram_bot.parse_bot_command(f"/setrelay@kkabiapbot {NEW_RELAY_URL}/"),
                         ("setrelay", NEW_RELAY_URL + "/"))
        self.assertEqual(telegram_bot.parse_bot_command("/setrelay"), ("setrelay", ""))

    def test_setrelay_registered_in_worker_dispatchers(self):
        tmp = tempfile.TemporaryDirectory()
        try:
            base = Path(tmp.name)
            env_path = base / ".env"
            env_path.write_text(ORIGINAL_ENV, encoding="utf-8")
            os.chmod(env_path, 0o600)
            w = Worker(make_config(), parse_env_file(env_path), base, env_path=env_path,
                       transport=fakes.FakeTransport(World().handler),
                       now_fn=lambda: NOW, resolver=fakes.public_resolver, log=lambda _m: None)
            self.assertIn("setrelay", w._bot_dispatchers())
            reply = w._bot_dispatchers()["setrelay"](f"{NEW_RELAY_URL}",
                                                    {"message_id": 1, "chat": {"id": int(CHAT_ID)}})
            self.assertEqual(reply, "✅ RELAY_URL 저장 완료 (다음 사이클에 바로 push)")
        finally:
            tmp.cleanup()


# --------------------------------------------------------------------------- 정규화 · 검증 경계


class NormalizeAndValidateTests(unittest.TestCase):
    def test_normalize_relay_url_arg_variants(self):
        cases = [
            (NEW_RELAY_URL, NEW_RELAY_URL),
            (NEW_RELAY_URL + "/", NEW_RELAY_URL),
            (NEW_RELAY_URL + "///", NEW_RELAY_URL),
            ("  " + NEW_RELAY_URL + "/  ", NEW_RELAY_URL),
            (NEW_RELAY_URL + "/metrics", NEW_RELAY_URL),
            (NEW_RELAY_URL + "/metrics/", NEW_RELAY_URL),
            # 대소문자가 섞인 오리진도 소문자로 정규화
            ("HTTPS://" + NEW_HOST.upper(), NEW_RELAY_URL),
            ("HTTPS://" + NEW_HOST.upper() + "/", NEW_RELAY_URL),
            ("HTTPS://" + NEW_HOST.upper() + "/metrics/", NEW_RELAY_URL),
            ("https://" + NEW_HOST + ":443", "https://" + NEW_HOST + ":443"),
            # 정확한 /metrics 가 아닌 경로는 그대로 남겨 validate_relay_url 이 거부하게 한다.
            (NEW_RELAY_URL + "/metricsX", NEW_RELAY_URL + "/metricsX"),
            (NEW_RELAY_URL + "//metrics", NEW_RELAY_URL + "//metrics"),
            (NEW_RELAY_URL + "/metrics/extra", NEW_RELAY_URL + "/metrics/extra"),
            (NEW_RELAY_URL + "/metrics?x=1", NEW_RELAY_URL + "/metrics?x=1"),
            (NEW_RELAY_URL + "/metrics#frag", NEW_RELAY_URL + "/metrics#frag"),
            (NEW_RELAY_URL + "/path", NEW_RELAY_URL + "/path"),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(setkey.normalize_relay_url_arg(raw), expected)

    def test_uppercase_scheme_host_url_saves_lowercase_and_pushes(self):
        tmp = tempfile.TemporaryDirectory()
        try:
            base = Path(tmp.name)
            env_path = base / ".env"
            env_path.write_text(ORIGINAL_ENV, encoding="utf-8")
            os.chmod(env_path, 0o600)
            world = World()
            w = Worker(make_config(), parse_env_file(env_path), base, env_path=env_path,
                       transport=fakes.FakeTransport(world.handler), now_fn=lambda: NOW,
                       resolver=fakes.public_resolver, log=lambda _m: None)
            world.batches.append([update(1, "/setrelay HTTPS://" + NEW_HOST.upper())])
            self.assertEqual(w.poll_telegram(timeout=0), 1)
            self.assertEqual(world.sends()[-1], "✅ RELAY_URL 저장 완료 (다음 사이클에 바로 push)")
            self.assertIn(f"RELAY_URL={NEW_RELAY_URL}\n", env_path.read_text(encoding="utf-8"))
            w.run_once(poll_telegram=False)
            self.assertEqual(world.metrics[-1]["url"], NEW_RELAY_URL + "/metrics")
        finally:
            tmp.cleanup()

    def test_normalize_relay_url_arg_rejects_bad_format(self):
        cases = [
            None,
            123,
            "",
            "   ",
            "https://" + NEW_HOST + " extra",
            "https://" + NEW_HOST + "\nGITHUB_TOKEN=evil",
            "https://" + NEW_HOST + "\x00",
            "https://" + NEW_HOST + "\textra",
            "https://" + "a" * (setkey.MAX_RELAY_URL_LENGTH + 1) + ".workers.dev",
        ]
        for raw in cases:
            with self.subTest(raw=repr(raw)[:40]):
                with self.assertRaises(setkey.SetKeyError):
                    setkey.normalize_relay_url_arg(raw)

    def test_default_allow_hosts_accepts_nested_workers_dev_subdomain(self):
        # 기본 allow_hosts 는 ("workers.dev",) — host == workers.dev 또는 *.workers.dev 만 허용.
        self.assertEqual(sm.DEFAULT_ALLOW_HOSTS, ("workers.dev",))
        for url in (NEW_RELAY_URL, NEW_RELAY_URL + "/",
                    "https://kkabi-remote-web-relay-kkaba.narcionv.workers.dev",
                    "https://a.b.workers.dev", "https://workers.dev",
                    "https://" + NEW_HOST + ":443"):
            with self.subTest(url=url):
                self.assertEqual(sm.validate_relay_url(url, sm.DEFAULT_ALLOW_HOSTS), url.rstrip("/"))
        for bad in ("http://" + NEW_HOST, "https://evil.example.com", "https://notworkers.dev",
                    "https://workers.dev.evil.com", "https://" + NEW_HOST + ".evil.com",
                    "https://" + NEW_HOST + ":8443", "https://" + NEW_HOST + "/a",
                    "https://" + NEW_HOST + "?a=1", "https://" + NEW_HOST + "#f",
                    "https://u:p@" + NEW_HOST, "https://127.0.0.1", "https://1.2.3.4",
                    "https://" + NEW_HOST + ":abc"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    sm.validate_relay_url(bad, sm.DEFAULT_ALLOW_HOSTS)

    def test_save_relay_url_writes_0600_atomic_backup_and_preserves_lines(self):
        tmp = tempfile.TemporaryDirectory()
        try:
            base = Path(tmp.name)
            env_path = base / ".env"
            env_path.write_text(ORIGINAL_ENV, encoding="utf-8")
            os.chmod(env_path, 0o644)
            self.assertEqual(setkey.save_relay_url(env_path, NEW_RELAY_URL), NEW_RELAY_URL)
            text = env_path.read_text(encoding="utf-8")
            self.assertIn(f"RELAY_URL={NEW_RELAY_URL}\n", text)
            self.assertTrue(text.startswith(ORIGINAL_ENV))          # 기존 줄 원문 그대로 + 끝에 추가
            self.assertEqual(text.count("RELAY_URL="), 1)
            self.assertEqual(stat.S_IMODE(os.stat(env_path).st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(os.stat(base / ".env.bak").st_mode), 0o600)
            self.assertEqual((base / ".env.bak").read_text(encoding="utf-8"), ORIGINAL_ENV)
            self.assertEqual([p.name for p in base.iterdir() if ".tmp." in p.name], [])
        finally:
            tmp.cleanup()

    def test_save_relay_url_rejects_bad_values_without_touching_env(self):
        tmp = tempfile.TemporaryDirectory()
        try:
            base = Path(tmp.name)
            env_path = base / ".env"
            env_path.write_text(ORIGINAL_ENV, encoding="utf-8")
            os.chmod(env_path, 0o600)
            for bad in ("", "   ", None, "http://" + NEW_HOST, NEW_RELAY_URL + "\nEVIL=1",
                        NEW_RELAY_URL + " extra", NEW_RELAY_URL + "\x00",
                        "https://" + "a" * (setkey.MAX_RELAY_URL_LENGTH + 1) + ".workers.dev"):
                with self.subTest(bad=repr(bad)[:40]):
                    with self.assertRaises(setkey.SetKeyError):
                        setkey.save_relay_url(env_path, bad)
                    self.assertEqual(env_path.read_text(encoding="utf-8"), ORIGINAL_ENV)
            self.assertFalse((base / ".env.bak").exists())
        finally:
            tmp.cleanup()

    def test_save_relay_url_creates_missing_env_file_0600(self):
        tmp = tempfile.TemporaryDirectory()
        try:
            base = Path(tmp.name)
            env_path = base / ".env"
            self.assertFalse(env_path.exists())
            self.assertEqual(setkey.save_relay_url(env_path, NEW_RELAY_URL), NEW_RELAY_URL)
            self.assertEqual(env_path.read_text(encoding="utf-8"), f"RELAY_URL={NEW_RELAY_URL}\n")
            self.assertEqual(stat.S_IMODE(os.stat(env_path).st_mode), 0o600)
            self.assertFalse((base / ".env.bak").exists())
            self.assertEqual([p.name for p in base.iterdir() if ".tmp." in p.name], [])
        finally:
            tmp.cleanup()


# --------------------------------------------------------------------------- 텔레그램 흐름 (정상 · 정규화 · 거부)


class SetRelayTelegramTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.env_path = self.base / ".env"
        self.env_path.write_text(ORIGINAL_ENV, encoding="utf-8")
        os.chmod(self.env_path, 0o600)
        self.logs = []
        self.now = NOW
        self.world = World()

    def tearDown(self):
        self.tmp.cleanup()

    def build(self, config=None):
        env = parse_env_file(self.env_path)
        return Worker(config or make_config(), env, self.base, env_path=self.env_path,
                      transport=fakes.FakeTransport(self.world.handler),
                      now_fn=lambda: self.now, resolver=fakes.public_resolver,
                      log=self.logs.append)

    def poll(self, worker, messages):
        self.world.batches.append(list(messages))
        return worker.poll_telegram(timeout=0)

    def sends(self):
        return self.world.sends()

    def env_text(self):
        return self.env_path.read_text(encoding="utf-8")

    def assert_no_leak(self, worker=None):
        haystack = "\n".join(self.logs) + "\n" + "\n".join(self.sends())
        state_path = self.base / "state.json"
        if state_path.exists():
            haystack += "\n" + state_path.read_text(encoding="utf-8")
        if worker is not None:
            haystack += "\n" + "\n".join(worker.emitted)
        self.assertNotIn(NEW_HOST, haystack)
        self.assertNotIn(RELAY_TOKEN, haystack)
        self.assertNotIn(RELAY_TOKEN[:8], haystack)

    # ------------------------------------------------------------------ 정상 저장

    def test_setrelay_saves_env_0600_and_preserves_all_lines(self):
        w = self.build()
        self.assertEqual(self.poll(w, [update(10, f"/setrelay {NEW_RELAY_URL}")]), 1)
        reply = self.sends()[0]
        self.assertEqual(reply, "✅ RELAY_URL 저장 완료 (다음 사이클에 바로 push)")
        self.assertNotIn(NEW_HOST, reply)
        self.assertNotIn(RELAY_TOKEN, reply)
        self.assertEqual(self.world.deletes(), [])          # URL 은 비밀값이 아니라 원본 메시지를 지우지 않는다
        text = self.env_text()
        self.assertIn(f"RELAY_URL={NEW_RELAY_URL}\n", text)
        self.assertEqual(text.count("RELAY_URL="), 1)
        for line in ("# s21-worker env", f"TELEGRAM_BOT_TOKEN={TOKEN}", f"TELEGRAM_CHAT_ID={CHAT_ID}",
                     f"RELAY_TOKEN={RELAY_TOKEN}", f"WORKER_BASE_URL={OLD_RELAY_URL}",
                     f"KAKAO_REST_API_KEY={KAKAO_KEY}", "LLM_PROVIDER=\n", "LLM_API_KEY=\n",
                     "# trailing comment\n"):
            self.assertIn(line, text)
        self.assertEqual(stat.S_IMODE(os.stat(self.env_path).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(self.base / ".env.bak").st_mode), 0o600)
        self.assertEqual([p.name for p in self.base.iterdir() if ".tmp." in p.name], [])
        # hot-reload: worker.env + status_metrics 모듈 env 사본 모두 즉시 갱신(다른 값은 그대로)
        self.assertEqual(w.env.get("RELAY_URL"), NEW_RELAY_URL)
        self.assertEqual(w.env.get("RELAY_TOKEN"), RELAY_TOKEN)
        self.assertEqual(w.env.get("WORKER_BASE_URL"), OLD_RELAY_URL)
        mod_env = w.modules["status_metrics"].env
        self.assertIsNot(mod_env, w.env)
        self.assertEqual(mod_env.get("RELAY_URL"), NEW_RELAY_URL)
        self.assertEqual(mod_env.get("RELAY_TOKEN"), RELAY_TOKEN)
        self.assertEqual(mod_env.get("KAKAO_REST_API_KEY"), KAKAO_KEY)
        self.assertNotIn("status_metrics", w.state.get("last_run", {}))
        self.assert_no_leak(w)

    def test_setrelay_updates_existing_relay_url_line(self):
        self.env_path.write_text(ORIGINAL_ENV + f"RELAY_URL={OLD_RELAY_URL}\n", encoding="utf-8")
        w = self.build()
        self.poll(w, [update(11, f"/setrelay {NEW_RELAY_URL}")])
        text = self.env_text()
        self.assertIn(f"RELAY_URL={NEW_RELAY_URL}\n", text)
        self.assertNotIn(f"RELAY_URL={OLD_RELAY_URL}", text)
        self.assertEqual(text.count("RELAY_URL="), 1)
        self.assertIn(f"WORKER_BASE_URL={OLD_RELAY_URL}\n", text)     # 다른 줄은 그대로
        self.assertEqual(text.count(OLD_RELAY_URL), 1)
        self.assertEqual(stat.S_IMODE(os.stat(self.env_path).st_mode), 0o600)
        self.assertEqual(w.env.get("RELAY_URL"), NEW_RELAY_URL)

    def test_setrelay_normalizes_trailing_slash_and_exact_metrics_suffix(self):
        cases = [
            (NEW_RELAY_URL + "/", NEW_RELAY_URL),
            (NEW_RELAY_URL + "///", NEW_RELAY_URL),
            (NEW_RELAY_URL + "/metrics", NEW_RELAY_URL),
            (NEW_RELAY_URL + "/metrics/", NEW_RELAY_URL),
        ]
        for index, (raw, expected) in enumerate(cases):
            with self.subTest(raw=raw):
                self.world = World()
                self.env_path.write_text(ORIGINAL_ENV, encoding="utf-8")
                os.chmod(self.env_path, 0o600)
                w = self.build()
                self.poll(w, [update(12 + index, f"/setrelay {raw}")])
                reply = self.sends()[0]
                self.assertEqual(reply, "✅ RELAY_URL 저장 완료 (다음 사이클에 바로 push)")
                self.assertIn(f"RELAY_URL={expected}\n", self.env_text())
                self.assertNotIn(f"RELAY_URL={expected}/", self.env_text())
                self.assertEqual(w.env.get("RELAY_URL"), expected)
                self.assertEqual(w.modules["status_metrics"].env.get("RELAY_URL"), expected)

    def test_setrelay_explicit_port_443_is_accepted(self):
        w = self.build()
        self.poll(w, [update(16, f"/setrelay https://{NEW_HOST}:443")])
        self.assertEqual(self.sends()[0], "✅ RELAY_URL 저장 완료 (다음 사이클에 바로 push)")
        self.assertIn(f"RELAY_URL=https://{NEW_HOST}:443\n", self.env_text())
        self.assertEqual(w.env.get("RELAY_URL"), f"https://{NEW_HOST}:443")

    def test_setrelay_appends_when_env_has_no_trailing_newline(self):
        self.env_path.write_text(ORIGINAL_ENV.rstrip("\n"), encoding="utf-8")
        os.chmod(self.env_path, 0o600)
        w = self.build()
        self.poll(w, [update(17, f"/setrelay {NEW_RELAY_URL}")])
        text = self.env_text()
        self.assertTrue(text.startswith(ORIGINAL_ENV))
        self.assertEqual(text.count("RELAY_URL="), 1)
        self.assertIn(f"# trailing comment\nRELAY_URL={NEW_RELAY_URL}\n", text)
        self.assertTrue(text.endswith(f"RELAY_URL={NEW_RELAY_URL}\n"))
        self.assertEqual(stat.S_IMODE(os.stat(self.env_path).st_mode), 0o600)
        self.assertEqual(w.env.get("RELAY_URL"), NEW_RELAY_URL)

    # ------------------------------------------------------------------ 사용법 · 거부

    def test_setrelay_without_arg_returns_usage_and_keeps_env(self):
        w = self.build()
        self.poll(w, [update(20, "/setrelay")])
        reply = self.sends()[0]
        self.assertIn("사용법: /setrelay", reply)
        self.assertEqual(self.env_text(), ORIGINAL_ENV)
        self.assertNotIn("RELAY_URL", w.env)

    def test_setrelay_rejects_invalid_urls_without_touching_env(self):
        format_error = "❌ relay URL 에 공백·개행·제어문자는 사용할 수 없습니다."
        cases = [
            (f"http://{NEW_HOST}", "❌ relay URL 거부 — https:// 여야 합니다"),
            (f"ftp://{NEW_HOST}", "❌ relay URL 거부 — https:// 여야 합니다"),
            ("https://evil.example.com", "❌ relay URL 거부 — 허용되지 않은 호스트입니다 (workers.dev 만 허용)"),
            ("https://notworkers.dev", "❌ relay URL 거부 — 허용되지 않은 호스트입니다 (workers.dev 만 허용)"),
            ("https://workers.dev.evil.com", "❌ relay URL 거부 — 허용되지 않은 호스트입니다 (workers.dev 만 허용)"),
            (f"https://{NEW_HOST}.evil.com", "❌ relay URL 거부 — 허용되지 않은 호스트입니다 (workers.dev 만 허용)"),
            ("https://127.0.0.1", "❌ relay URL 거부 — IP 주소는 허용되지 않습니다"),
            (f"https://{NEW_HOST}/path", "❌ relay URL 거부 — 경로 없이 오리진만 입력하세요"),
            (f"https://{NEW_HOST}/metrics/extra", "❌ relay URL 거부 — 경로 없이 오리진만 입력하세요"),
            (f"https://{NEW_HOST}//metrics", "❌ relay URL 거부 — 경로 없이 오리진만 입력하세요"),
            (f"https://{NEW_HOST}/metricsX", "❌ relay URL 거부 — 경로 없이 오리진만 입력하세요"),
            (f"https://{NEW_HOST}?x=1", "❌ relay URL 거부 — ? 쿼리·# 조각은 허용되지 않습니다"),
            (f"https://{NEW_HOST}/metrics?x=1", "❌ relay URL 거부 — ? 쿼리·# 조각은 허용되지 않습니다"),
            (f"https://{NEW_HOST}#frag", "❌ relay URL 거부 — ? 쿼리·# 조각은 허용되지 않습니다"),
            (f"https://{NEW_HOST}/metrics#frag", "❌ relay URL 거부 — ? 쿼리·# 조각은 허용되지 않습니다"),
            (f"https://user:pass@{NEW_HOST}", "❌ relay URL 거부 — userinfo(@) 는 허용되지 않습니다"),
            (f"https://{NEW_HOST}:8443", "❌ relay URL 거부 — 443 포트만 허용됩니다"),
            (f"https://{NEW_HOST}:abc", "❌ relay URL 거부 — 포트 형식이 잘못됐습니다"),
            (f"https://{NEW_HOST}\nGITHUB_TOKEN=evil", format_error),
            (f"https://{NEW_HOST} extra", format_error),
            (f"https://{NEW_HOST}\x00", format_error),
        ]
        for index, (url, expected_reply) in enumerate(cases):
            with self.subTest(url=url):
                self.world = World()
                self.logs = []
                self.env_path.write_text(ORIGINAL_ENV, encoding="utf-8")
                os.chmod(self.env_path, 0o600)
                w = self.build()
                self.poll(w, [update(30 + index, f"/setrelay {url}")])
                reply = self.sends()[0]
                self.assertEqual(reply, expected_reply)
                # 거부 시 .env 무변경 · 백업 없음 · env 무변경 · push 없음
                self.assertEqual(self.env_text(), ORIGINAL_ENV)
                self.assertFalse((self.base / ".env.bak").exists())
                self.assertNotIn("RELAY_URL", w.env)
                self.assertNotIn("RELAY_URL", w.modules["status_metrics"].env)
                self.assertEqual(self.world.metrics, [])
                # 응답·로그에 입력 원문(호스트·경로·쿼리)을 되풀이하지 않는다.
                self.assertNotIn("evil.example.com", reply)
                self.assertNotIn("user:pass", reply)
                self.assertNotIn(NEW_HOST, reply)
                self.assertNotIn(NEW_HOST, "\n".join(self.logs))

    def test_setrelay_unauthorized_chat_id_rejected(self):
        w = self.build()
        self.poll(w, [update(70, f"/setrelay {NEW_RELAY_URL}", chat_id="999")])
        self.assertEqual(self.sends(), [])
        self.assertEqual(self.env_text(), ORIGINAL_ENV)
        self.assertNotIn("RELAY_URL", w.env)
        reply = w.handle_setrelay_message(NEW_RELAY_URL, {"message_id": 5, "chat": {"id": 999}})
        self.assertIn("⛔", reply)
        self.assertNotIn(NEW_HOST, reply)
        self.assertEqual(self.env_text(), ORIGINAL_ENV)
        self.assertNotIn("RELAY_URL", w.env)
        # message 자체가 없거나 chat 이 없어도 거부(fail-closed)
        self.assertIn("⛔", w.handle_setrelay_message(NEW_RELAY_URL, None))
        self.assertIn("⛔", w.handle_setrelay_message(NEW_RELAY_URL, {"message_id": 6}))
        self.assertEqual(self.env_text(), ORIGINAL_ENV)

    def test_setrelay_does_not_touch_relay_token_or_llm_keys(self):
        self.env_path.write_text(
            ORIGINAL_ENV.replace("LLM_PROVIDER=\n", "LLM_PROVIDER=gemini\n")
                        .replace("LLM_API_KEY=\n", f"LLM_API_KEY={GEMINI_KEY}\n")
                        + "OPENROUTER_API_KEY=sk-or-v1-existing0123456789\n",
            encoding="utf-8")
        w = self.build()
        self.poll(w, [update(80, f"/setrelay {NEW_RELAY_URL}")])
        text = self.env_text()
        self.assertIn(f"LLM_API_KEY={GEMINI_KEY}", text)
        self.assertIn("LLM_PROVIDER=gemini", text)
        self.assertIn("OPENROUTER_API_KEY=sk-or-v1-existing0123456789", text)
        self.assertIn(f"RELAY_TOKEN={RELAY_TOKEN}", text)
        self.assertIn(f"KAKAO_REST_API_KEY={KAKAO_KEY}", text)
        self.assertIn(f"RELAY_URL={NEW_RELAY_URL}", text)
        self.assertEqual(w.env.get("LLM_API_KEY"), GEMINI_KEY)
        self.assertEqual(w.modules["status_metrics"].env.get("LLM_API_KEY"), GEMINI_KEY)
        self.assertEqual(w.modules["status_metrics"].env.get("RELAY_TOKEN"), RELAY_TOKEN)
        self.assertEqual(text.count("RELAY_TOKEN="), 1)

    def test_setrelay_fills_empty_or_duplicate_relay_url_lines(self):
        for index, extra in enumerate(("RELAY_URL=\n", f"RELAY_URL=\nRELAY_URL={OLD_RELAY_URL}\n")):
            with self.subTest(extra=extra):
                self.world = World()
                self.env_path.write_text(ORIGINAL_ENV + extra, encoding="utf-8")
                os.chmod(self.env_path, 0o600)
                w = self.build()
                self.poll(w, [update(18 + index, f"/setrelay {NEW_RELAY_URL}")])
                text = self.env_text()
                self.assertEqual(text.count("RELAY_URL="), 1)
                self.assertIn(f"RELAY_URL={NEW_RELAY_URL}\n", text)
                self.assertEqual(w.env.get("RELAY_URL"), NEW_RELAY_URL)

    def test_setrelay_via_txt_document_command(self):
        self.world.document_body = f"/setrelay {NEW_RELAY_URL}\n".encode("utf-8")
        w = self.build()
        doc_update = {
            "update_id": 95,
            "message": {"message_id": 95, "chat": {"id": int(CHAT_ID)},
                        "document": {"file_id": "F1", "file_name": "relay.txt",
                                     "mime_type": "text/plain",
                                     "file_size": len(self.world.document_body)}},
        }
        self.assertEqual(self.poll(w, [doc_update]), 1)
        self.assertEqual(self.sends()[-1], "✅ RELAY_URL 저장 완료 (다음 사이클에 바로 push)")
        self.assertIn(f"RELAY_URL={NEW_RELAY_URL}\n", self.env_text())
        self.assertEqual(w.env.get("RELAY_URL"), NEW_RELAY_URL)
        self.assertEqual(w.modules["status_metrics"].env.get("RELAY_URL"), NEW_RELAY_URL)

    def test_setrelay_without_status_metrics_module_saves_and_reports_off(self):
        w = Worker(make_config(), parse_env_file(self.env_path), self.base,
                   env_path=self.env_path, modules={},
                   transport=fakes.FakeTransport(self.world.handler),
                   now_fn=lambda: self.now, resolver=fakes.public_resolver,
                   log=self.logs.append)
        self.poll(w, [update(96, f"/setrelay {NEW_RELAY_URL}")])
        self.assertEqual(self.sends()[-1], "✅ RELAY_URL 저장 완료 (지표 위젯 꺼짐(/flag 로 켜기))")
        self.assertEqual(w.env.get("RELAY_URL"), NEW_RELAY_URL)
        self.assertIn(f"RELAY_URL={NEW_RELAY_URL}\n", self.env_text())

    # (missing .env 생성은 test_save_relay_url_creates_missing_env_file_0600 에서 단위 검증)

# --------------------------------------------------------------------------- hot-reload → 다음 틱 즉시 POST /metrics


class SetRelayNextTickPushTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.env_path = self.base / ".env"
        self.env_path.write_text(ORIGINAL_ENV, encoding="utf-8")
        os.chmod(self.env_path, 0o600)
        self.logs = []
        self.now = NOW
        self.world = World()

    def tearDown(self):
        self.tmp.cleanup()

    def build(self, config=None):
        env = parse_env_file(self.env_path)
        return Worker(config or make_config(), env, self.base, env_path=self.env_path,
                      transport=fakes.FakeTransport(self.world.handler),
                      now_fn=lambda: self.now, resolver=fakes.public_resolver,
                      log=self.logs.append)

    def sends(self):
        return self.world.sends()

    def test_setrelay_hot_reload_and_next_tick_posts_metrics_http_200(self):
        w = self.build()   # status_metrics ON · RELAY_URL 없음 · 첫 push 는 WORKER_BASE_URL 폴백
        self.assertIsNone(w.modules["status_metrics"].env.get("RELAY_URL"))
        self.assertIsNot(w.modules["status_metrics"].env, w.env)

        # 1) 첫 사이클: WORKER_BASE_URL 폴백으로 OLD 로 push 성공, last_run = NOW.
        summary0 = w.run_once(poll_telegram=False)
        self.assertIn("status_metrics", summary0["modules"])
        self.assertEqual(len(self.world.metrics), 1)
        self.assertEqual(self.world.metrics[0]["url"], OLD_RELAY_URL + "/metrics")
        self.assertEqual(self.world.metrics[0]["headers"]["Authorization"], f"Bearer {RELAY_TOKEN}")
        self.assertIs(w.state["modules"]["status_metrics"]["last_push_ok"], True)
        self.assertEqual(w.state["last_run"]["status_metrics"], NOW)

        # 2) 5초 뒤(900초 interval 한참 전)에는 due 가 아니다.
        self.now = NOW + 5
        summary1 = w.run_once(poll_telegram=False)
        self.assertNotIn("status_metrics", summary1["modules"])
        self.assertEqual(len(self.world.metrics), 1)

        # 3) 텔레그램 /setrelay <NEW> — 예약(last_run)이 비워진다.
        self.world.batches.append([update(20, f"/setrelay {NEW_RELAY_URL}")])
        self.assertEqual(w.poll_telegram(timeout=0), 1)
        reply = self.sends()[-1]
        self.assertEqual(reply, "✅ RELAY_URL 저장 완료 (다음 사이클에 바로 push)")
        self.assertNotIn(NEW_HOST, reply)
        self.assertNotIn(RELAY_TOKEN, reply)

        # .env 0o600 원자 저장 + worker.env + status_metrics.env 사본 모두 즉시 반영
        self.assertIn(f"RELAY_URL={NEW_RELAY_URL}\n", self.env_path.read_text(encoding="utf-8"))
        self.assertEqual(stat.S_IMODE(os.stat(self.env_path).st_mode), 0o600)
        self.assertEqual(w.env.get("RELAY_URL"), NEW_RELAY_URL)
        self.assertEqual(w.modules["status_metrics"].env.get("RELAY_URL"), NEW_RELAY_URL)
        self.assertEqual(w.modules["status_metrics"].env.get("RELAY_TOKEN"), RELAY_TOKEN)
        self.assertNotIn("status_metrics", w.state.get("last_run", {}))

        # push 전 /status 진단: 출처가 RELAY_URL 로 바뀌고 마지막 전송은 직전 성공 그대로.
        mid = w.status_text()
        self.assertEqual(mid.count("📊 S21 지표 위젯"), 1)
        self.assertIn("relay_url 설정됨 (RELAY_URL) · token 설정됨 · 마지막 전송: OK (HTTP 200)", mid)
        self.assertNotIn(NEW_HOST, mid)
        self.assertNotIn(RELAY_TOKEN, mid)

        # 4) 같은 시각(NOW+5)의 바로 다음 사이클에 15분 대기 없이 POST /metrics 가 나간다.
        summary2 = w.run_once(poll_telegram=False)
        self.assertIn("status_metrics", summary2["modules"])
        self.assertTrue(summary2["modules"]["status_metrics"]["ok"])
        self.assertEqual(len(self.world.metrics), 2)
        post = self.world.metrics[-1]
        self.assertEqual(post["method"], "POST")
        self.assertEqual(post["url"], NEW_RELAY_URL + "/metrics")
        self.assertEqual(post["headers"]["Authorization"], f"Bearer {RELAY_TOKEN}")
        self.assertIs(w.state["modules"]["status_metrics"]["last_push_ok"], True)
        self.assertEqual(w.state["modules"]["status_metrics"]["last_http_status"], 200)
        self.assertEqual(w.state["last_run"]["status_metrics"], NOW + 5)

        # 5) push 뒤 /status 1줄 진단: RELAY_URL 출처 + OK (HTTP 200) + 비밀값·URL 원문 없음
        text = w.status_text()
        self.assertEqual(text.count("📊 S21 지표 위젯"), 1)
        self.assertIn("📊 S21 지표 위젯 — 900초마다 POST /metrics · relay_url 설정됨 (RELAY_URL) · "
                      "token 설정됨 · 마지막 전송: OK (HTTP 200) · 티커 120자", text)
        self.assertNotIn(NEW_HOST, text)
        self.assertNotIn(OLD_RELAY_URL, text)
        self.assertNotIn(RELAY_TOKEN, text)
        self.assertNotIn(RELAY_TOKEN[:8], text)

        # 6) 그 다음 틱은 원래 주기(900초)를 다시 지킨다.
        self.now = NOW + 6
        summary3 = w.run_once(poll_telegram=False)
        self.assertNotIn("status_metrics", summary3["modules"])
        self.assertEqual(len(self.world.metrics), 2)

        # 로그·전송·상태 어디에도 URL·토큰 원문 없음
        haystack = "\n".join(self.logs) + "\n" + "\n".join(self.sends()) + "\n" + "\n".join(w.emitted)
        state_path = self.base / "state.json"
        if state_path.exists():
            haystack += "\n" + state_path.read_text(encoding="utf-8")
        self.assertNotIn(RELAY_TOKEN, haystack)
        self.assertNotIn(RELAY_TOKEN[:8], haystack)
        self.assertNotIn(NEW_HOST, haystack)

    def test_setrelay_with_metrics_suffix_pushes_single_metrics_path(self):
        w = self.build()
        self.now = NOW - 1000                                   # 첫 틱 전: last_run 없음 → 곧장 due
        w.run_once(poll_telegram=False)                         # OLD 로 1회 push, last_run = NOW-1000
        self.assertEqual(len(self.world.metrics), 1)
        self.now = NOW - 995                                    # 900초 전 → 아직 due 아님
        self.assertNotIn("status_metrics", w.run_once(poll_telegram=False)["modules"])

        self.world.batches.append([update(21, f"/setrelay {NEW_RELAY_URL}/metrics")])
        self.assertEqual(w.poll_telegram(timeout=0), 1)
        self.assertEqual(self.sends()[-1], "✅ RELAY_URL 저장 완료 (다음 사이클에 바로 push)")
        self.assertIn(f"RELAY_URL={NEW_RELAY_URL}\n", self.env_path.read_text(encoding="utf-8"))
        self.assertNotIn("/metrics\n", self.env_path.read_text(encoding="utf-8"))

        summary = w.run_once(poll_telegram=False)
        self.assertIn("status_metrics", summary["modules"])
        self.assertEqual(len(self.world.metrics), 2)
        self.assertEqual(self.world.metrics[-1]["url"], NEW_RELAY_URL + "/metrics")   # /metrics/metrics 아님

    def test_setrelay_with_trailing_slash_pushes_without_double_slash(self):
        w = self.build()
        self.world.batches.append([update(22, f"/setrelay {NEW_RELAY_URL}/")])
        self.assertEqual(w.poll_telegram(timeout=0), 1)
        self.assertEqual(w.env.get("RELAY_URL"), NEW_RELAY_URL)
        summary = w.run_once(poll_telegram=False)
        self.assertIn("status_metrics", summary["modules"])
        self.assertEqual(self.world.metrics[-1]["url"], NEW_RELAY_URL + "/metrics")

    def test_setrelay_when_status_metrics_disabled_reports_off_without_push(self):
        config = make_config({"enabled": False, "interval_seconds": 900})
        w = self.build(config=config)
        self.world.batches.append([update(23, f"/setrelay {NEW_RELAY_URL}")])
        self.assertEqual(w.poll_telegram(timeout=0), 1)
        reply = self.sends()[-1]
        self.assertEqual(reply, "✅ RELAY_URL 저장 완료 (지표 위젯 꺼짐(/flag 로 켜기))")
        self.assertNotIn("다음 사이클에 바로 push", reply)
        self.assertEqual(w.env.get("RELAY_URL"), NEW_RELAY_URL)
        self.assertEqual(w.modules["status_metrics"].env.get("RELAY_URL"), NEW_RELAY_URL)
        summary = w.run_once(poll_telegram=False)
        self.assertNotIn("status_metrics", summary["modules"])
        self.assertEqual(self.world.metrics, [])
        self.assertIn("relay_url 설정됨 (RELAY_URL)", w.status_text())

    def test_setrelay_with_missing_relay_token_next_tick_records_missing_token(self):
        self.env_path.write_text(ORIGINAL_ENV.replace(f"RELAY_TOKEN={RELAY_TOKEN}\n", ""),
                                 encoding="utf-8")
        os.chmod(self.env_path, 0o600)
        w = self.build()
        summary0 = w.run_once(poll_telegram=False)
        self.assertEqual(self.world.metrics, [])                 # 토큰 없음 → 네트워크 0회
        self.assertEqual(w.state["modules"]["status_metrics"]["last_error"], "missing_token")
        self.assertEqual(w.state["last_run"]["status_metrics"], NOW)

        self.now = NOW + 5
        self.world.batches.append([update(24, f"/setrelay {NEW_RELAY_URL}")])
        self.assertEqual(w.poll_telegram(timeout=0), 1)
        self.assertIn("다음 사이클에 바로 push", self.sends()[-1])
        self.assertNotIn("status_metrics", w.state.get("last_run", {}))
        summary1 = w.run_once(poll_telegram=False)
        self.assertIn("status_metrics", summary1["modules"])   # 예약 초기화 → due
        self.assertEqual(self.world.metrics, [])                 # 여전히 토큰 없음
        self.assertEqual(w.state["modules"]["status_metrics"]["last_error"], "missing_token")
        self.assertIn("relay_url 설정됨 (RELAY_URL)", w.status_text())

    def test_setrelay_with_config_relay_url_warns_config_priority(self):
        config = make_config({"enabled": True, "interval_seconds": 900, "relay_url": OLD_RELAY_URL})
        w = self.build(config=config)
        w.run_once(poll_telegram=False)
        self.assertEqual(self.world.metrics[-1]["url"], OLD_RELAY_URL + "/metrics")
        self.now = NOW + 5
        self.world.batches.append([update(25, f"/setrelay {NEW_RELAY_URL}")])
        self.assertEqual(w.poll_telegram(timeout=0), 1)
        reply = self.sends()[-1]
        self.assertEqual(reply, "✅ RELAY_URL 저장 완료 (다음 사이클에 바로 push · ⚠️ config relay_url 우선)")
        self.assertEqual(w.env.get("RELAY_URL"), NEW_RELAY_URL)
        summary = w.run_once(poll_telegram=False)
        self.assertIn("status_metrics", summary["modules"])
        self.assertEqual(self.world.metrics[-1]["url"], OLD_RELAY_URL + "/metrics")  # config 우선
        self.assertIn("relay_url 설정됨 (config)", w.status_text())

    def test_setrelay_uses_configured_allow_hosts(self):
        config = make_config({"enabled": True, "interval_seconds": 900,
                              "allow_hosts": ["relay.example.com"]})
        w = self.build(config=config)
        self.world.batches.append([update(26, f"/setrelay {NEW_RELAY_URL}")])
        self.assertEqual(w.poll_telegram(timeout=0), 1)
        reply = self.sends()[-1]
        self.assertTrue(reply.startswith("❌ relay URL 거부"), reply)
        self.assertIn("허용되지 않은 호스트입니다 (relay.example.com 만 허용)", reply)
        self.assertNotIn("RELAY_URL", w.env)
        self.assertNotIn("RELAY_URL", self.env_path.read_text(encoding="utf-8"))

        self.world.batches.append([update(27, "/setrelay https://relay.example.com")])
        self.assertEqual(w.poll_telegram(timeout=0), 1)
        self.assertEqual(self.sends()[-1], "✅ RELAY_URL 저장 완료 (다음 사이클에 바로 push)")
        self.assertEqual(w.env.get("RELAY_URL"), "https://relay.example.com")
        self.assertIn("RELAY_URL=https://relay.example.com\n", self.env_path.read_text(encoding="utf-8"))

    def test_setrelay_broken_status_metrics_config_falls_back_to_default_allow_hosts(self):
        config = make_config({"enabled": True, "interval_seconds": 5})   # 범위 밖 → ModuleConfigError
        w = self.build(config=config)
        self.world.batches.append([update(28, f"/setrelay {NEW_RELAY_URL}/")])
        self.assertEqual(w.poll_telegram(timeout=0), 1)
        self.assertEqual(self.sends()[-1], "✅ RELAY_URL 저장 완료 (다음 사이클에 바로 push)")
        self.assertEqual(w.env.get("RELAY_URL"), NEW_RELAY_URL)

        # 기본 allow_hosts 로 여전히 deny: http · 타 호스트
        self.world.batches.append([update(29, f"/setrelay http://{NEW_HOST}")])
        self.assertEqual(w.poll_telegram(timeout=0), 1)
        self.assertEqual(self.sends()[-1], "❌ relay URL 거부 — https:// 여야 합니다")
        self.assertEqual(w.env.get("RELAY_URL"), NEW_RELAY_URL)


if __name__ == "__main__":
    unittest.main()

"""/status 지표 위젯 진단 1줄 + `/setkey relay <RELAY_TOKEN>` 테스트.

- `/status` (`worker.status_text()`) 끝에 `📊 S21 지표 위젯 — ...` 진단 1줄이 정확히 1줄 붙는다:
  relay_url 출처(config|RELAY_URL|WORKER_BASE_URL)·token 설정됨/미설정·마지막 전송 OK/실패 코드만 표시하고
  토큰·relay_url 원문은 절대 노출하지 않는다. 설정이 깨져도 /status 는 죽지 않는다(진단 오류 1줄).
- `/setkey relay <RELAY_TOKEN>`: PR #94 `setkey openrouter` 와 같은 서비스 키 패턴 —
  0o600 원자 저장(.env.bak 0600·임시 파일 없음)·원문 메시지 삭제·마스킹·기존 키/줄 보존.
- `/setkey relay` 직후 hot-reload: `worker.env["RELAY_TOKEN"]` + `status_metrics.env` 사본이 즉시 갱신되고
  `state.last_run["status_metrics"]` 예약이 비워져 **다음 사이클에 곧바로** `POST /metrics` 가 나간다(15분 대기 없음).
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
from modules import status_metrics as sm
from security import SecretRedactor, collect_env_secrets
from storage import parse_env_file
from worker import Worker

TOKEN = "123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi"
CHAT_ID = "777001"
NOW = 1_800_000_000.0
RELAY_URL = "https://kkabi-remote-web-relay.example.workers.dev"
RELAY_HOST = "kkabi-remote-web-relay.example.workers.dev"
RELAY_TOKEN = "relay-token-0123456789abcdefXY"      # 합성 토큰 (실제 아님)
RELAY_TOKEN_OLD = "relay-old-token-0000000000000000"
GEMINI_KEY = "AIza" + "x" * 35
KAKAO_KEY = "kakao-rest-key-0123456789abcdef"

ORIGINAL_ENV = (
    "# s21-worker env\n"
    f"TELEGRAM_BOT_TOKEN={TOKEN}\n"
    f"TELEGRAM_CHAT_ID={CHAT_ID}\n"
    f"WORKER_BASE_URL={RELAY_URL}\n"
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
        self.delete_ok = True

    def handler(self, method, url, headers, body, timeout):
        parsed = urlparse.urlsplit(url)
        if "api.telegram.org" in parsed.netloc:
            action = parsed.path.rsplit("/", 1)[-1]
            self.telegram.append({"action": action, "body": body})
            if action == "getUpdates":
                batch = self.batches.pop(0) if self.batches else []
                return fakes.json_response({"ok": True, "result": batch})
            if action == "sendMessage":
                return fakes.json_response({"ok": True, "result": {"message_id": 1}})
            if action == "deleteMessage":
                if self.delete_ok:
                    return fakes.json_response({"ok": True, "result": True})
                return fakes.json_response({"ok": False, "description": "nope"}, status=400)
            return fakes.json_response({"ok": False}, status=404)
        if parsed.netloc.endswith(".workers.dev") and parsed.path == "/metrics":
            self.metrics.append({"method": method, "url": url,
                                 "headers": dict(headers or {}), "body": body})
            return fakes.json_response(None, status=self.metrics_status)
        raise AssertionError(f"unexpected request: {method} {url}")

    def sends(self):
        return [r["body"]["text"] for r in self.telegram if r["action"] == "sendMessage"]

    def deletes(self):
        return [r["body"] for r in self.telegram if r["action"] == "deleteMessage"]


# --------------------------------------------------------------------------- /status 진단 1줄


class StatusTextDiagTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.logs = []
        self.now = NOW
        self.env_path = self.base / ".env"
        self.env_path.write_text("", encoding="utf-8")
        os.chmod(self.env_path, 0o600)

    def tearDown(self):
        self.tmp.cleanup()

    def build(self, config=None, env=None, world=None, modules=None):
        self.world = world or World()
        return Worker(config or make_config(), env if env is not None else {}, self.base,
                      env_path=self.env_path, modules=modules,
                      transport=fakes.FakeTransport(self.world.handler),
                      now_fn=lambda: self.now, resolver=fakes.public_resolver,
                      log=self.logs.append)

    def test_status_shows_one_diag_line_after_successful_push_without_secret_or_url(self):
        env = {"WORKER_BASE_URL": RELAY_URL + "/", "RELAY_TOKEN": RELAY_TOKEN}
        w = self.build(env=env)
        summary = w.run_once(poll_telegram=False)
        self.assertTrue(summary["modules"]["status_metrics"]["ok"])
        self.assertEqual(len(self.world.metrics), 1)
        text = w.status_text()
        self.assertEqual(text.count("📊 S21 지표 위젯"), 1)
        self.assertIn("📊 S21 지표 위젯 — 900초마다 POST /metrics · relay_url 설정됨 (WORKER_BASE_URL) · "
                      "token 설정됨 · 마지막 전송: OK (HTTP 200) · 티커 360자", text)
        # 비밀값·URL 원문은 절대 노출하지 않는다.
        self.assertNotIn(RELAY_TOKEN, text)
        self.assertNotIn(RELAY_TOKEN[:8], text)
        self.assertNotIn(RELAY_URL, text)
        self.assertNotIn(RELAY_HOST, text)

    def test_status_diag_shows_missing_relay_url_token_and_no_push_yet_when_disabled(self):
        config = make_config({"enabled": False, "interval_seconds": 900})
        w = self.build(config=config, env={})
        text = w.status_text()
        self.assertEqual(text.count("📊 S21 지표 위젯"), 1)
        self.assertIn("📊 S21 지표 위젯 — 900초마다 POST /metrics · relay_url 미설정 · "
                      "token 미설정 · 마지막 전송: 아직 없음 · 티커 360자", text)

    def test_status_diag_shows_config_source_and_failure_code_without_leaking(self):
        config = make_config({"enabled": True, "interval_seconds": 900, "relay_url": RELAY_URL})
        self.world = World()
        self.world.metrics_status = 401
        w = self.build(config=config, env={"RELAY_TOKEN": RELAY_TOKEN}, world=self.world)
        w.run_once(poll_telegram=False)
        self.assertEqual(len(self.world.metrics), 1)
        text = w.status_text()
        self.assertEqual(text.count("📊 S21 지표 위젯"), 1)
        self.assertIn("relay_url 설정됨 (config)", text)
        self.assertIn("token 설정됨", text)
        self.assertIn("마지막 전송: 실패 (http_401)", text)
        self.assertNotIn(RELAY_TOKEN, text)
        self.assertNotIn(RELAY_TOKEN[:8], text)
        self.assertNotIn(RELAY_URL, text)
        self.assertNotIn(RELAY_HOST, text)

    def test_status_diag_shows_missing_token_code_when_relay_url_present(self):
        env = {"RELAY_URL": RELAY_URL}
        w = self.build(env=env)
        w.run_once(poll_telegram=False)
        text = w.status_text()
        self.assertIn("relay_url 설정됨 (RELAY_URL)", text)
        self.assertIn("token 미설정", text)
        self.assertIn("마지막 전송: 실패 (missing_token)", text)

    def test_status_diag_invalid_config_does_not_break_status(self):
        config = make_config({"enabled": True, "interval_seconds": 5})
        w = self.build(config=config, env={"RELAY_TOKEN": RELAY_TOKEN})
        text = w.status_text()
        self.assertIn("📊 S21 지표 위젯 — 진단 오류(ModuleConfigError)", text)
        self.assertNotIn(RELAY_TOKEN, text)
        self.assertNotIn(RELAY_TOKEN[:8], text)

    def test_status_without_status_metrics_module_has_no_diag_line(self):
        w = self.build(config=make_config(telegram=False), modules={})
        text = w.status_text()
        self.assertIn("s21-worker v", text)
        self.assertNotIn("📊 S21 지표 위젯", text)


# --------------------------------------------------------------------------- /setkey relay (텔레그램 흐름)


class SetKeyRelayTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.env_path = self.base / ".env"
        self.env_path.write_text(ORIGINAL_ENV, encoding="utf-8")
        os.chmod(self.env_path, 0o644)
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

    def deletes(self):
        return self.world.deletes()

    def env_text(self):
        return self.env_path.read_text(encoding="utf-8")

    def assert_no_key_leak(self, key, worker=None):
        haystack = "\n".join(self.logs) + "\n" + "\n".join(self.sends())
        state_path = self.base / "state.json"
        if state_path.exists():
            haystack += "\n" + state_path.read_text(encoding="utf-8")
        if worker is not None:
            haystack += "\n" + "\n".join(worker.emitted)
        self.assertNotIn(key, haystack)
        self.assertNotIn(key[:8], haystack)

    # ------------------------------------------------------------------ 모듈 계약

    def test_setkey_relay_constants_and_parse(self):
        self.assertEqual(setkey.SERVICE_ENV_KEYS["relay"], "RELAY_TOKEN")
        self.assertEqual(setkey.RELAY_ENV_KEY, "RELAY_TOKEN")
        self.assertIn("relay", setkey.SERVICE_PROVIDERS_TEXT)
        self.assertIn("relay: /setkey relay <RELAY_TOKEN>", setkey.USAGE_TEXT)
        req = setkey.parse_setkey_args(f"Relay {RELAY_TOKEN}")
        self.assertEqual((req.action, req.provider, req.model), ("set", "relay", None))
        self.assertEqual(setkey.SERVICE_REPLY["relay"][0], "Relay")

    # ------------------------------------------------------------------ 정상 저장

    def test_setkey_relay_saves_env_0600_and_keeps_other_lines(self):
        w = self.build()
        self.assertEqual(self.poll(w, [update(10, f"/setkey relay {RELAY_TOKEN}")]), 1)
        reply = self.sends()[0]
        self.assertIn("✅ Relay 키 설정 완료", reply)
        self.assertIn("지표 위젯(/metrics) push 사용 가능", reply)
        self.assertIn(f"키 길이 {len(RELAY_TOKEN)}자", reply)
        self.assertIn("다음 사이클에 바로 push", reply)
        self.assertIn("원본 메시지 삭제 완료", reply)
        self.assertNotIn(RELAY_TOKEN, reply)
        self.assertNotIn(RELAY_TOKEN[:8], reply)
        self.assertEqual(self.deletes(), [{"chat_id": CHAT_ID, "message_id": 10}])
        text = self.env_text()
        self.assertIn(f"RELAY_TOKEN={RELAY_TOKEN}", text)
        for line in ("# s21-worker env", f"TELEGRAM_BOT_TOKEN={TOKEN}", f"TELEGRAM_CHAT_ID={CHAT_ID}",
                     f"WORKER_BASE_URL={RELAY_URL}", f"KAKAO_REST_API_KEY={KAKAO_KEY}",
                     "LLM_PROVIDER=\n", "LLM_API_KEY=\n", "# trailing comment"):
            self.assertIn(line, text)
        self.assertNotIn("LLM_API_KEY=" + RELAY_TOKEN, text)
        self.assertEqual(stat.S_IMODE(os.stat(self.env_path).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(self.base / ".env.bak").st_mode), 0o600)
        self.assertEqual([p.name for p in self.base.iterdir() if ".tmp." in p.name], [])
        self.assertEqual(w.env.get("RELAY_TOKEN"), RELAY_TOKEN)
        # status_metrics 모듈의 env 사본도 즉시 최신화(hot-reload)
        self.assertEqual(w.modules["status_metrics"].env.get("RELAY_TOKEN"), RELAY_TOKEN)
        self.assertEqual(w.modules["status_metrics"].env.get("KAKAO_REST_API_KEY"), KAKAO_KEY)
        # 새 토큰은 redactor 가 즉시 가린다.
        self.assertNotIn(RELAY_TOKEN, w.redactor.redact(f"x {RELAY_TOKEN} y"))
        self.assert_no_key_leak(RELAY_TOKEN, w)

    def test_setkey_relay_updates_existing_line(self):
        self.env_path.write_text(ORIGINAL_ENV + f"RELAY_TOKEN={RELAY_TOKEN_OLD}\n", encoding="utf-8")
        w = self.build()
        self.poll(w, [update(11, f"/setkey relay {RELAY_TOKEN}")])
        text = self.env_text()
        self.assertIn(f"RELAY_TOKEN={RELAY_TOKEN}", text)
        self.assertNotIn(RELAY_TOKEN_OLD, text)
        self.assertEqual(text.count("RELAY_TOKEN="), 1)
        self.assertEqual(stat.S_IMODE(os.stat(self.env_path).st_mode), 0o600)

    # ------------------------------------------------------------------ 마스킹

    def test_setkey_status_masks_relay_token(self):
        w = self.build()
        self.poll(w, [update(30, f"/setkey relay {RELAY_TOKEN}")])
        self.poll(w, [update(31, "/setkey status")])
        status_text = self.sends()[-1]
        self.assertIn("Relay: configured ****" + RELAY_TOKEN[-4:], status_text)
        self.assertNotIn(RELAY_TOKEN, status_text)
        self.assertNotIn(RELAY_TOKEN[:8], status_text)
        self.assertEqual(status_text.count("not configured"), 3)   # LLM 3종 계약 유지
        self.assert_no_key_leak(RELAY_TOKEN, w)

    def test_setkey_status_missing_relay_shows_guide(self):
        w = self.build()
        self.poll(w, [update(32, "/setkey status")])
        status_text = self.sends()[-1]
        self.assertIn("Relay: 미설정 (/setkey relay <RELAY_TOKEN>)", status_text)
        self.assertEqual(status_text.count("not configured"), 3)

    def test_setkey_usage_is_still_two_lines_and_mentions_relay(self):
        w = self.build()
        self.poll(w, [update(33, "/setkey")])
        reply = self.sends()[0]
        self.assertEqual(len(reply.splitlines()), 2)
        self.assertIn("relay: /setkey relay <RELAY_TOKEN>", reply)
        self.assertNotIn(RELAY_TOKEN, reply)

    def test_secret_redactor_masks_relay_token(self):
        red = SecretRedactor([RELAY_TOKEN])
        self.assertNotIn(RELAY_TOKEN, red.redact(f"value {RELAY_TOKEN} end"))
        self.assertEqual(collect_env_secrets({"RELAY_TOKEN": RELAY_TOKEN}), [RELAY_TOKEN])
        self.assertEqual(collect_env_secrets({"RELAY_TOKEN": RELAY_TOKEN, "RELAY_URL": RELAY_URL}),
                         [RELAY_TOKEN])

    # ------------------------------------------------------------------ 거부

    def test_setkey_relay_rejects_extra_model_arg_and_bad_format(self):
        cases = [
            f"/setkey relay {RELAY_TOKEN} extra-model",
            "/setkey relay",
            "/setkey relay ",
            f"/setkey relay {RELAY_TOKEN}\nGITHUB_TOKEN=evil",
            f"/setkey relay {RELAY_TOKEN}\x00",
            '/setkey relay "fake key"',
            "/setkey relay bad?key",
            "/setkey relay " + "a" * (setkey.MAX_KEY_LENGTH + 1),
        ]
        for index, command in enumerate(cases):
            with self.subTest(command=command):
                self.env_path.write_text(ORIGINAL_ENV, encoding="utf-8")
                self.world = World()
                w = self.build()
                self.poll(w, [update(40 + index, command)])
                self.assertEqual(self.env_text(), ORIGINAL_ENV)
                self.assertNotIn("RELAY_TOKEN", w.env)
                reply = self.sends()[0]
                self.assertTrue(reply.startswith("❌"), reply)
                self.assertNotIn(RELAY_TOKEN, reply)
                self.assertNotIn(RELAY_TOKEN[:8], "\n".join(self.logs))
                self.assertEqual(len(self.deletes()), 1)

    def test_setkey_relay_unauthorized_chat_id_rejected(self):
        w = self.build()
        self.poll(w, [update(70, f"/setkey relay {RELAY_TOKEN}", chat_id="999")])
        self.assertEqual(self.sends(), [])
        self.assertEqual(self.deletes(), [])
        self.assertEqual(self.env_text(), ORIGINAL_ENV)
        reply = w.handle_setkey_message(f"relay {RELAY_TOKEN}",
                                        {"message_id": 5, "chat": {"id": 999}})
        self.assertIn("⛔", reply)
        self.assertEqual(self.deletes(), [])
        self.assertEqual(self.env_text(), ORIGINAL_ENV)
        self.assertNotIn("RELAY_TOKEN", w.env)
        self.assertNotIn(RELAY_TOKEN, reply)

    def test_delete_failure_still_saves_relay_without_leak(self):
        self.world.delete_ok = False
        w = self.build()
        self.poll(w, [update(80, f"/setkey relay {RELAY_TOKEN}")])
        reply = self.sends()[0]
        self.assertIn("메시지 삭제 실패 — 직접 삭제 권장", reply)
        self.assertNotIn(RELAY_TOKEN, reply)
        self.assertIn(f"RELAY_TOKEN={RELAY_TOKEN}", self.env_text())
        self.assertEqual(stat.S_IMODE(os.stat(self.env_path).st_mode), 0o600)
        self.assertIn("setkey: source message deletion failed", "\n".join(self.logs))
        self.assert_no_key_leak(RELAY_TOKEN, w)


# --------------------------------------------------------------------------- /setkey relay → 다음 틱 즉시 push


class SetKeyRelayWorkerWiringTests(unittest.TestCase):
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

    def test_setkey_relay_env_hot_reload_and_next_tick_pushes_immediately(self):
        w = self.build()                       # status_metrics ON · relay_url 은 WORKER_BASE_URL 폴백
        self.assertEqual(w.modules["status_metrics"].env.get("RELAY_TOKEN"), None)
        self.assertIsNot(w.modules["status_metrics"].env, w.env)

        # 1) 토큰 없이 첫 사이클: 네트워크 0회, missing_token 기록, last_run 이 NOW 로 찍힌다.
        summary0 = w.run_once(poll_telegram=False)
        self.assertIn("status_metrics", summary0["modules"])
        self.assertEqual(self.world.metrics, [])
        self.assertEqual(w.state["modules"]["status_metrics"]["last_error"], "missing_token")
        self.assertIs(w.state["modules"]["status_metrics"]["last_push_ok"], False)
        self.assertEqual(w.state["last_run"]["status_metrics"], NOW)

        # 2) 5초 뒤(900초 interval 한참 전)에는 due 가 아니다.
        self.now = NOW + 5
        summary1 = w.run_once(poll_telegram=False)
        self.assertNotIn("status_metrics", summary1["modules"])
        self.assertEqual(self.world.metrics, [])

        # 3) 텔레그램 /setkey relay <token>
        self.world.batches.append([update(20, f"/setkey relay {RELAY_TOKEN}")])
        self.assertEqual(w.poll_telegram(timeout=0), 1)
        reply = self.sends()[-1]
        self.assertIn("✅ Relay 키 설정 완료", reply)
        self.assertIn("다음 사이클에 바로 push", reply)
        self.assertNotIn(RELAY_TOKEN, reply)
        self.assertNotIn(RELAY_TOKEN[:8], reply)

        # .env 0o600 원자 저장 + worker.env + status_metrics.env 사본 모두 즉시 반영
        self.assertIn(f"RELAY_TOKEN={RELAY_TOKEN}", self.env_path.read_text(encoding="utf-8"))
        self.assertEqual(stat.S_IMODE(os.stat(self.env_path).st_mode), 0o600)
        self.assertEqual(w.env.get("RELAY_TOKEN"), RELAY_TOKEN)
        self.assertEqual(w.modules["status_metrics"].env.get("RELAY_TOKEN"), RELAY_TOKEN)
        self.assertEqual(w.modules["status_metrics"].env.get("WORKER_BASE_URL"), RELAY_URL)
        # 다음 실행 예약(last_run)이 비워졌다 → 아직 900초가 지나지 않아도 due.
        self.assertNotIn("status_metrics", w.state.get("last_run", {}))
        # push 전 /status 진단: 토큰은 이제 설정됨, 마지막 전송은 직전 실패 코드.
        mid = w.status_text()
        self.assertIn("relay_url 설정됨 (WORKER_BASE_URL)", mid)
        self.assertIn("token 설정됨", mid)
        self.assertIn("마지막 전송: 실패 (missing_token)", mid)
        self.assertNotIn(RELAY_TOKEN, mid)
        self.assertNotIn(RELAY_URL, mid)

        # 4) 같은 시각(NOW+5)의 바로 다음 사이클에 15분 대기 없이 첫 push 가 나간다.
        summary2 = w.run_once(poll_telegram=False)
        self.assertIn("status_metrics", summary2["modules"])
        self.assertTrue(summary2["modules"]["status_metrics"]["ok"])
        self.assertEqual(len(self.world.metrics), 1)
        post = self.world.metrics[0]
        self.assertEqual(post["method"], "POST")
        self.assertEqual(post["url"], RELAY_URL + "/metrics")
        self.assertEqual(post["headers"]["Authorization"], f"Bearer {RELAY_TOKEN}")
        self.assertIs(w.state["modules"]["status_metrics"]["last_push_ok"], True)
        self.assertEqual(w.state["modules"]["status_metrics"]["last_http_status"], 200)
        self.assertEqual(w.state["last_run"]["status_metrics"], NOW + 5)

        # 5) push 뒤 /status 1줄 진단: 성공 코드 + 비밀값·URL 원문 없음
        text = w.status_text()
        self.assertEqual(text.count("📊 S21 지표 위젯"), 1)
        self.assertIn("📊 S21 지표 위젯 — 900초마다 POST /metrics · relay_url 설정됨 (WORKER_BASE_URL) · "
                      "token 설정됨 · 마지막 전송: OK (HTTP 200) · 티커 360자", text)
        self.assertNotIn(RELAY_TOKEN, text)
        self.assertNotIn(RELAY_TOKEN[:8], text)
        self.assertNotIn(RELAY_URL, text)
        self.assertNotIn(RELAY_HOST, text)

        # 6) 그 다음 틱은 원래 주기(900초)를 다시 지킨다.
        self.now = NOW + 6
        summary3 = w.run_once(poll_telegram=False)
        self.assertNotIn("status_metrics", summary3["modules"])
        self.assertEqual(len(self.world.metrics), 1)

        # 로그·전송·상태 어디에도 토큰 원문 없음
        haystack = "\n".join(self.logs) + "\n" + "\n".join(self.sends()) + "\n" + "\n".join(w.emitted)
        state_path = self.base / "state.json"
        if state_path.exists():
            haystack += "\n" + state_path.read_text(encoding="utf-8")
        self.assertNotIn(RELAY_TOKEN, haystack)
        self.assertNotIn(RELAY_TOKEN[:8], haystack)

    def test_setkey_relay_when_status_metrics_disabled_reports_off_without_push(self):
        config = make_config({"enabled": False, "interval_seconds": 900})
        w = self.build(config=config)
        self.world.batches.append([update(21, f"/setkey relay {RELAY_TOKEN}")])
        self.assertEqual(w.poll_telegram(timeout=0), 1)
        reply = self.sends()[-1]
        self.assertIn("✅ Relay 키 설정 완료", reply)
        self.assertIn("지표 위젯 꺼짐(/flag 로 켜기)", reply)
        self.assertNotIn("다음 사이클에 바로 push", reply)
        self.assertEqual(w.env.get("RELAY_TOKEN"), RELAY_TOKEN)
        self.assertEqual(w.modules["status_metrics"].env.get("RELAY_TOKEN"), RELAY_TOKEN)
        summary = w.run_once(poll_telegram=False)
        self.assertNotIn("status_metrics", summary["modules"])
        self.assertEqual(self.world.metrics, [])
        self.assertIn("token 설정됨", w.status_text())

    def test_setkey_relay_does_not_touch_llm_key_or_other_service_keys(self):
        self.env_path.write_text(
            ORIGINAL_ENV.replace("LLM_PROVIDER=\n", "LLM_PROVIDER=gemini\n")
                        .replace("LLM_API_KEY=\n", f"LLM_API_KEY={GEMINI_KEY}\n")
                        + "OPENROUTER_API_KEY=sk-or-v1-existing0123456789\n",
            encoding="utf-8")
        w = self.build()
        self.world.batches.append([update(22, f"/setkey relay {RELAY_TOKEN}")])
        self.assertEqual(w.poll_telegram(timeout=0), 1)
        text = self.env_path.read_text(encoding="utf-8")
        self.assertIn(f"LLM_API_KEY={GEMINI_KEY}", text)
        self.assertIn("LLM_PROVIDER=gemini", text)
        self.assertIn("OPENROUTER_API_KEY=sk-or-v1-existing0123456789", text)
        self.assertIn(f"RELAY_TOKEN={RELAY_TOKEN}", text)
        self.assertEqual(w.env.get("LLM_API_KEY"), GEMINI_KEY)
        self.assertEqual(w.modules["status_metrics"].env.get("LLM_API_KEY"), GEMINI_KEY)
        self.assertIsNotNone(w.llm_client)

    def test_status_metrics_worker_after_relay_setkey_with_config_relay_url(self):
        config = make_config({"enabled": True, "interval_seconds": 900, "relay_url": RELAY_URL})
        w = self.build(config=config)
        self.world.batches.append([update(23, f"/setkey relay {RELAY_TOKEN}")])
        self.assertEqual(w.poll_telegram(timeout=0), 1)
        summary = w.run_once(poll_telegram=False)
        self.assertIn("status_metrics", summary["modules"])
        self.assertEqual(len(self.world.metrics), 1)
        self.assertEqual(self.world.metrics[0]["url"], RELAY_URL + "/metrics")
        text = w.status_text()
        self.assertIn("relay_url 설정됨 (config)", text)
        self.assertIn("마지막 전송: OK (HTTP 200)", text)
        self.assertNotIn(RELAY_URL, text)
        self.assertNotIn(RELAY_TOKEN, text)


if __name__ == "__main__":
    unittest.main()

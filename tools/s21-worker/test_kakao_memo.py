"""modules/kakao_memo.py · `/setkey kakao_memo` · 텔레그램 `/memo` 테스트.

- 템플릿: object_type=text · 200자 안전 절단(줄바꿈 보존) · 공개 https:// 링크만 허용(비공개/javascript 차단)
- 전송: 가짜 transport 기반 HTTP 401/403(-402)/429(-10)/timeout/network/bad response 분류 · 토큰 비노출
- 401 → 1회 자동 리프레시(kauth.kakao.com) 후 재전송 성공 · 2번째 401 은 재갱신 없이 UNAUTHORIZED
- NO_TOKEN 무호출 · `/setkey kakao_memo`·`kakao_memo_refresh` 0600 저장·마스킹 상태
- `/memo` 수동 명령·인가 가드·빈 인자 사용법 1줄 · 라이브 worker.lock 미접촉
"""

from __future__ import annotations

import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, List
from urllib import parse as urlparse

import fakes
import instance_lock
import setkey
import telegram_bot
from modules.base import ModuleConfigError
from modules.formatting import make_redactor
from modules.kakao_memo import (
    ACCESS_TOKEN_ENV,
    ALLOWED_HOSTS,
    DEFAULT_BUTTON_TITLE,
    DEFAULT_SEND_TIMEOUT_SECONDS,
    DEFAULT_WEB_URL,
    GUIDE_MISSING_TOKEN,
    KAKAO_MEMO_SEND_URL,
    KAKAO_TOKEN_URL,
    MAX_TEXT_CHARS,
    REFRESH_TOKEN_ENV,
    REST_API_KEY_ENV,
    USAGE_TEXT,
    KakaoMemoError,
    KakaoMemoModule,
    build_text_template,
    load_module_config,
    public_https_url,
    refresh_access_token,
    send_memo,
    send_memo_text,
)
from security import SecretRedactor
from storage import parse_env_file
from worker import Worker

HERE = Path(__file__).resolve().parent

TOKEN = "123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi"
CHAT_ID = "555"

ACCESS_TOKEN = "memoAccessTok1234567890abcdefABCDEF"
ACCESS_TOKEN_2 = "memoNewAccessTok0987654321zyxwvutGFED"
REFRESH_TOKEN = "memoRefreshTok1234567890abcdefXYZ"
REFRESH_TOKEN_2 = "memoRefreshTokRotated0987654321abcQRS"
REST_KEY = "restApiKey1234567890abcdef1234567890abcd"
CLIENT_SECRET = "memoClientSecret0987654321abcd"


def update(update_id: int, text: str, chat_id=CHAT_ID):
    return {"update_id": update_id,
            "message": {"message_id": update_id,
                        "chat": {"id": int(chat_id) if str(chat_id).isdigit() else chat_id},
                        "text": text}}


def parse_template(body: Any) -> Dict[str, Any]:
    form = urlparse.parse_qs(str(body or ""))
    return json.loads(form["template_object"][0])


class TemplateTests(unittest.TestCase):
    def test_build_text_template_basic_and_preserves_newlines(self):
        template = build_text_template("첫째줄\n둘째줄\n\n셋째줄", resolver=fakes.public_resolver)
        self.assertEqual(template["object_type"], "text")
        self.assertEqual(template["text"], "첫째줄\n둘째줄\n\n셋째줄")
        self.assertEqual(template["link"], {"web_url": DEFAULT_WEB_URL,
                                            "mobile_web_url": DEFAULT_WEB_URL})
        self.assertEqual(template["button_title"], DEFAULT_BUTTON_TITLE)

    def test_crlf_and_control_chars_normalized(self):
        template = build_text_template("a\r\nb\tc\x00d", resolver=fakes.public_resolver)
        self.assertEqual(template["text"], "a\nb c d")
        with self.assertRaises(KakaoMemoError) as ctx:
            build_text_template("   \n  ", resolver=fakes.public_resolver)
        self.assertEqual(ctx.exception.code, "EMPTY_TEXT")

    def test_long_text_truncated_to_200_chars_and_keeps_newline(self):
        text = "가" * 100 + "\n" + "나" * 150
        template = build_text_template(text, resolver=fakes.public_resolver)
        self.assertLessEqual(len(template["text"]), MAX_TEXT_CHARS)
        self.assertTrue(template["text"].endswith("…"))
        self.assertIn("\n", template["text"])
        exact = "다" * MAX_TEXT_CHARS
        self.assertEqual(build_text_template(exact, resolver=fakes.public_resolver)["text"], exact)

    def test_public_https_link_only_blocks_private_and_javascript(self):
        self.assertEqual(
            public_https_url("https://example.com/a?b=1", resolver=fakes.public_resolver),
            "https://example.com/a?b=1")
        bad = [
            "http://example.com/",                 # http 불가
            "javascript:alert(1)",                # javascript 스킴
            "data:text/html,<script>x</script>",
            "https://127.0.0.1/",                 # IP 리터럴
            "https://10.0.0.5/internal",
            "https://localhost/",                 # 로컬호스트
            "https://svc.internal/",
            "https://user:pw@example.com/",       # userinfo
            "https://example.com:8443/",          # 443 외 포트
        ]
        for url in bad:
            with self.subTest(url=url):
                with self.assertRaises(KakaoMemoError) as ctx:
                    public_https_url(url, resolver=fakes.public_resolver)
                self.assertEqual(ctx.exception.code, "BAD_LINK")
                with self.assertRaises(KakaoMemoError) as ctx2:
                    build_text_template("안녕", web_url=url, resolver=fakes.public_resolver)
                self.assertEqual(ctx2.exception.code, "BAD_LINK")
        # 빈 문자열은 직접 검증 시 BAD_LINK, 템플릿에서는 기본 공개 링크로 대체된다.
        with self.assertRaises(KakaoMemoError) as ctx_empty:
            public_https_url("", resolver=fakes.public_resolver)
        self.assertEqual(ctx_empty.exception.code, "BAD_LINK")
        fallback = build_text_template("안녕", web_url="", resolver=fakes.public_resolver)
        self.assertEqual(fallback["link"]["web_url"], DEFAULT_WEB_URL)
        # DNS 결과가 사설 IP 인 도메인도 차단
        with self.assertRaises(KakaoMemoError) as ctx3:
            public_https_url("https://internal.example.com/", resolver=fakes.private_resolver)
        self.assertEqual(ctx3.exception.code, "BAD_LINK")
        with self.assertRaises(KakaoMemoError) as ctx4:
            public_https_url("https://internal.example.com/", resolver=fakes.loopback_resolver)
        self.assertEqual(ctx4.exception.code, "BAD_LINK")

    def test_web_url_and_button_title_custom(self):
        template = build_text_template("본문", web_url="https://example.com/memo",
                                       button_title="바로 확인", resolver=fakes.public_resolver)
        self.assertEqual(template["link"]["web_url"], "https://example.com/memo")
        self.assertEqual(template["link"]["mobile_web_url"], "https://example.com/memo")
        self.assertEqual(template["button_title"], "바로 확인")
        no_button = build_text_template("본문", button_title="   ", resolver=fakes.public_resolver)
        self.assertNotIn("button_title", no_button)
        long_title = build_text_template("본문", button_title="가" * 40, resolver=fakes.public_resolver)
        self.assertLessEqual(len(long_title["button_title"]), 20)

    def test_default_web_url_is_validated(self):
        with self.assertRaises(KakaoMemoError) as ctx:
            build_text_template("본문", resolver=fakes.public_resolver,
                                default_web_url="http://insecure.example/")
        self.assertEqual(ctx.exception.code, "BAD_LINK")
        template = build_text_template("본문", resolver=fakes.public_resolver,
                                       default_web_url="https://example.com/default")
        self.assertEqual(template["link"]["web_url"], "https://example.com/default")

    def test_default_link_skips_dns_and_explicit_link_dns_failure_is_network_error(self):
        def exploding_resolver(host, port=443):
            raise AssertionError("default link must not resolve DNS")

        # 설정 상수·기본 링크는 DNS 를 조회하지 않는다 — 오프라인에서도 BAD_LINK 로 막히지 않는다
        template = build_text_template("안녕", resolver=exploding_resolver)
        self.assertEqual(template["link"]["web_url"], DEFAULT_WEB_URL)
        self.assertEqual(
            public_https_url(DEFAULT_WEB_URL, resolver=exploding_resolver, check_dns=False),
            DEFAULT_WEB_URL)
        configured = build_text_template("안녕", resolver=exploding_resolver,
                                          default_web_url="https://example.com/default")
        self.assertEqual(configured["link"]["web_url"], "https://example.com/default")
        # 정적 검사는 유지: 비https·IP 리터럴·localhost·userinfo·타 포트는 check_dns=False 도 BAD_LINK
        for bad in ("http://developers.kakao.com/", "https://127.0.0.1/", "https://localhost/",
                    "https://user:pw@example.com/", "https://example.com:8443/"):
            with self.subTest(bad=bad):
                with self.assertRaises(KakaoMemoError) as ctx:
                    public_https_url(bad, resolver=exploding_resolver, check_dns=False)
                self.assertEqual(ctx.exception.code, "BAD_LINK")
                with self.assertRaises(KakaoMemoError) as ctx2:
                    build_text_template("안녕", web_url=bad, resolver=exploding_resolver)
                self.assertEqual(ctx2.exception.code, "BAD_LINK")
        # 명시 web_url 의 DNS 해석 실패는 링크 오류가 아니라 네트워크 오류로 안내
        with self.assertRaises(KakaoMemoError) as ctx3:
            build_text_template("안녕", web_url="https://example.com/x",
                                resolver=fakes.empty_resolver)
        self.assertEqual(ctx3.exception.code, "NETWORK")
        self.assertIn("네트워크", str(ctx3.exception))
        # DNS 가 사설 IP 면 여전히 BAD_LINK
        with self.assertRaises(KakaoMemoError) as ctx4:
            build_text_template("안녕", web_url="https://internal.example.com/",
                                resolver=fakes.private_resolver)
        self.assertEqual(ctx4.exception.code, "BAD_LINK")
        # 오프라인(DNS 실패) /memo 는 BAD_LINK 가 아닌 네트워크 안내로 끝난다
        requests = []
        transport = fakes.FakeTransport(
            lambda *a: requests.append(a) or fakes.json_response({"result_code": 0}))
        out = send_memo_text("안녕", env={ACCESS_TOKEN_ENV: "tok123"}, transport=transport,
                             resolver=fakes.empty_resolver)
        self.assertTrue(out.startswith("❌"), out)
        self.assertIn("네트워크", out)
        self.assertNotIn("링크는 공개", out)
        self.assertEqual(requests, [])


class SendMemoTests(unittest.TestCase):
    def setUp(self):
        self.requests: List[Dict[str, Any]] = []
        self.send_kinds: List[Any] = []      # 비어 있으면 "ok"
        self.token_kind = "ok"
        self.transport = fakes.FakeTransport(self._handle)

    def _handle(self, method, url, headers, body, timeout):
        self.requests.append({"method": method, "url": url, "headers": dict(headers or {}),
                              "body": body, "timeout": timeout})
        if "kauth.kakao.com" in url:
            return self._token_response()
        return self._send_response()

    def _send_response(self):
        kind = self.send_kinds.pop(0) if self.send_kinds else "ok"
        if kind == "timeout":
            raise TimeoutError("simulated timeout")
        if kind == "network":
            raise ConnectionError("simulated network down")
        if kind == "http401":
            return fakes.json_response({"code": -401, "msg": "InvalidTokenException"}, status=401)
        if kind == "http403":
            return fakes.json_response({"code": -402, "msg": "insufficient scopes.",
                                        "required_scopes": ["talk_message"]}, status=403)
        if kind == "http429":
            return fakes.json_response({"code": -1, "msg": "rate limit"}, status=429)
        if kind == "http400_limit":
            return fakes.json_response({"code": -10, "msg": "API limit has been exceeded."}, status=400)
        if kind == "http500":
            return fakes.json_response({"msg": "server error"}, status=500)
        if kind == "badjson":
            return fakes.json_response(b"{not-json", status=200)
        if kind == "badshape":
            return fakes.json_response(["unexpected"], status=200)
        if kind == "result_nonzero":
            return fakes.json_response({"result_code": 1}, status=200)
        if kind == "oversized":
            return fakes.json_response({"result_code": 0, "pad": "x" * 20000}, status=200)
        if kind == "redirect":
            return fakes.json_response("", status=302, headers={"Location": "https://evil.example/x"})
        if kind == "echo_token":
            return fakes.json_response({"code": -1, "msg": f"bad token {ACCESS_TOKEN}"}, status=401)
        return fakes.json_response({"result_code": 0}, status=200)

    def _token_response(self):
        if self.token_kind == "timeout":
            raise TimeoutError("simulated refresh timeout")
        if self.token_kind == "network":
            raise ConnectionError("simulated refresh network down")
        if self.token_kind == "invalid_grant":
            return fakes.json_response({"error": "invalid_grant",
                                        "error_description": "expired"}, status=400)
        if self.token_kind == "http429":
            return fakes.json_response({"error": "too_many"}, status=429)
        if self.token_kind == "no_access":
            return fakes.json_response({"token_type": "bearer"}, status=200)
        if self.token_kind == "no_rotate":
            return fakes.json_response({"access_token": ACCESS_TOKEN_2, "expires_in": 21599},
                                       status=200)
        return fakes.json_response({"access_token": ACCESS_TOKEN_2,
                                    "refresh_token": REFRESH_TOKEN_2,
                                    "expires_in": 21599, "token_type": "bearer"}, status=200)

    def _env(self):
        return {ACCESS_TOKEN_ENV: ACCESS_TOKEN}

    # ------------------------------------------------------------------ 정상 전송

    def test_send_memo_success_payload_headers_and_timeout(self):
        result = send_memo("오늘 회의 8시\n잊지 말기", env=self._env(),
                           web_url="https://example.com/memo", button_title="확인",
                           transport=self.transport, resolver=fakes.public_resolver)
        self.assertEqual(result, {"ok": True, "result_code": 0,
                                  "refreshed": False, "saved": False})
        self.assertEqual(len(self.requests), 1)
        req = self.requests[0]
        self.assertEqual(req["method"], "POST")
        self.assertEqual(req["url"], KAKAO_MEMO_SEND_URL)
        self.assertEqual(req["headers"].get("Authorization"), f"Bearer {ACCESS_TOKEN}")
        self.assertIn("application/x-www-form-urlencoded",
                      req["headers"].get("Content-Type", ""))
        self.assertEqual(req["timeout"], DEFAULT_SEND_TIMEOUT_SECONDS)
        template = parse_template(req["body"])
        self.assertEqual(template["object_type"], "text")
        self.assertEqual(template["text"], "오늘 회의 8시\n잊지 말기")
        self.assertEqual(template["link"], {"web_url": "https://example.com/memo",
                                            "mobile_web_url": "https://example.com/memo"})
        self.assertEqual(template["button_title"], "확인")

    def test_send_memo_truncates_long_text_to_200(self):
        send_memo("가" * 250, env=self._env(), transport=self.transport,
                  resolver=fakes.public_resolver)
        template = parse_template(self.requests[0]["body"])
        self.assertLessEqual(len(template["text"]), MAX_TEXT_CHARS)
        self.assertTrue(template["text"].endswith("…"))

    # ------------------------------------------------------------------ NO_TOKEN · 무호출

    def test_no_token_raises_without_http(self):
        with self.assertRaises(KakaoMemoError) as ctx:
            send_memo("안녕", env={}, transport=self.transport, resolver=fakes.public_resolver)
        self.assertEqual(ctx.exception.code, "NO_TOKEN")
        self.assertIn("/setkey kakao_memo <ACCESS_TOKEN>", str(ctx.exception))
        self.assertEqual(self.requests, [])
        out = send_memo_text("안녕", env={}, transport=self.transport,
                             resolver=fakes.public_resolver)
        self.assertTrue(out.startswith("❌"), out)
        self.assertIn("/setkey kakao_memo", out)
        self.assertEqual(self.requests, [])

    def test_empty_text_and_bad_link_make_no_http(self):
        with self.assertRaises(KakaoMemoError) as ctx:
            send_memo("   ", env=self._env(), transport=self.transport,
                      resolver=fakes.public_resolver)
        self.assertEqual(ctx.exception.code, "EMPTY_TEXT")
        with self.assertRaises(KakaoMemoError) as ctx2:
            send_memo("안녕", web_url="javascript:alert(1)", env=self._env(),
                      transport=self.transport, resolver=fakes.public_resolver)
        self.assertEqual(ctx2.exception.code, "BAD_LINK")
        with self.assertRaises(KakaoMemoError) as ctx3:
            send_memo("안녕", web_url="https://127.0.0.1/", env=self._env(),
                      transport=self.transport, resolver=fakes.public_resolver)
        self.assertEqual(ctx3.exception.code, "BAD_LINK")
        self.assertEqual(self.requests, [])

    # ------------------------------------------------------------------ 오류 분류

    def test_401_without_refresh_raises_unauthorized(self):
        self.send_kinds = ["http401"]
        with self.assertRaises(KakaoMemoError) as ctx:
            send_memo("안녕", env=self._env(), transport=self.transport,
                      resolver=fakes.public_resolver)
        self.assertEqual(ctx.exception.code, "UNAUTHORIZED")
        self.assertIn("401", str(ctx.exception))
        self.assertNotIn(ACCESS_TOKEN, str(ctx.exception))
        self.assertEqual(len(self.requests), 1)   # 갱신 정보 없으면 kauth 호출 0회

    def test_403_429_and_400_limit_classified(self):
        cases = [("http403", "SCOPE_MISSING", "403"), ("http429", "RATE_LIMIT", "429"),
                 ("http400_limit", "RATE_LIMIT", "한도")]
        for kind, code, label in cases:
            with self.subTest(kind=kind):
                self.send_kinds = [kind]
                self.requests.clear()
                with self.assertRaises(KakaoMemoError) as ctx:
                    send_memo("안녕", env=self._env(), transport=self.transport,
                              resolver=fakes.public_resolver)
                self.assertEqual(ctx.exception.code, code)
                self.assertIn(label, str(ctx.exception))
                self.assertNotIn(ACCESS_TOKEN, str(ctx.exception))
                self.send_kinds = [kind]
                out = send_memo_text("안녕", env=self._env(), transport=self.transport,
                                     resolver=fakes.public_resolver)
                self.assertTrue(out.startswith("❌"), out)
                self.assertNotIn(ACCESS_TOKEN, out)

    def test_timeout_and_network_errors_classified(self):
        self.send_kinds = ["timeout"]
        with self.assertRaises(KakaoMemoError) as ctx:
            send_memo("안녕", env=self._env(), transport=self.transport,
                      resolver=fakes.public_resolver)
        self.assertEqual(ctx.exception.code, "TIMEOUT")
        self.send_kinds = ["network"]
        with self.assertRaises(KakaoMemoError) as ctx2:
            send_memo("안녕", env=self._env(), transport=self.transport,
                      resolver=fakes.public_resolver)
        self.assertEqual(ctx2.exception.code, "NETWORK")
        self.assertNotIn(ACCESS_TOKEN, str(ctx2.exception))

    def test_bad_response_cases(self):
        for kind in ("http500", "badjson", "badshape", "result_nonzero", "oversized"):
            with self.subTest(kind=kind):
                self.send_kinds = [kind]
                with self.assertRaises(KakaoMemoError) as ctx:
                    send_memo("안녕", env=self._env(), transport=self.transport,
                              resolver=fakes.public_resolver)
                self.assertEqual(ctx.exception.code, "BAD_RESPONSE")
                self.assertNotIn(ACCESS_TOKEN, str(ctx.exception))

    def test_redirect_not_followed_and_only_kakao_hosts_allowed(self):
        self.send_kinds = ["redirect"]
        with self.assertRaises(KakaoMemoError) as ctx:
            send_memo("안녕", env=self._env(), transport=self.transport,
                      resolver=fakes.public_resolver)
        self.assertEqual(ctx.exception.code, "NETWORK")
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(ALLOWED_HOSTS, ["kapi.kakao.com", "kauth.kakao.com"])
        self.assertTrue(KAKAO_MEMO_SEND_URL.startswith("https://kapi.kakao.com/"))
        self.assertTrue(KAKAO_TOKEN_URL.startswith("https://kauth.kakao.com/"))

    def test_response_echoing_token_is_never_leaked(self):
        self.send_kinds = ["echo_token"]
        with self.assertRaises(KakaoMemoError) as ctx:
            send_memo("안녕", env=self._env(), transport=self.transport,
                      resolver=fakes.public_resolver)
        self.assertNotIn(ACCESS_TOKEN, str(ctx.exception))
        self.assertNotIn(ACCESS_TOKEN[:8], str(ctx.exception))
        out = send_memo_text("안녕", env=self._env(), transport=self.transport,
                             resolver=fakes.public_resolver)
        self.assertNotIn(ACCESS_TOKEN, out)
        self.assertNotIn(ACCESS_TOKEN[:8], out)

    def test_secret_redactor_hides_memo_tokens(self):
        red = SecretRedactor([ACCESS_TOKEN, REFRESH_TOKEN, REST_KEY])
        for text in (f"Bearer {ACCESS_TOKEN}", f"token={REFRESH_TOKEN}", f"key {REST_KEY}"):
            out = red.redact(text)
            self.assertNotIn(ACCESS_TOKEN, out)
            self.assertNotIn(REFRESH_TOKEN, out)
            self.assertNotIn(REST_KEY, out)
        env_red = make_redactor({ACCESS_TOKEN_ENV: ACCESS_TOKEN,
                                 REFRESH_TOKEN_ENV: REFRESH_TOKEN,
                                 REST_API_KEY_ENV: REST_KEY})
        self.assertNotIn(REFRESH_TOKEN, env_red.redact(f"echo {REFRESH_TOKEN}"))

    # ------------------------------------------------------------------ 401 자동 갱신

    def _refresh_env(self):
        return {ACCESS_TOKEN_ENV: ACCESS_TOKEN, REFRESH_TOKEN_ENV: REFRESH_TOKEN,
                REST_API_KEY_ENV: REST_KEY}

    def test_401_auto_refresh_once_then_resend_success(self):
        self.send_kinds = ["http401", "ok"]
        env = self._refresh_env()
        saved: Dict[str, str] = {}
        result = send_memo("자동 갱신 테스트", env=env, transport=self.transport,
                           resolver=fakes.public_resolver, save_env=saved.update)
        self.assertEqual(result, {"ok": True, "result_code": 0,
                                  "refreshed": True, "saved": True})
        self.assertEqual([r["url"] for r in self.requests],
                         [KAKAO_MEMO_SEND_URL, KAKAO_TOKEN_URL, KAKAO_MEMO_SEND_URL])
        self.assertEqual(self.requests[0]["headers"].get("Authorization"),
                         f"Bearer {ACCESS_TOKEN}")
        kauth = self.requests[1]
        self.assertEqual(kauth["method"], "POST")
        self.assertEqual(kauth["timeout"], 6.0)
        form = urlparse.parse_qs(str(kauth["body"]))
        self.assertEqual(form["grant_type"], ["refresh_token"])
        self.assertEqual(form["client_id"], [REST_KEY])
        self.assertEqual(form["refresh_token"], [REFRESH_TOKEN])
        self.assertEqual(self.requests[2]["headers"].get("Authorization"),
                         f"Bearer {ACCESS_TOKEN_2}")
        # 같은 템플릿 재전송
        self.assertEqual(parse_template(self.requests[0]["body"]),
                         parse_template(self.requests[2]["body"]))
        # 메모리(env) + 저장 훅 업데이트
        self.assertEqual(env[ACCESS_TOKEN_ENV], ACCESS_TOKEN_2)
        self.assertEqual(env[REFRESH_TOKEN_ENV], REFRESH_TOKEN_2)
        self.assertEqual(saved, {ACCESS_TOKEN_ENV: ACCESS_TOKEN_2,
                                 REFRESH_TOKEN_ENV: REFRESH_TOKEN_2})

    def test_second_401_after_refresh_is_not_retried_again(self):
        self.send_kinds = ["http401", "http401"]
        with self.assertRaises(KakaoMemoError) as ctx:
            send_memo("안녕", env=self._refresh_env(), transport=self.transport,
                      resolver=fakes.public_resolver)
        self.assertEqual(ctx.exception.code, "UNAUTHORIZED")
        self.assertEqual([r["url"] for r in self.requests],
                         [KAKAO_MEMO_SEND_URL, KAKAO_TOKEN_URL, KAKAO_MEMO_SEND_URL])
        self.assertNotIn(ACCESS_TOKEN, str(ctx.exception))
        self.assertNotIn(ACCESS_TOKEN_2, str(ctx.exception))

    def test_refresh_without_rotation_keeps_refresh_token_and_optional_save(self):
        self.send_kinds = ["http401", "ok"]
        self.token_kind = "no_rotate"
        env = self._refresh_env()
        result = send_memo("안녕", env=env, transport=self.transport,
                           resolver=fakes.public_resolver)
        self.assertTrue(result["refreshed"])
        self.assertFalse(result["saved"])                    # save_env 없음
        self.assertEqual(env[ACCESS_TOKEN_ENV], ACCESS_TOKEN_2)
        self.assertEqual(env[REFRESH_TOKEN_ENV], REFRESH_TOKEN)
        saved: Dict[str, str] = {}
        self.send_kinds = ["http401", "ok"]
        self.requests.clear()
        send_memo("안녕", env=self._refresh_env(), transport=self.transport,
                  resolver=fakes.public_resolver, save_env=saved.update)
        self.assertEqual(saved, {ACCESS_TOKEN_ENV: ACCESS_TOKEN_2})

    def test_refresh_failure_and_token_endpoint_errors(self):
        cases = [("invalid_grant", "UNAUTHORIZED"), ("http429", "RATE_LIMIT"),
                 ("no_access", "BAD_RESPONSE"), ("timeout", "TIMEOUT"),
                 ("network", "NETWORK")]
        for token_kind, code in cases:
            with self.subTest(token_kind=token_kind):
                self.send_kinds = ["http401"]
                self.token_kind = token_kind
                self.requests.clear()
                with self.assertRaises(KakaoMemoError) as ctx:
                    send_memo("안녕", env=self._refresh_env(), transport=self.transport,
                              resolver=fakes.public_resolver)
                self.assertEqual(ctx.exception.code, code)
                self.assertEqual([r["url"] for r in self.requests],
                                 [KAKAO_MEMO_SEND_URL, KAKAO_TOKEN_URL])
                for secret in (ACCESS_TOKEN, REFRESH_TOKEN, REST_KEY, ACCESS_TOKEN_2):
                    self.assertNotIn(secret, str(ctx.exception))

    def test_save_env_failure_does_not_block_resend(self):
        self.send_kinds = ["http401", "ok"]

        def broken_hook(_updates):
            raise OSError("disk full")

        env = self._refresh_env()
        result = send_memo("안녕", env=env, transport=self.transport,
                           resolver=fakes.public_resolver, save_env=broken_hook)
        self.assertTrue(result["refreshed"])
        self.assertFalse(result["saved"])
        self.assertEqual(env[ACCESS_TOKEN_ENV], ACCESS_TOKEN_2)

    def test_client_secret_is_sent_when_present(self):
        self.send_kinds = ["http401", "ok"]
        env = dict(self._refresh_env(), KAKAO_MEMO_CLIENT_SECRET=CLIENT_SECRET)
        send_memo("안녕", env=env, transport=self.transport, resolver=fakes.public_resolver)
        form = urlparse.parse_qs(str(self.requests[1]["body"]))
        self.assertEqual(form["client_secret"], [CLIENT_SECRET])

    def test_refresh_access_token_direct_and_missing_credentials(self):
        with self.assertRaises(KakaoMemoError) as ctx:
            refresh_access_token(env={}, transport=self.transport,
                                 resolver=fakes.public_resolver)
        self.assertEqual(ctx.exception.code, "NO_TOKEN")
        self.assertEqual(self.requests, [])
        out = refresh_access_token(rest_api_key=REST_KEY, refresh_token=REFRESH_TOKEN,
                                   transport=self.transport, resolver=fakes.public_resolver)
        self.assertEqual(out, {"access_token": ACCESS_TOKEN_2,
                               "refresh_token": REFRESH_TOKEN_2, "expires_in": 21599})
        self.assertEqual(self.requests[0]["url"], KAKAO_TOKEN_URL)
        dumped = json.dumps(out, ensure_ascii=False)
        self.assertNotIn(REFRESH_TOKEN, dumped)        # 새 토큰만 반환(옛 토큰 미포함)


class KakaoMemoModuleTests(unittest.TestCase):
    def test_metadata_defaults_and_config_validation(self):
        module = KakaoMemoModule({ACCESS_TOKEN_ENV: ACCESS_TOKEN})
        self.assertEqual(module.metadata.name, "kakao_memo")
        self.assertEqual(module.metadata.default_interval_seconds, 300)
        self.assertFalse(module.metadata.enabled_by_default)
        self.assertEqual(module.name, "kakao_memo")
        cfg = load_module_config({})
        self.assertEqual(cfg, {"enabled": False, "timeout_seconds": 4.0,
                               "refresh_timeout_seconds": 6.0,
                               "default_web_url": DEFAULT_WEB_URL})
        self.assertFalse(module.enabled(cfg, module.env))
        for bad in ({"enabled": "yes"}, {"timeout_seconds": 0},
                    {"refresh_timeout_seconds": 99}, {"default_web_url": 123}):
            with self.subTest(bad=bad):
                with self.assertRaises(ModuleConfigError):
                    load_module_config(bad)

    def test_check_does_zero_network(self):
        requests = []
        transport = fakes.FakeTransport(
            lambda *a: requests.append(a) or fakes.json_response({"result_code": 0}))
        module = KakaoMemoModule({ACCESS_TOKEN_ENV: ACCESS_TOKEN}, transport=transport)
        alerts, state = module.check({"enabled": True}, {"keep": 1})
        self.assertEqual(alerts, [])
        self.assertEqual(state, {"keep": 1})
        self.assertEqual(requests, [])

    def test_handle_command_empty_arg_is_one_line_usage_without_http(self):
        requests = []
        transport = fakes.FakeTransport(
            lambda *a: requests.append(a) or fakes.json_response({"result_code": 0}))
        module = KakaoMemoModule({ACCESS_TOKEN_ENV: ACCESS_TOKEN}, transport=transport,
                                 resolver=fakes.public_resolver)
        for arg in ("", "   ", None):
            out = module.handle_command(arg)
            self.assertEqual(out, USAGE_TEXT)
            self.assertEqual(len(out.splitlines()), 1)
        self.assertEqual(requests, [])

    def test_handle_command_missing_token_guides_setkey_without_http(self):
        requests = []
        transport = fakes.FakeTransport(
            lambda *a: requests.append(a) or fakes.json_response({"result_code": 0}))
        module = KakaoMemoModule({}, transport=transport, resolver=fakes.public_resolver)
        out = module.handle_command("안녕")
        self.assertTrue(out.startswith("❌"), out)
        self.assertIn("/setkey kakao_memo <ACCESS_TOKEN>", out)
        self.assertEqual(out, f"❌ {GUIDE_MISSING_TOKEN}")
        self.assertEqual(requests, [])

    def test_handle_command_uses_config_and_auto_refreshes(self):
        requests: List[Dict[str, Any]] = []
        kinds = ["ok"]

        def handler(method, url, headers, body, timeout):
            requests.append({"url": url, "headers": dict(headers or {}), "body": body,
                             "timeout": timeout})
            if "kauth.kakao.com" in url:
                return fakes.json_response({"access_token": ACCESS_TOKEN_2,
                                            "refresh_token": REFRESH_TOKEN_2}, status=200)
            kind = kinds.pop(0) if kinds else "ok"
            if kind == "http401":
                return fakes.json_response({"code": -401}, status=401)
            return fakes.json_response({"result_code": 0}, status=200)

        transport = fakes.FakeTransport(handler)
        saved: Dict[str, str] = {}
        env = {ACCESS_TOKEN_ENV: ACCESS_TOKEN, REFRESH_TOKEN_ENV: REFRESH_TOKEN,
               REST_API_KEY_ENV: REST_KEY}
        module = KakaoMemoModule(env, transport=transport, resolver=fakes.public_resolver,
                                 save_env=saved.update)
        out = module.handle_command("설정 반영 테스트",
                                    {"timeout_seconds": 3, "refresh_timeout_seconds": 5,
                                     "default_web_url": "https://example.com/default"})
        self.assertEqual(out, "💬 카카오톡 나에게 보내기 완료")
        self.assertEqual(requests[0]["timeout"], 3.0)
        self.assertEqual(parse_template(requests[0]["body"])["link"]["web_url"],
                         "https://example.com/default")
        # 401 → 갱신 → 재전송
        kinds[:] = ["http401"]
        requests.clear()
        out2 = module.handle_command("두 번째")
        self.assertIn("토큰 자동 갱신", out2)
        self.assertEqual([r["url"] for r in requests],
                         [KAKAO_MEMO_SEND_URL, KAKAO_TOKEN_URL, KAKAO_MEMO_SEND_URL])
        self.assertEqual(requests[2]["headers"].get("Authorization"),
                         f"Bearer {ACCESS_TOKEN_2}")
        self.assertEqual(saved[ACCESS_TOKEN_ENV], ACCESS_TOKEN_2)
        self.assertEqual(module.env[ACCESS_TOKEN_ENV], ACCESS_TOKEN_2)


class KakaoMemoWorkerIntegrationTests(unittest.TestCase):
    CONFIG = {
        "poll_slice_seconds": 1,
        "modules": {},
        "security": {"allow_hosts": ["narcion-spec.github.io"]},
        "commands": {"enabled": False},
        "telegram_commands": {"enabled": True},
        "auto_update": {"enabled": False},
        "remote_config": {"enabled": False},
    }
    ORIGINAL_ENV = (
        "# kakao env\n"
        "LLM_PROVIDER=\n"
        "LLM_API_KEY=\n"
        f"TELEGRAM_BOT_TOKEN={TOKEN}\n"
        f"TELEGRAM_CHAT_ID={CHAT_ID}\n"
        "WORKER_TRIGGER_ENABLED=false\n"
    )
    REFRESH_ENV = (
        "# kakao memo env\n"
        "LLM_PROVIDER=\n"
        "LLM_API_KEY=\n"
        f"TELEGRAM_BOT_TOKEN={TOKEN}\n"
        f"TELEGRAM_CHAT_ID={CHAT_ID}\n"
        f"{ACCESS_TOKEN_ENV}={ACCESS_TOKEN}\n"
        f"{REFRESH_TOKEN_ENV}={REFRESH_TOKEN}\n"
        f"{REST_API_KEY_ENV}={REST_KEY}\n"
    )

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.env_path = self.base / ".env"
        self.env_path.write_text(self.ORIGINAL_ENV, encoding="utf-8")
        os.chmod(self.env_path, 0o644)
        self.now = 1_800_000_000.0
        self.logs: List[str] = []
        self.requests: List[Dict[str, Any]] = []
        self.batches: List[List[Dict[str, Any]]] = []
        self.send_kinds: List[str] = []
        self.token_kind = "ok"
        self.transport = fakes.FakeTransport(self._handle)

    def tearDown(self):
        self.tmp.cleanup()

    def _handle(self, method, url, headers, body, timeout):
        self.requests.append({"method": method, "url": url, "body": body,
                              "headers": dict(headers or {}), "timeout": timeout})
        if "kauth.kakao.com" in url:
            if self.token_kind == "invalid_grant":
                return fakes.json_response({"error": "invalid_grant"}, status=400)
            return fakes.json_response({"access_token": ACCESS_TOKEN_2,
                                        "refresh_token": REFRESH_TOKEN_2,
                                        "expires_in": 21599}, status=200)
        if "kapi.kakao.com" in url:
            kind = self.send_kinds.pop(0) if self.send_kinds else "ok"
            if kind == "http401":
                return fakes.json_response({"code": -401, "msg": "InvalidTokenException"},
                                           status=401)
            if kind == "http403":
                return fakes.json_response({"code": -402, "msg": "insufficient scopes."},
                                           status=403)
            if kind == "http429":
                return fakes.json_response({"code": -1}, status=429)
            return fakes.json_response({"result_code": 0}, status=200)
        name = url.rsplit("/", 1)[-1]
        if name == "getUpdates":
            batch = self.batches.pop(0) if self.batches else []
            return fakes.json_response({"ok": True, "result": batch})
        if name == "sendMessage":
            return fakes.json_response({"ok": True, "result": {"message_id": 1}})
        if name == "deleteMessage":
            return fakes.json_response({"ok": True, "result": True})
        return fakes.json_response({"ok": True, "result": []})

    def build(self, env=None, config=None):
        if env is None:
            env = parse_env_file(self.env_path)
        return Worker(config or self.CONFIG, env, self.base, env_path=self.env_path,
                      transport=self.transport, now_fn=lambda: self.now,
                      resolver=fakes.public_resolver, log=self.logs.append)

    def poll(self, worker, messages):
        self.batches.append(list(messages))
        worker.run_once(poll_telegram=True)

    def sends(self):
        return [r["body"]["text"] for r in self.requests if r["url"].endswith("/sendMessage")]

    def deletes(self):
        return [r["body"] for r in self.requests if r["url"].endswith("/deleteMessage")]

    def kapi_requests(self):
        return [r for r in self.requests if "kapi.kakao.com" in r["url"]]

    def kauth_requests(self):
        return [r for r in self.requests if "kauth.kakao.com" in r["url"]]

    def assert_no_key_leak(self, secret, worker=None):
        haystack = "\n".join(self.logs) + "\n" + "\n".join(self.sends())
        state_path = self.base / "state.json"
        if state_path.exists():
            haystack += "\n" + state_path.read_text(encoding="utf-8")
        if worker is not None:
            haystack += "\n" + "\n".join(worker.emitted)
        self.assertNotIn(secret, haystack)
        self.assertNotIn(secret[:8], haystack)

    # ------------------------------------------------------------------ /setkey kakao_memo

    def test_setkey_kakao_memo_and_refresh_save_env_0600_and_mask_status(self):
        w = self.build()
        self.poll(w, [update(10, f"/setkey kakao_memo {ACCESS_TOKEN}")])
        reply = self.sends()[0]
        self.assertIn("Kakao Memo 키 설정 완료", reply)
        self.assertIn("/memo 사용 가능", reply)
        self.assertIn(f"키 길이 {len(ACCESS_TOKEN)}자", reply)
        self.assertIn("원본 메시지 삭제 완료", reply)
        self.assertNotIn(ACCESS_TOKEN, reply)
        self.assertEqual(self.deletes(), [{"chat_id": CHAT_ID, "message_id": 10}])
        text = self.env_path.read_text(encoding="utf-8")
        self.assertIn(f"{ACCESS_TOKEN_ENV}={ACCESS_TOKEN}", text)
        self.assertIn("# kakao env", text)
        self.assertIn("LLM_API_KEY=\n", text)            # LLM 설정 줄은 건드리지 않음
        self.assertNotIn("LLM_API_KEY=" + ACCESS_TOKEN, text)
        self.assertEqual(stat.S_IMODE(os.stat(self.env_path).st_mode), 0o600)
        self.assertEqual(w.env.get(ACCESS_TOKEN_ENV), ACCESS_TOKEN)
        self.assertFalse(w.llm_enabled())
        self.assert_no_key_leak(ACCESS_TOKEN, w)

        self.poll(w, [update(11, f"/setkey kakao_memo_refresh {REFRESH_TOKEN}")])
        reply2 = self.sends()[-1]
        self.assertIn("Kakao Memo Refresh 키 설정 완료", reply2)
        self.assertIn("/memo 자동 갱신 활성", reply2)
        self.assertNotIn(REFRESH_TOKEN, reply2)
        self.assertEqual(w.env.get(REFRESH_TOKEN_ENV), REFRESH_TOKEN)
        self.assertIn(f"{REFRESH_TOKEN_ENV}={REFRESH_TOKEN}",
                      self.env_path.read_text(encoding="utf-8"))
        self.assert_no_key_leak(REFRESH_TOKEN, w)

        self.poll(w, [update(12, "/setkey status")])
        status = self.sends()[-1]
        self.assertIn("Kakao Memo: configured ****" + ACCESS_TOKEN[-4:], status)
        self.assertIn("Kakao Memo Refresh: configured ****" + REFRESH_TOKEN[-4:], status)
        self.assertNotIn(ACCESS_TOKEN, status)
        self.assertNotIn(ACCESS_TOKEN[:8], status)
        self.assertNotIn(REFRESH_TOKEN[:8], status)
        self.assertEqual(status.count("not configured"), 3)   # 기존 3개 provider 계약 유지
        self.assert_no_key_leak(ACCESS_TOKEN, w)
        self.assert_no_key_leak(REFRESH_TOKEN, w)

    def test_setkey_kakao_memo_validation_errors(self):
        w = self.build()
        self.poll(w, [update(20, "/setkey kakao_memo")])
        self.assertIn("API 키가 비어 있습니다", self.sends()[-1])
        self.poll(w, [update(21, f"/setkey kakao_memo {ACCESS_TOKEN} model-name")])
        reply = self.sends()[-1]
        self.assertTrue(reply.startswith("❌"), reply)
        self.assertIn("모델 인자가 없습니다", reply)
        self.assertNotIn(ACCESS_TOKEN, reply)
        self.assertEqual(self.env_path.read_text(encoding="utf-8"), self.ORIGINAL_ENV)
        self.assertNotIn(ACCESS_TOKEN, "\n".join(self.logs))

    def test_setkey_status_missing_kakao_memo_shows_guides(self):
        w = self.build()
        self.poll(w, [update(25, "/setkey status")])
        status = self.sends()[-1]
        self.assertIn("Kakao Memo: 미설정 (/setkey kakao_memo <ACCESS_TOKEN>)", status)
        self.assertIn("Kakao Memo Refresh: 미설정", status)
        self.assertEqual(status.count("not configured"), 3)

    # ------------------------------------------------------------------ /memo

    def test_memo_command_sends_text_and_redacts_token(self):
        w = self.build(env={"TELEGRAM_BOT_TOKEN": TOKEN, "TELEGRAM_CHAT_ID": CHAT_ID,
                            ACCESS_TOKEN_ENV: ACCESS_TOKEN})
        self.poll(w, [update(30, "/memo 오늘 8시 회의\n잊지 말기")])
        reply = self.sends()[-1]
        self.assertEqual(reply, "💬 카카오톡 나에게 보내기 완료")
        kapi = self.kapi_requests()
        self.assertEqual(len(kapi), 1)
        self.assertEqual(kapi[0]["headers"].get("Authorization"), f"Bearer {ACCESS_TOKEN}")
        template = parse_template(kapi[0]["body"])
        self.assertEqual(template["object_type"], "text")
        self.assertEqual(template["text"], "오늘 8시 회의\n잊지 말기")
        self.assertEqual(template["link"]["web_url"], DEFAULT_WEB_URL)
        self.assertEqual(template["button_title"], DEFAULT_BUTTON_TITLE)
        self.assert_no_key_leak(ACCESS_TOKEN, w)

    def test_memo_empty_arg_returns_one_line_usage_without_http(self):
        w = self.build(env={"TELEGRAM_BOT_TOKEN": TOKEN, "TELEGRAM_CHAT_ID": CHAT_ID,
                            ACCESS_TOKEN_ENV: ACCESS_TOKEN})
        self.poll(w, [update(31, "/memo")])
        self.assertEqual(self.sends()[-1], USAGE_TEXT)
        self.assertEqual(len(self.sends()[-1].splitlines()), 1)
        self.poll(w, [update(32, "/memo    ")])
        self.assertEqual(self.sends()[-1], USAGE_TEXT)
        self.assertEqual(self.kapi_requests(), [])

    def test_memo_missing_token_gives_setkey_guide_without_http(self):
        w = self.build(env={"TELEGRAM_BOT_TOKEN": TOKEN, "TELEGRAM_CHAT_ID": CHAT_ID})
        self.poll(w, [update(40, "/memo 안녕")])
        reply = self.sends()[-1]
        self.assertTrue(reply.startswith("❌"), reply)
        self.assertIn("/setkey kakao_memo <ACCESS_TOKEN>", reply)
        self.assertEqual(self.kapi_requests(), [])
        self.assertEqual(self.kauth_requests(), [])

    def test_memo_unauthorized_chat_is_ignored(self):
        w = self.build(env={"TELEGRAM_BOT_TOKEN": TOKEN, "TELEGRAM_CHAT_ID": CHAT_ID,
                            ACCESS_TOKEN_ENV: ACCESS_TOKEN})
        self.poll(w, [update(50, "/memo 안녕", chat_id="999")])
        self.assertEqual(self.sends(), [])
        self.assertEqual(self.kapi_requests(), [])
        self.assertGreaterEqual(w.bot.unauthorized_ignored, 1)

    def test_memo_error_status_replies_and_keeps_token_secret(self):
        w = self.build(env={"TELEGRAM_BOT_TOKEN": TOKEN, "TELEGRAM_CHAT_ID": CHAT_ID,
                            ACCESS_TOKEN_ENV: ACCESS_TOKEN})
        for kind, expected in (("http403", "403"), ("http429", "429")):
            self.send_kinds = [kind]
            self.poll(w, [update(60, "/memo 테스트")])
            reply = self.sends()[-1]
            self.assertTrue(reply.startswith("❌"), reply)
            self.assertIn(expected, reply)
        self.assert_no_key_leak(ACCESS_TOKEN, w)

    def test_memo_401_auto_refresh_persists_env_and_reuses_new_token(self):
        self.env_path.write_text(self.REFRESH_ENV, encoding="utf-8")
        os.chmod(self.env_path, 0o644)
        w = self.build()
        self.send_kinds = ["http401"]
        self.poll(w, [update(70, "/memo 토큰 자동 갱신")])
        reply = self.sends()[-1]
        self.assertIn("카카오톡 나에게 보내기 완료", reply)
        self.assertIn("토큰 자동 갱신", reply)
        self.assertEqual([r["url"] for r in self.requests if "kakao.com" in r["url"]],
                         [KAKAO_MEMO_SEND_URL, KAKAO_TOKEN_URL, KAKAO_MEMO_SEND_URL])
        kapi = self.kapi_requests()
        self.assertEqual(kapi[0]["headers"].get("Authorization"), f"Bearer {ACCESS_TOKEN}")
        self.assertEqual(kapi[1]["headers"].get("Authorization"), f"Bearer {ACCESS_TOKEN_2}")
        # .env(0600) · 메모리 모두 새 토큰으로 갱신
        text = self.env_path.read_text(encoding="utf-8")
        self.assertIn(f"{ACCESS_TOKEN_ENV}={ACCESS_TOKEN_2}", text)
        self.assertIn(f"{REFRESH_TOKEN_ENV}={REFRESH_TOKEN_2}", text)
        self.assertIn("# kakao memo env", text)
        self.assertEqual(stat.S_IMODE(os.stat(self.env_path).st_mode), 0o600)
        self.assertEqual(w.env[ACCESS_TOKEN_ENV], ACCESS_TOKEN_2)
        self.assertEqual(w.env[REFRESH_TOKEN_ENV], REFRESH_TOKEN_2)
        self.assert_no_key_leak(ACCESS_TOKEN, w)
        self.assert_no_key_leak(ACCESS_TOKEN_2, w)
        self.assert_no_key_leak(REFRESH_TOKEN, w)

        # 다음 /memo 는 재시작 없이 새 토큰을 바로 사용(갱신 0회)
        self.requests.clear()
        self.poll(w, [update(71, "/memo 다음 메시지")])
        self.assertEqual(self.sends()[-1], "💬 카카오톡 나에게 보내기 완료")
        self.assertEqual(len(self.kapi_requests()), 1)
        self.assertEqual(self.kauth_requests(), [])
        self.assertEqual(self.kapi_requests()[0]["headers"].get("Authorization"),
                         f"Bearer {ACCESS_TOKEN_2}")

    def test_memo_401_refresh_failure_keeps_env_unchanged(self):
        self.env_path.write_text(self.REFRESH_ENV, encoding="utf-8")
        os.chmod(self.env_path, 0o600)
        w = self.build()
        self.send_kinds = ["http401"]
        self.token_kind = "invalid_grant"
        self.poll(w, [update(80, "/memo 안녕")])
        reply = self.sends()[-1]
        self.assertTrue(reply.startswith("❌"), reply)
        self.assertIn("리프레시 토큰", reply)
        self.assertIn(f"{ACCESS_TOKEN_ENV}={ACCESS_TOKEN}\n",
                      self.env_path.read_text(encoding="utf-8"))
        self.assertEqual(w.env[ACCESS_TOKEN_ENV], ACCESS_TOKEN)
        for secret in (ACCESS_TOKEN, REFRESH_TOKEN, REST_KEY):
            self.assert_not_leaked(secret, reply)

    def assert_not_leaked(self, secret, *texts):
        for text in texts:
            self.assertNotIn(secret, text)
            self.assertNotIn(secret[:8], text)

    def test_setkey_memo_then_memo_works_without_restart(self):
        w = self.build()
        self.poll(w, [update(90, f"/setkey kakao_memo {ACCESS_TOKEN}")])
        self.poll(w, [update(91, "/memo 방금 설정한 토큰")])
        self.assertEqual(self.sends()[-1], "💬 카카오톡 나에게 보내기 완료")
        self.assertEqual(self.kapi_requests()[0]["headers"].get("Authorization"),
                         f"Bearer {ACCESS_TOKEN}")
        self.assert_no_key_leak(ACCESS_TOKEN, w)

    # ------------------------------------------------------------------ 등록 · 설정 · worker.lock

    def test_memo_command_registered_in_bot_allowlist_and_help(self):
        self.assertIn("memo", telegram_bot.ALLOWED_BOT_COMMANDS)
        self.assertIn("memo", telegram_bot.ARG_BOT_COMMANDS)
        bot = telegram_bot.TelegramCommandBot(TOKEN, CHAT_ID, transport=self.transport)
        self.assertIn("/memo", bot._help_text())
        self.assertEqual(len(telegram_bot.MENU_ROWS), 5)   # 4×3 버튼판 + 🚩 플래그 1행
        self.assertTrue(all(len(row) == 3 for row in telegram_bot.MENU_ROWS[:4]))

    def test_worker_registers_kakao_memo_module_and_dispatcher(self):
        w = Worker(self.CONFIG, {"TELEGRAM_BOT_TOKEN": TOKEN, "TELEGRAM_CHAT_ID": CHAT_ID},
                   self.base, env_path=self.env_path, transport=self.transport,
                   now_fn=lambda: self.now, resolver=fakes.public_resolver, log=self.logs.append)
        self.assertIsInstance(w.modules.get("kakao_memo"), KakaoMemoModule)
        self.assertFalse(w.modules["kakao_memo"].enabled(w.module_cfg("kakao_memo"), w.env))
        self.assertIn("memo", w._bot_dispatchers())

    def test_config_example_has_kakao_memo_defaults(self):
        example = json.loads((HERE / "config.example.json").read_text(encoding="utf-8"))
        self.assertEqual(example["modules"]["kakao_memo"],
                         {"enabled": False, "timeout_seconds": 4,
                          "refresh_timeout_seconds": 6,
                          "default_web_url": DEFAULT_WEB_URL})
        cfg = load_module_config(example["modules"]["kakao_memo"])
        self.assertFalse(cfg["enabled"])
        self.assertEqual(cfg["timeout_seconds"], 4)
        self.assertEqual(cfg["refresh_timeout_seconds"], 6)

    def test_memo_never_acquires_or_touches_worker_lock(self):
        live_lock = HERE / "worker.lock"
        live_before = (live_lock.exists(),
                       live_lock.read_text(encoding="utf-8") if live_lock.exists() else None)
        w = self.build(env={"TELEGRAM_BOT_TOKEN": TOKEN, "TELEGRAM_CHAT_ID": CHAT_ID,
                            ACCESS_TOKEN_ENV: ACCESS_TOKEN})
        self.assertIsNone(w.instance_lock)
        self.poll(w, [update(95, "/memo 락 충돌 없음")])
        self.assertEqual(self.sends()[-1], "💬 카카오톡 나에게 보내기 완료")
        lock_file = instance_lock.lock_path_for(self.base)
        self.assertFalse(lock_file.exists())               # 테스트가 worker.lock 을 만들지 않음
        # 라이브 worktree 의 worker.lock 은 내용·존재 그대로
        live_after = (live_lock.exists(),
                      live_lock.read_text(encoding="utf-8") if live_lock.exists() else None)
        self.assertEqual(live_before, live_after)
        # base_dir 에 다른 인스턴스의 worker.lock(파일)이 있어도 /memo 처리는 그대로 동작
        lock_file.write_text("424242", encoding="utf-8")
        self.poll(w, [update(96, "/memo 두 번째")])
        self.assertEqual(self.sends()[-1], "💬 카카오톡 나에게 보내기 완료")
        self.assertEqual(lock_file.read_text(encoding="utf-8"), "424242")


if __name__ == "__main__":
    unittest.main()

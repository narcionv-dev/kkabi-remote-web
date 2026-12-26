"""Web QA v2 HTTP/HTML 보강 테스트 — response time · timeout · content-type · title · empty page · redirect."""

from __future__ import annotations

import time
import unittest

import fakes
from modules.web_qa import WebQaModule

PAGE_URL = "https://narcion-spec.github.io/option-pro/single-vision/"
CONTACT_URL = "https://narcion-spec.github.io/option-pro/contact/"
ALLOW = ["narcion-spec.github.io", "narcionv-dev.github.io"]
HEALTHY = ("<!doctype html><html><head><title>일반 단초점</title></head>"
           "<body><h1>일반 단초점 렌즈</h1></body></html>")


class ResponseTimeTests(unittest.TestCase):
    def build(self, handler):
        return WebQaModule({}, transport=fakes.FakeTransport(handler),
                           now_fn=lambda: 1_800_000_000.0, log=lambda m: None,
                           resolver=fakes.public_resolver)

    def cfg(self, **overrides):
        base = {"enabled": True, "targets": [{"name": "sv", "url": PAGE_URL}],
                "allow_hosts": list(ALLOW), "check_assets": False}
        base.update(overrides)
        return base

    def page_handler(self, body=HEALTHY, status=200, headers=None, delay=0.0, error=None):
        headers = {"Content-Type": "text/html"} if headers is None else headers

        def handler(method, url, headers_in, body_in, timeout):
            if delay:
                time.sleep(delay)
            if error is not None:
                raise error
            if url == PAGE_URL:
                return fakes.HttpResponse(status, headers, body.encode("utf-8"))
            return fakes.HttpResponse(200, {"Content-Length": "4"}, b"PNG")

        return handler

    def test_fast_healthy_page_records_timing_without_alert(self):
        module = self.build(self.page_handler())
        alerts, state = module.check(self.cfg(), {})
        self.assertEqual(alerts, [])
        ts = state["targets"]["sv"]
        self.assertEqual(ts["last_http_status"], 200)
        self.assertIsInstance(ts["last_latency_ms"], float)
        self.assertEqual(ts["content_type"], "text/html")
        self.assertIs(ts["title_present"], True)
        self.assertIs(ts["redirected"], False)

    def test_slow_response_alerts_when_over_threshold(self):
        module = self.build(self.page_handler(delay=0.05))
        alerts, state = module.check(self.cfg(max_response_time_ms=10), {})
        self.assertEqual(len(alerts), 1)
        self.assertIn("응답 느림", alerts[0].text)
        self.assertIn("10ms", alerts[0].text)
        self.assertEqual(state["targets"]["sv"]["last_issue_count"], 1)
        # 기본 5000ms 기준으로는 같은 지연이 통과
        alerts2, _ = module.check(self.cfg(), {})
        self.assertEqual(alerts2, [])

    def test_timeout_is_classified_as_timeout_issue(self):
        module = self.build(self.page_handler(error=TimeoutError("simulated timeout")))
        alerts, state = module.check(self.cfg(), {})
        self.assertEqual(len(alerts), 1)
        self.assertIn("응답 시간 초과(timeout)", alerts[0].text)
        self.assertEqual(state["targets"]["sv"]["last_issue_count"], 1)

    def test_urlerror_wrapping_timeout_is_classified_as_timeout_issue(self):
        # 실제 urllib 경로는 socket timeout 을 URLError(reason=TimeoutError) 로 감싼다.
        from urllib import error as urlerror
        import modules.web_qa as wq

        class _TimeoutOpener:
            def open(self, req, timeout=None):
                raise urlerror.URLError(TimeoutError("timed out"))

        bounded = wq._BoundedUrllibTransport(1024 + 1)
        bounded._opener = _TimeoutOpener()
        module = WebQaModule({}, transport=None, now_fn=lambda: 1_800_000_000.0,
                             log=lambda m: None, resolver=fakes.public_resolver)
        module._bounded_transport_for = lambda default_max_body_bytes=None: bounded
        alerts, state = module.check(self.cfg(), {})
        self.assertEqual(len(alerts), 1)
        self.assertIn("응답 시간 초과(timeout)", alerts[0].text)
        self.assertEqual(state["targets"]["sv"]["last_issue_count"], 1)

    def test_content_type_mismatch_flagged(self):
        module = self.build(self.page_handler(headers={"Content-Type": "application/json"}))
        alerts, _ = module.check(self.cfg(), {})
        self.assertEqual(len(alerts), 1)
        self.assertIn("Content-Type 이상", alerts[0].text)
        self.assertIn("application/json", alerts[0].text)
        # Content-Type 헤더가 아예 없으면 통과(오탐 0)
        module2 = self.build(self.page_handler(headers={}))
        alerts2, _ = module2.check(self.cfg(), {})
        self.assertEqual(alerts2, [])

    def test_missing_title_flagged_only_when_required(self):
        no_title = "<!doctype html><html><head></head><body><p>가격 150,000원</p></body></html>"
        module = self.build(self.page_handler(body=no_title))
        alerts, state = module.check(self.cfg(), {})
        self.assertEqual(alerts, [])
        self.assertIs(state["targets"]["sv"]["title_present"], False)
        # 전역 require_title
        alerts2, _ = module.check(self.cfg(require_title=True), {})
        self.assertEqual(len(alerts2), 1)
        self.assertIn("<title> 누락", alerts2[0].text)
        # 대상 별 require_title
        alerts3, _ = module.check(self.cfg(targets=[
            {"name": "sv", "url": PAGE_URL, "require_title": True}]), {})
        self.assertEqual(len(alerts3), 1)
        self.assertIn("<title> 누락", alerts3[0].text)

    def test_empty_page_flagged(self):
        module = self.build(self.page_handler(body="<html><head></head><body>   </body></html>"))
        alerts, _ = module.check(self.cfg(), {})
        self.assertEqual(len(alerts), 1)
        self.assertIn("빈 페이지", alerts[0].text)

    def test_redirect_recorded_and_optional_alert(self):
        def handler(method, url, headers_in, body_in, timeout):
            if url == PAGE_URL:
                return fakes.HttpResponse(301, {"Location": CONTACT_URL}, b"")
            if url == CONTACT_URL:
                return fakes.HttpResponse(200, {"Content-Type": "text/html"},
                                          HEALTHY.encode("utf-8"))
            return fakes.HttpResponse(404, {}, b"")

        module = self.build(handler)
        alerts, state = module.check(self.cfg(), {})
        self.assertEqual(alerts, [])
        self.assertIs(state["targets"]["sv"]["redirected"], True)
        alerts2, _ = module.check(self.cfg(forbid_redirect=True), {})
        self.assertEqual(len(alerts2), 1)
        self.assertIn("예상치 못한 리다이렉트", alerts2[0].text)

    def test_new_config_flags_validated(self):
        from modules.base import ModuleConfigError
        module = self.build(self.page_handler())
        for override in ({"max_response_time_ms": -1}, {"max_response_time_ms": "fast"},
                         {"check_html": "yes"}, {"require_title": 1}, {"forbid_redirect": "no"}):
            with self.subTest(override=override), self.assertRaises(ModuleConfigError):
                module.check(self.cfg(**override), {})


if __name__ == "__main__":
    unittest.main()

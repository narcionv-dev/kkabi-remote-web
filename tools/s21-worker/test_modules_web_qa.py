"""modules/web_qa.py 테스트 — 오프라인 synthetic HTML/fakes 기반.

정상 · 404/5xx 깨진 링크/이미지 · HEAD→GET 폴백 · 과대 이미지 · 보이는 텍스트만
forbidden_patterns 검사(<script>/<style>/주석/속성 제외) · SSRF/리다이렉트 차단 ·
안정 dedupe_key·상태 유실·재시도·복구 · compact 2줄 · worker 통합(기본 비활성/dedupe/unchanged).
"""

from __future__ import annotations

import contextlib
import io
import json
import re
import tempfile
import time
import unittest
from pathlib import Path

import fakes
from modules import formatting as fmt
from modules import web_qa as wq
from modules.base import ModuleConfigError
from modules.web_qa import WebQaModule
import worker as worker_mod
from worker import Worker

NOW = 1_800_000_000.0
PAGE_URL = "https://narcion-spec.github.io/option-pro/single-vision/"
CONTACT_URL = "https://narcion-spec.github.io/option-pro/contact/"
CSS_URL = "https://narcion-spec.github.io/option-pro/single-vision/assets/site.css"
QR_URL = "https://narcion-spec.github.io/option-pro/single-vision/assets/qr.png"
ALLOW = ["narcion-spec.github.io", "narcionv-dev.github.io"]


def healthy_html() -> str:
    return (
        "<!doctype html><html><head>"
        "<title>일반 단초점 렌즈</title>"
        "<style>.price::after{content:\"$1,500\";}</style>"
        "<script>const price=\"$ 99000\"; const t=`$ ${price}`; if(a<b){}</script>"
        "<!-- old price $120 -->"
        "<link rel=\"stylesheet\" href=\"assets/site.css\">"
        "</head><body>"
        "<h1>일반 단초점 렌즈</h1>"
        "<p>가격 150,000원</p>"
        "<a href=\"../contact/\">상담 문의</a>"
        "<a href=\"#price\">가격으로</a>"
        "<a href=\"https://open.er-api.com\">환율 API</a>"
        "<a href=\"https://evil.example.com/admin\">외부</a>"
        "<img src=\"assets/qr.png\" alt=\"QR\">"
        "<img src=\"assets/qr.png\">"
        "</body></html>"
    )


def page_html(body: str) -> str:
    return f"<!doctype html><html><head><title>t</title></head><body>{body}</body></html>"


class SiteWorld:
    """synthetic 정적 사이트. files[url] = dict(status, body, headers) | callable(method,url,headers) | 'timeout'."""

    def __init__(self, files=None):
        self.files = dict(files or {})
        self.requests = []

    def add(self, url, body="ok", status=200, headers=None):
        self.files[url] = {"status": status, "body": body, "headers": headers or {}}

    def handler(self, method, url, headers, body, timeout):
        self.requests.append({"method": method, "url": url, "headers": dict(headers or {})})
        entry = self.files.get(url)
        if entry is None:
            return fakes.json_response("not found", status=404)
        if callable(entry):
            return entry(method, url, headers)
        if entry == "timeout":
            raise TimeoutError("simulated timeout")
        out_body = entry.get("body", "")
        if method == "HEAD":
            out_body = b""
        return fakes.json_response(out_body, status=entry.get("status", 200),
                                   headers=entry.get("headers"))

    def methods_for(self, url):
        return [r["method"] for r in self.requests if r["url"] == url]

    def urls(self):
        return [r["url"] for r in self.requests]


def make_world(html: str = None) -> SiteWorld:
    world = SiteWorld()
    world.add(PAGE_URL, html if html is not None else healthy_html(), headers={"Content-Type": "text/html"})
    world.add(CONTACT_URL, page_html("<h1>상담</h1>"))
    world.add(CSS_URL, "body{}", headers={"Content-Length": "6"})
    world.add(QR_URL, b"PNG", headers={"Content-Length": "8675"})
    return world


class WebQaBase(unittest.TestCase):
    def setUp(self):
        self.clock = {"t": NOW}
        self.logs = []
        self.world = make_world()
        self.transport = fakes.FakeTransport(self.world.handler)
        self.module = self.build(self.transport)

    def build(self, transport, resolver=fakes.public_resolver):
        return WebQaModule({}, transport=transport, now_fn=lambda: self.clock["t"],
                           log=self.logs.append, resolver=resolver)

    def cfg(self, **overrides):
        base = {"enabled": True, "targets": [{"name": "sv", "url": PAGE_URL}],
                "allow_hosts": list(ALLOW)}
        base.update(overrides)
        return base


class WebQaHappyPathTests(WebQaBase):
    def test_metadata_and_defaults_disabled(self):
        meta = self.module.metadata
        self.assertEqual(meta.name, "web_qa")
        self.assertFalse(meta.enabled_by_default)
        self.assertEqual(meta.default_interval_seconds, 3600)
        self.assertFalse(wq.DEFAULTS["enabled"])
        self.assertEqual(wq.DEFAULTS["allow_hosts"], ["narcion-spec.github.io", "narcionv-dev.github.io"])
        self.assertEqual(wq.DEFAULTS["max_image_bytes"], 1_500_000)
        self.assertEqual(wq.DEFAULTS["max_links"], 20)
        self.assertTrue(wq.DEFAULTS["check_assets"])
        # enabled 미지정 → 기본 비활성, 명시적으로 true 여야 활성
        self.assertFalse(self.module.enabled({}, {}))
        self.assertTrue(self.module.enabled({"enabled": True}, {}))

    def test_healthy_page_no_alerts_and_counts(self):
        alerts, state = self.module.check(self.cfg(), {})
        self.assertEqual(alerts, [])
        ts = state["targets"]["sv"]
        self.assertEqual(ts["last_http_status"], 200)
        self.assertEqual(ts["last_issue_count"], 0)
        self.assertEqual(ts["assets_checked"], 3)  # site.css + ../contact/ + assets/qr.png(중복 1회)
        self.assertEqual(ts["last_alert_kind"] if "last_alert_kind" in ts else None, None)

    def test_only_same_allow_hosts_refs_are_requested_and_deduped(self):
        self.module.check(self.cfg(), {})
        urls = self.world.urls()
        self.assertFalse(any("open.er-api.com" in u for u in urls))
        self.assertFalse(any("evil.example.com" in u for u in urls))
        self.assertEqual(urls.count(QR_URL), 1)          # 중복 img src 1회만
        self.assertIn(CONTACT_URL, urls)                  # 상대 링크 정상 해석
        self.assertEqual(self.world.methods_for(PAGE_URL), ["GET"])
        self.assertEqual(self.world.methods_for(QR_URL), ["HEAD"])
        self.assertEqual(self.world.methods_for(CONTACT_URL), ["HEAD"])

    def test_repeat_check_unchanged_no_alerts_and_stable_state_hash(self):
        _, state1 = self.module.check(self.cfg(), {})
        self.clock["t"] += 300
        alerts2, state2 = self.module.check(self.cfg(), state1)
        self.assertEqual(alerts2, [])
        self.assertEqual(fmt.stable_state_hash(state1), fmt.stable_state_hash(state2))
        self.assertEqual(state2["targets"]["sv"]["last_http_status"], 200)

    def test_check_assets_false_skips_probes(self):
        self.module.check(self.cfg(check_assets=False), {})
        self.assertEqual(self.world.urls(), [PAGE_URL])
        # target 단위 override
        world2 = make_world()
        module2 = self.build(fakes.FakeTransport(world2.handler))
        cfg = self.cfg(targets=[{"name": "sv", "url": PAGE_URL, "check_assets": False}])
        _, state = module2.check(cfg, {})
        self.assertEqual(world2.urls(), [PAGE_URL])
        self.assertEqual(state["targets"]["sv"]["assets_checked"], 0)

    def test_max_links_cap_limits_probes(self):
        links = "".join(f"<a href=\"p{i:02d}/\">p{i:02d}</a>" for i in range(1, 31))
        world = make_world(page_html(links))
        for i in range(1, 31):
            world.add(f"https://narcion-spec.github.io/option-pro/single-vision/p{i:02d}/", "ok")
        module = self.build(fakes.FakeTransport(world.handler))
        alerts, state = module.check(self.cfg(max_links=5), {})
        self.assertEqual(alerts, [])
        self.assertEqual(state["targets"]["sv"]["assets_checked"], 5)
        probes = [u for u in world.urls() if u != PAGE_URL]
        self.assertEqual(len(probes), 5)


class WebQaProblemDetectionTests(WebQaBase):
    def test_broken_link_404_and_broken_image_500_detected(self):
        missing = "https://narcion-spec.github.io/option-pro/missing/"
        gone = "https://narcion-spec.github.io/option-pro/single-vision/assets/gone.png"
        html = page_html("<a href=\"../missing/\">없는 페이지</a><img src=\"assets/gone.png\">")
        world = make_world(html)
        world.add(missing, "nope", status=404)
        world.add(gone, "err", status=500)
        module = self.build(fakes.FakeTransport(world.handler))
        alerts, state = module.check(self.cfg(), {})
        self.assertEqual(len(alerts), 1)
        text = alerts[0].text
        self.assertIn("깨진 링크 HTTP 404", text)
        self.assertIn(missing, text)
        self.assertIn("깨진 이미지 HTTP 500", text)
        self.assertIn(gone, text)
        self.assertTrue(alerts[0].key.startswith("web_qa:sv:issues:"))
        ts = state["targets"]["sv"]
        self.assertEqual(ts["last_issue_count"], 2)
        expected_sig = wq.issues_signature([
            {"kind": "broken_link", "role": "link", "url": missing, "status": 404, "error": None},
            {"kind": "broken_link", "role": "image", "url": gone, "status": 500, "error": None},
        ])
        self.assertEqual(ts["issue_sig"], expected_sig)

    def test_head_405_falls_back_to_small_range_get(self):
        asset = "https://narcion-spec.github.io/option-pro/single-vision/assets/legacy.png"

        def legacy(method, url, headers):
            if method == "HEAD":
                return fakes.json_response(b"", status=405)
            self.assertIn("Range", headers)
            return fakes.json_response(b"x", status=206,
                                       headers={"Content-Range": "bytes 0-0/1000"})

        world = make_world(page_html("<img src=\"assets/legacy.png\">"))
        world.files[asset] = legacy
        module = self.build(fakes.FakeTransport(world.handler))
        alerts, state = module.check(self.cfg(), {})
        self.assertEqual(alerts, [])  # GET 폴백 200/206 → 정상
        self.assertEqual(world.methods_for(asset), ["HEAD", "GET"])
        self.assertEqual(state["targets"]["sv"]["last_issue_count"], 0)

    def test_head_403_then_get_404_is_broken(self):
        asset = "https://narcion-spec.github.io/option-pro/single-vision/assets/denied.png"

        def denied(method, url, headers):
            return fakes.json_response(b"", status=403 if method == "HEAD" else 404)

        world = make_world(page_html("<a href=\"assets/denied.png\">x</a>"))
        world.files[asset] = denied
        module = self.build(fakes.FakeTransport(world.handler))
        alerts, _ = module.check(self.cfg(), {})
        self.assertEqual(len(alerts), 1)
        self.assertIn("HTTP 404", alerts[0].text)
        self.assertIn(asset, alerts[0].text)

    def test_oversize_image_warning_and_limits(self):
        huge = "https://narcion-spec.github.io/option-pro/single-vision/assets/huge.png"
        html = page_html("<img src=\"assets/huge.png\">")
        world = make_world(html)
        world.add(huge, b"x", headers={"Content-Length": "2000000"})
        module = self.build(fakes.FakeTransport(world.handler))
        alerts, state = module.check(self.cfg(), {})
        self.assertEqual(len(alerts), 1)
        self.assertIn("과대 이미지 2,000,000B > 1,500,000B", alerts[0].text)
        self.assertIn(huge, alerts[0].text)
        self.assertEqual(state["targets"]["sv"]["last_issue_count"], 1)
        # target 단위 max_image_bytes override → 상한 상향 시 경고 없음
        alerts2, _ = module.check(self.cfg(targets=[
            {"name": "sv", "url": PAGE_URL, "max_image_bytes": 3_000_000}]), {})
        self.assertEqual(alerts2, [])
        # 전역 max_image_bytes 하향 시 경고
        alerts3, _ = module.check(self.cfg(max_image_bytes=1_000_000), {})
        self.assertIn("과대 이미지 2,000,000B > 1,000,000B", alerts3[0].text)

    def test_oversize_image_via_get_fallback_content_range(self):
        big = "https://narcion-spec.github.io/option-pro/single-vision/assets/big.png"

        def big_handler(method, url, headers):
            if method == "HEAD":
                return fakes.json_response(b"", status=405)
            return fakes.json_response(b"x", status=206, headers={
                "Content-Range": "bytes 0-0/2500000", "Content-Length": "1",
            })

        world = make_world(page_html("<img src=\"assets/big.png\">"))
        world.files[big] = big_handler
        module = self.build(fakes.FakeTransport(world.handler))
        alerts, _ = module.check(self.cfg(), {})
        self.assertEqual(len(alerts), 1)
        self.assertIn("2,500,000B > 1,500,000B", alerts[0].text)

    def test_srcset_images_are_probed(self):
        a = "https://narcion-spec.github.io/option-pro/single-vision/assets/a.webp"
        b = "https://narcion-spec.github.io/option-pro/single-vision/assets/b.webp"
        world = make_world(page_html(
            "<img srcset=\"assets/a.webp 1x, assets/b.webp 2x\" src=\"assets/a.webp\">"))
        world.add(a, b"a", headers={"Content-Length": "10"})
        world.add(b, b"b", headers={"Content-Length": "20"})
        module = self.build(fakes.FakeTransport(world.handler))
        alerts, state = module.check(self.cfg(), {})
        self.assertEqual(alerts, [])
        self.assertIn(a, world.urls())
        self.assertIn(b, world.urls())
        self.assertEqual(state["targets"]["sv"]["assets_checked"], 2)

    def test_http_503_page_reported(self):
        world = make_world()
        world.add(PAGE_URL, "down", status=503)
        module = self.build(fakes.FakeTransport(world.handler))
        alerts, state = module.check(self.cfg(), {})
        self.assertEqual(len(alerts), 1)
        self.assertIn("HTTP 503", alerts[0].text)
        self.assertEqual(state["targets"]["sv"]["last_http_status"], 503)

    def test_page_too_large_reported(self):
        world = make_world()
        world.add(PAGE_URL, b"x" * 2000, headers={"Content-Type": "text/html"})
        module = self.build(fakes.FakeTransport(world.handler))
        alerts, _ = module.check(self.cfg(max_html_bytes=1024), {})
        self.assertEqual(len(alerts), 1)
        self.assertIn("HTML 크기 상한 초과", alerts[0].text)

    def test_network_error_does_not_leak_exception_text(self):
        def boom(method, url, headers, body, timeout):
            raise RuntimeError("SECRET_TOKEN_SHOULD_NOT_LEAK")

        module = self.build(fakes.FakeTransport(boom))
        alerts, _ = module.check(self.cfg(), {})
        self.assertEqual(len(alerts), 1)
        self.assertIn("네트워크 오류", alerts[0].text)
        self.assertNotIn("SECRET_TOKEN_SHOULD_NOT_LEAK", alerts[0].text)


class WebQaForbiddenPatternTests(WebQaBase):
    def test_script_style_comment_attribute_dollar_are_not_flagged(self):
        html = (
            "<!doctype html><html><head>"
            "<style>.x::after{content:'$88 USD'}</style>"
            "<script>const a = '$99'; const b = `$ ${a}`; if (1 < 2) {}</script>"
            "</head><body>"
            "<!-- 삭제된 가격 $77 -->"
            "<p title=\"$66\">가격은 150,000원</p>"
            "</body></html>"
        )
        world = make_world(html)
        module = self.build(fakes.FakeTransport(world.handler))
        alerts, state = module.check(self.cfg(targets=[
            {"name": "sv", "url": PAGE_URL, "forbidden_patterns": ["\\$\\s*\\d"]}]), {})
        self.assertEqual(alerts, [])
        self.assertEqual(state["targets"]["sv"]["last_issue_count"], 0)

    def test_visible_text_dollar_is_flagged_with_excerpt(self):
        html = page_html("<p title=\"$60\">지금 $55 특가</p><script>const x = '$99';</script>")
        world = make_world(html)
        module = self.build(fakes.FakeTransport(world.handler))
        alerts, state = module.check(self.cfg(targets=[
            {"name": "sv", "url": PAGE_URL, "forbidden_patterns": ["\\$\\s*\\d"]}]), {})
        self.assertEqual(len(alerts), 1)
        text = alerts[0].text
        self.assertIn("금지 패턴", text)
        self.assertIn("$55", text)
        self.assertNotIn("$99", text)
        self.assertNotIn("$60", text)
        self.assertEqual(state["targets"]["sv"]["last_issue_count"], 1)

    def test_html_entity_dollar_is_visible_text(self):
        world = make_world(page_html("<p>가격 &#36;45</p>"))
        module = self.build(fakes.FakeTransport(world.handler))
        alerts, _ = module.check(self.cfg(targets=[
            {"name": "sv", "url": PAGE_URL, "forbidden_patterns": ["\\$\\s*\\d"]}]), {})
        self.assertEqual(len(alerts), 1)
        self.assertIn("$45", alerts[0].text)

    def test_live_currency_toggle_word_usd_not_dollar_pattern(self):
        # 실제 고객 페이지에는 언어 토글 '🇺🇸 USD' 가 보이는 텍스트로 있다 → 달러 금액 패턴은 오탐 0
        world = make_world(page_html("<span>🇺🇸 USD</span><p>가격 150,000원</p>"))
        module = self.build(fakes.FakeTransport(world.handler))
        alerts, _ = module.check(self.cfg(targets=[
            {"name": "sv", "url": PAGE_URL, "forbidden_patterns": ["\\$\\s*\\d"]}]), {})
        self.assertEqual(alerts, [])


class WebQaSsrfTests(WebQaBase):
    def test_blocked_targets_never_touch_network(self):
        transport = fakes.FakeTransport(lambda *a: self.fail("network must not be called"))
        module = self.build(transport, resolver=fakes.public_resolver)
        for url in ("http://narcion-spec.github.io/option-pro/",
                    "https://127.0.0.1/admin",
                    "https://localhost/admin",
                    "https://evil.example.com/"):
            with self.subTest(url=url):
                alerts, state = module.check(self.cfg(targets=[{"name": "t", "url": url}]), {})
                self.assertEqual(len(alerts), 1)
                self.assertIn("SSRF 차단", alerts[0].text)
                self.assertEqual(state["targets"]["t"]["last_issue_count"], 1)
        self.assertEqual(transport.requests, [])

    def test_private_dns_resolution_blocked(self):
        transport = fakes.FakeTransport(lambda *a: self.fail("network must not be called"))
        module = self.build(transport, resolver=fakes.private_resolver)
        alerts, _ = module.check(self.cfg(), {})
        self.assertEqual(len(alerts), 1)
        self.assertIn("SSRF 차단", alerts[0].text)
        self.assertEqual(transport.requests, [])

    def test_page_redirect_to_foreign_host_blocked(self):
        world = make_world()
        world.files[PAGE_URL] = {"status": 302, "body": b"", "headers": {"Location": "https://evil.example.com/"}}
        module = self.build(fakes.FakeTransport(world.handler))
        alerts, _ = module.check(self.cfg(), {})
        self.assertEqual(len(alerts), 1)
        self.assertIn("SSRF 차단", alerts[0].text)
        self.assertNotIn("evil.example.com", world.urls())

    def test_asset_redirect_to_foreign_host_blocked(self):
        asset = "https://narcion-spec.github.io/option-pro/single-vision/assets/moved.png"
        world = make_world(page_html("<img src=\"assets/moved.png\">"))
        world.files[asset] = {"status": 302, "body": b"", "headers": {"Location": "https://evil.example.com/x"}}
        module = self.build(fakes.FakeTransport(world.handler))
        alerts, _ = module.check(self.cfg(), {})
        self.assertEqual(len(alerts), 1)
        self.assertIn("ssrf_blocked", alerts[0].text)
        self.assertIn("접근 실패 이미지", alerts[0].text)
        self.assertNotIn("evil.example.com", world.urls())

    def test_asset_redirect_within_allow_hosts_ok(self):
        world = make_world(page_html("<a href=\"../old/\">old</a>"))
        old = "https://narcion-spec.github.io/option-pro/old/"
        world.files[old] = {"status": 301, "body": b"", "headers": {"Location": CONTACT_URL}}
        module = self.build(fakes.FakeTransport(world.handler))
        alerts, _ = module.check(self.cfg(), {})
        self.assertEqual(alerts, [])

    def test_insecure_http_and_foreign_refs_are_skipped(self):
        html = page_html(
            "<a href=\"http://narcion-spec.github.io/option-pro/x/\">http</a>"
            "<a href=\"https://attacker.example/steal\">외부</a>"
            "<a href=\"mailto:a@b.com\">mail</a>"
            "<a href=\"javascript:void(0)\">js</a>")
        world = make_world(html)
        module = self.build(fakes.FakeTransport(world.handler))
        alerts, _ = module.check(self.cfg(), {})
        self.assertEqual(alerts, [])
        self.assertEqual(world.urls(), [PAGE_URL])


class WebQaDedupeStateTests(WebQaBase):
    def _broken_world(self):
        world = make_world(page_html("<a href=\"../missing/\">없음</a>"))
        world.add("https://narcion-spec.github.io/option-pro/missing/", "nope", status=404)
        return world

    def test_same_issue_no_repeat_and_stable_key_across_state_loss(self):
        module = self.build(fakes.FakeTransport(self._broken_world().handler))
        alerts1, state1 = module.check(self.cfg(), {})
        self.assertEqual(len(alerts1), 1)
        key1 = alerts1[0].key
        module.on_alerts_sent(state1, alerts1)
        # 변화 없음 → 알림 0건
        alerts2, state2 = module.check(self.cfg(), state1)
        self.assertEqual(alerts2, [])
        self.clock["t"] += 300
        alerts3, state3 = module.check(self.cfg(), state2)
        self.assertEqual(alerts3, [])
        # 상태 유실(같은 시간 버킷) → 같은 dedupe_key 로 다시 만들어짐 (worker dedupe 가 차단)
        alerts4, _ = module.check(self.cfg(), {})
        self.assertEqual(len(alerts4), 1)
        self.assertEqual(alerts4[0].key, key1)
        # 다음 버킷에서 상태 유실 → 키의 버킷만 달라지고 시그니처는 같다
        self.clock["t"] = NOW + 3600
        alerts5, _ = module.check(self.cfg(), {})
        self.assertEqual(len(alerts5), 1)
        sig_part = key1.split(":issues:")[1].rsplit(":", 1)[0]
        self.assertEqual(alerts5[0].key, f"web_qa:sv:issues:{sig_part}:{int((NOW + 3600) // 3600)}")

    def test_unsent_alert_is_retried_with_same_key(self):
        module = self.build(fakes.FakeTransport(self._broken_world().handler))
        alerts1, state1 = module.check(self.cfg(), {})
        self.assertEqual(len(alerts1), 1)
        # 발송 실패(or dry-run) 를 가정 — on_alerts_sent 미호출
        alerts2, state2 = module.check(self.cfg(), state1)
        self.assertEqual(len(alerts2), 1)
        self.assertEqual(alerts2[0].key, alerts1[0].key)
        self.assertEqual(alerts2[0].text, alerts1[0].text)
        module.on_alerts_sent(state2, alerts2)
        alerts3, _ = module.check(self.cfg(), state2)
        self.assertEqual(alerts3, [])

    def test_changed_issue_set_gets_new_alert_and_keeps_episode_anchor(self):
        world = self._broken_world()
        module = self.build(fakes.FakeTransport(world.handler))
        alerts1, state1 = module.check(self.cfg(), {})
        module.on_alerts_sent(state1, alerts1)
        anchor = state1["targets"]["sv"]["issue_since"]
        self.assertEqual(anchor, int(NOW))
        # 두 번째 문제 추가 + 다른 시각
        self.clock["t"] += 120
        gone = "https://narcion-spec.github.io/option-pro/single-vision/assets/gone.png"
        html = page_html("<a href=\"../missing/\">없음</a><img src=\"assets/gone.png\">")
        world.files[PAGE_URL]["body"] = html
        world.add(gone, "err", status=500)
        alerts2, state2 = module.check(self.cfg(), state1)
        self.assertEqual(len(alerts2), 1)
        self.assertNotEqual(alerts2[0].key, alerts1[0].key)
        self.assertIn("깨진 이미지 HTTP 500", alerts2[0].text)
        self.assertEqual(state2["targets"]["sv"]["issue_since"], anchor)  # 같은 장애 에피소드
        module.on_alerts_sent(state2, alerts2)
        alerts3, _ = module.check(self.cfg(), state2)
        self.assertEqual(alerts3, [])

    def test_recovery_alert_once_with_episode_anchor(self):
        world = self._broken_world()
        module = self.build(fakes.FakeTransport(world.handler))
        alerts1, state1 = module.check(self.cfg(), {})
        module.on_alerts_sent(state1, alerts1)
        # 문제 해결
        self.clock["t"] += 600
        world.files[PAGE_URL]["body"] = healthy_html()
        rec, state2 = module.check(self.cfg(), state1)
        self.assertEqual(len(rec), 1)
        self.assertEqual(rec[0].key, f"web_qa:sv:recovered:{int(NOW)}")
        self.assertIn("정상", rec[0].text)
        self.assertIn("문제 0건", rec[0].text)
        self.assertFalse(state2["targets"]["sv"]["issue_sig"])
        module.on_alerts_sent(state2, rec)
        again, state3 = module.check(self.cfg(), state2)
        self.assertEqual(again, [])
        self.clock["t"] += 300
        again2, _ = module.check(self.cfg(), state3)
        self.assertEqual(again2, [])

    def test_recovery_alert_retried_until_sent(self):
        world = self._broken_world()
        module = self.build(fakes.FakeTransport(world.handler))
        alerts1, state1 = module.check(self.cfg(), {})
        module.on_alerts_sent(state1, alerts1)
        world.files[PAGE_URL]["body"] = healthy_html()
        rec1, state2 = module.check(self.cfg(), state1)
        self.assertEqual(len(rec1), 1)
        rec2, state3 = module.check(self.cfg(), state2)  # 미발송 → 같은 키로 재시도
        self.assertEqual(len(rec2), 1)
        self.assertEqual(rec2[0].key, rec1[0].key)
        module.on_alerts_sent(state3, rec2)
        rec3, _ = module.check(self.cfg(), state3)
        self.assertEqual(rec3, [])


class WebQaCompactTests(WebQaBase):
    def _broken_module_and_cfg(self, **cfg_extra):
        world = make_world(page_html("<a href=\"../missing/\">없음</a>"))
        world.add("https://narcion-spec.github.io/option-pro/missing/", "nope", status=404)
        module = self.build(fakes.FakeTransport(world.handler))
        cfg = self.cfg(format_mode="compact", targets=[
            {"name": "sv", "url": PAGE_URL, "forbidden_patterns": ["\\$\\s*\\d"]}])
        cfg.update(cfg_extra)
        return module, cfg, world

    def test_compact_issue_and_recovered_two_lines(self):
        module, cfg, world = self._broken_module_and_cfg()
        alerts, state = module.check(cfg, {})
        self.assertEqual(len(alerts), 1)
        text = alerts[0].text
        self.assertEqual(text.count("\n"), 1)
        line1, line2 = text.split("\n")
        self.assertTrue(line1.startswith("[🧪 QA ISSUE] sv — 문제 1건"))
        self.assertIn(PAGE_URL, line2)
        self.assertIn("|", line2)
        self.assertIn("issues=1", line2)
        self.assertIn("broken=1", line2)
        module.on_alerts_sent(state, alerts)
        world.files[PAGE_URL]["body"] = healthy_html()
        rec, _ = module.check(cfg, state)
        self.assertEqual(len(rec), 1)
        self.assertEqual(rec[0].text.count("\n"), 1)
        r1, r2 = rec[0].text.split("\n")
        self.assertTrue(r1.startswith("[✅ QA OK] sv — HTTP 200 · 문제 0건"))
        self.assertIn("issues=0", r2)

    def test_compact_masks_secret_in_url(self):
        secret_url = PAGE_URL + "?token=SUPERSECRET123456"
        world = make_world()
        world.add(secret_url, "down", status=503)
        module = self.build(fakes.FakeTransport(world.handler))
        cfg = self.cfg(format_mode="compact", targets=[{"name": "sv", "url": secret_url}])
        alerts, _ = module.check(cfg, {})
        self.assertEqual(len(alerts), 1)
        self.assertNotIn("SUPERSECRET123456", alerts[0].text)
        self.assertIn("***", alerts[0].text)

    def test_default_format_masks_secret_in_url(self):
        secret_url = PAGE_URL + "?token=SUPERSECRET123456"
        world = make_world()
        world.add(secret_url, "down", status=503)
        module = self.build(fakes.FakeTransport(world.handler))
        alerts, _ = module.check(self.cfg(targets=[{"name": "sv", "url": secret_url}]), {})
        self.assertNotIn("SUPERSECRET123456", alerts[0].text)
        self.assertIn("***", alerts[0].text)

    def test_invalid_format_mode_rejected(self):
        module, cfg, _ = self._broken_module_and_cfg()
        with self.assertRaises(ModuleConfigError):
            module.check(dict(cfg, format_mode="fancy"), {})


class WebQaConfigValidationTests(WebQaBase):
    def test_invalid_configs_rejected(self):
        base_target = {"name": "sv", "url": PAGE_URL}
        cases = [
            {"targets": []},
            {"targets": "nope"},
            {"targets": [{"name": "sv"}]},
            {"targets": [{"name": "sv", "url": 1}]},
            {"targets": [base_target, base_target]},
            {"targets": [{"name": "sv", "url": PAGE_URL, "forbidden_patterns": "\\$"}]},
            {"targets": [{"name": "sv", "url": PAGE_URL, "forbidden_patterns": [""]}]},
            {"targets": [{"name": "sv", "url": PAGE_URL, "forbidden_patterns": ["("]}]},
            {"targets": [{"name": "sv", "url": PAGE_URL, "forbidden_patterns": ["a*"]}]},
            {"targets": [{"name": "sv", "url": PAGE_URL, "forbidden_patterns": ["x" * 201]}]},
            {"targets": [{"name": "sv", "url": PAGE_URL, "max_image_bytes": 0}]},
            {"targets": [{"name": "sv", "url": PAGE_URL, "max_image_bytes": True}]},
            {"targets": [{"name": "sv", "url": PAGE_URL, "check_assets": "yes"}]},
            {"targets": [base_target], "allow_hosts": []},
            {"targets": [base_target], "allow_hosts": ["*"]},
            {"targets": [base_target], "allow_hosts": ["127.0.0.1"]},
            {"targets": [base_target], "timeout_seconds": 0},
            {"targets": [base_target], "timeout_seconds": 61},
            {"targets": [base_target], "max_redirects": 6},
            {"targets": [base_target], "max_links": 0},
            {"targets": [base_target], "max_links": 101},
            {"targets": [base_target], "max_image_bytes": 0},
            {"targets": [base_target], "max_html_bytes": 100},
            {"targets": [base_target], "check_assets": "true"},
            {"targets": [base_target], "format_mode": "ultra"},
            {"targets": [base_target], "dedupe_bucket_seconds": 10},
        ]
        for override in cases:
            with self.subTest(override=override):
                cfg = self.cfg()
                cfg.update(override)
                with self.assertRaises(ModuleConfigError):
                    self.module.check(cfg, {})
        # 검증 실패 시 네트워크 호출 0건
        self.assertEqual(self.world.requests, [])


class WebQaWorkerIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.clock = {"t": NOW}
        self.logs = []
        self.world = make_world()
        self.transport = fakes.FakeTransport(self.world.handler)

    def tearDown(self):
        self.tmp.cleanup()

    def _config(self, web_qa_cfg, **extra):
        cfg = {
            "poll_slice_seconds": 1,
            "modules": {
                "github_watcher": {"enabled": False},
                "ddalkak_watcher": {"enabled": False},
                "notion_watcher": {"enabled": False},
                "site_health": {"enabled": False},
                "web_qa": web_qa_cfg,
            },
            "commands": {"enabled": False},
            "telegram_commands": {"enabled": False},
            "auto_update": {"enabled": False},
            "handoff": {"enabled": False},
        }
        cfg.update(extra)
        return cfg

    def _worker(self, web_qa_cfg, dry_run=False, **extra):
        return Worker(self._config(web_qa_cfg, **extra), {}, self.base,
                      transport=self.transport, now_fn=lambda: self.clock["t"],
                      sleep_fn=lambda s: None, resolver=fakes.public_resolver,
                      log=self.logs.append, dry_run=dry_run)

    def test_default_config_registers_web_qa_disabled(self):
        defaults = worker_mod.DEFAULT_CONFIG["modules"]["web_qa"]
        self.assertFalse(defaults["enabled"])
        self.assertEqual(defaults["interval_seconds"], 3600)
        worker = Worker(self._config({"enabled": False}), {}, self.base,
                        transport=self.transport, now_fn=lambda: self.clock["t"],
                        resolver=fakes.public_resolver, log=self.logs.append)
        self.assertIsInstance(worker.modules["web_qa"], WebQaModule)
        self.assertNotIn("web_qa", worker.enabled_module_names())
        self.assertIn("web_qa: 비활성", worker.status_text())

    def test_enabled_web_qa_runs_in_worker_and_dry_run_previews(self):
        qa_cfg = {"enabled": True, "interval_seconds": 3600,
                  "targets": [{"name": "sv", "url": PAGE_URL}], "allow_hosts": list(ALLOW)}
        worker = self._worker(qa_cfg, dry_run=True)
        self.assertIn("web_qa", worker.enabled_module_names())
        self.assertIn("web_qa: 활성", worker.status_text())
        summary = worker.run_once(poll_telegram=False)
        result = summary["modules"]["web_qa"]
        self.assertTrue(result["ok"])
        self.assertEqual(result["alerts"], 0)
        self.assertEqual(self.world.methods_for(PAGE_URL), ["GET"])
        # dry-run 은 dedupe 키를 기록하지 않는다
        self.assertEqual(worker.state["dedupe"]["keys"], {})

    def test_dry_run_with_issue_logs_preview_and_no_send(self):
        world = make_world(page_html("<a href=\"../missing/\">없음</a>"))
        world.add("https://narcion-spec.github.io/option-pro/missing/", "nope", status=404)
        transport = fakes.FakeTransport(world.handler)
        qa_cfg = {"enabled": True, "interval_seconds": 3600,
                  "targets": [{"name": "sv", "url": PAGE_URL}], "allow_hosts": list(ALLOW)}
        worker = Worker(self._config(qa_cfg), {}, self.base, transport=transport,
                        now_fn=lambda: self.clock["t"], sleep_fn=lambda s: None,
                        resolver=fakes.public_resolver, log=self.logs.append, dry_run=True)
        summary = worker.run_once(poll_telegram=False)
        self.assertEqual(summary["modules"]["web_qa"]["alerts"], 1)
        self.assertTrue(any("[DRY-RUN] web_qa:" in line for line in self.logs))
        self.assertEqual(worker.state["dedupe"]["keys"], {})
        self.assertFalse(any("api.telegram.org" in r["url"] for r in transport.requests))

    def test_worker_dedupe_suppresses_same_key_after_state_loss(self):
        world = make_world(page_html("<a href=\"../missing/\">없음</a>"))
        world.add("https://narcion-spec.github.io/option-pro/missing/", "nope", status=404)
        transport = fakes.FakeTransport(world.handler)
        qa_cfg = {"enabled": True, "interval_seconds": 10, "format_mode": "compact",
                  "targets": [{"name": "sv", "url": PAGE_URL}],
                  "allow_hosts": list(ALLOW), "dedupe_bucket_seconds": 3600}
        worker = Worker(self._config(qa_cfg), {}, self.base, transport=transport,
                        now_fn=lambda: self.clock["t"], sleep_fn=lambda s: None,
                        resolver=fakes.public_resolver, log=self.logs.append)
        skipped_total = 0
        first_result = None
        for i in range(5):
            res = worker.run_once(poll_telegram=False)
            first_result = first_result or res["modules"]["web_qa"]
            if i:
                skipped_total += res["modules"]["web_qa"]["dedupe_skipped"]
            worker.state["modules"]["web_qa"] = {}  # 상태 유실 가정
            self.clock["t"] += 60
        self.assertEqual(len(worker.state["dedupe"]["keys"]), 1)  # 같은 키 하나만
        self.assertEqual(skipped_total, 4)
        alerts_emitted = [e for e in worker.emitted if "QA ISSUE" in e]
        # 상태 유실로 4번 다시 만들어졌지만 worker dedupe 가 막아 새 알림은 1회만
        self.assertEqual(len(alerts_emitted), 1)
        self.assertEqual(first_result["alerts"], 1)
        self.assertEqual(first_result["delivered"], 1)
        alert_text = alerts_emitted[0]
        self.assertEqual(alert_text.count("\n"), 1)
        self.assertTrue(alert_text.startswith("[🧪 QA ISSUE] sv"))

    def test_worker_unchanged_healthy_10_polls_zero_alerts(self):
        qa_cfg = {"enabled": True, "interval_seconds": 10,
                  "targets": [{"name": "sv", "url": PAGE_URL}], "allow_hosts": list(ALLOW)}
        worker = self._worker(qa_cfg)
        for _ in range(10):
            self.clock["t"] += 60
            res = worker.run_once(poll_telegram=False)["modules"]["web_qa"]
            self.assertEqual(res["alerts"], 0)
            self.assertEqual(res["delivered"], 0)
        self.assertEqual(worker.emitted, [])
        self.assertEqual(worker.state["unchanged"]["web_qa"]["unchanged_streak"], 9)
        self.assertEqual(worker.state["dedupe"]["keys"], {})

    def test_worker_unchanged_suppression_persistent_issue_one_alert(self):
        world = make_world(page_html("<a href=\"../missing/\">없음</a>"))
        world.add("https://narcion-spec.github.io/option-pro/missing/", "nope", status=404)
        transport = fakes.FakeTransport(world.handler)
        qa_cfg = {"enabled": True, "interval_seconds": 10,
                  "targets": [{"name": "sv", "url": PAGE_URL}], "allow_hosts": list(ALLOW)}
        worker = Worker(self._config(qa_cfg), {}, self.base, transport=transport,
                        now_fn=lambda: self.clock["t"], sleep_fn=lambda s: None,
                        resolver=fakes.public_resolver, log=self.logs.append)
        total_alerts = 0
        for _ in range(10):
            self.clock["t"] += 60
            total_alerts += worker.run_once(poll_telegram=False)["modules"]["web_qa"]["alerts"]
        self.assertEqual(total_alerts, 1)  # 첫 감지 1회만
        self.assertEqual(len([e for e in worker.emitted if "웹 QA 문제 감지" in e]), 1)

    def test_global_alerts_format_mode_applies_to_web_qa(self):
        qa_cfg = {"enabled": True, "interval_seconds": 3600,
                  "targets": [{"name": "sv", "url": PAGE_URL}], "allow_hosts": list(ALLOW)}
        worker = self._worker(qa_cfg, alerts={"format_mode": "compact"})
        self.assertEqual(worker.module_cfg("web_qa")["format_mode"], "compact")

    def test_config_example_web_qa_block_is_safe_default(self):
        path = Path(worker_mod.__file__).resolve().parent / "config.example.json"
        raw = json.loads(path.read_text(encoding="utf-8"))
        qa = raw["modules"]["web_qa"]
        self.assertFalse(qa["enabled"])
        self.assertTrue(set(qa["allow_hosts"]) <= {"narcion-spec.github.io", "narcionv-dev.github.io"})
        self.assertTrue(qa["targets"])
        for target in qa["targets"]:
            self.assertTrue(target["url"].startswith("https://"))
            host = target["url"].split("/")[2]
            self.assertIn(host, qa["allow_hosts"])
            for pattern in target.get("forbidden_patterns", []):
                compiled = re.compile(pattern)
                self.assertIsNone(compiled.match(""))
        self.assertNotIn("WORKER_TRIGGER_ENABLED", json.dumps(raw))

    def test_cli_status_lists_web_qa(self):
        config_path = self.base / "config.json"
        qa_cfg = {"enabled": True, "interval_seconds": 3600,
                  "targets": [{"name": "sv", "url": PAGE_URL}], "allow_hosts": list(ALLOW)}
        config_path.write_text(json.dumps(self._config(qa_cfg), ensure_ascii=False),
                               encoding="utf-8")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = worker_mod.main(["--config", str(config_path),
                                    "--state", str(self.base / "state.json"), "--status"])
        self.assertEqual(code, 0)
        text = out.getvalue()
        self.assertIn("web_qa: 활성 · 3600s", text)


class _FakeStream:
    def __init__(self, total):
        self.total = total
        self.pos = 0

    def read(self, n=-1):
        if n is None or n < 0:
            raise AssertionError("unbounded read is not allowed")
        take = min(n, max(0, self.total - self.pos))
        self.pos += take
        return b"x" * take


class _FakeUrllibResp:
    def __init__(self, status, headers, stream):
        self.status = status
        self.headers = headers
        self._stream = stream

    def read(self, n=-1):
        return self._stream.read(n)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class _FakeOpener:
    def __init__(self, status, headers, stream):
        self.status = status
        self.headers = headers
        self.stream = stream
        self.calls = 0

    def open(self, req, timeout=None):
        self.calls += 1
        return _FakeUrllibResp(self.status, self.headers, self.stream)


class WebQaBoundedAssetTests(WebQaBase):
    def _asset(self, name):
        return f"https://narcion-spec.github.io/option-pro/single-vision/assets/{name}"

    def test_get_fallback_200_ignoring_range_without_length_is_bounded(self):
        asset = self._asset("stream.png")

        def handler(method, url, headers):
            if method == "HEAD":
                return fakes.json_response(b"", status=405)
            return fakes.json_response(b"x" * 2_000_000, status=200)  # Range 무시·CL 없음

        world = make_world(page_html("<img src=\"assets/stream.png\">"))
        world.files[asset] = handler
        module = self.build(fakes.FakeTransport(world.handler))
        alerts, _ = module.check(self.cfg(), {})
        self.assertEqual(len(alerts), 1)
        self.assertIn("과대 이미지", alerts[0].text)
        self.assertIn("수신 상한 1,500,001B", alerts[0].text)

    def test_bounded_urllib_transport_stops_at_cap_and_never_reads_unbounded(self):
        stream = _FakeStream(50_000_000)
        transport = wq._BoundedUrllibTransport()
        transport._opener = _FakeOpener(200, {"Content-Length": ""}, stream)
        resp = transport.request("GET", "https://narcion-spec.github.io/a.png",
                                 {"Range": "bytes=0-0"}, None, 5,
                                 max_body_bytes=1001, collect_body=False)
        self.assertEqual(resp.bytes_received, 1001)
        self.assertEqual(stream.pos, 1001)  # 상한 초과 수신 0
        self.assertTrue(resp.body_truncated)
        self.assertEqual(resp.body, b"")

    def test_bounded_transport_skips_body_when_content_length_already_oversize(self):
        stream = _FakeStream(50_000_000)
        transport = wq._BoundedUrllibTransport()
        transport._opener = _FakeOpener(200, {"Content-Length": "9999999"}, stream)
        resp = transport.request("GET", "https://narcion-spec.github.io/a.png",
                                 {}, None, 5, max_body_bytes=1001)
        self.assertEqual(stream.pos, 0)  # 본문 읽기 0
        self.assertTrue(resp.body_truncated)
        self.assertEqual(resp.headers.get("content-length"), "9999999")

    def test_get_206_content_range_total_size_is_exact(self):
        small = self._asset("ok.png")
        big = self._asset("big.png")

        def make(total):
            def handler(method, url, headers):
                if method == "HEAD":
                    return fakes.json_response(b"", status=405)
                self.assertIn("Range", headers)
                return fakes.json_response(b"x", status=206,
                                           headers={"Content-Range": f"bytes 0-0/{total}"})
            return handler

        world = make_world(page_html("<img src=\"assets/ok.png\"><img src=\"assets/big.png\">"))
        world.files[small] = make(1499999)
        world.files[big] = make(1500001)
        module = self.build(fakes.FakeTransport(world.handler))
        alerts, state = module.check(self.cfg(), {})
        self.assertEqual(len(alerts), 1)
        self.assertIn("1,500,001B > 1,500,000B", alerts[0].text)
        self.assertIn(big, alerts[0].text)
        self.assertNotIn(small, alerts[0].text)
        self.assertEqual(state["targets"]["sv"]["last_issue_count"], 1)

    def test_get_200_without_content_length_small_body_is_ok(self):
        asset = self._asset("small.png")

        def handler(method, url, headers):
            if method == "HEAD":
                return fakes.json_response(b"", status=405)
            return fakes.json_response(b"x" * 500, status=200)

        world = make_world(page_html("<img src=\"assets/small.png\">"))
        world.files[asset] = handler
        module = self.build(fakes.FakeTransport(world.handler))
        alerts, state = module.check(self.cfg(), {})
        self.assertEqual(alerts, [])
        self.assertEqual(state["targets"]["sv"]["last_issue_count"], 0)

    def test_get_200_with_oversize_content_length_is_flagged_without_body(self):
        asset = self._asset("declared.png")

        def handler(method, url, headers):
            if method == "HEAD":
                return fakes.json_response(b"", status=405)
            return fakes.json_response(b"", status=200, headers={"Content-Length": "2500000"})

        world = make_world(page_html("<img src=\"assets/declared.png\">"))
        world.files[asset] = handler
        module = self.build(fakes.FakeTransport(world.handler))
        alerts, _ = module.check(self.cfg(), {})
        self.assertEqual(len(alerts), 1)
        self.assertIn("2,500,000B > 1,500,000B", alerts[0].text)

    def test_head_403_to_get_206_ok_and_head_403_to_get_403_broken(self):
        ok_asset = self._asset("ok206.png")
        denied = self._asset("denied403.png")

        def ok_handler(method, url, headers):
            if method == "HEAD":
                return fakes.json_response(b"", status=403)
            return fakes.json_response(b"x", status=206,
                                       headers={"Content-Range": "bytes 0-0/2048"})

        def denied_handler(method, url, headers):
            return fakes.json_response(b"", status=403)

        world = make_world(page_html("<img src=\"assets/ok206.png\"><img src=\"assets/denied403.png\">"))
        world.files[ok_asset] = ok_handler
        world.files[denied] = denied_handler
        module = self.build(fakes.FakeTransport(world.handler))
        alerts, _ = module.check(self.cfg(), {})
        self.assertEqual(len(alerts), 1)
        self.assertIn("HTTP 403", alerts[0].text)
        self.assertIn(denied, alerts[0].text)
        self.assertNotIn(ok_asset, alerts[0].text)
        self.assertEqual(world.methods_for(ok_asset), ["HEAD", "GET"])

    def test_asset_redirect_intermediate_hop_outside_allow_hosts_blocked(self):
        asset = self._asset("hop.png")
        mid = "https://narcion-spec.github.io/option-pro/single-vision/mid/"
        world = make_world(page_html("<img src=\"assets/hop.png\">"))
        world.files[asset] = {"status": 302, "body": b"", "headers": {"Location": mid}}
        world.files[mid] = {"status": 302, "body": b"", "headers": {"Location": "https://evil.example.com/x"}}
        module = self.build(fakes.FakeTransport(world.handler))
        alerts, _ = module.check(self.cfg(), {})
        self.assertEqual(len(alerts), 1)
        self.assertIn("ssrf_blocked", alerts[0].text)
        self.assertNotIn("https://evil.example.com/x", world.urls())

    def test_asset_redirect_to_private_ip_blocked(self):
        for target in ("https://127.0.0.1/x.png", "https://10.0.0.5/x.png", "https://169.254.169.254/latest/meta-data/"):
            with self.subTest(target=target):
                asset = self._asset("priv.png")
                world = make_world(page_html("<img src=\"assets/priv.png\">"))
                world.files[asset] = {"status": 302, "body": b"", "headers": {"Location": target}}
                module = self.build(fakes.FakeTransport(world.handler))
                alerts, _ = module.check(self.cfg(), {})
                self.assertEqual(len(alerts), 1)
                self.assertIn("ssrf_blocked", alerts[0].text)
                self.assertNotIn(target, world.urls())

    def test_redirect_hop_excess_fails_safely(self):
        asset = self._asset("loop.png")
        world = make_world(page_html("<img src=\"assets/loop.png\">"))
        chain = [asset] + [self._asset(f"hop{i}.png") for i in range(1, 5)]
        for i in range(4):
            world.files[chain[i]] = {"status": 302, "body": b"",
                                     "headers": {"Location": chain[i + 1]}}
        world.files[chain[4]] = {"status": 200, "body": b"ok", "headers": {}}
        module = self.build(fakes.FakeTransport(world.handler))
        alerts, _ = module.check(self.cfg(max_redirects=2), {})
        self.assertEqual(len(alerts), 1)
        self.assertIn("too many redirects", alerts[0].text)


class WebQaPageSizeCapTests(WebQaBase):
    """max_html_bytes 초과 페이지가 _BoundedUrllibTransport 실제 경로에서 page_too_large 로 잡히는지."""

    def _real_bounded_module(self, max_html_bytes, status, headers, stream):
        bounded = wq._BoundedUrllibTransport(max_html_bytes + 1)
        opener = _FakeOpener(status, headers, stream)
        bounded._opener = opener
        module = WebQaModule({}, transport=None, now_fn=lambda: self.clock["t"],
                             log=self.logs.append, resolver=fakes.public_resolver)
        module._bounded_transport_for = lambda default_max_body_bytes=None: bounded
        return module, opener, stream

    def test_content_length_over_max_html_bytes_reports_page_too_large(self):
        stream = _FakeStream(3_000_000)
        module, opener, stream = self._real_bounded_module(
            1024, 200, {"Content-Length": "3000000", "Content-Type": "text/html"}, stream)
        alerts, state = module.check(self.cfg(max_html_bytes=1024), {})
        self.assertEqual(len(alerts), 1)
        self.assertIn("HTML 크기 상한 초과", alerts[0].text)
        self.assertEqual(state["targets"]["sv"]["last_issue_count"], 1)
        self.assertEqual(opener.calls, 1)
        self.assertEqual(stream.pos, 0)  # 헤더로 초과 판정 → 본문 0B

    def test_stream_over_max_html_bytes_reports_page_too_large(self):
        stream = _FakeStream(3_000_000)
        module, opener, stream = self._real_bounded_module(
            1024, 200, {"Content-Type": "text/html"}, stream)
        alerts, state = module.check(self.cfg(max_html_bytes=1024), {})
        self.assertEqual(len(alerts), 1)
        self.assertIn("HTML 크기 상한 초과", alerts[0].text)
        self.assertEqual(state["targets"]["sv"]["last_issue_count"], 1)
        self.assertEqual(stream.pos, 1025)  # max_html_bytes+1 에서 수신 중단

    def test_error_status_with_truncated_body_reports_http_error_not_page_too_large(self):
        world = make_world()
        world.files[PAGE_URL] = lambda m, u, h: wq._BoundedHttpResponse(
            404, {"Content-Type": "text/html"}, b"", bytes_received=0, body_truncated=True)
        module = self.build(fakes.FakeTransport(world.handler))
        alerts, _ = module.check(self.cfg(max_html_bytes=1024), {})
        self.assertEqual(len(alerts), 1)
        self.assertIn("HTTP 404", alerts[0].text)
        self.assertNotIn("HTML 크기 상한 초과", alerts[0].text)


class WebQaRegexSafetyTests(WebQaBase):
    def _cfg_pattern(self, pattern):
        return self.cfg(targets=[{"name": "sv", "url": PAGE_URL, "forbidden_patterns": [pattern]}])

    def test_nested_quantifier_patterns_rejected(self):
        for pattern in ["(a+)+", "(a*)*", "(\\d+)*", "(?:a+){2,}", "([a-z]+)+", "(a+b?)+c"]:
            with self.subTest(pattern=pattern):
                with self.assertRaises(ModuleConfigError):
                    self.module.check(self._cfg_pattern(pattern), {})
        self.assertEqual(self.world.requests, [])

    def test_backreference_patterns_rejected(self):
        for pattern in ["(a)\\1", "(?P<x>a)(?P=x)", "\\1"]:
            with self.subTest(pattern=pattern):
                with self.assertRaises(ModuleConfigError):
                    self.module.check(self._cfg_pattern(pattern), {})
        self.assertEqual(self.world.requests, [])

    def test_excessive_repetition_and_alternation_rejected(self):
        for pattern in ["a{1,5000}b", "a{500}b", "((((((a))))))", "a|b|c|d|e|f|g|h|i|j", "(a|b)+", "a+*b"]:
            with self.subTest(pattern=pattern):
                with self.assertRaises(ModuleConfigError):
                    self.module.check(self._cfg_pattern(pattern), {})

    def test_safe_patterns_still_allowed_and_matching(self):
        for pattern in ["\\$\\s*\\d", "\\bUSD\\b", "\\d{2,3}", "(?:KRW|JPY)", "[\\$￥]\\d"]:
            with self.subTest(pattern=pattern):
                cfg = wq.load_module_config(self._cfg_pattern(pattern))
                self.assertEqual(cfg["targets"][0]["forbidden_patterns"], [pattern])
        world = make_world(page_html("<p>가격 $  45 · 12 USD</p>"))
        module = self.build(fakes.FakeTransport(world.handler))
        alerts, _ = module.check(self._cfg_pattern("\\$\\s*\\d"), {})
        self.assertEqual(len(alerts), 1)
        self.assertIn("$ 45", alerts[0].text)

    def test_adjacent_or_many_unbounded_quantifier_patterns_rejected(self):
        for pattern in [".*.*.*.*.*x", "\\w+\\w+\\w+\\w+\\w+x",
                        "[a-z]+[a-z]+[a-z]+[a-z]+x", ".*a.*a.*a.*a.*a.*x"]:
            with self.subTest(pattern=pattern):
                with self.assertRaises(ModuleConfigError):
                    self.module.check(self._cfg_pattern(pattern), {})
        self.assertEqual(self.world.requests, [])

    def test_two_unbounded_quantifiers_and_normal_patterns_allowed(self):
        for pattern in ["\\$\\s*\\d", "\\d+\\.\\d+", "\\bUSD\\b", "\\d+\\s*원"]:
            with self.subTest(pattern=pattern):
                cfg = wq.load_module_config(self._cfg_pattern(pattern))
                self.assertEqual(cfg["targets"][0]["forbidden_patterns"], [pattern])
        world = make_world(page_html("<p>굴절률 1.74 · 가격 $ 45</p>"))
        module = self.build(fakes.FakeTransport(world.handler))
        alerts, _ = module.check(self._cfg_pattern("\\d+\\.\\d+"), {})
        self.assertEqual(len(alerts), 1)
        self.assertIn("1.74", alerts[0].text)

    def test_group_and_lookaround_wrapped_unbounded_patterns_rejected(self):
        for pattern in ["(?:.*)(?:.*)x", "(.*)(.*)x", "(?:a+)(?:a+)x", ".*(?=.*)x",
                        ".*(?!.*)x", ".*(?<=.*)x", ".*(?<!.*)x", "(?:ab)+(?:ab)+x"]:
            with self.subTest(pattern=pattern):
                with self.assertRaises(ModuleConfigError):
                    self.module.check(self._cfg_pattern(pattern), {})
        self.assertEqual(self.world.requests, [])

    def test_variable_finite_repeat_quantifier_patterns_rejected(self):
        for pattern in ["a{0,100}a{0,100}a{0,100}a{0,100}x", "a{1,2}a{2,3}x", "\\d{1,5}\\d{1,5}x"]:
            with self.subTest(pattern=pattern):
                with self.assertRaises(ModuleConfigError):
                    self.module.check(self._cfg_pattern(pattern), {})
        self.assertEqual(self.world.requests, [])

    def test_group_and_finite_repeat_safe_patterns_still_allowed(self):
        for pattern in ["\\d{2,3}", "(?:\\d+\\.\\d+)|(?:\\d+\\.\\d+)",
                        "a{2}b", "\\d{4}년\\s*\\d{1,2}월"]:
            with self.subTest(pattern=pattern):
                cfg = wq.load_module_config(self._cfg_pattern(pattern))
                self.assertEqual(cfg["targets"][0]["forbidden_patterns"], [pattern])

    def test_alternation_branch_unbounded_inside_group_patterns_rejected(self):
        # `|` 뒤 분기에서 unbounded 를 0 으로 덮어쓰던 우회(branch_max 미보존) 회귀 테스트
        for pattern in ["(?:.*|a).*x", "(?:.*|a)(?:.*|b)x", "(?:.*|a)(?:.*|b)(?:.*|c)x",
                        "(?:a|.*).*x"]:
            with self.subTest(pattern=pattern):
                with self.assertRaises(ModuleConfigError):
                    self.module.check(self._cfg_pattern(pattern), {})
        self.assertEqual(self.world.requests, [])

    def test_root_level_alternation_and_safe_patterns_still_allowed(self):
        # 루트 frame 에는 `)` 가 없어 branch_max 가 관여하지 않으므로 안전한 분기는 그대로 허용된다.
        for pattern in ["a.*|b.*|c.*", "\\$\\s*\\d", "\\d+\\.\\d+", "\\bUSD\\b", "\\d+\\s*원",
                        "\\d{2,3}", "(?:\\d+\\.\\d+)|(?:\\d+\\.\\d+)", "(?:KRW|JPY)"]:
            with self.subTest(pattern=pattern):
                cfg = wq.load_module_config(self._cfg_pattern(pattern))
                self.assertEqual(cfg["targets"][0]["forbidden_patterns"], [pattern])

    def test_optional_min_zero_quantifier_bypass_patterns_rejected(self):
        # min=0 선택 quantifier(`?`·`{0,1}`)가 직전 변폭 상태를 지우던 우회 회귀 테스트
        for pattern in ["(?:.*|a)a?.*x", ".*a?.*x", "\\w+a?.*x",
                        ".*a{0,1}.*x", "(?:.*|a)a{0,1}.*x", ".*a??.*x"]:
            with self.subTest(pattern=pattern):
                with self.assertRaises(ModuleConfigError):
                    self.module.check(self._cfg_pattern(pattern), {})
        self.assertEqual(self.world.requests, [])

    def test_optional_quantifier_alone_and_safe_patterns_still_allowed(self):
        # 직전 변폭 없이 단독으로 쓰인 `a?` 와 기존 허용 패턴은 그대로 통과한다.
        for pattern in ["a?.*x", "(?:a)?.*x", "a?b+c", "\\$\\s*\\d", "\\d+\\.\\d+",
                        "\\bUSD\\b", "\\d+\\s*원", "\\d{2,3}",
                        "(?:\\d+\\.\\d+)|(?:\\d+\\.\\d+)", "(?:KRW|JPY)", "a.*|b.*|c.*"]:
            with self.subTest(pattern=pattern):
                cfg = wq.load_module_config(self._cfg_pattern(pattern))
                self.assertEqual(cfg["targets"][0]["forbidden_patterns"], [pattern])

    def test_500kb_visible_text_processed_quickly(self):
        html = page_html("<p>" + ("a" * 480_000) + " $ 100" + ("b" * 10_000) + "</p>")
        world = make_world(html)
        module = self.build(fakes.FakeTransport(world.handler))
        started = time.perf_counter()
        alerts, _ = module.check(self._cfg_pattern("\\$\\s*\\d"), {})
        elapsed = time.perf_counter() - started
        self.assertEqual(len(alerts), 1)
        self.assertLess(elapsed, 3.0)


class WebQaUrlRedactionTests(WebQaBase):
    def test_sanitize_url_for_alert_masks_sensitive_query_and_fragment(self):
        cases = {
            "https://example.com/a.png?token=abc123": "https://example.com/a.png?token=[REDACTED]***",
            "https://example.com/a.png?api_key=abc": "https://example.com/a.png?api_key=[REDACTED]***",
            "https://example.com/a.png?signature=abc": "https://example.com/a.png?signature=[REDACTED]***",
            "https://example.com/a.png?SIG=abc&page=2": "https://example.com/a.png?SIG=[REDACTED]***&page=2",
            "https://example.com/a.png?page=2&lang=ko": "https://example.com/a.png?page=2&lang=ko",
            "https://example.com/a.png?token=abc#frag=SECRET": "https://example.com/a.png?token=[REDACTED]***",
            "https://example.com/a.png#section": "https://example.com/a.png",
        }
        for url, expected in cases.items():
            with self.subTest(url=url):
                self.assertEqual(wq.sanitize_url_for_alert(url), expected)

    def test_alert_masks_secret_query_but_request_keeps_original_url(self):
        secret_url = PAGE_URL + "?token=abc123&api_key=xyz&page=2"
        world = make_world()
        world.add(secret_url, "down", status=503)
        module = self.build(fakes.FakeTransport(world.handler))
        for mode in ("default", "compact"):
            with self.subTest(mode=mode):
                alerts, _ = module.check(self.cfg(format_mode=mode, targets=[
                    {"name": "sv", "url": secret_url}]), {})
                self.assertEqual(len(alerts), 1)
                text = alerts[0].text
                self.assertIn("token=[REDACTED]", text)
                self.assertIn("api_key=[REDACTED]", text)
                self.assertIn("page=2", text)
                self.assertNotIn("abc123", text)
                self.assertNotIn("xyz", text)
        self.assertIn(secret_url, world.urls())  # 실제 요청은 원본 URL

    def test_broken_link_url_in_issue_label_is_sanitized(self):
        bad = "https://narcion-spec.github.io/option-pro/lost/?signature=SECRETSIG&x=1#frag"
        world = make_world(page_html("<a href=\"../lost/?signature=SECRETSIG&x=1#frag\">gone</a>"))
        world.add("https://narcion-spec.github.io/option-pro/lost/?signature=SECRETSIG&x=1", "no", status=404)
        module = self.build(fakes.FakeTransport(world.handler))
        alerts, _ = module.check(self.cfg(), {})
        self.assertEqual(len(alerts), 1)
        self.assertIn("signature=[REDACTED]", alerts[0].text)
        self.assertNotIn("SECRETSIG", alerts[0].text)
        self.assertIn(bad.split("#")[0], world.urls())


class WebQaReissueCycleTests(WebQaBase):
    MISSING = "https://narcion-spec.github.io/option-pro/missing/"

    def _broken_world(self):
        world = make_world(page_html("<a href=\"../missing/\">없음</a>"))
        world.add(self.MISSING, "nope", status=404)
        return world

    def test_issue_recovered_reissue_same_bucket_gets_new_cycle_key(self):
        world = self._broken_world()
        module = self.build(fakes.FakeTransport(world.handler))
        a1, s1 = module.check(self.cfg(), {})
        self.assertEqual(len(a1), 1)
        module.on_alerts_sent(s1, a1)
        self.clock["t"] += 60
        world.files[PAGE_URL]["body"] = healthy_html()
        rec, s2 = module.check(self.cfg(), s1)
        self.assertEqual(len(rec), 1)
        module.on_alerts_sent(s2, rec)
        self.clock["t"] += 60  # 같은 bucket
        world.files[PAGE_URL]["body"] = page_html("<a href=\"../missing/\">없음</a>")
        a2, s3 = module.check(self.cfg(), s2)
        self.assertEqual(len(a2), 1)
        self.assertNotEqual(a2[0].key, a1[0].key)
        self.assertNotEqual(a2[0].key, rec[0].key)
        self.assertTrue(a2[0].key.endswith(":c1"))
        module.on_alerts_sent(s3, a2)
        again, _ = module.check(self.cfg(), s3)
        self.assertEqual(again, [])  # 지속 → 중복 없음

    def test_partial_state_loss_reissue_key_is_deterministic(self):
        world = self._broken_world()
        module = self.build(fakes.FakeTransport(world.handler))
        a1, s1 = module.check(self.cfg(), {})
        module.on_alerts_sent(s1, a1)
        world.files[PAGE_URL]["body"] = healthy_html()
        rec, s2 = module.check(self.cfg(), s1)
        module.on_alerts_sent(s2, rec)
        world.files[PAGE_URL]["body"] = page_html("<a href=\"../missing/\">없음</a>")
        a2, s3 = module.check(self.cfg(), s2)
        self.assertEqual(len(a2), 1)
        # 일부 상태 유실: issue_sig/issue_since/issue_cycle 만 사라지고 recovered_anchor 는 남음
        partial = json.loads(json.dumps(s2))
        ts = partial["targets"]["sv"]
        for key in ("issue_sig", "issue_since", "issue_cycle"):
            ts.pop(key, None)
        a3, _ = module.check(self.cfg(), partial)
        self.assertEqual(len(a3), 1)
        self.assertEqual(a3[0].key, a2[0].key)
        # 완전 유실 → 같은 bucket 의 기존 base 키로 돌아가 worker dedupe 가 막는다
        a4, _ = module.check(self.cfg(), {})
        self.assertEqual(len(a4), 1)
        self.assertEqual(a4[0].key, a1[0].key)

    def test_worker_alert_not_suppressed_after_recovery_and_reissue(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        clock = {"t": NOW}
        world = self._broken_world()
        transport = fakes.FakeTransport(world.handler)
        cfg = {
            "poll_slice_seconds": 1,
            "modules": {"github_watcher": {"enabled": False}, "ddalkak_watcher": {"enabled": False},
                        "notion_watcher": {"enabled": False}, "site_health": {"enabled": False},
                        "web_qa": {"enabled": True, "interval_seconds": 10, "format_mode": "compact",
                                  "targets": [{"name": "sv", "url": PAGE_URL}],
                                  "allow_hosts": list(ALLOW)}},
            "commands": {"enabled": False}, "telegram_commands": {"enabled": False},
            "auto_update": {"enabled": False}, "handoff": {"enabled": False},
        }
        worker = Worker(cfg, {}, base, transport=transport, now_fn=lambda: clock["t"],
                        sleep_fn=lambda s: None, resolver=fakes.public_resolver, log=lambda m: None)
        r1 = worker.run_once(poll_telegram=False)["modules"]["web_qa"]
        self.assertEqual(r1["alerts"], 1)
        clock["t"] += 60
        world.files[PAGE_URL]["body"] = healthy_html()
        r2 = worker.run_once(poll_telegram=False)["modules"]["web_qa"]
        self.assertEqual(r2["alerts"], 1)
        clock["t"] += 60  # 같은 bucket 재발
        world.files[PAGE_URL]["body"] = page_html("<a href=\"../missing/\">없음</a>")
        r3 = worker.run_once(poll_telegram=False)["modules"]["web_qa"]
        self.assertEqual(r3["alerts"], 1)
        self.assertEqual(r3["delivered"], 1)
        self.assertEqual(r3["dedupe_skipped"], 0)
        self.assertEqual(len([e for e in worker.emitted if "QA ISSUE" in e]), 2)
        self.assertEqual(len([e for e in worker.emitted if "QA OK" in e]), 1)
        self.assertEqual(len(worker.state["dedupe"]["keys"]), 3)


class WebQaParserPolicyTests(WebQaBase):
    def test_special_tags_are_not_visible_text_or_refs(self):
        html = (
            "<html><head><title>$11 title</title></head><body>"
            "<template><p>$22 templated</p><a href=\"../missing/\">x</a></template>"
            "<noscript><p>$33 noscript</p><img src=\"assets/gone.png\"></noscript>"
            "<textarea>$44 textarea</textarea>"
            "<p>가격 150,000원</p></body></html>"
        )
        world = make_world(html)
        world.add("https://narcion-spec.github.io/option-pro/missing/", "no", status=404)
        world.add("https://narcion-spec.github.io/option-pro/single-vision/assets/gone.png", "no", status=404)
        module = self.build(fakes.FakeTransport(world.handler))
        alerts, state = module.check(self.cfg(targets=[
            {"name": "sv", "url": PAGE_URL, "forbidden_patterns": ["\\$\\s*\\d"]}]), {})
        self.assertEqual(alerts, [])
        self.assertEqual(state["targets"]["sv"]["last_issue_count"], 0)
        self.assertFalse(any("missing" in u or "gone.png" in u for u in world.urls()))

    def test_visible_body_text_still_flagged_and_attribute_ignored(self):
        html = page_html("<p title=\"$60\">지금 $55 특가</p>")
        world = make_world(html)
        module = self.build(fakes.FakeTransport(world.handler))
        alerts, _ = module.check(self.cfg(targets=[
            {"name": "sv", "url": PAGE_URL, "forbidden_patterns": ["\\$\\s*\\d"]}]), {})
        self.assertEqual(len(alerts), 1)
        self.assertIn("$55", alerts[0].text)
        self.assertNotIn("$60", alerts[0].text)

    def test_source_srcset_is_parsed(self):
        a = "https://narcion-spec.github.io/option-pro/single-vision/assets/a.webp"
        b = "https://narcion-spec.github.io/option-pro/single-vision/assets/b.webp"
        html = page_html(
            "<picture><source srcset=\"assets/a.webp 1x, assets/b.webp 2x\">"
            "<img src=\"assets/a.webp\"></picture>")
        world = make_world(html)
        world.add(a, b"a", headers={"Content-Length": "10"})
        world.add(b, b"b", headers={"Content-Length": "20"})
        module = self.build(fakes.FakeTransport(world.handler))
        alerts, state = module.check(self.cfg(), {})
        self.assertEqual(alerts, [])
        self.assertIn(a, world.urls())
        self.assertIn(b, world.urls())
        self.assertEqual(state["targets"]["sv"]["assets_checked"], 2)

    def test_external_link_outside_allow_hosts_never_requested(self):
        html = page_html("<a href=\"https://evil.example.com/x\">x</a>"
                         "<a href=\"https://narcion-spec.github.io/option-pro/contact/\">c</a>")
        world = make_world(html)
        module = self.build(fakes.FakeTransport(world.handler))
        module.check(self.cfg(), {})
        self.assertFalse(any("evil.example.com" in u for u in world.urls()))


if __name__ == "__main__":
    unittest.main()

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


if __name__ == "__main__":
    unittest.main()

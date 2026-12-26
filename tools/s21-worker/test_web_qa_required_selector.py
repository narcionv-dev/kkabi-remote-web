"""Web QA v2 필수 요소 테스트 — target 별 required_text · required_selectors · forbidden_script_patterns."""

from __future__ import annotations

import unittest

import fakes
from modules.base import ModuleConfigError
from modules.web_qa import WebQaModule, parse_selector

PAGE_URL = "https://narcion-spec.github.io/option-pro/single-vision/"
ALLOW = ["narcion-spec.github.io", "narcionv-dev.github.io"]

HTML = (
    "<!doctype html><html><head><title>일반 단초점 렌즈</title></head><body>"
    "<div id=\"price\" class=\"card\">가격 150,000원</div>"
    "<img src=\"/assets/qr.png\" data-testid=\"qr\" alt=\"QR\">"
    "<a href=\"/option-pro/contact/\">상담</a>"
    "<script>const price=1000; console.error('boom');</script>"
    "</body></html>"
)


class PageWorld:
    def __init__(self, html=HTML, headers=None, status=200):
        self.html = html
        self.headers = headers or {"Content-Type": "text/html"}
        self.status = status

    def handler(self, method, url, headers, body, timeout):
        if url == PAGE_URL:
            resp_body = b"" if method == "HEAD" else self.html.encode("utf-8")
            return fakes.HttpResponse(self.status, self.headers, resp_body)
        return fakes.HttpResponse(200, {"Content-Length": "4"}, b"PNG" if method != "HEAD" else b"")


class WebQaRequiredTests(unittest.TestCase):
    def build(self, world=None):
        world = world or PageWorld()
        return WebQaModule({}, transport=fakes.FakeTransport(world.handler),
                           now_fn=lambda: 1_800_000_000.0, log=lambda m: None,
                           resolver=fakes.public_resolver)

    def cfg(self, **target_extra):
        target = {"name": "sv", "url": PAGE_URL}
        target.update(target_extra)
        return {"enabled": True, "targets": [target], "allow_hosts": list(ALLOW),
                "check_assets": False, "check_html": True}

    def test_required_text_present_passes_and_missing_alerts(self):
        module = self.build()
        alerts, state = module.check(self.cfg(required_text=["150,000원", "상담"]), {})
        self.assertEqual(alerts, [])
        self.assertEqual(state["targets"]["sv"]["last_issue_count"], 0)
        alerts2, state2 = module.check(self.cfg(required_text=["150,000원", "없는 문구"]), {})
        self.assertEqual(len(alerts2), 1)
        self.assertIn("필수 문구 누락", alerts2[0].text)
        self.assertIn("없는 문구", alerts2[0].text)
        self.assertEqual(state2["targets"]["sv"]["last_issue_count"], 1)

    def test_required_text_whitespace_normalized(self):
        module = self.build()
        alerts, _ = module.check(self.cfg(required_text=["가격   150,000원"]), {})
        self.assertEqual(alerts, [])

    def test_required_selector_present_passes(self):
        module = self.build()
        selectors = ["#price", ".card", "div.card", "div#price.card",
                     "img[data-testid]", "img[data-testid=qr]", "img[alt=QR]", "a[href]", "title"]
        alerts, state = module.check(self.cfg(required_selectors=selectors), {})
        self.assertEqual(alerts, [], alerts and alerts[0].text)
        self.assertEqual(state["targets"]["sv"]["last_issue_count"], 0)

    def test_required_selector_missing_alerts(self):
        module = self.build()
        alerts, state = module.check(
            self.cfg(required_selectors=["#missing", "button.cta", "img[data-testid=wrong]"]), {})
        self.assertEqual(len(alerts), 1)
        text = alerts[0].text
        self.assertIn("필수 요소 누락: #missing", text)
        self.assertIn("필수 요소 누락: button.cta", text)
        self.assertIn("필수 요소 누락: img[data-testid=wrong]", text)
        self.assertEqual(state["targets"]["sv"]["last_issue_count"], 3)

    def test_forbidden_script_pattern_flags_inline_script(self):
        module = self.build()
        cfg = self.cfg(forbidden_script_patterns=[r"console\.error\("])
        alerts, state = module.check(cfg, {})
        self.assertEqual(len(alerts), 1)
        self.assertIn("스크립트 금지 패턴", alerts[0].text)
        self.assertEqual(state["targets"]["sv"]["last_issue_count"], 1)
        # 패턴이 없으면 통과
        alerts2, _ = module.check(self.cfg(forbidden_script_patterns=[r"alert\("]), {})
        self.assertEqual(alerts2, [])

    def test_invalid_target_configs_rejected(self):
        module = self.build()
        bad_targets = [
            {"required_text": "150,000원"},
            {"required_text": [""]},
            {"required_text": [1]},
            {"required_text": ["x" * 201]},
            {"required_text": ["x"] * 51},
            {"required_selectors": "#price"},
            {"required_selectors": ["div > span"]},
            {"required_selectors": [""]},
            {"required_selectors": ["x" * 101]},
            {"forbidden_script_patterns": "(a+)+"},
            {"require_title": "yes"},
        ]
        for extra in bad_targets:
            with self.subTest(extra=extra), self.assertRaises(ModuleConfigError):
                module.check(self.cfg(**extra), {})

    def test_parse_selector_syntax(self):
        self.assertEqual(parse_selector("#price")["id"], "price")
        self.assertIsNone(parse_selector(""))
        self.assertIsNone(parse_selector("div span"))
        self.assertIsNone(parse_selector(">"))
        parsed = parse_selector("img[data-testid=qr]")
        self.assertEqual((parsed["tag"], parsed["attr"], parsed["val"]), ("img", "data-testid", "qr"))


if __name__ == "__main__":
    unittest.main()

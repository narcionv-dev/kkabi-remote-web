"""modules/geo_audit.py 테스트 — robots/meta/schema/llms/구조/링크 감사 · 해시 알림 · SSRF · 설정."""

from __future__ import annotations

import json
import unittest
from pathlib import Path

import fakes
from modules.base import ModuleConfigError
from modules.geo_audit import (
    DEFAULT_AI_CRAWLERS, GeoAuditModule, analyze_robots, analyze_schema, audit_html,
    audit_url, build_llms_txt_draft, load_module_config, parse_robots_rules,
)

WORKER_DIR = Path(__file__).resolve().parent

ROBOTS_PUBLIC = "User-agent: *\nAllow: /\n\nUser-agent: GPTBot\nAllow: /\n"
ROBOTS_BLOCK_ALL = "User-agent: *\nDisallow: /\n"
ROBOTS_BLOCK_AI = "\n\n".join(
    f"User-agent: {bot}\nDisallow: /" for bot in DEFAULT_AI_CRAWLERS
)
LONG_PARAGRAPH = ("word " * 150).strip()
GOOD_DESCRIPTION = "아이들이 읽기 쉬운 오늘의 뉴스와 게임 소식을 매일 정리해 전하는 어린이 뉴스 사이트입니다."


def good_html(*, extra_head: str = "", body: str = "") -> str:
    body_html = body or (
        "<h1>주니어 오늘 신문</h1>"
        "<h2>오늘의 뉴스</h2>"
        f"<p>{LONG_PARAGRAPH}</p>"
        "<h3>세부 소식</h3>"
        "<p>짧은 문단입니다.</p>"
        '<img src="/images/a.png" alt="그림">'
        '<a href="/about/">소개</a>'
    )
    return (
        "<!doctype html><html lang=\"ko\"><head>"
        "<title>주니어 오늘 신문 — 아이들을 위한 뉴스</title>"
        f'<meta name="description" content="{GOOD_DESCRIPTION}">'
        '<link rel="canonical" href="https://example.com/">'
        '<meta name="robots" content="index,follow">'
        '<meta property="og:title" content="주니어 오늘 신문">'
        '<meta property="og:description" content="아이들을 위한 오늘의 뉴스">'
        '<meta property="og:image" content="https://example.com/og.png">'
        '<link rel="stylesheet" href="/assets/site.css">'
        '<script type="application/ld+json">'
        '{"@context":"https://schema.org","@type":"WebSite","name":"주니어 오늘 신문"}'
        "</script>"
        f"{extra_head}"
        f"</head><body>{body_html}</body></html>"
    )


class RobotsTests(unittest.TestCase):
    def test_parse_rules_groups_and_comments(self):
        groups = parse_robots_rules(
            "# comment\nUser-agent: GPTBot\nUser-agent: ClaudeBot\nDisallow: /private\n"
            "Allow: /\n\nUser-agent: *\nDisallow: /\nSitemap: https://x/s.xml\n"
        )
        self.assertIn(("disallow", "/private"), groups["gptbot"])
        self.assertIn(("allow", "/"), groups["claudebot"])
        self.assertEqual(groups["*"], [("disallow", "/")])

    def test_public_mode_allows_and_blocks(self):
        clean = analyze_robots(ROBOTS_PUBLIC, mode="public")
        self.assertTrue(clean["present"])
        self.assertEqual(clean["blocked"], [])
        self.assertEqual(clean["issues"], [])
        self.assertEqual(clean["crawlers"]["GPTBot"]["source"], "specific")
        self.assertEqual(clean["crawlers"]["CCBot"]["source"], "wildcard")
        self.assertEqual(clean["crawlers"]["CCBot"]["status"], "allowed")

        wildcard = analyze_robots(ROBOTS_BLOCK_ALL, mode="public")
        ids = [issue["id"] for issue in wildcard["issues"]]
        self.assertIn("robots_wildcard_block", ids)
        self.assertEqual(wildcard["issues"][0]["severity"], "critical")
        self.assertEqual(set(wildcard["blocked"]), set(DEFAULT_AI_CRAWLERS))

        specific = analyze_robots(
            "User-agent: GPTBot\nDisallow: /\nUser-agent: *\nAllow: /\n", mode="public"
        )
        self.assertEqual(specific["blocked"], ["GPTBot"])
        self.assertEqual([i["id"] for i in specific["issues"]], ["robots_blocked_gptbot"])
        self.assertEqual(specific["issues"][0]["severity"], "warning")
        self.assertIn("GPTBot", specific["issues"][0]["action"])

        missing = analyze_robots("", mode="public")
        self.assertFalse(missing["present"])
        self.assertEqual([i["id"] for i in missing["issues"]], ["robots_missing"])

    def test_allow_overrides_disallow_same_length(self):
        result = analyze_robots(
            "User-agent: GPTBot\nDisallow: /\nAllow: /\n", mode="public", crawlers=["GPTBot"]
        )
        self.assertEqual(result["crawlers"]["GPTBot"]["status"], "allowed")

    def test_blocked_mode(self):
        clean = analyze_robots(ROBOTS_BLOCK_AI, mode="blocked")
        self.assertEqual(clean["issues"], [])
        self.assertEqual(set(clean["blocked"]), set(DEFAULT_AI_CRAWLERS))

        open_all = analyze_robots("User-agent: *\nAllow: /\n", mode="blocked")
        self.assertEqual([i["id"] for i in open_all["issues"]], ["robots_no_ai_block"])

        partial = analyze_robots(
            "User-agent: GPTBot\nDisallow: /\nUser-agent: ClaudeBot\nDisallow: /admin\n",
            mode="blocked", crawlers=["GPTBot", "ClaudeBot"],
        )
        self.assertEqual([i["id"] for i in partial["issues"]], ["robots_open_claudebot"])

        missing = analyze_robots(None, mode="blocked")
        self.assertEqual([i["id"] for i in missing["issues"]], ["robots_missing_blocked"])


class AuditHtmlTests(unittest.TestCase):
    def test_clean_page_scores_100_without_raw_html(self):
        result = audit_html(
            good_html(), url="https://example.com/", robots_txt=ROBOTS_PUBLIC,
            llms_txt="# 주니어 오늘 신문\n> 요약\n",
        )
        self.assertEqual(result["score"], 100)
        self.assertEqual(result["critical"], [])
        self.assertEqual(result["warnings"], [])
        self.assertEqual(result["actions"], [])
        self.assertIsNone(result["llms_txt_draft"])
        evidence = result["evidence"]
        self.assertEqual(evidence["meta_seo"]["title"]["length"],
                         len("주니어 오늘 신문 — 아이들을 위한 뉴스"))
        self.assertEqual(evidence["schema"]["types"], ["WebSite"])
        self.assertEqual(evidence["schema"]["valid"], 1)
        self.assertTrue(evidence["llms_txt"]["present"])
        structure = evidence["content_structure"]
        self.assertEqual(structure["h1_count"], 1)
        self.assertEqual(structure["images"], 1)
        self.assertEqual(structure["images_missing_alt"], 0)
        self.assertGreaterEqual(structure["paragraph_words"]["in_quote_range"], 1)
        self.assertEqual(structure["paragraph_words"]["max"], 150)
        self.assertEqual(evidence["links"]["base_url"], "https://example.com/")
        self.assertEqual(evidence["links"]["relative_links"], [])
        dumped = json.dumps(result, ensure_ascii=False)
        self.assertNotIn("<html", dumped)
        self.assertNotIn("<h1", dumped)
        self.assertNotIn("<script", dumped)

    def test_missing_meta_and_structure_issues(self):
        html = (
            "<html><head></head><body>"
            "<h1>첫 제목</h1><h1>둘째 제목</h1><h3>건너뛴 소제목</h3>"
            "<p>본문 문단 하나.</p><img src='/a.png'>"
            '<a href="./manifest.webmanifest">앱</a>'
            '<a href="./icons/icon-192.png">아이콘</a>'
            "</body></html>"
        )
        result = audit_html(html, url="https://example.com/sub/page", robots_txt=ROBOTS_PUBLIC)
        critical_ids = [c.split(":", 1)[0] for c in result["critical"]]
        warning_ids = [w.split(":", 1)[0] for w in result["warnings"]]
        self.assertIn("meta_title_missing", critical_ids)
        self.assertIn("content_multiple_h1", warning_ids)
        self.assertIn("content_heading_order", warning_ids)
        self.assertIn("images_missing_alt", warning_ids)
        self.assertIn("meta_description_missing", warning_ids)
        self.assertIn("meta_canonical_missing", warning_ids)
        self.assertIn("meta_og_missing", warning_ids)
        self.assertIn("schema_missing", warning_ids)
        self.assertIn("llms_txt_missing", warning_ids)
        self.assertIn("links_broken_relative", warning_ids)
        self.assertLess(result["score"], 100)
        self.assertTrue(result["actions"])
        self.assertIn("./manifest.webmanifest",
                      result["evidence"]["links"]["broken_relative_patterns"])
        self.assertIn("./icons/icon-192.png",
                      result["evidence"]["links"]["relative_links"])
        self.assertIn("llms_txt_missing:",
                      [w for w in result["warnings"] if w.startswith("llms_txt_missing:")][0])
        draft = result["llms_txt_draft"]
        self.assertTrue(draft.startswith("# "))
        self.assertIn("https://example.com/sub/page", draft)

    def test_title_description_length_and_noindex(self):
        title = "짧음"
        description = "짧은 설명"
        html = (
            f"<html><head><title>{title}</title>"
            f'<meta name="description" content="{description}">'
            '<link rel="canonical" href="/relative">'
            '<meta name="robots" content="noindex,nofollow">'
            f'<script type="application/ld+json">'
            f"{json.dumps({'@context': 'https://schema.org', '@type': 'WebSite'})}</script>"
            "</head><body><h1>제목</h1><h2>섹션</h2><p>본문입니다.</p></body></html>"
        )
        result = audit_html(html, url="https://example.com/", robots_txt=ROBOTS_PUBLIC,
                            llms_txt="# ok")
        warning_ids = [w.split(":", 1)[0] for w in result["warnings"]]
        self.assertIn("meta_title_short", warning_ids)
        self.assertIn("meta_description_length", warning_ids)
        self.assertIn("meta_canonical_relative", warning_ids)
        self.assertIn("meta_robots_noindex", warning_ids)
        # blocked 모드에서는 noindex 가 문제로 잡히지 않는다.
        blocked = audit_html(html, url="https://example.com/", robots_txt=ROBOTS_BLOCK_AI,
                             llms_txt="# ok", mode="blocked")
        self.assertNotIn("meta_robots_noindex",
                         [w.split(":", 1)[0] for w in blocked["warnings"]])

        long_title = "가" * 80
        result_long = audit_html(
            f"<html><head><title>{long_title}</title>"
            f'<meta name="description" content="{GOOD_DESCRIPTION}">'
            '<link rel="canonical" href="https://example.com/"></head>'
            "<body><h1>제목</h1><h2>섹션</h2><p>본문입니다.</p></body></html>",
            url="https://example.com/", robots_txt=ROBOTS_PUBLIC, llms_txt="# ok",
        )
        self.assertIn("meta_title_long",
                      [w.split(":", 1)[0] for w in result_long["warnings"]])

    def test_schema_validation(self):
        invalid = audit_html(
            good_html(extra_head='<script type="application/ld+json">{not json</script>'),
            url="https://example.com/", robots_txt=ROBOTS_PUBLIC, llms_txt="# ok",
        )
        self.assertIn("schema_invalid_json:",
                      [c for c in invalid["critical"] if c.startswith("schema_invalid_json:")][0])
        self.assertEqual(invalid["evidence"]["schema"]["errors"][0]["block"], 1)
        self.assertEqual(invalid["evidence"]["schema"]["valid"], 1)

        missing_type = audit_html(
            good_html(extra_head='<script type="application/ld+json">{"@context":"https://schema.org"}</script>'),
            url="https://example.com/", robots_txt=ROBOTS_PUBLIC, llms_txt="# ok",
        )
        self.assertIn("schema_missing_type",
                      [w.split(":", 1)[0] for w in missing_type["warnings"]])

        graph = analyze_schema([
            json.dumps({"@context": "https://schema.org", "@graph": [
                {"@type": "Organization"}, {"@type": ["WebSite", "Thing"]},
            ]})
        ])
        self.assertEqual(graph["errors"], [])
        self.assertEqual(graph["types"], ["Organization", "WebSite", "Thing"])
        self.assertEqual(graph["missing_type_blocks"], 0)

    def test_heading_hierarchy_h2_missing_and_alt(self):
        html = (
            "<html><head><title>제목이 충분히 긴 페이지 제목입니다</title>"
            f'<meta name="description" content="{GOOD_DESCRIPTION}">'
            '<link rel="canonical" href="https://example.com/"></head><body>'
            "<h1>제목</h1><p>문단 하나.</p><img src='/a.png' alt=''><img src='/b.png' alt='b'>"
            "</body></html>"
        )
        result = audit_html(html, url="https://example.com/", robots_txt=ROBOTS_PUBLIC,
                            llms_txt="# ok")
        warning_ids = [w.split(":", 1)[0] for w in result["warnings"]]
        self.assertIn("content_h2_missing", warning_ids)
        self.assertIn("images_missing_alt", warning_ids)
        self.assertEqual(result["evidence"]["content_structure"]["images_missing_alt"], 1)
        self.assertEqual(result["evidence"]["content_structure"]["images"], 2)

    def test_no_h1_and_no_paragraphs(self):
        html = (
            "<html><head><title>제목이 충분히 긴 페이지 제목입니다</title>"
            f'<meta name="description" content="{GOOD_DESCRIPTION}">'
            '<link rel="canonical" href="https://example.com/"></head>'
            "<body><div>텍스트</div></body></html>"
        )
        result = audit_html(html, url="https://example.com/", robots_txt=ROBOTS_PUBLIC,
                            llms_txt="# ok")
        self.assertIn("content_h1_missing",
                      [c.split(":", 1)[0] for c in result["critical"]])
        self.assertIn("content_no_paragraphs",
                      [w.split(":", 1)[0] for w in result["warnings"]])

    def test_relative_links_and_base_url(self):
        html = good_html(extra_head='<base href="https://cdn.example.com/app/">').replace(
            '<a href="/about/">소개</a>', '<a href="pages/about.html">소개</a>'
        )
        result = audit_html(html, url="https://example.com/", robots_txt=ROBOTS_PUBLIC,
                            llms_txt="# ok")
        self.assertEqual(result["evidence"]["links"]["base_url"],
                         "https://cdn.example.com/app/")
        self.assertEqual(result["evidence"]["links"]["relative_links"], ["pages/about.html"])
        warning_ids = [w.split(":", 1)[0] for w in result["warnings"]]
        self.assertIn("links_relative", warning_ids)
        self.assertNotIn("links_broken_relative", warning_ids)

    def test_draft_builder(self):
        draft = build_llms_txt_draft(title="사이트", description="설명", url="https://example.com/")
        self.assertTrue(draft.startswith("# 사이트"))
        self.assertIn("> 설명", draft)
        self.assertIn("https://example.com/", draft)


class AuditUrlTests(unittest.TestCase):
    def setUp(self):
        self.url = "https://example.com/"
        self.pages = {
            self.url: good_html(),
            "https://example.com/robots.txt": ROBOTS_PUBLIC,
            "https://example.com/llms.txt": "# 사이트\n",
        }
        self.calls = []

        def handler(method, url, headers, body, timeout):
            self.calls.append((method, url))
            if url in self.pages:
                return fakes.json_response(self.pages[url], status=200)
            return fakes.json_response("not found", status=404)

        self.transport = fakes.FakeTransport(handler)

    def test_audit_url_fetches_page_robots_llms_with_ssrf_guard(self):
        result = audit_url(self.url, transport=self.transport,
                           allow_hosts=["example.com"], resolver=fakes.public_resolver)
        self.assertEqual(result["score"], 100)
        urls = [url for _method, url in self.calls]
        self.assertEqual(urls, [self.url, "https://example.com/robots.txt",
                                "https://example.com/llms.txt"])

    def test_audit_url_with_injected_fetcher(self):
        seen = []

        def fetcher(url, *, headers=None):
            seen.append(url)
            if url in self.pages:
                return fakes.json_response(self.pages[url], status=200)
            return fakes.json_response("", status=404)

        result = audit_url(self.url, fetcher=fetcher, allow_hosts=["example.com"],
                           resolver=fakes.public_resolver)
        self.assertEqual(result["score"], 100)
        self.assertEqual(len(seen), 3)

    def test_audit_url_llms_absent_gives_draft(self):
        self.pages.pop("https://example.com/llms.txt")
        result = audit_url(self.url, transport=self.transport,
                           allow_hosts=["example.com"], resolver=fakes.public_resolver)
        self.assertIn("llms_txt_missing", [w.split(":", 1)[0] for w in result["warnings"]])
        self.assertTrue(result["llms_txt_draft"].startswith("# "))

    def test_llms_and_robots_subfetch_error_is_recorded(self):
        def fetcher(url, *, headers=None):
            if url == self.url:
                return fakes.json_response(good_html(), status=200)
            raise TimeoutError("boom")

        result = audit_url(self.url, fetcher=fetcher, allow_hosts=["example.com"],
                           resolver=fakes.public_resolver)
        self.assertEqual(result["evidence"]["fetch_errors"],
                         {"robots": "TimeoutError", "llms_txt": "TimeoutError"})
        self.assertTrue(result["llms_txt_draft"])

    def test_audit_url_http_error_raises(self):
        self.pages.pop(self.url)
        with self.assertRaises(Exception) as ctx:
            audit_url(self.url, transport=self.transport,
                      allow_hosts=["example.com"], resolver=fakes.public_resolver)
        self.assertEqual(str(ctx.exception), "http_404")

    def test_audit_url_blocks_private_and_non_https(self):
        for bad_url in ("https://127.0.0.1/", "http://example.com/",
                        "https://example.com:8443/"):
            with self.subTest(url=bad_url):
                with self.assertRaises(Exception):
                    audit_url(bad_url, transport=fakes.FakeTransport(lambda *a: self.fail("no net")),
                              allow_hosts=["example.com", "127.0.0.1"],
                              resolver=fakes.public_resolver)
        with self.assertRaises(Exception):
            audit_url(self.url, transport=fakes.FakeTransport(lambda *a: self.fail("no net")),
                      allow_hosts=["example.com"], resolver=fakes.private_resolver)

    def test_host_not_in_allow_hosts_blocked(self):
        with self.assertRaises(Exception):
            audit_url(self.url, transport=fakes.FakeTransport(lambda *a: self.fail("no net")),
                      allow_hosts=["other.example.com"], resolver=fakes.public_resolver)


class GeoAuditModuleTests(unittest.TestCase):
    def setUp(self):
        self.now = 1_800_000_000.0
        self.url = "https://example.com/"
        self.pages = {
            self.url: good_html(),
            "https://example.com/robots.txt": ROBOTS_PUBLIC,
            "https://example.com/llms.txt": "# 사이트\n",
        }
        self.calls = []

        def handler(method, url, headers, body, timeout):
            self.calls.append(url)
            page = self.pages.get(url)
            if page is None:
                return fakes.json_response("not found", status=404)
            if isinstance(page, tuple):
                return fakes.json_response(page[1], status=page[0])
            return fakes.json_response(page, status=200)

        self.transport = fakes.FakeTransport(handler)
        self.logs = []
        self.module = GeoAuditModule({}, transport=self.transport, now_fn=lambda: self.now,
                                     log=self.logs.append, resolver=fakes.public_resolver)
        self.cfg = {"enabled": True, "targets": [{"name": "site", "url": self.url}],
                    "allow_hosts": ["example.com"]}

    def test_metadata(self):
        meta = self.module.metadata
        self.assertEqual(meta.name, "geo_audit")
        self.assertFalse(meta.enabled_by_default)
        self.assertEqual(meta.default_interval_seconds, 21600)

    def test_disabled_and_empty_config_no_network(self):
        alerts, state = self.module.check({}, {"keep": 1})
        self.assertEqual(alerts, [])
        self.assertEqual(state, {"keep": 1})
        alerts, state = self.module.check({"enabled": False, "targets": [{"name": "x", "url": 1}]}, {})
        self.assertEqual(alerts, [])
        self.assertEqual(self.transport.requests, [])
        alerts, state = self.module.check({"enabled": True, "targets": []}, {})
        self.assertEqual(alerts, [])
        self.assertEqual(self.transport.requests, [])

    def test_alerts_on_initial_then_only_when_hash_changes(self):
        alerts, state = self.module.check(self.cfg, {})
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0].module, "geo_audit")
        self.assertIn("[📊 GEO] site — 점수 100/100", alerts[0].text)
        self.assertEqual(alerts[0].text.count("\n"), 1)
        self.assertTrue(alerts[0].key.startswith("geo_audit:site:"))
        self.assertEqual(state["targets"]["site"]["score"], 100)
        first_hash = state["targets"]["site"]["last_hash"]

        alerts, state = self.module.check(self.cfg, state)
        self.assertEqual(alerts, [])
        self.assertEqual(state["targets"]["site"]["last_hash"], first_hash)

        # 페이지가 나빠지면 해시가 바뀌어 다시 알린다.
        self.pages[self.url] = "<html><head></head><body><p>본문만</p></body></html>"
        alerts, state = self.module.check(self.cfg, state)
        self.assertEqual(len(alerts), 1)
        self.assertIn("critical", alerts[0].text)
        self.assertNotEqual(state["targets"]["site"]["last_hash"], first_hash)
        self.assertLess(state["targets"]["site"]["score"], 100)

        alerts, state = self.module.check(self.cfg, state)
        self.assertEqual(alerts, [])

    def test_notify_on_initial_false_records_baseline_silently(self):
        cfg = dict(self.cfg, notify_on_initial=False)
        alerts, state = self.module.check(cfg, {})
        self.assertEqual(alerts, [])
        self.assertEqual(state["targets"]["site"]["score"], 100)
        self.pages[self.url] = "<html><head></head><body><p>본문만</p></body></html>"
        alerts, state = self.module.check(cfg, state)
        self.assertEqual(len(alerts), 1)

    def test_http_error_alert_and_dedupe(self):
        self.pages[self.url] = (503, "unavailable")
        alerts, state = self.module.check(self.cfg, {})
        self.assertEqual(len(alerts), 1)
        self.assertIn("감사 실패", alerts[0].text)
        self.assertIn("http_503", alerts[0].text)
        self.assertEqual(state["targets"]["site"]["last_error"], "http_503")
        alerts, state = self.module.check(self.cfg, state)
        self.assertEqual(alerts, [])
        # 정상 복귀하면 다시 알린다.
        self.pages[self.url] = good_html()
        alerts, state = self.module.check(self.cfg, state)
        self.assertEqual(len(alerts), 1)
        self.assertIn("점수 100/100", alerts[0].text)

    def test_ssrf_blocked_target_never_requests_network(self):
        transport = fakes.FakeTransport(lambda *a: self.fail("network must not be called"))
        module = GeoAuditModule({}, transport=transport, now_fn=lambda: self.now,
                                log=lambda m: None, resolver=fakes.public_resolver)
        cfg = {"enabled": True, "targets": [{"name": "internal", "url": "https://127.0.0.1/admin"}],
               "allow_hosts": ["127.0.0.1"]}
        alerts, state = module.check(cfg, {})
        self.assertEqual(len(alerts), 1)
        self.assertIn("ssrf_blocked", state["targets"]["internal"]["last_error"])
        self.assertEqual(transport.requests, [])

        private = GeoAuditModule({}, transport=transport, now_fn=lambda: self.now,
                                 log=lambda m: None, resolver=fakes.private_resolver)
        alerts, state = private.check(self.cfg | {"targets": [{"name": "site", "url": self.url}]}, {})
        self.assertEqual(len(alerts), 1)
        self.assertTrue(state["targets"]["site"]["last_error"].startswith("ssrf_blocked"))
        self.assertEqual(transport.requests, [])

    def test_injected_fetcher_on_module(self):
        called = []

        def fetcher(url, *, headers=None):
            called.append(url)
            return fakes.json_response(self.pages.get(url, ""), status=200 if url in self.pages else 404)

        module = GeoAuditModule({}, now_fn=lambda: self.now, log=lambda m: None,
                                resolver=fakes.public_resolver, fetcher=fetcher)
        alerts, state = module.check(self.cfg, {})
        self.assertEqual(len(alerts), 1)
        self.assertEqual(len(called), 3)
        self.assertEqual(state["targets"]["site"]["score"], 100)

    def test_config_validation(self):
        bad_configs = [
            {"enabled": True, "mode": "weird"},
            {"enabled": True, "targets": [{"name": "a", "url": "https://example.com/"}, {"name": "a", "url": "https://example.com/x"}]},
            {"enabled": True, "targets": [{"name": "a"}]},
            {"enabled": True, "targets": "nope"},
            {"enabled": True, "interval_seconds": 1},
            {"enabled": True, "crawlers": []},
            {"enabled": True, "notify_on_initial": "yes"},
        ]
        for cfg in bad_configs:
            with self.subTest(cfg=cfg):
                with self.assertRaises(ModuleConfigError):
                    self.module.check(cfg, {})

    def test_config_example_block_is_disabled(self):
        example = json.loads((WORKER_DIR / "config.example.json").read_text(encoding="utf-8"))
        block = example["modules"]["geo_audit"]
        self.assertIs(block["enabled"], False)
        loaded = load_module_config(block)
        self.assertEqual(loaded["mode"], "public")
        self.assertIn("GPTBot", loaded["crawlers"])
        self.assertIn("narcionv-dev.github.io", loaded["allow_hosts"])


if __name__ == "__main__":
    unittest.main()

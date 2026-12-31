"""modules/junior_news_html.py · GitHubPrAdapter 테스트 (2단계 HTML 렌더링·아카이브·Draft PR 어댑터)."""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from modules.base import ModuleConfigError
from modules.junior_news import (
    GitHubPrAdapter, IssueValidationError, JuniorNewsError, JuniorNewsModule, KST,
    DirectMainPushError, build_draft_issue, build_pr_payload, load_module_config,
    split_public_issue,
)
from modules.junior_news_html import (
    PublicHtmlError, apply_issue_to_repo_dir, archive_issue_html, check_public_html,
    extract_issue_date, extract_issue_number, is_valid_public_url, render_issue_html,
    strip_private_info,
)
from datetime import datetime

DATE = "2026-12-26"
SUNDAY = "2026-12-27"
TODAY_NEXT = "2026-12-27"
MONDAY = "2026-12-28"
SITE = "https://narcionv-dev.github.io/junior-news-web/"
FEED_URL = "https://www.nasa.gov/feed/"
FEED = [{"id": "nasa", "name": "NASA", "category": "science", "url": FEED_URL}]
TARGET_REPO = "narcionv-dev/junior-news-web"
EXAMPLE_CONFIG = Path(__file__).resolve().parent / "config.example.json"


def kst_ts(day=26, hour=7, minute=5):
    return datetime(2026, 12, day, hour, minute, tzinfo=KST).timestamp()


def make_public(date_str, *, issue_no=None, recent=None):
    issue = build_draft_issue(date_str, [], sources=[], issue_no=issue_no,
                              generated_at=kst_ts(), recent_issues=recent)
    return issue, split_public_issue(issue)


def sunday_recent():
    return [
        {"date": "2026-12-26", "headline": "겨울 감기, 왜 이렇게 잘 걸릴까?",
         "summary": "건조한 공기와 닫힌 방 때문에 겨울 감기가 잘 걸려요.", "topic": "사회·경제",
         "source_url": "https://www.nasa.gov/cold/"},
        {"date": "2026-12-25", "headline": "제임스 웹 우주망원경 이야기",
         "summary": "150만 km 밖에서 우주를 관측해요.", "topic": "과학·우주",
         "source_url": "https://www.nasa.gov/jwst/"},
        {"date": "2026-12-24", "headline": "겨울 방학 안전 수칙 공개",
         "summary": "겨울 방학 동안 지킬 안전 수칙을 공개했어요.", "topic": "사회·경제",
         "source_url": "https://www.nasa.gov/safe/"},
    ]


class FakeTransportResponse:
    def __init__(self, status=200, body=b""):
        self.status = status
        self.body = body
        self.headers = {}


class FakeTransport:
    def __init__(self, handler):
        self.handler = handler

    def request(self, method, url, headers=None, body=None, timeout=15):
        return self.handler(method, url, headers, body, timeout)


def rss_xml(items):
    parts = ['<rss version="2.0"><channel><title>테스트</title>']
    for it in items:
        parts.append(f"<item><title>{it['title']}</title><link>{it['link']}</link>"
                     f"<description>{it.get('summary', '')}</description></item>")
    parts.append("</channel></rss>")
    return "".join(parts).encode("utf-8")


class FakeAdapter:
    def __init__(self):
        self.calls = []

    def open_draft_pr(self, payload):
        self.calls.append(payload)
        return {"url": "https://github.com/narcionv-dev/junior-news-web/pull/77"}


# ---------------------------------------------------------------------------
# extract_issue_date / extract_issue_number
# ---------------------------------------------------------------------------

class ExtractIssueDateTests(unittest.TestCase):
    def test_meta_issue_date(self):
        html = ('<html><head><meta name="issue-date" content="2026-12-27"></head>'
                '<body><time datetime="2026-12-26">x</time></body></html>')
        self.assertEqual(extract_issue_date(html), "2026-12-27")

    def test_aria_current_anchor(self):
        html = ('<html><body><div class="archive-bar">'
                '<a href="index.html" class="is-current" aria-current="page">오늘 · 제361호 (2026-12-27 일요일)</a>'
                '<a href="issues/2026-12-26.html">지난 호 · 제360호 (2026-12-26 토요일) →</a>'
                '</div></body></html>')
        self.assertEqual(extract_issue_date(html), "2026-12-27")
        self.assertEqual(extract_issue_number(html), 361)

    def test_time_datetime_and_fallback(self):
        self.assertEqual(extract_issue_date('<time datetime="2026-12-25">금</time>'), "2026-12-25")
        self.assertEqual(extract_issue_date("<p>발행일 2026-12-24</p>"), "2026-12-24")
        self.assertEqual(extract_issue_date('<meta name="issue-number" content="7"><p>x</p>'), None)

    def test_invalid_missing_and_non_string(self):
        self.assertIsNone(extract_issue_date(""))
        self.assertIsNone(extract_issue_date("날짜 없음"))
        self.assertIsNone(extract_issue_date("2026-13-45"))
        self.assertIsNone(extract_issue_date("2026-02-30"))
        self.assertIsNone(extract_issue_date(None))
        self.assertIsNone(extract_issue_date(12345))
        self.assertIsNone(extract_issue_date("<meta name='issue-date' content='2026-02-30'>"))
        self.assertIsNone(extract_issue_number(None))
        self.assertIsNone(extract_issue_number("호수 없음"))


# ---------------------------------------------------------------------------
# archive_issue_html
# ---------------------------------------------------------------------------

class ArchiveIssueHtmlTests(unittest.TestCase):
    SAMPLE = (
        '<!doctype html><html lang="ko"><head><style>.hero{background:url(assets/bg.png)}</style></head>'
        '<body><div class="archive-bar">'
        '<span class="arc-label">📚 호 아카이브</span>'
        '<a href="index.html" class="is-current" aria-current="page">오늘 · 제361호 (2026-12-27 일요일)</a>'
        '<a href="issues/2026-12-26.html">지난 호 · 제360호 (2026-12-26 토요일) →</a>'
        '</div><main>'
        '<img src="assets/hero.jpg" alt="x">'
        '<img src="../assets/already.jpg" alt="y">'
        '<a href="https://www.nasa.gov/feed/">외부</a>'
        '<a href="http://www.nasa.gov/feed/">http 외부</a>'
        '<a href="issues/2026-12-26.html#game">게임</a>'
        '<div style="background:url(&quot;assets/c.png&quot;)"></div>'
        '</main></body></html>'
    )

    def test_assets_and_links_rewritten(self):
        out = archive_issue_html(self.SAMPLE, "2026-12-27")
        self.assertIn('src="../assets/hero.jpg"', out)
        self.assertIn('src="../assets/already.jpg"', out)
        self.assertNotIn("../../assets", out)       # 중복 변환 금지
        self.assertNotIn('src="assets/', out)
        self.assertIn('href="https://www.nasa.gov/feed/"', out)   # 외부 URL 유지
        self.assertIn('href="http://www.nasa.gov/feed/"', out)
        self.assertIn('href="../index.html"', out)
        self.assertNotIn('href="index.html"', out)
        self.assertIn('href="./2026-12-26.html"', out)
        self.assertIn('href="./2026-12-26.html#game"', out)
        self.assertNotIn('href="issues/2026-12-26.html', out)
        self.assertNotIn('aria-current="page"', out.replace("aria-current='true'", ""))
        self.assertIn("최신 호 보기", out)
        self.assertIn("url(../assets/bg.png)", out)
        self.assertIn("../assets/c.png", out)

    def test_idempotent(self):
        once = archive_issue_html(self.SAMPLE, "2026-12-27")
        twice = archive_issue_html(once, "2026-12-27")
        self.assertEqual(once, twice)

    def test_injects_latest_link_and_meta_when_missing(self):
        bare = "<html><head><title>옛 호</title></head><body><p>기사</p></body></html>"
        out = archive_issue_html(bare, "2026-12-26", latest_href="../index.html")
        self.assertIn('href="../index.html"', out)
        self.assertIn('<meta name="issue-date" content="2026-12-26">', out)
        self.assertEqual(extract_issue_date(out), "2026-12-26")

    def test_invalid_inputs(self):
        with self.assertRaises(PublicHtmlError):
            archive_issue_html(None, "2026-12-27")
        with self.assertRaises(PublicHtmlError):
            archive_issue_html("<html></html>", "2026-13-01")
        with self.assertRaises(PublicHtmlError):
            archive_issue_html("<html></html>", "2026-12-27", latest_href='../index.html" onload="x')


# ---------------------------------------------------------------------------
# render_issue_html
# ---------------------------------------------------------------------------

class RenderIssueHtmlTests(unittest.TestCase):
    def _sunday_public(self):
        _issue, public = make_public(SUNDAY, issue_no=361, recent=sunday_recent())
        return public

    def test_basic_structure_date_number_badge_archive(self):
        public = self._sunday_public()
        html = render_issue_html(public, issue_number=361, archive_entries=[
            {"date": "2026-12-26", "issue_no": 360},
            {"date": "2026-12-25", "issue_number": 359},
            {"date": "2026-12-27", "issue_no": 361},  # 현재 호는 아카이브에서 제외
        ])
        self.assertTrue(html.startswith("<!doctype html>"))
        self.assertEqual(extract_issue_date(html), SUNDAY)
        self.assertEqual(extract_issue_number(html), 361)
        self.assertIn("2026년 12월 27일 일요일", html)
        self.assertIn("제361호", html)
        self.assertIn("일요일 주간 복습", html)
        self.assertIn('href="issues/2026-12-26.html"', html)
        self.assertIn("제360호", html)
        self.assertIn('href="issues/2026-12-25.html"', html)
        self.assertIn('aria-current="page"', html)
        # 아카이브 바에는 현재 호 링크가 1개(오늘)뿐
        self.assertEqual(html.count('href="issues/2026-12-27.html"'), 0)
        # 모바일 반응형 기본기
        self.assertIn('name="viewport"', html)
        self.assertIn("@media (max-width:390px)", html)
        self.assertIn("overflow-wrap:anywhere", html)
        self.assertIn("max-width:100%", html)
        self.assertNotIn("width:360px", html)
        self.assertNotRegex(html, r"(?<!-)\bwidth:\s*(?:360|390)px")
        self.assertNotIn("min-width:3", html)
        self.assertNotIn("http://fonts.", html)

    def test_weekday_issue_has_no_sunday_badge(self):
        _issue, public = make_public(DATE, issue_no=360)
        html = render_issue_html(public, issue_number=360)
        self.assertIn("토요일 아침판", html)
        self.assertNotIn("일요일 주간 복습", html)
        self.assertIn("제360호", html)

    def test_xss_escaped_and_only_public_https_links(self):
        public = self._sunday_public()
        sec = public["sections"][0]
        sec["articles"] = [{
            "headline": '<script>alert("x")</script> 오늘의 뉴스',
            "summary": '<img src=x onerror=alert(1)> 요약',
            "body": '<svg onload=alert(2)> 본문',
            "source_urls": ["javascript:alert(3)", "http://www.nasa.gov/insecure",
                            "https://127.0.0.1/private", "https://www.nasa.gov/ok/"],
            "source_name": '<b>NASA</b>',
        }]
        public["daily_joke"] = {"question": "<script>q</script> 질문?", "answer": "<i>답</i>"}
        html = render_issue_html(public, issue_number=361)
        self.assertNotIn("<script>", html.lower())
        self.assertIn("&lt;script&gt;", html)
        self.assertNotIn("<img src=x", html)
        self.assertNotIn("<svg onload", html)
        self.assertNotIn("javascript:alert", html)
        self.assertNotIn("http://www.nasa.gov/insecure", html)
        self.assertNotIn("https://127.0.0.1/private", html)
        self.assertIn("https://www.nasa.gov/ok/", html)
        self.assertIn("&lt;b&gt;NASA&lt;/b&gt;", html)
        self.assertIn("&lt;script&gt;q&lt;/script&gt; 질문?", html)
        self.assertIn("A. &lt;i&gt;답&lt;/i&gt;", html)

    def test_no_answer_key_or_explanations_leak(self):
        issue, public = make_public(SUNDAY, issue_no=361, recent=sunday_recent())
        self.assertIn("answer_key", issue)
        html = render_issue_html(public, issue_number=361)
        lowered = html.lower()
        for token in ("answer_key", "answer_index", "correct_answer", "explanation"):
            self.assertNotIn(token, lowered)
        self.assertNotIn("정답", html)
        self.assertNotIn("해설", html)
        self.assertNotIn("점수", html)
        for qid, ans in issue["answer_key"]["answers"].items():
            explanation = str(ans.get("explanation") or "")
            if len(explanation) >= 8:
                self.assertNotIn(explanation[:30], html)
        # 문제·보기 라벨은 모두 실려 있다
        for q in public["quiz"]["questions"]:
            self.assertIn(str(q["prompt"])[:20], html)
            for choice in q.get("choices") or []:
                self.assertIn(choice, html)
        # 아재개그는 질문·답 모두 표시(퀴즈 정답 아님)
        self.assertIn(public["daily_joke"]["question"], html)
        self.assertIn(public["daily_joke"]["answer"], html)
        # check_public_html 통과
        self.assertEqual(check_public_html(html), [])

    def test_check_public_html_detects_leaks(self):
        self.assertEqual(check_public_html("<html><body><p>깨끗한 기사</p></body></html>"), [])
        self.assertTrue(check_public_html("<p>answer_key: q1</p>"))
        self.assertTrue(check_public_html("<p>\"explanation\": \"leak\"</p>"))
        self.assertTrue(check_public_html("<p>서울초등학교 친구들</p>"))
        self.assertTrue(check_public_html("<p>하 늘 친구</p>", blocked_terms=["하늘"]))
        self.assertTrue(check_public_html("<p>연락은 a@b.com</p>"))
        self.assertTrue(check_public_html("<p>전화 010-1234-5678</p>"))
        self.assertTrue(check_public_html("<p>번호 900101-1234567</p>"))
        self.assertTrue(check_public_html("<p>비밀 이름</p>", private_terms=["비밀 이름"]))
        html = render_issue_html(make_public(SUNDAY, issue_no=361, recent=sunday_recent())[1], issue_number=361)
        key = make_public(SUNDAY, issue_no=361, recent=sunday_recent())[0]["answer_key"]
        self.assertEqual(check_public_html(html, answer_key=key), [])
        exp = next(v["explanation"] for v in key["answers"].values() if len(v.get("explanation", "")) >= 8)
        self.assertTrue(check_public_html(html + f"<p>{exp}</p>", answer_key=key))

    def test_explanation_in_harmless_english_prose_is_allowed(self):
        # 영어 코너의 평범한 산문에 쓰인 'explanation' 은 금칙어로 오탐하지 않는다.
        self.assertEqual(check_public_html("<p>a clear explanation</p>"), [])
        self.assertEqual(check_public_html("<p>Here is an explanation of the word.</p>"), [])
        self.assertEqual(check_public_html("<p>Good explanations help us learn.</p>"), [])

    def test_explanation_as_key_or_attribute_is_still_blocked(self):
        # JS/JSON 키·속성으로 쓰인 'explanation' 은 계속 차단하고 [#6:exp] 를 붙인다.
        samples = (
            '<p>"explanation": "정답은 3번"</p>',
            "<p>'explanation': '정답은 3번'</p>",
            '<p>explanation: "정답은 3번"</p>',
            '<p>explanation="정답은 3번"</p>',
            '<p>"explanation" : "정답은 3번"</p>',
            '<p>explanation = "정답은 3번"</p>',
        )
        for sample in samples:
            problems = check_public_html(sample)
            self.assertTrue(problems, sample)
            self.assertIn("forbidden token: explanation [#6:exp]", problems, sample)

    def test_other_forbidden_tokens_are_still_blocked_as_substrings(self):
        for token in ("answer_key", "answer_index", "answer_text", "correct_answer",
                      "correct_index"):
            problems = check_public_html(f"<p>prefix {token} suffix</p>")
            self.assertTrue(problems, token)
            self.assertTrue(any(token in p for p in problems), problems)

    def test_school_name_pattern_allows_generic_terms_but_blocks_named_schools(self):
        # '초등학교' 같은 일반어 단독은 막지 않는다(수집률 보호)
        self.assertEqual(check_public_html("<p>초등학교 3학년 과학 기사</p>"), [])
        self.assertEqual(check_public_html("<p>중학교 과학 수업 공개</p>"), [])
        self.assertEqual(check_public_html("<p>고등학교 진학 안내</p>"), [])
        self.assertEqual(check_public_html("<p>유치원과 어린이집 돌봄 소식</p>"), [])
        # 실제 학교명은 계속 차단한다
        self.assertTrue(check_public_html("<p>햇살초등학교 친구들</p>"))
        self.assertTrue(check_public_html("<p>한국중학교 급식</p>"))
        self.assertTrue(check_public_html("<p>무지개고등학교 입학</p>"))
        # 특정 학교명은 blocked_terms 로도 차단(이름과 접미어가 띄어져도)
        self.assertTrue(check_public_html("<p>햇살 초등학교 친구들</p>", blocked_terms=["햇살초등학교"]))

    def test_render_rejects_blocked_content(self):
        _issue, public = make_public(SUNDAY, issue_no=361, recent=sunday_recent())
        public["daily_joke"] = {"question": "학교 얘기", "answer": "서울초등학교"}
        with self.assertRaises(PublicHtmlError):
            render_issue_html(public, issue_number=361)
        _issue, public2 = make_public(SUNDAY, issue_no=361, recent=sunday_recent())
        public2["daily_joke"] = {"question": "하 늘", "answer": "x"}
        with self.assertRaises(PublicHtmlError):
            render_issue_html(public2, issue_number=361, blocked_terms=["하늘"])

    def test_is_valid_public_url(self):
        self.assertTrue(is_valid_public_url("https://www.nasa.gov/feed/"))
        self.assertFalse(is_valid_public_url("http://127.0.0.1/x"))
        self.assertFalse(is_valid_public_url("ftp://www.nasa.gov/x"))
        self.assertFalse(is_valid_public_url("javascript:alert(1)"))


# ---------------------------------------------------------------------------
# 개인정보 패턴 입력 살균(이메일·전화번호·주민번호)
# ---------------------------------------------------------------------------

class PrivateInfoSanitizeTests(unittest.TestCase):
    def test_strip_private_info_variants(self):
        cases = {
            # 실제 NASA 피드에서 실패했던 문의 이메일 문장
            "For more information, contact Kamili J. Shaw, Langley Research Center, "
            "kamili.j.shaw@nasa.gov. Download PDF here":
                "For more information, contact Kamili J. Shaw, Langley Research Center. Download PDF here",
            "Teijin Aramid contact: Stuart Smith (Stuart.Smith@teijinaramid.com)":
                "Teijin Aramid contact: Stuart Smith",
            "By Jane Doe (jane@news.example.com)": "By Jane Doe",
            "tips@nintendolife.com": "",
            "홍길동 기자 hong@news.com": "홍길동 기자",
            "홍길동 기자 (hong@news.com)": "홍길동 기자",
            "Email: reporter@news.example.com": "",
            "문의: reporter@news.example.com": "",
            "[reporter@news.example.com]": "",
            "<reporter@news.example.com>": "",
            "연락처: 010-1234-5678": "",
            "Tel. 02-123-4567": "",
            "주민번호 900101-1234567": "",
            "평범한 기사 2026-12-31 날씨": "평범한 기사 2026-12-31 날씨",
        }
        for raw, expected in cases.items():
            self.assertEqual(strip_private_info(raw), expected, raw)

    def test_render_strips_email_phone_rrn_and_passes_check(self):
        _issue, public = make_public(DATE, issue_no=365)
        public["sections"][0]["articles"] = [{
            "headline": "화성 탐사선 소식 — 홍길동 기자 hong@news.example.com",
            "summary": ("For more information, contact Kamili J. Shaw, Langley Research Center, "
                        "kamili.j.shaw@nasa.gov. 문의: tips@nintendolife.com "
                        "전화 010-1234-5678 주민번호 900101-1234567."),
            "body": "By Jane Doe (jane@news.example.com) 우주 이야기를 전해요.",
            "source_urls": ["https://www.nasa.gov/mars/"],
            "source_name": "NASA (press@nasa.gov)",
        }]
        html = render_issue_html(public, issue_number=365)
        for secret in ("hong@news.example.com", "kamili.j.shaw@nasa.gov", "tips@nintendolife.com",
                       "010-1234-5678", "900101-1234567", "jane@news.example.com", "press@nasa.gov"):
            self.assertNotIn(secret, html)
        self.assertIn("화성 탐사선 소식", html)
        self.assertIn("홍길동 기자", html)
        self.assertIn("Langley Research Center", html)
        self.assertIn("By Jane Doe", html)
        self.assertIn("우주 이야기를 전해요", html)
        self.assertEqual(check_public_html(html), [])

    def test_check_public_html_still_fails_closed_for_private_patterns(self):
        self.assertEqual(check_public_html("<p>연락은 a@b.com</p>"), ["private info: email"])
        self.assertEqual(check_public_html("<p>전화 010-1234-5678</p>"), ["private info: phone"])
        self.assertEqual(check_public_html("<p>번호 900101-1234567</p>"), ["private info: resident number"])
        # 검사 자체는 한 글자도 완화하지 않았다(직접 넣은 패턴은 그대로 차단).
        self.assertIn("private info: email", check_public_html("<p>" + "a@b.com" + "</p>"))


# ---------------------------------------------------------------------------
# apply_issue_to_repo_dir
# ---------------------------------------------------------------------------

class ApplyIssueToRepoDirTests(unittest.TestCase):
    def _seed_repo(self, tmp, *, date_str=DATE, issue_no=360, entries=None):
        repo = Path(tmp)
        _issue, public = make_public(date_str, issue_no=issue_no)
        html = render_issue_html(public, issue_number=issue_no, archive_entries=entries or [])
        html = html.replace("</main>", '<img src="assets/hero.jpg" alt="hero"></main>')
        (repo / "index.html").write_text(html, encoding="utf-8")
        return repo, html

    def test_apply_archives_previous_and_writes_new_index(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, old_html = self._seed_repo(tmp, entries=[{"date": "2026-12-25", "issue_no": 359}])
            _issue, public = make_public(SUNDAY, issue_no=361)
            result = apply_issue_to_repo_dir(repo, public, issue_number=361)
            self.assertTrue(result["changed"])
            self.assertEqual(result["status"], "written")
            self.assertEqual(result["files"], ["issues/2026-12-26.html", "index.html"])
            self.assertEqual(result["archived"], {"date": DATE, "path": "issues/2026-12-26.html", "created": True})
            self.assertEqual([e["date"] for e in result["archive_entries"]], ["2026-12-26", "2026-12-25"])

            archived = (repo / "issues" / "2026-12-26.html").read_text(encoding="utf-8")
            self.assertIn('src="../assets/hero.jpg"', archived)
            self.assertIn('href="../index.html"', archived)
            self.assertIn('href="./2026-12-25.html"', archived)
            self.assertEqual(extract_issue_date(archived), DATE)
            self.assertNotIn("answer_key", archived.lower())

            new_index = (repo / "index.html").read_text(encoding="utf-8")
            self.assertEqual(extract_issue_date(new_index), SUNDAY)
            self.assertEqual(extract_issue_number(new_index), 361)
            self.assertIn('href="issues/2026-12-26.html"', new_index)
            self.assertIn('href="issues/2026-12-25.html"', new_index)
            self.assertNotIn("answer_key", new_index.lower())
            self.assertNotEqual(new_index, old_html)

    def test_rerun_same_issue_is_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, _ = self._seed_repo(tmp)
            _issue, public = make_public(SUNDAY, issue_no=361)
            first = apply_issue_to_repo_dir(repo, public, issue_number=361)
            self.assertTrue(first["changed"])
            index_after = (repo / "index.html").read_text(encoding="utf-8")
            archived_after = (repo / "issues" / "2026-12-26.html").read_text(encoding="utf-8")
            second = apply_issue_to_repo_dir(repo, public, issue_number=361)
            self.assertFalse(second["changed"])
            self.assertEqual(second["status"], "unchanged")
            self.assertEqual(second["files"], [])
            self.assertEqual((repo / "index.html").read_text(encoding="utf-8"), index_after)
            self.assertEqual((repo / "issues" / "2026-12-26.html").read_text(encoding="utf-8"), archived_after)

    def test_existing_archive_file_not_overwritten(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, _ = self._seed_repo(tmp)
            (repo / "issues").mkdir()
            sentinel = repo / "issues" / "2026-12-26.html"
            sentinel.write_text("KEEP-OLD-ARCHIVE", encoding="utf-8")
            _issue, public = make_public(SUNDAY, issue_no=361)
            result = apply_issue_to_repo_dir(repo, public, issue_number=361)
            self.assertTrue(result["changed"])
            self.assertFalse(result["archived"]["created"])
            self.assertEqual(sentinel.read_text(encoding="utf-8"), "KEEP-OLD-ARCHIVE")
            self.assertEqual(result["files"], ["index.html"])

    def test_older_issue_is_skipped(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, old_html = self._seed_repo(tmp)
            _issue, public = make_public("2026-12-25")
            result = apply_issue_to_repo_dir(repo, public, issue_number=359)
            self.assertFalse(result["changed"])
            self.assertEqual(result["status"], "skipped_older")
            self.assertEqual(result["files"], [])
            self.assertEqual((repo / "index.html").read_text(encoding="utf-8"), old_html)

    def test_issue_number_auto_increment(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, _ = self._seed_repo(tmp, issue_no=360)
            _issue, public = make_public(SUNDAY)
            result = apply_issue_to_repo_dir(repo, public)
            self.assertEqual(result["issue_number"], 361)
            self.assertIn("제361호", (repo / "index.html").read_text(encoding="utf-8"))

    def test_existing_index_without_date_raises(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / "index.html").write_text("<html><body>날짜 없는 옛 페이지</body></html>", encoding="utf-8")
            _issue, public = make_public(SUNDAY)
            with self.assertRaises(PublicHtmlError):
                apply_issue_to_repo_dir(repo, public, issue_number=361)

    def test_first_issue_scans_existing_issue_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / "issues").mkdir()
            (repo / "issues" / "2026-12-25.html").write_text(
                '<html><head><meta name="issue-date" content="2026-12-25">'
                '<meta name="issue-number" content="359"></head><body>지난 호</body></html>', encoding="utf-8")
            _issue, public = make_public(DATE)
            result = apply_issue_to_repo_dir(repo, public, issue_number=360, max_archive_links=1)
            self.assertTrue(result["changed"])
            self.assertEqual(result["files"], ["index.html"])
            self.assertEqual([e["date"] for e in result["archive_entries"]], ["2026-12-25"])
            self.assertIn('href="issues/2026-12-25.html"', (repo / "index.html").read_text(encoding="utf-8"))

    def test_missing_repo_raises(self):
        _issue, public = make_public(SUNDAY)
        with self.assertRaises(PublicHtmlError):
            apply_issue_to_repo_dir("/workspace/does-not-exist-xyz", public, issue_number=361)

    def test_issue_with_email_phone_byline_is_written_not_rejected(self):
        # 이전에는 이런 요약 하나 때문에 PublicHtmlError: private info: email 로 신문 전체가 실패했다.
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _issue, public = make_public(DATE, issue_no=365)
            public["sections"][0]["articles"] = [{
                "headline": "Langley 연구소 불꽃 시험 발표 — 홍길동 기자 hong@news.example.com",
                "summary": "For more information, contact Kamili J. Shaw, kamili.j.shaw@nasa.gov. "
                           "문의 tips@nintendolife.com / 010-1234-5678 / 900101-1234567",
                "body": "By Jane Doe (jane@news.example.com) 테스트 결과를 공개했다.",
                "source_urls": ["https://www.nasa.gov/langley/"],
                "source_name": "NASA",
            }]
            result = apply_issue_to_repo_dir(repo, public, issue_number=365)
            self.assertTrue(result["changed"])
            html = (repo / "index.html").read_text(encoding="utf-8")
            for secret in ("kamili.j.shaw@nasa.gov", "tips@nintendolife.com", "hong@news.example.com",
                           "jane@news.example.com", "010-1234-5678", "900101-1234567"):
                self.assertNotIn(secret, html)
            self.assertIn("Langley 연구소 불꽃 시험 발표", html)
            self.assertIn("테스트 결과를 공개했다", html)
            self.assertEqual(check_public_html(html), [])


# ---------------------------------------------------------------------------
# GitHubPrAdapter
# ---------------------------------------------------------------------------

class GitHubPrAdapterTests(unittest.TestCase):
    BASE_SHA = "a" * 40  # fake git rev-parse 가 돌려주는 origin/main 최신 커밋
    FETCH_CMD = ["fetch", "--no-tags", "origin", "+refs/heads/main:refs/remotes/origin/main"]
    REV_PARSE_CMD = ["rev-parse", "--verify", "refs/remotes/origin/main^{commit}"]

    def _payload(self, date_str=SUNDAY, issue_no=361):
        issue, public = make_public(date_str, issue_no=issue_no, recent=sunday_recent())
        return build_pr_payload(issue, repo=TARGET_REPO)

    def _seed(self, tmp):
        repo = Path(tmp)
        _issue, public = make_public(DATE, issue_no=360)
        (repo / "index.html").write_text(render_issue_html(public, issue_number=360), encoding="utf-8")
        return repo

    def _run_mock(self, calls, *, status="", gh_out="https://github.com/narcionv-dev/junior-news-web/pull/99\n",
                  fail_on=None, stderr=""):
        def fake_run(args, **kwargs):
            calls.append((list(args), dict(kwargs)))
            joined = " ".join(str(a) for a in args)
            if fail_on and fail_on in joined:
                return SimpleNamespace(returncode=1, stdout="", stderr=stderr or "boom")
            if args and args[0] == "gh":
                return SimpleNamespace(returncode=0, stdout=gh_out, stderr="")
            if "status" in args and "--porcelain" in args:
                return SimpleNamespace(returncode=0, stdout=status, stderr="")
            if "rev-parse" in args:
                return SimpleNamespace(returncode=0, stdout=self.BASE_SHA + "\n", stderr="")
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        return fake_run

    def test_happy_path_creates_branch_commits_pushes_and_draft_pr(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = self._seed(tmp)
            payload = self._payload()
            adapter = GitHubPrAdapter(repo_dir=repo, target_repo=TARGET_REPO, timeout=30)
            calls = []
            with mock.patch("modules.junior_news.subprocess.run", side_effect=self._run_mock(calls)):
                result = adapter.open_draft_pr(payload)
            self.assertEqual(result["url"], "https://github.com/narcionv-dev/junior-news-web/pull/99")
            self.assertEqual(result["pr_url"], result["url"])
            self.assertIs(result["draft"], True)
            self.assertEqual(result["branch"], "feat/issue-2026-12-27")
            self.assertEqual(result["files"], ["issues/2026-12-26.html", "index.html"])
            # 모든 subprocess.run 호출이 shell=False + timeout + 리스트 인자
            for args, kwargs in calls:
                self.assertIsInstance(args, list)
                self.assertIs(kwargs.get("shell"), False)
                self.assertEqual(kwargs.get("timeout"), 30)
                self.assertNotIn("merge", [str(a).lower() for a in args])
            commands = [args for args, _ in calls]
            self.assertEqual(commands[0][:5], ["git", "-C", str(repo), "status", "--porcelain"])
            # 발행 전 origin/main 최신화(fetch) → 최신 커밋 확인 → 그 커밋에서 브랜치 분기
            self.assertEqual(commands[1], ["git", "-C", str(repo), *self.FETCH_CMD])
            self.assertEqual(commands[2], ["git", "-C", str(repo), *self.REV_PARSE_CMD])
            self.assertEqual(commands[3], ["git", "-C", str(repo), "checkout", "-B",
                                           "feat/issue-2026-12-27", self.BASE_SHA])
            self.assertEqual(commands[4][:4], ["git", "-C", str(repo), "add"])
            self.assertIn("index.html", commands[4])
            self.assertIn("issues/2026-12-26.html", commands[4])
            self.assertIn("commit", commands[5])
            self.assertIn("push", commands[6])
            gh = commands[7]
            self.assertEqual(gh[0], "gh")
            self.assertEqual(gh[1:3], ["pr", "create"])
            self.assertIn("--draft", gh)
            self.assertIn("--base", gh)
            self.assertEqual(gh[gh.index("--base") + 1], "main")
            self.assertIn("--head", gh)
            self.assertEqual(gh[gh.index("--head") + 1], "feat/issue-2026-12-27")
            self.assertIn("--repo", gh)
            self.assertEqual(gh[gh.index("--repo") + 1], TARGET_REPO)
            body = gh[gh.index("--body") + 1]
            self.assertLessEqual(len(body.encode("utf-8")), 1500)
            self.assertNotIn("answer_key", body.lower())
            # 저장소 파일이 실제로 바뀌었다
            self.assertEqual(extract_issue_date((repo / "index.html").read_text(encoding="utf-8")), SUNDAY)
            self.assertTrue((repo / "issues" / "2026-12-26.html").exists())

    def test_dirty_worktree_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = self._seed(tmp)
            adapter = GitHubPrAdapter(repo_dir=repo)
            calls = []
            with mock.patch("modules.junior_news.subprocess.run",
                            side_effect=self._run_mock(calls, status=" M index.html\n")):
                with self.assertRaises(JuniorNewsError) as ctx:
                    adapter.open_draft_pr(self._payload())
            self.assertIn("미커밋 변경", str(ctx.exception))
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0][0][3:6], ["status", "--porcelain"])
            self.assertEqual(extract_issue_date((repo / "index.html").read_text(encoding="utf-8")), DATE)

    def test_answer_key_in_public_issue_rejected_before_git(self):
        adapter = GitHubPrAdapter(repo_dir="/workspace")
        payload = self._payload()
        payload["public_issue"]["answer_key"] = {"answers": {}}
        calls = []
        with mock.patch("modules.junior_news.subprocess.run", side_effect=self._run_mock(calls)):
            with self.assertRaises(IssueValidationError):
                adapter.open_draft_pr(payload)
        self.assertEqual(calls, [])
        # quiz 안에 explanation 이 섞여 들어와도 거부
        payload2 = self._payload()
        payload2["public_issue"]["quiz"]["questions"][0]["explanation"] = "leak"
        with mock.patch("modules.junior_news.subprocess.run", side_effect=self._run_mock(calls)):
            with self.assertRaises(IssueValidationError):
                adapter.open_draft_pr(payload2)
        self.assertEqual(calls, [])

    def test_changed_file_containing_answer_key_rejected_before_add(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            payload = self._payload()
            adapter = GitHubPrAdapter(repo_dir=repo)
            calls = []

            def fake_apply(repo_dir, public_issue, **kwargs):
                (Path(repo_dir) / "index.html").write_text("<html>answer_key leak</html>", encoding="utf-8")
                return {"changed": True, "status": "written", "files": ["index.html"],
                        "archived": None, "issue_number": 361}

            with mock.patch("modules.junior_news.apply_issue_to_repo_dir", side_effect=fake_apply), \
                    mock.patch("modules.junior_news.subprocess.run", side_effect=self._run_mock(calls)):
                with self.assertRaises(IssueValidationError):
                    adapter.open_draft_pr(payload)
            steps = [args for args, _ in calls]
            self.assertEqual(steps[0][:5], ["git", "-C", str(repo), "status", "--porcelain"])
            self.assertEqual(steps[1], ["git", "-C", str(repo), *self.FETCH_CMD])
            self.assertEqual(steps[2], ["git", "-C", str(repo), *self.REV_PARSE_CMD])
            self.assertEqual(steps[3][:5], ["git", "-C", str(repo), "checkout", "-B"])
            self.assertFalse(any("add" in a for a in steps))
            self.assertFalse(any(a[0] == "gh" for a in steps))
            # 실패 뒤 정리: 변경 되돌림 + 새 파일 정리 + base 복귀
            cleanup = steps[4:]
            self.assertEqual(cleanup, [
                ["git", "-C", str(repo), "checkout", "--", "."],
                ["git", "-C", str(repo), "reset", "--hard", "HEAD"],
                ["git", "-C", str(repo), "clean", "-fd"],
                ["git", "-C", str(repo), "checkout", "main"],
            ])

    def test_auto_merge_rejected(self):
        with self.assertRaises(ModuleConfigError):
            GitHubPrAdapter(repo_dir="/workspace", auto_merge=True)
        with self.assertRaises(ModuleConfigError):
            GitHubPrAdapter(repo_dir="")
        with self.assertRaises(ModuleConfigError):
            GitHubPrAdapter(repo_dir="/workspace", timeout=0)

    def test_no_merge_command_ever_and_failure_redacts_secret(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = self._seed(tmp)
            adapter = GitHubPrAdapter(repo_dir=repo, env={"GITHUB_TOKEN": "ghp_1234567890abcdefghijklmnop"})
            calls = []
            secret = "ghp_1234567890abcdefghijklmnop"
            with mock.patch("modules.junior_news.subprocess.run",
                            side_effect=self._run_mock(calls, fail_on="push",
                                                       stderr=f"fatal: unable to access {secret} token")):
                with self.assertRaises(JuniorNewsError) as ctx:
                    adapter.open_draft_pr(self._payload())
            message = str(ctx.exception)
            self.assertNotIn(secret, message)
            self.assertIn("***", message)
            for args, _ in calls:
                self.assertNotIn("merge", [str(a).lower() for a in args])
            self.assertFalse(any(a[0] == "gh" for a, _ in calls))

    def test_gh_failure_and_missing_url(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = self._seed(tmp)
            adapter = GitHubPrAdapter(repo_dir=repo)
            calls = []
            with mock.patch("modules.junior_news.subprocess.run",
                            side_effect=self._run_mock(calls, fail_on="gh pr create", stderr="not logged in")):
                with self.assertRaises(JuniorNewsError):
                    adapter.open_draft_pr(self._payload())
        with tempfile.TemporaryDirectory() as tmp:
            repo = self._seed(tmp)
            adapter = GitHubPrAdapter(repo_dir=repo)
            calls = []
            with mock.patch("modules.junior_news.subprocess.run",
                            side_effect=self._run_mock(calls, gh_out="no url here\n")):
                with self.assertRaises(JuniorNewsError):
                    adapter.open_draft_pr(self._payload())

    def test_skipped_when_unchanged(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = self._seed(tmp)
            adapter = GitHubPrAdapter(repo_dir=repo)
            payload = self._payload(DATE, 360)  # 기존 index 와 같은 날짜
            calls = []
            with mock.patch("modules.junior_news.subprocess.run", side_effect=self._run_mock(calls)):
                result = adapter.open_draft_pr(payload)
            self.assertIsNone(result["url"])
            self.assertEqual(result["skipped"], "unchanged")
            self.assertEqual(result["files"], [])
            steps = [args for args, _ in calls]
            self.assertEqual(steps[3][:5], ["git", "-C", str(repo), "checkout", "-B"])
            # 변경 없이 건너뛰어도 base 브랜치로 복귀한다
            self.assertEqual(steps[-1], ["git", "-C", str(repo), "checkout", "main"])
            self.assertEqual(len(steps), 8)  # status, fetch, rev-parse, checkout -B, 정리 4개

    def _git_ok(self, *argv):
        return subprocess.run([str(a) for a in argv], check=True, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, text=True).stdout.strip()

    def _init_git_repo(self, repo):
        for argv in (
            ["git", "-C", str(repo), "init", "-b", "main"],
            ["git", "-C", str(repo), "config", "user.email", "test@example.com"],
            ["git", "-C", str(repo), "config", "user.name", "Test"],
            ["git", "-C", str(repo), "config", "commit.gpgsign", "false"],
        ):
            subprocess.run(argv, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    def _seed_repo_with_origin(self, tmp_path, *, index_html, push_url=None):
        """bare origin + 로컬 클론(repo)을 만들고 index.html 을 main 에 커밋·푸시해 둔다."""
        origin = tmp_path / "origin.git"
        repo = tmp_path / "repo"
        subprocess.run(["git", "init", "--bare", "-b", "main", str(origin)], check=True,
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        repo.mkdir(parents=True, exist_ok=True)
        self._init_git_repo(repo)
        (repo / "index.html").write_text(index_html, encoding="utf-8")
        self._git_ok("git", "-C", repo, "add", "index.html")
        self._git_ok("git", "-C", repo, "commit", "-m", "seed")
        self._git_ok("git", "-C", repo, "remote", "add", "origin", origin)
        self._git_ok("git", "-C", repo, "push", "-u", "origin", "main")
        if push_url is not None:
            self._git_ok("git", "-C", repo, "remote", "set-url", "--push", "origin", push_url)
        return repo, origin

    def test_fetch_failure_fails_closed_without_using_stale_base(self):
        """fetch 가 실패하면 낡은 로컬 base 로 초안을 만들지 않고 즉시 중단한다(fail-closed)."""
        with tempfile.TemporaryDirectory() as tmp:
            repo = self._seed(tmp)
            adapter = GitHubPrAdapter(repo_dir=repo)
            calls = []
            with mock.patch("modules.junior_news.subprocess.run",
                            side_effect=self._run_mock(calls, fail_on="fetch",
                                                       stderr="fatal: unable to access remote")):
                with self.assertRaises(JuniorNewsError) as ctx:
                    adapter.open_draft_pr(self._payload())
            self.assertIn("fetch", str(ctx.exception))
            steps = [args for args, _ in calls]
            self.assertEqual(steps, [
                ["git", "-C", str(repo), "status", "--porcelain"],
                ["git", "-C", str(repo), *self.FETCH_CMD],
            ])  # checkout·add·commit·push·gh 전혀 없음
            # 로컬 index 는 손대지 않았다 — stale base 로 초안을 쓰지 않았다
            self.assertEqual(extract_issue_date((repo / "index.html").read_text(encoding="utf-8")), DATE)
            self.assertFalse((repo / "issues").exists())

    def test_fetch_timeout_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = self._seed(tmp)
            adapter = GitHubPrAdapter(repo_dir=repo, timeout=30)
            calls = []

            def fake_run(args, **kwargs):
                calls.append(list(args))
                if "fetch" in args:
                    raise subprocess.TimeoutExpired(args, kwargs.get("timeout"))
                if "status" in args and "--porcelain" in args:
                    return SimpleNamespace(returncode=0, stdout="", stderr="")
                return SimpleNamespace(returncode=0, stdout="", stderr="")

            with mock.patch("modules.junior_news.subprocess.run", side_effect=fake_run):
                with self.assertRaises(JuniorNewsError) as ctx:
                    adapter.open_draft_pr(self._payload())
            self.assertIn("시간 초과", str(ctx.exception))
            self.assertEqual(len(calls), 2)  # status, fetch — 그 뒤 checkout 없음
            self.assertFalse(any("checkout" in a for a in calls))
            self.assertEqual(extract_issue_date((repo / "index.html").read_text(encoding="utf-8")), DATE)

    def test_unresolved_origin_main_after_fetch_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = self._seed(tmp)
            adapter = GitHubPrAdapter(repo_dir=repo)
            calls = []

            def fake_run(args, **kwargs):
                calls.append(list(args))
                if "status" in args and "--porcelain" in args:
                    return SimpleNamespace(returncode=0, stdout="", stderr="")
                if "rev-parse" in args:
                    return SimpleNamespace(returncode=0, stdout="\n", stderr="")
                return SimpleNamespace(returncode=0, stdout="", stderr="")

            with mock.patch("modules.junior_news.subprocess.run", side_effect=fake_run):
                with self.assertRaises(JuniorNewsError) as ctx:
                    adapter.open_draft_pr(self._payload())
            self.assertIn("확인하지 못해", str(ctx.exception))
            self.assertFalse(any("checkout" in a for a in calls))
            self.assertFalse(any("add" in a for a in calls))

    def test_missing_origin_remote_fails_closed_and_leaves_worktree_untouched(self):
        """실제 git: origin 리모트가 없으면 fetch 실패로 중단하고 브랜치·파일을 만들지 않는다."""
        if shutil.which("git") is None:
            self.skipTest("git not available")
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            self._init_git_repo(repo)
            _issue, public = make_public(DATE, issue_no=360)
            old_html = render_issue_html(public, issue_number=360)
            (repo / "index.html").write_text(old_html, encoding="utf-8")
            self._git_ok("git", "-C", repo, "add", "index.html")
            self._git_ok("git", "-C", repo, "commit", "-m", "seed")
            adapter = GitHubPrAdapter(repo_dir=repo, target_repo=TARGET_REPO, timeout=30)
            with self.assertRaises(JuniorNewsError) as ctx:
                adapter.open_draft_pr(self._payload(DATE, 361))
            self.assertIn("fetch", str(ctx.exception))
            self.assertEqual(self._git_ok("git", "-C", repo, "symbolic-ref", "--short", "HEAD"), "main")
            self.assertEqual(self._git_ok("git", "-C", repo, "status", "--porcelain"), "")
            self.assertEqual((repo / "index.html").read_text(encoding="utf-8"), old_html)
            self.assertFalse((repo / "issues" / f"{DATE}.html").exists())
            self.assertNotIn("feat/issue-2026-12-27", self._git_ok("git", "-C", repo, "branch", "--list"))

    def test_branch_and_issue_number_follow_fetched_origin_main(self):
        """로컬 main 이 낡아도 fetch 한 origin/main 기준으로 호수를 계산하고 그 커밋에서 분기한다."""
        if shutil.which("git") is None:
            self.skipTest("git not available")
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            _issue, public_360 = make_public(DATE, issue_no=360)
            repo, origin = self._seed_repo_with_origin(
                tmp_path, index_html=render_issue_html(public_360, issue_number=360))
            # 다른 작업자(까바 측 병합)가 origin/main 에 제361호(2026-12-27)를 먼저 올린다.
            other = tmp_path / "other"
            self._git_ok("git", "clone", origin, other)
            self._git_ok("git", "-C", other, "config", "user.email", "test@example.com")
            self._git_ok("git", "-C", other, "config", "user.name", "Test")
            self._git_ok("git", "-C", other, "config", "commit.gpgsign", "false")
            _issue, public_361 = make_public(SUNDAY, issue_no=361)
            (other / "index.html").write_text(render_issue_html(public_361, issue_number=361),
                                               encoding="utf-8")
            self._git_ok("git", "-C", other, "add", "index.html")
            self._git_ok("git", "-C", other, "commit", "-m", "upstream 361")
            self._git_ok("git", "-C", other, "push", "origin", "main")
            upstream_sha = self._git_ok("git", "-C", other, "rev-parse", "HEAD")
            # 로컬 repo 의 main 은 여전히 제360호(2026-12-26) — 낡은 base
            self.assertEqual(extract_issue_number((repo / "index.html").read_text(encoding="utf-8")), 360)

            gh_calls = []

            def runner(cmd, **kwargs):
                if str(cmd[0]) == "gh":
                    gh_calls.append(list(cmd))
                    return SimpleNamespace(
                        returncode=0, stderr="",
                        stdout="https://github.com/narcionv-dev/junior-news-web/pull/123\n")
                return subprocess.run(cmd, **kwargs)

            issue, _public = make_public(MONDAY, issue_no=None)
            payload = build_pr_payload(issue, repo=TARGET_REPO)  # issue_no 없음 → 저장소 index.html 에서 계산
            adapter = GitHubPrAdapter(repo_dir=repo, target_repo=TARGET_REPO, timeout=60, runner=runner)
            result = adapter.open_draft_pr(payload)

            self.assertEqual(result["issue_number"], 362)  # origin/main 의 제361호 + 1
            self.assertEqual(result["branch"], "feat/issue-2026-12-28")
            self.assertEqual(result["files"], ["issues/2026-12-27.html", "index.html"])
            self.assertEqual(len(gh_calls), 1)
            # 푸시된 브랜치는 origin/main 최신 커밋(제361호)에서 분기했다 — 낡은 로컬 main(제360호) 아님
            pushed_parent = self._git_ok("git", "-C", origin, "rev-parse", "feat/issue-2026-12-28^")
            self.assertEqual(pushed_parent, upstream_sha)
            pushed_html = self._git_ok("git", "-C", origin, "show", "feat/issue-2026-12-28:index.html")
            self.assertEqual(extract_issue_number(pushed_html), 362)
            self.assertEqual(extract_issue_date(pushed_html), MONDAY)
            self.assertIn("제362호", pushed_html)
            # 전날 호 아카이브도 origin/main 의 제361호(2026-12-27)에서 만들어졌다
            archived = self._git_ok("git", "-C", origin, "show", "feat/issue-2026-12-28:issues/2026-12-27.html")
            self.assertEqual(extract_issue_number(archived), 361)

    def test_base_branch_validation_rejects_option_like_names(self):
        for bad in ("-x", "--upload-pack=evil", "main:evil", "a b", "main..x", "/main", "main//x"):
            with self.assertRaises(ModuleConfigError):
                GitHubPrAdapter(repo_dir="/workspace", base_branch=bad)
            with self.assertRaises(ModuleConfigError):
                load_module_config({"base_branch": bad})
        self.assertEqual(GitHubPrAdapter(repo_dir="/workspace", base_branch="release/main").base_branch,
                         "release/main")

    def test_failed_push_restores_worktree_and_returns_to_base_branch(self):
        """실패한 시도가 작업 트리를 dirty 로 남기면 다음 날 실행이 '미커밋 변경'으로 영구 거부된다."""
        if shutil.which("git") is None:
            self.skipTest("git not available")
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            _issue, public = make_public(DATE, issue_no=360)
            old_html = render_issue_html(public, issue_number=360)
            # fetch 는 성공하지만 push 만 실패하도록 push URL 만 존재하지 않는 경로로 바꾼다.
            repo, _origin = self._seed_repo_with_origin(
                tmp_path, index_html=old_html, push_url=str(tmp_path / "no-such-origin.git"))
            adapter = GitHubPrAdapter(repo_dir=repo, target_repo=TARGET_REPO, timeout=30)
            payload = self._payload(DATE, 360 + 1)  # 2026-12-27 호 → 전날 호 아카이브 생성
            with self.assertRaises(JuniorNewsError) as ctx:
                adapter.open_draft_pr(payload)  # push 실패
            self.assertIn("push", str(ctx.exception))
            # 되돌림 확인: base 브랜치 · 깨끗한 작업 트리 · 이전 index 복원 · 새 아카이브 제거
            branch = subprocess.run(["git", "-C", str(repo), "symbolic-ref", "--short", "HEAD"],
                                    check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    text=True).stdout.strip()
            self.assertEqual(branch, "main")
            status = subprocess.run(["git", "-C", str(repo), "status", "--porcelain"],
                                    check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    text=True).stdout.strip()
            self.assertEqual(status, "")
            self.assertEqual((repo / "index.html").read_text(encoding="utf-8"), old_html)
            self.assertFalse((repo / "issues" / f"{DATE}.html").exists())
            # 다음 실행도 '미커밋 변경' 거부가 아니라 다시 push 단계까지 진행된다
            with self.assertRaises(JuniorNewsError) as ctx2:
                adapter.open_draft_pr(payload)
            self.assertNotIn("미커밋 변경", str(ctx2.exception))
            self.assertIn("push", str(ctx2.exception))


# ---------------------------------------------------------------------------
# 설정 기본값 · 모듈 연동
# ---------------------------------------------------------------------------

class ConfigAndModuleTests(unittest.TestCase):
    def test_defaults_are_opt_in(self):
        cfg = load_module_config({})
        self.assertFalse(cfg["html_enabled"])
        self.assertEqual(cfg["html_repo_dir"], "")
        self.assertEqual(cfg["html_max_archive_links"], 10)
        self.assertEqual(cfg["pr_command_timeout_seconds"], 60)
        self.assertTrue(cfg["dry_run"])
        self.assertFalse(cfg["auto_merge"])
        with self.assertRaises(ModuleConfigError):
            load_module_config({"html_enabled": "yes"})
        with self.assertRaises(ModuleConfigError):
            load_module_config({"html_repo_dir": 123})
        with self.assertRaises(ModuleConfigError):
            load_module_config({"html_max_archive_links": 0})
        with self.assertRaises(ModuleConfigError):
            load_module_config({"pr_command_timeout_seconds": 1})
        with self.assertRaises(ModuleConfigError):
            load_module_config({"auto_merge": True})

    def test_example_config_has_new_opt_in_keys(self):
        data = json.loads(EXAMPLE_CONFIG.read_text(encoding="utf-8"))
        jn = data["modules"]["junior_news"]
        self.assertIs(jn["html_enabled"], False)
        self.assertEqual(jn["html_repo_dir"], "")
        self.assertEqual(jn["html_max_archive_links"], 10)
        self.assertEqual(jn["pr_command_timeout_seconds"], 60)
        self.assertIs(jn["dry_run"], True)
        self.assertIs(jn["auto_merge"], False)
        load_module_config(jn)

    def test_module_passes_public_issue_to_adapter_and_dry_run_skips(self):
        def handler(method, url, headers, body, timeout):
            if url == FEED_URL:
                return FakeTransportResponse(200, rss_xml([
                    {"title": "NASA 새 소식", "link": "https://www.nasa.gov/new/", "summary": "요약"}]))
            return FakeTransportResponse(503, b"")

        transport = FakeTransport(handler)
        adapter = FakeAdapter()
        now = [kst_ts(hour=7, minute=5)]
        module = JuniorNewsModule({}, transport=transport, now_fn=lambda: now[0], log=lambda m: None,
                                  resolver=lambda host, port: ["93.184.216.34"], pr_adapter=adapter)
        base_cfg = {"enabled": True, "feeds": FEED, "allow_hosts": ["www.nasa.gov"]}

        # html_enabled + 기본 dry_run: true → 어댑터를 부르지 않는다
        alerts, state = module.check({**base_cfg, "html_enabled": True}, {})
        self.assertEqual(adapter.calls, [])
        self.assertTrue(state["last_issue"]["dry_run"])

        # dry_run: false → 어댑터가 받는 payload 에 정답 없는 public_issue 가 실린다
        now2 = [kst_ts(hour=7, minute=5)]
        module2 = JuniorNewsModule({}, transport=transport, now_fn=lambda: now2[0], log=lambda m: None,
                                   resolver=lambda host, port: ["93.184.216.34"], pr_adapter=adapter)
        alerts, state = module2.check({**base_cfg, "html_enabled": True, "dry_run": False}, {})
        self.assertEqual(len(adapter.calls), 1)
        sent = adapter.calls[0]
        self.assertIn("public_issue", sent)
        dumped = json.dumps(sent["public_issue"], ensure_ascii=False)
        self.assertNotIn("answer_key", dumped)
        self.assertNotIn("explanation", dumped)
        self.assertEqual(sent["public_issue"]["date"], DATE)
        self.assertIn("answer", sent["public_issue"]["daily_joke"])  # 아재개그는 유지
        # 원래 payload 파일 목록 계약은 그대로(JSON·SVG)
        self.assertEqual(sorted(sent["files"]), sorted([
            f"issues/{DATE}.json", "issues/index.json", f"assets/{DATE}/card.svg"]))

    def test_module_publishes_when_feed_has_email_phone_rrn(self):
        # 2026-12-31 07:06 KST 실패 재현: 피드 요약의 이메일 때문에 submit 단계에서 신문 전체가 실패하면 안 된다.
        def handler(method, url, headers, body, timeout):
            if url == FEED_URL:
                return FakeTransportResponse(200, rss_xml([
                    {"title": "NASA 새 소식 — 홍길동 기자 hong@news.example.com",
                     "link": "https://www.nasa.gov/new/",
                     "summary": ("For more information, contact Kamili J. Shaw, Langley Research Center, "
                                 "kamili.j.shaw@nasa.gov. 문의 tips@nintendolife.com 010-1234-5678 900101-1234567")}]))
            return FakeTransportResponse(503, b"")

        adapter = FakeAdapter()
        module = JuniorNewsModule({}, transport=FakeTransport(handler),
                                  now_fn=lambda: kst_ts(hour=7, minute=5), log=lambda m: None,
                                  resolver=lambda host, port: ["93.184.216.34"], pr_adapter=adapter)
        alerts, state = module.check({"enabled": True, "feeds": FEED, "allow_hosts": ["www.nasa.gov"],
                                      "html_enabled": True, "dry_run": False}, {})
        self.assertEqual(len(adapter.calls), 1)
        self.assertEqual(state.get("last_error"), None)
        self.assertEqual(state.get("last_issue_date"), DATE)
        sent = adapter.calls[0]
        dumped = json.dumps(sent["public_issue"], ensure_ascii=False) + json.dumps(sent["files"], ensure_ascii=False)
        for secret in ("hong@news.example.com", "kamili.j.shaw@nasa.gov", "tips@nintendolife.com",
                       "010-1234-5678", "900101-1234567"):
            self.assertNotIn(secret, dumped)
        html = render_issue_html(sent["public_issue"], issue_number=state["last_issue"]["issue_no"])
        self.assertEqual(check_public_html(html), [])
        self.assertIn("홍길동 기자", html)

    def test_module_html_enabled_without_repo_or_adapter_fails_at_submit(self):
        def handler(method, url, headers, body, timeout):
            if url == FEED_URL:
                return FakeTransportResponse(200, rss_xml([
                    {"title": "NASA 새 소식", "link": "https://www.nasa.gov/new/", "summary": "요약"}]))
            return FakeTransportResponse(503, b"")

        module = JuniorNewsModule({}, transport=FakeTransport(handler), now_fn=lambda: kst_ts(hour=7, minute=5),
                                  log=lambda m: None, resolver=lambda host, port: ["93.184.216.34"])
        alerts, state = module.check({"enabled": True, "feeds": FEED, "allow_hosts": ["www.nasa.gov"],
                                      "html_enabled": True, "dry_run": False}, {})
        self.assertEqual(state["last_error"]["stage"], "submit")
        self.assertIn("html_repo_dir", state["last_error"]["error"])


if __name__ == "__main__":
    unittest.main()

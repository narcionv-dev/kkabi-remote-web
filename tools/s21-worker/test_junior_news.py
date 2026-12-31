"""modules/junior_news.py 테스트 — 스케줄 가드 · RSS/URL 가드 · 이슈 스키마 · SVG · Draft PR 페이로드."""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from xml.etree import ElementTree as ET

import fakes
from modules.base import ModuleConfigError
from modules.junior_news import (
    AnswerKeyError, DAILY_JOKES, DEFAULT_ALLOW_HOSTS, DEFAULT_FEEDS, DirectMainPushError,
    DISPATCH_PENDING_TEXT, FeedFormatError, HISTORY_SAMPLES, HISTORY_SOURCE_URL, IMAGE_MODE,
    KST, MAX_SEEN_ARTICLES, MAX_STORED_ANSWER_KEYS, JuniorNewsError, JuniorNewsModule,
    SUNDAY_REVIEW_EDITION, SvgSizeError, XmlSafetyError, build_draft_issue, build_pr_payload,
    build_sunday_review_quiz, collect_feeds, dispatch_decision, filter_unseen_items,
    find_blocked_content, find_history_sample, format_dispatch_message, format_dispatch_status,
    format_live_issue, get_answer_key, get_stored_answer_key, grade_answer,
    is_promotional_title, is_sunday, is_valid_public_url, issue_public_url, load_module_config,
    normalize_article_title, normalize_joke_question, parse_rss, pick_daily_joke, record_seen_articles,
    record_seen_joke, render_svg_card,
    resolve_dispatch_chat_id, schedule_decision, select_live_items, split_public_issue,
    store_answer_key, sunday_review_window, validate_issue,
)
import telegram_bot
from security import SecurityError
from worker import Worker

DATE = "2026-12-26"
TODAY = "2026-12-26"
SUNDAY = "2026-12-27"
FEED_URL = "https://www.nasa.gov/feed/"
SITE_URL = "https://narcionv-dev.github.io/junior-news-web/"
SUNDAY_HEADER = "🏆 주니어 오늘 신문 2026-12-27 — 일요일 주간 복습 퀴즈 특별판!"
SUNDAY_PUBLIC_URL = SITE_URL + "?issue=" + SUNDAY
PUBLIC_URL = SITE_URL + "?issue=" + TODAY
TOKEN = "123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi"
ALLOW = ["www.nasa.gov"]
FEEDS = [{"id": "nasa", "name": "NASA", "category": "science", "url": FEED_URL}]

NASA_ITEMS = [
    {"title": "NASA, 달 탐사선 새 사진 공개", "link": "https://www.nasa.gov/moon-photo/",
     "summary": "달 표면의 새 사진을 공개했다."},
    {"title": "화성 로버가 아침 온도를 쟀다", "link": "https://www.nasa.gov/mars-weather/",
     "summary": "화성의 아침 온도를 기록했다."},
]
GAME_ITEM = {"feed_id": "game", "category": "game", "source_name": "게임 공식",
             "title": "새 시즌 패치노트 공개", "link": "https://www.nasa.gov/game-patch/",
             "summary": "새 시즌이 시작된다."}

DONGA_FEED_URL = "https://cdn.kids.donga.com/rss/gns_allArticle.xml"
DONGA_FEED = {"id": "kids_donga", "name": "어린이동아", "category": "society", "url": DONGA_FEED_URL}
DONGA_ALLOW = ["www.nasa.gov", "science.nasa.gov", "cdn.kids.donga.com", "kids.donga.com"]
DONGA_ITEMS = [
    {"title": "초등학생이 만든 태양광 자동차", "link": "https://kids.donga.com/news/articleView.html?idxno=170001",
     "summary": "초등학생들이 태양광 자동차를 직접 만들었다."},
    {"title": "겨울방학 별자리 관측 안내", "link": "https://kids.donga.com/news/articleView.html?idxno=170002",
     "summary": "겨울방학 동안 볼 수 있는 별자리를 소개한다."},
]


class RaisingAdapter:
    """제출 실패 시뮬레이션 — open_draft_pr 이 예외를 던진다."""

    def __init__(self, exc_type=RuntimeError):
        self.calls = 0
        self.exc_type = exc_type

    def open_draft_pr(self, payload):
        self.calls += 1
        raise self.exc_type("submit failed")


def sunday_recent_issues():
    """2026-12-27(일) 기준 지난 월~토 6일치 공개 이슈 요약."""
    return [
        {"date": "2026-12-21", "headline": "NASA, 달 탐사선 새 사진 공개",
         "summary": "달 표면의 새 사진을 공개했다.", "topic": "과학·우주",
         "source_url": "https://www.nasa.gov/moon-photo/"},
        {"date": "2026-12-22", "headline": "화성 로버가 아침 온도를 쟀다",
         "summary": "화성의 아침 온도를 기록했다.", "topic": "과학·우주",
         "source_url": "https://www.nasa.gov/mars-weather/"},
        {"date": "2026-12-23", "headline": "인류 최초 달 기지 설계 발표",
         "summary": "세계 우주 기관이 달 기지 설계를 발표했다.", "topic": "과학·우주",
         "source_url": "https://www.nasa.gov/moon-base/"},
        {"date": "2026-12-24", "headline": "겨울 방학 안전 수칙 공개",
         "summary": "겨울 방학 동안 지킬 안전 수칙을 공개했다.", "topic": "사회·경제",
         "source_url": "https://www.nasa.gov/winter/"},
        {"date": "2026-12-25", "headline": "새 시즌 게임 패치노트 공개",
         "summary": "새 시즌이 시작된다.", "topic": "스포츠·문화",
         "source_url": "https://www.nasa.gov/game-patch/"},
        {"date": "2026-12-26", "headline": "소련 해체 35주년 역사 이야기",
         "summary": "1991년 12월 26일 소련이 해체됐다.", "topic": "역사·상식",
         "source_url": "https://www.nasa.gov/history/"},
    ]


def kst_ts(day=26, hour=7, minute=0, second=0):
    return datetime(2026, 12, day, hour, minute, second, tzinfo=KST).timestamp()


def rss_xml(items):
    parts = ['<rss version="2.0"><channel><title>테스트</title>']
    for it in items:
        parts.append(f"<item><title>{it['title']}</title><link>{it['link']}</link>"
                     f"<description>{it.get('summary', '')}</description></item>")
    parts.append("</channel></rss>")
    return "".join(parts).encode("utf-8")


class FeedWorld:
    """FakeTransport 핸들러 — url 별로 bytes/상태/tuple/호출 가능 객체를 돌려준다."""

    def __init__(self, routes=None, default_status=503):
        self.routes = dict(routes or {})
        self.default_status = default_status
        self.calls = []

    def handler(self, method, url, headers, body, timeout):
        self.calls.append(url)
        value = self.routes.get(url)
        if callable(value):
            value = value()
        if value is None:
            return fakes.HttpResponse(self.default_status, {}, b"unavailable")
        if isinstance(value, (bytes, bytearray)):
            return fakes.HttpResponse(200, {"content-type": "application/rss+xml"}, bytes(value))
        if isinstance(value, tuple):
            status, payload = value
            return fakes.HttpResponse(status, {}, payload)
        return value


class FakeAdapter:
    def __init__(self, result=None):
        self.calls = []
        self.result = result or {"url": "https://github.com/narcionv-dev/junior-news-web/pull/7"}

    def open_draft_pr(self, payload):
        self.calls.append(payload)
        return dict(self.result)


class JuniorNewsTests(unittest.TestCase):
    def _module(self, world, now_box, cfg_extra=None, **kwargs):
        transport = fakes.FakeTransport(world.handler)
        module = JuniorNewsModule({}, transport=transport, now_fn=lambda: now_box[0],
                                  log=lambda m: None, resolver=fakes.public_resolver, **kwargs)
        cfg = {"enabled": True, "feeds": FEEDS, "allow_hosts": ALLOW}
        if cfg_extra:
            cfg.update(cfg_extra)
        return module, transport, cfg

    # ------------------------------------------------------------- 스케줄 가드

    def test_schedule_guard_window(self):
        cfg = load_module_config({"enabled": True})
        self.assertEqual(schedule_decision(cfg, {}, kst_ts(hour=6, minute=59))["reason"], "before_window")
        self.assertFalse(schedule_decision(cfg, {}, kst_ts(hour=6, minute=59))["run"])
        at_start = schedule_decision(cfg, {}, kst_ts(hour=7, minute=0))
        self.assertTrue(at_start["run"])
        self.assertEqual(at_start["attempt"], 1)
        self.assertTrue(schedule_decision(cfg, {}, kst_ts(hour=7, minute=5))["run"])
        after = schedule_decision(cfg, {}, kst_ts(hour=7, minute=26))
        self.assertFalse(after["run"])
        self.assertEqual(after["reason"], "after_deadline")
        self.assertTrue(after["stop_now"])
        done = schedule_decision(cfg, {"last_issue_date": TODAY}, kst_ts(hour=7, minute=5))
        self.assertEqual(done["reason"], "already_published")
        gave_up = schedule_decision(cfg, {"gave_up_date": TODAY}, kst_ts(hour=7, minute=5))
        self.assertEqual(gave_up["reason"], "gave_up_today")
        # KST 06:59 는 UTC 로는 전날 21:59 — 시간대 변환 확인
        self.assertEqual(datetime.fromtimestamp(kst_ts(hour=6, minute=59), KST).hour, 6)

    def test_before_window_and_after_deadline_check(self):
        world = FeedWorld({FEED_URL: rss_xml(NASA_ITEMS)})
        now = [kst_ts(hour=6, minute=59)]
        module, transport, cfg = self._module(world, now)
        alerts, state = module.check(cfg, {})
        self.assertEqual(alerts, [])
        self.assertEqual(transport.requests, [])
        self.assertNotIn("last_issue_date", state)

        now[0] = kst_ts(hour=7, minute=26)
        alerts, state = module.check(cfg, state)
        self.assertEqual(len(alerts), 1)
        self.assertIn("07:25", alerts[0].text)
        self.assertEqual(state["gave_up_date"], TODAY)
        self.assertEqual(transport.requests, [])
        # 같은 날 다시 와도 중단 알림은 반복하지 않는다
        alerts, state = module.check(cfg, state)
        self.assertEqual(alerts, [])

    def test_dry_run_once_per_day_and_state_dedupe(self):
        world = FeedWorld({FEED_URL: rss_xml(NASA_ITEMS)})
        now = [kst_ts(hour=7, minute=5)]
        module, transport, cfg = self._module(world, now)
        alerts, state = module.check(cfg, {})
        self.assertEqual(len(alerts), 1)
        self.assertIn("dry-run", alerts[0].text)
        self.assertEqual(state["last_issue_date"], TODAY)
        self.assertEqual(state["attempts"], 1)
        self.assertTrue(state["last_issue"]["dry_run"])
        self.assertIsNone(state["last_issue"]["url"])
        files = state["last_issue"]["files"]
        self.assertIn(f"issues/{DATE}.json", files)
        self.assertIn("issues/index.json", files)
        self.assertIn(f"assets/{DATE}/card.svg", files)
        self.assertEqual([r["url"] for r in transport.requests], [FEED_URL])  # 피드 GET 1회뿐, 쓰기 요청 없음

        # 같은 날 두 번째 실행 — 조용히 스킵(피드도 다시 안 부른다)
        now[0] = kst_ts(hour=7, minute=10)
        alerts, state = module.check(cfg, state)
        self.assertEqual(alerts, [])
        self.assertEqual([r["url"] for r in transport.requests], [FEED_URL])
        self.assertEqual(state["last_issue_date"], TODAY)

    def test_answer_key_stored_only_in_private_state_and_reusable_for_grading(self):
        world = FeedWorld({FEED_URL: rss_xml(NASA_ITEMS)})
        now = [kst_ts(hour=7, minute=5)]
        module, transport, cfg = self._module(world, now)
        alerts, state = module.check(cfg, {})
        self.assertEqual(len(alerts), 1)
        self.assertTrue(state["last_issue"]["answer_key_stored"])
        self.assertNotIn("answer_key_kv", state["last_issue"])
        stored = get_stored_answer_key(state, TODAY)
        self.assertEqual(stored["date"], TODAY)
        self.assertEqual(sorted(stored["answers"]), ["q1", "q2", "q3", "q4", "q5"])
        # 공개 산출물(알림·last_issue·recent_issues)에는 정답·해설이 섞이지 않는다
        public_blob = "\n".join([
            alerts[0].text,
            json.dumps(state["last_issue"], ensure_ascii=False),
            json.dumps(state["recent_issues"], ensure_ascii=False),
        ])
        for leaked in ("explanation", "answer_index"):
            self.assertNotIn(leaked, public_blob)
        for item in stored["answers"].values():
            explanation = str(item.get("explanation") or "")
            if len(explanation) >= 8:
                self.assertNotIn(explanation, public_blob)
        # 저장된 정답지로 같은 날 이슈를 재채점할 수 있다
        issue = build_draft_issue(TODAY, [], sources=[], generated_at=now[0])
        doc = {"date": TODAY, "quiz": issue["quiz"], "answer_key": stored}
        q1_answer = stored["answers"]["q1"]
        self.assertTrue(grade_answer(doc, "q1", q1_answer["answer_index"])["correct"])
        self.assertFalse(grade_answer(doc, "q1", (q1_answer["answer_index"] + 1) % 4)["correct"])
        with self.assertRaises(AnswerKeyError):
            get_stored_answer_key(state, "2026-12-25")

    def test_store_answer_key_validates_and_caps_old_dates(self):
        state = {}
        base_day = datetime(2027, 1, 1)
        for offset in range(MAX_STORED_ANSWER_KEYS + 8):
            date_str = (base_day + timedelta(days=offset)).strftime("%Y-%m-%d")
            store_answer_key(state, {"date": date_str, "answers": {"q1": {"answer": offset}}})
        self.assertEqual(len(state["answer_keys"]), MAX_STORED_ANSWER_KEYS)
        self.assertNotIn("2027-01-01", state["answer_keys"])
        newest = (base_day + timedelta(days=MAX_STORED_ANSWER_KEYS + 7)).strftime("%Y-%m-%d")
        self.assertIn(newest, state["answer_keys"])
        self.assertEqual(get_stored_answer_key(state, newest)["answers"]["q1"]["answer"],
                         MAX_STORED_ANSWER_KEYS + 7)
        with self.assertRaises(AnswerKeyError):
            store_answer_key(state, {"date": "2027-01-01"})
        with self.assertRaises(AnswerKeyError):
            store_answer_key(state, {"date": "bad", "answers": {}})
        with self.assertRaises(AnswerKeyError):
            get_stored_answer_key({}, "2027-01-01")

    def test_failure_backoff_10_20_then_cutoff_at_0725(self):
        world = FeedWorld({})  # 전부 503
        now = [kst_ts(hour=7, minute=0)]
        module, transport, cfg = self._module(world, now)
        alerts, state = module.check(cfg, {})
        self.assertEqual(len(alerts), 1)
        self.assertIn("07:10", alerts[0].text)
        self.assertEqual(state["attempts"], 1)
        self.assertEqual(state["next_attempt_at"], kst_ts(hour=7, minute=10))
        self.assertNotIn("gave_up_date", state)
        calls_after_first = len(transport.requests)

        # 백오프 대기 중 — 요청도 알림도 없다
        now[0] = kst_ts(hour=7, minute=5)
        alerts, state = module.check(cfg, state)
        self.assertEqual(alerts, [])
        self.assertEqual(len(transport.requests), calls_after_first)

        # 07:10 재시도 실패 → 다음 백오프 20분(07:30)이 07:25 를 넘어 즉시 중단
        now[0] = kst_ts(hour=7, minute=10)
        alerts, state = module.check(cfg, state)
        self.assertEqual(len(alerts), 1)
        self.assertIn("기존 최신호", alerts[0].text)
        self.assertEqual(state["attempts"], 2)
        self.assertEqual(state["gave_up_date"], TODAY)
        self.assertIsNone(state["next_attempt_at"])
        self.assertEqual(state["last_error"]["stage"], "collect")

        now[0] = kst_ts(hour=7, minute=15)
        alerts, state = module.check(cfg, state)
        self.assertEqual(alerts, [])

    def test_retry_then_success_within_window(self):
        answers = [None, rss_xml(NASA_ITEMS)]  # 첫 호출 실패, 두 번째 성공
        world = FeedWorld({FEED_URL: lambda: answers.pop(0)})
        now = [kst_ts(hour=7, minute=0)]
        module, transport, cfg = self._module(world, now)
        alerts, state = module.check(cfg, {})
        self.assertIn("07:10", alerts[0].text)
        now[0] = kst_ts(hour=7, minute=10)
        alerts, state = module.check(cfg, state)
        self.assertEqual(len(alerts), 1)
        self.assertIn("초안 준비 완료", alerts[0].text)
        self.assertEqual(state["last_issue_date"], TODAY)
        self.assertEqual(state["attempts"], 2)
        self.assertIsNone(state["last_error"])
        statuses = [h["status"] for h in state["history"]]
        self.assertEqual(statuses, ["failed", "published"])

    # ------------------------------------------------------------- 수집·URL 가드

    def test_feed_url_whitelist_blocks_unknown_host_and_http(self):
        world = FeedWorld({FEED_URL: rss_xml(NASA_ITEMS + [
            {"title": "허용 밖 링크", "link": "https://evil.example/a", "summary": "x"},
            {"title": "http 링크", "link": "http://www.nasa.gov/insecure/", "summary": "y"},
        ])})
        feeds = FEEDS + [
            {"id": "evil", "name": "evil", "category": "society", "url": "https://evil.example/rss.xml"},
            {"id": "http", "name": "http", "category": "society", "url": "http://www.nasa.gov/feed/"},
        ]
        transport = fakes.FakeTransport(world.handler)
        items, sources, errors = collect_feeds(feeds, allow_hosts=ALLOW, transport=transport,
                                              resolver=fakes.public_resolver)
        self.assertEqual([i["title"] for i in items], [it["title"] for it in NASA_ITEMS])
        self.assertEqual([s["id"] for s in sources], ["nasa"])
        self.assertEqual(sorted(e["feed_id"] for e in errors), ["evil", "http"])
        self.assertTrue(all("evil.example" not in url for url in transport.requests))
        self.assertEqual(len(transport.requests), 1)

    def test_private_resolver_is_blocked(self):
        world = FeedWorld({FEED_URL: rss_xml(NASA_ITEMS)})
        transport = fakes.FakeTransport(world.handler)
        items, sources, errors = collect_feeds(FEEDS, allow_hosts=ALLOW, transport=transport,
                                               resolver=fakes.private_resolver)
        self.assertEqual(items, [])
        self.assertEqual(len(errors), 1)
        self.assertEqual(transport.requests, [])
        # 모듈 check 도 collect 단계 실패로 처리
        now = [kst_ts(hour=7, minute=5)]
        module = JuniorNewsModule({}, transport=transport, now_fn=lambda: now[0],
                                  log=lambda m: None, resolver=fakes.private_resolver)
        alerts, state = module.check({"enabled": True, "feeds": FEEDS, "allow_hosts": ALLOW}, {})
        self.assertEqual(len(alerts), 1)
        self.assertEqual(state["last_error"]["stage"], "collect")

    def test_parse_rss_rejects_doctype_and_entities(self):
        with self.assertRaises(XmlSafetyError):
            parse_rss(b'<!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]><rss/>', allow_hosts=ALLOW)
        with self.assertRaises(XmlSafetyError):
            parse_rss(b'<?xml version="1.0"?><!DOCTYPE rss [<!ENTITY lol "lol">]><rss version="2.0"/>',
                      allow_hosts=ALLOW)
        # 본문 CDATA 안의 '<!DOCTYPE html>' 리터럴은 선언이 아니라 그대로 허용한다
        cdata_feed = ('<rss version="2.0"><channel><item><title>기사</title>'
                      '<link>https://www.nasa.gov/ok/</link>'
                      '<description><![CDATA[<p><!DOCTYPE html><br>본문</p>]]></description>'
                      '</item></channel></rss>').encode("utf-8")
        self.assertEqual(len(parse_rss(cdata_feed, allow_hosts=ALLOW)), 1)
        with self.assertRaises(FeedFormatError):
            parse_rss(b"<rss><channel>", allow_hosts=ALLOW)
        with self.assertRaises(FeedFormatError):
            parse_rss(rss_xml(NASA_ITEMS), allow_hosts=ALLOW, max_bytes=64)
        # 허용 호스트 밖 링크는 통째로 버리고, 정상 링크만 남긴다
        parsed = parse_rss(rss_xml(NASA_ITEMS[:1] + [{"title": "밖", "link": "https://evil.example/x"}]),
                           allow_hosts=ALLOW)
        self.assertEqual([p["link"] for p in parsed], ["https://www.nasa.gov/moon-photo/"])

    def test_parse_rss_strips_email_phone_rrn_private_info(self):
        # 2026-12-31 발행 실패 원인: NASA 피드 요약의 문의 이메일(kamili.j.shaw@nasa.gov)
        items = [{
            "title": "NASA 기사 — 홍길동 기자 hong@news.example.com",
            "link": "https://www.nasa.gov/private-info/",
            "summary": ("For more information, contact Kamili J. Shaw, Langley Research Center, "
                        "kamili.j.shaw@nasa.gov. 문의 tips@nintendolife.com "
                        "전화 010-1234-5678 주민번호 900101-1234567"),
        }]
        parsed = parse_rss(rss_xml(items), allow_hosts=ALLOW)
        self.assertEqual(len(parsed), 1)
        self.assertNotIn("hong@news.example.com", parsed[0]["title"])
        self.assertIn("홍길동 기자", parsed[0]["title"])
        self.assertIn("Langley Research Center", parsed[0]["summary"])
        for secret in ("kamili.j.shaw@nasa.gov", "tips@nintendolife.com", "010-1234-5678", "900101-1234567"):
            self.assertNotIn(secret, parsed[0]["summary"])

    def test_build_draft_issue_cleans_private_info_from_raw_items(self):
        items = [{
            "feed_id": "nasa", "category": "science", "source_name": "NASA (press@nasa.gov)",
            "title": "우주 소식 (kim@news.example.com)",
            "link": "https://www.nasa.gov/space/",
            "summary": "연락처 010-1234-5678, 메일 kim@news.example.com, 주민 900101-1234567",
        }]
        issue = build_draft_issue(DATE, items, sources=[
            {"id": "nasa", "name": "NASA", "category": "science", "url": FEED_URL}])
        dumped = json.dumps(split_public_issue(issue), ensure_ascii=False)
        for secret in ("kim@news.example.com", "press@nasa.gov", "010-1234-5678", "900101-1234567"):
            self.assertNotIn(secret, dumped)
        self.assertIn("우주 소식", dumped)

    # ------------------------------------------------------------- 이슈 스키마·정답지

    def test_issue_schema_and_answer_key_split(self):
        items = [
            {"feed_id": "nasa", "category": "science", "source_name": "NASA",
             "title": NASA_ITEMS[0]["title"], "link": NASA_ITEMS[0]["link"], "summary": NASA_ITEMS[0]["summary"]},
            GAME_ITEM,
        ]
        sources = [{"id": "nasa", "name": "NASA", "category": "science", "url": FEED_URL, "item_count": 1}]
        issue = build_draft_issue(DATE, items, sources=sources, generated_at=kst_ts())
        self.assertEqual(validate_issue(issue), [])
        for key in ("date", "sections", "game_news", "quiz", "answer_key", "sources", "image_mode"):
            self.assertIn(key, issue)
        self.assertEqual(issue["date"], DATE)
        self.assertEqual(issue["image_mode"], IMAGE_MODE)
        self.assertEqual([s["id"] for s in issue["sections"]],
                         ["society", "science", "sports", "history", "it", "language"])
        history = issue["sections"][3]["articles"][0]
        self.assertIn("1991", history["headline"])
        self.assertEqual(issue["sections"][1]["articles"][0]["source_urls"], [NASA_ITEMS[0]["link"]])
        self.assertEqual(issue["game_news"]["items"][0]["source_url"], GAME_ITEM["link"])

        questions = issue["quiz"]["questions"]
        self.assertEqual([q["id"] for q in questions], ["q1", "q2", "q3", "q4", "q5"])
        for q in questions:
            for leaked in ("answer", "answer_index", "explanation"):
                self.assertNotIn(leaked, q)
        public = split_public_issue(issue)
        self.assertNotIn("answer_key", public)
        self.assertIn("answer_key", issue)  # 원본 유지

        key = get_answer_key(issue, DATE)
        self.assertEqual(sorted(key["answers"]), ["q1", "q2", "q3", "q4", "q5"])
        with self.assertRaises(AnswerKeyError):
            get_answer_key(issue, "2026-12-25")

        q1_idx = key["answers"]["q1"]["answer_index"]
        self.assertTrue(grade_answer(issue, "q1", q1_idx)["correct"])
        self.assertEqual(grade_answer(issue, "q1", q1_idx)["score"], 1)
        self.assertFalse(grade_answer(issue, "q1", (q1_idx + 1) % 4)["correct"])
        self.assertTrue(grade_answer(issue, "q2", True, date_str=DATE)["correct"])
        self.assertFalse(grade_answer(issue, "q2", False)["correct"])
        self.assertTrue(grade_answer(issue, "q4", "X")["correct"])
        self.assertFalse(grade_answer(issue, "q4", "O")["correct"])
        self.assertTrue(grade_answer(issue, "q5", 1)["correct"])
        with self.assertRaises(AnswerKeyError):
            grade_answer(issue, "q1", q1_idx, date_str="2026-12-25")

        # 문제에 정답 필드가 새면 스키마 검증이 잡는다
        leaked = json.loads(json.dumps(issue))
        leaked["quiz"]["questions"][0]["answer_index"] = 0
        self.assertTrue(any("leaks" in p for p in validate_issue(leaked)))

    def test_history_sample_exact_date_only(self):
        sample = find_history_sample(DATE)
        self.assertEqual(sample["month_day"], "12-26")
        self.assertEqual(sample["year"], 1991)
        # 같은 월·일 샘플이 없는 날은 다른 날짜 사건을 끌어오지 않고 None
        self.assertIsNone(find_history_sample("2026-06-15"))
        # 12-31에는 10-04 스푸트니크 1호 같은 다른 날짜 사건이 오면 안 된다
        self.assertIsNone(find_history_sample("2026-12-31"))
        only = [HISTORY_SAMPLES[0]]  # 01-15만 있는 풀
        self.assertIsNone(find_history_sample("2026-06-15", only))
        self.assertIs(find_history_sample("2027-01-15", only), HISTORY_SAMPLES[0])
        issue = build_draft_issue("2026-06-15", [], sources=[], history_samples=[])
        self.assertEqual(issue["sections"][3]["articles"], [])
        self.assertEqual(validate_issue(issue), [])

    def test_no_history_sample_on_unmatched_date_keeps_history_empty_and_quiz_generic(self):
        # 2026-12-31: 내장 HISTORY_SAMPLES 에 12-31 항목이 없다(예전에는 day-of-year 순환으로
        # 10-04 스푸트니크 1호가 '12월 31일 오늘'로 잘못 실렸다).
        issue = build_draft_issue("2026-12-31", [], sources=[])
        self.assertEqual(issue["date"], "2026-12-31")
        self.assertEqual(issue["sections"][3]["id"], "history")
        self.assertEqual(issue["sections"][3]["articles"], [])
        dump = json.dumps(issue, ensure_ascii=False)
        for leaked in ("스푸트니크", "1957", "역사 속 사건"):
            self.assertNotIn(leaked, dump)
        # 퀴즈는 5문제 그대로, 1·2번은 날짜·역사와 무관한 상식 문제로 채운다
        questions = issue["quiz"]["questions"]
        self.assertEqual([q["id"] for q in questions], ["q1", "q2", "q3", "q4", "q5"])
        self.assertEqual(questions[0]["type"], "multiple_choice")
        self.assertEqual(len(set(questions[0]["choices"])), 4)
        key = issue["answer_key"]["answers"]
        self.assertEqual(key["q1"]["answer"], questions[0]["choices"][key["q1"]["answer_index"]])
        self.assertEqual(key["q1"]["answer"], "서울")
        self.assertIs(key["q2"]["answer"], True)
        self.assertEqual(validate_issue(issue), [])
        # JSON 직렬화를 거쳐도 문제없이 채점된다
        self.assertTrue(grade_answer(issue, "q1", key["q1"]["answer_index"], date_str="2026-12-31")["correct"])
        self.assertFalse(grade_answer(issue, "q1", (key["q1"]["answer_index"] + 1) % 4,
                                      date_str="2026-12-31")["correct"])
        # 같은 날짜에 샘플이 있는 날(12-26)은 그대로 역사 문제를 낸다
        matched = build_draft_issue(DATE, [], sources=[])
        self.assertIn("1991", matched["quiz"]["questions"][1]["prompt"])
        self.assertEqual(len(matched["sections"][3]["articles"]), 1)

    # ------------------------------------------------------------- 매일 아재개그

    def test_daily_joke_pool_is_clean_and_unique(self):
        self.assertGreaterEqual(len(DAILY_JOKES), 31)
        questions, answers = set(), set()
        for joke in DAILY_JOKES:
            self.assertEqual(set(joke), {"question", "answer"})
            q, a = joke["question"].strip(), joke["answer"].strip()
            self.assertTrue(q and a)
            self.assertNotIn(q, questions)
            self.assertNotIn(a, answers)
            questions.add(q)
            answers.add(a)

    def test_pick_daily_joke_deterministic_and_rotates(self):
        first = pick_daily_joke(DATE)
        self.assertEqual(pick_daily_joke(DATE), first)
        self.assertIn(first, DAILY_JOKES)
        # 반환값은 사본 — 호출자가 바꿔도 풀은 그대로
        first["question"] = "바뀐 질문"
        self.assertNotIn("바뀐 질문", [j["question"] for j in DAILY_JOKES])
        expected_idx = (datetime(2026, 12, 26).timetuple().tm_yday - 1) % len(DAILY_JOKES)
        self.assertEqual(pick_daily_joke(DATE), DAILY_JOKES[expected_idx])
        # 연속한 날(연말·연초 포함)은 다른 개그, 한 바퀴 돌면 풀 전체가 나온다
        day = datetime(2026, 1, 1)
        prev = pick_daily_joke(day.strftime("%Y-%m-%d"))
        seen = {prev["question"]}
        for _ in range(400):
            day += timedelta(days=1)
            cur = pick_daily_joke(day.strftime("%Y-%m-%d"))
            self.assertNotEqual(cur["question"], prev["question"])
            seen.add(cur["question"])
            prev = cur
        self.assertEqual(seen, {j["question"] for j in DAILY_JOKES})
        with self.assertRaises((JuniorNewsError, ValueError)):
            pick_daily_joke("2026-13-01")
        with self.assertRaises(JuniorNewsError):
            pick_daily_joke("20261226")

    def test_pick_daily_joke_skips_seen_questions_and_wraps_after_pool_exhausted(self):
        start = (datetime.strptime(DATE, "%Y-%m-%d").timetuple().tm_yday - 1) % len(DAILY_JOKES)
        base = DAILY_JOKES[start]
        # 날짜 순환 자리가 이미 본 질문이면 다음 안 본 개그를 고른다
        nxt = pick_daily_joke(DATE, seen_questions=[base["question"]])
        self.assertNotEqual(nxt["question"], base["question"])
        self.assertEqual(nxt["question"], DAILY_JOKES[(start + 1) % len(DAILY_JOKES)]["question"])
        # 띄어쓰기·구두점이 달라도 정규화 비교로 건너뛴다
        spaced = base["question"].replace(" ", "  ") + "?!"
        self.assertNotEqual(pick_daily_joke(DATE, seen_questions=[spaced])["question"], base["question"])
        # 천도복숭아 개그 질문이 이미 나갔어도 유일하게 안 본 개그를 고른다
        peach = next(j for j in DAILY_JOKES if "천도복숭아" in j["answer"])
        peach_idx = DAILY_JOKES.index(peach)
        target = next((start + k) % len(DAILY_JOKES) for k in range(1, len(DAILY_JOKES))
                      if (start + k) % len(DAILY_JOKES) != peach_idx)
        all_but_one = [normalize_joke_question(j["question"])
                       for i, j in enumerate(DAILY_JOKES) if i != target]
        self.assertIn(normalize_joke_question(peach["question"]), all_but_one)
        self.assertEqual(pick_daily_joke(DATE, seen_questions=all_but_one)["question"],
                         DAILY_JOKES[target]["question"])
        # 풀을 전부 쓴 상태에서도 예외 없이 날짜 순환 자리로 새 주기를 시작한다
        all_seen = [normalize_joke_question(j["question"]) for j in DAILY_JOKES]
        self.assertEqual(pick_daily_joke(DATE, seen_questions=all_seen), DAILY_JOKES[start])

    def test_seen_joke_questions_never_repeat_within_pool_then_reset(self):
        state = {}
        seen_q = []
        day = datetime(2026, 12, 26)
        for _ in range(len(DAILY_JOKES)):
            issue = build_draft_issue(day.strftime("%Y-%m-%d"), [], sources=[],
                                      seen_joke_questions=state.get("seen_joke_questions"))
            q = issue["daily_joke"]["question"]
            self.assertNotIn(q, seen_q)
            seen_q.append(q)
            record_seen_joke(state, issue)
            day += timedelta(days=1)
        self.assertEqual(len(set(seen_q)), len(DAILY_JOKES))
        self.assertEqual(state["seen_joke_questions"], [normalize_joke_question(seen_q[-1])])  # 새 주기로 리셋
        # 같은 호를 다시 기록해도 중복으로 쌓지 않는다
        record_seen_joke(state, {"daily_joke": {"question": seen_q[-1], "answer": "x"}})
        self.assertEqual(len(state["seen_joke_questions"]), 1)

    def test_issue_carries_daily_joke_to_public_split_svg_and_pr_body(self):
        issue = build_draft_issue(DATE, [], sources=[], generated_at=kst_ts())
        self.assertEqual(issue["daily_joke"], pick_daily_joke(DATE))
        self.assertEqual(set(issue["daily_joke"]), {"question", "answer"})
        self.assertEqual(validate_issue(issue), [])
        public = split_public_issue(issue)
        self.assertEqual(public["daily_joke"], issue["daily_joke"])  # 질문·답 모두 공개 유지
        self.assertNotIn("answer_key", public)
        q = issue["daily_joke"]["question"]
        svg = render_svg_card(issue)
        texts = "".join(ET.fromstring(svg).itertext())
        self.assertIn(q, texts)
        self.assertIn("아재개그", texts)
        self.assertLessEqual(len(svg.encode("utf-8")), 200_000)
        payload = build_pr_payload(issue, repo="narcionv-dev/junior-news-web")
        self.assertIn(f"Q. {q}", payload["body"])
        self.assertLessEqual(len(payload["body"].encode("utf-8")), 1500)
        # daily_joke 누락·공백은 스키마 검증이 잡는다
        missing = json.loads(json.dumps(issue))
        del missing["daily_joke"]
        self.assertTrue(any("daily_joke" in p for p in validate_issue(missing)))
        blank = json.loads(json.dumps(issue))
        blank["daily_joke"]["answer"] = "  "
        self.assertTrue(any("daily_joke.answer" in p for p in validate_issue(blank)))

    # ------------------------------------------------------------- SVG·XSS

    def test_xss_and_xml_escape_in_svg(self):
        nasty = [{"title": "&lt;script&gt;alert(1)&lt;/script&gt;속보",
                  "link": "https://www.nasa.gov/xss/", "summary": "&quot; onload=&quot;alert(1) &lt;b&gt;굵게&lt;/b&gt;"}]
        parsed = parse_rss(rss_xml(nasty), allow_hosts=ALLOW)
        self.assertNotIn("<script>", parsed[0]["title"])
        self.assertIn("속보", parsed[0]["title"])
        items = [{"feed_id": "nasa", "category": "science", "source_name": "NASA",
                  "title": parsed[0]["title"], "link": parsed[0]["link"], "summary": parsed[0]["summary"]}]
        issue = build_draft_issue(DATE, items, sources=[{"id": "nasa", "name": "NASA",
                                                         "category": "science", "url": FEED_URL}])
        svg = render_svg_card(issue)
        self.assertNotIn("<script", svg.lower())
        self.assertNotIn('onload="', svg)
        root = ET.fromstring(svg)  # XML 로 정상 파싱 = 이스케이프 안전
        self.assertTrue(root.tag.endswith("svg"))
        texts = "".join(root.itertext())
        self.assertIn("속보", texts)

    def test_svg_size_limit_and_valid_xml(self):
        issue = build_draft_issue(DATE, [], sources=[])
        svg = render_svg_card(issue)
        self.assertLessEqual(len(svg.encode("utf-8")), 200_000)
        self.assertTrue(svg.lstrip().startswith("<?xml"))
        ET.fromstring(svg)
        with self.assertRaises(SvgSizeError):
            render_svg_card(issue, max_bytes=1024)
        with self.assertRaises(SvgSizeError):
            build_pr_payload(issue, repo="narcionv-dev/junior-news-web", svg_card="<svg>" + "a" * 200_001 + "</svg>")

    # ------------------------------------------------------------- Draft PR 페이로드

    def test_pr_payload_draft_only_and_no_main_push(self):
        issue = build_draft_issue(DATE, [GAME_ITEM], sources=[])
        svg = render_svg_card(issue)
        old_index = [{"date": "2026-12-25", "issue_no": 359, "title": "어제 신문", "url": "u"}]
        payload = build_pr_payload(issue, repo="narcionv-dev/junior-news-web", svg_card=svg,
                                   index_entries=old_index)
        self.assertIs(payload["draft"], True)
        self.assertEqual(payload["base"], "main")
        self.assertEqual(payload["head"], f"bot/junior-news-{DATE}")
        self.assertNotEqual(payload["head"], "main")
        self.assertEqual(sorted(payload["files"]), sorted([
            f"issues/{DATE}.json", "issues/index.json", f"assets/{DATE}/card.svg"]))
        issue_json = json.loads(payload["files"][f"issues/{DATE}.json"])
        raw_issue = payload["files"][f"issues/{DATE}.json"]
        self.assertNotIn("answer_key", issue_json)
        self.assertNotIn("answer_key", raw_issue)
        self.assertNotIn("explanation", raw_issue)
        self.assertEqual(payload["answer_key"]["date"], DATE)
        self.assertEqual(sorted(payload["answer_key"]["answers"]), ["q1", "q2", "q3", "q4", "q5"])
        self.assertEqual(payload["meta"]["answer_key_target"], "local_state")
        index = json.loads(payload["files"]["issues/index.json"])
        self.assertEqual([e["date"] for e in index], [DATE, "2026-12-25"])
        self.assertIn(f"?issue={DATE}", index[0]["url"])
        self.assertLessEqual(len(payload["body"].encode("utf-8")), 1500)
        # 같은 날짜를 다시 넣어도 index 중복 없음
        payload2 = build_pr_payload(issue, repo="r", index_entries=index)
        self.assertEqual([e["date"] for e in json.loads(payload2["files"]["issues/index.json"])], [DATE, "2026-12-25"])
        # 아주 긴 제목이어도 PR 본문은 1,500 B 이하
        long_issue = dict(issue, title="가" * 800)
        long_payload = build_pr_payload(long_issue, repo="r")
        self.assertLessEqual(len(long_payload["body"].encode("utf-8")), 1500)
        # main/master 로 가는 헤드 브랜치는 거부
        for bad in ("main", "MAIN", "refs/heads/main", "master", " refs/heads/master "):
            with self.assertRaises(DirectMainPushError):
                build_pr_payload(issue, repo="r", head_branch=bad)

    def test_adapter_submit_only_when_not_dry_run(self):
        adapter = FakeAdapter()
        world = FeedWorld({FEED_URL: rss_xml(NASA_ITEMS)})
        now = [kst_ts(hour=7, minute=5)]
        # 기본 dry_run: true → 어댑터를 붙여도 호출하지 않는다
        module, transport, cfg = self._module(world, now, pr_adapter=adapter,
                                              index_provider=lambda: [{"date": "2026-12-25", "title": "어제"}])
        alerts, state = module.check(cfg, {})
        self.assertEqual(adapter.calls, [])
        self.assertTrue(state["last_issue"]["dry_run"])

        # dry_run: false → 어댑터가 받는 페이로드는 항상 Draft 이고 헤드는 main 이 아니다
        now2 = [kst_ts(hour=7, minute=5)]
        module2, _, cfg2 = self._module(world, now2, cfg_extra={"dry_run": False}, pr_adapter=adapter,
                                        index_provider=lambda: [{"date": "2026-12-25", "title": "어제"}])
        alerts, state = module2.check(cfg2, {})
        self.assertEqual(len(adapter.calls), 1)
        sent = adapter.calls[0]
        self.assertIs(sent["draft"], True)
        self.assertEqual(sent["head"], f"bot/junior-news-{DATE}")
        self.assertEqual(sent["files"].keys() >= {f"issues/{DATE}.json", "issues/index.json"}, True)
        self.assertIn("Draft PR 제출", alerts[0].text)
        self.assertIn(adapter.result["url"], alerts[0].text)
        self.assertFalse(state["last_issue"]["dry_run"])
        self.assertEqual(state["last_issue"]["url"], adapter.result["url"])

    # ------------------------------------------------------------- 정답 KV 분리·금칙어·URL·발송 문구

    def test_public_issue_split_scrubs_answers_but_keeps_daily_joke(self):
        issue = build_draft_issue(DATE, [], sources=[], generated_at=kst_ts())
        # 일부러 문제 안에 정답성 필드를 섞어 넣어도 공개 사본이 모두 제거한다
        issue["quiz"]["questions"][0]["correct_index"] = 1
        issue["quiz"]["questions"][0]["explanation"] = "leak"
        issue["quiz"]["thought"]["answer"] = "leak"
        public = split_public_issue(issue)
        self.assertNotIn("answer_key", public)
        dumped = json.dumps(public, ensure_ascii=False)
        for leaked in ("correct_index", "explanation", "answer_index", "leak"):
            self.assertNotIn(leaked, dumped)
        self.assertEqual(public["daily_joke"], issue["daily_joke"])  # 아재개그는 공개 유지
        self.assertIn("answer", public["daily_joke"])
        # 원본은 변형되지 않는다
        self.assertIn("answer_key", issue)
        self.assertEqual(issue["quiz"]["questions"][0]["correct_index"], 1)
        # 공개 이슈 검증 모드: answer_key·정답 필드가 있으면 실패
        self.assertTrue(any("answer_key" in p for p in validate_issue(issue, include_answer_key=False)))
        self.assertEqual(validate_issue(split_public_issue(issue), include_answer_key=False), [])
        polluted = json.loads(json.dumps(public))
        polluted["quiz"]["questions"][1]["answer"] = True
        self.assertTrue(any("leaks" in p for p in validate_issue(polluted, include_answer_key=False)))

    def test_blocked_terms_and_school_names_filtered_and_rejected(self):
        # 설정 기반 금칙어(아이 이름)와 학교명 패턴이 든 기사는 공개 이슈에서 빠진다
        bad_name = {"feed_id": "nasa", "category": "science", "source_name": "NASA",
                    "title": "하늘이가 달에 갔대요", "link": "https://www.nasa.gov/name/", "summary": "x"}
        bad_school = {"feed_id": "nasa", "category": "science", "source_name": "NASA",
                      "title": "햇살초등학교 우주 수업", "link": "https://www.nasa.gov/school/",
                      "summary": "어린이집에서도 봤어요"}
        issue = build_draft_issue(DATE, [bad_name, bad_school], sources=[], generated_at=kst_ts(),
                                  blocked_terms=["하늘이"])
        headlines = [a["headline"] for sec in issue["sections"] for a in sec["articles"]]
        self.assertNotIn(bad_name["title"], headlines)
        self.assertNotIn(bad_school["title"], headlines)
        self.assertEqual(validate_issue(issue, blocked_terms=["하늘이"]), [])
        # 검증기가 직접 받은 이슈에서도 거부한다(기사·제목·퀴즈 프롬프트)
        polluted = json.loads(json.dumps(issue))
        polluted["sections"][1]["articles"].append(
            {"headline": "햇살초등학교 소식", "summary": "본문", "body": "본문",
             "source_urls": ["https://www.nasa.gov/ok/"], "source_name": "NASA"})
        problems = validate_issue(polluted, blocked_terms=["하늘이"])
        self.assertTrue(any("blocked content" in p and "초등학교" in p for p in problems))
        name_leak = json.loads(json.dumps(issue))
        name_leak["quiz"]["questions"][0]["prompt"] = "하늘이가 본 역사는?"
        self.assertTrue(any("하늘이" in p and "blocked" in p
                            for p in validate_issue(name_leak, blocked_terms=["하늘이"])))
        # 일반어 '중학교'가 든 고정 아재개그는 검사 대상에서 빠져 오탐이 없다
        joke_issue = json.loads(json.dumps(issue))
        joke_issue["daily_joke"] = {"question": "가장 지루한 중학교는?", "answer": "로딩 중!"}
        self.assertEqual(validate_issue(joke_issue, blocked_terms=["하늘이"]), [])
        # 일반어 '학교'는 차단하지 않는다(오탐 최소화)
        self.assertEqual(find_blocked_content("우리 학교 친구들", ["하늘이"]), [])

    def test_school_name_pattern_blocks_named_schools_not_generic_terms(self):
        # '초등학교' 같은 일반어 단독은 막지 않는다(수집률 보호)
        for text in ("초등학교 3학년이 읽기 좋은 과학 뉴스",
                     "중학교 과학 수업을 공개했어요",
                     "고등학교 진학 안내",
                     "유치원과 어린이집 돌봄 소식",
                     "우리 학교 친구들"):
            self.assertEqual(find_blocked_content(text), [], text)
        # 실제 학교명은 계속 차단한다
        for text in ("햇살초등학교 우주 수업", "서울중학교 급식", "한국고등학교 입학",
                     "꿈나무유치원 소풍", "무지개어린이집"):
            hits = find_blocked_content(text)
            self.assertTrue(any("school name pattern" in h for h in hits), text)
        # 특정 학교명은 blocked_terms 로도 차단(띄어쓰기 우회 포함, 정규화 비교)
        hits = find_blocked_content("햇살 초등학교 친구들", ["햇살초등학교"])
        self.assertTrue(any(h == "blocked term: 햇살초등학교" for h in hits), hits)

    def test_blocked_terms_config_validated(self):
        self.assertEqual(load_module_config({})["blocked_terms"], [])
        self.assertEqual(load_module_config({"blocked_terms": [" 이름 "]})["blocked_terms"], ["이름"])
        with self.assertRaises(ModuleConfigError):
            load_module_config({"blocked_terms": "이름"})
        with self.assertRaises(ModuleConfigError):
            load_module_config({"blocked_terms": ["", "이름"]})

    def test_source_url_required_for_every_article(self):
        items = [
            {"feed_id": "nasa", "category": "science", "source_name": "NASA",
             "title": NASA_ITEMS[0]["title"], "link": NASA_ITEMS[0]["link"], "summary": NASA_ITEMS[0]["summary"]},
            GAME_ITEM,
        ]
        issue = build_draft_issue(DATE, items, sources=[], generated_at=kst_ts())
        self.assertEqual(validate_issue(issue), [])
        history = issue["sections"][3]["articles"][0]
        self.assertEqual(history["source_urls"], [HISTORY_SOURCE_URL])
        self.assertTrue(is_valid_public_url(history["source_urls"][0]))

        # 개별 기사 URL 누락·잘못된 URL 은 각각 실패
        missing = json.loads(json.dumps(issue))
        missing["sections"][1]["articles"][0]["source_urls"] = []
        self.assertTrue(any("source_url" in p for p in validate_issue(missing)))
        del missing["sections"][1]["articles"][0]["source_urls"]
        self.assertTrue(any("source_url" in p for p in validate_issue(missing)))
        bad_url = json.loads(json.dumps(issue))
        bad_url["sections"][1]["articles"][0]["source_urls"] = ["javascript:alert(1)"]
        self.assertTrue(any("source_url" in p for p in validate_issue(bad_url)))
        bad_game = json.loads(json.dumps(issue))
        bad_game["game_news"]["items"][0]["source_url"] = "ftp://www.nasa.gov/x"
        self.assertTrue(any("source_url" in p for p in validate_issue(bad_game)))
        del bad_game["game_news"]["items"][0]["source_url"]
        self.assertTrue(any("source_url" in p for p in validate_issue(bad_game)))
        bad_src = json.loads(json.dumps(issue))
        bad_src["sources"] = [{"name": "NASA", "url": "not a url"}]
        self.assertTrue(any("sources" in p for p in validate_issue(bad_src)))

    def test_is_valid_public_url(self):
        self.assertTrue(is_valid_public_url("https://www.nasa.gov/feed/"))
        self.assertTrue(is_valid_public_url("http://example.com/a?b=1"))
        for bad in ("", "nasa.gov", "ftp://www.nasa.gov/x", "javascript:alert(1)",
                    "https://localhost/x", "http://127.0.0.1/x", "http://192.168.0.1/x",
                    "https://user:pw@www.nasa.gov/", "https://www.nasa.gov/a b", None, 123):
            self.assertFalse(is_valid_public_url(bad), bad)

    def test_format_dispatch_status_pending_vs_published(self):
        pending = format_dispatch_status(False, "https://narcionv-dev.github.io/junior-news-web/?issue=" + DATE,
                                        date_str=DATE)
        self.assertIn(DISPATCH_PENDING_TEXT, pending)
        self.assertIn("검수 대기", pending)
        self.assertNotIn("http", pending)
        self.assertNotIn("junior-news-web", pending)
        self.assertIn(DATE, pending)
        published = format_dispatch_status(True, "https://narcionv-dev.github.io/junior-news-web/?issue=" + DATE,
                                          date_str=DATE)
        self.assertIn("발행 완료", published)
        self.assertIn("?issue=" + DATE, published)
        self.assertNotIn(DISPATCH_PENDING_TEXT, published)
        no_url = format_dispatch_status(True, None, date_str=DATE)
        self.assertIn("발행 완료", no_url)
        self.assertNotIn("http", no_url)
        bad_url = format_dispatch_status(True, "javascript:alert(1)", date_str=DATE)
        self.assertNotIn("javascript", bad_url)

    # ------------------------------------------------------------- 설정·등록

    def test_module_disabled_by_default_and_config_example(self):
        bare = JuniorNewsModule({})
        self.assertFalse(bare.metadata.enabled_by_default)
        self.assertEqual(bare.metadata.default_interval_seconds, 600)
        self.assertFalse(bare.enabled({}))
        self.assertFalse(bare.enabled({"enabled": False}))
        self.assertTrue(bare.enabled({"enabled": True}))

        path = Path(__file__).resolve().parent / "config.example.json"
        raw = json.loads(path.read_text(encoding="utf-8"))
        block = raw["modules"]["junior_news"]
        self.assertIs(block["enabled"], False)
        self.assertEqual(block["interval_seconds"], 600)
        self.assertIs(block["dry_run"], True)
        self.assertIs(block["auto_merge"], False)
        self.assertEqual(block["image_mode"], "svg_or_telegram")
        self.assertEqual(block["backoff_seconds"], [600, 1200])
        self.assertTrue(set(block["allow_hosts"]) >= {"www.nasa.gov", "www.korea.kr",
                                                      "www.weather.go.kr", "www.kasa.go.kr"})
        for feed in block["feeds"]:
            self.assertIn(feed["url"].split("/")[2], block["allow_hosts"])
        self.assertEqual(block["blocked_terms"], [])  # 예시는 빈 목록(실제 이름/학교 금지)
        # 07:30 텔레그램 발송 설정 키 — 기본 비활성
        self.assertIs(block["dispatch_enabled"], False)
        self.assertEqual(block["dispatch_time"], "07:30")
        self.assertEqual(block["dispatch_chat_id_env"], "JUNIOR_NEWS_CHAT_ID")
        self.assertEqual(block["public_site_url"], SITE_URL)
        self.assertTrue(raw["modules"]["github_watcher"]["enabled"])  # 기존 키 무변경
        load_module_config(block)  # 예시 설정이 그대로 로드 가능

        with self.assertRaises(ModuleConfigError):
            load_module_config({"auto_merge": True})
        with self.assertRaises(ModuleConfigError):
            load_module_config({"feeds": [{"id": "x", "category": "unknown", "url": FEED_URL}]})
        with self.assertRaises(ModuleConfigError):
            load_module_config({"head_branch_prefix": "main"})

        with tempfile.TemporaryDirectory() as tmp:
            worker = Worker({}, {}, Path(tmp),
                            transport=fakes.FakeTransport(FeedWorld({}).handler),
                            now_fn=lambda: kst_ts(), resolver=fakes.public_resolver,
                            log=lambda m: None)
            self.assertIn("junior_news", worker.modules)
            self.assertNotIn("junior_news", worker.enabled_module_names())

    # ------------------------------------------------------------- 07:30 발송 연동

    def _dispatch_module(self, world, now_box, env=None, sender=None):
        calls = []

        def record(chat_id, text):
            calls.append((chat_id, text))
            return True

        transport = fakes.FakeTransport(world.handler)
        module = JuniorNewsModule(env or {}, transport=transport, now_fn=lambda: now_box[0],
                                  log=lambda m: None, resolver=fakes.public_resolver,
                                  sender=sender or record)
        return module, transport, calls

    def test_dispatch_time_decision_and_config_validation(self):
        self.assertFalse(load_module_config({})["dispatch_enabled"])
        cfg = load_module_config({"dispatch_enabled": True})
        self.assertEqual(cfg["dispatch_time"], "07:30")
        self.assertEqual(cfg["dispatch_chat_id_env"], "JUNIOR_NEWS_CHAT_ID")
        self.assertEqual(cfg["public_site_url"], SITE_URL)
        before = dispatch_decision(cfg, {}, kst_ts(hour=7, minute=29, second=59))
        self.assertFalse(before["run"])
        self.assertEqual(before["reason"], "before_dispatch_time")
        same_day = dispatch_decision(cfg, {}, kst_ts(hour=7, minute=30))
        self.assertTrue(same_day["run"])
        self.assertEqual(same_day["date"], TODAY)
        done = dispatch_decision(cfg, {"last_dispatched_date": TODAY}, kst_ts(hour=7, minute=30))
        self.assertFalse(done["run"])
        self.assertEqual(done["reason"], "already_dispatched")
        # 어제 발송 기록은 오늘을 막지 않는다 / 07:30 이후 늦게 깨어나도 오늘 1회는 보낸다
        self.assertTrue(dispatch_decision(cfg, {"last_dispatched_date": "2026-12-25"},
                                          kst_ts(hour=9, minute=0))["run"])
        self.assertEqual(load_module_config({"dispatch_time": "7:05"})["dispatch_time"], "07:05")
        for bad in ("0730", "24:00", "07:60", "aa:bb", 730):
            with self.assertRaises(ModuleConfigError):
                load_module_config({"dispatch_time": bad})
        with self.assertRaises(ModuleConfigError):
            load_module_config({"dispatch_enabled": "yes"})
        with self.assertRaises(ModuleConfigError):
            load_module_config({"dispatch_chat_id_env": "  "})
        with self.assertRaises(ModuleConfigError):
            load_module_config({"public_site_url": "http://example.com/x"})
        self.assertEqual(load_module_config({"public_site_url": SITE_URL.rstrip("/")})["public_site_url"],
                         SITE_URL)
        self.assertEqual(issue_public_url(SITE_URL.rstrip("/"), TODAY), PUBLIC_URL)

    def test_dispatch_published_sends_link_joke_summary_source_and_blocks_duplicate(self):
        world = FeedWorld({FEED_URL: rss_xml(NASA_ITEMS), PUBLIC_URL: (200, b"<html>ok</html>")})
        now = [kst_ts(hour=7, minute=5)]
        module, transport, calls = self._dispatch_module(
            world, now, env={"JUNIOR_NEWS_CHAT_ID": "-100777", "TELEGRAM_CHAT_ID": "555"})
        cfg = {"enabled": True, "feeds": FEEDS, "allow_hosts": ALLOW, "dispatch_enabled": True}
        # 07:05 초안 생성 — dry-run(공개 안 됨), 발송 시각 전이라 발송 없음
        alerts, state = module.check(cfg, {})
        self.assertEqual(len(alerts), 1)
        self.assertEqual(calls, [])
        self.assertEqual(state["last_issue"]["summary"], NASA_ITEMS[0]["title"])
        self.assertEqual(state["last_issue"]["source_url"], FEED_URL)

        # 07:30 — 공개 URL 200 OK 확인 후 링크·아재개그·요약·출처 포함 발송(1회)
        now[0] = kst_ts(hour=7, minute=30)
        alerts, state = module.check(cfg, state)
        self.assertEqual(alerts, [])
        self.assertEqual(len(calls), 1)
        chat_id, text = calls[0]
        self.assertEqual(chat_id, "-100777")
        lines = text.splitlines()
        self.assertTrue(3 <= len(lines) <= 5, text)
        self.assertIn("발행 완료", text)
        self.assertIn(PUBLIC_URL, text)
        joke = pick_daily_joke(TODAY)
        self.assertIn(joke["question"], text)
        self.assertIn(joke["answer"], text)
        self.assertIn(NASA_ITEMS[0]["title"], text)
        self.assertIn("📎 출처: " + FEED_URL, text)
        self.assertNotIn("검수 대기", text)
        self.assertNotIn("answer_key", text)
        self.assertNotIn("목성은 태양계에서 가장 큰 행성이에요", text)
        self.assertEqual(state["last_dispatched_date"], TODAY)
        self.assertTrue(state["last_dispatch"]["published"])
        self.assertEqual(state["last_dispatch"]["url"], PUBLIC_URL)
        self.assertEqual([r["url"] for r in transport.requests].count(PUBLIC_URL), 1)

        # 같은 날 다시 체크해도 중복 발송하지 않는다(공개 URL 재확인도 없음)
        now[0] = kst_ts(hour=7, minute=40)
        alerts, state = module.check(cfg, state)
        self.assertEqual(alerts, [])
        self.assertEqual(len(calls), 1)
        self.assertEqual([r["url"] for r in transport.requests].count(PUBLIC_URL), 1)

    def test_dispatch_not_published_sends_only_review_pending_one_liner(self):
        world = FeedWorld({FEED_URL: rss_xml(NASA_ITEMS), PUBLIC_URL: (404, b"not found")})
        now = [kst_ts(hour=7, minute=5)]
        module, transport, calls = self._dispatch_module(world, now, env={"JUNIOR_NEWS_CHAT_ID": "-100777"})
        cfg = {"enabled": True, "feeds": FEEDS, "allow_hosts": ALLOW, "dispatch_enabled": True}
        _alerts, state = module.check(cfg, {})
        now[0] = kst_ts(hour=7, minute=30)
        alerts, state = module.check(cfg, state)
        self.assertEqual(alerts, [])
        self.assertEqual(len(calls), 1)
        chat_id, text = calls[0]
        self.assertEqual(chat_id, "-100777")
        self.assertEqual(text, format_dispatch_status(False, None, date_str=TODAY))
        self.assertIn(DISPATCH_PENDING_TEXT, text)
        self.assertNotIn("\n", text)  # 1줄만
        self.assertNotIn("http", text)  # 링크 없음
        self.assertNotIn(pick_daily_joke(TODAY)["question"], text)
        self.assertEqual(state["last_dispatched_date"], TODAY)
        self.assertFalse(state["last_dispatch"]["published"])
        self.assertIsNone(state["last_dispatch"]["url"])

        # published=False 는 URL 을 넘겨도 링크 없는 1줄만 돌려준다
        direct = format_dispatch_message(TODAY, published=False, url=PUBLIC_URL,
                                         summary=NASA_ITEMS[0]["title"], daily_joke=pick_daily_joke(TODAY),
                                         source_urls=[FEED_URL])
        self.assertEqual(direct, format_dispatch_status(False, None, date_str=TODAY))
        self.assertNotIn("http", direct)

    def test_dispatch_chat_id_priority_and_telegram_chat_id_fallback(self):
        cfg = load_module_config({})
        self.assertEqual(resolve_dispatch_chat_id({"JUNIOR_NEWS_CHAT_ID": "-1001",
                                                   "TELEGRAM_CHAT_ID": "555"}, cfg), "-1001")
        self.assertEqual(resolve_dispatch_chat_id({"TELEGRAM_CHAT_ID": "555"}, cfg), "555")
        self.assertEqual(resolve_dispatch_chat_id({}, cfg), "")
        custom = load_module_config({"dispatch_chat_id_env": "FAMILY_CHAT"})
        self.assertEqual(resolve_dispatch_chat_id({"FAMILY_CHAT": "-2002", "JUNIOR_NEWS_CHAT_ID": "-1001",
                                                   "TELEGRAM_CHAT_ID": "555"}, custom), "-2002")
        self.assertEqual(resolve_dispatch_chat_id({"FAMILY_CHAT": "", "TELEGRAM_CHAT_ID": "555"}, custom), "555")

        # JUNIOR_NEWS_CHAT_ID 미설정 → TELEGRAM_CHAT_ID 로 폴백 발송
        world = FeedWorld({FEED_URL: rss_xml(NASA_ITEMS), PUBLIC_URL: (200, b"ok")})
        now = [kst_ts(hour=7, minute=30)]
        module, _transport, calls = self._dispatch_module(world, now, env={"TELEGRAM_CHAT_ID": "555"})
        module.check({"enabled": True, "feeds": FEEDS, "allow_hosts": ALLOW, "dispatch_enabled": True}, {})
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0], "555")

        # chat_id 가 전혀 없으면 발송하지 않고 상태도 남기지 않는다(공개 URL 확인도 안 함)
        world2 = FeedWorld({FEED_URL: rss_xml(NASA_ITEMS), PUBLIC_URL: (200, b"ok")})
        module2, transport2, calls2 = self._dispatch_module(world2, [kst_ts(hour=7, minute=30)], env={})
        _alerts, state2 = module2.check(
            {"enabled": True, "feeds": FEEDS, "allow_hosts": ALLOW, "dispatch_enabled": True}, {})
        self.assertEqual(calls2, [])
        self.assertNotIn("last_dispatched_date", state2)
        self.assertNotIn(PUBLIC_URL, [r["url"] for r in transport2.requests])

    def test_dispatch_disabled_by_default_never_sends(self):
        world = FeedWorld({FEED_URL: rss_xml(NASA_ITEMS), PUBLIC_URL: (200, b"ok")})
        now = [kst_ts(hour=7, minute=30)]
        module, transport, calls = self._dispatch_module(world, now, env={"JUNIOR_NEWS_CHAT_ID": "-100777"})
        _alerts, state = module.check({"enabled": True, "feeds": FEEDS, "allow_hosts": ALLOW}, {})
        self.assertEqual(calls, [])
        self.assertNotIn("last_dispatched_date", state)
        self.assertNotIn(PUBLIC_URL, [r["url"] for r in transport.requests])

    def test_dispatch_message_never_contains_answer_key(self):
        items = [{"feed_id": "nasa", "category": "science", "source_name": "NASA",
                  "title": NASA_ITEMS[0]["title"], "link": NASA_ITEMS[0]["link"], "summary": NASA_ITEMS[0]["summary"]}]
        sources = [{"id": "nasa", "name": "NASA", "category": "science", "url": FEED_URL, "item_count": 1}]
        issue = build_draft_issue(DATE, items, sources=sources, generated_at=kst_ts())
        text = format_dispatch_message(DATE, published=True, url=PUBLIC_URL,
                                       summary=issue["summary_lines"][0], daily_joke=issue["daily_joke"],
                                       source_urls=[FEED_URL])
        lines = text.splitlines()
        self.assertTrue(3 <= len(lines) <= 5, text)
        self.assertIn(issue["daily_joke"]["question"], text)
        self.assertIn(issue["daily_joke"]["answer"], text)
        self.assertIn(issue["summary_lines"][0], text)
        self.assertIn(PUBLIC_URL, text)
        self.assertIn(FEED_URL, text)
        self.assertNotIn("answer_key", text)
        for answer in issue["answer_key"]["answers"].values():
            explanation = str(answer.get("explanation") or "")
            if len(explanation) > 10:
                self.assertNotIn(explanation, text)
        # 출처·요약이 없어도 3줄 이상 유지
        bare = format_dispatch_message(DATE, published=True, url=PUBLIC_URL)
        self.assertTrue(3 <= len(bare.splitlines()) <= 5, bare)
        self.assertIn(pick_daily_joke(DATE)["question"], bare)

    def test_dispatch_now_manual_trigger(self):
        world = FeedWorld({PUBLIC_URL: (200, b"ok")})
        module, _transport, calls = self._dispatch_module(
            world, [kst_ts(hour=6, minute=0)], env={"JUNIOR_NEWS_CHAT_ID": "-100777"})
        # 발송 시각 전이고 dispatch_enabled 도 꺼져 있어도 수동 실행은 지금 1회 보낸다
        ok, state = module.dispatch_now({"enabled": True, "feeds": FEEDS, "allow_hosts": ALLOW}, {})
        self.assertTrue(ok)
        self.assertEqual(len(calls), 1)
        self.assertEqual(state["last_dispatched_date"], TODAY)
        # force=False 면 같은 날 중복 게이트에 걸려 다시 보내지 않는다
        ok, state = module.dispatch_now({"enabled": True}, state, force=False)
        self.assertTrue(ok)
        self.assertEqual(len(calls), 1)
        # sender 가 없으면 발송 실패로 기록
        bare = JuniorNewsModule({}, transport=fakes.FakeTransport(world.handler),
                                now_fn=lambda: kst_ts(hour=7, minute=30), log=lambda m: None,
                                resolver=fakes.public_resolver)
        ok, state = bare.dispatch_now({}, {})
        self.assertFalse(ok)
        self.assertNotIn("last_dispatched_date", state)

    # ------------------------------------------------------------- 보안 보완

    def test_blocked_terms_normalization_blocks_spacing_and_punctuation_bypass(self):
        for variant in ("하 늘이", "하.늘이", "하! 늘_이", "하\u200b늘이", "하- 늘/이"):
            hits = find_blocked_content(variant, ["하늘이"])
            self.assertTrue(any("blocked term" in h for h in hits), variant)
        # 대소문자·구두점 우회도 막는다
        self.assertTrue(find_blocked_content("S.K.Y 뉴스", ["sky"]))
        self.assertTrue(find_blocked_content({"title": "하늘, 이가 달에 갔대요"}, ["하늘이"]))
        # 정규화하면 빈 문자열이 되는 기호만 든 금칙어는 아무것도 막지 않는다
        self.assertEqual(find_blocked_content("정상 기사", ["!!!"]), [])
        # 기존 동작(일반어 '학교'는 차단하지 않음)은 그대로
        self.assertEqual(find_blocked_content("우리 학교 친구들", ["하늘이"]), [])

        spaced = {"feed_id": "nasa", "category": "science", "source_name": "NASA",
                  "title": "하 늘이가 달에 갔대요", "link": "https://www.nasa.gov/name/", "summary": "x"}
        issue = build_draft_issue(DATE, [spaced], sources=[], generated_at=kst_ts(), blocked_terms=["하늘이"])
        headlines = [a["headline"] for sec in issue["sections"] for a in sec["articles"]]
        self.assertNotIn(spaced["title"], headlines)
        polluted = json.loads(json.dumps(issue))
        polluted["quiz"]["questions"][0]["prompt"] = "하 늘이가 본 역사는?"
        self.assertTrue(any("blocked" in p for p in validate_issue(polluted, blocked_terms=["하늘이"])))

    def test_record_failure_redacts_secrets_with_secret_redactor(self):
        secret = "ghp_abcdefghijklmnopqrstuvwxyz0123456789"
        env_secret = "very-secret-env-token-123456"

        def handler(method, url, headers, body, timeout):
            raise SecurityError(f"boom {secret} {env_secret} Authorization: Bearer topsecretvalue")

        now = [kst_ts(hour=7, minute=0)]
        module = JuniorNewsModule({"JUNIOR_NEWS_API_TOKEN": env_secret},
                                  transport=fakes.FakeTransport(handler), now_fn=lambda: now[0],
                                  log=lambda m: None, resolver=fakes.public_resolver)
        alerts, state = module.check({"enabled": True, "feeds": FEEDS, "allow_hosts": ALLOW}, {})
        self.assertEqual(len(alerts), 1)
        error = state["last_error"]["error"]
        for leaked in (secret, env_secret, "topsecretvalue"):
            self.assertNotIn(leaked, error)
            self.assertNotIn(leaked, alerts[0].text)
        self.assertIn("***", error)

    def test_parse_rss_rejects_external_dtd_reference(self):
        with self.assertRaises(XmlSafetyError):
            parse_rss(b'<!DOCTYPE rss SYSTEM "http://www.nasa.gov/x.dtd"><rss version="2.0"><channel/></rss>',
                      allow_hosts=ALLOW)
        with self.assertRaises(XmlSafetyError):
            parse_rss(b'<!DOCTYPE rss PUBLIC "-//Netscape//DTD//EN" "http://www.nasa.gov/x.dtd">'
                      b'<rss version="2.0"><channel/></rss>', allow_hosts=ALLOW)
        # 내부 서브셋·외부 DTD 가 없는 평범한 DOCTYPE 는 허용
        plain = (b'<!DOCTYPE rss><rss version="2.0"><channel><item><title>ok</title>'
                 b'<link>https://www.nasa.gov/ok/</link></item></channel></rss>')
        self.assertEqual(len(parse_rss(plain, allow_hosts=ALLOW)), 1)

    def test_worker_sender_wiring_uses_telegram_bot_with_target_chat(self):
        sent = []

        def handler(method, url, headers, body, timeout):
            sent.append({"method": method, "url": url, "body": body})
            return fakes.json_response({"ok": True, "result": {"message_id": 1}})

        with tempfile.TemporaryDirectory() as tmp:
            env = {"TELEGRAM_BOT_TOKEN": TOKEN, "TELEGRAM_CHAT_ID": "555000",
                   "JUNIOR_NEWS_CHAT_ID": "-100999"}
            worker = Worker({}, env, Path(tmp), transport=fakes.FakeTransport(handler),
                            now_fn=lambda: kst_ts(), resolver=fakes.public_resolver, log=lambda m: None)
            module = worker.modules["junior_news"]
            self.assertTrue(callable(module.sender))
            self.assertEqual(resolve_dispatch_chat_id(module.env, load_module_config({})), "-100999")
            self.assertTrue(module.sender("-100999", "hello"))
            self.assertEqual(sent[-1]["method"], "POST")
            self.assertIn("/sendMessage", sent[-1]["url"])
            self.assertEqual(sent[-1]["body"]["chat_id"], "-100999")
            self.assertEqual(sent[-1]["body"]["text"], "hello")

            # JUNIOR_NEWS_CHAT_ID 미설정 → TELEGRAM_CHAT_ID 폴백
            env2 = {"TELEGRAM_BOT_TOKEN": TOKEN, "TELEGRAM_CHAT_ID": "555000"}
            with tempfile.TemporaryDirectory() as tmp2:
                worker2 = Worker({}, env2, Path(tmp2), transport=fakes.FakeTransport(handler),
                                 now_fn=lambda: kst_ts(), resolver=fakes.public_resolver, log=lambda m: None)
                module2 = worker2.modules["junior_news"]
                self.assertEqual(resolve_dispatch_chat_id(module2.env, load_module_config({})), "555000")
                self.assertTrue(module2.sender("555000", "hi"))
                self.assertEqual(sent[-1]["body"]["chat_id"], "555000")
    # ------------------------------------------------------------- 일요일 주간 복습 퀴즈

    def test_is_sunday_and_review_window(self):
        self.assertTrue(is_sunday(SUNDAY))
        self.assertFalse(is_sunday(DATE))
        self.assertFalse(is_sunday("2026-12-21"))  # 월요일
        self.assertFalse(is_sunday("2026-12-28"))
        for bad in ("bad-date", "", None, 20261227):
            self.assertFalse(is_sunday(bad))
        self.assertEqual(sunday_review_window(SUNDAY), ("2026-12-21", "2026-12-26"))
        with self.assertRaises(JuniorNewsError):
            sunday_review_window("bad")

    def test_sunday_review_quiz_selects_important_unique_items(self):
        recent = sunday_recent_issues() + [
            {"date": "2026-12-24", "headline": "NASA, 달 탐사선 새 사진 공개",
             "summary": "같은 제목 중복", "source_url": "https://www.nasa.gov/dup-title/"},
            {"date": "2026-12-23", "headline": "다른 제목이지만 같은 출처 URL",
             "summary": "같은 URL 중복", "source_url": "https://www.nasa.gov/mars-weather/"},
            {"date": "2026-12-20", "headline": "지난주 일요일 기사",
             "summary": "복습 범위 밖", "source_url": "https://www.nasa.gov/old/"},
            {"date": "2026-12-25", "headline": "햇살초등학교 소식",
             "summary": "학교명 패턴", "source_url": "https://www.nasa.gov/school/"},
            {"date": "2026-12-24", "headline": "점심 메뉴 안내",
             "summary": "오늘의 점심", "topic": "생활", "source_url": "https://www.nasa.gov/lunch/"},
        ]
        quiz, key = build_sunday_review_quiz(SUNDAY, recent)
        self.assertEqual(quiz["generator"], SUNDAY_REVIEW_EDITION)
        questions = quiz["questions"]
        self.assertTrue(3 <= len(questions) <= 5, len(questions))
        self.assertEqual([q["id"] for q in questions], [f"q{i + 1}" for i in range(len(questions))])
        self.assertEqual(sorted(key["answers"]), [q["id"] for q in questions])
        self.assertEqual(key["date"], SUNDAY)
        self.assertEqual(key["edition"], SUNDAY_REVIEW_EDITION)
        # 중복·범위 밖·금칙어(학교명) 항목은 빠지고, 중요한 항목은 뽑힌다
        dumped = json.dumps({"quiz": quiz, "key": key}, ensure_ascii=False)
        for excluded in ("같은 제목 중복", "다른 제목이지만 같은 출처 URL", "지난주 일요일 기사",
                         "햇살초등학교", "점심 메뉴 안내"):
            self.assertNotIn(excluded, dumped)
        answers = [a["answer"] for a in key["answers"].values() if isinstance(a["answer"], str)]
        self.assertEqual(len(answers), len(set(answers)))  # 같은 문제 중복 없음
        # 중요한 항목은 OX 문제 본문(또는 보기)으로 실제 출제에 들어간다
        self.assertIn("인류 최초 달 기지 설계 발표", json.dumps(quiz, ensure_ascii=False))
        # 문제에는 정답성 필드가 없고, 객관식 4개 보기·OX가 스키마에 맞는다
        for q in questions:
            for forbidden in ("answer", "answer_index", "explanation", "correct_index"):
                self.assertNotIn(forbidden, q)
            if q["type"] == "multiple_choice":
                self.assertEqual(len(q["choices"]), 4)
                self.assertEqual(len(set(q["choices"])), 4)
                self.assertIn(key["answers"][q["id"]]["answer"], q["choices"])
            else:
                self.assertEqual(q["type"], "ox")
        # 서버 재채점도 그대로 동작한다
        doc = {"date": SUNDAY, "quiz": quiz, "answer_key": key}
        self.assertEqual(questions[0]["type"], "multiple_choice")
        self.assertTrue(grade_answer(doc, "q1", key["answers"]["q1"]["answer_index"])["correct"])
        self.assertFalse(grade_answer(doc, "q1", (key["answers"]["q1"]["answer_index"] + 1) % 4)["correct"])
        if len(questions) > 1:
            self.assertEqual(questions[1]["type"], "ox")
            self.assertTrue(grade_answer(doc, "q2", "O")["correct"])
            self.assertFalse(grade_answer(doc, "q2", "X")["correct"])
        # 이슈로 만들어도 일요일 특별판 스키마 검증을 통과한다
        issue = build_draft_issue(SUNDAY, [], sources=[], recent_issues=recent, generated_at=kst_ts(day=27))
        self.assertEqual(issue["edition"], SUNDAY_REVIEW_EDITION)
        self.assertIs(issue["sunday_review"], True)
        self.assertEqual(validate_issue(issue), [])
        public = split_public_issue(issue)
        self.assertEqual(validate_issue(public, include_answer_key=False), [])

    def test_sunday_review_quiz_short_history_and_zero_fallback(self):
        recent = sunday_recent_issues()
        quiz_two, key_two = build_sunday_review_quiz(SUNDAY, recent[:2])
        self.assertEqual(quiz_two["generator"], SUNDAY_REVIEW_EDITION)
        self.assertEqual([q["id"] for q in quiz_two["questions"]], ["q1", "q2"])  # 있는 만큼만
        self.assertEqual(sorted(key_two["answers"]), ["q1", "q2"])
        issue_two = build_draft_issue(SUNDAY, [], sources=[], recent_issues=recent[:2], generated_at=kst_ts(day=27))
        self.assertEqual(len(issue_two["quiz"]["questions"]), 2)
        self.assertEqual(validate_issue(issue_two), [])

        # 이력이 0건이면 기존 일반 일일 퀴즈(5문제)로 폴백
        for empty in (None, [], [{"date": "2026-12-20", "headline": "범위 밖"}], [{"date": "bad", "headline": "x"}]):
            quiz, key = build_sunday_review_quiz(SUNDAY, empty)
            self.assertEqual(quiz["generator"], "draft_template")
            self.assertEqual([q["id"] for q in quiz["questions"]], ["q1", "q2", "q3", "q4", "q5"])
            self.assertEqual(sorted(key["answers"]), ["q1", "q2", "q3", "q4", "q5"])
        issue_zero = build_draft_issue(SUNDAY, [], sources=[], recent_issues=[], generated_at=kst_ts(day=27))
        self.assertNotIn("edition", issue_zero)
        self.assertEqual(issue_zero["quiz"]["generator"], "draft_template")
        self.assertEqual(validate_issue(issue_zero), [])

        # 일요일이 아니면 히스토리가 있어도 활성화되지 않는다
        quiz_sat, _ = build_sunday_review_quiz(DATE, recent)
        self.assertEqual(quiz_sat["generator"], "draft_template")
        issue_sat = build_draft_issue(DATE, [], sources=[], recent_issues=recent, generated_at=kst_ts())
        self.assertNotIn("edition", issue_sat)
        self.assertEqual(issue_sat["quiz"]["generator"], "draft_template")
        # 일요일이 아닌 날에 edition 이 붙으면 검증기가 거부한다
        bogus = json.loads(json.dumps(issue_sat))
        bogus["edition"] = SUNDAY_REVIEW_EDITION
        self.assertTrue(any("only allowed on Sunday" in p for p in validate_issue(bogus)))

    def test_sunday_review_public_json_pr_and_telegram_never_leak_answers(self):
        items = [{"feed_id": "nasa", "category": "science", "source_name": "NASA",
                  "title": NASA_ITEMS[0]["title"], "link": NASA_ITEMS[0]["link"],
                  "summary": NASA_ITEMS[0]["summary"]}]
        sources = [{"id": "nasa", "name": "NASA", "category": "science", "url": FEED_URL, "item_count": 1}]
        issue = build_draft_issue(SUNDAY, items, sources=sources, recent_issues=sunday_recent_issues(),
                                  generated_at=kst_ts(day=27))
        self.assertEqual(issue["edition"], SUNDAY_REVIEW_EDITION)
        self.assertEqual(validate_issue(issue), [])
        public = split_public_issue(issue)
        self.assertNotIn("answer_key", public)
        public_dump = json.dumps(public, ensure_ascii=False)
        for leaked in ("answer_key", "answer_index", "explanation"):
            self.assertNotIn(leaked, public_dump)
        self.assertEqual(validate_issue(public, include_answer_key=False), [])

        svg = render_svg_card(public)
        payload = build_pr_payload(issue, repo="narcionv-dev/junior-news-web", svg_card=svg)
        issue_file = payload["files"][f"issues/{SUNDAY}.json"]
        issue_json = json.loads(issue_file)
        self.assertEqual(issue_json["edition"], SUNDAY_REVIEW_EDITION)
        for leaked in ("answer_key", "answer_index", "explanation"):
            self.assertNotIn(leaked, issue_file)
        # PR 본문에도 answer_key·정답·해설이 들어가지 않는다
        body = payload["body"]
        self.assertNotIn("answer_key", body)
        self.assertNotIn("answer_index", body)
        self.assertNotIn("explanation", body)
        for answer in issue["answer_key"]["answers"].values():
            explanation = str(answer.get("explanation") or "")
            if len(explanation) > 10:
                self.assertNotIn(explanation, body)
            if isinstance(answer.get("answer"), str) and len(answer["answer"]) > 10:
                self.assertNotIn(answer["answer"], body)
        self.assertLessEqual(len(body.encode("utf-8")), 1500)
        self.assertEqual(payload["answer_key"]["date"], SUNDAY)
        self.assertEqual(sorted(payload["answer_key"]["answers"]),
                         [q["id"] for q in issue["quiz"]["questions"]])
        self.assertEqual(payload["meta"]["answer_key_target"], "local_state")

        text = format_dispatch_message(SUNDAY, published=True, url=SUNDAY_PUBLIC_URL,
                                       summary=issue["summary_lines"][0], daily_joke=issue["daily_joke"],
                                       source_urls=[FEED_URL], issue=issue)
        lines = text.splitlines()
        self.assertEqual(lines[0], SUNDAY_HEADER)
        self.assertTrue(3 <= len(lines) <= 5, text)
        self.assertNotIn("answer_key", text)
        self.assertNotIn("answer_index", text)
        for answer in issue["answer_key"]["answers"].values():
            explanation = str(answer.get("explanation") or "")
            if len(explanation) > 10:
                self.assertNotIn(explanation, text)

    def test_sunday_dispatch_header_differs_from_weekday(self):
        joke = pick_daily_joke(SUNDAY)
        sunday_special = format_dispatch_message(
            SUNDAY, published=True, url=SUNDAY_PUBLIC_URL, summary="지난주 복습 요약",
            daily_joke=joke, source_urls=[FEED_URL], issue={"edition": SUNDAY_REVIEW_EDITION})
        lines = sunday_special.splitlines()
        self.assertEqual(lines[0], "🏆 주니어 오늘 신문 2026-12-27 — 일요일 주간 복습 퀴즈 특별판!")
        self.assertTrue(lines[1].startswith("📰 주니어 오늘 신문 2026-12-27 — 발행 완료!"))
        self.assertIn(SUNDAY_PUBLIC_URL, sunday_special)
        self.assertIn(joke["question"], sunday_special)
        # sunday_review 플래그만 있어도 같은 헤더
        by_flag = format_dispatch_message(SUNDAY, published=True, url=SUNDAY_PUBLIC_URL,
                                          sunday_review=True)
        self.assertEqual(by_flag.splitlines()[0], SUNDAY_HEADER)
        by_edition_kw = format_dispatch_message(SUNDAY, published=True, url=SUNDAY_PUBLIC_URL,
                                                edition=SUNDAY_REVIEW_EDITION)
        self.assertEqual(by_edition_kw.splitlines()[0], SUNDAY_HEADER)
        # 검수 대기 일요일 특별판도 헤더 + 링크 없는 1줄 안내
        pending = format_dispatch_message(SUNDAY, published=False, url=SUNDAY_PUBLIC_URL,
                                          issue={"edition": SUNDAY_REVIEW_EDITION})
        pending_lines = pending.splitlines()
        self.assertEqual(pending_lines[0], SUNDAY_HEADER)
        self.assertIn(DISPATCH_PENDING_TEXT, pending_lines[1])
        self.assertNotIn("http", pending)

        # 평일·토요일 포맷은 100% 그대로 (헤더 없음)
        weekday_msg = format_dispatch_message(DATE, published=True, url=PUBLIC_URL,
                                              summary="주말 요약", daily_joke=pick_daily_joke(DATE),
                                              source_urls=[FEED_URL])
        self.assertEqual(weekday_msg.splitlines()[0], format_dispatch_status(True, PUBLIC_URL, date_str=DATE))
        self.assertNotIn("🏆", weekday_msg)
        self.assertNotIn("일요일 주간 복습", weekday_msg)
        # 토요일 날짜에 edition 플래그가 붙어도 일요일이 아니면 헤더 없음
        sat_flagged = format_dispatch_message(DATE, published=True, url=PUBLIC_URL, summary="주말 요약",
                                              daily_joke=pick_daily_joke(DATE), source_urls=[FEED_URL],
                                              issue={"edition": SUNDAY_REVIEW_EDITION})
        self.assertEqual(sat_flagged, weekday_msg)
        # 일요일이라도 edition/플래그가 없으면 기존 일반 포맷
        sunday_plain = format_dispatch_message(SUNDAY, published=True, url=SUNDAY_PUBLIC_URL)
        self.assertNotIn("🏆", sunday_plain)
        self.assertTrue(sunday_plain.startswith("📰 "))

    def test_sunday_review_module_flow_dispatch_and_no_live_worker_lock(self):
        world = FeedWorld({FEED_URL: rss_xml(NASA_ITEMS), SUNDAY_PUBLIC_URL: (200, b"<html>ok</html>")})
        now = [kst_ts(day=27, hour=7, minute=5)]
        adapter = FakeAdapter()
        calls = []

        def record(chat_id, text):
            calls.append((chat_id, text))
            return True

        transport = fakes.FakeTransport(world.handler)
        module = JuniorNewsModule({"JUNIOR_NEWS_CHAT_ID": "-100777"}, transport=transport,
                                  now_fn=lambda: now[0], log=lambda m: None,
                                  resolver=fakes.public_resolver, pr_adapter=adapter, sender=record)
        cfg = {"enabled": True, "feeds": FEEDS, "allow_hosts": ALLOW, "dry_run": False,
               "dispatch_enabled": True}

        live_lock = Path(__file__).resolve().parent / "worker.lock"
        live_before = (live_lock.exists(),
                       live_lock.read_text(encoding="utf-8") if live_lock.exists() else None)
        with tempfile.TemporaryDirectory() as tmp:
            tmp_lock = Path(tmp) / "worker.lock"
            tmp_lock.write_text("424242", encoding="utf-8")
            state = {"version": 1, "recent_issues": sunday_recent_issues()}
            alerts, state = module.check(cfg, state)
            self.assertEqual(len(alerts), 1)
            self.assertEqual(len(adapter.calls), 1)
            payload = adapter.calls[0]
            issue_file = payload["files"][f"issues/{SUNDAY}.json"]
            issue_json = json.loads(issue_file)
            self.assertEqual(issue_json["edition"], SUNDAY_REVIEW_EDITION)
            self.assertIs(issue_json["sunday_review"], True)
            questions = issue_json["quiz"]["questions"]
            self.assertTrue(3 <= len(questions) <= 5)
            self.assertEqual([q["id"] for q in questions], [f"q{i + 1}" for i in range(len(questions))])
            self.assertNotIn("answer_key", issue_file)
            self.assertNotIn("explanation", issue_file)
            self.assertEqual(sorted(payload["answer_key"]["answers"]), [q["id"] for q in questions])
            self.assertEqual(state["last_issue"]["edition"], SUNDAY_REVIEW_EDITION)
            self.assertIs(state["last_issue"]["sunday_review"], True)
            # state.recent_issues 에는 공개 요약만 남는다(정답·해설 없음)
            recent_dump = json.dumps(state["recent_issues"], ensure_ascii=False)
            self.assertEqual(state["recent_issues"][-1]["date"], SUNDAY)
            for leaked in ("answer_key", "answer_index", "explanation"):
                self.assertNotIn(leaked, recent_dump)
            # 07:30 가족방 발송 — 일요일 특별판 헤더 + 링크, 정답지 없음
            now[0] = kst_ts(day=27, hour=7, minute=30)
            alerts, state = module.check(cfg, state)
            self.assertEqual(alerts, [])
            self.assertEqual(len(calls), 1)
            chat_id, text = calls[0]
            self.assertEqual(chat_id, "-100777")
            self.assertEqual(text.splitlines()[0], SUNDAY_HEADER)
            self.assertIn(SUNDAY_PUBLIC_URL, text)
            self.assertIn("발행 완료", text)
            self.assertNotIn("answer_key", text)
            self.assertEqual(state["last_dispatched_date"], SUNDAY)
            self.assertEqual(tmp_lock.read_text(encoding="utf-8"), "424242")
        # 라이브 worker.lock 은 존재·내용 그대로, 테스트가 새로 만들지 않는다
        live_after = (live_lock.exists(),
                      live_lock.read_text(encoding="utf-8") if live_lock.exists() else None)
        self.assertEqual(live_before, live_after)
    # ------------------------------------------------------------- 날짜 간 중복 차단·피드 확장

    def _dedup_module(self, world, now_box, adapter, cfg_extra=None):
        transport = fakes.FakeTransport(world.handler)
        module = JuniorNewsModule({}, transport=transport, now_fn=lambda: now_box[0],
                                  log=lambda m: None, resolver=fakes.public_resolver,
                                  pr_adapter=adapter)
        cfg = {"enabled": True, "feeds": [FEEDS[0], DONGA_FEED], "allow_hosts": DONGA_ALLOW,
               "dry_run": False}
        if cfg_extra:
            cfg.update(cfg_extra)
        return module, cfg

    def _issue_from_adapter(self, adapter, date_str=TODAY):
        return json.loads(adapter.calls[-1]["files"][f"issues/{date_str}.json"])

    def test_seen_url_and_title_dedup_skips_nasa_and_fills_from_next_feed(self):
        # NASA 1번 기사는 어제 그대로(URL 일치), 2번 기사는 링크만 다르고 제목이 같은 재전송(제목 일치)
        nasa_feed = rss_xml([
            NASA_ITEMS[0],
            {"title": "  화성 로버가,  아침 온도를 쟀다! ", "link": "https://www.nasa.gov/mars-weather/?utm=1",
             "summary": NASA_ITEMS[1]["summary"]},
        ])
        world = FeedWorld({FEED_URL: nasa_feed, DONGA_FEED_URL: rss_xml(DONGA_ITEMS)})
        now = [kst_ts(hour=7, minute=5)]
        adapter = FakeAdapter()
        module, cfg = self._dedup_module(world, now, adapter)
        state = {
            "seen_article_urls": [NASA_ITEMS[0]["link"]],
            "seen_article_titles": [normalize_article_title(NASA_ITEMS[1]["title"])],
        }
        alerts, state = module.check(cfg, state)
        self.assertEqual(len(alerts), 1)
        self.assertEqual(len(adapter.calls), 1)
        issue = self._issue_from_adapter(adapter)
        self.assertNotIn("no_new_articles", issue)
        sections = {s["id"]: s["articles"] for s in issue["sections"]}
        self.assertEqual(sections["science"], [])  # 어제 나간 NASA 기사는 재탕하지 않는다
        self.assertEqual([a["source_urls"][0] for a in sections["society"]],
                         [i["link"] for i in DONGA_ITEMS])  # 2번 어린이 피드로 오늘 호를 채움
        self.assertEqual([s["id"] for s in issue["sources"]], ["kids_donga"])
        self.assertNotIn("nasa.gov", json.dumps(issue, ensure_ascii=False))
        # 발행 성공 후 오늘 채택한 기사만 seen 에 추가(기존 기록 유지)
        self.assertEqual(state["seen_article_urls"],
                         [NASA_ITEMS[0]["link"]] + [i["link"] for i in DONGA_ITEMS])
        self.assertEqual(state["seen_article_titles"],
                         [normalize_article_title(NASA_ITEMS[1]["title"])]
                         + [normalize_article_title(i["title"]) for i in DONGA_ITEMS])
        self.assertIs(state["last_issue"]["no_new_articles"], False)
        self.assertIs(state["history"][-1]["no_new_articles"], False)

    def test_partial_new_articles_keep_feed_order_and_fill_from_next_feed(self):
        world = FeedWorld({FEED_URL: rss_xml(NASA_ITEMS), DONGA_FEED_URL: rss_xml(DONGA_ITEMS)})
        now = [kst_ts(hour=7, minute=5)]
        adapter = FakeAdapter()
        module, cfg = self._dedup_module(world, now, adapter)
        state = {"seen_article_urls": [NASA_ITEMS[0]["link"]],
                 "seen_article_titles": [normalize_article_title(NASA_ITEMS[0]["title"])]}
        alerts, state = module.check(cfg, state)
        self.assertEqual(len(alerts), 1)
        issue = self._issue_from_adapter(adapter)
        sections = {s["id"]: s["articles"] for s in issue["sections"]}
        self.assertEqual([a["source_urls"][0] for a in sections["science"]], [NASA_ITEMS[1]["link"]])
        self.assertEqual([a["source_urls"][0] for a in sections["society"]],
                         [i["link"] for i in DONGA_ITEMS])
        self.assertEqual([s["id"] for s in issue["sources"]], ["nasa", "kids_donga"])
        # seen 기록은 공개 이슈 섹션 순서(사회→과학)를 따른다
        self.assertEqual(state["seen_article_urls"][-3:],
                         [i["link"] for i in DONGA_ITEMS] + [NASA_ITEMS[1]["link"]])

    def test_seen_article_urls_and_titles_cap_at_200(self):
        items = [{"feed_id": "nasa", "category": "science", "source_name": "NASA",
                  "title": f"우주 기사 {i}", "link": f"https://www.nasa.gov/news/{i}/",
                  "summary": "내용"} for i in range(250)]
        state = {}
        record_seen_articles(state, build_draft_issue(DATE, items[:120], sources=[]))
        self.assertEqual(len(state["seen_article_urls"]), 120)
        record_seen_articles(state, build_draft_issue(DATE, items[120:], sources=[]))
        self.assertEqual(len(state["seen_article_urls"]), MAX_SEEN_ARTICLES)
        self.assertEqual(len(state["seen_article_titles"]), MAX_SEEN_ARTICLES)
        self.assertEqual(MAX_SEEN_ARTICLES, 200)
        self.assertEqual(state["seen_article_urls"][0], "https://www.nasa.gov/news/50/")  # 오래된 것부터 버림
        self.assertEqual(state["seen_article_urls"][-1], "https://www.nasa.gov/news/249/")
        self.assertEqual(len(set(state["seen_article_urls"])), 200)  # 중복 없음
        self.assertNotIn(normalize_article_title("우주 기사 0"), state["seen_article_titles"])
        self.assertIn(normalize_article_title("우주 기사 249"), state["seen_article_titles"])
        self.assertNotIn(HISTORY_SOURCE_URL, state["seen_article_urls"])  # 내장 역사 샘플은 미기록

    def test_seen_not_recorded_on_publish_failure_then_retry_records(self):
        world = FeedWorld({FEED_URL: rss_xml(NASA_ITEMS)})
        now = [kst_ts(hour=7, minute=0)]
        raising = RaisingAdapter()
        module, cfg = self._dedup_module(world, now, raising,
                                         cfg_extra={"feeds": [FEEDS[0]], "allow_hosts": ALLOW})
        before = {"seen_article_urls": ["https://www.nasa.gov/old/"],
                  "seen_article_titles": [normalize_article_title("예전 기사")]}
        alerts, state = module.check(cfg, dict(before))
        self.assertEqual(len(alerts), 1)
        self.assertIn("발행 실패", alerts[0].text)
        self.assertEqual(raising.calls, 1)
        self.assertNotIn("last_issue_date", state)
        self.assertEqual(state["seen_article_urls"], before["seen_article_urls"])
        self.assertEqual(state["seen_article_titles"], before["seen_article_titles"])
        # 백오프 뒤 재시도 성공 → 이제야 오늘 채택 기사를 seen 에 기록
        adapter = FakeAdapter()
        module.pr_adapter = adapter
        now[0] = kst_ts(hour=7, minute=10)
        alerts, state = module.check(cfg, state)
        self.assertEqual(len(alerts), 1)
        self.assertIn("초안 준비 완료", alerts[0].text)
        self.assertEqual(len(adapter.calls), 1)
        self.assertEqual(state["seen_article_urls"],
                         ["https://www.nasa.gov/old/"] + [i["link"] for i in NASA_ITEMS])
        self.assertIn(normalize_article_title("예전 기사"), state["seen_article_titles"])
        self.assertEqual(state["last_issue_date"], TODAY)

    def test_all_feeds_seen_falls_back_with_no_new_articles_without_reprint(self):
        world = FeedWorld({FEED_URL: rss_xml(NASA_ITEMS), DONGA_FEED_URL: rss_xml(DONGA_ITEMS)})
        now = [kst_ts(hour=7, minute=5)]
        adapter = FakeAdapter()
        module, cfg = self._dedup_module(world, now, adapter)
        all_items = NASA_ITEMS + DONGA_ITEMS
        state = {
            "seen_article_urls": [i["link"] for i in all_items],
            "seen_article_titles": [normalize_article_title(i["title"]) for i in all_items],
        }
        alerts, state = module.check(cfg, state)
        self.assertEqual(len(alerts), 1)
        self.assertIn("새 기사 없음", alerts[0].text)
        self.assertIs(alerts[0].meta["no_new_articles"], True)
        issue = self._issue_from_adapter(adapter)
        self.assertIs(issue["no_new_articles"], True)
        sections = {s["id"]: s["articles"] for s in issue["sections"]}
        self.assertEqual(sections["science"], [])
        self.assertEqual(sections["society"], [])
        self.assertEqual(len(sections["history"]), 1)  # 역사·상식 코너는 유지
        self.assertTrue(issue["daily_joke"]["question"])  # 아재개그도 유지
        self.assertEqual(len(issue["quiz"]["questions"]), 5)
        self.assertEqual(issue["sources"], [])
        self.assertEqual(validate_issue(issue, include_answer_key=False), [])
        self.assertIs(state["last_issue"]["no_new_articles"], True)
        self.assertEqual(state["seen_article_urls"], [i["link"] for i in all_items])  # seen 불변
        self.assertEqual(len(state["seen_article_titles"]), len(all_items))
        self.assertEqual(state["last_issue_date"], TODAY)

    def test_game_feed_populates_game_news_dedupes_and_filters_adult_games(self):
        game_feed_url = "https://www.nintendolife.com/feeds/news"
        game_feed = {"id": "nintendolife", "name": "Nintendo Life", "category": "game",
                     "url": game_feed_url}
        allow = ["www.nasa.gov", "www.nintendolife.com"]
        good = {"title": "Professor Layton new update", "link": "https://www.nintendolife.com/news/layton",
                "summary": "Puzzle fun for kids"}
        adult = {"title": "GTA 6 new trailer", "link": "https://www.nintendolife.com/news/gta6",
                 "summary": "Grand Theft Auto returns"}
        world = FeedWorld({game_feed_url: rss_xml([good, adult])})
        items, sources, errors = collect_feeds(
            [game_feed], allow_hosts=allow, transport=fakes.FakeTransport(world.handler),
            resolver=fakes.public_resolver)
        self.assertEqual(errors, [])
        self.assertEqual([i["category"] for i in items], ["game", "game"])
        issue = build_draft_issue(DATE, items, sources=sources)
        self.assertEqual([it["headline"] for it in issue["game_news"]["items"]], [good["title"]])
        self.assertEqual(issue["game_news"]["items"][0]["source_url"], good["link"])
        self.assertEqual(validate_issue(issue), [])
        # 발행 성공 시 게임 기사 URL·제목도 seen 에 남아 다음 날 재탕하지 않는다
        state = {}
        record_seen_articles(state, issue)
        self.assertIn(good["link"], state["seen_article_urls"])
        self.assertIn(normalize_article_title(good["title"]), state["seen_article_titles"])
        fresh = filter_unseen_items(
            [{"feed_id": "nintendolife", "category": "game", "title": good["title"],
              "link": good["link"], "summary": ""}],
            state["seen_article_urls"], state["seen_article_titles"])
        self.assertEqual(fresh, [])

    def test_runner_publishes_game_news_alongside_main_articles_and_records_joke(self):
        game_feed_url = "https://www.nintendolife.com/feeds/news"
        game_feed = {"id": "nintendolife", "name": "Nintendo Life", "category": "game",
                     "url": game_feed_url}
        nasa5 = [{"title": f"우주 기사 {i}", "link": f"https://www.nasa.gov/space/{i}/", "summary": "우주"}
                 for i in range(5)]
        game_items = [{"title": "Professor Layton 새 업데이트",
                       "link": "https://www.nintendolife.com/news/layton", "summary": "퍼즐 게임"}]
        world = FeedWorld({FEED_URL: rss_xml(nasa5), game_feed_url: rss_xml(game_items)})
        now = [kst_ts(hour=7, minute=5)]
        adapter = FakeAdapter()
        module = JuniorNewsModule({}, transport=fakes.FakeTransport(world.handler),
                                  now_fn=lambda: now[0], log=lambda m: None,
                                  resolver=fakes.public_resolver, pr_adapter=adapter)
        cfg = {"enabled": True, "feeds": [FEEDS[0], game_feed],
               "allow_hosts": ["www.nasa.gov", "www.nintendolife.com"], "dry_run": False}
        alerts, state = module.check(cfg, {})
        self.assertEqual(len(alerts), 1)
        issue = self._issue_from_adapter(adapter)
        # 일반 기사 5건이 상한을 채워도 게임 코너 기사가 함께 실린다
        sections = {s["id"]: s["articles"] for s in issue["sections"]}
        self.assertEqual(len(sections["science"]), 5)
        self.assertEqual([it["headline"] for it in issue["game_news"]["items"]],
                         ["Professor Layton 새 업데이트"])
        # 발행 성공 → 오늘 개그 질문이 정규화되어 seen_joke_questions 에 기록된다
        self.assertEqual(state["seen_joke_questions"],
                         [normalize_joke_question(issue["daily_joke"]["question"])])

    def test_default_feeds_are_probed_and_cover_nasa_item_hosts(self):
        ids = [f["id"] for f in DEFAULT_FEEDS]
        self.assertEqual(ids[0], "nasa")  # 1순위 NASA
        self.assertEqual(len(ids), len(set(ids)))
        self.assertGreaterEqual(len(DEFAULT_FEEDS), 4)  # 어린이·과학 피드 확장
        for feed in DEFAULT_FEEDS:
            self.assertIn(feed["url"].split("/")[2], DEFAULT_ALLOW_HOSTS)
        self.assertIn("science.nasa.gov", DEFAULT_ALLOW_HOSTS)  # NASA 피드 item 링크 호스트
        cfg = load_module_config({"enabled": True})
        self.assertEqual([f["id"] for f in cfg["feeds"]], ids)
        # NASA 기사 링크가 science.nasa.gov 라서 허용 호스트에 없으면 0건이 된다
        parsed = parse_rss(rss_xml([{"title": "NASA 기사", "link": "https://science.nasa.gov/mission/x/",
                                    "summary": "요약"}]),
                           allow_hosts=DEFAULT_ALLOW_HOSTS)
        self.assertEqual([p["link"] for p in parsed], ["https://science.nasa.gov/mission/x/"])
        # 게임 피드 2곳이 기본 설정에 있고 RSS·item 호스트가 허용 목록에 있다
        game_feeds = [f for f in DEFAULT_FEEDS if f["category"] == "game"]
        self.assertEqual([f["id"] for f in game_feeds], ["nintendolife", "nintendoeverything"])
        self.assertEqual([f["url"] for f in game_feeds],
                         ["https://www.nintendolife.com/feeds/news", "https://nintendoeverything.com/feed/"])
        for feed in game_feeds:
            self.assertIn(feed["url"].split("/")[2], DEFAULT_ALLOW_HOSTS)
        # config.example.json 미러도 기본값과 같다
        example = json.loads((Path(__file__).resolve().parent / "config.example.json")
                             .read_text(encoding="utf-8"))
        jcfg = example["modules"]["junior_news"]
        self.assertEqual(jcfg["feeds"], DEFAULT_FEEDS)
        self.assertEqual(jcfg["allow_hosts"], DEFAULT_ALLOW_HOSTS)
        # filter_unseen_items 는 제목이 같으면 링크가 달라도 새 기사로 세지 않는다
        self.assertEqual(filter_unseen_items(
            [{"title": "NASA 기사!", "link": "https://www.nasa.gov/new/"}],
            seen_urls=[], seen_titles=[normalize_article_title("nasa 기사")]), [])

    # ------------------------------------------------------------- 텔레그램 /junior 수동 실시간 발송

    def test_junior_command_is_whitelisted_without_argument(self):
        self.assertIn("junior", telegram_bot.ALLOWED_BOT_COMMANDS)
        self.assertNotIn("junior", telegram_bot.ARG_BOT_COMMANDS)  # 인자 없음 → handler() 무인자 호출
        self.assertIn("/junior", telegram_bot.TelegramCommandBot("t", "c")._help_text())

    def test_promotional_titles_are_excluded_from_live_items(self):
        for title in ("어린이 기자 서포터즈 모집", " 새 위원회 출범", "협찬 받은 장난감 증정",
                      "겨울 캠프 모집 안내", "스포츠 브랜드 프로모션", "이벤트 참여하고 광고 보기",
                      "이벤트참여", "기자단 모집", "체험단 경품"):
            self.assertTrue(is_promotional_title(title), title)
        for title in ("NASA, 달 탐사선 새 사진 공개", "화성 로버가 아침 온도를 쟀다", "초등학생이 만든 태양광 자동차"):
            self.assertFalse(is_promotional_title(title), title)

        items = [
            {"feed_id": "nasa", "title": "NASA 서포터즈 모집", "link": "https://www.nasa.gov/promo/", "summary": ""},
            {"feed_id": "nasa", "title": "NASA, 달 탐사선 새 사진 공개", "link": "https://www.nasa.gov/moon-photo/",
             "summary": ""},
            {"feed_id": "sciencedaily", "title": "새 우주 망원경 관측", "link": "https://www.sciencedaily.com/scope/",
             "summary": ""},
            {"feed_id": "kids_donga", "title": "초등학생이 만든 태양광 자동차",
             "link": "https://kids.donga.com/news/articleView.html?idxno=170001", "summary": ""},
            {"feed_id": "kids_hankook", "title": "겨울방학 별자리 관측 안내",
             "link": "https://www.kidshankook.kr/news/articleView.html?idxno=1", "summary": ""},
            {"feed_id": "kids_hankook", "title": "소년한국 출범 기념 행사",
             "link": "https://www.kidshankook.kr/news/articleView.html?idxno=2", "summary": ""},
        ]
        selected = select_live_items(items, limit=3)
        titles = [it["title"] for it in selected]
        self.assertEqual(len(selected), 3)
        self.assertEqual(selected[0]["feed_id"], "kids_donga")  # 한국어 어린이 신문 우선
        self.assertIn("kids_hankook", [it["feed_id"] for it in selected])  # 어린이 신문을 섞는다
        self.assertTrue(any(it["feed_id"] not in ("kids_donga", "kids_hankook") for it in selected))
        self.assertNotIn("NASA 서포터즈 모집", titles)
        self.assertNotIn("소년한국 출범 기념 행사", titles)
        # 광고성뿐이면 0건
        self.assertEqual(select_live_items([items[0]]), [])

    def _live_cfg(self):
        return {"feeds": DEFAULT_FEEDS, "allow_hosts": DEFAULT_ALLOW_HOSTS}

    def test_format_live_issue_mixes_korean_kids_news_dedupes_seen_and_never_leaks_answers(self):
        hankook_url = "https://www.kidshankook.kr/rss/allArticle.xml"
        hankook_items = [
            {"title": "어린이 환경 기자가 취재한 겨울 철새", "link": "https://www.kidshankook.kr/news/articleView.html?idxno=11",
             "summary": "겨울 철새를 관찰했다."},
            {"title": "겨울방학 안전 수칙", "link": "https://www.kidshankook.kr/news/articleView.html?idxno=12",
             "summary": "안전 수칙을 배웠다."},
        ]
        nasa_promo = {"title": "NASA 서포터즈 모집 안내", "link": "https://www.nasa.gov/supporters/", "summary": "모집"}
        world = FeedWorld({
            FEED_URL: rss_xml([NASA_ITEMS[0], nasa_promo, NASA_ITEMS[1]]),
            DONGA_FEED_URL: rss_xml(DONGA_ITEMS),
            hankook_url: rss_xml(hankook_items),
        })
        state = {"seen_article_urls": [DONGA_ITEMS[0]["link"]], "seen_article_titles": []}
        text = format_live_issue(
            state, kst_ts(), cfg=self._live_cfg(), transport=fakes.FakeTransport(world.handler),
            resolver=fakes.public_resolver, log=lambda m: None)
        lines = text.splitlines()
        self.assertTrue(4 <= len(lines) <= 6, lines)
        self.assertEqual(lines[0], "📰 주니어 오늘 신문 2026-12-26 — 실시간 소식")
        bullets = [ln for ln in lines if ln.startswith("• ")]
        self.assertEqual(len(bullets), 3, bullets)
        # 한국어 어린이 신문(kids_donga) 첫 기사는 seen 으로 빠지고, 남은 어린이 신문 기사가 맨 앞에 온다
        self.assertEqual(lines[1], "• " + DONGA_ITEMS[1]["title"])
        self.assertEqual(lines[2], "• " + NASA_ITEMS[0]["title"])
        self.assertEqual(lines[3], "• " + hankook_items[0]["title"])  # 소년한국일보도 섞인다
        joined = "\n".join(bullets)
        # seen URL · 광고성 제목은 빠진다
        self.assertNotIn(DONGA_ITEMS[0]["title"], text)
        self.assertNotIn(nasa_promo["title"], text)
        # 아재개그 · 공개 URL
        joke = pick_daily_joke(TODAY)
        self.assertIn(joke["question"], text)
        self.assertEqual(lines[-1], f"🔗 {SITE_URL}?issue={TODAY}")
        # 정답지·정답·해설 절대 미포함
        for leaked in ("answer_key", "정답", "해설"):
            self.assertNotIn(leaked, text)
        # 검증된 9개 기본 피드(게임 2곳 포함)를 모두 실시간 조회한다
        self.assertEqual(len(DEFAULT_FEEDS), 9)
        for feed in DEFAULT_FEEDS:
            self.assertIn(feed["url"], world.calls)

    def test_format_live_issue_sunday_header(self):
        world = FeedWorld({FEED_URL: rss_xml(NASA_ITEMS), DONGA_FEED_URL: rss_xml(DONGA_ITEMS)})
        text = format_live_issue(
            {}, kst_ts(day=27, hour=9, minute=10), cfg=self._live_cfg(),
            transport=fakes.FakeTransport(world.handler), resolver=fakes.public_resolver,
            log=lambda m: None)
        lines = text.splitlines()
        self.assertEqual(lines[0], SUNDAY_HEADER)
        self.assertTrue(4 <= len(lines) <= 6, lines)
        self.assertEqual(lines[-1], f"🔗 {SUNDAY_PUBLIC_URL}")
        self.assertIn(pick_daily_joke(SUNDAY)["question"], text)
        self.assertNotIn("answer_key", text)

    def test_format_live_issue_feed_failure_and_no_fresh_items_return_one_line_notice(self):
        # 모든 피드 HTTP 503 — 1줄 친절 안내
        world = FeedWorld({})
        text = format_live_issue(
            {}, kst_ts(), cfg=self._live_cfg(), transport=fakes.FakeTransport(world.handler),
            resolver=fakes.public_resolver, log=lambda m: None)
        self.assertEqual(len(text.splitlines()), 1)
        self.assertIn("불러오지 못했어요", text)
        self.assertIn("/junior", text)
        self.assertNotIn("http", text)
        # 수집기가 예외를 던져도 1줄 안내 + 비밀값 비노출
        logs = []

        def boom(*a, **k):
            raise RuntimeError(f"boom {TOKEN}")

        text = format_live_issue(
            {}, kst_ts(), cfg=self._live_cfg(), env={"TELEGRAM_BOT_TOKEN": TOKEN},
            collector=boom, log=logs.append)
        self.assertEqual(len(text.splitlines()), 1)
        self.assertIn("불러오지 못했어요", text)
        self.assertNotIn(TOKEN, text)
        self.assertNotIn(TOKEN, "\n".join(logs))
        # 새 기사 0건(전부 seen) — 1줄 안내
        item = {"feed_id": "nasa", "category": "science", "source_name": "NASA",
                "title": "NASA, 달 탐사선 새 사진 공개", "link": "https://www.nasa.gov/moon-photo/", "summary": ""}
        text = format_live_issue(
            {"seen_article_urls": [item["link"]]}, kst_ts(), cfg=self._live_cfg(),
            collector=lambda *a, **k: ([item], [], []))
        self.assertEqual(len(text.splitlines()), 1)
        self.assertIn("새 기사가 없어요", text)

    def test_format_live_issue_redacts_secrets_in_titles(self):
        item = {"feed_id": "nasa", "category": "science", "source_name": "NASA",
                "title": f"비밀 {TOKEN} 속보", "link": "https://www.nasa.gov/secret/", "summary": ""}
        text = format_live_issue(
            {}, kst_ts(), cfg={"feeds": FEEDS, "allow_hosts": ALLOW},
            env={"TELEGRAM_BOT_TOKEN": TOKEN}, collector=lambda *a, **k: ([item], [], []))
        self.assertNotIn(TOKEN, text)
        self.assertIn("***", text)

    def test_junior_command_worker_authorized_only_and_no_live_worker_lock(self):
        batch = [
            {"update_id": 1, "message": {"message_id": 1, "chat": {"id": 777001}, "text": "/junior"}},
            {"update_id": 2, "message": {"message_id": 2, "chat": {"id": 999999}, "text": "/junior"}},
        ]
        world = FeedWorld({FEED_URL: rss_xml(NASA_ITEMS), DONGA_FEED_URL: rss_xml(DONGA_ITEMS)})
        sent = []

        def handler(method, url, headers, body, timeout):
            if "api.telegram.org" in url:
                if url.endswith("/getUpdates"):
                    return fakes.json_response({"ok": True, "result": batch if not sent else []})
                if url.endswith("/sendMessage"):
                    sent.append(body)
                    return fakes.json_response({"ok": True, "result": {"message_id": 9}})
                return fakes.json_response({"ok": True, "result": True})
            return world.handler(method, url, headers, body, timeout)

        live_lock = Path(__file__).resolve().parent / "worker.lock"
        live_before = (live_lock.exists(),
                       live_lock.read_text(encoding="utf-8") if live_lock.exists() else None)
        with tempfile.TemporaryDirectory() as tmp:
            env = {"TELEGRAM_BOT_TOKEN": TOKEN, "TELEGRAM_CHAT_ID": "777001"}
            cfg = {"modules": {"junior_news": {"enabled": True, "feeds": [FEEDS[0], DONGA_FEED],
                                                   "allow_hosts": DONGA_ALLOW}}}
            worker = Worker(cfg, env, Path(tmp), transport=fakes.FakeTransport(handler),
                            now_fn=lambda: kst_ts(), resolver=fakes.public_resolver, log=lambda m: None)
            handled = worker.poll_telegram(timeout=0)
            self.assertEqual(handled, 1)  # 허용 chat_id 1건만 처리, 타 chat /junior 무시
            self.assertEqual(len(sent), 1)
            self.assertEqual(sent[0]["chat_id"], "777001")
            reply = sent[0]["text"]
            self.assertEqual(reply.splitlines()[0], "📰 주니어 오늘 신문 2026-12-26 — 실시간 소식")
            self.assertIn(f"{SITE_URL}?issue={TODAY}", reply)
            self.assertIn("• ", reply)
            self.assertNotIn("answer_key", reply)
            self.assertEqual(worker.bot.unauthorized_ignored, 1)
            # 인자가 붙어도 인자 없이 호출되어 2~3건 발송된다
            self.assertIn("junior", worker._bot_dispatchers())
            self.assertTrue(worker._bot_dispatchers()["junior"]().startswith("📰 주니어 오늘 신문"))
            self.assertFalse((Path(tmp) / "worker.lock").exists())
        live_after = (live_lock.exists(),
                      live_lock.read_text(encoding="utf-8") if live_lock.exists() else None)
        self.assertEqual(live_before, live_after)


if __name__ == "__main__":
    unittest.main()

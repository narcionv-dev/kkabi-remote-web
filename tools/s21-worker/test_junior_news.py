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
    AnswerKeyError, DAILY_JOKES, DirectMainPushError, DISPATCH_PENDING_TEXT, FeedFormatError,
    HISTORY_SAMPLES, HISTORY_SOURCE_URL, IMAGE_MODE, KST, JuniorNewsError, JuniorNewsModule,
    SvgSizeError, XmlSafetyError, build_draft_issue, build_pr_payload, collect_feeds,
    find_blocked_content, find_history_sample, format_dispatch_status, get_answer_key, grade_answer,
    is_valid_public_url, load_module_config, parse_rss, pick_daily_joke, render_svg_card,
    schedule_decision, split_public_issue, validate_issue,
)
from worker import Worker

DATE = "2026-12-26"
TODAY = "2026-12-26"
FEED_URL = "https://www.nasa.gov/feed/"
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

    def test_history_sample_fallback(self):
        sample = find_history_sample(DATE)
        self.assertEqual(sample["month_day"], "12-26")
        self.assertEqual(sample["year"], 1991)
        other = find_history_sample("2026-06-15")
        self.assertIn("month_day", other)  # 없는 날짜도 결정적 대체
        only = [HISTORY_SAMPLES[0]]
        self.assertIs(find_history_sample("2026-06-15", only), HISTORY_SAMPLES[0])
        issue = build_draft_issue("2026-06-15", [], sources=[], history_samples=[])
        self.assertEqual(issue["sections"][3]["articles"], [])
        self.assertEqual(validate_issue(issue), [])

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
        self.assertEqual(payload["meta"]["answer_key_target"], "worker_kv")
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




if __name__ == "__main__":
    unittest.main()

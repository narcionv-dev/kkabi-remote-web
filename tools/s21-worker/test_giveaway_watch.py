"""modules/giveaway_watch.py 테스트 — 5곳 파서 · 화이트리스트(triedit.kr 차단·minmax10 /api/v1/ 차단) ·
리다이렉트/크기 상한 · 1곳 실패 격리 · 첫 실행 기준선 · seen_ids 중복 제거/상한 · 3시간 하한 · 주입형 fetcher ·
라이브 worker.lock 무접촉."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import fakes
from modules.base import Alert, ModuleConfigError, ModuleError
from modules.giveaway_watch import (
    ALLOWED_HOSTS, DEFAULT_SOURCES, MIN_INTERVAL_SECONDS, SEEN_IDS_LIMIT,
    FetchError, GiveawayWatchModule, _clean_deadline, _clean_url, _robots_blocked,
    fetch_source_text, format_new_items_alert, load_module_config, parse_answerpick,
    parse_daily_ssalmeok, parse_silsuryung, parse_today_radar, parse_utilpick,
)
from security import HttpResponse

WORKER_DIR = Path(__file__).resolve().parent
URLS = {key: spec["url"] for key, spec in DEFAULT_SOURCES.items()}

# 2026-12-27 실측 응답 구조를 줄여 옮긴 픽스처 (가짜 제목·가짜 ID).
TODAY_HTML = """<!DOCTYPE html>
<html lang="ko"><head><meta charset="utf-8"><title>오늘의 공짜 레이더</title></head>
<body>
  <a href="index.html">오늘의 이벤트</a>
  <script src="config/partners.js"></script>
  <script>
    const EVENTS = [
      {
        id: "ev_sahak_homepage2026",
        addedAt: "2026-12-26",
        title: "2026년 사학연금 홈페이지 설문 조사",
        source: "사립학교교직원연금공단 · Google Forms",
        prize: "🏪 CU 모바일상품권 5,000원 100명",
        dday: "D-DAY",
        urgent: true,
        category: "quick",
        tags: ["로그인 X", "오늘 마감", "19단계 설문"],
        url: "https://docs.google.com/forms/d/e/AAA/viewform"
      },
      {
        id: "ev_ts_mag_survey",
        addedAt: "2026-12-26",
        title: "&lt;TS매거진&gt; 2026년 하반기 만족도 조사",
        source: "한국교통안전공단 · Google Forms",
        prize: "☕ 커피 교환권 50명",
        dday: "D-5",
        urgent: false,
        category: "quick",
        tags: ["로그인 X", "12문항 설문"],
        hint: "정답: UAM · 부산본부",
        url: "https://docs.google.com/forms/d/e/BBB/viewform"
      }
    ];

    const TODAY_DATE = "2026-12-26";
  </script>
</body></html>
"""

DAILY_JSON = json.dumps({
    "updated_at": "2026-12-12",
    "events": [
        {"name": "2026년 12월 재정퀴즈 (정답: 3)",
         "host": "국회예산정책처", "prize": "모바일 커피쿠폰 30명",
         "deadline": "2026-12-31", "url": "https://www.nabo.go.kr/ko/fiscalQuiz/quiz.do?key=1",
         "requires_login": False, "mismatch": False},
        {"name": "TS매거진 겨울호 안전수칙 퀴즈",
         "host": "교통안전공단", "prize": "여행 편의용품 등",
         "deadline": "2026-12-31",
         "url": "https://docs.google.com/forms/d/e/CCC/viewform",
         "requires_login": False},
    ],
    "expired": [
        {"name": "지난 이벤트(제외)", "deadline": "2026-12-01", "url": "https://example.com/old"},
    ],
}, ensure_ascii=False)


def utilpick_json(*, extra=None, count=2):
    events = [
        {"slug": "kr-202612-e268", "title": "2026년도 국립박물관문화재단 누리집 만족도 조사",
         "organizer": "국립박물관문화재단", "prize": "커피 기프티콘 추첨",
         "category": "survey", "auth_required": False,
         "deadline_at": "2026-12-27T14:00:00.000Z", "deadline_kst": "2026-12-27 23:00",
         "url": "https://form.naver.com/response/A2bCh8gFUVm", "expired": False},
        {"slug": "kr-202612-e269", "title": "2026 부산경제진흥원 BEST 투표 이벤트",
         "organizer": "부산경제진흥원", "prize": "모바일 상품권",
         "deadline_kst": "2026-12-28 18:00", "deadline_at": "2026-12-28T09:00:00.000Z",
         "url": "https://form.naver.com/response/ACscBoq8Alf", "expired": False},
        {"slug": "kr-202612-old", "title": "이미 끝난 항목(제외)",
         "deadline_kst": "2026-12-20 23:00",
         "url": "https://form.naver.com/response/OLD", "expired": True},
    ]
    if extra:
        events.extend(extra)
    return json.dumps({
        "name": "유틸픽 경품픽", "generatedAt": "2026-12-26T23:07:09.775Z", "count": count,
        "events": events,
        "ended": [{"slug": "kr-old", "title": "ended 항목(제외)", "url": "https://example.com/ended"}],
    }, ensure_ascii=False)


SIL_HTML = """<!DOCTYPE html>
<html lang="ko"><head><meta charset="UTF-8"><title>머니디데이</title></head>
<body>
  <div class="list" id="list">
    <ul class="event-list">
      <li>
        <h3>2026년도 국립박물관문화재단 누리집 만족도 조사</h3>
        <p>주최: 국립박물관문화재단 · 마감: <time datetime="2026-12-27T23:00:00+09:00">12.27(일) 23:00</time></p>
        <p>경품: 커피 기프티콘(추첨) · 소요: 약 4분</p>
        <p><a href="https://form.naver.com/response/A2bCh8gFUVm" target="_blank" rel="noopener nofollow">주최 기관 공지에서 확인하기 →</a></p>
      </li>
      <li>
        <h3>연안상식 퀴즈 이벤트</h3>
        <p>주최: 해양수산부 연안포털 · 마감: <time datetime="2026-12-28T23:59:00+09:00">12.28(월) 23:59</time></p>
        <p>경품: 모바일 기프티콘 5,000원권(100명) · 소요: 약 2분</p>
        <p><a href="https://coast.mof.go.kr/coastScene/event/quiz.do?x=1&amp;y=2" target="_blank" rel="noopener nofollow">주최 기관 공지에서 확인하기 →</a></p>
      </li>
    </ul>
    <noscript><p>목록은 위 정적 목록에서 확인할 수 있습니다.</p></noscript>
  </div>
  <section class="guide"><ul><li><b>마감 시간을 먼저 보세요.</b></li></ul></section>
</body></html>
"""

# 2026-12-28 실측 https://minmax10.com/events/ 구조를 줄여 옮긴 픽스처(실제 제목·링크).
ANSWER_HTML = """<!DOCTYPE html>
<html lang="ko"><head><meta charset="utf-8"><title>앤서픽 전체 공고</title></head>
<body>
<section class="hub-group" id="cat-vote"><h2>설문·투표 <span class="hub-count">2</span></h2>
<ul class="list">
  <li class="item is-card" data-cat="vote" data-reward-type="gift"><div class="item-head"><span class="cat">설문·투표</span><span class="dim" aria-hidden="true">·</span><span class="org">강남문화재단</span></div><div class="item-content"><h3 class="item-title"><a href="gangnam-culture-foundation-pr-survey-2026.html">강남문화재단 「2026년 12월 홍보 이벤트 만족도 조사」</a></h3><p class="hub-reward">경품 모바일 기프티콘 · 당첨 당첨 인원 공지 없음</p><ul class="item-meta"><li class="meta-chip is-chance" data-level="unknown"><span class="k">당첨확률</span><b>공고 참조</b></li><li class="meta-chip"><span class="k">소요</span><b>약 3분</b></li><li class="meta-chip is-privacy"><span class="k">개인정보</span><b>성명·연락처</b></li></ul></div><div class="item-foot"><span class="dday" data-urgency="today"><span class="num">D-DAY</span><span class="date">2026.12.27(일) 23:30</span></span></div></li>
  <li class="item is-card" data-cat="vote" data-reward-type="gift"><div class="item-head"><span class="cat">설문·투표</span><span class="dim" aria-hidden="true">·</span><span class="org">삼성물산 상사부문</span></div><div class="item-content"><h3 class="item-title"><a href="samsungcnt-jobseeker-cheer-comment-2026.html">삼성물산 상사부문 취준생 응원 댓글 이벤트 — 교보문고 1만원권 (20명)</a></h3><p class="hub-reward">경품 교보문고 1만원권 (20명) · 당첨 20명</p><ul class="item-meta"><li class="meta-chip is-chance" data-level="mid"><span class="k">당첨확률</span><b>보통</b></li><li class="meta-chip"><span class="k">소요</span><b>약 1분</b></li><li class="meta-chip is-privacy"><span class="k">개인정보</span><b>인스타그램 계정</b></li></ul></div><div class="item-foot"><span class="dday" data-urgency="soon"><span class="num">D-7</span><span class="date">2027.01.03(일) 23:59</span></span></div></li>
  <li class="item is-card" data-cat="vote" data-reward-type="gift"><div class="item-head"><span class="cat">설문·투표</span><span class="dim" aria-hidden="true">·</span><span class="org">강남문화재단</span></div><div class="item-content"><h3 class="item-title"><a href="gangnam-culture-foundation-pr-survey-2026.html">중복으로 다시 나온 같은 공고(제거 대상)</a></h3></div></li>
</ul></section>
<section class="hub-group" id="cat-research"><h2>고단가 리서치 <span class="hub-count">1</span></h2>
<ul class="list">
  <li class="item is-card" data-cat="research" data-reward-type="goods"><div class="item-head"><span class="cat">설문·투표</span><span class="dim" aria-hidden="true">·</span><span class="org">UserTesting</span></div><div class="item-content"><h3 class="item-title"><a href="usertesting-paid-tests.html">UserTesting — 해외 유료 테스트 참여 (상시 모집)</a></h3><p class="hub-reward">경품 표준 테스트 15~20분 $10 · 당첨 상시 모집</p><ul class="item-meta"><li class="meta-chip"><span class="k">소요</span><b>공고 참조</b></li></ul></div><div class="item-foot"><span class="dday" data-urgency="none"><span class="num">상시</span><span class="date">상시</span></span></div></li>
</ul></section>
</body></html>
"""


class GiveawayWorld:
    """URL 별 픽스처 응답을 돌려주는 fake 세계."""

    def __init__(self):
        self.bodies = {
            URLS["today_radar"]: TODAY_HTML,
            URLS["daily_ssalmeok"]: DAILY_JSON,
            URLS["utilpick"]: utilpick_json(),
            URLS["silsuryung"]: SIL_HTML,
            URLS["answerpick"]: ANSWER_HTML,
        }
        self.overrides = {}
        self.calls = []

    def handler(self, method, url, headers, body, timeout):
        self.calls.append({"method": method, "url": url, "headers": dict(headers or {}),
                           "timeout": timeout})
        if url in self.overrides:
            result = self.overrides[url]
            if isinstance(result, Exception):
                raise result
            return result
        if url not in self.bodies:
            raise AssertionError(f"unexpected url: {url}")
        content = self.bodies[url]
        ctype = ("application/json" if content.lstrip().startswith("{")
                 else "text/html; charset=utf-8")
        return HttpResponse(200, {"Content-Type": ctype}, content)


class GiveawayWatchTests(unittest.TestCase):
    def setUp(self):
        self.now = 1_800_000_000.0
        self.logs = []
        self.world = GiveawayWorld()
        self.transport = fakes.FakeTransport(self.world.handler)
        self.module = GiveawayWatchModule(
            {}, transport=self.transport, now_fn=lambda: self.now,
            log=self.logs.append, resolver=fakes.public_resolver)
        self.cfg = {"enabled": True, "interval_seconds": 10800}

    def _baseline(self, cfg=None):
        alerts, state = self.module.check(cfg or self.cfg, {})
        self.assertEqual(alerts, [])
        return state

    # ------------------------------------------------------------------ 메타·설정
    def test_metadata_defaults_and_enable_rule(self):
        self.assertEqual(self.module.metadata.name, "giveaway_watch")
        self.assertFalse(self.module.metadata.enabled_by_default)
        self.assertEqual(self.module.metadata.default_interval_seconds, 10800)
        cfg = load_module_config({})
        self.assertIs(cfg["enabled"], False)
        self.assertEqual(cfg["interval_seconds"], 10800)
        self.assertEqual(list(cfg["sources"]), ["today_radar", "daily_ssalmeok", "utilpick", "silsuryung", "answerpick"])
        self.assertEqual(
            [cfg["sources"][key]["url"] for key in cfg["sources"]],
            [URLS["today_radar"], URLS["daily_ssalmeok"], URLS["utilpick"], URLS["silsuryung"],
             URLS["answerpick"]])
        self.assertEqual(cfg["allow_hosts"], ["today-radar.github.io", "recon987.github.io",
                                              "utilpick.com", "silsuryung.com", "minmax10.com"])
        self.assertEqual(cfg["max_response_bytes"], 2_000_000)
        self.assertFalse(self.module.enabled({}))
        self.assertFalse(self.module.enabled({"enabled": False}))
        self.assertTrue(self.module.enabled({"enabled": True}))

    def test_config_example_has_disabled_giveaway_watch_and_no_triedit(self):
        example = json.loads((WORKER_DIR / "config.example.json").read_text(encoding="utf-8"))
        section = example["modules"]["giveaway_watch"]
        self.assertIs(section["enabled"], False)
        self.assertEqual(section["interval_seconds"], 10800)
        self.assertEqual(section["allow_hosts"],
                         ["today-radar.github.io", "recon987.github.io", "utilpick.com", "silsuryung.com",
                          "minmax10.com"])
        self.assertEqual(set(section["sources"]), set(URLS))
        self.assertEqual(section["sources"]["answerpick"]["url"], "https://minmax10.com/events/")
        self.assertNotIn("triedit", json.dumps(section).lower())
        self.assertNotIn("/api/v1/", json.dumps(section))
        loaded = load_module_config(section)
        self.assertIs(loaded["enabled"], False)
        self.assertEqual(loaded["sources"]["utilpick"]["url"], URLS["utilpick"])
        self.assertEqual(loaded["sources"]["answerpick"]["url"], URLS["answerpick"])

    def test_config_validation_errors(self):
        bad_cases = [
            {"enabled": "yes"},
            {"interval_seconds": True},
            {"interval_seconds": "10800"},
            {"request_timeout_seconds": 0},
            {"request_timeout_seconds": 500},
            {"max_redirects": 6},
            {"max_alerts_per_poll": -1},
            {"max_response_bytes": 10},
            {"max_response_bytes": 2_000_001},
            {"allow_hosts": []},
            {"allow_hosts": [""]},
            {"allow_hosts": ["triedit.kr"]},
            {"allow_hosts": ["today-radar.github.io", "triedit.kr"]},
            {"allow_hosts": ["*"]},
            {"sources": {"utilpick": {"url": "https://triedit.kr/events"}}},
            {"sources": {"answerpick": {"url": "https://minmax10.com/api/v1/events"}}},
            {"sources": {"answerpick": {"url": "https://minmax10.com/api/v1/"}}},
            {"sources": {"answerpick": {"url": "https://minmax10.com/api/v1"}}},
            {"sources": {"answerpick": {"url": "https://minmax10.com/API/V1/events"}}},
            {"sources": {"answerpick": {"url": "https://minmax10.com/api/%76%31/events"}}},
            {"sources": {"today_radar": {"url": "http://today-radar.github.io/"}}},
            {"sources": {"today_radar": {"url": "https://today-radar.github.io.evil.com/"}}},
            {"sources": {"today_radar": {"url": "https://today-radar.github.io:8443/"}}},
            {"sources": {"today_radar": {"url": "https://user@today-radar.github.io/"}}},
            {"sources": {"utilpick": {"url": " "}}},
            {"sources": {"utilpick": "https://utilpick.com/api/events"}},
            {"sources": {"triedit": {"url": "https://triedit.kr/"}}},
        ]
        for bad in bad_cases:
            with self.subTest(bad=bad):
                with self.assertRaises(ModuleConfigError):
                    load_module_config(bad)
        # allow_hosts 를 일부만 두면 그 밖의 기본 소스 호스트가 allow_hosts 에 없어 거부된다.
        with self.assertRaises(ModuleConfigError):
            load_module_config({"allow_hosts": ["utilpick.com"]})
        # 설정 오류는 네트워크 요청 전에 거부된다.
        with self.assertRaises(ModuleConfigError):
            self.module.check({"sources": {"utilpick": {"url": "https://triedit.kr/events"}}}, {})
        self.assertEqual(self.world.calls, [])

    def test_interval_seconds_clamped_to_3h_lower_bound(self):
        self.assertEqual(MIN_INTERVAL_SECONDS, 10800)
        self.assertEqual(load_module_config({"interval_seconds": 60})["interval_seconds"], 10800)
        self.assertEqual(load_module_config({"interval_seconds": 7200})["interval_seconds"], 10800)
        self.assertEqual(load_module_config({"interval_seconds": 21600})["interval_seconds"], 21600)
        self.assertEqual(self.module.interval_seconds(self.cfg, 10), 10800)
        self.assertEqual(self.module.interval_seconds(self.cfg, 10800), 10800)
        self.assertEqual(self.module.interval_seconds(self.cfg, 21600), 21600)
        self.assertEqual(self.module.interval_seconds({"interval_seconds": 600}, None), 10800)

    # ------------------------------------------------------------------ 파서
    def test_parse_today_radar_fixture(self):
        items = parse_today_radar(TODAY_HTML)
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0]["id"], "ev_sahak_homepage2026")
        self.assertEqual(items[0]["title"], "2026년 사학연금 홈페이지 설문 조사")
        self.assertEqual(items[0]["url"], "https://docs.google.com/forms/d/e/AAA/viewform")
        self.assertEqual(items[0]["deadline"], "D-DAY")
        self.assertEqual(items[1]["title"], "<TS매거진> 2026년 하반기 만족도 조사")
        self.assertEqual(items[1]["deadline"], "D-5")
        for bad in ("<html><body>no events</body></html>", "const EVENTS = [ { id: \"x\""):
            with self.subTest(bad=bad[:20]):
                with self.assertRaises(ValueError):
                    parse_today_radar(bad)

    def test_parse_daily_ssalmeok_fixture(self):
        items = parse_daily_ssalmeok(DAILY_JSON)
        self.assertEqual(len(items), 2)                       # expired[] 제외
        self.assertEqual(items[0]["title"], "2026년 12월 재정퀴즈 (정답: 3)")
        self.assertEqual(items[0]["url"], "https://www.nabo.go.kr/ko/fiscalQuiz/quiz.do?key=1")
        self.assertEqual(items[0]["deadline"], "2026-12-31")
        self.assertEqual(len(items[0]["id"]), 16)
        self.assertEqual(len({it["id"] for it in items}), 2)
        self.assertNotIn("지난 이벤트", json.dumps(items, ensure_ascii=False))
        # 같은 입력이면 ID 가 안정적이다.
        self.assertEqual([it["id"] for it in items], [it["id"] for it in parse_daily_ssalmeok(DAILY_JSON)])
        for bad in ("not json", "[]", '{"events": "nope"}', '{"no": []}'):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    parse_daily_ssalmeok(bad)

    def test_parse_utilpick_fixture(self):
        items = parse_utilpick(utilpick_json())
        self.assertEqual(len(items), 2)                       # expired:true · ended[] 제외
        self.assertEqual(items[0]["id"], "kr-202612-e268")
        self.assertEqual(items[0]["title"], "2026년도 국립박물관문화재단 누리집 만족도 조사")
        self.assertEqual(items[0]["deadline"], "2026-12-27 23:00")
        self.assertEqual(items[0]["url"], "https://form.naver.com/response/A2bCh8gFUVm")
        self.assertEqual(items[1]["deadline"], "2026-12-28 18:00")
        self.assertNotIn("이미 끝난 항목", json.dumps(items, ensure_ascii=False))
        self.assertNotIn("ended 항목", json.dumps(items, ensure_ascii=False))
        for bad in ("not json", "[]", '{"ended": []}'):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    parse_utilpick(bad)

    def test_parse_silsuryung_fixture(self):
        items = parse_silsuryung(SIL_HTML)
        self.assertEqual(len(items), 2)                       # guide 안의 li 는 제외
        self.assertEqual(items[0]["title"], "2026년도 국립박물관문화재단 누리집 만족도 조사")
        self.assertEqual(items[0]["deadline"], "2026-12-27 23:00")
        self.assertEqual(items[0]["url"], "https://form.naver.com/response/A2bCh8gFUVm")
        self.assertEqual(items[1]["title"], "연안상식 퀴즈 이벤트")
        self.assertEqual(items[1]["url"], "https://coast.mof.go.kr/coastScene/event/quiz.do?x=1&y=2")
        self.assertEqual(len(items[0]["id"]), 16)
        for bad in ("<html><body>no list</body></html>",
                    '<ul class="event-list"><li><h3>제목</h3></li>'):
            with self.subTest(bad=bad[:20]):
                with self.assertRaises(ValueError):
                    parse_silsuryung(bad)

    def test_parse_answerpick_fixture(self):
        items = parse_answerpick(ANSWER_HTML)
        self.assertEqual(len(items), 3)                       # 같은 상세링크 중복 li 제거
        self.assertEqual(items[0]["title"], "강남문화재단 「2026년 12월 홍보 이벤트 만족도 조사」")
        self.assertEqual(items[0]["url"],
                         "https://minmax10.com/events/gangnam-culture-foundation-pr-survey-2026.html")
        self.assertEqual(items[0]["deadline"], "D-DAY 2026-12-27 23:30")
        self.assertEqual(items[1]["title"],
                         "삼성물산 상사부문 취준생 응원 댓글 이벤트 — 교보문고 1만원권 (20명)")
        self.assertEqual(items[1]["url"],
                         "https://minmax10.com/events/samsungcnt-jobseeker-cheer-comment-2026.html")
        self.assertEqual(items[1]["deadline"], "D-7 2027-01-03 23:59")
        self.assertEqual(items[2]["title"], "UserTesting — 해외 유료 테스트 참여 (상시 모집)")
        self.assertEqual(items[2]["deadline"], "상시")
        self.assertEqual(len(items[0]["id"]), 16)
        self.assertEqual(len({it["id"] for it in items}), 3)
        self.assertNotIn("중복으로 다시 나온", json.dumps(items, ensure_ascii=False))
        # 같은 입력이면 ID 가 안정적이다.
        self.assertEqual([it["id"] for it in items], [it["id"] for it in parse_answerpick(ANSWER_HTML)])
        # 홈(`/`) 정적 목록처럼 `events/slug.html` 상대링크도 같은 절대 URL·ID 로 풀린다.
        home_like = ANSWER_HTML.replace(
            'href="gangnam-culture-foundation-pr-survey-2026.html"',
            'href="events/gangnam-culture-foundation-pr-survey-2026.html"')
        self.assertEqual([it["id"] for it in parse_answerpick(home_like)], [it["id"] for it in items])
        for bad in ("<html><body>no list</body></html>",
                    '<ul class="list"><li class="row"><h3>일반 li</h3></li></ul>',
                    '<li class="item is-card"><div class="item-content"></div></li>'):
            with self.subTest(bad=bad[:24]):
                with self.assertRaises(ValueError):
                    parse_answerpick(bad)

    def test_clean_helpers(self):
        self.assertEqual(_clean_deadline("2026-12-27T23:00:00+09:00"), "2026-12-27 23:00")
        self.assertEqual(_clean_deadline("2026-12-27 23:30"), "2026-12-27 23:30")
        self.assertEqual(_clean_deadline("2026-12-31"), "2026-12-31")
        self.assertEqual(_clean_deadline("D-2"), "D-2")
        self.assertEqual(_clean_deadline(None), "")
        self.assertEqual(_clean_url("javascript:alert(1)"), "")
        self.assertEqual(_clean_url("ftp://example.com/x"), "")
        self.assertEqual(_clean_url("https://example.com/a"), "https://example.com/a")
        self.assertEqual(_clean_url(" http://example.com/b "), "http://example.com/b")

    # ------------------------------------------------------------------ 기준선 · 새 항목 · 중복
    def test_first_run_baseline_saves_seen_ids_with_zero_alerts(self):
        alerts, state = self.module.check(self.cfg, {})
        self.assertEqual(alerts, [])
        self.assertEqual(set(state["seen_ids"]), set(URLS))
        self.assertEqual(len(state["seen_ids"]["today_radar"]), 2)
        self.assertEqual(len(state["seen_ids"]["daily_ssalmeok"]), 2)
        self.assertEqual(len(state["seen_ids"]["utilpick"]), 2)
        self.assertEqual(len(state["seen_ids"]["silsuryung"]), 2)
        self.assertEqual(len(state["seen_ids"]["answerpick"]), 3)
        self.assertEqual(set(state["initialized"]), set(URLS))
        self.assertEqual(state["last_summary"]["new"], 0)
        self.assertEqual(len(self.world.calls), 5)
        for call in self.world.calls:
            self.assertEqual(call["method"], "GET")
            self.assertIn("giveaway-watch", call["headers"].get("User-Agent", ""))
            self.assertEqual(call["timeout"], 15.0)
        # 같은 응답으로 다시 돌면 알림은 여전히 0건.
        alerts2, state2 = self.module.check(self.cfg, state)
        self.assertEqual(alerts2, [])
        self.assertEqual(state2["seen_ids"], state["seen_ids"])

    def test_new_items_digest_alert_then_seen_only_after_sent(self):
        state = self._baseline()
        self.world.bodies[URLS["utilpick"]] = utilpick_json(extra=[{
            "slug": "kr-new-1", "title": "새로 올라온 설문 이벤트",
            "deadline_kst": "2026-12-28 10:00",
            "url": "https://form.naver.com/response/NEW1", "expired": False}])
        self.world.bodies[URLS["silsuryung"]] = SIL_HTML.replace(
            "</ul>",
            '<li><h3>새 머니디데이 이벤트</h3>'
            '<p>마감: <time datetime="2026-12-29T18:00:00+09:00">12.29 18:00</time></p>'
            '<p><a href="https://forms.gle/NEW2">주최 기관 공지에서 확인하기 →</a></p></li>\n</ul>')

        alerts, new_state = self.module.check(self.cfg, state)
        self.assertEqual(len(alerts), 1)
        alert = alerts[0]
        self.assertEqual(alert.module, "giveaway_watch")
        self.assertTrue(alert.key.startswith("giveaway_watch:"))
        lines = alert.text.splitlines()
        self.assertEqual(lines[0], "🎁 새 경품·이벤트 2건 (유틸픽 1 · 머니디데이 1)")
        # 항목당 2줄: 제목 줄 / 마감·링크 줄
        self.assertEqual(lines[1], "1) [유틸픽] 새로 올라온 설문 이벤트")
        self.assertEqual(lines[2], "마감 2026-12-28 10:00 · https://form.naver.com/response/NEW1")
        self.assertEqual(lines[3], "2) [머니디데이] 새 머니디데이 이벤트")
        self.assertEqual(lines[4], "마감 2026-12-29 18:00 · https://forms.gle/NEW2")
        self.assertEqual(len(lines), 5)
        # 발송 전에는 새 ID 가 seen_ids 에 없다(재시도 가능).
        self.assertNotIn("kr-new-1", new_state["seen_ids"]["utilpick"])
        self.assertEqual(len(new_state["seen_ids"]["silsuryung"]), 2)
        # 발송 전에 다시 확인하면 같은 알림이 다시 나온다.
        retry_alerts, _ = self.module.check(self.cfg, new_state)
        self.assertEqual([a.key for a in retry_alerts], [alert.key])
        # 발송 성공 후에만 seen_ids 에 추가 → 다음 확인은 0건.
        self.module.on_alerts_sent(new_state, alerts)
        self.assertIn("kr-new-1", new_state["seen_ids"]["utilpick"])
        self.assertEqual(len(new_state["seen_ids"]["silsuryung"]), 3)
        alerts_after, final_state = self.module.check(self.cfg, new_state)
        self.assertEqual(alerts_after, [])
        self.assertEqual(final_state["seen_ids"], new_state["seen_ids"])

    def test_more_than_10_new_items_shows_10_and_rest_count(self):
        state = self._baseline()
        extra = [{"slug": f"kr-new-{i:02d}", "title": f"신규 이벤트 {i:02d}",
                  "deadline_kst": "2026-12-30 23:59",
                  "url": f"https://form.naver.com/response/N{i:02d}", "expired": False}
                 for i in range(13)]
        self.world.bodies[URLS["utilpick"]] = utilpick_json(extra=extra)
        alerts, new_state = self.module.check(self.cfg, state)
        self.assertEqual(len(alerts), 1)
        text = alerts[0].text
        self.assertIn("🎁 새 경품·이벤트 13건 (유틸픽 13)", text)
        self.assertIn("10) [유틸픽] 신규 이벤트 09", text)
        self.assertNotIn("11) [유틸픽]", text)
        self.assertTrue(text.endswith("… 외 3건"))
        # `… 외 3건` 까지 포함해 13건 모두 발송 성공 후 seen_ids 에 들어간다.
        self.module.on_alerts_sent(new_state, alerts)
        self.assertEqual(len(new_state["seen_ids"]["utilpick"]), 2 + 13)
        alerts_after, _ = self.module.check(self.cfg, new_state)
        self.assertEqual(alerts_after, [])

    def test_seen_ids_cap_400_per_source_and_on_alerts_sent_cap(self):
        # 405개 기준선 → 소스당 상한 400개만 저장.
        events = [{"slug": f"kr-bulk-{i:04d}", "title": f"벌크 {i}",
                   "deadline_kst": "2026-12-30 23:59",
                   "url": f"https://form.naver.com/response/B{i}", "expired": False}
                  for i in range(405)]
        self.world.bodies[URLS["utilpick"]] = json.dumps({"events": events}, ensure_ascii=False)
        state = self._baseline()
        self.assertEqual(len(state["seen_ids"]["utilpick"]), SEEN_IDS_LIMIT)
        self.assertEqual(len(state["seen_ids"]["silsuryung"]), 2)
        # on_alerts_sent 도 400 상한을 지킨다(오래된 것부터 밀려남, 새 ID 유지).
        state = {"seen_ids": {"utilpick": [f"id-{i}" for i in range(395)]}}
        alert = Alert(key="giveaway_watch:x", text="t", module="giveaway_watch",
                      meta={"new_ids": {"utilpick": [f"new-{i}" for i in range(20)]}})
        self.module.on_alerts_sent(state, [alert])
        self.assertEqual(len(state["seen_ids"]["utilpick"]), SEEN_IDS_LIMIT)
        self.assertEqual(state["seen_ids"]["utilpick"][-1], "new-19")
        self.assertNotIn("id-0", state["seen_ids"]["utilpick"])

    def test_answerpick_baseline_stores_full_active_list_over_400(self):
        from modules.giveaway_watch import SOURCE_SEEN_IDS_LIMITS

        # 앤서픽은 활성 공고 전체(2026-12-28 904건)가 한 목록에 내려와 기본 400 상한을 넘는다.
        self.assertGreaterEqual(SOURCE_SEEN_IDS_LIMITS["answerpick"], 904)
        items = "".join(
            '<li class="item is-card" data-cat="vote" data-reward-type="gift"><div class="item-content">'
            f'<h3 class="item-title"><a href="bulk-{i:04d}.html">벌크 이벤트 {i:04d}</a></h3></div>'
            '<div class="item-foot"><span class="dday" data-urgency="soon"><span class="num">D-7</span>'
            '<span class="date">2027.01.03(일) 23:59</span></span></div></li>\n'
            for i in range(904))
        self.world.bodies[URLS["answerpick"]] = f'<ul class="list">{items}</ul>'
        state = self._baseline()
        self.assertEqual(len(state["seen_ids"]["answerpick"]), 904)
        # 400 상한을 넘는 꼬리 항목(401~904번째)이 새 항목으로 오인되지 않는다.
        alerts, state2 = self.module.check(self.cfg, state)
        self.assertEqual(alerts, [])
        self.assertEqual(len(state2["seen_ids"]["answerpick"]), 904)
        self.world.bodies[URLS["answerpick"]] = (
            f'<ul class="list">{items}'
            '<li class="item is-card"><div class="item-content"><h3 class="item-title">'
            '<a href="bulk-new.html">새로 올라온 이벤트</a></h3></div></li></ul>')
        alerts2, state3 = self.module.check(self.cfg, state2)
        self.assertEqual(len(alerts2), 1)
        self.assertIn("새로 올라온 이벤트", alerts2[0].text)
        self.assertIn("앤서픽 1", alerts2[0].text)
        self.module.on_alerts_sent(state3, alerts2)
        self.assertEqual(len(state3["seen_ids"]["answerpick"]), 905)

    # ------------------------------------------------------------------ 1곳 실패 격리
    def test_one_source_failure_others_still_work(self):
        state = self._baseline()
        self.world.overrides[URLS["utilpick"]] = HttpResponse(500, {}, "server error")
        self.world.bodies[URLS["silsuryung"]] = SIL_HTML.replace(
            "</ul>",
            '<li><h3>실패 중에도 들어온 새 이벤트</h3>'
            '<p><a href="https://forms.gle/OK1">확인하기 →</a></p></li>\n</ul>')
        alerts, new_state = self.module.check(self.cfg, state)
        self.assertEqual(len(alerts), 1)
        self.assertIn("새 경품·이벤트 1건 (머니디데이 1)", alerts[0].text)
        self.assertIn("실패 중에도 들어온 새 이벤트", alerts[0].text)
        summary = new_state["last_summary"]["sources"]
        self.assertFalse(summary["utilpick"]["ok"])
        self.assertIn("HTTP 500", summary["utilpick"]["error"])
        self.assertTrue(summary["silsuryung"]["ok"])
        self.assertIn("utilpick", new_state["last_error"])
        # 실패한 소스의 seen_ids 는 그대로 보존된다.
        self.assertEqual(len(new_state["seen_ids"]["utilpick"]), 2)
        self.assertTrue(any("[ERROR] giveaway_watch:utilpick" in line for line in self.logs))

    def test_source_structure_change_is_isolated_and_recovers_with_baseline(self):
        self.world.overrides[URLS["today_radar"]] = HttpResponse(
            200, {"Content-Type": "text/html"}, "<html><body>redesigned page</body></html>")
        state = self._baseline()
        self.assertFalse(state["last_summary"]["sources"]["today_radar"]["ok"])
        self.assertIn("EVENTS array not found", state["last_summary"]["sources"]["today_radar"]["error"])
        self.assertNotIn("today_radar", state["seen_ids"])
        self.assertNotIn("today_radar", state["initialized"])
        self.assertEqual(set(state["seen_ids"]), set(URLS) - {"today_radar"})
        # 복구된 첫 성공은 기준선으로 조용히 저장(알림 0건).
        del self.world.overrides[URLS["today_radar"]]
        alerts, recovered = self.module.check(self.cfg, state)
        self.assertEqual(alerts, [])
        self.assertEqual(len(recovered["seen_ids"]["today_radar"]), 2)
        self.assertIn("today_radar", recovered["initialized"])

    def test_all_sources_failed_raises_module_error(self):
        for url in URLS.values():
            self.world.overrides[url] = HttpResponse(503, {}, "unavailable")
        with self.assertRaises(ModuleError) as ctx:
            self.module.check(self.cfg, {})
        self.assertIn("all sources failed", str(ctx.exception))
        self.assertEqual(len(self.world.calls), 5)

    def test_empty_events_is_a_source_error_not_baseline(self):
        self.world.bodies[URLS["daily_ssalmeok"]] = json.dumps({"events": []})
        alerts, state = self.module.check(self.cfg, {})
        self.assertEqual(alerts, [])
        self.assertFalse(state["last_summary"]["sources"]["daily_ssalmeok"]["ok"])
        self.assertIn("no events parsed", state["last_summary"]["sources"]["daily_ssalmeok"]["error"])
        self.assertEqual(len(state["seen_ids"]["today_radar"]), 2)

    # ------------------------------------------------------------------ 보안 · 상한
    def test_triedit_and_non_whitelisted_hosts_are_blocked(self):
        self.assertNotIn("triedit.kr", ALLOWED_HOSTS)
        for cfg in (
            {"sources": {"utilpick": {"url": "https://triedit.kr/events"}}},
            {"sources": {"today_radar": {"url": "https://evil.example.com/"}}},
            {"allow_hosts": ["triedit.kr"]},
            {"allow_hosts": ["utilpick.com", "triedit.kr"]},
        ):
            with self.subTest(cfg=cfg):
                with self.assertRaises(ModuleConfigError):
                    self.module.check(cfg, {})
        self.assertEqual(self.world.calls, [])

    def test_redirect_to_triedit_is_blocked_per_source(self):
        self.world.overrides[URLS["utilpick"]] = HttpResponse(
            302, {"Location": "https://triedit.kr/events"}, b"")
        alerts, state = self.module.check(self.cfg, {})
        self.assertEqual(alerts, [])
        summary = state["last_summary"]["sources"]
        self.assertFalse(summary["utilpick"]["ok"])
        self.assertIn("ssrf blocked", summary["utilpick"]["error"])
        self.assertIn("triedit.kr", summary["utilpick"]["error"])
        # 다른 3곳은 기준선 저장 완료.
        self.assertEqual(set(state["seen_ids"]), set(URLS) - {"utilpick"})
        # 요청은 허용 호스트에만 나갔다 — triedit.kr 로는 요청 0회.
        urls = [call["url"] for call in self.world.calls]
        self.assertFalse(any("triedit.kr" in url for url in urls))
        self.assertEqual(len(urls), 5)

    def test_answerpick_robots_api_v1_is_never_requested(self):
        # robots.txt `Disallow: /api/v1/` — 설정 검증 단계에서 경로를 거부한다(대소문자·인코딩·끝슬래시 변형 포함).
        for url in ("https://minmax10.com/api/v1/events",
                    "https://minmax10.com/api/v1/",
                    "https://minmax10.com/api/v1",
                    "https://minmax10.com/API/V1/events",
                    "https://minmax10.com/api/%76%31/events",
                    "https://minmax10.com/api/./v1/events"):
            with self.subTest(url=url):
                with self.assertRaises(ModuleConfigError):
                    load_module_config({"sources": {"answerpick": {"url": url}}})
                with self.assertRaises(ModuleConfigError):
                    self.module.check({"sources": {"answerpick": {"url": url}}}, {})
        # fetch_source_text 직접 호출도 요청 전에(주입형 fetcher 포함) 차단한다.
        calls = []

        def fetcher(url, cfg):
            calls.append(url)
            return ANSWER_HTML

        with self.assertRaises(FetchError):
            fetch_source_text("https://minmax10.com/api/v1/events", load_module_config({}),
                              fetcher=fetcher)
        self.assertEqual(calls, [])
        self.assertEqual(self.world.calls, [])
        # 허용 경로(`/events/`, 홈 `/`)는 통과.
        self.assertFalse(_robots_blocked("https://minmax10.com/events/"))
        self.assertFalse(_robots_blocked("https://minmax10.com/"))
        self.assertTrue(_robots_blocked("https://minmax10.com/api/v1/events"))
        self.assertFalse(_robots_blocked("https://utilpick.com/events"))

    def test_answerpick_redirect_to_api_v1_hop_is_blocked_before_request(self):
        self.world.overrides[URLS["answerpick"]] = HttpResponse(
            302, {"Location": "https://minmax10.com/api/v1/events"}, b"")
        alerts, state = self.module.check(self.cfg, {})
        self.assertEqual(alerts, [])
        summary = state["last_summary"]["sources"]
        self.assertFalse(summary["answerpick"]["ok"])
        self.assertIn("robots.txt disallowed path", summary["answerpick"]["error"])
        self.assertNotIn("answerpick", state["seen_ids"])
        # 다른 4곳은 기준선 저장 완료. 리다이렉트 홉 포함 `/api/v1/` 요청은 0회.
        self.assertEqual(set(state["seen_ids"]), set(URLS) - {"answerpick"})
        urls = [call["url"] for call in self.world.calls]
        self.assertFalse(any("/api/v1/" in url for url in urls))
        self.assertEqual(len(urls), 5)

    def test_response_size_cap_blocks_oversized_body(self):
        big = '{"events":[{"slug":"x","title":"t","url":"https://example.com","pad":"' + "x" * 20000 + '"}]}'
        self.world.bodies[URLS["utilpick"]] = big
        alerts, state = self.module.check(dict(self.cfg, max_response_bytes=10000), {})
        self.assertEqual(alerts, [])
        summary = state["last_summary"]["sources"]
        self.assertFalse(summary["utilpick"]["ok"])
        self.assertIn("larger than allowed", summary["utilpick"]["error"])
        self.assertEqual(set(state["seen_ids"]), set(URLS) - {"utilpick"})
        # 기본 2MB 상한: 2,000,001 바이트 응답도 거부.
        self.world.bodies[URLS["utilpick"]] = "x" * 2_000_001
        alerts2, state2 = self.module.check(self.cfg, {})
        self.assertEqual(alerts2, [])
        self.assertFalse(state2["last_summary"]["sources"]["utilpick"]["ok"])
        self.assertIn("larger than allowed", state2["last_summary"]["sources"]["utilpick"]["error"])

    def test_timeout_option_is_passed_to_request(self):
        self.module.check(dict(self.cfg, request_timeout_seconds=7), {})
        self.assertEqual(len(self.world.calls), 5)
        self.assertTrue(all(call["timeout"] == 7.0 for call in self.world.calls))

    def test_private_dns_is_blocked_without_any_request(self):
        module = GiveawayWatchModule({}, transport=self.transport, now_fn=lambda: self.now,
                                     log=self.logs.append, resolver=fakes.private_resolver)
        with self.assertRaises(ModuleError) as ctx:
            module.check(self.cfg, {})
        self.assertIn("ssrf blocked", str(ctx.exception))
        self.assertEqual(self.world.calls, [])

    # ------------------------------------------------------------------ 주입형 fetcher
    def test_injectable_fetcher_works_without_transport(self):
        calls = []
        bodies = dict(self.world.bodies)

        def fetcher(url, cfg):
            calls.append(url)
            self.assertEqual(cfg["request_timeout_seconds"], 15)
            return bodies[url]

        module = GiveawayWatchModule({}, fetcher=fetcher, now_fn=lambda: self.now,
                                     log=self.logs.append)
        self.assertIsNone(module.transport)
        alerts, state = module.check(self.cfg, {})
        self.assertEqual(alerts, [])
        self.assertEqual(len(calls), 5)
        self.assertEqual(set(state["seen_ids"]), set(URLS))
        # fetcher 가 바이트열을 돌려줘도 되고, 새 항목은 알림이 나온다.
        bodies[URLS["today_radar"]] = TODAY_HTML.replace(
            "    ];\n", '      ,{ id: "ev_new", title: "새 레이더 이벤트", dday: "D-3",'
            ' url: "https://example.com/new" }\n    ];\n')
        module2 = GiveawayWatchModule({}, fetcher=lambda url, cfg: bodies[url].encode("utf-8"),
                                      now_fn=lambda: self.now, log=self.logs.append)
        alerts2, _ = module2.check(self.cfg, state)
        self.assertEqual(len(alerts2), 1)
        self.assertIn("새 레이더 이벤트", alerts2[0].text)
        # fetcher 가 상한 초과를 돌려주거나 예외를 던지면 그 소스만 실패.
        def bad_fetcher(url, cfg):
            if url == URLS["utilpick"]:
                return "x" * 50000
            if url == URLS["silsuryung"]:
                raise RuntimeError("boom")
            return bodies[url]

        module3 = GiveawayWatchModule({}, fetcher=bad_fetcher, now_fn=lambda: self.now,
                                      log=self.logs.append)
        alerts3, state3 = module3.check(dict(self.cfg, max_response_bytes=10000), {})
        self.assertEqual(alerts3, [])
        self.assertIn("larger than allowed", state3["last_summary"]["sources"]["utilpick"]["error"])
        self.assertIn("fetcher failed", state3["last_summary"]["sources"]["silsuryung"]["error"])

    # ------------------------------------------------------------------ 워커 연동
    def test_worker_registration_enable_rule_and_live_lock_untouched(self):
        import worker as worker_mod
        from worker import Worker

        with tempfile.TemporaryDirectory() as tmp:
            base = {"poll_slice_seconds": 1, "commands": {"enabled": False},
                    "telegram_commands": {"enabled": False}, "auto_update": {"enabled": False}}
            with mock.patch.object(worker_mod, "lock_path_for",
                                   side_effect=AssertionError("live worker.lock must not be touched")):
                off = dict(base, modules={"giveaway_watch": {"enabled": False,
                                                            "interval_seconds": 10800}})
                w_off = Worker(off, {}, Path(tmp), transport=self.transport,
                               now_fn=lambda: self.now, resolver=fakes.public_resolver,
                               log=self.logs.append)
                self.assertIn("giveaway_watch", w_off.modules)
                self.assertNotIn("giveaway_watch", w_off.enabled_module_names())

                on = dict(base, modules={"giveaway_watch": {"enabled": True,
                                                           "interval_seconds": 10800}})
                w_on = Worker(on, {}, Path(tmp), transport=self.transport,
                              now_fn=lambda: self.now, resolver=fakes.public_resolver,
                              log=self.logs.append)
                self.assertIn("giveaway_watch", w_on.enabled_module_names())
                self.world.calls.clear()
                result = w_on.run_module("giveaway_watch")
                self.assertTrue(result["ok"])
                self.assertEqual(result["alerts"], 0)
                self.assertEqual(len(self.world.calls), 5)
                saved = w_on.state["modules"]["giveaway_watch"]
                self.assertEqual(set(saved["seen_ids"]), set(URLS))
                self.assertEqual(w_on.interval_for("giveaway_watch"), 10800)
                # interval_overrides 로 10초를 넣어도 3시간 하한으로 클램프된다.
                w_on.state["interval_overrides"]["giveaway_watch"] = 10
                self.assertEqual(w_on.interval_for("giveaway_watch"), 10800)
            self.assertFalse((Path(tmp) / "worker.lock").exists())

    def test_worker_runs_end_to_end_new_alert_and_seen_after_delivery(self):
        from worker import Worker

        with tempfile.TemporaryDirectory() as tmp:
            config = {"poll_slice_seconds": 1, "commands": {"enabled": False},
                      "telegram_commands": {"enabled": False}, "auto_update": {"enabled": False},
                      "modules": {"giveaway_watch": {"enabled": True, "interval_seconds": 10800}}}
            w = Worker(config, {}, Path(tmp), transport=self.transport,
                       now_fn=lambda: self.now, resolver=fakes.public_resolver,
                       log=self.logs.append)
            self.assertEqual(w.run_module("giveaway_watch")["alerts"], 0)
            self.world.bodies[URLS["utilpick"]] = utilpick_json(extra=[{
                "slug": "kr-new-9", "title": "워커 경유 새 이벤트",
                "deadline_kst": "2026-12-29 23:59",
                "url": "https://form.naver.com/response/W9", "expired": False}])
            self.now += 10800
            result = w.run_module("giveaway_watch")
            self.assertTrue(result["ok"])
            self.assertEqual(result["alerts"], 1)
            self.assertTrue(any("워커 경유 새 이벤트" in text for text in w.emitted))
            seen = w.state["modules"]["giveaway_watch"]["seen_ids"]["utilpick"]
            self.assertIn("kr-new-9", seen)                     # 텔레그램 미설정 → 로그 발송 처리 후 기록
            self.assertEqual(w.run_module("giveaway_watch")["alerts"], 0)

    def test_format_new_items_alert_without_deadline_and_truncation(self):
        shown = [{"source_key": "today_radar", "source_label": "오늘의 공짜 레이더",
                  "title": "제목 " + "가" * 200, "url": "https://example.com/long",
                  "deadline": ""}]
        text = format_new_items_alert(shown, total_new=1)
        lines = text.splitlines()
        self.assertEqual(lines[0], "🎁 새 경품·이벤트 1건 (오늘의 공짜 레이더 1)")
        self.assertTrue(lines[1].startswith("1) [오늘의 공짜 레이더] 제목"))
        self.assertEqual(lines[2], "https://example.com/long")
        self.assertNotIn("… 외", text)


if __name__ == "__main__":
    unittest.main()

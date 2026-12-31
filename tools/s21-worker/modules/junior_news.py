#!/usr/bin/env python3
"""modules/junior_news.py — 「주니어 오늘 신문」 매일 자동 발행 모듈 (초안, 기본 비활성).

매일 07:00 KST 1회(1일 1회):
  ① 공개 RSS 수집 — allow_hosts 화이트리스트 + security.validate_public_url SSRF 가드
  ② 내장 정적 역사 샘플 + 수집 기사로 일간 이슈 JSON(issues/YYYY-MM-DD.json) 초안 생성
     (정답 answer_key 는 공개 산출물과 분리 — 비공개 로컬 state.answer_keys 에만 날짜별 보관해 재채점용)
  ③ 경량 SVG 카드(<=200KB, XML 이스케이프) 생성
  ④ Draft PR 페이로드 빌더 — 실제 git/PR 제출은 주입된 어댑터만 수행, 기본 dry-run

초안 범위: 무료 Gemini 가공·실제 PR 생성·텔레그램 가족방 발송은 후속 단계(어댑터/훅).
`main` 직접 푸시는 구조적으로 거부한다(헤드 브랜치가 main/master 면 DirectMainPushError).

RSS 소스 메모(2026-12-27 실측 1회 GET 확인):
  - 1순위 NASA(www.nasa.gov/feed/, 기사 링크는 science.nasa.gov) + 어린이·과학 피드 6곳:
      Science News Explores, 어린이동아(cdn.kids.donga.com RSS), 소년한국일보(kidshankook.kr RSS),
      NewsForKids, ESA Space Science, ScienceDaily — 모두 200 + RSS/Atom + items>=1, 로그인 불필요.
  - 제외: kid.chosun.com RSS(200 이지만 2020-08 이후 갱신 중단·http 링크), dongascience.com(RSS 404,
    robots Disallow: /), dogonews.com/feed(404), esa Top_News(404).
  - korea.kr RSS 는 2026-07-01 중단, 기상청 날씨누리 RSS 는 2025-02 중단 공지.
  - 날짜 간 중복 차단: 발행 성공한 기사의 URL·정규화 제목을 state.seen_article_urls /
    seen_article_titles(각 최대 200건)에 남기고, 다음 날 이미 본 기사는 건너뛰어 새 기사로만 채운다.
  - 게임 피드(2026-12-30 실측 1회 GET 확인): Nintendo Life(www.nintendolife.com/feeds/news),
    Nintendo Everything(nintendoeverything.com/feed/) — 모두 200 + RSS 2.0 + items>=1, 로그인 불필요.
    성인·폭력 게임 기사는 GAME_BLOCKED_TERMS 로 걸러 아이들이 볼 게임 소식만 싣는다.
  - 아재개그 중복 차단: 발행 성공한 호의 개그 질문(정규화)을 state.seen_joke_questions 에 남기고,
    다음 호에는 아직 안 쓴 개그부터 고른다(풀을 다 쓰면 새 주기로 리셋).
"""

from __future__ import annotations

import copy
import html
import ipaddress
import json
import re
import subprocess
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple
from urllib.parse import urlsplit
from xml.etree import ElementTree as ET
from xml.sax import saxutils

from security import SecretRedactor, SecurityError, collect_env_secrets, follow_safe_request, validate_public_url

try:
    from .base import Alert, BaseModule, ModuleConfigError, ModuleMetadata
    from .junior_news_html import (PublicHtmlError, apply_issue_to_repo_dir, check_public_html,
                                   extract_issue_date, extract_issue_number, render_issue_html,
                                   strip_private_info)
except ImportError:  # pragma: no cover
    from modules.base import Alert, BaseModule, ModuleConfigError, ModuleMetadata
    from junior_news_html import (PublicHtmlError, apply_issue_to_repo_dir, check_public_html,
                                  extract_issue_date, extract_issue_number, render_issue_html,
                                  strip_private_info)

VERSION = "0.1.0-draft"
KST = timezone(timedelta(hours=9))

IMAGE_MODE = "svg_or_telegram"
SVG_MAX_BYTES = 200_000
MAX_FEED_BYTES = 512 * 1024
MAX_ITEMS_PER_FEED = 5
MAX_TEXT = 400
MAX_HISTORY_ENTRIES = 30
MAX_SEEN_ARTICLES = 200  # seen_article_urls / seen_article_titles 각 상한(하루 ~5건 × 30일 이상)
PUBLIC_PAGE_URL = "https://narcionv-dev.github.io/junior-news-web/"
DEFAULT_TARGET_REPO = "narcionv-dev/junior-news-web"
DEFAULT_PR_COMMAND_TIMEOUT = 60
DEFAULT_HTML_MAX_ARCHIVE_LINKS = 10
PR_URL_RE = re.compile(r"https://github\.com/[^\s]+/pull/\d+")
HISTORY_SOURCE_URL = "https://ko.wikipedia.org/"  # 내장 역사 샘플의 공개 출처 링크
PR_BODY_MAX_BYTES = 1500
PROTECTED_BRANCHES = ("main", "master")
# base 브랜치 이름은 git 인자·refspec 한 토큰으로 안전해야 한다(옵션 인젝션·refspec 조작 차단).
BASE_BRANCH_RE = re.compile(r"^[A-Za-z0-9._/-]+$")
GIT_COMMIT_SHA_RE = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")  # SHA-1 40자 · SHA-256 64자
DISPATCH_PENDING_TEXT = "검수 대기"

# 일요일 주간 복습 퀴즈 특별판 — 지난 월~토 6일 공개 이슈 요약에서 3~5문제를 낸다.
SUNDAY_REVIEW_EDITION = "sunday_review"
SUNDAY_REVIEW_MIN_QUESTIONS = 3
SUNDAY_REVIEW_MAX_QUESTIONS = 5
SUNDAY_REVIEW_WINDOW_DAYS = 6
RECENT_ISSUES_MAX = 14
REVIEW_IMPORTANT_KEYWORDS = ("최초", "발사", "발견", "발표", "개발", "세계", "역사", "우주",
                             "수상", "신기록", "오픈", "공개", "계약", "돌파")
REVIEW_FALLBACK_DISTRACTORS = ("오늘의 날씨와 기온 안내", "이번 주 점심 급식 메뉴", "주말 숙제와 준비물 목록")
MAX_STORED_ANSWER_KEYS = 30  # 비공개 로컬 state 에 보관하는 날짜별 정답지 상한(최근 30회)

# 학교명 패턴 — '초등학교' 같은 일반어 단독은 막지 않고(수집률 보호), 앞에 이름이 붙은
# 실제 학교명(예: '햇살초등학교')만 차단한다. 특정 학교명은 config.blocked_terms 로도 막는다.
SCHOOL_TERM_PATTERN = re.compile(r"[가-힣]{2,}(?:초등학교|중학교|고등학교|유치원|어린이집)")

DEFAULT_START = (7, 0)      # 07:00 KST
DEFAULT_DEADLINE = (7, 25)  # 07:25 KST
DEFAULT_DISPATCH_TIME = "07:30"          # 가족방 텔레그램 발송 시각(KST)
DEFAULT_DISPATCH_CHAT_ID_ENV = "JUNIOR_NEWS_CHAT_ID"
FALLBACK_CHAT_ID_ENV = "TELEGRAM_CHAT_ID"
DISPATCH_TIME_RE = re.compile(r"^(\d{1,2}):(\d{2})$")
DEFAULT_BACKOFF_SECONDS = (600, 1200)  # 10분, 20분

# 텔레그램 /junior 수동 실시간 발송 — 광고·홍보성 제목 제외 키워드와 우선 피드.
LIVE_PROMO_KEYWORDS = ("서포터즈", "모집", "출범", "협찬", "광고", "이벤트 참여",
                       "프로모션", "증정", "체험단", "기자단", "경품", "쿠폰")
KOREAN_KIDS_FEED_IDS = ("kids_donga", "kids_hankook")  # 어린이동아 · 소년한국일보
LIVE_MAX_ITEMS = 3
LIVE_TITLE_MAX = 80
DEFAULT_MAX_ATTEMPTS = 3               # 최초 1 + 재시도 2

DEFAULT_ALLOW_HOSTS = [
    "www.nasa.gov",
    "science.nasa.gov",  # NASA 피드 item 링크 호스트
    "www.snexplores.org",
    "cdn.kids.donga.com",  # 어린이동아 RSS 호스트
    "kids.donga.com",
    "www.kidshankook.kr",
    "newsforkids.net",
    "www.esa.int",
    "www.sciencedaily.com",
    "www.nintendolife.com",  # 게임 피드 RSS·item 링크 호스트
    "nintendoeverything.com",
    "www.korea.kr",
    "www.weather.go.kr",
    "www.kasa.go.kr",
]

# 2026-12-27 실측 검증된 기본 피드 — 1순위 NASA, 새 기사가 없으면 다음 피드에서 끌어와 채운다.
DEFAULT_FEEDS: List[Dict[str, str]] = [
    {"id": "nasa", "name": "NASA", "category": "science", "url": "https://www.nasa.gov/feed/"},
    {"id": "snexplores", "name": "Science News Explores", "category": "science",
     "url": "https://www.snexplores.org/feed"},
    {"id": "kids_donga", "name": "어린이동아", "category": "society",
     "url": "https://cdn.kids.donga.com/rss/gns_allArticle.xml"},
    {"id": "kids_hankook", "name": "소년한국일보", "category": "society",
     "url": "https://www.kidshankook.kr/rss/allArticle.xml"},
    {"id": "newsforkids", "name": "NewsForKids", "category": "society",
     "url": "https://newsforkids.net/feed/"},
    {"id": "esa", "name": "ESA 우주과학", "category": "science",
     "url": "https://www.esa.int/rssfeed/Our_Activities/Space_Science"},
    {"id": "sciencedaily", "name": "ScienceDaily", "category": "science",
     "url": "https://www.sciencedaily.com/rss/top/science.xml"},
    {"id": "nintendolife", "name": "Nintendo Life", "category": "game",
     "url": "https://www.nintendolife.com/feeds/news"},
    {"id": "nintendoeverything", "name": "Nintendo Everything", "category": "game",
     "url": "https://nintendoeverything.com/feed/"},
]

SECTION_DEFS: Tuple[Tuple[str, str], ...] = (
    ("society", "사회·경제"),
    ("science", "과학·우주"),
    ("sports", "스포츠·문화"),
    ("history", "역사·상식"),
    ("it", "IT·생활"),
    ("language", "영어·어휘"),
)
SECTION_IDS = tuple(sid for sid, _ in SECTION_DEFS)
FEED_CATEGORIES = SECTION_IDS + ("game",)

KOREAN_WEEKDAYS = ("월", "화", "수", "목", "금", "토", "일")

# 내장 정적 역사 샘플 — 오늘의 역사(초등 눈높이). 실제 사실만 넣는다.
HISTORY_SAMPLES: List[Dict[str, Any]] = [
    {"month_day": "01-15", "year": 2001, "title": "위키백과가 처음 문을 열었어요",
     "description": "누구나 함께 글을 고칠 수 있는 온라인 백과사전 '위키백과'가 2001년 1월 15일에 시작됐어요."},
    {"month_day": "03-01", "year": 1919, "title": "3·1 운동이 일어났어요",
     "description": "1919년 3월 1일, 조선 사람들이 나라의 독립을 외치며 평화롭게 만세 운동을 했어요."},
    {"month_day": "04-12", "year": 1961, "title": "유리 가가린이 인류 최초로 우주에 다녀왔어요",
     "description": "1961년 4월 12일, 소련의 우주비행사 유리 가가린이 보스토크 1호를 타고 지구 궤도를 한 바퀴 돌았어요."},
    {"month_day": "07-20", "year": 1969, "title": "아폴로 11호가 달에 착륙했어요",
     "description": "1969년 7월 20일, 닐 암스트롱과 버즈 올드린이 인류 최초로 달 표면을 걸었어요."},
    {"month_day": "08-24", "year": 2006, "title": "명왕성이 행성에서 빠졌어요",
     "description": "2006년 8월 24일, 국제천문연맹이 명왕성을 '왜소행성'으로 나누면서 태양계 행성은 8개가 됐어요."},
    {"month_day": "10-04", "year": 1957, "title": "인류 최초의 인공위성 스푸트니크 1호가 발사됐어요",
     "description": "1957년 10월 4일, 소련이 지구를 도는 첫 인공위성 스푸트니크 1호를 쏘아 올렸어요."},
    {"month_day": "10-09", "year": 1446, "title": "훈민정음(한글)이 세상에 나왔어요",
     "description": "1446년, 세종대왕이 백성이 쉽게 글을 읽고 쓰도록 만든 훈민정음이 반포됐어요."},
    {"month_day": "12-26", "year": 1991, "title": "소련이 해체됐어요",
     "description": "1991년 12월 26일, 소련 최고회의가 해체를 선언하면서 큰 나라 하나가 여러 나라로 나뉘었어요."},
]

# 내장 아재개그 풀 — 가족·주니어 눈높이의 건전한 한국어 말장난 문답(매일 1개 순환).
# 날짜(day-of-year) 기준 결정적 선택이라 같은 날은 같은 개그, 이틀 연속은 다른 개그다.
DAILY_JOKES: List[Dict[str, str]] = [
    {"question": "세상에서 가장 뜨거운 과일은?", "answer": "천도복숭아! (천 도=1000도라서)"},
    {"question": "세상에서 가장 추운 바다는?", "answer": "썰렁해!"},
    {"question": "소가 웃으면?", "answer": "우하하하!"},
    {"question": "고래가 크게 소리치면?", "answer": "고래고래!"},
    {"question": "원숭이가 웃으면?", "answer": "우끼끼!"},
    {"question": "닭이 추우면?", "answer": "닭살이 돋아요!"},
    {"question": "눈사람이 웃으면?", "answer": "눈웃음!"},
    {"question": "곤충 중에 가장 졸린 곤충은?", "answer": "잠자리!"},
    {"question": "학이 공부하러 가는 곳은?", "answer": "학교!"},
    {"question": "세상에서 가장 큰 나무는?", "answer": "대나무!"},
    {"question": "세상에서 가장 작은 나무는?", "answer": "소나무!"},
    {"question": "사자가 가장 좋아하는 말은?", "answer": "사자성어!"},
    {"question": "세상에서 가장 친절한 바다는?", "answer": "친절해!"},
    {"question": "세상에서 가장 궁금한 바다는?", "answer": "궁금해!"},
    {"question": "세상에서 가장 사랑하는 바다는?", "answer": "사랑해!"},
    {"question": "세상에서 가장 시원한 바다는?", "answer": "시원해!"},
    {"question": "세상에서 가장 행복한 바다는?", "answer": "행복해!"},
    {"question": "왕이 넘어지면?", "answer": "킹콩!"},
    {"question": "아몬드가 죽으면?", "answer": "다이아몬드!"},
    {"question": "사과가 웃으면?", "answer": "풋사과!"},
    {"question": "물고기의 반대말은?", "answer": "불고기!"},
    {"question": "곰이 뜨거운 물에 목욕하면?", "answer": "곰탕!"},
    {"question": "아기가 쿨쿨 잠을 자면?", "answer": "아기자기!"},
    {"question": "왕이 비를 흠뻑 맞으면?", "answer": "왕비!"},
    {"question": "미국에 비가 내리면?", "answer": "USB! (US+비)"},
    {"question": "가장 빨리 도망치는 닭은?", "answer": "후다닭!"},
    {"question": "머리보다 높은 곳에 있는 과일은?", "answer": "키위! (키 위)"},
    {"question": "숫자 5와 2가 만나면 되는 채소는?", "answer": "오이! (오+이)"},
    {"question": "4와 2가 만나서 '다!' 하고 외치면 되는 음료는?", "answer": "사이다! (사+이+다)"},
    {"question": "숫자 1000과 4가 만나면 날개가 생기는 것은?", "answer": "천사! (천+사)"},
    {"question": "물 위에 둥둥 뜨는 과일은?", "answer": "배!"},
    {"question": "잠꾸러기가 좋아하는 과일은?", "answer": "자두! (자도 자도)"},
    {"question": "배가 춥다고 말하는 채소는?", "answer": "배추! (배 추워)"},
    {"question": "떠나는 친구를 붙잡는 채소는?", "answer": "가지! (가지 마)"},
    {"question": "세상에서 가장 쉬운 숫자는?", "answer": "190000! (십구만)"},
    {"question": "세상에서 가장 지루한 중학교는?", "answer": "로딩 중!"},
    {"question": "목수가 가장 좋아하는 요일은?", "answer": "목요일!"},
    {"question": "칠면조는 얼굴이 몇 개일까?", "answer": "일곱 개! (七面鳥)"},
    {"question": "마당에 장독이 딱 하나 있는 나라는?", "answer": "독일! (독 하나)"},
    {"question": "산이 엉엉 우는 도시는?", "answer": "울산!"},
    {"question": "빵이 배꼽 잡고 웃으면?", "answer": "빵 터진다!"},
    {"question": "바나나가 킥킥 웃으면?", "answer": "바나나킥!"},
    {"question": "밭에서 '감자 캐냐?' 하고 묻는 나라는?", "answer": "케냐!"},
    {"question": "임금님의 딸과 이름이 같은 도시는?", "answer": "공주!"},
    {"question": "시장에서 파를 덤으로 주는 도시는?", "answer": "파주!"},
]

MAX_SEEN_JOKES = len(DAILY_JOKES)  # seen_joke_questions 상한 = 풀 크기(다 쓰면 새 주기로 리셋)

# 게임 코너 전용 어린이 안전 필터 — 성인·폭력·잔혹 게임 기사는 공개 이슈에서 뺀다.
GAME_BLOCKED_TERMS: Tuple[str, ...] = (
    "성인 게임", "성인게임", "19금", "청소년 이용불가", "청불", "선정적", "잔혹", "폭력적",
    "살인", "고어", "도박", "자살",
    "Grand Theft Auto", "GTA 3", "GTA 4", "GTA 5", "GTA 6", "GTA V", "GTA VI",
    "Call of Duty", "Resident Evil", "Mortal Kombat", "Bayonetta", "Doom", "Cyberpunk",
    "Dead by Daylight", "Silent Hill", "Diablo", "Elden Ring", "Dark Souls", "Bloodborne",
    "Red Dead", "Battlefield", "Wolfenstein", "Dying Light", "The Last of Us",
    "God of War", "Assassin's Creed", "Far Cry", "Hitman", "Manhunt",
)

DEFAULTS: Dict[str, Any] = {
    "enabled": False,
    "interval_seconds": 600,
    "format_mode": "default",
    "start": list(DEFAULT_START),
    "deadline": list(DEFAULT_DEADLINE),
    "max_attempts": DEFAULT_MAX_ATTEMPTS,
    "backoff_seconds": list(DEFAULT_BACKOFF_SECONDS),
    "feeds": DEFAULT_FEEDS,
    "allow_hosts": DEFAULT_ALLOW_HOSTS,
    "timeout_seconds": 15,
    "max_feed_bytes": MAX_FEED_BYTES,
    "max_items_per_feed": MAX_ITEMS_PER_FEED,
    "svg_max_bytes": SVG_MAX_BYTES,
    "attach_svg": True,
    "image_mode": IMAGE_MODE,
    "output_repo": "narcionv-dev/junior-news-web",
    "base_branch": "main",
    "head_branch_prefix": "bot/junior-news-",
    "dry_run": True,
    "auto_merge": False,
    "html_enabled": False,  # 2단계: index.html 자동 렌더링 + 전날 호 아카이브 + Draft PR (옵트인)
    "html_repo_dir": "",  # junior-news-web 로컬 체크아웃 경로 (S21 config.json 에서 옵트인)
    "html_max_archive_links": DEFAULT_HTML_MAX_ARCHIVE_LINKS,
    "pr_command_timeout_seconds": DEFAULT_PR_COMMAND_TIMEOUT,
    "blocked_terms": [],  # 설정 기반 금칙어(아이 이름·학교명 등) — 예시는 빈 목록
    "history_samples": None,  # None 이면 내장 HISTORY_SAMPLES
    "dispatch_enabled": False,  # 07:30 KST 가족방 텔레그램 발송(기본 비활성)
    "dispatch_time": DEFAULT_DISPATCH_TIME,
    "dispatch_chat_id_env": DEFAULT_DISPATCH_CHAT_ID_ENV,
    "public_site_url": PUBLIC_PAGE_URL,
    # True 면 새 정답표(answer_key)를 관리자 TELEGRAM_CHAT_ID 로만 별도 직송(기본 비활성).
    "send_answer_key_telegram": False,
}


class JuniorNewsError(Exception):
    """junior_news 모듈 공통 오류. 비밀값을 메시지에 담지 않는다."""


class CollectError(JuniorNewsError):
    """수집 단계 실패."""


class FeedFormatError(JuniorNewsError):
    """RSS 응답 크기/형식 오류."""


class XmlSafetyError(FeedFormatError):
    """DOCTYPE/ENTITY 등 허용하지 않는 XML."""


class SvgSizeError(JuniorNewsError):
    """SVG 카드가 크기 제한을 넘음."""


class IssueValidationError(JuniorNewsError):
    """이슈 JSON 스키마 검증 실패."""


class AnswerKeyError(JuniorNewsError):
    """정답지 조회/재채점 오류."""


class DirectMainPushError(JuniorNewsError):
    """보호 브랜치(main/master) 직접 푸시 시도."""


# ---------------------------------------------------------------------------
# 설정
# ---------------------------------------------------------------------------

def _int_pair(value: Any, name: str, max_first: int = 23, max_second: int = 59) -> Tuple[int, int]:
    if (not isinstance(value, (list, tuple)) or len(value) != 2
            or any(isinstance(v, bool) or not isinstance(v, int) for v in value)):
        raise ModuleConfigError(f"config value {name} must be [hour, minute]")
    hour, minute = int(value[0]), int(value[1])
    if not (0 <= hour <= max_first and 0 <= minute <= max_second):
        raise ModuleConfigError(f"config value {name} is out of range")
    return hour, minute


def parse_dispatch_time(value: Any) -> Tuple[int, int]:
    """`HH:MM`(KST) 발송 시각을 검증·변환한다."""
    if not isinstance(value, str):
        raise ModuleConfigError("config value dispatch_time must be a HH:MM string")
    match = DISPATCH_TIME_RE.match(value.strip())
    if not match:
        raise ModuleConfigError("config value dispatch_time must be HH:MM")
    hour, minute = int(match.group(1)), int(match.group(2))
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ModuleConfigError("config value dispatch_time out of range (00:00..23:59)")
    return hour, minute


def load_module_config(raw: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    cfg: Dict[str, Any] = copy.deepcopy(DEFAULTS)
    if isinstance(raw, dict):
        cfg.update(raw)

    cfg["start"] = _int_pair(cfg.get("start"), "start")
    cfg["deadline"] = _int_pair(cfg.get("deadline"), "deadline")
    if tuple(cfg["deadline"]) <= tuple(cfg["start"]):
        raise ModuleConfigError("config value deadline must be after start")

    attempts = cfg.get("max_attempts")
    if isinstance(attempts, bool) or not isinstance(attempts, int) or not (1 <= attempts <= 5):
        raise ModuleConfigError("config value max_attempts must be an integer 1..5")

    backoffs = cfg.get("backoff_seconds")
    if (not isinstance(backoffs, (list, tuple)) or not backoffs
            or any(isinstance(v, bool) or not isinstance(v, int) or v < 60 for v in backoffs)):
        raise ModuleConfigError("config value backoff_seconds must be a list of integers >= 60")
    cfg["backoff_seconds"] = [int(v) for v in backoffs]

    allow = cfg.get("allow_hosts")
    if not isinstance(allow, list) or not allow or not all(isinstance(h, str) and h.strip() for h in allow):
        raise ModuleConfigError("config value allow_hosts must be a non-empty list of strings")

    feeds = cfg.get("feeds")
    if not isinstance(feeds, list):
        raise ModuleConfigError("config value feeds must be a list")
    normalized: List[Dict[str, str]] = []
    seen_ids = set()
    for feed in feeds:
        if not isinstance(feed, dict):
            raise ModuleConfigError("feeds entries must be objects")
        fid = str(feed.get("id") or "").strip()
        url = feed.get("url")
        category = str(feed.get("category") or "").strip()
        if not fid or fid in seen_ids or not isinstance(url, str) or not url.strip():
            raise ModuleConfigError("feeds entries need unique id and url")
        if category not in FEED_CATEGORIES:
            raise ModuleConfigError(f"unknown feed category: {category}")
        seen_ids.add(fid)
        normalized.append({"id": fid, "name": str(feed.get("name") or fid).strip(),
                           "category": category, "url": url.strip()})
    cfg["feeds"] = normalized

    svg_max = cfg.get("svg_max_bytes")
    if isinstance(svg_max, bool) or not isinstance(svg_max, int) or not (1024 <= svg_max <= SVG_MAX_BYTES):
        raise ModuleConfigError(f"config value svg_max_bytes must be an integer 1024..{SVG_MAX_BYTES}")

    for key, minimum in (("timeout_seconds", 1), ("max_feed_bytes", 1024), ("max_items_per_feed", 1)):
        value = cfg.get(key)
        if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
            raise ModuleConfigError(f"config value {key} must be an integer >= {minimum}")

    base_branch = str(cfg.get("base_branch") or "").strip()
    prefix = str(cfg.get("head_branch_prefix") or "").strip()
    if not base_branch or not prefix:
        raise ModuleConfigError("base_branch and head_branch_prefix must be non-empty strings")
    cfg["base_branch"] = validate_base_branch(base_branch)
    if prefix.lower().lstrip("/") in PROTECTED_BRANCHES:
        raise ModuleConfigError("head_branch_prefix must not target a protected branch")
    if cfg.get("image_mode") != IMAGE_MODE:
        raise ModuleConfigError(f"config value image_mode must be {IMAGE_MODE!r}")
    if cfg.get("auto_merge"):
        # 초안 단계: 자동 병합은 지원하지 않는다(초기 2주 Draft PR 전용).
        raise ModuleConfigError("auto_merge is not supported in this draft (Draft PR only)")

    if not isinstance(cfg.get("html_enabled"), bool):
        raise ModuleConfigError("config value html_enabled must be a boolean")
    html_repo_dir = cfg.get("html_repo_dir")
    if not isinstance(html_repo_dir, str):
        raise ModuleConfigError("config value html_repo_dir must be a string")
    cfg["html_repo_dir"] = html_repo_dir.strip()
    max_links = cfg.get("html_max_archive_links")
    if isinstance(max_links, bool) or not isinstance(max_links, int) or not (1 <= max_links <= 50):
        raise ModuleConfigError("config value html_max_archive_links must be an integer 1..50")
    pr_timeout = cfg.get("pr_command_timeout_seconds")
    if isinstance(pr_timeout, bool) or not isinstance(pr_timeout, int) or not (5 <= pr_timeout <= 600):
        raise ModuleConfigError("config value pr_command_timeout_seconds must be an integer 5..600")

    blocked = cfg.get("blocked_terms")
    if not isinstance(blocked, list) or any(not isinstance(t, str) or not t.strip() for t in blocked):
        raise ModuleConfigError("config value blocked_terms must be a list of non-empty strings")
    cfg["blocked_terms"] = [t.strip() for t in blocked]

    if not isinstance(cfg.get("dispatch_enabled"), bool):
        raise ModuleConfigError("config value dispatch_enabled must be a boolean")
    if not isinstance(cfg.get("send_answer_key_telegram"), bool):
        raise ModuleConfigError("config value send_answer_key_telegram must be a boolean")
    hour, minute = parse_dispatch_time(cfg.get("dispatch_time"))
    cfg["dispatch_time"] = f"{hour:02d}:{minute:02d}"
    chat_env = cfg.get("dispatch_chat_id_env")
    if not isinstance(chat_env, str) or not chat_env.strip():
        raise ModuleConfigError("config value dispatch_chat_id_env must be a non-empty string")
    cfg["dispatch_chat_id_env"] = chat_env.strip()
    site_url = cfg.get("public_site_url")
    if (not isinstance(site_url, str) or not site_url.strip().lower().startswith("https://")
            or not is_valid_public_url(site_url)):
        raise ModuleConfigError("config value public_site_url must be an https public URL")
    site_url = site_url.strip()
    cfg["public_site_url"] = site_url if site_url.endswith("/") else site_url + "/"
    return cfg


# ---------------------------------------------------------------------------
# 텍스트/XML 안전 유틸
# ---------------------------------------------------------------------------

_TAG_RE = re.compile(r"<[^>]{0,500}>")
_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def clean_text(value: Any, *, max_length: int = MAX_TEXT) -> str:
    """HTML 태그 제거·엔티티 복원·개인정보 제거·공백 정리·길이 제한. 결과는 '평문'이다."""
    if not isinstance(value, str):
        return ""
    text = _TAG_RE.sub(" ", value)
    text = html.unescape(text)
    text = _TAG_RE.sub(" ", text)  # 엔티티로 숨은 태그(&lt;script&gt;)까지 제거
    text = _CTRL_RE.sub(" ", text)
    text = strip_private_info(text)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:max_length]


def xml_escape(value: Any, *, max_length: int = MAX_TEXT) -> str:
    """XML 1.0 금지 문자 제거 후 이스케이프 (텍스트 노드용)."""
    text = clean_text(value, max_length=max_length)
    text = "".join(ch for ch in text if not (0xD800 <= ord(ch) <= 0xDFFF) and ch not in "\ufffe\uffff")
    return saxutils.escape(text)


def xml_attr(value: Any, *, max_length: int = MAX_TEXT) -> str:
    """속성값용 이스케이프(따옴표 포함)."""
    text = clean_text(value, max_length=max_length)
    text = "".join(ch for ch in text if not (0xD800 <= ord(ch) <= 0xDFFF) and ch not in "\ufffe\uffff")
    return saxutils.escape(text, {'"': "&quot;", "'": "&apos;"})


def is_valid_public_url(value: Any) -> bool:
    """공개 http(s) URL 인지(스킴·호스트·사설/로컬 호스트 거부, DNS 없음)."""
    if not isinstance(value, str):
        return False
    url = value.strip()
    if not url or any(ch.isspace() for ch in url):
        return False
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
    except ValueError:
        return False
    if parts.scheme.lower() not in ("http", "https"):
        return False
    if parts.username or parts.password or not host or "." not in host:
        return False
    if host == "localhost" or host.endswith(".local") or host.endswith(".localhost"):
        return False
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None
    if ip is not None and (ip.is_private or ip.is_loopback or ip.is_link_local
                           or ip.is_reserved or ip.is_unspecified or ip.is_multicast):
        return False
    return True


def _iter_text_values(value: Any):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for v in value.values():
            yield from _iter_text_values(v)
    elif isinstance(value, (list, tuple)):
        for v in value:
            yield from _iter_text_values(v)


_NON_WORD_RE = re.compile(r"[\W_]+", re.UNICODE)


def _normalize_blocked_text(value: Any) -> str:
    """공백·구두점·기호 제거 + 소문자 정규화 — '하 늘.이' 같은 금칙어 우회를 막는다."""
    return _NON_WORD_RE.sub("", str(value).casefold())


def find_blocked_content(value: Any, blocked_terms: Sequence[str] = ()) -> List[str]:
    """값(문자열·딕셔너리·목록) 안의 금칙어와 학교명 패턴을 찾는다(중복 제거).

    금칙어는 공백·구두점·대소문자를 무시한 정규화 형태로 비교한다(우회 차단).
    """
    terms: List[Tuple[str, str]] = []
    for raw_term in (blocked_terms or ()):
        if isinstance(raw_term, str) and raw_term.strip():
            norm = _normalize_blocked_text(raw_term)
            if norm:
                terms.append((raw_term.strip(), norm))
    hits: List[str] = []
    seen = set()
    for text in _iter_text_values(value):
        folded = _normalize_blocked_text(text)
        for term, norm_term in terms:
            if norm_term in folded and f"term:{term}" not in seen:
                seen.add(f"term:{term}")
                hits.append(f"blocked term: {term}")
        for match in SCHOOL_TERM_PATTERN.finditer(text):
            token = match.group(0)
            if f"school:{token}" not in seen:
                seen.add(f"school:{token}")
                hits.append(f"school name pattern: {token}")
    return hits


def _public_content(issue: Dict[str, Any]) -> Dict[str, Any]:
    """금칙어 검사 대상 — 기사 본문·제목·퀴즈 프롬프트. daily_joke(고정 풀)는 검사하지 않는다."""
    return {key: issue.get(key) for key in ("title", "summary_lines", "sections", "game_news", "quiz")}


def format_dispatch_status(published: bool, url: Any = None, *, date_str: Optional[str] = None,
                           title: str = "주니어 오늘 신문") -> str:
    """07:30 가족방 발송용 1줄 상태 문구.

    published=False 면 공개 링크를 붙이지 않고 '검수 대기' 안내만 돌려준다.
    published=True 이고 유효한 공개 URL 이 있을 때만 링크를 포함한다.
    """
    label = f"{title} {date_str}".strip() if date_str else title
    if published:
        if is_valid_public_url(url):
            return f"📰 {label} — 발행 완료! {str(url).strip()}"
        return f"📰 {label} — 발행 완료(검수 확인됨)"
    return f"📰 {label} — 아직 발행 전이에요. {DISPATCH_PENDING_TEXT} 중이에요."


def resolve_dispatch_chat_id(env: Optional[Dict[str, Any]], cfg: Dict[str, Any]) -> str:
    """발송 chat_id — dispatch_chat_id_env(기본 JUNIOR_NEWS_CHAT_ID) 우선, 없으면 TELEGRAM_CHAT_ID 폴백."""
    env = env if isinstance(env, dict) else {}
    env_name = str(cfg.get("dispatch_chat_id_env") or DEFAULT_DISPATCH_CHAT_ID_ENV).strip()
    chat_id = str(env.get(env_name or DEFAULT_DISPATCH_CHAT_ID_ENV) or "").strip()
    if chat_id:
        return chat_id
    return str(env.get(FALLBACK_CHAT_ID_ENV) or "").strip()


def resolve_answer_key_chat_id(env: Optional[Dict[str, Any]]) -> str:
    """정답표 직송 chat_id — 가족방(JUNIOR_NEWS_CHAT_ID) 이 아닌 관리자 TELEGRAM_CHAT_ID 만."""
    env = env if isinstance(env, dict) else {}
    return str(env.get(FALLBACK_CHAT_ID_ENV) or "").strip()


def dispatch_decision(cfg: Dict[str, Any], state: Dict[str, Any], now: float) -> Dict[str, Any]:
    """지금(기본 07:30 KST) 텔레그램 발송을 해야 하는지 판단한다(상태를 바꾸지 않는다)."""
    now_dt = datetime.fromtimestamp(float(now), KST)
    today = now_dt.strftime("%Y-%m-%d")
    hour, minute = parse_dispatch_time(cfg.get("dispatch_time", DEFAULT_DISPATCH_TIME))
    due_dt = now_dt.replace(hour=hour, minute=minute, second=0, microsecond=0)
    base: Dict[str, Any] = {"date": today, "run": False}
    if state.get("last_dispatched_date") == today:
        return {**base, "reason": "already_dispatched"}
    if now < due_dt.timestamp():
        return {**base, "reason": "before_dispatch_time"}
    return {**base, "run": True, "reason": "dispatch_window"}


def issue_public_url(public_site_url: Any, date_str: str) -> str:
    """오늘 호의 공개 URL — public_site_url 이 '/' 로 끝나지 않으면 붙여 준다."""
    base = str(public_site_url or PUBLIC_PAGE_URL).strip()
    if not base.endswith("/"):
        base += "/"
    return f"{base}?issue={date_str}"


def format_dispatch_message(date_str: str, *, published: bool, url: Any = None,
                            summary: Any = "", daily_joke: Optional[Dict[str, Any]] = None,
                            source_urls: Sequence[Any] = (), title: str = "주니어 오늘 신문",
                            issue: Optional[Dict[str, Any]] = None,
                            edition: Optional[str] = None,
                            sunday_review: bool = False) -> str:
    """07:30 텔레그램 발송 본문(3~5줄).

    published=False(공개 URL 200 미확인)면 기존 '검수 대기' 1줄 문구만 돌려준다(링크 없음).
    published=True 면 상태 1줄 + 1줄 요약 + 오늘의 아재개그 + 출처 URL(있을 때).
    일요일(weekday() == 6)이고 issue.edition == 'sunday_review'(또는 sunday_review 플래그)이면
    맨 위에 '🏆 주니어 오늘 신문 {date} — 일요일 주간 복습 퀴즈 특별판!' 1줄 헤더를 붙인다.
    평일·토요일 본문 포맷은 그대로 유지한다.
    정답지(answer_key)는 어떤 경우에도 넣지 않는다.
    """
    special = is_sunday(date_str) and (
        edition == SUNDAY_REVIEW_EDITION or bool(sunday_review)
        or (isinstance(issue, dict) and (issue.get("edition") == SUNDAY_REVIEW_EDITION
                                          or bool(issue.get("sunday_review")))))
    header = [f"🏆 주니어 오늘 신문 {date_str} — 일요일 주간 복습 퀴즈 특별판!"] if special else []
    if not published:
        return "\n".join(header + [format_dispatch_status(False, None, date_str=date_str, title=title)])
    lines = header + [format_dispatch_status(True, url, date_str=date_str, title=title)]
    lines.append(f"📝 {clean_text(summary, max_length=120) or '오늘의 기사와 퀴즈를 확인해 보세요!'}")
    if not isinstance(daily_joke, dict):
        daily_joke = pick_daily_joke(date_str)
    question = clean_text(daily_joke.get("question"), max_length=80)
    answer = clean_text(daily_joke.get("answer"), max_length=80)
    if question and answer:
        lines.append(f"😄 오늘의 아재개그: Q. {question} / A. {answer}")
    elif question:
        lines.append(f"😄 오늘의 아재개그: Q. {question}")
    source_url = next((str(u).strip() for u in (source_urls or ()) if is_valid_public_url(u)), "")
    if source_url:
        lines.append(f"📎 출처: {source_url}")
    return "\n".join(lines[:5])


def _first_source_url(issue: Dict[str, Any]) -> Optional[str]:
    """발송 메시지의 '출처 URL' — 피드 출처 우선, 없으면 첫 기사 출처 URL."""
    for src in issue.get("sources") or []:
        url = src.get("url") if isinstance(src, dict) else None
        if is_valid_public_url(url):
            return str(url).strip()
    for sec in issue.get("sections") or []:
        for art in (sec.get("articles") if isinstance(sec, dict) else None) or []:
            for url in (art.get("source_urls") if isinstance(art, dict) else None) or []:
                if is_valid_public_url(url):
                    return str(url).strip()
    return None


def _bare_recent_issue(issue: Dict[str, Any]) -> Dict[str, Any]:
    """state.recent_issues 에 남길 공개 요약 1건 — 정답·해설(answer_key)은 넣지 않는다."""
    public = split_public_issue(issue)
    for sec in public.get("sections") or []:
        if not isinstance(sec, dict):
            continue
        for art in sec.get("articles") or []:
            if isinstance(art, dict) and art.get("headline"):
                urls = art.get("source_urls") or []
                source_url = urls[0] if urls else art.get("source_url")
                return {"date": public.get("date"),
                        "headline": clean_text(art.get("headline"), max_length=160),
                        "summary": clean_text(art.get("summary") or art.get("headline")),
                        "topic": clean_text(sec.get("name") or sec.get("id"), max_length=40),
                        "source_url": str(source_url).strip() if is_valid_public_url(source_url) else None}
    lines = public.get("summary_lines") or []
    return {"date": public.get("date"),
            "headline": clean_text(lines[0] if lines else public.get("title"), max_length=160),
            "summary": clean_text(" ".join(str(x) for x in lines), max_length=MAX_TEXT),
            "topic": "", "source_url": _first_source_url(public)}


# ---------------------------------------------------------------------------
# 텔레그램 /junior 수동 실시간 발송
# ---------------------------------------------------------------------------

def is_promotional_title(title: Any) -> bool:
    """광고·홍보성 제목 휴리스틱 — 공백·구두점·대소문자를 무시하고 홍보 키워드가 있으면 True."""
    folded = _normalize_blocked_text(title)
    if not folded:
        return False
    return any(_normalize_blocked_text(k) in folded for k in LIVE_PROMO_KEYWORDS
               if _normalize_blocked_text(k))


def select_live_items(items: Sequence[Dict[str, Any]], *, blocked_terms: Sequence[str] = (),
                      limit: int = LIVE_MAX_ITEMS) -> List[Dict[str, Any]]:
    """실시간 발송용 기사 선정 — 광고성·금칙어·중복 제외, 한국어 어린이 신문(kids_donga·kids_hankook) 우선 섞기."""
    candidates: List[Dict[str, Any]] = []
    seen_links, seen_titles = set(), set()
    for item in items:
        if not isinstance(item, dict):
            continue
        title = item.get("title")
        link = str(item.get("link") or "").strip()
        norm_title = normalize_article_title(title)
        if not link or not str(title or "").strip():
            continue
        if link in seen_links or (norm_title and norm_title in seen_titles):
            continue
        if is_promotional_title(title):
            continue
        if find_blocked_content([title, item.get("summary"), item.get("source_name")], blocked_terms):
            continue
        if (str(item.get("category") or "") == "game"
                and find_blocked_content([title, item.get("summary"), item.get("source_name")],
                                         GAME_BLOCKED_TERMS)):
            continue  # 성인·폭력 게임 기사는 실시간 발송에서도 제외
        seen_links.add(link)
        if norm_title:
            seen_titles.add(norm_title)
        candidates.append(item)
    kids = [it for it in candidates if str(it.get("feed_id") or "") in KOREAN_KIDS_FEED_IDS]
    others = [it for it in candidates if str(it.get("feed_id") or "") not in KOREAN_KIDS_FEED_IDS]
    mixed: List[Dict[str, Any]] = []
    # 어린이 신문을 먼저 1건, 그다음 다른 피드와 번갈아 섞어 최대 limit 건.
    while len(mixed) < max(0, int(limit)) and (kids or others):
        if kids:
            mixed.append(kids.pop(0))
        if len(mixed) < max(0, int(limit)) and others:
            mixed.append(others.pop(0))
    return mixed


def _live_issue_redactor(redactor: Any, env: Optional[Dict[str, Any]]) -> Any:
    if redactor is not None and callable(getattr(redactor, "redact", None)):
        return redactor
    return SecretRedactor(collect_env_secrets(env if isinstance(env, dict) else {}))


def format_live_issue(state: Optional[Dict[str, Any]], now: float, *,
                      cfg: Optional[Dict[str, Any]] = None,
                      transport: Any = None,
                      resolver: Optional[Callable[[str, int], List[str]]] = None,
                      log: Optional[Callable[[str], None]] = None,
                      env: Optional[Dict[str, Any]] = None,
                      redactor: Any = None,
                      collector: Optional[Callable[..., Tuple[List[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]]]]] = None,
                      ) -> str:
    """텔레그램 /junior 수동 실시간 발송 본문(4~6줄).

    피드를 실시간 수집(collector 주입 가능, 기본 collect_feeds)하고 state.seen_article_urls /
    seen_article_titles 로 이미 나간 기사를 빼고, 광고·홍보성 제목과 금칙어 기사를 제외한 뒤
    한국어 어린이 신문을 우선 섞어 2~3건 + 오늘의 아재개그 + 공개 URL 을 돌려준다.
    일요일이면 맨 위에 주간 복습 특별판 헤더를 붙인다. answer_key·정답·해설은 넣지 않으며
    외부 오류 시 1줄 친절 안내만 돌려준다. 결과는 SecretRedactor 를 통과한다.
    """
    state = state if isinstance(state, dict) else {}
    today = datetime.fromtimestamp(float(now), KST).strftime("%Y-%m-%d")
    redact = _live_issue_redactor(redactor, env)
    try:
        live_cfg = load_module_config(cfg if isinstance(cfg, dict) else None)
        fetch = collector or collect_feeds
        collected, _sources, _errors = fetch(
            live_cfg["feeds"], allow_hosts=live_cfg["allow_hosts"], transport=transport,
            resolver=resolver, timeout=live_cfg["timeout_seconds"],
            max_feed_bytes=live_cfg["max_feed_bytes"], max_items=live_cfg["max_items_per_feed"],
            log=log)
    except Exception as exc:  # noqa: BLE001 — 어떤 수집 오류든 1줄 안내로 끝낸다
        if log:
            log(f"[WARN] junior live issue failed: {type(exc).__name__}")
        return redact.redact(f"📰 주니어 오늘 신문 {today} — 지금은 뉴스를 불러오지 못했어요. "
                             "잠시 뒤 다시 /junior 로 시도해 주세요.")
    fresh = filter_unseen_items(collected or [], state.get("seen_article_urls") or [],
                                state.get("seen_article_titles") or [])
    items = select_live_items(fresh, blocked_terms=live_cfg["blocked_terms"], limit=LIVE_MAX_ITEMS)
    if not items:
        message = "지금은 새 기사가 없어요" if collected else "지금은 뉴스를 불러오지 못했어요"
        return redact.redact(f"📰 주니어 오늘 신문 {today} — {message}. "
                             "잠시 뒤 다시 /junior 로 확인해 주세요.")
    if is_sunday(today):
        lines = [f"🏆 주니어 오늘 신문 {today} — 일요일 주간 복습 퀴즈 특별판!"]
    else:
        lines = [f"📰 주니어 오늘 신문 {today} — 실시간 소식"]
    for item in items:
        lines.append(f"• {clean_text(item.get('title'), max_length=LIVE_TITLE_MAX)}")
    joke = pick_daily_joke(today, state.get("seen_joke_questions"))
    lines.append(f"😄 오늘의 아재개그: Q. {clean_text(joke.get('question'), max_length=80)} / "
                 f"A. {clean_text(joke.get('answer'), max_length=80)}")
    lines.append(f"🔗 {issue_public_url(live_cfg['public_site_url'], today)}")
    return redact.redact("\n".join(lines[:6]))


# ---------------------------------------------------------------------------
# RSS 파싱·수집
# ---------------------------------------------------------------------------

_ATOM_NS = "{http://www.w3.org/2005/Atom}"


def _prolog_doctype(data: bytes) -> bytes:
    """XML 루트 요소 이전(prolog)의 DOCTYPE 선언 구간만 대문자로 돌려준다.

    본문 CDATA 안의 '<!DOCTYPE html>' 같은 리터럴은 선언이 아니므로 무시한다.
    """
    i, n = 0, len(data)
    if data[:3] == b"\xef\xbb\xbf":
        i = 3
    while i < n:
        while i < n and data[i : i + 1] in b" \t\r\n":
            i += 1
        if data[i : i + 2] == b"<?":
            end = data.find(b"?>", i + 2)
            i = n if end < 0 else end + 2
            continue
        if data[i : i + 4] == b"<!--":
            end = data.find(b"-->", i + 4)
            i = n if end < 0 else end + 3
            continue
        if data[i : i + 9].upper() == b"<!DOCTYPE":
            end = data.find(b">", i)
            return data[i : (n if end < 0 else end + 1)].upper()
        return b""
    return b""


def _reject_unsafe_xml(data: bytes) -> None:
    """DOCTYPE 내부 서브셋(internal subset)·ENTITY 선언을 거부한다(XXE·billion laughs 방지)."""
    doctype = _prolog_doctype(data)
    if doctype and (b"[" in doctype or b"<!ENTITY" in doctype):
        raise XmlSafetyError("내부 ENTITY 선언이 있는 XML 은 받지 않습니다 (XXE 방지)")
    if doctype and (b"SYSTEM" in doctype or b"PUBLIC" in doctype):
        raise XmlSafetyError("외부 DTD(SYSTEM/PUBLIC)를 참조하는 XML 은 받지 않습니다")


def parse_rss(xml_bytes: bytes, *, allow_hosts: Sequence[str], max_items: int = MAX_ITEMS_PER_FEED,
              max_bytes: int = MAX_FEED_BYTES) -> List[Dict[str, str]]:
    """RSS 2.0 / Atom XML 을 안전하게 파싱한다.

    - DOCTYPE/ENTITY 선언 거부(XXE·billion laughs), 크기 제한
    - item 링크는 https + allow_hosts 를 통과해야만 채택(출처 링크 없는 기사는 버린다)
    """
    if not isinstance(xml_bytes, (bytes, bytearray)):
        raise FeedFormatError("RSS 응답이 bytes 가 아닙니다")
    data = bytes(xml_bytes)
    if len(data) > max_bytes:
        raise FeedFormatError(f"RSS 응답 크기 초과: {len(data)} > {max_bytes}")
    _reject_unsafe_xml(data)
    try:
        root = ET.fromstring(data)
    except ET.ParseError as exc:
        raise FeedFormatError(f"RSS XML 해석 실패: {exc}") from None

    raw_items: List[Tuple[str, str, str]] = []
    if root.tag == "rss" or root.find("channel") is not None:
        for item in root.findall(".//item"):
            raw_items.append((
                item.findtext("title") or "",
                (item.findtext("link") or "").strip(),
                item.findtext("description") or "",
            ))
    else:
        for entry in root.iter(f"{_ATOM_NS}entry"):
            link = ""
            for node in entry.findall(f"{_ATOM_NS}link"):
                href = (node.get("href") or "").strip()
                rel = (node.get("rel") or "alternate").strip().lower()
                if href and rel == "alternate":
                    link = href
                    break
            raw_items.append((
                entry.findtext(f"{_ATOM_NS}title") or "",
                link,
                entry.findtext(f"{_ATOM_NS}summary") or entry.findtext(f"{_ATOM_NS}content") or "",
            ))

    out: List[Dict[str, str]] = []
    seen = set()
    for raw_title, raw_link, raw_summary in raw_items:
        if len(out) >= max_items:
            break
        title = clean_text(raw_title, max_length=160)
        if not title or not raw_link:
            continue
        try:
            link = validate_public_url(raw_link, allow_hosts, check_dns=False)
        except SecurityError:
            continue
        if link in seen:
            continue
        seen.add(link)
        out.append({"title": title, "link": link,
                    "summary": clean_text(raw_summary, max_length=MAX_TEXT)})
    return out


def collect_feeds(feeds: Sequence[Dict[str, str]], *, allow_hosts: Sequence[str],
                  transport: Any = None, resolver: Any = None, timeout: float = 15,
                  max_feed_bytes: int = MAX_FEED_BYTES, max_items: int = MAX_ITEMS_PER_FEED,
                  log: Optional[Callable[[str], None]] = None) -> Tuple[List[Dict[str, str]], List[Dict[str, Any]], List[Dict[str, str]]]:
    """피드 목록을 SSRF 가드로 수집한다. 반환: (items, sources, errors)."""
    items: List[Dict[str, str]] = []
    sources: List[Dict[str, Any]] = []
    errors: List[Dict[str, str]] = []
    for feed in feeds:
        fid, url, category = feed["id"], feed["url"], feed["category"]
        try:
            final_url, resp = follow_safe_request(
                url, allow_hosts=allow_hosts, transport=transport, timeout=timeout,
                max_bytes=max_feed_bytes, resolver=resolver)
        except SecurityError as exc:
            errors.append({"feed_id": fid, "error": f"{type(exc).__name__}: {exc}"[:160]})
            continue
        if not (200 <= int(resp.status) < 300):
            errors.append({"feed_id": fid, "error": f"HTTP {resp.status}"})
            continue
        try:
            parsed = parse_rss(resp.body, allow_hosts=allow_hosts, max_items=max_items,
                               max_bytes=max_feed_bytes)
        except FeedFormatError as exc:
            errors.append({"feed_id": fid, "error": str(exc)[:160]})
            continue
        source_name = str(feed.get("name") or fid)
        for entry in parsed:
            items.append({"feed_id": fid, "category": category, "source_name": source_name,
                          "title": entry["title"], "link": entry["link"], "summary": entry["summary"]})
        if parsed:
            sources.append({"id": fid, "name": source_name, "category": category,
                            "url": final_url, "item_count": len(parsed)})
        else:
            errors.append({"feed_id": fid, "error": "채택된 기사 없음(링크/제목 확인)"})
        if log:
            log(f"[INFO] junior_news feed {fid}: {len(parsed)} item(s)")
    return items, sources, errors


# ---------------------------------------------------------------------------
# 날짜 간 기사 중복 차단 (seen_article_urls / seen_article_titles)
# ---------------------------------------------------------------------------

def normalize_article_title(value: Any) -> str:
    """제목 비교용 정규화 — 소문자 + 공백·구두점·기호 제거."""
    if not isinstance(value, str):
        return ""
    return _NON_WORD_RE.sub("", value.casefold())


def _clean_seen_list(value: Any) -> List[str]:
    """state 에 저장된 seen 목록을 문자열 전용·중복 없음으로 정리한다."""
    if not isinstance(value, (list, tuple)):
        return []
    out: List[str] = []
    for entry in value:
        if isinstance(entry, str) and entry.strip():
            text = entry.strip()
            if text not in out:
                out.append(text)
    return out


def normalize_joke_question(value: Any) -> str:
    """아재개그 질문 비교용 정규화 — 소문자 + 공백·구두점·기호 제거."""
    if not isinstance(value, str):
        return ""
    return _NON_WORD_RE.sub("", value.casefold())


def filter_unseen_items(items: Sequence[Dict[str, Any]], seen_urls: Sequence[str] = (),
                        seen_titles: Sequence[str] = ()) -> List[Dict[str, Any]]:
    """이미 발행에 쓴 적 있는 URL·정규화 제목을 뺀 '새 기사'만 순서 그대로 돌려준다."""
    urls = set(_clean_seen_list(seen_urls))
    titles = set(_clean_seen_list(seen_titles))
    fresh: List[Dict[str, Any]] = []
    batch_urls, batch_titles = set(), set()
    for item in items:
        link = str(item.get("link") or "").strip()
        norm_title = normalize_article_title(item.get("title"))
        if not link or link in urls or link in batch_urls:
            continue
        if norm_title and (norm_title in titles or norm_title in batch_titles):
            continue
        batch_urls.add(link)
        if norm_title:
            batch_titles.add(norm_title)
        fresh.append(item)
    return fresh


def _append_seen(state: Dict[str, Any], key: str, values: Sequence[str]) -> None:
    merged = _clean_seen_list(state.get(key))
    for value in values:
        if value not in merged:
            merged.append(value)
    state[key] = merged[-MAX_SEEN_ARTICLES:]


def record_seen_articles(state: Dict[str, Any], issue: Dict[str, Any]) -> Dict[str, Any]:
    """발행 성공한 이슈에 실린 피드 기사(내장 역사 샘플 제외)의 URL·정규화 제목을 seen 에 남긴다.

    각 목록은 MAX_SEEN_ARTICLES(200)건 상한을 넘기면 오래된 것부터 버린다.
    """
    urls: List[str] = []
    titles: List[str] = []
    for sec in issue.get("sections") or []:
        if not isinstance(sec, dict):
            continue
        for art in sec.get("articles") or []:
            if not isinstance(art, dict):
                continue
            source_urls = [str(u).strip() for u in (art.get("source_urls") or [])
                           if isinstance(u, str) and u.strip()]
            if source_urls and all(u == HISTORY_SOURCE_URL for u in source_urls):
                continue  # 내장 역사 샘플은 피드 기사가 아니므로 기록하지 않는다
            urls.extend(source_urls)
            norm_title = normalize_article_title(art.get("headline"))
            if norm_title:
                titles.append(norm_title)
    game = issue.get("game_news") if isinstance(issue.get("game_news"), dict) else {}
    for item in game.get("items") or []:
        if not isinstance(item, dict):
            continue
        source_url = str(item.get("source_url") or "").strip()
        if source_url:
            urls.append(source_url)
        norm_title = normalize_article_title(item.get("headline"))
        if norm_title:
            titles.append(norm_title)
    _append_seen(state, "seen_article_urls", urls)
    _append_seen(state, "seen_article_titles", titles)
    return state


def record_seen_joke(state: Dict[str, Any], issue: Dict[str, Any]) -> Dict[str, Any]:
    """발행 성공한 이슈의 아재개그 질문(정규화)을 state.seen_joke_questions 에 남긴다.

    풀(DAILY_JOKES)의 모든 질문을 다 쓴 호를 기록하면 그날 개그 1개만 남기고 새 주기를 시작한다.
    풀에 없는 옛 질문은 정리하고, 같은 질문을 다시 기록해도 중복으로 쌓지 않는다.
    """
    joke = issue.get("daily_joke") if isinstance(issue, dict) else None
    question = joke.get("question") if isinstance(joke, dict) else None
    norm = normalize_joke_question(question)
    if not norm:
        return state
    pool = [normalize_joke_question(j["question"]) for j in DAILY_JOKES]
    known = set(pool)
    if norm not in known:
        return state
    seen: List[str] = []
    for entry in _clean_seen_list(state.get("seen_joke_questions")):
        item = normalize_joke_question(entry)
        if item in known and item not in seen:
            seen.append(item)
    if norm not in seen:
        seen.append(norm)
    if len(seen) >= len(known):
        seen = [norm]  # 한 바퀴 다 씀 → 오늘 개그부터 새 주기
    state["seen_joke_questions"] = seen[-MAX_SEEN_JOKES:]
    return state


# ---------------------------------------------------------------------------
# 역사 샘플 · 초안 퀴즈
# ---------------------------------------------------------------------------

def _validate_date(date_str: Any) -> str:
    if not isinstance(date_str, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date_str):
        raise JuniorNewsError("date must be YYYY-MM-DD")
    datetime.strptime(date_str, "%Y-%m-%d")
    return date_str


def is_sunday(date_str: Any) -> bool:
    """`YYYY-MM-DD` 날짜가 일요일(weekday() == 6)인지. 잘못된 날짜는 False."""
    try:
        _validate_date(date_str)
    except (JuniorNewsError, ValueError):
        return False
    return datetime.strptime(date_str, "%Y-%m-%d").weekday() == 6


def sunday_review_window(date_str: str) -> Tuple[str, str]:
    """일요일 기준 바로 앞 6일(월~토)의 (시작일, 종료일)을 돌려준다."""
    _validate_date(date_str)
    sunday = datetime.strptime(date_str, "%Y-%m-%d")
    start = sunday - timedelta(days=SUNDAY_REVIEW_WINDOW_DAYS)
    end = sunday - timedelta(days=1)
    return start.strftime("%Y-%m-%d"), end.strftime("%Y-%m-%d")


def find_history_sample(date_str: str, samples: Optional[Sequence[Dict[str, Any]]] = None) -> Optional[Dict[str, Any]]:
    """`YYYY-MM-DD` 와 월·일(`month_day`)이 정확히 같은 역사 샘플만 돌려준다. 없으면 None.

    다른 날짜의 사건을 day-of-year 순환 등으로 끌어와 '오늘'로 싣지 않는다.
    """
    _validate_date(date_str)
    pool = list(HISTORY_SAMPLES if samples is None else samples)
    md = date_str[5:10]
    for sample in pool:
        if sample.get("month_day") == md:
            return sample
    return None


def pick_daily_joke(issue_date: str,
                    seen_questions: Optional[Sequence[str]] = None) -> Dict[str, str]:
    """날짜(YYYY-MM-DD)로 매일 결정적으로 아재개그 1개를 고른다.

    day-of-year 순환(1월 1일=0번)에서 시작해 seen_questions(이미 낸 질문, 정규화 비교)에
    없는 첫 개그를 고른다. 풀을 전부 썼으면 날짜 순환 자리로 돌아와 새 주기를 시작한다.
    seen_questions=None 이면 기존과 같이 날짜 순환 그대로다.
    반환값은 사본이라 호출자가 변형해도 DAILY_JOKES 는 그대로다.
    """
    _validate_date(issue_date)
    day_of_year = datetime.strptime(issue_date, "%Y-%m-%d").timetuple().tm_yday
    pool_len = len(DAILY_JOKES)
    start = (day_of_year - 1) % pool_len
    seen = {normalize_joke_question(q) for q in (seen_questions or ()) if isinstance(q, str)}
    seen.discard("")
    if seen:
        for offset in range(pool_len):
            candidate = DAILY_JOKES[(start + offset) % pool_len]
            if normalize_joke_question(candidate["question"]) not in seen:
                return dict(candidate)
    return dict(DAILY_JOKES[start])


def _ordered_choices(correct: str, distractors: Sequence[str], date_str: str) -> Tuple[List[str], int]:
    options = [str(d) for d in distractors[:3] if str(d) != correct]
    options.append(correct)
    shift = sum(ord(ch) for ch in date_str) % len(options)
    options = options[shift:] + options[:shift]
    return options, options.index(correct)


def build_draft_quiz(date_str: str, history_sample: Optional[Dict[str, Any]]) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """초안 템플릿 퀴즈 5문제(객관식·OX) + 서술형 1문항, 정답지 분리 반환.

    활성화 후에는 LLM 작성 퀴즈로 교체하되 같은 스키마를 유지한다.
    오늘과 같은 날짜의 역사 샘플이 없으면(None) 역사 문제 대신 날짜와 무관한 상식 문제를 낸다.
    """
    _validate_date(date_str)
    sample = history_sample or find_history_sample(date_str)
    month_day = date_str[5:10]
    q3_options = ["언제, 어디서, 누가 쓴 기사인지", "제목이 얼마나 자극적인지", "댓글이 많은지", "글씨가 큰지"]
    q5_choices = ["수성", "목성", "지구", "화성"]

    if sample:
        others = [s for s in HISTORY_SAMPLES if s is not sample]
        year = int(sample["year"])
        event_title = str(sample["title"])
        event_desc = str(sample.get("description") or "")
        distractors = [s["title"] for s in others[:3]] or ["첫 달 착륙", "첫 인공위성 발사", "한글 반포"]
        choices1, idx1 = _ordered_choices(event_title, distractors, date_str)
        q1 = {"id": "q1", "type": "multiple_choice",
              "prompt": f"오늘({month_day})과 같은 날, {year}년에 일어난 일은 무엇일까요?",
              "choices": choices1}
        q2 = {"id": "q2", "type": "ox",
              "prompt": f"'{event_title}'은(는) {year}년에 일어났어요."}
        a1 = {"answer": event_title, "answer_index": idx1,
              "explanation": f"{year}년 {month_day}, '{event_title}'. {event_desc}"[:300]}
        a2 = {"answer": True,
              "explanation": f"맞아요. '{event_title}'은(는) {year}년에 일어난 일이에요."}
    else:
        # 같은 날짜의 역사 샘플이 없는 날 — 없는 역사 사건을 지어내지 않고 일반 상식 문제로 채운다.
        answer1 = "서울"
        choices1, idx1 = _ordered_choices(answer1, ["부산", "인천", "대전"], date_str)
        q1 = {"id": "q1", "type": "multiple_choice",
              "prompt": "대한민국의 수도는 어느 도시일까요?",
              "choices": choices1}
        q2 = {"id": "q2", "type": "ox",
              "prompt": "지구는 태양 주위를 돌고 있어요."}
        a1 = {"answer": answer1, "answer_index": idx1,
              "explanation": "대한민국의 수도는 서울이에요."}
        a2 = {"answer": True,
              "explanation": "맞아요. 지구는 태양 주위를 1년에 한 바퀴 돌아요."}

    questions = [
        q1,
        q2,
        {"id": "q3", "type": "multiple_choice",
         "prompt": "기사를 읽을 때 가장 먼저 확인하면 좋은 것은 무엇일까요?",
         "choices": q3_options},
        {"id": "q4", "type": "ox",
         "prompt": "인터넷이나 친구가 말한 내용은 확인하지 않아도 항상 사실이에요."},
        {"id": "q5", "type": "multiple_choice",
         "prompt": "태양계에서 가장 큰 행성은 어느 것일까요?",
         "choices": q5_choices},
    ]
    thought = {"id": "thought", "type": "short_answer",
               "prompt": "오늘 기사 중 가장 궁금했던 점과 그 이유를 200자 이내로 적어 보세요.",
               "max_length": 200}
    quiz = {"generator": "draft_template", "questions": questions, "thought": thought}

    answers = {
        "q1": a1,
        "q2": a2,
        "q3": {"answer": q3_options[0], "answer_index": 0,
               "explanation": "기사의 출처·날짜·쓴 사람을 확인하면 가짜 정보를 가려낼 수 있어요."},
        "q4": {"answer": False,
               "explanation": "인터넷 내용은 꼭 공식 자료나 여러 곳에서 맞는지 확인해요."},
        "q5": {"answer": "목성", "answer_index": 1,
               "explanation": "목성은 태양계에서 가장 큰 행성이에요."},
    }
    answer_key = {"date": date_str, "answers": answers,
                  "thought": {"note": "서술형은 자동 채점하지 않고 부모님이 참고해요.",
                              "keywords": ["궁금", "이유"]}}
    return quiz, answer_key


def _review_entry_text(entry: Dict[str, Any]) -> Tuple[str, str]:
    headline = clean_text(entry.get("headline") or entry.get("title") or "", max_length=160)
    raw_summary = entry.get("summary")
    if raw_summary is None:
        raw_summary = entry.get("summary_lines")
    if isinstance(raw_summary, (list, tuple)):
        raw_summary = " ".join(str(x) for x in raw_summary if isinstance(x, str))
    summary = clean_text(raw_summary or "", max_length=MAX_TEXT) or headline
    return headline, summary


def _review_source_url(entry: Dict[str, Any]) -> Optional[str]:
    url = entry.get("source_url")
    if not url:
        urls = entry.get("source_urls")
        if isinstance(urls, (list, tuple)) and urls:
            url = urls[0]
    if not url:
        url = entry.get("url")
    return str(url).strip() if is_valid_public_url(url) else None


def _review_importance_score(headline: str, summary: str, topic: str, source_url: Optional[str]) -> int:
    haystack = f"{headline} {summary}"
    score = sum(1 for kw in REVIEW_IMPORTANT_KEYWORDS if kw in haystack)
    if source_url:
        score += 2
    if summary and summary != headline:
        score += 1
    if topic:
        score += 1
    return score


def _collect_review_candidates(date_str: str, recent_issues: Optional[Sequence[Dict[str, Any]]],
                               blocked_terms: Sequence[str]) -> List[Dict[str, Any]]:
    """지난 월~토 6일 범위의 recent_issues 에서 중복·금칙어를 걸러 복습 후보를 만든다."""
    start, end = sunday_review_window(date_str)
    candidates: List[Dict[str, Any]] = []
    seen_headlines, seen_urls = set(), set()
    for index, entry in enumerate(recent_issues or ()):
        if not isinstance(entry, dict):
            continue
        raw_date = entry.get("date")
        try:
            _validate_date(raw_date)
        except (JuniorNewsError, ValueError):
            continue
        if not (start <= raw_date <= end):
            continue
        headline, summary = _review_entry_text(entry)
        if not headline:
            continue
        topic = clean_text(entry.get("topic") or entry.get("category") or "", max_length=40)
        if find_blocked_content([headline, summary, topic], blocked_terms):
            continue
        source_url = _review_source_url(entry)
        norm_headline = _normalize_blocked_text(headline)
        if not norm_headline or norm_headline in seen_headlines or (source_url and source_url in seen_urls):
            continue
        seen_headlines.add(norm_headline)
        if source_url:
            seen_urls.add(source_url)
        candidates.append({
            "date": raw_date, "headline": headline, "summary": summary, "topic": topic,
            "source_url": source_url, "index": index,
            "score": _review_importance_score(headline, summary, topic, source_url),
        })
    return candidates


def _review_distractors(correct: str, pool: Sequence[str]) -> List[str]:
    out: List[str] = []
    seen = {_normalize_blocked_text(correct)}
    for item in list(pool) + list(REVIEW_FALLBACK_DISTRACTORS):
        text = clean_text(item, max_length=160)
        norm = _normalize_blocked_text(text)
        if not text or norm in seen:
            continue
        seen.add(norm)
        out.append(text)
        if len(out) == 3:
            break
    return out


def build_sunday_review_quiz(date_str: str, recent_issues: Optional[Sequence[Dict[str, Any]]] = None, *,
                             blocked_terms: Sequence[str] = (),
                             history_sample: Optional[Dict[str, Any]] = None) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """일요일 주간 복습 퀴즈(최대 5문제, 있는 만큼) + 분리된 answer_key.

    - 일요일이 아니거나 지난 월~토 이력이 0건이면 일반 일일 퀴즈(build_draft_quiz)로 폴백한다.
    - 후보가 3건 미만이면 있는 만큼만 출제한다.
    - 정답·해설은 answer_key 에만 넣고 questions 에는 절대 넣지 않는다(공개 JSON·PR·텔레그램 미포함).
    """
    _validate_date(date_str)
    if not is_sunday(date_str):
        return build_draft_quiz(date_str, history_sample)
    candidates = _collect_review_candidates(date_str, recent_issues, blocked_terms)
    if not candidates:
        return build_draft_quiz(date_str, history_sample)

    selected = sorted(candidates, key=lambda c: (-c["score"], -int(c["date"].replace("-", "")),
                                                 c["index"]))[:SUNDAY_REVIEW_MAX_QUESTIONS]
    selected.sort(key=lambda c: (c["date"], c["index"]))
    pool = [c["headline"] for c in candidates]

    questions: List[Dict[str, Any]] = []
    answers: Dict[str, Any] = {}
    for i, cand in enumerate(selected):
        qid = f"q{i + 1}"
        dt = datetime.strptime(cand["date"], "%Y-%m-%d")
        weekday = KOREAN_WEEKDAYS[dt.weekday()]
        md = f"{dt.month}월 {dt.day}일"
        if i % 2 == 0:
            choices, idx = _ordered_choices(cand["headline"],
                                             _review_distractors(cand["headline"], pool),
                                             f"{date_str}:{qid}")
            topic_label = f" '{cand['topic']}'" if cand["topic"] else ""
            questions.append({"id": qid, "type": "multiple_choice",
                              "prompt": f"지난주 {md}({weekday}요일) 신문의{topic_label} 소식은 무엇이었을까요?",
                              "choices": choices})
            answers[qid] = {
                "answer": cand["headline"], "answer_index": idx,
                "explanation": clean_text(f"{md} {weekday}요일 신문에 실린 소식이에요. {cand['summary']}",
                                           max_length=300),
            }
        else:
            questions.append({"id": qid, "type": "ox",
                              "prompt": f"지난주 {md}({weekday}요일) 신문에는 '{cand['headline']}' 소식이 실렸어요."})
            answers[qid] = {
                "answer": True,
                "explanation": clean_text(f"맞아요. {md} {weekday}요일 신문에 '{cand['headline']}' 소식이 실렸어요.",
                                           max_length=300),
            }

    thought = {"id": "thought", "type": "short_answer",
               "prompt": "이번 주 신문에서 가장 기억에 남는 소식과 그 이유를 200자 이내로 적어 보세요.",
               "max_length": 200}
    quiz = {"generator": SUNDAY_REVIEW_EDITION, "questions": questions, "thought": thought}
    answer_key = {"date": date_str, "edition": SUNDAY_REVIEW_EDITION, "answers": answers,
                  "thought": {"note": "서술형은 자동 채점하지 않고 부모님이 참고해요.",
                              "keywords": ["기억", "이유"]}}
    return quiz, answer_key


# ---------------------------------------------------------------------------
# 이슈 JSON 스키마
# ---------------------------------------------------------------------------

QUESTION_FORBIDDEN_KEYS = ("answer", "answer_index", "answer_text", "correct", "correct_index",
                           "correct_answer", "explanation", "solution")


def build_draft_issue(date_str: str, items: Sequence[Dict[str, Any]], *, sources: Sequence[Dict[str, Any]],
                      issue_no: Optional[int] = None, generated_at: Optional[float] = None,
                      history_samples: Optional[Sequence[Dict[str, Any]]] = None,
                      blocked_terms: Sequence[str] = (),
                      recent_issues: Optional[Sequence[Dict[str, Any]]] = None,
                      no_new_articles: bool = False,
                      seen_joke_questions: Optional[Sequence[str]] = None) -> Dict[str, Any]:
    """수집 기사 + 역사 샘플로 일간 이슈 JSON 초안을 만든다(answer_key 포함).

    공개 이슈 생성 경로에서도 금칙어·학교명 패턴을 검사해 걸린 기사는 싣지 않는다.
    """
    _validate_date(date_str)
    by_category: Dict[str, List[Dict[str, Any]]] = {}
    for item in items:
        if find_blocked_content([item.get("title"), item.get("summary"), item.get("source_name")], blocked_terms):
            continue  # 금칙어·학교명이 든 기사는 공개 이슈에서 거부(제외)
        category = item.get("category") if item.get("category") in FEED_CATEGORIES else "society"
        if category == "game" and find_blocked_content(
                [item.get("title"), item.get("summary"), item.get("source_name")], GAME_BLOCKED_TERMS):
            continue  # 성인·폭력 게임 기사는 아이들 게임 코너에서 제외
        by_category.setdefault(category, []).append(item)

    history_sample = find_history_sample(date_str, history_samples)
    history_clean = bool(history_sample) and not find_blocked_content(
        [history_sample.get("title"), history_sample.get("description")], blocked_terms)
    sections: List[Dict[str, Any]] = []
    for sid, name in SECTION_DEFS:
        articles: List[Dict[str, Any]] = []
        if sid == "history" and history_sample and history_clean:
            articles.append({
                "headline": f"{history_sample['year']}년 오늘: {history_sample['title']}",
                "summary": clean_text(history_sample.get("description")),
                "body": clean_text(history_sample.get("description")),
                "source_urls": [HISTORY_SOURCE_URL],
                "source_name": str(history_sample.get("source") or "내장 역사 샘플"),
            })
        for item in by_category.get(sid, []):
            headline = clean_text(item.get("title"), max_length=160)
            summary = clean_text(item.get("summary") or headline, max_length=MAX_TEXT)
            articles.append({"headline": headline, "summary": summary, "body": summary,
                             "source_urls": [item["link"]],
                             "source_name": clean_text(item.get("source_name", ""), max_length=120)})
        sections.append({"id": sid, "name": name, "articles": articles})

    game_items = [
        {"headline": clean_text(item.get("title"), max_length=160),
         "summary": clean_text(item.get("summary") or item.get("title"), max_length=MAX_TEXT),
         "source_url": item["link"],
         "source_name": clean_text(item.get("source_name", ""), max_length=120)}
        for item in by_category.get("game", [])
    ]

    if is_sunday(date_str):
        quiz, answer_key = build_sunday_review_quiz(date_str, recent_issues, blocked_terms=blocked_terms,
                                                    history_sample=history_sample)
    else:
        quiz, answer_key = build_draft_quiz(date_str, history_sample)
    sunday_review = quiz.get("generator") == SUNDAY_REVIEW_EDITION
    daily_joke = pick_daily_joke(date_str, seen_joke_questions)

    date_obj = datetime.strptime(date_str, "%Y-%m-%d")
    weekday = KOREAN_WEEKDAYS[date_obj.weekday()]
    title = f"주니어 오늘 신문 — {date_obj.year}년 {date_obj.month}월 {date_obj.day}일 {weekday}요일"

    headlines = [a["headline"] for sec in sections for a in sec["articles"]]
    summary_lines = list(headlines[:2])
    while len(summary_lines) < 3:
        summary_lines.append("오늘의 퀴즈 5문제와 게임 소식도 함께 봐요!")
    summary_lines = [clean_text(line, max_length=120) for line in summary_lines[:3]]

    ts = time.time() if generated_at is None else float(generated_at)
    generated_iso = datetime.fromtimestamp(ts, KST).isoformat(timespec="seconds")

    issue = {
        "schema_version": 1,
        "date": date_str,
        "weekday": weekday,
        "issue_no": issue_no,
        "title": title,
        "summary_lines": summary_lines,
        "sections": sections,
        "game_news": {"title": "게임 정보", "items": game_items},
        "quiz": quiz,
        "daily_joke": daily_joke,
        "answer_key": answer_key,
        "sources": [dict(s) for s in sources],
        "image_mode": IMAGE_MODE,
        "generated_at": generated_iso,
    }
    if sunday_review:
        issue["edition"] = SUNDAY_REVIEW_EDITION
        issue["sunday_review"] = True
    if no_new_articles:
        issue["no_new_articles"] = True  # 모든 피드가 이미 나간 기사뿐 — 역사·상식·아재개그 폴백 호
    return issue


def validate_issue(issue: Any, *, blocked_terms: Sequence[str] = (),
                   include_answer_key: bool = True) -> List[str]:
    """이슈 JSON 스키마 검증 — 문제 목록을 돌려준다(빈 목록이면 통과).

    include_answer_key=False 는 공개 이슈 검증 모드(정답지·정답 필드가 있으면 실패).
    """
    problems: List[str] = []
    if not isinstance(issue, dict):
        return ["issue must be an object"]
    required = ["date", "sections", "game_news", "quiz", "daily_joke", "sources", "image_mode"]
    if include_answer_key:
        required.append("answer_key")
    for key in required:
        if key not in issue:
            problems.append(f"missing key: {key}")
    if not include_answer_key and "answer_key" in issue:
        problems.append("public issue must not include answer_key")
    if problems:
        return problems
    try:
        _validate_date(issue["date"])
    except (JuniorNewsError, ValueError):
        problems.append("date must be YYYY-MM-DD")
    if issue.get("image_mode") != IMAGE_MODE:
        problems.append(f"image_mode must be {IMAGE_MODE}")
    if "no_new_articles" in issue and not isinstance(issue.get("no_new_articles"), bool):
        problems.append("no_new_articles must be a boolean")

    sections = issue.get("sections")
    if not isinstance(sections, list) or [s.get("id") for s in sections if isinstance(s, dict)] != list(SECTION_IDS):
        problems.append("sections must be the 6 categories in order")
    else:
        for sec in sections:
            articles = sec.get("articles")
            if not isinstance(articles, list):
                problems.append(f"section {sec.get('id')} articles must be a list")
                continue
            for art in articles:
                if not isinstance(art, dict) or not art.get("headline"):
                    problems.append(f"section {sec.get('id')} has an article without headline")
                    continue
                headline = str(art.get("headline"))[:40]
                urls = art.get("source_urls")
                single = art.get("source_url")
                if urls is not None and (not isinstance(urls, list)
                                         or not all(is_valid_public_url(u) for u in urls)):
                    problems.append(f"article has invalid source_urls: {headline}")
                if single is not None and not is_valid_public_url(single):
                    problems.append(f"article has invalid source_url: {headline}")
                has_list_url = isinstance(urls, list) and bool(urls) and all(is_valid_public_url(u) for u in urls)
                if not has_list_url and not is_valid_public_url(single):
                    problems.append(f"article without valid source_url: {headline}")

    game = issue.get("game_news")
    if not isinstance(game, dict) or not isinstance(game.get("items"), list):
        problems.append("game_news.items must be a list")
    else:
        for item in game["items"]:
            if not isinstance(item, dict) or not item.get("headline"):
                problems.append("game_news item without headline")
            elif not is_valid_public_url(item.get("source_url")):
                problems.append("game_news item requires valid public source_url")
            elif find_blocked_content([item.get("headline"), item.get("summary"), item.get("source_name")],
                                      GAME_BLOCKED_TERMS):
                problems.append("game_news item has inappropriate content")

    quiz = issue.get("quiz")
    questions = quiz.get("questions") if isinstance(quiz, dict) else None
    is_review = issue.get("edition") == SUNDAY_REVIEW_EDITION or bool(issue.get("sunday_review"))
    if is_review and not is_sunday(issue.get("date")):
        problems.append("sunday_review edition is only allowed on Sunday")
    if is_review:
        if (not isinstance(questions, list)
                or not (1 <= len(questions) <= SUNDAY_REVIEW_MAX_QUESTIONS)):
            problems.append("quiz.questions must have "
                            f"1..{SUNDAY_REVIEW_MAX_QUESTIONS} items for sunday_review")
        expected_ids = [f"q{i + 1}" for i in range(len(questions))] if isinstance(questions, list) else []
    else:
        if not isinstance(questions, list) or len(questions) != 5:
            problems.append("quiz.questions must have 5 items")
        expected_ids = ["q1", "q2", "q3", "q4", "q5"]
    if isinstance(questions, list) and (is_review or len(questions) == 5):
        ids = [q.get("id") for q in questions if isinstance(q, dict)]
        if ids != expected_ids:
            problems.append((f"quiz question ids must be {expected_ids[0]}..{expected_ids[-1]}" if expected_ids
                             else "quiz question ids must be q1..q5"))
        for q in questions:
            if not isinstance(q, dict):
                problems.append("quiz question must be an object")
                continue
            leaked = [k for k in QUESTION_FORBIDDEN_KEYS if k in q]
            if leaked:
                problems.append(f"quiz question {q.get('id')} leaks answer field(s): {leaked}")
            if not include_answer_key and _find_answer_keys(q, f"quiz.{q.get('id')}"):
                problems.append(f"quiz question {q.get('id')} leaks answer field(s) in public issue")
            qtype = q.get("type")
            if qtype == "multiple_choice":
                choices = q.get("choices")
                if not isinstance(choices, list) or len(choices) != 4:
                    problems.append(f"quiz question {q.get('id')} needs 4 choices")
            elif qtype == "ox":
                pass
            else:
                problems.append(f"quiz question {q.get('id')} has unknown type: {qtype}")
            if not q.get("prompt"):
                problems.append(f"quiz question {q.get('id')} has no prompt")
    if isinstance(quiz, dict) and not isinstance(quiz.get("thought"), dict):
        problems.append("quiz.thought must be an object")

    joke = issue.get("daily_joke")
    if not isinstance(joke, dict):
        problems.append("daily_joke must be an object with question and answer")
    else:
        for field in ("question", "answer"):
            value = joke.get(field)
            if not isinstance(value, str) or not value.strip():
                problems.append(f"daily_joke.{field} must be a non-empty string")

    if include_answer_key:
        answer_key = issue.get("answer_key")
        if not isinstance(answer_key, dict):
            problems.append("answer_key must be an object")
        else:
            if answer_key.get("date") != issue.get("date"):
                problems.append("answer_key.date must equal issue.date")
            answers = answer_key.get("answers")
            if is_review:
                expected_answers = sorted(str(q.get("id")) for q in questions if isinstance(q, dict)) \
                    if isinstance(questions, list) else []
                actual_answers = sorted(answers) if isinstance(answers, dict) else []
                if not actual_answers or actual_answers != expected_answers:
                    problems.append("answer_key.answers must cover all sunday_review questions")
            elif not isinstance(answers, dict) or sorted(answers) != ["q1", "q2", "q3", "q4", "q5"]:
                problems.append("answer_key.answers must cover q1..q5")
    elif isinstance(quiz, dict):
        leaked_paths = _find_answer_keys(quiz, "quiz")
        if leaked_paths:
            problems.append(f"public issue leaks answer field(s): {leaked_paths[:5]}")

    sources = issue.get("sources")
    if not isinstance(sources, list):
        problems.append("sources must be a list")
    else:
        for src in sources:
            if (not isinstance(src, dict) or not isinstance(src.get("name"), str) or not src.get("name")
                    or not is_valid_public_url(src.get("url"))):
                problems.append("sources entries need name and valid public url")

    for hit in find_blocked_content(_public_content(issue), blocked_terms):
        problems.append(f"blocked content: {hit}")
    return problems


def _find_answer_keys(value: Any, path: str = "") -> List[str]:
    """공개 영역에 남아 있는 정답성 키를 재귀적으로 찾는다."""
    found: List[str] = []
    if isinstance(value, dict):
        for k, v in value.items():
            child = f"{path}.{k}".strip(".")
            if k in QUESTION_FORBIDDEN_KEYS or k == "answer_key":
                found.append(child)
            else:
                found.extend(_find_answer_keys(v, child))
    elif isinstance(value, list):
        for i, v in enumerate(value):
            found.extend(_find_answer_keys(v, f"{path}[{i}]"))
    return found


def _scrub_public(value: Any) -> Any:
    """공개 사본에서 정답성 키를 재귀적으로 제거한다(daily_joke 는 호출부에서 복원)."""
    if isinstance(value, dict):
        return {k: _scrub_public(v) for k, v in value.items()
                if k not in QUESTION_FORBIDDEN_KEYS and k != "answer_key"}
    if isinstance(value, list):
        return [_scrub_public(v) for v in value]
    return value


def split_public_issue(issue: Dict[str, Any]) -> Dict[str, Any]:
    """정답지를 뺀 공개용 이슈 사본(화면·저장소 렌더링용).

    - 최상위 answer_key 와 어디에든 섞여 들어온 퀴즈 정답 필드(answer·correct_index·explanation 등)를 모두 제거한다.
    - daily_joke 는 퀴즈 정답이 아니라 웃음 코너이므로 question·answer 를 그대로 둔다.
    """
    public = {k: _scrub_public(copy.deepcopy(v)) for k, v in issue.items() if k != "answer_key"}
    if isinstance(issue.get("daily_joke"), dict):
        public["daily_joke"] = copy.deepcopy(issue["daily_joke"])
    return public


def get_answer_key(issue: Dict[str, Any], date_str: Optional[str] = None) -> Dict[str, Any]:
    """날짜별 정답지 조회 — 이슈 날짜와 요청 날짜가 다르면 거부한다."""
    key = issue.get("answer_key") if isinstance(issue, dict) else None
    if not isinstance(key, dict) or not isinstance(key.get("answers"), dict):
        raise AnswerKeyError("answer_key 가 없습니다")
    if key.get("date") != issue.get("date"):
        raise AnswerKeyError("answer_key 날짜가 이슈 날짜와 다릅니다")
    if date_str is not None and date_str != issue.get("date"):
        raise AnswerKeyError(f"요청한 날짜({date_str})와 이슈 날짜({issue.get('date')})가 다릅니다")
    return key


def store_answer_key(state: Dict[str, Any], answer_key: Any) -> Dict[str, Any]:
    """정답지를 공개 산출물(HTML·JSON·PR·텔레그램) 밖, 비공개 로컬 state 에만 보관한다.

    `state["answer_keys"] = {date: answer_key}` — 날짜별 재채점용으로 최근
    MAX_STORED_ANSWER_KEYS(30)건만 남기고 오래된 날짜부터 버린다.
    """
    if not isinstance(answer_key, dict) or not isinstance(answer_key.get("answers"), dict):
        raise AnswerKeyError("answer_key 형식이 올바르지 않습니다")
    date_str = answer_key.get("date")
    if not isinstance(date_str, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date_str):
        raise AnswerKeyError("answer_key.date 가 YYYY-MM-DD 가 아닙니다")
    keys = state.get("answer_keys")
    if not isinstance(keys, dict):
        keys = {}
    keys[date_str] = copy.deepcopy(answer_key)
    for old_date in sorted(keys)[:-MAX_STORED_ANSWER_KEYS]:
        keys.pop(old_date, None)
    state["answer_keys"] = keys
    return state


def get_stored_answer_key(state: Dict[str, Any], date_str: str) -> Dict[str, Any]:
    """비공개 로컬 state 에 보관한 날짜별 정답지 조회 — 재채점 전용(공개 출력에 넣지 않는다)."""
    _validate_date(date_str)
    keys = state.get("answer_keys") if isinstance(state, dict) else None
    key = keys.get(date_str) if isinstance(keys, dict) else None
    if not isinstance(key, dict) or not isinstance(key.get("answers"), dict):
        raise AnswerKeyError("answer_key 가 없습니다")
    if key.get("date") != date_str:
        raise AnswerKeyError("answer_key 날짜가 이슈 날짜와 다릅니다")
    return copy.deepcopy(key)


ANSWER_KEY_TELEGRAM_MAX_CHARS = 4096  # 텔레그램 sendMessage 본문 상한(UTF-16 코드 단위)
ANSWER_KEY_ANSWER_MAX = 200
ANSWER_KEY_EXPLANATION_MAX = 120


def _shorten_answer_text(text: Any, max_length: int) -> str:
    value = re.sub(r"\s+", " ", str(text or "")).strip()
    if len(value) <= max_length:
        return value
    return value[:max_length].rstrip() + "…"


def _answer_value_telegram(answer: Any, redact: Any) -> str:
    """객관식 텍스트·OX(bool→O/X)·숫자 정답을 텔레그램 한 줄용 텍스트로 바꾼다."""
    if isinstance(answer, bool):
        return "O" if answer else "X"
    if isinstance(answer, (int, float)) and not isinstance(answer, bool):
        return redact.redact(str(answer))
    return _shorten_answer_text(redact.redact(clean_text(answer, max_length=MAX_TEXT)),
                                ANSWER_KEY_ANSWER_MAX)


def _answer_sort_key(question_id: str) -> Tuple[int, str]:
    match = re.search(r"(\d+)$", question_id)
    return (int(match.group(1)) if match else 9999, question_id)


def _truncate_telegram_chars(text: str, limit: int = ANSWER_KEY_TELEGRAM_MAX_CHARS) -> str:
    """텔레그램 상한(UTF-16 코드 단위)으로 안전하게 자른다(서로게이트 페어 보존)."""
    if len(text.encode("utf-16-le")) // 2 <= limit:
        return text
    suffix = "…"
    budget = max(1, limit - 1)
    out: List[str] = []
    used = 0
    for ch in text:
        width = len(ch.encode("utf-16-le")) // 2
        if used + width > budget:
            break
        out.append(ch)
        used += width
    return "".join(out).rstrip() + suffix


def format_answer_key_telegram(date_str: str, answer_key: Any, *,
                               env: Optional[Dict[str, Any]] = None,
                               redactor: Any = None) -> str:
    """텔레그램 관리자(TELEGRAM_CHAT_ID) 직송용 정답표 메시지(짧은 부모님용 한국어).

    - 첫 줄: '🔒 주니어 오늘 신문 YYYY-MM-DD 정답표' (일요일 복습판이면 특별판 표시)
    - 문제마다 한 줄: 'q1. 정답: ... / 해설: ...' (해설은 짧게 잘라 넣음)
    - SecretRedactor 를 통과하고 텔레그램 4096자(UTF-16) 상한으로 안전하게 자른다.
    이 메시지는 비공개 state.answer_keys 에서만 만들어 관리자에게만 보낸다 —
    공개 HTML·JSON·PR·가족방 발송 본문에는 절대 넣지 않는다.
    """
    _validate_date(date_str)
    if not isinstance(answer_key, dict) or not isinstance(answer_key.get("answers"), dict):
        raise AnswerKeyError("answer_key 형식이 올바르지 않습니다")
    key_date = answer_key.get("date")
    if key_date is not None and key_date != date_str:
        raise AnswerKeyError("answer_key 날짜가 요청 날짜와 다릅니다")
    answers = answer_key["answers"]
    if not answers:
        raise AnswerKeyError("answer_key 에 정답이 없습니다")
    redact = _live_issue_redactor(redactor, env)
    header = f"🔒 주니어 오늘 신문 {date_str} 정답표"
    if answer_key.get("edition") == SUNDAY_REVIEW_EDITION:
        header += " — 일요일 주간 복습 특별판"
    lines = [header]
    for qid, entry in sorted(((str(k), v) for k, v in answers.items()),
                             key=lambda kv: _answer_sort_key(kv[0])):
        if isinstance(entry, dict):
            answer_text = _answer_value_telegram(entry.get("answer"), redact)
            explanation = _shorten_answer_text(
                redact.redact(clean_text(entry.get("explanation"), max_length=MAX_TEXT)),
                ANSWER_KEY_EXPLANATION_MAX)
        else:
            answer_text = _answer_value_telegram(entry, redact)
            explanation = ""
        line = f"{qid}. 정답: {answer_text or '(정답 없음)'}"
        if explanation:
            line += f" / 해설: {explanation}"
        lines.append(line)
    thought = answer_key.get("thought")
    if isinstance(thought, dict):
        note = _shorten_answer_text(redact.redact(clean_text(thought.get("note"), max_length=MAX_TEXT)), 80)
        if note:
            lines.append(f"✏️ {note}")
    return _truncate_telegram_chars(redact.redact("\n".join(lines)))


def grade_answer(issue: Dict[str, Any], question_id: str, response: Any, *,
                 date_str: Optional[str] = None) -> Dict[str, Any]:
    """서버 재채점용 — 객관식(index 또는 보기 텍스트)·OX(bool 또는 'O'/'X') 채점."""
    key = get_answer_key(issue, date_str)
    answers = key["answers"]
    if question_id not in answers:
        raise AnswerKeyError(f"알 수 없는 문제: {question_id}")
    question = next((q for q in issue.get("quiz", {}).get("questions", []) if q.get("id") == question_id), None)
    if question is None:
        raise AnswerKeyError(f"문제 본문이 없습니다: {question_id}")
    answer = answers[question_id]
    qtype = question.get("type")
    correct = False
    if qtype == "multiple_choice":
        idx = answer.get("answer_index")
        if isinstance(response, int) and not isinstance(response, bool):
            correct = response == idx
        elif isinstance(response, str):
            text = response.strip()
            correct = text == str(answer.get("answer", "")).strip() or text in ("0", "1", "2", "3") and int(text) == idx
    elif qtype == "ox":
        truthy = ("o", "true", "맞음", "yes", "y")
        falsy = ("x", "false", "아님", "no", "n")
        if isinstance(response, bool):
            correct = response == bool(answer.get("answer"))
        elif isinstance(response, str):
            norm = response.strip().lower()
            correct = norm in truthy if answer.get("answer") else norm in falsy
    return {"question_id": question_id, "correct": bool(correct), "score": 1 if correct else 0,
            "explanation": str(answer.get("explanation") or "")}


# ---------------------------------------------------------------------------
# 경량 SVG 카드 (<=200KB)
# ---------------------------------------------------------------------------

def _wrap_text(text: str, width: int, max_lines: int) -> List[str]:
    text = clean_text(text, max_length=4000)
    lines: List[str] = []
    while text and len(lines) < max_lines:
        lines.append(text[:width])
        text = text[width:].strip()
    return lines or [""]


def render_svg_card(issue: Dict[str, Any], *, max_bytes: int = SVG_MAX_BYTES) -> str:
    """이슈 1호 표지 카드(1200x630)를 경량 SVG 로 만든다. 모든 텍스트는 이스케이프한다."""
    date_str = clean_text(issue.get("date"), max_length=10)
    title = clean_text(issue.get("title"), max_length=80)
    summary_lines = [clean_text(x, max_length=120) for x in (issue.get("summary_lines") or [])][:3]
    if not summary_lines:
        summary_lines = [title]

    parts: List[str] = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        f'<svg xmlns="http://www.w3.org/2000/svg" width="1200" height="630" viewBox="0 0 1200 630" '
        f'role="img" aria-label="{xml_attr(title, max_length=80)}">',
        '<rect width="1200" height="630" fill="#f7f3e8"/>',
        '<rect x="0" y="0" width="1200" height="14" fill="#1f4e8c"/>',
        f'<text x="60" y="92" font-family="sans-serif" font-size="34" font-weight="700" fill="#1f4e8c">'
        f'📰 주니어 오늘 신문</text>',
        f'<text x="1140" y="92" text-anchor="end" font-family="sans-serif" font-size="26" fill="#555">'
        f'{xml_escape(date_str, max_length=10)}</text>',
        f'<text x="60" y="176" font-family="sans-serif" font-size="44" font-weight="800" fill="#1a1a1a">'
        f'{xml_escape(title, max_length=80)}</text>',
    ]
    y = 264
    for i, line in enumerate(summary_lines):
        wrapped_lines = _wrap_text(line, 40, 2)
        for j, wrapped in enumerate(wrapped_lines):
            bullet = "▪ " if (i > 0 and j == 0) else ""
            parts.append(
                f'<text x="60" y="{y}" font-family="sans-serif" font-size="30" fill="#2b2b2b">'
                f'{xml_escape(bullet + wrapped, max_length=120)}</text>')
            y += 46
        y += 10
        if y > 560:
            break
    joke = issue.get("daily_joke") if isinstance(issue.get("daily_joke"), dict) else {}
    joke_q = clean_text(joke.get("question") or "", max_length=80)
    joke_line = ("😄 오늘의 아재개그: Q. " + joke_q) if joke_q else ""
    if not joke_line:
        parts.append('<rect x="60" y="572" width="1080" height="2" fill="#d8c28e"/>')
        parts.append('<text x="60" y="608" font-family="sans-serif" font-size="22" fill="#666">'
                     f'{xml_escape("▶ " + PUBLIC_PAGE_URL, max_length=80)}</text>')
    else:
        parts.append('<rect x="60" y="556" width="1080" height="2" fill="#d8c28e"/>')
        parts.append('<text x="60" y="592" font-family="sans-serif" font-size="24" fill="#8a5a00">'
                     f'{xml_escape(_wrap_text(joke_line, 44, 1)[0], max_length=80)}</text>')
        parts.append('<text x="60" y="622" font-family="sans-serif" font-size="20" fill="#666">'
                     f'{xml_escape("▶ " + PUBLIC_PAGE_URL, max_length=80)}</text>')
    parts.append("</svg>")
    svg = "\n".join(parts) + "\n"
    size = len(svg.encode("utf-8"))
    if size > max_bytes:
        raise SvgSizeError(f"SVG 카드가 크기 제한을 넘었습니다: {size} > {max_bytes}")
    return svg


# ---------------------------------------------------------------------------
# Draft PR 페이로드 (main 직접 푸시 금지)
# ---------------------------------------------------------------------------

def normalize_branch(branch: Any) -> str:
    if not isinstance(branch, str):
        return ""
    text = branch.strip()
    if text.lower().startswith("refs/heads/"):
        text = text[len("refs/heads/"):]
    return text.strip().lower()


def assert_not_protected_branch(branch: Any, protected: Sequence[str] = PROTECTED_BRANCHES) -> str:
    """main/master(보호 브랜치) 직접 푸시를 거부한다."""
    norm = normalize_branch(branch)
    if not norm:
        raise DirectMainPushError("브랜치 이름이 비어 있습니다")
    if norm in {p.lower() for p in protected}:
        raise DirectMainPushError(f"보호 브랜치 직접 푸시 금지: {branch!r}")
    return str(branch).strip()


def validate_base_branch(branch: Any) -> str:
    """base 브랜치 이름이 git 인자·refspec 한 토큰으로 안전한지 검증한다.

    `git fetch origin +refs/heads/<base>:refs/remotes/origin/<base>` 처럼 인자로 들어가므로
    `-` 로 시작하는 옵션·공백·refspec 구분자(`:` `*` 등)를 허용하지 않는다.
    """
    if not isinstance(branch, str):
        raise ModuleConfigError("base_branch must be a non-empty string")
    value = branch.strip()
    if (not value or value.startswith(("-", "/")) or value.endswith(("/", ".", ".lock"))
            or ".." in value or "//" in value or not BASE_BRANCH_RE.match(value)):
        raise ModuleConfigError("base_branch must be a safe branch name")
    return value


def update_issue_index(index_entries: Optional[Sequence[Dict[str, Any]]], issue: Dict[str, Any],
                       *, max_entries: int = 120) -> List[Dict[str, Any]]:
    entries = [dict(e) for e in (index_entries or [])
               if isinstance(e, dict) and isinstance(e.get("date"), str) and e.get("date")]
    entries = [e for e in entries if e["date"] != issue["date"]]
    entries.append({
        "date": issue["date"],
        "issue_no": issue.get("issue_no"),
        "title": issue["title"],
        "summary": (issue.get("summary_lines") or [""])[0],
        "url": f"{PUBLIC_PAGE_URL}?issue={issue['date']}",
    })
    entries.sort(key=lambda e: str(e.get("date")), reverse=True)
    return entries[:max_entries]


def _truncate_utf8(text: str, max_bytes: int) -> str:
    data = text.encode("utf-8")
    if len(data) <= max_bytes:
        return text
    return data[: max(0, max_bytes - 3)].decode("utf-8", errors="ignore") + "…"


def _build_pr_body(issue: Dict[str, Any], *, max_bytes: int = PR_BODY_MAX_BYTES) -> str:
    date_str = issue["date"]
    source_names = ", ".join(str(s.get("name")) for s in issue.get("sources", [])[:6]) or "내장 역사 샘플"
    quiz_count = len(issue.get("quiz", {}).get("questions", []))
    joke = issue.get("daily_joke") if isinstance(issue.get("daily_joke"), dict) else {}
    joke_q = clean_text(joke.get("question") or "", max_length=80)
    joke_a = clean_text(joke.get("answer") or "", max_length=80)
    joke_line = f"- 오늘의 아재개그: Q. {joke_q} / A. {joke_a}" if joke_q else "- 오늘의 아재개그: (없음)"
    body = "\n".join([
        f"📰 주니어 오늘 신문 {date_str} 초안 (s21-worker `junior_news` 자동 생성 · Draft)",
        "",
        f"- 날짜: {date_str} ({issue.get('weekday', '')})",
        f"- 구성: 6개 분야 + 게임 코너 + 퀴즈 {quiz_count}문제 + 서술형 1문항",
        joke_line,
        f"- 수집 출처: {source_names}",
        f"- image_mode: `{issue.get('image_mode')}` (자체 경량 SVG 카드 ≤200KB, 외부 이미지 URL 없음)",
        f"- 정답지: 비공개 Worker 상태 전용(공개 저장소 JSON·PR에는 미포함)",
        "",
        "⚠️ 초안입니다. 검수 후 병합해 주세요. `main` 직접 푸시 없음(Draft PR 전용).",
    ])
    return _truncate_utf8(body, max_bytes)


def build_pr_payload(issue: Dict[str, Any], *, repo: str, base_branch: str = "main",
                     head_prefix: str = "bot/junior-news-", head_branch: Optional[str] = None,
                     svg_card: Optional[str] = None, index_entries: Optional[Sequence[Dict[str, Any]]] = None,
                     max_body_bytes: int = PR_BODY_MAX_BYTES,
                     blocked_terms: Sequence[str] = ()) -> Dict[str, Any]:
    """Draft PR 페이로드(순수 dict) — 네트워크/ git 호출 없음.

    공개 파일(`issues/*.json`)에는 정답 없는 공개 이슈만 넣고, 정답지는
    `answer_key` 키로만 별도 전달한다(비공개 로컬 state 저장용 — files/PR 본문 미포함).
    """
    date_str = _validate_date(issue.get("date"))
    head = head_branch if head_branch is not None else f"{head_prefix}{date_str}"
    assert_not_protected_branch(head)
    base = str(base_branch).strip()
    if not base:
        raise JuniorNewsError("base_branch 가 비어 있습니다")

    public_issue = split_public_issue(issue)
    public_problems = validate_issue(public_issue, blocked_terms=blocked_terms, include_answer_key=False)
    if public_problems:
        raise IssueValidationError("; ".join(public_problems[:3]))

    files: Dict[str, str] = {
        f"issues/{date_str}.json": json.dumps(public_issue, ensure_ascii=False, indent=2) + "\n",
    }
    if svg_card is not None:
        if len(svg_card.encode("utf-8")) > SVG_MAX_BYTES:
            raise SvgSizeError("SVG 카드가 200KB 제한을 넘어 페이로드에 넣을 수 없습니다")
        files[f"assets/{date_str}/card.svg"] = svg_card
    files["issues/index.json"] = json.dumps(update_issue_index(index_entries, issue),
                                            ensure_ascii=False, indent=2) + "\n"
    return {
        "repo": repo,
        "base": base,
        "head": str(head).strip(),
        "draft": True,
        "title": f"📰 주니어 오늘 신문 {date_str}",
        "body": _build_pr_body(issue, max_bytes=max_body_bytes),
        "files": files,
        "public_issue": copy.deepcopy(public_issue),  # 2단계 HTML 렌더링용 공개 사본(정답 없음)
        "answer_key": copy.deepcopy(issue.get("answer_key")),
        "meta": {"date": date_str, "issue_no": issue.get("issue_no"),
                 "image_mode": issue.get("image_mode"), "answer_key_target": "local_state"},
    }


# ---------------------------------------------------------------------------
# 스케줄 가드 (KST 07:00~07:25 · 1일 1회 · 재시도 10/20분 백오프)
# ---------------------------------------------------------------------------

def kst_day_bounds(now: float, start: Tuple[int, int], deadline: Tuple[int, int]) -> Tuple[str, float, float]:
    dt = datetime.fromtimestamp(float(now), KST)
    date_str = dt.strftime("%Y-%m-%d")
    start_dt = dt.replace(hour=start[0], minute=start[1], second=0, microsecond=0)
    deadline_dt = dt.replace(hour=deadline[0], minute=deadline[1], second=0, microsecond=0)
    return date_str, start_dt.timestamp(), deadline_dt.timestamp()


def schedule_decision(cfg: Dict[str, Any], state: Dict[str, Any], now: float) -> Dict[str, Any]:
    """지금 발행을 시도해야 하는지 판단한다(상태를 바꾸지 않는다)."""
    today, start_ts, deadline_ts = kst_day_bounds(now, tuple(cfg["start"]), tuple(cfg["deadline"]))
    base: Dict[str, Any] = {"date": today, "run": False, "stop_now": False}
    if state.get("last_issue_date") == today:
        return {**base, "reason": "already_published"}
    if state.get("gave_up_date") == today:
        return {**base, "reason": "gave_up_today"}
    if now < start_ts:
        return {**base, "reason": "before_window"}
    if now > deadline_ts:
        return {**base, "reason": "after_deadline", "stop_now": True}
    attempts = int(state.get("attempts") or 0) if state.get("attempt_date") == today else 0
    if attempts >= int(cfg["max_attempts"]):
        return {**base, "reason": "max_attempts", "stop_now": True}
    next_at = state.get("next_attempt_at") if state.get("attempt_date") == today else None
    if isinstance(next_at, (int, float)) and not isinstance(next_at, bool) and now < float(next_at):
        return {**base, "reason": "backoff_wait", "next_attempt_at": float(next_at)}
    return {**base, "run": True, "reason": "window", "attempt": attempts + 1}


def _push_history(state: Dict[str, Any], entry: Dict[str, Any]) -> None:
    history = state.get("history")
    if not isinstance(history, list):
        history = []
    history.append(entry)
    if len(history) > MAX_HISTORY_ENTRIES:
        del history[: len(history) - MAX_HISTORY_ENTRIES]
    state["history"] = history


# ---------------------------------------------------------------------------
# 실제 Draft PR 제출 어댑터 (git + gh · shell=False · auto_merge 금지)
# ---------------------------------------------------------------------------

def _find_public_answer_fields(value: Any, path: str = "") -> List[str]:
    """공개 이슈에서 daily_joke 를 뺀 영역에 남은 정답성 키(경로)를 찾는다."""
    found: List[str] = []
    if isinstance(value, dict):
        for k, v in value.items():
            child = f"{path}.{k}".strip(".")
            if k == "daily_joke":
                continue  # 아재개그의 answer 는 퀴즈 정답이 아니라 웃음 코너
            if k in QUESTION_FORBIDDEN_KEYS or k == "answer_key":
                found.append(child)
            else:
                found.extend(_find_public_answer_fields(v, child))
    elif isinstance(value, list):
        for i, v in enumerate(value):
            found.extend(_find_public_answer_fields(v, f"{path}[{i}]"))
    return found


class GitHubPrAdapter:
    """`junior-news-web` 로컬 저장소에 HTML 을 반영하고 Draft PR 을 오픈하는 어댑터.

    - `subprocess.run` 인자 리스트만 사용(`shell=False` 고정), 모든 명령에 `timeout` 적용.
    - 작업 전 `git status --porcelain` 이 깨끗해야만 진행한다.
    - 발행 전 `git fetch origin <base>` 로 `origin/<base>` 를 최신화하고, fetch 실패·시간 초과·
      최신 커밋 미확인 시 stale base 로 진행하지 않고 중단한다(fail-closed).
    - `feat/issue-{YYYY-MM-DD}` 브랜치를 방금 받은 `origin/<base>` 최신 커밋에서 분기해
      호수(제N호)·지난 호 아카이브를 최신 `index.html`·`issues/*.html` 기준으로 계산한다.
    - `feat/issue-{YYYY-MM-DD}` 브랜치 → `apply_issue_to_repo_dir` → 공개 금지 키(`answer_key`)
      미포함 검증 → `git add` → `git commit` → `git push` → `gh pr create --draft`.
    - `gh pr merge` 는 절대 호출하지 않는다(`auto_merge=True` 는 생성 시점에 거부).
    - 실패 메시지는 `SecretRedactor` 로 민감정보를 가린 뒤 `JuniorNewsError` 로 올린다.
    """

    branch_prefix = "feat/issue-"

    def __init__(self, repo_dir: Any, target_repo: str = DEFAULT_TARGET_REPO, *,
                 base_branch: str = "main", auto_merge: bool = False,
                 timeout: int = DEFAULT_PR_COMMAND_TIMEOUT,
                 max_archive_links: int = DEFAULT_HTML_MAX_ARCHIVE_LINKS,
                 runner: Optional[Callable[..., Any]] = None,
                 git_bin: str = "git", gh_bin: str = "gh",
                 redactor: Any = None, env: Optional[Dict[str, Any]] = None,
                 blocked_terms: Sequence[str] = ()) -> None:
        if auto_merge:
            raise ModuleConfigError("auto_merge is not supported in this draft (Draft PR only)")
        if not isinstance(repo_dir, (str, Path)) or not str(repo_dir).strip():
            raise ModuleConfigError("repo_dir must be a non-empty path")
        if not isinstance(target_repo, str) or not target_repo.strip() or "/" not in target_repo:
            raise ModuleConfigError("target_repo must be owner/name")
        if isinstance(timeout, bool) or not isinstance(timeout, int) or timeout <= 0:
            raise ModuleConfigError("timeout must be a positive integer")
        if isinstance(max_archive_links, bool) or not isinstance(max_archive_links, int) \
                or not (1 <= max_archive_links <= 50):
            raise ModuleConfigError("max_archive_links must be an integer 1..50")
        if runner is not None and not callable(runner):
            raise ModuleConfigError("runner must be callable")
        self.repo_dir = Path(str(repo_dir))
        self.target_repo = target_repo.strip()
        self.base_branch = validate_base_branch(str(base_branch or "main").strip() or "main")
        self.auto_merge = False  # 항상 False 고정
        self.timeout = int(timeout)
        self.max_archive_links = int(max_archive_links)
        self.runner = runner
        self.git_bin = git_bin
        self.gh_bin = gh_bin
        self.redactor = redactor if redactor is not None else SecretRedactor(collect_env_secrets(env or {}))
        self.blocked_terms = tuple(str(t).strip() for t in (blocked_terms or ()) if str(t).strip())

    # -- 내부 실행 -----------------------------------------------------------

    def _redact(self, text: Any) -> str:
        try:
            return self.redactor.redact(str(text))
        except Exception:  # noqa: BLE001 — 마스킹 실패 시에도 비밀값 원문을 내보내지 않는다
            return "[REDACTED]"

    def _run(self, args: Sequence[str]) -> Tuple[int, str, str]:
        cmd = [str(a) for a in args]
        runner = self.runner or subprocess.run
        try:
            completed = runner(cmd, capture_output=True, text=True, timeout=self.timeout,
                               shell=False, check=False)
        except subprocess.TimeoutExpired:
            raise JuniorNewsError(self._redact(f"명령 시간 초과({self.timeout}s): {cmd[0]} {cmd[1] if len(cmd) > 1 else ''}")) from None
        except FileNotFoundError:
            raise JuniorNewsError(self._redact(f"실행 파일을 찾을 수 없습니다: {cmd[0]}")) from None
        code = getattr(completed, "returncode", 1)
        stdout = getattr(completed, "stdout", "") or ""
        stderr = getattr(completed, "stderr", "") or ""
        return int(code), str(stdout), str(stderr)

    def _run_checked(self, step: str, args: Sequence[str]) -> str:
        code, stdout, stderr = self._run(args)
        if code != 0:
            detail = (stderr.strip() or stdout.strip())[:300]
            raise JuniorNewsError(self._redact(f"{step} 실패(exit {code}): {detail}"))
        return stdout

    def _git(self, repo_dir: Path, *rest: str) -> List[str]:
        return [self.git_bin, "-C", str(repo_dir), *rest]

    def _build_body(self, payload: Dict[str, Any], result: Dict[str, Any]) -> str:
        body = str(payload.get("body") or "")
        archived = result.get("archived") if isinstance(result.get("archived"), dict) else None
        extra = "- HTML: `index.html` 자동 렌더링"
        if archived and archived.get("created"):
            extra += f" · 전날 호 `{archived.get('path')}` 아카이브 이동"
        return _truncate_utf8((body + "\n" + extra).strip(), PR_BODY_MAX_BYTES)

    @staticmethod
    def _assert_no_answer_key(text: str, rel_path: str) -> None:
        if "answer_key" in text.lower():
            raise IssueValidationError(f"공개 금지 키(answer_key)가 {rel_path} 에 있어 Draft PR 을 중단합니다")

    def _cleanup_failed_attempt(self, repo_dir: Path) -> None:
        """실패·건너뜀 뒤 작업 트리를 되돌리고 base 브랜치로 복귀한다(best-effort).

        `git status --porcelain` 게이트가 미커밋 변경으로 다음 날 실행까지 영구 거부하지 않도록
        추적 파일의 변경·스테이징을 되돌리고, 이번 시도에서 새로 만든 추적되지 않은 파일을
        지운다(시작 전 깨끗한 작업 트리를 이미 확인했다). 정리 실패가 원래 오류를 가리지
        않도록 각 명령의 실패는 삼킨다.
        """
        for args in (
            self._git(repo_dir, "checkout", "--", "."),
            self._git(repo_dir, "reset", "--hard", "HEAD"),
            self._git(repo_dir, "clean", "-fd"),
            self._git(repo_dir, "checkout", self.base_branch),
        ):
            try:
                self._run(args)
            except Exception:  # noqa: BLE001 — 정리 실패가 원래 오류를 가리지 않는다
                pass

    # -- 제출 -----------------------------------------------------------------

    def open_draft_pr(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        try:
            return self._open_draft_pr(payload)
        except JuniorNewsError:
            raise
        except Exception as exc:  # noqa: BLE001 — 어떤 실패든 민감정보를 가려 JuniorNewsError 로
            raise JuniorNewsError(self._redact(f"Draft PR 제출 실패: {type(exc).__name__}: {exc}")) from None

    def _open_draft_pr(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        if not isinstance(payload, dict):
            raise JuniorNewsError("payload 가 필요합니다")
        if payload.get("draft") is not True:
            raise DirectMainPushError("Draft 가 아닌 PR 은 이 어댑터에서 만들지 않습니다")
        public_issue = payload.get("public_issue")
        if not isinstance(public_issue, dict):
            raise JuniorNewsError("payload.public_issue 가 필요합니다")
        meta = payload.get("meta") if isinstance(payload.get("meta"), dict) else {}
        date_str = _validate_date(public_issue.get("date") or meta.get("date"))

        # 공개 파일에 정답성 키가 섞여 있으면 저장소를 건드리기 전에 거부한다.
        if "answer_key" in public_issue:
            raise IssueValidationError("공개 이슈에 answer_key 가 있어 Draft PR 을 만들지 않습니다")
        leaks = _find_public_answer_fields(public_issue)
        if leaks:
            raise IssueValidationError("공개 이슈에 정답성 키가 있어 Draft PR 을 만들지 않습니다: "
                                       + ", ".join(leaks[:3]))

        branch = assert_not_protected_branch(f"{self.branch_prefix}{date_str}")
        if normalize_branch(branch) == normalize_branch(self.base_branch):
            raise DirectMainPushError(f"base 브랜치로 푸시 금지: {branch!r}")
        if not self.repo_dir.is_dir():
            raise JuniorNewsError("repo_dir 가 없습니다")

        # 1) 깨끗한 작업 트리 확인
        status = self._run_checked("git status", self._git(self.repo_dir, "status", "--porcelain"))
        if status.strip():
            raise JuniorNewsError("작업 트리에 미커밋 변경이 있어 Draft PR 을 거부합니다")

        # 1.5) 발행 전 origin/<base> 최신화 — fail-closed.
        #   오래된 로컬 base 에서 브랜치를 열면 호수(제N호)가 밀리고 지난 호 아카이브가
        #   origin 에 이미 있는 파일과 충돌한다. fetch 가 실패하거나 시간 초과면 stale base 로
        #   조용히 진행하지 않고 여기서 중단한다.
        base_ref = f"origin/{self.base_branch}"
        fetch_spec = f"+refs/heads/{self.base_branch}:refs/remotes/{base_ref}"
        self._run_checked("git fetch", self._git(self.repo_dir, "fetch", "--no-tags", "origin", fetch_spec))
        base_sha = self._run_checked(
            "git rev-parse",
            self._git(self.repo_dir, "rev-parse", "--verify", f"refs/remotes/{base_ref}^{{commit}}"))
        base_sha = base_sha.strip()
        if not GIT_COMMIT_SHA_RE.match(base_sha):
            raise JuniorNewsError(self._redact(
                f"{base_ref} 최신 커밋을 확인하지 못해 Draft PR 을 중단합니다"))

        # 2) 방금 받은 origin/<base> 최신 커밋에서 브랜치 생성/체크아웃
        #   → 작업 트리의 index.html·issues/*.html 도 origin/<base> 기준이라 호수·아카이브가 최신이다.
        self._run_checked("git checkout", self._git(self.repo_dir, "checkout", "-B", branch, base_sha))

        try:
            # 3) HTML 렌더링 + 전날 호 아카이브 이동
            issue_no = meta.get("issue_no")
            if isinstance(issue_no, bool) or not isinstance(issue_no, int):
                issue_no = None
            result = apply_issue_to_repo_dir(
                self.repo_dir, public_issue, issue_number=issue_no,
                max_archive_links=self.max_archive_links, blocked_terms=self.blocked_terms)
            files = [str(f) for f in (result.get("files") or [])]
            if not result.get("changed") or not files:
                self._cleanup_failed_attempt(self.repo_dir)
                return {"dry_run": False, "draft": True, "skipped": result.get("status"),
                        "url": None, "pr_url": None, "branch": branch, "head": branch,
                        "files": [], "issue_date": date_str, "issue_number": result.get("issue_number")}

            # 4) 변경 파일에 공개 금지 키(answer_key) 미포함 검증
            for rel in files:
                path = (self.repo_dir / rel).resolve()
                if self.repo_dir.resolve() not in path.parents:
                    raise JuniorNewsError("변경 파일 경로가 저장소 밖입니다")
                text = path.read_text(encoding="utf-8")
                self._assert_no_answer_key(text, rel)
                if rel == "index.html":
                    html_problems = check_public_html(text, blocked_terms=self.blocked_terms)
                    if html_problems:
                        raise IssueValidationError("; ".join(html_problems[:3]))

            # 5) add → commit → push
            self._run_checked("git add", self._git(self.repo_dir, "add", "--", *files))
            archived = result.get("archived") if isinstance(result.get("archived"), dict) else None
            archived_note = f" + {archived.get('date')} 호 아카이브" if archived and archived.get("created") else ""
            commit_msg = f"feat: 주니어 오늘 신문 {date_str} 제{result.get('issue_number')}호 발행{archived_note}"
            self._run_checked("git commit", self._git(self.repo_dir, "commit", "-m", commit_msg))
            self._run_checked("git push", self._git(self.repo_dir, "push", "-u", "origin", branch))

            # 6) gh pr create --draft (merge 명령은 절대 만들지 않는다)
            title = str(payload.get("title") or f"📰 주니어 오늘 신문 {date_str}")[:120]
            body = self._build_body(payload, result)
            gh_args = [self.gh_bin, "pr", "create", "--repo", self.target_repo,
                       "--base", self.base_branch, "--head", branch, "--draft",
                       "--title", title, "--body", body]
            output = self._run_checked("gh pr create", gh_args)
            match = PR_URL_RE.search(output)
            if not match:
                raise JuniorNewsError(self._redact("gh pr create 출력에서 PR URL 을 찾지 못했습니다"))
            url = match.group(0)
            return {"dry_run": False, "draft": True, "url": url, "pr_url": url,
                    "branch": branch, "head": branch, "files": files,
                    "issue_date": date_str, "issue_number": result.get("issue_number"),
                    "archived": archived}
        except Exception:
            # 검증·커밋·푸시·PR 생성 실패 시 변경·생성 파일을 정리하고 base 로 복귀한다.
            self._cleanup_failed_attempt(self.repo_dir)
            raise


# ---------------------------------------------------------------------------
# 모듈
# ---------------------------------------------------------------------------

class JuniorNewsModule(BaseModule):
    metadata = ModuleMetadata(
        name="junior_news",
        title="주니어 오늘 신문 매일 자동 발행",
        default_interval_seconds=600,
        enabled_by_default=False,
        description="매일 07:00 KST 공개 RSS 수집 → 일간 이슈 JSON·SVG 카드 초안 → Draft PR 페이로드(기본 dry-run).",
    )

    def __init__(self, env: Optional[Dict[str, Any]] = None, *,
                 transport: Any = None, now_fn: Optional[Callable[[], float]] = None,
                 log: Optional[Callable[[str], None]] = None,
                 resolver: Optional[Callable[[str, int], List[str]]] = None,
                 pr_adapter: Any = None,
                 index_provider: Optional[Callable[[], List[Dict[str, Any]]]] = None,
                 sender: Optional[Callable[[str, str], Any]] = None) -> None:
        super().__init__(env, transport=transport, now_fn=now_fn, log=log, resolver=resolver)
        self.pr_adapter = pr_adapter
        self.index_provider = index_provider or (lambda: [])
        self.sender = sender
        self.redactor = SecretRedactor(collect_env_secrets(self.env))

    # -- 제출 어댑터 --------------------------------------------------------

    def _submit_draft(self, payload: Dict[str, Any], cfg: Dict[str, Any]) -> Dict[str, Any]:
        assert_not_protected_branch(payload.get("head"))
        if payload.get("draft") is not True:
            raise DirectMainPushError("Draft 가 아닌 PR 은 이 초안 모듈에서 만들지 않습니다")
        adapter = self.pr_adapter
        if adapter is None and cfg.get("html_enabled") and cfg.get("html_repo_dir"):
            adapter = GitHubPrAdapter(
                repo_dir=cfg["html_repo_dir"], target_repo=cfg.get("output_repo") or DEFAULT_TARGET_REPO,
                base_branch=cfg.get("base_branch") or "main", auto_merge=False,
                timeout=int(cfg.get("pr_command_timeout_seconds") or DEFAULT_PR_COMMAND_TIMEOUT),
                max_archive_links=int(cfg.get("html_max_archive_links") or DEFAULT_HTML_MAX_ARCHIVE_LINKS),
                blocked_terms=cfg.get("blocked_terms") or (), env=self.env)
        if cfg.get("dry_run", True) or adapter is None:
            if not cfg.get("dry_run", True) and cfg.get("html_enabled"):
                raise JuniorNewsError("html_enabled 실행에는 pr_adapter 또는 html_repo_dir 가 필요합니다")
            return {"dry_run": True, "head": payload["head"], "files": sorted(payload["files"])}
        open_fn = getattr(adapter, "open_draft_pr", None)
        if open_fn is None:
            raise JuniorNewsError("pr_adapter.open_draft_pr(payload) 가 필요합니다")
        result = open_fn(payload)
        if not isinstance(result, dict):
            result = {"result": str(result)[:200]}
        return {"dry_run": False, **result}

    # -- 실행 ----------------------------------------------------------------

    def check(self, config: Optional[Dict[str, Any]],
              state: Optional[Dict[str, Any]]) -> Tuple[List[Alert], Dict[str, Any]]:
        cfg = load_module_config(self.module_config(config))
        state = self.copy_state(state)
        state.setdefault("version", 1)
        now = self.now()
        decision = schedule_decision(cfg, state, now)
        today = decision["date"]

        if not decision["run"]:
            alerts: List[Alert] = []
            if decision.get("stop_now"):
                state["gave_up_date"] = today
                state["next_attempt_at"] = None
                reason = decision["reason"]
                _push_history(state, {"date": today, "status": "gave_up", "reason": reason,
                                      "attempts": int(state.get("attempts") or 0)})
                text = (f"📰 주니어 오늘 신문 {today} — 07:25 발행 시간이 지나 오늘은 멈췄어요. "
                        "기존 최신호를 그대로 유지해요.")
                alerts = [Alert(key=f"junior_news:stopped:{today}", module=self.name, text=text,
                                meta={"date": today, "reason": reason})]
            self._maybe_dispatch(cfg, state, now, today)
            return alerts, state

        stage = "collect"
        no_new_articles = False
        try:
            collected, sources, errors = collect_feeds(
                cfg["feeds"], allow_hosts=cfg["allow_hosts"], transport=self.transport,
                resolver=self.resolver, timeout=cfg["timeout_seconds"],
                max_feed_bytes=cfg["max_feed_bytes"], max_items=cfg["max_items_per_feed"],
                log=self.log)
            if not collected:
                detail = errors[0]["error"] if errors else "설정된 feeds 가 없습니다"
                raise CollectError(f"수집된 기사가 없습니다 ({detail})")

            stage = "dedup"
            # 이미 발행에 나간 기사(URL·정규화 제목)는 먼저 제외하고, 남은 새 기사만 피드 순서대로 채운다.
            fresh_items = filter_unseen_items(
                collected, state.get("seen_article_urls") or [], state.get("seen_article_titles") or [])
            no_new_articles = not fresh_items
            # 일반 기사 상한(max_items_per_feed)과 별개로 게임 코너 기사도 매일 같은 상한만큼 따로 싣는다.
            limit = cfg["max_items_per_feed"]
            non_game_fresh = [it for it in fresh_items if it.get("category") != "game"]
            game_fresh = [it for it in fresh_items if it.get("category") == "game"]
            items = non_game_fresh[:limit] + game_fresh[:limit]
            contributing = {item["feed_id"] for item in items}
            issue_sources = [src for src in sources if src.get("id") in contributing] if items else []

            stage = "build"
            issue = build_draft_issue(today, items, sources=issue_sources, generated_at=now,
                                      history_samples=cfg.get("history_samples"),
                                      blocked_terms=cfg["blocked_terms"],
                                      recent_issues=state.get("recent_issues"),
                                      no_new_articles=no_new_articles,
                                      seen_joke_questions=state.get("seen_joke_questions"))
            problems = validate_issue(issue, blocked_terms=cfg["blocked_terms"])
            if problems:
                raise IssueValidationError("; ".join(problems[:3]))

            stage = "svg"
            svg_card = render_svg_card(split_public_issue(issue), max_bytes=cfg["svg_max_bytes"]) if cfg.get("attach_svg") else None

            stage = "payload"
            index_entries = self.index_provider() if callable(self.index_provider) else []
            payload = build_pr_payload(
                issue, repo=cfg["output_repo"], base_branch=cfg["base_branch"],
                head_prefix=cfg["head_branch_prefix"], svg_card=svg_card,
                index_entries=index_entries, blocked_terms=cfg["blocked_terms"])

            stage = "submit"
            result = self._submit_draft(payload, cfg)
        except Exception as exc:  # noqa: BLE001 — 어떤 실패든 당일 재시도 상태로 기록
            alerts, state = self._record_failure(cfg, state, now, today, stage, exc)
            self._maybe_dispatch(cfg, state, now, today)
            return alerts, state

        attempts_today = (int(state.get("attempts") or 0) + 1) if state.get("attempt_date") == today else 1
        dry_run = bool(result.get("dry_run"))
        # 발행 성공 후에만 오늘 채택한 기사를 seen 에 기록(실패 시 미기록 → 다음 실행에서 재시도)
        if items:
            record_seen_articles(state, issue)
        record_seen_joke(state, issue)  # 발행 성공한 호의 아재개그 질문 기록 → 다음 호 중복 방지
        state["last_issue_date"] = today
        state["attempt_date"] = today
        state["attempts"] = attempts_today
        state["next_attempt_at"] = None
        state["last_error"] = None
        state["last_issue"] = {
            "date": today,
            "title": issue["title"],
            "issue_no": issue.get("issue_no"),
            "head": payload["head"],
            "files": sorted(payload["files"]),
            "dry_run": dry_run,
            "url": result.get("url") or result.get("pr_url"),
            "generated_at": issue["generated_at"],
            "answer_key_stored": False,
            "summary": (issue.get("summary_lines") or [""])[0],
            "daily_joke": copy.deepcopy(issue.get("daily_joke")),
            "source_url": _first_source_url(issue),
            "edition": issue.get("edition"),
            "sunday_review": bool(issue.get("sunday_review")),
            "no_new_articles": bool(no_new_articles),
        }
        # 정답지는 공개 HTML·JSON·PR·텔레그램 어디에도 넣지 않고 비공개 로컬 state 에만 보관한다.
        try:
            store_answer_key(state, payload.get("answer_key"))
            state["last_issue"]["answer_key_stored"] = True
        except AnswerKeyError as exc:
            self.log(f"[WARN] junior_news answer_key not stored: {exc}")
        else:
            # 옵트인(send_answer_key_telegram=true)일 때만 — 새 정답표를 관리자에게만 별도 직송.
            self._maybe_send_answer_key_telegram(cfg, state, now, today)
        recent = [e for e in (state.get("recent_issues") or [])
                  if isinstance(e, dict) and e.get("date") != today]
        recent.append(_bare_recent_issue(issue))
        recent.sort(key=lambda e: str(e.get("date")))
        state["recent_issues"] = recent[-RECENT_ISSUES_MAX:]
        _push_history(state, {"date": today, "status": "published", "attempts": attempts_today,
                              "dry_run": dry_run, "files": len(payload["files"]),
                              "no_new_articles": no_new_articles})

        mode = "dry-run" if dry_run else "Draft PR 제출"
        if no_new_articles:
            lines = [f"📰 주니어 오늘 신문 {today} — 새 기사 없음 ({mode})",
                     "모든 피드가 이미 나간 기사뿐이라 중복 재탕 없이 역사·상식·아재개그로 채웠어요.",
                     f"{payload['head']} · 파일 {len(payload['files'])}개 · {issue['title']}"]
        else:
            lines = [f"📰 주니어 오늘 신문 {today} 초안 준비 완료 ({mode})",
                     f"{payload['head']} · 파일 {len(payload['files'])}개 · {issue['title']}"]
        if state["last_issue"]["url"]:
            lines.append(str(state["last_issue"]["url"]))
        alert = Alert(key=f"junior_news:published:{today}", module=self.name,
                      text="\n".join(lines),
                      meta={"date": today, "dry_run": dry_run, "head": payload["head"],
                            "files": sorted(payload["files"]),
                            "no_new_articles": bool(no_new_articles)})
        self._maybe_dispatch(cfg, state, now, today)
        return [alert], state

    # -- 정답표 텔레그램 관리자 직송 (옵트인 · 공개/가족방 아님) ------------------

    def _maybe_send_answer_key_telegram(self, cfg: Dict[str, Any], state: Dict[str, Any],
                                        now: float, today: str) -> bool:
        """send_answer_key_telegram=true 일 때 새 정답표 1건을 관리자 TELEGRAM_CHAT_ID 로만 직송.

        가족방(JUNIOR_NEWS_CHAT_ID)이 아니라 관리자 TELEGRAM_CHAT_ID 만 쓴다.
        같은 날 이미 보냈으면 다시 보내지 않고, 실패하면 last_answer_key_telegram_error 만 남긴다.
        """
        if not cfg.get("send_answer_key_telegram"):
            return False
        if state.get("last_answer_key_telegram_date") == today:
            return False
        try:
            answer_key = get_stored_answer_key(state, today)
        except AnswerKeyError as exc:
            self.log(f"[WARN] junior_news answer key telegram skipped: {exc}")
            return False
        chat_id = resolve_answer_key_chat_id(self.env)
        if not chat_id:
            self.log("[WARN] junior_news answer key telegram skipped: no TELEGRAM_CHAT_ID")
            state["last_answer_key_telegram_error"] = {"date": today, "error": "no_chat_id",
                                                       "at": int(now)}
            return False
        if self.sender is None:
            self.log("[WARN] junior_news answer key telegram skipped: sender not configured")
            state["last_answer_key_telegram_error"] = {"date": today, "error": "no_sender",
                                                       "at": int(now)}
            return False
        try:
            text = format_answer_key_telegram(today, answer_key, env=self.env, redactor=self.redactor)
        except (AnswerKeyError, JuniorNewsError) as exc:
            self.log(f"[WARN] junior_news answer key format failed: {type(exc).__name__}")
            state["last_answer_key_telegram_error"] = {"date": today, "error": "format_failed",
                                                       "at": int(now)}
            return False
        try:
            sent = bool(self.sender(chat_id, text))
        except Exception as exc:  # noqa: BLE001 — 발신 실패는 상태만 남기고 끝낸다
            sent = False
            self.log(f"[WARN] junior_news answer key sender error: {type(exc).__name__}")
        if sent:
            state["last_answer_key_telegram_date"] = today
            state["last_answer_key_telegram"] = {"date": today, "at": int(now)}
            state["last_answer_key_telegram_error"] = None
            _push_history(state, {"date": today, "status": "answer_key_telegram"})
            return True
        state["last_answer_key_telegram_error"] = {"date": today, "error": "send_failed",
                                                   "at": int(now)}
        self.log(f"[WARN] junior_news answer key telegram failed: {today}")
        return False

    # -- 07:30 KST 가족방 텔레그램 발송 ---------------------------------------

    def _check_published(self, url: str, cfg: Dict[str, Any]) -> bool:
        """공개 사이트의 오늘 호 URL 이 실제 HTTP 200 인지 확인한다(SSRF 가드 경유)."""
        if not is_valid_public_url(url) or not url.lower().startswith("https://"):
            return False
        host = urlsplit(url).hostname or ""
        try:
            _final_url, resp = follow_safe_request(
                url, allow_hosts=[host], transport=self.transport,
                timeout=cfg["timeout_seconds"], max_bytes=256 * 1024, resolver=self.resolver)
        except Exception as exc:  # SecurityError·네트워크 오류 — 미발행으로 간주
            self.log(f"[WARN] junior_news published check failed: {type(exc).__name__}")
            return False
        return int(resp.status) == 200

    def _maybe_dispatch(self, cfg: Dict[str, Any], state: Dict[str, Any], now: float, today: str,
                        *, force: bool = False) -> None:
        """07:30 KST 발송 — 시각·중복·공개 여부를 확인하고 sender(chat_id, text)를 1회 호출한다."""
        if not cfg.get("dispatch_enabled"):
            return
        if not force and not dispatch_decision(cfg, state, now)["run"]:
            return
        chat_id = resolve_dispatch_chat_id(self.env, cfg)
        if not chat_id:
            self.log(f"[WARN] junior_news dispatch skipped: no chat id ({cfg['dispatch_chat_id_env']})")
            return
        if self.sender is None:
            self.log("[WARN] junior_news dispatch skipped: sender not configured")
            return
        url = issue_public_url(cfg["public_site_url"], today)
        published = self._check_published(url, cfg)
        info = state.get("last_issue") if isinstance(state.get("last_issue"), dict) else {}
        if info.get("date") == today:
            summary = info.get("summary") or ""
            daily_joke = info.get("daily_joke") if isinstance(info.get("daily_joke"), dict) else None
            source_url = info.get("source_url")
        else:
            summary, daily_joke, source_url = "", None, None
        if daily_joke is None:
            daily_joke = pick_daily_joke(today, state.get("seen_joke_questions"))
        text = format_dispatch_message(today, published=published, url=url, summary=summary,
                                       daily_joke=daily_joke,
                                       source_urls=[source_url] if source_url else (),
                                       issue=info)
        try:
            sent = bool(self.sender(chat_id, text))
        except Exception as exc:  # 발신 실패 — 상태만 남기고 다음 체크에 재시도
            sent = False
            self.log(f"[WARN] junior_news dispatch sender error: {type(exc).__name__}")
        if sent:
            state["last_dispatched_date"] = today
            state["last_dispatch_error"] = None
            state["last_dispatch"] = {"date": today, "published": bool(published),
                                      "url": url if published else None, "at": int(now)}
            _push_history(state, {"date": today, "status": "dispatched", "published": bool(published)})
        else:
            state["last_dispatch_error"] = {"date": today, "error": "send_failed", "at": int(now)}
            _push_history(state, {"date": today, "status": "dispatch_failed"})
            self.log(f"[WARN] junior_news dispatch failed: {today}")

    def dispatch_now(self, config: Optional[Dict[str, Any]] = None,
                     state: Optional[Dict[str, Any]] = None, *, force: bool = True) -> Tuple[bool, Dict[str, Any]]:
        """수동 테스트용 즉시 발송 — dispatch_enabled 와 무관하게 지금 1회 발송을 시도한다.

        force=True 면 07:30 발송 시각·당일 중복 게이트를 건너뛴다. 반환: (발송 성공 여부, 새 상태).
        """
        cfg = load_module_config(self.module_config(config))
        cfg["dispatch_enabled"] = True
        new_state = self.copy_state(state)
        new_state.setdefault("version", 1)
        now = self.now()
        today = datetime.fromtimestamp(now, KST).strftime("%Y-%m-%d")
        if force:
            new_state.pop("last_dispatched_date", None)
        self._maybe_dispatch(cfg, new_state, now, today, force=force)
        ok = new_state.get("last_dispatched_date") == today and not new_state.get("last_dispatch_error")
        return ok, new_state

    def _record_failure(self, cfg: Dict[str, Any], state: Dict[str, Any], now: float,
                        today: str, stage: str, exc: BaseException) -> Tuple[List[Alert], Dict[str, Any]]:
        raw_message = f"{type(exc).__name__}: {exc}"
        message = self.redactor.redact(raw_message)[:200]  # 토큰·API 키 유출 원천 차단
        attempts = (int(state.get("attempts") or 0) + 1) if state.get("attempt_date") == today else 1
        state["attempt_date"] = today
        state["attempts"] = attempts
        state["last_error"] = {"date": today, "stage": stage, "error": message, "at": int(now)}
        self.log(f"[WARN] junior_news failed at {stage}: {message}")

        _, _, deadline_ts = kst_day_bounds(now, tuple(cfg["start"]), tuple(cfg["deadline"]))
        backoffs = cfg["backoff_seconds"]
        give_up_reason: Optional[str] = None
        if attempts >= int(cfg["max_attempts"]):
            give_up_reason = "max_attempts"
        else:
            delay = backoffs[min(attempts - 1, len(backoffs) - 1)]
            next_at = now + delay
            if next_at > deadline_ts:
                give_up_reason = "deadline_passed"
            else:
                state["next_attempt_at"] = next_at

        if give_up_reason:
            state["gave_up_date"] = today
            state["next_attempt_at"] = None
            _push_history(state, {"date": today, "status": "gave_up", "attempts": attempts,
                                  "stage": stage, "reason": give_up_reason})
            text = (f"📰 주니어 오늘 신문 {today} 발행 실패 — {stage} 단계 ({message}). "
                    "재시도 후 07:25 기준으로 오늘은 중단하고 기존 최신호를 유지해요.")
            key = f"junior_news:gave_up:{today}"
        else:
            retry_kst = datetime.fromtimestamp(state["next_attempt_at"], KST).strftime("%H:%M")
            _push_history(state, {"date": today, "status": "failed", "attempts": attempts,
                                  "stage": stage, "retry_at": state["next_attempt_at"]})
            text = f"📰 주니어 오늘 신문 {today} 발행 실패({stage}): {message} — {retry_kst} KST 에 다시 시도해요."
            key = f"junior_news:retry:{today}:{attempts}"
        alert = Alert(key=key, module=self.name, text=text,
                      meta={"date": today, "stage": stage, "attempts": attempts})
        return [alert], state

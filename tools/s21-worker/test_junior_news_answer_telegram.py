"""junior_news 비공개 정답표 텔레그램 직송 · /junior_answer 테스트."""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from urllib import parse as urlparse

import fakes
from modules.base import ModuleConfigError
from modules.junior_news import (
    KST, SUNDAY_REVIEW_EDITION, AnswerKeyError, JuniorNewsModule, build_draft_quiz,
    build_sunday_review_quiz, format_answer_key_telegram, get_stored_answer_key,
    load_module_config, resolve_answer_key_chat_id,
)
import telegram_bot
from worker import Worker

DATE = "2026-12-26"
SUNDAY = "2026-12-27"
TODAY = "2026-12-28"
FEED_URL = "https://www.nasa.gov/feed/"
SITE_URL = "https://narcionv-dev.github.io/junior-news-web/"
PUBLIC_URL = SITE_URL + "?issue=" + DATE
TOKEN = "123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi"
CHAT_ID = "555000"
FAMILY_CHAT_ID = "-100777"
ALLOW = ["www.nasa.gov"]
FEEDS = [{"id": "nasa", "name": "NASA", "category": "science", "url": FEED_URL}]
NASA_ITEMS = [
    {"title": "NASA, 달 탐사선 새 사진 공개", "link": "https://www.nasa.gov/moon-photo/",
     "summary": "달 표면의 새 사진을 공개했다."},
    {"title": "화성 로버가 아침 온도를 쟀다", "link": "https://www.nasa.gov/mars-weather/",
     "summary": "화성의 아침 온도를 기록했다."},
]


def kst_ts(day=26, hour=7, minute=5, second=0):
    return datetime(2026, 12, day, hour, minute, second, tzinfo=KST).timestamp()


def rss_xml(items):
    parts = ['<rss version="2.0"><channel><title>테스트</title>']
    for it in items:
        parts.append(f"<item><title>{it['title']}</title><link>{it['link']}</link>"
                     f"<description>{it.get('summary', '')}</description></item>")
    parts.append("</channel></rss>")
    return "".join(parts).encode("utf-8")


class FeedWorld:
    """FakeTransport 핸들러 — url 별로 bytes/상태/tuple 을 돌려준다."""

    def __init__(self, routes=None, default_status=503):
        self.routes = dict(routes or {})
        self.default_status = default_status

    def handler(self, method, url, headers, body, timeout):
        value = self.routes.get(url)
        if value is None:
            return fakes.HttpResponse(self.default_status, {}, b"unavailable")
        if isinstance(value, (bytes, bytearray)):
            return fakes.HttpResponse(200, {"content-type": "application/rss+xml"}, bytes(value))
        if isinstance(value, tuple):
            status, payload = value
            return fakes.HttpResponse(status, {}, payload)
        return value


class FakeAdapter:
    def __init__(self):
        self.calls = []

    def open_draft_pr(self, payload):
        self.calls.append(payload)
        return {"url": "https://github.com/narcionv-dev/junior-news-web/pull/99"}


def sunday_recent():
    return [
        {"date": "2026-12-21", "headline": "NASA, 달 탐사선 새 사진 공개",
         "summary": "달 표면의 새 사진을 공개했다.", "topic": "과학·우주",
         "source_url": "https://www.nasa.gov/moon-photo/"},
        {"date": "2026-12-23", "headline": "인류 최초 달 기지 설계 발표",
         "summary": "세계 우주 기관이 달 기지 설계를 발표했다.", "topic": "과학·우주",
         "source_url": "https://www.nasa.gov/moon-base/"},
        {"date": "2026-12-25", "headline": "새 시즌 게임 패치노트 공개",
         "summary": "새 시즌이 시작된다.", "topic": "스포츠·문화",
         "source_url": "https://www.nasa.gov/game-patch/"},
    ]


class FormatAnswerKeyTests(unittest.TestCase):
    def test_regular_answer_key_format(self):
        _quiz, key = build_draft_quiz(DATE, None)
        text = format_answer_key_telegram(DATE, key)
        lines = text.splitlines()
        self.assertEqual(lines[0], f"🔒 주니어 오늘 신문 {DATE} 정답표")
        q_lines = [ln for ln in lines if ln.startswith("q")]
        self.assertEqual(len(q_lines), 5)
        self.assertEqual([ln.split(".", 1)[0] for ln in q_lines],
                         ["q1", "q2", "q3", "q4", "q5"])
        self.assertIn("q2. 정답: O", text)
        self.assertIn("q4. 정답: X", text)
        self.assertIn("q5. 정답: 목성 / 해설: 목성은 태양계에서 가장 큰 행성이에요.", text)
        self.assertNotIn("answer_key", text)
        self.assertIn("✏️", text)

    def test_sunday_review_answer_key_format(self):
        _quiz, key = build_sunday_review_quiz(SUNDAY, sunday_recent())
        self.assertEqual(key.get("edition"), SUNDAY_REVIEW_EDITION)
        text = format_answer_key_telegram(SUNDAY, key)
        self.assertEqual(text.splitlines()[0],
                         f"🔒 주니어 오늘 신문 {SUNDAY} 정답표 — 일요일 주간 복습 특별판")
        q_lines = [ln for ln in text.splitlines() if ln.startswith("q")]
        self.assertEqual(len(q_lines), len(key["answers"]))
        self.assertGreaterEqual(len(q_lines), 3)
        self.assertEqual([ln.split(".", 1)[0] for ln in q_lines],
                         [f"q{i + 1}" for i in range(len(q_lines))])
        self.assertIn("정답:", text)

    def test_redaction_truncation_and_missing_explanation(self):
        secret = "ghp_abcdefghijklmnopqrstuvwxyz0123456789"
        key = {"date": DATE, "answers": {
            "q1": {"answer": f"비밀 {TOKEN} 정답"},
            "q2": {"answer": True, "explanation": f"{secret} 설명 " + "가" * 300},
        }}
        text = format_answer_key_telegram(DATE, key, env={"TELEGRAM_BOT_TOKEN": TOKEN})
        self.assertNotIn(TOKEN, text)
        self.assertNotIn(secret, text)
        self.assertIn("***", text)
        self.assertIn("q2. 정답: O / 해설: ", text)
        self.assertLessEqual(len(text.encode("utf-16-le")) // 2, 4096)
        q1 = [ln for ln in text.splitlines() if ln.startswith("q1.")][0]
        self.assertNotIn("해설:", q1)

        many = {"date": DATE, "answers": {
            f"q{i}": {"answer": "가" * 200, "explanation": "나" * 300} for i in range(1, 41)}}
        capped = format_answer_key_telegram(DATE, many)
        self.assertLessEqual(len(capped.encode("utf-16-le")) // 2, 4096)
        self.assertTrue(capped.endswith("…"))

    def test_invalid_answer_key_raises(self):
        for bad in (None, {}, {"date": DATE, "answers": {}}):
            with self.assertRaises(AnswerKeyError):
                format_answer_key_telegram(DATE, bad)
        _quiz, key = build_draft_quiz(DATE, None)
        with self.assertRaises(AnswerKeyError):
            format_answer_key_telegram(SUNDAY, key)


class AnswerKeyDispatchTests(unittest.TestCase):
    def _module(self, world, now_box, env, sender=None, adapter=None):
        calls = []

        def record(chat_id, text):
            calls.append((chat_id, text))
            return True

        module = JuniorNewsModule(
            env, transport=fakes.FakeTransport(world.handler), now_fn=lambda: now_box[0],
            log=lambda m: None, resolver=fakes.public_resolver,
            sender=sender if sender is not None else record, pr_adapter=adapter)
        return module, calls

    def test_config_default_false_and_validation(self):
        self.assertFalse(load_module_config({})["send_answer_key_telegram"])
        path = Path(__file__).resolve().parent / "config.example.json"
        raw = json.loads(path.read_text(encoding="utf-8"))
        self.assertIs(raw["modules"]["junior_news"]["send_answer_key_telegram"], False)
        self.assertTrue(load_module_config({"send_answer_key_telegram": True})["send_answer_key_telegram"])
        with self.assertRaises(ModuleConfigError):
            load_module_config({"send_answer_key_telegram": "yes"})
        # 정답표 직송 chat_id 는 관리자 TELEGRAM_CHAT_ID 만 — 가족방으로 폴백하지 않는다
        self.assertEqual(resolve_answer_key_chat_id({"TELEGRAM_CHAT_ID": CHAT_ID}), CHAT_ID)
        self.assertEqual(resolve_answer_key_chat_id({"JUNIOR_NEWS_CHAT_ID": FAMILY_CHAT_ID}), "")
        self.assertEqual(resolve_answer_key_chat_id({}), "")

    def test_default_false_never_sends_answer_key(self):
        world = FeedWorld({FEED_URL: rss_xml(NASA_ITEMS)})
        now = [kst_ts()]
        module, calls = self._module(world, now, {"TELEGRAM_CHAT_ID": CHAT_ID,
                                                   "JUNIOR_NEWS_CHAT_ID": FAMILY_CHAT_ID})
        alerts, state = module.check({"enabled": True, "feeds": FEEDS, "allow_hosts": ALLOW}, {})
        self.assertEqual(len(alerts), 1)
        self.assertEqual(calls, [])
        self.assertNotIn("last_answer_key_telegram_date", state)
        stored = get_stored_answer_key(state, DATE)
        self.assertEqual(stored["date"], DATE)
        self.assertEqual(sorted(stored["answers"]), ["q1", "q2", "q3", "q4", "q5"])
        self.assertNotIn("answer_key", alerts[0].text)
        self.assertNotIn("목성은 태양계에서 가장 큰 행성이에요", alerts[0].text)

    def test_true_sends_answer_key_as_separate_admin_only_message_and_keeps_public_clean(self):
        world = FeedWorld({FEED_URL: rss_xml(NASA_ITEMS), PUBLIC_URL: (200, b"<html>ok</html>")})
        now = [kst_ts(hour=7, minute=5)]
        adapter = FakeAdapter()
        env = {"TELEGRAM_BOT_TOKEN": TOKEN, "TELEGRAM_CHAT_ID": CHAT_ID,
               "JUNIOR_NEWS_CHAT_ID": FAMILY_CHAT_ID}
        module, calls = self._module(world, now, env, adapter=adapter)
        cfg = {"enabled": True, "feeds": FEEDS, "allow_hosts": ALLOW, "dry_run": False,
               "send_answer_key_telegram": True, "dispatch_enabled": True}
        alerts, state = module.check(cfg, {})
        self.assertEqual(len(alerts), 1)

        # 1) 새 정답표는 관리자 TELEGRAM_CHAT_ID 로만 별도 메시지 1건
        self.assertEqual(len(calls), 1)
        admin_chat, answer_text = calls[0]
        self.assertEqual(admin_chat, CHAT_ID)
        self.assertNotEqual(admin_chat, FAMILY_CHAT_ID)
        self.assertEqual(answer_text.splitlines()[0], f"🔒 주니어 오늘 신문 {DATE} 정답표")
        self.assertIn("q5. 정답: 목성 / 해설: 목성은 태양계에서 가장 큰 행성이에요.", answer_text)
        self.assertEqual(state["last_answer_key_telegram_date"], DATE)
        self.assertEqual(state["last_answer_key_telegram"]["date"], DATE)
        self.assertTrue(state["last_issue"]["answer_key_stored"])
        self.assertEqual(get_stored_answer_key(state, DATE)["date"], DATE)

        # 2) 공개 산출물(PR 파일·본문·알림·last_issue)에는 정답지가 없다
        self.assertEqual(len(adapter.calls), 1)
        payload = adapter.calls[0]
        self.assertNotIn("answer_key", payload["body"])
        files_blob = json.dumps(payload["files"], ensure_ascii=False)
        self.assertNotIn("answer_key", files_blob)
        self.assertNotIn("목성은 태양계에서 가장 큰 행성이에요", files_blob)
        self.assertNotIn("answer_key", alerts[0].text)
        self.assertNotIn("목성은 태양계에서 가장 큰 행성이에요", alerts[0].text)
        self.assertNotIn("answer_key", state["last_issue"])
        self.assertNotIn("목성은 태양계에서 가장 큰 행성이에요",
                         json.dumps(state["last_issue"], ensure_ascii=False))

        # 3) 같은 날 두 번째 체크(이미 발행됨)에 정답표를 다시 보내지 않는다
        now[0] = kst_ts(hour=7, minute=10)
        _alerts2, state = module.check(cfg, state)
        self.assertEqual([c for c in calls if c[0] == CHAT_ID], [(CHAT_ID, answer_text)])

        # 4) 07:30 가족방 발송은 별도 — 공개 링크만 가고 정답은 없다
        now[0] = kst_ts(hour=7, minute=30)
        _alerts3, state = module.check(cfg, state)
        family_calls = [c for c in calls if c[0] == FAMILY_CHAT_ID]
        self.assertEqual(len(family_calls), 1)
        family_text = family_calls[0][1]
        self.assertIn("발행 완료", family_text)
        self.assertIn(PUBLIC_URL, family_text)
        self.assertNotIn("정답표", family_text)
        self.assertNotIn("목성은 태양계에서 가장 큰 행성이에요", family_text)
        self.assertNotIn("answer_key", family_text)
        self.assertEqual(len([c for c in calls if c[0] == CHAT_ID]), 1)

    def test_no_admin_chat_id_does_not_fall_back_to_family_chat(self):
        world = FeedWorld({FEED_URL: rss_xml(NASA_ITEMS)})
        now = [kst_ts()]
        module, calls = self._module(world, now, {"JUNIOR_NEWS_CHAT_ID": FAMILY_CHAT_ID})
        _alerts, state = module.check({"enabled": True, "feeds": FEEDS, "allow_hosts": ALLOW,
                                       "send_answer_key_telegram": True}, {})
        self.assertEqual(calls, [])
        self.assertNotIn("last_answer_key_telegram_date", state)
        self.assertEqual(state["last_answer_key_telegram_error"]["error"], "no_chat_id")
        self.assertTrue(state["last_issue"]["answer_key_stored"])


def tg_update(update_id, text, chat_id=CHAT_ID):
    return {"update_id": update_id,
            "message": {"message_id": update_id,
                        "chat": {"id": int(chat_id) if str(chat_id).isdigit() else chat_id},
                        "text": text}}


class JuniorAnswerCommandTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.requests = []
        self.batches = []
        self.env = {"TELEGRAM_BOT_TOKEN": TOKEN, "TELEGRAM_CHAT_ID": CHAT_ID}
        _quiz, self.key26 = build_draft_quiz(DATE, None)
        _quiz, self.key25 = build_draft_quiz("2026-12-25", None)
        def handler(method, url, headers, body, timeout):
            name = urlparse.urlsplit(url).path.rsplit("/", 1)[-1]
            self.requests.append({"action": name, "body": body})
            if name == "getUpdates":
                batch = self.batches.pop(0) if self.batches else []
                return fakes.json_response({"ok": True, "result": batch})
            if name == "sendMessage":
                return fakes.json_response({"ok": True, "result": {"message_id": 1}})
            return fakes.json_response({"ok": False}, status=404)

        self.handler = handler

    def tearDown(self):
        self.tmp.cleanup()

    def make_worker(self, answer_keys=None, now_day=28):
        transport = fakes.FakeTransport(self.handler)
        w = Worker({}, self.env, self.base, modules={}, transport=transport,
                   now_fn=lambda: kst_ts(day=now_day), sleep_fn=lambda s: None,
                   log=lambda m: None)
        if answer_keys is not None:
            w.state["modules"] = {"junior_news": {"answer_keys": answer_keys}}
        return w

    def sent_texts(self):
        return [r["body"]["text"] for r in self.requests if r["action"] == "sendMessage"]

    def test_command_registered_with_argument_and_help(self):
        self.assertIn("junior_answer", telegram_bot.ALLOWED_BOT_COMMANDS)
        self.assertIn("junior_answer", telegram_bot.ARG_BOT_COMMANDS)
        self.assertIn("/junior_answer", telegram_bot.TelegramCommandBot("t", "c")._help_text())

    def test_authorized_lookup_returns_formatted_answer_key(self):
        w = self.make_worker({DATE: self.key26})
        msg = tg_update(1, "/junior_answer " + DATE)["message"]
        reply = w.handle_junior_answer(DATE, msg)
        self.assertEqual(reply, format_answer_key_telegram(DATE, self.key26, env=self.env,
                                                          redactor=w.redactor))
        self.assertTrue(reply.startswith(f"🔒 주니어 오늘 신문 {DATE} 정답표"))
        self.assertIn("q5. 정답: 목성", reply)
        self.assertEqual(w._bot_dispatchers()["junior_answer"](DATE, msg), reply)

    def test_telegram_poll_delivers_answer_key_only_to_admin_chat(self):
        self.batches = [[tg_update(1, f"/junior_answer {DATE}", chat_id=CHAT_ID),
                         tg_update(2, f"/junior_answer {DATE}", chat_id="999999")], []]
        w = self.make_worker({DATE: self.key26})
        handled = w.bot.poll_once(w.state, w._bot_dispatchers(), timeout=0)
        self.assertEqual(handled, 1)
        texts = self.sent_texts()
        self.assertEqual(len(texts), 1)
        self.assertIn("🔒 주니어 오늘 신문", texts[0])
        self.assertIn("q5. 정답: 목성", texts[0])
        self.assertEqual(w.bot.unauthorized_ignored, 1)

    def test_non_admin_and_missing_message_get_empty_response(self):
        w = self.make_worker({DATE: self.key26})
        self.assertEqual(w.handle_junior_answer(DATE, {"chat": {"id": 999999}}), "")
        self.assertEqual(w.handle_junior_answer(DATE, None), "")
        self.assertEqual(w.handle_junior_answer(DATE, {}), "")
        did, reply = w.bot.dispatch(
            tg_update(3, "/junior_answer " + DATE, chat_id="999999")["message"],
            w._bot_dispatchers())
        self.assertTrue(did)
        self.assertEqual(reply, "")

    def test_default_date_today_else_latest_stored_with_note(self):
        _quiz, key28 = build_draft_quiz(TODAY, None)
        w = self.make_worker({"2026-12-25": self.key25, TODAY: key28})
        msg = tg_update(1, "/junior_answer")["message"]
        reply = w.handle_junior_answer("", msg)
        self.assertEqual(reply.splitlines()[0], f"🔒 주니어 오늘 신문 {TODAY} 정답표")

        w2 = self.make_worker({DATE: self.key26, "2026-12-25": self.key25})
        reply2 = w2.handle_junior_answer("", msg)
        self.assertIn(f"오늘({TODAY}) 정답표는 없어서 가장 최근({DATE})", reply2)
        self.assertIn(f"🔒 주니어 오늘 신문 {DATE} 정답표", reply2)
        self.assertIn("q5. 정답: 목성", reply2)

    def test_missing_date_lists_recent_stored_dates_and_invalid_date_usage(self):
        w = self.make_worker({"2026-12-25": self.key25, DATE: self.key26})
        msg = tg_update(1, "/junior_answer 2026-12-01")["message"]
        reply = w.handle_junior_answer("2026-12-01", msg)
        self.assertIn("2026-12-01 정답표는 저장돼 있지 않아요", reply)
        self.assertIn("2026-12-25", reply)
        self.assertIn(DATE, reply)
        self.assertNotIn("q1.", reply)
        bad = w.handle_junior_answer("2026-13-40", msg)
        self.assertIn("올바르지 않아요", bad)
        usage = w.handle_junior_answer("abc", msg)
        self.assertIn("사용법: /junior_answer [YYYY-MM-DD]", usage)

    def test_no_stored_answer_keys_gives_helpful_message(self):
        w = self.make_worker({})
        msg = tg_update(1, "/junior_answer")["message"]
        reply = w.handle_junior_answer("", msg)
        self.assertIn("저장된 정답표가 없어요", reply)


if __name__ == "__main__":
    unittest.main()

"""telegram_bot.py 테스트 — 비인가 chat_id 거부 · 허용 명령 · offset · 토큰 비노출."""

from __future__ import annotations

import unittest
from urllib import parse as urlparse

import fakes
from telegram_bot import TelegramCommandBot, parse_bot_command, truncate_text

TOKEN = "123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi"
CHAT_ID = "777001"


def update(update_id: int, text: str, chat_id=CHAT_ID):
    return {"update_id": update_id,
            "message": {"message_id": update_id, "chat": {"id": int(chat_id) if str(chat_id).isdigit() else chat_id},
                        "text": text}}


class TelegramWorld:
    def __init__(self, update_batches):
        self.batches = list(update_batches)
        self.requests = []

    def handler(self, method, url, headers, body, timeout):
        method_name = urlparse.urlsplit(url).path.rsplit("/", 1)[-1]
        self.requests.append({"method": method, "url": url, "body": body})
        if method_name == "getUpdates":
            batch = self.batches.pop(0) if self.batches else []
            return fakes.json_response({"ok": True, "result": batch})
        if method_name == "sendMessage":
            return fakes.json_response({"ok": True, "result": {"message_id": 1}})
        return fakes.json_response({"ok": False}, status=404)


class TelegramBotTests(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.logs = []

        def dispatcher(name):
            def fn(*args):
                self.calls.append((name, args))
                return f"{name} reply"
            return fn

        self.dispatchers = {name: dispatcher(name) for name in
                            ("status", "digest", "ddalkak", "check", "pause", "resume")}

    def build(self, batches):
        self.world = TelegramWorld(batches)
        self.transport = fakes.FakeTransport(self.world.handler)
        return TelegramCommandBot(TOKEN, CHAT_ID, transport=self.transport, log=self.logs.append)

    def test_parse_bot_command(self):
        self.assertEqual(parse_bot_command("/check https://a.com/x"), ("check", "https://a.com/x"))
        self.assertEqual(parse_bot_command("/status@kkabiapbot"), ("status", ""))
        self.assertEqual(parse_bot_command("hello"), ("", ""))
        self.assertEqual(parse_bot_command(None), ("", ""))

    def test_unauthorized_chat_id_rejected(self):
        bot = self.build([[update(1, "/status", chat_id="999999"),
                           update(2, "/check https://narcion-spec.github.io/", chat_id="12345"),
                           update(3, "/pause", chat_id="-100200")]])
        state = {}
        handled = bot.poll_once(state, self.dispatchers)
        self.assertEqual(handled, 0)
        self.assertEqual(self.calls, [])
        self.assertEqual(bot.unauthorized_ignored, 3)
        # sendMessage 는 한 번도 호출되지 않는다
        self.assertFalse(any("/sendMessage" in r["url"] for r in self.world.requests))
        self.assertEqual(state["telegram_update_offset"], 4)

    def test_authorized_commands_dispatch_and_reply(self):
        bot = self.build([[update(10, "/status"),
                           update(11, "/digest"),
                           update(12, "/ddalkak"),
                           update(13, "/check https://narcion-spec.github.io/option-pro/"),
                           update(14, "/pause 30"),
                           update(15, "/resume")]])
        state = {}
        handled = bot.poll_once(state, self.dispatchers)
        self.assertEqual(handled, 6)
        self.assertEqual([c[0] for c in self.calls],
                         ["status", "digest", "ddalkak", "check", "pause", "resume"])
        self.assertEqual(self.calls[3][1], ("https://narcion-spec.github.io/option-pro/",))
        self.assertEqual(self.calls[4][1], ("30",))
        sends = [r["body"] for r in self.world.requests if "/sendMessage" in r["url"]]
        self.assertEqual(len(sends), 6)
        self.assertTrue(all(s["chat_id"] == CHAT_ID for s in sends))
        self.assertEqual(state["telegram_update_offset"], 16)

    def test_mixed_authorized_and_unauthorized(self):
        bot = self.build([[update(20, "/status", chat_id="999"),
                           update(21, "/resume")]])
        state = {}
        handled = bot.poll_once(state, self.dispatchers)
        self.assertEqual(handled, 1)
        self.assertEqual(self.calls, [("resume", ())])

    def test_unknown_command_returns_help_not_dispatched(self):
        bot = self.build([[update(30, "/shell rm -rf /")]])
        state = {}
        handled = bot.poll_once(state, self.dispatchers)
        self.assertEqual(handled, 1)
        self.assertEqual(self.calls, [])
        sends = [r["body"] for r in self.world.requests if "/sendMessage" in r["url"]]
        self.assertIn("허용 명령", sends[0]["text"])

    def test_plain_text_ignored(self):
        bot = self.build([[update(40, "안녕")]])
        handled = bot.poll_once({}, self.dispatchers)
        self.assertEqual(handled, 0)
        self.assertEqual(self.calls, [])

    def test_offset_sent_on_next_poll(self):
        bot = self.build([[update(50, "/status")], []])
        state = {}
        bot.poll_once(state, self.dispatchers)
        bot.poll_once(state, self.dispatchers)
        get_updates = [r["body"] for r in self.world.requests if "/getUpdates" in r["url"]]
        self.assertEqual(len(get_updates), 2)
        self.assertEqual(get_updates[1]["offset"], 51)

    def test_check_without_argument_gives_usage(self):
        bot = self.build([[update(60, "/check")]])
        seen = []

        def check(arg):
            seen.append(arg)
            return "사용법: /check <https://주소>" if not arg.strip() else "ok"

        bot.poll_once({}, {"check": check})
        sends = [r["body"]["text"] for r in self.world.requests if "/sendMessage" in r["url"]]
        self.assertIn("사용법", sends[0])
        self.assertEqual(seen, [""])

    def test_not_configured(self):
        transport = fakes.FakeTransport(lambda *a: self.fail("network must not be called"))
        bot = TelegramCommandBot("", "", transport=transport)
        self.assertFalse(bot.configured)
        self.assertEqual(bot.poll_once({}, self.dispatchers), 0)
        self.assertFalse(bot.send_message("x"))

    def test_token_never_in_logs_or_replies(self):
        def failing_handler(method, url, headers, body, timeout):
            raise OSError(f"failed url {url}")
        bot = TelegramCommandBot(TOKEN, CHAT_ID,
                                 transport=fakes.FakeTransport(failing_handler),
                                 log=self.logs.append)
        bot.poll_once({}, self.dispatchers)
        bot.send_message("hi")
        joined = "\n".join(self.logs)
        self.assertNotIn(TOKEN, joined)
        # 오류 메시지에도 토큰 미노출
        reply = bot.dispatch({"text": "/check x"}, {"check": lambda a: (_ for _ in ()).throw(
            RuntimeError(f"boom {TOKEN}"))})
        self.assertNotIn(TOKEN, reply[1])

    def test_truncate_text(self):
        long = "가" * 5000
        out = truncate_text(long, 4096)
        self.assertLessEqual(len(out.encode("utf-16-le")) // 2, 4096)
        self.assertTrue(out.endswith("…"))

    def test_dispatcher_exception_returns_safe_reply(self):
        bot = self.build([])
        did, reply = bot.dispatch({"text": "/status"},
                                  {"status": lambda: (_ for _ in ()).throw(ValueError("x"))})
        self.assertTrue(did)
        self.assertIn("명령 처리 실패", reply)


if __name__ == "__main__":
    unittest.main()

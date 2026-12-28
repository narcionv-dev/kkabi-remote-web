"""텔레그램 버튼 메뉴(/menu · callback_query) 테스트.

- /menu · /m 인라인 키보드 그리드(4행 × 3열)와 모듈 ON/OFF 🟢/⚪ 표시
- getUpdates allowed_updates 에 callback_query 포함
- callback_query 허용 chat_id / 다른 chat_id 차단(응답·디스패치 0)
- answerCallbackQuery 필수 호출 + 결과 답장
- cmd:* · toggle:* 화이트리스트 디스패치, 기존 텍스트 명령 회귀 0
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from urllib import parse as urlparse

import fakes
import telegram_bot
import worker as worker_mod
from modules.base import BaseModule, ModuleMetadata
from telegram_bot import (
    ALLOWED_CALLBACK_COMMANDS, MENU_TOGGLE_MODULES, MENU_ROWS, TelegramCommandBot,
    build_menu_keyboard,
)

TOKEN = "123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi"
CHAT_ID = "777001"
NOW = 1_800_000_000.0


def update(update_id: int, text: str, chat_id=CHAT_ID):
    return {"update_id": update_id,
            "message": {"message_id": update_id,
                        "chat": {"id": int(chat_id) if str(chat_id).isdigit() else chat_id},
                        "text": text}}


def callback_update(update_id: int, data: str, chat_id=CHAT_ID, cb_id: str = None):
    return {"update_id": update_id,
            "callback_query": {"id": cb_id or f"cb-{update_id}", "from": {"id": 1},
                               "data": data,
                               "message": {"message_id": 100,
                                           "chat": {"id": int(chat_id) if str(chat_id).isdigit() else chat_id}}}}


class MenuWorld:
    def __init__(self, update_batches):
        self.batches = list(update_batches)
        self.requests = []

    def handler(self, method, url, headers, body, timeout):
        method_name = urlparse.urlsplit(url).path.rsplit("/", 1)[-1]
        self.requests.append({"action": method_name, "url": url, "body": body, "timeout": timeout})
        if method_name == "getUpdates":
            batch = self.batches.pop(0) if self.batches else []
            return fakes.json_response({"ok": True, "result": batch})
        if method_name in ("sendMessage", "answerCallbackQuery", "deleteMessage"):
            return fakes.json_response({"ok": True, "result": {"message_id": 1}})
        return fakes.json_response({"ok": False}, status=404)

    def bodies(self, action):
        return [r["body"] for r in self.requests if r["action"] == action]


class MenuKeyboardTests(unittest.TestCase):
    def test_keyboard_grid_matches_spec(self):
        keyboard = build_menu_keyboard({})
        rows = keyboard["inline_keyboard"]
        self.assertEqual(len(rows), 5)
        self.assertTrue(all(len(row) == 3 for row in rows[:4]))
        self.assertEqual([b["callback_data"] for row in rows for b in row], [
            "cmd:status", "cmd:pause", "cmd:resume",
            "cmd:ddalkak", "cmd:task_status", "cmd:setkey_status",
            "toggle:web_qa", "toggle:ddalkak_watcher", "toggle:junior_news",
            "toggle:gitbap_digest", "toggle:rate_watch", "toggle:mark_watch",
            "cmd:flag",
        ])
        self.assertEqual(rows[0][0]["text"], "📊 상태")
        self.assertEqual(rows[1][1]["text"], "🤖 코더상태")
        self.assertEqual(rows[1][2]["text"], "🔑 키상태")
        self.assertEqual(rows[4], [{"text": "🚩 플래그", "callback_data": "cmd:flag"}])
        self.assertEqual(len(MENU_ROWS), 5)

    def test_toggle_labels_show_on_off_state(self):
        keyboard = build_menu_keyboard({"web_qa": True, "ddalkak_watcher": False,
                                        "junior_news": True, "gitbap_digest": None})
        buttons = {b["callback_data"]: b["text"] for row in keyboard["inline_keyboard"] for b in row}
        self.assertTrue(buttons["toggle:web_qa"].startswith("🟢 "))
        self.assertIn("🌐 web_qa", buttons["toggle:web_qa"])
        self.assertTrue(buttons["toggle:ddalkak_watcher"].startswith("⚪ "))
        self.assertTrue(buttons["toggle:junior_news"].startswith("🟢 "))
        # None(미설치)·누락은 ⚪
        self.assertTrue(buttons["toggle:gitbap_digest"].startswith("⚪ "))
        self.assertTrue(buttons["toggle:rate_watch"].startswith("⚪ "))
        self.assertTrue(buttons["toggle:mark_watch"].startswith("⚪ "))
        # cmd:* 버튼은 상태 표시 없음
        self.assertFalse(buttons["cmd:status"].startswith(("🟢", "⚪")))

    def test_whitelists(self):
        self.assertEqual(set(MENU_TOGGLE_MODULES), {
            "web_qa", "ddalkak_watcher", "junior_news",
            "gitbap_digest", "rate_watch", "mark_watch"})
        self.assertEqual(set(ALLOWED_CALLBACK_COMMANDS), {
            "status", "pause", "resume", "ddalkak", "flag", "task_status", "setkey_status"})
        self.assertNotIn("security", MENU_TOGGLE_MODULES)
        self.assertNotIn("auto_update", MENU_TOGGLE_MODULES)
        self.assertNotIn("setkey", ALLOWED_CALLBACK_COMMANDS)


class MenuBotTests(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.logs = []
        self.menu_states = {"web_qa": True, "junior_news": False}

        def dispatcher(name):
            def fn(*args):
                self.calls.append((name, args))
                return f"{name} reply"
            return fn

        self.dispatchers = {name: dispatcher(name) for name in
                            ("status", "ddalkak", "pause", "resume", "task_status", "setkey_status")}
        self.dispatchers["toggle"] = dispatcher("toggle")

    def build(self, batches, menu_provider=None):
        self.world = MenuWorld(batches)
        transport = fakes.FakeTransport(self.world.handler)
        if menu_provider is None:
            menu_provider = lambda: (telegram_bot.MENU_TEXT,
                                     build_menu_keyboard(self.menu_states))
        return TelegramCommandBot(TOKEN, CHAT_ID, transport=transport,
                                  log=self.logs.append, menu_provider=menu_provider)

    def test_menu_command_sends_inline_keyboard(self):
        bot = self.build([[update(1, "/menu"), update(2, "/m@kkabiapbot")]])
        handled = bot.poll_once({}, self.dispatchers)
        self.assertEqual(handled, 2)
        sends = self.world.bodies("sendMessage")
        self.assertEqual(len(sends), 2)
        for body in sends:
            self.assertEqual(body["chat_id"], CHAT_ID)
            self.assertEqual(body["reply_markup"], {"inline_keyboard": build_menu_keyboard(self.menu_states)["inline_keyboard"]})
        rows = sends[0]["reply_markup"]["inline_keyboard"]
        self.assertEqual(len(rows), 5)
        labels = {b["callback_data"]: b["text"] for row in rows for b in row}
        self.assertTrue(labels["toggle:web_qa"].startswith("🟢 "))
        self.assertTrue(labels["toggle:junior_news"].startswith("⚪ "))
        self.assertEqual(self.calls, [])

    def test_menu_fallback_when_provider_fails(self):
        def boom():
            raise RuntimeError("boom")
        bot = self.build([[update(1, "/menu")]], menu_provider=boom)
        handled = bot.poll_once({}, self.dispatchers)
        self.assertEqual(handled, 1)
        body = self.world.bodies("sendMessage")[0]
        self.assertEqual(len(body["reply_markup"]["inline_keyboard"]), 5)
        self.assertTrue(any("menu build failed" in line for line in self.logs))

    def test_allowed_updates_include_callback_query(self):
        bot = self.build([[]])
        bot.poll_once({}, self.dispatchers)
        body = self.world.bodies("getUpdates")[0]
        self.assertIn("message", body["allowed_updates"])
        self.assertIn("callback_query", body["allowed_updates"])

    def test_callback_cmd_dispatches_answers_and_replies(self):
        bot = self.build([[callback_update(10, "cmd:status"),
                           callback_update(11, "cmd:pause"),
                           callback_update(12, "cmd:resume"),
                           callback_update(13, "cmd:ddalkak"),
                           callback_update(14, "cmd:task_status"),
                           callback_update(15, "cmd:setkey_status")]])
        handled = bot.poll_once({}, self.dispatchers)
        self.assertEqual(handled, 6)
        self.assertEqual([c[0] for c in self.calls],
                         ["status", "pause", "resume", "ddalkak", "task_status", "setkey_status"])
        self.assertTrue(all(c[1] == () for c in self.calls))
        answers = self.world.bodies("answerCallbackQuery")
        self.assertEqual([a["callback_query_id"] for a in answers],
                         [f"cb-{i}" for i in range(10, 16)])
        self.assertTrue(all("text" in a for a in answers))
        sends = self.world.bodies("sendMessage")
        self.assertEqual(len(sends), 6)
        self.assertIn("status reply", sends[0]["text"])
        # 각 콜백은 answerCallbackQuery → sendMessage 순서
        actions = [r["action"] for r in self.world.requests if r["action"] != "getUpdates"]
        self.assertEqual(actions[:2], ["answerCallbackQuery", "sendMessage"])

    def test_callback_toggle_uses_existing_toggle_dispatcher(self):
        bot = self.build([[callback_update(20, "toggle:web_qa"),
                           callback_update(21, "toggle:gitbap_digest")]])
        handled = bot.poll_once({}, self.dispatchers)
        self.assertEqual(handled, 2)
        self.assertEqual(self.calls, [("toggle", ("web_qa toggle",)),
                                      ("toggle", ("gitbap_digest toggle",))])
        answers = self.world.bodies("answerCallbackQuery")
        self.assertEqual(len(answers), 2)
        sends = self.world.bodies("sendMessage")
        self.assertEqual([s["text"] for s in sends], ["toggle reply", "toggle reply"])

    def test_callback_from_other_chat_ignored(self):
        bot = self.build([[callback_update(30, "cmd:status", chat_id="999999"),
                           callback_update(31, "toggle:web_qa", chat_id="-100200")]])
        state = {}
        handled = bot.poll_once(state, self.dispatchers)
        self.assertEqual(handled, 0)
        self.assertEqual(self.calls, [])
        self.assertEqual(bot.unauthorized_ignored, 2)
        self.assertEqual(self.world.bodies("answerCallbackQuery"), [])
        self.assertEqual(self.world.bodies("sendMessage"), [])
        self.assertEqual(state["telegram_update_offset"], 32)
        joined = "\n".join(self.logs)
        self.assertNotIn(TOKEN, joined)
        self.assertNotIn(CHAT_ID, joined)

    def test_callback_whitelist_rejects_unknown_actions(self):
        bot = self.build([[callback_update(40, "toggle:security"),
                           callback_update(41, "toggle:auto_update"),
                           callback_update(42, "cmd:setkey"),
                           callback_update(43, "cmd:task"),
                           callback_update(44, "shell:rm"),
                           callback_update(45, "toggle:")]])
        handled = bot.poll_once({}, self.dispatchers)
        self.assertEqual(handled, 6)
        self.assertEqual(self.calls, [])
        answers = self.world.bodies("answerCallbackQuery")
        self.assertEqual(len(answers), 6)
        sends = self.world.bodies("sendMessage")
        self.assertEqual(len(sends), 6)
        for i, body in enumerate(sends[:2]):
            self.assertIn("허용되지 않은 모듈", body["text"])
        for body in sends[2:4]:
            self.assertIn("허용되지 않은", body["text"])
        self.assertIn("알 수 없는", sends[4]["text"])     # 알 수 없는 prefix
        self.assertIn("허용되지 않은", sends[5]["text"])   # 빈 모듈 이름

    def test_callback_exception_still_answers(self):
        bot = self.build([[callback_update(50, "cmd:status")]])
        handled = bot.poll_once({}, {"status": lambda: (_ for _ in ()).throw(
            RuntimeError(f"boom {TOKEN}"))})
        self.assertEqual(handled, 1)
        self.assertEqual(len(self.world.bodies("answerCallbackQuery")), 1)
        send = self.world.bodies("sendMessage")[0]
        self.assertIn("명령 처리 실패", send["text"])
        self.assertNotIn(TOKEN, send["text"])

    def test_mixed_text_and_callback_batch_preserves_text_commands(self):
        bot = self.build([[update(60, "/status"),
                           callback_update(61, "cmd:pause"),
                           update(62, "/check https://narcion-spec.github.io/")]])
        seen = []
        dispatchers = dict(self.dispatchers)

        def status():
            seen.append(("status", ()))
            return "status reply"

        def check(arg):
            seen.append(("check", (arg,)))
            return "check reply"

        def pause():
            seen.append(("pause", ()))
            return "pause reply"

        dispatchers.update({"status": status, "check": check, "pause": pause})
        handled = bot.poll_once({}, dispatchers)
        self.assertEqual(handled, 3)
        self.assertEqual(seen, [("status", ()), ("pause", ()),
                                ("check", ("https://narcion-spec.github.io/",))])
        self.assertEqual(len(self.world.bodies("answerCallbackQuery")), 1)

    def test_unauthorized_text_message_still_rejected(self):
        bot = self.build([[update(70, "/menu", chat_id="999999")]])
        handled = bot.poll_once({}, self.dispatchers)
        self.assertEqual(handled, 0)
        self.assertEqual(self.world.bodies("sendMessage"), [])
        self.assertEqual(bot.unauthorized_ignored, 1)


class NamedModule(BaseModule):
    def __init__(self, name, enabled_by_default=False, **kw):
        self.metadata = ModuleMetadata(name=name, title=name, default_interval_seconds=60,
                                       enabled_by_default=enabled_by_default)
        super().__init__(**kw)


class WorkerMenuTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.logs = []
        self.env = {"TELEGRAM_BOT_TOKEN": TOKEN, "TELEGRAM_CHAT_ID": CHAT_ID}
        self.config = {
            "modules": {
                "web_qa": {"enabled": True, "interval_seconds": 3600},
                "ddalkak_watcher": {"enabled": True, "interval_seconds": 1800},
                "junior_news": {"enabled": False, "interval_seconds": 3600},
                "github_watcher": {"enabled": False, "interval_seconds": 120},
            },
            "telegram_commands": {"enabled": True},
            "commands": {"enabled": False},
        }
        self.modules = {
            "web_qa": NamedModule("web_qa", enabled_by_default=True, env=self.env),
            "ddalkak_watcher": NamedModule("ddalkak_watcher", enabled_by_default=True, env=self.env),
            "junior_news": NamedModule("junior_news", enabled_by_default=False, env=self.env),
            "github_watcher": NamedModule("github_watcher", enabled_by_default=False, env=self.env),
        }

    def tearDown(self):
        self.tmp.cleanup()

    def build(self, world):
        transport = fakes.FakeTransport(world.handler)
        return worker_mod.Worker(
            self.config, self.env, self.base, modules=self.modules, transport=transport,
            now_fn=lambda: NOW, log=self.logs.append)

    def test_menu_labels_read_current_module_state(self):
        w = self.build(MenuWorld([]))
        states = w._menu_states()
        self.assertIs(states["web_qa"], True)
        self.assertIs(states["ddalkak_watcher"], True)
        self.assertIs(states["junior_news"], False)
        self.assertIsNone(states["gitbap_digest"])   # 미병합 모듈
        self.assertIsNone(states["rate_watch"])
        self.assertIsNone(states["mark_watch"])
        text, markup = w.bot.menu_payload()
        labels = {b["callback_data"]: b["text"] for row in markup["inline_keyboard"] for b in row}
        self.assertTrue(labels["toggle:web_qa"].startswith("🟢 "))
        self.assertTrue(labels["toggle:junior_news"].startswith("⚪ "))
        self.assertTrue(labels["toggle:gitbap_digest"].startswith("⚪ "))

    def test_worker_menu_command_via_poll_telegram(self):
        world = MenuWorld([[update(1, "/menu")]])
        w = self.build(world)
        self.assertEqual(w.poll_telegram(timeout=0), 1)
        body = world.bodies("sendMessage")[0]
        rows = body["reply_markup"]["inline_keyboard"]
        self.assertEqual(len(rows), 5)
        labels = {b["callback_data"]: b["text"] for row in rows for b in row}
        self.assertTrue(labels["toggle:web_qa"].startswith("🟢 "))
        self.assertIn("메뉴", body["text"])

    def test_toggle_button_flips_module_and_menu_reflects_it(self):
        world = MenuWorld([[callback_update(1, "toggle:web_qa", cb_id="c1"), update(2, "/menu")]])
        w = self.build(world)
        self.assertEqual(w.poll_telegram(timeout=0), 2)
        self.assertIs(w._menu_states()["web_qa"], False)
        self.assertEqual(w.state["module_toggles"]["web_qa"], False)
        self.assertIn("web_qa: 꺼짐", world.bodies("sendMessage")[0]["text"])
        self.assertEqual(world.bodies("answerCallbackQuery")[0]["callback_query_id"], "c1")
        rows = world.bodies("sendMessage")[1]["reply_markup"]["inline_keyboard"]
        labels = {b["callback_data"]: b["text"] for row in rows for b in row}
        self.assertTrue(labels["toggle:web_qa"].startswith("⚪ "))
        # 다시 누르면 켜짐
        world2 = MenuWorld([[callback_update(3, "toggle:web_qa", cb_id="c2")]])
        w.transport = fakes.FakeTransport(world2.handler)
        w.bot.transport = w.transport
        w.poll_telegram(timeout=0)
        self.assertIs(w._menu_states()["web_qa"], True)
        self.assertIn("web_qa: 켜짐", world2.bodies("sendMessage")[0]["text"])

    def test_toggle_uninstalled_module_gives_friendly_notice(self):
        w = self.build(MenuWorld([]))
        handlers = w._bot_dispatchers()
        for name in ("gitbap_digest", "rate_watch", "mark_watch"):
            reply = handlers["toggle"](f"{name} toggle")
            self.assertIn("아직 설치/설정 안 됨", reply)
            self.assertEqual(w.state.get("module_toggles", {}), {})
        # 기존 동작 보존: 알 수 없는 모듈·사용법 오류
        self.assertIn("알 수 없는 모듈", handlers["toggle"]("nope on"))
        self.assertIn("사용법", handlers["toggle"]("web_qa"))
        self.assertIn("toggle", handlers)

    def test_cmd_buttons_dispatch_worker_handlers(self):
        world = MenuWorld([[callback_update(1, "cmd:pause", cb_id="a"),
                            callback_update(2, "cmd:resume", cb_id="b"),
                            callback_update(3, "cmd:setkey_status", cb_id="c"),
                            callback_update(4, "cmd:task_status", cb_id="d")]])
        w = self.build(world)
        self.assertEqual(w.poll_telegram(timeout=0), 4)
        answers = [a["callback_query_id"] for a in world.bodies("answerCallbackQuery")]
        self.assertEqual(answers, ["a", "b", "c", "d"])
        sends = [s["text"] for s in world.bodies("sendMessage")]
        self.assertIn("일시정지", sends[0])
        self.assertIn("일시정지 해제", sends[1])
        self.assertIn("LLM keys", sends[2])
        self.assertIn("미니 코더", sends[3])
        self.assertFalse(w.state["control"]["paused"])
        # 상태 버튼은 /status 와 같은 상태 텍스트
        world2 = MenuWorld([[callback_update(5, "cmd:status", cb_id="e")]])
        w.transport = fakes.FakeTransport(world2.handler)
        w.bot.transport = w.transport
        w.poll_telegram(timeout=0)
        self.assertIn("S21 Worker", world2.bodies("sendMessage")[0]["text"])

    def test_callback_from_wrong_chat_does_not_toggle(self):
        world = MenuWorld([[callback_update(1, "toggle:web_qa", chat_id="999999", cb_id="x")]])
        w = self.build(world)
        self.assertEqual(w.poll_telegram(timeout=0), 0)
        self.assertIs(w._menu_states()["web_qa"], True)
        self.assertEqual(world.bodies("answerCallbackQuery"), [])
        self.assertEqual(world.bodies("sendMessage"), [])
        self.assertEqual(w.bot.unauthorized_ignored, 1)


if __name__ == "__main__":
    unittest.main()

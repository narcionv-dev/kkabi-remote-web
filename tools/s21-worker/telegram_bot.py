#!/usr/bin/env python3
"""telegram_bot.py — 선택적 텔레그램 2-way 명령 핸들러 (long polling).

`TELEGRAM_CHAT_ID` 로 설정된 단 하나의 채팅에서 온 명령만 처리한다.
허용 명령: /status, /digest, /ddalkak, /check <url>, /pause, /resume, /ask <질문>, /handoff <메시지>,
/toggle <module> on|off, /setkey <provider> <api_key> [model] | off,
/place <검색어> (카카오맵 장소 검색 — KAKAO_REST_API_KEY 필요, modules/kakao_place.py),
/memo <텍스트> (카카오톡 나에게 보내기 — KAKAO_MEMO_ACCESS_TOKEN 필요, modules/kakao_memo.py),
/junior (주니어 오늘 신문 수동 실시간 발송 — 피드 즉시 수집, modules/junior_news.py),
/junior_answer [YYYY-MM-DD] (주니어 신문 비공개 정답표 — 관리자 TELEGRAM_CHAT_ID 전용, state.answer_keys),
/task <repo_alias> <지시문> | status (미니 코더 — 기본 비활성), /menu (또는 /m — 인라인 버튼 메뉴),
/flag [list | <key> on|off] (allowlist 안전 플래그 조회·변경 — modules/flag_store.py),
/update [check|apply] (git ff-only 자체 업데이트 — 기본 비활성, modules/self_update.py)
- 다른 chat_id 에서 온 업데이트는 조용히 무시한다 (핸들러 호출 없음 — callback_query 포함).
- 봇 토큰이 포함된 URL 은 로그에 남기지 않는다 (예외는 타입만).
- getUpdates offset 을 상태에 저장해 같은 업데이트를 다시 처리하지 않는다.
- getUpdates long-polling timeout 은 0~50초로 제한한다 (`poll_timeout_seconds`).
"""

from __future__ import annotations

import re
from typing import Any, Callable, Dict, List, Optional, Tuple

from security import SecretRedactor, UrllibTransport

VERSION = "2.1.1"
TELEGRAM_MAX_CHARS = 4096
MAX_POLL_TIMEOUT_SECONDS = 50

ALLOWED_BOT_COMMANDS = ("status", "digest", "ddalkak", "check", "pause", "resume",
                        "ask", "handoff", "toggle", "setkey", "place", "memo", "junior",
                        "junior_answer", "task", "update", "flag", "menu", "m")
ARG_BOT_COMMANDS = ("check", "pause", "ask", "handoff", "toggle", "setkey", "place", "memo",
                    "junior_answer", "task", "update", "flag")
MENU_COMMANDS = ("menu", "m")
# 버튼 메뉴로 토글할 수 있는 모듈 화이트리스트 (보안 설정·.env 등은 대상 아님).
MENU_TOGGLE_MODULES = ("web_qa", "ddalkak_watcher", "junior_news",
                       "gitbap_digest", "rate_watch", "mark_watch")
# callback_query 의 cmd:<name> 으로 실행을 허용하는 명령 화이트리스트.
ALLOWED_CALLBACK_COMMANDS = ("status", "pause", "resume", "ddalkak",
                             "task_status", "setkey_status")
MENU_ROWS = (
    (("📊 상태", "cmd:status"), ("⏸️ 정지", "cmd:pause"), ("▶️ 재개", "cmd:resume")),
    (("🎲 딸깍", "cmd:ddalkak"), ("🤖 코더상태", "cmd:task_status"), ("🔑 키상태", "cmd:setkey_status")),
    (("🌐 web_qa", "toggle:web_qa"), ("🎲 ddalkak", "toggle:ddalkak_watcher"),
     ("📰 신문", "toggle:junior_news")),
    (("🍚 깃밥", "toggle:gitbap_digest"), ("💱 환율", "toggle:rate_watch"),
     ("🔎 마크", "toggle:mark_watch")),
)
MENU_TEXT = "🎛️ 메뉴 — 버튼을 눌러 바로 실행하세요.\n(🟢 켜짐 · ⚪ 꺼짐/미설치)"


def build_menu_keyboard(module_states: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """인라인 버튼 메뉴(reply_markup). toggle:* 버튼 라벨 앞에 🟢/⚪ 상태를 붙인다."""
    states = module_states if isinstance(module_states, dict) else {}
    rows: List[List[Dict[str, str]]] = []
    for row in MENU_ROWS:
        buttons: List[Dict[str, str]] = []
        for label, data in row:
            if data.startswith("toggle:"):
                mark = "🟢" if states.get(data.split(":", 1)[1]) is True else "⚪"
                label = f"{mark} {label}"
            buttons.append({"text": label, "callback_data": data})
        rows.append(buttons)
    return {"inline_keyboard": rows}


def clamp_poll_timeout(value: Any, *, default: float = 0.0) -> int:
    """getUpdates long-polling timeout(초)을 0~50 범위 정수로 제한한다."""
    if isinstance(value, bool) or value is None:
        return int(default)
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return int(default)
    if seconds != seconds:  # NaN
        return int(default)
    seconds = max(0.0, min(seconds, float(MAX_POLL_TIMEOUT_SECONDS)))
    return int(seconds)



def telegram_len(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def truncate_text(text: str, limit: int = TELEGRAM_MAX_CHARS) -> str:
    text = str(text)
    if telegram_len(text) <= limit:
        return text
    suffix = "…"
    budget = max(1, limit - telegram_len(suffix))
    out = ""
    for ch in text:
        if telegram_len(out + ch) > budget:
            break
        out += ch
    return out.rstrip() + suffix


def parse_bot_command(text: Any) -> Tuple[str, str]:
    """'/check https://...' → ('check', 'https://...'). 명령이 아니면 ('', '')."""
    if not isinstance(text, str):
        return "", ""
    stripped = text.strip()
    if not stripped.startswith("/"):
        return "", ""
    first, _, rest = stripped.partition(" ")
    first = first.split("@", 1)[0].lstrip("/").lower()
    return first, rest.strip()


class TelegramCommandBot:
    def __init__(self, bot_token: str, chat_id: str, *,
                 api_base: str = "https://api.telegram.org",
                 timeout: float = 25, transport: Any = None,
                 log: Optional[Callable[[str], None]] = None,
                 menu_provider: Optional[Callable[[], Tuple[str, Dict[str, Any]]]] = None) -> None:
        self._bot_token = str(bot_token or "").strip()
        self._chat_id = str(chat_id or "").strip()
        self.api_base = str(api_base or "https://api.telegram.org").rstrip("/")
        self.timeout = float(timeout)
        self.transport = transport or UrllibTransport()
        self.log = log or (lambda msg: None)
        self.redactor = SecretRedactor([self._bot_token, self._chat_id])
        self.menu_provider = menu_provider
        self.unauthorized_ignored = 0

    @property
    def configured(self) -> bool:
        return bool(self._bot_token and self._chat_id)

    def _url(self, method: str) -> str:
        return f"{self.api_base}/bot{self._bot_token}/{method}"

    def _post(self, method: str, payload: Dict[str, Any], timeout: Optional[float] = None) -> Optional[Dict[str, Any]]:
        if not self.configured:
            self.log("[WARN] telegram bot is not configured")
            return None
        try:
            resp = self.transport.request(
                "POST", self._url(method), {"Content-Type": "application/json"},
                payload, self.timeout if timeout is None else timeout,
            )
        except Exception as exc:
            self.log(f"[WARN] telegram bot {method} failed: {type(exc).__name__}")
            return None
        if not (200 <= int(resp.status) < 300):
            self.log(f"[WARN] telegram bot {method} HTTP {resp.status}")
            return None
        try:
            data = resp.json()
        except ValueError:
            self.log(f"[WARN] telegram bot {method} invalid JSON")
            return None
        if not isinstance(data, dict) or not data.get("ok"):
            self.log(f"[WARN] telegram bot {method} returned ok!=true")
            return None
        return data

    def send_message(self, text: str, *, reply_markup: Optional[Dict[str, Any]] = None) -> bool:
        payload: Dict[str, Any] = {
            "chat_id": self._chat_id,
            "text": truncate_text(text),
            "disable_web_page_preview": True,
        }
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        data = self._post("sendMessage", payload)
        return data is not None

    def menu_payload(self) -> Tuple[str, Dict[str, Any]]:
        """메뉴 본문과 현재 모듈 ON/OFF 상태를 반영한 인라인 키보드."""
        if callable(self.menu_provider):
            try:
                text, markup = self.menu_provider()
                if isinstance(text, str) and isinstance(markup, dict):
                    return text, markup
            except Exception as exc:
                self.log(f"[WARN] telegram menu build failed: {type(exc).__name__}")
        return MENU_TEXT, build_menu_keyboard({})

    def send_menu(self) -> bool:
        text, markup = self.menu_payload()
        return self.send_message(text, reply_markup=markup)

    def answer_callback_query(self, callback_query_id: Any, text: str = "") -> bool:
        """로딩 스피너 즉시 해제 — 실패해도 예외를 밖으로 내지 않는다."""
        if not isinstance(callback_query_id, str) or not callback_query_id:
            return False
        payload: Dict[str, Any] = {"callback_query_id": callback_query_id}
        if text:
            payload["text"] = truncate_text(str(text), 200)
        data = self._post("answerCallbackQuery", payload, timeout=min(self.timeout, 10))
        return data is not None

    def delete_message(self, message_id: Any) -> bool:
        """원본 메시지 삭제 (best-effort). 봇 토큰·키를 로그에 남기지 않는다."""
        if not self.configured or isinstance(message_id, bool):
            return False
        try:
            mid = int(message_id)
        except (TypeError, ValueError):
            return False
        data = self._post("deleteMessage", {"chat_id": self._chat_id, "message_id": mid},
                          timeout=min(self.timeout, 10))
        if data is None:
            # 메시지 원문은 절대 로그로 남기지 않는다.
            self.log("setkey: source message deletion failed")
            return False
        return True

    def is_authorized_chat(self, chat_id: Any) -> bool:
        """허용된 TELEGRAM_CHAT_ID 인지 (핸들러 내부 재검증용)."""
        return bool(self._chat_id) and str(chat_id or "").strip() == self._chat_id

    def _authorized(self, update: Any) -> Optional[Dict[str, Any]]:
        if not isinstance(update, dict):
            return None
        message = update.get("message")
        if not isinstance(message, dict):
            return None
        chat = message.get("chat")
        if not isinstance(chat, dict):
            return None
        chat_id = str(chat.get("id") or "").strip()
        if not self._chat_id or chat_id != self._chat_id:
            return None
        return message

    def _authorized_callback(self, update: Any) -> Optional[Dict[str, Any]]:
        """callback_query 도 message.chat.id 가 허용된 TELEGRAM_CHAT_ID 일 때만 통과."""
        if not isinstance(update, dict):
            return None
        callback = update.get("callback_query")
        if not isinstance(callback, dict):
            return None
        message = callback.get("message")
        chat = message.get("chat") if isinstance(message, dict) else None
        if not isinstance(chat, dict):
            return None
        chat_id = str(chat.get("id") or "").strip()
        if not self._chat_id or chat_id != self._chat_id:
            return None
        return callback

    def _help_text(self) -> str:
        return (
            "허용 명령: /status · /digest · /ddalkak · /check <url> · /pause · /resume · "
            "/ask <질문> · /handoff <메시지> · /toggle <module> on|off · "
            "/setkey <provider> <api_key> [model] | status | off · /place <검색어> · /memo <텍스트> · "
            "/junior · /junior_answer [YYYY-MM-DD] · /task <repo_alias> <지시문> | status · "
            "/flag [list | <key> on|off] · "
            "/update [check|apply] · /menu (버튼 메뉴)"
        )

    def dispatch(self, message: Dict[str, Any], dispatchers: Dict[str, Callable[..., str]]) -> Tuple[bool, str]:
        """권한이 확인된 메시지 하나를 처리하고 (handled, reply) 를 돌려준다."""
        text = message.get("text")
        command, arg = parse_bot_command(text)
        if not command:
            return False, ""
        if command not in ALLOWED_BOT_COMMANDS:
            return True, self._help_text()
        if command in MENU_COMMANDS:
            return True, MENU_TEXT
        handler = dispatchers.get(command)
        if handler is None:
            return True, "해당 명령을 처리할 수 없어요."
        try:
            if command == "setkey":
                # /setkey 는 원본 메시지 삭제를 위해 message 전체(message_id 포함)를 받는다.
                reply = handler(arg, message)
            elif command in ("update", "flag", "junior_answer"):
                # /update · /flag · /junior_answer 는 핸들러 안에서도 chat.id 와 TELEGRAM_CHAT_ID 를 다시 대조한다.
                reply = handler(arg, message)
            elif command in ARG_BOT_COMMANDS:
                reply = handler(arg)
            else:
                reply = handler()
        except Exception as exc:
            reply = f"명령 처리 실패: {type(exc).__name__}"
        return True, self.redactor.redact(str(reply or ""))[:TELEGRAM_MAX_CHARS]

    def poll_once(self, state: Dict[str, Any], dispatchers: Dict[str, Callable[..., str]], *,
                  timeout: float = 0, limit: int = 20) -> int:
        """getUpdates 를 한 번 호출해 처리한 메시지 수를 돌려준다. state 를 제자리 갱신."""
        if not self.configured:
            return 0
        offset = state.get("telegram_update_offset")
        poll_timeout = clamp_poll_timeout(timeout)
        payload: Dict[str, Any] = {
            "timeout": poll_timeout, "limit": int(limit),
            "allowed_updates": ["message", "callback_query"],
        }
        if isinstance(offset, int):
            payload["offset"] = offset
        data = self._post("getUpdates", payload,
                          timeout=max(self.timeout, float(poll_timeout) + 5.0))
        if not data:
            return 0
        updates = data.get("result")
        if not isinstance(updates, list):
            return 0
        handled = 0
        for update in updates:
            if not isinstance(update, dict):
                continue
            update_id = update.get("update_id")
            if isinstance(update_id, int):
                state["telegram_update_offset"] = update_id + 1
            message = self._authorized(update)
            if message is not None:
                if parse_bot_command(message.get("text"))[0] in MENU_COMMANDS:
                    self.send_menu()
                    handled += 1
                    continue
                did_handle, reply = self.dispatch(message, dispatchers)
                if did_handle and reply:
                    self.send_message(reply)
                    handled += 1
                continue
            callback = self._authorized_callback(update)
            if callback is not None:
                handled += self._handle_callback(callback, dispatchers)
                continue
            self.unauthorized_ignored += 1
            self.log("[WARN] unauthorized telegram update ignored")
        return handled

    def _handle_callback(self, callback: Dict[str, Any],
                         dispatchers: Dict[str, Callable[..., str]]) -> int:
        """권한이 확인된 callback_query 하나를 처리 — answerCallbackQuery 필수 + 결과 답장."""
        # 즉시 로딩 스피너 해제 — handler() 지연 시 사용자가 두 번 누르는 중복 실행 방지
        self.answer_callback_query(callback.get("id"), "처리 중…")
        raw_data = callback.get("data")
        data = raw_data if isinstance(raw_data, str) else ""
        reply = ""
        if data.startswith("cmd:"):
            name = data[4:]
            handler = dispatchers.get(name) if name in ALLOWED_CALLBACK_COMMANDS else None
            if name not in ALLOWED_CALLBACK_COMMANDS:
                reply = "⛔ 허용되지 않은 메뉴 동작이에요."
            elif handler is None:
                reply = "해당 명령을 처리할 수 없어요."
            else:
                try:
                    reply = str(handler() or "")
                except Exception as exc:
                    reply = f"명령 처리 실패: {type(exc).__name__}"
        elif data.startswith("toggle:"):
            module = data.split(":", 1)[1]
            handler = dispatchers.get("toggle") if module in MENU_TOGGLE_MODULES else None
            if module not in MENU_TOGGLE_MODULES:
                reply = "⛔ 허용되지 않은 모듈이에요."
            elif handler is None:
                reply = "토글을 처리할 수 없어요."
            else:
                try:
                    reply = str(handler(f"{module} toggle") or "")
                except Exception as exc:
                    reply = f"명령 처리 실패: {type(exc).__name__}"
        else:
            reply = "알 수 없는 메뉴 동작이에요."
        reply = self.redactor.redact(reply)
        if reply:
            self.send_message(reply)
        return 1

    def notify_text(self, text: str, state: Optional[Dict[str, Any]] = None) -> bool:
        return self.send_message(text)

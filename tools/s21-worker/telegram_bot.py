#!/usr/bin/env python3
"""telegram_bot.py — 선택적 텔레그램 2-way 명령 핸들러 (long polling).

`TELEGRAM_CHAT_ID` 로 설정된 단 하나의 채팅에서 온 명령만 처리한다.
허용 명령: /status, /digest, /ddalkak, /check <url>, /pause, /resume, /ask <질문>, /handoff <메시지>,
/toggle <module> on|off, /setkey <provider> <api_key> [model] | off,
/setrelay <https://...workers.dev> (지표 위젯 RELAY_URL 저장 — https·허용 호스트만),
/place <검색어> (카카오맵 장소 검색 — KAKAO_REST_API_KEY 필요, modules/kakao_place.py),
/memo <텍스트> (카카오톡 나에게 보내기 — KAKAO_MEMO_ACCESS_TOKEN 필요, modules/kakao_memo.py),
/junior (주니어 오늘 신문 수동 실시간 발송 — 피드 즉시 수집, modules/junior_news.py),
/junior_answer [YYYY-MM-DD] (주니어 신문 비공개 정답표 — 관리자 TELEGRAM_CHAT_ID 전용, state.answer_keys),
/task <repo_alias> <지시문> | status (미니 코더 — 기본 비활성), /menu (또는 /m — 인라인 버튼 메뉴),
/flag [list | <key> on|off | mini_coder.max_tasks_per_day 5|20]
  (allowlist 안전 플래그 조회·변경 + 1탭 토글 인라인 버튼(13종 · 한도 5↔20) — modules/flag_store.py),
/update [check|apply] (git ff-only 자체 업데이트 — 기본 비활성, modules/self_update.py)
- `.txt` 문서 첨부 (허용된 TELEGRAM_CHAT_ID 전용, 32KB 이하): 파일 안의 명령을 읽어
  일반 텍스트 명령과 같은 ALLOWED_BOT_COMMANDS 파서/디스패처로 넘긴다.
- 다른 chat_id 에서 온 업데이트는 조용히 무시한다 (핸들러 호출 없음 — callback_query 포함).
- 봇 토큰이 포함된 URL 은 로그에 남기지 않는다 (예외는 타입만).
- getUpdates offset 을 상태에 저장해 같은 업데이트를 다시 처리하지 않는다.
- getUpdates long-polling timeout 은 0~50초로 제한한다 (`poll_timeout_seconds`).
"""

from __future__ import annotations

import re
from typing import Any, Callable, Dict, List, Optional, Tuple

from modules import flag_store
from security import SecretRedactor, UrllibTransport

VERSION = "2.1.2"
TELEGRAM_MAX_CHARS = 4096
MAX_POLL_TIMEOUT_SECONDS = 50
# .txt 문서 첨부 명령 제한 — 다운로드 전 file_size 검사 + 다운로드 본문 바이트 상한
MAX_TXT_FILE_BYTES = 32 * 1024
MAX_TXT_COMMAND_CHARS = 4000
MAX_DOCUMENT_FILE_ID_CHARS = 256
MAX_DOCUMENT_FILE_PATH_CHARS = 512
DOCUMENT_FILE_PATH_RE = re.compile(r"^[A-Za-z0-9._/-]{1,512}\Z")
TXT_ONLY_REPLY = "⚠️ .txt 텍스트 파일만 읽을 수 있어요."
TXT_TOO_LARGE_REPLY = "⚠️ 파일이 너무 커요. 32KB 이하의 .txt 파일만 읽을 수 있어요."
TXT_UNREADABLE_REPLY = "⚠️ 파일을 읽을 수 없어요. UTF-8 텍스트(.txt)만 지원해요."
TXT_FETCH_FAILED_REPLY = "⚠️ 파일을 내려받지 못했어요. 잠시 후 다시 시도해 주세요."
TXT_COMMAND_REQUIRED_REPLY = "📄 .txt 파일은 허용된 명령(예: /task remote ...)으로 시작해야 해요. 실행하지 않았어요."
TXT_COMMAND_TOO_LONG_REPLY = "⚠️ 명령 내용이 너무 길어요. 4000자 이하로 줄여 주세요."

ALLOWED_BOT_COMMANDS = ("status", "digest", "ddalkak", "check", "pause", "resume",
                        "ask", "handoff", "toggle", "setkey", "setrelay", "place", "memo", "junior",
                        "junior_answer", "task", "update", "flag", "menu", "m")
ARG_BOT_COMMANDS = ("check", "pause", "ask", "handoff", "toggle", "setkey", "setrelay", "place", "memo",
                    "junior_answer", "task", "update", "flag")
MENU_COMMANDS = ("menu", "m")
# 버튼 메뉴로 토글할 수 있는 모듈 화이트리스트 (보안 설정·.env 등은 대상 아님).
MENU_TOGGLE_MODULES = ("web_qa", "ddalkak_watcher", "junior_news",
                       "gitbap_digest", "rate_watch", "mark_watch")
# callback_query 의 cmd:<name> 으로 실행을 허용하는 명령 화이트리스트.
ALLOWED_CALLBACK_COMMANDS = ("status", "pause", "resume", "ddalkak",
                             "flag", "task_status", "setkey_status")
MENU_ROWS = (
    (("📊 상태", "cmd:status"), ("⏸️ 정지", "cmd:pause"), ("▶️ 재개", "cmd:resume")),
    (("🎲 딸깍", "cmd:ddalkak"), ("🤖 코더상태", "cmd:task_status"), ("🔑 키상태", "cmd:setkey_status")),
    (("🌐 web_qa", "toggle:web_qa"), ("🎲 ddalkak", "toggle:ddalkak_watcher"),
     ("📰 신문", "toggle:junior_news")),
    (("🍚 깃밥", "toggle:gitbap_digest"), ("💱 환율", "toggle:rate_watch"),
     ("🔎 마크", "toggle:mark_watch")),
    (("🚩 플래그", "cmd:flag"),),
)
MENU_TEXT = "🎛️ 메뉴 — 버튼을 눌러 바로 실행하세요.\n(🟢 켜짐 · ⚪ 꺼짐/미설치)"
# /flag 1탭 토글 버튼 — callback_data `flag:<FLAG_KEYS 인덱스>:<on|off>` · `flag:lim:<5|20>` (64B 이하 · allowlist 검증).
FLAG_CALLBACK_STATES = ("on", "off")
FLAG_LIMIT_LABEL = "코더 일일한도"
FLAG_BUTTON_LABELS = {
    "junior_news.html_enabled": "주니어 신문 HTML",
    "junior_news.dry_run": "주니어 신문 dry-run",
    "giveaway_watch.enabled": "경품 감시",
    "mini_coder.self_improve.enabled": "자기 개선",
    "issue_queue.enabled": "Issue 큐",
    "mini_coder.allow_ai_office": "ai-office",
    "mini_coder.allow_status_widget": "status-widget",
    "status_metrics.enabled": "상태 위젯",
    "widget_update.enabled": "원격 업데이트",
    "geo_audit.enabled": "GEO 감사",
    "release_watch.enabled": "릴리스 감시",
    "ssl_cert_watch.enabled": "SSL 인증서 감시",
    "security_scan.enabled": "보안 스캔",
}
FLAG_TEXT = "🚩 안전 플래그 — 버튼을 눌러 바로 켜고 끌 수 있어요."
MAX_CALLBACK_DATA_BYTES = 64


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


def build_limit_button(current: Any) -> Dict[str, str]:
    """일일 한도 5↔20 1탭 토글 버튼 — 현재값에 맞는 반대 허용 값으로 전환한다."""
    low, high = min(flag_store.LIMIT_VALUES), max(flag_store.LIMIT_VALUES)
    if isinstance(current, int) and not isinstance(current, bool):
        shown = f"{current}회"
    else:
        current = flag_store.DEFAULT_LIMIT_VALUE
        shown = f"기본 {current}회"
    target = low if current == high else high
    return {"text": f"🔢 {FLAG_LIMIT_LABEL} {shown} → {target}회",
            "callback_data": f"flag:lim:{target}"}


def build_flag_keyboard(flag_values: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """FLAG_KEYS 13종 1탭 토글 인라인 키보드 — 현재 상태에 맞는 반대 상태로 전환하는 버튼 1개씩.

    flag_values 에 `mini_coder.max_tasks_per_day` 키가 있으면 한도 5↔20 버튼을 마지막 줄에 덧붙인다.
    """
    values = flag_values if isinstance(flag_values, dict) else {}
    rows: List[List[Dict[str, str]]] = []
    for index, key in enumerate(flag_store.FLAG_KEYS):
        value = values.get(key)
        label = FLAG_BUTTON_LABELS.get(key, key)
        if value is True:
            text = f"🟢 {label} ON"
            target = "off"
        elif value is False:
            text = f"⚪ {label} OFF"
            target = "on"
        else:
            text = f"⚪ {label} 미설정"
            target = "on"
        rows.append([{"text": text, "callback_data": f"flag:{index}:{target}"}])
    if flag_store.LIMIT_FLAG_KEY in values:
        rows.append([build_limit_button(values.get(flag_store.LIMIT_FLAG_KEY))])
    return {"inline_keyboard": rows}


def parse_flag_callback(data: Any) -> Optional[Tuple[str, str]]:
    """callback_data `flag:<idx>:<on|off>` · `flag:lim:<5|20>` 를 allowlist 키·상태로 해석한다."""
    if not isinstance(data, str) or not data.startswith("flag:"):
        return None
    if len(data.encode("utf-8")) > MAX_CALLBACK_DATA_BYTES:
        return None
    parts = data.split(":")
    if len(parts) != 3:
        return None
    _prefix, index_text, state = parts
    if index_text == "lim":
        if state not in flag_store.LIMIT_TEXT_VALUES:
            return None
        return flag_store.LIMIT_FLAG_KEY, state
    ids = tuple(str(i) for i in range(len(flag_store.FLAG_KEYS)))
    if index_text not in ids or state not in FLAG_CALLBACK_STATES:
        return None
    return flag_store.FLAG_KEYS[int(index_text)], state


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


def is_txt_document(document: Any) -> bool:
    """.txt 파일명(대소문자 무시) 또는 text/plain MIME 문서만 허용한다."""
    if not isinstance(document, dict):
        return False
    file_name = document.get("file_name")
    if isinstance(file_name, str) and file_name.strip().lower().endswith(".txt"):
        return True
    mime_type = document.get("mime_type")
    return isinstance(mime_type, str) and mime_type.split(";", 1)[0].strip().lower() == "text/plain"


def validate_file_path(value: Any) -> bool:
    """getFile 응답의 file_path 가 안전한 상대 경로인지 검증한다."""
    if not isinstance(value, str) or not value or len(value) > MAX_DOCUMENT_FILE_PATH_CHARS:
        return False
    if not DOCUMENT_FILE_PATH_RE.match(value):
        return False
    if value.startswith("/") or "\\" in value:
        return False
    if any(seg in ("", ".", "..") for seg in value.split("/")):
        return False
    return True


def combine_txt_command(caption: Any, body: Any) -> str:
    """캡션과 .txt 본문을 하나의 명령 문자열로 합친다. 명령으로 시작하지 않으면 ''."""
    body_text = body.strip() if isinstance(body, str) else ""
    caption_text = caption.strip() if isinstance(caption, str) else ""
    if body_text.startswith("/"):
        return body_text
    if caption_text.startswith("/"):
        return f"{caption_text} {body_text}"
    return ""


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
                 menu_provider: Optional[Callable[[], Tuple[str, Dict[str, Any]]]] = None,
                 flag_provider: Optional[Callable[[], Tuple[str, Dict[str, Any]]]] = None) -> None:
        self._bot_token = str(bot_token or "").strip()
        self._chat_id = str(chat_id or "").strip()
        self.api_base = str(api_base or "https://api.telegram.org").rstrip("/")
        self.timeout = float(timeout)
        self.transport = transport or UrllibTransport()
        self.log = log or (lambda msg: None)
        self.redactor = SecretRedactor([self._bot_token, self._chat_id])
        self.menu_provider = menu_provider
        self.flag_provider = flag_provider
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

    def flag_payload(self) -> Tuple[str, Dict[str, Any]]:
        """플래그 목록 본문과 현재 상태를 반영한 1탭 토글 인라인 키보드."""
        if callable(self.flag_provider):
            try:
                text, markup = self.flag_provider()
                if isinstance(text, str) and isinstance(markup, dict):
                    return text, markup
            except Exception as exc:
                self.log(f"[WARN] telegram flag build failed: {type(exc).__name__}")
        return FLAG_TEXT, build_flag_keyboard({})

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
            "/setkey <provider> <api_key> [model] | status | off · /setrelay <url> · /place <검색어> · /memo <텍스트> · "
            "/junior · /junior_answer [YYYY-MM-DD] · /task <repo_alias> <지시문> | status · "
            "/flag [list | <key> on|off] · "
            "/update [check|apply] · /menu (버튼 메뉴)\n"
            "📎 .txt 파일을 첨부하면 파일 안의 허용 명령을 실행해요 (32KB 이하)."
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
            if command in ("setkey", "setrelay"):
                # /setkey · /setrelay 는 채팅 재검증(과 /setkey 의 원본 메시지 삭제)을 위해 message 전체를 받는다.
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

    def _fetch_txt_body(self, document: Dict[str, Any]) -> Tuple[Optional[str], str]:
        """.txt 문서를 getFile → 다운로드 → UTF-8 디코딩한다. (본문, 오류 안내문) — 토큰 비노출."""
        file_id = document.get("file_id")
        if (not isinstance(file_id, str) or not file_id.strip()
                or len(file_id) > MAX_DOCUMENT_FILE_ID_CHARS
                or any(ord(ch) <= 0x20 or ord(ch) == 0x7F for ch in file_id)):
            return None, TXT_FETCH_FAILED_REPLY
        data = self._post("getFile", {"file_id": file_id})
        result = data.get("result") if isinstance(data, dict) else None
        if not isinstance(result, dict):
            return None, TXT_FETCH_FAILED_REPLY
        reported_size = result.get("file_size")
        if isinstance(reported_size, int) and not isinstance(reported_size, bool) and reported_size > MAX_TXT_FILE_BYTES:
            return None, TXT_TOO_LARGE_REPLY
        file_path = result.get("file_path")
        if not validate_file_path(file_path):
            self.log("[WARN] telegram document file_path rejected")
            return None, TXT_FETCH_FAILED_REPLY
        url = f"{self.api_base}/file/bot{self._bot_token}/{file_path}"
        try:
            resp = self.transport.request("GET", url, {"Accept": "text/plain, */*"}, None,
                                          min(self.timeout, 20.0))
        except Exception as exc:
            # 예외 문자열에 URL(토큰 포함)이 들어갈 수 있어 타입만 남긴다.
            self.log(f"[WARN] telegram document download failed: {type(exc).__name__}")
            return None, TXT_FETCH_FAILED_REPLY
        status = int(getattr(resp, "status", 0) or 0)
        if not (200 <= status < 300):
            self.log(f"[WARN] telegram document download HTTP {status}")
            return None, TXT_FETCH_FAILED_REPLY
        headers = getattr(resp, "headers", None)
        content_length = headers.get("content-length") if isinstance(headers, dict) else None
        if content_length is not None:
            try:
                if int(str(content_length).strip()) > MAX_TXT_FILE_BYTES:
                    return None, TXT_TOO_LARGE_REPLY
            except (TypeError, ValueError):
                pass
        body = getattr(resp, "body", b"") or b""
        if not isinstance(body, (bytes, bytearray)):
            return None, TXT_UNREADABLE_REPLY
        if len(body) > MAX_TXT_FILE_BYTES:
            return None, TXT_TOO_LARGE_REPLY
        if b"\x00" in body:
            return None, TXT_UNREADABLE_REPLY
        try:
            text = bytes(body).decode("utf-8-sig")
        except UnicodeDecodeError:
            return None, TXT_UNREADABLE_REPLY
        if "\x00" in text:
            return None, TXT_UNREADABLE_REPLY
        return text, ""

    def _handle_document(self, message: Dict[str, Any],
                         dispatchers: Dict[str, Callable[..., str]]) -> Tuple[bool, str]:
        """권한이 확인된 .txt 문서를 일반 명령과 같은 파서/디스패처로 처리한다."""
        document = message.get("document")
        if not is_txt_document(document):
            return True, self.redactor.redact(TXT_ONLY_REPLY)
        file_size = document.get("file_size")
        if (isinstance(file_size, int) and not isinstance(file_size, bool)
                and file_size > MAX_TXT_FILE_BYTES):
            return True, self.redactor.redact(TXT_TOO_LARGE_REPLY)
        body, error_reply = self._fetch_txt_body(document)
        if body is None:
            return True, self.redactor.redact(error_reply)
        command_text = combine_txt_command(message.get("caption"), body)
        if not command_text:
            return True, self.redactor.redact(TXT_COMMAND_REQUIRED_REPLY)
        if len(command_text) > MAX_TXT_COMMAND_CHARS:
            return True, self.redactor.redact(TXT_COMMAND_TOO_LONG_REPLY)
        if parse_bot_command(command_text)[0] in MENU_COMMANDS:
            self.send_menu()
            return True, ""
        dispatch_message = dict(message)
        dispatch_message["text"] = command_text
        if parse_bot_command(command_text)[0] == "flag":
            did_handle, reply = self.dispatch(dispatch_message, dispatchers)
            if did_handle and reply:
                self.send_message(reply, reply_markup=self.flag_payload()[1])
                return True, ""
            return did_handle, reply
        return self.dispatch(dispatch_message, dispatchers)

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
                if not isinstance(message.get("text"), str) and "document" in message:
                    did_handle, reply = self._handle_document(message, dispatchers)
                    if did_handle:
                        if reply:
                            self.send_message(reply)
                        handled += 1
                    continue
                command_name = parse_bot_command(message.get("text"))[0]
                if command_name in MENU_COMMANDS:
                    self.send_menu()
                    handled += 1
                    continue
                did_handle, reply = self.dispatch(message, dispatchers)
                if did_handle and reply:
                    markup = self.flag_payload()[1] if command_name == "flag" else None
                    self.send_message(reply, reply_markup=markup)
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
            elif name == "flag":
                text, markup = self.flag_payload()
                reply = self.redactor.redact(text)
                if reply:
                    self.send_message(reply, reply_markup=markup)
                return 1
            elif handler is None:
                reply = "해당 명령을 처리할 수 없어요."
            else:
                try:
                    reply = str(handler() or "")
                except Exception as exc:
                    reply = f"명령 처리 실패: {type(exc).__name__}"
        elif data.startswith("flag:"):
            parsed = parse_flag_callback(data)
            handler = dispatchers.get("flag")
            if parsed is None:
                reply = "⛔ 허용되지 않은 플래그 동작이에요."
            elif handler is None:
                reply = "플래그를 처리할 수 없어요."
            else:
                key, state = parsed
                try:
                    # callback.message 를 그대로 넘겨 handle_flag 가 chat_id 를 다시 대조한다.
                    reply = str(handler(f"{key} {state}", callback.get("message")) or "")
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
            markup = None
            if data.startswith("flag:") and parse_flag_callback(data) is not None:
                # 토글 직후 현재 상태를 다시 읽어 버튼 라벨·전환 대상을 갱신한다.
                markup = self.flag_payload()[1]
            self.send_message(reply, reply_markup=markup)
        return 1

    def notify_text(self, text: str, state: Optional[Dict[str, Any]] = None) -> bool:
        return self.send_message(text)

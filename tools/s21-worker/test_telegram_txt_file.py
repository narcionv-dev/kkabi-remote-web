"""telegram_bot.py `.txt` 문서 첨부 명령 테스트.

허용된 TELEGRAM_CHAT_ID 의 .txt 문서만 getFile·다운로드 후 일반 명령과 같은
ALLOWED_BOT_COMMANDS 파서/디스패처로 라우팅되는지, 크기·경로·인코딩 보안 경계,
그리고 오류 응답·로그에 봇 토큰이 절대 새지 않는지 검증한다.
"""

from __future__ import annotations

import codecs
import unittest
from urllib import parse as urlparse

import fakes
from security import HttpResponse
from telegram_bot import (
    MAX_TXT_COMMAND_CHARS, MAX_TXT_FILE_BYTES, TelegramCommandBot,
    TXT_COMMAND_REQUIRED_REPLY, TXT_COMMAND_TOO_LONG_REPLY, TXT_FETCH_FAILED_REPLY,
    TXT_ONLY_REPLY, TXT_TOO_LARGE_REPLY, TXT_UNREADABLE_REPLY,
    combine_txt_command, is_txt_document, validate_file_path,
)

TOKEN = "123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi"
CHAT_ID = "777001"
FILE_PATH = "documents/file_1.txt"
FILE_URL_MARK = "/file/bot"


def chat_number(chat_id):
    return int(chat_id) if str(chat_id).isdigit() else chat_id


def update_text(update_id: int, text: str, chat_id=CHAT_ID):
    return {"update_id": update_id,
            "message": {"message_id": update_id, "chat": {"id": chat_number(chat_id)},
                        "text": text}}


def update_document(update_id: int, *, caption=None, file_name="command.txt",
                    mime_type="text/plain", file_size=None, file_id="FILE_ID_1",
                    chat_id=CHAT_ID):
    document = {"file_id": file_id, "file_unique_id": "U1"}
    if file_name is not None:
        document["file_name"] = file_name
    if mime_type is not None:
        document["mime_type"] = mime_type
    if file_size is not None:
        document["file_size"] = file_size
    message = {"message_id": update_id, "chat": {"id": chat_number(chat_id)},
               "document": document}
    if caption is not None:
        message["caption"] = caption
    return {"update_id": update_id, "message": message}


_UNSET = object()


class TxtWorld:
    """getUpdates → getFile → /file/bot... 다운로드 → sendMessage 를 흉내내는 가짜 텔레그램."""

    def __init__(self, updates, *, file_path=FILE_PATH, file_body=b"",
                 reported_file_size=_UNSET, get_file_ok=True, get_file_status=200,
                 get_file_description="getFile failed", get_file_result=_UNSET,
                 download_status=200, download_headers=None, download_error=None):
        self.batches = [list(updates)]
        self.file_path = file_path
        self.file_body = file_body
        self.reported_file_size = reported_file_size
        self.get_file_ok = get_file_ok
        self.get_file_status = get_file_status
        self.get_file_description = get_file_description
        self.get_file_result = get_file_result
        self.download_status = download_status
        self.download_headers = download_headers
        self.download_error = download_error
        self.requests = []

    def handler(self, method, url, headers, body, timeout):
        path = urlparse.urlsplit(url).path
        self.requests.append({"method": method, "url": url, "path": path, "body": body,
                              "headers": dict(headers or {}), "timeout": timeout})
        if path.endswith("/getUpdates"):
            batch = self.batches.pop(0) if self.batches else []
            return fakes.json_response({"ok": True, "result": batch})
        if path.endswith("/getFile"):
            if not self.get_file_ok:
                return fakes.json_response({"ok": False,
                                            "description": self.get_file_description},
                                           status=self.get_file_status)
            if self.get_file_result is not _UNSET:
                result = self.get_file_result
            else:
                result = {"file_id": "FILE_ID_1", "file_unique_id": "U1",
                          "file_path": self.file_path}
                if self.reported_file_size is not _UNSET:
                    result["file_size"] = self.reported_file_size
                else:
                    result["file_size"] = len(self.file_body)
            return fakes.json_response({"ok": True, "result": result})
        if FILE_URL_MARK in path:
            if self.download_error is not None:
                raise self.download_error
            hdrs = dict(self.download_headers or {})
            return HttpResponse(self.download_status, hdrs, self.file_body)
        if path.endswith("/sendMessage"):
            return fakes.json_response({"ok": True, "result": {"message_id": 1}})
        return fakes.json_response({"ok": False}, status=404)

    def paths(self):
        return [r["path"] for r in self.requests]

    def called(self, suffix):
        return any(p.endswith(suffix) or suffix in p for p in self.paths())

    def called_get_file(self):
        return self.called("/getFile")

    def called_download(self):
        return self.called(FILE_URL_MARK)

    def sends(self):
        return [r["body"] for r in self.requests if r["path"].endswith("/sendMessage")]

    def send_texts(self):
        return [b["text"] for b in self.sends()]


class TelegramTxtFileTests(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.logs = []

        def dispatcher(name):
            def fn(*args):
                self.calls.append((name, args))
                return f"{name} reply"
            return fn

        self.dispatchers = {name: dispatcher(name) for name in (
            "status", "digest", "ddalkak", "check", "pause", "resume", "ask",
            "handoff", "toggle", "setkey", "place", "memo", "junior",
            "junior_answer", "task", "update", "flag")}

    def build(self, updates, **world_kwargs):
        self.world = TxtWorld(updates, **world_kwargs)
        self.transport = fakes.FakeTransport(self.world.handler)
        self.bot = TelegramCommandBot(TOKEN, CHAT_ID, transport=self.transport,
                                      log=self.logs.append)
        return self.bot

    def assert_no_token_leak(self):
        blob = "\n".join(self.logs) + "\n" + "\n".join(self.world.send_texts())
        self.assertNotIn(TOKEN, blob)

    # ------------------------------------------------------------ 정상 흐름

    def test_valid_txt_with_slash_command_dispatches_like_typed_message(self):
        typed_bot = self.build([update_text(1, "/task remote fix the typo")])
        typed_handled = typed_bot.poll_once({}, self.dispatchers)
        typed_calls = list(self.calls)
        typed_reply = self.world.send_texts()
        self.assertEqual(typed_handled, 1)

        self.calls.clear()
        self.logs.clear()
        doc_bot = self.build([update_document(2)],
                             file_body=b"/task remote fix the typo\n")
        handled = doc_bot.poll_once({}, self.dispatchers)

        self.assertEqual(handled, 1)
        self.assertEqual(self.calls, typed_calls)
        self.assertEqual(self.calls, [("task", ("remote fix the typo",))])
        self.assertEqual(self.world.send_texts(), typed_reply)
        self.assertTrue(self.world.called_get_file())
        self.assertTrue(self.world.called_download())
        # getFile 에는 file_id 만 넘긴다
        get_file = [r for r in self.world.requests if r["path"].endswith("/getFile")][0]
        self.assertEqual(get_file["body"], {"file_id": "FILE_ID_1"})
        # 다운로드 경로는 api.telegram.org/file/bot<token>/<file_path>
        download = [r for r in self.world.requests if FILE_URL_MARK in r["path"]][0]
        self.assertEqual(download["method"], "GET")
        self.assertEqual(download["path"], f"/file/bot{TOKEN}/{FILE_PATH}")

    def test_caption_command_plus_plain_body_combines_and_dispatches(self):
        bot = self.build([update_document(10, caption=" /task ")],
                         file_body=b"remote add unit test\n")
        handled = bot.poll_once({}, self.dispatchers)
        self.assertEqual(handled, 1)
        self.assertEqual(self.calls, [("task", ("remote add unit test",))])
        self.assertEqual(self.world.send_texts(), ["task reply"])

    def test_body_command_wins_over_caption_command(self):
        bot = self.build([update_document(11, caption="/status")],
                         file_body=b"/task remote do x")
        bot.poll_once({}, self.dispatchers)
        self.assertEqual(self.calls, [("task", ("remote do x",))])

    def test_utf8_bom_stripped_cleanly(self):
        body = codecs.BOM_UTF8 + b"/task remote fix bom"
        bot = self.build([update_document(12)], file_body=body)
        bot.poll_once({}, self.dispatchers)
        self.assertEqual(self.calls, [("task", ("remote fix bom",))])
        self.assertNotIn("\ufeff", self.calls[0][1][0])

    def test_text_plain_mime_or_txt_extension_accepted(self):
        # 대문자 .TXT 확장자 + 일반 MIME
        bot = self.build([update_document(13, file_name="CMD.TXT",
                                          mime_type="application/octet-stream")],
                         file_body=b"/status")
        self.assertEqual(bot.poll_once({}, self.dispatchers), 1)
        self.assertEqual(self.calls, [("status", ())])

        # text/plain MIME + .txt 가 아닌 파일명 (charset 파라미터 허용)
        self.calls.clear()
        bot = self.build([update_document(14, file_name="memo.log",
                                          mime_type="text/plain; charset=utf-8")],
                         file_body=b"/digest")
        self.assertEqual(bot.poll_once({}, self.dispatchers), 1)
        self.assertEqual(self.calls, [("digest", ())])

    def test_menu_in_txt_sends_inline_menu_keyboard(self):
        bot = self.build([update_document(15)], file_body=b"/menu")
        handled = bot.poll_once({}, self.dispatchers)
        self.assertEqual(handled, 1)
        sends = self.world.sends()
        self.assertEqual(len(sends), 1)
        self.assertIn("inline_keyboard", sends[0]["reply_markup"])

    # ------------------------------------------------------------ 권한 경계

    def test_non_admin_document_ignored_without_getfile_or_download(self):
        bot = self.build([update_document(20, chat_id="999999"),
                          update_document(21, chat_id="-100200")],
                         file_body=b"/status")
        state = {}
        handled = bot.poll_once(state, self.dispatchers)
        self.assertEqual(handled, 0)
        self.assertEqual(self.calls, [])
        self.assertFalse(self.world.called_get_file())
        self.assertFalse(self.world.called_download())
        self.assertEqual(self.world.sends(), [])
        self.assertEqual(bot.unauthorized_ignored, 2)
        self.assertEqual(state["telegram_update_offset"], 22)

    def test_mixed_unauthorized_and_authorized_documents(self):
        bot = self.build([update_document(30, chat_id="999"),
                          update_document(31)], file_body=b"/status")
        handled = bot.poll_once({}, self.dispatchers)
        self.assertEqual(handled, 1)
        self.assertEqual(self.calls, [("status", ())])

    # ------------------------------------------------------------ 파일 형식·크기 경계

    def test_non_txt_document_rejected_before_download(self):
        bot = self.build([update_document(40, file_name="notes.pdf",
                                          mime_type="application/pdf")],
                         file_body=b"/status")
        handled = bot.poll_once({}, self.dispatchers)
        self.assertEqual(handled, 1)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.world.send_texts(), [TXT_ONLY_REPLY])
        self.assertFalse(self.world.called_get_file())
        self.assertFalse(self.world.called_download())

    def test_oversized_file_size_rejected_before_download(self):
        bot = self.build([update_document(50, file_size=MAX_TXT_FILE_BYTES + 1)],
                         file_body=b"/status")
        handled = bot.poll_once({}, self.dispatchers)
        self.assertEqual(handled, 1)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.world.send_texts(), [TXT_TOO_LARGE_REPLY])
        self.assertFalse(self.world.called_get_file())
        self.assertFalse(self.world.called_download())

    def test_exact_max_file_size_boundary_accepted(self):
        bot = self.build([update_document(51, file_size=MAX_TXT_FILE_BYTES)],
                         file_body=b"/status")
        bot.poll_once({}, self.dispatchers)
        self.assertEqual(self.calls, [("status", ())])

    def test_oversized_streamed_body_rejected(self):
        # 메타데이터 file_size 없이 실제 본문이 32KB 초과
        big_body = b"/status" + b"a" * (MAX_TXT_FILE_BYTES + 1)
        bot = self.build([update_document(52)], reported_file_size=10,
                         file_body=big_body)
        handled = bot.poll_once({}, self.dispatchers)
        self.assertEqual(handled, 1)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.world.send_texts(), [TXT_TOO_LARGE_REPLY])
        self.assertTrue(self.world.called_download())

    def test_oversized_content_length_header_rejected(self):
        bot = self.build([update_document(53, file_size=10)], file_body=b"/status",
                         download_headers={"Content-Length": str(MAX_TXT_FILE_BYTES + 1)})
        bot.poll_once({}, self.dispatchers)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.world.send_texts(), [TXT_TOO_LARGE_REPLY])

    def test_exact_max_streamed_body_accepted(self):
        # 뒤쪽 개행 패딩을 포함해 정확히 32KB (strip 후 명령은 짧다)
        body = b"/status" + b"\n" * (MAX_TXT_FILE_BYTES - len(b"/status"))
        self.assertEqual(len(body), MAX_TXT_FILE_BYTES)
        bot = self.build([update_document(54)], reported_file_size=10, file_body=body)
        bot.poll_once({}, self.dispatchers)
        self.assertEqual(self.calls, [("status", ())])

    def test_getfile_reported_size_over_limit_rejected_without_download(self):
        # 문서 메타데이터에는 file_size 가 없지만 getFile 응답이 32KB 초과를 보고
        bot = self.build([update_document(55)],
                         file_body=b"/status", reported_file_size=MAX_TXT_FILE_BYTES + 1)
        bot.poll_once({}, self.dispatchers)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.world.send_texts(), [TXT_TOO_LARGE_REPLY])
        self.assertTrue(self.world.called_get_file())
        self.assertFalse(self.world.called_download())

    # ------------------------------------------------------------ file_path 검증

    def test_file_path_traversal_and_invalid_paths_rejected(self):
        bad_paths = [
            "../secret.txt",
            "documents/../../etc/passwd",
            "documents/../secret.txt",
            "/documents/a.txt",
            "documents\\a.txt",
            "documents/a.txt?x=1",
            "documents/a.txt#frag",
            "documents/a b.txt",
            "documents/a\tb.txt",
            "documents/a\nb.txt",
            "documents/a\rb.txt",
            "documents/\x00a.txt",
            "documents/\x1fa.txt",
            "documents/%2e%2e/a.txt",
            "documents//a.txt",
            "./a.txt",
            "",
            "a" * 600 + ".txt",
            None,
            123,
            ["documents/a.txt"],
        ]
        for bad in bad_paths:
            self.calls.clear()
            self.logs.clear()
            bot = self.build([update_document(60)], file_body=b"/status", file_path=bad)
            handled = bot.poll_once({}, self.dispatchers)
            self.assertEqual(handled, 1, msg=f"path={bad!r}")
            self.assertEqual(self.calls, [], msg=f"path={bad!r}")
            self.assertEqual(self.world.send_texts(), [TXT_FETCH_FAILED_REPLY],
                             msg=f"path={bad!r}")
            self.assertFalse(self.world.called_download(), msg=f"path={bad!r}")
            self.assert_no_token_leak()

    def test_validate_file_path_unit(self):
        for good in ("documents/file_1.txt", "documents/sub/file-2.TXT", "file.txt"):
            self.assertTrue(validate_file_path(good), msg=good)
        for bad in ("../a.txt", "/a.txt", "a\\b.txt", "a.txt?q=1", "a.txt#f", "a b.txt",
                    "a\x00.txt", "a\n.txt", "a//b.txt", "./a.txt", "", None, 5):
            self.assertFalse(validate_file_path(bad), msg=repr(bad))

    # ------------------------------------------------------------ 인코딩·내용 검증

    def test_nul_byte_in_valid_utf8_rejected(self):
        bot = self.build([update_document(70)], file_body=b"/status\x00hidden")
        bot.poll_once({}, self.dispatchers)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.world.send_texts(), [TXT_UNREADABLE_REPLY])

    def test_invalid_utf8_and_binary_rejected(self):
        for body in (b"\xff\xfe\x00\x01", b"\x89PNG\r\n\x1a\n/status", b"/task \xc3\x28"):
            self.calls.clear()
            bot = self.build([update_document(71)], file_body=body)
            bot.poll_once({}, self.dispatchers)
            self.assertEqual(self.calls, [], msg=repr(body))
            self.assertEqual(self.world.send_texts(), [TXT_UNREADABLE_REPLY], msg=repr(body))

    def test_plain_text_without_command_gives_guidance_and_does_not_execute(self):
        bot = self.build([update_document(80)],
                         file_body="그냥 메모입니다\n둘째 줄".encode("utf-8"))
        handled = bot.poll_once({}, self.dispatchers)
        self.assertEqual(handled, 1)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.world.send_texts(), [TXT_COMMAND_REQUIRED_REPLY])
        self.assertIn("실행하지 않았", self.world.send_texts()[0])

    def test_plain_caption_plus_plain_body_gives_guidance(self):
        bot = self.build([update_document(81, caption="메모")], file_body=b"remote fix x")
        bot.poll_once({}, self.dispatchers)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.world.send_texts(), [TXT_COMMAND_REQUIRED_REPLY])

    def test_unknown_command_in_txt_rejected_by_normal_allowlist(self):
        bot = self.build([update_document(90)], file_body=b"/shell rm -rf /\n")
        handled = bot.poll_once({}, self.dispatchers)
        self.assertEqual(handled, 1)
        self.assertEqual(self.calls, [])
        texts = self.world.send_texts()
        self.assertEqual(len(texts), 1)
        self.assertIn("허용 명령", texts[0])
        self.assertIn(".txt", texts[0])

    def test_command_length_cap(self):
        too_long = b"/task remote " + b"x" * MAX_TXT_COMMAND_CHARS
        bot = self.build([update_document(100)], file_body=too_long)
        bot.poll_once({}, self.dispatchers)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.world.send_texts(), [TXT_COMMAND_TOO_LONG_REPLY])

        self.calls.clear()
        exact = b"/task remote " + b"x" * (MAX_TXT_COMMAND_CHARS - len(b"/task remote "))
        self.assertEqual(len(exact), MAX_TXT_COMMAND_CHARS)
        bot = self.build([update_document(101)], file_body=exact)
        bot.poll_once({}, self.dispatchers)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.calls[0][0], "task")
        self.assertEqual(len(self.calls[0][1][0]), MAX_TXT_COMMAND_CHARS - len(b"/task "))

    # ------------------------------------------------------------ 오류·토큰 비노출

    def test_getfile_http_error_never_leaks_token(self):
        bot = self.build([update_document(110)], file_body=b"/status",
                         get_file_ok=False, get_file_status=500,
                         get_file_description=f"server error bot{TOKEN}")
        handled = bot.poll_once({}, self.dispatchers)
        self.assertEqual(handled, 1)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.world.send_texts(), [TXT_FETCH_FAILED_REPLY])
        self.assertFalse(self.world.called_download())
        self.assert_no_token_leak()

    def test_download_exception_never_leaks_token_in_reply_or_logs(self):
        failing = RuntimeError(f"boom https://api.telegram.org/file/bot{TOKEN}/{FILE_PATH}")
        bot = self.build([update_document(111)], file_body=b"/status",
                         download_error=failing)
        handled = bot.poll_once({}, self.dispatchers)
        self.assertEqual(handled, 1)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.world.send_texts(), [TXT_FETCH_FAILED_REPLY])
        self.assert_no_token_leak()
        joined = "\n".join(self.logs)
        self.assertIn("RuntimeError", joined)

    def test_download_http_error_never_leaks_token(self):
        bot = self.build([update_document(112)], file_body=b"/status",
                         download_status=403)
        bot.poll_once({}, self.dispatchers)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.world.send_texts(), [TXT_FETCH_FAILED_REPLY])
        self.assert_no_token_leak()

    def test_getfile_missing_result_or_path_returns_short_error(self):
        for result in (None, {}, {"file_id": "x"}, {"file_path": ""}, "not-a-dict"):
            self.calls.clear()
            bot = self.build([update_document(113)], file_body=b"/status",
                             get_file_result=result)
            handled = bot.poll_once({}, self.dispatchers)
            self.assertEqual(handled, 1)
            self.assertEqual(self.calls, [])
            self.assertEqual(self.world.send_texts(), [TXT_FETCH_FAILED_REPLY])
            self.assertFalse(self.world.called_download())
            self.assert_no_token_leak()

    def test_invalid_file_id_rejected_before_getfile(self):
        for file_id in ("", "   ", "a b", "a\nb", "x" * 300, None, 123):
            self.calls.clear()
            bot = self.build([update_document(114, file_id=file_id)], file_body=b"/status")
            handled = bot.poll_once({}, self.dispatchers)
            self.assertEqual(handled, 1)
            self.assertEqual(self.calls, [])
            self.assertEqual(self.world.send_texts(), [TXT_FETCH_FAILED_REPLY])
            self.assertFalse(self.world.called_get_file())

    # ------------------------------------------------------------ 헬퍼 단위 테스트

    def test_helpers_unit(self):
        self.assertTrue(is_txt_document({"file_name": "a.TXT"}))
        self.assertTrue(is_txt_document({"mime_type": "text/plain"}))
        self.assertTrue(is_txt_document({"mime_type": "Text/Plain; charset=utf-8"}))
        self.assertFalse(is_txt_document({"file_name": "a.txt.exe",
                                          "mime_type": "application/x-msdownload"}))
        self.assertFalse(is_txt_document({"file_name": "a.pdf", "mime_type": "application/pdf"}))
        self.assertFalse(is_txt_document(None))

        self.assertEqual(combine_txt_command(None, " /task remote x \n"), "/task remote x")
        self.assertEqual(combine_txt_command(" /task ", "remote x"), "/task remote x")
        self.assertEqual(combine_txt_command("plain", "plain"), "")
        self.assertEqual(combine_txt_command(None, None), "")


if __name__ == "__main__":
    unittest.main()

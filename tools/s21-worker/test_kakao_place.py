"""modules/kakao_place.py · `/setkey kakao` · 텔레그램 `/place` 테스트.

- 가짜 transport 기반: 정상 파싱 · 빈 결과 · 키 미설정 · HTTP 401/403/429/timeout/network 분류
- SecretRedactor 로 `KakaoAK <키>`·KAKAO_REST_API_KEY 원문 미노출
- enrich_place_dict 기존 값 보존 + 빈 값 채움(순수 함수)
- `/setkey kakao` .env 0600 저장·마스킹 상태 + `/place` 텔레그램 명령 응답
"""

from __future__ import annotations

import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, List

import fakes
import setkey
import telegram_bot
from modules.base import ModuleConfigError
from modules.kakao_place import (
    GUIDE_MISSING_KEY,
    KAKAO_KEYWORD_URL,
    KakaoPlaceError,
    KakaoPlaceModule,
    clamp_size,
    derive_area,
    enrich_place_dict,
    find_best_match,
    format_places,
    load_module_config,
    name_similarity,
    search_places,
    search_text,
)
from security import SecretRedactor
from storage import parse_env_file
from worker import Worker

HERE = Path(__file__).resolve().parent

TOKEN = "123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi"
CHAT_ID = "555"
KAKAO_KEY = "a1b2c3d4e5f6g7h8i9j0k1l2m3n4o5p6q7r8s9t0"   # 40자 가짜 REST API 키
KAKAO_KEY_2 = "z9y8x7w6v5u4t3s2r1q0p9o8n7m6l5k4j3i2h1g0"

SAMPLE_DOC_1 = {
    "id": "111", "place_name": "성수동 커피", "category_name": "음식점 > 카페,디저트",
    "category_group_code": "CE7", "phone": "02-111-2222",
    "address_name": "서울 성동구 성수동2가 123-4",
    "road_address_name": "서울 성동구 성수이로 10",
    "x": "127.055", "y": "37.544", "place_url": "https://place.map.kakao.com/111",
    "distance": "",
}
SAMPLE_DOC_2 = {
    "id": "222", "place_name": "성수 빵집", "category_name": "음식점 > 베이커리",
    "phone": "", "address_name": "서울 성동구 성수동1가 9-1",
    "road_address_name": "", "x": "127.050", "y": "37.540",
    "place_url": "https://place.map.kakao.com/222",
}


def kakao_payload(docs: List[Dict[str, Any]] = None) -> Dict[str, Any]:
    if docs is None:
        docs = [SAMPLE_DOC_1, SAMPLE_DOC_2]
    return {"meta": {"total_count": len(docs), "pageable_count": len(docs), "is_end": True},
            "documents": docs}


def update(update_id: int, text: str, chat_id=CHAT_ID):
    return {"update_id": update_id,
            "message": {"message_id": update_id,
                        "chat": {"id": int(chat_id) if str(chat_id).isdigit() else chat_id},
                        "text": text}}


class KakaoSearchTests(unittest.TestCase):
    def setUp(self):
        self.payload: Any = kakao_payload()
        self.mode = {"kind": "ok"}
        self.requests: List[Dict[str, Any]] = []
        self.transport = fakes.FakeTransport(self._handler)

    def _handler(self, method, url, headers, body, timeout):
        self.requests.append({"method": method, "url": url, "headers": dict(headers or {}),
                              "body": body, "timeout": timeout})
        kind = self.mode["kind"]
        if kind == "timeout":
            raise TimeoutError("simulated timeout")
        if kind == "network":
            raise ConnectionError("simulated network down")
        if kind == "http401":
            return fakes.json_response({"errorType": "InvalidAccessToken"}, status=401)
        if kind == "http403":
            return fakes.json_response({"msg": "forbidden"}, status=403)
        if kind == "http429":
            return fakes.json_response({"msg": "rate limit"}, status=429)
        if kind == "http500":
            return fakes.json_response("down", status=500)
        if kind == "badjson":
            return fakes.json_response(b"{not-json", status=200)
        if kind == "baddocs":
            return fakes.json_response({"documents": "oops"}, status=200)
        return fakes.json_response(self.payload, status=200)

    # ------------------------------------------------------------------ 정상 파싱

    def test_search_places_parses_documents_and_sends_kakaoak_header(self):
        items = search_places("성수 카페", api_key=KAKAO_KEY, size=5,
                              transport=self.transport, resolver=fakes.public_resolver)
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0], {
            "place_name": "성수동 커피", "road_address_name": "서울 성동구 성수이로 10",
            "address_name": "서울 성동구 성수동2가 123-4", "phone": "02-111-2222",
            "category_name": "음식점 > 카페,디저트", "x": "127.055", "y": "37.544",
            "place_url": "https://place.map.kakao.com/111", "id": "111",
        })
        self.assertEqual(items[1]["road_address_name"], "")
        req = self.requests[0]
        self.assertEqual(req["method"], "GET")
        self.assertTrue(req["url"].startswith(KAKAO_KEYWORD_URL + "?"), req["url"])
        self.assertIn("size=5", req["url"])
        self.assertEqual(req["headers"].get("Authorization"), f"KakaoAK {KAKAO_KEY}")
        self.assertEqual(req["timeout"], 8.0)

    def test_search_places_clamps_size_between_1_and_15(self):
        self.assertEqual(clamp_size(5), 5)
        self.assertEqual(clamp_size(99), 15)
        self.assertEqual(clamp_size(0), 1)
        self.assertEqual(clamp_size("bad"), 5)
        self.assertEqual(clamp_size(True), 5)
        search_places("성수", api_key=KAKAO_KEY, size=99,
                      transport=self.transport, resolver=fakes.public_resolver)
        self.assertIn("size=15", self.requests[-1]["url"])
        search_places("성수", api_key=KAKAO_KEY, size=3,
                      transport=self.transport, resolver=fakes.public_resolver)
        self.assertIn("size=3", self.requests[-1]["url"])

    def test_search_places_empty_documents_and_format(self):
        self.payload = kakao_payload([])
        items = search_places("없는가게", api_key=KAKAO_KEY, transport=self.transport,
                              resolver=fakes.public_resolver)
        self.assertEqual(items, [])
        text = format_places("없는가게", items)
        self.assertIn("검색 결과가 없어요", text)
        self.assertIn("없는가게", text)
        self.assertNotIn("1.", text)

    def test_format_places_shows_fields_and_caps_at_five(self):
        docs = []
        for index in range(7):
            docs.append({"id": str(index), "place_name": f"가게{index}",
                         "road_address_name": f"서울 도로 {index}" if index else "",
                         "address_name": f"서울 지번 {index}",
                         "phone": f"02-000-000{index}" if index != 1 else "",
                         "category_name": "카페", "place_url": f"https://place.map.kakao.com/{index}"})
        text = format_places("가게", [dict(d) for d in docs])
        lines = text.splitlines()
        self.assertIn("5건", lines[0])
        numbered = [line for line in lines if line[:2] in ("1.", "2.", "3.", "4.", "5.", "6.", "7.")]
        self.assertEqual(len(numbered), 5)
        self.assertIn("서울 지번 0", text)            # 도로명 없으면 지번
        self.assertIn("전화 없음", text)              # 전화 없으면 표기
        self.assertIn("https://place.map.kakao.com/0", text)
        self.assertIn("카페", text)

    # ------------------------------------------------------------------ 키 미설정 · 오류 분류

    def test_missing_key_raises_and_search_text_returns_guide_without_exception(self):
        with self.assertRaises(KakaoPlaceError) as ctx:
            search_places("성수", api_key="", transport=self.transport,
                          resolver=fakes.public_resolver)
        self.assertEqual(ctx.exception.code, "key_missing")
        self.assertEqual(self.requests, [])
        out = search_text("성수 카페", env={}, transport=self.transport,
                          resolver=fakes.public_resolver)
        self.assertEqual(out, GUIDE_MISSING_KEY)
        self.assertIn("/setkey kakao <REST_API_KEY>", out)
        self.assertEqual(self.requests, [])

    def test_empty_query_returns_usage_without_request(self):
        out = search_text("   ", env={"KAKAO_REST_API_KEY": KAKAO_KEY}, transport=self.transport,
                          resolver=fakes.public_resolver)
        self.assertIn("사용법: /place <검색어>", out)
        self.assertEqual(self.requests, [])

    def test_http_401_403_429_500_classified_without_key_leak(self):
        cases = [("http401", "auth", "401"), ("http403", "forbidden", "403"),
                 ("http429", "rate_limit", "429"), ("http500", "server", "500")]
        for kind, code, label in cases:
            with self.subTest(kind=kind):
                self.mode["kind"] = kind
                self.requests.clear()
                with self.assertRaises(KakaoPlaceError) as ctx:
                    search_places("성수", api_key=KAKAO_KEY, transport=self.transport,
                                  resolver=fakes.public_resolver)
                self.assertEqual(ctx.exception.code, code)
                self.assertIn(label, str(ctx.exception))
                self.assertNotIn(KAKAO_KEY, str(ctx.exception))
                out = search_text("성수", env={"KAKAO_REST_API_KEY": KAKAO_KEY},
                                  transport=self.transport, resolver=fakes.public_resolver)
                self.assertTrue(out.startswith("❌"), out)
                self.assertNotIn(KAKAO_KEY, out)

    def test_timeout_and_network_errors_classified(self):
        self.mode["kind"] = "timeout"
        with self.assertRaises(KakaoPlaceError) as ctx:
            search_places("성수", api_key=KAKAO_KEY, transport=self.transport,
                          resolver=fakes.public_resolver)
        self.assertEqual(ctx.exception.code, "timeout")
        self.assertIn("시간 초과", str(ctx.exception))
        self.mode["kind"] = "network"
        with self.assertRaises(KakaoPlaceError) as ctx2:
            search_places("성수", api_key=KAKAO_KEY, transport=self.transport,
                          resolver=fakes.public_resolver)
        self.assertEqual(ctx2.exception.code, "network")
        self.assertIn("네트워크", str(ctx2.exception))
        self.assertNotIn(KAKAO_KEY, str(ctx2.exception))

    def test_bad_json_and_bad_documents_classified(self):
        for kind in ("badjson", "baddocs"):
            with self.subTest(kind=kind):
                self.mode["kind"] = kind
                with self.assertRaises(KakaoPlaceError) as ctx:
                    search_places("성수", api_key=KAKAO_KEY, transport=self.transport,
                                  resolver=fakes.public_resolver)
                self.assertEqual(ctx.exception.code, "bad_json")

    def test_search_text_masks_kakaoak_and_key_even_in_response_text(self):
        # 응답 본문에 키가 섞여 와도(가짜) 최종 응답에서 마스킹된다.
        self.payload = kakao_payload([dict(SAMPLE_DOC_1, place_name=f"KakaoAK {KAKAO_KEY}")])
        out = search_text("성수", env={"KAKAO_REST_API_KEY": KAKAO_KEY}, transport=self.transport,
                          resolver=fakes.public_resolver)
        self.assertNotIn(KAKAO_KEY, out)
        self.assertNotIn(KAKAO_KEY[:8], out)

    # ------------------------------------------------------------------ SecretRedactor

    def test_secret_redactor_hides_kakaoak_and_env_key(self):
        red = SecretRedactor()
        for sample in (f"Authorization: KakaoAK {KAKAO_KEY}", f"KakaoAK {KAKAO_KEY}",
                       f"headers={{'Authorization': 'KakaoAK {KAKAO_KEY}'}}"):
            out = red.redact(sample)
            self.assertNotIn(KAKAO_KEY, out)
            self.assertIn("***", out)
        env_red = SecretRedactor([KAKAO_KEY])
        self.assertNotIn(KAKAO_KEY, env_red.redact(f"key {KAKAO_KEY} end"))
        # collect_env_secrets 힌트(KEY) 로 KAKAO_REST_API_KEY 가 자동 수집되는지 확인
        from modules.formatting import make_redactor
        out = make_redactor({"KAKAO_REST_API_KEY": KAKAO_KEY}).redact(f"echo {KAKAO_KEY}")
        self.assertNotIn(KAKAO_KEY, out)


class EnrichPlaceDictTests(unittest.TestCase):
    def test_name_similarity_normalizes_spaces_and_symbols(self):
        self.assertEqual(name_similarity("성수동 커피", "성수동커피"), 1.0)
        self.assertGreater(name_similarity("성수동 커피", "성수동 커피 본점"), 0.5)
        self.assertLess(name_similarity("완전 다른 이름", "성수동 커피"), 0.6)
        self.assertEqual(name_similarity("", "성수동 커피"), 0.0)

    def test_single_item_matches_even_without_name_overlap(self):
        place = {"name": "내가 적은 이름", "address": "", "phone": "", "area": "", "kakaoUrl": ""}
        out = enrich_place_dict(place, [SAMPLE_DOC_2])
        self.assertEqual(out["address"], "서울 성동구 성수동1가 9-1")   # 도로명 없으니 지번
        self.assertEqual(out["area"], "성수동")
        self.assertEqual(out["kakaoUrl"], "https://place.map.kakao.com/222")
        self.assertEqual(out["phone"], "")                            # 카카오 값이 비면 채우지 않음

    def test_existing_values_are_never_overwritten_and_input_is_untouched(self):
        place = {"name": "성수동 커피", "address": "내 주소", "phone": "010-9999-8888",
                 "area": "내 동네", "kakaoUrl": "https://my.link", "memo": "메모"}
        snapshot = dict(place)
        out = enrich_place_dict(place, [SAMPLE_DOC_1])
        self.assertEqual(out, snapshot)
        self.assertEqual(place, snapshot)  # 입력 dict 불변

    def test_empty_fields_are_filled_and_original_preserved(self):
        place = {"name": "성수동 커피", "address": "", "phone": None, "area": "  "}
        out = enrich_place_dict(place, [SAMPLE_DOC_1])
        self.assertEqual(out["address"], "서울 성동구 성수이로 10")       # 도로명 우선
        self.assertEqual(out["phone"], "02-111-2222")
        self.assertEqual(out["area"], "성수동")                         # 성수동2가 → 성수동
        self.assertEqual(out["kakaoUrl"], "https://place.map.kakao.com/111")
        self.assertEqual(out["name"], "성수동 커피")
        self.assertIsNone(place["phone"])   # 원본은 그대로
        self.assertEqual(place["address"], "")

    def test_multiple_items_pick_best_similarity_and_threshold(self):
        items = [dict(SAMPLE_DOC_1, place_name="완전 다른 가게"), dict(SAMPLE_DOC_2, place_name="성수 빵집")]
        self.assertIs(find_best_match({"name": "성수 빵집"}, items), items[1])
        # 어떤 결과도 유사도 0.6 미만이면 매칭하지 않는다
        place = {"name": "zzz qqq", "address": ""}
        out = enrich_place_dict(place, items)
        self.assertEqual(out, {"name": "zzz qqq", "address": ""})
        self.assertIsNone(find_best_match({"name": "zzz qqq"}, items))
        self.assertIsNone(find_best_match({"name": "성수동 커피"}, []))

    def test_derive_area_variants(self):
        self.assertEqual(derive_area({"address_name": "서울 성동구 성수동2가 123-4"}), "성수동")
        self.assertEqual(derive_area({"address_name": "서울 마포구 서교동 12-3"}), "서교동")
        self.assertEqual(derive_area({"address_name": "서울 중구 명동1가 5"}), "명동")
        self.assertEqual(derive_area({"address_name": "서울 마포구 1"}), "마포구")
        self.assertEqual(derive_area({"address_name": ""}), "")


class KakaoModuleTests(unittest.TestCase):
    def test_metadata_defaults_and_check_is_noop(self):
        module = KakaoPlaceModule({"KAKAO_REST_API_KEY": KAKAO_KEY})
        self.assertEqual(module.metadata.name, "kakao_place")
        self.assertEqual(module.metadata.default_interval_seconds, 300)
        self.assertFalse(module.metadata.enabled_by_default)
        self.assertEqual(module.name, "kakao_place")
        cfg = load_module_config({})
        self.assertEqual(cfg, {"enabled": False, "timeout_seconds": 8.0, "default_size": 5})
        with self.assertRaises(ModuleConfigError):
            load_module_config({"enabled": "yes"})
        with self.assertRaises(ModuleConfigError):
            load_module_config({"timeout_seconds": 0})
        with self.assertRaises(ModuleConfigError):
            load_module_config({"default_size": 99})

    def test_check_does_zero_network(self):
        requests = []
        transport = fakes.FakeTransport(lambda *a: requests.append(a) or fakes.json_response({}))
        module = KakaoPlaceModule({"KAKAO_REST_API_KEY": KAKAO_KEY}, transport=transport)
        alerts, state = module.check({"enabled": True}, {"keep": 1})
        self.assertEqual(alerts, [])
        self.assertEqual(state, {"keep": 1})
        self.assertEqual(requests, [])

    def test_module_handle_command_uses_config_and_guide_when_key_missing(self):
        transport = fakes.FakeTransport(lambda *a: fakes.json_response(kakao_payload()))
        no_key = KakaoPlaceModule({}, transport=transport, resolver=fakes.public_resolver)
        self.assertEqual(no_key.handle_command("성수 카페"), GUIDE_MISSING_KEY)
        with_key = KakaoPlaceModule({"KAKAO_REST_API_KEY": KAKAO_KEY}, transport=transport,
                                    resolver=fakes.public_resolver)
        out = with_key.handle_command("성수 카페", {"default_size": 3, "timeout_seconds": 4})
        self.assertIn("성수동 커피", out)
        req = transport.requests[0]
        self.assertIn("size=3", req["url"])
        self.assertEqual(req["timeout"], 4.0)


class KakaoWorkerIntegrationTests(unittest.TestCase):
    CONFIG = {
        "poll_slice_seconds": 1,
        "modules": {},
        "security": {"allow_hosts": ["narcion-spec.github.io"]},
        "commands": {"enabled": False},
        "telegram_commands": {"enabled": True},
        "auto_update": {"enabled": False},
        "remote_config": {"enabled": False},
    }
    ORIGINAL_ENV = (
        "# kakao env\n"
        "LLM_PROVIDER=\n"
        "LLM_API_KEY=\n"
        f"TELEGRAM_BOT_TOKEN={TOKEN}\n"
        f"TELEGRAM_CHAT_ID={CHAT_ID}\n"
        "WORKER_TRIGGER_ENABLED=false\n"
    )

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.env_path = self.base / ".env"
        self.env_path.write_text(self.ORIGINAL_ENV, encoding="utf-8")
        os.chmod(self.env_path, 0o644)
        self.now = 1_800_000_000.0
        self.logs: List[str] = []
        self.requests: List[Dict[str, Any]] = []
        self.batches: List[List[Dict[str, Any]]] = []
        self.dapi_docs = [SAMPLE_DOC_1, SAMPLE_DOC_2]
        self.transport = fakes.FakeTransport(self._handle)

    def tearDown(self):
        self.tmp.cleanup()

    def _handle(self, method, url, headers, body, timeout):
        self.requests.append({"url": url, "body": body, "headers": dict(headers or {}),
                              "timeout": timeout})
        if "dapi.kakao.com" in url:
            return fakes.json_response(kakao_payload(self.dapi_docs), status=200)
        name = url.rsplit("/", 1)[-1]
        if name == "getUpdates":
            batch = self.batches.pop(0) if self.batches else []
            return fakes.json_response({"ok": True, "result": batch})
        if name == "sendMessage":
            return fakes.json_response({"ok": True, "result": {"message_id": 1}})
        if name == "deleteMessage":
            return fakes.json_response({"ok": True, "result": True})
        return fakes.json_response({"ok": True, "result": []})

    def build(self, env=None, config=None):
        if env is None:
            env = parse_env_file(self.env_path)
        return Worker(config or self.CONFIG, env, self.base, env_path=self.env_path,
                      transport=self.transport, now_fn=lambda: self.now,
                      resolver=fakes.public_resolver, log=self.logs.append)

    def poll(self, worker, messages):
        self.batches.append(list(messages))
        worker.run_once(poll_telegram=True)

    def sends(self):
        return [r["body"]["text"] for r in self.requests if r["url"].endswith("/sendMessage")]

    def deletes(self):
        return [r["body"] for r in self.requests if r["url"].endswith("/deleteMessage")]

    def assert_no_key_leak(self, key, worker=None):
        haystack = "\n".join(self.logs) + "\n" + "\n".join(self.sends())
        state_path = self.base / "state.json"
        if state_path.exists():
            haystack += "\n" + state_path.read_text(encoding="utf-8")
        if worker is not None:
            haystack += "\n" + "\n".join(worker.emitted)
        self.assertNotIn(key, haystack)
        self.assertNotIn(key[:8], haystack)

    # ------------------------------------------------------------------ /setkey kakao

    def test_setkey_kakao_saves_env_0600_and_masks_status(self):
        w = self.build()
        self.poll(w, [update(10, f"/setkey kakao {KAKAO_KEY}")])
        reply = self.sends()[0]
        self.assertIn("Kakao REST API 키 설정 완료", reply)
        self.assertIn("키 길이 40자", reply)
        self.assertIn("원본 메시지 삭제 완료", reply)
        self.assertNotIn(KAKAO_KEY, reply)
        self.assertEqual(self.deletes(), [{"chat_id": CHAT_ID, "message_id": 10}])
        text = self.env_path.read_text(encoding="utf-8")
        self.assertIn(f"KAKAO_REST_API_KEY={KAKAO_KEY}", text)
        self.assertIn("# kakao env", text)
        self.assertIn("LLM_API_KEY=\n", text)          # LLM 설정 줄은 건드리지 않음
        self.assertNotIn("LLM_API_KEY=" + KAKAO_KEY, text)
        self.assertEqual(stat.S_IMODE(os.stat(self.env_path).st_mode), 0o600)
        self.assertEqual(w.env.get("KAKAO_REST_API_KEY"), KAKAO_KEY)
        self.assertFalse(w.llm_enabled())                # LLM 키는 여전히 비어 있음
        self.assert_no_key_leak(KAKAO_KEY, w)

        # /setkey status — kakao 는 마스킹된 끝 4자리만, 기존 3개 provider 문구 유지
        self.poll(w, [update(11, "/setkey status")])
        status = self.sends()[-1]
        self.assertIn("Kakao REST API: configured ****" + KAKAO_KEY[-4:], status)
        self.assertNotIn(KAKAO_KEY, status)
        self.assertNotIn(KAKAO_KEY[:8], status)
        self.assertEqual(status.count("not configured"), 3)
        self.assert_no_key_leak(KAKAO_KEY, w)

    def test_setkey_kakao_validation_errors(self):
        w = self.build()
        self.poll(w, [update(20, "/setkey kakao")])
        self.assertIn("API 키가 비어 있습니다", self.sends()[-1])
        self.poll(w, [update(21, f"/setkey kakao {KAKAO_KEY} model-name")])
        self.assertTrue(self.sends()[-1].startswith("❌"), self.sends()[-1])
        self.assertEqual(self.env_path.read_text(encoding="utf-8"), self.ORIGINAL_ENV)
        self.assertNotIn(KAKAO_KEY, "\n".join(self.logs))

    def test_setkey_status_missing_kakao_shows_guide_and_counts_unchanged(self):
        w = self.build()
        self.poll(w, [update(25, "/setkey status")])
        status = self.sends()[-1]
        self.assertIn("Kakao REST API: 미설정", status)
        self.assertIn("/setkey kakao", status)
        self.assertEqual(status.count("not configured"), 3)

    # ------------------------------------------------------------------ /place

    def test_place_command_returns_concise_list_and_redacts_key(self):
        w = self.build(env={"TELEGRAM_BOT_TOKEN": TOKEN, "TELEGRAM_CHAT_ID": CHAT_ID,
                            "KAKAO_REST_API_KEY": KAKAO_KEY})
        self.poll(w, [update(30, "/place 성수 카페")])
        reply = self.sends()[-1]
        self.assertIn("카카오맵 '성수 카페' — 2건", reply)
        self.assertIn("1. 성수동 커피", reply)
        self.assertIn("서울 성동구 성수이로 10", reply)
        self.assertIn("02-111-2222", reply)
        self.assertIn("https://place.map.kakao.com/111", reply)
        self.assertIn("2. 성수 빵집", reply)
        dapi = [r for r in self.requests if "dapi.kakao.com" in r["url"]]
        self.assertEqual(len(dapi), 1)
        self.assertEqual(dapi[0]["headers"].get("Authorization"), f"KakaoAK {KAKAO_KEY}")
        self.assert_no_key_leak(KAKAO_KEY, w)

    def test_place_missing_key_gives_setkey_guide_without_http(self):
        w = self.build(env={"TELEGRAM_BOT_TOKEN": TOKEN, "TELEGRAM_CHAT_ID": CHAT_ID})
        self.poll(w, [update(40, "/place 성수 카페")])
        reply = self.sends()[-1]
        self.assertIn("/setkey kakao <REST_API_KEY>", reply)
        self.assertFalse(any("dapi.kakao.com" in r["url"] for r in self.requests))

    def test_place_without_query_gives_usage(self):
        w = self.build(env={"TELEGRAM_BOT_TOKEN": TOKEN, "TELEGRAM_CHAT_ID": CHAT_ID,
                            "KAKAO_REST_API_KEY": KAKAO_KEY})
        self.poll(w, [update(41, "/place")])
        self.assertIn("사용법: /place <검색어>", self.sends()[-1])
        self.assertFalse(any("dapi.kakao.com" in r["url"] for r in self.requests))

    def test_setkey_kakao_then_place_works_without_restart(self):
        w = self.build()
        self.poll(w, [update(50, f"/setkey kakao {KAKAO_KEY}")])
        self.poll(w, [update(51, "/place 성수 카페")])
        self.assertIn("1. 성수동 커피", self.sends()[-1])
        self.assert_no_key_leak(KAKAO_KEY, w)

    def test_place_command_registered_in_bot_allowlist_and_help(self):
        self.assertIn("place", telegram_bot.ALLOWED_BOT_COMMANDS)
        self.assertIn("place", telegram_bot.ARG_BOT_COMMANDS)
        bot = telegram_bot.TelegramCommandBot(TOKEN, CHAT_ID, transport=self.transport)
        self.assertIn("/place", bot._help_text())
        self.assertEqual(len(telegram_bot.MENU_ROWS), 5)   # 4×3 버튼판 + 🚩 플래그 1행
        self.assertTrue(all(len(row) == 3 for row in telegram_bot.MENU_ROWS[:4]))

    def test_worker_registers_kakao_place_module_and_dispatcher(self):
        w = Worker(self.CONFIG, {"TELEGRAM_BOT_TOKEN": TOKEN, "TELEGRAM_CHAT_ID": CHAT_ID},
                   self.base, env_path=self.env_path, transport=self.transport,
                   now_fn=lambda: self.now, resolver=fakes.public_resolver, log=self.logs.append)
        self.assertIsInstance(w.modules.get("kakao_place"), KakaoPlaceModule)
        self.assertFalse(w.modules["kakao_place"].enabled(w.module_cfg("kakao_place"), w.env))
        self.assertIn("place", w._bot_dispatchers())

    def test_config_example_has_kakao_place_defaults(self):
        example = json.loads((HERE / "config.example.json").read_text(encoding="utf-8"))
        self.assertEqual(example["modules"]["kakao_place"],
                         {"enabled": False, "timeout_seconds": 8, "default_size": 5})
        cfg = load_module_config(example["modules"]["kakao_place"])
        self.assertFalse(cfg["enabled"])
        self.assertEqual(cfg["default_size"], 5)


if __name__ == "__main__":
    unittest.main()

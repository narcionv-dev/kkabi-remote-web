"""modules/mark_diff.py 테스트 — /mark/ 공개 데이터 파싱 · 정규화 대조 · ETag/304 캐시 · SSRF·크기 상한 ·
6시간 하한 · seen_ids 200 상한 · 주입형 fetcher · /toggle mark_diff · 라이브 worker.lock 미접촉."""

from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import fakes
from modules.base import ModuleConfigError, ModuleError
from modules.mark_diff import (
    DEFAULT_ALLOW_HOSTS, DEFAULT_DATA_URLS, DEFAULT_LIST_URL, MAX_RESPONSE_BYTES_LIMIT,
    MIN_INTERVAL_SECONDS, SEEN_IDS_LIMIT, MarkDiffModule, classify_candidates, collect_candidates,
    decode_codes, encode_codes, extract_registry_codes, format_candidate_alert,
    load_module_config, normalize_code,
)
from security import HttpResponse

WORKER_DIR = Path(__file__).resolve().parent
NICK = "비밀닉네임789"
DATA_URL = DEFAULT_DATA_URLS[0]
EXPECTED_DATA_URLS = [
    "https://narcionv-dev.github.io/kkabi-office/mark/markings.js",
    "https://narcionv-dev.github.io/kkabi-office/mark/dio-official-2026.js",
    "https://narcionv-dev.github.io/kkabi-office/mark/hoya-2026-kr.js",
    "https://narcionv-dev.github.io/kkabi-office/mark/hoya-amplitude-20260401.js",
    "https://narcionv-dev.github.io/kkabi-office/mark/essilor-nikon-2026-kr.js",
]

# `/mark/` 공개 JS(`window.NAME = ...`) 구조를 그대로 옮긴 테스트 픽스처.
MARKINGS_JS = (
    '/* fixture */\n'
    'window.OPTICIAN_MARKINGS_KR={"b":["디오","호야"],"n":["DIO Ator","Hoyalux"],'
    '"r":[[0,0,"1.60",400000,12,"AG"],[1,1,"1.67",900000,14,"DX9"]]};\n'
    'window.OPTICIAN_MARKINGS=['
    '{"b":"ESSILOR","n":"Essilor Test","ns":["*P","V11"],"tx":"로고형","ax":["RC1"],"i":"1.59"},'
    '{"b":"HOYA","n":"Hoya Test","ns":["3EX 60DN"],"tx":""}];\n'
    'window.OPTICIAN_MARKINGS_OFFICIAL={"Clic-Optic|SEIKO|Pursuit AC-X|P NS":"Clic-Optic",'
    '"EPIC 2026|IOT|Name | Bad|":"EPIC 2026 PDF"};\n'
)
DIO_JS = 'window.OPTICIAN_DIO_OFFICIAL={"rows":[{"b":"디오","n":"DIO Calm","ns":["DC6"],"tx":""}]};'
HOYA_2026_JS = 'window.OPTICIAN_HOYA_2026={"rows":[{"b":"호야","n":"다이나믹","ns":["DPI15"],"tx":""}]};'
HOYA_AMP_JS = ('window.OPTICIAN_HOYA_20260401={"adds":[{"key":["호야","앰플리튜드 맥스","1.67",11,"APX15"],'
               '"prices":[]}],"history":[]};')
ESSILOR_JS = 'window.OPTICIAN_ESSILOR_NIKON_2026={"rows":[{"b":"에실로","n":"바리락스 XR","ns":["74"],"tx":"4D"}]};'


def make_row(doc_id, title, *, date="2026.12.22", no="1", author=NICK):
    """pal2 목록 HTML 행(가짜 제목·가짜 닉네임) — parse_articles 가 id·url·date·candidates 만 읽는다."""
    return (
        '\n<tr>'
        f'<td class="no">\n\t{no}\t</td>'
        '<td class="cate"><span>마크</span></td>'
        '<td class="title">\n'
        f'<a href="https://www.eyeopt.co.kr/xe/pal2/{doc_id}" class="hx">\n\t{title}\t</a>\n'
        f'<a href="https://www.eyeopt.co.kr/xe/pal2/{doc_id}#{doc_id}_comment" class="replyNum">1</a>\n'
        '</td>'
        f'<td class="author"><span><a href="#popup_menu_area" class="member_1">{author}</a></span></td>'
        f'<td class="time" title="12:53">{date}</td>'
        '<td class="m_no">27</td>'
        '</tr>\n'
    )


def make_page(rows):
    return (
        '<!DOCTYPE html>\n<html lang="ko">\n<head>\n<meta charset="utf-8">\n<title>누진마크</title>\n</head>\n'
        '<body>\n<div class="bd_lst_wrp">\n<table class="bd_lst bd_tb_lst bd_tb">\n'
        '\t<thead><tr><th class="no">번호</th><th class="title">제목</th>'
        '<th>글쓴이</th><th>날짜</th></tr></thead>\n'
        '\t<tbody>\n' + "".join(rows) + '\t</tbody>\n</table>\n</div>\n</body>\n</html>\n'
    )


def html_response(html):
    return HttpResponse(200, {"Content-Type": "text/html; charset=utf-8"}, html)


def js_response(text, *, status=200, etag=None, last_modified=None):
    headers = {"Content-Type": "application/javascript; charset=utf-8"}
    if etag:
        headers["ETag"] = etag
    if last_modified:
        headers["Last-Modified"] = last_modified
    return HttpResponse(status, headers, text)


class FakeFetcher:
    """주입형 fetcher — 외부 호출 없이 큐에 넣은 응답을 순서대로 돌려준다."""

    def __init__(self):
        self.calls = []
        self.queue = []

    def __call__(self, url, headers, *, timeout, allow_hosts, max_redirects, max_bytes, resolver):
        self.calls.append({
            "url": url, "headers": dict(headers or {}), "timeout": timeout,
            "allow_hosts": list(allow_hosts), "max_redirects": max_redirects,
            "max_bytes": max_bytes,
        })
        if not self.queue:
            raise AssertionError(f"no queued response for {url}")
        item = self.queue.pop(0)
        if isinstance(item, Exception):
            raise item
        if isinstance(item, str):
            return HttpResponse(200, {"Content-Type": "text/html; charset=utf-8"}, item)
        return item

    def urls(self):
        return [call["url"] for call in self.calls]


class MarkDiffConfigTests(unittest.TestCase):
    def test_metadata_defaults_and_enable_rule(self):
        module = MarkDiffModule({})
        self.assertEqual(module.metadata.name, "mark_diff")
        self.assertFalse(module.metadata.enabled_by_default)
        self.assertEqual(module.metadata.default_interval_seconds, MIN_INTERVAL_SECONDS)
        cfg = load_module_config({})
        self.assertIs(cfg["enabled"], False)
        self.assertIs(cfg["baseline_alerts"], False)
        self.assertEqual(cfg["interval_seconds"], 21600)
        self.assertEqual(cfg["list_url"], DEFAULT_LIST_URL)
        self.assertEqual(cfg["data_urls"], EXPECTED_DATA_URLS)
        self.assertEqual(cfg["allow_hosts"], DEFAULT_ALLOW_HOSTS)
        self.assertIn("narcionv-dev.github.io", cfg["allow_hosts"])
        self.assertEqual(cfg["max_response_bytes"], 8 * 1024 * 1024)
        self.assertEqual(cfg["max_alerts_per_poll"], 10)
        self.assertFalse(module.enabled({}))
        self.assertFalse(module.enabled({"enabled": False}))
        self.assertTrue(module.enabled({"enabled": True}))
        self.assertEqual(load_module_config({"interval_seconds": 86400})["interval_seconds"], 86400)

    def test_config_example_has_disabled_mark_diff(self):
        example = json.loads((WORKER_DIR / "config.example.json").read_text(encoding="utf-8"))
        section = example["modules"]["mark_diff"]
        self.assertIs(section["enabled"], False)
        self.assertEqual(section["interval_seconds"], 21600)
        self.assertEqual(section["list_url"], DEFAULT_LIST_URL)
        self.assertEqual(section["data_urls"], EXPECTED_DATA_URLS)
        self.assertIn("narcionv-dev.github.io", section["allow_hosts"])
        self.assertEqual(section["max_response_bytes"], MAX_RESPONSE_BYTES_LIMIT)
        self.assertIs(load_module_config(section)["enabled"], False)
        # 실제로 라이브에서 확인한 공개 경로다.
        self.assertTrue(section["data_urls"][0].startswith(
            "https://narcionv-dev.github.io/kkabi-office/mark/"))
        self.assertTrue(section["data_urls"][0].endswith("markings.js"))

    def test_config_validation(self):
        for bad in ({"interval_seconds": 3600}, {"interval_seconds": True},
                    {"request_timeout_seconds": 0}, {"max_alerts_per_poll": -1},
                    {"max_redirects": 6}, {"allow_hosts": []}, {"allow_hosts": [""]},
                    {"list_url": " "}, {"list_url": 123},
                    {"data_urls": []}, {"data_urls": "x"}, {"data_urls": [123]},
                    {"enabled": "yes"}, {"baseline_alerts": "yes"},
                    {"max_response_bytes": 10},
                    {"max_response_bytes": MAX_RESPONSE_BYTES_LIMIT + 1}):
            with self.subTest(bad=bad):
                with self.assertRaises(ModuleConfigError):
                    load_module_config(bad)

    def test_invalid_config_rejected_before_any_fetch(self):
        fetcher = FakeFetcher()
        module = MarkDiffModule({}, now_fn=lambda: 1_800_000_000.0, fetcher=fetcher)
        with self.assertRaises(ModuleConfigError):
            module.check({"interval_seconds": 60}, {})
        self.assertEqual(fetcher.calls, [])


class MarkDiffNormalizationTests(unittest.TestCase):
    def test_normalize_code_variants(self):
        cases = [
            ("V11", "vii"), ("v11", "vii"), (" V 1 1 ", "vii"), ("V1I", "vii"),
            ("Ｖ１１", "vii"), ("PX-1", "pxi"), ("px1", "pxi"), ("PX 1", "pxi"),
            ("0O", "oo"), ("O0", "oo"), ("DKO", "dko"), ("DK0", "dko"),
            ("SUL N10", "sulnio"), ("suln1o", "sulnio"),
            ("3EX 60DN", "3ex6odn"), ("", ""), (None, ""), (True, ""),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(normalize_code(raw), expected)

    def test_extract_registry_codes_from_markings_js(self):
        codes = extract_registry_codes(MARKINGS_JS)
        for expected in ("ag", "dx9", "p", "vii", "rci", "3ex6odn", "pns"):
            self.assertIn(expected, codes)
        self.assertNotIn("zz9", codes)

    def test_extract_registry_codes_extra_modules(self):
        self.assertEqual(extract_registry_codes(DIO_JS), {"dc6"})
        self.assertEqual(extract_registry_codes(HOYA_2026_JS), {"dpii5"})
        self.assertEqual(extract_registry_codes(HOYA_AMP_JS), {"apxi5"})
        self.assertEqual(extract_registry_codes(ESSILOR_JS), {"74", "4d"})
        self.assertEqual(extract_registry_codes("<html>not js</html>"), set())
        self.assertEqual(extract_registry_codes(""), set())

    def test_encode_decode_roundtrip_and_corrupt(self):
        codes = {"ag", "vii", "3ex6odn"}
        token = encode_codes(codes)
        self.assertIsInstance(token, str)
        self.assertEqual(decode_codes(token), codes)
        for bad in ("", None, 123, "not-base64!!", "AAAA"):
            with self.subTest(bad=bad):
                self.assertIsNone(decode_codes(bad))

    def test_collect_candidates_dedupes_by_normalized_code(self):
        articles = [
            {"id": "2", "url": "https://www.eyeopt.co.kr/xe/pal2/2", "date": "2026.12.25",
             "candidates": ["V11", "OT", "v11"]},
            {"id": "1", "url": "https://www.eyeopt.co.kr/xe/pal2/1", "date": "2026.12.22",
             "candidates": ["OT", "ZZ9"]},
        ]
        out = collect_candidates(articles)
        self.assertEqual([(c["key"], c["doc_id"], c["code"]) for c in out],
                         [("vii", "2", "V11"), ("ot", "2", "OT"), ("zz9", "1", "ZZ9")])

    def test_classify_candidates_registered_vs_unregistered(self):
        candidates = collect_candidates([
            {"id": "1", "url": "https://www.eyeopt.co.kr/xe/pal2/1", "date": "2026.12.25",
             "candidates": ["V11", "ZZ9", "DX9"]},
        ])
        registry = extract_registry_codes(MARKINGS_JS)
        registered, unregistered = classify_candidates(candidates, registry)
        self.assertEqual([(c["code"], status) for c, status in registered],
                         [("V11", "registered"), ("DX9", "registered")])
        self.assertEqual([c["code"] for c in unregistered], ["ZZ9"])

    def test_format_candidate_alert_two_lines(self):
        text = format_candidate_alert({"code": "ZZ9", "doc_id": "4156592",
                                       "date": "2026.12.25",
                                       "url": "https://www.eyeopt.co.kr/xe/pal2/4156592"})
        self.assertEqual(len(text.split("\n")), 2)
        self.assertIn("[확인 필요]", text)
        self.assertIn("ZZ9", text)
        self.assertIn("#4156592", text)
        self.assertIn("본문·닉네임·사진 미수집", text)
        missing = format_candidate_alert({"code": "ZZ9", "doc_id": "1", "date": "", "url": ""})
        self.assertIn("날짜 미상", missing)
        self.assertIn("https://www.eyeopt.co.kr/xe/pal2/1", missing)


class MarkDiffModuleTests(unittest.TestCase):
    def setUp(self):
        self.now = 1_800_000_000.0
        self.logs = []
        self.fetcher = FakeFetcher()
        self.module = MarkDiffModule({}, now_fn=lambda: self.now, log=self.logs.append,
                                     fetcher=self.fetcher)
        self.cfg = {
            "enabled": True, "interval_seconds": 21600, "list_url": DEFAULT_LIST_URL,
            "data_urls": [DATA_URL], "allow_hosts": list(DEFAULT_ALLOW_HOSTS),
        }

    # ------------------------------------------------------------------ baseline · 알림
    def test_baseline_first_run_zero_alerts_and_no_registry_fetch(self):
        self.fetcher.queue.append(html_response(make_page([
            make_row("900003", "각인 V11 질문", no="2"),
            make_row("900002", "각인 OT 질문", no="1"),
        ])))
        alerts, state = self.module.check(self.cfg, {})
        self.assertEqual(alerts, [])
        self.assertEqual(state["baseline_done"], True)
        self.assertEqual(state["seen_ids"], ["vii", "ot"])
        self.assertEqual(state["last_fetch_at"], self.now)
        self.assertEqual(self.fetcher.urls(), [DEFAULT_LIST_URL])  # /mark/ 데이터는 안 받음
        blob = json.dumps(state, ensure_ascii=False)
        self.assertNotIn(NICK, blob)
        self.assertNotIn("질문", blob)  # 제목 원문 미보관
        self.assertNotIn("sources", state)

    def test_baseline_alerts_option_classifies_on_first_run(self):
        cfg = dict(self.cfg, baseline_alerts=True)
        self.fetcher.queue.append(html_response(make_page([
            make_row("900010", "각인 V11 OT ZZ9 질문", no="1"),
        ])))
        self.fetcher.queue.append(js_response(MARKINGS_JS, etag='"reg-1"'))
        alerts, state = self.module.check(cfg, {})
        self.assertEqual([a.meta["code"] for a in alerts], ["OT", "ZZ9"])  # V11 은 등재
        self.assertEqual(state["seen_ids"], ["vii"])  # 등재 후보는 즉시 seen
        self.assertEqual(self.fetcher.urls(), [DEFAULT_LIST_URL, DATA_URL])

    def test_new_unregistered_candidate_alert_then_seen_after_sent(self):
        # 1) 첫 실행(baseline)
        self.fetcher.queue.append(html_response(make_page([make_row("900001", "각인 V11 질문")])))
        _, state = self.module.check(self.cfg, {})
        self.assertEqual(state["seen_ids"], ["vii"])
        self.fetcher.calls.clear()

        # 2) 6시간 뒤 새 글 + 새 각인 후보 ZZ9
        self.now += 21600
        rows = [make_row("900020", "각인 ZZ9 문의", date="2026.12.25", no="2"),
                make_row("900001", "각인 V11 질문", no="1")]
        self.fetcher.queue.append(html_response(make_page(rows)))
        self.fetcher.queue.append(js_response(MARKINGS_JS, etag='"reg-1"'))
        alerts, state = self.module.check(self.cfg, state)
        self.assertEqual(len(alerts), 1)
        alert = alerts[0]
        self.assertEqual(alert.key, "mark_diff:zz9")
        self.assertEqual(alert.module, "mark_diff")
        self.assertEqual(alert.meta["code"], "ZZ9")
        self.assertEqual(alert.meta["status"], "unregistered_candidate")
        self.assertEqual(alert.meta["doc_id"], "900020")
        text = alert.text
        self.assertEqual(len(text.split("\n")), 2)
        self.assertIn("[확인 필요]", text)
        self.assertIn("ZZ9", text)
        self.assertIn("#900020", text)
        self.assertIn("2026.12.25", text)
        self.assertIn("https://www.eyeopt.co.kr/xe/pal2/900020", text)
        self.assertNotIn(NICK, text)
        self.assertNotIn("문의", text)  # 제목 원문 미포함
        # 발송 전에는 미등록 후보 키를 seen_ids 에 넣지 않는다(재시도 가능).
        self.assertEqual(state["seen_ids"], ["vii"])
        self.assertEqual(state["registry_count"], 7)
        self.assertEqual(state["sources"][DATA_URL]["etag"], '"reg-1"')
        self.assertEqual(self.fetcher.urls(), [DEFAULT_LIST_URL, DATA_URL])

        self.module.on_alerts_sent(state, alerts)
        self.assertEqual(state["seen_ids"], ["zz9", "vii"])

        # 3) 같은 목록 다시 확인(6시간 뒤) → 새 후보 0 → /mark/ 데이터 재요청 없음
        self.now += 21600
        self.fetcher.calls.clear()
        self.fetcher.queue.append(html_response(make_page(rows)))
        alerts2, state2 = self.module.check(self.cfg, state)
        self.assertEqual(alerts2, [])
        self.assertEqual(self.fetcher.urls(), [DEFAULT_LIST_URL])
        self.assertEqual(state2["seen_ids"], ["zz9", "vii"])

    def test_registered_candidate_alerts_zero_and_is_recorded_seen(self):
        self.fetcher.queue.append(html_response(make_page([make_row("900001", "각인 OT 질문")])))
        _, state = self.module.check(self.cfg, {})  # baseline: seen=[ot]
        self.now += 21600
        self.fetcher.queue.append(html_response(make_page([
            make_row("900030", "각인 DX9 RC1 질문", no="2"),
            make_row("900001", "각인 OT 질문", no="1"),
        ])))
        self.fetcher.queue.append(js_response(MARKINGS_JS))
        # 등재 코드만 있는 경우 alert 0 · 등재 키는 즉시 seen_ids 로
        alerts, new_state = self.module.check(self.cfg, state)
        self.assertEqual(alerts, [])
        self.assertEqual(new_state["seen_ids"], ["dx9", "rci", "ot"])

    def test_normalization_variants_match_registered(self):
        self.fetcher.queue.append(html_response(make_page([make_row("900001", "각인 OT 질문")])))
        _, state = self.module.check(self.cfg, {})
        self.now += 21600
        # 대소문자·공백·0/O 변형("V1I"→vii, "d x 9"→dx9)도 등재로 본다.
        self.fetcher.queue.append(html_response(make_page([
            make_row("900031", "각인 V1I DX9 rc1 질문", no="2"),
            make_row("900001", "각인 OT 질문", no="1"),
        ])))
        self.fetcher.queue.append(js_response(MARKINGS_JS))
        alerts, new_state = self.module.check(self.cfg, state)
        self.assertEqual([a.meta["code"] for a in alerts], [])  # 전부 등재
        self.assertIn("vii", new_state["seen_ids"])
        self.assertIn("dx9", new_state["seen_ids"])
        self.assertIn("rci", new_state["seen_ids"])

    def test_duplicate_code_across_rows_alerts_once(self):
        self.fetcher.queue.append(html_response(make_page([make_row("900001", "각인 OT 질문")])))
        _, state = self.module.check(self.cfg, {})
        self.now += 21600
        self.fetcher.queue.append(html_response(make_page([
            make_row("900041", "각인 ZZ9 문의", no="3"),
            make_row("900040", "zz9 재문의", no="2"),
            make_row("900001", "각인 OT 질문", no="1"),
        ])))
        self.fetcher.queue.append(js_response(MARKINGS_JS))
        alerts, new_state = self.module.check(self.cfg, state)
        self.assertEqual([a.meta["code"] for a in alerts], ["ZZ9"])
        self.assertEqual(new_state["seen_ids"], ["ot"])  # 발송 전이라 아직 [ot]
        # 이미 본 키(대문자 변형 포함)는 후보에서 제외된다.
        self.now += 21600
        self.fetcher.queue.append(html_response(make_page([
            make_row("900042", "ZZ9 또 문의", no="2"),
            make_row("900001", "각인 OT 질문", no="1"),
        ])))
        alerts2, _ = self.module.check(self.cfg, dict(new_state, seen_ids=["ZZ9", "OT"]))
        self.assertEqual(alerts2, [])
        self.assertEqual(len(self.fetcher.calls), 4)  # 목록 GET 만(데이터 재요청 없음)

    def test_max_alerts_per_poll_defers_remainder(self):
        cfg = dict(self.cfg, max_alerts_per_poll=1)
        self.fetcher.queue.append(html_response(make_page([make_row("900001", "각인 OT 질문")])))
        _, state = self.module.check(cfg, {})
        rows = [make_row("900051", "각인 AA1 BB2 문의", no="2"),
                make_row("900001", "각인 OT 질문", no="1")]
        self.now += 21600
        self.fetcher.queue.append(html_response(make_page(rows)))
        self.fetcher.queue.append(js_response(MARKINGS_JS, etag='"reg-1"'))
        alerts, state = self.module.check(cfg, state)
        self.assertEqual([a.meta["code"] for a in alerts], ["AA1"])
        self.module.on_alerts_sent(state, alerts)
        self.assertEqual(state["seen_ids"], ["aai", "ot"])

        self.now += 21600
        self.fetcher.queue.append(html_response(make_page(rows)))
        self.fetcher.queue.append(js_response("", status=304, etag='"reg-1"'))
        alerts2, state2 = self.module.check(cfg, state)
        self.assertEqual([a.meta["code"] for a in alerts2], ["BB2"])
        self.module.on_alerts_sent(state2, alerts2)
        self.assertEqual(state2["seen_ids"], ["bb2", "aai", "ot"])

    def test_seen_ids_capped_to_latest_200(self):
        state = {"baseline_done": True, "seen_ids": [f"k{100000 + i}" for i in range(SEEN_IDS_LIMIT)]}
        self.fetcher.queue.append(html_response(make_page([
            make_row("900061", "각인 ZZ9 문의", no="2"),
            make_row("900060", "각인 OT 질문", no="1"),
        ])))
        self.fetcher.queue.append(js_response(MARKINGS_JS))
        alerts, new_state = self.module.check(self.cfg, state)
        self.assertEqual([a.meta["code"] for a in alerts], ["ZZ9", "OT"])
        self.module.on_alerts_sent(new_state, alerts)
        self.assertEqual(len(new_state["seen_ids"]), SEEN_IDS_LIMIT)
        self.assertEqual(new_state["seen_ids"][0], "zz9")
        self.assertIn("ot", new_state["seen_ids"])
        self.assertIn(normalize_code("k100000"), new_state["seen_ids"])
        self.assertNotIn(normalize_code("k100199"), new_state["seen_ids"])

    def test_alert_text_masks_env_secrets(self):
        from modules.formatting import make_redactor

        token = "123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi"
        module = MarkDiffModule({"S21_TELEGRAM_TOKEN": token}, now_fn=lambda: self.now,
                                fetcher=self.fetcher)
        text = format_candidate_alert(
            {"code": token, "doc_id": "1", "date": "", "url": ""},
            redactor=make_redactor(module.env),
        )
        self.assertNotIn(token, text)
        self.assertIn("***", text)

    # ------------------------------------------------------------------ ETag · 304 · SHA-256
    def test_etag_and_modified_since_sent_and_304_reuses_cached_registry(self):
        self.fetcher.queue.append(html_response(make_page([make_row("900001", "각인 OT 질문")])))
        _, state = self.module.check(self.cfg, {})
        self.now += 21600
        self.fetcher.queue.append(html_response(make_page([
            make_row("900080", "각인 ZZ9 문의", no="2"), make_row("900001", "각인 OT 질문", no="1")])))
        self.fetcher.queue.append(js_response(MARKINGS_JS, etag='"reg-1"',
                                              last_modified="Thu, 24 Dec 2026 10:43:45 GMT"))
        alerts, state = self.module.check(self.cfg, state)
        self.assertEqual([a.meta["code"] for a in alerts], ["ZZ9"])
        self.module.on_alerts_sent(state, alerts)

        # 6시간 뒤 새 후보 QQ1 — 조건부 GET → 304(본문 0) → 캐시된 등재 집합으로 대조
        self.now += 21600
        self.fetcher.calls.clear()
        self.fetcher.queue.append(html_response(make_page([
            make_row("900081", "각인 QQ1 V11 문의", no="3"),
            make_row("900080", "각인 ZZ9 문의", no="2"), make_row("900001", "각인 OT 질문", no="1")])))
        self.fetcher.queue.append(js_response("", status=304, etag='"reg-1"'))
        alerts2, state2 = self.module.check(self.cfg, state)
        self.assertEqual([a.meta["code"] for a in alerts2], ["QQ1"])
        data_call = self.fetcher.calls[-1]
        self.assertEqual(data_call["url"], DATA_URL)
        self.assertEqual(data_call["headers"].get("If-None-Match"), '"reg-1"')
        self.assertEqual(data_call["headers"].get("If-Modified-Since"),
                         "Thu, 24 Dec 2026 10:43:45 GMT")
        self.assertEqual(state2["sources"][DATA_URL]["etag"], '"reg-1"')
        self.assertEqual(state2["registry_count"], 7)

    def test_304_without_cached_registry_refetches_unconditionally(self):
        state = {"baseline_done": True, "seen_ids": ["ot"],
                 "sources": {DATA_URL: {"etag": '"reg-1"'}}}
        self.fetcher.queue.append(html_response(make_page([
            make_row("900090", "각인 ZZ9 문의", no="2"), make_row("900001", "각인 OT 질문", no="1")])))
        self.fetcher.queue.append(js_response("", status=304))
        self.fetcher.queue.append(js_response(MARKINGS_JS, etag='"reg-2"'))
        alerts, new_state = self.module.check(self.cfg, state)
        self.assertEqual([a.meta["code"] for a in alerts], ["ZZ9"])
        data_calls = [c for c in self.fetcher.calls if c["url"] == DATA_URL]
        self.assertEqual(len(data_calls), 2)
        self.assertEqual(data_calls[0]["headers"].get("If-None-Match"), '"reg-1"')
        self.assertNotIn("If-None-Match", data_calls[1]["headers"])
        self.assertEqual(new_state["sources"][DATA_URL]["etag"], '"reg-2"')

    def test_same_sha256_body_reuses_cached_codes_without_reparsing(self):
        self.fetcher.queue.append(html_response(make_page([make_row("900001", "각인 OT 질문")])))
        _, state = self.module.check(self.cfg, {})
        self.now += 21600
        self.fetcher.queue.append(html_response(make_page([
            make_row("900100", "각인 ZZ9 문의", no="2"), make_row("900001", "각인 OT 질문", no="1")])))
        self.fetcher.queue.append(js_response(MARKINGS_JS))  # ETag 없음 → 다음에도 무조건 GET
        alerts, state = self.module.check(self.cfg, state)
        self.assertEqual([a.meta["code"] for a in alerts], ["ZZ9"])
        self.module.on_alerts_sent(state, alerts)
        self.assertEqual(state["sources"][DATA_URL]["sha256"],
                         __import__("hashlib").sha256(MARKINGS_JS.encode("utf-8")).hexdigest())

        self.now += 21600
        self.fetcher.queue.append(html_response(make_page([
            make_row("900101", "각인 QQ1 문의", no="3"),
            make_row("900100", "각인 ZZ9 문의", no="2"), make_row("900001", "각인 OT 질문", no="1")])))
        self.fetcher.queue.append(js_response(MARKINGS_JS))
        with mock.patch("modules.mark_diff.extract_registry_codes",
                        wraps=extract_registry_codes) as parser:
            alerts2, state2 = self.module.check(self.cfg, state)
        self.assertEqual([a.meta["code"] for a in alerts2], ["QQ1"])
        self.assertEqual(parser.call_count, 0)  # 같은 SHA-256 → 재파싱 0회
        self.assertEqual(state2["registry_count"], 7)

    # ------------------------------------------------------------------ 6시간 하한 · 쿨다운
    def test_interval_seconds_clamps_override_to_6h(self):
        self.assertEqual(self.module.interval_seconds(self.cfg, 10), 21600)
        self.assertEqual(self.module.interval_seconds(self.cfg, 21600), 21600)
        self.assertEqual(self.module.interval_seconds(self.cfg, 86400), 86400)
        self.assertEqual(self.module.interval_seconds(self.cfg, None), 21600)
        self.assertEqual(self.module.interval_seconds({"interval_seconds": 600}, None), 21600)

    def test_interval_override_10s_cannot_bypass_6h_cooldown(self):
        from worker import Worker

        with tempfile.TemporaryDirectory() as tmp:
            base = {"poll_slice_seconds": 1, "commands": {"enabled": False},
                    "telegram_commands": {"enabled": False}, "auto_update": {"enabled": False},
                    "modules": {"mark_diff": {"enabled": True, "interval_seconds": 21600,
                                              "data_urls": [DATA_URL],
                                              "allow_hosts": list(DEFAULT_ALLOW_HOSTS)}}}
            transport = self.fetcher_transport()
            w = Worker(base, {}, Path(tmp), transport=transport,
                       now_fn=lambda: self.now, resolver=fakes.public_resolver,
                       log=self.logs.append)
            w.state["interval_overrides"]["mark_diff"] = 10
            self.assertEqual(w.interval_for("mark_diff"), 21600)

            self.queue.append(html_response(make_page([make_row("900001", "각인 OT 질문")])))
            self.assertTrue(w.run_module("mark_diff")["ok"])
            saved = dict(w.state["modules"]["mark_diff"])
            self.assertEqual(saved["seen_ids"], ["ot"])
            self.assertEqual(saved["last_fetch_at"], self.now)
            self.assertEqual([r["url"] for r in transport.requests], [DEFAULT_LIST_URL])

            # 스케줄러: 10초 뒤엔 due 아님 · 21600초 뒤 due
            self.now += 10
            self.assertNotIn("mark_diff", w.due_modules(self.now))
            self.assertIn("mark_diff", w.due_modules(saved["last_fetch_at"] + 21600))

            # 강제 run_module 하드 쿨다운 — 요청 0회 · state 그대로
            r2 = w.run_module("mark_diff")
            self.assertTrue(r2["ok"])
            self.assertEqual(r2["alerts"], 0)
            self.assertEqual(len(transport.requests), 1)
            self.assertEqual(w.state["modules"]["mark_diff"], saved)

            # 21600초 경과 후 정상 목록 GET 1회
            self.now = saved["last_fetch_at"] + 21600
            self.queue.append(html_response(make_page([
                make_row("900002", "각인 ZZ9 문의", no="2"), make_row("900001", "각인 OT 질문", no="1")])))
            self.queue.append(js_response(MARKINGS_JS))
            r3 = w.run_module("mark_diff")
            self.assertTrue(r3["ok"])
            self.assertEqual(r3["alerts"], 1)
            self.assertEqual([r["url"] for r in transport.requests],
                             [DEFAULT_LIST_URL, DEFAULT_LIST_URL, DATA_URL])

    def test_cooldown_keeps_state_and_invalid_last_fetch_at_is_ignored(self):
        self.fetcher.queue.append(html_response(make_page([make_row("900001", "각인 OT 질문")])))
        _, state = self.module.check(self.cfg, {})
        self.now += 21599
        alerts, cool = self.module.check(self.cfg, state)
        self.assertEqual(alerts, [])
        self.assertEqual(cool, state)
        self.assertEqual(len(self.fetcher.calls), 1)
        self.now += 1
        self.fetcher.queue.append(html_response(make_page([make_row("900001", "각인 OT 질문")])))
        alerts2, fresh = self.module.check(self.cfg, dict(state, last_fetch_at="garbage"))
        self.assertEqual(alerts2, [])
        self.assertEqual(len(self.fetcher.calls), 2)
        self.assertEqual(fresh["last_fetch_at"], self.now)

    # ------------------------------------------------------------------ 보안 · 크기 상한 · 오류
    def test_ssrf_blocks_bad_scheme_host_port_and_non_whitelisted_data_url(self):
        for cfg in (
            dict(self.cfg, list_url="http://www.eyeopt.co.kr/xe/pal2"),
            dict(self.cfg, list_url="https://evil.example.com/xe/pal2"),
            dict(self.cfg, list_url="https://www.eyeopt.co.kr:8443/xe/pal2"),
            dict(self.cfg, list_url="https://127.0.0.1/xe/pal2"),
            dict(self.cfg, allow_hosts=["evil.example.com"]),
        ):
            with self.subTest(url=cfg["list_url"]):
                with self.assertRaises(ModuleError) as ctx:
                    self.module.check(cfg, {})
                self.assertIn("ssrf blocked", str(ctx.exception))
        self.assertEqual(self.fetcher.calls, [])

        # 목록은 정상, `/mark/` 데이터 URL 이 허용 호스트 밖이면 거기서 차단(데이터 요청 0회).
        cfg = dict(self.cfg, data_urls=["https://evil.example.com/mark/markings.js"])
        self.fetcher.queue.append(html_response(make_page([
            make_row("900110", "각인 ZZ9 문의", no="2"), make_row("900001", "각인 OT 질문", no="1")])))
        with self.assertRaises(ModuleError) as ctx:
            self.module.check(cfg, {"baseline_done": True, "seen_ids": ["ot"]})
        self.assertIn("ssrf blocked", str(ctx.exception))
        self.assertEqual(self.fetcher.urls(), [DEFAULT_LIST_URL])

        # allow_hosts 에는 있지만 http 스킴인 데이터 URL 도 차단.
        cfg2 = dict(self.cfg, data_urls=["http://narcionv-dev.github.io/kkabi-office/mark/markings.js"])
        self.fetcher.queue.append(html_response(make_page([
            make_row("900110", "각인 ZZ9 문의", no="2"), make_row("900001", "각인 OT 질문", no="1")])))
        with self.assertRaises(ModuleError) as ctx2:
            self.module.check(cfg2, {"baseline_done": True, "seen_ids": ["ot"]})
        self.assertIn("ssrf blocked", str(ctx2.exception))

    def test_private_dns_and_redirect_blocked_via_default_fetcher(self):
        transport = fakes.FakeTransport(self._handler)
        private_module = MarkDiffModule({}, transport=transport, now_fn=lambda: self.now,
                                        log=self.logs.append, resolver=fakes.private_resolver)
        with self.assertRaises(ModuleError) as ctx:
            private_module.check(self.cfg, {})
        self.assertIn("ssrf blocked", str(ctx.exception))
        self.assertEqual(transport.requests, [])

        # 리다이렉트가 허용 호스트 밖으로 나가면 차단
        self.queue = [HttpResponse(302, {"Location": "https://evil.example.com/"}, b"")]
        transport2 = fakes.FakeTransport(self._handler)
        module2 = MarkDiffModule({}, transport=transport2, now_fn=lambda: self.now,
                                 log=self.logs.append, resolver=fakes.public_resolver)
        with self.assertRaises(ModuleError) as ctx2:
            module2.check(self.cfg, {})
        self.assertIn("ssrf blocked", str(ctx2.exception))
        self.assertEqual(len(transport2.requests), 1)

    def _handler(self, method, url, headers, body, timeout):
        if not self.queue:
            raise AssertionError("no queued response")
        item = self.queue.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def fetcher_transport(self):
        self.queue = []
        return fakes.FakeTransport(self._handler)

    def test_response_size_cap(self):
        self.assertEqual(load_module_config({})["max_response_bytes"], 8 * 1024 * 1024)
        self.assertEqual(MAX_RESPONSE_BYTES_LIMIT, 8 * 1024 * 1024)

        cfg = dict(self.cfg, max_response_bytes=1024)
        self.fetcher.queue.append(html_response("x" * 2048))
        with self.assertRaises(ModuleError) as ctx:
            self.module.check(cfg, {})
        self.assertIn("response larger than allowed", str(ctx.exception))

        # `/mark/` 데이터도 상한 초과면 거부
        self.now += 21600
        self.fetcher.queue.append(html_response(make_page([
            make_row("900120", "각인 ZZ9 문의", no="2"), make_row("900001", "각인 OT 질문", no="1")])))
        self.fetcher.queue.append(js_response("y" * 2048))
        with self.assertRaises(ModuleError) as ctx2:
            self.module.check(cfg, {"baseline_done": True, "seen_ids": ["ot"]})
        self.assertIn("response larger than allowed", str(ctx2.exception))

        # 기본 fetcher(FakeTransport 경유)에서도 follow_safe_request 가 크기 초과를 막는다.
        transport = fakes.FakeTransport(self._handler)
        self.queue = [html_response("z" * 4096)]
        module3 = MarkDiffModule({}, transport=transport, now_fn=lambda: self.now,
                                 log=self.logs.append, resolver=fakes.public_resolver)
        with self.assertRaises(ModuleError) as ctx3:
            module3.check(dict(self.cfg, max_response_bytes=1024), {})
        self.assertIn("network error", str(ctx3.exception))

    def test_http_error_network_error_and_bad_registry(self):
        self.fetcher.queue.append(HttpResponse(500, {}, "server error"))
        with self.assertRaises(ModuleError) as ctx:
            self.module.check(self.cfg, {})
        self.assertIn("HTTP 500", str(ctx.exception))
        self.assertEqual(len(self.fetcher.calls), 1)  # 재시도 없음

        self.now += 21600
        self.fetcher.queue.append(TimeoutError("simulated timeout"))
        with self.assertRaises(ModuleError) as ctx2:
            self.module.check(self.cfg, {})
        self.assertIn("request failed: TimeoutError", str(ctx2.exception))

        # 기본 fetcher 경유: NetworkError → "network error (...)"
        self.queue = [TimeoutError("simulated timeout")]
        transport = fakes.FakeTransport(self._handler)
        module2 = MarkDiffModule({}, transport=transport, now_fn=lambda: self.now,
                                 log=self.logs.append, resolver=fakes.public_resolver)
        with self.assertRaises(ModuleError) as ctx3:
            module2.check(self.cfg, {})
        self.assertIn("network error", str(ctx3.exception))

        # `/mark/` 데이터가 코드 하나도 안 나오면 오류
        self.now += 21600
        self.fetcher.queue.append(html_response(make_page([
            make_row("900130", "각인 ZZ9 문의", no="2"), make_row("900001", "각인 OT 질문", no="1")])))
        self.fetcher.queue.append(js_response('window.OPTICIAN_MARKINGS_KR={"r":[]};'))
        with self.assertRaises(ModuleError) as ctx4:
            self.module.check(self.cfg, {"baseline_done": True, "seen_ids": ["ot"]})
        self.assertIn("no mark codes parsed", str(ctx4.exception))

    def test_empty_or_unparsable_page_raises_without_mutating_state(self):
        prev = {"seen_ids": ["ot"], "baseline_done": True}
        for html in (make_page([]), "<html><body>layout changed</body></html>"):
            self.fetcher.queue.append(html_response(html))
            with self.assertRaises(ModuleError) as ctx:
                self.module.check(self.cfg, prev)
            self.assertIn("no article rows parsed", str(ctx.exception))
        self.assertEqual(prev, {"seen_ids": ["ot"], "baseline_done": True})

    def test_fetch_failure_keeps_existing_state_and_logs_error(self):
        prev = {"baseline_done": True, "seen_ids": ["ot"], "last_fetch_at": self.now - 21600}
        self.fetcher.queue.append(HttpResponse(404, {}, "gone"))
        with self.assertRaises(ModuleError):
            self.module.check(self.cfg, prev)
        self.assertTrue(any("[ERROR] mark_diff" in line for line in self.logs))
        self.assertEqual(prev["seen_ids"], ["ot"])


class MarkDiffWorkerIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.now = 1_800_000_000.0
        self.logs = []
        self.queue = []
        self.transport = fakes.FakeTransport(self._handler)

    def _handler(self, method, url, headers, body, timeout):
        if not self.queue:
            raise AssertionError("no queued response")
        item = self.queue.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def _worker(self, base_dir, modules):
        from worker import Worker
        base = {"poll_slice_seconds": 1, "commands": {"enabled": False},
                "telegram_commands": {"enabled": False}, "auto_update": {"enabled": False},
                "modules": modules}
        return Worker(base, {}, Path(base_dir), transport=self.transport,
                      now_fn=lambda: self.now, resolver=fakes.public_resolver,
                      log=self.logs.append)

    def test_worker_registration_and_enable_rule(self):
        with tempfile.TemporaryDirectory() as tmp:
            w_off = self._worker(tmp, {"mark_diff": {"enabled": False, "interval_seconds": 21600}})
            self.assertIn("mark_diff", w_off.modules)
            self.assertNotIn("mark_diff", w_off.enabled_module_names())

            w_on = self._worker(tmp, {"mark_diff": {"enabled": True, "interval_seconds": 21600}})
            self.assertIn("mark_diff", w_on.enabled_module_names())
            self.queue.append(html_response(make_page([make_row("900001", "각인 OT 질문")])))
            result = w_on.run_module("mark_diff")
            self.assertTrue(result["ok"])
            self.assertEqual(result["alerts"], 0)
            self.assertEqual(w_on.state["modules"]["mark_diff"]["seen_ids"], ["ot"])
            self.assertEqual(w_on.state["modules"]["mark_diff"]["last_fetch_at"], self.now)
            self.assertEqual(len(self.transport.requests), 1)
            self.assertEqual(self.transport.requests[0]["url"], DEFAULT_LIST_URL)

    def test_toggle_mark_diff_on_off_via_telegram_command(self):
        with tempfile.TemporaryDirectory() as tmp:
            w = self._worker(tmp, {"mark_diff": {"enabled": False, "interval_seconds": 21600}})
            handlers = w._bot_dispatchers()
            self.assertNotIn("mark_diff", w.enabled_module_names())
            reply = handlers["toggle"]("mark_diff on")
            self.assertEqual(reply, "mark_diff: 켜짐")
            self.assertIn("mark_diff", w.enabled_module_names())
            reply_off = handlers["toggle"]("mark_diff off")
            self.assertEqual(reply_off, "mark_diff: 꺼짐")
            self.assertNotIn("mark_diff", w.enabled_module_names())
            self.assertIn("사용법", handlers["toggle"]("mark_diff"))

    def test_cli_once_does_not_touch_live_worker_lock(self):
        import worker as worker_mod

        live_lock = worker_mod.lock_path_for(WORKER_DIR)
        before = live_lock.stat().st_mtime_ns if live_lock.exists() else None
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg_path = tmp_path / "config.json"
            modules = {name: {"enabled": False} for name in (
                "github_watcher", "ddalkak_watcher", "notion_watcher", "site_health",
                "web_qa", "junior_news", "gitbap_digest", "rate_watch", "mark_watch",
                "mark_diff", "kakao_place", "worker_health")}
            cfg_path.write_text(json.dumps({"modules": modules, "commands": {"enabled": False},
                                            "telegram_commands": {"enabled": False}}), encoding="utf-8")
            env_path = tmp_path / ".env"
            env_path.write_text("", encoding="utf-8")
            os.chmod(env_path, 0o600)
            state_path = tmp_path / "state.json"
            state_path.write_text(json.dumps({"version": 2, "modules": {}}), encoding="utf-8")
            tmp_lock = tmp_path / "worker.lock"
            with mock.patch.object(worker_mod, "lock_path_for", return_value=tmp_lock):
                with contextlib.redirect_stdout(io.StringIO()):
                    rc = worker_mod.main(["--config", str(cfg_path), "--env", str(env_path),
                                          "--state", str(state_path), "--once"])
            self.assertEqual(rc, 0)
            self.assertTrue(tmp_lock.exists())
        after = live_lock.stat().st_mtime_ns if live_lock.exists() else None
        self.assertEqual(before, after)  # 라이브 worker.lock 은 만들지도 건드리지도 않는다


if __name__ == "__main__":
    unittest.main()

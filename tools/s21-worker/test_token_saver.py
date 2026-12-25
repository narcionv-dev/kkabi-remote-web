"""PR-T3 테스트 — 2줄 고정 포맷 · 코드포인트 안전 절단 · 비밀값 마스킹 · 안정 dedupe_key · unchanged 억제."""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

import fakes
from modules import ddalkak_watcher as dd
from modules import formatting as fmt
from modules import github_watcher as gh
from modules import notion_watcher as nt
from modules.base import Alert, BaseModule, ModuleConfigError, ModuleMetadata
from modules.site_health import SiteHealthModule
import worker as worker_mod
from worker import Worker

NOW = 1_800_000_000.0  # 2027-01-15 08:00 UTC
KST_NOW = dd.to_kst_now(NOW)
TOKEN = "123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi"
CHAT = "777001"
SECRETS = [
    "ghp_supersecrettoken1234567890",
    "github_pat_11ABCDEF0123456789_secretvalue",
    "sk-testsecretkey0123456789abcdef",
    "AIzaSyDUMMYsyntheticKey0123456789",
    "secret_abcdefghijklmnopqrstuvwxyz",
    "Bearer SYNTHETIC_TOKEN_1234567890",
    "Authorization: Bearer abcdef123456",
    "bot123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi",
    "https://example.com/x?token=SUPERSECRET123456",
    "password=hunter2",
]


def make_event(eid="e1", **overrides):
    base = {
        "id": eid,
        "title": f"이벤트 {eid} 신청하고 커피 받아가세요",
        "host": {"name": "주최자"},
        "endsAt": "2027-01-20",
        "endsAtTime": "18:00",
        "daysLeft": 5,
        "requires": {"login": False, "identityVerification": False, "captcha": False,
                     "snsAccount": False, "appInstall": False},
        "prizes": [{"name": "커피 기프티콘", "winners": 10}],
        "entryType": "survey",
        "channel": "naver_form",
        "eligibility": "누구나",
        "piiFields": ["이름", "전화번호"],
        "page": f"https://ddalkak.work/events/{eid}",
        "oneClick": False,
    }
    base.update(overrides)
    return base


def make_events_30():
    entry_types = ["survey", "comment", "quiz", "follow"]
    channels = ["naver_form", "google_form", "homepage"]
    hosts = ["스타벅스코리아", "배달의민족", "올리브영", "무신사", "CU편의점", "GS25"]
    prizes = [
        [{"name": "아메리카노 Tall 기프티콘", "winners": 100}],
        [{"name": "치킨 브랜드 1만원권", "winners": 20}],
        [{"name": "올리브영 5천원 상품권", "winners": 50}],
        [{"name": "CU 모바일 상품권 3천원", "winners": 30}],
    ]
    events = []
    for i in range(1, 31):
        events.append(make_event(
            f"ev{i:03d}",
            title=f"이벤트 {i:02d} — {hosts[i % len(hosts)]} 신청하고 경품 받아가세요",
            host={"name": hosts[i % len(hosts)]},
            endsAt=(datetime(2027, 1, 15, tzinfo=timezone.utc) + timedelta(days=i)).strftime("%Y-%m-%d"),
            daysLeft=i,
            entryType=entry_types[i % len(entry_types)],
            channel=channels[i % len(channels)],
            prizes=prizes[i % len(prizes)],
            piiFields=["이름", "전화번호", "이메일"],
        ))
    return events


class FeedWorld:
    def __init__(self, events):
        self.events = events

    def handler(self, method, url, headers, body, timeout):
        return fakes.json_response({"name": "ddalkak", "asOf": "2026-12-25",
                                    "count": len(self.events), "events": self.events})


class FormattingHelperTests(unittest.TestCase):
    def test_normalize_format_mode(self):
        self.assertEqual(fmt.normalize_format_mode(None), "default")
        self.assertEqual(fmt.normalize_format_mode("default"), "default")
        for value in ("compact", "COMPACT", "digest_2line", "2line", "two_line"):
            self.assertEqual(fmt.normalize_format_mode(value), "compact")
        with self.assertRaises(ValueError):
            fmt.normalize_format_mode("ultra")

    def test_truncate_codepoints_ascii_korean_japanese_chinese(self):
        self.assertEqual(fmt.truncate_codepoints("abcdef", 4), "abc…")
        self.assertEqual(fmt.truncate_codepoints("가나다라마", 4), "가나다…")
        self.assertEqual(fmt.truncate_codepoints("日本語テスト", 4), "日本語…")
        self.assertEqual(fmt.truncate_codepoints("中文测试字符串", 4), "中文测…")
        self.assertEqual(fmt.truncate_codepoints("", 4), "")
        self.assertEqual(fmt.truncate_codepoints("abc", 10), "abc")
        self.assertEqual(fmt.truncate_codepoints("abc", 0), "")

    def test_truncate_codepoints_emoji_and_grapheme_safe(self):
        # 서로게이트 페어(emoji) 반쪽 자르기 없음
        out = fmt.truncate_codepoints("🙂🙂🙂🙂", 3)
        self.assertEqual(out, "🙂🙂…")  # 코드포인트 기준 3개(이모지 2 + 말줄임 1)
        self.assertLessEqual(len(out), 3)
        # ZWJ 가족 이모지: 경계가 ZWJ 로 끝나거나 ZWJ 뒤를 자르지 않는다
        family = "👨\u200d👩\u200d👧\u200d👦"
        for limit in range(1, len(family) + 1):
            cut = fmt.truncate_codepoints(family, limit)
            self.assertLessEqual(len(cut), limit)
            self.assertFalse(cut.endswith("\u200d"), (limit, cut))
            self.assertNotIn("\ufffd", cut)
            cut.encode("utf-8")  # 인코딩 가능해야 한다
        self.assertEqual(fmt.truncate_codepoints(family, len(family)), family)
        # 국기(지역표시자 쌍) 반쪽 자르기 없음
        flags = "🇰🇷🇯🇵"
        self.assertEqual(fmt.truncate_codepoints(flags, 3), "🇰🇷…")
        for limit in range(1, len(flags) + 1):
            cut = fmt.truncate_codepoints(flags, limit)
            self.assertLessEqual(len(cut), limit)  # 코드포인트 기준
            cut.encode("utf-8")
        # 조합문자(악센트)를 떼어놓지 않는다
        combining = "e\u0301e\u0301"
        cut = fmt.truncate_codepoints(combining, 3)
        self.assertEqual(cut, "e\u0301…")
        # 고아 서로게이트는 치환되고 인코딩 가능
        broken = "a\ud800b"
        safe = fmt.truncate_codepoints(broken, 10)
        self.assertNotIn("\ud800", safe)
        safe.encode("utf-8")

    def test_truncate_utf16_respects_telegram_limit(self):
        text = "🙂" * 5
        out = fmt.truncate_utf16(text, 5)
        self.assertLessEqual(fmt.telegram_len(out), 5)
        self.assertTrue(out.endswith("…"))
        korean = "가" * 20
        self.assertLessEqual(fmt.telegram_len(fmt.truncate_utf16(korean, 10)), 10)

    def test_two_line_alert_exactly_two_lines(self):
        text = fmt.two_line_alert("🚨 DOWN", "option-pro", "연속 실패 2회\n· HTTP 503",
                                  "https://a.example/x", {"event": "down", "latency_ms": 12.3})
        self.assertEqual(text.count("\n"), 1)
        line1, line2 = text.split("\n")
        self.assertEqual(line1, "[🚨 DOWN] option-pro — 연속 실패 2회 · HTTP 503")
        self.assertEqual(line2, "https://a.example/x | event=down latency_ms=12.3")
        # 링크 없이도 2줄, 빈 값은 생략
        text2 = fmt.two_line_alert("STATE", "t", "", "", {"a": 1, "b": None, "c": ""})
        self.assertEqual(text2, "[STATE] t\na=1")
        text3 = fmt.two_line_alert("STATE", "t")
        self.assertEqual(text3.count("\n"), 1)
        self.assertTrue(text3.endswith("\n-"))
        # 긴 입력은 줄별 상한으로 UTF-16 안전 절단
        long_text = fmt.two_line_alert("X", "y" * 500, "z" * 500, "https://a.example/" + "q" * 500)
        self.assertEqual(long_text.count("\n"), 1)
        for line in long_text.split("\n"):
            self.assertLessEqual(fmt.telegram_len(line), 260)

    def test_mask_secrets(self):
        redactor = fmt.make_redactor({"GITHUB_TOKEN": SECRETS[0], "LLM_API_KEY": SECRETS[2]})
        for secret in SECRETS:
            masked = fmt.mask_secrets(f"값: {secret} 끝", redactor=redactor)
            for piece in secret.split():
                if piece not in ("Bearer", "Authorization:", "https://example.com/x?token=SUPERSECRET123456"):
                    if len(piece) >= 12:
                        self.assertNotIn(piece, masked, (secret, masked))
            self.assertIn("***", masked)
        self.assertEqual(fmt.mask_secrets("평범한 문장입니다", redactor=redactor), "평범한 문장입니다")

    def test_stable_state_hash_ignores_volatile_keys(self):
        a = {"updated_at": 1, "last_checked_at": 1, "last_latency_ms": 1.0, "last_ok_at": 1,
             "targets": {"x": {"last_status": 200, "consecutive_failures": 0}}}
        b = {"updated_at": 2, "last_checked_at": 2, "last_latency_ms": 9.9, "last_ok_at": 2,
             "targets": {"x": {"last_status": 200, "consecutive_failures": 0}}}
        self.assertEqual(fmt.stable_state_hash(a), fmt.stable_state_hash(b))
        c = {"updated_at": 2, "targets": {"x": {"last_status": 503, "consecutive_failures": 1}}}
        self.assertNotEqual(fmt.stable_state_hash(a), fmt.stable_state_hash(c))

    def test_alerts_hash_and_prune_cache(self):
        a1 = [Alert("k1", "t1"), Alert("k2", "t2")]
        a2 = [Alert("k1", "t1"), Alert("k2", "t2")]
        a3 = [Alert("k1", "t1-changed")]
        self.assertEqual(fmt.alerts_hash(a1), fmt.alerts_hash(a2))
        self.assertNotEqual(fmt.alerts_hash(a1), fmt.alerts_hash(a3))
        cache = {"old": 100.0, "mid": 150.0, "new": 190.0}
        removed = fmt.prune_cache(cache, 200.0, ttl_seconds=60)
        self.assertEqual(set(cache), {"mid", "new"})
        self.assertEqual(removed, 1)
        removed = fmt.prune_cache(cache, 200.0, max_entries=1)
        self.assertEqual(set(cache), {"new"})
        self.assertEqual(removed, 1)


class SiteHealthStableKeyTests(unittest.TestCase):
    def setUp(self):
        self.clock = {"t": NOW}
        self.status = {"code": 503}
        self.url = "https://narcion-spec.github.io/option-pro/"

        def handler(method, url, headers, body, timeout):
            return fakes.json_response("x", status=self.status["code"])

        self.transport = fakes.FakeTransport(handler)
        self.module = SiteHealthModule({}, transport=self.transport, now_fn=lambda: self.clock["t"],
                                       log=lambda m: None, resolver=fakes.public_resolver)
        self.cfg = {"enabled": True, "targets": [{"name": "option-pro", "url": self.url}],
                    "allow_hosts": ["narcion-spec.github.io"], "failure_threshold": 2}

    def test_same_down_10_polls_no_duplicate_and_stable_key(self):
        alerts_all = []
        state = {}
        for _ in range(10):
            alerts, state = self.module.check(self.cfg, state)
            alerts_all.extend(alerts)
            self.clock["t"] += 300
        self.assertEqual(len(alerts_all), 1)  # 중복 0건 (10회 중 1건)
        key = alerts_all[0].key
        bucket = int(NOW // 3600)
        self.assertEqual(key, f"site_health:option-pro:down:{bucket}")
        self.assertNotIn(str(int(NOW + 300)), key)  # now_ts 원값이 키에 들어가지 않는다
        self.assertEqual(state["targets"]["option-pro"]["consecutive_failures"], 10)

    def test_down_key_stable_across_state_reset_within_bucket(self):
        cfg = dict(self.cfg, failure_threshold=1)
        keys = []
        for i in range(10):
            self.clock["t"] = NOW + i * 300
            alerts, _ = self.module.check(cfg, {})  # 상태 유실 가정
            keys.extend(a.key for a in alerts)
        self.assertEqual(len(keys), 10)
        self.assertEqual(len(set(keys)), 1)  # 같은 시간 버킷 → 같은 키

    def test_recovery_alert_once_with_episode_key(self):
        alerts, state = self.module.check(self.cfg, {})
        self.assertEqual(alerts, [])
        alerts, state = self.module.check(self.cfg, state)
        self.assertEqual(len(alerts), 1)
        down_since = state["targets"]["option-pro"]["down_since"]
        self.assertEqual(down_since, int(NOW))
        self.clock["t"] += 900
        self.status["code"] = 200
        rec, state = self.module.check(self.cfg, state)
        self.assertEqual(len(rec), 1)
        # 복구 키는 현재 시각(1800000900)이 아니라 장애 시작(down_since)을 revision 으로 쓴다
        self.assertEqual(rec[0].key, f"site_health:option-pro:recovered:{down_since}")
        self.assertNotIn(str(int(self.clock["t"])), rec[0].key)
        self.assertFalse(state["targets"]["option-pro"]["down_alerted"])
        # 복구 후 다시 정상 → 추가 알림 0
        self.clock["t"] += 300
        again, state = self.module.check(self.cfg, state)
        self.assertEqual(again, [])

    def test_default_format_backward_compatible(self):
        alerts, state = self.module.check(self.cfg, {})
        self.assertEqual(alerts, [])
        alerts, state = self.module.check(self.cfg, state)
        self.assertEqual(alerts[0].key, f"site_health:option-pro:down:{int(NOW // 3600)}")
        self.assertTrue(alerts[0].text.startswith("🚨 사이트 장애 감지"))
        self.assertIn("연속 실패 2회", alerts[0].text)
        self.assertIn("HTTP 503", alerts[0].text)

    def test_compact_two_line_format_and_secret_masking(self):
        cfg = dict(self.cfg, format_mode="compact",
                   targets=[{"name": "option-pro",
                             "url": self.url + "?token=SUPERSECRETTOKEN123456"}])
        alerts, state = self.module.check(cfg, {})
        self.assertEqual(alerts, [])
        alerts, state = self.module.check(cfg, state)
        text = alerts[0].text
        self.assertEqual(text.count("\n"), 1)
        line1, line2 = text.split("\n")
        self.assertTrue(line1.startswith("[🚨 DOWN] option-pro — 연속 실패 2회 · HTTP 503"))
        self.assertIn("event=down", line2)
        self.assertIn("latency_ms=", line2)
        self.assertNotIn("SUPERSECRETTOKEN123456", text)
        self.assertIn("***", line2)
        self.status["code"] = 200
        self.clock["t"] += 300
        rec, _ = self.module.check(cfg, state)
        self.assertEqual(rec[0].text.count("\n"), 1)
        self.assertTrue(rec[0].text.startswith("[✅ RECOVERED] option-pro — HTTP 200"))

    def test_invalid_format_mode_rejected(self):
        with self.assertRaises(ModuleConfigError):
            self.module.check(dict(self.cfg, format_mode="fancy"), {})
        with self.assertRaises(ModuleConfigError):
            self.module.check(dict(self.cfg, dedupe_bucket_seconds=10), {})


class DdalkakCompactTests(unittest.TestCase):
    def setUp(self):
        self.world = FeedWorld([make_event("e1"), make_event("e2")])
        self.transport = fakes.FakeTransport(self.world.handler)
        self.module = dd.DdalkakWatcherModule(
            {}, transport=self.transport, now_fn=lambda: NOW,
            log=lambda m: None, resolver=fakes.public_resolver,
        )

    def test_compact_alert_two_lines_and_shorter_than_default(self):
        ev = make_event("e1")
        default_text = dd.format_event_alert(ev, KST_NOW)
        compact_text = dd.format_event_alert(ev, KST_NOW, format_mode="compact")
        self.assertEqual(compact_text.count("\n"), 1)
        line1, line2 = compact_text.split("\n")
        self.assertTrue(line1.startswith("[🔔 새 이벤트] 주최자"))
        self.assertIn("이벤트 e1", line1)
        self.assertIn("https://ddalkak.work/events/e1", line2)
        self.assertIn("|", line2)
        for token in ("마감=", "경품=", "방식=", "조건=", "대상=", "입력="):
            self.assertIn(token, line2)
        self.assertLess(len(compact_text), len(default_text))
        self.assertGreater(default_text.count("\n"), 2)  # 기본 포맷은 그대로 여러 줄

    def test_module_check_uses_compact_format_mode(self):
        cfg = {"enabled": True, "interval_seconds": 1800, "format_mode": "compact"}
        alerts, _ = self.module.check(cfg, {})
        self.assertEqual(len(alerts), 2)
        for alert in alerts:
            self.assertEqual(alert.text.count("\n"), 1)
            self.assertTrue(alert.text.startswith("[🔔 새 이벤트]"))

    def test_digest_30_compact_single_message(self):
        events = make_events_30()
        before = dd.build_digest_messages(events, total=30, meta={"asOf": "2026-12-25"},
                                          now_kst=KST_NOW, limit=4096, max_events=30)
        after = dd.build_digest_messages(events, total=30, meta={"asOf": "2026-12-25"},
                                         now_kst=KST_NOW, limit=4096, max_events=30,
                                         format_mode="compact")
        self.assertGreaterEqual(len(before), 2)  # 기존: 텔레그램 2메시지
        self.assertEqual(len(after), 1)  # compact: 1메시지
        self.assertLessEqual(dd.telegram_len(after[0]), 4096)
        before_chars = sum(len(m) for m in before)
        self.assertLess(len(after[0]), before_chars * 0.5)
        self.assertIn("유형: ", after[0])
        self.assertIn("… 외 15건", after[0])
        self.assertEqual(after[0].count("\n"), 1 + 15 + 1)  # 헤더 2줄 + 15건 + 꼬리

    def test_compact_digest_budget_drops_items_and_stays_one_message(self):
        long_events = [make_event(f"e{i}", title="가" * 120, host={"name": "주" * 40},
                                  prizes=[{"name": "경" * 100, "winners": 1}]) for i in range(60)]
        messages = dd.build_digest_messages(long_events, total=60, meta={"asOf": "2026-12-25"},
                                            now_kst=KST_NOW, limit=4096, max_events=100,
                                            format_mode="compact", max_items=100)
        self.assertEqual(len(messages), 1)
        self.assertLessEqual(dd.telegram_len(messages[0]), 4096)
        self.assertIn("… 외 ", messages[0])  # 예산 초과분은 상위 N건 + `… 외 M건`으로 접힌다
        self.assertLess(messages[0].count("\n"), 40)

    def test_digest_command_uses_compact_when_configured(self):
        messages = self.module.digest({"format_mode": "compact"})
        self.assertEqual(len(messages), 1)
        self.assertIn("딸깍 요약", messages[0])
        default_messages = self.module.digest({})
        self.assertIn("딸깍 이벤트 요약", default_messages[0])

    def test_compact_alert_emoji_truncation_safe(self):
        family = "👨\u200d👩\u200d👧\u200d👦"
        ev = make_event("e9", title=family * 30, host={"name": family * 10},
                        prizes=[{"name": family * 20, "winners": 5}],
                        eligibility="가" * 200)
        text = dd.format_event_alert(ev, KST_NOW, format_mode="compact")
        self.assertEqual(text.count("\n"), 1)
        text.encode("utf-8")
        for line in text.split("\n"):
            self.assertFalse(line.endswith("\u200d"))
            self.assertNotIn("\ufffd", line)

    def test_compact_alert_masks_secrets(self):
        ev = make_event("e10", title=f"토큰 {SECRETS[0]} 이벤트",
                        page="https://ddalkak.work/events/e10?token=SUPERSECRET123456")
        text = dd.format_event_alert(ev, KST_NOW, format_mode="compact")
        self.assertNotIn(SECRETS[0], text)
        self.assertNotIn("SUPERSECRET123456", text)
        self.assertIn("***", text)

    def test_invalid_format_mode_rejected(self):
        with self.assertRaises(ModuleConfigError):
            self.module.check({"enabled": True, "format_mode": "fancy"}, {})


class GitHubCompactTests(unittest.TestCase):
    def setUp(self):
        self.display = "kkabi-remote-web"
        self.full = "narcionv-dev/kkabi-remote-web"
        self.commit = {"sha": "1" * 40, "short_sha": "1111111", "message": "feat: add thing",
                       "date": "2026-12-25T02:00:00Z",
                       "url": f"https://github.com/{self.full}/commit/{'1' * 40}"}
        self.pr = {"number": 28, "title": "feat(batch): add opt-in summary",
                   "state": "closed", "merged": True, "merge_commit_sha": "366880782e3488d95401db008c90f69caaca2e0e",
                   "updated_at": "t", "head_sha": "b2db3748", "user": "narcion-spec",
                   "url": f"https://github.com/{self.full}/pull/28", "draft": False}
        self.run = {"id": 42, "name": "CI", "status": "completed", "conclusion": "failure",
                    "head_sha": "b2db3748", "head_branch": "feat/x",
                    "url": f"https://github.com/{self.full}/actions/runs/42"}

    def test_commit_alert_compact_two_lines(self):
        default_alert = gh.build_commit_alert(self.display, self.full, "main", self.commit)
        alert = gh.build_commit_alert(self.display, self.full, "main", self.commit,
                                      format_mode="compact")
        self.assertGreater(default_alert.text.count("\n"), 1)
        self.assertEqual(alert.text.count("\n"), 1)
        line1, line2 = alert.text.split("\n")
        self.assertTrue(line1.startswith(f"[NEW COMMIT] {self.display} — 1111111 feat: add thing"))
        self.assertIn(self.commit["url"], line2)
        self.assertIn("branch=main", line2)
        self.assertEqual(alert.key, default_alert.key)

    def test_pr_alert_compact_and_default(self):
        default_alert = gh.build_pr_alert(self.display, self.full, "merged", self.pr)
        alert = gh.build_pr_alert(self.display, self.full, "merged", self.pr,
                                  format_mode="compact")
        self.assertIn("PR MERGED", default_alert.text)
        self.assertEqual(alert.text.count("\n"), 1)
        line1, line2 = alert.text.split("\n")
        self.assertTrue(line1.startswith("[PR MERGED] kkabi-remote-web — #28"))
        self.assertIn("state=CLOSED", line2)
        self.assertIn("merge=3668807", line2)
        self.assertEqual(alert.key, default_alert.key)

    def test_ci_alert_compact(self):
        alert = gh.build_ci_alert(self.display, self.full, self.run, KST_NOW.astimezone(gh.KST),
                                  format_mode="compact")
        self.assertEqual(alert.text.count("\n"), 1)
        line1, line2 = alert.text.split("\n")
        self.assertTrue(line1.startswith("[CI FAILED] kkabi-remote-web — CI @feat/x"))
        self.assertIn("run=42", line2)
        self.assertIn("conclusion=failure", line2)
        self.assertIn("time=17:00KST", line2)

    def test_compact_masks_secret_in_message(self):
        commit = dict(self.commit, message=f"oops {SECRETS[0]} leaked")
        alert = gh.build_commit_alert(self.display, self.full, "main", commit,
                                      format_mode="compact")
        self.assertNotIn(SECRETS[0], alert.text)
        self.assertIn("***", alert.text)

    def test_module_check_with_compact_mode_and_invalid_mode(self):
        calls = {"n": 0}

        def handler(method, url, headers, body, timeout):
            if "/commits/" in url:
                sha = "1" * 40 if calls["n"] == 0 else "2" * 40
                return fakes.json_response({"sha": sha, "html_url": "u",
                                            "commit": {"message": "msg", "author": {"date": "d"}}})
            if "/pulls" in url:
                return fakes.json_response([])
            if "/actions/runs" in url:
                return fakes.json_response({"workflow_runs": []})
            return fakes.json_response({}, status=404)

        mod = gh.GitHubWatcherModule({"GITHUB_TOKEN": "ghp_testtoken0123456789"},
                                     transport=fakes.FakeTransport(handler),
                                     now_fn=lambda: NOW, log=lambda m: None)
        cfg = {"enabled": True, "repos": ["o/r"], "format_mode": "compact"}
        _, state = mod.check(cfg, {})
        calls["n"] = 1
        alerts, _ = mod.check(cfg, state)
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0].text.count("\n"), 1)
        self.assertTrue(alerts[0].text.startswith("[NEW COMMIT]"))
        with self.assertRaises(ModuleConfigError):
            mod.check(dict(cfg, format_mode="fancy"), state)


PAGE_ID = "440000b883c88195b102e8a98f441819"


class NotionCompactTests(unittest.TestCase):
    def _module(self, world):
        def handler(method, url, headers, body, timeout):
            if "/v1/pages/" in url:
                return fakes.json_response(world["page"])
            if "/v1/comments" in url:
                return fakes.json_response({"results": world["comments"], "has_more": False})
            return fakes.json_response({"message": "not found"}, status=404)

        return nt.NotionWatcherModule({"NOTION_TOKEN": "secret_abcdefghijklmnopqrstuvwxyz"},
                                      transport=fakes.FakeTransport(handler), now_fn=lambda: NOW,
                                      log=lambda m: None)

    def test_page_edit_and_comment_compact(self):
        world = {"page": {"id": PAGE_ID, "last_edited_time": "2026-12-25T00:00:00.000Z",
                          "properties": {"Name": {"type": "title",
                                                  "title": [{"plain_text": "S21 페이지"}]}}},
                 "comments": []}
        mod = self._module(world)
        cfg = {"enabled": True, "page_ids": [PAGE_ID], "format_mode": "compact"}
        _, state = mod.check(cfg, {})
        world["page"]["last_edited_time"] = "2026-12-25T01:00:00.000Z"
        alerts, state = mod.check(cfg, state)
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0].text.count("\n"), 1)
        self.assertTrue(alerts[0].text.startswith("[📝 PAGE EDIT] S21 페이지"))
        self.assertIn("last_edited=2026-12-25T01:00:00.000Z", alerts[0].text)
        mod.on_alerts_sent(state, alerts)
        world["comments"] = [{"id": "c1",
                              "rich_text": [{"plain_text": f"댓글 {SECRETS[2]} 확인해줘"}],
                              "created_by": {"name": "까바"}}]
        alerts, state = mod.check(cfg, state)
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0].text.count("\n"), 1)
        line1, line2 = alerts[0].text.split("\n")
        self.assertTrue(line1.startswith("[💬 COMMENT] S21 페이지 — 까바:"))
        self.assertIn("comment=c1", line2)
        self.assertNotIn(SECRETS[2], alerts[0].text)
        self.assertIn("***", line1)

    def test_default_notion_format_unchanged(self):
        world = {"page": {"id": PAGE_ID, "last_edited_time": "2026-12-25T00:00:00.000Z",
                          "properties": {"Name": {"type": "title",
                                                  "title": [{"plain_text": "S21 페이지"}]}}},
                 "comments": []}
        mod = self._module(world)
        cfg = {"enabled": True, "page_ids": [PAGE_ID]}
        _, state = mod.check(cfg, {})
        world["page"]["last_edited_time"] = "2026-12-25T02:00:00.000Z"
        alerts, _ = mod.check(cfg, state)
        self.assertIn("📝 Notion 페이지 수정됨", alerts[0].text)

    def test_invalid_format_mode_rejected(self):
        mod = self._module({"page": {}, "comments": []})
        with self.assertRaises(ModuleConfigError):
            mod.check({"enabled": True, "page_ids": [PAGE_ID], "format_mode": "fancy"}, {})


class ScriptedModule(BaseModule):
    metadata = ModuleMetadata(name="scripted", title="scripted", default_interval_seconds=60,
                              enabled_by_default=True)

    def __init__(self, env=None, **kw):
        super().__init__(env, **kw)
        self.script = []
        self.sent = []

    def check(self, config, state):
        if self.script:
            alerts, new_state = self.script.pop(0)
            return list(alerts), dict(new_state)
        return [], dict(state) if isinstance(state, dict) else {"stable": True}

    def on_alerts_sent(self, state, alerts):
        self.sent.append([a.key for a in alerts])


class WorkerUnchangedDedupeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.clock = {"t": NOW}
        self.sends = []
        self.llm_calls = []
        self.status_code = {"site": 200}
        self.logs = []

        def handler(method, url, headers, body, timeout):
            if url.endswith("/sendMessage"):
                self.sends.append(body.get("text", ""))
                return fakes.json_response({"ok": True, "result": {"message_id": 1}})
            if url.endswith("/chat/completions"):
                self.llm_calls.append(body)
                return fakes.json_response({"choices": [{"message": {"content": "요약: 상태 변화"}}]})
            if "/getUpdates" in url:
                return fakes.json_response({"ok": True, "result": []})
            return fakes.json_response("ok", status=self.status_code["site"])

        self.transport = fakes.FakeTransport(handler)
        self.env = {"TELEGRAM_BOT_TOKEN": TOKEN, "TELEGRAM_CHAT_ID": CHAT}

    def tearDown(self):
        self.tmp.cleanup()

    def _scripted_worker(self, config=None, env=None):
        mod = ScriptedModule(env if env is not None else self.env, transport=self.transport,
                             now_fn=lambda: self.clock["t"], log=self.logs.append)
        cfg = {
            "poll_slice_seconds": 1,
            "modules": {"scripted": {"enabled": True, "interval_seconds": 60}},
            "commands": {"enabled": False},
            "telegram_commands": {"enabled": False},
            "auto_update": {"enabled": False},
            "handoff": {"enabled": False},
        }
        if config:
            cfg.update(config)
        worker = Worker(cfg, env if env is not None else self.env, self.base,
                        modules={"scripted": mod}, transport=self.transport,
                        now_fn=lambda: self.clock["t"], sleep_fn=lambda s: None,
                        resolver=fakes.public_resolver, log=self.logs.append)
        return worker, mod

    def _site_worker(self, module_cfg=None, config_extra=None, env=None):
        env = env if env is not None else self.env
        cfg_mod = {
            "enabled": True, "interval_seconds": 300,
            "targets": [{"name": "option-pro", "url": "https://narcion-spec.github.io/option-pro/"}],
            "allow_hosts": ["narcion-spec.github.io"], "failure_threshold": 1,
        }
        if module_cfg:
            cfg_mod.update(module_cfg)
        cfg = {
            "poll_slice_seconds": 1,
            "modules": {"site_health": cfg_mod},
            "commands": {"enabled": False},
            "telegram_commands": {"enabled": False},
            "auto_update": {"enabled": False},
            "handoff": {"enabled": False},
        }
        if config_extra:
            cfg.update(config_extra)
        mod = SiteHealthModule(env, transport=self.transport, now_fn=lambda: self.clock["t"],
                               log=lambda m: None, resolver=fakes.public_resolver)
        worker = Worker(cfg, env, self.base, modules={"site_health": mod},
                        transport=self.transport, now_fn=lambda: self.clock["t"],
                        sleep_fn=lambda s: None, resolver=fakes.public_resolver,
                        log=self.logs.append)
        return worker, mod

    # ------------------------------------------------------------------ unchanged

    def test_unchanged_10_polls_zero_alerts_sends_and_llm(self):
        env = dict(self.env, LLM_API_KEY=SECRETS[2])
        worker, mod = self._scripted_worker(
            config={"alerts": {"ai_summary": {"enabled": True}}}, env=env)
        mod.script = [([], {"v": 1})]
        for _ in range(10):
            res = worker.run_module("scripted")
            self.assertEqual(res["alerts"], 0)
            self.assertEqual(res["delivered"], 0)
            self.assertEqual(res["unchanged_suppressed"], 0)
        self.assertEqual(self.sends, [])  # 텔레그램 0건
        self.assertEqual(self.llm_calls, [])  # (opt-in AI 요약도) 호출 0건
        unch = worker.state["unchanged"]["scripted"]
        self.assertEqual(unch["unchanged_streak"], 9)  # 첫 관찰은 기준선
        self.assertTrue(res["unchanged"])

    def test_same_alert_reemitted_is_suppressed_after_delivery(self):
        worker, mod = self._scripted_worker()
        alert = Alert("dup-key", "같은 알림", "scripted")
        mod.script = [([alert], {"v": 1}), ([alert], {"v": 1}), ([alert], {"v": 1})]
        r1 = worker.run_module("scripted")
        self.assertEqual(r1["delivered"], 1)
        self.assertEqual(len(self.sends), 1)
        r2 = worker.run_module("scripted")
        self.assertEqual(r2["alerts"], 0)
        self.assertEqual(r2["unchanged_suppressed"], 1)
        self.assertEqual(len(self.sends), 1)  # 두 번째부터 0건
        r3 = worker.run_module("scripted")
        self.assertEqual(r3["unchanged_suppressed"], 1)
        self.assertEqual(len(self.sends), 1)
        self.assertEqual(worker.state["unchanged"]["scripted"]["unchanged_streak"], 2)
        self.assertEqual(mod.sent, [["dup-key"]])  # 처리 표시는 1회만

    def test_failed_delivery_is_retried_not_suppressed(self):
        worker, mod = self._scripted_worker(config={"alerts": {"dedupe_enabled": False}})
        alert = Alert("retry-key", "재시도 알림", "scripted")
        # 첫 발송 실패를 흉내: telegram sendMessage 가 500
        orig = self.transport.handler

        def flaky(method, url, headers, body, timeout):
            if url.endswith("/sendMessage"):
                return fakes.json_response({"ok": False}, status=500)
            return orig(method, url, headers, body, timeout)

        self.transport.handler = flaky
        mod.script = [([alert], {"v": 1}), ([alert], {"v": 1})]
        r1 = worker.run_module("scripted")
        self.assertEqual(r1["delivered"], 0)
        self.transport.handler = orig
        r2 = worker.run_module("scripted")
        self.assertEqual(r2["delivered"], 1)  # 미발송은 억제하지 않고 재시도
        self.assertEqual(len(self.sends), 1)

    # ------------------------------------------------------------------ dedupe cache

    def test_worker_dedupe_cache_caps_and_ttl(self):
        worker, _ = self._scripted_worker(config={
            "alerts": {"dedupe_enabled": True, "dedupe_ttl_seconds": 100, "dedupe_max_keys": 3}})
        for i in range(5):
            handled = worker.deliver_alerts("scripted", [Alert(f"k{i}", f"text {i}", "scripted")])
            self.assertEqual(len(handled), 1)
            self.clock["t"] += 1
        keys = worker.state["dedupe"]["keys"]
        self.assertEqual(len(keys), 3)  # 상한 유지
        self.assertEqual(set(keys), {"k2", "k3", "k4"})  # 오래된 것부터 제거
        # 같은 key 재발송은 억제
        handled = worker.deliver_alerts("scripted", [Alert("k4", "text 4", "scripted")])
        self.assertEqual(worker.dedupe_skipped, 1)
        self.assertEqual(len(handled), 1)
        # TTL(100초) 경과 후에는 다시 발송 가능
        self.clock["t"] += 200
        worker.deliver_alerts("scripted", [Alert("k4", "text 4", "scripted")])
        self.assertEqual(worker.dedupe_skipped, 0)

    def test_dry_run_does_not_record_dedupe(self):
        worker, _ = self._scripted_worker()
        worker.dry_run = True
        worker.deliver_alerts("scripted", [Alert("k1", "미리보기", "scripted")])
        worker.deliver_alerts("scripted", [Alert("k1", "미리보기", "scripted")])
        self.assertEqual(worker.state["dedupe"]["keys"], {})
        self.assertEqual(self.sends, [])

    def test_worker_dedupe_suppresses_site_health_state_reset_repeats(self):
        self.status_code["site"] = 503
        worker, _ = self._site_worker(module_cfg={"format_mode": "compact"})
        skipped_total = 0
        for _ in range(10):
            res = worker.run_once(poll_telegram=False)
            skipped_total += res["modules"]["site_health"]["dedupe_skipped"]
            worker.state["modules"]["site_health"] = {}  # 모듈 상태 유실 가정
            self.clock["t"] += 300
        self.assertEqual(len(self.sends), 1)  # Before 10건 → After 1건
        self.assertEqual(skipped_total, 9)
        self.assertEqual(len(worker.state["dedupe"]["keys"]), 1)
        self.assertEqual(self.sends[0].count("\n"), 1)
        self.assertTrue(self.sends[0].startswith("[🚨 DOWN] option-pro"))

    # ------------------------------------------------------------------ AI 요약 opt-in

    def test_ai_summary_called_once_on_change_only(self):
        env = dict(self.env, LLM_API_KEY=SECRETS[2])
        worker, mod = self._scripted_worker(
            config={"alerts": {"ai_summary": {"enabled": True}}}, env=env)
        mod.script = [([Alert("k1", "변경 알림", "scripted")], {"v": 1})]
        r = worker.run_module("scripted")
        self.assertTrue(r["ai_summary"])
        self.assertEqual(len(self.llm_calls), 1)
        self.assertEqual(len(self.sends), 2)  # 알림 + 요약
        for _ in range(9):
            worker.run_module("scripted")
        self.assertEqual(len(self.llm_calls), 1)  # 변경 없는 9회는 LLM 호출 0
        self.assertEqual(len(self.sends), 2)

    def test_ai_summary_disabled_by_default_even_with_llm_key(self):
        env = dict(self.env, LLM_API_KEY=SECRETS[2])
        worker, mod = self._scripted_worker(env=env)
        mod.script = [([Alert("k1", "변경 알림", "scripted")], {"v": 1})]
        r = worker.run_module("scripted")
        self.assertFalse(r["ai_summary"])
        self.assertEqual(self.llm_calls, [])
        self.assertEqual(len(self.sends), 1)

    def test_ai_summary_masks_secret(self):
        env = dict(self.env, LLM_API_KEY=SECRETS[2])
        worker, mod = self._scripted_worker(
            config={"alerts": {"ai_summary": {"enabled": True}}}, env=env)
        mod.script = [([Alert("k1", f"알림 {SECRETS[0]} 노출", "scripted")], {"v": 1})]
        worker.run_module("scripted")
        self.assertEqual(len(self.llm_calls), 1)
        prompt_content = self.llm_calls[0]["messages"][-1]["content"]
        self.assertNotIn(SECRETS[0], prompt_content)
        self.assertIn("***", prompt_content)

    # ------------------------------------------------------------------ 전역 format_mode / 기본값

    def test_global_alerts_format_mode_injection(self):
        worker, _ = self._scripted_worker(
            config={"alerts": {"format_mode": "compact"},
                    "modules": {"scripted": {"enabled": True, "interval_seconds": 60}}})
        self.assertEqual(worker.module_cfg("scripted")["format_mode"], "compact")
        worker2, _ = self._scripted_worker(
            config={"alerts": {"format_mode": "compact"},
                    "modules": {"scripted": {"enabled": True, "interval_seconds": 60,
                                             "format_mode": "default"}}})
        self.assertEqual(worker2.module_cfg("scripted")["format_mode"], "default")

    def test_defaults_keep_worker_trigger_disabled_and_opt_in_flags_off(self):
        src = Path(worker_mod.__file__).read_text(encoding="utf-8")
        self.assertNotIn("WORKER_TRIGGER_ENABLED=true", src)
        self.assertNotIn("WORKER_TRIGGER_ENABLED", worker_mod.DEFAULT_CONFIG)
        self.assertFalse(worker_mod.DEFAULT_CONFIG["auto_update"]["enabled"])
        self.assertFalse(worker_mod.DEFAULT_CONFIG["handoff"]["enabled"])
        self.assertFalse(worker_mod.DEFAULT_CONFIG["alerts"]["ai_summary"]["enabled"])
        self.assertEqual(worker_mod.DEFAULT_CONFIG["alerts"]["format_mode"], "default")
        self.assertTrue(worker_mod.DEFAULT_CONFIG["alerts"]["unchanged_suppression"])
        self.assertEqual(worker_mod.DEFAULT_CONFIG["alerts"]["dedupe_max_keys"], 2000)


if __name__ == "__main__":
    unittest.main()

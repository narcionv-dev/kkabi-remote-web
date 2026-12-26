"""Remote Config 서명 검증 테스트 — remote-config.sig + 공개키(RSA PKCS#1 v1.5/SHA-256).

valid → apply · invalid → reject · missing → reject(required) · 서명 미설정 → 기존 보안 검증 fallback.
표준 라이브러리만 사용하며, 테스트용 RSA 키는 합성 테스트 전용 상수다(운영 비밀값 아님).
"""

from __future__ import annotations

import base64
import hashlib
import tempfile
import unittest
from pathlib import Path

import fakes
import remote_config as rc
from modules.base import BaseModule, ModuleMetadata
from worker import Worker

REMOTE_URL = ("https://raw.githubusercontent.com/narcionv-dev/kkabi-remote-web/"
              "main/tools/s21-worker/remote-config.json")
SIG_URL = REMOTE_URL + ".sig"
ALLOW = ["raw.githubusercontent.com"]

# 테스트 전용 합성 RSA-1024 키 (1023-bit modulus) — 실제 서비스 키 아님
TEST_N_B64 = ("ToG7DtshXQA3zlhnlWqPBsZ/zDxA03rnl7Nt2bPpznH0kw4VMtm4mwTn3xs+N170VFP"
              "+WqpdS5wbWvPwSCej8Lix50ainuG74iLeX4KSLDC6w9JglvEIAa7HhkKjLNDLOCV2/dvGkMBymU2UOt9r8d/po/3ftWf7afccfdZ2Nc0=")
TEST_E_B64 = "AQAB"
TEST_D_HEX = ("21cd65f75d8e9df68c10c2abc6ffdc99743a6e7bbb05d3b387f3efe67ebabaf3"
              "01f59768b53e5d6811d2ac9394544f04309301bf93ff1ba1197e2dee55830be"
              "90dd85b6b6724942487cd2deac2547c55e35b3fb7eeb9de435d6c5e7139980d02ad7864dfb72a1bff53069e7602d3bd80f74585f1135cc94a026b6f3ef8fe08d9")
TEST_KEY_STRING = f"rsa:{TEST_N_B64}:{TEST_E_B64}"
SHA256_PREFIX = bytes.fromhex("3031300d060960864801650304020105000420")


def _n() -> int:
    return int.from_bytes(base64.b64decode(TEST_N_B64), "big")


def _d() -> int:
    return int(TEST_D_HEX, 16)


def rsa_sign(message: bytes) -> bytes:
    n = _n()
    size = (n.bit_length() + 7) // 8
    digest = hashlib.sha256(message).digest()
    tail = SHA256_PREFIX + digest
    em = b"\x00\x01" + b"\xff" * (size - len(tail) - 3) + b"\x00" + tail
    sig = pow(int.from_bytes(em, "big"), _d(), n)
    return sig.to_bytes(size, "big")


def signature_for(message: bytes) -> str:
    return base64.b64encode(rsa_sign(message)).decode("ascii")


def _der_len(length: int) -> bytes:
    if length < 0x80:
        return bytes([length])
    raw = length.to_bytes((length.bit_length() + 7) // 8, "big")
    return bytes([0x80 | len(raw)]) + raw


def _der_tlv(tag: int, body: bytes) -> bytes:
    return bytes([tag]) + _der_len(len(body)) + body


def _der_int(value: int) -> bytes:
    raw = value.to_bytes((value.bit_length() + 7) // 8 or 1, "big")
    if raw[0] & 0x80:
        raw = b"\x00" + raw
    return _der_tlv(0x02, raw)


def spki_pem() -> str:
    e = 65537
    rsa_pub = _der_tlv(0x30, _der_int(_n()) + _der_int(e))
    oid = bytes.fromhex("06092a864886f70d010101")
    alg = _der_tlv(0x30, oid + b"\x05\x00")
    bit = _der_tlv(0x03, b"\x00" + rsa_pub)
    der = _der_tlv(0x30, alg + bit)
    b64 = base64.b64encode(der).decode("ascii")
    lines = [b64[i:i + 64] for i in range(0, len(b64), 64)]
    return "-----BEGIN PUBLIC KEY-----\n" + "\n".join(lines) + "\n-----END PUBLIC KEY-----\n"


class DummyModule(BaseModule):
    metadata = ModuleMetadata(name="dummy", title="더미", default_interval_seconds=60,
                              enabled_by_default=True)

    def __init__(self, env=None, **kw):
        super().__init__(env, **kw)
        self.checks = 0

    def check(self, config, state):
        self.checks += 1
        return [], self.copy_state(state)


class SignatureUnitTests(unittest.TestCase):
    def setUp(self):
        self.payload = b'{"version": 1}'

    def test_valid_signature_verifies(self):
        sig = signature_for(self.payload)
        self.assertTrue(rc.verify_remote_signature(self.payload, sig, TEST_KEY_STRING))
        # JSON 서명 문서 · sig: 접두어 · 줄바꿈 base64 도 허용
        wrapped = '{"signature": "' + sig + '"}'
        self.assertTrue(rc.verify_remote_signature(self.payload, wrapped, TEST_KEY_STRING))
        self.assertTrue(rc.verify_remote_signature(self.payload, "sig:" + sig, TEST_KEY_STRING))

    def test_invalid_or_tampered_signature_rejected(self):
        sig = signature_for(self.payload)
        self.assertFalse(rc.verify_remote_signature(self.payload + b" ", sig, TEST_KEY_STRING))
        self.assertFalse(rc.verify_remote_signature(self.payload, signature_for(b"other"),
                                                    TEST_KEY_STRING))
        self.assertFalse(rc.verify_remote_signature(self.payload, "not-base64!!", TEST_KEY_STRING))
        self.assertFalse(rc.verify_remote_signature(self.payload, sig, "rsa:AAAA:AQAB"))

    def test_public_key_formats(self):
        n, e = rc.parse_rsa_public_key(TEST_KEY_STRING)
        self.assertEqual(n, _n())
        self.assertEqual(e, 65537)
        self.assertEqual(rc.parse_rsa_public_key(spki_pem()), (_n(), 65537))
        self.assertEqual(rc.parse_rsa_public_key({"n": TEST_N_B64, "e": TEST_E_B64}), (_n(), 65537))
        with self.assertRaises(rc.RemoteConfigSignatureError):
            rc.parse_rsa_public_key("garbage")
        with self.assertRaises(rc.RemoteConfigSignatureError):
            rc.parse_rsa_public_key("")

    def test_signature_configured_flag(self):
        self.assertFalse(rc.signature_configured({}))
        self.assertFalse(rc.signature_configured({"require_signature": False, "signature_url": "",
                                                  "public_key": ""}))
        self.assertTrue(rc.signature_configured({"require_signature": True}))
        self.assertTrue(rc.signature_configured({"public_key": TEST_KEY_STRING}))
        self.assertTrue(rc.signature_configured({"signature_url": SIG_URL}))

    def test_require_signature_without_public_key_is_config_error(self):
        with self.assertRaises(rc.RemoteConfigConfigError):
            rc.load_remote_config_settings({"remote_config": {
                "enabled": True, "url": REMOTE_URL, "require_signature": True}})

    def test_settings_validate_new_keys(self):
        for bad in ({"signature_url": 123}, {"public_key": 5}, {"require_signature": "yes"}):
            with self.subTest(bad=bad), self.assertRaises(rc.RemoteConfigConfigError):
                rc.load_remote_config_settings({"remote_config": bad})
        cfg = rc.load_remote_config_settings({"remote_config": {
            "signature_url": SIG_URL, "public_key": TEST_KEY_STRING, "require_signature": True}})
        self.assertEqual(cfg["signature_url"], SIG_URL)
        self.assertEqual(cfg["public_key"], TEST_KEY_STRING)
        self.assertTrue(cfg["require_signature"])


class WorkerSignatureTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.now = 1_800_000_000.0
        self.logs = []
        self.payload = (b'{"version": 1,\n "modules": {"dummy": {"enabled": true, '
                        b'"interval_seconds": 600}}}\n')
        self.sig = signature_for(self.payload)
        self.sig_status = 200
        self.remote_body = self.payload

        def handler(method, url, headers, body, timeout):
            if url == REMOTE_URL:
                return fakes.HttpResponse(200, {"Content-Type": "application/json"}, self.remote_body)
            if url == SIG_URL:
                if self.sig_status != 200:
                    return fakes.HttpResponse(self.sig_status, {}, b"")
                return fakes.HttpResponse(200, {"Content-Type": "text/plain"}, self.sig)
            return fakes.HttpResponse(404, {}, b"")

        self.transport = fakes.FakeTransport(handler)
        self.dummy = DummyModule({}, transport=self.transport, now_fn=lambda: self.now,
                                 log=self.logs.append)
        self.config = {
            "poll_slice_seconds": 1,
            "modules": {"dummy": {"enabled": True, "interval_seconds": 60}},
            "commands": {"enabled": False},
            "telegram_commands": {"enabled": False},
            "auto_update": {"enabled": False},
            "remote_config": {"enabled": True, "url": REMOTE_URL, "allow_hosts": list(ALLOW),
                              "check_interval_seconds": 300,
                              "signature_url": SIG_URL, "public_key": TEST_KEY_STRING,
                              "require_signature": True},
        }

    def tearDown(self):
        self.tmp.cleanup()

    def build(self, **rc_overrides):
        cfg = dict(self.config)
        rc_cfg = dict(self.config["remote_config"], **rc_overrides)
        cfg["remote_config"] = rc_cfg
        return Worker(cfg, {}, self.base, modules={"dummy": self.dummy},
                      transport=self.transport, now_fn=lambda: self.now,
                      sleep_fn=lambda s: None, resolver=fakes.public_resolver,
                      log=self.logs.append, commands_path=self.base / "no-commands.json")

    def test_valid_signature_applies_override(self):
        w = self.build()
        result = w.maybe_refresh_remote_config(self.now)
        self.assertEqual(result["status"], "applied")
        self.assertEqual(w.interval_for("dummy"), 600)
        self.assertEqual(w.state["remote_config"]["last_status"], "applied")

    def test_invalid_signature_rejects_and_keeps_local_config(self):
        self.sig = signature_for(b"something else")
        w = self.build()
        result = w.maybe_refresh_remote_config(self.now)
        self.assertEqual(result["status"], "error")
        self.assertIn("signature", result["message"])
        self.assertEqual(w.interval_for("dummy"), 60)
        self.assertEqual(w.state["remote_config"]["overrides"], {})

    def test_tampered_payload_with_old_signature_rejected(self):
        self.remote_body = self.payload.replace(b"600", b"900")
        w = self.build()
        result = w.maybe_refresh_remote_config(self.now)
        self.assertEqual(result["status"], "error")
        self.assertEqual(w.interval_for("dummy"), 60)

    def test_missing_signature_file_rejected(self):
        self.sig_status = 404
        w = self.build()
        result = w.maybe_refresh_remote_config(self.now)
        self.assertEqual(result["status"], "error")
        self.assertEqual(w.interval_for("dummy"), 60)

    def test_no_signature_settings_falls_back_to_existing_validation(self):
        w = self.build(signature_url="", public_key="", require_signature=False)
        result = w.maybe_refresh_remote_config(self.now)
        self.assertEqual(result["status"], "applied")
        self.assertEqual(w.interval_for("dummy"), 600)

    def test_public_key_without_signature_url_derives_sig_url(self):
        w = self.build(signature_url="")
        result = w.maybe_refresh_remote_config(self.now)
        self.assertEqual(result["status"], "applied")
        self.assertEqual(w.interval_for("dummy"), 600)

    def test_pem_public_key_supported(self):
        w = self.build(public_key=spki_pem())
        result = w.maybe_refresh_remote_config(self.now)
        self.assertEqual(result["status"], "applied")


if __name__ == "__main__":
    unittest.main()

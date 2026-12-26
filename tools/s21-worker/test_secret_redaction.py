"""secret redaction 테스트 — Bearer·Telegram·GitHub·Authorization·cookie·password·private key·traceback."""

from __future__ import annotations

import unittest

from security import SecretRedactor, make_safe_logger, redact_exception

FAKE_TELEGRAM = "123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi"
FAKE_GITHUB = "ghp_FAKEFAKE0123456789abcdefghijklmnopqrst"
FAKE_OPENAI = "sk-FAKEFAKEFAKEFAKE0123456789abcdef"
FAKE_GOOGLE = "AIzaFAKEFAKEFAKE0123456789abcdefghij"
FAKE_PRIVATE_KEY = (
    "-----BEGIN RSA PRIVATE KEY-----\n"
    "MIIEFAKEKEYLINEAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA\n"
    "FAKEKEYLINEBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBB\n"
    "-----END RSA PRIVATE KEY-----"
)


class SecretRedactionTests(unittest.TestCase):
    def test_patterns_redact_all_requested_categories(self):
        red = SecretRedactor()
        samples = [
            ("bearer", f"Authorization: Bearer {FAKE_OPENAI}", FAKE_OPENAI),
            ("authorization_basic", "Authorization: Basic dXNlcjpwYXNzMTIz", "dXNlcjpwYXNzMTIz"),
            ("telegram_path", f"https://api.telegram.org/bot{FAKE_TELEGRAM}/sendMessage", FAKE_TELEGRAM),
            ("telegram_token", f"token {FAKE_TELEGRAM}", FAKE_TELEGRAM),
            ("github", f"push with {FAKE_GITHUB}", FAKE_GITHUB),
            ("github_pat", "github_pat_FAKE0123456789_abcdefghijklmnopqrstuvwxyz", "abcdefghijklmnopqrstuvwxyz"),
            ("google", f"x-goog-api-key: {FAKE_GOOGLE}", FAKE_GOOGLE),
            ("openai", f"key={FAKE_OPENAI}", FAKE_OPENAI),
            ("cookie", "Cookie: session=SUPERSECRETCOOKIE123; other=1", "SUPERSECRETCOOKIE123"),
            ("set_cookie", "Set-Cookie: sid=COOKIESECRET456; HttpOnly", "COOKIESECRET456"),
            ("password", "password=MyFakePassword123!", "MyFakePassword123!"),
            ("private_key_rsa", FAKE_PRIVATE_KEY, "MIIEFAKEKEYLINEAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"),
            ("private_key_openssh", "-----BEGIN OPENSSH PRIVATE KEY-----\nOPENSSHKEYLINEZZZZ\n-----END OPENSSH PRIVATE KEY-----",
             "OPENSSHKEYLINEZZZZ"),
        ]
        for label, sample, secret in samples:
            with self.subTest(label=label):
                out = red.redact(sample)
                self.assertNotIn(secret, out, out)
                self.assertTrue("***" in out or "[REDACTED]" in out, out)

    def test_exact_env_secret_and_exception_message_redacted(self):
        red = SecretRedactor(["TEST_FAKE_API_KEY_123"])
        self.assertNotIn("TEST_FAKE_API_KEY_123", red.redact("value TEST_FAKE_API_KEY_123 end"))
        self.assertIn("***", red.redact("value TEST_FAKE_API_KEY_123 end"))

    def test_redact_exception_and_traceback(self):
        red = SecretRedactor([FAKE_OPENAI])

        def fail():
            raise RuntimeError(f"request failed with Bearer {FAKE_OPENAI} and password=Hunter2Fake")

        try:
            fail()
        except RuntimeError as exc:
            message = redact_exception(exc, red, include_traceback=False)
            self.assertNotIn(FAKE_OPENAI, message)
            self.assertNotIn("Hunter2Fake", message)
            self.assertIn("RuntimeError", message)
            tb = redact_exception(exc, red, include_traceback=True)
            self.assertNotIn(FAKE_OPENAI, tb)
            self.assertNotIn("Hunter2Fake", tb)
            self.assertIn("Traceback", tb)
            method = red.redact_exception(exc, include_traceback=True)
            self.assertNotIn(FAKE_OPENAI, method)

    def test_safe_logger_filters_traceback_lines(self):
        lines = []
        logger = make_safe_logger(lines.append, {"GITHUB_TOKEN": FAKE_GITHUB,
                                                 "TELEGRAM_BOT_TOKEN": FAKE_TELEGRAM})
        logger(f"Authorization: Bearer {FAKE_GITHUB}")
        logger(f"url https://api.telegram.org/bot{FAKE_TELEGRAM}/getUpdates")
        logger(f"private key {FAKE_PRIVATE_KEY}")
        joined = "\n".join(lines)
        self.assertNotIn(FAKE_GITHUB, joined)
        self.assertNotIn(FAKE_TELEGRAM, joined)
        self.assertNotIn("MIIEFAKEKEYLINE", joined)
        self.assertEqual(len(lines), 3)


if __name__ == "__main__":
    unittest.main()

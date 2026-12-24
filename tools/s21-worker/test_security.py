"""security.py 테스트 — SecretRedactor · SSRF 가드 · 리다이렉트 검증."""

from __future__ import annotations

import unittest

import fakes
from security import (
    HttpResponse, SecretRedactor, SSRFBlocked, UrllibTransport, follow_safe_request,
    host_allowed, is_forbidden_ip, make_safe_logger, normalize_allow_hosts,
    safe_check_url, validate_public_url,
)


class SecretRedactorTests(unittest.TestCase):
    def test_masks_exact_secret(self):
        red = SecretRedactor(["my-super-secret-token"])
        out = red.redact("value=my-super-secret-token done")
        self.assertNotIn("my-super-secret-token", out)
        self.assertIn("***", out)

    def test_masks_known_token_patterns(self):
        red = SecretRedactor()
        samples = [
            "ghp_abcdefghijklmnopqrstuvwxyz0123456789",
            "github_pat_11ABCDEFG0123456789_abcdefghijklmnop",
            "bot123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi",
            "Bearer abc.def.ghi",
            "Authorization: token secretvalue",
            "sk-abcdefghijklmnopqrstuvwx",
            "AIzaSyA1234567890abcdefghijklmnopqrs",
            "secret_abcdefghijklmnopqrstuvwxyz",
            "https://api.example.com/?api_key=abc123456",
        ]
        for sample in samples:
            with self.subTest(sample=sample):
                out = red.redact(sample)
                self.assertNotIn("abcdefgh", out)

    def test_longest_secret_replaced_first(self):
        red = SecretRedactor(["abcdef", "abcdefghij"])
        self.assertEqual(red.redact("abcdefghij"), "***")

    def test_make_safe_logger_filters_env_secrets(self):
        lines = []
        logger = make_safe_logger(lines.append, {"GITHUB_TOKEN": "ghp_1234567890abcdef", "OTHER": "ok"})
        logger("token is ghp_1234567890abcdef")
        self.assertNotIn("ghp_1234567890abcdef", lines[0])
        self.assertIn("***", lines[0])


class SSRFGuardTests(unittest.TestCase):
    def test_accepts_public_https_allowlisted_host(self):
        url = validate_public_url("https://narcion-spec.github.io/option-pro/",
                                  ["narcion-spec.github.io"], resolver=fakes.public_resolver)
        self.assertEqual(url, "https://narcion-spec.github.io/option-pro/")

    def test_rejects_http(self):
        with self.assertRaises(SSRFBlocked):
            validate_public_url("http://narcion-spec.github.io/", ["narcion-spec.github.io"],
                                resolver=fakes.public_resolver)

    def test_rejects_ip_literals(self):
        for url in ("https://127.0.0.1/", "https://10.0.0.1/", "https://[::1]/",
                    "https://169.254.169.254/latest/meta-data/"):
            with self.subTest(url=url), self.assertRaises(SSRFBlocked):
                validate_public_url(url, ["127.0.0.1", "10.0.0.1", "169.254.169.254"],
                                    resolver=fakes.public_resolver, require_allowlist=False)

    def test_rejects_localhost_and_internal_names(self):
        for host in ("localhost", "foo.localhost", "printer.local", "metadata.google.internal",
                     "db.internal", "router.home.arpa"):
            with self.subTest(host=host), self.assertRaises(SSRFBlocked):
                validate_public_url(f"https://{host}/", [host], resolver=fakes.public_resolver)

    def test_rejects_private_dns_resolution(self):
        for resolver in (fakes.private_resolver, fakes.loopback_resolver, fakes.linklocal_resolver):
            with self.subTest(resolver=resolver.__name__), self.assertRaises(SSRFBlocked):
                validate_public_url("https://narcion-spec.github.io/", ["narcion-spec.github.io"],
                                    resolver=resolver)

    def test_rejects_unresolvable_host(self):
        with self.assertRaises(SSRFBlocked):
            validate_public_url("https://narcion-spec.github.io/", ["narcion-spec.github.io"],
                                resolver=fakes.empty_resolver)

    def test_rejects_host_not_in_allowlist(self):
        with self.assertRaises(SSRFBlocked):
            validate_public_url("https://evil.example.com/", ["narcion-spec.github.io"],
                                resolver=fakes.public_resolver)

    def test_empty_allowlist_denies_by_default(self):
        with self.assertRaises(SSRFBlocked):
            validate_public_url("https://narcion-spec.github.io/", [],
                                resolver=fakes.public_resolver)

    def test_rejects_wildcard_allowlist(self):
        with self.assertRaises(Exception):
            normalize_allow_hosts(["*"])

    def test_wildcard_subdomain_allowlist(self):
        allow = normalize_allow_hosts(["*.github.io"])
        self.assertTrue(host_allowed("narcion-spec.github.io", allow))
        self.assertFalse(host_allowed("github.io", allow))
        self.assertFalse(host_allowed("evilgithub.io", allow))

    def test_rejects_userinfo_and_nonstandard_port(self):
        for url in ("https://user:pass@narcion-spec.github.io/",
                    "https://narcion-spec.github.io:8443/"):
            with self.subTest(url=url), self.assertRaises(SSRFBlocked):
                validate_public_url(url, ["narcion-spec.github.io"], resolver=fakes.public_resolver)

    def test_is_forbidden_ip_edges(self):
        self.assertTrue(is_forbidden_ip("127.0.0.1"))
        self.assertTrue(is_forbidden_ip("10.1.2.3"))
        self.assertTrue(is_forbidden_ip("192.168.0.1"))
        self.assertTrue(is_forbidden_ip("172.16.0.1"))
        self.assertTrue(is_forbidden_ip("169.254.169.254"))
        self.assertTrue(is_forbidden_ip("::1"))
        self.assertTrue(is_forbidden_ip("fc00::1"))
        self.assertTrue(is_forbidden_ip("::ffff:127.0.0.1"))
        self.assertTrue(is_forbidden_ip("not-an-ip"))
        self.assertFalse(is_forbidden_ip("8.8.8.8"))
        self.assertFalse(is_forbidden_ip("93.184.216.34"))


class RedirectAndTransportTests(unittest.TestCase):
    def setUp(self):
        self.resolver = fakes.public_resolver

    def test_follows_valid_redirect(self):
        transport = fakes.FakeTransport([
            {"status": 302, "headers": {"Location": "https://narcionv-dev.github.io/kkabi-office/"}},
            {"status": 200, "body": "ok"},
        ])
        final, resp = follow_safe_request(
            "https://narcion-spec.github.io/option-pro/",
            allow_hosts=["narcion-spec.github.io", "narcionv-dev.github.io"],
            transport=transport, resolver=self.resolver,
        )
        self.assertEqual(final, "https://narcionv-dev.github.io/kkabi-office/")
        self.assertEqual(resp.status, 200)
        self.assertEqual(len(transport.requests), 2)

    def test_blocks_redirect_to_non_allowlisted_host(self):
        transport = fakes.FakeTransport([
            {"status": 302, "headers": {"Location": "https://evil.example.com/"}},
        ])
        with self.assertRaises(SSRFBlocked):
            follow_safe_request("https://narcion-spec.github.io/", allow_hosts=["narcion-spec.github.io"],
                                transport=transport, resolver=self.resolver)
        self.assertEqual(len(transport.requests), 1)

    def test_blocks_redirect_to_localhost(self):
        transport = fakes.FakeTransport([
            {"status": 302, "headers": {"Location": "https://127.0.0.1/admin"}},
        ])
        with self.assertRaises(SSRFBlocked):
            follow_safe_request("https://narcion-spec.github.io/", allow_hosts=["narcion-spec.github.io"],
                                transport=transport, resolver=self.resolver)

    def test_blocks_redirect_hop_limit(self):
        transport = fakes.FakeTransport(lambda m, u, h, b, t: {
            "status": 302, "headers": {"Location": "https://narcion-spec.github.io/next"}})
        with self.assertRaises(SSRFBlocked):
            follow_safe_request("https://narcion-spec.github.io/", allow_hosts=["narcion-spec.github.io"],
                                transport=transport, resolver=self.resolver, max_redirects=3)
        self.assertEqual(len(transport.requests), 4)  # initial + 3 redirects then blocked

    def test_redirect_without_location_rejected(self):
        transport = fakes.FakeTransport([{"status": 302, "headers": {}}])
        with self.assertRaises(Exception):
            follow_safe_request("https://narcion-spec.github.io/", allow_hosts=["narcion-spec.github.io"],
                                transport=transport, resolver=self.resolver)

    def test_redirect_on_non_get_not_followed(self):
        transport = fakes.FakeTransport([{"status": 302, "headers": {"Location": "https://narcion-spec.github.io/x"}}])
        with self.assertRaises(Exception):
            follow_safe_request("https://narcion-spec.github.io/", allow_hosts=["narcion-spec.github.io"],
                                transport=transport, method="POST", body={"a": 1},
                                resolver=self.resolver)

    def test_response_size_limit(self):
        transport = fakes.FakeTransport([{"status": 200, "body": b"x" * 100}])
        with self.assertRaises(Exception):
            follow_safe_request("https://narcion-spec.github.io/", allow_hosts=["narcion-spec.github.io"],
                                transport=transport, resolver=self.resolver, max_bytes=10)

    def test_safe_check_url_ok(self):
        transport = fakes.FakeTransport([{"status": 200, "body": "ok"}])
        result = safe_check_url("https://narcion-spec.github.io/option-pro/",
                                allow_hosts=["narcion-spec.github.io"], transport=transport,
                                resolver=self.resolver)
        self.assertTrue(result["ok"])
        self.assertEqual(result["status"], 200)
        self.assertIsNotNone(result["latency_ms"])

    def test_safe_check_url_ssrf_rejected_without_network(self):
        transport = fakes.FakeTransport(lambda *a: self.fail("network must not be called"))
        result = safe_check_url("https://127.0.0.1/", allow_hosts=["127.0.0.1"], transport=transport,
                                resolver=self.resolver)
        self.assertFalse(result["ok"])
        self.assertEqual(result["error_type"], "ssrf")
        self.assertEqual(transport.requests, [])

    def test_safe_check_url_http_error(self):
        transport = fakes.FakeTransport([{"status": 503, "body": "down"}])
        result = safe_check_url("https://narcion-spec.github.io/", allow_hosts=["narcion-spec.github.io"],
                                transport=transport, resolver=self.resolver)
        self.assertFalse(result["ok"])
        self.assertEqual(result["error_type"], "http")
        self.assertEqual(result["status"], 503)


if __name__ == "__main__":
    unittest.main()

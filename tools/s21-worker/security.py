#!/usr/bin/env python3
"""security.py — s21-worker 공용 보안 계층 (표준 라이브러리만).

포함 내용
- SecretRedactor: 토큰·키·비밀번호가 로그/오류 메시지에 남지 않도록 가린다.
- SSRF 가드: HTTPS 전용, IP 리터럴/로컬호스트/사설·루프백·링크로컬·예약 IP 차단,
  엄격한 allow_hosts 검사, DNS 해석 결과까지 검사, 리다이렉트 매 홉 검증(최대 3회).
- 표준 urllib 전송 계층(리다이렉트 수동 처리)과 `safe_check_url` 편의 함수.
"""

from __future__ import annotations

import ipaddress
import json
import re
import socket
import time
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple
from urllib import error as urlerror
from urllib import parse as urlparse
from urllib import request as urlrequest

DEFAULT_MAX_REDIRECTS = 3
MAX_SAFE_RESPONSE_BYTES = 2 * 1024 * 1024
MAX_URL_LENGTH = 2048

HOSTNAME_PATTERN = re.compile(
    r"^(?=.{1,253}$)[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
    r"(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*$"
)
BLOCKED_HOSTNAMES = frozenset(
    {
        "localhost",
        "localhost.localdomain",
        "ip6-localhost",
        "ip6-loopback",
        "metadata.google.internal",
    }
)
BLOCKED_HOST_SUFFIXES = (
    ".localhost",
    ".local",
    ".internal",
    ".home.arpa",
    ".lan",
    ".intranet",
    ".localdomain",
)


class SecurityError(Exception):
    """보안 계층 공통 오류. 비밀값을 메시지에 담지 않는다."""


class SSRFBlocked(SecurityError):
    """SSRF 가드가 요청을 거부했다."""


class NetworkError(SecurityError):
    """네트워크 오류 (URL 에 토큰이 섞일 수 있어 예외 타입만 남긴다)."""


# ---------------------------------------------------------------------------
# 비밀값 가리기
# ---------------------------------------------------------------------------

class SecretRedactor:
    """토큰·키·Authorization 헤더·봇 URL 값을 문자열에서 지운다."""

    _PATTERNS: Tuple[Tuple[re.Pattern, str], ...] = (
        # 개인키 블록 (BEGIN RSA/OPENSSH/EC/PRIVATE KEY ... END) — 여러 줄 전체
        (re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"), "[REDACTED]"),
        (re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"), "[REDACTED]"),
        # Authorization / Bearer / Cookie / 기본 인증 헤더
        (re.compile(r"(?i)(authorization\s*[:=]\s*)(?:(?:bearer|basic|token|kakaoak)\s+)?\S+"), r"\1***"),
        (re.compile(r"(?i)(bearer\s+)\S+"), r"\1***"),
        # 카카오 REST API 키 헤더 표기: `KakaoAK <REST_API_KEY>`
        (re.compile(r"(?i)(kakaoak\s+)\S+"), r"\1***"),
        (re.compile(r"(?i)((?:set-)?cookie\s*[:=]\s*)[^\r\n]+"), r"\1[REDACTED]"),
        (re.compile(r"(?i)(x-(?:goog-)?api-key\s*[:=]\s*)\S+"), r"\1[REDACTED]"),
        # 텔레그램 봇 토큰
        (re.compile(r"(?i)(/bot)\d+:[A-Za-z0-9_-]+"), r"\1***"),
        (re.compile(r"(?i)(?<![A-Za-z0-9_])bot\d{4,}:[A-Za-z0-9_-]{10,}"), "bot***"),
        (re.compile(r"\b\d{8,}:[A-Za-z0-9_-]{30,}\b"), "bot***"),
        # GitHub / OpenAI / Google / 기타 토큰
        (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{10,}\b"), "ghp_***"),
        (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"), "github_pat_***"),
        (re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b"), "sk-***"),
        (re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b"), "AIza***"),
        (re.compile(r"\bsecret_[A-Za-z0-9]{20,}\b"), "secret_***"),
        (re.compile(r"(?i)([?&](?:key|api_key|token|access_token|secret|password)=)[^&\s]+"), r"\1***"),
        (re.compile(r"(?i)((?:api[_-]?key|access[_-]?token|token|secret|password|passwd)\s*[:=]\s*)[^\s,;\"']+"), r"\1***"),
    )

    def __init__(self, secrets: Optional[Iterable[Any]] = None) -> None:
        self._secrets: List[str] = []
        if secrets:
            for secret in secrets:
                self.add(secret)

    def add(self, secret: Any) -> None:
        if secret is None:
            return
        text = str(secret).strip()
        if text and text not in self._secrets and len(text) >= 4:
            self._secrets.append(text)
            self._secrets.sort(key=len, reverse=True)

    def redact(self, text: Any) -> str:
        out = str(text)
        for secret in self._secrets:
            out = out.replace(secret, "***")
        for pattern, replacement in self._PATTERNS:
            out = pattern.sub(replacement, out)
        return out

    def redact_exception(self, exc: BaseException, *, include_traceback: bool = False) -> str:
        """예외 메시지(또는 traceback 전문)도 비밀값을 가려서 돌려준다."""
        if include_traceback:
            import traceback
            raw = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
        else:
            raw = f"{type(exc).__name__}: {exc}"
        return self.redact(raw)

    __call__ = redact


SECRET_ENV_HINTS = ("TOKEN", "SECRET", "KEY", "PASSWORD", "PASSWD", "CHAT_ID")


def collect_env_secrets(env: Optional[Dict[str, Any]]) -> List[str]:
    values: List[str] = []
    for key, value in (env or {}).items():
        upper = str(key).upper()
        if any(hint in upper for hint in SECRET_ENV_HINTS) and value:
            values.append(str(value))
    return values


def redact_exception(exc: BaseException, redactor: Optional[SecretRedactor] = None, *,
                     include_traceback: bool = False) -> str:
    """예외 문자열·traceback 을 SecretRedactor 로 가린다(로그·응답용)."""
    return (redactor or SecretRedactor()).redact_exception(exc, include_traceback=include_traceback)


def make_safe_logger(sink: Optional[Callable[[str], Any]] = None,
                     env: Optional[Dict[str, Any]] = None,
                     redactor: Optional[SecretRedactor] = None) -> Callable[[str], None]:
    """모든 로그를 SecretRedactor 로 거른 뒤 sink 로 보낸다."""
    sink = sink or (lambda msg: print(msg))
    redactor = redactor or SecretRedactor(collect_env_secrets(env))

    def safe_log(message: Any) -> None:
        sink(redactor.redact(message))

    return safe_log


# ---------------------------------------------------------------------------
# SSRF 가드
# ---------------------------------------------------------------------------

def normalize_host(value: Any) -> str:
    if not isinstance(value, str):
        raise SecurityError("host must be a string")
    host = value.strip().lower().rstrip(".")
    if not host or not HOSTNAME_PATTERN.match(host) or ".." in host:
        raise SecurityError(f"invalid host: {value!r}")
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        raise SecurityError(f"IP literal is not allowed: {value!r}")
    return host


def normalize_allow_hosts(allow_hosts: Sequence[Any]) -> List[str]:
    if allow_hosts is None:
        return []
    if isinstance(allow_hosts, str):
        allow_hosts = [allow_hosts]
    if not isinstance(allow_hosts, (list, tuple, set, frozenset)):
        raise SecurityError("allow_hosts must be a list of hostnames")
    out: List[str] = []
    for entry in allow_hosts:
        if not isinstance(entry, str):
            raise SecurityError("allow_hosts entries must be strings")
        text = entry.strip().lower().rstrip(".")
        if text == "*":
            raise SecurityError("wildcard '*' is not allowed in allow_hosts")
        if text.startswith("*."):
            suffix = normalize_host(text[2:])
            normalized = "*." + suffix
        else:
            normalized = normalize_host(text)
        if normalized not in out:
            out.append(normalized)
    return out


def host_allowed(host: str, allow_hosts: Sequence[str]) -> bool:
    host = normalize_host(host) if host else ""
    for entry in allow_hosts:
        if entry.startswith("*."):
            suffix = entry[1:]  # ".example.com"
            if host.endswith(suffix) and len(host) > len(suffix):
                return True
        elif host == entry:
            return True
    return False


def _strip_ipv4_mapped(ip: ipaddress._BaseAddress) -> ipaddress._BaseAddress:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return ip.ipv4_mapped
    return ip


def is_forbidden_ip(ip_text: str) -> bool:
    """사설/루프백/링크로컬/예약/멀티캐스트/미지정 등 공용 인터넷이 아닌 IP면 True."""
    try:
        ip = ipaddress.ip_address(str(ip_text).strip().strip("[]"))
    except ValueError:
        return True
    ip = _strip_ipv4_mapped(ip)
    if (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast
            or ip.is_reserved or ip.is_unspecified):
        return True
    try:
        return not ip.is_global
    except Exception:
        return True


def default_resolver(host: str, port: int = 443) -> List[str]:
    """호스트의 모든 IP 주소를 돌려준다 (실패 시 빈 목록)."""
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError:
        return []
    addresses: List[str] = []
    for info in infos:
        sockaddr = info[4] if len(info) > 4 else None
        if sockaddr and sockaddr[0] not in addresses:
            addresses.append(str(sockaddr[0]))
    return addresses


def validate_public_url(url: Any, allow_hosts: Optional[Sequence[str]] = None, *,
                        resolver: Optional[Callable[[str, int], List[str]]] = None,
                        require_allowlist: bool = True,
                        check_dns: bool = True) -> str:
    """HTTPS + 공용 호스트 + allow_hosts + DNS 결과 검증을 모두 통과해야 돌려준다."""
    if not isinstance(url, str):
        raise SSRFBlocked("URL must be a string")
    text = url.strip()
    if not text or len(text) > MAX_URL_LENGTH:
        raise SSRFBlocked("URL is empty or too long")
    if any(ord(ch) < 0x21 or ord(ch) == 0x7F for ch in text):
        raise SSRFBlocked("URL contains whitespace or control characters")
    parsed = urlparse.urlsplit(text)
    if parsed.scheme.lower() != "https":
        raise SSRFBlocked("HTTPS only (rejected scheme)")
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise SSRFBlocked("URL must not contain userinfo (@)")
    raw_host = parsed.hostname
    if not raw_host:
        raise SSRFBlocked("URL has no host")
    host = raw_host.strip().lower().rstrip(".")
    if host.startswith("[") or host.endswith("]") or ":" in host:
        raise SSRFBlocked("IP literal hosts are not allowed")
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        raise SSRFBlocked("IP literal hosts are not allowed")
    if not HOSTNAME_PATTERN.match(host) or ".." in host:
        raise SSRFBlocked("URL host is invalid")
    if host in BLOCKED_HOSTNAMES or any(host.endswith(suffix) for suffix in BLOCKED_HOST_SUFFIXES):
        raise SSRFBlocked("localhost/internal hostnames are not allowed")
    try:
        port = parsed.port
    except ValueError:
        raise SSRFBlocked("URL has an invalid port") from None
    if port is not None and port != 443:
        raise SSRFBlocked("only the default HTTPS port (443) is allowed")

    if require_allowlist:
        normalized = normalize_allow_hosts(list(allow_hosts or []))
        if not normalized:
            raise SSRFBlocked("allow_hosts is empty (deny by default)")
        if not host_allowed(host, normalized):
            raise SSRFBlocked(f"host is not in allow_hosts: {host}")

    if check_dns:
        resolve = resolver or default_resolver
        try:
            addresses = list(resolve(host, 443) or [])
        except Exception:
            addresses = []
        if not addresses:
            raise SSRFBlocked(f"could not resolve host: {host}")
        for address in addresses:
            if is_forbidden_ip(address):
                raise SSRFBlocked(f"host resolves to a non-public address: {host}")
    return text


# ---------------------------------------------------------------------------
# HTTP 전송 계층 (리다이렉트는 직접 검증해서 따라간다)
# ---------------------------------------------------------------------------

class HttpResponse:
    __slots__ = ("status", "headers", "body")

    def __init__(self, status: int, headers: Optional[Dict[str, Any]] = None, body: Any = b"") -> None:
        self.status = int(status)
        self.headers = {str(k).lower(): str(v) for k, v in (headers or {}).items()}
        if isinstance(body, bytes):
            self.body = body
        elif isinstance(body, str):
            self.body = body.encode("utf-8")
        elif body is None:
            self.body = b""
        else:
            self.body = json.dumps(body, ensure_ascii=False).encode("utf-8")

    def json(self) -> Any:
        if not self.body:
            return None
        return json.loads(self.body.decode("utf-8-sig", errors="replace"))

    def text(self) -> str:
        return self.body.decode("utf-8", errors="replace")


class _NoRedirectHandler(urlrequest.HTTPRedirectHandler):
    """urllib 이 리다이렉트를 자동으로 따라가지 않게 한다."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401
        return None


class UrllibTransport:
    """표준 라이브러리 urllib 기반 전송 계층. 3xx 를 그대로 돌려준다."""

    def __init__(self) -> None:
        self._opener = urlrequest.build_opener(_NoRedirectHandler())

    def request(self, method: str, url: str, headers: Optional[Dict[str, str]] = None,
                body: Any = None, timeout: float = 15) -> HttpResponse:
        hdrs = dict(headers or {})
        data = None
        if body is not None:
            if isinstance(body, bytes):
                data = body
            elif isinstance(body, str):
                data = body.encode("utf-8")
            else:
                data = json.dumps(body, ensure_ascii=False).encode("utf-8")
                hdrs.setdefault("Content-Type", "application/json")
        req = urlrequest.Request(url, data=data, headers=hdrs, method=method)
        try:
            with self._opener.open(req, timeout=timeout) as resp:
                status = getattr(resp, "status", 200)
                resp_headers = {k: v for k, v in resp.headers.items()}
                return HttpResponse(status, resp_headers, resp.read())
        except urlerror.HTTPError as exc:
            try:
                payload = exc.read()
            except Exception:
                payload = b""
            resp_headers = {}
            if exc.headers is not None:
                try:
                    resp_headers = {k: v for k, v in exc.headers.items()}
                except Exception:
                    resp_headers = {}
            return HttpResponse(exc.code, resp_headers, payload)
        except (urlerror.URLError, TimeoutError, OSError) as exc:
            # URL 에 토큰(텔레그램 봇 등)이 들어갈 수 있어 예외 문자열을 그대로 전달하지 않는다.
            raise NetworkError(f"network error: {type(exc).__name__}") from None


def follow_safe_request(url: str, *, allow_hosts: Sequence[str], transport: Any = None,
                        method: str = "GET", headers: Optional[Dict[str, str]] = None,
                        body: Any = None, timeout: float = 15,
                        max_redirects: int = DEFAULT_MAX_REDIRECTS,
                        max_bytes: int = MAX_SAFE_RESPONSE_BYTES,
                        resolver: Optional[Callable[[str, int], List[str]]] = None,
                        check_dns: bool = True,
                        require_allowlist: bool = True) -> Tuple[str, HttpResponse]:
    """SSRF 가드를 통과한 요청만 보내고, 리다이렉트도 매 홉 다시 검증한다."""
    current = validate_public_url(
        url, allow_hosts, resolver=resolver, check_dns=check_dns,
        require_allowlist=require_allowlist,
    )
    transport = transport or UrllibTransport()
    req_headers = {"Accept": "*/*", "User-Agent": "s21-worker/security"}
    if headers:
        req_headers.update(headers)
    for hop in range(max_redirects + 1):
        try:
            resp = transport.request(method, current, req_headers, body, timeout)
        except SecurityError:
            raise
        except Exception as exc:
            raise NetworkError(f"request failed: {type(exc).__name__}") from None
        status = int(resp.status)
        if status in (301, 302, 303, 307, 308):
            if method != "GET":
                raise NetworkError("redirect not followed for non-GET request")
            location = resp.headers.get("location") or resp.headers.get("Location")
            if not location:
                raise NetworkError(f"redirect without Location header (HTTP {status})")
            if hop >= max_redirects:
                raise SSRFBlocked("too many redirects")
            next_url = urlparse.urljoin(current, location.strip())
            current = validate_public_url(
                next_url, allow_hosts, resolver=resolver, check_dns=check_dns,
                require_allowlist=require_allowlist,
            )
            continue
        if len(resp.body or b"") > max_bytes:
            raise NetworkError("response larger than allowed")
        return current, resp
    raise SSRFBlocked("too many redirects")


def safe_check_url(url: str, *, allow_hosts: Sequence[str], transport: Any = None,
                   timeout: float = 10, max_redirects: int = DEFAULT_MAX_REDIRECTS,
                   resolver: Optional[Callable[[str, int], List[str]]] = None,
                   check_dns: bool = True) -> Dict[str, Any]:
    """단일 URL 안전 점검 결과를 돌려준다 (예외를 결과 dict 로 정리)."""
    started = time.perf_counter()
    try:
        final_url, resp = follow_safe_request(
            url, allow_hosts=allow_hosts, transport=transport, timeout=timeout,
            max_redirects=max_redirects, resolver=resolver, check_dns=check_dns,
        )
    except SSRFBlocked as exc:
        return {
            "ok": False,
            "error_type": "ssrf",
            "error": str(exc),
            "status": None,
            "latency_ms": round((time.perf_counter() - started) * 1000.0, 1),
            "final_url": None,
        }
    except NetworkError as exc:
        return {
            "ok": False,
            "error_type": "network",
            "error": str(exc),
            "status": None,
            "latency_ms": round((time.perf_counter() - started) * 1000.0, 1),
            "final_url": None,
        }
    latency_ms = round((time.perf_counter() - started) * 1000.0, 1)
    ok = 200 <= int(resp.status) < 300
    return {
        "ok": ok,
        "error_type": None if ok else "http",
        "error": None if ok else f"HTTP {resp.status}",
        "status": int(resp.status),
        "latency_ms": latency_ms,
        "final_url": final_url,
    }

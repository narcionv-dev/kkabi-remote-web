"""테스트용 공용 fake (unittest discover 대상 아님)."""

from __future__ import annotations

from typing import Any, Callable, Dict, List, Optional

from security import HttpResponse

PUBLIC_IP = "93.184.216.34"
PUBLIC_IP_2 = "151.101.1.69"


def public_resolver(host: str, port: int = 443) -> List[str]:
    return [PUBLIC_IP]


def public_resolver_2(host: str, port: int = 443) -> List[str]:
    return [PUBLIC_IP_2, "2606:2800:220:1:248:1893:25c8:1946"]


def private_resolver(host: str, port: int = 443) -> List[str]:
    return ["10.0.0.5"]


def loopback_resolver(host: str, port: int = 443) -> List[str]:
    return ["127.0.0.1"]


def linklocal_resolver(host: str, port: int = 443) -> List[str]:
    return ["169.254.169.254"]


def empty_resolver(host: str, port: int = 443) -> List[str]:
    return []


class FakeTransport:
    """handler(method, url, headers, body, timeout) -> HttpResponse 또는 리스트 소진."""

    def __init__(self, handler: Any) -> None:
        if isinstance(handler, list):
            queue = list(handler)

            def handler_from_list(*_args):
                if not queue:
                    raise AssertionError("FakeTransport queue exhausted")
                return queue.pop(0)

            handler = handler_from_list
        self.handler = handler
        self.requests: List[Dict[str, Any]] = []

    def request(self, method: str, url: str, headers: Optional[Dict[str, str]] = None,
                body: Any = None, timeout: float = 15) -> Any:
        self.requests.append({"method": method, "url": url, "headers": dict(headers or {}),
                              "body": body, "timeout": timeout})
        result = self.handler(method, url, headers, body, timeout)
        if isinstance(result, list):
            if not result:
                raise AssertionError("FakeTransport queue exhausted")
            result = result.pop(0)
        if isinstance(result, HttpResponse):
            return result
        return HttpResponse(result.get("status", 200), result.get("headers"), result.get("body", b""))


def json_response(payload: Any, status: int = 200, headers: Optional[Dict[str, Any]] = None) -> HttpResponse:
    return HttpResponse(status, headers, payload)

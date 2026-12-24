#!/usr/bin/env python3
"""llm_client.py — 선택적 AI 브리지 (표준 라이브러리 HTTP, 기본 비활성).

`LLM_API_KEY` 가 비어 있으면 완전히 비활성이다. 키가 있을 때만 OpenAI 호환
(`/chat/completions`) 또는 Gemini REST(`generateContent`) 엔드포인트를 호출한다.

환경변수:
  LLM_PROVIDER   openai | openai-compatible | gemini   (기본 openai)
  LLM_API_KEY    (비어 있으면 비활성)
  LLM_MODEL      (기본: openai=gpt-4o-mini, gemini=gemini-1.5-flash)
  LLM_BASE_URL   (선택, HTTPS 만 허용)
  LLM_TIMEOUT_SECONDS (기본 20, 1..60)
  LLM_MAX_TOKENS (기본 512, 최대 2048)

보안: HTTPS + 공용 호스트(SSRF 가드), 엄격한 timeout, max tokens 상한,
오류 메시지 비밀값 가리기(SecretRedactor).
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional
from urllib import parse as urlparse

from security import (
    SecretRedactor, SSRFBlocked, SecurityError, UrllibTransport, make_safe_logger,
    validate_public_url,
)

VERSION = "2.0.0"
OPENAI_DEFAULT_BASE = "https://api.openai.com/v1"
GEMINI_DEFAULT_BASE = "https://generativelanguage.googleapis.com"
DEFAULT_MODELS = {"openai": "gpt-4o-mini", "gemini": "gemini-1.5-flash"}
HARD_MAX_TOKENS = 2048
MAX_PROMPT_CHARS = 12000


class LLMError(Exception):
    """LLM 호출 오류. 비밀값을 메시지에 담지 않는다."""


class LLMDisabled(LLMError):
    """LLM_API_KEY 가 없어 비활성 상태."""


class LLMConfigError(LLMError):
    """LLM 설정 오류."""


@dataclass
class LLMConfig:
    provider: str
    api_key: str
    model: str
    base_url: str
    timeout_seconds: float
    max_tokens: int

    @property
    def enabled(self) -> bool:
        return bool(self.api_key.strip())


def load_llm_config(env: Optional[Dict[str, Any]] = None) -> LLMConfig:
    env = env or {}
    provider_raw = str(env.get("LLM_PROVIDER") or "openai").strip().lower()
    if provider_raw in ("openai-compatible", "openai_compatible", "compatible"):
        provider = "openai"
    elif provider_raw in ("google", "gemini"):
        provider = "gemini"
    elif provider_raw == "openai":
        provider = "openai"
    else:
        raise LLMConfigError(f"unsupported LLM_PROVIDER: {provider_raw!r}")
    api_key = str(env.get("LLM_API_KEY") or "").strip()
    model = str(env.get("LLM_MODEL") or "").strip() or DEFAULT_MODELS[provider]
    base_url = str(env.get("LLM_BASE_URL") or "").strip()
    if not base_url:
        base_url = OPENAI_DEFAULT_BASE if provider == "openai" else GEMINI_DEFAULT_BASE
    try:
        timeout = float(env.get("LLM_TIMEOUT_SECONDS") or 20)
    except (TypeError, ValueError):
        raise LLMConfigError("LLM_TIMEOUT_SECONDS must be a number") from None
    if not (1 <= timeout <= 60):
        raise LLMConfigError("LLM_TIMEOUT_SECONDS must be 1..60")
    try:
        max_tokens = int(env.get("LLM_MAX_TOKENS") or 512)
    except (TypeError, ValueError):
        raise LLMConfigError("LLM_MAX_TOKENS must be an integer") from None
    if max_tokens < 1:
        raise LLMConfigError("LLM_MAX_TOKENS must be >= 1")
    max_tokens = min(max_tokens, HARD_MAX_TOKENS)
    if api_key:
        try:
            validate_public_url(base_url, [urlparse.urlsplit(base_url).hostname or ""],
                                require_allowlist=True, check_dns=False)
        except (SSRFBlocked, SecurityError) as exc:
            raise LLMConfigError(f"LLM_BASE_URL rejected: {exc}") from None
    return LLMConfig(provider=provider, api_key=api_key, model=model, base_url=base_url.rstrip("/"),
                     timeout_seconds=timeout, max_tokens=max_tokens)


class LLMClient:
    """OpenAI 호환 / Gemini REST 를 호출하는 최소 클라이언트."""

    def __init__(self, config: LLMConfig, *, transport: Any = None,
                 resolver: Any = None, log: Optional[Callable[[str], None]] = None) -> None:
        self.config = config
        self.transport = transport or UrllibTransport()
        self.resolver = resolver
        self.log = log or (lambda msg: None)
        self.redactor = SecretRedactor([config.api_key])

    @property
    def enabled(self) -> bool:
        return self.config.enabled

    def complete(self, prompt: str, *, system: Optional[str] = None,
                 max_tokens: Optional[int] = None) -> str:
        if not self.enabled:
            raise LLMDisabled("LLM_API_KEY is blank (LLM bridge disabled)")
        if not isinstance(prompt, str) or not prompt.strip():
            raise LLMError("prompt is empty")
        if len(prompt) > MAX_PROMPT_CHARS:
            prompt = prompt[:MAX_PROMPT_CHARS]
        tokens = self.config.max_tokens
        if max_tokens is not None:
            if isinstance(max_tokens, bool) or not isinstance(max_tokens, int) or max_tokens < 1:
                raise LLMError("max_tokens must be a positive integer")
            tokens = min(max_tokens, self.config.max_tokens, HARD_MAX_TOKENS)

        host = urlparse.urlsplit(self.config.base_url).hostname or ""
        try:
            base = validate_public_url(
                self.config.base_url, [host], resolver=self.resolver,
                require_allowlist=True, check_dns=True,
            ).rstrip("/")
        except (SSRFBlocked, SecurityError) as exc:
            raise LLMError(f"LLM base URL rejected: {exc}") from None

        if self.config.provider == "gemini":
            return self._complete_gemini(base, prompt, system, tokens)
        return self._complete_openai(base, prompt, system, tokens)

    def _post_json(self, url: str, headers: Dict[str, str], payload: Dict[str, Any]) -> Dict[str, Any]:
        try:
            resp = self.transport.request("POST", url, headers, payload, self.config.timeout_seconds)
        except Exception as exc:
            raise LLMError(f"network error: {type(exc).__name__}") from None
        if not (200 <= int(resp.status) < 300):
            message = ""
            try:
                data = resp.json()
                if isinstance(data, dict):
                    err = data.get("error")
                    if isinstance(err, dict):
                        message = str(err.get("message") or "")
                    elif isinstance(err, str):
                        message = err
            except Exception:
                message = ""
            message = self.redactor.redact(message)[:200]
            raise LLMError(f"LLM HTTP {resp.status}: {message or 'request failed'}")
        try:
            data = resp.json()
        except ValueError:
            raise LLMError("LLM response is not valid JSON") from None
        if not isinstance(data, dict):
            raise LLMError("LLM response must be a JSON object")
        return data

    def _complete_openai(self, base: str, prompt: str, system: Optional[str], tokens: int) -> str:
        url = base + "/chat/completions"
        messages: List[Dict[str, str]] = []
        if system:
            messages.append({"role": "system", "content": str(system)[:4000]})
        messages.append({"role": "user", "content": prompt})
        payload = {
            "model": self.config.model,
            "messages": messages,
            "max_tokens": tokens,
            "temperature": 0.2,
        }
        headers = {
            "Authorization": f"Bearer {self.config.api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": f"s21-worker-llm/{VERSION}",
        }
        data = self._post_json(url, headers, payload)
        choices = data.get("choices")
        if not isinstance(choices, list) or not choices:
            raise LLMError("LLM response has no choices")
        first = choices[0]
        message = first.get("message") if isinstance(first, dict) else None
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, str):
            raise LLMError("LLM response has no text content")
        return content.strip()

    def _complete_gemini(self, base: str, prompt: str, system: Optional[str], tokens: int) -> str:
        url = f"{base}/v1beta/models/{self.config.model}:generateContent"
        payload: Dict[str, Any] = {
            "contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "generationConfig": {"maxOutputTokens": tokens, "temperature": 0.2},
        }
        if system:
            payload["systemInstruction"] = {"parts": [{"text": str(system)[:4000]}]}
        headers = {
            "x-goog-api-key": self.config.api_key,
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": f"s21-worker-llm/{VERSION}",
        }
        data = self._post_json(url, headers, payload)
        candidates = data.get("candidates")
        if not isinstance(candidates, list) or not candidates:
            raise LLMError("LLM response has no candidates")
        content = candidates[0].get("content") if isinstance(candidates[0], dict) else None
        parts = content.get("parts") if isinstance(content, dict) else None
        if not isinstance(parts, list):
            raise LLMError("LLM response has no parts")
        texts = [p.get("text") for p in parts if isinstance(p, dict) and isinstance(p.get("text"), str)]
        if not texts:
            raise LLMError("LLM response has no text content")
        return "".join(texts).strip()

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

import hashlib
import json
import os
import re
import time
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib import parse as urlparse

from security import (
    SecretRedactor, SSRFBlocked, SecurityError, UrllibTransport, make_safe_logger,
    validate_public_url,
)

VERSION = "2.1.1"
OPENAI_DEFAULT_BASE = "https://api.openai.com/v1"
GEMINI_DEFAULT_BASE = "https://generativelanguage.googleapis.com"
# Groq 무료 티어 폴백 (OpenAI 호환 엔드포인트 · 유료 크레딧 미사용)
GROQ_DEFAULT_BASE = "https://api.groq.com/openai/v1"
GROQ_DEFAULT_MODEL = "llama-3.3-70b-versatile"
# OpenRouter 무료(:free) 3단 폴백 (OpenAI 호환 · ":free" 모델만 허용 · 유료 크레딧 미사용)
OPENROUTER_DEFAULT_BASE = "https://openrouter.ai/api/v1"
# 살아 있는 무료 모델(2026-12-31 OpenRouter /models 조회 기준 · 반드시 ":free" 로 끝난다)
OPENROUTER_DEFAULT_MODEL = "z-ai/glm-5.3:free"
OPENROUTER_FREE_SUFFIX = ":free"
DEFAULT_MODELS = {"openai": "gpt-4o-mini", "gemini": "gemini-1.5-flash"}
HARD_MAX_TOKENS = 2048
MAX_PROMPT_CHARS = 12000

# §9 LLM Token Saver — 요청 목적별 입력 글자수 / 출력 토큰 예산 (기본값, config.log→llm 로 재정의 가능)
TASK_BUDGETS: Dict[str, Dict[str, int]] = {
    "ask": {"max_input_chars": 6000, "max_output_tokens": 300},
    "coding": {"max_input_chars": 12000, "max_output_tokens": 1500},
}
MIN_TASK_INPUT_CHARS = 100
DEFAULT_CACHE_TTL_SECONDS = 900      # 15분 (10~30분)
DEFAULT_CACHE_MAX_ENTRIES = 200
MAX_CACHE_TTL_SECONDS = 86400
MAX_CACHE_ENTRIES = 2000
# 민감 프롬프트 판정 — 비밀값 패턴/키워드가 있으면 캐시하지 않는다.
_SENSITIVE_PROMPT_RE = re.compile(
    r"(?i)(api[_-]?key|access[_-]?token|secret|password|passwd|bearer\s|authorization\s*[:=]|"
    r"private\s+key|gh[pousr]_|github_pat_|sk-[A-Za-z0-9_-]{16,}|AIza[0-9A-Za-z_-]{20,})"
)


class LLMError(Exception):
    """LLM 호출 오류. 비밀값을 메시지에 담지 않는다."""


class LLMDisabled(LLMError):
    """LLM_API_KEY 가 없어 비활성 상태."""


class LLMConfigError(LLMError):
    """LLM 설정 오류."""


class LLMTransientError(LLMError):
    """폴백 전환 대상 오류 — HTTP 429 · 5xx · timeout/네트워크 오류 · 응답 invalid JSON."""


class LLMInvalidResponseError(LLMTransientError):
    """LLM HTTP 응답 본문이 JSON 이 아님 (폴백 대상)."""


def _clamp_int(value: Any, default: int, low: int, high: int) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    try:
        num = int(value)
    except (TypeError, ValueError):
        return default
    return max(low, min(high, num))


def normalize_budgets(raw: Any = None) -> Dict[str, Dict[str, int]]:
    """요청별 budget 설정을 검증·기본값과 합친다 (기본 ask/coding, 불량 값은 기본값 폴백)."""
    out: Dict[str, Dict[str, int]] = {key: dict(spec) for key, spec in TASK_BUDGETS.items()}
    if not isinstance(raw, dict):
        return out
    for task in ("ask", "coding"):
        spec = raw.get(task)
        if not isinstance(spec, dict):
            continue
        out[task] = {
            "max_input_chars": _clamp_int(spec.get("max_input_chars"), out[task]["max_input_chars"],
                                          MIN_TASK_INPUT_CHARS, MAX_PROMPT_CHARS),
            "max_output_tokens": _clamp_int(spec.get("max_output_tokens"), out[task]["max_output_tokens"],
                                            1, HARD_MAX_TOKENS),
        }
    return out


def normalize_fallback_settings(raw: Any = None) -> Dict[str, Any]:
    """폴백 설정 정규화 — 옵트인 기본 비활성 (`llm.fallback.groq.enabled is True` 일 때만).

    OpenRouter 는 `OPENROUTER_API_KEY` 환경변수가 있을 때만 켜지는 키 옵트인이고,
    config 에 `llm.fallback.openrouter.enabled: false` 를 명시하면 끌 수 있다.
    (openrouter 키를 넣지 않으면 기존 반환 모양 그대로 — 호환 유지)
    """
    out: Dict[str, Any] = {"groq": {"enabled": False}}
    if isinstance(raw, dict):
        groq = raw.get("groq")
        if isinstance(groq, dict) and groq.get("enabled") is True:
            out["groq"]["enabled"] = True
        openrouter = raw.get("openrouter")
        if isinstance(openrouter, dict) and openrouter.get("enabled") is False:
            out["openrouter"] = {"enabled": False}
    return out


def normalize_cache_settings(raw: Any = None) -> Dict[str, Any]:
    """반복 질문 캐시 설정 — 기본 enabled=True, TTL 900초, 상한 200건."""
    cfg: Dict[str, Any] = {"enabled": True, "ttl_seconds": DEFAULT_CACHE_TTL_SECONDS,
                           "max_entries": DEFAULT_CACHE_MAX_ENTRIES}
    if isinstance(raw, dict):
        if isinstance(raw.get("enabled"), bool):
            cfg["enabled"] = raw["enabled"]
        cfg["ttl_seconds"] = _clamp_int(raw.get("ttl_seconds"), DEFAULT_CACHE_TTL_SECONDS,
                                        1, MAX_CACHE_TTL_SECONDS)
        cfg["max_entries"] = _clamp_int(raw.get("max_entries"), DEFAULT_CACHE_MAX_ENTRIES,
                                        1, MAX_CACHE_ENTRIES)
    return cfg


def compact_prompt(text: Any, *, dedupe_lines: bool = False) -> str:
    """불필요한 context 정리 — 줄 끝 공백 제거, 2줄 이상 빈 줄 축소, (선택) 연속 중복 줄 제거."""
    raw = str(text if text is not None else "")
    out: List[str] = []
    prev: Optional[str] = None
    blank_run = 0
    for line in raw.splitlines():
        line = line.rstrip()
        if not line:
            blank_run += 1
            if blank_run > 1:
                continue
        else:
            if dedupe_lines and line == prev:
                continue
            blank_run = 0
        out.append(line)
        prev = line
    return "\n".join(out).strip()


def is_sensitive_prompt(text: Any, redactor: Optional[SecretRedactor] = None) -> bool:
    """API 키·토큰·비밀번호 같은 민감 내용이 있는 프롬프트인지 (그러면 캐시 금지)."""
    raw = str(text if text is not None else "")
    if not raw:
        return False
    if _SENSITIVE_PROMPT_RE.search(raw):
        return True
    if redactor is not None and redactor.redact(raw) != raw:
        return True
    return False


@dataclass
class LLMConfig:
    provider: str
    api_key: str
    model: str
    base_url: str
    timeout_seconds: float
    max_tokens: int
    # Groq 무료 폴백 (환경변수 GROQ_API_KEY 가 있을 때만 채워짐 — 활성화는 config 옵트인)
    groq_api_key: str = ""
    groq_model: str = GROQ_DEFAULT_MODEL
    groq_base_url: str = GROQ_DEFAULT_BASE
    # OpenRouter :free 폴백 (OPENROUTER_API_KEY 가 있을 때만 옵트인 — ":free" 모델이 아니면 키를 비워 fail-closed)
    openrouter_api_key: str = ""
    openrouter_model: str = OPENROUTER_DEFAULT_MODEL
    openrouter_base_url: str = OPENROUTER_DEFAULT_BASE
    openrouter_rejected_reason: str = ""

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
    # Groq 폴백 — 키는 환경변수에서만 읽는다. 잘못된 GROQ_BASE_URL 은 폴백만 비활성(주 프로바이더 보존).
    groq_api_key = str(env.get("GROQ_API_KEY") or "").strip()
    groq_model = str(env.get("GROQ_MODEL") or "").strip() or GROQ_DEFAULT_MODEL
    groq_base_url = str(env.get("GROQ_BASE_URL") or "").strip() or GROQ_DEFAULT_BASE
    if groq_api_key:
        try:
            validate_public_url(groq_base_url, [urlparse.urlsplit(groq_base_url).hostname or ""],
                                require_allowlist=True, check_dns=False)
        except (SSRFBlocked, SecurityError):
            groq_api_key = ""
    # OpenRouter :free 폴백 — 키가 있을 때만 옵트인. 유료 모델 절대 금지: ":free" 로 끝나지 않으면
    # 키를 비워 fail-closed 로 거부하고 이유만 남긴다(모델 값이 비밀값일 수 있으므로 원문은 로그하지 않는다).
    openrouter_api_key = str(env.get("OPENROUTER_API_KEY") or "").strip()
    openrouter_model = str(env.get("OPENROUTER_MODEL") or "").strip() or OPENROUTER_DEFAULT_MODEL
    openrouter_base_url = str(env.get("OPENROUTER_BASE_URL") or "").strip() or OPENROUTER_DEFAULT_BASE
    openrouter_rejected_reason = ""
    if openrouter_api_key:
        if not (openrouter_model.endswith(OPENROUTER_FREE_SUFFIX)
                and len(openrouter_model) > len(OPENROUTER_FREE_SUFFIX)):
            openrouter_rejected_reason = ("OPENROUTER_MODEL is not a ':free' model "
                                         "(paid model rejected, fail-closed)")
            openrouter_api_key = ""
        else:
            try:
                validate_public_url(
                    openrouter_base_url,
                    [urlparse.urlsplit(openrouter_base_url).hostname or ""],
                    require_allowlist=True, check_dns=False)
            except (SSRFBlocked, SecurityError):
                openrouter_rejected_reason = "OPENROUTER_BASE_URL rejected (fail-closed)"
                openrouter_api_key = ""
    return LLMConfig(provider=provider, api_key=api_key, model=model, base_url=base_url.rstrip("/"),
                     timeout_seconds=timeout, max_tokens=max_tokens,
                     groq_api_key=groq_api_key, groq_model=groq_model,
                     groq_base_url=groq_base_url.rstrip("/"),
                     openrouter_api_key=openrouter_api_key, openrouter_model=openrouter_model,
                     openrouter_base_url=openrouter_base_url.rstrip("/"),
                     openrouter_rejected_reason=openrouter_rejected_reason)


class LLMClient:
    """OpenAI 호환 / Gemini REST 를 호출하는 최소 클라이언트."""

    def __init__(self, config: LLMConfig, *, transport: Any = None,
                 resolver: Any = None, log: Optional[Callable[[str], None]] = None,
                 budgets: Any = None, cache: Any = None,
                 clock: Optional[Callable[[], float]] = None,
                 fallback: Any = None) -> None:
        self.config = config
        self.transport = transport or UrllibTransport()
        self.resolver = resolver
        self.log = log or (lambda msg: None)
        self.redactor = SecretRedactor(
            [config.api_key, config.groq_api_key, config.openrouter_api_key])
        self.budgets = normalize_budgets(budgets)
        self.cache_settings = normalize_cache_settings(cache)
        self.fallback_settings = normalize_fallback_settings(fallback)
        self._clock = clock or time.time
        self._cache: Dict[str, Tuple[float, str]] = {}
        self.cache_hits = 0
        self.cache_misses = 0
        self.last_usage: Dict[str, Any] = {}
        if config.openrouter_rejected_reason:
            self.log(self.redactor.redact(
                f"[llm] openrouter fallback disabled: {config.openrouter_rejected_reason}"))

    @property
    def enabled(self) -> bool:
        return self.config.enabled

    @property
    def groq_available(self) -> bool:
        """Groq 폴백 사용 가능 — config 옵트인 + GROQ_API_KEY 설정 둘 다 필요."""
        return bool(self.fallback_settings["groq"]["enabled"] and self.config.groq_api_key)

    @property
    def openrouter_available(self) -> bool:
        """OpenRouter :free 폴백 사용 가능 — OPENROUTER_API_KEY 옵트인 + ":free" 모델 + config 강제 해제 아님."""
        if not self.config.openrouter_api_key:
            return False
        if not self.config.openrouter_model.endswith(OPENROUTER_FREE_SUFFIX):
            return False
        return self.fallback_settings.get("openrouter", {}).get("enabled") is not False

    @property
    def fallback_available(self) -> bool:
        """무료 폴백 중 하나라도 사용 가능 — Groq(옵트인) 또는 OpenRouter(:free 키 옵트인)."""
        return bool(self.groq_available or self.openrouter_available)

    def budget_for(self, task: Any) -> Dict[str, int]:
        """요청 목적(ask/coding)의 budget — 미지정·미상이면 가장 작은 ask budget 으로 보수적 적용."""
        key = str(task or "ask").strip().lower()
        return dict(self.budgets.get(key) or self.budgets["ask"])

    def complete_with_task(self, task: str, prompt: str, *, system: Optional[str] = None) -> str:
        """§9 목적별 budget(입력 글자수·출력 토큰) + 반복 질문 TTL 캐시를 적용해 호출한다.

        민감 프롬프트(API 키·토큰 포함)는 캐시하지 않는다. 반환값은 평문 답변.
        """
        if not self.enabled:
            raise LLMDisabled("LLM_API_KEY is blank (LLM bridge disabled)")
        if not isinstance(prompt, str) or not prompt.strip():
            raise LLMError("prompt is empty")
        task_key = str(task or "ask").strip().lower() or "ask"
        budget = self.budget_for(task_key)
        dedupe_lines = task_key == "ask"
        prompt_text = compact_prompt(prompt, dedupe_lines=dedupe_lines)
        max_chars = int(budget["max_input_chars"])
        if len(prompt_text) > max_chars:
            prompt_text = prompt_text[:max_chars]
        self.last_usage = {"task": task_key, "input_chars": len(prompt_text),
                           "max_output_tokens": int(budget["max_output_tokens"]),
                           "cached": False}
        cache_key: Optional[str] = None
        ttl = int(self.cache_settings["ttl_seconds"])
        max_entries = int(self.cache_settings["max_entries"])
        if (self.cache_settings["enabled"] and not is_sensitive_prompt(prompt_text, self.redactor)):
            cache_key = hashlib.sha256(
                f"{task_key}\n{system or ''}\n{prompt_text}".encode("utf-8")).hexdigest()
            now = float(self._clock())
            hit = self._cache.get(cache_key)
            if isinstance(hit, tuple) and len(hit) == 2 and now < float(hit[0]):
                self.cache_hits += 1
                self.last_usage["cached"] = True
                return str(hit[1])
            if cache_key in self._cache:
                self._cache.pop(cache_key, None)
        self.cache_misses += 1
        answer = self.complete(prompt_text, system=system,
                               max_tokens=int(budget["max_output_tokens"]),
                               respect_config_limit=False)
        if cache_key is not None:
            now = float(self._clock())
            self._cache[cache_key] = (now + float(ttl), answer)
            if len(self._cache) > max_entries:
                for key in sorted(self._cache, key=lambda k: self._cache[k][0])[: len(self._cache) - max_entries]:
                    self._cache.pop(key, None)
        return answer

    def clear_cache(self) -> None:
        self._cache.clear()

    def complete_with_task_fallback(self, task: str, prompt: str, *,
                                    system: Optional[str] = None) -> str:
        """무료 폴백 체인(Groq → OpenRouter :free)을 직접 1회씩 호출 — 주 프로바이더가 invalid JSON 을 돌려줬을 때 재시도용."""
        if not self.fallback_available:
            raise LLMDisabled("Free fallback is disabled (GROQ_API_KEY / OPENROUTER_API_KEY missing)")
        if not isinstance(prompt, str) or not prompt.strip():
            raise LLMError("prompt is empty")
        task_key = str(task or "ask").strip().lower() or "ask"
        budget = self.budget_for(task_key)
        prompt_text = compact_prompt(prompt, dedupe_lines=(task_key == "ask"))
        max_chars = int(budget["max_input_chars"])
        if len(prompt_text) > max_chars:
            prompt_text = prompt_text[:max_chars]
        tokens = min(int(budget["max_output_tokens"]), HARD_MAX_TOKENS)
        self.last_usage = {"task": task_key, "input_chars": len(prompt_text),
                           "max_output_tokens": tokens, "cached": False}
        return self._complete_with_fallbacks(prompt_text, system, tokens, reason="invalid_plan")

    def complete(self, prompt: str, *, system: Optional[str] = None,
                 max_tokens: Optional[int] = None, respect_config_limit: bool = True) -> str:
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
            if respect_config_limit:
                tokens = min(max_tokens, self.config.max_tokens, HARD_MAX_TOKENS)
            else:
                tokens = min(max_tokens, HARD_MAX_TOKENS)

        host = urlparse.urlsplit(self.config.base_url).hostname or ""
        try:
            base = validate_public_url(
                self.config.base_url, [host], resolver=self.resolver,
                require_allowlist=True, check_dns=True,
            ).rstrip("/")
        except (SSRFBlocked, SecurityError) as exc:
            raise LLMError(f"LLM base URL rejected: {exc}") from None

        try:
            if self.config.provider == "gemini":
                return self._complete_gemini(base, prompt, system, tokens)
            return self._complete_openai(base, prompt, system, tokens)
        except LLMTransientError as exc:
            # 429 · 5xx · timeout/네트워크 · 응답 invalid JSON·빈 응답에서만 폴백 체인 시도.
            # 4xx 인증/요청 오류(LLMError)는 폴백하지 않고 즉시 실패한다(기존 동작 유지).
            if not self.fallback_available:
                raise
            return self._complete_with_fallbacks(prompt, system, tokens, primary_error=exc)

    @staticmethod
    def _reason_code(exc: Optional[BaseException]) -> str:
        """감사 로그용 짧은 사유 코드 — 응답 본문·키는 절대 넣지 않는다."""
        if exc is None:
            return "unknown"
        text = str(exc)
        match = re.search(r"HTTP (\d{3})", text)
        if match:
            return f"http_{match.group(1)}"
        if isinstance(exc, (TimeoutError, LLMTransientError)) and "timeout" in text.lower():
            return "timeout"
        if "network error" in text:
            kind = re.sub(r"[^A-Za-z0-9_]", "", text.rsplit(":", 1)[-1])[:40]
            return f"network_{kind}" if kind else "network_error"
        if isinstance(exc, LLMInvalidResponseError):
            return "invalid_response"
        if isinstance(exc, LLMDisabled):
            return "disabled"
        return re.sub(r"[^A-Za-z0-9_]", "", type(exc).__name__)[:40] or "error"

    def _complete_with_fallbacks(self, prompt: str, system: Optional[str], tokens: int, *,
                                 primary_error: Optional[BaseException] = None,
                                 reason: Optional[str] = None) -> str:
        """3단 무료 폴백 체인 — Groq(있으면) → OpenRouter :free(있으면).

        각 프로바이더는 1회만 시도하고(재시도 없음 · fail-fast), 429·5xx·404(모델 폐기)·
        timeout/네트워크·빈 응답·invalid JSON 이면 즉시 다음 프로바이더로 넘어간다.
        전환마다 provider·reason·elapsed_ms 만 담은 감사 로그 1줄을 남긴다(키·응답 본문 제외).
        """
        attempts: List[Tuple[str, Callable[[], str]]] = []
        if self.groq_available:
            attempts.append(("groq", lambda: self._complete_groq(prompt, system, tokens)))
        if self.openrouter_available:
            attempts.append(("openrouter", lambda: self._complete_openrouter(prompt, system, tokens)))
        if not attempts:
            if primary_error is not None:
                raise primary_error
            raise LLMError("no fallback provider available")
        started = float(self._clock())
        reason = reason or self._reason_code(primary_error)
        last_error: Optional[LLMError] = None
        for name, call in attempts:
            elapsed_ms = int((float(self._clock()) - started) * 1000)
            self.log(self.redactor.redact(
                f"[llm] fallback provider={name} reason={reason} elapsed_ms={elapsed_ms}"))
            try:
                answer = call()
            except LLMDisabled as exc:
                # 키 없음·설정 해제 등 사용 불가 — 조용히 다음 후보로(fail-safe skip)
                reason = "disabled"
                last_error = exc
                continue
            except LLMError as exc:
                # 폴백 프로바이더의 404(모델 폐기)·4xx·429·5xx·timeout 모두 즉시 다음 후보로.
                reason = self._reason_code(exc)
                last_error = exc
                continue
            if isinstance(self.last_usage, dict):
                self.last_usage["fallback"] = name
            return answer
        if last_error is not None:
            raise last_error
        raise primary_error if primary_error is not None else LLMError("all fallback providers failed")

    def _post_json(self, url: str, headers: Dict[str, str], payload: Dict[str, Any]) -> Dict[str, Any]:
        try:
            resp = self.transport.request("POST", url, headers, payload, self.config.timeout_seconds)
        except Exception as exc:
            # timeout · 네트워크 오류 → 폴백 대상
            raise LLMTransientError(f"network error: {type(exc).__name__}") from None
        status = int(resp.status)
        if not (200 <= status < 300):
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
            error_text = f"LLM HTTP {status}: {message or 'request failed'}"
            if status == 429 or 500 <= status <= 599:
                raise LLMTransientError(error_text)
            raise LLMError(error_text)
        try:
            data = resp.json()
        except ValueError:
            raise LLMInvalidResponseError("LLM response is not valid JSON") from None
        if not isinstance(data, dict):
            raise LLMInvalidResponseError("LLM response must be a JSON object")
        return data

    @staticmethod
    def _extract_openai_content(data: Dict[str, Any]) -> str:
        choices = data.get("choices")
        if not isinstance(choices, list) or not choices:
            raise LLMInvalidResponseError("LLM response has no choices")
        first = choices[0]
        message = first.get("message") if isinstance(first, dict) else None
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, str):
            raise LLMInvalidResponseError("LLM response has no text content")
        text = content.strip()
        if not text:
            # 빈 응답 → 다음 프로바이더로 즉시 전환(fail-fast)
            raise LLMInvalidResponseError("LLM response text is empty")
        return text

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
        return self._extract_openai_content(data)

    def _complete_groq(self, prompt: str, system: Optional[str], tokens: int) -> str:
        """Groq 무료 티어(OpenAI 호환) 1회 호출 — 키는 헤더에만, URL 에 넣지 않는다."""
        if not self.config.groq_api_key:
            raise LLMDisabled("GROQ_API_KEY is blank (Groq fallback disabled)")
        host = urlparse.urlsplit(self.config.groq_base_url).hostname or ""
        try:
            base = validate_public_url(
                self.config.groq_base_url, [host], resolver=self.resolver,
                require_allowlist=True, check_dns=True,
            ).rstrip("/")
        except (SSRFBlocked, SecurityError) as exc:
            raise LLMError(f"Groq base URL rejected: {exc}") from None
        url = base + "/chat/completions"
        messages: List[Dict[str, str]] = []
        if system:
            messages.append({"role": "system", "content": str(system)[:4000]})
        messages.append({"role": "user", "content": prompt})
        payload = {
            "model": self.config.groq_model,
            "messages": messages,
            "max_tokens": tokens,
            "temperature": 0.2,
        }
        headers = {
            "Authorization": f"Bearer {self.config.groq_api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": f"s21-worker-llm/{VERSION}",
        }
        data = self._post_json(url, headers, payload)
        return self._extract_openai_content(data)

    def _complete_openrouter(self, prompt: str, system: Optional[str], tokens: int) -> str:
        """OpenRouter 무료(:free) 티어(OpenAI 호환) 1회 호출 — 키는 헤더에만, URL 에 넣지 않는다."""
        if not self.config.openrouter_api_key:
            raise LLMDisabled("OPENROUTER_API_KEY is blank (OpenRouter fallback disabled)")
        if not self.config.openrouter_model.endswith(OPENROUTER_FREE_SUFFIX):
            # 방어 이중화 — 유료 모델은 fail-closed 로 거부(호출 자체를 하지 않는다).
            raise LLMError("OpenRouter model rejected: only ':free' models are allowed")
        host = urlparse.urlsplit(self.config.openrouter_base_url).hostname or ""
        try:
            base = validate_public_url(
                self.config.openrouter_base_url, [host], resolver=self.resolver,
                require_allowlist=True, check_dns=True,
            ).rstrip("/")
        except (SSRFBlocked, SecurityError) as exc:
            raise LLMError(f"OpenRouter base URL rejected: {exc}") from None
        url = base + "/chat/completions"
        messages: List[Dict[str, str]] = []
        if system:
            messages.append({"role": "system", "content": str(system)[:4000]})
        messages.append({"role": "user", "content": prompt})
        payload = {
            "model": self.config.openrouter_model,
            "messages": messages,
            "max_tokens": tokens,
            "temperature": 0.2,
        }
        headers = {
            "Authorization": f"Bearer {self.config.openrouter_api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": f"s21-worker-llm/{VERSION}",
        }
        data = self._post_json(url, headers, payload)
        return self._extract_openai_content(data)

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
            raise LLMInvalidResponseError("LLM response has no candidates")
        content = candidates[0].get("content") if isinstance(candidates[0], dict) else None
        parts = content.get("parts") if isinstance(content, dict) else None
        if not isinstance(parts, list):
            raise LLMInvalidResponseError("LLM response has no parts")
        texts = [p.get("text") for p in parts if isinstance(p, dict) and isinstance(p.get("text"), str)]
        if not texts:
            raise LLMInvalidResponseError("LLM response has no text content")
        text = "".join(texts).strip()
        if not text:
            # 빈 응답 → 다음 프로바이더로 즉시 전환(fail-fast)
            raise LLMInvalidResponseError("LLM response text is empty")
        return text

#!/usr/bin/env python3
"""modules/release_watch.py — GitHub 저장소 새 릴리스/태그 감시 모듈 (표준 라이브러리만, 기본 비활성).

`repos`(owner/name 화이트리스트)마다 GitHub API 를 읽기 전용으로 조회한다.
- 1차: `GET https://api.github.com/repos/{owner}/{name}/releases/latest`
- 폴백(`use_tags_fallback: true`): 릴리스가 없거나(404) 조건에 맞는 릴리스가 없을 때
  `GET https://api.github.com/repos/{owner}/{name}/tags?per_page=1`
- `seen_versions` 가 바뀔 때만 2줄 알림(저장소명·새 버전·릴리스 URL)을 보낸다.
  첫 조회는 기준선만 기록하고 알리지 않는다(`notify_on_initial: false` 기본).
- 선택 `GITHUB_TOKEN` 은 **환경변수에서만** 읽어 Authorization 헤더에만 쓰고,
  로그·상태·알림 어디에도 남기지 않는다(SecretRedactor 로 이중 마스킹).
- 모든 요청은 security.py 의 SSRF 가드(HTTPS·api.github.com allowlist·DNS·리다이렉트 매 홉 검증)를 따른다.
- `fetcher(url, *, headers=None) -> HttpResponse 유사 객체` 를 주입해 오프라인 테스트가 가능하다.
"""

from __future__ import annotations

import copy
import json
import re
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib import parse as urlparse

from security import NetworkError, SSRFBlocked, follow_safe_request

try:
    from .base import Alert, BaseModule, ModuleConfigError, ModuleMetadata
    from .formatting import (
        make_redactor, mask_secrets, normalize_format_mode, truncate_codepoints,
        two_line_alert,
    )
except ImportError:  # pragma: no cover
    from modules.base import Alert, BaseModule, ModuleConfigError, ModuleMetadata
    from modules.formatting import (
        make_redactor, mask_secrets, normalize_format_mode, truncate_codepoints,
        two_line_alert,
    )

VERSION = "0.1.0"

API_BASE = "https://api.github.com"
API_ALLOW_HOSTS: Tuple[str, ...] = ("api.github.com",)
REPO_PATTERN = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
TOKEN_ENV_KEY = "GITHUB_TOKEN"
MAX_VERSION_CHARS = 120
DEFAULT_INTERVAL_SECONDS = 3600

DEFAULTS: Dict[str, Any] = {
    "enabled": False,
    "interval_seconds": DEFAULT_INTERVAL_SECONDS,
    "format_mode": "compact",
    "repos": [],
    "include_prerelease": False,
    "use_tags_fallback": True,
    "notify_on_initial": False,
    "timeout_seconds": 15,
    "max_redirects": 3,
    "max_response_bytes": 262144,
}

Fetcher = Callable[..., Any]


class ReleaseWatchError(Exception):
    """릴리스 감시 오류 (토큰 등 비밀값을 메시지에 담지 않는다)."""


# --------------------------------------------------------------------------- 설정

def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _normalize_repo(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ModuleConfigError("repos entries must be non-empty owner/name strings")
    repo = value.strip()
    if not REPO_PATTERN.match(repo) or any(part in (".", "..") for part in repo.split("/")):
        raise ModuleConfigError("repos entries must look like owner/name")
    return repo


def load_module_config(raw: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """modules.release_watch 설정을 기본값과 병합·검증한다(입력 dict 는 변경하지 않는다)."""
    if raw is not None and not isinstance(raw, dict):
        raise ModuleConfigError("release_watch config must be an object")
    cfg: Dict[str, Any] = copy.deepcopy(DEFAULTS)
    if isinstance(raw, dict):
        for key, value in raw.items():
            cfg[key] = copy.deepcopy(value)

    if not isinstance(cfg.get("enabled"), bool):
        raise ModuleConfigError("config value must be a boolean: enabled")
    interval = cfg.get("interval_seconds")
    if isinstance(interval, bool) or not isinstance(interval, int) or interval < 10:
        raise ModuleConfigError("config value must be an integer >= 10: interval_seconds")
    try:
        cfg["format_mode"] = normalize_format_mode(cfg.get("format_mode"))
    except ValueError as exc:
        raise ModuleConfigError(f"config value format_mode: {exc}") from None
    timeout = cfg.get("timeout_seconds")
    if not _is_number(timeout) or float(timeout) < 1:
        raise ModuleConfigError("config value must be a number >= 1: timeout_seconds")
    for key, minimum, maximum in (
        ("max_redirects", 0, 5),
        ("max_response_bytes", 1024, None),
    ):
        value = cfg.get(key)
        if isinstance(value, bool) or not isinstance(value, int):
            raise ModuleConfigError(f"config value must be an integer: {key}")
        if value < minimum or (maximum is not None and value > maximum):
            raise ModuleConfigError(f"config value out of range: {key}")
    for key in ("include_prerelease", "use_tags_fallback", "notify_on_initial"):
        if not isinstance(cfg.get(key), bool):
            raise ModuleConfigError(f"config value must be a boolean: {key}")

    repos = cfg.get("repos")
    if not isinstance(repos, list):
        raise ModuleConfigError("config value must be a list: repos")
    normalized: List[str] = []
    for entry in repos:
        repo = _normalize_repo(entry)
        if repo not in normalized:
            normalized.append(repo)
    cfg["repos"] = normalized
    return cfg


# --------------------------------------------------------------------------- GitHub API

def _response_json(resp: Any) -> Any:
    json_fn = getattr(resp, "json", None)
    if callable(json_fn):
        return json_fn()
    text_fn = getattr(resp, "text", None)
    raw = text_fn() if callable(text_fn) else getattr(resp, "body", "")
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", errors="replace")
    if not raw:
        raise ValueError("empty response")
    return json.loads(raw)


def _quote_tag(tag: str) -> str:
    return urlparse.quote(tag, safe="")


def fetch_latest_release(repo: str, *, fetcher: Fetcher,
                         headers: Optional[Dict[str, str]] = None,
                         include_prerelease: bool = False,
                         use_tags_fallback: bool = True) -> Dict[str, Any]:
    """저장소의 최신 릴리스(없으면 태그)를 조회한다.

    반환: ok=True → {"ok": True, "version", "url", "source", "prerelease"}
          ok=False → {"ok": False, "error": "http_404"|"http_..."|"network_error:..."|"ssrf_blocked"|"bad_json"|"no_release"}
    오류 문자열에는 응답 본문·토큰을 담지 않는다.
    """
    req_headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "s21-worker-release-watch",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if headers:
        req_headers.update({str(k): str(v) for k, v in headers.items()})

    release_url = f"{API_BASE}/repos/{repo}/releases/latest"
    try:
        resp = fetcher(release_url, headers=req_headers)
    except SSRFBlocked as exc:
        return {"ok": False, "error": "ssrf_blocked"}
    except NetworkError as exc:
        return {"ok": False, "error": f"network_error:{type(exc).__name__}"}
    except Exception as exc:
        return {"ok": False, "error": f"network_error:{type(exc).__name__}"}
    status = int(getattr(resp, "status", 0) or 0)

    if status == 200:
        try:
            payload = _response_json(resp)
        except Exception:
            return {"ok": False, "error": "bad_json"}
        if not isinstance(payload, dict):
            return {"ok": False, "error": "bad_json"}
        tag = str(payload.get("tag_name") or payload.get("name") or "").strip()
        usable = bool(tag) and not payload.get("draft") and (
            include_prerelease or not payload.get("prerelease")
        )
        if usable:
            url = str(payload.get("html_url") or "").strip() or (
                f"https://github.com/{repo}/releases/tag/{_quote_tag(tag)}"
            )
            return {
                "ok": True,
                "version": tag[:MAX_VERSION_CHARS],
                "url": url,
                "source": "release",
                "prerelease": bool(payload.get("prerelease")),
            }
        # 조건에 맞는 릴리스가 아니면 태그 폴백으로 넘어간다.
    elif status != 404:
        return {"ok": False, "error": f"http_{status}"}

    if not use_tags_fallback:
        return {"ok": False, "error": "no_release" if status == 404 else "no_usable_release"}

    tags_url = f"{API_BASE}/repos/{repo}/tags?per_page=1"
    try:
        tag_resp = fetcher(tags_url, headers=req_headers)
    except SSRFBlocked:
        return {"ok": False, "error": "ssrf_blocked"}
    except Exception as exc:
        return {"ok": False, "error": f"network_error:{type(exc).__name__}"}
    tag_status = int(getattr(tag_resp, "status", 0) or 0)
    if tag_status == 404:
        return {"ok": False, "error": "no_release"}
    if tag_status != 200:
        return {"ok": False, "error": f"http_{tag_status}"}
    try:
        tags = _response_json(tag_resp)
    except Exception:
        return {"ok": False, "error": "bad_json"}
    if not isinstance(tags, list) or not tags:
        return {"ok": False, "error": "no_release"}
    first = tags[0]
    tag_name = str(first.get("name") or "").strip() if isinstance(first, dict) else ""
    if not tag_name:
        return {"ok": False, "error": "no_release"}
    return {
        "ok": True,
        "version": tag_name[:MAX_VERSION_CHARS],
        "url": f"https://github.com/{repo}/releases/tag/{_quote_tag(tag_name)}",
        "source": "tags",
        "prerelease": False,
    }


def _make_default_fetcher(*, transport: Any = None, resolver: Any = None,
                          timeout: float = 15, max_redirects: int = 3,
                          max_response_bytes: int = 262144) -> Fetcher:
    def fetch(url: str, headers: Optional[Dict[str, str]] = None) -> Any:
        _final, resp = follow_safe_request(
            url, allow_hosts=list(API_ALLOW_HOSTS), transport=transport, method="GET",
            headers=headers or {}, timeout=float(timeout),
            max_redirects=int(max_redirects), max_bytes=int(max_response_bytes),
            resolver=resolver,
        )
        return resp
    return fetch


# --------------------------------------------------------------------------- 모듈

class ReleaseWatchModule(BaseModule):
    metadata = ModuleMetadata(
        name="release_watch",
        title="GitHub 새 릴리스·태그 감시",
        default_interval_seconds=DEFAULT_INTERVAL_SECONDS,
        enabled_by_default=False,
        description="화이트리스트 GitHub 저장소의 새 릴리스/태그를 읽기 전용으로 감시한다.",
    )

    def __init__(self, env: Optional[Dict[str, Any]] = None, *,
                 transport: Any = None, now_fn: Any = None, log: Any = None,
                 resolver: Any = None, fetcher: Optional[Fetcher] = None) -> None:
        super().__init__(env, transport=transport, now_fn=now_fn, log=log, resolver=resolver)
        self._fetcher = fetcher

    def check(self, config: Optional[Dict[str, Any]],
              state: Optional[Dict[str, Any]]) -> Tuple[List[Alert], Dict[str, Any]]:
        if not self.enabled(config):
            return [], self.copy_state(state)
        cfg = load_module_config(self.module_config(config))
        state = self.copy_state(state)
        state.setdefault("version", 1)
        seen = state.get("seen_versions")
        if not isinstance(seen, dict):
            seen = {}
        diag = state.get("targets")
        if not isinstance(diag, dict):
            diag = {}
            state["targets"] = diag

        alerts: List[Alert] = []
        now_ts = self.now()
        if not cfg["repos"]:
            state["seen_versions"] = {k: v for k, v in seen.items() if k in cfg["repos"]}
            state["updated_at"] = int(now_ts)
            return alerts, state

        # 토큰은 환경변수에서만 읽는다(설정값·state·로그에 남기지 않는다).
        token = str(self.env.get(TOKEN_ENV_KEY) or "").strip()
        redactor = make_redactor(self.env)
        redactor.add(token)
        headers: Dict[str, str] = {}
        if token:
            headers["Authorization"] = f"Bearer {token}"

        def log_warn(message: str) -> None:
            self.log(redactor.redact(message))

        if self._fetcher is not None:
            fetcher = self._fetcher
        else:
            fetcher = _make_default_fetcher(
                transport=self.transport, resolver=self.resolver,
                timeout=float(cfg["timeout_seconds"]),
                max_redirects=int(cfg["max_redirects"]),
                max_response_bytes=int(cfg["max_response_bytes"]),
            )

        for repo in cfg["repos"]:
            previous = diag.get(repo)
            previous = dict(previous) if isinstance(previous, dict) else {}
            info = fetch_latest_release(
                repo, fetcher=fetcher, headers=headers,
                include_prerelease=bool(cfg["include_prerelease"]),
                use_tags_fallback=bool(cfg["use_tags_fallback"]),
            )
            if not info.get("ok"):
                code = str(info.get("error") or "error")
                entry = dict(previous)
                entry["last_checked_at"] = int(now_ts)
                entry["last_error"] = code
                diag[repo] = entry
                log_warn(f"[WARN] release_watch {repo}: {code}")
                continue

            version = str(info.get("version") or "").strip()[:MAX_VERSION_CHARS]
            url = str(info.get("url") or "").strip()
            source = str(info.get("source") or "release")
            prev_entry = seen.get(repo)
            prev_version: Optional[str] = None
            if isinstance(prev_entry, dict):
                prev_version = str(prev_entry.get("version") or "").strip() or None
            elif isinstance(prev_entry, str):
                prev_version = prev_entry.strip() or None

            alert: Optional[Alert] = None
            if prev_version is None:
                if cfg["notify_on_initial"]:
                    text = two_line_alert(
                        "🚀 릴리스", repo, f"{version} (기준선)", url,
                        {"source": source, "baseline": "1"},
                    )
                    alert = Alert(
                        key=f"release_watch:{repo}:{version}",
                        text=text,
                        module="release_watch",
                        meta={"repo": repo, "version": version, "url": url,
                              "source": source, "baseline": True},
                    )
            elif prev_version != version:
                text = two_line_alert(
                    "🚀 새 릴리스", repo, truncate_codepoints(version, 100), url,
                    {"prev": truncate_codepoints(prev_version, 60), "source": source},
                )
                alert = Alert(
                    key=f"release_watch:{repo}:{version}",
                    text=text,
                    module="release_watch",
                    meta={"repo": repo, "version": version, "prev": prev_version,
                          "url": url, "source": source},
                )

            seen[repo] = {
                "version": version,
                "url": url,
                "source": source,
                "seen_at": int(prev_entry.get("seen_at", now_ts))
                if isinstance(prev_entry, dict) and prev_version == version else int(now_ts),
                "checked_at": int(now_ts),
            }
            if alert is not None:
                alert.text = mask_secrets(alert.text, redactor=redactor)
                alerts.append(alert)

            diag[repo] = {
                "last_checked_at": int(now_ts),
                "last_ok_at": int(now_ts),
                "last_error": None,
                "version": version,
            }

        # 설정에서 빠진 저장소는 state 에서도 정리한다.
        state["seen_versions"] = {repo: seen[repo] for repo in cfg["repos"] if repo in seen}
        state["targets"] = {repo: diag[repo] for repo in cfg["repos"] if repo in diag}
        state["updated_at"] = int(now_ts)
        state["last_summary"] = {"repos": len(cfg["repos"]), "alerts": len(alerts)}
        self.log(f"[RELEASE_WATCH] repos={len(cfg['repos'])} alerts={len(alerts)}")
        return alerts, state

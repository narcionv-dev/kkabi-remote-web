#!/usr/bin/env python3
"""ai_handoff.py — 선택적 `[S21일꾼]` AI 핸드오프 포스터 (기본 비활성).

사용자 요청("다른 ai 부르고 지시도 통해서 가능해?" → "ㅇㅇㅇㅇ 그것도 추가하자")으로
추가된 선택 기능이다. Notion 페이지 댓글 또는 GitHub 이슈/PR 댓글에 `[S21일꾼]`
접두어가 붙은 메시지를 올린다.

기본 비활성:
- 환경변수 `HANDOFF_ENABLED=false`(기본) 이면 아무 것도 하지 않는다.
- `HANDOFF_ENABLED=true` 여도 대상(Notion page id + NOTION_TOKEN 또는
  GitHub repo/issue + GITHUB_TOKEN)이 없으면 비활성이다.
- 설정 `handoff.enabled=false` 로 강제로 끌 수도 있다.
- 같은 idempotency_key 는 다시 올리지 않고, 쿨다운(cooldown_seconds) 내 재게시도 막는다.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional
from urllib import parse as urlparse

from security import SecretRedactor, UrllibTransport, normalize_host

VERSION = "2.0.0"
HANDOFF_PREFIX = "[S21일꾼]"
REPO_PATTERN = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
PAGE_ID_PATTERN = re.compile(r"^[0-9a-fA-F-]{32,36}$")
DEFAULT_COOLDOWN_SECONDS = 60
MAX_HANDOFF_CHARS = 1800
SENT_KEY_TTL_SECONDS = 7 * 86400


@dataclass
class HandoffResult:
    status: str  # disabled | invalid | duplicate | cooldown | sent | partial | error
    message: str
    posted: List[str] = field(default_factory=list)
    failed: List[str] = field(default_factory=list)


def default_handoff_state() -> Dict[str, Any]:
    return {"sent_keys": {}, "last_post_at": None}


class HandoffPoster:
    def __init__(self, env: Optional[Dict[str, Any]] = None, config: Optional[Dict[str, Any]] = None, *,
                 transport: Any = None, now_fn: Optional[Callable[[], float]] = None,
                 log: Optional[Callable[[str], None]] = None) -> None:
        self.env = dict(env or {})
        handoff_cfg = (config or {}).get("handoff") if isinstance(config, dict) else None
        self.config: Dict[str, Any] = {
            "enabled": True,
            "notion_page_id": "",
            "github_repo": "",
            "github_issue_number": 0,
            "cooldown_seconds": DEFAULT_COOLDOWN_SECONDS,
        }
        if isinstance(handoff_cfg, dict):
            self.config.update(handoff_cfg)
        self.transport = transport or UrllibTransport()
        self.now_fn = now_fn or time.time
        self.log = log or (lambda msg: None)
        self.redactor = SecretRedactor([
            self.env.get("NOTION_TOKEN"), self.env.get("GITHUB_TOKEN"),
            self.env.get("TELEGRAM_BOT_TOKEN"), self.env.get("LLM_API_KEY"),
        ])

    def _now(self) -> float:
        return float(self.now_fn())

    def env_switch_on(self) -> bool:
        value = str(self.env.get("HANDOFF_ENABLED") or "false").strip().lower()
        return value in ("1", "true", "yes", "on")

    def targets(self) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        notion_token = str(self.env.get("NOTION_TOKEN") or "").strip()
        page_id = str(self.config.get("notion_page_id") or "").strip()
        if notion_token and page_id and PAGE_ID_PATTERN.match(page_id):
            out.append({"kind": "notion", "page_id": page_id, "token": notion_token})
        github_token = str(self.env.get("GITHUB_TOKEN") or "").strip()
        repo = str(self.config.get("github_repo") or "").strip()
        issue = self.config.get("github_issue_number")
        if (github_token and isinstance(repo, str) and REPO_PATTERN.match(repo)
                and isinstance(issue, int) and not isinstance(issue, bool) and issue > 0):
            out.append({"kind": "github", "repo": repo, "issue": issue, "token": github_token})
        return out

    def enabled(self) -> bool:
        if self.config.get("enabled") is False:
            return False
        if not self.env_switch_on():
            return False
        return bool(self.targets())

    def _post_notion(self, target: Dict[str, Any], body: str) -> bool:
        url = "https://api.notion.com/v1/comments"
        headers = {
            "Authorization": f"Bearer {target['token']}",
            "Notion-Version": "2022-06-28",
            "Content-Type": "application/json",
        }
        payload = {
            "parent": {"page_id": target["page_id"]},
            "rich_text": [{"text": {"content": body[:MAX_HANDOFF_CHARS]}}],
        }
        return self._send("notion", url, headers, payload)

    def _post_github(self, target: Dict[str, Any], body: str) -> bool:
        url = f"https://api.github.com/repos/{target['repo']}/issues/{target['issue']}/comments"
        headers = {
            "Authorization": f"Bearer {target['token']}",
            "Accept": "application/vnd.github+json",
            "Content-Type": "application/json",
        }
        return self._send("github", url, headers, {"body": body[:MAX_HANDOFF_CHARS]})

    def _send(self, label: str, url: str, headers: Dict[str, str], payload: Dict[str, Any]) -> bool:
        host = urlparse.urlsplit(url).hostname or ""
        if host not in ("api.notion.com", "api.github.com"):
            self.log(f"[HANDOFF] blocked host for {label}")
            return False
        try:
            resp = self.transport.request("POST", url, headers, payload, 15)
        except Exception as exc:
            self.log(f"[HANDOFF] {label} network error: {type(exc).__name__}")
            return False
        if not (200 <= int(resp.status) < 300):
            self.log(f"[HANDOFF] {label} HTTP {resp.status}")
            return False
        return True

    def post(self, state: Optional[Dict[str, Any]], text: str, *,
             idempotency_key: Optional[str] = None) -> tuple:
        """핸드오프 메시지를 게시한다. (HandoffResult, new_state) 를 돌려준다."""
        state = dict(state) if isinstance(state, dict) else {}
        hs = state.get("handoff")
        hs = dict(hs) if isinstance(hs, dict) else default_handoff_state()
        sent_keys = hs.get("sent_keys") if isinstance(hs.get("sent_keys"), dict) else {}
        sent_keys = dict(sent_keys)
        now = self._now()

        if not self.enabled():
            state["handoff"] = hs
            return HandoffResult("disabled", "handoff is disabled (HANDOFF_ENABLED=false or targets missing)"), state

        if not isinstance(text, str) or not text.strip():
            state["handoff"] = hs
            return HandoffResult("invalid", "handoff text is empty"), state

        key = str(idempotency_key).strip() if idempotency_key else ""
        if key and key in sent_keys:
            state["handoff"] = hs
            return HandoffResult("duplicate", f"idempotency key already sent: {key}"), state

        cooldown = self.config.get("cooldown_seconds", DEFAULT_COOLDOWN_SECONDS)
        if isinstance(cooldown, bool) or not isinstance(cooldown, (int, float)) or cooldown < 0:
            cooldown = DEFAULT_COOLDOWN_SECONDS
        last_post = hs.get("last_post_at")
        if isinstance(last_post, (int, float)) and (now - float(last_post)) < float(cooldown):
            remaining = int(float(cooldown) - (now - float(last_post)))
            state["handoff"] = hs
            return HandoffResult("cooldown", f"rate-limit cooldown ({remaining}s remaining)"), state

        body = text.strip()
        if not body.startswith(HANDOFF_PREFIX):
            body = f"{HANDOFF_PREFIX} {body}"
        body = self.redactor.redact(body)

        posted: List[str] = []
        failed: List[str] = []
        for target in self.targets():
            kind = target["kind"]
            ok = self._post_notion(target, body) if kind == "notion" else self._post_github(target, body)
            label = f"notion:{target['page_id'][:8]}…" if kind == "notion" else f"github:{target['repo']}#{target['issue']}"
            (posted if ok else failed).append(label)

        if posted:
            hs["last_post_at"] = now
            if key:
                sent_keys[key] = now
        for old_key in [k for k, ts in sent_keys.items()
                        if not isinstance(ts, (int, float)) or (now - float(ts)) >= SENT_KEY_TTL_SECONDS]:
            sent_keys.pop(old_key, None)
        hs["sent_keys"] = sent_keys
        state["handoff"] = hs

        if posted and not failed:
            return HandoffResult("sent", f"handoff sent: {', '.join(posted)}", posted), state
        if posted and failed:
            return HandoffResult("partial", f"partial handoff: sent {posted}, failed {failed}",
                                 posted, failed), state
        return HandoffResult("error", f"handoff failed: {', '.join(failed) or 'no target'}", [], failed), state

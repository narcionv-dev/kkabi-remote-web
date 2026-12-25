#!/usr/bin/env python3
"""modules/notion_watcher.py — Notion 페이지/댓글 변경 읽기 전용 감시 모듈.

기본값은 disabled (`enabled_by_default=False`). `NOTION_TOKEN` 과 `page_ids` 가 모두
설정되고 `modules.notion_watcher.enabled=true` 일 때만 동작한다.
1호 `s21-notion-watcher` 키트의 자리를 그대로 대신할 수 있도록 같은 Notion REST API
(페이지 last_edited_time, 댓글 목록)만 읽는다. 쓰기 호출은 하지 않는다.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from security import UrllibTransport, make_safe_logger

try:
    from .base import Alert, BaseModule, ModuleConfigError, ModuleError, ModuleMetadata
    from .formatting import (
        FORMAT_MODE_COMPACT, make_redactor, mask_secrets, normalize_format_mode,
        truncate_codepoints, two_line_alert,
    )
except ImportError:  # pragma: no cover
    from modules.base import Alert, BaseModule, ModuleConfigError, ModuleError, ModuleMetadata
    from modules.formatting import (
        FORMAT_MODE_COMPACT, make_redactor, mask_secrets, normalize_format_mode,
        truncate_codepoints, two_line_alert,
    )

VERSION = "2.1.0"
NOTION_API_BASE = "https://api.notion.com"
NOTION_API_VERSION = "2022-06-28"
PAGE_ID_PATTERN = re.compile(
    r"^(?:[0-9a-fA-F]{32}|[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12})$"
)
ALLOW_HOSTS = ["api.notion.com"]

DEFAULTS: Dict[str, Any] = {
    "enabled": False,
    "interval_seconds": 300,
    "page_ids": [],
    "watch_page_edits": True,
    "watch_comments": True,
    "max_comments": 30,
    "request_timeout_seconds": 15,
    "max_alert_chars": 300,
    # PR-T3 (opt-in): "default" = 기존 포맷 그대로, "compact"/"digest_2line" = 2줄 고정 포맷
    "format_mode": "default",
}


class NotionApiError(ModuleError):
    def __init__(self, status: Optional[int] = None, message: str = "") -> None:
        self.status = status
        text = message or "notion api error"
        if status is not None:
            text = f"Notion API error (status={status}): {text}"
        super().__init__(text)


def normalize_page_id(value: Any) -> str:
    if not isinstance(value, str):
        raise ModuleConfigError("page_ids entries must be strings")
    text = value.strip()
    if not PAGE_ID_PATTERN.match(text):
        raise ModuleConfigError(f"invalid Notion page id: {value!r}")
    return text


def load_module_config(raw: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    cfg: Dict[str, Any] = dict(DEFAULTS)
    if isinstance(raw, dict):
        cfg.update(raw)
    for key in ("watch_page_edits", "watch_comments"):
        if not isinstance(cfg.get(key), bool):
            raise ModuleConfigError(f"config value must be true/false: {key}")
    for key, minimum in (("interval_seconds", 10), ("max_comments", 0),
                         ("request_timeout_seconds", 1), ("max_alert_chars", 50)):
        value = cfg.get(key)
        if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
            raise ModuleConfigError(f"config value must be an integer >= {minimum}: {key}")
    raw_ids = cfg.get("page_ids")
    if not isinstance(raw_ids, list):
        raise ModuleConfigError("config value page_ids must be a list")
    cfg["page_ids"] = [normalize_page_id(item) for item in raw_ids]
    try:
        cfg["format_mode"] = normalize_format_mode(cfg.get("format_mode"))
    except ValueError as exc:
        raise ModuleConfigError(f"config value format_mode: {exc}") from None
    return cfg


def _plain_text(rich_text: Any) -> str:
    if not isinstance(rich_text, list):
        return ""
    parts: List[str] = []
    for item in rich_text:
        if isinstance(item, dict):
            text = item.get("plain_text")
            if not isinstance(text, str) and isinstance(item.get("text"), dict):
                text = item["text"].get("content")
            if isinstance(text, str):
                parts.append(text)
    return "".join(parts)


def extract_page_title(page: Dict[str, Any]) -> str:
    properties = page.get("properties")
    if isinstance(properties, dict):
        for value in properties.values():
            if isinstance(value, dict) and value.get("type") == "title":
                title = _plain_text(value.get("title"))
                if title.strip():
                    return " ".join(title.split())[:120]
    return "(제목 없음)"


def extract_comment_text(comment: Dict[str, Any]) -> str:
    text = _plain_text(comment.get("rich_text"))
    return " ".join(text.split())


def extract_comment_author(comment: Dict[str, Any]) -> str:
    created_by = comment.get("created_by")
    if isinstance(created_by, dict):
        name = created_by.get("name")
        if isinstance(name, str) and name.strip():
            return name.strip()
    return ""


class NotionClient:
    """Notion REST API 읽기 전용 클라이언트."""

    def __init__(self, token: str, *, transport: Any = None, timeout: float = 15,
                 api_base: str = NOTION_API_BASE, log: Any = None) -> None:
        self._token = str(token or "").strip()
        self.transport = transport or UrllibTransport()
        self.timeout = float(timeout)
        self.api_base = str(api_base).rstrip("/")
        if not self.api_base.startswith("https://"):
            raise ModuleConfigError("notion api_base must be HTTPS")
        self.log = log or (lambda msg: None)

    def _headers(self) -> Dict[str, str]:
        return {
            "Authorization": f"Bearer {self._token}",
            "Notion-Version": NOTION_API_VERSION,
            "Accept": "application/json",
            "User-Agent": f"s21-worker-notion/{VERSION}",
        }

    def get_json(self, path: str) -> Any:
        url = self.api_base + path
        try:
            resp = self.transport.request("GET", url, self._headers(), None, self.timeout)
        except Exception as exc:
            raise ModuleError(f"network error: {type(exc).__name__}") from None
        if not (200 <= int(resp.status) < 300):
            message = ""
            try:
                data = resp.json()
                if isinstance(data, dict):
                    message = str(data.get("message") or "")
            except Exception:
                message = ""
            if self._token:
                message = message.replace(self._token, "***")
            raise NotionApiError(resp.status, message[:200] or "request failed")
        try:
            return resp.json()
        except ValueError:
            raise NotionApiError(resp.status, "invalid JSON response") from None


class NotionWatcherModule(BaseModule):
    metadata = ModuleMetadata(
        name="notion_watcher",
        title="Notion 페이지/댓글 감시 (읽기 전용)",
        default_interval_seconds=300,
        enabled_by_default=False,
        description="지정한 Notion 페이지의 수정과 새 댓글을 감지한다. 기본 비활성.",
        required_env=("NOTION_TOKEN",),
    )

    def enabled(self, config: Optional[Dict[str, Any]],
                env: Optional[Dict[str, Any]] = None) -> bool:
        source = self.env if env is None else env
        if not str(source.get("NOTION_TOKEN") or "").strip():
            return False
        cfg = self.module_config(config)
        explicit = cfg.get("enabled")
        if explicit is not True:  # 기본 비활성 — 명시적으로 true 여야 켜진다
            return False
        page_ids = cfg.get("page_ids")
        if not isinstance(page_ids, list) or not page_ids:
            return False
        try:
            for item in page_ids:
                normalize_page_id(item)
        except ModuleConfigError:
            return False
        return True

    def check(self, config: Optional[Dict[str, Any]],
              state: Optional[Dict[str, Any]]) -> Tuple[List[Alert], Dict[str, Any]]:
        cfg = load_module_config(self.module_config(config))
        token = str(self.env.get("NOTION_TOKEN") or "").strip()
        if not token:
            raise ModuleConfigError("NOTION_TOKEN is not set")
        if not cfg["page_ids"]:
            raise ModuleConfigError("page_ids is empty")

        safe_log = make_safe_logger(self.log, self.env)
        alert_redactor = make_redactor(self.env)
        compact = cfg.get("format_mode") == FORMAT_MODE_COMPACT
        client = NotionClient(token, transport=self.transport,
                              timeout=float(cfg["request_timeout_seconds"]), log=safe_log)
        now_ts = self.now()
        now_kst = datetime.fromtimestamp(now_ts, tz=timezone.utc)
        stamp = now_kst.strftime("%Y-%m-%d %H:%M UTC")

        state = self.copy_state(state)
        state.setdefault("version", 1)
        pages = state.setdefault("pages", {})
        if not isinstance(pages, dict):
            pages = {}
            state["pages"] = pages

        alerts: List[Alert] = []
        errors = 0

        for page_id in cfg["page_ids"]:
            try:
                page = client.get_json(f"/v1/pages/{page_id}")
                if not isinstance(page, dict):
                    raise NotionApiError(None, "unexpected page payload")
                title = extract_page_title(page)
                last_edited = str(page.get("last_edited_time") or "")
                ps = pages.get(page_id)
                ps = dict(ps) if isinstance(ps, dict) else {}
                prev_edited = ps.get("last_edited_time")
                seen_comments = ps.get("seen_comments") if isinstance(ps.get("seen_comments"), dict) else {}
                seen_comments = {str(k): v for k, v in seen_comments.items()}

                if not ps.get("initialized"):
                    ps = {
                        "initialized": True,
                        "title": title,
                        "last_edited_time": last_edited,
                        "seen_comments": {},
                        "updated_at": int(now_ts),
                    }
                    pages[page_id] = ps
                else:
                    ps["title"] = title
                    page_url = f"https://www.notion.so/{page_id.replace('-', '')}"
                    if cfg["watch_page_edits"] and last_edited and last_edited != prev_edited:
                        if compact:
                            edit_text = mask_secrets(two_line_alert(
                                "📝 PAGE EDIT", title, "", page_url,
                                {"last_edited": last_edited},
                            ), redactor=alert_redactor)
                        else:
                            edit_text = "\n".join([
                                "📝 Notion 페이지 수정됨",
                                f"[{title}]",
                                f"수정 시각: {last_edited}",
                                f"확인: {stamp}",
                                page_url,
                            ])
                        alerts.append(Alert(
                            key=f"notion:{page_id}:edit:{last_edited}",
                            text=edit_text,
                            module="notion_watcher",
                            meta={"type": "page_edit", "page_id": page_id,
                                  "last_edited_time": last_edited},
                        ))

                    if cfg["watch_comments"]:
                        payload = client.get_json(
                            f"/v1/comments?block_id={page_id}&page_size={min(100, max(1, cfg['max_comments']))}")
                        results = payload.get("results") if isinstance(payload, dict) else None
                        if isinstance(results, list):
                            for comment in results:
                                if not isinstance(comment, dict):
                                    continue
                                cid = comment.get("id")
                                if not isinstance(cid, str) or not cid.strip():
                                    continue
                                if cid in seen_comments:
                                    continue
                                author = extract_comment_author(comment)
                                text = extract_comment_text(comment)
                                if compact:
                                    compact_chars = min(int(cfg["max_alert_chars"]), 80)
                                    excerpt = truncate_codepoints(text, compact_chars)
                                    comment_text = mask_secrets(two_line_alert(
                                        "💬 COMMENT", title,
                                        f"{author or '알 수 없음'}: {excerpt or '(내용 없음)'}",
                                        page_url,
                                        {"comment": cid},
                                    ), redactor=alert_redactor)
                                else:
                                    excerpt = text[: int(cfg["max_alert_chars"])]
                                    if len(text) > len(excerpt):
                                        excerpt += "…"
                                    comment_text = "\n".join(filter(None, [
                                        "💬 Notion 새 댓글",
                                        f"[{title}]",
                                        f"작성자: {author or '알 수 없음'}",
                                        excerpt or "(내용 없음)",
                                        page_url,
                                    ]))
                                alerts.append(Alert(
                                    key=f"notion:{page_id}:comment:{cid}",
                                    text=comment_text,
                                    module="notion_watcher",
                                    meta={"type": "comment", "page_id": page_id, "comment_id": cid},
                                ))
                    pages[page_id] = ps
            except Exception as exc:
                errors += 1
                safe_log(f"[WARN] notion {page_id[:8]}…: {type(exc).__name__}: {exc}")
                continue

        state["updated_at"] = int(now_ts)
        state["last_summary"] = {"pages": len(cfg["page_ids"]), "alerts": len(alerts),
                                 "errors": errors}
        safe_log(f"[NOTION] pages={len(cfg['page_ids'])} alerts={len(alerts)} errors={errors}")
        return alerts, state

    def on_alerts_sent(self, state: Dict[str, Any], alerts: List[Alert]) -> None:
        ts = int(self.now())
        pages = state.setdefault("pages", {})
        for alert in alerts:
            page_id = alert.meta.get("page_id")
            if not page_id:
                continue
            ps = pages.setdefault(page_id, {})
            if alert.meta.get("type") == "page_edit":
                ps["last_edited_time"] = alert.meta.get("last_edited_time")
                ps["updated_at"] = ts
            elif alert.meta.get("type") == "comment":
                seen = ps.setdefault("seen_comments", {})
                seen[str(alert.meta.get("comment_id"))] = ts
                ps["updated_at"] = ts

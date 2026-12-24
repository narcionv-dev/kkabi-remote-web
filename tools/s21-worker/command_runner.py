#!/usr/bin/env python3
"""command_runner.py — 공유 제어판(commands.json) 허용 명령 실행기.

까바와 까비 모두 `narcionv-dev/kkabi-remote-web` 저장소를 통해 commands.json 을 올려
s21-worker 를 지시할 수 있다. 실행기는 화이트리스트에 있는 명령만 받아들이고,
처리한 명령 ID 는 idempotently 기록해 같은 명령을 두 번 실행하지 않는다.

허용 명령 (ONLY):
  digest        {} | {"module": "ddalkak_watcher"|"all"}
  check_url     {"url": "https://..."}          (SSRF 가드 통과한 HTTPS만)
  pause         {} | {"minutes": 1..1440}
  resume        {}
  set_interval  {"module": "<module>", "seconds": 10..86400}
  self_update   {} | {"dry_run": bool, "force": bool}
  run_module    {"module": "<module>"}
  ask_llm       {"prompt": "..."}            (선택 AI 브리지 — LLM_API_KEY 가 있을 때만 동작)
  handoff       {"text": "...", "key": "..."}  (선택 [S21일꾼] 핸드오프 — HANDOFF_ENABLED=true 일 때만 동작)

그 밖의 명령·알 수 없는 인자·타입 오류는 실행하지 않고 `rejected` 로 기록한다.
"""

from __future__ import annotations

import copy
import re
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

ALLOWED_COMMANDS: Tuple[str, ...] = (
    "digest", "check_url", "pause", "resume", "set_interval", "self_update", "run_module",
    "ask_llm", "handoff",
)
COMMAND_ID_PATTERN = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
ALLOWED_MODULES: Tuple[str, ...] = ("github_watcher", "ddalkak_watcher", "notion_watcher", "site_health")

MAX_COMMANDS_PER_RUN = 20
PROCESSED_TTL_SECONDS = 30 * 86400
PROCESSED_MAX_ENTRIES = 500


@dataclass
class CommandResult:
    command_id: str
    command: str
    ok: bool
    status: str
    message: str


class CommandValidationError(Exception):
    """허용되지 않았거나 형식이 틀린 명령."""


def _require_dict(args: Any) -> Dict[str, Any]:
    if args is None:
        return {}
    if not isinstance(args, dict):
        raise CommandValidationError("args must be an object")
    return args


def _check_keys(args: Dict[str, Any], allowed: Sequence[str]) -> None:
    unknown = sorted(set(args.keys()) - set(allowed))
    if unknown:
        raise CommandValidationError(f"unknown args: {','.join(unknown)}")


def _want_int(args: Dict[str, Any], key: str, minimum: int, maximum: int) -> int:
    value = args.get(key)
    if isinstance(value, bool) or not isinstance(value, int):
        raise CommandValidationError(f"{key} must be an integer")
    if not (minimum <= value <= maximum):
        raise CommandValidationError(f"{key} must be between {minimum} and {maximum}")
    return value


def _want_bool(args: Dict[str, Any], key: str, default: bool = False) -> bool:
    value = args.get(key, default)
    if not isinstance(value, bool):
        raise CommandValidationError(f"{key} must be true/false")
    return value


def _want_module(args: Dict[str, Any], allowed_modules: Sequence[str]) -> str:
    value = args.get("module")
    if not isinstance(value, str) or value not in allowed_modules:
        raise CommandValidationError("module is missing or not allowed")
    return value


def validate_command(command: str, args: Any, allowed_modules: Sequence[str]) -> Dict[str, Any]:
    """명령 이름과 인자를 검증하고 정규화된 args 를 돌려준다."""
    if command not in ALLOWED_COMMANDS:
        raise CommandValidationError(f"unknown command (not in allowlist): {command!r}")
    parsed = _require_dict(args)
    if command == "digest":
        _check_keys(parsed, ("module",))
        module = parsed.get("module", "ddalkak_watcher")
        if module not in ("all", *allowed_modules):
            raise CommandValidationError("module is not allowed")
        return {"module": module}
    if command == "check_url":
        _check_keys(parsed, ("url",))
        url = parsed.get("url")
        if not isinstance(url, str) or not url.strip() or len(url) > 2048:
            raise CommandValidationError("url must be a non-empty string (<=2048 chars)")
        return {"url": url.strip()}
    if command == "pause":
        _check_keys(parsed, ("minutes",))
        if "minutes" in parsed:
            return {"minutes": _want_int(parsed, "minutes", 1, 1440)}
        return {"minutes": None}
    if command == "resume":
        _check_keys(parsed, ())
        return {}
    if command == "set_interval":
        _check_keys(parsed, ("module", "seconds"))
        module = _want_module(parsed, allowed_modules)
        seconds = _want_int(parsed, "seconds", 10, 86400)
        return {"module": module, "seconds": seconds}
    if command == "self_update":
        _check_keys(parsed, ("dry_run", "force"))
        return {"dry_run": _want_bool(parsed, "dry_run", False),
                "force": _want_bool(parsed, "force", False)}
    if command == "run_module":
        _check_keys(parsed, ("module",))
        return {"module": _want_module(parsed, allowed_modules)}
    if command == "ask_llm":
        _check_keys(parsed, ("prompt",))
        prompt = parsed.get("prompt")
        if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > 4000:
            raise CommandValidationError("prompt must be a non-empty string (<=4000 chars)")
        return {"prompt": prompt.strip()}
    if command == "handoff":
        _check_keys(parsed, ("text", "key"))
        text = parsed.get("text")
        if not isinstance(text, str) or not text.strip() or len(text) > 1800:
            raise CommandValidationError("text must be a non-empty string (<=1800 chars)")
        out: Dict[str, Any] = {"text": text.strip(), "key": None}
        if "key" in parsed:
            key = parsed.get("key")
            if not isinstance(key, str) or not key.strip() or len(key) > 128:
                raise CommandValidationError("key must be a non-empty string (<=128 chars)")
            out["key"] = key.strip()
        return out
    raise CommandValidationError(f"unknown command (not in allowlist): {command!r}")


class CommandRunner:
    """commands.json 페이로드를 검증·실행하고 처리 기록을 상태에 남긴다."""

    def __init__(self, handlers: Dict[str, Callable[[Dict[str, Any]], Tuple[bool, str]]], *,
                 allowed_modules: Sequence[str] = ALLOWED_MODULES,
                 now_fn: Optional[Callable[[], float]] = None,
                 log: Optional[Callable[[str], None]] = None,
                 max_commands_per_run: int = MAX_COMMANDS_PER_RUN) -> None:
        missing = [name for name in ALLOWED_COMMANDS if name not in handlers]
        if missing:
            raise ValueError(f"missing command handlers: {','.join(missing)}")
        self.handlers = dict(handlers)
        self.allowed_modules = tuple(allowed_modules)
        self.now_fn = now_fn
        self.log = log or (lambda msg: None)
        self.max_commands_per_run = max(1, int(max_commands_per_run))

    def _now(self) -> float:
        import time
        return float(self.now_fn()) if self.now_fn else time.time()

    def parse_payload(self, payload: Any) -> List[Any]:
        if isinstance(payload, list):
            return payload
        if isinstance(payload, dict):
            commands = payload.get("commands")
            if isinstance(commands, list):
                return commands
            return []
        return []

    def _prune_processed(self, processed: Dict[str, Any], now: float) -> None:
        for cid in list(processed.keys()):
            entry = processed.get(cid)
            ts = entry.get("at") if isinstance(entry, dict) else entry
            if not isinstance(ts, (int, float)) or (now - float(ts)) >= PROCESSED_TTL_SECONDS:
                processed.pop(cid, None)
        if len(processed) > PROCESSED_MAX_ENTRIES:
            ordered = sorted(processed.items(),
                             key=lambda kv: (kv[1].get("at", 0) if isinstance(kv[1], dict) else 0))
            for cid, _entry in ordered[: len(processed) - PROCESSED_MAX_ENTRIES]:
                processed.pop(cid, None)

    def run_payload(self, payload: Any, state: Optional[Dict[str, Any]]) -> Tuple[List[CommandResult], Dict[str, Any]]:
        state = copy.deepcopy(state) if isinstance(state, dict) else {}
        processed = state.setdefault("processed_commands", {})
        if not isinstance(processed, dict):
            processed = {}
            state["processed_commands"] = processed
        now = self._now()
        self._prune_processed(processed, now)

        results: List[CommandResult] = []
        entries = self.parse_payload(payload)
        handled = 0
        for entry in entries:
            if handled >= self.max_commands_per_run:
                self.log(f"[WARN] commands per run limit ({self.max_commands_per_run}) reached")
                break
            if not isinstance(entry, dict):
                results.append(CommandResult("", "", False, "rejected", "command entry must be an object"))
                continue
            cid = entry.get("id")
            command = entry.get("command")
            args = entry.get("args")
            if not isinstance(cid, str) or not COMMAND_ID_PATTERN.match(cid):
                results.append(CommandResult("", str(command or ""), False, "rejected",
                                             "command id is missing or invalid"))
                continue
            if cid in processed:
                results.append(CommandResult(cid, str(command or ""), False, "duplicate",
                                             "already processed command id (skipped)"))
                continue
            handled += 1
            command_name = command if isinstance(command, str) else ""
            try:
                normalized = validate_command(command_name, args, self.allowed_modules)
            except CommandValidationError as exc:
                result = CommandResult(cid, command_name or "", False, "rejected", str(exc))
                processed[cid] = {"command": command_name or "", "status": "rejected", "at": now}
                results.append(result)
                self.log(f"[CMD] rejected id={cid}: {exc}")
                continue
            try:
                ok, message = self.handlers[command_name](normalized)
            except Exception as exc:  # 핸들러 예외는 다른 명령을 막지 않는다
                ok, message = False, f"handler error: {type(exc).__name__}"
            status = "ok" if ok else "error"
            processed[cid] = {"command": command_name, "status": status, "at": now}
            result = CommandResult(cid, command_name, bool(ok), status, str(message))
            results.append(result)
            self.log(f"[CMD] {status} id={cid} command={command_name}")
        state["processed_commands"] = processed
        return results, state

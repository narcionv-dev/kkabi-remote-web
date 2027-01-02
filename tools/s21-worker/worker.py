#!/usr/bin/env python3
"""worker.py — s21-worker 메인 실행기 (갤럭시 S21 Termux, 표준 라이브러리만).

- 활성 모듈을 주기(interval_seconds)에 맞춰 실행하고, 알림은 텔레그램으로 보낸다.
- 공유 제어판 commands.json 의 허용 명령을 처리한다 (command_runner.py).
- 선택적 텔레그램 2-way 명령 (/status · /digest · /ddalkak · /check · /pause · /resume · /ask · /handoff · /toggle · /setkey · /setrelay · /place · /memo · /junior · /junior_answer · /task · /flag · /update).
- 선택적 안전 자동 업데이트 (기본 비활성, auto_update.py).
- 선택적 텔레그램 자체 업데이트 (/update [check|apply] — 기본 비활성, modules/self_update.py).
  ff-only pull → unittest 통과 시 `os.execv` 로 같은 인자·환경에서 스스로 재시작.
- 단일 실행 락 (instance_lock.py) — base_dir/worker.lock 에 flock(LOCK_EX|LOCK_NB).
  이미 다른 인스턴스가 실행 중이면 안내 로그만 남기고 즉시 exit 0. `--status` 는 락 없이 조회.
- 선택적 워커 건강·로그 정리 (modules/worker_health.py, 기본 비활성) — worker.log copytruncate 회전,
  디스크 여유·메모리 RSS 경고(쿨다운 6시간 · 0토큰 · 네트워크 0회).
- 선택적 S21 지표 위젯 (modules/status_metrics.py, 기본 비활성) — 배터리·RSS·디스크·큐·플래그·
  시간대별 문구를 15분(900초)마다 Worker POST /metrics 로 덮어쓰기 push.
- 선택적 위젯 원격 업데이트 (modules/widget_update.py, 기본 비활성) — Worker
  GET /widget/update-apply/next 를 60초마다 폴링해 대기 요청이 있을 때만 self_update apply 경로를 호출.
- 선택적 신규 모듈 5종 (geo_audit · winner_watch · security_scan · ssl_cert_watch · release_watch, 기본 비활성) —
  config.modules.<name>.enabled=true 인 모듈만 첫 실행 때 지연 import 한다(꺼져 있으면 import·실행·네트워크 0회).
- 선택적 원격 스위치 (기본 비활성, remote_config.py) — 공개 remote-config.json 의 허용 키만 반영.
- 선택적 AI 브리지 경로: `ask_llm` / `handoff` (기본 비활성 — LLM_API_KEY·HANDOFF_ENABLED 설정 시에만).
- 상태는 state.json 에 atomic write. `WORKER_TRIGGER_ENABLED=false` 는 건드리지 않는다
  (Shell 명령 실행·SSH 기능 없음).

종료 코드 (supervisor 호환):
  0   정상 종료 (--once 완료, SIGINT/SIGTERM)
  1   예기치 못한 런타임 오류
  2   설정/환경 오류
  75  자동 업데이트 적용됨 — 재시작 필요 (supervisor 가 새 코드로 재기동)
"""

from __future__ import annotations

import argparse
import copy
import importlib
import json
import os
import re
import signal
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib import parse as urlparse

from security import SecretRedactor, UrllibTransport, collect_env_secrets, make_safe_logger
from storage import (
    StorageError, load_config_file, load_json_state, now_utc_iso, parse_env_file, save_state,
)

import auto_update
import ai_handoff
import command_runner
import llm_client
import remote_config
import setkey
import telegram_bot
from modules.base import Alert, BaseModule, ModuleError, ModuleMetadata
from modules import flag_store
from modules.build_pipeline import BuildPipeline, BuildRequest
from modules.ddalkak_watcher import DdalkakWatcherModule
from modules.giveaway_watch import GiveawayWatchModule
from modules.formatting import (
    alerts_hash, mask_secrets, prune_cache, stable_state_hash, truncate_utf16,
)
from modules.gitbap_digest import GitbapDigestModule
from modules.github_watcher import GitHubWatcherModule
from modules.issue_queue import IssueQueue, build_settings as build_issue_queue_settings
from modules.kakao_memo import KakaoMemoModule
from modules.kakao_place import KakaoPlaceModule
from modules.mark_diff import MarkDiffModule
from modules.mark_watch import MarkWatchModule
from modules.mini_coder import ALIAS_PATTERN, MiniCoder
from modules.mini_coder import build_settings as build_mini_coder_settings
from modules.notion_watcher import NotionWatcherModule
from modules.rate_watch import RateWatchModule
from modules.self_update import SelfUpdate
from modules.site_health import SiteHealthModule, check_single_url
from modules.junior_news import (AnswerKeyError, JuniorNewsError, JuniorNewsModule,
                                 format_answer_key_telegram, format_live_issue,
                                 get_stored_answer_key)
from modules.web_qa import WebQaModule
from modules.widget_update import WidgetUpdateModule
from modules.task_state import (STATE_RELATIVE_PATH as TASK_STATE_RELATIVE_PATH,
                                TaskStateStore, resume_action)
from modules.worker_health import WorkerHealthModule
from modules.status_metrics import (
    DEFAULT_ALLOW_HOSTS as STATUS_METRICS_DEFAULT_ALLOW_HOSTS,
    StatusMetricsModule,
    load_module_config as load_status_metrics_config,
    validate_relay_url,
)
from instance_lock import InstanceLock, busy_message, lock_path_for

VERSION = "2.1.1"
KST = timezone(timedelta(hours=9))

EXIT_OK = 0
EXIT_RUNTIME = 1
EXIT_CONFIG = 2
EXIT_RESTART_REQUIRED = 75

DEFAULT_POLL_SLICE_SECONDS = 1
DEFAULT_TELEGRAM_POLL_TIMEOUT_SECONDS = 25
LLM_SYSTEM_PROMPT = (
    "당신은 갤럭시 S21 Termux 에서 도는 s21-worker 의 업무 보조입니다. "
    "간결하고 사실만 한국어로 답하세요."
)
# PR-T3: 알림 공통 설정 — 기본값은 기존 동작과 동일(opt-in 만 compact/AI 요약).
DEFAULT_ALERTS_CONFIG: Dict[str, Any] = {
    "format_mode": "default",          # 모듈에 따로 없을 때 적용하는 전역 format_mode
    "dedupe_enabled": True,             # worker-level 알림 key 중복 억제(TTL + 상한)
    "dedupe_ttl_seconds": 86400,
    "dedupe_max_keys": 2000,
    "unchanged_suppression": True,      # 상태 해시가 같고 이미 보낸 알림이면 재발송 0
    "ai_summary": {"enabled": False, "max_chars": 500},  # opt-in 1줄 AI 요약
}
UNCHANGED_MAX_MODULES = 64
DEFAULT_CONFIG: Dict[str, Any] = {
    "version": 1,
    "poll_slice_seconds": 1,
    "modules": {
        "github_watcher": {"enabled": True, "interval_seconds": 120, "repos": []},
        "ddalkak_watcher": {"enabled": True, "interval_seconds": 1800},
        "notion_watcher": {"enabled": False, "interval_seconds": 300, "page_ids": []},
        "site_health": {"enabled": True, "interval_seconds": 300},
        "web_qa": {"enabled": False, "interval_seconds": 3600, "targets": []},
        "status_metrics": {"enabled": False, "interval_seconds": 900},
        # 위젯 1탭 원격 업데이트 폴링 — 기본 비활성(opt-in). 꺼져 있으면 네트워크 요청 0회.
        "widget_update": {
            "enabled": False,
            "interval_seconds": 60,
            "relay_url": "",
            "request_timeout_seconds": 10,
            "allow_hosts": ["workers.dev"],
        },
        # 신규 독립 모듈 5종 — 기본 비활성(opt-in). enabled=true 인 모듈만 첫 실행 때 지연 import 한다.
        "geo_audit": {"enabled": False, "interval_seconds": 21600},
        "winner_watch": {"enabled": False, "interval_seconds": 600},
        "security_scan": {"enabled": False, "interval_seconds": 21600},
        "ssl_cert_watch": {"enabled": False, "interval_seconds": 21600},
        "release_watch": {"enabled": False, "interval_seconds": 3600},
    },
    "security": {"allow_hosts": ["narcion-spec.github.io", "narcionv-dev.github.io", "ddalkak.work"]},
    "commands": {"enabled": True, "commands_file": "commands.json"},
    "telegram_commands": {"enabled": True,
                          "poll_timeout_seconds": DEFAULT_TELEGRAM_POLL_TIMEOUT_SECONDS},
    "auto_update": {"enabled": False},
    # 텔레그램 /update 자체 업데이트 — 기본 비활성(opt-in).
    "self_update": {
        "enabled": False,
        "repo_dir": "",
        "remote": "origin",
        "branch": "main",
        "git_timeout_seconds": 60,
        "test_timeout_seconds": 120,
    },
    "handoff": {"enabled": False},
    "remote_config": {"enabled": False},
    # §9 LLM Token Saver — 목적별 budget(ask/coding) + 반복 질문 TTL 캐시
    "llm": {
        "budgets": {
            "ask": {"max_input_chars": 6000, "max_output_tokens": 300},
            "coding": {"max_input_chars": 12000, "max_output_tokens": 1500},
        },
        "cache": {"enabled": True, "ttl_seconds": 900, "max_entries": 200},
        "fallback": {"groq": {"enabled": False}},
    },
    # 미니 코더 모드 — 기본 비활성(opt-in). 텔레그램 /task 로만 동작.
    "mini_coder": {
        "enabled": False,
        "allowed_repos": {},
        # /flag 저장소 허용 1탭 토글 — 기본 false(보수적). ON 이면 런타임 allowed_repos 에 해당 alias 1개만 보강.
        "allow_ai_office": False,
        "allow_status_widget": False,
        "allowed_path_prefixes": [],
        "max_files": 5,
        "max_patch_bytes": 16384,
        "max_tasks_per_day": 20,
        "open_draft_pr": True,
        "branch_prefix": "bot/s21-task-",
        "timeout_seconds": 120,
        "max_changed_files": 5,
        "max_changed_lines": 600,
        "allowed_url_hosts": ["github.com", "raw.githubusercontent.com", "api.github.com",
                              "narcion-spec.github.io", "narcionv-dev.github.io"],
    },
    # APK 자동화 배관 — 기본 비활성(opt-in). 꺼져 있으면 시작·틱·네트워크 변화 0.
    "build_pipeline": {
        "enabled": False,
        "workflow_file": "android-build.yml",
        "mode": "normal",
    },
    # s21-task GitHub Issue 작업 큐 — 기본 비활성(opt-in). 꺼져 있으면 시작·틱·네트워크 변화 0.
    # repo 기본값은 s21-task 큐 저장소 — config.json 에 repo 키가 없어도 /flag ON 만으로 폴링된다.
    # config.json 에서 "repo": "" 또는 잘못된 형식을 명시하면 deep-merge 가 그 값을 덮어 fail-closed 유지.
    "issue_queue": {
        "enabled": False,
        "repo": "narcionv-dev/s21-task-queue",
        "poll_interval_seconds": 60,
    },
    "alerts": {
        "format_mode": "default",
        "dedupe_enabled": True,
        "dedupe_ttl_seconds": 86400,
        "dedupe_max_keys": 2000,
        "unchanged_suppression": True,
        "ai_summary": {"enabled": False, "max_chars": 500},
    },
}

# 신규 독립 모듈 5종 — name -> (모듈 경로, 클래스 이름, 기본 주기초).
# 기본 비활성(opt-in): config.modules.<name>.enabled 가 True 일 때만 첫 check() 에서 지연 import 한다.
# 꺼져 있으면 import·실행·네트워크 호출·예외가 모두 0회다(기존 S21 동작 영향 0).
OPTIN_FIVE_MODULES: Dict[str, Tuple[str, str, int]] = {
    "geo_audit": ("modules.geo_audit", "GeoAuditModule", 21600),
    "winner_watch": ("modules.winner_watch", "WinnerWatchModule", 600),
    "security_scan": ("modules.security_scan", "SecurityScanModule", 21600),
    "ssl_cert_watch": ("modules.ssl_cert_watch", "SslCertWatchModule", 21600),
    "release_watch": ("modules.release_watch", "ReleaseWatchModule", 3600),
}

# /flag 1탭 토글 키 → 신규 독립 모듈 이름 (winner_watch 는 토글 대상이 아니다).
OPTIN_FLAG_MODULES: Dict[str, str] = {
    flag_store.GEO_AUDIT_FLAG_KEY: "geo_audit",
    flag_store.RELEASE_WATCH_FLAG_KEY: "release_watch",
    flag_store.SSL_CERT_WATCH_FLAG_KEY: "ssl_cert_watch",
    flag_store.SECURITY_SCAN_FLAG_KEY: "security_scan",
}

# /flag 1탭 ON 만으로 실제 대상이 없는 config.json 도 바로 동작하게 보완하는 기본값.
GEO_AUDIT_DEFAULT_TARGETS: Tuple[Dict[str, str], ...] = (
    {"name": "kkabi-office", "url": "https://narcionv-dev.github.io/kkabi-office/"},
    {"name": "option-pro", "url": "https://narcion-spec.github.io/option-pro/"},
)
GEO_AUDIT_DEFAULT_ALLOW_HOSTS: Tuple[str, ...] = (
    "narcionv-dev.github.io", "narcion-spec.github.io",
)
RELEASE_WATCH_DEFAULT_REPOS: Tuple[str, ...] = (
    "narcionv-dev/kkabi-remote-web", "narcionv-dev/kkabi-status-widget-android",
)
SSL_CERT_WATCH_DEFAULT_TARGETS: Tuple[Dict[str, Any], ...] = (
    {"name": "option-pro", "host": "narcion-spec.github.io", "port": 443},
    {"name": "kkabi-office", "host": "narcionv-dev.github.io", "port": 443},
    {"name": "relay-worker", "host": "kkabi-remote-web-relay-kkaba.narcionv.workers.dev",
     "port": 443},
)
SSL_CERT_WATCH_PLACEHOLDER_HOST = "example.com"
SECURITY_SCAN_DEFAULT_ROOT = "."


def _ssl_target_host(item: Any) -> str:
    """ssl_cert_watch targets 항목(str/dict)에서 호스트만 뽑는다 — 형식이 아니면 ""."""
    if isinstance(item, str):
        text = item.strip()
        if "://" in text:
            return (urlparse.urlsplit(text).hostname or "").strip().lower()
        if text.count(":") == 1 and not text.startswith("["):
            left, right = text.rsplit(":", 1)
            if right.isdigit():
                return left.strip().lower()
        return text.lower()
    if isinstance(item, dict):
        host = str(item.get("host") or "").strip()
        if "://" in host:
            host = (urlparse.urlsplit(host).hostname or "").strip()
        return host.lower()
    return ""


def _is_placeholder_ssl_target(item: Any) -> bool:
    """config.example.json 자리표시자(example.com) 항목인지 — 예: {"host": "example.com"}."""
    return _ssl_target_host(item).rstrip(".") == SSL_CERT_WATCH_PLACEHOLDER_HOST


def apply_optin_module_defaults(name: str, config: Any) -> Dict[str, Any]:
    """신규 모듈 4종이 `/flag` 1탭 ON 만으로 바로 동작하도록 실제 대상 기본값을 보완한다.

    - 입력 config 는 변경하지 않고 복사본을 돌려준다(다른 모듈·다른 키는 그대로).
    - 사용자가 config.json 에 직접 넣은 값(비어 있지 않은 targets·repos·root)은 덮어쓰지 않는다.
    - 단, `ssl_cert_watch` 의 example.com 자리표시자와 `security_scan` 의 빈 root "" 는 보완한다.
    - 토글 대상 4종이 아니면 복사본만 돌려준다(winner_watch 등 다른 모듈 영향 0).
    """
    cfg: Dict[str, Any] = dict(config) if isinstance(config, dict) else {}
    if name == "geo_audit":
        targets = cfg.get("targets")
        if not isinstance(targets, list) or not targets:
            cfg["targets"] = [dict(target) for target in GEO_AUDIT_DEFAULT_TARGETS]
            allow = cfg.get("allow_hosts")
            if not isinstance(allow, list) or not allow:
                cfg["allow_hosts"] = list(GEO_AUDIT_DEFAULT_ALLOW_HOSTS)
            if not isinstance(cfg.get("notify_on_initial"), bool):
                cfg["notify_on_initial"] = False
    elif name == "release_watch":
        repos = cfg.get("repos")
        if not isinstance(repos, list) or not repos:
            cfg["repos"] = list(RELEASE_WATCH_DEFAULT_REPOS)
            if not isinstance(cfg.get("notify_on_initial"), bool):
                cfg["notify_on_initial"] = False
    elif name == "ssl_cert_watch":
        targets = cfg.get("targets")
        if (not isinstance(targets, list) or not targets
                or all(_is_placeholder_ssl_target(item) for item in targets)):
            cfg["targets"] = [dict(target) for target in SSL_CERT_WATCH_DEFAULT_TARGETS]
    elif name == "security_scan":
        root = cfg.get("root")
        if not isinstance(root, str) or not root.strip():
            cfg["root"] = SECURITY_SCAN_DEFAULT_ROOT
    return cfg


class ConfigError(Exception):
    """워커 설정 오류."""


class OptionalModuleProxy(BaseModule):
    """기본 비활성(opt-in) 신규 모듈 5종용 지연 로더.

    - 꺼져 있으면(enabled=false, 기본) import·인스턴스 생성·네트워크 호출을 전혀 하지 않는다.
    - 켜져 있을 때만 첫 check() 에서 실제 모듈을 import 해 위임한다.
    - import/초기화 실패는 ModuleError 로 바꿔 한 모듈 오류가 워커·다른 모듈을 멈추지 않게 한다.
    """

    def __init__(self, module_path: str, class_name: str, metadata: ModuleMetadata,
                 env: Optional[Dict[str, Any]] = None, **kwargs: Any) -> None:
        super().__init__(env, **kwargs)
        self.metadata = metadata
        self._module_path = module_path
        self._class_name = class_name
        self._impl: Optional[BaseModule] = None

    def _load(self) -> BaseModule:
        if self._impl is not None:
            return self._impl
        try:
            imported = importlib.import_module(self._module_path)
            module_cls = getattr(imported, self._class_name)
            impl = module_cls(self.env, transport=self.transport, now_fn=self.now_fn,
                              log=self.log, resolver=self.resolver)
        except Exception as exc:
            raise ModuleError(f"optional module load failed: {self.name}: {type(exc).__name__}") from None
        self._impl = impl
        return impl

    def check(self, config: Optional[Dict[str, Any]],
              state: Optional[Dict[str, Any]]) -> Tuple[List[Alert], Dict[str, Any]]:
        if not self.enabled(config):
            return [], self.copy_state(state)
        return self._load().check(apply_optin_module_defaults(self.name, config), state)

    def on_alerts_sent(self, state: Dict[str, Any], alerts: List[Alert]) -> None:
        if self._impl is not None:
            self._impl.on_alerts_sent(state, alerts)

    def digest(self, config: Optional[Dict[str, Any]]) -> List[str]:
        if self._impl is None or not self.enabled(config):
            return []
        return self._impl.digest(config)

    def sync_env(self, env: Dict[str, Any]) -> None:
        """/setkey 등 env 변경 직후 env 사본을 최신값으로 맞춘다(로드 전/후 모두)."""
        self.env = dict(env)
        if self._impl is not None:
            self._impl.env = dict(env)


def default_worker_state() -> Dict[str, Any]:
    return {
        "version": 2,
        "modules": {},
        "control": {"paused": False, "paused_until": None},
        "interval_overrides": {},
        "processed_commands": {},
        "last_run": {},
        "telegram_update_offset": None,
        "auto_update": {"last_check_at": None, "last_status": None},
        "remote_config": {"last_check_at": None, "last_status": None, "last_error": None,
                          "overrides": {}},
        "module_toggles": {},
        "handoff": {"sent_keys": {}, "last_post_at": None},
        # PR-T3: worker-level 알림 key dedupe 캐시(상한 있음) · 모듈별 unchanged 판별 상태
        "dedupe": {"keys": {}},
        "unchanged": {},
        "mini_coder": {"daily_count": {"date": None, "count": 0}, "last_task": None},
        "issue_queue": {"last_poll_at": None, "last_status": None},
        "self_update": {"last_status": None, "last_action_at": None,
                        "restart_requested": False, "restart_pending": None},
        # v2.1.1 /status — 업타임·마지막 사이클·최근 24h 오류 기록
        "started_at": None,
        "last_cycle_at": None,
        "error_log": [],
    }


def _deep_merge(base: Dict[str, Any], override: Dict[str, Any]) -> Dict[str, Any]:
    out = dict(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = value
    return out


def load_worker_config(path: Any) -> Dict[str, Any]:
    raw = load_config_file(path)
    cfg = _deep_merge(DEFAULT_CONFIG, raw)
    slice_seconds = cfg.get("poll_slice_seconds", DEFAULT_POLL_SLICE_SECONDS)
    if isinstance(slice_seconds, bool) or not isinstance(slice_seconds, (int, float)) or slice_seconds < 0.1:
        raise ConfigError("poll_slice_seconds must be a number >= 0.1")
    if not isinstance(cfg.get("modules", {}), dict):
        raise ConfigError("modules must be an object")
    return cfg


class Worker:
    def __init__(self, config: Dict[str, Any], env: Dict[str, Any], base_dir: Path, *,
                 state_path: Optional[Path] = None,
                 commands_path: Optional[Path] = None,
                 env_path: Optional[Path] = None,
                 config_path: Optional[Path] = None,
                 modules: Optional[Dict[str, Any]] = None,
                 transport: Any = None,
                 now_fn: Optional[Callable[[], float]] = None,
                 sleep_fn: Optional[Callable[[float], None]] = None,
                 resolver: Any = None,
                 log: Optional[Callable[[str], None]] = None,
                 dry_run: bool = False,
                 instance_lock: Any = None) -> None:
        self.config = config
        self.instance_lock = instance_lock
        self.env = env
        self.base_dir = Path(base_dir)
        self.state_path = Path(state_path) if state_path else self.base_dir / "state.json"
        self.env_path = Path(env_path) if env_path else self.base_dir / ".env"
        # /flag 가 실제로 읽고 쓰는 config.json 원문 경로 (기본은 worker 폴더의 config.json).
        self.config_path = Path(config_path) if config_path else self.base_dir / "config.json"
        self.flag_store = flag_store.FlagStore(
            self.config_path, audit_path=self.base_dir / flag_store.AUDIT_RELATIVE_PATH)
        cmd_cfg = config.get("commands") if isinstance(config.get("commands"), dict) else {}
        self.commands_enabled = cmd_cfg.get("enabled", True) is not False
        if commands_path is not None:
            self.commands_path = Path(commands_path)
        else:
            name = str(cmd_cfg.get("commands_file") or "commands.json")
            self.commands_path = Path(name) if Path(name).is_absolute() else self.base_dir / name
        self.transport = transport or UrllibTransport()
        self.now_fn = now_fn or time.time
        self.sleep_fn = sleep_fn or time.sleep
        self.resolver = resolver
        self.dry_run = dry_run
        self._log_sink = log
        self.redactor_log = make_safe_logger(log, env)
        self.log = self.redactor_log
        self.redactor = SecretRedactor(collect_env_secrets(self.env))
        # P0 — 시작 시 .env 권한 검사(!=0600 이면 경고 + 자동 0600 시도, 키 내용은 절대 출력 안 함)
        self._enforce_env_permissions()
        self.restart_required = False
        self.emitted: List[str] = []
        self.dedupe_skipped = 0
        self.newly_handled: List[Alert] = []
        self.state = load_json_state(self.state_path, default_worker_state)
        self._ensure_state_shape()
        # /update 재시작 요청 — state.json 에 남아 있으면 재기동 후에도 os.execv 로 이어간다.
        su_state = self.state.get("self_update") if isinstance(self.state.get("self_update"), dict) else {}
        self.restart_requested = bool(su_state.get("restart_requested"))
        self._restart_pending = su_state.get("restart_pending")
        self.execv_fn: Callable[[str, List[str]], Any] = os.execv

        if modules is not None:
            self.modules = dict(modules)
        else:
            self.modules = self._build_modules()

        # 원격 스위치(공개 remote-config.json) — config 에 없으면 기본 비활성(네트워크 요청 0회).
        self._base_config = config
        # /flag 가 config.json 에 저장한 Issue 큐 ON/OFF 를 재시작 뒤에도 이어받는다.
        self._restore_persisted_flag_overrides()
        self._remote_overrides: Dict[str, Any] = {}
        self._restore_remote_overrides()

        # 선택 AI 브리지 경로 — 키/스위치가 없으면 둘 다 비활성 상태로 남는다.
        self.llm_client = self._build_llm_client()
        self.handoff_poster = ai_handoff.HandoffPoster(
            self.env, self.config, transport=self.transport,
            now_fn=self.now_fn, log=self.log,
        )

        self.bot = telegram_bot.TelegramCommandBot(
            str(env.get("TELEGRAM_BOT_TOKEN") or ""),
            str(env.get("TELEGRAM_CHAT_ID") or ""),
            transport=self.transport, log=self.log,
            menu_provider=self._menu_payload,
            flag_provider=self._flag_payload,
        )
        self.command_runner = command_runner.CommandRunner(
            self._build_command_handlers(), allowed_modules=tuple(self.modules.keys()),
            now_fn=self.now_fn, log=self.log,
        )
        # 미니 코더 모드 — 기본 비활성. 상태는 state.json → mini_coder.daily_count.
        self.mini_coder = MiniCoder(
            self.env, self.config, base_dir=self.base_dir,
            state=self.state["mini_coder"], llm_client=self.llm_client,
            transport=self.transport, now_fn=self.now_fn, log=self.log, save_fn=self.save,
        )
        # 텔레그램 /update 자체 업데이트 — 기본 비활성(config.json self_update.enabled=false).
        self.self_update = SelfUpdate(self.config, self.env, self.base_dir, log=self.log)
        # APK 자동화 배관(opt-in) — build_pipeline.enabled=true 일 때만 tick 에서 재개 조회.
        self.build_pipeline = BuildPipeline(
            self.env, self.config, transport=self.transport,
            now_fn=self.now_fn, log=self.log,
        )
        # s21-task Issue 큐(opt-in) — issue_queue.enabled=true 일 때만 초기화·폴링.
        self.issue_queue: Optional[IssueQueue] = None
        self._init_issue_queue()
        self.task_state = TaskStateStore(
            self.base_dir / TASK_STATE_RELATIVE_PATH, redactor=self.redactor, now_fn=self.now_fn,
        )

    # ------------------------------------------------------------------ 상태

    def _ensure_state_shape(self) -> None:
        for key, value in default_worker_state().items():
            if key not in self.state:
                self.state[key] = value
        if not isinstance(self.state.get("modules"), dict):
            self.state["modules"] = {}
        if not isinstance(self.state.get("control"), dict):
            self.state["control"] = {"paused": False, "paused_until": None}
        if not isinstance(self.state.get("interval_overrides"), dict):
            self.state["interval_overrides"] = {}
        if not isinstance(self.state.get("processed_commands"), dict):
            self.state["processed_commands"] = {}
        if not isinstance(self.state.get("last_run"), dict):
            self.state["last_run"] = {}
        if not isinstance(self.state.get("auto_update"), dict):
            self.state["auto_update"] = {"last_check_at": None, "last_status": None}
        if not isinstance(self.state.get("dedupe"), dict):
            self.state["dedupe"] = {"keys": {}}
        if not isinstance(self.state["dedupe"].get("keys"), dict):
            self.state["dedupe"]["keys"] = {}
        if not isinstance(self.state.get("unchanged"), dict):
            self.state["unchanged"] = {}
        if not isinstance(self.state.get("remote_config"), dict):
            self.state["remote_config"] = {"last_check_at": None, "last_status": None,
                                           "last_error": None, "overrides": {}}
        if not isinstance(self.state.get("module_toggles"), dict):
            self.state["module_toggles"] = {}
        mc_state = self.state.get("mini_coder")
        if not isinstance(mc_state, dict):
            mc_state = {"daily_count": {"date": None, "count": 0}, "last_task": None}
            self.state["mini_coder"] = mc_state
        if not isinstance(mc_state.get("daily_count"), dict):
            mc_state["daily_count"] = {"date": None, "count": 0}
        if not isinstance(self.state.get("started_at"), (int, float)):
            self.state["started_at"] = None
        if not isinstance(self.state.get("last_cycle_at"), (int, float)):
            self.state["last_cycle_at"] = None
        if not isinstance(self.state.get("error_log"), list):
            self.state["error_log"] = []
        su_state = self.state.get("self_update")
        if not isinstance(su_state, dict):
            self.state["self_update"] = {"last_status": None, "last_action_at": None,
                                          "restart_requested": False, "restart_pending": None}

    def _enforce_env_permissions(self) -> None:
        """`.env` 권한이 0600 이 아니면 경고하고 자동 수정한다 — 실패 시 고정 경고문만."""
        try:
            result = setkey.check_env_permissions(self.env_path)
        except Exception:
            return
        if not result.get("exists"):
            return
        if result.get("mode") == setkey.ENV_PERMISSION_MODE:
            return
        if result.get("fixed"):
            mode = result.get("mode")
            mode_text = f"{int(mode):04o}" if isinstance(mode, int) else "?"
            self.log(f"[WARN] .env permissions were {mode_text} — fixed to 0600")
        else:
            self.log(setkey.INSECURE_ENV_WARNING)

    def _record_error(self, module: str = "worker") -> None:
        """최근 오류 타임스탬프 기록 (상태 상한 200건) — /status 의 Errors (Last 24h) 용."""
        log = self.state.get("error_log")
        if not isinstance(log, list):
            log = []
            self.state["error_log"] = log
        log.append(self.now())
        if len(log) > 200:
            del log[: len(log) - 200]

    def _build_modules(self) -> Dict[str, Any]:
        common = dict(transport=self.transport, now_fn=self.now_fn, log=self.log,
                      resolver=self.resolver)
        modules: Dict[str, Any] = {
            "github_watcher": GitHubWatcherModule(self.env, **common),
            "ddalkak_watcher": DdalkakWatcherModule(self.env, **common),
            "giveaway_watch": GiveawayWatchModule(self.env, **common),
            "gitbap_digest": GitbapDigestModule(self.env, **common),
            "notion_watcher": NotionWatcherModule(self.env, **common),
            "site_health": SiteHealthModule(self.env, **common),
            "junior_news": JuniorNewsModule(self.env, sender=self._send_junior_news, **common),
            "web_qa": WebQaModule(self.env, **common),
            "rate_watch": RateWatchModule(self.env, **common),
            "mark_watch": MarkWatchModule(self.env, **common),
            "mark_diff": MarkDiffModule(self.env, **common),
            "kakao_place": KakaoPlaceModule(self.env, **common),
            "kakao_memo": KakaoMemoModule(self.env, save_env=self._save_memo_env, **common),
            "worker_health": WorkerHealthModule(self.env, base_dir=self.base_dir, **common),
            "status_metrics": StatusMetricsModule(
                self.env, base_dir=self.base_dir, config_provider=lambda: self.config,
                state_provider=lambda: (
                    (self.state.get("modules") if isinstance(self.state.get("modules"), dict) else {})
                    .get("status_metrics") or {}
                ),
                modules_state_provider=lambda: (
                    self.state.get("modules") if isinstance(self.state.get("modules"), dict) else {}
                ),
                **common,
            ),
            # 위젯 원격 업데이트(opt-in) — 대기 요청(200 pending:true)이 있을 때만 self_update apply 호출.
            "widget_update": WidgetUpdateModule(
                self.env, apply_fn=self._apply_widget_update, **common,
            ),
        }
        # 신규 독립 모듈 5종(기본 비활성 · opt-in) — 지연 로더만 등록하고 꺼져 있으면 import 하지 않는다.
        for name, (module_path, class_name, interval) in OPTIN_FIVE_MODULES.items():
            metadata = ModuleMetadata(
                name=name, title=name, default_interval_seconds=interval,
                enabled_by_default=False,
            )
            modules[name] = OptionalModuleProxy(module_path, class_name, metadata,
                                                self.env, **common)
        return modules

    def _send_junior_news(self, chat_id: str, text: str) -> bool:
        """주니어 오늘 신문 07:30 발송 — 지정 chat_id 로 기존 telegram_bot sendMessage 를 호출한다."""
        token = str(self.env.get("TELEGRAM_BOT_TOKEN") or "").strip()
        target = str(chat_id or "").strip()
        if self.dry_run or not token or not target:
            self.log(text)
            return False
        bot = telegram_bot.TelegramCommandBot(token, target, transport=self.transport, log=self.log)
        return bot.send_message(text)

    def _build_llm_client(self) -> Optional[llm_client.LLMClient]:
        try:
            cfg = llm_client.load_llm_config(self.env)
        except llm_client.LLMConfigError as exc:
            self.log(f"[WARN] LLM config: {exc}")
            return None
        if not cfg.enabled:
            return None
        llm_cfg = self.config.get("llm") if isinstance(self.config.get("llm"), dict) else {}
        return llm_client.LLMClient(
            cfg, transport=self.transport, resolver=self.resolver, log=self.log,
            budgets=llm_cfg.get("budgets"), cache=llm_cfg.get("cache"), clock=self.now_fn,
            fallback=llm_cfg.get("fallback"),
        )

    # ---------------------------------------------------------------- 선택 AI 브리지

    def llm_enabled(self) -> bool:
        return self.llm_client is not None and self.llm_client.enabled

    def handoff_enabled(self) -> bool:
        return self.handoff_poster.enabled()

    def ask_llm(self, prompt: str) -> Tuple[bool, str]:
        """명시적 opt-in 경로 — LLM_API_KEY 가 있어야만 외부 LLM 을 호출한다."""
        if not self.llm_enabled():
            return False, "AI 브리지(LLM) 비활성 — .env 의 LLM_API_KEY 를 채우면 활성화됩니다."
        question = str(prompt or "").strip()
        if not question:
            return False, "질문이 비어 있어요."
        try:
            completer = getattr(self.llm_client, "complete_with_task", None)
            if callable(completer):
                answer = completer("ask", question, system=LLM_SYSTEM_PROMPT)
            else:
                answer = self.llm_client.complete(question, system=LLM_SYSTEM_PROMPT)
        except llm_client.LLMError as exc:
            return False, f"LLM 호출 실패: {exc}"
        return True, answer or "(빈 응답)"

    def post_handoff(self, text: str, idempotency_key: Optional[str] = None) -> Tuple[bool, str]:
        """명시적 opt-in 경로 — HANDOFF_ENABLED=true + 대상/토큰이 있어야만 게시한다."""
        if not self.handoff_poster.enabled():
            return False, ("AI 핸드오프 비활성 — HANDOFF_ENABLED=true 와 "
                           "NOTION_TOKEN/GITHUB_TOKEN·대상(notion_page_id 또는 github_repo/issue)이 필요합니다.")
        body = str(text or "").strip()
        if not body:
            return False, "핸드오프 내용이 비어 있어요."
        result, new_state = self.handoff_poster.post(
            self.state, body, idempotency_key=idempotency_key,
        )
        if isinstance(new_state, dict) and isinstance(new_state.get("handoff"), dict):
            self.state["handoff"] = new_state["handoff"]
        if result.status in ("sent", "partial"):
            self.save()
        ok = result.status in ("sent", "partial")
        return ok, f"handoff: {result.status} — {result.message}"

    def _reload_after_setkey(self) -> None:
        """env 가 바뀐 직후 메모리 redactor · log · LLMClient 를 새 설정으로 교체한다(재시작 불필요)."""
        self.redactor = SecretRedactor(collect_env_secrets(self.env))
        self.redactor_log = make_safe_logger(self._log_sink, self.env)
        self.log = self.redactor_log
        bot = getattr(self, "bot", None)
        if bot is not None:
            bot.log = self.log
        self.llm_client = self._build_llm_client()
        mc = getattr(self, "mini_coder", None)
        sync = getattr(mc, "sync_context", None)
        if callable(sync):
            sync(env=self.env, log=self.log, llm_client=self.llm_client)
        # status_metrics 는 env 사본으로 RELAY_TOKEN·AI 요약을 계산하므로 재시작 없이 최신 env 로 맞춘다.
        modules = getattr(self, "modules", None)
        status_module = modules.get("status_metrics") if isinstance(modules, dict) else None
        if status_module is not None:
            status_module.env = dict(self.env)
        # widget_update 도 env 사본으로 RELAY_TOKEN·RELAY_URL 을 읽으므로 최신 env 로 맞춘다.
        widget_module = modules.get("widget_update") if isinstance(modules, dict) else None
        if widget_module is not None:
            widget_module.env = dict(self.env)
        # 신규 선택 모듈 5종(지연 로더 + 이미 로드된 실제 모듈)도 최신 env 사본으로 맞춘다.
        for name in OPTIN_FIVE_MODULES:
            optin_module = modules.get(name) if isinstance(modules, dict) else None
            sync_env = getattr(optin_module, "sync_env", None)
            if callable(sync_env):
                sync_env(self.env)

    def _save_memo_env(self, updates: Dict[str, str]) -> None:
        """카카오 메모 토큰 자동 갱신 결과를 메모리와 `.env`(0600)에 반영한다(재시작 불필요).

        메모리(env)는 먼저 갱신하고 `.env` 저장 실패(SetKeyError)는 호출자(토큰 저장 훅)가
        프로세스 중단 없이 삼킨다 — 이번 전송은 새 토큰으로 계속 진행된다.
        """
        for key, value in updates.items():
            self.env[key] = value
        setkey.save_service_values(self.env_path, dict(updates))
        self._reload_after_setkey()

    def apply_setkey(self, arg: str) -> Tuple[bool, str, Optional[str]]:
        """텔레그램 /setkey 처리 — (.env 원자적 갱신 + 메모리 즉시 반영).

        (ok, reply, detail) 를 돌려준다. detail 은 괄호 안에 붙일 짧은 설명(키 길이 등)이며
        API 키 원문·앞자리는 응답·로그·상태 어디에도 넣지 않는다.
        """
        try:
            request = setkey.parse_setkey_args(arg)
        except setkey.SetKeyError as exc:
            return False, f"❌ {exc}", None
        if request.action == "usage":
            return True, setkey.USAGE_TEXT, None
        if request.action == "status":
            return True, setkey.setkey_status_text(self.env), None
        if request.action == "off":
            try:
                setkey.disable_llm_key(self.env_path)
            except setkey.SetKeyError as exc:
                return False, f"❌ {exc}", None
            self.env["LLM_API_KEY"] = ""
            self._reload_after_setkey()
            return True, "✅ LLM 키 비활성화 완료 — /ask 비활성", None
        provider = request.provider
        if provider in setkey.SERVICE_ENV_KEYS:
            # 서비스 키(kakao) — LLM 프로바이더/모델은 건드리지 않고 해당 env 키 한 줄만 갱신한다.
            try:
                setkey.save_service_key(self.env_path, provider, request.api_key)
            except setkey.SetKeyError as exc:
                return False, f"❌ {exc}", None
            self.env[setkey.SERVICE_ENV_KEYS[provider]] = request.api_key
            self._reload_after_setkey()
            label, usage = setkey.SERVICE_REPLY.get(provider, (provider, "/place 사용 가능"))
            detail = f"키 길이 {len(request.api_key)}자"
            if provider == setkey.RELAY_PROVIDER:
                # RELAY_TOKEN 즉시 반영 — 지표 위젯 예약을 비워 15분 대기 없이 다음 사이클에 바로 push.
                self._reset_status_metrics_schedule()
                if self._status_metrics_enabled():
                    detail += " · 다음 사이클에 바로 push"
                else:
                    detail += " · 지표 위젯 꺼짐(/flag 로 켜기)"
            return True, f"✅ {label} 키 설정 완료 — {usage}", detail
        model = setkey.resolve_model(provider, request.model, self.env)
        try:
            setkey.save_llm_config(self.env_path, provider, request.api_key, model)
        except setkey.SetKeyError as exc:
            return False, f"❌ {exc}", None
        self.env["LLM_PROVIDER"] = provider
        self.env["LLM_MODEL"] = model
        self.env["LLM_API_KEY"] = request.api_key
        self._reload_after_setkey()
        detail = f"키 길이 {len(request.api_key)}자"
        if not self.llm_enabled():
            detail += " · LLM 초기화 확인 필요"
        return True, f"✅ LLM 설정 완료: {provider} / {model}", detail

    def handle_setkey_message(self, arg: str, message: Dict[str, Any]) -> str:
        """텔레그램 /setkey 디스패처 — 원본 메시지 삭제 · 채팅 재검증 · 키 비노출."""
        msg = message if isinstance(message, dict) else {}
        chat = msg.get("chat") if isinstance(msg.get("chat"), dict) else {}
        if not self.bot.is_authorized_chat(chat.get("id")):
            return "⛔ 허용되지 않은 채팅입니다."
        has_payload = bool(str(arg or "").strip())
        deleted = False
        if has_payload:
            # 키가 섞여 있을 수 있는 메시지는 처리 즉시 best-effort 삭제한다.
            deleted = self.bot.delete_message(msg.get("message_id"))
            if not deleted:
                # 원문은 절대 로그로 남기지 않는다.
                self.log(setkey.DELETE_FAILED_LOG)
        _ok, reply, detail = self.apply_setkey(arg)
        if has_payload:
            deletion = "원본 메시지 삭제 완료" if deleted else "메시지 삭제 실패 — 직접 삭제 권장"
            inside = f"{detail} · {deletion}" if detail else deletion
            reply = f"{reply} ({inside})"
        return self.redactor.redact(reply)

    # ---------------------------------------------------------------- /setrelay (RELAY_URL)

    _RELAY_URL_ERROR_REASONS: Dict[str, str] = {
        "relay_url is empty": "URL 이 비어 있습니다",
        "relay_url must use https": "https:// 여야 합니다",
        "relay_url must not contain userinfo": "userinfo(@) 는 허용되지 않습니다",
        "relay_url must not contain query or fragment": "? 쿼리·# 조각은 허용되지 않습니다",
        "relay_url must be an origin without a path": "경로 없이 오리진만 입력하세요",
        "relay_url has an invalid port": "포트 형식이 잘못됐습니다",
        "relay_url must use port 443": "443 포트만 허용됩니다",
        "relay_url host is invalid": "호스트 형식이 잘못됐습니다",
        "relay_url host must be a hostname, not an IP address": "IP 주소는 허용되지 않습니다",
        "relay_url host is not allowed": "허용되지 않은 호스트입니다",
    }

    def _status_metrics_allow_hosts(self) -> Tuple[str, ...]:
        """status_metrics 모듈 설정의 allow_hosts — 설정이 깨졌으면 기본값(workers.dev)으로 fail-closed."""
        try:
            cfg = load_status_metrics_config(self.module_cfg("status_metrics"))
            hosts = tuple(str(host).strip().lower() for host in cfg.get("allow_hosts") or ()
                          if str(host).strip())
            if hosts:
                return hosts
        except Exception:
            pass
        return tuple(STATUS_METRICS_DEFAULT_ALLOW_HOSTS)

    def _status_metrics_config_relay_url(self) -> str:
        """config.modules.status_metrics.relay_url 이 비어 있지 않은지 — .env RELAY_URL 보다 config 가 우선한다."""
        cfg = self.module_cfg("status_metrics")
        return str(cfg.get("relay_url") or "").strip()

    def _relay_url_reject_reason(self, code: str, allow_hosts: Tuple[str, ...]) -> str:
        """validate_relay_url() 거부 사유를 짧은 한국어 안내로 바꾼다(입력 원문은 절대 넣지 않는다)."""
        if code == "relay_url host is not allowed":
            return f"허용되지 않은 호스트입니다 ({', '.join(allow_hosts)} 만 허용)"
        return self._RELAY_URL_ERROR_REASONS.get(code, "형식이 올바르지 않습니다")

    def apply_setrelay(self, arg: str) -> Tuple[bool, str, Optional[str]]:
        """텔레그램 `/setrelay <https://...workers.dev>` 처리 — `.env` RELAY_URL 원자적 갱신 + 즉시 반영.

        - http·허용 밖 호스트·경로·쿼리·userinfo·비 443 포트는 status_metrics.validate_relay_url()
          로 fail-closed 거부하고 `.env` 를 건드리지 않는다.
        - 정확한 `/metrics` 경로와 끝 `/` 는 정규화로 떼어낸다.
        - 저장 성공 시 worker.env · status_metrics.env 사본을 hot-reload 하고 예약(last_run)을 비워
          다음 사이클에 곧바로 POST /metrics 가 나가게 한다(지표 위젯이 켜져 있을 때).
        """
        if not str(arg or "").strip():
            return True, setkey.SETRELAY_USAGE_TEXT, None
        try:
            candidate = setkey.normalize_relay_url_arg(arg)
        except setkey.SetKeyError as exc:
            self.log("[WARN] /setrelay rejected: invalid format")
            return False, f"❌ {exc}", None
        allow_hosts = self._status_metrics_allow_hosts()
        try:
            normalized = validate_relay_url(candidate, allow_hosts)
        except ValueError as exc:
            code = str(exc)
            self.log(f"[WARN] /setrelay rejected: {code[:80]}")
            return False, f"❌ relay URL 거부 — {self._relay_url_reject_reason(code, allow_hosts)}", None
        try:
            setkey.save_relay_url(self.env_path, normalized)
        except setkey.SetKeyError as exc:
            return False, f"❌ {exc}", None
        self.env[setkey.RELAY_URL_ENV_KEY] = normalized
        self._reload_after_setkey()
        self._reset_status_metrics_schedule()
        if self._status_metrics_enabled():
            detail = "다음 사이클에 바로 push"
        else:
            detail = "지표 위젯 꺼짐(/flag 로 켜기)"
        if self._status_metrics_config_relay_url():
            detail += " · ⚠️ config relay_url 우선"
        return True, f"✅ RELAY_URL 저장 완료 ({detail})", None

    def handle_setrelay_message(self, arg: str, message: Dict[str, Any]) -> str:
        """텔레그램 /setrelay 디스패처 — 채팅 재검증 · 거부 시 .env 무변경 · 응답에 값 원문 비노출."""
        msg = message if isinstance(message, dict) else {}
        chat = msg.get("chat") if isinstance(msg.get("chat"), dict) else {}
        if not self.bot.is_authorized_chat(chat.get("id")):
            self.log("[WARN] unauthorized /setrelay ignored")
            return "⛔ 허용되지 않은 채팅입니다."
        _ok, reply, _detail = self.apply_setrelay(arg)
        return self.redactor.redact(reply)

    def handle_task(self, arg: str) -> str:
        """텔레그램 /task — 미니 코더 모드 (기본 비활성 · 가드 fail-closed)."""
        self.mini_coder.llm_client = self.llm_client
        sync = getattr(self.mini_coder, "sync_context", None)
        if callable(sync):
            sync(env=self.env, log=self.log, llm_client=self.llm_client)
        return self.mini_coder.handle_command(arg)

    # ---------------------------------------------------------------- s21-task Issue 큐 (opt-in)

    def _init_issue_queue(self) -> None:
        """issue_queue.enabled=true 일 때만 IssueQueue 를 초기화한다 — 오류는 로그만 남기고 계속."""
        try:
            settings = build_issue_queue_settings(self.config)
        except Exception as exc:
            self.log(f"[WARN] issue_queue config: {type(exc).__name__}")
            return
        if settings.get("enabled") is not True:
            return
        try:
            state_file = str(settings.get("state_file") or "").strip()
            if state_file:
                candidate = Path(state_file)
                state_path = candidate if candidate.is_absolute() else self.base_dir / candidate
            else:
                state_path = self.base_dir / "state" / "issue_queue.json"
            self.issue_queue = IssueQueue(
                self.env, self.config, transport=self.transport, now_fn=self.now_fn,
                log=self.log, state_path=state_path,
            )
        except Exception as exc:
            self.issue_queue = None
            self.log(f"[WARN] issue_queue init failed: {type(exc).__name__}")

    def _issue_queue_due(self, now: float) -> bool:
        """enabled 이고 poll_interval_seconds 가 지났을 때만 폴링한다(틱마다 요청 0)."""
        queue = self.issue_queue
        if queue is None or not queue.enabled:
            return False
        interval = queue.settings.get("poll_interval_seconds")
        if isinstance(interval, bool) or not isinstance(interval, (int, float)):
            interval = 60
        iq_state = self.state.get("issue_queue")
        last = iq_state.get("last_poll_at") if isinstance(iq_state, dict) else None
        if isinstance(last, (int, float)) and not isinstance(last, bool):
            if now - float(last) < float(interval):
                return False
        return True

    def process_issue_queue(self, now: Optional[float] = None) -> Dict[str, Any]:
        """s21-task Issue 큐 1회 폴링 — 선점된 정제 작업만 mini_coder 경로로 실행하고 결과 라벨을 갱신한다."""
        summary: Dict[str, Any] = {"status": "disabled"}
        queue = self.issue_queue
        if queue is None or not queue.enabled:
            return summary
        now_ts = self.now() if now is None else float(now)
        iq_state = self.state.get("issue_queue")
        if not isinstance(iq_state, dict):
            iq_state = {"last_poll_at": None, "last_status": None}
            self.state["issue_queue"] = iq_state
        repo = str(queue.settings.get("repo") or "").strip()
        if not repo:
            summary["status"] = "no_repo"
            self.log("[WARN] issue_queue: repo 미설정 — 폴링 건너뜀")
            return summary
        iq_state["last_poll_at"] = now_ts
        try:
            result = queue.poll_once(repo)
        except Exception as exc:
            reason = self.redactor.redact(str(exc))[:200]
            self.log(f"[ERROR] issue_queue: {type(exc).__name__}: {reason}")
            iq_state["last_status"] = "error"
            self._record_error("issue_queue")
            summary["status"] = "error"
            self.save()
            return summary
        iq_state["last_status"] = result.status
        summary["status"] = result.status
        if result.status != "claimed" or result.task is None:
            if result.status == "error" and result.reason:
                self.log(f"[WARN] issue_queue: {self.redactor.redact(str(result.reason))[:200]}")
            self.save()
            return summary

        task = result.task
        alias = str(getattr(task, "alias", "") or "").strip()
        instruction = str(getattr(task, "instruction", "") or "").strip()
        issue_number = getattr(task, "issue_number", None)
        summary["issue_number"] = issue_number
        if not ALIAS_PATTERN.match(alias) or not instruction:
            # 본문은 issue_queue 가 이미 검증·마스킹했지만 굳이 한 번 더 fail-closed 로 막는다.
            self.log(f"[WARN] issue_queue: invalid task payload rejected (#{issue_number})")
            self._finish_queue_task(queue, task, success=False, summary=summary)
            self.save()
            return summary

        # 기존 /task 와 같은 mini_coder 경로 — 정제된 별칭·지시문 문자열만 데이터로 전달(셸 실행 없음).
        try:
            reply = self.handle_task(f"{alias} {instruction}")
        except Exception as exc:
            self.log(f"[ERROR] mini_coder: {type(exc).__name__}")
            self._record_error("mini_coder")
            reply = ""
        lines = reply.splitlines() if reply else []
        ok = bool(lines) and lines[0].startswith("✅ 미니 코더 완료")
        self._finish_queue_task(queue, task, success=ok, summary=summary)
        if reply:
            self._emit_out(self.redactor.redact(reply))
        self.log(f"[INFO] issue_queue: task #{issue_number} {'done' if ok else 'failed'}")
        self.save()
        return summary

    def _finish_queue_task(self, queue: IssueQueue, task: Any, *, success: bool,
                           summary: Dict[str, Any]) -> None:
        """결과 라벨(s21-done/s21-failed) 부착 — 실패해도 로그만 남기고 루프를 유지한다."""
        try:
            labelled = bool(queue.finish_task(task, success=success))
        except Exception as exc:
            labelled = False
            self.log(f"[WARN] issue_queue label: {type(exc).__name__}")
        summary["ok"] = bool(success)
        summary["labelled"] = labelled

    # ---------------------------------------------------------------- APK 자동화 배관 (opt-in)

    def build_request(self, repo: str, branch: str, *, pr_number: Optional[int] = None,
                      commit_sha: str = "", mode: str = "") -> BuildRequest:
        """BuildPipeline 에 넘길 요청 객체(네트워크 호출 없음)."""
        return BuildRequest(repo=repo, branch=branch, pr_number=pr_number,
                            commit_sha=commit_sha,
                            mode=mode or str(self.build_pipeline.settings.get("mode") or "normal"))

    def resume_pending_tasks(self) -> List[Dict[str, Any]]:
        """중단된 task_state 작업의 재개 동작 조회(§39 — build_pipeline 옵트인 시에만)."""
        if not self.build_pipeline.enabled:
            return []
        candidates: List[Dict[str, Any]] = []
        for task in self.task_state.pending():
            action = resume_action(task)
            if action == "none":
                continue
            candidates.append({
                "id": task.get("id"),
                "status": task.get("status"),
                "repo": task.get("repo"),
                "action": action,
            })
        if candidates:
            self.log(f"[INFO] task_state resume candidates: {len(candidates)}")
        return candidates

    def now(self) -> float:
        return float(self.now_fn())

    def save(self) -> None:
        save_state(self.state_path, self.state)

    # ---------------------------------------------------------------- 모듈 설정

    def module_cfg(self, name: str) -> Dict[str, Any]:
        modules = self.config.get("modules") if isinstance(self.config.get("modules"), dict) else {}
        cfg = modules.get(name)
        merged: Dict[str, Any] = dict(cfg) if isinstance(cfg, dict) else {}
        # 전역 alerts.format_mode 는 모듈에 따로 지정하지 않았을 때만 쓴다.
        if "format_mode" not in merged:
            alerts_cfg = self.config.get("alerts")
            if isinstance(alerts_cfg, dict) and alerts_cfg.get("format_mode") is not None:
                merged["format_mode"] = alerts_cfg.get("format_mode")
        return merged

    def alerts_config(self) -> Dict[str, Any]:
        out: Dict[str, Any] = dict(DEFAULT_ALERTS_CONFIG)
        out["ai_summary"] = dict(DEFAULT_ALERTS_CONFIG["ai_summary"])
        raw = self.config.get("alerts")
        if isinstance(raw, dict):
            out.update(raw)
        if not isinstance(out.get("ai_summary"), dict):
            out["ai_summary"] = dict(DEFAULT_ALERTS_CONFIG["ai_summary"])
        else:
            merged_summary = dict(DEFAULT_ALERTS_CONFIG["ai_summary"])
            merged_summary.update(out["ai_summary"])
            out["ai_summary"] = merged_summary
        return out

    def enabled_module_names(self) -> List[str]:
        names: List[str] = []
        for name, module in self.modules.items():
            try:
                if module.enabled(self.module_cfg(name), self.env):
                    names.append(name)
            except Exception:
                continue
        return names

    def interval_for(self, name: str) -> int:
        module = self.modules[name]
        override = self.state.get("interval_overrides", {}).get(name)
        return int(module.interval_seconds(self.module_cfg(name), override))

    def _is_paused(self, now: float) -> bool:
        control = self.state.get("control", {})
        if not control.get("paused"):
            return False
        until = control.get("paused_until")
        if isinstance(until, (int, float)) and now >= float(until):
            control["paused"] = False
            control["paused_until"] = None
            self.log("[INFO] pause expired — resuming")
            return False
        return True

    # ---------------------------------------------------------------- 알림 발송

    def _emit_out(self, text: str) -> bool:
        """명령 응답/요약을 텔레그램(또는 dry-run 로그)으로 내보낸다."""
        self.emitted.append(text)
        if self.dry_run or not self.bot.configured:
            self.log(text)
            return False
        return self.bot.send_message(text)

    def deliver_alerts(self, module_name: str, alerts: List[Alert]) -> List[Alert]:
        """알림을 내보낸다. worker-level dedupe 캐시(TTL + 상한)로 같은 key 재발송을 억제.

        반환값은 모듈이 ``on_alerts_sent`` 로 처리해야 할 알림 목록(실제 발송 + dedupe 로
        이미 발송된 것으로 확인된 알림). 텔레그램 재발송은 하지 않는다.
        """
        handled: List[Alert] = []
        self.dedupe_skipped = 0
        self.newly_handled = []
        if not alerts:
            return handled
        a_cfg = self.alerts_config()
        now = self.now()
        dedupe_on = bool(a_cfg.get("dedupe_enabled", True))
        ttl = float(a_cfg.get("dedupe_ttl_seconds", 86400) or 0)
        try:
            max_keys = max(0, int(a_cfg.get("dedupe_max_keys", 2000)))
        except (TypeError, ValueError):
            max_keys = 2000
        keys = self._dedupe_keys() if dedupe_on else {}
        if dedupe_on:
            prune_cache(keys, now, ttl_seconds=ttl)
        sender_ok = self.bot.configured and not self.dry_run
        for alert in alerts:
            if dedupe_on and alert.key and alert.key in keys:
                self.dedupe_skipped += 1
                self.log(f"[DEDUPE] {module_name}:{alert.key}")
                handled.append(alert)
                continue
            self.emitted.append(alert.text)
            if self.dry_run:
                self.log(f"[DRY-RUN] {module_name}: {alert.text}")
                continue
            if sender_ok:
                if self.bot.send_message(alert.text):
                    handled.append(alert)
                    self.newly_handled.append(alert)
                    if dedupe_on and alert.key:
                        keys[alert.key] = now
                else:
                    self.log(f"[WARN] alert not sent: {module_name}:{alert.key}")
            else:
                self.log(f"[ALERT] {module_name}: {alert.text}")
                handled.append(alert)  # 텔레그램 미설정 시 로그만 남기고 재알림 루프 방지
                self.newly_handled.append(alert)
                if dedupe_on and alert.key:
                    keys[alert.key] = now
        if dedupe_on:
            # 메모리/디스크 비대화 방지 — TTL 만료 + max_keys 상한(오래된 것부터 제거)
            prune_cache(keys, now, ttl_seconds=ttl, max_entries=max_keys)
        return handled

    def _dedupe_keys(self) -> Dict[str, Any]:
        dedupe = self.state.get("dedupe")
        if not isinstance(dedupe, dict):
            dedupe = {"keys": {}}
            self.state["dedupe"] = dedupe
        keys = dedupe.get("keys")
        if not isinstance(keys, dict):
            keys = {}
            dedupe["keys"] = keys
        return keys

    def _unchanged_map(self) -> Dict[str, Any]:
        unchanged = self.state.get("unchanged")
        if not isinstance(unchanged, dict):
            unchanged = {}
            self.state["unchanged"] = unchanged
        return unchanged

    # ---------------------------------------------------------------- 선택 AI 요약

    def ai_summary_enabled(self) -> bool:
        """opt-in: `alerts.ai_summary.enabled=true` 이고 LLM_API_KEY 까지 있을 때만."""
        a_cfg = self.alerts_config()
        summary_cfg = a_cfg.get("ai_summary") if isinstance(a_cfg.get("ai_summary"), dict) else {}
        if summary_cfg.get("enabled") is not True:
            return False
        return self.llm_enabled()

    def maybe_summarize_alerts(self, module_name: str, delivered: List[Alert]) -> Optional[str]:
        """변경 알림이 실제로 나갔을 때만 LLM 1줄 요약 — 변경 없음/알림 0건이면 호출 0회."""
        if not delivered or not self.ai_summary_enabled():
            return None
        a_cfg = self.alerts_config()
        summary_cfg = a_cfg.get("ai_summary") if isinstance(a_cfg.get("ai_summary"), dict) else {}
        try:
            max_chars = int(summary_cfg.get("max_chars", 500) or 500)
        except (TypeError, ValueError):
            max_chars = 500
        joined = "\n".join(alert.text for alert in delivered)
        compact_text = mask_secrets(truncate_utf16(joined, max(120, max_chars * 2)),
                                    redactor=self.redactor)
        prompt = ("다음 감시 알림을 한국어 한 줄로 요약해줘. 비밀값은 *** 로 표시:\n"
                  + compact_text)
        try:
            completer = getattr(self.llm_client, "complete_with_task", None)
            if callable(completer):
                answer = completer("ask", prompt, system=LLM_SYSTEM_PROMPT)
            else:
                answer = self.llm_client.complete(prompt, system=LLM_SYSTEM_PROMPT)
        except llm_client.LLMError as exc:
            self.log(f"[WARN] ai summary failed: {module_name}: {exc}")
            return None
        text = mask_secrets(str(answer or "").strip(), redactor=self.redactor)
        if not text:
            return None
        text = truncate_utf16(text, 300)
        self._emit_out(f"🤖 요약: {text}")
        return text

    # ---------------------------------------------------------------- 모듈 실행

    def run_module(self, name: str) -> Dict[str, Any]:
        if name not in self.modules:
            raise ConfigError(f"unknown module: {name}")
        module = self.modules[name]
        cfg = self.module_cfg(name)
        prev_state = self.state.get("modules", {}).get(name, {})
        try:
            alerts, new_state = module.check(cfg, prev_state)
        except ModuleError as exc:
            self.log(f"[ERROR] module {name}: {exc}")
            self._record_error(name)
            # 실패해도 last_run 갱신·저장 — 다음 루프마다 재시도하지 않고 interval 쿨다운 적용.
            self.state.setdefault("last_run", {})[name] = self.now()
            self.save()
            return {"module": name, "ok": False, "error": str(exc), "alerts": 0, "delivered": 0}
        except Exception as exc:
            self.log(f"[ERROR] module {name}: {type(exc).__name__}")
            self._record_error(name)
            self.state.setdefault("last_run", {})[name] = self.now()
            self.save()
            return {"module": name, "ok": False, "error": type(exc).__name__,
                    "alerts": 0, "delivered": 0}

        a_cfg = self.alerts_config()
        now = self.now()
        state_hash = stable_state_hash(new_state)
        unchanged_map = self._unchanged_map()
        prev_unch = unchanged_map.get(name) if isinstance(unchanged_map.get(name), dict) else {}
        same_state = prev_unch.get("state_hash") == state_hash
        batch_hash = alerts_hash(alerts) if alerts else None
        suppressed_unchanged = 0
        if alerts and bool(a_cfg.get("unchanged_suppression", True)):
            # 직전 상태와 해시가 같고 **이미 보낸** 같은 알림이면 재발송하지 않는다(변경 없음 = 0건).
            if (same_state and prev_unch.get("alerts_hash") == batch_hash
                    and prev_unch.get("alerts_delivered") is True):
                suppressed_unchanged = len(alerts)
                self.log(f"[UNCHANGED] {name}: suppressed {len(alerts)} duplicate alert(s)")
                alerts = []

        self.state["modules"][name] = new_state
        delivered = self.deliver_alerts(name, alerts)
        dedupe_skipped = self.dedupe_skipped
        newly = list(self.newly_handled)
        if delivered and not self.dry_run:
            module.on_alerts_sent(self.state["modules"][name], delivered)
        summary_text = None
        # 변경 알림이 실제로 새로 나갔을 때만(opt-in) AI 요약 호출 — 변경 없음/dedupe 만이면 0회
        if newly and not self.dry_run:
            summary_text = self.maybe_summarize_alerts(name, newly)

        if alerts:
            alerts_hash_value = batch_hash
            alerts_delivered = bool(delivered) and len(delivered) > 0
        elif suppressed_unchanged:
            alerts_hash_value = batch_hash
            alerts_delivered = True
        elif same_state:
            alerts_hash_value = prev_unch.get("alerts_hash")
            alerts_delivered = bool(prev_unch.get("alerts_delivered"))
        else:
            alerts_hash_value = None
            alerts_delivered = False
        streak = int(prev_unch.get("unchanged_streak") or 0) + 1 if (same_state and not alerts) else 0
        unchanged_map[name] = {
            "state_hash": state_hash,
            "alerts_hash": alerts_hash_value,
            "alerts_delivered": alerts_delivered,
            "unchanged_streak": streak,
            "updated_at": now,
        }
        if len(unchanged_map) > UNCHANGED_MAX_MODULES:
            prune_cache(unchanged_map, now, max_entries=UNCHANGED_MAX_MODULES)
        self.state.setdefault("last_run", {})[name] = now
        self.save()
        return {"module": name, "ok": True, "alerts": len(alerts), "delivered": len(delivered),
                "dedupe_skipped": dedupe_skipped,
                "unchanged_suppressed": suppressed_unchanged,
                "unchanged": bool(same_state and not alerts),
                "ai_summary": bool(summary_text)}

    def due_modules(self, now: float) -> List[str]:
        due: List[str] = []
        last_run = self.state.get("last_run", {})
        for name in self.enabled_module_names():
            last = last_run.get(name)
            interval = self.interval_for(name)
            if not isinstance(last, (int, float)) or now - float(last) >= interval:
                due.append(name)
        return due

    # ---------------------------------------------------------------- 명령 처리

    def _check_url_core(self, url: str) -> Tuple[bool, str]:
        security_cfg = self.config.get("security") if isinstance(self.config.get("security"), dict) else {}
        allow_hosts = security_cfg.get("allow_hosts")
        if not isinstance(allow_hosts, list) or not allow_hosts:
            allow_hosts = []
        else:
            allow_hosts = list(allow_hosts)
        health_mod = self.modules.get("site_health")
        if health_mod is not None:
            health_cfg = health_mod.module_config(self.module_cfg("site_health"))
            for host in health_cfg.get("allow_hosts") or []:
                if host not in allow_hosts:
                    allow_hosts.append(host)
        result = check_single_url(
            url, allow_hosts=allow_hosts, transport=self.transport, timeout=10,
            max_redirects=3, resolver=self.resolver,
        )
        if result.get("error_type") == "ssrf":
            return False, f"⛔ 요청 차단(SSRF): {result.get('error')}"
        if result.get("status") is None:
            return False, f"❌ 확인 실패: {result.get('error')}"
        icon = "✅" if result.get("ok") else "⚠️"
        return True, (f"{icon} HTTP {result['status']} · {result['latency_ms']} ms\n"
                      f"{result.get('final_url') or url}")

    def _cmd_digest(self, args: Dict[str, Any]) -> Tuple[bool, str]:
        target = args.get("module", "ddalkak_watcher")
        names = list(self.modules.keys()) if target == "all" else [target]
        sent_any = False
        for name in names:
            module = self.modules.get(name)
            if module is None:
                continue
            try:
                messages = module.digest(self.module_cfg(name))
            except Exception as exc:
                self.log(f"[ERROR] digest {name}: {type(exc).__name__}: {exc}")
                return False, f"digest 실패({name}): {type(exc).__name__}"
            for message in messages:
                self._emit_out(message)
                sent_any = True
        if not sent_any:
            self._emit_out(self.status_text())
        return True, f"digest 완료 ({target})"

    def _cmd_check_url(self, args: Dict[str, Any]) -> Tuple[bool, str]:
        ok, text = self._check_url_core(args["url"])
        return ok, text

    def _cmd_pause(self, args: Dict[str, Any]) -> Tuple[bool, str]:
        now = self.now()
        minutes = args.get("minutes")
        control = self.state.setdefault("control", {})
        control["paused"] = True
        control["paused_until"] = now + minutes * 60 if isinstance(minutes, int) else None
        self.save()
        message = f"모듈 실행 일시정지 ({minutes}분)" if isinstance(minutes, int) else "모듈 실행 일시정지 (resume 전까지)"
        return True, message

    def _cmd_resume(self, args: Dict[str, Any]) -> Tuple[bool, str]:
        control = self.state.setdefault("control", {})
        control["paused"] = False
        control["paused_until"] = None
        self.save()
        return True, "일시정지 해제 — 다시 실행"

    def _cmd_set_interval(self, args: Dict[str, Any]) -> Tuple[bool, str]:
        module = args["module"]
        seconds = args["seconds"]
        self.state.setdefault("interval_overrides", {})[module] = seconds
        self.save()
        return True, f"{module} 주기 → {seconds}초"

    def _cmd_self_update(self, args: Dict[str, Any]) -> Tuple[bool, str]:
        result = auto_update.run_update_check(
            self.config, base_dir=self.base_dir, transport=self.transport,
            dry_run=bool(args.get("dry_run", False)), force=bool(args.get("force", False)),
            resolver=self.resolver, now_fn=self.now_fn, log=self.log,
        )
        self.state.setdefault("auto_update", {})["last_status"] = result.status
        if result.applied:
            self.restart_required = True
        self.save()
        ok = result.status in ("updated", "up_to_date", "dry_run_ok", "disabled",
                               "not_configured", "cooldown", "downgrade_blocked")
        return ok, f"self_update: {result.status} — {result.message}"

    def _cmd_run_module(self, args: Dict[str, Any]) -> Tuple[bool, str]:
        summary = self.run_module(args["module"])
        if summary.get("ok"):
            return True, (f"{summary['module']} 실행 완료 — alerts={summary['alerts']} "
                          f"delivered={summary['delivered']}")
        return False, f"{summary.get('module')} 실패: {summary.get('error')}"

    def _cmd_ask_llm(self, args: Dict[str, Any]) -> Tuple[bool, str]:
        return self.ask_llm(args["prompt"])

    def _cmd_handoff(self, args: Dict[str, Any]) -> Tuple[bool, str]:
        return self.post_handoff(args["text"], idempotency_key=args.get("key"))

    def _build_command_handlers(self) -> Dict[str, Callable[[Dict[str, Any]], Tuple[bool, str]]]:
        return {
            "digest": self._cmd_digest,
            "check_url": self._cmd_check_url,
            "pause": self._cmd_pause,
            "resume": self._cmd_resume,
            "set_interval": self._cmd_set_interval,
            "self_update": self._cmd_self_update,
            "run_module": self._cmd_run_module,
            "ask_llm": self._cmd_ask_llm,
            "handoff": self._cmd_handoff,
        }

    def process_commands(self) -> List[command_runner.CommandResult]:
        if not self.commands_enabled:
            return []
        path = self.commands_path
        if not path.exists():
            return []
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (ValueError, OSError) as exc:
            self.log(f"[WARN] commands file unreadable: {type(exc).__name__}")
            return []
        results, updated = self.command_runner.run_payload(payload, self.state)
        self.state["processed_commands"] = updated.get("processed_commands", {})
        for result in results:
            if result.status == "duplicate":
                continue
            reply = f"[{result.status}] {result.command or 'invalid'}: {result.message}"
            self._emit_out(reply)
        self.save()
        return results

    # ---------------------------------------------------------------- 텔레그램 봇

    def _menu_states(self) -> Dict[str, Optional[bool]]:
        """버튼 메뉴 라벨용 모듈 ON/OFF 상태 (미설치 모듈은 None → ⚪)."""
        states: Dict[str, Optional[bool]] = {}
        for name in telegram_bot.MENU_TOGGLE_MODULES:
            module = self.modules.get(name)
            if module is None:
                states[name] = None
                continue
            try:
                states[name] = bool(module.enabled(self.module_cfg(name), self.env))
            except Exception:
                states[name] = False
        return states

    def _menu_payload(self) -> Tuple[str, Dict[str, Any]]:
        return telegram_bot.MENU_TEXT, telegram_bot.build_menu_keyboard(self._menu_states())

    def _read_flag_value(self, key: str) -> Optional[bool]:
        """유효 config 기준 boolean 플래그 값 — 관리형 저장소 토글·기본 false 플래그는 미설정도 false 로 본다."""
        value = flag_store.read_flag(self.config, key)
        if value is None and (key in flag_store.MANAGED_REPO_FLAGS
                              or key in flag_store.DEFAULT_FALSE_FLAGS):
            return False
        return value

    def _flag_values(self) -> Dict[str, Any]:
        """1탭 플래그 버튼 라벨용 안전 플래그 13종 + 일일 한도 현재값 (미설정은 None)."""
        values: Dict[str, Any] = {key: self._read_flag_value(key)
                                  for key in flag_store.FLAG_KEYS}
        values[flag_store.LIMIT_FLAG_KEY] = flag_store.read_limit(self.config)
        return values

    def _flag_payload(self) -> Tuple[str, Dict[str, Any]]:
        return self._flag_list_text(), telegram_bot.build_flag_keyboard(self._flag_values())

    def _bot_dispatchers(self) -> Dict[str, Callable[..., str]]:
        def status() -> str:
            return self.status_text()

        def digest() -> str:
            ok, message = self._cmd_digest({"module": "ddalkak_watcher"})
            return "✅ 딸깍 요약을 보냈어요." if ok else message

        def ddalkak() -> str:
            ok, message = self._cmd_digest({"module": "ddalkak_watcher"})
            return "✅ 딸깍 요약을 보냈어요." if ok else message

        def check(arg: str) -> str:
            url = (arg or "").strip()
            if not url:
                return "사용법: /check <https://주소>"
            _ok, text = self._check_url_core(url)
            return text

        def pause(arg: str = "") -> str:
            minutes: Optional[int] = None
            if arg and arg.strip():
                try:
                    minutes = int(arg.strip())
                except ValueError:
                    return "사용법: /pause [분(1~1440)]"
                if not (1 <= minutes <= 1440):
                    return "분은 1~1440 사이여야 해요."
            _ok, message = self._cmd_pause({"minutes": minutes})
            return message

        def resume() -> str:
            _ok, message = self._cmd_resume({})
            return message

        def ask(arg: str) -> str:
            question = (arg or "").strip()
            if not question:
                return "사용법: /ask <질문>"
            _ok, message = self.ask_llm(question)
            return message

        def handoff(arg: str) -> str:
            body = (arg or "").strip()
            if not body:
                return "사용법: /handoff <메시지>"
            _ok, message = self.post_handoff(body)
            return message

        def toggle(arg: str) -> str:
            parts = (arg or "").split()
            if len(parts) != 2 or parts[1].lower() not in ("on", "off", "toggle"):
                return "사용법: /toggle <module> on|off"
            name, action = parts[0], parts[1].lower()
            if name in telegram_bot.MENU_TOGGLE_MODULES and name not in self.modules:
                return f"⚪ {name}: 아직 설치/설정 안 됨 — 해당 모듈이 준비된 뒤 사용할 수 있어요."
            if action == "toggle":
                mod = self.modules.get(name)
                try:
                    is_on = bool(mod is not None and mod.enabled(self.module_cfg(name), self.env))
                except Exception:
                    is_on = False
                action = "off" if is_on else "on"
            _ok, message = self.toggle_module(name, action == "on")
            return message

        def task_status() -> str:
            return self.handle_task("status")

        def setkey_status() -> str:
            _ok, reply, _detail = self.apply_setkey("status")
            return reply

        def setkey_cmd(arg: str, message: Dict[str, Any]) -> str:
            return self.handle_setkey_message(arg, message)

        def setrelay_cmd(arg: str, message: Dict[str, Any]) -> str:
            return self.handle_setrelay_message(arg, message)

        def place(arg: str) -> str:
            # 온디맨드 카카오맵 장소 검색 — 키 미설정이면 /setkey kakao 안내 문자열을 돌려준다.
            module = self.modules.get("kakao_place")
            if module is None or not callable(getattr(module, "handle_command", None)):
                module = KakaoPlaceModule(self.env, transport=self.transport, now_fn=self.now_fn,
                                          log=self.log, resolver=self.resolver)
            else:
                # /setkey kakao 직후 재시작 없이 새 키를 쓰도록 모듈의 env 사본을 최신화한다.
                module.env = dict(self.env)
            return module.handle_command(arg, self.module_cfg("kakao_place"))

        def memo(arg: str) -> str:
            # 온디맨드 카카오톡 '나에게 보내기' — 빈 인자면 사용법 1줄, 401 이면 1회 자동 토큰 갱신.
            module = self.modules.get("kakao_memo")
            if module is None or not callable(getattr(module, "handle_command", None)):
                module = KakaoMemoModule(self.env, transport=self.transport, now_fn=self.now_fn,
                                         log=self.log, resolver=self.resolver,
                                         save_env=self._save_memo_env)
            else:
                # /setkey kakao_memo · 자동 갱신 직후 재시작 없이 새 토큰을 쓰도록 env 사본을 최신화한다.
                module.env = dict(self.env)
                module.save_env = self._save_memo_env
            return module.handle_command(arg, self.module_cfg("kakao_memo"))

        def junior() -> str:
            # 수동 실시간 발송 — /junior (인자 없음). 피드 즉시 수집 + seen 중복·광고성 제외 2~3건 요약.
            modules_state = self.state.get("modules") if isinstance(self.state.get("modules"), dict) else {}
            jr_state = modules_state.get("junior_news") if isinstance(modules_state.get("junior_news"), dict) else {}
            return format_live_issue(
                jr_state, self.now(), cfg=self.module_cfg("junior_news"), env=self.env,
                transport=self.transport, resolver=self.resolver, log=self.log)

        def task(arg: str) -> str:
            return self.handle_task(arg)

        return {"status": status, "digest": digest, "ddalkak": ddalkak,
                "check": check, "pause": pause, "resume": resume,
                "ask": ask, "handoff": handoff, "toggle": toggle,
                "setkey": setkey_cmd, "setrelay": setrelay_cmd, "place": place, "memo": memo, "junior": junior,
                "junior_answer": self.handle_junior_answer,
                "task": task, "flag": self.handle_flag, "update": self.handle_update,
                "task_status": task_status, "setkey_status": setkey_status}

    # ---------------------------------------------------------------- /flag 안전 플래그

    def _flag_chat_authorized(self, message: Any) -> bool:
        """관리자 TELEGRAM_CHAT_ID 인가 재검증 — /update 와 같은 가드."""
        if not isinstance(message, dict):
            return False
        chat = message.get("chat")
        if not isinstance(chat, dict) or chat.get("id") is None:
            return False
        return self.bot.is_authorized_chat(str(chat.get("id")).strip())

    def _flag_usage_text(self) -> str:
        return ("사용법: /flag (전체 보기) · /flag list · /flag <키> on|off · "
                f"/flag {flag_store.LIMIT_FLAG_KEY} 5|20\n"
                "허용 키: " + " · ".join(flag_store.FLAG_KEYS)
                + f" · {flag_store.LIMIT_FLAG_KEY} (5|20)")

    def _flag_list_text(self) -> str:
        lines = [f"🚩 안전 플래그 ({len(flag_store.FLAG_KEYS)}종 · allowlist + 일일한도)"]
        for key in flag_store.FLAG_KEYS:
            lines.append(f"- {key} = {flag_store.format_bool(self._read_flag_value(key))}")
        lines.append(f"- {flag_store.LIMIT_FLAG_KEY} = "
                     f"{flag_store.format_limit(flag_store.read_limit(self.config))}")
        lines.append("변경: /flag <키> on|off")
        lines.append(f"한도: /flag {flag_store.LIMIT_FLAG_KEY} 5|20")
        return "\n".join(lines)

    def _apply_flag_to_runtime(self, key: str, value: Any) -> bool:
        """config.json 저장값을 런타임 self.config · mini_coder 설정에도 즉시 반영한다."""
        if key not in flag_store.FLAG_ALLOWLIST and key not in flag_store.LIMIT_ALLOWLIST:
            return False
        try:
            base = copy.deepcopy(self._base_config)
            if key in flag_store.LIMIT_ALLOWLIST:
                limit = flag_store.parse_limit_word(value)
                if limit is None:
                    return False
                for path_tuple in flag_store.resolve_limit_update_paths(base, key):
                    flag_store.set_path_value(base, path_tuple, limit)
                self._base_config = base
                self._apply_effective_config()
                settings = getattr(self.mini_coder, "settings", None)
                if not isinstance(settings, dict):
                    return False
                settings["max_tasks_per_day"] = limit
                return True
            for path_tuple in flag_store.resolve_update_paths(base, key):
                flag_store.set_path_value(base, path_tuple, value)
            self._base_config = base
            # 저장된 /toggle 덮어쓰기가 config 값을 가리지 않게 제거 — 이제 config 가 기준.
            flag_module = {"giveaway_watch.enabled": "giveaway_watch",
                           flag_store.STATUS_METRICS_FLAG_KEY: "status_metrics",
                           flag_store.WIDGET_UPDATE_FLAG_KEY: "widget_update"}.get(key)
            if key in OPTIN_FLAG_MODULES:
                flag_module = OPTIN_FLAG_MODULES[key]
            if flag_module:
                toggles = self.state.get("module_toggles")
                if isinstance(toggles, dict) and flag_module in toggles:
                    toggles.pop(flag_module, None)
                    self.save()
            self._apply_effective_config()
            if key == flag_store.ISSUE_QUEUE_FLAG_KEY:
                return self._apply_issue_queue_runtime(value is True)
            if key == flag_store.STATUS_METRICS_FLAG_KEY:
                return self._apply_status_metrics_runtime(value is True)
            if key == flag_store.WIDGET_UPDATE_FLAG_KEY:
                return self._apply_widget_update_runtime(value is True)
            if key in OPTIN_FLAG_MODULES:
                return self._apply_optin_module_runtime(key, value is True)
            if key == "mini_coder.self_improve.enabled":
                settings = getattr(self.mini_coder, "settings", None)
                si = settings.get("self_improve") if isinstance(settings, dict) else None
                if not isinstance(si, dict):
                    return False
                si["enabled"] = bool(value)
            if key in flag_store.MANAGED_REPO_FLAGS:
                return self._apply_managed_repo_runtime(key, value is True)
            return True
        except Exception as exc:
            self.log(f"[WARN] /flag runtime apply failed: {type(exc).__name__}")
            return False

    def _apply_managed_repo_runtime(self, key: str, enabled: bool) -> bool:
        """`mini_coder.allow_<repo>` 토글 → 런타임 config · MiniCoder.settings 의 allowed_repos 반영.

        config.json 원문의 allowed_repos 는 건드리지 않는다(저장은 boolean 1개만).
        - ON: 고정 alias 가 없을 때만 해당 repo 보강(기존 alias·값 불변).
        - OFF: 이 토글이 넣을 수 있는 값일 때만 제거(사용자가 config.json 에 둔 값은 유지).
        """
        try:
            persisted = self.flag_store.load_config_document()
        except flag_store.FlagError:
            persisted = {}
        state = flag_store.apply_flag_repo(self.config, key, enabled, persisted=persisted)
        base_state = state
        if self.config is not self._base_config:
            base_state = flag_store.apply_flag_repo(
                self._base_config, key, enabled, persisted=persisted)
        settings = getattr(self.mini_coder, "settings", None)
        if isinstance(settings, dict):
            try:
                rebuilt = build_mini_coder_settings(self.config)
            except Exception as exc:
                self.log(f"[WARN] /flag repo settings failed: {type(exc).__name__}")
                return False
            settings["allowed_repos"] = dict(rebuilt.get("allowed_repos") or {})
        self.log(f"[INFO] /flag repo {key} enabled={enabled} state={state} base={base_state}")
        return True

    def _apply_issue_queue_runtime(self, enabled: bool) -> bool:
        """Issue 큐 ON/OFF 를 즉시 반영 — OFF 는 폴링 중단, ON 은 fail-closed 초기화."""
        if enabled is not True:
            self.issue_queue = None
            return True
        self.issue_queue = None
        self._init_issue_queue()
        return self.issue_queue is not None and self.issue_queue.enabled is True

    def _apply_status_metrics_runtime(self, enabled: bool) -> bool:
        """status_metrics.enabled 토글 즉시 반영 — ON 이면 마지막 실행 시각을 지워 15분 대기 없이 다음 사이클에 바로 첫 push.

        모듈의 interval 쿨다운은 `state.last_run` 으로만 판단하므로(`due_modules`), 여기서
        `last_run["status_metrics"]` 를 비우면 다음 `run_once` 에서 due 로 잡혀 첫 `POST /metrics` 가 나간다.
        OFF 는 예약을 건드리지 않고 config 만 끄면 `enabled_module_names()` 에서 빠진다.
        """
        if enabled is not True:
            return True
        module = self.modules.get("status_metrics")
        if module is None:
            return True
        self._reset_status_metrics_schedule()
        self.log("[INFO] /flag status_metrics.enabled=on — schedule reset for immediate first push")
        return True

    def _reset_status_metrics_schedule(self) -> bool:
        """`state.last_run['status_metrics']` 를 지워 다음 사이클에 곧바로 push 되게 한다(예약 초기화)."""
        last_run = self.state.get("last_run")
        if isinstance(last_run, dict) and "status_metrics" in last_run:
            last_run.pop("status_metrics", None)
            self.save()
            return True
        return False

    def _apply_widget_update_runtime(self, enabled: bool) -> bool:
        """widget_update.enabled 토글 즉시 반영 — ON 이면 마지막 실행 시각을 지워 다음 사이클에 바로 첫 폴링.

        모듈의 interval 쿨다운은 `state.last_run` 으로만 판단하므로(`due_modules`), 여기서
        `last_run["widget_update"]` 를 비우면 다음 `run_once` 에서 due 로 잡혀 첫
        `GET /widget/update-apply/next` 가 나간다. OFF 는 예약을 건드리지 않고 config 만 끄면
        `enabled_module_names()` 에서 빠진다.
        """
        if enabled is not True:
            return True
        module = self.modules.get("widget_update")
        if module is None:
            return True
        self._reset_widget_update_schedule()
        self.log("[INFO] /flag widget_update.enabled=on — schedule reset for immediate first poll")
        return True

    def _reset_widget_update_schedule(self) -> bool:
        """`state.last_run['widget_update']` 를 지워 다음 사이클에 곧바로 폴링되게 한다(예약 초기화)."""
        last_run = self.state.get("last_run")
        if isinstance(last_run, dict) and "widget_update" in last_run:
            last_run.pop("widget_update", None)
            self.save()
            return True
        return False

    def _apply_optin_module_runtime(self, key: str, enabled: bool) -> bool:
        """신규 모듈 4종 /flag 토글 즉시 반영 — ON 이면 last_run 을 비워 다음 사이클에 바로 실행.

        지연 로더(`OptionalModuleProxy`)는 `enabled_module_names()`·`due_modules()` 가 같은
        config 를 보므로 별도 재시작 없이 다음 사이클 `check()` 때 실제 모듈을 import 해
        보완된 기본 대상으로 실행한다. OFF 는 config 만 끄면 enabled 목록에서 빠지고
        프록시는 import 하지 않는다.
        """
        name = OPTIN_FLAG_MODULES.get(key)
        if name is None:
            return False
        if enabled is not True:
            return True
        module = self.modules.get(name)
        if module is None:
            return True
        last_run = self.state.get("last_run")
        if isinstance(last_run, dict) and name in last_run:
            last_run.pop(name, None)
            self.save()
        self.log(f"[INFO] /flag {key}=on — schedule reset for immediate first run")
        return True

    def _status_metrics_enabled(self) -> bool:
        """status_metrics 모듈이 지금 켜져 있는지 — /setkey relay 응답 문구용(실패는 꺼짐으로)."""
        modules = getattr(self, "modules", None)
        module = modules.get("status_metrics") if isinstance(modules, dict) else None
        if module is None:
            return False
        try:
            return bool(module.enabled(self.module_cfg("status_metrics"), self.env))
        except Exception:
            return False

    def _handle_limit_flag(self, key: str, word: str) -> str:
        """일일 한도 플래그 — 허용된 5|20 정수만 저장·런타임 반영한다."""
        value = flag_store.parse_limit_word(word)
        if value is None:
            return self._flag_usage_text()
        try:
            result = self.flag_store.set_limit(key, value)
        except flag_store.FlagError as exc:
            return f"❌ 플래그 저장 실패: {self.redactor.redact(str(exc))[:160]}"
        except OSError as exc:
            return f"❌ 플래그 저장 실패: {type(exc).__name__}"
        applied = self._apply_flag_to_runtime(key, value)
        state_text = flag_store.format_limit(value)
        if not result["changed"]:
            if applied and flag_store.read_limit(self.config, key) == value:
                return f"ℹ️ {key} 는 이미 {state_text} 예요 (변경 없음)"
            return f"ℹ️ {key} 는 이미 {state_text} 예요 · 재시작 후 반영 확인 필요"
        old_text = flag_store.format_limit(result["old"])
        suffix = "즉시 반영" if applied else "재시작 후 반영"
        self.log(f"[INFO] /flag {key} {old_text}->{state_text} applied={applied}")
        return f"✅ {key}: {old_text} → {state_text} (config.json 저장 · {suffix})"

    def handle_flag(self, arg: str, message: Optional[Dict[str, Any]] = None) -> str:
        """텔레그램 /flag [list | <key> on|off | mini_coder.max_tasks_per_day 5|20]."""
        if not self._flag_chat_authorized(message):
            self.log("[WARN] unauthorized /flag ignored")
            return ""
        text = str(arg or "").strip()
        if not text or text.lower() == "list":
            return self._flag_list_text()
        parts = text.split()
        if len(parts) != 2:
            return self._flag_usage_text()
        key, word = parts[0], parts[1]
        if key in flag_store.LIMIT_ALLOWLIST:
            return self._handle_limit_flag(key, word)
        if key not in flag_store.FLAG_ALLOWLIST:
            safe_key = self.redactor.redact(key)[:60]
            return f"⛔ 허용되지 않은 플래그: {safe_key} — 허용 {len(flag_store.FLAG_KEYS)}종만 조회·변경할 수 있어요."
        value = flag_store.parse_bool_word(word)
        if value is None:
            return self._flag_usage_text()
        try:
            result = self.flag_store.set_flag(key, value)
        except flag_store.FlagError as exc:
            return f"❌ 플래그 저장 실패: {self.redactor.redact(str(exc))[:160]}"
        except OSError as exc:
            return f"❌ 플래그 저장 실패: {type(exc).__name__}"
        applied = self._apply_flag_to_runtime(key, value)
        state_text = "on" if value else "off"
        if not result["changed"]:
            if applied and flag_store.read_flag(self.config, key) == value:
                return f"ℹ️ {key} 는 이미 {state_text} 예요 (변경 없음)"
            return f"ℹ️ {key} 는 이미 {state_text} 예요 · 재시작 후 반영 확인 필요"
        old_text = flag_store.format_bool(result["old"])
        suffix = "즉시 반영" if applied else "재시작 후 반영"
        self.log(f"[INFO] /flag {key} {old_text}->{state_text} applied={applied}")
        return f"✅ {key}: {old_text} → {state_text} (config.json 저장 · {suffix})"

    # ---------------------------------------------------------------- /junior_answer 정답표

    def _junior_news_state(self) -> Dict[str, Any]:
        modules_state = self.state.get("modules") if isinstance(self.state.get("modules"), dict) else {}
        jr_state = modules_state.get("junior_news") if isinstance(modules_state.get("junior_news"), dict) else {}
        return jr_state

    def handle_junior_answer(self, arg: str, message: Optional[Dict[str, Any]] = None) -> str:
        """텔레그램 /junior_answer [YYYY-MM-DD] — 관리자 TELEGRAM_CHAT_ID 전용 비공개 정답표.

        권한 밖 chat_id · message 없음은 빈 응답(조용히 무시). 날짜를 생략하면 오늘(KST)
        정답표, 없으면 가장 최근 보관분을 안내 문구와 함께 돌려준다.
        """
        if not self._flag_chat_authorized(message):
            self.log("[WARN] unauthorized /junior_answer ignored")
            return ""
        text = str(arg or "").strip()
        jr_state = self._junior_news_state()
        stored = jr_state.get("answer_keys") if isinstance(jr_state.get("answer_keys"), dict) else {}
        dates = sorted(d for d in stored.keys()
                       if isinstance(d, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", d))
        today = datetime.fromtimestamp(self.now(), KST).strftime("%Y-%m-%d")
        prefix = ""
        if text:
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
                return "사용법: /junior_answer [YYYY-MM-DD] — 예: /junior_answer 2026-12-27"
            try:
                datetime.strptime(text, "%Y-%m-%d")
            except ValueError:
                return "날짜가 올바르지 않아요. 예: /junior_answer 2026-12-27"
            target = text
        elif today in stored:
            target = today
        elif dates:
            target = dates[-1]
            prefix = f"오늘({today}) 정답표는 없어서 가장 최근({target}) 정답표를 보내드려요.\n"
        else:
            return "저장된 정답표가 없어요. junior_news 가 발행되면 비공개 상태에 자동 보관돼요."
        if target not in stored:
            recent = ", ".join(dates[-5:]) if dates else "없음"
            return (f"🔒 {target} 정답표는 저장돼 있지 않아요.\n"
                    f"보관된 날짜(최근): {recent}")
        try:
            key = get_stored_answer_key(jr_state, target)
            reply = format_answer_key_telegram(target, key, env=self.env, redactor=self.redactor)
        except (AnswerKeyError, JuniorNewsError):
            return f"🔒 {target} 정답표를 불러오지 못했어요."
        return prefix + reply

    # ---------------------------------------------------------------- /update 자체 업데이트

    def handle_update(self, arg: str, message: Optional[Dict[str, Any]] = None) -> str:
        """텔레그램 /update [check|apply] — 권한 밖 chat_id 는 빈 응답(조용히 무시)."""
        result = self.self_update.handle_command(arg or "", message)
        if result.status == "unauthorized":
            return ""
        su_state = self.state.setdefault("self_update", {})
        su_state["last_status"] = result.status
        su_state["last_action_at"] = self.now()
        if result.restart_required:
            su_state["restart_requested"] = True
            su_state["restart_pending"] = {"head": result.new_head, "at": self.now()}
            self.restart_requested = True
        self.save()
        self.log(f"[INFO] /update {result.status}")
        return result.message

    def _apply_widget_update(self) -> Dict[str, Any]:
        """위젯 1탭 원격 업데이트 — 위젯 폴링이 대기 요청을 받았을 때만 호출된다.

        텔레그램 /update apply 와 같은 self_update.apply 안전 경로(ff-only pull → unittest 통과
        후에만 재시작, 실패 시 롤백)를 그대로 쓴다. self_update.enabled=false 면 아무 것도 하지
        않는다. 반환·로그에는 상태 이름만 남기고 메시지·토큰·URL·명령 출력은 넣지 않는다.
        """
        try:
            cfg = self.self_update.load_config()
        except Exception as exc:
            self.log(f"[WARN] widget_update: self_update config error ({type(exc).__name__})")
            return {"status": "config_error", "restart_required": False}
        if not cfg["enabled"]:
            self.log("[INFO] widget_update: self_update.enabled=false — apply skipped")
            return {"status": "disabled", "restart_required": False}
        try:
            result = self.self_update.apply(cfg)
        except Exception as exc:
            self.log(f"[WARN] widget_update: apply failed ({type(exc).__name__})")
            return {"status": "error", "restart_required": False}
        su_state = self.state.setdefault("self_update", {})
        su_state["last_status"] = result.status
        su_state["last_action_at"] = self.now()
        su_state["last_source"] = "widget"
        if result.restart_required:
            su_state["restart_requested"] = True
            su_state["restart_pending"] = {"head": result.new_head, "at": self.now()}
            self.restart_requested = True
        self.save()
        self.log(f"[INFO] widget_update: apply {result.status}")
        return {"status": result.status, "restart_required": bool(result.restart_required)}

    def restart_argv(self) -> List[str]:
        """os.execv 로 자기 자신을 다시 실행할 argv — sys.executable + sys.argv 그대로."""
        executable = sys.executable or "python3"
        return [executable, *sys.argv]

    def _clear_restart_request(self) -> None:
        self.restart_requested = False
        su_state = self.state.get("self_update")
        if isinstance(su_state, dict) and su_state.get("restart_requested"):
            su_state["restart_requested"] = False
            self.save()

    def restart_self(self) -> int:
        """같은 실행 인자·환경으로 워커 프로세스를 제자리 재실행(os.execv).

        실패하면 안내 로그·텔레그램을 남기고 exit 75 (supervisor 재시작용).
        .env · config.json 은 읽기만 하고 절대 쓰지 않는다.
        """
        self._clear_restart_request()
        argv = self.restart_argv()
        script = Path(argv[1]).name if len(argv) > 1 else ""
        self.log(f"[INFO] self-update: restarting worker (execv {Path(argv[0]).name} {script})")
        lock = getattr(self, "instance_lock", None)
        if lock is not None:
            # os.execv 는 프로세스 이미지를 바꾸며 CLOEXEC FD 를 커널이 닫는다 —
            # 명시적으로 먼저 해제해 두고, 새 프로세스가 main() 에서 같은 worker.lock 을
            # 바로 재획득한다(자기 자신과 데드락 없음).
            lock.release()
        try:
            self.execv_fn(argv[0], argv)
        except OSError as exc:
            self.log(f"[ERROR] self-update restart failed: {type(exc).__name__}")
            self._emit_out("⚠️ 업데이트는 적용됐어요 · 자동 재시작 실패 — Termux에서 python3 worker.py 를 한 번만 다시 실행해 주세요.")
            self.restart_required = True
            self._reacquire_instance_lock(lock)
            return EXIT_RESTART_REQUIRED
        # execv 성공 시에는 돌아오지 않는다(테스트용 fake 만 여기 도달) — 상태 일관성을 위해 재획득.
        self._reacquire_instance_lock(lock)
        return EXIT_OK

    def _reacquire_instance_lock(self, lock: Any) -> None:
        if lock is None:
            return
        if not lock.acquire():
            self.log(f"[WARN] instance_lock reacquire failed (pid={lock.owner_pid})")

    def _finish_restart_marker(self) -> None:
        """재시작 직후 첫 루프에서 성공 로그를 남기고 restart_pending 을 지운다."""
        pending = self._restart_pending
        if not pending:
            return
        self._restart_pending = None
        head = str(pending.get("head") or "")[:7] if isinstance(pending, dict) else ""
        self.log(f"[INFO] self-update restart ok (head={head or '?'})")
        su_state = self.state.setdefault("self_update", {})
        su_state["restart_pending"] = None
        su_state["last_restart_at"] = self.now()
        self.save()
        self._emit_out(f"✅ s21-worker 재시작 완료 — v{VERSION} · head {head or '?'}")

    def telegram_enabled(self) -> bool:
        cfg = self.config.get("telegram_commands")
        if isinstance(cfg, dict) and cfg.get("enabled") is False:
            return False
        return self.bot.configured and not self.dry_run

    def telegram_poll_timeout(self) -> int:
        cfg = self.config.get("telegram_commands")
        raw = cfg.get("poll_timeout_seconds") if isinstance(cfg, dict) else None
        return telegram_bot.clamp_poll_timeout(
            raw, default=DEFAULT_TELEGRAM_POLL_TIMEOUT_SECONDS,
        )

    def poll_telegram(self, timeout: Optional[float] = None) -> int:
        if not self.telegram_enabled():
            return 0
        if timeout is None:
            timeout = self.telegram_poll_timeout()
        handled = self.bot.poll_once(self.state, self._bot_dispatchers(), timeout=timeout)
        if handled:
            self.save()
        return handled

    # ---------------------------------------------------------------- 자동 업데이트

    def maybe_run_auto_update(self, now: float) -> Optional[auto_update.UpdateResult]:
        try:
            upd = auto_update.load_auto_update_config(self.config)
        except auto_update.UpdateConfigError as exc:
            self.log(f"[WARN] auto_update config: {exc}")
            return None
        if not upd["enabled"] or not upd["manifest_url"]:
            return None
        last = self.state.get("auto_update", {}).get("last_check_at")
        if isinstance(last, (int, float)) and now - float(last) < float(upd["check_interval_seconds"]):
            return None
        result = auto_update.run_update_check(
            self.config, base_dir=self.base_dir, transport=self.transport,
            resolver=self.resolver, now_fn=self.now_fn, log=self.log,
        )
        self.state.setdefault("auto_update", {})["last_check_at"] = now
        self.state["auto_update"]["last_status"] = result.status
        if result.applied:
            self.restart_required = True
            self._emit_out(f"🔄 s21-worker 자동 업데이트 적용: {result.message}")
        self.save()
        return result

    # ---------------------------------------------------------------- 원격 스위치 (remote-config.json)

    def _persisted_module_toggles(self) -> Dict[str, bool]:
        toggles = self.state.get("module_toggles")
        if not isinstance(toggles, dict):
            return {}
        return {name: value for name, value in toggles.items()
                if name in self.modules and isinstance(value, bool)}

    def _restore_persisted_flag_overrides(self) -> None:
        """flag_store(config.json) 에 저장된 `issue_queue.enabled` · `status_metrics.enabled` · `widget_update.enabled` · 신규 모듈 4종 토글 · 관리형 저장소 허용 토글을 시작 시 되살린다.

        호출자가 넘긴 config 사본이 오래됐어도 재시작 후 /flag 로 고른 ON/OFF 를 유지한다.
        config.json 이 없거나 깨졌거나 값이 boolean 이 아니면 아무 것도 바꾸지 않는다.
        저장소 토글 OFF 복원 시에는 config.json 의 allowed_repos 를 건드리지 않는다(사용자 값 존중).
        """
        try:
            doc = self.flag_store.load_config_document()
        except flag_store.FlagError:
            return
        value = flag_store.read_flag(doc, flag_store.ISSUE_QUEUE_FLAG_KEY)
        metrics_value = flag_store.read_flag(doc, flag_store.STATUS_METRICS_FLAG_KEY)
        widget_value = flag_store.read_flag(doc, flag_store.WIDGET_UPDATE_FLAG_KEY)
        optin_values = {key: flag_store.read_flag(doc, key)
                        for key in flag_store.OPTIN_MODULE_FLAG_KEYS}
        repo_values = {key: flag_store.read_flag(doc, key) for key in flag_store.MANAGED_REPO_FLAGS}
        if (not isinstance(value, bool) and not isinstance(metrics_value, bool)
                and not isinstance(widget_value, bool)
                and not any(isinstance(v, bool) for v in optin_values.values())
                and not any(isinstance(v, bool) for v in repo_values.values())):
            return
        base = copy.deepcopy(self._base_config)
        if isinstance(value, bool):
            for path_tuple in flag_store.resolve_update_paths(base, flag_store.ISSUE_QUEUE_FLAG_KEY):
                flag_store.set_path_value(base, path_tuple, value)
        if isinstance(metrics_value, bool):
            for path_tuple in flag_store.resolve_update_paths(base, flag_store.STATUS_METRICS_FLAG_KEY):
                flag_store.set_path_value(base, path_tuple, metrics_value)
        if isinstance(widget_value, bool):
            for path_tuple in flag_store.resolve_update_paths(base, flag_store.WIDGET_UPDATE_FLAG_KEY):
                flag_store.set_path_value(base, path_tuple, widget_value)
        for key, optin_value in optin_values.items():
            if not isinstance(optin_value, bool):
                continue
            for path_tuple in flag_store.resolve_update_paths(base, key):
                flag_store.set_path_value(base, path_tuple, optin_value)
        for key, repo_value in repo_values.items():
            if not isinstance(repo_value, bool):
                continue
            for path_tuple in flag_store.resolve_update_paths(base, key):
                flag_store.set_path_value(base, path_tuple, repo_value)
            if repo_value is True:
                flag_store.apply_flag_repo(base, key, True, persisted=doc)
        self._base_config = base

    def _apply_effective_config(self) -> None:
        """로컬 config.json(_base_config) + /toggle 상태 + 검증된 원격 overrides → self.config."""
        overrides: Dict[str, Any] = {}
        toggles = self._persisted_module_toggles()
        if toggles:
            overrides = {"modules": {name: {"enabled": value} for name, value in toggles.items()}}
        if self._remote_overrides:
            overrides = remote_config.merge_overrides(overrides, self._remote_overrides)
        if not overrides:
            self.config = self._base_config
            return
        self.config = remote_config.apply_overrides(self._base_config, overrides)

    def _restore_remote_overrides(self) -> None:
        """재시작 뒤에도 마지막으로 검증된 원격 적용값·/toggle 상태를 이어받는다."""
        self._remote_overrides = {}
        try:
            settings = remote_config.load_remote_config_settings(self._base_config)
        except remote_config.RemoteConfigConfigError as exc:
            self.log(f"[WARN] remote_config config: {exc}")
            self._apply_effective_config()
            return
        cached = self.state.get("remote_config", {}).get("overrides") \
            if isinstance(self.state.get("remote_config"), dict) else None
        if settings["enabled"] and isinstance(cached, dict) and cached:
            try:
                self._remote_overrides = remote_config.validate_remote_payload(
                    cached, allowed_modules=tuple(self.modules.keys()))
            except remote_config.RemoteConfigValidationError as exc:
                self._remote_overrides = {}
                self.log(f"[WARN] remote_config cache ignored: {exc}")
        self._apply_effective_config()

    def maybe_refresh_remote_config(self, now: float) -> Optional[Dict[str, Any]]:
        """remote_config.enabled=true 일 때만 공개 remote-config.json 을 확인해 허용 키만 반영한다."""
        try:
            settings = remote_config.load_remote_config_settings(self._base_config)
        except remote_config.RemoteConfigConfigError as exc:
            self.log(f"[WARN] remote_config config: {exc}")
            return None
        if not settings["enabled"] or not settings["url"]:
            return None
        rc_state = self.state.get("remote_config")
        if not isinstance(rc_state, dict):
            rc_state = {"last_check_at": None, "last_status": None, "last_error": None,
                        "overrides": {}}
            self.state["remote_config"] = rc_state
        last = rc_state.get("last_check_at")
        if isinstance(last, (int, float)) and now - float(last) < float(settings["check_interval_seconds"]):
            return None
        rc_state["last_check_at"] = now
        allowed_modules = tuple(self.modules.keys())
        try:
            raw_bytes = remote_config.fetch_remote_document(
                settings["url"], self.transport, settings["allow_hosts"],
                timeout=float(settings["request_timeout_seconds"]),
                max_redirects=int(settings["max_redirects"]),
                max_bytes=int(settings["max_bytes"]), resolver=self.resolver,
            )
            raw = remote_config.parse_remote_config_bytes(raw_bytes)
            if remote_config.signature_configured(settings):
                public_key = settings.get("public_key") or remote_config.EMBEDDED_PUBLIC_KEY
                sig_url = settings.get("signature_url") or (settings["url"] + remote_config.DEFAULT_SIGNATURE_SUFFIX)
                sig_text = remote_config.fetch_remote_signature(
                    sig_url, self.transport, settings["allow_hosts"],
                    timeout=float(settings["request_timeout_seconds"]),
                    max_redirects=int(settings["max_redirects"]), resolver=self.resolver,
                )
                if not remote_config.verify_remote_signature(raw_bytes, sig_text, public_key):
                    raise remote_config.RemoteConfigSignatureError(
                        "remote-config signature verification failed")
            overrides = remote_config.validate_remote_payload(
                raw, allowed_modules=allowed_modules)
        except remote_config.RemoteConfigError as exc:
            message = self.redactor.redact(str(exc))
            rc_state["last_status"] = "error"
            rc_state["last_error"] = message
            self.log(f"[WARN] remote_config: {message}")
            self._record_error("remote_config")
            self.save()
            return {"status": "error", "message": message}
        self._remote_overrides = overrides
        self._apply_effective_config()
        rc_state["last_status"] = "applied"
        rc_state["last_error"] = None
        rc_state["overrides"] = overrides
        self.log(f"[INFO] remote_config applied: {len(overrides.get('modules', {}))} module(s)")
        self.save()
        return {"status": "applied", "overrides": overrides}

    def toggle_module(self, name: str, enabled: bool) -> Tuple[bool, str]:
        """텔레그램 /toggle 용 — 허용된 모듈의 enabled 만 상태에 기록해 즉시 반영한다."""
        if name not in self.modules:
            available = ", ".join(self.modules.keys())
            return False, f"알 수 없는 모듈: {name} (사용 가능: {available})"
        toggles = self.state.get("module_toggles")
        if not isinstance(toggles, dict):
            toggles = {}
            self.state["module_toggles"] = toggles
        toggles[name] = bool(enabled)
        self._apply_effective_config()
        self.save()
        return True, f"{name}: {'켜짐' if enabled else '꺼짐'}"

    # ---------------------------------------------------------------- 1회 실행

    def run_once(self, *, poll_telegram: bool = True, now: Optional[float] = None) -> Dict[str, Any]:
        now_ts = self.now() if now is None else float(now)
        summary: Dict[str, Any] = {"modules": {}, "commands": [], "paused": False,
                                   "auto_update": None, "remote_config": None}
        self.state["control"] = self.state.get("control", {"paused": False, "paused_until": None})
        if not isinstance(self.state.get("started_at"), (int, float)):
            self.state["started_at"] = now_ts
        self.state["last_cycle_at"] = now_ts

        if self.commands_enabled:
            try:
                results = self.process_commands()
                summary["commands"] = [r.status for r in results]
            except Exception as exc:
                self.log(f"[ERROR] commands: {type(exc).__name__}: {exc}")
                self._record_error("commands")

        try:
            rc_result = self.maybe_refresh_remote_config(now_ts)
            if rc_result is not None:
                summary["remote_config"] = rc_result.get("status")
        except Exception as exc:
            self.log(f"[ERROR] remote_config: {type(exc).__name__}: {exc}")
            self._record_error("remote_config")

        paused = self._is_paused(now_ts)
        summary["paused"] = paused

        if not paused:
            if self.build_pipeline.enabled:
                try:
                    summary["task_resume"] = self.resume_pending_tasks()
                except Exception as exc:
                    self.log(f"[ERROR] task_state: {type(exc).__name__}: {exc}")
                    self._record_error("task_state")
            if self._issue_queue_due(now_ts):
                try:
                    summary["issue_queue"] = self.process_issue_queue(now_ts)
                except Exception as exc:
                    reason = self.redactor.redact(str(exc))[:200]
                    self.log(f"[ERROR] issue_queue: {type(exc).__name__}: {reason}")
                    self._record_error("issue_queue")
            for name in self.due_modules(now_ts):
                try:
                    result = self.run_module(name)
                except Exception as exc:
                    # 모듈 하나의 예기치 못한 오류(알림 발송·후처리 포함)가 다른 모듈·메인 루프를 멈추지 않는다.
                    reason = self.redactor.redact(str(exc))[:200]
                    self.log(f"[ERROR] module {name}: {type(exc).__name__}: {reason}")
                    self._record_error(name)
                    self.state.setdefault("last_run", {})[name] = now_ts
                    self.save()
                    result = {"module": name, "ok": False, "error": type(exc).__name__,
                              "alerts": 0, "delivered": 0}
                summary["modules"][name] = result

        try:
            upd_result = self.maybe_run_auto_update(now_ts)
            if upd_result is not None:
                summary["auto_update"] = upd_result.status
        except Exception as exc:
            self.log(f"[ERROR] auto_update: {type(exc).__name__}: {exc}")

        if poll_telegram and self.telegram_enabled():
            try:
                summary["telegram"] = self.poll_telegram()
            except Exception as exc:
                self.log(f"[ERROR] telegram poll: {type(exc).__name__}")

        self.save()
        return summary

    def run_forever(self, *, max_iterations: Optional[int] = None,
                    stop_flag: Optional[Callable[[], bool]] = None) -> int:
        cfg_slice = float(self.config.get("poll_slice_seconds", DEFAULT_POLL_SLICE_SECONDS))
        iterations = 0
        self._finish_restart_marker()
        while True:
            if stop_flag is not None and stop_flag():
                return EXIT_OK
            if self.restart_requested:
                return self.restart_self()
            try:
                self.run_once(poll_telegram=True)
            except Exception as exc:
                self.log(f"[ERROR] loop: {type(exc).__name__}: {exc}")
            if self.restart_required:
                self.log("[INFO] restart required after self-update (exit 75)")
                return EXIT_RESTART_REQUIRED
            if self.restart_requested:
                self.log("[INFO] /update restart requested — execv")
                return self.restart_self()
            iterations += 1
            if max_iterations is not None and iterations >= max_iterations:
                return EXIT_OK
            self.sleep_fn(cfg_slice)

    # ---------------------------------------------------------------- 상태 텍스트

    # ---------------------------------------------------------------- /status v2.1.1

    def _format_uptime(self, now: float, started: Any) -> str:
        if not isinstance(started, (int, float)) or isinstance(started, bool):
            return "-"
        seconds = max(0, int(now - float(started)))
        days, rem = divmod(seconds, 86400)
        hours, rem = divmod(rem, 3600)
        minutes, secs = divmod(rem, 60)
        if days:
            return f"{days}d {hours}h"
        if hours:
            return f"{hours}h {minutes}m"
        if minutes:
            return f"{minutes}m {secs}s"
        return f"{secs}s"

    def _format_clock(self, ts: Any) -> str:
        if not isinstance(ts, (int, float)) or isinstance(ts, bool):
            return "-"
        return datetime.fromtimestamp(float(ts), KST).strftime("%H:%M:%S")

    @staticmethod
    def _format_memory() -> str:
        try:
            for line in Path("/proc/self/status").read_text(encoding="utf-8").splitlines():
                if line.startswith("VmRSS:"):
                    kb = int(line.split()[1])
                    return f"{max(1, round(kb / 1024))} MB"
        except Exception:
            pass
        try:
            import resource
            usage = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
            return f"{max(1, round(float(usage) / 1024))} MB"
        except Exception:
            return "n/a"

    def _llm_status_label(self) -> str:
        if not self.llm_enabled():
            return "○ OFF"
        config_provider = ""
        try:
            config_provider = str(self.llm_client.config.provider or "")
        except Exception:
            config_provider = ""
        raw = self.env.get("LLM_PROVIDER") or config_provider or "openai"
        provider = setkey.normalize_provider(raw) or config_provider or "openai"
        name = {"gemini": "Gemini", "openai": "OpenAI",
                "openai-compatible": "OpenAI-compatible"}.get(provider, "LLM")
        return f"● {name}"

    def _web_qa_summary(self) -> Tuple[int, int]:
        modules_state = self.state.get("modules")
        mod_state = modules_state.get("web_qa") if isinstance(modules_state, dict) else None
        targets_state = mod_state.get("targets") if isinstance(mod_state, dict) else None
        cfg = self.module_cfg("web_qa")
        cfg_targets = cfg.get("targets") if isinstance(cfg.get("targets"), list) else []
        targets = len(targets_state) if isinstance(targets_state, dict) and targets_state else len(cfg_targets)
        issues = 0
        if isinstance(targets_state, dict):
            for item in targets_state.values():
                if isinstance(item, dict):
                    try:
                        issues += int(item.get("last_issue_count") or 0)
                    except (TypeError, ValueError):
                        pass
        return targets, issues

    def _errors_last_24h(self, now: float) -> int:
        log = self.state.get("error_log")
        if not isinstance(log, list):
            return 0
        cutoff = now - 86400
        return sum(1 for ts in log
                   if isinstance(ts, (int, float)) and not isinstance(ts, bool) and float(ts) >= cutoff)

    def _status_metrics_diag_line(self) -> str:
        """/status 에 붙이는 status_metrics 진단 1줄 — relay_url 출처·토큰 유무·마지막 전송 결과만(비밀값·URL 원문 없음)."""
        modules = getattr(self, "modules", None)
        module = modules.get("status_metrics") if isinstance(modules, dict) else None
        if module is None or not callable(getattr(module, "digest", None)):
            return ""
        try:
            messages = module.digest(self.module_cfg("status_metrics"))
        except Exception as exc:
            return f"📊 S21 지표 위젯 — 진단 오류({type(exc).__name__})"
        for message in messages or []:
            if isinstance(message, str) and message.strip():
                return message.strip()
        return ""

    def status_text(self) -> str:
        now = self.now()
        control = self.state.get("control", {})
        paused = bool(control.get("paused"))
        enabled = set(self.enabled_module_names())
        try:
            upd = auto_update.load_auto_update_config(self.config)
            upd_text = ("활성" if upd["enabled"] and upd["manifest_url"] else "비활성")
        except auto_update.UpdateConfigError:
            upd_text = "설정 오류"
        try:
            rc = remote_config.load_remote_config_settings(self._base_config)
            rc_on = bool(rc["enabled"] and rc["url"])
            rc_text = "활성" if rc_on else "비활성"
        except remote_config.RemoteConfigConfigError:
            rc_on = False
            rc_text = "설정 오류"
        web_qa_on = "web_qa" in enabled
        mini_on = bool(self.mini_coder.is_enabled())
        targets, issues = self._web_qa_summary()
        lines = [
            f"🤖 S21 Worker v{VERSION} (s21-worker v{VERSION})",
            "",
            f"Worker       {'○ PAUSED' if paused else '● RUNNING'}",
            f"Uptime       {self._format_uptime(now, self.state.get('started_at'))}",
            f"Last cycle   {self._format_clock(self.state.get('last_cycle_at'))}",
            f"Memory       {self._format_memory()}",
            "",
            "Modules",
            "────────────────",
            f"web_qa       {'● ON' if web_qa_on else '○ OFF'}",
            f"remote       {'● ON' if rc_on else '○ OFF'}",
            f"mini_coder   {'● ON' if mini_on else '○ OFF'}",
            f"LLM          {self._llm_status_label()}",
            "",
            "Last Web QA",
            "────────────────",
            f"Targets: {targets}",
            f"Issues: {issues}",
            "",
            "Errors",
            "────────────────",
            f"Last 24h: {self._errors_last_24h(now)}",
            "",
            f"상태: {'일시정지' if paused else '실행 중'}" +
            (f" (~{now_utc_iso(control.get('paused_until'))})"
             if paused and isinstance(control.get("paused_until"), (int, float)) else "")]
        lines.append("모듈:")
        for name in self.modules:
            flag = "활성" if name in enabled else "비활성"
            last = self.state.get("last_run", {}).get(name)
            if isinstance(last, (int, float)):
                ago = max(0, int(now - float(last)))
                last_text = f"마지막 {ago}초 전"
            else:
                last_text = "아직 실행 안 함"
            lines.append(f" - {name}: {flag} · {self.interval_for(name)}s · {last_text}")
        lines.append(f"자동 업데이트: {upd_text}")
        lines.append(f"자기 업데이트(/update): {'활성' if self.self_update.enabled() else '비활성'}")
        lines.append(f"원격 설정: {rc_text}")
        lines.append(f"AI 브리지(LLM): {'활성' if self.llm_enabled() else '비활성'}")
        lines.append(f"AI 핸드오프([S21일꾼]): {'활성' if self.handoff_enabled() else '비활성'}")
        lines.append(f"미니 코더: {'활성' if mini_on else '비활성'}")
        if self.build_pipeline.enabled:
            lines.append("APK 빌드 파이프라인: 활성")
        if self.issue_queue is not None and self.issue_queue.enabled:
            lines.append("Issue 큐(s21-task): 활성")
        sm_diag = self._status_metrics_diag_line()
        if sm_diag:
            lines.append(sm_diag)
        return "\n".join(lines)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="worker.py",
        description="s21-worker — 갤럭시 S21 Termux 통합 워커 (모듈 감시 · 제어판 명령 · 선택 AI 브리지)",
    )
    parser.add_argument("--config", default=None, help="config.json 경로 (기본: 이 폴더)")
    parser.add_argument("--state", default=None, help="state.json 경로 (기본: 이 폴더)")
    parser.add_argument("--env", default=None, help=".env 경로 (기본: 이 폴더)")
    parser.add_argument("--commands", default=None, help="commands.json 경로 (기본: config 기준)")
    parser.add_argument("--once", action="store_true", help="1회 실행 후 종료 (cron/supervisor 용)")
    parser.add_argument("--dry-run", action="store_true", help="텔레그램 발송·상태 기록 없이 미리보기")
    parser.add_argument("--status", action="store_true", help="현재 상태를 출력하고 종료")
    parser.add_argument("--version", action="store_true", help="버전 출력")
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    args = build_arg_parser().parse_args(argv)
    if args.version:
        print(f"s21-worker {VERSION}")
        return EXIT_OK
    base_dir = Path(__file__).resolve().parent
    config_path = Path(args.config) if args.config else base_dir / "config.json"
    env_path = Path(args.env) if args.env else base_dir / ".env"
    state_path = Path(args.state) if args.state else base_dir / "state.json"
    commands_path = Path(args.commands) if args.commands else None

    def log(msg: str) -> None:
        print(msg, flush=True)

    # 단일 실행 락 — `--status`(읽기 전용 조회)는 락 없이도 동작한다.
    # 이미 다른 인스턴스가 락을 잡고 있으면 안내 로그만 남기고 즉시 exit 0
    # (텔레그램 알림 X · getUpdates 409/중복 응답 영구 차단 · state.json 동시 쓰기 0).
    lock: Optional[InstanceLock] = None
    if not args.status:
        lock = InstanceLock(lock_path_for(base_dir))
        if not lock.acquire():
            log(busy_message(lock.owner_pid))
            return EXIT_OK
    try:
        try:
            env = parse_env_file(env_path)
            env.update({str(k): str(v) for k, v in __import__("os").environ.items() if v is not None})
            config = load_worker_config(config_path)
        except (StorageError, ConfigError) as exc:
            print(f"[ERROR] {exc}", flush=True)
            return EXIT_CONFIG

        try:
            worker = Worker(
                config, env, base_dir, state_path=state_path, commands_path=commands_path,
                env_path=env_path, config_path=config_path, log=log, dry_run=args.dry_run,
                instance_lock=lock,
            )
        except Exception as exc:
            # 자체 업데이트 재시작 직후 새 코드가 시작에 실패한 경우 — 안내 로그 남기고 종료.
            redactor = SecretRedactor(collect_env_secrets(env))
            print(f"[ERROR] startup failed: {type(exc).__name__}: {redactor.redact(str(exc))}", flush=True)
            print("[ERROR] worker 를 시작하지 못했어요 — worker.log 확인 후 Termux에서 python3 worker.py 로 다시 실행해 주세요.", flush=True)
            return EXIT_RUNTIME

        if args.status:
            print(worker.status_text())
            return EXIT_OK

        if args.once:
            try:
                worker.run_once(poll_telegram=False)
            except Exception as exc:
                safe_message = worker.redactor.redact(str(exc))
                print(f"[ERROR] {type(exc).__name__}: {safe_message}", flush=True)
                return EXIT_RUNTIME
            return EXIT_RESTART_REQUIRED if (worker.restart_required or worker.restart_requested) else EXIT_OK

        stop = {"flag": False}

        def _handle_signal(signum, _frame):  # noqa: ANN001
            stop["flag"] = True

        try:
            signal.signal(signal.SIGTERM, _handle_signal)
            signal.signal(signal.SIGINT, _handle_signal)
        except (ValueError, OSError):
            pass
        return worker.run_forever(stop_flag=lambda: stop["flag"])
    finally:
        if lock is not None:
            lock.release()


if __name__ == "__main__":
    sys.exit(main())

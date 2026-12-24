#!/usr/bin/env python3
"""modules/base.py — s21-worker 모듈 공통 인터페이스.

모든 모듈은 `check(config, state) -> (alerts, new_state)` 를 구현한다.
- config: config.json 의 `modules.<name>` 객체
- state: 이 모듈 전용 상태 dict (입력은 변경하지 않고 새 dict 를 돌려준다)
- alerts: Alert 목록 (워커가 텔레그램 발송/로그를 담당)
- new_state: 다음 실행에 저장할 상태

발송 성공 후 처리가 필요한 모듈은 `on_alerts_sent(state, alerts)` 를 구현한다.
(예: 딸깍은 텔레그램 발송이 성공한 뒤에만 seen_ids 를 기록한다.)
"""

from __future__ import annotations

import copy
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple


class ModuleError(Exception):
    """모듈 실행 오류. 비밀값을 메시지에 담지 않는다."""


class ModuleConfigError(ModuleError):
    """모듈 설정/환경변수 오류."""


@dataclass(frozen=True)
class ModuleMetadata:
    name: str
    title: str
    default_interval_seconds: int
    enabled_by_default: bool
    description: str = ""
    required_env: Tuple[str, ...] = ()


@dataclass
class Alert:
    key: str
    text: str
    module: str = ""
    meta: Dict[str, Any] = field(default_factory=dict)


class BaseModule:
    metadata: ModuleMetadata = ModuleMetadata(
        name="base", title="base", default_interval_seconds=300, enabled_by_default=False
    )

    def __init__(self, env: Optional[Dict[str, Any]] = None, *,
                 transport: Any = None, now_fn: Optional[Callable[[], float]] = None,
                 log: Optional[Callable[[str], None]] = None,
                 resolver: Optional[Callable[[str, int], List[str]]] = None) -> None:
        self.env: Dict[str, Any] = dict(env or {})
        self.transport = transport
        self.now_fn = now_fn or time.time
        self.log: Callable[[str], None] = log or (lambda msg: None)
        self.resolver = resolver

    @property
    def name(self) -> str:
        return self.metadata.name

    def now(self) -> float:
        return float(self.now_fn())

    def module_config(self, config: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        return dict(config) if isinstance(config, dict) else {}

    def _required_env_ok(self, env: Optional[Dict[str, Any]] = None) -> bool:
        source = self.env if env is None else env
        return all(str(source.get(key) or "").strip() for key in self.metadata.required_env)

    def enabled(self, config: Optional[Dict[str, Any]], env: Optional[Dict[str, Any]] = None) -> bool:
        """config.modules.<name>.enabled 가 명시되면 그 값(단, 필수 env 없으면 False)."""
        cfg = self.module_config(config)
        explicit = cfg.get("enabled")
        default = self.metadata.enabled_by_default
        wanted = bool(explicit) if isinstance(explicit, bool) else default
        if not wanted:
            return False
        return self._required_env_ok(env)

    def interval_seconds(self, config: Optional[Dict[str, Any]],
                         override: Optional[int] = None) -> int:
        if isinstance(override, int) and not isinstance(override, bool) and override >= 10:
            return override
        cfg = self.module_config(config)
        value = cfg.get("interval_seconds", self.metadata.default_interval_seconds)
        if isinstance(value, bool) or not isinstance(value, int) or value < 10:
            return int(self.metadata.default_interval_seconds)
        return value

    def check(self, config: Optional[Dict[str, Any]],
              state: Optional[Dict[str, Any]]) -> Tuple[List[Alert], Dict[str, Any]]:
        raise NotImplementedError

    def on_alerts_sent(self, state: Dict[str, Any], alerts: List[Alert]) -> None:
        """텔레그램 발송이 끝난 알림을 상태에 기록한다 (기본: 아무 것도 안 함)."""
        return None

    def digest(self, config: Optional[Dict[str, Any]]) -> List[str]:
        """현재 상태 요약 메시지 (선택)."""
        return []

    @staticmethod
    def copy_state(state: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        return copy.deepcopy(state) if isinstance(state, dict) else {}

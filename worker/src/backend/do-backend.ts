/**
 * DO 명령 백엔드 골격 (v0.9.0 PR 3).
 *
 * PR 3은 인터페이스 구현 골격만 둔다. PR 4에서 `CommandQueueDO`(SQLite Durable Object)와
 * `wrangler.toml`의 `COMMAND_DO` 바인딩을 연결하면 이 클래스의 메서드가 실제 SQLite 실행으로
 * 바뀐다. 그 전까지는 어떤 메서드를 불러도 `BackendNotImplementedError`(code `not_implemented`,
 * `feature` 이름 포함)를 던져 "아직 DO 백엔드가 연결되지 않았음"을 명확히 신호한다.
 *
 * 단일 DO 객체 전제(`SINGLE_DO_OBJECT_NAME = "default"`)이며, 결과 저장(`RESULTS` KV)은
 * 이번 전환에서도 KV를 그대로 쓴다(명령 큐만 DO로 옮긴다 — `AI/DESIGN-durable-objects.md` §2).
 */

import type { RelayCommand, RelayResult } from "../commands.ts";
import type { PollRecordOptions, RelayStatusResponse, ResultRecordOptions } from "../store.ts";
import { DO_SCHEMA_VERSION } from "./do-schema.ts";
import {
  SINGLE_DO_OBJECT_NAME,
  type BackendOperationResult,
  type BackendReadResultOutcome,
  type CommandBackend,
  type CommandBackendEnv,
  type CommandEnqueueResult,
  type CommandRecord,
  type DeviceStateRecord,
  type EnqueueOptions,
  type PauseReason,
} from "./types.ts";

/** DO 백엔드 미구현 신호 — `code === "not_implemented"`. */
export class BackendNotImplementedError extends Error {
  readonly code = "not_implemented" as const;
  readonly feature: string;

  constructor(feature: string) {
    super(`DOCommandBackend.${feature}은(는) 아직 구현되지 않았습니다(PR 4에서 SQLite Durable Object 실행과 연결 예정)`);
    this.name = "BackendNotImplementedError";
    this.feature = feature;
  }
}

/** `env.COMMAND_DO`가 Durable Object 네임스페이스 바인딩처럼 보이는지 확인한다. */
export function isDoBindingAvailable(env: CommandBackendEnv | null | undefined): boolean {
  const namespace = env?.COMMAND_DO as unknown;
  if (namespace === null || typeof namespace !== "object") return false;
  const candidate = namespace as { idFromName?: unknown; get?: unknown };
  return typeof candidate.idFromName === "function" && typeof candidate.get === "function";
}

export interface DOCommandBackendOptions {
  /** 단일 DO 객체 이름(기본 `"default"`). */
  objectName?: string;
}

export class DOCommandBackend implements CommandBackend {
  readonly mode = "do" as const;
  /** PR 4에서 실행할 스키마 최신 버전(참고용 노출). */
  readonly schemaVersion = DO_SCHEMA_VERSION;
  readonly objectName: string;
  private readonly env: CommandBackendEnv;

  constructor(env: CommandBackendEnv, options: DOCommandBackendOptions = {}) {
    this.env = env;
    this.objectName = options.objectName ?? SINGLE_DO_OBJECT_NAME;
  }

  /** `COMMAND_DO` 바인딩이 있으면 true. PR 3 기본 `wrangler.toml`에는 아직 없다. */
  hasBinding(): boolean {
    return isDoBindingAvailable(this.env);
  }

  /** 단일 DO 객체의 스텁(바인딩이 있을 때만). PR 4 라우팅에서 쓴다. */
  resolveStub(): DurableObjectStub | null {
    if (!isDoBindingAvailable(this.env)) return null;
    const namespace = this.env.COMMAND_DO as DurableObjectNamespace;
    const id = namespace.idFromName(this.objectName);
    return namespace.get(id);
  }

  // ---- 명령 큐 --------------------------------------------------------------

  async enqueueCommand(_command: RelayCommand, _options?: EnqueueOptions): Promise<CommandEnqueueResult> {
    throw new BackendNotImplementedError("enqueueCommand");
  }

  async takeNextCommand(_now?: number): Promise<RelayCommand | null> {
    throw new BackendNotImplementedError("takeNextCommand");
  }

  async queueLength(_now?: number): Promise<number> {
    throw new BackendNotImplementedError("queueLength");
  }

  // ---- 조회 -----------------------------------------------------------------

  async getCommand(_id: string, _now?: number): Promise<CommandRecord | null> {
    throw new BackendNotImplementedError("getCommand");
  }

  async getDeviceState(_deviceId?: string): Promise<DeviceStateRecord | null> {
    throw new BackendNotImplementedError("getDeviceState");
  }

  // ---- 결과 -----------------------------------------------------------------

  async saveResult(_result: RelayResult): Promise<void> {
    throw new BackendNotImplementedError("saveResult");
  }

  async readResult(_id: string): Promise<RelayResult | null> {
    throw new BackendNotImplementedError("readResult");
  }

  async readResultWithSource(_id: string): Promise<BackendReadResultOutcome> {
    throw new BackendNotImplementedError("readResultWithSource");
  }

  // ---- 관측(`GET /status`) --------------------------------------------------

  recordPoll(_now: number, _options?: PollRecordOptions): void {
    throw new BackendNotImplementedError("recordPoll");
  }

  recordResult(_now: number, _options: ResultRecordOptions): void {
    throw new BackendNotImplementedError("recordResult");
  }

  async readStatus(_now?: number): Promise<RelayStatusResponse> {
    throw new BackendNotImplementedError("readStatus");
  }

  // ---- `needs_login` pause / resume -----------------------------------------

  async pauseQueue(_deviceId: string, _reason: PauseReason): Promise<BackendOperationResult> {
    throw new BackendNotImplementedError("pauseQueue");
  }

  async resumeQueue(_deviceId: string): Promise<BackendOperationResult> {
    throw new BackendNotImplementedError("resumeQueue");
  }
}

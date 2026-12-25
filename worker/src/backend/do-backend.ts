/**
 * DO 명령 백엔드 (v0.9.0 PR 3 골격 → DO 1단계 구현, relay 1대 선전환).
 *
 * `CommandQueueDO`(SQLite Durable Object, `command-queue-do.ts`)를 내부 JSON op로 부른다.
 * 결과(`RESULTS` KV)·업로드 임시 파일은 이번 단계에서도 KV(`store.ts`)를 그대로 쓴다.
 * 관측(`/status`)은 기존 계약(`volatile: true`, `observationSource: "isolate_memory"`)을
 * 유지하도록 아이솔레이트 메모리(`store.ts` runtime)에 두고, `queueLen`만 DO에서 읽는다.
 *
 * 바인딩(`env.COMMAND_DO`)이 없으면 `DoBindingUnavailableError`(code `do_binding_unavailable`)를
 * 던진다. Worker 라우트는 `factory.ts`의 `resolveBackendSelection`이 이런 환경을 KV로 보낸다.
 *
 * 단일 DO 객체 전제(`SINGLE_DO_OBJECT_NAME = "default"`).
 */

import type { RelayCommand, RelayResult } from "../commands.ts";
import {
  readRelayStatus,
  readResult as storeReadResult,
  readResultWithSource as storeReadResultWithSource,
  recordPoll as storeRecordPoll,
  recordResult as storeRecordResult,
  runtimeFor,
  saveResult as storeSaveResult,
  type Env as KvStoreEnv,
  type PollRecordOptions,
  type RelayStatusResponse,
  type ResultRecordOptions,
} from "../store.ts";
import { DO_SCHEMA_VERSION } from "./do-schema.ts";
import {
  COMMAND_QUEUE_DO_INTERNAL_URL,
  type CommandQueueDoRequest,
} from "./command-queue-do.ts";
import {
  DEFAULT_DEVICE_ID,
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

/** DO 바인딩이 없을 때 — `code === "do_binding_unavailable"`. */
export class DoBindingUnavailableError extends Error {
  readonly code = "do_binding_unavailable" as const;

  constructor(message = "COMMAND_DO Durable Object 바인딩이 없습니다") {
    super(message);
    this.name = "DoBindingUnavailableError";
  }
}

/**
 * PR 3 골격 시절의 미구현 신호. 이제 `DOCommandBackend`는 구현돼 있어 쓰이지 않지만
 * 이전 PR 문서·외부 참조 호환을 위해 export는 남겨 둔다.
 */
export class BackendNotImplementedError extends Error {
  readonly code = "not_implemented" as const;
  readonly feature: string;

  constructor(feature: string) {
    super(`DOCommandBackend.${feature}은(는) 아직 구현되지 않았습니다`);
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
  readonly schemaVersion = DO_SCHEMA_VERSION;
  readonly objectName: string;
  private readonly env: CommandBackendEnv;

  constructor(env: CommandBackendEnv, options: DOCommandBackendOptions = {}) {
    this.env = env;
    this.objectName = options.objectName ?? SINGLE_DO_OBJECT_NAME;
  }

  /** `COMMAND_DO` 바인딩이 있으면 true. */
  hasBinding(): boolean {
    return isDoBindingAvailable(this.env);
  }

  /** 단일 DO 객체의 스텁(바인딩이 있을 때만). */
  resolveStub(): DurableObjectStub | null {
    if (!isDoBindingAvailable(this.env)) return null;
    const namespace = this.env.COMMAND_DO as DurableObjectNamespace;
    const id = namespace.idFromName(this.objectName);
    return namespace.get(id);
  }

  /** 내부 JSON op 호출 — 공개 API가 아니라 DO stub과만 통신한다. */
  private async call<T>(payload: CommandQueueDoRequest): Promise<T> {
    const stub = this.resolveStub();
    if (stub === null) throw new DoBindingUnavailableError();
    const request = new Request(COMMAND_QUEUE_DO_INTERNAL_URL, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify(payload),
    });
    const response = await stub.fetch(request);
    const text = await response.text();
    let parsed: unknown;
    try {
      parsed = text.length > 0 ? JSON.parse(text) : null;
    } catch {
      throw new Error(`명령 DO 응답을 해석하지 못했습니다(HTTP ${response.status})`);
    }
    if (!response.ok) {
      const detail =
        typeof parsed === "object" && parsed !== null && typeof (parsed as { error?: unknown }).error === "string"
          ? (parsed as { error: string }).error
          : `HTTP ${response.status}`;
      throw new Error(`명령 DO 오류: ${detail}`);
    }
    return parsed as T;
  }

  private kvEnv(): KvStoreEnv {
    return this.env as unknown as KvStoreEnv;
  }

  // ---- 명령 큐 --------------------------------------------------------------

  async enqueueCommand(command: RelayCommand, options?: EnqueueOptions): Promise<CommandEnqueueResult> {
    return this.call<CommandEnqueueResult>({ op: "enqueue", command, options, now: Date.now() });
  }

  async takeNextCommand(now: number = Date.now()): Promise<RelayCommand | null> {
    const outcome = await this.call<{ command: RelayCommand | null }>({ op: "next", now });
    return outcome.command ?? null;
  }

  async queueLength(now: number = Date.now()): Promise<number> {
    const outcome = await this.call<{ length: number }>({ op: "queue-length", now });
    return outcome.length;
  }

  // ---- 조회 -----------------------------------------------------------------

  async getCommand(id: string, now: number = Date.now()): Promise<CommandRecord | null> {
    const outcome = await this.call<{ record: CommandRecord | null }>({ op: "get-command", id, now });
    return outcome.record ?? null;
  }

  async getDeviceState(deviceId: string = DEFAULT_DEVICE_ID): Promise<DeviceStateRecord | null> {
    const outcome = await this.call<{ record: DeviceStateRecord | null }>({ op: "get-device-state", deviceId });
    return outcome.record ?? null;
  }

  // ---- 결과 (결과 본문은 KV RESULTS 유지, 명령 상태 전이만 DO) ----------------

  async saveResult(result: RelayResult): Promise<void> {
    if (!this.hasBinding()) throw new DoBindingUnavailableError();
    await storeSaveResult(this.kvEnv(), result);
    // 결과 저장 뒤 DO의 commands 상태를 claimed/running → success/failed로 옮긴다.
    await this.call<{ updated: boolean }>({
      op: "apply-result",
      id: result.id,
      ok: result.ok,
      error: result.error,
      now: result.at,
    });
  }

  async readResult(id: string): Promise<RelayResult | null> {
    return storeReadResult(this.kvEnv(), id);
  }

  async readResultWithSource(id: string): Promise<BackendReadResultOutcome> {
    return storeReadResultWithSource(this.kvEnv(), id);
  }

  // ---- 관측(`GET /status`) --------------------------------------------------
  // 기존 계약(`volatile: true`, `observationSource: "isolate_memory"`)을 유지한다.
  // `queueLen`만 DO에서 읽으므로 /status는 KV `queue` 키를 읽지 않는다.

  recordPoll(now: number, options?: PollRecordOptions): void {
    storeRecordPoll(this.kvEnv(), now, options);
  }

  recordResult(now: number, options: ResultRecordOptions): void {
    storeRecordResult(this.kvEnv(), now, options);
  }

  async readStatus(now: number = Date.now()): Promise<RelayStatusResponse> {
    const env = this.kvEnv();
    try {
      const length = await this.queueLength(now);
      runtimeFor(env).queueLen = length;
    } catch {
      // DO 조회가 일시 실패해도 /status는 마지막 관측으로 응답한다(읽기 전용, KV 폴백 없음).
    }
    return readRelayStatus(env, now);
  }

  // ---- `needs_login` pause / resume -----------------------------------------

  async pauseQueue(deviceId: string, reason: PauseReason): Promise<BackendOperationResult> {
    return this.call<BackendOperationResult>({ op: "pause", deviceId, reason, now: Date.now() });
  }

  async resumeQueue(deviceId: string): Promise<BackendOperationResult> {
    return this.call<BackendOperationResult>({ op: "resume", deviceId, now: Date.now() });
  }
}

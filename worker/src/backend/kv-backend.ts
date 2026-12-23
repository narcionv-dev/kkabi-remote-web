/**
 * KV 명령 백엔드 — 기존 `worker/src/store.ts`를 얇게 감싼 호환 어댑터 (v0.9.0 PR 3).
 *
 * 동작·KV 호출 수(`list` 0회 포함)·API 계약을 바꾸지 않는다.
 * 모든 메서드는 `store.ts`의 기존 함수를 그대로 부른다 — KV 데이터는 삭제하지 않으며
 * DO 전환 뒤에도 fallback/rollback 경로로 남는다.
 *
 * KV에는 DO 스키마(`commands`·`device_state`) 같은 행 저장소가 없으므로:
 *   - `getCommand`: 저장된 결과에서 합성한 근사 레코드(결과가 없으면 null — 대기 중 명령 색인 없음)
 *   - `getDeviceState`: 항상 `active`, `last_poll_at`은 아이솔레이트 메모리 관측값
 *   - `pauseQueue` / `resumeQueue`: KV 쓰기를 늘리지 않기 위해 `unsupported` 반환
 */

import {
  enqueueCommand,
  queueLength as storeQueueLength,
  readRelayStatus,
  readResult as storeReadResult,
  readResultWithSource as storeReadResultWithSource,
  recordPoll as storeRecordPoll,
  recordResult as storeRecordResult,
  runtimeFor,
  saveResult as storeSaveResult,
  takeNextCommand as storeTakeNextCommand,
  type Env,
  type PollRecordOptions,
  type RelayStatusResponse,
  type ResultRecordOptions,
} from "../store.ts";
import type { RelayCommand, RelayResult } from "../commands.ts";
import {
  DEFAULT_DEVICE_ID,
  type BackendOperationResult,
  type BackendReadResultOutcome,
  type CommandBackend,
  type CommandEnqueueResult,
  type CommandRecord,
  type DeviceStateRecord,
  type EnqueueOptions,
} from "./types.ts";

export class KVCommandBackend implements CommandBackend {
  readonly mode = "kv" as const;
  private readonly env: Env;

  constructor(env: Env) {
    this.env = env;
  }

  // ---- 명령 큐 --------------------------------------------------------------

  async enqueueCommand(
    command: RelayCommand,
    _options?: EnqueueOptions,
  ): Promise<CommandEnqueueResult> {
    // KV 어댑터의 중복 검사는 기존대로 명령 `id` 기준이다(`dedupe_key`는 DO에서만 쓴다).
    return enqueueCommand(this.env, command);
  }

  async takeNextCommand(_now?: number): Promise<RelayCommand | null> {
    return storeTakeNextCommand(this.env);
  }

  async queueLength(now: number = Date.now()): Promise<number> {
    return storeQueueLength(this.env, now);
  }

  // ---- 조회 -----------------------------------------------------------------

  /**
   * KV에는 명령 행이 없으므로 저장된 결과로 합성한 근사 레코드를 돌려준다.
   * 결과가 없거나 결과에 `cmd`가 없으면 null(대기 중 명령은 색인하지 않는다).
   */
  async getCommand(id: string, _now: number = Date.now()): Promise<CommandRecord | null> {
    const result = await storeReadResult(this.env, id);
    if (result === null || result.cmd === null) return null;
    return {
      id: result.id,
      device_id: DEFAULT_DEVICE_ID,
      command_type: result.cmd,
      payload: {},
      status: result.ok ? "success" : "failed",
      created_at: result.issuedAt ?? result.at,
      updated_at: result.at,
      expires_at: result.at,
      attempt_count: 1,
      dedupe_key: null,
      ...(result.error !== null ? { last_error: result.error } : {}),
    };
  }

  async getDeviceState(deviceId: string = DEFAULT_DEVICE_ID): Promise<DeviceStateRecord | null> {
    const runtime = runtimeFor(this.env);
    return {
      device_id: deviceId,
      state: "active",
      paused_reason: null,
      last_poll_at: runtime.lastPollAt,
      last_command_id: null,
      updated_at: runtime.lastPollAt ?? 0,
    };
  }

  // ---- 결과 -----------------------------------------------------------------

  async saveResult(result: RelayResult): Promise<void> {
    await storeSaveResult(this.env, result);
  }

  async readResult(id: string): Promise<RelayResult | null> {
    return storeReadResult(this.env, id);
  }

  async readResultWithSource(id: string): Promise<BackendReadResultOutcome> {
    return storeReadResultWithSource(this.env, id);
  }

  // ---- 관측(`GET /status`) --------------------------------------------------

  recordPoll(now: number, options: PollRecordOptions = {}): void {
    storeRecordPoll(this.env, now, options);
  }

  recordResult(now: number, options: ResultRecordOptions): void {
    storeRecordResult(this.env, now, options);
  }

  async readStatus(now: number = Date.now()): Promise<RelayStatusResponse> {
    return readRelayStatus(this.env, now);
  }

  // ---- `needs_login` pause / resume -----------------------------------------

  async pauseQueue(_deviceId: string, _reason: "needs_login" | "manual"): Promise<BackendOperationResult> {
    // KV에는 기기 상태 행이 없고, 폴링마다 KV 쓰기를 늘리지 않는다.
    return { ok: false, reason: "unsupported" };
  }

  async resumeQueue(_deviceId: string): Promise<BackendOperationResult> {
    return { ok: false, reason: "unsupported" };
  }
}

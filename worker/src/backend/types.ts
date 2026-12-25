/**
 * 명령 백엔드 추상화 (v0.9.0 PR 3 — SQLite Durable Objects 전환 준비).
 *
 * 기존 Worker(`worker/src/index.ts`)는 `worker/src/store.ts`의 KV 함수들을 직접 불러
 * 명령 큐(`CMDQ` 단일 키 `queue`)와 결과(`RESULTS`)를 다룬다. 이 파일은 앞으로 Worker가
 * KV와 Durable Object(SQLite) 어느 쪽이든 같은 모양으로 부를 수 있도록
 * 명령 큐·조회·상태·결과·`needs_login` pause/resume을 인터페이스로 뽑아 둔다.
 *
 * PR 3은 **인터페이스·스키마·어댑터 골격**까지만 둔다.
 * - 기존 라우트·API 계약·명령 형식·`wrangler.toml` 배포 설정은 바꾸지 않는다.
 * - `COMMAND_BACKEND` 기본값은 `kv` 그대로이고, 실제 Worker 배선·DO 바인딩은 PR 4~8 범위다.
 * - KV 데이터·`store.ts` 핵심 로직은 삭제하지 않는다(fallback/rollback 경로 유지).
 */

import type {
  CommandName,
  RelayCommand,
  RelayResult,
} from "../commands.ts";
import type {
  PollRecordOptions,
  RelayStatusResponse,
  ResultRecordOptions,
} from "../store.ts";

// ---- 백엔드 모드 ------------------------------------------------------------

/** `COMMAND_BACKEND` 환경 변수로 고르는 백엔드 모드. 기본값은 `kv`. */
export const COMMAND_BACKEND_MODES = ["kv", "do", "auto"] as const;
export type CommandBackendMode = (typeof COMMAND_BACKEND_MODES)[number];

export const DEFAULT_COMMAND_BACKEND_MODE: CommandBackendMode = "kv";
export const COMMAND_BACKEND_ENV_KEY = "COMMAND_BACKEND" as const;

/** 단일 Durable Object 객체 전제 — 모든 명령·기기 상태가 이 객체 하나에 들어간다. */
export const SINGLE_DO_OBJECT_NAME = "default" as const;

/**
 * PR 4에서 `wrangler.toml`에 추가할 Durable Object 바인딩 이름(PR 3에는 등록하지 않는다).
 *   [[durable_objects.bindings]]
 *   name = "COMMAND_DO"
 *   class_name = "CommandQueueDO"
 */
export const COMMAND_DO_BINDING = "COMMAND_DO" as const;

/** 기본 기기 id. 초기 1대(공기계) 기준이며 다중 기기는 같은 DO 안 `device_id` 행으로 확장한다. */
export const DEFAULT_DEVICE_ID = "default" as const;

// ---- relay 1대 선전환 옵트인 게이트 (DO 1단계) --------------------------------
//
// 두 릴레이 Worker(`kkabi-remote-web-relay` = relay 1대 · `kkabi-remote-web-relay-kkaba` = kkaba)가
// 같은 코드를 쓰므로, 어느 릴레이가 DO를 쓸지 환경 변수로 가린다.
//   - `RELAY_ID`: 이 배포가 어느 릴레이인지(기본 "default")
//   - `DO_RELAY_ALLOWLIST`: DO를 허용하는 RELAY_ID 목록(쉼표 구분).
//       * 비어 있으면 게이트 없음(기존 `COMMAND_BACKEND=do|auto` 동작 그대로)
//       * 값이 있으면 목록에 든 RELAY_ID만 DO로 가고 나머지는 KV로 남는다
//   - `COMMAND_BACKEND` 기본값은 `kv`다. DO로 가려면 `do` 또는 `auto` + `COMMAND_DO` 바인딩이 필요하다.
//
export const DEFAULT_RELAY_ID = "default" as const;
export const RELAY_ID_ENV_KEY = "RELAY_ID" as const;
export const DO_RELAY_ALLOWLIST_ENV_KEY = "DO_RELAY_ALLOWLIST" as const;

/** Worker/테스트가 넘기는 환경의 구조적 타입(기존 `store.ts`의 `Env`와 호환). */
export interface CommandBackendEnv {
  COMMAND_BACKEND?: string;
  COMMAND_DO?: DurableObjectNamespace;
  /** 이 배포의 릴레이 식별자(기본 "default"). `DO_RELAY_ALLOWLIST`와 함께 쓴다. */
  RELAY_ID?: string;
  /** DO를 허용하는 RELAY_ID 목록(쉼표 구분). 없으면 게이트 없음. */
  DO_RELAY_ALLOWLIST?: string;
  CMDQ?: KVNamespace;
  RESULTS?: KVNamespace;
  RELAY_TOKEN?: string;
  COMMAND_TTL_SECONDS?: string;
  RESULT_TTL_SECONDS?: string;
  FILE_TTL_SECONDS?: string;
}

// ---- 명령 상태 --------------------------------------------------------------

/**
 * `commands.status` 값 — SQLite 스키마의 `CHECK` 제약과 정확히 같은 목록이다.
 * 기본 흐름: `queued → claimed → running → success | failed`
 * 그 밖에 TTL 만료(`expired`)와 취소(`cancelled`), lease 회수(`claimed/running → queued`)가 있다.
 */
export const COMMAND_STATUS_VALUES = [
  "queued",
  "claimed",
  "running",
  "success",
  "failed",
  "expired",
  "cancelled",
] as const;
export type CommandStatus = (typeof COMMAND_STATUS_VALUES)[number];

/** 더 이상 전이하지 않는 최종 상태. */
export const TERMINAL_COMMAND_STATUSES = ["success", "failed", "expired", "cancelled"] as const;
export type TerminalCommandStatus = (typeof TERMINAL_COMMAND_STATUSES)[number];

/**
 * 상태 전이표 (`AI/DESIGN-durable-objects.md` §3과 같은 내용).
 *
 * - `queued → claimed`: `/next` 폴링이 대기 명령 1건을 꺼낼 때(claim + lease 설정).
 * - `claimed → running`: 기기가 실행을 시작했다고 보고할 때. 다만 기존 API 계약에는 실행 시작 보고가
 *   없으므로(`POST /result` 1회만 보냄) `claimed → success/failed` 직접 전이도 허용한다(계약 무변경 호환).
 * - `claimed/running → queued`: lease가 만료돼 결과가 오지 않았을 때(제한 재시도, `attempt_count` 증가).
 * - `queued/claimed/running → expired`: `expires_at`이 지났을 때(지연 정리).
 * - `queued/claimed/running → cancelled`: 사용자 취소.
 * - 최종 상태(`success`/`failed`/`expired`/`cancelled`)에서는 나가는 전이가 없다.
 */
export const COMMAND_STATUS_TRANSITIONS: Readonly<Record<CommandStatus, readonly CommandStatus[]>> = Object.freeze({
  queued: Object.freeze(["claimed", "expired", "cancelled"] as const),
  claimed: Object.freeze(["running", "success", "failed", "queued", "expired", "cancelled"] as const),
  running: Object.freeze(["success", "failed", "queued", "expired", "cancelled"] as const),
  success: Object.freeze([] as const),
  failed: Object.freeze([] as const),
  expired: Object.freeze([] as const),
  cancelled: Object.freeze([] as const),
});

export function isCommandStatus(value: unknown): value is CommandStatus {
  return typeof value === "string" && (COMMAND_STATUS_VALUES as readonly string[]).includes(value);
}

export function isTerminalCommandStatus(status: CommandStatus): boolean {
  return (TERMINAL_COMMAND_STATUSES as readonly string[]).includes(status);
}

export function canTransitionCommandStatus(from: CommandStatus, to: CommandStatus): boolean {
  return COMMAND_STATUS_TRANSITIONS[from].includes(to);
}

// ---- 레코드 -----------------------------------------------------------------

/**
 * `commands` 테이블 1행에 대응하는 명령 레코드.
 *
 * 기존 KV 큐의 `RelayCommand`와의 대응:
 *   id → id, cmd → command_type, args → payload(JSON), at → created_at,
 *   at + TTL(또는 expiresAt) → expires_at.
 * `device_id`·`updated_at`·`attempt_count`·`dedupe_key`는 DO 전환에서 새로 생기는 관리 필드다.
 */
export interface CommandRecord {
  id: string;
  device_id: string;
  command_type: CommandName;
  payload: Record<string, unknown>;
  status: CommandStatus;
  created_at: number;
  updated_at: number;
  expires_at: number;
  attempt_count: number;
  dedupe_key: string | null;
  /** claim 후 lease 만료 시각(epoch ms). 대기·최종 상태에서는 없을 수 있다. */
  lease_until?: number;
  /** 마지막 실패·만료 사유(사용자에게 보여 줄 수 있는 짧은 문자열). */
  last_error?: string;
}

/** `device_state.state` 값. */
export const DEVICE_STATE_VALUES = ["active", "paused"] as const;
export type DeviceState = (typeof DEVICE_STATE_VALUES)[number];

/** `device_state.paused_reason` 값 — `needs_login` 외에는 수동 일시정지. */
export const PAUSE_REASONS = ["needs_login", "manual"] as const;
export type PauseReason = (typeof PAUSE_REASONS)[number];
export const PAUSE_REASON_NEEDS_LOGIN: PauseReason = "needs_login";

/**
 * `device_state` 테이블 1행에 대응하는 기기 상태 레코드.
 *
 * `last_poll_at`은 매 폴링마다 SQLite에 쓰지 않는다(무료 행 쓰기 한도 보호).
 * DO 인메모리 관측값 또는 상태 전이 시점에만 갱신한다 — `AI/DESIGN-durable-objects.md` §5 참고.
 */
export interface DeviceStateRecord {
  device_id: string;
  state: DeviceState;
  paused_reason: PauseReason | null;
  last_poll_at: number | null;
  last_command_id: string | null;
  updated_at: number;
}

// ---- 결과 형식 --------------------------------------------------------------

/** 명령 넣기 결과. KV `enqueueCommand`의 반환과 호환되고 `queue_paused`만 확장한다. */
export type CommandEnqueueResult =
  | { ok: true; duplicate?: true }
  | { ok: false; reason: "queue_full" | "queue_paused" };

export interface EnqueueOptions {
  deviceId?: string;
  /** 같은 값의 명령이 이미 있으면 중복 삽입하지 않는다(`commands.dedupe_key`). KV 어댑터는 id만 검사한다. */
  dedupeKey?: string;
}

/** pause/resume 같은 부가 조작 결과. KV 모드처럼 지원하지 않으면 `unsupported`. */
export type BackendOperationResult =
  | { ok: true }
  | { ok: false; reason: "unsupported" | "not_found" };

/** 결과 출처. 기존 KV 경로(`memory`·`edge`·`kv`)에 DO(`do`)를 더한다. */
export type BackendResultSource = "memory" | "edge" | "kv" | "do";

export interface BackendReadResultOutcome {
  result: RelayResult | null;
  source: BackendResultSource | null;
}

// ---- 인터페이스 --------------------------------------------------------------

/**
 * 기존 Worker가 호출하는 저장소 연산을 KV/DO 공통 모양으로 추상화한다.
 *
 * 메서드 이름은 기존 `store.ts` 수출 이름을 따랐다(`enqueueCommand`, `takeNextCommand`,
 * `queueLength`, `saveResult`, `readResult`, `readResultWithSource`, `recordPoll`,
 * `recordResult`, `readRelayStatus` → `readStatus`).
 * `getCommand`·`getDeviceState`·`pauseQueue`·`resumeQueue`는 DO 스키마의 `commands`·
 * `device_state` 테이블과 `needs_login` pause/resume 흐름을 위한 확장이다.
 */
export interface CommandBackend {
  readonly mode: "kv" | "do";

  // 명령 큐
  enqueueCommand(command: RelayCommand, options?: EnqueueOptions): Promise<CommandEnqueueResult>;
  takeNextCommand(now?: number): Promise<RelayCommand | null>;
  queueLength(now?: number): Promise<number>;

  // 명령·기기 상태 조회
  getCommand(id: string, now?: number): Promise<CommandRecord | null>;
  getDeviceState(deviceId?: string): Promise<DeviceStateRecord | null>;

  // 결과
  saveResult(result: RelayResult): Promise<void>;
  readResult(id: string): Promise<RelayResult | null>;
  readResultWithSource(id: string): Promise<BackendReadResultOutcome>;

  // 관측(`GET /status`) — 기존 계약(volatile·isolate_memory) 유지
  recordPoll(now: number, options?: PollRecordOptions): void;
  recordResult(now: number, options: ResultRecordOptions): void;
  readStatus(now?: number): Promise<RelayStatusResponse>;

  // `needs_login` queue pause / resume (PR 7에서 Worker 라우트에 연결)
  pauseQueue(deviceId: string, reason: PauseReason): Promise<BackendOperationResult>;
  resumeQueue(deviceId: string): Promise<BackendOperationResult>;
}

/**
 * `CommandQueueDO` — SQLite Durable Object 명령 큐 (v0.9.0 DO 1단계, relay 1대 선전환).
 *
 * 단일 DO 객체(`idFromName("default")`)가 `commands`·`device_state`·`command_meta` 테이블을
 * 자체 SQLite 저장소에 두고 명령 큐를 처리한다. 결과(`RESULTS` KV)·업로드 임시 파일은 이번
 * 단계에서도 KV를 그대로 쓴다(`AI/DESIGN-durable-objects.md` §1.1).
 *
 * ## 이 파일의 두 층
 * - `CommandQueueSql`: `SqlStorage`만 받는 순수 SQL 로직(테스트가 `node:sqlite` 어댑터로 직접 검증).
 * - `CommandQueueDO`: `DurableObject` — 내부 JSON op(`POST /op`)를 받아 `CommandQueueSql`을 부른다.
 *   Worker의 `DOCommandBackend`(`do-backend.ts`)가 이 내부 op를 부른다. 공개 API가 아니다
 *   (DO stub은 Worker 바인딩으로만 닿는다).
 *
 * ## 무료 한도 보호 (DO 1단계)
 * - **빈 폴링 SQLite 행 쓰기 0회**: `GET /next`가 대기 명령을 못 찾고 만료·lease 지난 행도 없으면
 *   SELECT만 하고 아무것도 쓰지 않는다. 관측(`last_poll_at` 등)은 매 폴링에 쓰지 않는다.
 * - **alarm 없음**: 유휴 시 DO 요청 0회. 만료·lease 회수는 다음 `/next` 폴링에서 지연 정리한다.
 * - **요청당 짧은 실행**: SQL은 동기 호출 몇 개(수 ms)로 끝나서 duration 청구가 작다.
 *   WebSocket Hibernation은 앱이 WebSocket으로 바꾸는 후속 PR의 전제다(1단계는 기존 HTTP 폴링 유지).
 *
 * ## 상태 전이 (단일 DO 직렬화)
 *   queued → claimed → success | failed
 *   queued/claimed/running → expired (expires_at <= now)
 *   claimed/running → queued (lease_until <= now, attempt_count < 3) · failed (attempt_count >= 3)
 *   claimed/running → success/failed (`POST /result`)
 *   device_state.state = 'paused' 이면 claim을 멈추고 새 명령은 `queue_paused`로 거절한다.
 */

import type { CommandName, RelayCommand } from "../commands.ts";
import { DEFAULT_COMMAND_TTL_SECONDS, MAX_QUEUE_LENGTH } from "../store.ts";
import {
  DO_SCHEMA_VERSION,
  SCHEMA_MIGRATIONS_DDL,
  pendingMigrations,
} from "./do-schema.ts";
import {
  DEFAULT_DEVICE_ID,
  type BackendOperationResult,
  type CommandEnqueueResult,
  type CommandRecord,
  type CommandStatus,
  type DeviceStateRecord,
  type EnqueueOptions,
  type PauseReason,
} from "./types.ts";

/** DO 내부 op 주소(공개 아님 — Worker stub → DO fetch). */
export const COMMAND_QUEUE_DO_INTERNAL_URL = "https://command-queue-do.internal/op";

/** 일반 명령 lease — 앱 `CommandGuardPolicy` 일반 45초와 같다. */
export const NORMAL_LEASE_MS = 45_000;
/** `upload_file`/`set_file_input` lease — 앱 업로드 가드 95초와 같다. */
export const UPLOAD_LEASE_MS = 95_000;
/** 같은 명령을 다시 배달하는 최대 횟수(claim 횟수) — 넘으면 failed. */
export const MAX_DELIVERY_ATTEMPTS = 3;
/** lease 만료로 회수/실패했을 때의 last_error 값. */
export const LEASE_EXPIRED_ERROR = "lease_expired";

const UPLOAD_COMMAND_NAMES: readonly string[] = ["upload_file", "set_file_input"];
const ACTIVE_STATUSES = ["queued", "claimed", "running"] as const;

/** Worker `DOCommandBackend` ↔ `CommandQueueDO` 내부 JSON op. */
export type CommandQueueDoRequest =
  | { op: "enqueue"; command: RelayCommand; options?: EnqueueOptions; now?: number }
  | { op: "next"; now?: number }
  | { op: "queue-length"; now?: number }
  | { op: "get-command"; id: string; now?: number }
  | { op: "get-device-state"; deviceId?: string }
  | { op: "apply-result"; id: string; ok: boolean; error?: string | null; now?: number }
  | { op: "pause"; deviceId: string; reason: PauseReason; now?: number }
  | { op: "resume"; deviceId: string; now?: number };

export interface CommandQueueDOEnv {
  COMMAND_TTL_SECONDS?: string;
}

function positiveInt(raw: unknown, fallback: number): number {
  const value = typeof raw === "string" ? Number.parseInt(raw.trim(), 10) : Number.NaN;
  return Number.isFinite(value) && value > 0 ? value : fallback;
}

function numberOr(value: unknown, fallback: number): number {
  if (typeof value === "number" && Number.isFinite(value)) return value;
  if (typeof value === "bigint") return Number(value);
  const parsed = Number(value);
  return Number.isFinite(parsed) ? parsed : fallback;
}

function isPlainObject(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function parseArgs(payload: unknown): Record<string, unknown> {
  if (typeof payload !== "string" || payload.length === 0) return {};
  try {
    const parsed: unknown = JSON.parse(payload);
    return isPlainObject(parsed) ? parsed : {};
  } catch {
    return {};
  }
}

function isActiveStatus(status: string): boolean {
  return (ACTIVE_STATUSES as readonly string[]).includes(status);
}

function isUploadCommand(commandType: string): boolean {
  return UPLOAD_COMMAND_NAMES.includes(commandType);
}

function mapCommandRow(row: Record<string, unknown>): CommandRecord {
  const record: CommandRecord = {
    id: String(row.id),
    device_id: String(row.device_id ?? DEFAULT_DEVICE_ID),
    command_type: String(row.command_type) as CommandName,
    payload: parseArgs(row.payload),
    status: String(row.status) as CommandStatus,
    created_at: numberOr(row.created_at, 0),
    updated_at: numberOr(row.updated_at, 0),
    expires_at: numberOr(row.expires_at, 0),
    attempt_count: numberOr(row.attempt_count, 0),
    dedupe_key: row.dedupe_key === null || row.dedupe_key === undefined ? null : String(row.dedupe_key),
  };
  if (row.lease_until !== null && row.lease_until !== undefined) record.lease_until = numberOr(row.lease_until, 0);
  if (row.last_error !== null && row.last_error !== undefined) record.last_error = String(row.last_error);
  return record;
}

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json; charset=utf-8", "cache-control": "no-store" },
  });
}

/**
 * SQLite 저장소 위의 명령 큐 로직. `SqlStorage`만 의존하므로 `node:sqlite` 어댑터로 그대로 돈다.
 * 모든 메서드는 동기 — DO 이벤트 안에서 중간 `await` 없이 끝나므로 다른 요청과 섞이지 않는다.
 */
export class CommandQueueSql {
  private readonly sql: SqlStorage;
  private readonly ttlMs: number;
  private readonly clock: () => number;
  private schemaReady = false;

  constructor(sql: SqlStorage, env: CommandQueueDOEnv = {}, clock: () => number = () => Date.now()) {
    this.sql = sql;
    this.ttlMs = positiveInt(env.COMMAND_TTL_SECONDS, DEFAULT_COMMAND_TTL_SECONDS) * 1000;
    this.clock = clock;
  }

  /** 이 구현이 기대하는 스키마 버전(참고용). */
  get schemaVersion(): number {
    return DO_SCHEMA_VERSION;
  }

  private rows(query: string, ...bindings: unknown[]): Record<string, unknown>[] {
    return this.sql.exec<Record<string, SqlStorageValue>>(query, ...bindings).toArray() as Record<string, unknown>[];
  }

  private readDeviceStateRow(deviceId: string): Record<string, unknown> | null {
    return this.rows("SELECT * FROM device_state WHERE device_id = ?", deviceId)[0] ?? null;
  }

  /** `schema_migrations` 부트스트랩 + 아직 적용되지 않은 마이그레이션(멱등). */
  ensureSchema(): void {
    if (this.schemaReady) return;
    this.sql.exec(SCHEMA_MIGRATIONS_DDL);
    const applied = this.rows("SELECT version FROM schema_migrations").map((row) => numberOr(row.version, 0));
    for (const migration of pendingMigrations(applied)) {
      for (const statement of migration.statements) this.sql.exec(statement);
      this.sql.exec(
        "INSERT INTO schema_migrations (version, name, applied_at) VALUES (?, ?, ?)",
        migration.version,
        migration.name,
        this.clock(),
      );
    }
    this.schemaReady = true;
  }

  // ---- 명령 큐 --------------------------------------------------------------

  enqueue(command: RelayCommand, options: EnqueueOptions = {}, now: number = this.clock()): CommandEnqueueResult {
    this.ensureSchema();
    const deviceId = options.deviceId ?? DEFAULT_DEVICE_ID;
    const dedupeKey = options.dedupeKey ?? command.id;

    // ① 같은 id 재요청(v0.7.1 idempotency) → 새 행 없이 duplicate:true
    if (this.rows("SELECT id FROM commands WHERE id = ?", command.id).length > 0) {
      return { ok: true, duplicate: true };
    }
    // ② 같은 dedupe_key(다른 id로 같은 작업) → duplicate:true
    if (this.rows("SELECT id FROM commands WHERE dedupe_key = ?", dedupeKey).length > 0) {
      return { ok: true, duplicate: true };
    }
    // ③ paused(needs_login 등) → 새 명령을 받지 않는다
    const device = this.readDeviceStateRow(deviceId);
    if (device !== null && device.state === "paused") {
      return { ok: false, reason: "queue_paused" };
    }
    // ④ 상한(만료분 제외)
    const countRow = this.rows(
      "SELECT COUNT(*) AS n FROM commands WHERE status = 'queued' AND expires_at > ?",
      now,
    )[0];
    if (numberOr(countRow?.n, 0) >= MAX_QUEUE_LENGTH) {
      return { ok: false, reason: "queue_full" };
    }

    const ttlExpiresAt = command.at + this.ttlMs;
    const clientExpiresAt =
      typeof command.expiresAt === "number" && Number.isFinite(command.expiresAt) ? command.expiresAt : null;
    const expiresAt = clientExpiresAt !== null ? Math.min(ttlExpiresAt, clientExpiresAt) : ttlExpiresAt;

    this.sql.exec(
      `INSERT INTO commands (id, device_id, command_type, payload, status, created_at, updated_at, expires_at, attempt_count, dedupe_key, lease_until, last_error)
       VALUES (?, ?, ?, ?, 'queued', ?, ?, ?, 0, ?, NULL, NULL)`,
      command.id,
      deviceId,
      command.cmd,
      JSON.stringify(command.args ?? {}),
      command.at,
      now,
      expiresAt,
      dedupeKey,
    );
    if (command.issuedAt !== undefined || clientExpiresAt !== null || command.attempt !== undefined) {
      this.sql.exec(
        "INSERT INTO command_meta (command_id, issued_at, expires_at, attempt) VALUES (?, ?, ?, ?)",
        command.id,
        command.issuedAt ?? null,
        clientExpiresAt,
        command.attempt ?? null,
      );
    }
    return { ok: true };
  }

  /**
   * 대기 명령 1건을 원자적으로 claim한다. 없으면 null.
   * 빈 폴링(대기 명령도, 만료·lease 지난 행도 없음)은 SELECT만 하고 행 쓰기 0회다.
   */
  takeNext(now: number = this.clock()): RelayCommand | null {
    this.ensureSchema();

    const device = this.readDeviceStateRow(DEFAULT_DEVICE_ID);
    if (device !== null && device.state === "paused") return null;

    // 만료·lease 만료 행이 있을 때만 정리 UPDATE를 실행한다(없으면 쓰기 0회).
    const staleGuard = this.rows(
      `SELECT id FROM commands
        WHERE (status IN ('queued','claimed','running') AND expires_at <= ?)
           OR (status IN ('claimed','running') AND lease_until IS NOT NULL AND lease_until <= ?)
        LIMIT 1`,
      now,
      now,
    );
    if (staleGuard.length > 0) {
      this.sql.exec(
        `UPDATE commands SET status = 'expired', updated_at = ?, lease_until = NULL, last_error = COALESCE(last_error, 'expired')
          WHERE status IN ('queued','claimed','running') AND expires_at <= ?`,
        now,
        now,
      );
      this.sql.exec(
        `UPDATE commands SET status = 'failed', updated_at = ?, lease_until = NULL, last_error = ?
          WHERE status IN ('claimed','running') AND lease_until IS NOT NULL AND lease_until <= ? AND attempt_count >= ?`,
        now,
        LEASE_EXPIRED_ERROR,
        now,
        MAX_DELIVERY_ATTEMPTS,
      );
      this.sql.exec(
        `UPDATE commands SET status = 'queued', updated_at = ?, lease_until = NULL, last_error = ?
          WHERE status IN ('claimed','running') AND lease_until IS NOT NULL AND lease_until <= ? AND attempt_count < ?`,
        now,
        LEASE_EXPIRED_ERROR,
        now,
        MAX_DELIVERY_ATTEMPTS,
      );
    }

    const candidate = this.rows(
      `SELECT id, command_type, payload, created_at, expires_at FROM commands
        WHERE status = 'queued' AND expires_at > ?
        ORDER BY created_at ASC, id ASC LIMIT 1`,
      now,
    )[0];
    if (candidate === undefined) return null;

    const id = String(candidate.id);
    const commandType = String(candidate.command_type);
    const leaseSpan = isUploadCommand(commandType) ? UPLOAD_LEASE_MS : NORMAL_LEASE_MS;
    const leaseUntil = Math.min(now + leaseSpan, numberOr(candidate.expires_at, now));

    this.sql.exec(
      "UPDATE commands SET status = 'claimed', updated_at = ?, lease_until = ?, attempt_count = attempt_count + 1 WHERE id = ? AND status = 'queued'",
      now,
      leaseUntil,
      id,
    );
    this.sql.exec(
      `INSERT INTO device_state (device_id, state, paused_reason, last_poll_at, last_command_id, updated_at)
       VALUES (?, 'active', NULL, ?, ?, ?)
       ON CONFLICT(device_id) DO UPDATE SET
         last_poll_at = excluded.last_poll_at,
         last_command_id = excluded.last_command_id,
         updated_at = excluded.updated_at`,
      DEFAULT_DEVICE_ID,
      now,
      id,
      now,
    );

    const meta = this.rows("SELECT issued_at, expires_at, attempt FROM command_meta WHERE command_id = ?", id)[0];
    const command: RelayCommand = {
      id,
      cmd: commandType as CommandName,
      args: parseArgs(candidate.payload),
      at: numberOr(candidate.created_at, 0),
    };
    if (meta !== undefined) {
      if (meta.issued_at !== null && meta.issued_at !== undefined) command.issuedAt = numberOr(meta.issued_at, 0);
      if (meta.expires_at !== null && meta.expires_at !== undefined) command.expiresAt = numberOr(meta.expires_at, 0);
      if (meta.attempt !== null && meta.attempt !== undefined) command.attempt = numberOr(meta.attempt, 0);
    }
    return command;
  }

  /** 지금 실행 가능한(만료되지 않은) 대기 명령 수 — 읽기 전용(쓰기 0회). */
  queueLength(now: number = this.clock()): number {
    this.ensureSchema();
    const row = this.rows(
      "SELECT COUNT(*) AS n FROM commands WHERE status = 'queued' AND expires_at > ?",
      now,
    )[0];
    return numberOr(row?.n, 0);
  }

  // ---- 조회 -----------------------------------------------------------------

  getCommand(id: string, now: number = this.clock()): CommandRecord | null {
    this.ensureSchema();
    let row = this.rows("SELECT * FROM commands WHERE id = ?", id)[0];
    if (row === undefined) return null;
    if (isActiveStatus(String(row.status)) && numberOr(row.expires_at, 0) <= now) {
      this.sql.exec(
        `UPDATE commands SET status = 'expired', updated_at = ?, lease_until = NULL, last_error = COALESCE(last_error, 'expired')
          WHERE id = ? AND status IN ('queued','claimed','running')`,
        now,
        id,
      );
      row = this.rows("SELECT * FROM commands WHERE id = ?", id)[0];
      if (row === undefined) return null;
    }
    return mapCommandRow(row);
  }

  getDeviceState(deviceId: string = DEFAULT_DEVICE_ID): DeviceStateRecord | null {
    this.ensureSchema();
    const row = this.readDeviceStateRow(deviceId);
    if (row === null) return null;
    return {
      device_id: String(row.device_id),
      state: row.state === "paused" ? "paused" : "active",
      paused_reason:
        row.paused_reason === null || row.paused_reason === undefined ? null : (String(row.paused_reason) as PauseReason),
      last_poll_at:
        row.last_poll_at === null || row.last_poll_at === undefined ? null : numberOr(row.last_poll_at, 0),
      last_command_id:
        row.last_command_id === null || row.last_command_id === undefined ? null : String(row.last_command_id),
      updated_at: numberOr(row.updated_at, 0),
    };
  }

  // ---- 결과 상태 전이 ---------------------------------------------------------

  /**
   * `POST /result` 수신 시 `claimed/running → success/failed` 전이.
   * 같은 명령의 중복 결과(이미 terminal)에는 쓰지 않는다(행 쓰기 0회).
   * 반환값: 이번 호출로 상태가 바뀌었는지.
   */
  applyResult(id: string, ok: boolean, error: string | null = null, now: number = this.clock()): boolean {
    this.ensureSchema();
    const row = this.rows("SELECT status FROM commands WHERE id = ?", id)[0];
    if (row === undefined) return false;
    const status = String(row.status);
    if (status !== "claimed" && status !== "running") return false;
    const nextStatus: CommandStatus = ok ? "success" : "failed";
    const lastError = ok ? null : typeof error === "string" && error.length > 0 ? error.slice(0, 500) : "failed";
    this.sql.exec(
      "UPDATE commands SET status = ?, updated_at = ?, lease_until = NULL, last_error = ? WHERE id = ? AND status IN ('claimed','running')",
      nextStatus,
      now,
      lastError,
      id,
    );
    return true;
  }

  // ---- needs_login pause / resume -------------------------------------------

  pause(deviceId: string, reason: PauseReason, now: number = this.clock()): BackendOperationResult {
    this.ensureSchema();
    this.sql.exec(
      `INSERT INTO device_state (device_id, state, paused_reason, last_poll_at, last_command_id, updated_at)
       VALUES (?, 'paused', ?, NULL, NULL, ?)
       ON CONFLICT(device_id) DO UPDATE SET
         state = 'paused',
         paused_reason = excluded.paused_reason,
         updated_at = excluded.updated_at`,
      deviceId,
      reason,
      now,
    );
    return { ok: true };
  }

  resume(deviceId: string, now: number = this.clock()): BackendOperationResult {
    this.ensureSchema();
    this.sql.exec(
      `INSERT INTO device_state (device_id, state, paused_reason, last_poll_at, last_command_id, updated_at)
       VALUES (?, 'active', NULL, NULL, NULL, ?)
       ON CONFLICT(device_id) DO UPDATE SET
         state = 'active',
         paused_reason = NULL,
         updated_at = excluded.updated_at`,
      deviceId,
      now,
    );
    return { ok: true };
  }
}

/**
 * SQLite Durable Object. Worker 진입점(`src/index.ts`)에서 export해야 Wrangler가 바인딩 클래스를 찾는다.
 * 내부 JSON op만 받는다(`COMMAND_QUEUE_DO_INTERNAL_URL`).
 */
export class CommandQueueDO implements DurableObject {
  private readonly state: DurableObjectState;
  private readonly store: CommandQueueSql;

  constructor(state: DurableObjectState, env: CommandQueueDOEnv) {
    this.state = state;
    this.store = new CommandQueueSql(state.storage.sql, env ?? {});
  }

  private transaction<T>(fn: () => T): T {
    const storage = this.state.storage as unknown as { transactionSync?: <U>(closure: () => U) => U };
    if (typeof storage.transactionSync === "function") return storage.transactionSync(fn);
    return fn();
  }

  async fetch(request: Request): Promise<Response> {
    if (request.method !== "POST") return jsonResponse({ ok: false, error: "method_not_allowed" }, 405);
    let body: unknown;
    try {
      body = await request.json();
    } catch {
      return jsonResponse({ ok: false, error: "invalid_json" }, 400);
    }
    if (!isPlainObject(body) || typeof body.op !== "string") {
      return jsonResponse({ ok: false, error: "invalid_op" }, 400);
    }
    const now = numberOr(body.now, Date.now());
    try {
      switch (body.op) {
        case "enqueue": {
          const command = body.command;
          if (!isPlainObject(command) || typeof command.id !== "string" || typeof command.cmd !== "string") {
            return jsonResponse({ ok: false, error: "invalid_command" }, 400);
          }
          const options = (isPlainObject(body.options) ? body.options : {}) as EnqueueOptions;
          return jsonResponse(this.transaction(() => this.store.enqueue(command as unknown as RelayCommand, options, now)));
        }
        case "next": {
          const command = this.transaction(() => this.store.takeNext(now));
          return jsonResponse({ command });
        }
        case "queue-length": {
          return jsonResponse({ length: this.store.queueLength(now) });
        }
        case "get-command": {
          if (typeof body.id !== "string" || body.id.length === 0) {
            return jsonResponse({ ok: false, error: "invalid_id" }, 400);
          }
          return jsonResponse({ record: this.store.getCommand(body.id, now) });
        }
        case "get-device-state": {
          const deviceId = typeof body.deviceId === "string" && body.deviceId.length > 0 ? body.deviceId : DEFAULT_DEVICE_ID;
          return jsonResponse({ record: this.store.getDeviceState(deviceId) });
        }
        case "apply-result": {
          if (typeof body.id !== "string" || typeof body.ok !== "boolean") {
            return jsonResponse({ ok: false, error: "invalid_result" }, 400);
          }
          const error = typeof body.error === "string" ? body.error : null;
          const updated = this.transaction(() => this.store.applyResult(body.id as string, body.ok as boolean, error, now));
          return jsonResponse({ updated });
        }
        case "pause": {
          if (typeof body.deviceId !== "string" || (body.reason !== "needs_login" && body.reason !== "manual")) {
            return jsonResponse({ ok: false, error: "invalid_pause" }, 400);
          }
          return jsonResponse(this.transaction(() => this.store.pause(body.deviceId as string, body.reason as PauseReason, now)));
        }
        case "resume": {
          if (typeof body.deviceId !== "string") {
            return jsonResponse({ ok: false, error: "invalid_resume" }, 400);
          }
          return jsonResponse(this.transaction(() => this.store.resume(body.deviceId as string, now)));
        }
        default:
          return jsonResponse({ ok: false, error: "unknown_op" }, 400);
      }
    } catch (error) {
      return jsonResponse({ ok: false, error: error instanceof Error ? error.message : String(error) }, 500);
    }
  }
}

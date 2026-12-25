/**
 * v0.9.0 DO 1단계 — SQLite Durable Object 명령 큐(`CommandQueueDO`·`CommandQueueSql`)·`DOCommandBackend`·
 * relay 1대 선전환 옵트인/롤백 테스트.
 *
 * 검증 범위:
 *   1. `CommandQueueDO` 내부 op — 마이그레이션(1·2·3), enqueue·next·queue-length·get-command·
 *      get-device-state·apply-result·pause·resume, 상태 전이·lease·TTL·중복 방지
 *   2. 무료 한도 보호 — **빈 폴링(`/next`) SQLite 행 쓰기 0회**, queueLength 읽기 전용
 *   3. `DOCommandBackend` — 결과는 KV(`RESULTS`) 유지, 명령 상태만 DO, 관측은 isolate memory
 *   4. `factory.ts` 옵트인 게이트 — 기본 KV·바인딩 없음·허용 목록 밖 → KV 폴백
 *   5. Worker(`src/index.ts`) 통합 — 기존 앱 API 그대로(`/cmd`·`/next`·`/result`·`/result/:id`·
 *      `/status`·`/health`·`/upload`·`/file/:id`) + KV 즉시 롤백
 *
 * SQLite 실행은 Node 내장 `node:sqlite`를 어댑터로 감싸 `SqlStorage`처럼 쓴다.
 * 내장 SQLite가 없는 런타임에서는 SQLite 의존 테스트만 skip된다.
 */

import assert from "node:assert/strict";
import { test } from "node:test";

import worker, { type Env as WorkerEnv } from "../src/index.ts";
import type { RelayCommand } from "../src/commands.ts";
import {
  CommandQueueDO,
  MAX_DELIVERY_ATTEMPTS,
  NORMAL_LEASE_MS,
  UPLOAD_LEASE_MS,
  type CommandQueueDOEnv,
} from "../src/backend/command-queue-do.ts";
import { DOCommandBackend } from "../src/backend/do-backend.ts";
import {
  isRelayAllowedForDo,
  resolveBackendSelection,
  resolveRelayId,
} from "../src/backend/factory.ts";
import type { CommandBackendEnv } from "../src/backend/types.ts";
import { QUEUE_KEY } from "../src/store.ts";

const TOKEN = "test-token-0123456789abcdef";
const BASE = "https://relay.example.workers.dev";
const T0 = 1_800_000_000_000;
const TTL_MS = 120_000;

// ---- node:sqlite 어댑터 -----------------------------------------------------

interface SqliteStatement {
  all(...params: unknown[]): Record<string, unknown>[];
  get(...params: unknown[]): Record<string, unknown> | undefined;
  run(...params: unknown[]): unknown;
}

interface SqliteDatabase {
  exec(sql: string): void;
  prepare(sql: string): SqliteStatement;
  close(): void;
}

interface SqliteModule {
  DatabaseSync: new (path: string) => SqliteDatabase;
}

async function tryLoadSqlite(): Promise<SqliteModule | null> {
  try {
    const specifier = "node:sqlite";
    const mod = (await import(specifier)) as Partial<SqliteModule>;
    return typeof mod.DatabaseSync === "function" ? (mod as SqliteModule) : null;
  } catch {
    return null;
  }
}

type SqliteTestFn = (sqlite: SqliteModule) => Promise<void> | void;

function sqliteTest(name: string, fn: SqliteTestFn): void {
  test(name, async (t) => {
    const sqlite = await tryLoadSqlite();
    if (sqlite === null) {
      t.skip("node:sqlite 없음 — SQLite 실행 테스트를 건너뜁니다");
      return;
    }
    await fn(sqlite);
  });
}

function cursorOf(rows: Record<string, unknown>[]) {
  return {
    toArray: () => rows,
    one: () => {
      if (rows.length === 0) throw new Error("no rows");
      return rows[0];
    },
    raw: () => rows.map((row) => Object.values(row)),
    columnNames: rows.length > 0 ? Object.keys(rows[0]) : [],
    rowsRead: rows.length,
    rowsWritten: 0,
    [Symbol.iterator]: () => rows[Symbol.iterator](),
  };
}

/**
 * `SqlStorage` 부분 구현 — `exec(sql, ...bindings)`만 제공하고 행 읽기/쓰기 수를 센다.
 * DDL은 `db.exec`, SELECT는 `prepare().all`, 쓰기는 `prepare().run()`으로 실행한다.
 */
class TestSqlStorage {
  readonly db: SqliteDatabase;
  rowsRead = 0;
  rowsWritten = 0;

  constructor(db: SqliteDatabase) {
    this.db = db;
  }

  resetStats(): void {
    this.rowsRead = 0;
    this.rowsWritten = 0;
  }

  exec(query: string, ...bindings: unknown[]): unknown {
    const trimmed = query.trim();
    if (/^(CREATE|DROP|ALTER)\b/i.test(trimmed)) {
      this.db.exec(query);
      return cursorOf([]);
    }
    if (/^(SELECT|WITH|PRAGMA|EXPLAIN)\b/i.test(trimmed)) {
      const rows = this.db.prepare(query).all(...bindings);
      this.rowsRead += rows.length;
      return cursorOf(rows);
    }
    const result = this.db.prepare(query).run(...bindings) as { changes?: number | bigint } | undefined;
    this.rowsWritten += Number(result?.changes ?? 0);
    return cursorOf([]);
  }

  get databaseSize(): number {
    return 0;
  }
}

function makeDoInstance(sql: TestSqlStorage, env: CommandQueueDOEnv = {}): CommandQueueDO {
  const state = {
    storage: {
      sql: sql as unknown as SqlStorage,
      transactionSync: <T>(fn: () => T): T => fn(),
    },
  } as unknown as DurableObjectState;
  return new CommandQueueDO(state, env);
}

function makeDoNamespace(instance: CommandQueueDO): DurableObjectNamespace {
  const namespace = {
    idFromName: (name: string) => ({ __name: name }),
    get: (id: unknown) => ({
      id,
      fetch: (input: RequestInfo | URL, init?: RequestInit) => {
        const request = input instanceof Request ? input : new Request(String(input), init);
        return instance.fetch(request);
      },
    }),
  };
  return namespace as unknown as DurableObjectNamespace;
}

function opRequest(body: unknown): Request {
  return new Request("https://command-queue-do.internal/op", {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify(body),
  });
}

async function doOp<T = Record<string, unknown>>(
  instance: CommandQueueDO,
  body: unknown,
): Promise<{ status: number; body: T }> {
  const response = await instance.fetch(opRequest(body));
  return { status: response.status, body: (await response.json()) as T };
}

// ---- 테스트용 KV -------------------------------------------------------------

class FakeKV {
  readonly entries = new Map<string, { value: string; expiresAt: number | null }>();
  readonly counts = { get: 0, put: 0, delete: 0, list: 0 };

  async get(key: string): Promise<string | null> {
    this.counts.get += 1;
    const entry = this.entries.get(key);
    if (!entry) return null;
    if (entry.expiresAt !== null && entry.expiresAt <= Date.now()) {
      this.entries.delete(key);
      return null;
    }
    return entry.value;
  }

  async put(key: string, value: string, options?: { expirationTtl?: number }): Promise<void> {
    this.counts.put += 1;
    const ttl = options?.expirationTtl;
    this.entries.set(key, {
      value,
      expiresAt: typeof ttl === "number" ? Date.now() + ttl * 1000 : null,
    });
  }

  async delete(key: string): Promise<void> {
    this.counts.delete += 1;
    this.entries.delete(key);
  }

  list(): never {
    this.counts.list += 1;
    throw new Error("KV list는 쓰지 않는다");
  }

  keys(): string[] {
    return [...this.entries.keys()].sort();
  }
}

interface HarnessOptions {
  ttlSeconds?: string;
  commandBackend?: string;
  relayId?: string;
  allowlist?: string;
  withBinding?: boolean;
}

interface Harness {
  db: SqliteDatabase;
  sql: TestSqlStorage;
  instance: CommandQueueDO;
  namespace: DurableObjectNamespace;
  cmdq: FakeKV;
  results: FakeKV;
  env: CommandBackendEnv & { CMDQ: KVNamespace; RESULTS: KVNamespace; RELAY_TOKEN: string };
  close(): void;
}

function makeHarness(sqlite: SqliteModule, options: HarnessOptions = {}): Harness {
  const db = new sqlite.DatabaseSync(":memory:");
  const sql = new TestSqlStorage(db);
  const instance = makeDoInstance(sql, options.ttlSeconds ? { COMMAND_TTL_SECONDS: options.ttlSeconds } : {});
  const namespace = makeDoNamespace(instance);
  const cmdq = new FakeKV();
  const results = new FakeKV();
  const env = {
    CMDQ: cmdq as unknown as KVNamespace,
    RESULTS: results as unknown as KVNamespace,
    RELAY_TOKEN: TOKEN,
    COMMAND_BACKEND: options.commandBackend ?? "do",
    COMMAND_DO: options.withBinding === false ? undefined : namespace,
    RELAY_ID: options.relayId ?? "relay",
    DO_RELAY_ALLOWLIST: options.allowlist ?? "relay",
    ...(options.ttlSeconds ? { COMMAND_TTL_SECONDS: options.ttlSeconds } : {}),
  } as Harness["env"];
  return { db, sql, instance, namespace, cmdq, results, env, close: () => db.close() };
}

function makeCommand(
  id: string,
  cmd: RelayCommand["cmd"] = "state",
  args: Record<string, unknown> = {},
  at: number = T0,
): RelayCommand {
  return { id, cmd, args, at };
}

function rawRow(db: SqliteDatabase, id: string): Record<string, unknown> | undefined {
  return db.prepare("SELECT * FROM commands WHERE id = ?").get(id);
}

function rowCount(db: SqliteDatabase): number {
  try {
    return (db.prepare("SELECT COUNT(*) AS n FROM commands").get() as { n: number }).n;
  } catch (error) {
    // DO가 아직 한 번도 요청받지 않아 스키마가 없으면 행 0개로 본다.
    if (String(error).includes("no such table")) return 0;
    throw error;
  }
}

// ---- 1. CommandQueueDO 내부 op (SQLite) -------------------------------------

sqliteTest("DO 1단계 — 첫 요청에 마이그레이션 1·2·3을 적용하고 새 인스턴스·재요청에도 멱등", async (sqlite) => {
  const h = makeHarness(sqlite);
  try {
    const first = await doOp<{ command: unknown }>(h.instance, { op: "next", now: T0 });
    assert.equal(first.status, 200);
    assert.equal(first.body.command, null);

    const versions = () =>
      (h.db.prepare("SELECT version FROM schema_migrations ORDER BY version").all() as { version: number }[]).map(
        (row) => row.version,
      );
    assert.deepEqual(versions(), [1, 2, 3]);
    const tables = (
      h.db.prepare("SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name").all() as { name: string }[]
    ).map((row) => row.name);
    assert.deepEqual(tables, ["command_meta", "commands", "device_state", "schema_migrations"]);

    // 같은 DB를 쓰는 새 DO 인스턴스(콜드 스타트)도 마이그레이션을 다시 실행하지 않는다.
    const restarted = makeDoInstance(h.sql, {});
    const second = await doOp<{ command: unknown }>(restarted, { op: "next", now: T0 });
    assert.equal(second.status, 200);
    assert.deepEqual(versions(), [1, 2, 3]);
  } finally {
    h.close();
  }
});

sqliteTest("DO 1단계 — enqueue → next 왕복: args·issuedAt·expiresAt·attempt 보존, claimed 전이·lease·device_state", async (sqlite) => {
  const h = makeHarness(sqlite);
  try {
    const command: RelayCommand = {
      id: "c1",
      cmd: "open",
      args: { url: "https://example.com/play" },
      at: T0,
      issuedAt: T0 - 50,
      expiresAt: T0 + 60_000,
      attempt: 2,
    };
    const enqueued = await doOp(h.instance, { op: "enqueue", command, now: T0 });
    assert.deepEqual(enqueued.body, { ok: true });

    const next = await doOp<{ command: RelayCommand }>(h.instance, { op: "next", now: T0 + 1_000 });
    assert.deepEqual(next.body.command, {
      id: "c1",
      cmd: "open",
      args: { url: "https://example.com/play" },
      at: T0,
      issuedAt: T0 - 50,
      expiresAt: T0 + 60_000,
      attempt: 2,
    });

    const row = rawRow(h.db, "c1");
    assert.equal(row?.status, "claimed");
    assert.equal(row?.attempt_count, 1);
    assert.equal(row?.expires_at, T0 + 60_000, "expires_at = min(at+TTL, expiresAt)");
    assert.equal(row?.lease_until, T0 + 1_000 + NORMAL_LEASE_MS);
    assert.equal(row?.updated_at, T0 + 1_000);
    assert.deepEqual(JSON.parse(String(row?.payload)), { url: "https://example.com/play" });

    const device = await doOp<{ record: Record<string, unknown> }>(h.instance, { op: "get-device-state" });
    assert.equal(device.body.record?.state, "active");
    assert.equal(device.body.record?.last_command_id, "c1");
    assert.equal(device.body.record?.last_poll_at, T0 + 1_000);
  } finally {
    h.close();
  }
});

sqliteTest("DO 1단계 — FIFO: created_at(없으면 id) 오름차순으로 배달", async (sqlite) => {
  const h = makeHarness(sqlite);
  try {
    await doOp(h.instance, { op: "enqueue", command: makeCommand("c2", "state", {}, T0 + 20), now: T0 });
    await doOp(h.instance, { op: "enqueue", command: makeCommand("c1", "state", {}, T0 + 10), now: T0 });
    await doOp(h.instance, { op: "enqueue", command: makeCommand("c0", "state", {}, T0 + 10), now: T0 });
    const ids: string[] = [];
    for (let i = 0; i < 3; i += 1) {
      const next = await doOp<{ command: RelayCommand | null }>(h.instance, { op: "next", now: T0 + 100 + i });
      ids.push(next.body.command?.id ?? "null");
    }
    assert.deepEqual(ids, ["c0", "c1", "c2"]);
  } finally {
    h.close();
  }
});

sqliteTest("DO 1단계 — 중복 id·dedupe_key는 duplicate:true, 새 행 없음(행 쓰기 0)", async (sqlite) => {
  const h = makeHarness(sqlite);
  try {
    const command = makeCommand("dup-1");
    await doOp(h.instance, { op: "enqueue", command, now: T0 });
    h.sql.resetStats();
    const again = await doOp(h.instance, { op: "enqueue", command, now: T0 + 10 });
    assert.deepEqual(again.body, { ok: true, duplicate: true });
    assert.equal(h.sql.rowsWritten, 0, "중복 id는 쓰지 않는다");
    assert.equal(rowCount(h.db), 1);

    await doOp(h.instance, { op: "enqueue", command: makeCommand("job-a"), options: { dedupeKey: "same-job" }, now: T0 });
    h.sql.resetStats();
    const sameKey = await doOp(h.instance, {
      op: "enqueue",
      command: makeCommand("job-b"),
      options: { dedupeKey: "same-job" },
      now: T0,
    });
    assert.deepEqual(sameKey.body, { ok: true, duplicate: true });
    assert.equal(h.sql.rowsWritten, 0, "같은 dedupe_key는 쓰지 않는다");
    assert.equal(rowCount(h.db), 2);
  } finally {
    h.close();
  }
});

sqliteTest("DO 1단계 — 큐 상한 32건(만료분 제외) queue_full, TTL 지난 행은 자리를 차지 않는다", async (sqlite) => {
  const h = makeHarness(sqlite);
  try {
    for (let i = 0; i < 32; i += 1) {
      const out = await doOp(h.instance, { op: "enqueue", command: makeCommand(`fill-${i}`), now: T0 });
      assert.deepEqual(out.body, { ok: true });
    }
    const full = await doOp(h.instance, { op: "enqueue", command: makeCommand("overflow"), now: T0 });
    assert.deepEqual(full.body, { ok: false, reason: "queue_full" });

    // TTL 120초가 지난 뒤에는 모두 만료분이라 새 명령이 들어간다.
    const later = T0 + TTL_MS + 1;
    const afterExpiry = await doOp(h.instance, {
      op: "enqueue",
      command: makeCommand("fresh", "state", {}, later),
      now: later,
    });
    assert.deepEqual(afterExpiry.body, { ok: true });
  } finally {
    h.close();
  }
});

sqliteTest("DO 1단계 — 빈 폴링(/next)은 SQLite 행 쓰기 0회 (대기 없음·lease 유효 모두)", async (sqlite) => {
  const h = makeHarness(sqlite);
  try {
    // 첫 요청에서 스키마 마이그레이션이 끝난다.
    await doOp(h.instance, { op: "next", now: T0 });
    h.sql.resetStats();
    const empty = await doOp<{ command: RelayCommand | null }>(h.instance, { op: "next", now: T0 + 100 });
    assert.equal(empty.body.command, null);
    assert.equal(h.sql.rowsWritten, 0, "빈 폴링은 행 쓰기 0회여야 한다");

    // 명령 1건을 claim한 뒤 lease가 아직 살아 있는 동안의 폴링도 쓰기 0회.
    await doOp(h.instance, { op: "enqueue", command: makeCommand("c1"), now: T0 });
    await doOp(h.instance, { op: "next", now: T0 });
    h.sql.resetStats();
    const duringLease = await doOp<{ command: RelayCommand | null }>(h.instance, { op: "next", now: T0 + 10_000 });
    assert.equal(duringLease.body.command, null);
    assert.equal(h.sql.rowsWritten, 0);
  } finally {
    h.close();
  }
});

sqliteTest("DO 1단계 — queueLength는 읽기 전용(행 쓰기 0회)이고 만료분을 세지 않는다", async (sqlite) => {
  const h = makeHarness(sqlite);
  try {
    await doOp(h.instance, { op: "enqueue", command: makeCommand("a"), now: T0 });
    await doOp(h.instance, { op: "enqueue", command: makeCommand("b"), now: T0 });
    h.sql.resetStats();
    const length = await doOp<{ length: number }>(h.instance, { op: "queue-length", now: T0 + 1 });
    assert.equal(length.body.length, 2);
    assert.equal(h.sql.rowsWritten, 0);
    const expired = await doOp<{ length: number }>(h.instance, { op: "queue-length", now: T0 + TTL_MS });
    assert.equal(expired.body.length, 0);
    assert.equal(h.sql.rowsWritten, 0);
  } finally {
    h.close();
  }
});

sqliteTest("DO 1단계 — 만료 명령은 배달하지 않고 expired로 정리(expires_at <= now)", async (sqlite) => {
  const h = makeHarness(sqlite);
  try {
    const shortLived: RelayCommand = { ...makeCommand("e1"), expiresAt: T0 + 10_000 };
    await doOp(h.instance, { op: "enqueue", command: shortLived, now: T0 });
    const justBefore = await doOp<{ command: RelayCommand | null }>(h.instance, { op: "next", now: T0 + 9_999 });
    assert.equal(justBefore.body.command?.id, "e1");

    // 별도 명령으로 경계(expires_at == now) 확인
    await doOp(h.instance, { op: "enqueue", command: makeCommand("e2"), now: T0 });
    const atBoundary = await doOp<{ command: RelayCommand | null }>(h.instance, { op: "next", now: T0 + TTL_MS });
    assert.equal(atBoundary.body.command, null, "expires_at == now 인 명령은 배달하지 않는다");
    const row = rawRow(h.db, "e2");
    assert.equal(row?.status, "expired");
    assert.equal(row?.last_error, "expired");
    assert.equal(row?.lease_until, null);

    // 만료된 queued 행은 다음 폴링에서도 배달되지 않는다.
    const after = await doOp<{ command: RelayCommand | null }>(h.instance, { op: "next", now: T0 + TTL_MS + 1 });
    assert.equal(after.body.command, null);
  } finally {
    h.close();
  }
});

sqliteTest("DO 1단계 — lease 만료 회수: 재배달(최대 3회) 뒤 failed(lease_expired), 반복 배달 없음", async (sqlite) => {
  const h = makeHarness(sqlite, { ttlSeconds: "180" });
  try {
    await doOp(h.instance, { op: "enqueue", command: makeCommand("stuck"), now: T0 });

    const first = await doOp<{ command: RelayCommand | null }>(h.instance, { op: "next", now: T0 });
    assert.equal(first.body.command?.id, "stuck");
    assert.equal(rawRow(h.db, "stuck")?.attempt_count, 1);
    assert.equal(rawRow(h.db, "stuck")?.lease_until, T0 + NORMAL_LEASE_MS);

    // lease 만료 직후 폴링 — 같은 명령을 원자적으로 회수해 다시 claim한다(attempt_count 2).
    const second = await doOp<{ command: RelayCommand | null }>(h.instance, {
      op: "next",
      now: T0 + NORMAL_LEASE_MS,
    });
    assert.equal(second.body.command?.id, "stuck");
    assert.equal(rawRow(h.db, "stuck")?.attempt_count, 2);
    assert.equal(rawRow(h.db, "stuck")?.status, "claimed");

    const third = await doOp<{ command: RelayCommand | null }>(h.instance, {
      op: "next",
      now: T0 + NORMAL_LEASE_MS * 2,
    });
    assert.equal(third.body.command?.id, "stuck");
    assert.equal(rawRow(h.db, "stuck")?.attempt_count, MAX_DELIVERY_ATTEMPTS);

    // 3번째 lease까지 만료되면 실패로 닫고 더 배달하지 않는다.
    const exhausted = await doOp<{ command: RelayCommand | null }>(h.instance, {
      op: "next",
      now: T0 + NORMAL_LEASE_MS * 3,
    });
    assert.equal(exhausted.body.command, null);
    const row = rawRow(h.db, "stuck");
    assert.equal(row?.status, "failed");
    assert.equal(row?.last_error, "lease_expired");
    assert.equal(row?.lease_until, null);

    h.sql.resetStats();
    const afterFailed = await doOp<{ command: RelayCommand | null }>(h.instance, {
      op: "next",
      now: T0 + NORMAL_LEASE_MS * 4,
    });
    assert.equal(afterFailed.body.command, null);
    assert.equal(h.sql.rowsWritten, 0, "terminal 명령은 다시 건드리지 않는다");
  } finally {
    h.close();
  }
});

sqliteTest("DO 1단계 — upload_file은 lease 95초(일반 45초보다 길다)", async (sqlite) => {
  const h = makeHarness(sqlite);
  try {
    const upload: RelayCommand = {
      id: "up1",
      cmd: "upload_file",
      args: { file_id: "a".repeat(32), filename: "a.png", mime: "image/png" },
      at: T0,
    };
    await doOp(h.instance, { op: "enqueue", command: upload, now: T0 });
    await doOp(h.instance, { op: "next", now: T0 });
    assert.equal(rawRow(h.db, "up1")?.lease_until, T0 + UPLOAD_LEASE_MS);

    h.sql.resetStats();
    const during = await doOp<{ command: RelayCommand | null }>(h.instance, {
      op: "next",
      now: T0 + NORMAL_LEASE_MS + 1_000,
    });
    assert.equal(during.body.command, null, "일반 lease(45초) 시점에는 회수하지 않는다");
    assert.equal(h.sql.rowsWritten, 0);

    const afterUploadLease = await doOp<{ command: RelayCommand | null }>(h.instance, {
      op: "next",
      now: T0 + UPLOAD_LEASE_MS,
    });
    assert.equal(afterUploadLease.body.command?.id, "up1");
  } finally {
    h.close();
  }
});

sqliteTest("DO 1단계 — apply-result: claimed → success/failed, 중복 결과는 무시(쓰기 0), queued·모르는 id는 전이 없음", async (sqlite) => {
  const h = makeHarness(sqlite);
  try {
    await doOp(h.instance, { op: "enqueue", command: makeCommand("ok-1"), now: T0 });
    await doOp(h.instance, { op: "next", now: T0 });
    h.sql.resetStats();
    const okResult = await doOp<{ updated: boolean }>(h.instance, {
      op: "apply-result",
      id: "ok-1",
      ok: true,
      error: null,
      now: T0 + 500,
    });
    assert.equal(okResult.body.updated, true);
    assert.equal(h.sql.rowsWritten, 1);
    assert.equal(rawRow(h.db, "ok-1")?.status, "success");
    assert.equal(rawRow(h.db, "ok-1")?.lease_until, null);
    assert.equal(rawRow(h.db, "ok-1")?.last_error, null);

    h.sql.resetStats();
    const duplicate = await doOp<{ updated: boolean }>(h.instance, {
      op: "apply-result",
      id: "ok-1",
      ok: true,
      error: null,
      now: T0 + 600,
    });
    assert.equal(duplicate.body.updated, false);
    assert.equal(h.sql.rowsWritten, 0, "terminal 명령의 중복 결과는 쓰지 않는다");

    await doOp(h.instance, { op: "enqueue", command: makeCommand("fail-1"), now: T0 });
    await doOp(h.instance, { op: "next", now: T0 });
    const failed = await doOp<{ updated: boolean }>(h.instance, {
      op: "apply-result",
      id: "fail-1",
      ok: false,
      error: "boom",
      now: T0 + 700,
    });
    assert.equal(failed.body.updated, true);
    assert.equal(rawRow(h.db, "fail-1")?.status, "failed");
    assert.equal(rawRow(h.db, "fail-1")?.last_error, "boom");

    // queued 상태로 결과가 오면 전이표대로 건너뛰지 않는다.
    await doOp(h.instance, { op: "enqueue", command: makeCommand("queued-1"), now: T0 });
    const skipped = await doOp<{ updated: boolean }>(h.instance, {
      op: "apply-result",
      id: "queued-1",
      ok: true,
      error: null,
      now: T0 + 800,
    });
    assert.equal(skipped.body.updated, false);
    assert.equal(rawRow(h.db, "queued-1")?.status, "queued");

    h.sql.resetStats();
    const unknown = await doOp<{ updated: boolean }>(h.instance, {
      op: "apply-result",
      id: "missing",
      ok: true,
      error: null,
      now: T0 + 900,
    });
    assert.equal(unknown.body.updated, false);
    assert.equal(h.sql.rowsWritten, 0);
  } finally {
    h.close();
  }
});

sqliteTest("DO 1단계 — getCommand: 레코드 필드·payload args·만료 조회 정리, 없는 id는 null", async (sqlite) => {
  const h = makeHarness(sqlite);
  try {
    await doOp(h.instance, {
      op: "enqueue",
      command: { id: "g1", cmd: "type", args: { selector: "#q", text: "hi" }, at: T0 },
      now: T0,
    });
    const queued = await doOp<{ record: Record<string, unknown> | null }>(h.instance, {
      op: "get-command",
      id: "g1",
      now: T0 + 1,
    });
    assert.equal(queued.body.record?.status, "queued");
    assert.equal(queued.body.record?.command_type, "type");
    assert.deepEqual(queued.body.record?.payload, { selector: "#q", text: "hi" });
    assert.equal(queued.body.record?.dedupe_key, "g1");
    assert.equal(queued.body.record?.attempt_count, 0);
    assert.equal(queued.body.record?.lease_until, undefined);

    await doOp(h.instance, { op: "next", now: T0 + 2 });
    const claimed = await doOp<{ record: Record<string, unknown> | null }>(h.instance, {
      op: "get-command",
      id: "g1",
      now: T0 + 3,
    });
    assert.equal(claimed.body.record?.status, "claimed");
    assert.equal(claimed.body.record?.attempt_count, 1);
    assert.equal(claimed.body.record?.lease_until, T0 + 2 + NORMAL_LEASE_MS);

    // 조회 시점에 만료된 행은 expired로 정리해 돌려준다.
    await doOp(h.instance, { op: "enqueue", command: makeCommand("g2", "state", {}, T0 + 500), now: T0 + 500 });
    const expired = await doOp<{ record: Record<string, unknown> | null }>(h.instance, {
      op: "get-command",
      id: "g2",
      now: T0 + 500 + TTL_MS,
    });
    assert.equal(expired.body.record?.status, "expired");

    const missing = await doOp<{ record: unknown }>(h.instance, { op: "get-command", id: "nope", now: T0 });
    assert.equal(missing.body.record, null);
  } finally {
    h.close();
  }
});

sqliteTest("DO 1단계 — pause/resume: paused면 /next 204·enqueue queue_paused, resume 뒤 정상", async (sqlite) => {
  const h = makeHarness(sqlite);
  try {
    const initial = await doOp<{ record: unknown }>(h.instance, { op: "get-device-state" });
    assert.equal(initial.body.record, null);

    await doOp(h.instance, { op: "enqueue", command: makeCommand("p1"), now: T0 });
    const paused = await doOp(h.instance, { op: "pause", deviceId: "default", reason: "needs_login", now: T0 + 1 });
    assert.deepEqual(paused.body, { ok: true });

    const state = await doOp<{ record: Record<string, unknown> }>(h.instance, { op: "get-device-state" });
    assert.equal(state.body.record?.state, "paused");
    assert.equal(state.body.record?.paused_reason, "needs_login");

    h.sql.resetStats();
    const duringPause = await doOp<{ command: RelayCommand | null }>(h.instance, { op: "next", now: T0 + 2 });
    assert.equal(duringPause.body.command, null);
    assert.equal(h.sql.rowsWritten, 0, "paused 중 /next는 쓰지 않는다");

    const rejected = await doOp(h.instance, { op: "enqueue", command: makeCommand("p2"), now: T0 + 3 });
    assert.deepEqual(rejected.body, { ok: false, reason: "queue_paused" });

    const resumed = await doOp(h.instance, { op: "resume", deviceId: "default", now: T0 + 4 });
    assert.deepEqual(resumed.body, { ok: true });
    const afterResume = await doOp<{ command: RelayCommand | null }>(h.instance, { op: "next", now: T0 + 5 });
    assert.equal(afterResume.body.command?.id, "p1");
    const accepted = await doOp(h.instance, { op: "enqueue", command: makeCommand("p2"), now: T0 + 6 });
    assert.deepEqual(accepted.body, { ok: true });
  } finally {
    h.close();
  }
});

sqliteTest("DO 1단계 — 잘못된 내부 op·본문은 400, POST 외 메서드는 405", async (sqlite) => {
  const h = makeHarness(sqlite);
  try {
    const wrongMethod = await h.instance.fetch(
      new Request("https://command-queue-do.internal/op", {
        method: "GET",
      }),
    );
    assert.equal(wrongMethod.status, 405);

    const badJson = await h.instance.fetch(
      new Request("https://command-queue-do.internal/op", { method: "POST", body: "not-json" }),
    );
    assert.equal(badJson.status, 400);

    const unknownOp = await doOp(h.instance, { op: "nope" });
    assert.equal(unknownOp.status, 400);

    const invalidCommand = await doOp(h.instance, { op: "enqueue", command: { cmd: "state" } });
    assert.equal(invalidCommand.status, 400);
  } finally {
    h.close();
  }
});

sqliteTest("DO 1단계 — 같은 DO에 동시에 들어온 두 /op next는 한 건만 배달한다(직렬화)", async (sqlite) => {
  const h = makeHarness(sqlite);
  try {
    await doOp(h.instance, { op: "enqueue", command: makeCommand("only"), now: T0 });
    const [a, b] = await Promise.all([
      doOp<{ command: RelayCommand | null }>(h.instance, { op: "next", now: T0 + 1 }),
      doOp<{ command: RelayCommand | null }>(h.instance, { op: "next", now: T0 + 1 }),
    ]);
    const ids = [a.body.command?.id ?? null, b.body.command?.id ?? null].sort();
    assert.deepEqual(ids, [null, "only"]);
    assert.equal(rawRow(h.db, "only")?.attempt_count, 1, "두 번 claim되지 않는다");
  } finally {
    h.close();
  }
});

// ---- 2. DOCommandBackend ----------------------------------------------------

sqliteTest("DO 1단계 — DOCommandBackend: enqueue·takeNext·queueLength·getCommand·getDeviceState·readStatus 왕복", async (sqlite) => {
  const h = makeHarness(sqlite);
  try {
    const backend = new DOCommandBackend(h.env);
    assert.equal(backend.mode, "do");
    assert.equal(backend.hasBinding(), true);

    const now = Date.now();
    const command: RelayCommand = { id: "b1", cmd: "state", args: {}, at: now };
    assert.deepEqual(await backend.enqueueCommand(command), { ok: true });
    assert.equal(await backend.queueLength(now), 1);

    const taken = await backend.takeNextCommand(now + 10);
    assert.equal(taken?.id, "b1");
    assert.equal(taken?.cmd, "state");
    assert.deepEqual(taken?.args, {});

    const record = await backend.getCommand("b1", now + 20);
    assert.equal(record?.status, "claimed");
    assert.equal(record?.attempt_count, 1);
    const device = await backend.getDeviceState();
    assert.equal(device?.state, "active");
    assert.equal(device?.last_command_id, "b1");

    backend.recordPoll(now + 30, { returnedCommand: true, modeHint: "active", device: { screen: "VISIBLE" } });
    const status = await backend.readStatus(now + 40);
    assert.equal(status.queueLen, 0, "queueLen은 DO에서 읽는다");
    assert.equal(status.lastPollAt, now + 30);
    assert.equal(status.mode, "active");
    assert.equal(status.screen, "VISIBLE");
    assert.equal(status.volatile, true);
    assert.equal(h.cmdq.counts.get, 0, "/status·/next 관측은 KV queue 키를 읽지 않는다");
  } finally {
    h.close();
  }
});

sqliteTest("DO 1단계 — DOCommandBackend: saveResult는 KV에 결과를 쓰고 DO 상태를 success·failed로 옮긴다(중복 결과는 쓰기 0)", async (sqlite) => {
  const h = makeHarness(sqlite);
  try {
    const backend = new DOCommandBackend(h.env);
    const now = Date.now();
    await backend.enqueueCommand({ id: "r1", cmd: "open", args: { url: "https://example.com" }, at: now });
    await backend.takeNextCommand(now + 10);

    const result = {
      id: "r1",
      cmd: "open" as const,
      ok: true,
      data: { url: "https://example.com", title: "Example" },
      error: null,
      at: now + 500,
    };
    await backend.saveResult(result);
    assert.equal(rawRow(h.db, "r1")?.status, "success");
    assert.equal(h.results.counts.put, 1, "결과 본문은 KV RESULTS에 저장한다");

    const read = await backend.readResultWithSource("r1");
    assert.equal(read.result?.id, "r1");
    assert.equal(read.result?.ok, true);
    assert.ok(["memory", "edge", "kv"].includes(read.source ?? ""));

    // 같은 결과 재전송 — KV put 0회(해시 스킵) + DO 쓰기 0회(terminal).
    const putBefore = h.results.counts.put;
    h.sql.resetStats();
    await backend.saveResult({ ...result });
    assert.equal(h.results.counts.put, putBefore);
    assert.equal(h.sql.rowsWritten, 0);

    // 실패 결과는 failed + last_error
    await backend.enqueueCommand({ id: "r2", cmd: "state", args: {}, at: now });
    await backend.takeNextCommand(now + 20);
    await backend.saveResult({
      id: "r2",
      cmd: "state",
      ok: false,
      data: null,
      error: "boom",
      at: now + 600,
    });
    assert.equal(rawRow(h.db, "r2")?.status, "failed");
    assert.equal(rawRow(h.db, "r2")?.last_error, "boom");
    assert.equal((await backend.readResult("r2"))?.error, "boom");
  } finally {
    h.close();
  }
});

sqliteTest("DO 1단계 — DOCommandBackend: pauseQueue/resumeQueue가 DO device_state를 바꾸고 빈 폴링은 행 쓰기 0회", async (sqlite) => {
  const h = makeHarness(sqlite);
  try {
    const backend = new DOCommandBackend(h.env);
    const now = Date.now();
    await backend.enqueueCommand({ id: "q1", cmd: "state", args: {}, at: now });

    assert.deepEqual(await backend.pauseQueue("default", "needs_login"), { ok: true });
    assert.equal((await backend.getDeviceState())?.paused_reason, "needs_login");
    assert.equal(await backend.takeNextCommand(now + 1), null);
    assert.deepEqual(await backend.enqueueCommand({ id: "q2", cmd: "state", args: {}, at: now }), {
      ok: false,
      reason: "queue_paused",
    });

    assert.deepEqual(await backend.resumeQueue("default"), { ok: true });
    const taken = await backend.takeNextCommand(now + 2);
    assert.equal(taken?.id, "q1");

    h.sql.resetStats();
    assert.equal(await backend.takeNextCommand(now + 3), null);
    assert.equal(h.sql.rowsWritten, 0, "빈 폴링은 백엔드를 거쳐도 행 쓰기 0회");
  } finally {
    h.close();
  }
});

// ---- 3. factory 옵트인 게이트 -----------------------------------------------

test("DO 1단계 — factory 옵트인 게이트: 기본 KV, 바인딩 없음·허용 목록 밖은 KV 폴백, 통과 시 DO", () => {
  const namespace = makeDoNamespace(makeDoInstance(new TestSqlStorage({} as SqliteDatabase)));

  assert.deepEqual(resolveBackendSelection({}), {
    mode: "kv",
    effective: "kv",
    relayId: "default",
    reason: "kv_default",
  });
  assert.equal(resolveBackendSelection({ COMMAND_BACKEND: "nope" }).reason, "kv_default");
  assert.deepEqual(resolveBackendSelection({ COMMAND_BACKEND: "kv", COMMAND_DO: namespace }), {
    mode: "kv",
    effective: "kv",
    relayId: "default",
    reason: "kv_flag",
  });

  // 바인딩이 없으면 do/auto 모두 KV로 안전 폴백
  assert.equal(resolveBackendSelection({ COMMAND_BACKEND: "do" }).reason, "do_binding_missing");
  assert.equal(resolveBackendSelection({ COMMAND_BACKEND: "auto" }).reason, "do_binding_missing");

  assert.deepEqual(
    resolveBackendSelection({
      COMMAND_BACKEND: "auto",
      COMMAND_DO: namespace,
      RELAY_ID: "relay",
      DO_RELAY_ALLOWLIST: "relay",
    }),
    { mode: "auto", effective: "do", relayId: "relay", reason: "do_enabled" },
  );
  assert.deepEqual(
    resolveBackendSelection({
      COMMAND_BACKEND: "do",
      COMMAND_DO: namespace,
      RELAY_ID: "kkaba",
      DO_RELAY_ALLOWLIST: "relay",
    }),
    { mode: "do", effective: "kv", relayId: "kkaba", reason: "do_relay_not_allowlisted" },
  );

  // 허용 목록은 쉼표·공백·대소문자를 정규화한다.
  assert.equal(
    resolveBackendSelection({
      COMMAND_BACKEND: "auto",
      COMMAND_DO: namespace,
      RELAY_ID: " RELAY ",
      DO_RELAY_ALLOWLIST: " kkaba , Relay ",
    }).effective,
    "do",
  );
  // 빈 목록은 게이트 없음(기존 PR 3 동작 유지)
  assert.equal(isRelayAllowedForDo({ DO_RELAY_ALLOWLIST: "" }), true);
  assert.equal(isRelayAllowedForDo({ DO_RELAY_ALLOWLIST: " , " }), true);
  assert.equal(isRelayAllowedForDo({ DO_RELAY_ALLOWLIST: "relay" }), false, "RELAY_ID 기본값(default)이 목록에 없다");
  assert.equal(isRelayAllowedForDo({ DO_RELAY_ALLOWLIST: "relay", RELAY_ID: "relay" }), true);
  assert.equal(resolveRelayId({ RELAY_ID: "  " }), "default");
});

// ---- 4. Worker 통합 (기존 앱 API 그대로 + KV 롤백) ---------------------------

interface CallOptions {
  method?: string;
  token?: string | null;
  body?: unknown;
  path?: string;
}

function callWorker(env: WorkerEnv, options: CallOptions = {}): Promise<Response> {
  const { method = "GET", token = TOKEN, body, path = "/" } = options;
  const headers = new Headers();
  if (token !== null) headers.set("authorization", `Bearer ${token}`);
  let payload: string | undefined;
  if (body !== undefined) {
    payload = JSON.stringify(body);
    headers.set("content-type", "application/json");
  }
  return worker.fetch(new Request(`${BASE}${path}`, { method, headers, body: payload }), env);
}

sqliteTest("DO 1단계 Worker — /cmd→DO→/next 1회→/result→/result/:id→/status→/health 왕복이 기존 계약 그대로다", async (sqlite) => {
  const h = makeHarness(sqlite, { commandBackend: "auto", relayId: "relay", allowlist: "relay" });
  try {
    const env = h.env as unknown as WorkerEnv;
    const cmd = await callWorker(env, {
      method: "POST",
      path: "/cmd",
      body: { id: "w1", cmd: "state", args: {}, issuedAt: T0, attempt: 1 },
    });
    assert.equal(cmd.status, 202);
    const cmdBody = (await cmd.json()) as { ok: boolean; id: string; cmd: string; at: number };
    assert.equal(cmdBody.ok, true);
    assert.equal(cmdBody.id, "w1");
    assert.equal(cmdBody.cmd, "state");
    assert.equal(h.cmdq.keys().length, 0, "DO 모드에서는 KV queue 키를 쓰지 않는다");
    assert.equal(rowCount(h.db), 1);

    const next = await callWorker(env, { path: "/next?screen=VISIBLE&mode=active" });
    assert.equal(next.status, 200);
    const nextBody = (await next.json()) as { command: Record<string, unknown> };
    assert.equal(nextBody.command.id, "w1");
    assert.equal(nextBody.command.cmd, "state");
    assert.deepEqual(nextBody.command.args, {});
    assert.equal(nextBody.command.issuedAt, T0);
    assert.equal(nextBody.command.attempt, 1);
    assert.equal(typeof nextBody.command.pickedUpAt, "number");

    const second = await callWorker(env, { path: "/next" });
    assert.equal(second.status, 204, "같은 명령을 두 번 배달하지 않는다");

    const result = await callWorker(env, {
      method: "POST",
      path: "/result",
      body: { id: "w1", cmd: "state", ok: true, data: { title: "ok" }, error: null },
    });
    assert.equal(result.status, 201);
    assert.equal(rawRow(h.db, "w1")?.status, "success");

    const read = await callWorker(env, { path: "/result/w1" });
    assert.equal(read.status, 200);
    assert.ok(read.headers.get("x-result-source") !== null);
    const readBody = (await read.json()) as { id: string; ok: boolean; data: { title: string } };
    assert.equal(readBody.id, "w1");
    assert.equal(readBody.ok, true);
    assert.equal(readBody.data.title, "ok");

    const status = await callWorker(env, { path: "/status" });
    assert.equal(status.status, 200);
    const statusBody = (await status.json()) as Record<string, unknown>;
    assert.equal(statusBody.queueLen, 0);
    assert.equal(typeof statusBody.lastCommandFinishedAt, "number");
    assert.equal(typeof statusBody.lastPollAt, "number");
    assert.equal(statusBody.volatile, true);
    assert.equal(h.cmdq.counts.get, 0, "DO 모드 /status는 KV queue 키를 읽지 않는다");

    const health = await callWorker(env, { path: "/health" });
    const healthBody = (await health.json()) as Record<string, unknown>;
    assert.equal(healthBody.ok, true);
    assert.equal(healthBody.backend, "do");
    assert.equal(healthBody.backendReason, "do_enabled");
  } finally {
    h.close();
  }
});

sqliteTest("DO 1단계 Worker — 중복 /cmd(idempotency)·paused 409·/result 404 계약 유지", async (sqlite) => {
  const h = makeHarness(sqlite, { commandBackend: "auto" });
  try {
    const env = h.env as unknown as WorkerEnv;
    const body = { id: "d1", cmd: "state", args: {} };
    const first = await callWorker(env, { method: "POST", path: "/cmd", body });
    assert.equal(first.status, 202);
    const duplicate = await callWorker(env, { method: "POST", path: "/cmd", body });
    assert.equal(duplicate.status, 202);
    assert.equal(((await duplicate.json()) as { duplicate?: boolean }).duplicate, true);
    assert.equal(rowCount(h.db), 1);

    const missingResult = await callWorker(env, { path: "/result/missing" });
    assert.equal(missingResult.status, 404);
    assert.equal(missingResult.headers.get("retry-after"), "1");

    await doOp(h.instance, { op: "pause", deviceId: "default", reason: "needs_login", now: Date.now() });
    const paused = await callWorker(env, { method: "POST", path: "/cmd", body: { id: "d2", cmd: "state" } });
    assert.equal(paused.status, 409);
    assert.deepEqual(await paused.json(), { ok: false, error: "queue_paused" });
    assert.equal((await callWorker(env, { path: "/next" })).status, 204);
  } finally {
    h.close();
  }
});

sqliteTest("DO 1단계 Worker — KV 즉시 롤백: COMMAND_BACKEND=kv면 DO 바인딩이 있어도 KV 큐를 쓰고 DO 데이터는 보존된다", async (sqlite) => {
  const h = makeHarness(sqlite, { commandBackend: "auto" });
  try {
    const doEnv = h.env as unknown as WorkerEnv;
    const inDo = await callWorker(doEnv, { method: "POST", path: "/cmd", body: { id: "do-1", cmd: "state" } });
    assert.equal(inDo.status, 202);
    assert.equal(rowCount(h.db), 1);

    // 롤백: 같은 배포에서 변수만 kv로 바꾼다(바인딩·DO 데이터는 그대로).
    const kvEnv = { ...h.env, COMMAND_BACKEND: "kv" } as unknown as WorkerEnv;
    const inKv = await callWorker(kvEnv, { method: "POST", path: "/cmd", body: { id: "kv-1", cmd: "state" } });
    assert.equal(inKv.status, 202);
    const queue = JSON.parse(h.cmdq.entries.get(QUEUE_KEY)?.value ?? "[]") as { id: string }[];
    assert.deepEqual(queue.map((item) => item.id), ["kv-1"]);
    assert.equal(rowCount(h.db), 1, "KV 롤백은 DO 저장소를 건드리지 않는다");
    assert.equal(rawRow(h.db, "do-1")?.status, "queued");

    const next = await callWorker(kvEnv, { path: "/next" });
    assert.equal(next.status, 200);
    assert.equal(((await next.json()) as { command: { id: string } }).command.id, "kv-1");

    const health = await callWorker(kvEnv, { path: "/health" });
    const healthBody = (await health.json()) as Record<string, unknown>;
    assert.equal(healthBody.backend, "kv");
    assert.equal(healthBody.backendReason, "kv_flag");
  } finally {
    h.close();
  }
});

sqliteTest("DO 1단계 Worker — 잘못된 DO 설정(바인딩 없음·허용 목록 밖)은 기존 KV로 안전하게 남는다", async (sqlite) => {
  const missingBinding = makeHarness(sqlite, { commandBackend: "do", relayId: "relay", allowlist: "relay", withBinding: false });
  try {
    const env = missingBinding.env as unknown as WorkerEnv;
    const res = await callWorker(env, { method: "POST", path: "/cmd", body: { id: "fb-1", cmd: "state" } });
    assert.equal(res.status, 202);
    assert.ok(missingBinding.cmdq.entries.has(QUEUE_KEY), "KV 큐에 들어가야 한다");
    const health = (await (await callWorker(env, { path: "/health" })).json()) as Record<string, unknown>;
    assert.equal(health.backend, "kv");
    assert.equal(health.backendReason, "do_binding_missing");
  } finally {
    missingBinding.close();
  }

  const notAllowlisted = makeHarness(sqlite, {
    commandBackend: "auto",
    relayId: "kkaba",
    allowlist: "relay",
  });
  try {
    const env = notAllowlisted.env as unknown as WorkerEnv;
    const res = await callWorker(env, { method: "POST", path: "/cmd", body: { id: "fb-2", cmd: "state" } });
    assert.equal(res.status, 202);
    assert.ok(notAllowlisted.cmdq.entries.has(QUEUE_KEY));
    assert.equal(rowCount(notAllowlisted.db), 0, "허용 목록 밖 릴레이는 DO를 쓰지 않는다");
    const health = (await (await callWorker(env, { path: "/health" })).json()) as Record<string, unknown>;
    assert.equal(health.backend, "kv");
    assert.equal(health.backendReason, "do_relay_not_allowlisted");
  } finally {
    notAllowlisted.close();
  }
});

sqliteTest("DO 1단계 Worker — /upload·/file/:id(단발 소비)·401 계약은 DO 모드에서도 그대로다", async (sqlite) => {
  const h = makeHarness(sqlite, { commandBackend: "auto" });
  try {
    const env = h.env as unknown as WorkerEnv;
    const unauthorized = await callWorker(env, { method: "POST", path: "/upload", token: null, body: {} });
    assert.equal(unauthorized.status, 401);

    const upload = await callWorker(env, {
      method: "POST",
      path: "/upload",
      body: { filename: "shot.png", mime: "image/png", data: "aGVsbG8=" },
    });
    assert.equal(upload.status, 201);
    const uploaded = (await upload.json()) as { ok: boolean; file_id: string; filename: string };
    assert.equal(uploaded.ok, true);
    assert.equal(uploaded.filename, "shot.png");

    const file = await callWorker(env, { path: `/file/${uploaded.file_id}` });
    assert.equal(file.status, 200);
    const fileBody = (await file.json()) as { ok: boolean; data: string };
    assert.equal(fileBody.ok, true);
    assert.equal(fileBody.data, "aGVsbG8=");

    const consumed = await callWorker(env, { path: `/file/${uploaded.file_id}` });
    assert.equal(consumed.status, 404, "단발 소비 — 두 번째는 404");
    assert.equal(rowCount(h.db), 0, "업로드는 DO 명령 테이블을 쓰지 않는다");
  } finally {
    h.close();
  }
});

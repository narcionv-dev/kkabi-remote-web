/**
 * v0.9.0 PR 3 — DO 스키마·명령 백엔드 인터페이스 단위 테스트.
 *
 * 검증 범위:
 *   1. `do-schema.ts` — SQL 문법·컬럼·인덱스·마이그레이션 버전 순수 검증
 *   2. `types.ts` — 상태 전이표(`queued → claimed → running → success/failed/expired/cancelled`)
 *   3. `factory.ts` — `resolveBackendMode` 기본값 `kv`·`do`·`auto`·잘못된 값 폴백
 *   4. `kv-backend.ts` — 기존 `store.ts` KV 동작을 그대로 감싸는지(`list` 0회 포함)
 *   5. `do-backend.ts` — 미구현 메서드가 `not_implemented` 신호를 내는지
 *   6. (가능하면) Node 내장 `node:sqlite`로 실제 SQLite 실행 검증
 *
 * `node:sqlite`는 Node 22.5+에 내장돼 있고 이 환경(Node 22.24)에서는 플래그 없이 쓸 수 있다.
 * 다만 런타임에 없거나 차단된 환경에서도 테스트가 안정적으로 통과하도록, 내장 SQLite를
 * 동적으로 불러와 **없으면 해당 테스트만 skip**하고 순수 구조 검증 테스트는 항상 실행한다.
 */

import assert from "node:assert/strict";
import { test } from "node:test";

import {
  enqueueCommand,
  MAX_QUEUE_LENGTH,
  QUEUE_KEY,
  type Env,
} from "../src/store.ts";
import type { RelayCommand, RelayResult } from "../src/commands.ts";
import {
  canTransitionCommandStatus,
  COMMAND_STATUS_TRANSITIONS,
  COMMAND_STATUS_VALUES,
  DEFAULT_DEVICE_ID,
  isCommandStatus,
  isTerminalCommandStatus,
  TERMINAL_COMMAND_STATUSES,
  type CommandBackendEnv,
  type CommandStatus,
} from "../src/backend/types.ts";
import {
  COMMANDS_COLUMNS,
  DEVICE_STATE_COLUMNS,
  EXPECTED_INDEXES,
  INDEX_COMMANDS_DEDUPE_KEY,
  INDEX_COMMANDS_DEVICE_ID_CREATED_AT,
  INDEX_COMMANDS_STATUS_EXPIRES_AT,
  LATEST_SCHEMA_VERSION,
  SCHEMA_MIGRATIONS,
  SCHEMA_MIGRATIONS_COLUMNS,
  SCHEMA_MIGRATIONS_DDL,
  allSchemaStatements,
  latestSchemaVersion,
  parseCreateIndex,
  parseCreateTable,
  pendingMigrations,
  splitSqlStatements,
  validateSchemaDefinition,
  validateSchemaSql,
  type SchemaMigration,
} from "../src/backend/do-schema.ts";
import {
  DOCommandBackend,
  DoBindingUnavailableError,
  isDoBindingAvailable,
} from "../src/backend/do-backend.ts";
import { KVCommandBackend } from "../src/backend/kv-backend.ts";
import {
  createCommandBackend,
  resolveBackendMode,
  resolveEffectiveBackend,
} from "../src/backend/factory.ts";

const TOKEN = "test-token-0123456789abcdef";

// ---- 테스트용 최소 KV (list 없음 — 무료 한도 회피 검증) ---------------------

interface KvEntry {
  value: string;
  expiresAt: number | null;
}

class FakeKV {
  readonly entries = new Map<string, KvEntry>();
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
}

function makeKvEnv(): { env: Env; cmdq: FakeKV; results: FakeKV } {
  const cmdq = new FakeKV();
  const results = new FakeKV();
  const env = {
    CMDQ: cmdq as unknown as KVNamespace,
    RESULTS: results as unknown as KVNamespace,
    RELAY_TOKEN: TOKEN,
  } as Env;
  return { env, cmdq, results };
}

function makeCommand(id: string, cmd: RelayCommand["cmd"] = "state", args: Record<string, unknown> = {}): RelayCommand {
  // KV 큐의 TTL(기본 120초)은 `at` 기준이므로 현재 시각으로 만든다.
  return { id, cmd, args, at: Date.now() };
}

function makeResult(id: string, ok = true, cmd: RelayResult["cmd"] = "state"): RelayResult {
  return { id, cmd, ok, data: { ok }, error: ok ? null : "boom", at: 1_700_000_000_500 };
}

function fakeDoNamespace(): DurableObjectNamespace {
  const namespace = {
    idFromName: (name: string) => ({ __name: name }),
    get: (id: unknown) => ({ id }),
  };
  return namespace as unknown as DurableObjectNamespace;
}

// ---- 1. 스키마 정의·SQL 구조 검증 -------------------------------------------

test("v0.9.0 — DO 스키마 정의(테이블 4개·컬럼·인덱스 3개)가 검증을 통과한다", () => {
  const result = validateSchemaDefinition();
  assert.deepEqual(result.problems, []);
  assert.equal(result.ok, true);
  assert.equal(result.latestVersion, LATEST_SCHEMA_VERSION);
  assert.equal(LATEST_SCHEMA_VERSION, 3);

  assert.deepEqual([...result.tables].sort(), ["command_meta", "commands", "device_state", "schema_migrations"]);
  assert.deepEqual(
    result.indexes.map((index) => index.name).sort(),
    [INDEX_COMMANDS_DEVICE_ID_CREATED_AT, INDEX_COMMANDS_DEDUPE_KEY, INDEX_COMMANDS_STATUS_EXPIRES_AT].sort(),
  );
  assert.equal(latestSchemaVersion(), 3);
  assert.equal(latestSchemaVersion([]), 0);
});

test("v0.9.0 — commands·device_state·schema_migrations 컬럼이 지시서 스키마와 정확히 같다", () => {
  assert.deepEqual([...COMMANDS_COLUMNS], [
    "id",
    "device_id",
    "command_type",
    "payload",
    "status",
    "created_at",
    "updated_at",
    "expires_at",
    "attempt_count",
    "dedupe_key",
    "lease_until",
    "last_error",
  ]);
  assert.deepEqual([...DEVICE_STATE_COLUMNS], [
    "device_id",
    "state",
    "paused_reason",
    "last_poll_at",
    "last_command_id",
    "updated_at",
  ]);
  assert.deepEqual([...SCHEMA_MIGRATIONS_COLUMNS], ["version", "name", "applied_at"]);

  const commandsDdl = SCHEMA_MIGRATIONS[0].statements[0];
  const deviceDdl = SCHEMA_MIGRATIONS[1].statements[0];
  const parsedCommands = parseCreateTable(commandsDdl);
  const parsedDevice = parseCreateTable(deviceDdl);
  assert.ok(parsedCommands !== null);
  assert.ok(parsedDevice !== null);
  assert.equal(parsedCommands.table, "commands");
  assert.deepEqual(parsedCommands.columns, [...COMMANDS_COLUMNS]);
  assert.equal(parsedDevice.table, "device_state");
  assert.deepEqual(parsedDevice.columns, [...DEVICE_STATE_COLUMNS]);

  // 필수 인덱스 정의: (status, expires_at) · UNIQUE (dedupe_key) 부분 인덱스 · (device_id, created_at)
  const byName = new Map(EXPECTED_INDEXES.map((index) => [index.name, index]));
  assert.deepEqual(byName.get(INDEX_COMMANDS_STATUS_EXPIRES_AT)?.columns, ["status", "expires_at"]);
  assert.equal(byName.get(INDEX_COMMANDS_STATUS_EXPIRES_AT)?.unique, false);
  assert.deepEqual(byName.get(INDEX_COMMANDS_DEDUPE_KEY)?.columns, ["dedupe_key"]);
  assert.equal(byName.get(INDEX_COMMANDS_DEDUPE_KEY)?.unique, true);
  assert.equal(byName.get(INDEX_COMMANDS_DEDUPE_KEY)?.where, "dedupe_key IS NOT NULL");
  assert.deepEqual(byName.get(INDEX_COMMANDS_DEVICE_ID_CREATED_AT)?.columns, ["device_id", "created_at"]);

  for (const migration of SCHEMA_MIGRATIONS) {
    for (const statement of migration.statements) {
      assert.deepEqual(validateSchemaSql(statement), [], statement);
    }
  }
  assert.deepEqual(validateSchemaSql(SCHEMA_MIGRATIONS_DDL), []);
  assert.deepEqual(validateSchemaSql(SCHEMA_MIGRATIONS_DDL + ";"), []);

  // CREATE INDEX 파서가 인덱스 이름·테이블·컬럼·UNIQUE·WHERE를 읽는다.
  const parsedIndex = parseCreateIndex(
    `CREATE UNIQUE INDEX IF NOT EXISTS ${INDEX_COMMANDS_DEDUPE_KEY} ON commands (dedupe_key) WHERE dedupe_key IS NOT NULL`,
  );
  assert.deepEqual(parsedIndex, {
    name: INDEX_COMMANDS_DEDUPE_KEY,
    table: "commands",
    columns: ["dedupe_key"],
    unique: true,
    where: "dedupe_key IS NOT NULL",
  });
});

test("v0.9.0 — validateSchemaSql: 깨진 SQL·허용 밖 문장·중복 컬럼을 잡아낸다", () => {
  assert.deepEqual(validateSchemaSql(""), ["스키마 SQL이 비어 있습니다"]);
  assert.deepEqual(validateSchemaSql("   ;  ; "), ["스키마 SQL이 비어 있습니다"]);

  const unclosedParen = validateSchemaSql("CREATE TABLE t (a TEXT");
  assert.ok(unclosedParen.length > 0, "닫히지 않은 괄호를 잡아야 한다");

  const extraClose = validateSchemaSql("CREATE TABLE t (a TEXT))");
  assert.ok(extraClose.length > 0, "여는 괄호보다 많은 닫는 괄호를 잡아야 한다");

  const unclosedQuote = validateSchemaSql("CREATE TABLE t (a TEXT DEFAULT 'x)");
  assert.ok(unclosedQuote.length > 0, "닫히지 않은 따옴표를 잡아야 한다");

  const badType = validateSchemaSql("CREATE TABLE t (a VARCHAR(10))");
  assert.ok(badType.length > 0, "허용하지 않는 타입을 잡아야 한다");

  const missingType = validateSchemaSql("CREATE TABLE t (a TEXT, b)");
  assert.ok(missingType.length > 0, "타입 없는 컬럼을 잡아야 한다");

  const duplicateColumn = validateSchemaSql("CREATE TABLE t (a TEXT, a INTEGER)");
  assert.ok(duplicateColumn.some((problem) => problem.includes("중복")), "중복 컬럼을 잡아야 한다");

  const dropTable = validateSchemaSql("DROP TABLE commands");
  assert.ok(dropTable.some((problem) => problem.includes("허용하지 않는 문장")));

  const mixed = validateSchemaSql("CREATE TABLE t (a TEXT); DELETE FROM t");
  assert.ok(mixed.some((problem) => problem.includes("허용하지 않는 문장")));

  const insert = validateSchemaSql("INSERT INTO commands (id) VALUES ('a')");
  assert.ok(insert.some((problem) => problem.includes("허용하지 않는 문장")));

  assert.deepEqual(validateSchemaSql("CREATE TABLE t (a TEXT); CREATE INDEX i ON t (a)"), []);
});

test("v0.9.0 — splitSqlStatements: 따옴표 안 세미콜론·공백을 보존하고 문장을 나눈다", () => {
  const statements = splitSqlStatements(
    "CREATE TABLE a (x TEXT DEFAULT 'a;b');\nCREATE TABLE b (y TEXT);\n\n  CREATE INDEX i ON a (x);",
  );
  assert.equal(statements.length, 3);
  assert.ok(statements[0].includes("'a;b'"));
  assert.equal(statements[1], "CREATE TABLE b (y TEXT)");
  assert.equal(statements[2], "CREATE INDEX i ON a (x)");

  assert.deepEqual(splitSqlStatements(""), []);
  assert.deepEqual(splitSqlStatements(";;"), []);
});

test("v0.9.0 — validateSchemaDefinition: 컬럼·인덱스 누락과 잘못된 마이그레이션 버전을 잡아낸다", () => {
  const v1 = SCHEMA_MIGRATIONS[0];
  const v2 = SCHEMA_MIGRATIONS[1];

  // (a) dedupe_key 컬럼 누락
  const missingColumn: SchemaMigration[] = [
    {
      version: 1,
      name: "create_commands",
      statements: [v1.statements[0].replace("dedupe_key TEXT,", ""), ...v1.statements.slice(1)],
    },
    v2,
  ];
  const missingColumnResult = validateSchemaDefinition(missingColumn);
  assert.equal(missingColumnResult.ok, false);
  assert.ok(missingColumnResult.problems.some((problem) => problem.includes("commands.dedupe_key")));

  // (b) status·expires_at 인덱스 누락
  const missingIndex: SchemaMigration[] = [
    {
      version: 1,
      name: "create_commands",
      statements: v1.statements.filter((statement) => !statement.includes(INDEX_COMMANDS_STATUS_EXPIRES_AT)),
    },
    v2,
  ];
  const missingIndexResult = validateSchemaDefinition(missingIndex);
  assert.equal(missingIndexResult.ok, false);
  assert.ok(missingIndexResult.problems.some((problem) => problem.includes(INDEX_COMMANDS_STATUS_EXPIRES_AT)));

  // (c) dedupe_key 인덱스가 UNIQUE가 아님
  const notUnique: SchemaMigration[] = [
    {
      version: 1,
      name: "create_commands",
      statements: v1.statements.map((statement) => statement.replace("CREATE UNIQUE INDEX", "CREATE INDEX")),
    },
    v2,
  ];
  const notUniqueResult = validateSchemaDefinition(notUnique);
  assert.equal(notUniqueResult.ok, false);
  assert.ok(notUniqueResult.problems.some((problem) => problem.includes("unique")));

  // (d) 버전 역순·중복
  const outOfOrder: SchemaMigration[] = [v2, v1];
  const outOfOrderResult = validateSchemaDefinition(outOfOrder);
  assert.equal(outOfOrderResult.ok, false);
  assert.ok(outOfOrderResult.problems.some((problem) => problem.includes("엄격히 증가")));

  const duplicateVersion: SchemaMigration[] = [
    v1,
    { version: 1, name: "create_device_state", statements: v2.statements },
  ];
  const duplicateVersionResult = validateSchemaDefinition(duplicateVersion);
  assert.ok(duplicateVersionResult.problems.some((problem) => problem.includes("엄격히 증가") || problem.includes("중복")));

  // (e) 빈 마이그레이션·잘못된 이름
  const badMeta: SchemaMigration[] = [{ version: 1, name: "Bad Name", statements: [] }];
  const badMetaResult = validateSchemaDefinition(badMeta);
  assert.ok(badMetaResult.problems.some((problem) => problem.includes("이름")));
  assert.ok(badMetaResult.problems.some((problem) => problem.includes("비어 있습니다")));

  // (f) 정의되지 않은 테이블을 참조하는 인덱스
  const badIndex: SchemaMigration[] = [
    { version: 1, name: "bad_index", statements: ["CREATE INDEX idx_bad ON nope (a)"] },
  ];
  const badIndexResult = validateSchemaDefinition(badIndex);
  assert.ok(badIndexResult.problems.some((problem) => problem.includes("nope")));
  assert.equal(validateSchemaDefinition([], "").ok, false);
});

test("v0.9.0 — pendingMigrations: 적용된 버전을 건너뛰고 버전 오름차순으로 돌려준다", () => {
  assert.deepEqual(pendingMigrations([]).map((m) => m.version), [1, 2, 3]);
  assert.deepEqual(pendingMigrations([1]).map((m) => m.version), [2, 3]);
  assert.deepEqual(pendingMigrations([2]).map((m) => m.version), [1, 3]);
  assert.deepEqual(pendingMigrations([1, 2]).map((m) => m.version), [3]);
  assert.deepEqual(pendingMigrations([1, 2, 3]), []);
  assert.deepEqual(pendingMigrations(new Set([1, 2, 3, 99])), []);

  const statements = allSchemaStatements();
  assert.ok(statements[0].includes("schema_migrations"));
  assert.ok(statements.some((statement) => statement.includes("CREATE TABLE IF NOT EXISTS commands")));
  assert.ok(statements.some((statement) => statement.includes("CREATE TABLE IF NOT EXISTS device_state")));
  assert.ok(statements.some((statement) => statement.includes("CREATE TABLE IF NOT EXISTS command_meta")));
  assert.ok(statements.some((statement) => statement.includes(INDEX_COMMANDS_DEDUPE_KEY)));
});

// ---- 2. 상태 전이표 ----------------------------------------------------------

test("v0.9.0 — 상태 전이표: queued → claimed → running → success/failed, TTL expired·cancelled·lease 회수", () => {
  assert.deepEqual([...COMMAND_STATUS_VALUES], [
    "queued",
    "claimed",
    "running",
    "success",
    "failed",
    "expired",
    "cancelled",
  ]);

  // 기본 흐름
  assert.equal(canTransitionCommandStatus("queued", "claimed"), true);
  assert.equal(canTransitionCommandStatus("claimed", "running"), true);
  assert.equal(canTransitionCommandStatus("running", "success"), true);
  assert.equal(canTransitionCommandStatus("running", "failed"), true);
  // 기존 API 계약에는 실행 시작 보고가 없으므로 claimed에서 결과로 바로 갈 수 있다.
  assert.equal(canTransitionCommandStatus("claimed", "success"), true);
  assert.equal(canTransitionCommandStatus("claimed", "failed"), true);
  // lease 만료 회수(제한 재시도)
  assert.equal(canTransitionCommandStatus("claimed", "queued"), true);
  assert.equal(canTransitionCommandStatus("running", "queued"), true);
  // 만료·취소는 non-terminal 어디서나
  for (const status of ["queued", "claimed", "running"] as const) {
    assert.equal(canTransitionCommandStatus(status, "expired"), true, `${status} → expired`);
    assert.equal(canTransitionCommandStatus(status, "cancelled"), true, `${status} → cancelled`);
  }
  // 건너뛰기 금지
  assert.equal(canTransitionCommandStatus("queued", "running"), false);
  assert.equal(canTransitionCommandStatus("queued", "success"), false);
  assert.equal(canTransitionCommandStatus("queued", "failed"), false);
  assert.equal(canTransitionCommandStatus("queued", "queued"), false);

  // 최종 상태는 나가는 전이가 없다.
  for (const terminal of TERMINAL_COMMAND_STATUSES) {
    assert.equal(isTerminalCommandStatus(terminal), true);
    for (const target of COMMAND_STATUS_VALUES) {
      assert.equal(canTransitionCommandStatus(terminal, target), false, `${terminal} → ${target}`);
    }
    assert.deepEqual([...COMMAND_STATUS_TRANSITIONS[terminal]], []);
  }
  for (const status of ["queued", "claimed", "running"] as const) {
    assert.equal(isTerminalCommandStatus(status), false);
  }

  // 전이표의 모든 목적지는 유효한 상태이고 자기 자신으로는 전이하지 않는다.
  for (const from of COMMAND_STATUS_VALUES) {
    for (const to of COMMAND_STATUS_TRANSITIONS[from]) {
      assert.equal(isCommandStatus(to), true);
      assert.notEqual(from, to);
    }
  }
  assert.equal(isCommandStatus("queued"), true);
  assert.equal(isCommandStatus("done"), false);
  assert.equal(isCommandStatus(null), false);
  assert.equal(isCommandStatus(1), false);
});

// ---- 3. resolveBackendMode / factory ----------------------------------------

test("v0.9.0 — resolveBackendMode: 기본값 kv, do·auto 인식, 잘못된 값은 kv 폴백", () => {
  assert.equal(resolveBackendMode(undefined), "kv");
  assert.equal(resolveBackendMode(null), "kv");
  assert.equal(resolveBackendMode({}), "kv");
  assert.equal(resolveBackendMode({ COMMAND_BACKEND: "" }), "kv");
  assert.equal(resolveBackendMode({ COMMAND_BACKEND: "   " }), "kv");

  assert.equal(resolveBackendMode({ COMMAND_BACKEND: "kv" }), "kv");
  assert.equal(resolveBackendMode({ COMMAND_BACKEND: "do" }), "do");
  assert.equal(resolveBackendMode({ COMMAND_BACKEND: "auto" }), "auto");
  assert.equal(resolveBackendMode({ COMMAND_BACKEND: " DO " }), "do");
  assert.equal(resolveBackendMode({ COMMAND_BACKEND: "Auto" }), "auto");

  for (const bogus of ["durable", "sqlite", "kv2", "true", "1", "do-kv"]) {
    assert.equal(resolveBackendMode({ COMMAND_BACKEND: bogus }), "kv", `"${bogus}" → kv 폴백`);
  }
  assert.equal(resolveBackendMode({ COMMAND_BACKEND: 123 as unknown as string }), "kv");
});

test("v0.9.0 — createCommandBackend: 기본·auto(바인딩 없음)·잘못된 값은 KV, do·auto+바인딩은 DO 스텁", () => {
  const kvDefault = createCommandBackend({});
  assert.ok(kvDefault instanceof KVCommandBackend);
  assert.equal(kvDefault.mode, "kv");

  const kvExplicit = createCommandBackend({ COMMAND_BACKEND: "kv" });
  assert.ok(kvExplicit instanceof KVCommandBackend);

  const kvBogus = createCommandBackend({ COMMAND_BACKEND: "nope" });
  assert.ok(kvBogus instanceof KVCommandBackend);

  const kvAutoNoBinding = createCommandBackend({ COMMAND_BACKEND: "auto" });
  assert.ok(kvAutoNoBinding instanceof KVCommandBackend);

  // DO 1단계 안전 폴백: `do`여도 COMMAND_DO 바인딩이 없으면 KV로 남는다.
  const doNoBinding = createCommandBackend({ COMMAND_BACKEND: "do" });
  assert.ok(doNoBinding instanceof KVCommandBackend);

  const doBackend = createCommandBackend({ COMMAND_BACKEND: "do", COMMAND_DO: fakeDoNamespace() });
  assert.ok(doBackend instanceof DOCommandBackend);
  assert.equal(doBackend.mode, "do");

  const doAuto = createCommandBackend({
    COMMAND_BACKEND: "auto",
    COMMAND_DO: fakeDoNamespace(),
  });
  assert.ok(doAuto instanceof DOCommandBackend);

  // 허용 목록 게이트: RELAY_ID가 목록에 없으면 바인딩이 있어도 KV.
  const doNotAllowed = createCommandBackend({
    COMMAND_BACKEND: "auto",
    COMMAND_DO: fakeDoNamespace(),
    RELAY_ID: "kkaba",
    DO_RELAY_ALLOWLIST: "relay",
  });
  assert.ok(doNotAllowed instanceof KVCommandBackend);
  const doAllowed = createCommandBackend({
    COMMAND_BACKEND: "auto",
    COMMAND_DO: fakeDoNamespace(),
    RELAY_ID: "relay",
    DO_RELAY_ALLOWLIST: "relay",
  });
  assert.ok(doAllowed instanceof DOCommandBackend);

  assert.equal(resolveEffectiveBackend("kv", {}), "kv");
  assert.equal(resolveEffectiveBackend("do", {}), "kv");
  assert.equal(resolveEffectiveBackend("auto", {}), "kv");
  assert.equal(resolveEffectiveBackend("auto", { COMMAND_DO: fakeDoNamespace() }), "do");
  assert.equal(
    resolveEffectiveBackend("do", { COMMAND_DO: fakeDoNamespace(), RELAY_ID: "kkaba", DO_RELAY_ALLOWLIST: "relay" }),
    "kv",
  );

  assert.equal(isDoBindingAvailable(undefined), false);
  assert.equal(isDoBindingAvailable({}), false);
  assert.equal(isDoBindingAvailable({ COMMAND_DO: {} as DurableObjectNamespace }), false);
  assert.equal(isDoBindingAvailable({ COMMAND_DO: fakeDoNamespace() }), true);

  // 생성만으로는 저장소 호출 0회(KV get/put/list 없음).
  const env: CommandBackendEnv = { COMMAND_BACKEND: "kv", CMDQ: {} as KVNamespace, RESULTS: {} as KVNamespace };
  createCommandBackend(env);
});

// ---- 4. KVCommandBackend (기존 store.ts 호환 어댑터) ------------------------

test("v0.9.0 — KVCommandBackend: enqueueCommand는 기존 store.enqueueCommand와 같은 큐를 쓴다(동작 무변경)", async () => {
  const direct = makeKvEnv();
  const adapted = makeKvEnv();
  const command = makeCommand("eq1", "open", { url: "https://example.com" });

  await enqueueCommand(direct.env, command);
  const backend = new KVCommandBackend(adapted.env);
  assert.equal(backend.mode, "kv");
  assert.deepEqual(await backend.enqueueCommand(command), { ok: true });

  assert.equal(
    adapted.cmdq.entries.get(QUEUE_KEY)?.value,
    direct.cmdq.entries.get(QUEUE_KEY)?.value,
    "KV 큐 원문이 기존 함수와 같아야 한다",
  );
  assert.equal(adapted.cmdq.counts.list, 0);
  assert.equal(adapted.results.counts.list, 0);
});

test("v0.9.0 — KVCommandBackend: 큐 넣기·중복·꺼내기·길이·가득 참을 기존 KV 규칙 그대로 처리한다", async () => {
  const { env, cmdq, results } = makeKvEnv();
  const backend = new KVCommandBackend(env);

  const first = makeCommand("c1", "state");
  assert.deepEqual(await backend.enqueueCommand(first), { ok: true });
  // 같은 id 재요청 → duplicate:true, put 추가 0 (v0.7.1 idempotency)
  const putBeforeDuplicate = cmdq.counts.put;
  assert.deepEqual(await backend.enqueueCommand(first), { ok: true, duplicate: true });
  assert.equal(cmdq.counts.put, putBeforeDuplicate);

  assert.equal(await backend.queueLength(), 1);
  assert.equal(cmdq.counts.list, 0);

  const taken = await backend.takeNextCommand();
  assert.equal(taken?.id, "c1");
  assert.equal(taken?.cmd, "state");
  assert.deepEqual(taken?.args, {});
  assert.equal(await backend.queueLength(), 0);
  assert.equal(await backend.takeNextCommand(), null);

  // 상한 MAX_QUEUE_LENGTH(32) 초과 → queue_full
  for (let i = 0; i < MAX_QUEUE_LENGTH; i += 1) {
    const out = await backend.enqueueCommand(makeCommand(`fill-${i}`));
    assert.equal(out.ok, true);
  }
  const full = await backend.enqueueCommand(makeCommand("overflow"));
  assert.deepEqual(full, { ok: false, reason: "queue_full" });
  assert.equal(cmdq.counts.list, 0);
  assert.equal(results.counts.list, 0);
});

test("v0.9.0 — KVCommandBackend: 결과 저장·조회·관측·기기 상태는 기존 store.ts에 위임하고 pause/resume은 unsupported", async () => {
  const { env, cmdq, results } = makeKvEnv();
  const backend = new KVCommandBackend(env);

  const saved = makeResult("c1", true, "state");
  await backend.saveResult(saved);
  const read = await backend.readResult("c1");
  assert.equal(read?.id, "c1");
  assert.equal(read?.ok, true);
  const withSource = await backend.readResultWithSource("c1");
  assert.equal(withSource.result?.id, "c1");
  assert.ok(["memory", "edge", "kv"].includes(withSource.source ?? ""));

  // getCommand: KV에는 명령 행이 없으므로 결과에서 합성한 근사 레코드
  const record = await backend.getCommand("c1");
  assert.ok(record !== null);
  assert.equal(record.id, "c1");
  assert.equal(record.device_id, DEFAULT_DEVICE_ID);
  assert.equal(record.command_type, "state");
  assert.equal(record.status, "success");
  assert.deepEqual(record.payload, {});
  assert.equal(record.dedupe_key, null);
  assert.equal(record.attempt_count, 1);
  assert.equal(await backend.getCommand("missing"), null);

  const failed = makeResult("c2", false, "open");
  await backend.saveResult(failed);
  const failedRecord = await backend.getCommand("c2");
  assert.equal(failedRecord?.status, "failed");
  assert.equal(failedRecord?.command_type, "open");
  assert.equal(failedRecord?.last_error, "boom");

  // 관측: recordPoll/recordResult/readStatus — KV 쓰기 0회
  const putBefore = cmdq.counts.put + results.counts.put;
  const now = 1_700_000_001_000;
  backend.recordPoll(now, { returnedCommand: true, modeHint: "active", device: { screen: "VISIBLE" } });
  backend.recordResult(now + 50, { ok: true, device: { webview: "READY" } });
  const status = await backend.readStatus(now + 100);
  assert.equal(status.ok, true);
  assert.equal(status.service, "kkabi-remote-web-relay");
  assert.equal(status.lastPollAt, now);
  assert.equal(status.lastCommandFinishedAt, now + 50);
  assert.equal(status.mode, "active");
  assert.equal(status.screen, "VISIBLE");
  assert.equal(status.webview, "READY");
  assert.equal(cmdq.counts.put + results.counts.put, putBefore, "관측 경로는 KV put 0회");
  assert.equal(cmdq.counts.list, 0);

  // 기기 상태: KV 모드에는 device_state 행이 없으므로 항상 active, last_poll_at은 메모리 관측값
  const deviceState = await backend.getDeviceState();
  assert.equal(deviceState?.device_id, DEFAULT_DEVICE_ID);
  assert.equal(deviceState?.state, "active");
  assert.equal(deviceState?.paused_reason, null);
  assert.equal(deviceState?.last_poll_at, now);
  assert.equal(deviceState?.last_command_id, null);
  assert.equal(deviceState?.updated_at, now);
  assert.equal((await backend.getDeviceState("phone-2"))?.device_id, "phone-2");

  // needs_login pause/resume은 KV 쓰기를 늘리지 않기 위해 unsupported 신호
  assert.deepEqual(await backend.pauseQueue("default", "needs_login"), { ok: false, reason: "unsupported" });
  assert.deepEqual(await backend.resumeQueue("default"), { ok: false, reason: "unsupported" });
  assert.equal(cmdq.counts.put + results.counts.put, putBefore);
});

// ---- 5. DOCommandBackend (DO 1단계 구현 전 · 바인딩 없음 신호) -----------------

test("v0.9.0 — DOCommandBackend: COMMAND_DO 바인딩이 없으면 DO op는 DoBindingUnavailableError(code=do_binding_unavailable)", async () => {
  const backend = new DOCommandBackend({});
  assert.equal(backend.mode, "do");
  assert.equal(backend.schemaVersion, LATEST_SCHEMA_VERSION);
  assert.equal(backend.objectName, "default");
  assert.equal(backend.hasBinding(), false);

  const doCalls: Array<[string, () => Promise<unknown>]> = [
    ["enqueueCommand", () => backend.enqueueCommand(makeCommand("x"))],
    ["takeNextCommand", () => backend.takeNextCommand()],
    ["queueLength", () => backend.queueLength()],
    ["getCommand", () => backend.getCommand("x")],
    ["getDeviceState", () => backend.getDeviceState()],
    ["saveResult", () => backend.saveResult(makeResult("x"))],
    ["pauseQueue", () => backend.pauseQueue("default", "needs_login")],
    ["resumeQueue", () => backend.resumeQueue("default")],
  ];

  for (const [feature, call] of doCalls) {
    await assert.rejects(
      call,
      (error: unknown) => {
        assert.ok(error instanceof DoBindingUnavailableError, `${feature}: DoBindingUnavailableError`);
        assert.equal(error.code, "do_binding_unavailable");
        return true;
      },
      `${feature}는 바인딩 없음 신호를 내야 한다`,
    );
  }

  // 관측은 아이솔레이트 메모리만 쓰므로 바인딩 없이도 동작한다(저장소 호출 0회).
  assert.doesNotThrow(() => backend.recordPoll(1, { returnedCommand: false }));
  assert.doesNotThrow(() => backend.recordResult(2, { ok: true }));
  const status = await backend.readStatus(3);
  assert.equal(status.lastPollAt, 1);
  assert.equal(status.lastCommandFinishedAt, 2);
});

test("v0.9.0 — DOCommandBackend: 단일 DO 객체(기본 이름 default)와 COMMAND_DO 바인딩 감지", () => {
  const withoutBinding = new DOCommandBackend({});
  assert.equal(withoutBinding.hasBinding(), false);
  assert.equal(withoutBinding.resolveStub(), null);

  const namespace = fakeDoNamespace();
  const withBinding = new DOCommandBackend({ COMMAND_DO: namespace });
  assert.equal(withBinding.hasBinding(), true);
  const stub = withBinding.resolveStub() as unknown as { id: { __name: string } };
  assert.equal(stub.id.__name, "default");

  const custom = new DOCommandBackend({ COMMAND_DO: namespace }, { objectName: "commands" });
  assert.equal(custom.objectName, "commands");
  const customStub = custom.resolveStub() as unknown as { id: { __name: string } };
  assert.equal(customStub.id.__name, "commands");
});

// ---- 6. node:sqlite 실제 실행 검증 (내장 SQLite 없으면 skip) ----------------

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
    // 변수 지정자로 동적 import — @types/node에 node:sqlite 타입이 없어도 typecheck가 깨지지 않게.
    const specifier = "node:sqlite";
    const mod = (await import(specifier)) as Partial<SqliteModule>;
    return typeof mod.DatabaseSync === "function" ? (mod as SqliteModule) : null;
  } catch {
    return null;
  }
}

/** `schema_migrations`를 읽어 미적용 마이그레이션을 순서대로 실행한다(PR 4 실행부의 원형). */
function applyMigrations(db: SqliteDatabase, now = 1_700_000_000_000): number[] {
  db.exec(SCHEMA_MIGRATIONS_DDL);
  const applied = (db.prepare("SELECT version FROM schema_migrations ORDER BY version").all() as { version: number }[]).map(
    (row) => row.version,
  );
  const pending = pendingMigrations(applied);
  for (const migration of pending) {
    for (const statement of migration.statements) db.exec(statement);
    db.prepare("INSERT INTO schema_migrations (version, name, applied_at) VALUES (?, ?, ?)").run(
      migration.version,
      migration.name,
      now,
    );
  }
  return pending.map((migration) => migration.version);
}

test("v0.9.0 (sqlite) — 마이그레이션 적용·재적용이 안전하고 테이블·컬럼·기본값·제약이 스키마와 같다", async (t) => {
  const sqlite = await tryLoadSqlite();
  if (sqlite === null) {
    t.skip("node:sqlite 없음 — 순수 구조 검증 테스트로 대체");
    return;
  }
  const db = new sqlite.DatabaseSync(":memory:");
  try {
    assert.deepEqual(applyMigrations(db), [1, 2, 3]);
    assert.deepEqual(applyMigrations(db), [], "이미 적용한 마이그레이션은 다시 실행하지 않는다");
    assert.deepEqual(
      (db.prepare("SELECT version, name FROM schema_migrations ORDER BY version").all() as { version: number; name: string }[]).map(
        (row) => `${row.version}:${row.name}`,
      ),
      ["1:create_commands", "2:create_device_state", "3:create_command_meta"],
    );

    // 모든 스키마 문장은 IF NOT EXISTS라 두 번째 실행도 오류 없이 지나간다.
    for (const statement of allSchemaStatements()) db.exec(statement);

    const tables = (db.prepare("SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name").all() as { name: string }[]).map(
      (row) => row.name,
    );
    assert.deepEqual(tables, ["command_meta", "commands", "device_state", "schema_migrations"]);

    interface ColumnInfo {
      name: string;
      type: string;
      not_null: number;
      pk: number;
      dflt_value: string | null;
    }
    const commandColumns = db
      .prepare('SELECT name, type, "notnull" AS not_null, pk, dflt_value FROM pragma_table_info(\'commands\')')
      .all() as unknown as ColumnInfo[];
    assert.deepEqual(commandColumns.map((column) => column.name), [...COMMANDS_COLUMNS]);
    const commandByName = new Map(commandColumns.map((column) => [column.name, column]));
    assert.equal(commandByName.get("id")?.type, "TEXT");
    assert.equal(commandByName.get("id")?.pk, 1);
    for (const required of [
      "device_id",
      "command_type",
      "payload",
      "status",
      "created_at",
      "updated_at",
      "expires_at",
      "attempt_count",
    ]) {
      assert.equal(commandByName.get(required)?.not_null, 1, `commands.${required} NOT NULL`);
    }
    for (const nullable of ["dedupe_key", "lease_until", "last_error"]) {
      assert.equal(commandByName.get(nullable)?.not_null, 0, `commands.${nullable} NULL 허용`);
    }
    assert.equal(commandByName.get("device_id")?.dflt_value, "'default'");
    assert.equal(commandByName.get("payload")?.dflt_value, "'{}'");
    assert.equal(commandByName.get("status")?.dflt_value, "'queued'");
    assert.equal(commandByName.get("attempt_count")?.dflt_value, "0");

    const deviceColumns = db
      .prepare('SELECT name, type, "notnull" AS not_null, pk, dflt_value FROM pragma_table_info(\'device_state\')')
      .all() as unknown as ColumnInfo[];
    assert.deepEqual(deviceColumns.map((column) => column.name), [...DEVICE_STATE_COLUMNS]);
    const deviceByName = new Map(deviceColumns.map((column) => [column.name, column]));
    assert.equal(deviceByName.get("device_id")?.pk, 1);
    assert.equal(deviceByName.get("state")?.not_null, 1);
    assert.equal(deviceByName.get("state")?.dflt_value, "'active'");
    assert.equal(deviceByName.get("updated_at")?.not_null, 1);
    assert.equal(deviceByName.get("paused_reason")?.not_null, 0);
    assert.equal(deviceByName.get("last_poll_at")?.not_null, 0);

    const migrationColumns = db
      .prepare('SELECT name FROM pragma_table_info(\'schema_migrations\')')
      .all() as { name: string }[];
    assert.deepEqual(
      migrationColumns.map((column) => column.name),
      [...SCHEMA_MIGRATIONS_COLUMNS],
    );

    // 기본값이 실제로 채워진다.
    db.prepare(
      "INSERT INTO commands (id, command_type, created_at, updated_at, expires_at) VALUES (?, ?, ?, ?, ?)",
    ).run("c-default", "state", 10, 10, 1000);
    const row = db.prepare("SELECT * FROM commands WHERE id = ?").get("c-default") as Record<string, unknown>;
    assert.equal(row.device_id, "default");
    assert.equal(row.payload, "{}");
    assert.equal(row.status, "queued");
    assert.equal(row.attempt_count, 0);
    assert.equal(row.dedupe_key, null);
    assert.equal(row.lease_until, null);
    assert.equal(row.last_error, null);

    // CHECK 제약: 알 수 없는 상태·음수 attempt_count·알 수 없는 device_state.state 거부
    assert.throws(() =>
      db
        .prepare("INSERT INTO commands (id, command_type, status, created_at, updated_at, expires_at) VALUES (?, ?, ?, ?, ?, ?)")
        .run("c-bad-status", "state", "bogus", 10, 10, 1000),
    );
    assert.throws(() =>
      db
        .prepare(
          "INSERT INTO commands (id, command_type, created_at, updated_at, expires_at, attempt_count) VALUES (?, ?, ?, ?, ?, ?)",
        )
        .run("c-bad-attempt", "state", 10, 10, 1000, -1),
    );
    assert.throws(() =>
      db.prepare("INSERT INTO device_state (device_id, state, updated_at) VALUES (?, ?, ?)").run("d1", "sleeping", 10),
    );
    db.prepare("INSERT INTO device_state (device_id, updated_at) VALUES (?, ?)").run("d1", 10);
    const deviceRow = db.prepare("SELECT * FROM device_state WHERE device_id = ?").get("d1") as Record<string, unknown>;
    assert.equal(deviceRow.state, "active");
    assert.equal(deviceRow.paused_reason, null);
    assert.equal(deviceRow.last_poll_at, null);
    assert.equal(deviceRow.last_command_id, null);
  } finally {
    db.close();
  }
});

test("v0.9.0 (sqlite) — 인덱스 3개가 정의대로 만들어진다: status+expires_at, UNIQUE dedupe_key(부분), device_id+created_at", async (t) => {
  const sqlite = await tryLoadSqlite();
  if (sqlite === null) {
    t.skip("node:sqlite 없음 — 순수 구조 검증 테스트로 대체");
    return;
  }
  const db = new sqlite.DatabaseSync(":memory:");
  try {
    for (const statement of allSchemaStatements()) db.exec(statement);

    const indexList = db
      .prepare('SELECT name, "unique" AS is_unique, partial, origin FROM pragma_index_list(\'commands\')')
      .all() as { name: string; is_unique: number; partial: number; origin: string }[];
    const byName = new Map(indexList.map((row) => [row.name, row]));

    for (const expected of EXPECTED_INDEXES) {
      const row = byName.get(expected.name);
      assert.ok(row !== undefined, `인덱스 ${expected.name}이(가) 있어야 한다`);
      assert.equal(row.is_unique, expected.unique ? 1 : 0, `${expected.name} unique`);
      assert.equal(row.partial, expected.where !== null ? 1 : 0, `${expected.name} partial`);
      const columns = (
        db.prepare("SELECT seqno, name FROM pragma_index_info(?) ORDER BY seqno").all(expected.name) as {
          seqno: number;
          name: string;
        }[]
      ).map((column) => column.name);
      assert.deepEqual(columns, [...expected.columns], `${expected.name} 컬럼 순서`);
    }

    // UNIQUE 부분 인덱스: NULL이 아닌 dedupe_key는 중복 불가, NULL은 여러 행 허용
    const insert = db.prepare(
      "INSERT INTO commands (id, command_type, created_at, updated_at, expires_at, dedupe_key) VALUES (?, ?, ?, ?, ?, ?)",
    );
    insert.run("d1", "state", 1, 1, 1000, "key-1");
    assert.throws(() => insert.run("d2", "state", 2, 2, 1000, "key-1"), "같은 dedupe_key는 UNIQUE 위반");
    insert.run("d3", "state", 3, 3, 1000, null);
    insert.run("d4", "state", 4, 4, 1000, null);
    assert.equal(
      (db.prepare("SELECT COUNT(*) AS n FROM commands WHERE dedupe_key IS NULL").get() as { n: number }).n,
      2,
    );
  } finally {
    db.close();
  }
});

test("v0.9.0 (sqlite) — 큐 조회 패턴이 인덱스를 타고 상태 전이·TTL·lease·payload JSON이 스키마 위에서 동작한다", async (t) => {
  const sqlite = await tryLoadSqlite();
  if (sqlite === null) {
    t.skip("node:sqlite 없음 — 순수 구조 검증 테스트로 대체");
    return;
  }
  const db = new sqlite.DatabaseSync(":memory:");
  try {
    for (const statement of allSchemaStatements()) db.exec(statement);

    // 쿼리 플랜: 대기 명령 조회는 (status, expires_at), 중복 검사는 dedupe_key, 기기별 목록은 (device_id, created_at)
    const planOf = (sql: string, ...params: unknown[]): string =>
      (db.prepare(`EXPLAIN QUERY PLAN ${sql}`).all(...params) as { detail: string }[])
        .map((row) => row.detail)
        .join(" | ");

    const queuePlan = planOf(
      "SELECT id FROM commands WHERE status = 'queued' AND expires_at > ? ORDER BY created_at",
      1000,
    );
    assert.ok(queuePlan.includes(INDEX_COMMANDS_STATUS_EXPIRES_AT), `대기 명령 플랜: ${queuePlan}`);

    const dedupePlan = planOf("SELECT id FROM commands WHERE dedupe_key = ?", "key-1");
    assert.ok(dedupePlan.includes(INDEX_COMMANDS_DEDUPE_KEY), `중복 검사 플랜: ${dedupePlan}`);

    const devicePlan = planOf("SELECT id FROM commands WHERE device_id = ? ORDER BY created_at", "default");
    assert.ok(devicePlan.includes(INDEX_COMMANDS_DEVICE_ID_CREATED_AT), `기기별 플랜: ${devicePlan}`);

    // 대기 명령 INSERT — payload는 기존 RelayCommand.args JSON
    const insert = db.prepare(
      `INSERT INTO commands (id, device_id, command_type, payload, status, created_at, updated_at, expires_at, dedupe_key)
       VALUES (?, ?, ?, ?, 'queued', ?, ?, ?, ?)`,
    );
    insert.run("c1", "default", "open", JSON.stringify({ url: "https://example.com" }), 100, 100, 5000, "c1");
    insert.run("c2", "default", "state", "{}", 200, 200, 6000, "c2");
    insert.run("c3", "default", "state", "{}", 300, 300, 400, "c3"); // 이미 만료

    const liveBefore = db
      .prepare("SELECT id FROM commands WHERE status = 'queued' AND expires_at > ? ORDER BY created_at")
      .all(1000) as { id: string }[];
    assert.deepEqual(
      liveBefore.map((row) => row.id),
      ["c1", "c2"],
    );

    // payload JSON 왕복
    const c1 = db.prepare("SELECT payload FROM commands WHERE id = ?").get("c1") as { payload: string };
    assert.deepEqual(JSON.parse(c1.payload), { url: "https://example.com" });

    // 상태 전이: queued → claimed(lease) → running → success — 전이표와 같은 순서만 허용
    const statusOf = (id: string): CommandStatus =>
      (db.prepare("SELECT status FROM commands WHERE id = ?").get(id) as { status: CommandStatus }).status;
    const updateStatus = db.prepare("UPDATE commands SET status = ?, updated_at = ? WHERE id = ?");
    assert.equal(canTransitionCommandStatus(statusOf("c1"), "claimed"), true);
    db.prepare("UPDATE commands SET status = 'claimed', updated_at = ?, lease_until = ?, attempt_count = attempt_count + 1 WHERE id = ?").run(
      150,
      5000,
      "c1",
    );
    const claimed = db.prepare("SELECT status, lease_until, attempt_count FROM commands WHERE id = ?").get("c1") as {
      status: string;
      lease_until: number;
      attempt_count: number;
    };
    assert.equal(claimed.status, "claimed");
    assert.equal(claimed.lease_until, 5000);
    assert.equal(claimed.attempt_count, 1);

    assert.equal(canTransitionCommandStatus(statusOf("c1"), "running"), true);
    updateStatus.run("running", 200, "c1");
    assert.equal(canTransitionCommandStatus(statusOf("c1"), "success"), true);
    db.prepare("UPDATE commands SET status = 'success', updated_at = ?, lease_until = NULL WHERE id = ?").run(250, "c1");
    assert.equal(statusOf("c1"), "success");

    // lease 기반 stuck 명령 회수: claimed·running 중 lease가 지난 행을 queued로 되돌리고 attempt_count 증가
    db.prepare("INSERT INTO commands (id, command_type, created_at, updated_at, expires_at, status, lease_until) VALUES (?, ?, ?, ?, ?, ?, ?)").run(
      "c4",
      "state",
      300,
      300,
      9000,
      "claimed",
      2000,
    );
    db.prepare(
      "UPDATE commands SET status = 'queued', lease_until = NULL, attempt_count = attempt_count + 1, updated_at = ? WHERE status IN ('claimed','running') AND lease_until IS NOT NULL AND lease_until <= ?",
    ).run(3000, 3000);
    const recovered = db.prepare("SELECT status, lease_until, attempt_count FROM commands WHERE id = ?").get("c4") as {
      status: string;
      lease_until: number | null;
      attempt_count: number;
    };
    assert.equal(recovered.status, "queued");
    assert.equal(recovered.lease_until, null);
    assert.equal(recovered.attempt_count, 1);

    // TTL 지난 대기 명령은 expired로 정리 대상
    db.prepare("UPDATE commands SET status = 'expired', updated_at = ? WHERE status IN ('queued','claimed','running') AND expires_at <= ?").run(
      1000,
      1000,
    );
    assert.equal(statusOf("c3"), "expired");
    assert.equal(statusOf("c2"), "queued");

    // needs_login pause: device_state 한 행으로 표현
    db.prepare(
      "INSERT INTO device_state (device_id, state, paused_reason, last_poll_at, last_command_id, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
    ).run("default", "paused", "needs_login", 1234, "c1", 1234);
    const paused = db.prepare("SELECT state, paused_reason, last_command_id FROM device_state WHERE device_id = ?").get("default") as {
      state: string;
      paused_reason: string;
      last_command_id: string;
    };
    assert.equal(paused.state, "paused");
    assert.equal(paused.paused_reason, "needs_login");
    assert.equal(paused.last_command_id, "c1");
  } finally {
    db.close();
  }
});

/**
 * SQLite Durable Object 스키마와 마이그레이션 (v0.9.0 PR 3).
 *
 * 초기 전제: **단일 DO 객체 1개**(`SINGLE_DO_OBJECT_NAME = "default"`).
 * 모든 명령과 기기 상태가 그 객체의 SQLite 저장소 한 곳에 들어간다.
 * 다중 기기는 같은 `commands`·`device_state` 테이블의 `device_id` 행으로 확장한다.
 *
 * 테이블
 *   - `commands`: 명령 1건 = 행 1개. 상태·TTL·lease·시도 횟수·중복 방지 키.
 *   - `device_state`: 기기 1대 = 행 1개. active/paused, pause 사유, 마지막 폴링·명령.
 *   - `command_meta` (v3, DO 1단계): 명령의 선택 에코 필드(`issuedAt`·`expiresAt`·`attempt`) 보존.
 *     v0.7.0 `RelayCommand`의 선택 필드를 기존 계약 그대로 돌려주기 위한 append-only 마이그레이션이다.
 *   - `schema_migrations`: 적용한 스키마 버전 기록(부트스트랩 DDL + 버전별 마이그레이션).
 *
 * 이 파일은 Cloudflare 런타임에 의존하지 않는 **순수 모듈**이다.
 * PR 4의 `CommandQueueDO`가 이 상수를 그대로 `ctx.storage.sql.exec(...)`에 넘겨 실행하고,
 * 이 파일의 순수 검증 함수가 SQL 문법·컬럼·인덱스·마이그레이션 순서를 검사한다.
 */

export const SCHEMA_MIGRATIONS_TABLE = "schema_migrations";
export const COMMANDS_TABLE = "commands";
export const DEVICE_STATE_TABLE = "device_state";
export const COMMAND_META_TABLE = "command_meta";

/** `commands` 테이블의 전체 컬럼(순서 고정). */
export const COMMANDS_COLUMNS = [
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
] as const;
export type CommandsColumn = (typeof COMMANDS_COLUMNS)[number];

/** `device_state` 테이블의 전체 컬럼(순서 고정). */
export const DEVICE_STATE_COLUMNS = [
  "device_id",
  "state",
  "paused_reason",
  "last_poll_at",
  "last_command_id",
  "updated_at",
] as const;
export type DeviceStateColumn = (typeof DEVICE_STATE_COLUMNS)[number];

/** `schema_migrations` 테이블의 전체 컬럼. */
export const SCHEMA_MIGRATIONS_COLUMNS = ["version", "name", "applied_at"] as const;

/** v3 `command_meta` 테이블의 전체 컬럼 — 명령 1건의 선택 에코 필드(`issuedAt`·`expiresAt`·`attempt`). */
export const COMMAND_META_COLUMNS = ["command_id", "issued_at", "expires_at", "attempt"] as const;

/** 인덱스 이름 — DDL·코드·테스트에서 같은 상수를 쓴다. */
export const INDEX_COMMANDS_STATUS_EXPIRES_AT = "idx_commands_status_expires_at";
export const INDEX_COMMANDS_DEDUPE_KEY = "idx_commands_dedupe_key";
export const INDEX_COMMANDS_DEVICE_ID_CREATED_AT = "idx_commands_device_id_created_at";

export interface SchemaMigration {
  readonly version: number;
  readonly name: string;
  readonly statements: readonly string[];
}

/**
 * 스키마 버전 기록 테이블 — 모든 마이그레이션 전에 먼저 만든다(부트스트랩 DDL).
 * DO 코드는 이 테이블을 읽어 아직 적용되지 않은 버전만 순서대로 실행하고,
 * 버전마다 `(version, name, applied_at)` 행을 하나 남긴다.
 */
export const SCHEMA_MIGRATIONS_DDL = `CREATE TABLE IF NOT EXISTS schema_migrations (
  version INTEGER PRIMARY KEY,
  name TEXT NOT NULL,
  applied_at INTEGER NOT NULL
)`;

/**
 * 버전별 마이그레이션(오름차순, 성공 후 버전 변경 금지 — 새 버전을 덧붙인다).
 *
 * v1 `create_commands`:
 *   - `payload`: JSON 객체 문자열(`'{}'` 기본값). 기존 `RelayCommand.args` 직렬화.
 *   - `status`: `COMMAND_STATUS_VALUES` 7종만 CHECK로 허용.
 *   - `dedupe_key`: 같은 요청이 두 번 들어와도 한 번만 실행되게 하는 키. NULL 허용,
 *     NULL이 아닌 값만 UNIQUE(부분 인덱스) — `WHERE dedupe_key IS NOT NULL`.
 *   - `attempt_count`: 배달 재시도 횟수(0부터). 최종 실패 판정은 PR 5 정책.
 *   - `lease_until`: claim 뒤 기기가 결과를 보내야 하는 기한(epoch ms). NULL 허용.
 *   - `last_error`: 마지막 실패·만료 사유(짧은 문자열). NULL 허용.
 * v2 `create_device_state`:
 *   - `state`: `active` | `paused`만 CHECK로 허용.
 *   - `paused_reason`: `needs_login` | `manual` | NULL.
 *   - `last_poll_at`: 마지막 폴링 관측(매 폴링 쓰기 금지 — 상태 전이·스로틀 때만).
 *   - `last_command_id`: 마지막으로 꺼내 준 명령 id.
 */
export const SCHEMA_MIGRATIONS: readonly SchemaMigration[] = Object.freeze([
  Object.freeze({
    version: 1,
    name: "create_commands",
    statements: Object.freeze([
      `CREATE TABLE IF NOT EXISTS commands (
  id TEXT PRIMARY KEY,
  device_id TEXT NOT NULL DEFAULT 'default',
  command_type TEXT NOT NULL,
  payload TEXT NOT NULL DEFAULT '{}',
  status TEXT NOT NULL DEFAULT 'queued'
    CHECK (status IN ('queued','claimed','running','success','failed','expired','cancelled')),
  created_at INTEGER NOT NULL,
  updated_at INTEGER NOT NULL,
  expires_at INTEGER NOT NULL,
  attempt_count INTEGER NOT NULL DEFAULT 0 CHECK (attempt_count >= 0),
  dedupe_key TEXT,
  lease_until INTEGER,
  last_error TEXT
)`,
      `CREATE INDEX IF NOT EXISTS idx_commands_status_expires_at ON commands (status, expires_at)`,
      `CREATE UNIQUE INDEX IF NOT EXISTS idx_commands_dedupe_key ON commands (dedupe_key) WHERE dedupe_key IS NOT NULL`,
      `CREATE INDEX IF NOT EXISTS idx_commands_device_id_created_at ON commands (device_id, created_at)`,
    ]),
  }),
  Object.freeze({
    version: 2,
    name: "create_device_state",
    statements: Object.freeze([
      `CREATE TABLE IF NOT EXISTS device_state (
  device_id TEXT PRIMARY KEY,
  state TEXT NOT NULL DEFAULT 'active' CHECK (state IN ('active','paused')),
  paused_reason TEXT,
  last_poll_at INTEGER,
  last_command_id TEXT,
  updated_at INTEGER NOT NULL
)`,
    ]),
  }),
  Object.freeze({
    version: 3,
    name: "create_command_meta",
    statements: Object.freeze([
      `CREATE TABLE IF NOT EXISTS command_meta (
  command_id TEXT PRIMARY KEY,
  issued_at INTEGER,
  expires_at INTEGER,
  attempt INTEGER
)`,
    ]),
  }),
]);

/** 필수 인덱스 정의 — validateSchemaDefinition이 DDL과 대조한다. */
export interface ExpectedIndex {
  readonly name: string;
  readonly table: string;
  readonly columns: readonly string[];
  readonly unique: boolean;
  /** 부분 인덱스 조건(정규화된 공백). 없으면 null. */
  readonly where: string | null;
}

export const EXPECTED_INDEXES: readonly ExpectedIndex[] = Object.freeze([
  Object.freeze({
    name: INDEX_COMMANDS_STATUS_EXPIRES_AT,
    table: COMMANDS_TABLE,
    columns: Object.freeze(["status", "expires_at"] as const),
    unique: false,
    where: null,
  }),
  Object.freeze({
    name: INDEX_COMMANDS_DEDUPE_KEY,
    table: COMMANDS_TABLE,
    columns: Object.freeze(["dedupe_key"] as const),
    unique: true,
    where: "dedupe_key IS NOT NULL",
  }),
  Object.freeze({
    name: INDEX_COMMANDS_DEVICE_ID_CREATED_AT,
    table: COMMANDS_TABLE,
    columns: Object.freeze(["device_id", "created_at"] as const),
    unique: false,
    where: null,
  }),
]);

/** 필수 테이블 → 필수 컬럼 목록. */
export const REQUIRED_TABLES: Readonly<Record<string, readonly string[]>> = Object.freeze({
  [SCHEMA_MIGRATIONS_TABLE]: Object.freeze([...SCHEMA_MIGRATIONS_COLUMNS]),
  [COMMANDS_TABLE]: Object.freeze([...COMMANDS_COLUMNS]),
  [DEVICE_STATE_TABLE]: Object.freeze([...DEVICE_STATE_COLUMNS]),
  [COMMAND_META_TABLE]: Object.freeze([...COMMAND_META_COLUMNS]),
});

export const LATEST_SCHEMA_VERSION: number = SCHEMA_MIGRATIONS.reduce(
  (max, migration) => Math.max(max, migration.version),
  0,
);

/** DO 스토리지에 기대하는 현재 스키마 버전(PR 4 `CommandQueueDO`가 대조할 값). */
export const DO_SCHEMA_VERSION: number = LATEST_SCHEMA_VERSION;

// ---- 순수 SQL 구조 파서·검증 함수 -------------------------------------------
//
// 외부 SQL 파서 의존성 없이(Worker 번들에 추가 의존 0) 마이그레이션 DDL을 검사한다.
// 문법 전체를 해석하지는 않고, 스키마 파일에서 허용하는 문장(CREATE TABLE / CREATE INDEX)의
// 구조 — 따옴표·괄호 균형, 식별자, 컬럼·타입, 인덱스 대상 — 를 검사한다.
// 실제 SQLite 실행 검증은 테스트(`worker/test/do-schema.test.ts`)가 Node 내장 `node:sqlite`로 수행한다.

const ALLOWED_COLUMN_TYPES = ["TEXT", "INTEGER", "REAL", "BLOB", "NUMERIC"] as const;
const IDENTIFIER = /^[A-Za-z_][A-Za-z0-9_]*$/;

/** 단일 인용부호(문자열)와 괄호를 고려해 SQL 문을 세미콜론으로 나눈다. */
export function splitSqlStatements(sql: string): string[] {
  const out: string[] = [];
  let current = "";
  let inQuote = false;
  let depth = 0;
  for (let i = 0; i < sql.length; i += 1) {
    const ch = sql[i];
    if (inQuote) {
      current += ch;
      if (ch === "'") {
        if (sql[i + 1] === "'") {
          current += "'";
          i += 1;
        } else {
          inQuote = false;
        }
      }
      continue;
    }
    if (ch === "'") {
      inQuote = true;
      current += ch;
      continue;
    }
    if (ch === "(") depth += 1;
    else if (ch === ")") depth -= 1;
    if (ch === ";" && depth <= 0) {
      const trimmed = current.trim();
      if (trimmed.length > 0) out.push(trimmed);
      current = "";
      depth = 0;
      continue;
    }
    current += ch;
  }
  const tail = current.trim();
  if (tail.length > 0) out.push(tail);
  return out;
}

/** 따옴표·괄호 균형을 검사해 문제 목록을 돌려준다(문제 없으면 빈 배열). */
function checkBalanced(sql: string): string[] {
  const problems: string[] = [];
  let inQuote = false;
  let depth = 0;
  for (let i = 0; i < sql.length; i += 1) {
    const ch = sql[i];
    if (inQuote) {
      if (ch === "'") {
        if (sql[i + 1] === "'") i += 1;
        else inQuote = false;
      }
      continue;
    }
    if (ch === "'") {
      inQuote = true;
      continue;
    }
    if (ch === "(") depth += 1;
    else if (ch === ")") {
      depth -= 1;
      if (depth < 0) problems.push("닫는 괄호가 여는 괄호보다 많습니다");
    }
  }
  if (inQuote) problems.push("문자열 따옴표(')가 닫히지 않았습니다");
  if (depth > 0) problems.push("괄호가 닫히지 않았습니다");
  return problems;
}

/** 괄호 깊이 0의 쉼표로만 나눈다(컬럼 정의의 CHECK(... IN (...)) 안 쉼표는 보존). */
function splitTopLevel(body: string): string[] {
  const parts: string[] = [];
  let current = "";
  let depth = 0;
  let inQuote = false;
  for (let i = 0; i < body.length; i += 1) {
    const ch = body[i];
    if (inQuote) {
      current += ch;
      if (ch === "'") {
        if (body[i + 1] === "'") {
          current += "'";
          i += 1;
        } else {
          inQuote = false;
        }
      }
      continue;
    }
    if (ch === "'") {
      inQuote = true;
      current += ch;
      continue;
    }
    if (ch === "(") depth += 1;
    else if (ch === ")") depth -= 1;
    if (ch === "," && depth === 0) {
      parts.push(current.trim());
      current = "";
      continue;
    }
    current += ch;
  }
  if (current.trim().length > 0) parts.push(current.trim());
  return parts;
}

export interface ParsedCreateTable {
  table: string;
  columns: string[];
  constraints: string[];
}

/** `CREATE TABLE [IF NOT EXISTS] name (...)` 문을 컬럼·제약으로 나눠 해석한다. 실패하면 null. */
export function parseCreateTable(sql: string): ParsedCreateTable | null {
  const trimmed = sql.trim();
  const match = /^CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*\(/i.exec(trimmed);
  if (!match) return null;
  const table = match[1];
  if (!trimmed.endsWith(")")) return null;
  const openIndex = match[0].length - 1;
  const body = trimmed.slice(openIndex + 1, -1);
  if (checkBalanced(`(${body})`).length > 0) return null;

  const parts = splitTopLevel(body);
  if (parts.length === 0) return null;
  const columns: string[] = [];
  const constraints: string[] = [];
  for (const part of parts) {
    if (part.length === 0) return null;
    if (/^(?:CONSTRAINT\b|PRIMARY\s+KEY\b|UNIQUE\b|CHECK\b|FOREIGN\s+KEY\b)/i.test(part)) {
      constraints.push(part);
      continue;
    }
    const colMatch = /^([A-Za-z_][A-Za-z0-9_]*)\s+([A-Za-z]+)\b/.exec(part);
    if (!colMatch) return null;
    if (!(ALLOWED_COLUMN_TYPES as readonly string[]).includes(colMatch[2].toUpperCase())) return null;
    columns.push(colMatch[1]);
  }
  return { table, columns, constraints };
}

export interface ParsedCreateIndex {
  name: string;
  table: string;
  columns: string[];
  unique: boolean;
  where: string | null;
}

/** `CREATE [UNIQUE] INDEX [IF NOT EXISTS] name ON table (cols) [WHERE ...]`를 해석한다. 실패하면 null. */
export function parseCreateIndex(sql: string): ParsedCreateIndex | null {
  const trimmed = sql.trim();
  const match =
    /^CREATE\s+(UNIQUE\s+)?INDEX\s+(?:IF\s+NOT\s+EXISTS\s+)?([A-Za-z_][A-Za-z0-9_]*)\s+ON\s+([A-Za-z_][A-Za-z0-9_]*)\s*\(([^()]*)\)(?:\s+WHERE\s+([\s\S]+))?$/i.exec(
      trimmed,
    );
  if (!match) return null;
  const unique = match[1] !== undefined;
  const name = match[2];
  const table = match[3];
  const rawColumns = match[4].split(",").map((entry) => entry.trim());
  if (rawColumns.length === 0 || rawColumns.some((entry) => entry.length === 0)) return null;
  const columns: string[] = [];
  for (const entry of rawColumns) {
    const columnMatch = /^([A-Za-z_][A-Za-z0-9_]*)(?:\s+(?:ASC|DESC))?$/i.exec(entry);
    if (!columnMatch) return null;
    columns.push(columnMatch[1]);
  }
  const rawWhere = match[5]?.trim();
  const where = rawWhere !== undefined && rawWhere.length > 0 ? rawWhere.replace(/\s+/g, " ") : null;
  return { name, table, columns, unique, where };
}

/**
 * 스키마 SQL 문자열 한 묶음의 문법을 검사해 문제 목록을 돌려준다(문제 없으면 빈 배열).
 * 허용 문장은 `CREATE TABLE`과 `CREATE [UNIQUE] INDEX`뿐이다 —
 * 마이그레이션 정의에 DROP/ALTER/DELETE/INSERT 같은 데이터 변경이 섞이는 것을 막는다.
 */
export function validateSchemaSql(sql: string): string[] {
  const problems: string[] = [];
  const statements = splitSqlStatements(sql);
  if (statements.length === 0) return ["스키마 SQL이 비어 있습니다"];

  for (const statement of statements) {
    const trimmed = statement.trim();
    const label = `"${trimmed.slice(0, 60).replace(/\s+/g, " ")}${trimmed.length > 60 ? "…" : ""}"`;
    const balanced = checkBalanced(trimmed);
    if (balanced.length > 0) {
      for (const problem of balanced) problems.push(`${label}: ${problem}`);
      continue;
    }

    if (/^CREATE\s+TABLE\b/i.test(trimmed)) {
      const parsed = parseCreateTable(trimmed);
      if (parsed === null) {
        problems.push(`${label}: CREATE TABLE 문법을 해석할 수 없습니다`);
        continue;
      }
      if (!IDENTIFIER.test(parsed.table)) problems.push(`${label}: 테이블 이름이 올바르지 않습니다`);
      if (parsed.columns.length === 0) problems.push(`${label}: 컬럼이 없습니다`);
      const seen = new Set<string>();
      for (const column of parsed.columns) {
        if (seen.has(column)) problems.push(`${label}: 컬럼 ${column}이(가) 중복되었습니다`);
        seen.add(column);
      }
      continue;
    }

    if (/^CREATE\s+(?:UNIQUE\s+)?INDEX\b/i.test(trimmed)) {
      const parsed = parseCreateIndex(trimmed);
      if (parsed === null) problems.push(`${label}: CREATE INDEX 문법을 해석할 수 없습니다`);
      continue;
    }

    problems.push(`${label}: 스키마 마이그레이션에서 허용하지 않는 문장입니다(CREATE TABLE · CREATE INDEX만 허용)`);
  }
  return problems;
}

export interface SchemaValidationResult {
  ok: boolean;
  problems: string[];
  tables: string[];
  indexes: ParsedCreateIndex[];
  latestVersion: number;
}

/**
 * 전체 스키마 정의(부트스트랩 DDL + 버전별 마이그레이션)를 검사한다.
 *
 * 검사 항목:
 *   - 마이그레이션 버전이 1 이상의 정수이고 엄격히 증가하는가, 이름이 중복되지 않는가
 *   - 모든 문장이 허용 문법(CREATE TABLE / CREATE INDEX)인가
 *   - 필수 테이블(`schema_migrations`, `commands`, `device_state`)과 필수 컬럼이 모두 있는가
 *   - 필수 인덱스 3개(대상 테이블·컬럼 순서·UNIQUE·부분 조건)가 정의와 같은가
 *   - 인덱스가 참조하는 테이블·컬럼이 실제로 정의되어 있는가
 */
export function validateSchemaDefinition(
  migrations: readonly SchemaMigration[] = SCHEMA_MIGRATIONS,
  bootstrapSql: string = SCHEMA_MIGRATIONS_DDL,
): SchemaValidationResult {
  const problems: string[] = [];

  for (const problem of validateSchemaSql(bootstrapSql)) problems.push(`bootstrap: ${problem}`);

  let previousVersion = 0;
  const names = new Set<string>();
  for (const migration of migrations) {
    const tag = `v${migration.version}`;
    if (!Number.isInteger(migration.version) || migration.version <= 0) {
      problems.push(`${tag}: 마이그레이션 버전은 1 이상의 정수여야 합니다`);
    } else if (migration.version <= previousVersion) {
      problems.push(`${tag}: 마이그레이션 버전은 엄격히 증가해야 합니다(이전 버전 ${previousVersion})`);
    }
    if (migration.version > previousVersion) previousVersion = migration.version;
    if (!/^[a-z][a-z0-9_]*$/.test(migration.name)) {
      problems.push(`${tag}: 마이그레이션 이름은 소문자·숫자·_만 씁니다`);
    }
    if (names.has(migration.name)) problems.push(`${tag}: 마이그레이션 이름 ${migration.name}이(가) 중복되었습니다`);
    names.add(migration.name);
    if (migration.statements.length === 0) problems.push(`${tag}: 문장이 비어 있습니다`);
    for (const statement of migration.statements) {
      for (const problem of validateSchemaSql(statement)) problems.push(`${tag}: ${problem}`);
    }
  }

  const tables = new Map<string, string[]>();
  const indexes = new Map<string, ParsedCreateIndex>();
  const allStatements = [bootstrapSql, ...migrations.flatMap((migration) => [...migration.statements])];
  for (const sql of allStatements) {
    for (const statement of splitSqlStatements(sql)) {
      const table = parseCreateTable(statement);
      if (table !== null) {
        if (tables.has(table.table)) problems.push(`테이블 ${table.table}이(가) 중복 정의되었습니다`);
        tables.set(table.table, table.columns);
        continue;
      }
      const index = parseCreateIndex(statement);
      if (index !== null) {
        if (indexes.has(index.name)) problems.push(`인덱스 ${index.name}이(가) 중복 정의되었습니다`);
        indexes.set(index.name, index);
        const targetColumns = tables.get(index.table);
        if (targetColumns === undefined) {
          problems.push(`인덱스 ${index.name}이(가) 정의되지 않은 테이블 ${index.table}을(를) 참조합니다`);
        } else {
          for (const column of index.columns) {
            if (!targetColumns.includes(column)) {
              problems.push(`인덱스 ${index.name}이(가) 없는 컬럼 ${index.table}.${column}을(를) 참조합니다`);
            }
          }
        }
      }
    }
  }

  for (const [table, requiredColumns] of Object.entries(REQUIRED_TABLES)) {
    const actual = tables.get(table);
    if (actual === undefined) {
      problems.push(`필수 테이블 ${table}이(가) 없습니다`);
      continue;
    }
    for (const column of requiredColumns) {
      if (!actual.includes(column)) problems.push(`필수 컬럼 ${table}.${column}이(가) 없습니다`);
    }
  }

  for (const expected of EXPECTED_INDEXES) {
    const actual = indexes.get(expected.name);
    if (actual === undefined) {
      problems.push(`필수 인덱스 ${expected.name}이(가) 없습니다`);
      continue;
    }
    if (actual.table !== expected.table) {
      problems.push(`인덱스 ${expected.name}: 테이블 ${actual.table} ≠ 기대 ${expected.table}`);
    }
    if (actual.unique !== expected.unique) {
      problems.push(`인덱스 ${expected.name}: unique ${actual.unique} ≠ 기대 ${expected.unique}`);
    }
    if (actual.columns.join(",") !== expected.columns.join(",")) {
      problems.push(
        `인덱스 ${expected.name}: 컬럼 (${actual.columns.join(", ")}) ≠ 기대 (${expected.columns.join(", ")})`,
      );
    }
    if ((actual.where ?? null) !== (expected.where ?? null)) {
      problems.push(`인덱스 ${expected.name}: WHERE ${actual.where ?? "없음"} ≠ 기대 ${expected.where ?? "없음"}`);
    }
  }

  return {
    ok: problems.length === 0,
    problems,
    tables: [...tables.keys()],
    indexes: [...indexes.values()],
    latestVersion: previousVersion,
  };
}

/**
 * 아직 적용되지 않은 마이그레이션을 버전 오름차순으로 돌려준다.
 * `appliedVersions`는 `schema_migrations` 테이블의 `version` 열이다.
 */
export function pendingMigrations(
  appliedVersions: Iterable<number>,
  migrations: readonly SchemaMigration[] = SCHEMA_MIGRATIONS,
): SchemaMigration[] {
  const applied = new Set<number>(appliedVersions);
  return migrations
    .filter((migration) => !applied.has(migration.version))
    .slice()
    .sort((a, b) => a.version - b.version);
}

/** 마이그레이션 목록의 최신 버전(빈 목록이면 0). */
export function latestSchemaVersion(migrations: readonly SchemaMigration[] = SCHEMA_MIGRATIONS): number {
  let latest = 0;
  for (const migration of migrations) {
    if (migration.version > latest) latest = migration.version;
  }
  return latest;
}

/** 부트스트랩 DDL + 모든 마이그레이션 문장을 실행 순서대로 펼친 목록(테스트·문서용). */
export function allSchemaStatements(migrations: readonly SchemaMigration[] = SCHEMA_MIGRATIONS): string[] {
  const statements: string[] = [...splitSqlStatements(SCHEMA_MIGRATIONS_DDL)];
  for (const migration of migrations.slice().sort((a, b) => a.version - b.version)) {
    for (const sql of migration.statements) {
      statements.push(...splitSqlStatements(sql));
    }
  }
  return statements;
}

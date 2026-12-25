# 까비 리모트 웹 — SQLite Durable Objects 전환 설계 (v0.9.0)

- 대상 저장소: `narcionv-dev/kkabi-remote-web`
- 기준 커밋: `9cff71b` (`main`, PR #14 `v0.8.0` 병합 상태, 2026-12-23 확인)
- 작성일: 2026-12-23
- 상태: **PR 3 스키마·인터페이스 골격(병합) → DO 1단계 구현(2026-12-25, §11)** — relay 1대 선전환 준비, 실배포 전(기본 KV)
- 관련 파일: `worker/src/backend/types.ts`, `worker/src/backend/do-schema.ts`, `worker/src/backend/kv-backend.ts`, `worker/src/backend/do-backend.ts`, `worker/src/backend/factory.ts`, `worker/test/do-schema.test.ts`

---

## 0. 한눈에 보기

| 항목 | 결정 |
| --- | --- |
| 전환 대상 | **명령 큐(`CMDQ` 단일 키 `queue`)** 만 Durable Object SQLite로 옮긴다. 결과(`RESULTS` KV)·업로드 임시 파일(`file:<id>`)은 이번 전환에서 그대로 KV를 쓴다 |
| 객체 구성 | **단일 DO 객체 1개** (`CommandQueueDO`, `idFromName("default")`). 모든 기기·명령이 이 객체 하나의 SQLite 저장소에 들어간다 |
| 스키마 | `commands`(명령 1건=1행) · `device_state`(기기 1대=1행) · `schema_migrations`(버전 기록). 마이그레이션 2개(`v1 create_commands`, `v2 create_device_state`) |
| 상태 | `queued → claimed → running → success/failed`, 그리고 `expired`·`cancelled`·lease 회수(`claimed/running → queued`) |
| 중복 방지 | ① 명령 `id`(기존 `POST /cmd` idempotency) ② `dedupe_key` UNIQUE 부분 인덱스 ③ 결과 내용 해시 ④ 앱 `RecentCommandIds` |
| 유실 방지 | `expires_at` TTL + `lease_until` + 결과 id 조회 + ③·④ |
| 기본 백엔드 | **`COMMAND_BACKEND=kv`** (기본값). `do`·`auto`는 PR 4~8에서 실제 연결. PR 3에서는 `wrangler.toml`·`index.ts`·`store.ts` 변경 0줄 |
| 무료 한도 핵심 | 3초 고정 폴링 1대 = **28,800 DO 요청/일** (한도 100,000의 28.8%). **매 폴링 SQLite write 금지** — 빈 폴링은 읽기 전용 SELECT 1회. 단일 DO 1개 시작(24시간 활성 가정 시 11,059 GB-s/일 ≈ 한도 13,000의 85%) |
| 실기기 | 이 문서와 PR 3은 실배포·실측을 하지 않았다. PR 2 실기기 14항목은 전부 `미확인` 유지 |

---

## 1. 왜 Durable Objects인가

현재 명령 큐는 Cloudflare KV 단일 키(`queue`)에 `RelayCommand[]` JSON 배열을 넣고 `get`/`put`/`delete`만 쓴다(`worker/src/store.ts`). `list` 한도(1,000회/일)를 피하려는 설계로 2026-12-16 장애를 고친 것이지만, KV의 구조적 한계가 남아 있다.

| 한계 | 현재 영향 (실측·코드 기준) |
| --- | --- |
| 원자적 pop/CAS 없음 | 두 폴러가 같은 명령을 집을 수 있어 앱 `RecentCommandIds`로 이중 실행을 막는다(`store.ts` 주석). 엄격한 1회 실행은 불가 |
| 최종 일관성(¬최대 60초) | 2026-12-22 실측: 명령→실행 약 9초, 결과 반영 45~105초 지연. 연속 3건 배치에서 뒤 2건이 누락처럼 보였다 |
| `list` 1,000회/일 | 큐를 색인·조회할 수 없다. 명령 id로 대기 중 항목을 찾거나 기기별로 세는 일이 불가능 |
| 폴링마다 큐 전체 재기록 | 꺼낼 때 배열을 읽고-고쳐-쓴다(`takeNextCommand`). 큐가 길수록 값이 커진다 |
| 관측 분산 | `/status`는 아이솔레이트 메모리(`isolate_memory`)라 기기가 정상이어도 `OFFLINE` 오탐(2026-12-22 실측) |

SQLite Durable Object는 ① 요청을 객체 단위로 직렬화해 **원자적 claim**(SELECT + UPDATE 한 트랜잭션)이 가능하고, ② 행 단위 SQL로 상태·TTL·lease·중복 키를 색인 조회하며, ③ 아이솔레이트가 아닌 한 객체 메모리·저장소가 기준이 된다. API 계약(`POST /cmd`·`GET /next`·`POST /result`·`GET /result/:id`·`GET /status`)과 명령 JSON 형식은 **그대로** 둔다.

### 1.1 이번 전환에서 옮기지 않는 것

- **결과 저장(`RESULTS` KV)**: 결과는 쓰기 1회·읽기 다수이고 300초 메모리/Edge 캐시로 읽기 부담이 없다. 결과 조회 지연도 캐시 뒤에서는 문제되지 않는다. 스키마 지시서에 결과 테이블이 없으므로 이번에는 KV를 유지하고, 필요하면 후속 PR에서 DO SQLite `results` 테이블로 이전을 검토한다. `CommandBackend`의 `saveResult`/`readResult*`는 KV 어댑터가 그대로 위임한다.
- **업로드 임시 파일(`file:<file_id>`)**: 4MB base64 본문은 DO SQLite 행에 넣기에 부적절하다. v0.8.0 단발 소비 구조(`RESULTS` KV, TTL 600초)를 유지한다.
- **KV 데이터 삭제·`store.ts` 로직 제거**: 하지 않는다. `COMMAND_BACKEND=kv`가 기본값이고 언제든 rollback 경로로 남는다.

---

## 2. 구조와 백엔드 인터페이스

### 2.1 계층

```
Worker (worker/src/index.ts — PR 8에서 backend 경유로 배선)
   │  createCommandBackend(env)      ← env.COMMAND_BACKEND: kv(기본) | do | auto
   ▼
CommandBackend (worker/src/backend/types.ts)
   ├── KVCommandBackend (worker/src/backend/kv-backend.ts)  → worker/src/store.ts 그대로 위임
   └── DOCommandBackend (worker/src/backend/do-backend.ts)  → PR 4: CommandQueueDO(SQLite)
                                                              PR 3: 골격(not_implemented)
```

PR 3의 `worker/src/index.ts`는 아직 `store.ts` 함수를 직접 부른다(라우트 변경 0줄). `createCommandBackend`·`KVCommandBackend`는 기존 함수와 **같은 결과·같은 KV 호출 수**를 내는 호환 어댑터이고, `DOCommandBackend`는 모든 메서드가 `BackendNotImplementedError`(`code: "not_implemented"`, `feature` 이름)를 던진다.

### 2.2 `CommandBackend` 메서드와 기존 Worker 호출 대응

| `CommandBackend` | 기존 `store.ts` / 라우트 | DO 스키마에서의 의미 |
| --- | --- | --- |
| `enqueueCommand(command, options?)` | `enqueueCommand` ← `POST /cmd` | `commands` INSERT (`status='queued'`) |
| `takeNextCommand(now?)` | `takeNextCommand` ← `GET /next` | `queued` 1건 SELECT + `claimed` UPDATE (원자적) |
| `queueLength(now?)` | `queueLength` ← `GET /status` | `SELECT COUNT(*) ... WHERE status='queued' AND expires_at > ?` |
| `getCommand(id, now?)` | (신규 조회) | `SELECT * FROM commands WHERE id = ?` |
| `getDeviceState(deviceId?)` | (신규 상태) | `device_state` 1행 (`state`·`paused_reason`·`last_command_id`) |
| `saveResult(result)` | `saveResult` ← `POST /result` | 결과는 KV `RESULTS` 유지 + `commands.status` UPDATE |
| `readResult(id)` / `readResultWithSource(id)` | `readResult*` ← `GET /result/:id` | KV `RESULTS` 그대로 |
| `recordPoll(now, options?)` | `recordPoll` ← `GET /next` | **DO 메모리만**(폴링마다 SQLite write 금지) |
| `recordResult(now, options)` | `recordResult` ← `POST /result` | **DO 메모리만** |
| `readStatus(now?)` | `readRelayStatus` ← `GET /status` | 메모리 관측 + `device_state` 병합 |
| `pauseQueue(deviceId, reason)` | (신규, `needs_login`) | `device_state` UPDATE `state='paused', paused_reason='needs_login'` |
| `resumeQueue(deviceId)` | (신규, 로그인 완료) | `device_state` UPDATE `state='active', paused_reason=NULL` |

### 2.3 환경 변수와 `factory.ts`

| `env.COMMAND_BACKEND` | `resolveBackendMode` | `resolveEffectiveBackend` | 사용 백엔드 |
| --- | --- | --- | --- |
| 없음·빈 값·모르는 값 | `kv` | `kv` | `KVCommandBackend` (기존 동작) |
| `kv` (대소문자·공백 정규화) | `kv` | `kv` | `KVCommandBackend` |
| `do` | `do` | `do` | `DOCommandBackend` (PR 3에서는 `not_implemented` 신호) |
| `auto` | `auto` | `COMMAND_DO` 바인딩이 있으면 `do`, 없으면 `kv` | PR 8에서 DO 오류 시 KV fallback 정책 추가 |

- 잘못된 값은 모두 안전하게 `kv`로 폴백한다(오타 하나로 라우트가 깨지지 않게).
- PR 3의 `wrangler.toml`에는 `COMMAND_DO` 바인딩이 없다. 따라서 `auto`도 지금은 `kv`로 귀결된다.
- `KVCommandBackend`의 KV 비대칭(정직한 한계): `getCommand`는 결과에서 합성한 근사 레코드(결과가 없으면 null — KV는 대기 명령 색인이 없다), `getDeviceState`는 항상 `active`·`last_poll_at`은 아이솔레이트 메모리 값, `pauseQueue`/`resumeQueue`는 KV 쓰기를 늘리지 않기 위해 `{ ok: false, reason: "unsupported" }`. DO 백엔드에서는 모두 실제 행으로 동작한다.

---

## 3. SQLite 스키마

`worker/src/backend/do-schema.ts`가 단일 진실 원본이다. DDL 문자열은 `SCHEMA_MIGRATIONS_DDL`·`SCHEMA_MIGRATIONS`이고, 테스트가 Node 내장 `node:sqlite`로 실제 실행해 컬럼·제약·인덱스를 검증한다.

### 3.1 부트스트랩 — `schema_migrations`

```sql
CREATE TABLE IF NOT EXISTS schema_migrations (
  version INTEGER PRIMARY KEY,
  name TEXT NOT NULL,
  applied_at INTEGER NOT NULL
);
```

DO 코드(PR 4)의 실행 원형:

```ts
const sql = ctx.storage.sql;
sql.exec(SCHEMA_MIGRATIONS_DDL);
const applied = sql.exec("SELECT version FROM schema_migrations").toArray().map((r) => r.version as number);
for (const migration of pendingMigrations(applied)) {          // do-schema.ts 순수 함수
  for (const statement of migration.statements) sql.exec(statement);
  sql.exec(
    "INSERT INTO schema_migrations (version, name, applied_at) VALUES (?, ?, ?)",
    migration.version, migration.name, Date.now(),
  );
}
```

- 모든 DDL은 `IF NOT EXISTS`라 재실행이 안전하다.
- 성공한 마이그레이션 문장은 수정하지 않고 새 버전을 덧붙인다.
- `DO_SCHEMA_VERSION`(= `LATEST_SCHEMA_VERSION` = 2)이 DO가 기대하는 버전이다.

### 3.2 v1 `create_commands`

```sql
CREATE TABLE IF NOT EXISTS commands (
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
);

CREATE INDEX IF NOT EXISTS idx_commands_status_expires_at ON commands (status, expires_at);
CREATE UNIQUE INDEX IF NOT EXISTS idx_commands_dedupe_key ON commands (dedupe_key) WHERE dedupe_key IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_commands_device_id_created_at ON commands (device_id, created_at);
```

| 컬럼 | 타입 | 설명 |
| --- | --- | --- |
| `id` | TEXT PK | 기존 명령 `id`(영문·숫자·`-`·`_` 1~64자). 앱 중복 실행 방지 키와 같다 |
| `device_id` | TEXT NOT NULL | 기기 id. 초기 1대는 `'default'` |
| `command_type` | TEXT NOT NULL | 기존 `cmd`(22종, `contracts/commands.json`) |
| `payload` | TEXT NOT NULL | 기존 `args` JSON 직렬화(`'{}'` 기본) |
| `status` | TEXT NOT NULL | 7종 CHECK. `types.ts`의 `COMMAND_STATUS_VALUES`와 같은 목록 |
| `created_at` | INTEGER NOT NULL | 기존 `at`(Worker 수신 시각, epoch ms) |
| `updated_at` | INTEGER NOT NULL | 마지막 상태 변경 시각 |
| `expires_at` | INTEGER NOT NULL | `at + COMMAND_TTL_SECONDS*1000`, 선택 `expiresAt`이 있으면 그 값과의 최솟값 |
| `attempt_count` | INTEGER NOT NULL DEFAULT 0 | claim/배달 시도 횟수(0부터, CHECK ≥ 0) |
| `dedupe_key` | TEXT NULL | 중복 방지 키. NULL이 아닌 값만 UNIQUE(부분 인덱스) |
| `lease_until` | INTEGER NULL | claim 뒤 기기가 결과를 보내야 하는 기한(epoch ms) |
| `last_error` | TEXT NULL | 마지막 실패·만료 사유 |

**인덱스 근거**

- `(status, expires_at)`: 대기 명령 조회 `WHERE status = 'queued' AND expires_at > ?`와 만료 정리 `WHERE status IN (...) AND expires_at <= ?`가 인덱스만 탄다. `EXPLAIN QUERY PLAN`으로 테스트가 확인한다.
- `dedupe_key` UNIQUE 부분 인덱스: 같은 `dedupe_key`의 동시 INSERT를 SQLite가 원자적으로 거부한다. NULL은 부분 인덱스 대상이 아니라 여러 행이 허용된다(키 없는 기존 명령은 그대로).
- `(device_id, created_at)`: 기기별 대기/이력 조회 `WHERE device_id = ? ORDER BY created_at`. 다중 기기로 늘어날 때도 기기별 정렬·삭제가 인덱스를 탄다.

### 3.3 v2 `create_device_state`

```sql
CREATE TABLE IF NOT EXISTS device_state (
  device_id TEXT PRIMARY KEY,
  state TEXT NOT NULL DEFAULT 'active' CHECK (state IN ('active','paused')),
  paused_reason TEXT,
  last_poll_at INTEGER,
  last_command_id TEXT,
  updated_at INTEGER NOT NULL
);
```

| 컬럼 | 설명 |
| --- | --- |
| `device_id` | 기기 id PK |
| `state` | `active` \| `paused` |
| `paused_reason` | `needs_login` \| `manual` \| NULL (`types.ts` `PAUSE_REASONS`) |
| `last_poll_at` | 마지막 폴링 관측. **매 폴링 UPDATE 금지** — 상태 전이 때 또는 60초 이상 지났을 때만 기록 |
| `last_command_id` | 마지막으로 claim한 명령 id |
| `updated_at` | 마지막 상태 변경 시각 |

`device_state`는 명령 큐와 별개로 한 행만 쓰고 갱신하는 테이블이다. `needs_login` pause·resume의 상태 보관소이자, `GET /status`가 "기기가 로그인 대기 중"인지 알려 주는 근거다.

### 3.4 순수 검증 함수 (`do-schema.ts`)

| 함수 | 역할 |
| --- | --- |
| `splitSqlStatements(sql)` | 따옴표·괄호를 고려해 세미콜론으로 문장 분리 |
| `parseCreateTable(sql)` | `CREATE TABLE [IF NOT EXISTS]`에서 테이블 이름·컬럼(이름·허용 타입)·제약 추출 |
| `parseCreateIndex(sql)` | `CREATE [UNIQUE] INDEX ... ON table (cols) [WHERE ...]` 해석 |
| `validateSchemaSql(sql)` | 문장별 문법(따옴표·괄호 균형, 중복 컬럼, 허용 문장만) 문제 목록 |
| `validateSchemaDefinition(migrations?, bootstrap?)` | 버전 증가·이름 중복, 필수 테이블(`schema_migrations`·`commands`·`device_state`)과 컬럼, 필수 인덱스 3개의 대상 테이블·컬럼 순서·UNIQUE·부분 조건 일치, 인덱스 참조 무결성 |
| `pendingMigrations(appliedVersions, migrations?)` | 미적용 마이그레이션을 버전 오름차순으로 |
| `latestSchemaVersion` / `allSchemaStatements` | 최신 버전 / 부트스트랩+전체 문장 펼침 |

`node:sqlite`가 없는 런타임(구버전 Node·Flag 거부)에서는 테스트의 SQLite 실행 검증 3건이 `skip`되고, 이 순수 검증 테스트들은 항상 돈다.

---

## 4. 상태 전이표

`worker/src/backend/types.ts`의 `COMMAND_STATUS_TRANSITIONS`·`canTransitionCommandStatus`와 같은 내용이며, 테스트가 표 전체를 검증한다.

| From | To | 트리거 | 비고 |
| --- | --- | --- | --- |
| `queued` | `claimed` | `GET /next`가 대기 명령 1건을 꺼냄 | 같은 트랜잭션에서 `lease_until = now + leaseMs`, `attempt_count += 1`, `device_state.last_command_id = id`. 응답에 기존대로 `pickedUpAt`을 붙인다 |
| `claimed` | `running` | 기기가 실행 시작을 보고 | 선택(PR 4~5). 기존 계약은 시작 보고가 없다 |
| `claimed` | `success` / `failed` | `POST /result`가 `claimed` 상태에서 바로 도착 | **기존 API 계약 호환**(기기는 결과 1회만 보낸다). 계약 무변경 |
| `running` | `success` / `failed` | `POST /result` 도착 | 결과 내용 해시로 같은 결과 재전송은 write 스킵 |
| `claimed` / `running` | `queued` | `lease_until <= now` (stuck command 회수) | 제한 재시도. `attempt_count` 증가, `lease_until = NULL`, `last_error` 기록 |
| `queued` / `claimed` / `running` | `expired` | `expires_at <= now` | 지연 정리(claim 시점, alarm, 조회 시점). 기기에 넘기지 않는다 |
| `queued` / `claimed` / `running` | `cancelled` | 사용자 취소(후속) | terminal |
| `success` / `failed` / `expired` / `cancelled` | — | — | terminal. 나가는 전이 없음 |

- 건너뛰기 금지: `queued → running/success/failed`는 허용하지 않는다(반드시 `claimed`를 거친다).
- 자기 전이 금지, terminal에서 나가는 전이 금지.
- 기존 KV와의 차이: KV `takeNextCommand`는 꺼내는 순간 큐에서 지운다. DO는 행을 남기고 `claimed`로 바꾼다 — 그래서 lease 만료 시 **유실 없이** `queued`로 되돌려 재배달할 수 있고, `getCommand`로 상태를 조회할 수 있다. 응답 JSON은 기존과 같다.

---

## 5. 중복 방지·유실 방지·제한 재시도

### 5.1 중복 방지 (`command_id` / `dedupe_key`)

| 층 | 수단 | 적용 지점 |
| --- | --- | --- |
| 1 | `commands.id` PRIMARY KEY | 같은 `id` 재요청(`POST /cmd`의 `id`/`commandId` 별칭) → 새 행 없이 `202 { ok:true, duplicate:true }` (기존 v0.7.1 계약 그대로). INSERT 전 `SELECT id FROM commands WHERE id = ?`로 확인(단일 DO라 경합 없음) |
| 2 | `dedupe_key` UNIQUE 부분 인덱스 | 클라이언트가 `id`를 매번 새로 만들어도 같은 작업을 한 번만 실행하게 하는 키. `INSERT`가 UNIQUE 위반이면 기존 행 id를 돌려주며 `duplicate:true`. `dedupe_key`가 없으면 `id`를 그대로 쓴다(기본값 = `command.id`) |
| 3 | 결과 내용 해시 | `POST /result` 중복 전송은 `resultContentHash`가 같으면 KV put을 건너뛴다(기존 v0.6.0 유지) |
| 4 | 앱 `RecentCommandIds` | 같은 명령이 두 번 배달돼도 앱이 재실행하지 않고 기존 결과를 재전송(`duplicate:true`). DO 전환 뒤에도 유지하는 최후 방어선 |
| 5 | terminal 결과 불변 | `success`/`failed` 행은 재배달 대상이 아니다(`takeNextCommand`는 `status='queued'`만 본다) |

`dedupe_key` 보존 기간: terminal 행은 정리 정책(TTL 만료 후 유예, 예: 10분)까지 남겨야 재시도 요청이 멱등하게 `duplicate:true`를 받는다. 행 정리는 PR 5.

### 5.2 유실 방지 (TTL·lease)

- **TTL(`expires_at`)**: `created_at + COMMAND_TTL_SECONDS*1000` (기본 120초), 선택 `expiresAt`이 있으면 더 이른 값. `queued`·`claimed`·`running` 행이 `expires_at <= now`면 `expired`로 닫고 기기에 넘기지 않는다. 조회 시 조건(`expires_at > now`)과 지연 정리(alarm) 이중으로 막는다.
- **lease(`lease_until`)**: `GET /next`가 명령을 꺼낼 때 `lease_until = now + leaseMs`를 기록한다. `leaseMs`는 명령별 실행 가드 + 여유를 덮어야 한다 — 일반 명령 45초, `upload_file` 95초(`CommandGuardPolicy.kt`), 명령 TTL 120초. 기본 **120초**(TTL과 같은 상한)로 두면 실행 가드가 끝나기 전에 회수되는 일이 없다. 앱이 죽어 결과를 못 보내면 `lease_until` 만료 뒤 `queued`로 되돌린다 — **KV의 "꺼내면 사라짐"과 달리 유실되지 않는다**.
- **결과 회수**: 기기는 결과를 `POST /result`로 보내고, 원격은 `GET /result/:id`(KV)를 본다. 응답이 유실되면 앱 `ResultQueue`가 재전송하고 Worker는 해시로 중복 put을 막는다.

### 5.3 제한 재시도 정책

| 항목 | 값(기본) | 설명 |
| --- | --- | --- |
| 최대 배달 시도 | `MAX_ATTEMPTS = 3` | `attempt_count`가 3에 닿고 lease가 또 만료되면 `failed`(`last_error = "lease_expired"`)로 닫는다 |
| 재시도 대상 | lease 만료(stuck) · claim 뒤 결과 없음 · 재연결 | **실행 결과가 `failed`로 온 명령은 자동 재시도하지 않는다**(중복 부작용 방지). 재시도는 새 `id`/`dedupe_key` 없이 새 명령으로 |
| 백오프 | 회수 즉시 재큐잉(같은 행) | 앱은 backoff 폴링(3→6→12…60초)을 유지. 서버 쪽 지연은 lease 시간이 한다 |
| `attempt` 필드 | 기존 `RelayCommand.attempt`(1~100, 선택) 보존 | 계약 무변경. `attempt_count`와 별개로 클라이언트 표시용 |

---

## 6. 무료 플랜 한도 분석 (Workers Free · SQLite DO)

Cloudflare 공식 문서(2026-12-23 확인)의 Workers Free 한도:

| 자원 | 무료 한도 | 성격 |
| --- | --- | --- |
| DO 요청 | **100,000 / 일** | HTTP 요청·RPC·WebSocket 메시지·**alarm 호출** 포함. 초과 시 다음 00:00 UTC까지 DO 작업 실패 |
| Duration | **13,000 GB-s / 일** | 객체가 활성(또는 hibernation 불가능한 유휴)인 벽시계 시간 × **128MB 할당** |
| SQLite rows read | 5,000,000 / 일 | 인덱스·행 읽기 |
| SQLite rows written | **100,000 / 일** | INSERT·UPDATE·DELETE·`setAlarm` 모두 1행 쓰기. 삭제도 포함 |
| SQL stored | 5 GB | 전체 저장 용량 |
| Worker 요청(별도) | 100,000 / 일 | 각 `/next`가 Worker 요청 1 + DO 요청 1 |

### 6.1 요청 예산 — 3초 고정 폴링 1대 = 28,800/일

```
24시간 × 3600초 / 3초 = 28,800회/일
```

| 폴링 모드(현재 앱 v0.8.1) | 하루 요청 | DO 한도 대비 |
| --- | --- | --- |
| 3초 고정(최악 가정) | 28,800 | 28.8% |
| 유휴 7초 | 12,343 | 12.3% |
| 저전력 30초 | 2,880 | 2.9% |
| 활성 0.75초(명령 직후 30초 유예만) | 30초에 최대 40회 추가 | 순간적 |

- 1대·고정 3초여도 DO 요청 28.8%, Worker 요청 28.8%로 둘 다 한도 안이다. 다만 **3대가 고정 3초면 86,400/일(86.4%)** 이라 위험하다. 동적 폴링(유휴 7초·대기 30초)을 유지하는 것이 전제다.
- **alarm 함정**: `setAlarm`은 1행 쓰기, alarm 호출은 1요청이다. 60초마다 도는 정리는 1,440요청 + 1,440쓰기/일. 그래서 정리는 **만료·lease가 실제로 있는 행이 있을 때만** 가장 이른 `expires_at`/`lease_until`에 맞춰 한 번 잡고, 처리할 게 없으면 alarm을 다시 잡지 않는다(유휴 시 0회).

### 6.2 Duration — 단일 DO 1개가 핵심

- DO는 요청마다 128MB를 할당한다. 24시간 계속 활성으로 잡아도 `86,400초 × 0.128GB = 11,059 GB-s/일` — 한도 13,000의 **85.1%** 로 남는다(여유 약 1,941 GB-s).
- 실제로는 요청 처리 시간(수 ms~수십 ms)만 청구된다. 28,800회 × 30ms = 864초 × 0.128GB ≈ **111 GB-s/일** (한도의 0.9%). DO가 요청 사이에 hibernation/eviction되면 그만큼 더 줄어든다.
- **객체를 2개 이상 상시 활성으로 두면 24시간 가정 시 2개 = 22,118 GB-s/일 > 13,000** — 무료 한도를 넘는다. 그래서 **초기에는 단일 DO 객체 1개**(`idFromName("default")`)만 쓴다. 다중 기기·샤딩은 실측에서 지출이 문제가 될 때만 검토한다(요청 분산 이득보다 duration 배증 손실이 크다).

### 6.3 행 쓰기 — 매 폴링 SQLite write 금지

- **금지의 근거**: 빈 폴링마다 `device_state.last_poll_at`를 UPDATE하면 3초 폴링 1대에서 28,800행 쓰기/일(한도 100,000의 28.8%)이 관측 하나로 나간다. 요청 28,800과 합쳐지면 여유가 급격히 줄고, `readRelayStatus`의 기존 원칙("관측 상태를 저장소에 쓰지 않는다", v0.7.0)과도 어긋난다.
- **설계 규칙**
  1. 빈 `GET /next`(대기 명령 없음): **SELECT 1회만** 실행하고 UPDATE·INSERT·DELETE를 하지 않는다 → 204. 행 쓰기 **0**.
  2. `last_poll_at`·`last_command_at`·`mode` 같은 관측은 **DO 메모리**(단일 객체라 KV 아이솔레이트 분산 문제가 없다)에 두고, 상태 전이(claim·result·pause·resume) 때 또는 **60초 이상 지났을 때만** `device_state`에 기록한다(최대 1,440쓰기/일).
  3. `GET /status`는 메모리에 관측이 있으면 SQLite 쓰기 0회(읽기만).
- **명령 1건당 행 쓰기**: INSERT(`queued`) 1 + claim UPDATE 1 + 결과 UPDATE 1 = **3**. 만료 정리 UPDATE 1(해당 시) + 행 삭제 1(정리 시, 삭제도 행 쓰기). 하루 1,000건이면 약 3,000~4,000쓰기(3~4%), 10,000건이면 30,000~40,000(30~40%).
- **행 읽기**: 빈 폴링의 `(status, expires_at)` 인덱스 범위 조회는 0~소수 행. 28,800회 × 1~2행 ≈ 3만~6만 행/일 (한도 5,000,000의 ~1%). 대기 명령 조회는 `LIMIT 1` + `ORDER BY created_at` — 인덱스로 정렬까지 해결한다.

### 6.4 저장 용량

명령 1행 ≈ 200~500바이트(문자열 컬럼 포함). 하루 10,000건·유예 10분이면 수천 행(< 2MB). 5GB 한도와는 거리가 멀다. `payload`에 큰 데이터(스크린샷 등)는 넣지 않는다(업로드는 KV 임시 키, `eval` js는 최대 200,000자 — 마이그레이션·상한 확인).

---

## 7. `needs_login` 큐 pause → 알림 → 로그인 후 resume

협회 보수교육처럼 세션이 만료되어 기기 WebView가 `login.asp` 등 로그인 화면으로 돌아가는 상황에서는, 명령을 계속 실행하면 모두 실패한다. 기존에는 사용자가 공기계 화면을 열어 직접 로그인해야 했다.

### 7.1 흐름

```
① 기기가 로그인 필요 감지
   └─ 예: state/open 결과의 URL이 로그인 페이지이거나 페이지 로그인 폼/오류 문구 감지
      → POST /result { id, ok:false, error:"needs_login", ... }   (기존 result 형식 그대로)
② Worker → DO.pauseQueue(deviceId, "needs_login")
   └─ UPDATE device_state SET state='paused', paused_reason='needs_login', updated_at=?
   └─ 메모리 관측에 paused 기록. 남은 claimed/running 명령은 lease 만료 시 queued로 회수되거나 expired.
③ 큐 정지
   ├─ GET /next → 204 (명령을 꺼내지 않음). 응답 헤더 X-Relay-Queue-State: paused (선택 헤더 — 기존 계약 변경 아님)
   ├─ POST /cmd → 409 { ok:false, error:"queue_paused", paused_reason:"needs_login" } (새 명령을 받지 않아 TTL 120초 만료 유실을 막는다)
   └─ GET /status → 기존 응답 + queueState:"paused", pausedReason:"needs_login", loginRequired:true (선택 필드 추가)
④ 사용자 알림 (2중)
   ├─ 기기: FGS 알림(기존 POST_NOTIFICATIONS 채널, 새 권한 0) — "로그인이 필요합니다. 공기계에서 로그인하세요"
   └─ 원격 사용자: 까비/스케줄 점검이 GET /status의 pausedReason:"needs_login"을 보고 사용자에게 보고
      (Worker는 사용자에게 직접 푸시 채널이 없다 — 기존처럼 /status 폴링으로 알린다)
⑤ 사용자가 공기계에서 로그인
   └─ (선택) 원격에서 open/login 페이지로 안내할 수 있으나 로그인 입력·비밀번호는 사용자가 직접 한다
⑥ 로그인 완료 → resumeQueue(deviceId)
   └─ 트리거: 기기가 로그인 페이지를 벗어났음을 감지해 결과/상태로 알리거나, 사용자가 앱 화면에서 "로그인 완료"를 누름
      → UPDATE device_state SET state='active', paused_reason=NULL, updated_at=?
   └─ GET /next가 다시 queued 명령을 내보내고, ③에서 거부된 명령이 아니라면 이후 POST /cmd부터 정상 202
⑦ 안전 종료
   └─ 필요 시 pause 중 기기는 저빈도 폴링(30초)만 유지하고 실행 중 명령을 중단·정리
```

### 7.2 설계 메모

- **계약 변경 최소화**: 새 엔드포인트 없이 기존 `POST /result`의 `error` 문자열(`"needs_login"`)을 신호로 쓴다. 응답의 `queueState`·`pausedReason`·헤더는 **추가 필드**로 구버전 앱이 무시할 수 있다. `CommandEnqueueResult`에 `reason: "queue_paused"`를 이미 넣어 두었다(PR 3 `types.ts`).
- **paused 중 새 명령**: TTL(120초)이 지나면 결국 만료되므로 받지 않는다(409). 명령 자체를 유실하지 않으려면 원격이 `pausedReason !== null`을 확인하고 resume 뒤 다시 보낸다. `dedupe_key`가 같은 재전송은 resume 후 정상 한 번만 실행된다.
- **KV 모드**: `device_state` 행이 없으므로 `KVCommandBackend.pauseQueue`는 `{ ok:false, reason:"unsupported" }`. KV fallback 중에는 ① 기기 로컬 알림 + ② 앱이 `needs_login` 결과를 보낸 뒤 폴링을 저빈도로 늦추는 범위에서 동작한다(프로토콜은 동일). DO 전환이 이 기능의 전제다.
- **PR 7 범위**: 앱의 로그인 감지·알림·안전 종료 + Worker 라우트의 pause 신호·resume 트리거 + `/status` 확장. PR 3~5는 스키마 컬럼(`device_state.state`·`paused_reason`·`last_command_id`)과 `pauseQueue`/`resumeQueue` 추상화까지 준비한다.

---

## 8. KV fallback / rollback (`COMMAND_BACKEND=kv|do|auto`)

### 8.1 모드

| 모드 | 라우팅 | 용도 |
| --- | --- | --- |
| `kv` (기본) | 항상 `KVCommandBackend` → `store.ts` | 현재 운영. PR 8 전까지 기본·유일 동작 |
| `do` | `DOCommandBackend` → `CommandQueueDO` | 전환 후 운영 |
| `auto` | `COMMAND_DO` 바인딩이 있으면 DO, 없으면 KV. PR 8에서 DO 오류(바인딩 누락·DO 예외) 시 KV 폴백 정책 추가 | 무중단 전환·비상 폴백 |

- 잘못된 값은 전부 `kv`로 폴백한다(`resolveBackendMode`).
- KV 네임스페이스(`CMDQ`·`RESULTS`)와 `wrangler.toml`의 KV 바인딩은 삭제하지 않는다. DO 바인딩은 PR 4에서 **덧붙인다**:

```toml
[[durable_objects.bindings]]
name = "COMMAND_DO"
class_name = "CommandQueueDO"

[[migrations]]
tag = "v1"
new_classes = ["CommandQueueDO"]
```

- `[vars] COMMAND_BACKEND = "kv"`가 기본값이다. 비밀이 아니므로 `[vars]`에 둔다(토큰은 여전히 secret).

### 8.2 전환 절차 (KV → DO, PR 8)

1. **사전 확인**: KV 큐 비우기(drain) — `GET /status`의 `queueLen`이 0이 되거나 마지막 `POST /cmd` 뒤 TTL 120초 경과를 기다린다. 진행 중 명령이 DO로 안 옮겨져 유실되는 것을 막는다.
2. **DO 배포**: `CommandQueueDO` 클래스·바인딩·`[[migrations]]`를 포함해 배포. 첫 `idFromName("default")` 요청에서 `schema_migrations` 부트스트랩과 v1·v2 마이그레이션이 실행된다(실패하면 DO 요청이 오류 — Worker는 `kv` 모드라 영향 0).
3. **auto 관찰**: `COMMAND_BACKEND=auto`로 바꿔 배포 → DO로 라우팅되기 시작. `/health`·`/status`·`/cmd`·`/next`·`/result` 왕복과 DO 메트릭(요청·행 쓰기·duration)을 24시간 관찰한다.
4. **do 확정**: 문제 없으면 `COMMAND_BACKEND=do`. KV `CMDQ`의 옛 키(`queue`)는 TTL 120초로 자연 소멸하며, `delete`조차 하지 않는다.

### 8.3 rollback 절차 (DO → KV)

1. **즉시 복구**: `COMMAND_BACKEND=kv`로 바꿔 배포(또는 Dashboard 변수 변경). `KVCommandBackend`는 기존 `store.ts`를 그대로 쓰므로 KV 경로는 전환 전과 동일하게 살아 있다(KV 데이터를 지우지 않았기 때문).
2. **전환 중 명령**: DO가 `claimed`/`running`이던 명령은 KV 쪽에 없다. rollback 하기 전에 `SELECT id, command_type, payload ... FROM commands WHERE status IN ('queued','claimed','running')`으로 확인하고, 필요하면 `POST /cmd`로 재투입한다(`dedupe_key` = 기존 id, 앱 `RecentCommandIds`로 중복 실행 방지). 급하면 진행 중 명령 수락 유실보다 rollback을 우선한다.
3. **결과**: 결과는 처음부터 끝까지 KV `RESULTS`에 있으므로 `GET /result/:id`는 전환·rollback과 무관하게 연속이다.
4. **`auto`의 의미**: PR 8에서 `auto`는 "DO 시도 → DO 바인딩 누락/DO 예외 시 KV"로 정의한다. DO에 `claimed`된 명령을 KV가 중복 배달할 수 있는 창은 앱 `RecentCommandIds`(같은 commandId 재실행 금지)가 막는다.
5. **재전환**: DO 데이터는 rollback 중에도 남는다(삭제하지 않음). 원인을 고친 뒤 8.2의 2단계부터 다시 시작한다.

---

## 9. PR 4~8 분할 로드맵

| PR | 범위 | 주요 산출물 | 완료 기준 |
| --- | --- | --- | --- |
| **PR 3** (이번) | DO 스키마 + backend interface | `worker/src/backend/{types,do-schema,kv-backend,do-backend,factory}.ts`, `AI/DESIGN-durable-objects.md`, `worker/test/do-schema.test.ts` | typecheck·테스트 전수 통과, `app/`·`AndroidManifest.xml`·`upload.ts`·`contracts/commands.json`·`store.ts`·`wrangler.toml` 변경 0줄, 기본값 `kv` |
| **PR 4** | DO command queue | `CommandQueueDO`(SQLite-backed DO 클래스), 마이그레이션 실행(`pendingMigrations`), `enqueueCommand`·`takeNextCommand`·`queueLength`·`getCommand`·`getDeviceState`, `wrangler.toml` `COMMAND_DO` 바인딩 | 상태 `queued→claimed→running→success/failed/expired/cancelled`, 원자적 claim, **빈 폴링 쓰기 0회**, 단일 DO 1개, DO 단위 테스트 |
| **PR 5** | dedupe + TTL + limited retry + lease | `dedupe_key` 중복 처리, `expires_at` 지연 정리 + alarm(있을 때만), `lease_until` 회수, `attempt_count` 최대 3회, terminal 행 정리 | 중복 `POST /cmd` 1회 실행, lease 만료 재배달·최대 시도 후 `failed`, TTL 만료 `expired` |
| **PR 6** | Android reconnect / command recovery | 앱 재연결 시 미결 명령 결과 재전송·`GET /result/:id` 확인, `RecentCommandIds` 연동, 재시작 복구 | 네트워크 단절·앱 강제 재시작 뒤 명령 1회 실행·결과 회수 (실기기 검증 항목과 연결) |
| **PR 7** | `needs_login` pause/resume | 기기 로그인 감지·로컬 알림·안전 종료, `pauseQueue`/`resumeQueue` 라우트 연결, `/status`의 `queueState`·`pausedReason`·`loginRequired` | §7 흐름: pause → 알림 → 로그인 → resume 뒤 큐 재개, paused 중 `POST /cmd` 409 |
| **PR 8** | KV fallback / feature flag | `createCommandBackend` 라우팅을 `index.ts`에 배선, `[vars] COMMAND_BACKEND`(초기 `kv`), `auto`의 DO 오류 시 KV 폴백, 전환·rollback 절차 문서 반영 | 기본 `kv` 유지, `do`·`auto` 전환·rollback 리허설, KV 데이터 보존 |
| (PR 9) | CI 강화 | `drafts/kkabi-remote-web-ci.yml` 등록, build/lint/test/DO schema 검증(`do-schema.test.ts`) | CI에서 Worker typecheck·test 통과 |

각 PR은 `main` 병합 뒤에도 기존 API 계약·명령 형식·권한 7종·`mediaPlayback` 재분류 금지 원칙을 유지한다.

---

## 10. 위험과 미확인

- **DO 실배포·실측 미실시**: PR 3은 스키마·인터페이스·순수 검증·`node:sqlite` 로컬 실행 검증만 했다. Cloudflare Durable Objects 실제 `ctx.storage.sql.exec` 동작·`[[migrations]]`·`idFromName`·alarm·메트릭은 PR 4 이후 실배포에서 확인한다.
- **실기기 14항목 전부 `미확인` 유지**: 최소 밝기·화면 꺼짐·OLED 장시간·watchdog·업로드·`dataSync` FGS·6시간 제한·`onTimeout`·네트워크 재연결·앱 강제 재시작·Worker 재연결·명령 중복 방지·명령 유실 방지·`needs_login` — DO 전환의 효과(명령 유실 방지·`needs_login`)도 실기기에서 확인 전에는 완료로 보고하지 않는다.
- **무료 한도 수치 출처**: Cloudflare 공식 문서(2026-12-23 확인) 기준. 요금·정책은 바뀔 수 있으므로 PR 4 배포 전 Dashboard의 사용량·한도를 한 번 더 확인한다. `rows read`는 공식 문서 5,000,000/일을 기준으로 계산했다(요금 페이지 표현과 차이가 있을 수 있음).
- **Duration 128MB 가정**: 24시간 활성 시 단일 DO 1개가 85%를 쓰는 계산이다. 실제 청구는 활성 시간과 eviction에 따르지만, 무료 한도 안에 머물려면 **객체를 늘리지 않는다**.
- **KV 어댑터의 비대칭**: `getCommand`·`getDeviceState`·`pauseQueue`/`resumeQueue`는 KV 모드에서 제한적이다(`unsupported`·근사치). DO 전환 전 기능은 이 예외를 전제로 설계한다.
- **타입·테스트 환경**: `node:sqlite`는 Node 22.5+ 실험 기능으로 실행 시 `ExperimentalWarning`을 stderr에 내지만 테스트 결과에 영향이 없다. 내장 SQLite가 없거나 차단된 런타임에서는 SQLite 실행 테스트 3건이 skip된다.

---

## 11. DO 1단계 구현 노트 (2026-12-25, `feat/worker-do-relay-stage1`)

PR 3 골격 위에 **relay 1대 선전환 준비**를 구현했다. `app/`·`tools/`·`.github/`·`contracts/` 0줄 변경. 실배포·Cloudflare 계정 변경은 하지 않았다.

### 11.1 파일과 배선

| 파일 | 내용 |
| --- | --- |
| `worker/src/backend/command-queue-do.ts` (신규) | `CommandQueueSql`(`SqlStorage`만 의존하는 SQL 로직) + `CommandQueueDO`(`DurableObject`, 내부 JSON op `POST /op`) |
| `worker/src/backend/do-backend.ts` | `DOCommandBackend` 구현 — DO stub 내부 op 호출, 결과·관측은 KV/아이솔레이트 메모리 그대로. 바인딩이 없으면 `DoBindingUnavailableError`(code `do_binding_unavailable`) |
| `worker/src/backend/factory.ts` | 옵트인 게이트 `resolveBackendSelection` — 기본 KV, 바인딩 없음·허용 목록 밖은 KV 폴백(`do_binding_missing`·`do_relay_not_allowlisted`·`do_enabled`) |
| `worker/src/backend/do-schema.ts` | v3 `command_meta` append-only 마이그레이션(v0.7.0 선택 필드 `issuedAt`·`expiresAt`·`attempt` 보존 — §5.3 "`attempt` 필드 보존 — 계약 무변경"). v1·v2는 그대로 |
| `worker/src/index.ts` | `createCommandBackend(env)` 배선(`/cmd`·`/next`·`/result`·`/result/:id`·`/status`), `CommandQueueDO` export, `GET /health`에 `backend`·`backendReason` 추가 필드, paused 중 `POST /cmd` → `409 queue_paused` |
| `worker/src/store.ts` | `Env`에 옵션 필드 추가 + `runtimeFor`가 `CMDQ` 없는 테스트 env에서 `env` 자체를 키로 쓰는 1줄 폴백. KV 로직·기본 동작 0줄 변경 |
| `worker/wrangler.toml` | DO 바인딩·`new_sqlite_classes` 마이그레이션·relay 1대 전환 순서·즉시 롤백을 **주석 블록**으로만 문서화(기본 배포는 바인딩 없음) |
| `worker/test/do-backend.test.ts` (신규) | DO 내부 op·빈 폴링 0쓰기·lease/TTL·중복·pause·factory 게이트·Worker 통합·KV 롤백 24개 |

### 11.2 설정 플래그 (안전한 옵트인)

- `COMMAND_BACKEND`: 없음/모름 = `kv`, `kv`, `do`, `auto`.
- `RELAY_ID`: 이 배포의 릴레이 식별자(기본 `default`).
- `DO_RELAY_ALLOWLIST`: DO를 허용하는 `RELAY_ID` 목록(쉼표 구분, 공백·대소문자 정규화). 비어 있으면 게이트 없음.
- DO로 가려면 `COMMAND_BACKEND∈{do,auto}` + `COMMAND_DO` 바인딩 + (허용 목록 통과) 모두 참. 하나라도 아니면 KV.
- **relay 1대 선전환**: relay 배포에 `COMMAND_BACKEND=auto`, `RELAY_ID=relay`, `DO_RELAY_ALLOWLIST=relay` + `wrangler.toml` DO 주석 해제. kkaba 배포는 아무것도 넣지 않거나 `RELAY_ID=kkaba`(목록 밖) → KV 유지. `GET /health`로 확인.
- **즉시 롤백**: `COMMAND_BACKEND=kv`. KV 경로·데이터·바인딩은 전환 전과 같다. DO에 남은 데이터는 보존.

### 11.3 무료 한도·Hibernation·최소 실행시간

- **빈 폴링 0쓰기**: `takeNext`는 ① `device_state` paused SELECT ② 만료/lease 만료 후보 SELECT(있을 때만 정리 UPDATE) ③ `status='queued' AND expires_at > now` SELECT 후보 0건이면 그대로 반환. UPDATE·INSERT·DELETE 없음(테스트가 `rowsWritten === 0` 확인). 관측은 isolate 메모리(`volatile: true` 유지), `device_state.last_poll_at`은 claim 전이 때만 기록.
- **alarm 미사용**: 유휴 시 DO 요청 0회. 만료·lease 회수는 다음 `/next` 폴링(또는 `getCommand`)에서 지연 정리.
- **요청당 최소 실행시간**: 한 요청의 SQL은 동기 `exec` 몇 문장(수 ms)이고 `await` 없음(DO 입력 게이트로 직렬화). 테스트도 DO 인스턴스에 동시 `/op next` 두 건을 넣어 한 건만 claim됨을 확인.
- **WebSocket Hibernation 준비**: 1단계는 앱 변경 0줄 원칙 때문에 기존 HTTP 폴링을 유지한다. Hibernation은 앱이 `/next`를 WebSocket으로 바꿀 때(`acceptWebSocket` + `serializeAttachment`, 요청 대신 메시지) 켠다 — 그때까지 DO는 요청 사이에 evict되고, 3초 고정 1대 28,800 요청/일·수 ms duration으로 무료 한도 안이다(단일 DO 객체 1개, `setAlarm` 없음 → duration 최소).

### 11.4 lease·재시도·중복

- lease: `NORMAL_LEASE_MS=45_000`(앱 `CommandGuardPolicy` 일반 45초), `UPLOAD_LEASE_MS=95_000`(업로드 95초), `lease_until = min(now + lease, expires_at)`.
- `claimed/running` + `lease_until <= now`: `attempt_count < 3` → `queued`(같은 행 재큐잉, 다음 poll에서 재claim·`attempt_count` 증가), `>= 3` → `failed`(`last_error='lease_expired'`). TTL(120초)은 3회 재시도보다 먼저 만료될 수 있고, 그때는 `expired`가 우선한다(TTL 180초 등에서는 3회 뒤 `failed` 확인).
- 중복: 같은 `id`·같은 `dedupe_key`(기본 `id`) → `duplicate:true`, 쓰기 0회. terminal 행의 중복 결과(`POST /result`)는 상태 전이·쓰기 0회. `queued → success/failed` 건너뛰기 금지.
- terminal 행 정리(유예 10분 삭제)·alarm 기반 정리는 PR 5 범위로 남긴다(현재는 행이 누적만 되며 수백/일 규모로 무료 5GB와는 거리가 멀다).

### 11.5 검증

- `npm run typecheck` 통과, `npm test` **147/147**(기존 123 + 신규 24). 기존 123개 중 PR 3 골격 시절 기대(“`do`는 모드만 보고 DO”·“DOCommandBackend 미구현”) 5건은 DO 1단계 동작에 맞춰 갱신했다.
- 아직 남은 실배포 확인: 실제 `narcionv.workers.dev` 하루 요청량 기준선 → relay 1대만 전환 → `/health` `backend:do`·DO 메트릭(요청·rows written·duration) 관찰 → Hibernation/eviction 실측 → kkaba 적용. 실기기 14항목은 전부 `미확인` 유지.


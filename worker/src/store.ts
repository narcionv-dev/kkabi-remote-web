/**
 * KV 저장소 계층 — 명령 큐(`CMDQ`)와 결과(`RESULTS`).
 *
 * ## 왜 단일 키 큐인가 (list 금지)
 * Cloudflare KV 무료 플랜은 `list`가 **1,000회/일**인데 `get`은 **100,000회/일**입니다.
 * 앱이 3초마다 `GET /next`로 폴링하면 `list`만으로 하루 28,800회가 나가 한도를 넘고,
 * 한도를 넘는 순간 `list`가 예외를 던져 `GET /next`가 500으로 막힙니다(2026-12-16 실장애).
 * 그래서 큐는 **키 하나(`queue`)에 `RelayCommand[]` JSON 배열**로 두고 `get`·`put`·`delete`만 씁니다.
 * 비어 있는 큐의 폴링은 `get` 1회뿐이고 쓰기·삭제는 0회입니다.
 *
 * ## 순서
 * 배열은 `at`(넣은 시각) 오름차순으로 정렬해 두고, 꺼낼 때 앞에서 하나씩 가져갑니다.
 * (`at`이 같으면 `id` 사전순 — 결정적 순서를 위해.)
 *
 * ## 한계
 * KV에는 원자적 pop/CAS가 없습니다. 키 하나를 읽고-고쳐-쓰는 방식이라 동시에 두 폴러가
 * 같은 명령을 집을 수 있습니다. 그래서 앱도 최근 처리 id 집합(`RecentCommandIds`)으로
 * 한 번 더 걸러 이중 실행을 막습니다(README "중복 실행 방지" 참고).
 * 엄격한 1회 실행이 필요해지면 Durable Object로 옮기면 되고, API 계약은 그대로 둘 수 있습니다.
 */

import {
  UNKNOWN_DEVICE_STATUS,
  isCommandName,
  sanitizeDeviceStatus,
  type DeviceStatus,
  type RelayCommand,
  type RelayMode,
  type RelayPoll,
  type RelayProcess,
  type RelayResult,
  type RelayScreen,
  type RelayWebview,
} from "./commands.ts";

export interface Env {
  CMDQ: KVNamespace;
  RESULTS: KVNamespace;
  RELAY_TOKEN: string;
  /** `GET /metrics` 전용 읽기 토큰(선택) — 설정하면 이 토큰만 읽기를 허용하고, 없으면 RELAY_TOKEN을 요구한다. */
  METRICS_READ_TOKEN?: string;
  COMMAND_TTL_SECONDS?: string;
  RESULT_TTL_SECONDS?: string;
  /** v0.8.0 — 원격 파일 업로드 임시 키 TTL(초, 60~600으로 클램프). */
  FILE_TTL_SECONDS?: string;
  /** v0.9.0 DO 1단계 — 명령 백엔드 선택(`kv` 기본 · `do` · `auto`). */
  COMMAND_BACKEND?: string;
  /** v0.9.0 DO 1단계 — `CommandQueueDO` Durable Object 바인딩(옵트인, wrangler.toml 주석 참고). */
  COMMAND_DO?: DurableObjectNamespace;
  /** v0.9.0 DO 1단계 — 이 배포의 릴레이 식별자(기본 `default`)와 DO 허용 목록(쉼표 구분). */
  RELAY_ID?: string;
  DO_RELAY_ALLOWLIST?: string;
}

export const DEFAULT_COMMAND_TTL_SECONDS = 120;
export const DEFAULT_RESULT_TTL_SECONDS = 600;
/**
 * 결과 읽기 캐시 유지 시간(초) — 2분 이상 캐시 한다.
 * 결과는 한 번 저장되면 바뀌지 않으므로(명령 id당 1건) 읽기 경로는 메모리 → Cache API → KV 순으로 본다.
 * 같은 결과를 여러 번 조회해도 KV get은 첫 1회만 나간다.
 */
export const RESULT_CACHE_TTL_SECONDS = 300;
/** v0.8.0 — 업로드 임시 파일 TTL(초): 기본 600초(10분), 최소 60초, 최대 600초. */
export const DEFAULT_FILE_TTL_SECONDS = 600;
export const MIN_FILE_TTL_SECONDS = 60;
export const MAX_FILE_TTL_SECONDS = 600;
const MAX_MEMORY_RESULTS = 128;
/**
 * 대기 명령 상한(v0.5.0 PR A).
 *
 * 앱이 30초 대기(저전력) 중일 때도 큐가 무한정 불어나 KV 값·비용이 커지지 않게 막는다.
 * 만료된 항목은 자리에서 제외하고 센다. 상한을 넘으면 `POST /cmd`가 429로 거부한다.
 */
export const MAX_QUEUE_LENGTH = 32;
/** 대기 명령 전체를 담는 단일 키. `list` 없이 여기만 읽고 쓴다. */
export const QUEUE_KEY = "queue";
export const RESULT_PREFIX = "result:";
/**
 * v0.8.0 — 원격 파일 업로드 임시 키 접두사. 파일 본문은 `RESULTS` KV의 `file:<file_id>` 키에만 두고
 * 명령 큐(`queue`)에는 넣지 않는다. 단발 조회(`GET /file/:id`)가 읽자마자 삭제한다.
 */
export const FILE_PREFIX = "file:";
/** Cloudflare KV `expirationTtl`의 최소값(초). 이보다 작으면 put이 거부된다. */
const MIN_KV_TTL_SECONDS = 60;

function positiveInt(raw: string | undefined, fallback: number): number {
  const value = Number.parseInt((raw ?? "").trim(), 10);
  return Number.isFinite(value) && value > 0 ? value : fallback;
}

export function commandTtlSeconds(env: Env): number {
  return positiveInt(env.COMMAND_TTL_SECONDS, DEFAULT_COMMAND_TTL_SECONDS);
}

export function resultTtlSeconds(env: Env): number {
  return positiveInt(env.RESULT_TTL_SECONDS, DEFAULT_RESULT_TTL_SECONDS);
}

/** 파일 임시 키 TTL(초) — 기본 600초, 60~600초로 클램프한다(긴 보존 금지). */
export function fileTtlSeconds(env: Env): number {
  return Math.min(
    MAX_FILE_TTL_SECONDS,
    Math.max(MIN_FILE_TTL_SECONDS, positiveInt(env.FILE_TTL_SECONDS, DEFAULT_FILE_TTL_SECONDS)),
  );
}

/** KV 키 자체의 TTL — 만료 정리를 기다리지 않고 키가 통째로 사라지게 한다. */
function kvTtlSeconds(env: Env): number {
  return Math.max(MIN_KV_TTL_SECONDS, commandTtlSeconds(env));
}

export function resultKey(id: string): string {
  return `${RESULT_PREFIX}${id}`;
}

// ---- KV 호출 계량(v0.7.0 — 메모리 기반 추정치, KV에는 쓰지 않음) ------------
//
// Worker 런타임(아이솔레이트)이 시작된 뒤 이 프로세스가 실제로 시도한 KV 호출 수를
// 메모리에서만 센다. /status의 `kvEstimate`로 내보내며 일일 총량(여러 아이솔레이트 합산)은
// 아니다. 카운터를 KV에 저장하지 않으므로 이 지표 자체가 한도를 쓰지 않는다.

async function kvGet(env: Env, ns: "CMDQ" | "RESULTS", key: string): Promise<string | null> {
  runtimeFor(env).kv.get += 1;
  return env[ns].get(key);
}

async function kvPut(
  env: Env,
  ns: "CMDQ" | "RESULTS",
  key: string,
  value: string,
  options?: { expirationTtl?: number },
): Promise<void> {
  runtimeFor(env).kv.put += 1;
  await env[ns].put(key, value, options);
}

async function kvDelete(env: Env, ns: "CMDQ" | "RESULTS", key: string): Promise<void> {
  runtimeFor(env).kv.delete += 1;
  await env[ns].delete(key);
}

// ---- 런타임 상태(/status) — 아이솔레이트 메모리 전용, KV 쓰기 0회 --------------
//
// ## 왜 KV에 안 쓰는가
// `/next`는 유휴 7초 폴링이면 하루 12,343회다. `lastPollAt`·`queueLen`·heartbeat·ACK 같은
// 관측 상태를 KV에 쓰면 무료 put 한도(1,000/일)를 몇 분 만에 태우고, 60초 스로틀만 해도
// 86,400/60 = 1,440 put/일로 한도를 넘는다. 그래서 `/status`가 보여 주는 관측 상태는
// **모두 이 아이솔레이트의 메모리(WeakMap)에만** 두고 KV에는 절대 쓰지 않는다(list도 0회).
//
// ## 관측 한계(정직하게 표시)
// 아이솔레이트가 재시작·교체되면 메모리는 비어 `lastPollAt = null`(OFFLINE)로 보인다.
// 실제로는 다른 아이솔레이트가 폴링 중일 수 있으므로 응답에 `volatile: true`,
// `observationSource: "isolate_memory"`, `observed`를 함께 돌려준다.
// `/status`는 "Worker가 마지막으로 관측한 상태"이고 WebView를 조회하지 않으며,
// 살아 있다는 절대 보장이 아니다. 정확한 화면·WebView 상태는 `state` 명령으로 본다.
//
// ## KV 읽기
// - `/next` 폴링은 기존처럼 `queue` 키 get 1회뿐 — 상태 때문에 추가 get 없음.
// - `/status`는 메모리에 큐 길이까지 있으면 KV get 0회. 메모리가 빈 아이솔레이트이거나
//   아직 큐를 한 번도 안 봤을 때만 `queue` 키를 읽기 전용으로 1회(get) 조회한다(쓰기·삭제 없음).

export const ACTIVE_POLL_GAP_MS = 2_500;
/** 이보다 짧은 간격(같은 ms에 연달아 온 폴링·`poke()` 직후)은 모드 판단을 바꾸지 않는다. */
export const MIN_ACTIVE_POLL_GAP_MS = 200;
/** 마지막 폴링이 이보다 최근이면 ONLINE. */
export const STATUS_ONLINE_MS = 10_000;
/** 마지막 폴링이 이보다 오래되면 OFFLINE(10~30초는 STALE). */
export const STATUS_STALE_MS = 30_000;

export type HealthState = "ONLINE" | "STALE" | "OFFLINE";
export const OBSERVATION_SOURCE = "isolate_memory" as const;
/** `/status`가 볼 수 있는 관측의 한계 안내(문서·소비자용). */
export const OBSERVATION_NOTE =
  "isolate_memory: Cloudflare edge/isolate 분산으로 /next 를 처리한 isolate 와 /status 를 조회한 isolate 가 다를 수 있어, 기기가 정상이어도 observed:false · health:OFFLINE · screen:UNKNOWN · 스테일 queueLen 으로 보일 수 있습니다(2026-12-22 실측: 기기 정상·queueLen 2 스테일). 이 응답은 관측 보장이 아니며 정확한 기기 상태는 state 명령으로 확인하세요.";

export interface KvCounters {
  get: number;
  put: number;
  delete: number;
  list: number;
  since: number;
}

export interface RelayRuntime {
  firstPollAt: number | null;
  lastPollAt: number | null;
  mode: RelayMode | null;
  lastCommandAt: number | null;
  lastCommandFinishedAt: number | null;
  lastErrorAt: number | null;
  device: DeviceStatus;
  queueLen: number | null;
  kv: KvCounters;
  /** v0.8.0 — 이 아이솔레이트가 이미 소비(claim)한 file_id → 소비 시각(ms). 같은 id 재소비 방어. */
  claimedFiles: Map<string, number>;
}

/** KV 네임스페이스 바인딩별 런타임 상태(테스트의 새 env와 섞이지 않게 WeakMap). */
const runtimes = new WeakMap<object, RelayRuntime>();

export function runtimeFor(env: Env): RelayRuntime {
  // 보통은 KV 네임스페이스(CMDQ)별로 분리한다. DO 모드처럼 CMDQ가 없는 테스트 env는 env 자체를 키로 쓴다.
  const key = (env.CMDQ ?? env) as unknown as object;
  let runtime = runtimes.get(key);
  if (!runtime) {
    runtime = {
      firstPollAt: null,
      lastPollAt: null,
      mode: null,
      lastCommandAt: null,
      lastCommandFinishedAt: null,
      lastErrorAt: null,
      device: { ...UNKNOWN_DEVICE_STATUS },
      queueLen: null,
      kv: { get: 0, put: 0, delete: 0, list: 0, since: Date.now() },
      claimedFiles: new Map<string, number>(),
    };
    runtimes.set(key, runtime);
  }
  return runtime;
}

/** 마지막 폴링 경과 시간으로 관측 상태를 정한다(<10초 ONLINE · 10~30초 STALE · >30초 OFFLINE). */
export function healthFromAge(ageMs: number | null): HealthState {
  if (ageMs === null || !Number.isFinite(ageMs)) return "OFFLINE";
  if (ageMs < STATUS_ONLINE_MS) return "ONLINE";
  if (ageMs <= STATUS_STALE_MS) return "STALE";
  return "OFFLINE";
}

/**
 * `/next` 관측으로 모드를 정한다.
 * 앱 힌트(active/idle) > 방금 명령을 받았으면 active > 폴링 간격(0.2~2.5초)이면 active > 그 밖은 idle.
 */
export function inferRelayMode(
  previousLastPollAt: number | null,
  now: number,
  returnedCommand: boolean,
  hint: RelayMode | null,
  previousMode: RelayMode | null = null,
): RelayMode {
  if (hint !== null) return hint;
  if (returnedCommand) return "active";
  if (previousLastPollAt !== null) {
    const gap = now - previousLastPollAt;
    if (gap >= MIN_ACTIVE_POLL_GAP_MS && gap <= ACTIVE_POLL_GAP_MS) return "active";
    // 같은 ms에 연달아 온 폴링(poke 등)은 모드를 바꾸지 않는다.
    if (gap >= 0 && gap < MIN_ACTIVE_POLL_GAP_MS && previousMode !== null) return previousMode;
  }
  return "idle";
}

export interface PollRecordOptions {
  returnedCommand?: boolean;
  modeHint?: RelayMode | null;
  device?: Partial<DeviceStatus>;
}

/**
 * `/next` 폴링 1회를 메모리 런타임에 기록한다. KV 읽기·쓰기 0회.
 * (상태를 KV에 저장하지 않는다 — 무료 put 한도 보호.)
 */
export function recordPoll(env: Env, now: number, options: PollRecordOptions = {}): void {
  const runtime = runtimeFor(env);
  if (runtime.lastPollAt === null) runtime.firstPollAt = now;
  if (options.device) Object.assign(runtime.device, options.device);

  const mode = inferRelayMode(
    runtime.lastPollAt,
    now,
    options.returnedCommand === true,
    options.modeHint ?? null,
    runtime.mode,
  );
  runtime.lastPollAt = now;
  runtime.mode = mode;
  if (options.returnedCommand === true) runtime.lastCommandAt = now;
}

export interface ResultRecordOptions {
  ok: boolean;
  device?: Partial<DeviceStatus>;
}

/** `/result` 수신을 메모리 런타임에 기록한다(KV 쓰기 0회). */
export function recordResult(env: Env, now: number, options: ResultRecordOptions): void {
  const runtime = runtimeFor(env);
  runtime.lastCommandFinishedAt = now;
  if (!options.ok) runtime.lastErrorAt = now;
  if (options.device) Object.assign(runtime.device, options.device);
}

export interface RelayStatusResponse {
  ok: true;
  service: "kkabi-remote-web-relay";
  time: number;
  /** 이 응답이 아이솔레이트 메모리 관측이라 휘발성임을 명시. */
  volatile: true;
  observationSource: typeof OBSERVATION_SOURCE;
  /** 휘발성 관측의 한계 안내(비밀값 없음). */
  observationNote: string;
  /** 이 아이솔레이트가 폴링·명령·결과를 한 번이라도 관측했는가. */
  observed: boolean;
  alive: boolean;
  health: HealthState;
  lastPollAt: number | null;
  lastCommandAt: number | null;
  lastCommandFinishedAt: number | null;
  lastErrorAt: number | null;
  mode: RelayMode | null;
  queueLen: number;
  process: RelayProcess;
  poll: RelayPoll;
  webview: RelayWebview;
  screen: RelayScreen;
  ageMs: number | null;
  kvEstimate: KvCounters;
}

/**
 * `GET /status` 응답을 만든다 — "Worker가 마지막으로 관측한 상태"이며 WebView를 조회하지 않는다.
 * 관측 상태는 아이솔레이트 메모리에서만 읽고 KV에 쓰지 않는다.
 */
export async function readRelayStatus(env: Env, now: number = Date.now()): Promise<RelayStatusResponse> {
  const runtime = runtimeFor(env);
  const observed =
    runtime.lastPollAt !== null ||
    runtime.mode !== null ||
    runtime.lastCommandAt !== null ||
    runtime.lastCommandFinishedAt !== null;

  let queueLen: number;
  if (runtime.queueLen !== null) {
    queueLen = runtime.queueLen;
  } else {
    try {
      // 메모리가 빈 아이솔레이트에서만 — 읽기 전용 1회(get). 쓰기·삭제 없음.
      queueLen = await queueLength(env, now);
    } catch {
      queueLen = 0;
    }
  }

  const ageMs = runtime.lastPollAt !== null ? Math.max(0, now - runtime.lastPollAt) : null;
  const health = healthFromAge(ageMs);
  return {
    ok: true,
    service: "kkabi-remote-web-relay",
    time: now,
    volatile: true,
    observationSource: OBSERVATION_SOURCE,
    observationNote: OBSERVATION_NOTE,
    observed,
    alive: health !== "OFFLINE",
    health,
    lastPollAt: runtime.lastPollAt,
    lastCommandAt: runtime.lastCommandAt,
    lastCommandFinishedAt: runtime.lastCommandFinishedAt,
    lastErrorAt: runtime.lastErrorAt,
    mode: runtime.mode,
    queueLen,
    process: runtime.device.process,
    poll: runtime.device.poll,
    webview: runtime.device.webview,
    screen: runtime.device.screen,
    ageMs,
    kvEstimate: { ...runtime.kv },
  };
}

type QueueLoad =
  | { state: "empty" }
  | { state: "broken" }
  | { state: "ok"; items: RelayCommand[]; raw: string };

export function contentHash(text: string): string {
  let hash = 0x811c9dc5;
  for (let i = 0; i < text.length; i += 1) {
    hash ^= text.charCodeAt(i);
    hash = Math.imul(hash, 0x01000193) >>> 0;
  }
  return hash.toString(16).padStart(8, "0");
}

/**
 * 결과 내용 해시 — 서버 시각(`at`)은 `POST /result`마다 새로 찍히므로 비교에서 뺀다.
 * 그래서 같은 명령 id의 결과를 같은 내용으로 다시 받았을 때(중복 전송)만 해시가 같아진다.
 * (`at`을 넣으면 재전송도 매번 다른 해시가 돼 put 스킵이 동작하지 않는다.)
 */
export function resultContentHash(result: RelayResult): string {
  return contentHash(
    JSON.stringify({
      id: result.id,
      cmd: result.cmd ?? null,
      ok: result.ok,
      data: result.data ?? null,
      error: result.error ?? null,
      // v0.7.0 선택 타임스탬프도 내용의 일부 — 없으면 JSON.stringify가 생략한다.
      issuedAt: result.issuedAt,
      pickedUpAt: result.pickedUpAt,
      executedAt: result.executedAt,
      reportedAt: result.reportedAt,
      // v0.7.1 batch 요약도 내용의 일부. `duplicate`는 재전송 표시일 뿐 내용이 아니므로 뺀다.
      batch: result.batch ?? null,
    }),
  );
}

/** 배열 안의 값 하나를 검증해 명령으로 정규화한다. 깨진 값은 null. */
function normalizeCommand(value: unknown): RelayCommand | null {
  if (typeof value !== "object" || value === null || Array.isArray(value)) return null;
  const candidate = value as Partial<RelayCommand>;
  if (typeof candidate.id !== "string" || candidate.id.length === 0) return null;
  if (!isCommandName(candidate.cmd)) return null;

  const rawArgs = candidate.args;
  const args =
    typeof rawArgs === "object" && rawArgs !== null && !Array.isArray(rawArgs)
      ? (rawArgs as Record<string, unknown>)
      : {};

  return {
    id: candidate.id,
    cmd: candidate.cmd,
    args,
    at: typeof candidate.at === "number" && Number.isFinite(candidate.at) ? candidate.at : 0,
    ...(typeof candidate.issuedAt === "number" && Number.isFinite(candidate.issuedAt) && candidate.issuedAt >= 0
      ? { issuedAt: candidate.issuedAt }
      : {}),
    ...(typeof candidate.expiresAt === "number" && Number.isFinite(candidate.expiresAt)
      ? { expiresAt: candidate.expiresAt }
      : {}),
    ...(typeof candidate.attempt === "number" && Number.isInteger(candidate.attempt) && candidate.attempt >= 1 && candidate.attempt <= 100
      ? { attempt: candidate.attempt }
      : {}),
  };
}

/** `queue` 키를 읽어 유효한 모양의 항목만 남긴다. */
async function loadQueue(env: Env): Promise<QueueLoad> {
  const raw = await kvGet(env, "CMDQ", QUEUE_KEY);
  if (raw === null) return { state: "empty" };

  let parsed: unknown;
  try {
    parsed = JSON.parse(raw);
  } catch {
    return { state: "broken" };
  }
  if (!Array.isArray(parsed)) return { state: "broken" };

  const items: RelayCommand[] = [];
  for (const entry of parsed) {
    const command = normalizeCommand(entry);
    if (command !== null) items.push(command);
  }
  return { state: "ok", items, raw };
}

/**
 * 명령이 만료됐는지 본다.
 * - 명령 TTL(`at` + `COMMAND_TTL_SECONDS`)을 지났거나
 * - 선택 `expiresAt`(v0.7.0)이 있고 그 시각(<=now)이 지났으면 만료.
 */
function isExpired(command: RelayCommand, ttl: number, now: number): boolean {
  if (command.at + ttl * 1000 < now) return true;
  return typeof command.expiresAt === "number" && command.expiresAt <= now;
}

function byAge(a: RelayCommand, b: RelayCommand): number {
  if (a.at !== b.at) return a.at - b.at;
  return a.id < b.id ? -1 : a.id > b.id ? 1 : 0;
}

export type EnqueueResult = { ok: true; duplicate?: true } | { ok: false; reason: "queue_full" };

/**
 * 명령을 큐에 넣는다. 만료된 항목은 이때 함께 정리한다.
 * `get` 1회 + `put` 1회 — `list`는 쓰지 않는다.
 *
 * 대기 명령이 [MAX_QUEUE_LENGTH]건 이상이면(만료분 제외) 넣지 않고 `queue_full`을 돌려준다.
 * 호출자(`index.ts`)가 429로 응답한다.
 *
 * v0.7.1 — 같은 `id`가 이미 대기 중이면 다시 넣지 않고 `{ ok: true, duplicate: true }`를 돌려준다
 * (POST /cmd idempotency — 재시도 요청이 큐를 두 배로 불리지 않게 한다). 앱도 commandId로 한 번 더 막는다.
 */
export async function enqueueCommand(env: Env, command: RelayCommand): Promise<EnqueueResult> {
  const ttl = commandTtlSeconds(env);
  const now = Date.now();
  const runtime = runtimeFor(env);

  const loaded = await loadQueue(env);
  const items = loaded.state === "ok" ? loaded.items.filter((item) => !isExpired(item, ttl, now)) : [];
  if (items.some((item) => item.id === command.id)) {
    runtime.queueLen = items.length;
    return { ok: true, duplicate: true };
  }
  if (items.length >= MAX_QUEUE_LENGTH) {
    runtime.queueLen = items.length;
    return { ok: false, reason: "queue_full" };
  }
  items.push(command);
  items.sort(byAge);

  await writeQueueIfChanged(env, items, loaded.state === "ok" ? loaded.raw : null);
  runtime.queueLen = items.length;
  return { ok: true };
}

/**
 * 큐 배열을 KV에 쓴다. 직전 원문과 해시가 같으면 put을 건너뛴다(불필요한 write 0회).
 * 직전 원문을 모르면(새 키·깨진 값) 그냥 쓴다.
 */
async function writeQueueIfChanged(env: Env, items: RelayCommand[], previousRaw: string | null): Promise<void> {
  const body = JSON.stringify(items);
  // 원문을 그대로 비교한다 — 32비트 해시 충돌이면 바뀐 큐를 안 쓰게 돼 같은 명령이 재배달될 수 있다.
  if (previousRaw !== null && body === previousRaw) return;
  await kvPut(env, "CMDQ", QUEUE_KEY, body, { expirationTtl: kvTtlSeconds(env) });
}

/**
 * 대기 중인 명령 1건을 꺼낸다. 없으면 null.
 * - 큐가 비었으면: `get` 1회로 끝난다(쓰기·삭제 0회).
 * - 만료·깨진 항목이 섞여 있으면: 걸러내고 남은 배열을 다시 쓴다(남은 게 없으면 키를 지운다).
 *   v0.7.0부터는 항목의 `expiresAt`(있으면)도 만료 판단에 함께 쓴다.
 */
export async function takeNextCommand(env: Env): Promise<RelayCommand | null> {
  const ttl = commandTtlSeconds(env);
  const now = Date.now();
  const runtime = runtimeFor(env);

  const loaded = await loadQueue(env);
  if (loaded.state === "empty") {
    runtime.queueLen = 0;
    return null;
  }
  if (loaded.state === "broken") {
    await kvDelete(env, "CMDQ", QUEUE_KEY);
    runtime.queueLen = 0;
    return null;
  }

  const live = loaded.items.filter((item) => !isExpired(item, ttl, now));
  // enqueue가 정렬해 두지만, 배열이 밖에서 바뀌었을 수 있으니 꺼낼 때도 순서를 보장한다.
  live.sort(byAge);
  if (live.length === 0) {
    // 배열 자체는 있었지만 쓸 수 있는 항목이 없다 → 키를 비운다(빈 배열이면 그대로 둔다).
    if (loaded.items.length > 0) await kvDelete(env, "CMDQ", QUEUE_KEY);
    runtime.queueLen = 0;
    return null;
  }

  const [next, ...rest] = live;
  if (rest.length === 0) {
    await kvDelete(env, "CMDQ", QUEUE_KEY);
  } else {
    await writeQueueIfChanged(env, rest, loaded.raw);
  }
  runtime.queueLen = rest.length;
  return next;
}

/**
 * 지금 실행 가능한(만료되지 않은) 대기 명령 수 — 읽기 전용(쓰기·삭제 없음).
 * `GET /status`가 메모리에 큐 길이가 없을 때만 부른다.
 */
export async function queueLength(env: Env, now: number = Date.now()): Promise<number> {
  const ttl = commandTtlSeconds(env);
  const loaded = await loadQueue(env);
  let count = 0;
  if (loaded.state === "ok") {
    count = loaded.items.filter((item) => !isExpired(item, ttl, now)).length;
  }
  runtimeFor(env).queueLen = count;
  return count;
}

// ---- 결과 캐시(메모리 + Cache API) ----------------------------------------

interface ResultCacheEntry {
  value: string;
  hash: string;
  expiresAt: number;
}

/** KV 네임스페이스 바인딩별 메모리 캐시(테스트의 새 env와 섞이지 않게 WeakMap). */
const resultCaches = new WeakMap<object, Map<string, ResultCacheEntry>>();

function resultCacheFor(env: Env): Map<string, ResultCacheEntry> {
  const key = env.RESULTS as unknown as object;
  let cache = resultCaches.get(key);
  if (!cache) {
    cache = new Map<string, ResultCacheEntry>();
    resultCaches.set(key, cache);
  }
  return cache;
}

function pruneResultCache(cache: Map<string, ResultCacheEntry>, now: number): void {
  if (cache.size <= MAX_MEMORY_RESULTS) return;
  for (const [id, entry] of cache) {
    if (entry.expiresAt <= now) cache.delete(id);
  }
  while (cache.size > MAX_MEMORY_RESULTS) {
    const oldest = cache.keys().next().value as string | undefined;
    if (oldest === undefined) break;
    cache.delete(oldest);
  }
}

type EdgeCache = {
  match(request: Request): Promise<Response | undefined>;
  put(request: Request, response: Response): Promise<void>;
};

function edgeCache(): EdgeCache | null {
  try {
    const holder = globalThis as unknown as { caches?: { default?: EdgeCache } };
    return holder.caches?.default ?? null;
  } catch {
    return null;
  }
}

function resultCacheRequest(id: string): Request {
  // 인증 토큰·원본 URL을 캐시 키에 넣지 않는다. result id만 쓴다.
  return new Request(`https://kkabi-remote-web-cache.invalid/result/${encodeURIComponent(id)}`);
}

function parseStoredResult(raw: string): RelayResult | null {
  try {
    return JSON.parse(raw) as RelayResult;
  } catch {
    return null;
  }
}

export async function saveResult(env: Env, result: RelayResult): Promise<void> {
  const body = JSON.stringify(result);
  const hash = resultContentHash(result);
  const ttl = resultTtlSeconds(env);
  const now = Date.now();
  const cache = resultCacheFor(env);

  // 같은 결과를 다시 받은 경우(중복 전송) 해시가 같으면 KV put을 건너뛴다.
  const cached = cache.get(result.id);
  if (cached && cached.hash === hash && cached.expiresAt > now) return;

  await kvPut(env, "RESULTS", resultKey(result.id), body, { expirationTtl: ttl });
  const cacheTtl = Math.min(RESULT_CACHE_TTL_SECONDS, ttl);
  cache.set(result.id, { value: body, hash, expiresAt: now + cacheTtl * 1000 });
  pruneResultCache(cache, now);

  const edge = edgeCache();
  if (edge) {
    try {
      await edge.put(
        resultCacheRequest(result.id),
        new Response(body, {
          headers: {
            "content-type": "application/json; charset=utf-8",
            "cache-control": `public, max-age=${cacheTtl}`,
          },
        }),
      );
    } catch {
      // Cache API가 없는 런타임(테스트 등)에서는 메모리 캐시만 쓴다.
    }
  }
}

export type ResultSource = "memory" | "edge" | "kv";

export interface ReadResultOutcome {
  result: RelayResult | null;
  source: ResultSource | null;
}

export async function readResultWithSource(env: Env, id: string): Promise<ReadResultOutcome> {
  const now = Date.now();
  const cache = resultCacheFor(env);
  const cached = cache.get(id);
  if (cached) {
    if (cached.expiresAt > now) return { result: parseStoredResult(cached.value), source: "memory" };
    cache.delete(id);
  }

  const edge = edgeCache();
  const request = resultCacheRequest(id);
  if (edge) {
    try {
      const hit = await edge.match(request);
      if (hit) {
        const body = await hit.text();
        const parsed = parseStoredResult(body);
        if (parsed !== null) {
          const cacheTtl = Math.min(RESULT_CACHE_TTL_SECONDS, resultTtlSeconds(env));
          cache.set(id, { value: body, hash: resultContentHash(parsed), expiresAt: now + cacheTtl * 1000 });
          pruneResultCache(cache, now);
          return { result: parsed, source: "edge" };
        }
      }
    } catch {
      // 캐시 조회 실패는 KV 조회로 넘어간다.
    }
  }

  const raw = await kvGet(env, "RESULTS", resultKey(id));
  if (raw === null) return { result: null, source: null };
  const parsed = parseStoredResult(raw);
  if (parsed === null) return { result: null, source: null };
  const cacheTtl = Math.min(RESULT_CACHE_TTL_SECONDS, resultTtlSeconds(env));
  cache.set(id, { value: raw, hash: resultContentHash(parsed), expiresAt: now + cacheTtl * 1000 });
  pruneResultCache(cache, now);
  if (edge) {
    try {
      await edge.put(
        request,
        new Response(raw, {
          headers: {
            "content-type": "application/json; charset=utf-8",
            "cache-control": `public, max-age=${cacheTtl}`,
          },
        }),
      );
    } catch {
      // 무시 — 다음 조회는 KV에서 읽는다.
    }
  }
  return { result: parsed, source: "kv" };
}

export async function readResult(env: Env, id: string): Promise<RelayResult | null> {
  return (await readResultWithSource(env, id)).result;
}

// ---- 원격 파일 업로드 임시 저장(v0.8.0) --------------------------------------
//
// `POST /upload`가 파일 본문(base64)을 `RESULTS` KV의 `file:<file_id>` 키에 짧은 TTL로 저장하고,
// `GET /file/:id`가 한 번 읽어 곧바로 삭제한다. 명령 큐(`queue`)에는 파일이 들어가지 않는다.
// `list`는 여기서도 쓰지 않는다(get·put·delete만).

export interface StoredFile {
  file_id: string;
  filename: string;
  mime: string;
  size: number;
  /** 원본 바이트의 표준 base64 문자열. */
  data: string;
  created_at: number;
  expires_at: number;
}

/** 16바이트 랜덤(128비트) 소문자 16진수 32자리 — 충돌·예측이 불가능하게 한다. */
export function newFileId(): string {
  const bytes = new Uint8Array(16);
  crypto.getRandomValues(bytes);
  let out = "";
  for (const byte of bytes) out += byte.toString(16).padStart(2, "0");
  return out;
}

export function fileKey(id: string): string {
  return `${FILE_PREFIX}${id}`;
}

export async function saveFile(env: Env, file: StoredFile): Promise<void> {
  await kvPut(env, "RESULTS", fileKey(file.file_id), JSON.stringify(file), {
    expirationTtl: fileTtlSeconds(env),
  });
}

function parseStoredFile(raw: string): StoredFile | null {
  let parsed: unknown;
  try {
    parsed = JSON.parse(raw);
  } catch {
    return null;
  }
  if (typeof parsed !== "object" || parsed === null || Array.isArray(parsed)) return null;
  const candidate = parsed as Partial<StoredFile>;
  if (typeof candidate.file_id !== "string" || candidate.file_id.length === 0) return null;
  if (typeof candidate.filename !== "string" || candidate.filename.length === 0) return null;
  if (typeof candidate.mime !== "string" || candidate.mime.length === 0) return null;
  if (typeof candidate.size !== "number" || !Number.isFinite(candidate.size) || candidate.size <= 0) return null;
  if (typeof candidate.data !== "string" || candidate.data.length === 0) return null;
  if (typeof candidate.created_at !== "number" || !Number.isFinite(candidate.created_at)) return null;
  if (typeof candidate.expires_at !== "number" || !Number.isFinite(candidate.expires_at)) return null;
  return {
    file_id: candidate.file_id,
    filename: candidate.filename,
    mime: candidate.mime,
    size: candidate.size,
    data: candidate.data,
    created_at: candidate.created_at,
    expires_at: candidate.expires_at,
  };
}

const MAX_CLAIMED_FILES = 512;
const CLAIM_RETENTION_MS = (MAX_FILE_TTL_SECONDS + 60) * 1000;

function pruneClaimedFiles(claims: Map<string, number>, now: number): void {
  if (claims.size <= MAX_CLAIMED_FILES) return;
  for (const [id, at] of claims) {
    if (now - at > CLAIM_RETENTION_MS) claims.delete(id);
  }
  while (claims.size > MAX_CLAIMED_FILES) {
    const oldest = claims.keys().next().value as string | undefined;
    if (oldest === undefined) break;
    claims.delete(oldest);
  }
}

/**
 * 파일을 단발 소비한다 — 한 번 읽으면 즉시 삭제하고, 없거나 만료·이미 소비된 파일은 `null`(404).
 *
 * 동시 소비 경합 방어:
 * - KV를 읽기 **전에** 이 아이솔레이트의 `claimedFiles`에 id를 동기적으로 표시한다. 같은 아이솔레이트로
 *   동시에 들어온 두 `GET /file/:id`는 하나만 KV를 읽고 성공하며, 다른 하나는 KV 호출 0회로 404가 된다.
 * - **claim 누수 금지** — 소비에 성공하지 못한 경로(첫 `kvGet`이 `null`, 깨진 값·만료, 삭제·조회 예외)에서는
 *   반드시 claim을 푼다. 특히 KV 최종일관성으로 `POST /upload` 직후 첫 `kvGet`이 `null`을 돌려준 경우
 *   claim을 남기면 다음 재시도까지 KV 조회 0회로 즉시 404가 돼 회복할 수 없다.
 * - 삭제(`kvDelete`)가 실패하면 파일을 내려보내지 않고 claim을 풀어 재시도할 수 있게 한다(예외 → 503).
 * - 성공한 뒤에는 claim을 남겨 같은 아이솔레이트의 재조회를 KV 호출 0회로 404 처리한다(지워진 키의
 *   늦은 전파로 같은 파일이 두 번 나가지 않게).
 * - 서로 다른 아이솔레이트가 정확히 동시에 같은 키를 읽는 창은 KV에 CAS가 없어 남는다
 *   (128비트 랜덤 id·600초 TTL·Bearer 인증으로 완화 — worker/README.md "단발 조회의 한계").
 */
export async function consumeFile(env: Env, id: string, now: number = Date.now()): Promise<StoredFile | null> {
  const runtime = runtimeFor(env);
  if (runtime.claimedFiles.has(id)) return null;
  runtime.claimedFiles.set(id, now);
  pruneClaimedFiles(runtime.claimedFiles, now);

  try {
    const raw = await kvGet(env, "RESULTS", fileKey(id));
    if (raw === null) {
      // 아직 다른 아이솔레이트에 전파되지 않았거나 없는 파일 — claim을 풀어 다음 GET이 다시 KV를 조회하게 한다.
      runtime.claimedFiles.delete(id);
      return null;
    }

    const file = parseStoredFile(raw);
    if (file === null || file.expires_at <= now) {
      await kvDelete(env, "RESULTS", fileKey(id));
      runtime.claimedFiles.delete(id);
      return null;
    }

    // 읽고 나서 삭제한다 — 삭제에 성공한 뒤에만 돌려준다(단발 보장). 성공 시 claim은 남긴다.
    await kvDelete(env, "RESULTS", fileKey(id));
    return file;
  } catch (error) {
    // 조회·삭제 예외 경로에서도 claim을 남기지 않는다 — 일시 오류 뒤 재시도가 막히지 않게.
    runtime.claimedFiles.delete(id);
    throw error;
  }
}

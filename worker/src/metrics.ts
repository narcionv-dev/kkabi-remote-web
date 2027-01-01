/**
 * `POST /metrics` · `GET /metrics` — S21 Termux 상태 지표(최신 1건) JSON.
 *
 * 갤럭시 홈 화면 KWGT 위젯이 읽기 전용 토큰으로 `GET /metrics`를 폴링해
 * 배터리·메모리·디스크·큐·플래그·시간대별 문구를 한 화면에 띄운다.
 *
 * - 저장: `RESULTS` KV의 단일 키 `s21_metrics_latest`에 정규화된 JSON 문자열을 **덮어쓰기**만 한다
 *   (`list` 0회, 키 추가 없음). S21 이 15분(900초)마다 push하면 하루 96 write로 무료 한도(1,000/일) 안이다.
 * - 인증: `POST /metrics`는 기존 릴레이 토큰(`RELAY_TOKEN`)만, `GET /metrics`는
 *   `METRICS_READ_TOKEN`이 설정돼 있으면 **그 토큰만**, 미설정이면 `RELAY_TOKEN`만 허용한다.
 *   둘 다 비어 있으면 어떤 요청도 통과하지 않는다(무인증 공개 금지).
 * - 검증: 본문 최대 16KB(UTF-8 바이트) · 허용 필드/타입 화이트리스트(모르는 필드·누락 필드 400) ·
 *   문자열 제어문자/길이 제한 · 비밀값 패턴(`ghp_`·`sk-`·`Bearer`·JWT 등) 포함 시 400.
 * - 선택 모듈 2개(하위 호환): `news_status`(주니어 신문 발행 상태) · `gh_status`(열린 PR·CI 요약).
 *   둘 다 생략 또는 `null` 허용 — 기존 8필드만 있는 payload 도 그대로 200 OK.
 *   저장 전에 알려진 필드만으로 새 객체를 다시 만들어 저장하므로 프로토타입 오염·임의 키가 남지 않는다.
 * - 기존 `/cmd` · `/next` · `/result` · `/status` · `/upload` · `/file/:id` 경로와 KV 큐 구조는 건드리지 않는다.
 */

import { isAuthorized } from "./auth.ts";

export const METRICS_KEY = "s21_metrics_latest";
export const MAX_METRICS_BODY_BYTES = 16 * 1024;
/** 티커 문자열 1개(제목·뉴스·일정·메모 각각) 상한 — S21 빌더 기본값(360자, 뉴스 헤드라인 5개)보다 여유를 둔다. */
export const MAX_TICKER_FIELD_CHARS = 400;
export const MAX_METRICS_FLAGS = 32;

export const METRICS_SLOTS = ["morning", "day", "evening", "night"] as const;
export type MetricsSlot = (typeof METRICS_SLOTS)[number];

export const TICKER_FIELDS = ["title", "news", "schedule", "note"] as const;
export type TickerField = (typeof TICKER_FIELDS)[number];

export const NEWS_STATUS_STATES = ["published", "pr_open", "draft", "pending", "unknown"] as const;
export type NewsStatusState = (typeof NEWS_STATUS_STATES)[number];
export const MAX_NEWS_STATUS_ISSUE = 99_999;
export const MAX_NEWS_STATUS_PR = 999_999;
export const MAX_GH_STATUS_COUNT = 1_000;

export interface MetricsDevice {
  battery_pct: number | null;
  charging: boolean | null;
  temp_c: number | null;
}

export interface MetricsWorker {
  rss_mb: number | null;
  disk_free_mb: number | null;
  log_bytes: number | null;
  interval_seconds: number | null;
}

export interface MetricsQueue {
  open: number;
  running: number;
  done: number;
  failed: number;
}

export interface MetricsAi {
  provider: string | null;
  configured: boolean;
  groq: boolean;
  openrouter: boolean;
}

export type MetricsTickerSlot = Record<TickerField, string>;
export type MetricsTicker = Record<MetricsSlot, MetricsTickerSlot>;

/** 오늘 주니어 신문 발행 상태(선택 모듈) — 작은 요약 객체 1개. */
export interface MetricsNewsStatus {
  date: string | null;
  issue: number | null;
  state: NewsStatusState;
  pr: number | null;
}

/** 열린 PR · CI 상태 요약(선택 모듈) — 작은 요약 객체 1개. */
export interface MetricsGhStatus {
  open_prs: number | null;
  ci_ok: number | null;
  ci_fail: number | null;
  ci_pending: number | null;
}

export interface MetricsPayload {
  updated_at: string;
  slot: MetricsSlot;
  device: MetricsDevice;
  worker: MetricsWorker;
  queue: MetricsQueue;
  flags: Record<string, boolean | number>;
  ai: MetricsAi;
  ticker: MetricsTicker;
  news_status?: MetricsNewsStatus | null;
  gh_status?: MetricsGhStatus | null;
}

const REQUIRED_TOP_LEVEL_KEYS = [
  "updated_at",
  "slot",
  "device",
  "worker",
  "queue",
  "flags",
  "ai",
  "ticker",
] as const;
const OPTIONAL_TOP_LEVEL_KEYS = ["news_status", "gh_status"] as const;
const NEWS_STATUS_KEYS = ["date", "issue", "state", "pr"] as const;
const GH_STATUS_KEYS = ["open_prs", "ci_ok", "ci_fail", "ci_pending"] as const;
const DATE_KEY_PATTERN = /^\d{4}-\d{2}-\d{2}$/;
const DEVICE_KEYS = ["battery_pct", "charging", "temp_c"] as const;
const WORKER_KEYS = ["rss_mb", "disk_free_mb", "log_bytes", "interval_seconds"] as const;
const QUEUE_KEYS = ["open", "running", "done", "failed"] as const;
const AI_KEYS = ["provider", "configured", "groq", "openrouter"] as const;

const ISO_8601_PATTERN =
  /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,9})?(?:Z|[+-]\d{2}:\d{2})$/;
const FLAG_KEY_PATTERN = /^[a-z][a-z0-9_.-]{0,63}$/;
const PROVIDER_PATTERN = /^[a-z0-9][a-z0-9_-]{0,31}$/;
const CONTROL_CHAR_PATTERN = /[\u0000-\u001f\u007f]/;
const LONE_SURROGATE_PATTERN = /[\uD800-\uDBFF](?![\uDC00-\uDFFF])|(?<![\uD800-\uDBFF])[\uDC00-\uDFFF]/;

/**
 * 비밀값으로 보이는 문자열 패턴 — 하나라도 걸리면 본문 전체를 400으로 거부한다(fail-closed).
 * `modules/status_metrics.py`가 `SecretRedactor`로 미리 `***` 마스킹하지만, 다른 클라이언트가
 * 실수로 키를 올려도 KV에 남지 않게 Worker에서 한 번 더 막는다.
 */
const SECRET_PATTERNS: readonly RegExp[] = [
  /-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----/,
  /\bgh[pousr]_[A-Za-z0-9]{10,}\b/,
  /\bgithub_pat_[A-Za-z0-9_]{20,}\b/,
  /\bsk-[A-Za-z0-9_-]{16,}\b/,
  /\bAIza[0-9A-Za-z_-]{20,}\b/,
  /\bxox[baprs]-[A-Za-z0-9-]{10,}\b/,
  /\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b/,
  /\b\d{8,}:[A-Za-z0-9_-]{30,}\b/,
  /\bBearer\s+(?!\*\*\*)[A-Za-z0-9._~+/=-]{8,}/i,
  /(?:api[_-]?key|access[_-]?token|relay[_-]?token|auth[_-]?token|password|passwd|secret)\s*[:=]\s*(?!\*\*\*)\S+/i,
  /[?&](?:key|api_key|token|access_token|secret|password)=(?!\*\*\*)[^&\s]+/i,
];

const MAX_SAFE_ABS_INT = 1_000_000_000;

function isPlainObject(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function hasExactKeys(record: Record<string, unknown>, keys: readonly string[]): boolean {
  const actual = Object.keys(record);
  if (actual.length !== keys.length) return false;
  for (const key of keys) {
    if (!Object.prototype.hasOwnProperty.call(record, key)) return false;
  }
  return true;
}

function isFiniteNumberInRange(value: unknown, min: number, max: number): value is number {
  return typeof value === "number" && Number.isFinite(value) && value >= min && value <= max;
}

function isSafeIntegerInRange(value: unknown, min: number, max: number): value is number {
  return typeof value === "number" && Number.isSafeInteger(value) && value >= min && value <= max;
}

function isNullableNumberInRange(value: unknown, min: number, max: number): value is number | null {
  return value === null || isFiniteNumberInRange(value, min, max);
}

function isNullableIntegerInRange(value: unknown, min: number, max: number): value is number | null {
  return value === null || isSafeIntegerInRange(value, min, max);
}

function isNullableBoolean(value: unknown): value is boolean | null {
  return value === null || typeof value === "boolean";
}

/** `YYYY-MM-DD` 형식이면서 실제 달력에 있는 날짜인지 확인한다. */
function isValidDateKey(value: unknown): value is string {
  if (typeof value !== "string" || !DATE_KEY_PATTERN.test(value)) return false;
  const year = Number.parseInt(value.slice(0, 4), 10);
  const month = Number.parseInt(value.slice(5, 7), 10);
  const day = Number.parseInt(value.slice(8, 10), 10);
  if (year < 1970 || year > 9999 || month < 1 || month > 12 || day < 1 || day > 31) return false;
  const date = new Date(Date.UTC(year, month - 1, day));
  return (
    date.getUTCFullYear() === year &&
    date.getUTCMonth() === month - 1 &&
    date.getUTCDate() === day
  );
}

/** 문자열 길이(UTF-16 단위) · 제어문자 · 고아 서로게이트 검사. 통과하면 원문 그대로 돌려준다. */
function validText(value: unknown, maxChars: number): string | null {
  if (typeof value !== "string") return null;
  if (value.length > maxChars) return null;
  if (CONTROL_CHAR_PATTERN.test(value)) return null;
  if (LONE_SURROGATE_PATTERN.test(value)) return null;
  return value;
}

/** 객체 안의 모든 문자열(값·키)에서 비밀값 패턴을 찾는다. */
export function containsSecretLikeText(value: unknown): boolean {
  if (typeof value === "string") {
    return SECRET_PATTERNS.some((pattern) => pattern.test(value));
  }
  if (Array.isArray(value)) {
    return value.some((item) => containsSecretLikeText(item));
  }
  if (isPlainObject(value)) {
    for (const [key, item] of Object.entries(value)) {
      if (SECRET_PATTERNS.some((pattern) => pattern.test(key))) return true;
      if (containsSecretLikeText(item)) return true;
    }
  }
  return false;
}

export type MetricsValidationResult =
  | { ok: true; value: MetricsPayload }
  | { ok: false; error: string };

type FieldValidation<T> = { ok: true; value: T } | { ok: false; error: string };

/** 선택 모듈 `news_status` — 없으면 undefined, 있으면 null 또는 엄격 검증한 객체. */
function validateNewsStatus(value: unknown): FieldValidation<MetricsNewsStatus | null> {
  if (value === null) return { ok: true, value: null };
  if (!isPlainObject(value) || !hasExactKeys(value, NEWS_STATUS_KEYS)) {
    return { ok: false, error: "news_status는 date·issue·state·pr 만 허용합니다" };
  }
  const date = value.date;
  if (date !== null && !isValidDateKey(date)) {
    return { ok: false, error: "news_status.date는 null 또는 YYYY-MM-DD 날짜여야 합니다" };
  }
  const issue = value.issue;
  if (!isNullableIntegerInRange(issue, 0, MAX_NEWS_STATUS_ISSUE)) {
    return { ok: false, error: `news_status.issue는 null 또는 0~${MAX_NEWS_STATUS_ISSUE} 정수여야 합니다` };
  }
  const state = value.state;
  if (typeof state !== "string" || !(NEWS_STATUS_STATES as readonly string[]).includes(state)) {
    return { ok: false, error: "news_status.state는 published·pr_open·draft·pending·unknown 중 하나여야 합니다" };
  }
  const pr = value.pr;
  if (!isNullableIntegerInRange(pr, 1, MAX_NEWS_STATUS_PR)) {
    return { ok: false, error: `news_status.pr은 null 또는 1~${MAX_NEWS_STATUS_PR} 정수여야 합니다` };
  }
  return { ok: true, value: { date, issue, state: state as NewsStatusState, pr } };
}

/** 선택 모듈 `gh_status` — 없으면 undefined, 있으면 null 또는 엄격 검증한 객체. */
function validateGhStatus(value: unknown): FieldValidation<MetricsGhStatus | null> {
  if (value === null) return { ok: true, value: null };
  if (!isPlainObject(value) || !hasExactKeys(value, GH_STATUS_KEYS)) {
    return { ok: false, error: "gh_status는 open_prs·ci_ok·ci_fail·ci_pending 만 허용합니다" };
  }
  const out = {} as MetricsGhStatus;
  for (const key of GH_STATUS_KEYS) {
    const raw = value[key];
    if (!isNullableIntegerInRange(raw, 0, MAX_GH_STATUS_COUNT)) {
      return { ok: false, error: `gh_status.${key}는 null 또는 0~${MAX_GH_STATUS_COUNT} 정수여야 합니다` };
    }
    out[key] = raw;
  }
  return { ok: true, value: out };
}

/**
 * `/metrics` 본문을 엄격 검증한다. 허용 필드·타입만 통과하고, 알려진 필드만으로 새 객체를 만든다.
 * - 필수 8필드: updated_at · slot · device · worker · queue · flags · ai · ticker
 * - 선택 2필드: news_status · gh_status (생략 또는 null 허용 — 기존 8필드 payload 하위 호환)
 * - 모르는 필드·누락 필드·범위 밖 숫자·제어문자·비밀값 패턴은 거부한다.
 */
export function validateMetricsPayload(input: unknown): MetricsValidationResult {
  if (!isPlainObject(input)) return { ok: false, error: "본문은 JSON 객체여야 합니다" };
  for (const key of Object.keys(input)) {
    if (
      !(REQUIRED_TOP_LEVEL_KEYS as readonly string[]).includes(key) &&
      !(OPTIONAL_TOP_LEVEL_KEYS as readonly string[]).includes(key)
    ) {
      return { ok: false, error: "허용되지 않은 필드가 있습니다(updated_at·slot·device·worker·queue·flags·ai·ticker·선택 news_status·gh_status)" };
    }
  }
  for (const key of REQUIRED_TOP_LEVEL_KEYS) {
    if (!Object.prototype.hasOwnProperty.call(input, key)) {
      return { ok: false, error: "빠진 필드가 있습니다(updated_at·slot·device·worker·queue·flags·ai·ticker)" };
    }
  }
  if (containsSecretLikeText(input)) {
    return { ok: false, error: "비밀값으로 보이는 문자열이 포함되어 있습니다" };
  }

  const updatedAt = validText(input.updated_at, 40);
  if (updatedAt === null || !ISO_8601_PATTERN.test(updatedAt)) {
    return { ok: false, error: "updated_at은 ISO 8601 문자열이어야 합니다" };
  }

  const slot = input.slot;
  if (typeof slot !== "string" || !(METRICS_SLOTS as readonly string[]).includes(slot)) {
    return { ok: false, error: "slot은 morning·day·evening·night 중 하나여야 합니다" };
  }
  const slotValue = slot as MetricsSlot;

  // device
  if (!isPlainObject(input.device) || !hasExactKeys(input.device, DEVICE_KEYS)) {
    return { ok: false, error: "device 필드는 battery_pct·charging·temp_c 만 허용합니다" };
  }
  const deviceInput = input.device;
  const batteryPct = deviceInput.battery_pct;
  const charging = deviceInput.charging;
  const tempC = deviceInput.temp_c;
  if (!isNullableNumberInRange(batteryPct, 0, 100)) {
    return { ok: false, error: "device.battery_pct는 null 또는 0~100 숫자여야 합니다" };
  }
  if (!isNullableBoolean(charging)) {
    return { ok: false, error: "device.charging은 null 또는 true/false여야 합니다" };
  }
  if (!isNullableNumberInRange(tempC, -50, 150)) {
    return { ok: false, error: "device.temp_c는 null 또는 -50~150 숫자여야 합니다" };
  }

  // worker
  if (!isPlainObject(input.worker) || !hasExactKeys(input.worker, WORKER_KEYS)) {
    return { ok: false, error: "worker 필드는 rss_mb·disk_free_mb·log_bytes·interval_seconds 만 허용합니다" };
  }
  const workerInput = input.worker;
  const rssMb = workerInput.rss_mb;
  const diskFreeMb = workerInput.disk_free_mb;
  const logBytes = workerInput.log_bytes;
  const intervalSeconds = workerInput.interval_seconds;
  if (!isNullableNumberInRange(rssMb, 0, 10_000_000)) {
    return { ok: false, error: "worker.rss_mb는 null 또는 0 이상 숫자여야 합니다" };
  }
  if (!isNullableNumberInRange(diskFreeMb, 0, 1_000_000_000)) {
    return { ok: false, error: "worker.disk_free_mb는 null 또는 0 이상 숫자여야 합니다" };
  }
  if (!isNullableIntegerInRange(logBytes, 0, 1_000_000_000_000)) {
    return { ok: false, error: "worker.log_bytes는 null 또는 0 이상 정수여야 합니다" };
  }
  if (!isNullableIntegerInRange(intervalSeconds, 10, 86_400)) {
    return { ok: false, error: "worker.interval_seconds는 null 또는 10~86400 정수여야 합니다" };
  }

  // queue
  if (!isPlainObject(input.queue) || !hasExactKeys(input.queue, QUEUE_KEYS)) {
    return { ok: false, error: "queue 필드는 open·running·done·failed 만 허용합니다" };
  }
  const queueInput = input.queue;
  const openCount = queueInput.open;
  const runningCount = queueInput.running;
  const doneCount = queueInput.done;
  const failedCount = queueInput.failed;
  if (!isSafeIntegerInRange(openCount, 0, 1_000_000)) {
    return { ok: false, error: "queue.open은 0 이상 정수여야 합니다" };
  }
  if (!isSafeIntegerInRange(runningCount, 0, 1_000_000)) {
    return { ok: false, error: "queue.running은 0 이상 정수여야 합니다" };
  }
  if (!isSafeIntegerInRange(doneCount, 0, 1_000_000)) {
    return { ok: false, error: "queue.done은 0 이상 정수여야 합니다" };
  }
  if (!isSafeIntegerInRange(failedCount, 0, 1_000_000)) {
    return { ok: false, error: "queue.failed는 0 이상 정수여야 합니다" };
  }

  // flags
  if (!isPlainObject(input.flags)) return { ok: false, error: "flags는 객체여야 합니다" };
  const flagEntries = Object.entries(input.flags);
  if (flagEntries.length > MAX_METRICS_FLAGS) {
    return { ok: false, error: `flags는 최대 ${MAX_METRICS_FLAGS}개까지만 허용합니다` };
  }
  const flags: Record<string, boolean | number> = {};
  for (const [key, value] of flagEntries) {
    if (!FLAG_KEY_PATTERN.test(key)) {
      return { ok: false, error: "flags의 키는 소문자·숫자·_·.·- 만 허용합니다(최대 64자)" };
    }
    if (typeof value === "boolean") {
      flags[key] = value;
    } else if (
      typeof value === "number" &&
      Number.isSafeInteger(value) &&
      Math.abs(value) <= MAX_SAFE_ABS_INT
    ) {
      flags[key] = value;
    } else {
      return { ok: false, error: "flags의 값은 true/false 또는 정수만 허용합니다" };
    }
  }

  // ai
  if (!isPlainObject(input.ai) || !hasExactKeys(input.ai, AI_KEYS)) {
    return { ok: false, error: "ai 필드는 provider·configured·groq·openrouter 만 허용합니다" };
  }
  const aiInput = input.ai;
  let provider: string | null = null;
  const providerInput = aiInput.provider;
  if (providerInput !== null) {
    if (typeof providerInput !== "string" || !PROVIDER_PATTERN.test(providerInput)) {
      return { ok: false, error: "ai.provider는 null 또는 소문자 provider 이름이어야 합니다" };
    }
    provider = providerInput;
  }
  const configured = aiInput.configured;
  const groq = aiInput.groq;
  const openrouter = aiInput.openrouter;
  if (typeof configured !== "boolean") {
    return { ok: false, error: "ai.configured는 true/false여야 합니다" };
  }
  if (typeof groq !== "boolean") {
    return { ok: false, error: "ai.groq는 true/false여야 합니다" };
  }
  if (typeof openrouter !== "boolean") {
    return { ok: false, error: "ai.openrouter는 true/false여야 합니다" };
  }

  // ticker
  if (!isPlainObject(input.ticker) || !hasExactKeys(input.ticker, METRICS_SLOTS)) {
    return { ok: false, error: "ticker는 morning·day·evening·night 네 슬롯만 허용합니다" };
  }
  const ticker = {} as MetricsTicker;
  for (const slotKey of METRICS_SLOTS) {
    const slotValue = input.ticker[slotKey];
    if (!isPlainObject(slotValue) || !hasExactKeys(slotValue, TICKER_FIELDS)) {
      return { ok: false, error: `ticker.${slotKey}는 title·news·schedule·note 만 허용합니다` };
    }
    const entry = {} as MetricsTickerSlot;
    for (const field of TICKER_FIELDS) {
      const text = validText(slotValue[field], MAX_TICKER_FIELD_CHARS);
      if (text === null) {
        return { ok: false, error: `ticker.${slotKey}.${field}는 ${MAX_TICKER_FIELD_CHARS}자 이하 문자열이어야 합니다(제어문자 불가)` };
      }
      entry[field] = text;
    }
    ticker[slotKey] = entry;
  }

  // 선택 2필드 — 없으면 결과에서도 생략해 기존 8필드 payload 와 똑같이 저장한다.
  let newsStatus: MetricsNewsStatus | null | undefined;
  if (Object.prototype.hasOwnProperty.call(input, "news_status")) {
    const parsed = validateNewsStatus(input.news_status);
    if (!parsed.ok) return { ok: false, error: parsed.error };
    newsStatus = parsed.value;
  }
  let ghStatus: MetricsGhStatus | null | undefined;
  if (Object.prototype.hasOwnProperty.call(input, "gh_status")) {
    const parsed = validateGhStatus(input.gh_status);
    if (!parsed.ok) return { ok: false, error: parsed.error };
    ghStatus = parsed.value;
  }

  const value: MetricsPayload = {
    updated_at: updatedAt,
    slot: slotValue,
    device: {
      battery_pct: batteryPct,
      charging,
      temp_c: tempC,
    },
    worker: {
      rss_mb: rssMb,
      disk_free_mb: diskFreeMb,
      log_bytes: logBytes,
      interval_seconds: intervalSeconds,
    },
    queue: {
      open: openCount,
      running: runningCount,
      done: doneCount,
      failed: failedCount,
    },
    flags,
    ai: {
      provider,
      configured,
      groq,
      openrouter,
    },
    ticker,
  };
  if (newsStatus !== undefined) value.news_status = newsStatus;
  if (ghStatus !== undefined) value.gh_status = ghStatus;
  return { ok: true, value };
}

export type MetricsBodyResult =
  | { ok: true; value: MetricsPayload; serialized: string }
  | { ok: false; status: number; error: string };

/**
 * `POST /metrics` 본문을 읽는다. 상한은 **UTF-8 바이트 기준 16KB**다.
 * 크기 초과 413 · 빈 본문/잘못된 UTF-8/JSON/검증 실패 400.
 */
export async function readMetricsBody(request: Request): Promise<MetricsBodyResult> {
  const declared = Number.parseInt(request.headers.get("content-length") ?? "", 10);
  if (Number.isFinite(declared) && declared > MAX_METRICS_BODY_BYTES) {
    return { ok: false, status: 413, error: "본문이 너무 큽니다(최대 16KB)" };
  }

  let bytes: Uint8Array;
  try {
    bytes = new Uint8Array(await request.arrayBuffer());
  } catch {
    return { ok: false, status: 400, error: "요청 본문을 읽지 못했습니다" };
  }
  if (bytes.byteLength === 0) return { ok: false, status: 400, error: "요청 본문이 비어 있습니다" };
  if (bytes.byteLength > MAX_METRICS_BODY_BYTES) {
    return { ok: false, status: 413, error: "본문이 너무 큽니다(최대 16KB)" };
  }

  let text: string;
  try {
    text = new TextDecoder("utf-8", { fatal: true, ignoreBOM: false }).decode(bytes);
  } catch {
    return { ok: false, status: 400, error: "본문이 UTF-8 텍스트가 아닙니다" };
  }

  let parsed: unknown;
  try {
    parsed = JSON.parse(text);
  } catch {
    return { ok: false, status: 400, error: "JSON 형식이 아닙니다" };
  }

  const validated = validateMetricsPayload(parsed);
  if (!validated.ok) return { ok: false, status: 400, error: validated.error };
  return { ok: true, value: validated.value, serialized: JSON.stringify(validated.value) };
}

/**
 * 읽기 권한 판정 — `METRICS_READ_TOKEN`이 비어 있지 않으면 **그 토큰만** 허용하고,
 * 미설정이면 기존 `RELAY_TOKEN`을 요구한다. 둘 다 없으면 false(무인증 공개 금지).
 */
export async function isMetricsReadAuthorized(
  request: Request,
  env: { RELAY_TOKEN?: string; METRICS_READ_TOKEN?: string },
): Promise<boolean> {
  const readToken = (env.METRICS_READ_TOKEN ?? "").trim();
  if (readToken.length > 0) return isAuthorized(request, readToken);
  return isAuthorized(request, env.RELAY_TOKEN);
}

/**
 * `/metrics` (S21 상태 위젯용 최신 지표 JSON) 단위 테스트.
 *
 * 검증 범위:
 *   1. 순수 검증(`src/metrics.ts`) — 허용 필드/타입 화이트리스트, 필수 8필드, 숫자 범위,
 *      flags(bool/int·개수·키 형식), ticker 4슬롯×4필드, 비밀값 패턴 거부, 16KB 상한.
 *   2. HTTP(`src/index.ts`) — 인증(RELAY_TOKEN vs METRICS_READ_TOKEN, 무인증 공개 금지),
 *      404 → POST → GET 왕복, 덮어쓰기, 400/413/405/503, `list` 0회·RESULTS 단일 키만 사용.
 *   3. 기존 경로(`/health`)와 인증 경계가 그대로인지 확인.
 */

import assert from "node:assert/strict";
import { test } from "node:test";

import worker, { type Env } from "../src/index.ts";
import {
  MAX_METRICS_BODY_BYTES,
  MAX_METRICS_FLAGS,
  MAX_TICKER_FIELD_CHARS,
  METRICS_KEY,
  containsSecretLikeText,
  isMetricsReadAuthorized,
  readMetricsBody,
  validateMetricsPayload,
  type MetricsPayload,
} from "../src/metrics.ts";

const TOKEN = "relay-token-0123456789abcdef";
const READ_TOKEN = "read-token-fedcba9876543210";
const BASE = "https://relay.example.workers.dev";

// ---- 메모리 KV 하네스 (`list` 없음 — 호출되면 실패) ---------------------------

interface Entry {
  value: string;
  expiresAt: number | null;
}

class FakeKV {
  readonly entries = new Map<string, Entry>();
  readonly counts = { get: 0, put: 0, delete: 0, list: 0 };
  failPut = false;
  failGetOnce = false;

  async get(key: string): Promise<string | null> {
    this.counts.get += 1;
    if (this.failGetOnce) {
      this.failGetOnce = false;
      throw new Error("kv get failed");
    }
    const entry = this.entries.get(key);
    return entry ? entry.value : null;
  }

  async put(key: string, value: string, options?: { expirationTtl?: number }): Promise<void> {
    this.counts.put += 1;
    if (this.failPut) throw new Error("kv put failed");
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

function makeEnv(overrides: Partial<Env> = {}): { env: Env; cmdq: FakeKV; results: FakeKV } {
  const cmdq = new FakeKV();
  const results = new FakeKV();
  const env = {
    CMDQ: cmdq as unknown as KVNamespace,
    RESULTS: results as unknown as KVNamespace,
    RELAY_TOKEN: TOKEN,
    ...overrides,
  } as Env;
  return { env, cmdq, results };
}

interface CallOptions {
  method?: string;
  token?: string | null;
  body?: unknown;
  rawBody?: string;
  path?: string;
  headers?: Record<string, string>;
}

function call(env: Env, options: CallOptions = {}): Promise<Response> {
  const { method = "GET", token = TOKEN, body, rawBody, path = "/metrics", headers: extra } = options;
  const headers = new Headers();
  if (token !== null) headers.set("authorization", `Bearer ${token}`);
  if (extra) {
    for (const [key, value] of Object.entries(extra)) headers.set(key, value);
  }
  let payload: string | undefined;
  if (rawBody !== undefined) {
    payload = rawBody;
  } else if (body !== undefined) {
    payload = typeof body === "string" ? body : JSON.stringify(body);
    headers.set("content-type", "application/json");
  }
  const request = new Request(`${BASE}${path}`, { method, headers, body: payload });
  return worker.fetch(request, env);
}

async function jsonOf<T>(response: Response): Promise<T> {
  return (await response.json()) as T;
}

function samplePayload(): MetricsPayload {
  return {
    updated_at: "2027-01-01T00:50:01+09:00",
    slot: "night",
    device: { battery_pct: 82, charging: true, temp_c: 31.5 },
    worker: { rss_mb: 45.2, disk_free_mb: 12345.6, log_bytes: 4096, interval_seconds: 900 },
    queue: { open: 1, running: 0, done: 12, failed: 2 },
    flags: { issue_queue: true, "mini_coder.max_tasks_per_day": 20 },
    ai: { provider: "gemini", configured: true, groq: true, openrouter: false },
    ticker: {
      morning: { title: "아침", news: "아침 뉴스", schedule: "09:00 매장", note: "우산 챙기기" },
      day: { title: "낮", news: "낮 뉴스", schedule: "점심", note: "" },
      evening: { title: "저녁", news: "저녁 뉴스", schedule: "퇴근", note: "" },
      night: { title: "밤", news: "밤 뉴스", schedule: "취침", note: "" },
    },
  };
}

function sampleNewsStatus() {
  return { date: "2027-01-01", issue: 366, state: "published" as const, pr: 104 };
}

function sampleGhStatus() {
  return { open_prs: 1, ci_ok: 3, ci_fail: 0, ci_pending: 1 };
}

// ---- 순수 검증 -------------------------------------------------------------

test("정상 payload는 그대로 통과하고 알려진 필드만 담는다", () => {
  const result = validateMetricsPayload(samplePayload());
  assert.equal(result.ok, true);
  if (result.ok) {
    assert.deepEqual(result.value, samplePayload());
    assert.deepEqual(Object.keys(result.value), [
      "updated_at",
      "slot",
      "device",
      "worker",
      "queue",
      "flags",
      "ai",
      "ticker",
    ]);
  }
});

test("null 허용 필드(배터리·RSS·디스크·로그·간격·온도)는 null로 통과한다", () => {
  const payload = samplePayload();
  payload.device = { battery_pct: null, charging: null, temp_c: null };
  payload.worker = { rss_mb: null, disk_free_mb: null, log_bytes: null, interval_seconds: null };
  payload.ai.provider = null;
  const result = validateMetricsPayload(payload);
  assert.equal(result.ok, true);
});

test("최상위 모르는 필드·누락 필드는 거부한다", () => {
  const extra = { ...samplePayload(), extra: 1 };
  assert.equal(validateMetricsPayload(extra).ok, false);

  const missing = samplePayload() as unknown as Record<string, unknown>;
  delete missing.ticker;
  assert.equal(validateMetricsPayload(missing).ok, false);

  for (const bad of [null, [], "text", 42]) {
    assert.equal(validateMetricsPayload(bad).ok, false);
  }
});

test("slot은 morning·day·evening·night만 허용한다", () => {
  for (const slot of ["morning", "day", "evening", "night"]) {
    const payload = samplePayload();
    (payload as unknown as Record<string, unknown>).slot = slot;
    assert.equal(validateMetricsPayload(payload).ok, true, slot);
  }
  for (const slot of ["dawn", "MORNING", "", null, 1]) {
    const payload = samplePayload();
    (payload as unknown as Record<string, unknown>).slot = slot;
    assert.equal(validateMetricsPayload(payload).ok, false, String(slot));
  }
});

test("updated_at은 ISO 8601 + 시간대 표기만 통과한다", () => {
  for (const value of [
    "2027-01-01T00:50:01+09:00",
    "2027-01-01T00:50:01.123+09:00",
    "2026-12-31T15:50:01Z",
  ]) {
    const payload = samplePayload();
    payload.updated_at = value;
    assert.equal(validateMetricsPayload(payload).ok, true, value);
  }
  for (const value of ["2027-01-01", "2027-01-01 00:50:01", "어제", "", "2027-01-01T00:50:01+0900"]) {
    const payload = samplePayload();
    payload.updated_at = value;
    assert.equal(validateMetricsPayload(payload).ok, false, value);
  }
});

test("device·worker·queue 숫자 범위와 타입을 엄격 검증한다", () => {
  const badCases: Array<(p: MetricsPayload) => void> = [
    (p) => ((p.device as unknown as Record<string, unknown>).battery_pct = 101),
    (p) => ((p.device as unknown as Record<string, unknown>).battery_pct = -1),
    (p) => ((p.device as unknown as Record<string, unknown>).battery_pct = "82"),
    (p) => ((p.device as unknown as Record<string, unknown>).charging = "true"),
    (p) => ((p.device as unknown as Record<string, unknown>).temp_c = 200),
    (p) => ((p.device as unknown as Record<string, unknown>).extra = 1),
    (p) => ((p.worker as unknown as Record<string, unknown>).rss_mb = -1),
    (p) => ((p.worker as unknown as Record<string, unknown>).log_bytes = 1.5),
    (p) => ((p.worker as unknown as Record<string, unknown>).interval_seconds = 5),
    (p) => ((p.worker as unknown as Record<string, unknown>).interval_seconds = 900.5),
    (p) => ((p.queue as unknown as Record<string, unknown>).open = -1),
    (p) => ((p.queue as unknown as Record<string, unknown>).running = 0.5),
    (p) => ((p.queue as unknown as Record<string, unknown>).done = "3"),
    (p) => delete (p.queue as unknown as Record<string, unknown>).failed,
    (p) => ((p.queue as unknown as Record<string, unknown>).extra = 0),
  ];
  for (const mutate of badCases) {
    const payload = samplePayload();
    mutate(payload);
    assert.equal(validateMetricsPayload(payload).ok, false, mutate.toString());
  }
});

test("flags는 bool/int 값과 안전한 키만 허용하고 개수 상한이 있다", () => {
  const boolAndInt = samplePayload();
  boolAndInt.flags = { a: true, b: false, c: 0, d: -3, e: 20 };
  assert.equal(validateMetricsPayload(boolAndInt).ok, true);

  const badValues: unknown[] = ["on", 1.5, null, {}, [], 1e12];
  for (const value of badValues) {
    const payload = samplePayload();
    payload.flags = { a: value as boolean };
    assert.equal(validateMetricsPayload(payload).ok, false, String(value));
  }

  for (const key of ["__proto__", "UPPER", "has space", "", "flag:colon"]) {
    const payload = samplePayload();
    payload.flags = { [key]: true };
    assert.equal(validateMetricsPayload(payload).ok, false, key);
  }

  const tooMany = samplePayload();
  tooMany.flags = {};
  for (let i = 0; i <= MAX_METRICS_FLAGS; i += 1) tooMany.flags[`f${i}`] = true;
  assert.equal(validateMetricsPayload(tooMany).ok, false);
});

test("ai는 provider 이름과 불리언만 허용하고 키 원문을 받지 않는다", () => {
  const bad = samplePayload();
  (bad.ai as unknown as Record<string, unknown>).provider = "Gemini API Key";
  assert.equal(validateMetricsPayload(bad).ok, false);

  const extra = samplePayload();
  (extra.ai as unknown as Record<string, unknown>).api_key = "x";
  assert.equal(validateMetricsPayload(extra).ok, false);

  const nonBool = samplePayload();
  (nonBool.ai as unknown as Record<string, unknown>).groq = "yes";
  assert.equal(validateMetricsPayload(nonBool).ok, false);
});

test("ticker는 4슬롯×4필드 문자열만 허용하고 길이·제어문자를 제한한다", () => {
  const missingField = samplePayload();
  delete (missingField.ticker.morning as unknown as Record<string, unknown>).note;
  assert.equal(validateMetricsPayload(missingField).ok, false);

  const extraSlot = samplePayload();
  (extraSlot.ticker as unknown as Record<string, unknown>).dawn = samplePayload().ticker.morning;
  assert.equal(validateMetricsPayload(extraSlot).ok, false);

  const tooLong = samplePayload();
  tooLong.ticker.day.news = "가".repeat(MAX_TICKER_FIELD_CHARS + 1);
  assert.equal(validateMetricsPayload(tooLong).ok, false);

  const maxOk = samplePayload();
  maxOk.ticker.day.news = "가".repeat(MAX_TICKER_FIELD_CHARS);
  assert.equal(validateMetricsPayload(maxOk).ok, true);

  const control = samplePayload();
  control.ticker.day.news = "줄1\n줄2";
  assert.equal(validateMetricsPayload(control).ok, false);

  const nonString = samplePayload();
  (nonString.ticker.day as unknown as Record<string, unknown>).news = 123;
  assert.equal(validateMetricsPayload(nonString).ok, false);
});

test("선택 필드 news_status·gh_status: 없으면 생략, 정상 객체·null 은 통과한다", () => {
  // 기존 8필드만 있는 payload 는 결과에도 키가 생기지 않는다(하위 호환).
  const base = validateMetricsPayload(samplePayload());
  assert.equal(base.ok, true);
  if (base.ok) {
    assert.equal("news_status" in base.value, false);
    assert.equal("gh_status" in base.value, false);
  }

  const withBoth = { ...samplePayload(), news_status: sampleNewsStatus(), gh_status: sampleGhStatus() };
  const result = validateMetricsPayload(withBoth);
  assert.equal(result.ok, true);
  if (result.ok) {
    assert.deepEqual(result.value.news_status, sampleNewsStatus());
    assert.deepEqual(result.value.gh_status, sampleGhStatus());
    assert.deepEqual(Object.keys(result.value).slice(0, 8), [
      "updated_at", "slot", "device", "worker", "queue", "flags", "ai", "ticker",
    ]);
  }

  const nulls = { ...samplePayload(), news_status: null, gh_status: null };
  const nullResult = validateMetricsPayload(nulls);
  assert.equal(nullResult.ok, true);
  if (nullResult.ok) {
    assert.equal(nullResult.value.news_status, null);
    assert.equal(nullResult.value.gh_status, null);
  }

  // 모든 하위 필드 null 허용(단 state 는 enum 필수).
  const allNull = {
    ...samplePayload(),
    news_status: { date: null, issue: null, state: "unknown", pr: null },
    gh_status: { open_prs: null, ci_ok: null, ci_fail: null, ci_pending: null },
  };
  assert.equal(validateMetricsPayload(allNull).ok, true);
});

test("news_status 상태 enum·날짜·범위·모르는 키를 엄격 검증한다", () => {
  for (const state of ["published", "pr_open", "draft", "pending", "unknown"]) {
    const ok = { ...samplePayload(), news_status: { ...sampleNewsStatus(), state } };
    assert.equal(validateMetricsPayload(ok).ok, true, state);
  }
  for (const state of ["failed", "PUBLISHED", "", null, 1]) {
    const bad = { ...samplePayload(), news_status: { ...sampleNewsStatus(), state } };
    assert.equal(validateMetricsPayload(bad).ok, false, String(state));
  }
  const boundaries: Array<Record<string, unknown>> = [
    { ...sampleNewsStatus(), date: "2027-02-30" },
    { ...sampleNewsStatus(), date: "2027-1-1" },
    { ...sampleNewsStatus(), date: "" },
    { ...sampleNewsStatus(), date: 20270101 },
    { ...sampleNewsStatus(), issue: -1 },
    { ...sampleNewsStatus(), issue: 100000 },
    { ...sampleNewsStatus(), issue: 1.5 },
    { ...sampleNewsStatus(), issue: "366" },
    { ...sampleNewsStatus(), pr: 0 },
    { ...sampleNewsStatus(), pr: 1_000_000 },
    { ...sampleNewsStatus(), pr: true },
    { ...sampleNewsStatus(), extra: 1 },
    { date: "2027-01-01", issue: 366, state: "published" },
  ];
  for (const news of boundaries) {
    const bad = { ...samplePayload(), news_status: news };
    assert.equal(validateMetricsPayload(bad).ok, false, JSON.stringify(news));
  }
  const maxOk = {
    ...samplePayload(),
    news_status: { date: "2027-12-31", issue: 99999, state: "pr_open", pr: 999999 },
  };
  assert.equal(validateMetricsPayload(maxOk).ok, true);
  const minOk = {
    ...samplePayload(),
    news_status: { date: null, issue: 0, state: "pending", pr: null },
  };
  assert.equal(validateMetricsPayload(minOk).ok, true);
});

test("gh_status 숫자 범위와 모르는 키를 엄격 검증한다", () => {
  const okZero = { ...samplePayload(), gh_status: { open_prs: 0, ci_ok: 0, ci_fail: 0, ci_pending: 0 } };
  assert.equal(validateMetricsPayload(okZero).ok, true);
  const okMax = { ...samplePayload(), gh_status: { open_prs: 1000, ci_ok: 1000, ci_fail: 1000, ci_pending: 1000 } };
  assert.equal(validateMetricsPayload(okMax).ok, true);
  const badCases: Array<Record<string, unknown>> = [
    { ...sampleGhStatus(), open_prs: -1 },
    { ...sampleGhStatus(), open_prs: 1001 },
    { ...sampleGhStatus(), ci_ok: 1.5 },
    { ...sampleGhStatus(), ci_fail: "1" },
    { ...sampleGhStatus(), ci_pending: true },
    { ...sampleGhStatus(), extra: 0 },
    { open_prs: 1, ci_ok: 1, ci_fail: 1 },
  ];
  for (const gh of badCases) {
    const bad = { ...samplePayload(), gh_status: gh };
    assert.equal(validateMetricsPayload(bad).ok, false, JSON.stringify(gh));
  }
  assert.equal(validateMetricsPayload({ ...samplePayload(), news_status: "published" }).ok, false);
  assert.equal(validateMetricsPayload({ ...samplePayload(), gh_status: [] }).ok, false);
});

test("비밀값으로 보이는 문자열이 있으면 400으로 거부한다", () => {
  const samples = [
    "ghp_ABCDEFGHIJKLMNOPQRSTUVWX",
    "github_pat_11ABCDEFG0123456789_abcdefghijklmnop",
    "sk-proj-ABCDEFGHIJKLMNOPQRSTUVWX",
    // 스캐너 오탐 방지: 실제 키 형식 문자열은 런타임에 조립한다 (가짜 샘플).
    "AI" + "za" + "0".repeat(35),
    "xoxb-1234567890-abcdefghij",
    "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c",
    "123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi",
    "Authorization: Bearer abcdef1234567890",
    "api_key=abcdef123456",
    "https://relay.example.workers.dev/metrics?token=abcdef123456",
    "-----BEGIN PRIVATE KEY-----",
  ];
  for (const sample of samples) {
    assert.equal(containsSecretLikeText(sample), true, sample);
    const payload = samplePayload();
    payload.ticker.night.note = sample;
    assert.equal(validateMetricsPayload(payload).ok, false, sample);
  }
  assert.equal(containsSecretLikeText("평범한 한국어 문장 82% · RSS 45.2MB"), false);
});

test("S21 이 SecretRedactor 로 이미 *** 마스킹한 문구는 통과한다", () => {
  for (const masked of ["api_key=***", "Bearer ***", "token=***", "secret: ***", "Authorization: ***", "ghp_***", "sk-***"]) {
    assert.equal(containsSecretLikeText(masked), false, masked);
    const payload = samplePayload();
    payload.ticker.night.note = masked;
    assert.equal(validateMetricsPayload(payload).ok, true, masked);
  }
});

test("readMetricsBody는 16KB(UTF-8 바이트) 초과를 413으로 거부한다", async () => {
  const big = "{" + " ".repeat(MAX_METRICS_BODY_BYTES) + "}";
  const request = new Request(`${BASE}/metrics`, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: big,
  });
  const result = await readMetricsBody(request);
  assert.equal(result.ok, false);
  if (!result.ok) assert.equal(result.status, 413);

  const multiByte = "가".repeat(Math.ceil(MAX_METRICS_BODY_BYTES / 3) + 10);
  assert.ok(new TextEncoder().encode(multiByte).byteLength > MAX_METRICS_BODY_BYTES);
  const request2 = new Request(`${BASE}/metrics`, { method: "POST", body: multiByte });
  const result2 = await readMetricsBody(request2);
  assert.equal(result2.ok, false);
  if (!result2.ok) assert.equal(result2.status, 413);
});

test("readMetricsBody: 빈 본문·잘못된 JSON·JSON 배열은 400", async () => {
  const empty = await readMetricsBody(new Request(`${BASE}/metrics`, { method: "POST" }));
  assert.equal(empty.ok, false);
  if (!empty.ok) assert.equal(empty.status, 400);

  const badJson = await readMetricsBody(
    new Request(`${BASE}/metrics`, { method: "POST", body: "{not json" }),
  );
  assert.equal(badJson.ok, false);
  if (!badJson.ok) assert.equal(badJson.status, 400);

  const array = await readMetricsBody(
    new Request(`${BASE}/metrics`, { method: "POST", body: "[]" }),
  );
  assert.equal(array.ok, false);
  if (!array.ok) assert.equal(array.status, 400);
});

// ---- HTTP / 인증 ----------------------------------------------------------

test("토큰이 없으면 POST·GET /metrics 모두 401 (무인증 공개 금지)", async () => {
  const { env } = makeEnv();
  const post = await call(env, { method: "POST", token: null, body: samplePayload() });
  assert.equal(post.status, 401);
  assert.equal(post.headers.get("www-authenticate"), 'Bearer realm="kkabi-remote-web"');
  const get = await call(env, { method: "GET", token: null });
  assert.equal(get.status, 401);
});

test("RELAY_TOKEN·METRICS_READ_TOKEN 둘 다 비어 있으면 GET /metrics는 401", async () => {
  const { env, results } = makeEnv({ RELAY_TOKEN: "", METRICS_READ_TOKEN: "" });
  await results.put(METRICS_KEY, JSON.stringify(samplePayload()));
  assert.equal((await call(env, { method: "GET", token: "" })).status, 401);
  assert.equal((await call(env, { method: "GET", token: "undefined" })).status, 401);
  assert.equal(results.entries.has(METRICS_KEY), true);
});

test("METRICS_READ_TOKEN이 없으면 GET은 RELAY_TOKEN으로 연다", async () => {
  const { env } = makeEnv();
  const post = await call(env, { method: "POST", body: samplePayload() });
  assert.equal(post.status, 200);
  const get = await call(env, { method: "GET", token: TOKEN });
  assert.equal(get.status, 200);
  assert.deepEqual(await jsonOf<MetricsPayload>(get), samplePayload());
  assert.equal((await call(env, { method: "GET", token: "wrong-token" })).status, 401);
});

test("METRICS_READ_TOKEN이 설정되면 GET은 그 토큰만 허용한다", async () => {
  const { env } = makeEnv({ METRICS_READ_TOKEN: READ_TOKEN });
  // POST는 RELAY_TOKEN만 허용 — 읽기 토큰으로는 못 올린다.
  const postWithRead = await call(env, { method: "POST", token: READ_TOKEN, body: samplePayload() });
  assert.equal(postWithRead.status, 401);
  const post = await call(env, { method: "POST", token: TOKEN, body: samplePayload() });
  assert.equal(post.status, 200);

  // GET은 읽기 토큰만 허용 — RELAY_TOKEN으로는 못 읽는다.
  assert.equal((await call(env, { method: "GET", token: TOKEN })).status, 401);
  const get = await call(env, { method: "GET", token: READ_TOKEN });
  assert.equal(get.status, 200);
  assert.deepEqual(await jsonOf<MetricsPayload>(get), samplePayload());
});

test("공백뿐인 METRICS_READ_TOKEN은 미설정으로 보고 RELAY_TOKEN을 요구한다", async () => {
  const { env } = makeEnv({ METRICS_READ_TOKEN: "   " });
  await call(env, { method: "POST", body: samplePayload() });
  assert.equal((await call(env, { method: "GET", token: TOKEN })).status, 200);
  assert.equal((await call(env, { method: "GET", token: "   " })).status, 401);
});

test("isMetricsReadAuthorized 직접 확인 — 형식 오류·다른 토큰은 거부", async () => {
  const request = new Request(`${BASE}/metrics`, {
    headers: { authorization: `Bearer ${READ_TOKEN}` },
  });
  assert.equal(await isMetricsReadAuthorized(request, { RELAY_TOKEN: TOKEN, METRICS_READ_TOKEN: READ_TOKEN }), true);
  assert.equal(await isMetricsReadAuthorized(request, { RELAY_TOKEN: TOKEN }), false);
  assert.equal(await isMetricsReadAuthorized(request, {}), false);
  const raw = new Request(`${BASE}/metrics`, { headers: { authorization: READ_TOKEN } });
  assert.equal(await isMetricsReadAuthorized(raw, { METRICS_READ_TOKEN: READ_TOKEN }), false);
});

// ---- HTTP / 왕복 ----------------------------------------------------------

test("지표가 없으면 GET /metrics는 404 JSON", async () => {
  const { env, results } = makeEnv();
  const response = await call(env, { method: "GET" });
  assert.equal(response.status, 404);
  const body = await jsonOf<{ ok: boolean; error: string }>(response);
  assert.equal(body.ok, false);
  assert.equal(body.error, "not_found");
  assert.equal(results.counts.put, 0);
});

test("POST → GET 왕복: 정규화 JSON을 RESULTS 단일 키에 TTL 없이 덮어쓴다", async () => {
  const { env, cmdq, results } = makeEnv({ METRICS_READ_TOKEN: READ_TOKEN });
  const first = samplePayload();
  const post = await call(env, { method: "POST", body: first });
  assert.equal(post.status, 200);
  const postBody = await jsonOf<{ ok: boolean; key: string; at: number }>(post);
  assert.equal(postBody.ok, true);
  assert.equal(postBody.key, METRICS_KEY);
  assert.ok(postBody.at > 0);

  assert.deepEqual([...results.entries.keys()], [METRICS_KEY]);
  const stored = results.entries.get(METRICS_KEY);
  assert.ok(stored);
  assert.equal(stored.expiresAt, null, "TTL 없이 최신값 유지");
  assert.equal(results.counts.put, 1);
  assert.equal(results.counts.list, 0);
  assert.equal(cmdq.counts.put, 0, "CMDQ 큐는 건드리지 않는다");
  assert.equal(cmdq.entries.size, 0);

  const get = await call(env, { method: "GET", token: READ_TOKEN });
  assert.equal(get.status, 200);
  assert.match(get.headers.get("content-type") ?? "", /^application\/json/);
  assert.equal(get.headers.get("cache-control"), "no-store");
  assert.deepEqual(await jsonOf<MetricsPayload>(get), first);

  // 두 번째 POST는 같은 키를 덮어쓴다(키 추가 없음).
  const second = samplePayload();
  second.slot = "morning";
  second.device.battery_pct = 55;
  second.ticker.morning.news = "새 아침 뉴스";
  const post2 = await call(env, { method: "POST", body: second });
  assert.equal(post2.status, 200);
  assert.deepEqual([...results.entries.keys()], [METRICS_KEY]);
  assert.equal(results.counts.put, 2);
  assert.deepEqual(await jsonOf<MetricsPayload>(await call(env, { method: "GET", token: READ_TOKEN })), second);
});

test("POST → GET 왕복: 선택 2필드가 있으면 함께 저장하고 없으면 기존 8필드만 남긴다", async () => {
  const { env, results } = makeEnv();
  const payload = { ...samplePayload(), news_status: sampleNewsStatus(), gh_status: sampleGhStatus() };
  const post = await call(env, { method: "POST", body: payload });
  assert.equal(post.status, 200);
  assert.deepEqual(await jsonOf<MetricsPayload>(await call(env, { method: "GET" })), payload);

  const eightOnly = samplePayload();
  const post2 = await call(env, { method: "POST", body: eightOnly });
  assert.equal(post2.status, 200);
  const stored = JSON.parse(results.entries.get(METRICS_KEY)?.value ?? "{}");
  assert.deepEqual(Object.keys(stored), [
    "updated_at", "slot", "device", "worker", "queue", "flags", "ai", "ticker",
  ]);

  const badNews = await call(env, {
    method: "POST",
    body: { ...samplePayload(), news_status: { ...sampleNewsStatus(), state: "weird" } },
  });
  assert.equal(badNews.status, 400);
  const badGh = await call(env, {
    method: "POST",
    body: { ...samplePayload(), gh_status: { ...sampleGhStatus(), ci_fail: 2000 } },
  });
  assert.equal(badGh.status, 400);
});

test("POST 검증 실패: 잘못된 JSON 400 · 크기 초과 413 · 비밀값/모르는 필드 400 — 저장하지 않는다", async () => {
  const { env, results } = makeEnv();
  const badJson = await call(env, { method: "POST", rawBody: "{oops" });
  assert.equal(badJson.status, 400);

  const tooBig = await call(env, { method: "POST", rawBody: "x".repeat(MAX_METRICS_BODY_BYTES + 1) });
  assert.equal(tooBig.status, 413);

  const unknown = await call(env, { method: "POST", body: { ...samplePayload(), extra: true } });
  assert.equal(unknown.status, 400);

  const secret = samplePayload();
  secret.ticker.morning.note = "relay token: ghp_ABCDEFGHIJKLMNOPQRSTUVWX";
  const secretResp = await call(env, { method: "POST", body: secret });
  assert.equal(secretResp.status, 400);
  const secretBody = await jsonOf<{ ok: boolean; error: string }>(secretResp);
  assert.equal(secretBody.ok, false);
  assert.equal(secretBody.error, "비밀값으로 보이는 문자열이 포함되어 있습니다");

  const arrayBody = await call(env, { method: "POST", body: [1, 2, 3] });
  assert.equal(arrayBody.status, 400);

  assert.equal(results.entries.size, 0);
  assert.equal(results.counts.put, 0);
});

test("POST /metrics: 허용 메서드가 아니면 405, GET에는 인증 후 Allow 헤더", async () => {
  const { env } = makeEnv();
  const put = await call(env, { method: "PUT", body: samplePayload() });
  assert.equal(put.status, 405);
  assert.equal(put.headers.get("allow"), "GET, POST");
  // 인증 없이 PUT이면 기존 경로처럼 401이 먼저다.
  const putNoAuth = await call(env, { method: "PUT", token: null, body: samplePayload() });
  assert.equal(putNoAuth.status, 401);
});

test("KV put 실패는 503, GET KV 실패는 503 — 성공을 주장하지 않는다", async () => {
  const { env, results } = makeEnv();
  results.failPut = true;
  const post = await call(env, { method: "POST", body: samplePayload() });
  assert.equal(post.status, 503);
  assert.equal(results.entries.size, 0);

  results.failPut = false;
  await call(env, { method: "POST", body: samplePayload() });
  results.failGetOnce = true;
  const get = await call(env, { method: "GET" });
  assert.equal(get.status, 503);
});

test("기존 경로 인증 경계는 그대로 — 읽기 전용 토큰으로 /health는 401, RELAY_TOKEN은 200", async () => {
  const { env } = makeEnv({ METRICS_READ_TOKEN: READ_TOKEN });
  assert.equal((await call(env, { path: "/health", token: READ_TOKEN })).status, 401);
  const health = await call(env, { path: "/health", token: TOKEN });
  assert.equal(health.status, 200);
  const body = await jsonOf<{ ok: boolean; service: string }>(health);
  assert.equal(body.ok, true);
  assert.equal(body.service, "kkabi-remote-web-relay");
});

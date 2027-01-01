/**
 * 위젯 원격 업데이트 고정 명령(`/widget/update-apply`, `/widget/update-apply/next`) 단위 테스트.
 *
 * 검증 범위:
 *   1. 인증 — 무인증·틀린 토큰 POST/GET 모두 401(응답 본문에 토큰 없음).
 *   2. POST 본문 — 빈 본문 · 공백 · `{}` 만 202, 임의 필드·배열·문자열·null·잘못된 JSON 은 400.
 *   3. 쿨다운 — 첫 POST 202 → 60초 안 중복 POST 429(retry_after_sec) → 60초 뒤 다시 202.
 *   4. GET next — 첫 조회 200(pending:true) → 재조회 204, 소비 직후 60초 안 POST 는 429.
 *   5. KV 사용 — RESULTS 단일 키 `s21_update_apply_request` 만 쓰고 `list` 는 0회, TTL 300초.
 *   6. 실패 — KV put/get 오류는 503, 405 메서드, 기존 `/health` 경로 불변.
 */

import assert from "node:assert/strict";
import { test } from "node:test";

import worker, { type Env } from "../src/index.ts";
import {
  MAX_UPDATE_APPLY_BODY_BYTES,
  UPDATE_APPLY_COOLDOWN_SECONDS,
  UPDATE_APPLY_KEY,
  UPDATE_APPLY_TTL_SECONDS,
  handleUpdateApplyNext,
  handleUpdateApplyRequest,
  parseUpdateApplyRecord,
  readUpdateApplyBody,
} from "../src/widget_update.ts";

const TOKEN = "relay-token-0123456789abcdef";
const OTHER_TOKEN = "read-token-fedcba9876543210";
const BASE = "https://relay.example.workers.dev";
const T0 = 1_800_000_000_000; // 2027-01-15T17:00:00+09:00 근처 고정 시각

// ---- 메모리 KV 하네스 (`list` 없음 — 호출되면 실패) ---------------------------

interface Entry {
  value: string;
  expiresAt: number | null;
}

class FakeKV {
  readonly entries = new Map<string, Entry>();
  readonly counts = { get: 0, put: 0, delete: 0, list: 0 };
  failPut = false;
  failGet = false;

  async get(key: string): Promise<string | null> {
    this.counts.get += 1;
    if (this.failGet) throw new Error("kv get failed");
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

function makeEnv(overrides: Partial<Env> = {}): { env: Env; results: FakeKV } {
  const results = new FakeKV();
  const env = {
    CMDQ: new FakeKV() as unknown as KVNamespace,
    RESULTS: results as unknown as KVNamespace,
    RELAY_TOKEN: TOKEN,
    ...overrides,
  } as Env;
  return { env, results };
}

interface CallOptions {
  method?: string;
  token?: string | null;
  body?: string;
  path?: string;
  headers?: Record<string, string>;
}

function call(env: Env, options: CallOptions = {}): Promise<Response> {
  const { method = "GET", token = TOKEN, body, path = "/widget/update-apply/next", headers: extra } = options;
  const headers = new Headers();
  if (token !== null) headers.set("authorization", `Bearer ${token}`);
  if (extra) {
    for (const [key, value] of Object.entries(extra)) headers.set(key, value);
  }
  const request = new Request(`${BASE}${path}`, { method, headers, body });
  return worker.fetch(request, env);
}

function postApply(env: Env, options: Omit<CallOptions, "path" | "method"> = {}): Promise<Response> {
  return call(env, { method: "POST", path: "/widget/update-apply", ...options });
}

async function jsonOf<T>(response: Response): Promise<T> {
  return (await response.json()) as T;
}

function storedRecord(kv: FakeKV): Record<string, unknown> {
  const entry = kv.entries.get(UPDATE_APPLY_KEY);
  assert.ok(entry, "s21_update_apply_request 키가 저장되어야 한다");
  return JSON.parse(entry.value) as Record<string, unknown>;
}

// ---- 인증 -------------------------------------------------------------------

test("무인증·틀린 토큰 POST /widget/update-apply 는 401", async () => {
  const { env, results } = makeEnv();
  for (const token of [null, "wrong-token", OTHER_TOKEN]) {
    const response = await postApply(env, { token, body: "" });
    assert.equal(response.status, 401, String(token));
    const body = await jsonOf<{ ok: boolean; error: string }>(response);
    assert.equal(body.ok, false);
    assert.equal(body.error, "unauthorized");
    assert.equal(JSON.stringify(body).includes(TOKEN), false);
    assert.ok(response.headers.get("www-authenticate"));
  }
  assert.equal(results.counts.put, 0);
  assert.equal(results.entries.size, 0);
});

test("무인증·틀린 토큰 GET /widget/update-apply/next 는 401", async () => {
  const { env, results } = makeEnv();
  for (const token of [null, "wrong-token", OTHER_TOKEN]) {
    const response = await call(env, { token });
    assert.equal(response.status, 401, String(token));
  }
  assert.equal(results.counts.get, 0);
});

test("RELAY_TOKEN 이 비어 있으면 어떤 요청도 통과하지 않는다", async () => {
  const { env } = makeEnv({ RELAY_TOKEN: "" });
  assert.equal((await postApply(env, { token: "", body: "" })).status, 401);
  assert.equal((await call(env, { token: "" })).status, 401);
});

// ---- POST 본문 --------------------------------------------------------------

test("빈 본문과 빈 JSON 객체 {} 만 202 로 대기 저장된다", async () => {
  for (const body of ["", "   ", "{}", " { } ", "\n{}\n"]) {
    const { env, results } = makeEnv();
    const response = await postApply(env, { body });
    assert.equal(response.status, 202, JSON.stringify(body));
    const payload = await jsonOf<{ ok: boolean; queued: boolean; cooldown_sec: number }>(response);
    assert.deepEqual(payload, { ok: true, queued: true, cooldown_sec: UPDATE_APPLY_COOLDOWN_SECONDS });
    assert.equal(UPDATE_APPLY_COOLDOWN_SECONDS, 60);
    assert.equal(UPDATE_APPLY_TTL_SECONDS, 300);
    assert.deepEqual([...results.entries.keys()], [UPDATE_APPLY_KEY]);
    const record = storedRecord(results);
    assert.equal(record.pending, true);
    assert.equal(typeof record.requested_at, "number");
    assert.equal(record.cooldown_until, (record.requested_at as number) + 60_000);
    assert.equal(results.counts.list, 0);
  }
});

test("임의 명령·필드가 있는 본문은 전부 400 이고 KV 에 아무 것도 쓰지 않는다", async () => {
  const badBodies = [
    '{"cmd":"rm -rf /"}',
    '{"action":"update_apply"}',
    '{"pending":true}',
    '{"extra":1}',
    "[]",
    "[{}]",
    '""',
    '"{}"',
    "0",
    "null",
    "true",
    "{",
    "not json",
    "x".repeat(MAX_UPDATE_APPLY_BODY_BYTES + 1),
  ];
  for (const body of badBodies) {
    const { env, results } = makeEnv();
    const response = await postApply(env, { body });
    assert.equal(response.status, 400, body.slice(0, 40));
    const payload = await jsonOf<{ ok: boolean; error: string }>(response);
    assert.equal(payload.ok, false);
    assert.equal(payload.error, "invalid_body");
    assert.equal(results.counts.put, 0);
    assert.equal(results.entries.size, 0);
  }
});

test("readUpdateApplyBody — 공백만 있는 본문은 허용, 선언된 크기 초과는 거부", async () => {
  assert.deepEqual(await readUpdateApplyBody(new Request(`${BASE}/x`, { method: "POST", body: "  \n" })), { ok: true });
  assert.deepEqual(await readUpdateApplyBody(new Request(`${BASE}/x`, { method: "POST", body: "{}" })), { ok: true });
  const oversized = new Request(`${BASE}/x`, {
    method: "POST",
    body: "{}",
    headers: { "content-length": String(MAX_UPDATE_APPLY_BODY_BYTES + 1) },
  });
  assert.equal((await readUpdateApplyBody(oversized)).ok, false);
});

// ---- 쿨다운 -----------------------------------------------------------------

test("60초 안 중복 POST 는 429 cooldown + retry_after_sec", async () => {
  const { env, results } = makeEnv();
  const first = await postApply(env, { body: "" });
  assert.equal(first.status, 202);

  const second = await postApply(env, { body: "" });
  assert.equal(second.status, 429);
  const payload = await jsonOf<{ ok: boolean; error: string; retry_after_sec: number }>(second);
  assert.equal(payload.ok, false);
  assert.equal(payload.error, "cooldown");
  assert.ok(payload.retry_after_sec >= 1 && payload.retry_after_sec <= 60, String(payload.retry_after_sec));
  assert.equal(second.headers.get("retry-after"), String(payload.retry_after_sec));
  assert.equal(results.counts.put, 1, "쿨다운 중에는 KV 를 다시 쓰지 않는다");
});

test("POST → 소비 → 60초 안 재요청도 429, 60초가 지나면 다시 202", async () => {
  const { env, results } = makeEnv();
  const kv = env.RESULTS;

  const r1 = await handleUpdateApplyRequest(
    new Request(`${BASE}/widget/update-apply`, { method: "POST", headers: { authorization: `Bearer ${TOKEN}` } }),
    env, T0,
  );
  assert.equal(r1.status, 202);

  const n1 = await handleUpdateApplyNext(
    new Request(`${BASE}/widget/update-apply/next`, { headers: { authorization: `Bearer ${TOKEN}` } }),
    env, T0 + 5_000,
  );
  assert.equal(n1.status, 200);

  // 소비 직후(쿨다운 55초 남음) 재요청 → 429, retry_after_sec ≈ 55
  const r2 = await handleUpdateApplyRequest(
    new Request(`${BASE}/widget/update-apply`, { method: "POST", headers: { authorization: `Bearer ${TOKEN}` } }),
    env, T0 + 5_000,
  );
  assert.equal(r2.status, 429);
  const body2 = await jsonOf<{ error: string; retry_after_sec: number }>(r2);
  assert.equal(body2.error, "cooldown");
  assert.equal(body2.retry_after_sec, 55);
  assert.equal(results.counts.put, 2, "최초 저장 + 소비 저장만 일어난다");

  // 거의 60초(경계 1초 전) → 여전히 429
  const r3 = await handleUpdateApplyRequest(
    new Request(`${BASE}/widget/update-apply`, { method: "POST", headers: { authorization: `Bearer ${TOKEN}` } }),
    env, T0 + 59_000,
  );
  assert.equal(r3.status, 429);

  // 정확히 60초 → 다시 202
  const r4 = await handleUpdateApplyRequest(
    new Request(`${BASE}/widget/update-apply`, { method: "POST", headers: { authorization: `Bearer ${TOKEN}` } }),
    env, T0 + 60_000,
  );
  assert.equal(r4.status, 202);
  assert.equal(storedRecord(results).pending, true);

  // 소비 없이 KV 조회만 해도 값은 그대로다
  assert.equal((await kv.get(UPDATE_APPLY_KEY)) !== null, true);
});

// ---- GET next (at-most-once 소비) -------------------------------------------

test("GET next — 대기 요청이 있으면 200 후 pending:false 로 바꾸고, 재조회는 204", async () => {
  const { env, results } = makeEnv();
  assert.equal((await postApply(env, { body: "{}" })).status, 202);
  const before = storedRecord(results);

  const first = await call(env, { method: "GET" });
  assert.equal(first.status, 200);
  const payload = await jsonOf<{ ok: boolean; pending: boolean; requested_at: number; consumed_at: number }>(first);
  assert.equal(payload.ok, true);
  assert.equal(payload.pending, true);
  assert.equal(payload.requested_at, before.requested_at);

  const after = storedRecord(results);
  assert.equal(after.pending, false);
  assert.equal(after.requested_at, before.requested_at);
  assert.equal(after.cooldown_until, before.cooldown_until, "쿨다운 타임스탬프는 유지");
  assert.equal(typeof after.consumed_at, "number");

  const second = await call(env, { method: "GET" });
  assert.equal(second.status, 204);
  assert.equal(second.body, null);
  const third = await call(env, { method: "GET" });
  assert.equal(third.status, 204);
  assert.equal(results.counts.list, 0);
});

test("소비 직후(60초 안) POST 재요청은 HTTP 경로에서도 429", async () => {
  const { env, results } = makeEnv();
  assert.equal((await postApply(env, { body: "" })).status, 202);
  assert.equal((await call(env, { method: "GET" })).status, 200);
  assert.equal((await call(env, { method: "GET" })).status, 204);
  const again = await postApply(env, { body: "{}" });
  assert.equal(again.status, 429);
  const payload = await jsonOf<{ ok: boolean; error: string; retry_after_sec: number }>(again);
  assert.equal(payload.ok, false);
  assert.equal(payload.error, "cooldown");
  assert.ok(payload.retry_after_sec >= 1 && payload.retry_after_sec <= 60);
  assert.equal(results.counts.list, 0);
});

test("GET next — 저장된 요청이 없으면 204 이고 KV 쓰기 0회", async () => {
  const { env, results } = makeEnv();
  const response = await call(env, { method: "GET" });
  assert.equal(response.status, 204);
  assert.equal(results.counts.put, 0);
  assert.equal(results.counts.get, 1);
});

test("GET next — 소비 저장이 실패하면 503(성공으로 보고하지 않는다)", async () => {
  const { env, results } = makeEnv();
  assert.equal((await postApply(env, { body: "" })).status, 202);
  results.failPut = true;
  const response = await call(env, { method: "GET" });
  assert.equal(response.status, 503);
  const payload = await jsonOf<{ ok: boolean; error: string }>(response);
  assert.equal(payload.error, "storage_error");
});

test("KV get 오류는 503 으로 안전하게 끝난다", async () => {
  const { env, results } = makeEnv();
  results.failGet = true;
  assert.equal((await postApply(env, { body: "" })).status, 503);
  assert.equal((await call(env, { method: "GET" })).status, 503);
});

test("CORRUPT 레코드는 대기 요청 없음으로 보고, 새 POST 를 막지 않는다", async () => {
  assert.equal(parseUpdateApplyRecord("not json"), null);
  assert.equal(parseUpdateApplyRecord("null"), null);
  assert.equal(parseUpdateApplyRecord("[]"), null);
  assert.equal(parseUpdateApplyRecord('{"pending":true}'), null);
  assert.deepEqual(parseUpdateApplyRecord('{"pending":true,"requested_at":1,"cooldown_until":2}'),
    { pending: true, requested_at: 1, cooldown_until: 2 });

  const { env, results } = makeEnv();
  await results.put(UPDATE_APPLY_KEY, "not json");
  const next = await call(env, { method: "GET" });
  assert.equal(next.status, 204);
  const post = await postApply(env, { body: "" });
  assert.equal(post.status, 202);
});

// ---- 메서드·기존 경로 --------------------------------------------------------

test("허용되지 않은 메서드는 405", async () => {
  const { env } = makeEnv();
  const getOnPost = await call(env, { method: "GET", path: "/widget/update-apply" });
  assert.equal(getOnPost.status, 405);
  assert.equal(getOnPost.headers.get("allow"), "POST");
  const postOnNext = await call(env, { method: "POST", path: "/widget/update-apply/next", body: "{}" });
  assert.equal(postOnNext.status, 405);
  assert.equal(postOnNext.headers.get("allow"), "GET");
});

test("기존 경로(/health·/metrics·모르는 경로)는 그대로다", async () => {
  const { env, results } = makeEnv();
  const health = await call(env, { path: "/health" });
  assert.equal(health.status, 200);
  const healthBody = await jsonOf<{ ok: boolean; service: string }>(health);
  assert.equal(healthBody.ok, true);
  assert.equal(healthBody.service, "kkabi-remote-web-relay");

  const metrics = await call(env, { path: "/metrics" });
  assert.equal(metrics.status, 404);
  assert.equal(results.entries.size, 0);

  const unknown = await call(env, { path: "/widget/update-apply/other" });
  assert.equal(unknown.status, 404);
});

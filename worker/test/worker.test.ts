/**
 * Worker 단위 테스트 — Cloudflare 런타임 없이 KV를 메모리로 흉내 내 `fetch` 핸들러를 그대로 부른다.
 *
 *   npm test          (= node --test test/*.test.ts, Node 22.18+ 타입 스트리핑)
 */

import assert from "node:assert/strict";
import { test } from "node:test";

import worker, { type Env } from "../src/index.ts";
import { commandKey, resultKey } from "../src/store.ts";

const TOKEN = "test-token-0123456789abcdef";
const BASE = "https://relay.example.workers.dev";

interface Entry {
  value: string;
  expiresAt: number | null;
}

/** KVNamespace의 필요한 부분만 구현한 메모리 저장소. */
class FakeKV {
  readonly entries = new Map<string, Entry>();

  async get(key: string): Promise<string | null> {
    const entry = this.entries.get(key);
    if (!entry) return null;
    if (entry.expiresAt !== null && entry.expiresAt <= Date.now()) {
      this.entries.delete(key);
      return null;
    }
    return entry.value;
  }

  async put(key: string, value: string, options?: { expirationTtl?: number }): Promise<void> {
    const ttl = options?.expirationTtl;
    this.entries.set(key, {
      value,
      expiresAt: typeof ttl === "number" ? Date.now() + ttl * 1000 : null,
    });
  }

  async delete(key: string): Promise<void> {
    this.entries.delete(key);
  }

  async list(options?: { prefix?: string; limit?: number }): Promise<{ keys: { name: string }[] }> {
    const prefix = options?.prefix ?? "";
    const limit = options?.limit ?? 1000;
    const names = [...this.entries.keys()]
      .filter((name) => name.startsWith(prefix))
      .sort()
      .slice(0, limit);
    return { keys: names.map((name) => ({ name })) };
  }

  keysWithPrefix(prefix: string): string[] {
    return [...this.entries.keys()].filter((name) => name.startsWith(prefix)).sort();
  }
}

function makeEnv(): { env: Env; cmdq: FakeKV; results: FakeKV } {
  const cmdq = new FakeKV();
  const results = new FakeKV();
  const env = {
    CMDQ: cmdq as unknown as KVNamespace,
    RESULTS: results as unknown as KVNamespace,
    RELAY_TOKEN: TOKEN,
  } as Env;
  return { env, cmdq, results };
}

interface CallOptions {
  method?: string;
  token?: string | null;
  body?: unknown;
  rawBody?: string;
  path?: string;
}

function call(env: Env, options: CallOptions = {}): Promise<Response> {
  const { method = "GET", token = TOKEN, body, rawBody, path = "/" } = options;
  const headers = new Headers();
  if (token !== null) headers.set("authorization", `Bearer ${token}`);
  let payload: string | undefined;
  if (rawBody !== undefined) {
    payload = rawBody;
  } else if (body !== undefined) {
    payload = JSON.stringify(body);
    headers.set("content-type", "application/json");
  }
  const request = new Request(`${BASE}${path}`, { method, headers, body: payload });
  return worker.fetch(request, env);
}

async function jsonOf<T>(response: Response): Promise<T> {
  return (await response.json()) as T;
}

// ---- 인증 ----------------------------------------------------------------

test("토큰이 없으면 401", async () => {
  const { env } = makeEnv();
  const response = await call(env, { token: null, path: "/health" });
  assert.equal(response.status, 401);
  assert.equal(response.headers.get("www-authenticate"), 'Bearer realm="kkabi-remote-web"');
});

test("토큰이 틀리면 401 — 길이가 같아도 접두사가 다르면 거부", async () => {
  const { env } = makeEnv();
  const wrongSameLength = TOKEN.slice(0, -1) + "X";
  assert.equal((await call(env, { token: wrongSameLength, path: "/health" })).status, 401);
  assert.equal((await call(env, { token: "short", path: "/health" })).status, 401);
});

test("Bearer 형식이 아니면 401", async () => {
  const { env } = makeEnv();
  const headers = new Headers({ authorization: TOKEN });
  const response = await worker.fetch(new Request(`${BASE}/health`, { headers }), env);
  assert.equal(response.status, 401);
});

test("RELAY_TOKEN이 비어 있으면 어떤 요청도 통과하지 않는다", async () => {
  const { env } = makeEnv();
  env.RELAY_TOKEN = "";
  const response = await call(env, { token: "", path: "/health" });
  assert.equal(response.status, 401);
});

test("올바른 토큰이면 health가 열린다", async () => {
  const { env } = makeEnv();
  const response = await call(env, { path: "/health" });
  assert.equal(response.status, 200);
  const body = await jsonOf<{ ok: boolean; service: string }>(response);
  assert.equal(body.ok, true);
  assert.equal(body.service, "kkabi-remote-web-relay");
});

// ---- POST /cmd -----------------------------------------------------------

test("명령을 넣으면 202와 id를 돌려주고 KV에 TTL과 함께 남는다", async () => {
  const { env, cmdq } = makeEnv();
  const response = await call(env, {
    method: "POST",
    path: "/cmd",
    body: { id: "c1", cmd: "open", args: { url: "https://vod.optic.or.kr/play" } },
  });
  assert.equal(response.status, 202);
  const body = await jsonOf<{ ok: boolean; id: string; cmd: string; at: number }>(response);
  assert.equal(body.ok, true);
  assert.equal(body.id, "c1");
  assert.equal(body.cmd, "open");
  assert.ok(body.at > 0);

  const stored = cmdq.entries.get(commandKey(body.at, "c1"));
  assert.ok(stored, "명령이 저장되어야 한다");
  assert.ok(stored.expiresAt !== null, "TTL이 걸려야 한다");
  const ttlSec = (stored.expiresAt! - Date.now()) / 1000;
  assert.ok(ttlSec > 100 && ttlSec <= 120, `TTL은 120초 근처여야 한다 (실제 ${ttlSec})`);
});

test("id를 생략하면 서버가 만든다", async () => {
  const { env } = makeEnv();
  const response = await call(env, { method: "POST", path: "/cmd", body: { cmd: "state" } });
  const body = await jsonOf<{ id: string }>(response);
  assert.match(body.id, /^[A-Za-z0-9_-]{1,64}$/);
});

test("허용되지 않은 명령은 400", async () => {
  const { env, cmdq } = makeEnv();
  const response = await call(env, { method: "POST", path: "/cmd", body: { cmd: "reboot" } });
  assert.equal(response.status, 400);
  assert.equal(cmdq.keysWithPrefix("cmd:").length, 0);
});

test("명령별 필수 인자를 검사한다", async () => {
  const { env } = makeEnv();
  const openNoUrl = await call(env, { method: "POST", path: "/cmd", body: { cmd: "open" } });
  assert.equal(openNoUrl.status, 400);
  assert.match((await jsonOf<{ error: string }>(openNoUrl)).error, /url/);

  const openHttp = await call(env, {
    method: "POST",
    path: "/cmd",
    body: { cmd: "open", args: { url: "http://vod.optic.or.kr" } },
  });
  assert.equal(openHttp.status, 400);

  const clickEmpty = await call(env, { method: "POST", path: "/cmd", body: { cmd: "click", args: {} } });
  assert.equal(clickEmpty.status, 400);

  const clickPoint = await call(env, {
    method: "POST",
    path: "/cmd",
    body: { cmd: "click", args: { x: 10, y: 20 } },
  });
  assert.equal(clickPoint.status, 202);

  const evalEmpty = await call(env, { method: "POST", path: "/cmd", body: { cmd: "eval", args: {} } });
  assert.equal(evalEmpty.status, 400);
});

test("JSON이 아니거나 본문이 비면 400", async () => {
  const { env } = makeEnv();
  assert.equal((await call(env, { method: "POST", path: "/cmd", rawBody: "not-json" })).status, 400);
  assert.equal((await call(env, { method: "POST", path: "/cmd", rawBody: "" })).status, 400);
});

// ---- GET /next -----------------------------------------------------------

test("대기 명령이 없으면 204", async () => {
  const { env } = makeEnv();
  const response = await call(env, { path: "/next" });
  assert.equal(response.status, 204);
  assert.equal(await response.text(), "");
});

test("먼저 넣은 명령이 먼저 나온다", async () => {
  const { env } = makeEnv();
  for (const id of ["a", "b", "c"]) {
    await call(env, { method: "POST", path: "/cmd", body: { id, cmd: "state" } });
    await new Promise((resolve) => setTimeout(resolve, 2));
  }

  const first = await jsonOf<{ command: { id: string } }>(await call(env, { path: "/next" }));
  const second = await jsonOf<{ command: { id: string } }>(await call(env, { path: "/next" }));
  const third = await jsonOf<{ command: { id: string } }>(await call(env, { path: "/next" }));
  assert.deepEqual([first.command.id, second.command.id, third.command.id], ["a", "b", "c"]);
  assert.equal((await call(env, { path: "/next" })).status, 204);
});

test("꺼낸 명령은 큐에서 사라지고 claim 키가 남는다", async () => {
  const { env, cmdq } = makeEnv();
  await call(env, { method: "POST", path: "/cmd", body: { id: "once", cmd: "screenshot" } });

  const response = await call(env, { path: "/next" });
  assert.equal(response.status, 200);
  const body = await jsonOf<{ command: { id: string; cmd: string; args: Record<string, unknown> } }>(response);
  assert.equal(body.command.id, "once");
  assert.equal(body.command.cmd, "screenshot");

  assert.equal(cmdq.keysWithPrefix("cmd:").length, 0);
  assert.deepEqual(cmdq.keysWithPrefix("claim:"), ["claim:once"]);
  assert.equal((await call(env, { path: "/next" })).status, 204);
});

test("만료된 명령은 꺼내지 않는다", async () => {
  const { env, cmdq } = makeEnv();
  await cmdq.put(commandKey(Date.now(), "stale"), JSON.stringify({ id: "stale", cmd: "state", args: {}, at: Date.now() }), {
    expirationTtl: 1,
  });
  const stale = cmdq.entries.get(commandKey(Date.now(), "stale"));
  assert.ok(stale);
  stale.expiresAt = Date.now() - 1;

  assert.equal((await call(env, { path: "/next" })).status, 204);
});

// ---- 결과 ----------------------------------------------------------------

test("결과를 저장하고 /result/:id로 읽는다", async () => {
  const { env, results } = makeEnv();
  const posted = await call(env, {
    method: "POST",
    path: "/result",
    body: { id: "r1", cmd: "state", ok: true, data: { url: "https://a.example", video: { paused: false } } },
  });
  assert.equal(posted.status, 201);
  assert.ok(results.entries.has(resultKey("r1")));

  const response = await call(env, { path: "/result/r1" });
  assert.equal(response.status, 200);
  const body = await jsonOf<{ id: string; ok: boolean; data: { url: string } }>(response);
  assert.equal(body.id, "r1");
  assert.equal(body.ok, true);
  assert.equal(body.data.url, "https://a.example");
});

test("실패 결과도 error와 함께 저장한다", async () => {
  const { env } = makeEnv();
  await call(env, {
    method: "POST",
    path: "/result",
    body: { id: "r2", cmd: "open", ok: false, error: "HTTPS 주소만 열 수 있습니다" },
  });
  const body = await jsonOf<{ ok: boolean; error: string }>(await call(env, { path: "/result/r2" }));
  assert.equal(body.ok, false);
  assert.equal(body.error, "HTTPS 주소만 열 수 있습니다");
});

test("결과 형식이 틀리면 400", async () => {
  const { env } = makeEnv();
  assert.equal((await call(env, { method: "POST", path: "/result", body: { ok: true } })).status, 400);
  assert.equal((await call(env, { method: "POST", path: "/result", body: { id: "x" } })).status, 400);
  assert.equal(
    (await call(env, { method: "POST", path: "/result", body: { id: "x", ok: true, cmd: "reboot" } })).status,
    400,
  );
});

test("없는 결과는 404", async () => {
  const { env } = makeEnv();
  assert.equal((await call(env, { path: "/result/nope" })).status, 404);
});

// ---- 라우팅 --------------------------------------------------------------

test("메서드가 틀리면 405", async () => {
  const { env } = makeEnv();
  assert.equal((await call(env, { method: "GET", path: "/cmd" })).status, 405);
  assert.equal((await call(env, { method: "POST", path: "/next" })).status, 405);
  assert.equal((await call(env, { method: "GET", path: "/result" })).status, 405);
});

test("모르는 경로는 404", async () => {
  const { env } = makeEnv();
  assert.equal((await call(env, { path: "/nope" })).status, 404);
});

test("큰 본문은 413", async () => {
  const { env } = makeEnv();
  const headers = new Headers({ authorization: `Bearer ${TOKEN}`, "content-length": String(9 * 1024 * 1024) });
  const response = await worker.fetch(new Request(`${BASE}/cmd`, { method: "POST", headers, body: "{}" }), env);
  assert.equal(response.status, 413);
});

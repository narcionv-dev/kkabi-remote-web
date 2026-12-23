/**
 * Worker 단위 테스트 — Cloudflare 런타임 없이 KV를 메모리로 흉내 내 `fetch` 핸들러를 그대로 부른다.
 *
 *   npm test          (= node --test test/*.test.ts, Node 22.18+ 타입 스트리핑)
 *
 * ## `list`는 일부러 없다
 * 무료 플랜에서 KV `list`는 1,000회/일이라 3초 폴링에 한도가 찬다(2026-12-16 실장애).
 * 그래서 FakeKV는 `list`를 아예 구현하지 않고, 호출되면 즉시 실패한다.
 * 아래 테스트가 모두 통과한다는 것은 Worker 코드가 `list`를 한 번도 쓰지 않는다는 뜻이다.
 */

import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";

import worker, { type Env } from "../src/index.ts";
import {
  ALLOWED_COMMANDS,
  BATCH_STATUS_VALUES,
  BATCH_STEP_COMMANDS,
  MAX_BATCH_STEPS,
  MAX_BATCH_TIMEOUT_MS,
  MAX_STEP_RETRIES,
  TORRENT_COMMANDS,
  UPLOAD_FILE_COMMANDS,
  parseModeHint,
  parseResultInput,
  sanitizeBatchSummary,
  sanitizeDeviceStatus,
} from "../src/commands.ts";
import {
  ALLOWED_UPLOAD_MIME_TYPES,
  DEFAULT_UPLOAD_TIMEOUT_MS,
  FILE_ID_PATTERN,
  MAX_UPLOAD_BASE64_CHARS,
  MAX_UPLOAD_BODY_BYTES,
  MAX_UPLOAD_FILE_BYTES,
  MAX_UPLOAD_FILENAME_LENGTH,
  MAX_UPLOAD_MIME_LENGTH,
  base64DecodedSize,
  normalizeUploadMime,
  parseUploadInput,
  sanitizeFileName,
  validateUploadCommandArgs,
} from "../src/upload.ts";
import { checkContract, parseContractSpec } from "../src/contract.ts";
import {
  DEFAULT_COMMAND_TTL_SECONDS,
  DEFAULT_FILE_TTL_SECONDS,
  FILE_PREFIX,
  MAX_QUEUE_LENGTH,
  QUEUE_KEY,
  RESULT_CACHE_TTL_SECONDS,
  consumeFile,
  contentHash,
  fileKey,
  healthFromAge,
  inferRelayMode,
  newFileId,
  readRelayStatus,
  recordPoll,
  resultKey,
  saveFile,
  saveResult,
} from "../src/store.ts";

const TOKEN = "test-token-0123456789abcdef";
const BASE = "https://relay.example.workers.dev";

interface Entry {
  value: string;
  expiresAt: number | null;
}

interface Counts {
  get: number;
  put: number;
  delete: number;
  list: number;
}

/** KVNamespace의 필요한 부분만 구현한 메모리 저장소. `list`는 없음(무료 한도 회피 검증). */
class FakeKV {
  readonly entries = new Map<string, Entry>();
  readonly counts: Counts = { get: 0, put: 0, delete: 0, list: 0 };
  /** v0.7.0 테스트 — 이 키들에 대한 put을 일부러 실패시킨다(KV 한도 초과 장애 재현). */
  readonly failPutKeys = new Set<string>();
  /** v0.8.0 테스트 — 이 키의 다음 get 한 번만 null을 돌려준다(KV 최종일관성 지연 재현). */
  readonly staleNullOnce = new Set<string>();
  /** v0.8.0 테스트 — 이 키의 다음 get 한 번만 예외를 던진다(KV 일시 오류 재현). */
  readonly failGetOnce = new Set<string>();
  private readonly store: string;
  private readonly clock: () => number;

  constructor(store = "CMDQ", clock: () => number = () => Date.now()) {
    this.store = store;
    this.clock = clock;
  }

  resetCounts(): void {
    this.counts.get = 0;
    this.counts.put = 0;
    this.counts.delete = 0;
    this.counts.list = 0;
  }

  async get(key: string): Promise<string | null> {
    this.counts.get += 1;
    if (this.failGetOnce.delete(key)) throw new Error(`get failed for ${key}`);
    if (this.staleNullOnce.delete(key)) return null;
    const entry = this.entries.get(key);
    if (!entry) return null;
    if (entry.expiresAt !== null && entry.expiresAt <= this.clock()) {
      this.entries.delete(key);
      return null;
    }
    return entry.value;
  }

  async put(key: string, value: string, options?: { expirationTtl?: number }): Promise<void> {
    this.counts.put += 1;
    if (this.failPutKeys.has(key)) throw new Error(`put failed for ${key}`);
    const ttl = options?.expirationTtl;
    this.entries.set(key, {
      value,
      expiresAt: typeof ttl === "number" ? this.clock() + ttl * 1000 : null,
    });
  }

  async delete(key: string): Promise<void> {
    this.counts.delete += 1;
    this.entries.delete(key);
  }

  list(): never {
    this.counts.list += 1;
    throw new Error("KV list는 무료 플랜 한도(1,000회/일) 때문에 쓰지 않는다");
  }

  keys(): string[] {
    return [...this.entries.keys()].sort();
  }
}

function makeEnv(): { env: Env; cmdq: FakeKV; results: FakeKV } {
  const cmdq = new FakeKV("CMDQ");
  const results = new FakeKV("RESULTS");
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
  headers?: Record<string, string>;
}

function call(env: Env, options: CallOptions = {}): Promise<Response> {
  const { method = "GET", token = TOKEN, body, rawBody, path = "/", headers: extra } = options;
  const headers = new Headers();
  if (token !== null) headers.set("authorization", `Bearer ${token}`);
  if (extra) {
    for (const [key, value] of Object.entries(extra)) headers.set(key, value);
  }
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

/** `queue` 키에 담긴 배열을 읽는다. */
function queueOf(cmdq: FakeKV): unknown[] {
  const entry = cmdq.entries.get(QUEUE_KEY);
  if (!entry) return [];
  return JSON.parse(entry.value) as unknown[];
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

test("명령을 넣으면 202와 id를 돌려주고 queue 키에 TTL과 함께 남는다", async () => {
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

  // 명령은 단일 키 `queue`의 배열로만 저장된다(cmd: 개별 키 없음).
  assert.deepEqual(cmdq.keys(), [QUEUE_KEY]);
  const stored = cmdq.entries.get(QUEUE_KEY);
  assert.ok(stored, "큐 키가 있어야 한다");
  assert.ok(stored.expiresAt !== null, "TTL이 걸려야 한다");
  const ttlSec = (stored.expiresAt! - Date.now()) / 1000;
  assert.ok(
    ttlSec > DEFAULT_COMMAND_TTL_SECONDS - 20 && ttlSec <= DEFAULT_COMMAND_TTL_SECONDS,
    `TTL은 ${DEFAULT_COMMAND_TTL_SECONDS}초 근처여야 한다 (실제 ${ttlSec})`,
  );

  const queued = queueOf(cmdq) as { id: string; cmd: string; args: { url: string } }[];
  assert.equal(queued.length, 1);
  assert.equal(queued[0].id, "c1");
  assert.equal(queued[0].args.url, "https://vod.optic.or.kr/play");
});

test("id를 생략하면 서버가 만든다", async () => {
  const { env } = makeEnv();
  const response = await call(env, { method: "POST", path: "/cmd", body: { cmd: "state" } });
  const body = await jsonOf<{ id: string }>(response);
  assert.match(body.id, /^[A-Za-z0-9_-]{1,64}$/);
});

test("명령을 넣을 때 만료된 항목은 함께 정리된다", async () => {
  const { env, cmdq } = makeEnv();
  const stale = { id: "stale", cmd: "state", args: {}, at: Date.now() - (DEFAULT_COMMAND_TTL_SECONDS + 1) * 1000 };
  await cmdq.put(QUEUE_KEY, JSON.stringify([stale]), { expirationTtl: 120 });

  await call(env, { method: "POST", path: "/cmd", body: { id: "fresh", cmd: "state" } });
  const queued = queueOf(cmdq) as { id: string }[];
  assert.deepEqual(queued.map((item) => item.id), ["fresh"]);
});

test("허용되지 않은 명령은 400", async () => {
  const { env, cmdq } = makeEnv();
  const response = await call(env, { method: "POST", path: "/cmd", body: { cmd: "reboot" } });
  assert.equal(response.status, 400);
  assert.equal(cmdq.entries.size, 0);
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

// ---- v0.4.0 명령 — type·scroll·전원 제어 --------------------------------

test("type 명령은 selector와 text를 받아 큐에 들어간다", async () => {
  const { env, cmdq } = makeEnv();
  const response = await call(env, {
    method: "POST",
    path: "/cmd",
    body: {
      id: "t1",
      cmd: "type",
      args: { selector: "#email", text: "me@example.com\"\\\n줄", submit: true },
    },
  });
  assert.equal(response.status, 202);
  const queued = queueOf(cmdq) as { id: string; cmd: string; args: { text: string } }[];
  assert.equal(queued[0].cmd, "type");
  assert.equal(queued[0].args.text, "me@example.com\"\\\n줄", "원문 그대로 저장된다(이스케이프는 JSON 계층 몫)");
});

test("type 인자를 검사한다 — selector·text 필수, 상한 초과 거부", async () => {
  const { env } = makeEnv();
  const noSelector = await call(env, { method: "POST", path: "/cmd", body: { cmd: "type", args: { text: "a" } } });
  assert.equal(noSelector.status, 400);
  assert.match((await jsonOf<{ error: string }>(noSelector)).error, /selector/);

  const noText = await call(env, { method: "POST", path: "/cmd", body: { cmd: "type", args: { selector: "#a" } } });
  assert.equal(noText.status, 400);
  assert.match((await jsonOf<{ error: string }>(noText)).error, /text/);

  const tooLong = await call(env, {
    method: "POST",
    path: "/cmd",
    body: { cmd: "type", args: { selector: "#a", text: "x".repeat(10_001) } },
  });
  assert.equal(tooLong.status, 400);

  const badSubmit = await call(env, {
    method: "POST",
    path: "/cmd",
    body: { cmd: "type", args: { selector: "#a", text: "a", submit: "yes" } },
  });
  assert.equal(badSubmit.status, 400);

  // 빈 문자열은 지우기(clear) 요청으로 허용한다.
  const clear = await call(env, {
    method: "POST",
    path: "/cmd",
    body: { cmd: "type", args: { selector: "#a", text: "" } },
  });
  assert.equal(clear.status, 202);
});

test("scroll 명령은 selector 또는 좌표를 받고 음수·거대 좌표는 거부한다", async () => {
  const { env } = makeEnv();
  const bySelector = await call(env, {
    method: "POST",
    path: "/cmd",
    body: { cmd: "scroll", args: { selector: "#agree" } },
  });
  assert.equal(bySelector.status, 202);

  const byPoint = await call(env, { method: "POST", path: "/cmd", body: { cmd: "scroll", args: { x: 0, y: 2400 } } });
  assert.equal(byPoint.status, 202);

  const empty = await call(env, { method: "POST", path: "/cmd", body: { cmd: "scroll", args: {} } });
  assert.equal(empty.status, 400);

  const negative = await call(env, { method: "POST", path: "/cmd", body: { cmd: "scroll", args: { y: -1 } } });
  assert.equal(negative.status, 400);

  const huge = await call(env, { method: "POST", path: "/cmd", body: { cmd: "scroll", args: { y: 10_000_000 } } });
  assert.equal(huge.status, 400);

  const badBehavior = await call(env, {
    method: "POST",
    path: "/cmd",
    body: { cmd: "scroll", args: { selector: "#a", behavior: "bounce" } },
  });
  assert.equal(badBehavior.status, 400);
});

test("전원·폴링 명령 sleep·wake·standby·resume을 받는다", async () => {
  const { env, cmdq } = makeEnv();
  for (const [index, cmd] of ["sleep", "wake", "standby", "resume"].entries()) {
    const response = await call(env, {
      method: "POST",
      path: "/cmd",
      body: { id: `p${index}`, cmd, args: cmd === "sleep" ? { standby: true } : {} },
    });
    assert.equal(response.status, 202, `${cmd}는 허용되어야 한다`);
  }
  assert.deepEqual(
    (queueOf(cmdq) as { cmd: string }[]).map((item) => item.cmd),
    ["sleep", "wake", "standby", "resume"],
  );
});

test("sleep의 standby는 true/false만 받는다", async () => {
  const { env } = makeEnv();
  const ok = await call(env, { method: "POST", path: "/cmd", body: { cmd: "sleep", args: { standby: false } } });
  assert.equal(ok.status, 202);
  const bad = await call(env, { method: "POST", path: "/cmd", body: { cmd: "sleep", args: { standby: 1 } } });
  assert.equal(bad.status, 400);
});

// ---- GET /next -----------------------------------------------------------

test("대기 명령이 없으면 204", async () => {
  const { env } = makeEnv();
  const response = await call(env, { path: "/next" });
  assert.equal(response.status, 204);
  assert.equal(await response.text(), "");
});

test("빈 큐 폴링은 get 1회뿐 — 쓰기·삭제 0회 (list 한도 회피의 핵심)", async () => {
  const { env, cmdq } = makeEnv();
  cmdq.resetCounts();

  for (let i = 0; i < 5; i += 1) {
    assert.equal((await call(env, { path: "/next" })).status, 204);
  }

  assert.equal(cmdq.counts.get, 5, "폴링 1회당 get 1회");
  assert.equal(cmdq.counts.put, 0, "빈 큐에서는 put이 없어야 한다");
  assert.equal(cmdq.counts.delete, 0, "빈 큐에서는 delete가 없어야 한다");
  assert.equal(cmdq.counts.list, 0, "list는 절대 쓰지 않는다");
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

test("같은 시각(at)에 들어온 명령도 id 순서로 결정적으로 나온다", async () => {
  const { env, cmdq } = makeEnv();
  const at = Date.now();
  await cmdq.put(
    QUEUE_KEY,
    JSON.stringify([
      { id: "z", cmd: "state", args: {}, at },
      { id: "a", cmd: "state", args: {}, at },
    ]),
    { expirationTtl: 120 },
  );

  const first = await jsonOf<{ command: { id: string } }>(await call(env, { path: "/next" }));
  const second = await jsonOf<{ command: { id: string } }>(await call(env, { path: "/next" }));
  assert.deepEqual([first.command.id, second.command.id], ["a", "z"]);
});

test("꺼낸 명령은 큐에서 사라지고 남은 명령만 다시 쓰인다", async () => {
  const { env, cmdq } = makeEnv();
  await call(env, { method: "POST", path: "/cmd", body: { id: "once", cmd: "screenshot" } });
  await new Promise((resolve) => setTimeout(resolve, 2));
  await call(env, { method: "POST", path: "/cmd", body: { id: "later", cmd: "state" } });

  const response = await call(env, { path: "/next" });
  assert.equal(response.status, 200);
  const body = await jsonOf<{ command: { id: string; cmd: string; args: Record<string, unknown> } }>(response);
  assert.equal(body.command.id, "once");
  assert.equal(body.command.cmd, "screenshot");

  // 남은 1건만 큐에 있고, 개별 `cmd:`·`claim:` 키는 만들지 않는다.
  assert.deepEqual(
    (queueOf(cmdq) as { id: string }[]).map((item) => item.id),
    ["later"],
  );
  assert.deepEqual(cmdq.keys(), [QUEUE_KEY]);

  const last = await jsonOf<{ command: { id: string } }>(await call(env, { path: "/next" }));
  assert.equal(last.command.id, "later");
  assert.equal(cmdq.entries.has(QUEUE_KEY), false, "마지막 명령을 꺼내면 큐 키를 지운다");
  assert.equal((await call(env, { path: "/next" })).status, 204);
});

test("만료된 명령은 꺼내지 않는다", async () => {
  const { env, cmdq } = makeEnv();
  const at = Date.now() - (DEFAULT_COMMAND_TTL_SECONDS + 1) * 1000;
  await cmdq.put(QUEUE_KEY, JSON.stringify([{ id: "stale", cmd: "state", args: {}, at }]), {
    expirationTtl: 120,
  });

  assert.equal((await call(env, { path: "/next" })).status, 204);
  assert.equal(cmdq.entries.has(QUEUE_KEY), false, "쓸 수 있는 항목이 없으면 큐 키를 비운다");
});

test("큐가 깨진 JSON이면 지우고 204 (500으로 터지지 않는다)", async () => {
  const { env, cmdq } = makeEnv();
  await cmdq.put(QUEUE_KEY, "{not an array", { expirationTtl: 120 });
  assert.equal((await call(env, { path: "/next" })).status, 204);
  assert.equal(cmdq.entries.has(QUEUE_KEY), false);

  await cmdq.put(QUEUE_KEY, JSON.stringify({ id: "obj" }), { expirationTtl: 120 });
  assert.equal((await call(env, { path: "/next" })).status, 204);
  assert.equal(cmdq.entries.has(QUEUE_KEY), false);
});

test("배열 안의 깨진 항목은 걸러내고 유효한 명령만 준다", async () => {
  const { env, cmdq } = makeEnv();
  const at = Date.now();
  await cmdq.put(
    QUEUE_KEY,
    JSON.stringify([
      null,
      "junk",
      { id: 12, cmd: "state", args: {}, at },
      { id: "bad-cmd", cmd: "reboot", args: {}, at },
      { id: "good", cmd: "eval", args: { js: "1+1" }, at },
    ]),
    { expirationTtl: 120 },
  );

  const body = await jsonOf<{ command: { id: string; cmd: string; args: { js: string } } }>(
    await call(env, { path: "/next" }),
  );
  assert.equal(body.command.id, "good");
  assert.equal(body.command.cmd, "eval");
  assert.equal(body.command.args.js, "1+1");
  assert.equal(cmdq.entries.has(QUEUE_KEY), false);
});

test("명령 200건도 폴링 1회당 get 1회로 차례로 나온다", async () => {
  const { env, cmdq } = makeEnv();
  // v0.5.0 PR A부터 POST /cmd 큐 상한이 32건이라, 폴링 동작 검증은 큐에 직접 200건을 채워 본다.
  const base = Date.now();
  const seeded = Array.from({ length: 200 }, (_, i) => ({
    id: `q${String(i).padStart(3, "0")}`,
    cmd: "state",
    args: {},
    at: base + i,
  }));
  await cmdq.put(QUEUE_KEY, JSON.stringify(seeded), { expirationTtl: 120 });

  cmdq.resetCounts();
  const seen: string[] = [];
  for (let i = 0; i < 200; i += 1) {
    const body = await jsonOf<{ command: { id: string } }>(await call(env, { path: "/next" }));
    seen.push(body.command.id);
  }
  assert.equal(seen[0], "q000");
  assert.equal(seen[199], "q199");
  assert.equal(new Set(seen).size, 200, "같은 명령이 두 번 나오면 안 된다");
  assert.equal(cmdq.counts.get, 200, "폴링 1회당 get 1회");
  assert.equal(cmdq.counts.put, 199, "남은 배열을 쓰는 put 1회(마지막 1건은 delete)");
  assert.equal(cmdq.counts.delete, 1, "마지막 1건은 delete");
  assert.equal(cmdq.counts.list, 0, "list는 절대 쓰지 않는다");
  assert.equal((await call(env, { path: "/next" })).status, 204);
});

// ---- v0.5.0 PR A 명령 — 원격 토렌트 ---------------------------------------

const MAGNET_V1_HEX =
  "magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567&dn=ubuntu-24.04.2-desktop-amd64.iso";
const MAGNET_V1_BASE32 = "magnet:?xt=urn:btih:ABCDEFGHIJKLMNOPQRSTUVWXYZ234567";
const MAGNET_V2_HEX =
  "magnet:?xt=urn:btmh:1220" + "0123456789abcdef".repeat(4) + "&dn=debian-12.9.0-amd64-netinst.iso";
const TORRENT_URL = "https://releases.ubuntu.com/24.04/ubuntu-24.04.2-desktop-amd64.iso.torrent";

function torrentCmd(cmd: string, args: Record<string, unknown> = {}, id = `tc-${cmd}`) {
  return { method: "POST", path: "/cmd", body: { id, cmd, args } };
}

test("허용 명령은 22종이고 토렌트 5종·batch·light_mode·tap_selector·oled·upload_file이 포함된다", () => {
  assert.equal(ALLOWED_COMMANDS.length, 22);
  assert.ok((ALLOWED_COMMANDS as readonly string[]).includes("batch"));
  assert.ok((ALLOWED_COMMANDS as readonly string[]).includes("light_mode"));
  assert.ok((ALLOWED_COMMANDS as readonly string[]).includes("tap_selector"));
  assert.ok((ALLOWED_COMMANDS as readonly string[]).includes("oled"));
  assert.deepEqual([...UPLOAD_FILE_COMMANDS], ["upload_file", "set_file_input"]);
  for (const cmd of UPLOAD_FILE_COMMANDS) {
    assert.ok((ALLOWED_COMMANDS as readonly string[]).includes(cmd));
  }
  assert.deepEqual(
    [...TORRENT_COMMANDS],
    ["torrent_add", "torrent_status", "torrent_pause", "torrent_resume", "torrent_remove"],
  );
  for (const cmd of TORRENT_COMMANDS) {
    assert.ok((ALLOWED_COMMANDS as readonly string[]).includes(cmd));
  }
});

test("torrent 명령 5종이 202로 큐에 들어간다", async () => {
  const { env, cmdq } = makeEnv();
  const cases: Record<string, unknown>[] = [
    { uri: MAGNET_V1_HEX, name: "우분투 ISO" },
    {},
    { id: "0123456789ab" },
    { id: "0123456789ab" },
    { id: "0123456789ab", deleteFiles: false },
  ];
  const cmds = ["torrent_add", "torrent_status", "torrent_pause", "torrent_resume", "torrent_remove"];
  for (const [index, cmd] of cmds.entries()) {
    const response = await call(env, torrentCmd(cmd, cases[index], `tq${index}`));
    assert.equal(response.status, 202, `${cmd}는 허용되어야 한다`);
  }
  assert.deepEqual(
    (queueOf(cmdq) as { cmd: string }[]).map((item) => item.cmd),
    cmds,
  );
});

test("torrent_add는 마그넷 v1 hex·v1 base32·v2 hex를 모두 받는다", async () => {
  for (const [index, uri] of [MAGNET_V1_HEX, MAGNET_V1_BASE32, MAGNET_V2_HEX].entries()) {
    const { env, cmdq } = makeEnv();
    const response = await call(env, torrentCmd("torrent_add", { uri }, `m${index}`));
    assert.equal(response.status, 202, `${uri} → ${response.status}`);
    const queued = queueOf(cmdq) as { cmd: string; args: { uri: string } }[];
    assert.equal(queued.length, 1);
    assert.equal(queued[0].cmd, "torrent_add");
    assert.equal(queued[0].args.uri, uri, "원문 URI는 큐에 그대로 들어간다(앱이 실행 시에만 사용)");
  }
});

test("torrent_add는 잘못된 마그넷을 400으로 거부한다", async () => {
  const badUris = [
    "magnet:?xt=urn:btih:0123", // 해시가 짧다
    "magnet:?dn=only-name", // xt 없음
    "magnet:?xt=urn:sha1:0123456789abcdef0123456789abcdef01234567", // 지원하지 않는 해시 종류
    "magnet:xt=urn:btih:0123456789abcdef0123456789abcdef01234567", // magnet:? 아님
    "magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567 extra", // 공백
    "magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567\n", // 제어문자
  ];
  for (const uri of badUris) {
    const { env, cmdq } = makeEnv();
    const response = await call(env, torrentCmd("torrent_add", { uri }));
    assert.equal(response.status, 400, `${JSON.stringify(uri)}는 거부되어야 한다`);
    assert.equal(cmdq.entries.size, 0);
  }

  // 길이 4096 초과
  const { env } = makeEnv();
  const tooLong = "magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567&dn=" + "a".repeat(4096);
  assert.equal((await call(env, torrentCmd("torrent_add", { uri: tooLong }))).status, 400);
  // uri 자체가 없거나 문자열이 아닐 때
  assert.equal((await call(env, torrentCmd("torrent_add", {}))).status, 400);
  assert.equal((await call(env, torrentCmd("torrent_add", { uri: 123 }))).status, 400);
});

test("torrent_add는 정상 HTTPS .torrent URL을 받는다", async () => {
  for (const uri of [TORRENT_URL, "https://EXAMPLE.com/path/FILE.TORRENT?token=abc", "HTTPS://example.com/a.torrent"]) {
    const { env } = makeEnv();
    const response = await call(env, torrentCmd("torrent_add", { uri }));
    assert.equal(response.status, 202, `${uri} → ${response.status}`);
  }
});

test("torrent_add는 잘못된 .torrent URL을 400으로 거부한다", async () => {
  const badUrls = [
    "http://example.com/a.torrent", // https 아님
    "https://example.com/a.iso", // .torrent 아님
    "https://user:pass@example.com/a.torrent", // userinfo
    "https://example.com/a.torrent with space", // 공백
    "https://example.com/a.torrent\u0007", // 제어문자
    "https://", // 호스트 없음/형식 오류
    "ftp://example.com/a.torrent", // 다른 스킴
  ];
  for (const uri of badUrls) {
    const { env, cmdq } = makeEnv();
    const response = await call(env, torrentCmd("torrent_add", { uri }));
    assert.equal(response.status, 400, `${uri}는 거부되어야 한다`);
    assert.equal(cmdq.entries.size, 0);
  }

  // 길이 2048 초과(마그넷이 아닌 URL)
  const { env } = makeEnv();
  const tooLong = "https://example.com/" + "a".repeat(2048) + ".torrent";
  assert.equal((await call(env, torrentCmd("torrent_add", { uri: tooLong }))).status, 400);
});

test("torrent_add name은 1~120자 문자열만 받는다", async () => {
  const ok = await call(envOf(), torrentCmd("torrent_add", { uri: MAGNET_V1_HEX, name: "  우분투 24.04  " }));
  assert.equal(ok.status, 202);
  assert.equal((await call(envOf(), torrentCmd("torrent_add", { uri: MAGNET_V1_HEX, name: "가".repeat(120) }))).status, 202);
  assert.equal((await call(envOf(), torrentCmd("torrent_add", { uri: MAGNET_V1_HEX, name: "가".repeat(121) }))).status, 400);
  assert.equal((await call(envOf(), torrentCmd("torrent_add", { uri: MAGNET_V1_HEX, name: "   " }))).status, 400);
  assert.equal((await call(envOf(), torrentCmd("torrent_add", { uri: MAGNET_V1_HEX, name: "\u0001\u0002" }))).status, 400);
  assert.equal((await call(envOf(), torrentCmd("torrent_add", { uri: MAGNET_V1_HEX, name: 5 }))).status, 400);
  assert.equal((await call(envOf(), torrentCmd("torrent_add", { uri: MAGNET_V1_HEX, name: null }))).status, 400);
});

function envOf(): Env {
  return makeEnv().env;
}

test("torrent_pause·resume·remove는 12자리 소문자 hex id가 필수다", async () => {
  for (const cmd of ["torrent_pause", "torrent_resume", "torrent_remove"]) {
    assert.equal((await call(envOf(), torrentCmd(cmd, { id: "0123456789ab" }))).status, 202, cmd);
    assert.equal((await call(envOf(), torrentCmd(cmd, { id: "0123456789AB" }))).status, 400, `${cmd} 대문자`);
    assert.equal((await call(envOf(), torrentCmd(cmd, { id: "0123456789a" }))).status, 400, `${cmd} 짧음`);
    assert.equal((await call(envOf(), torrentCmd(cmd, { id: "0123456789abc" }))).status, 400, `${cmd} 김`);
    assert.equal((await call(envOf(), torrentCmd(cmd, {}))).status, 400, `${cmd} 누락`);
    assert.equal((await call(envOf(), torrentCmd(cmd, { id: 123 }))).status, 400, `${cmd} 숫자`);
  }
});

test("torrent_status는 인자 없이 또는 올바른 id로 통과한다", async () => {
  assert.equal((await call(envOf(), torrentCmd("torrent_status", {}))).status, 202);
  assert.equal((await call(envOf(), torrentCmd("torrent_status", { id: "0123456789ab" }))).status, 202);
  assert.equal((await call(envOf(), torrentCmd("torrent_status", { id: "0123456789AB" }))).status, 400);
  assert.equal((await call(envOf(), torrentCmd("torrent_status", { id: "nope" }))).status, 400);
  assert.equal((await call(envOf(), torrentCmd("torrent_status", { id: 123 }))).status, 400);
});

test("torrent_remove의 deleteFiles는 불리언만 받는다", async () => {
  assert.equal((await call(envOf(), torrentCmd("torrent_remove", { id: "0123456789ab", deleteFiles: true }))).status, 202);
  assert.equal((await call(envOf(), torrentCmd("torrent_remove", { id: "0123456789ab", deleteFiles: false }))).status, 202);
  assert.equal((await call(envOf(), torrentCmd("torrent_remove", { id: "0123456789ab", deleteFiles: "yes" }))).status, 400);
  assert.equal((await call(envOf(), torrentCmd("torrent_remove", { id: "0123456789ab", deleteFiles: 1 }))).status, 400);
  assert.equal((await call(envOf(), torrentCmd("torrent_remove", { id: "0123456789ab", deleteFiles: null }))).status, 400);
});

test("큐 상한 32건 — 33번째 명령은 429로 거부하고 큐는 그대로다", async () => {
  const { env, cmdq } = makeEnv();
  for (let i = 0; i < MAX_QUEUE_LENGTH; i += 1) {
    const response = await call(env, torrentCmd("torrent_status", {}, `fill${i}`));
    assert.equal(response.status, 202);
  }
  assert.equal((queueOf(cmdq) as unknown[]).length, MAX_QUEUE_LENGTH);

  const full = await call(env, torrentCmd("torrent_status", {}, "overflow"));
  assert.equal(full.status, 429);
  const body = await jsonOf<{ ok: boolean; error: string }>(full);
  assert.equal(body.ok, false);
  assert.match(body.error, /큐가 가득/);
  assert.equal((queueOf(cmdq) as unknown[]).length, MAX_QUEUE_LENGTH, "거부된 명령은 큐에 들어가지 않는다");

  // 한 건을 꺼내 자리가 나면 다시 받는다.
  assert.equal((await call(env, { path: "/next" })).status, 200);
  assert.equal((await call(env, torrentCmd("torrent_status", {}, "after-pop"))).status, 202);
  assert.equal((queueOf(cmdq) as unknown[]).length, MAX_QUEUE_LENGTH);
});

test("큐 상한은 만료된 항목을 자리에서 제외한다", async () => {
  const { env, cmdq } = makeEnv();
  const now = Date.now();
  const old = now - (DEFAULT_COMMAND_TTL_SECONDS + 5) * 1000;
  const entries = Array.from({ length: MAX_QUEUE_LENGTH }, (_, i) => ({
    id: `old${i}`,
    cmd: "state",
    args: {},
    at: i === 0 ? now - 1000 : old,
  }));
  await cmdq.put(QUEUE_KEY, JSON.stringify(entries), { expirationTtl: 120 });

  const response = await call(env, torrentCmd("torrent_status", {}, "fresh"));
  assert.equal(response.status, 202, "만료된 31건은 자리를 차지하지 않는다");
  const queued = queueOf(cmdq) as { id: string }[];
  assert.equal(queued.length, 2);
  assert.deepEqual(queued.map((item) => item.id).sort(), ["fresh", "old0"]);
});

test("토렌트 명령 결과도 저장·조회하고 cmd 이름이 유지된다", async () => {
  const { env } = makeEnv();
  const data = {
    active: 1,
    total: 1,
    progress: 0.42,
    downloadRateBps: 1240000,
    uploadRateBps: 0,
    error: null,
  };
  const posted = await call(env, {
    method: "POST",
    path: "/result",
    body: { id: "tr1", cmd: "torrent_status", ok: true, data },
  });
  assert.equal(posted.status, 201);
  const read = await jsonOf<{ id: string; cmd: string; data: typeof data }>(
    await call(env, { path: "/result/tr1" }),
  );
  assert.equal(read.cmd, "torrent_status");
  assert.equal(read.data.active, 1);
  assert.equal(read.data.progress, 0.42);
});

test("torrent_add → next → result → result/:id 왕복", async () => {
  const { env, cmdq } = makeEnv();
  const queued = await call(env, torrentCmd("torrent_add", { uri: TORRENT_URL, name: "우분투" }, "ta1"));
  assert.equal(queued.status, 202);

  const next = await jsonOf<{ command: { id: string; cmd: string; args: { uri: string; name: string } } }>(
    await call(env, { path: "/next" }),
  );
  assert.equal(next.command.id, "ta1");
  assert.equal(next.command.cmd, "torrent_add");
  assert.equal(next.command.args.uri, TORRENT_URL);
  assert.equal(next.command.args.name, "우분투");

  const data = { id: "a1b2c3d4e5f6", duplicate: false, state: "metadata", name: "우분투", queued: false };
  const saved = await call(env, {
    method: "POST",
    path: "/result",
    body: { id: "ta1", cmd: "torrent_add", ok: true, data },
  });
  assert.equal(saved.status, 201);
  const read = await jsonOf<{ cmd: string; ok: boolean; data: typeof data }>(
    await call(env, { path: "/result/ta1" }),
  );
  assert.equal(read.cmd, "torrent_add");
  assert.deepEqual(read.data, data);
  assert.equal(cmdq.counts.list, 0, "토렌트 명령 경로에서도 list 0회");
});

// ---- v0.6.0 명령 — batch · light_mode -----------------------------------

test("batch는 steps 배열을 받고 평평한 인자·args 객체를 모두 허용한다", async () => {
  const { env, cmdq } = makeEnv();
  const response = await call(env, {
    method: "POST",
    path: "/cmd",
    body: {
      id: "b1",
      cmd: "batch",
      args: {
        stopOnError: false,
        timeoutMs: 20_000,
        steps: [
          { type: "open", url: "https://main.optic.or.kr/edu/" },
          { type: "wait", ms: 3_000 },
          { type: "click", args: { selector: "#play" } },
          { type: "eval", args: { js: "1+1" } },
          { type: "state" },
          { cmd: "light_mode", enabled: true },
        ],
      },
    },
  });
  assert.equal(response.status, 202);
  const queued = queueOf(cmdq) as { cmd: string; args: { steps: unknown[] } }[];
  assert.equal(queued[0].cmd, "batch");
  assert.equal(queued[0].args.steps.length, 6);
});

test("batch는 stopOnError·timeoutMs를 기본값으로 받고 상한 초과 timeoutMs도 통과시킨다(앱이 클램프)", async () => {
  const minimal = await call(envOf(), {
    method: "POST",
    path: "/cmd",
    body: { cmd: "batch", args: { steps: [{ type: "state" }] } },
  });
  assert.equal(minimal.status, 202);

  const clamped = await call(envOf(), {
    method: "POST",
    path: "/cmd",
    body: { cmd: "batch", args: { timeoutMs: 99_000, steps: [{ type: "state" }] } },
  });
  assert.equal(clamped.status, 202);
  assert.equal(MAX_BATCH_TIMEOUT_MS, 30_000);
});

test("batch 스텝 종류는 중첩 batch와 토렌트를 제외한다", () => {
  assert.ok((BATCH_STEP_COMMANDS as readonly string[]).includes("wait"));
  assert.ok(!(BATCH_STEP_COMMANDS as readonly string[]).includes("batch"));
  assert.ok(!(BATCH_STEP_COMMANDS as readonly string[]).includes("torrent_add"));
});

// ---- v0.7.0 PR A 정합 — 앱이 추가한 tap_selector·oled를 Worker가 받아 준다 ----------

test("v0.7.0 — tap_selector·oled가 202로 큐에 들어가고 /next로 그대로 나온다", async () => {
  const { env, cmdq } = makeEnv();
  const cases: { cmd: string; args: Record<string, unknown> }[] = [
    { cmd: "tap_selector", args: { selector: "#pay-button" } },
    { cmd: "tap_selector", args: { selector: "a.next", x: 10, y: 20 } },
    { cmd: "oled", args: {} },
    { cmd: "oled", args: { enabled: false } },
  ];
  for (const [index, item] of cases.entries()) {
    const response = await call(env, {
      method: "POST",
      path: "/cmd",
      body: { id: `v070-${index}`, cmd: item.cmd, args: item.args },
    });
    assert.equal(response.status, 202, `${item.cmd}는 허용되어야 한다`);
  }
  const queued = queueOf(cmdq) as { id: string; cmd: string; args: Record<string, unknown> }[];
  assert.deepEqual(
    queued.map((item) => item.cmd).sort(),
    ["oled", "oled", "tap_selector", "tap_selector"],
  );
  for (const item of queued) {
    const next = await call(env, { method: "GET", path: "/next" });
    assert.equal(next.status, 200);
    const body = (await next.json()) as { command: { id: string; cmd: string } };
    assert.equal(body.command.id, item.id);
    assert.equal(body.command.cmd, item.cmd);
    assert.ok(typeof (body.command as { pickedUpAt?: number }).pickedUpAt === "number");
  }
});

test("v0.7.0 — tap_selector·oled의 잘못된 인자는 400으로 거부한다", async () => {
  const badCases: { cmd: string; args: Record<string, unknown> }[] = [
    { cmd: "tap_selector", args: {} },
    { cmd: "tap_selector", args: { selector: "   " } },
    { cmd: "tap_selector", args: { selector: "#" + "a".repeat(2_000) } },
    { cmd: "tap_selector", args: { selector: "#a", x: -1 } },
    { cmd: "tap_selector", args: { selector: "#a", y: "12" } },
    { cmd: "oled", args: { enabled: "yes" } },
    { cmd: "oled", args: { enabled: 1 } },
  ];
  for (const [index, item] of badCases.entries()) {
    const { env } = makeEnv();
    const response = await call(env, {
      method: "POST",
      path: "/cmd",
      body: { id: `v070-bad-${index}`, cmd: item.cmd, args: item.args },
    });
    assert.equal(response.status, 400, `${item.cmd} ${JSON.stringify(item.args)} → ${response.status}`);
  }
});

test("v0.7.0 — batch 스텝으로 tap_selector·oled를 받고 잘못된 스텝은 400이다", async () => {
  assert.ok((BATCH_STEP_COMMANDS as readonly string[]).includes("tap_selector"));
  assert.ok((BATCH_STEP_COMMANDS as readonly string[]).includes("oled"));
  const { env } = makeEnv();
  const ok = await call(env, {
    method: "POST",
    path: "/cmd",
    body: {
      id: "v070-batch-ok",
      cmd: "batch",
      args: {
        steps: [
          { type: "tap_selector", selector: "#pay" },
          { type: "oled", args: { enabled: true } },
        ],
      },
    },
  });
  assert.equal(ok.status, 202);
  for (const [index, step] of [{ type: "tap_selector" }, { type: "tap_selector", selector: "#a", x: -1 }, { type: "oled", enabled: "yes" }].entries()) {
    const bad = await call(env, {
      method: "POST",
      path: "/cmd",
      body: { id: `v070-batch-bad-${index}`, cmd: "batch", args: { steps: [step] } },
    });
    assert.equal(bad.status, 400, `step ${JSON.stringify(step)} → ${bad.status}`);
  }
});

test("batch의 잘못된 steps·옵션·스텝 인자는 400으로 거부한다", async () => {
  const badCases: Record<string, unknown>[] = [
    {}, // steps 없음
    { steps: [] }, // 빈 배열
    { steps: Array.from({ length: MAX_BATCH_STEPS + 1 }, () => ({ type: "state" })) },
    { steps: "state" },
    { steps: [null] },
    { steps: [{ type: "batch", args: { steps: [{ type: "state" }] } }] },
    { steps: [{ type: "torrent_status" }] },
    { steps: [{ type: "reboot" }] },
    { steps: [{ type: "wait" }] },
    { steps: [{ type: "wait", ms: -1 }] },
    { steps: [{ type: "wait", ms: 30_001 }] },
    { steps: [{ type: "wait", args: { ms: "1000" } }] },
    { steps: [{ type: "open", url: "http://insecure.example" }] },
    { steps: [{ type: "click" }] },
    { steps: [{ type: "click", args: { selector: "#a" } }], stopOnError: "yes" },
    { steps: [{ type: "state" }], timeoutMs: 0 },
    { steps: [{ type: "state" }], timeoutMs: "30s" },
    { steps: [{ type: "state", args: "nope" }] },
  ];
  for (const args of badCases) {
    const { env, cmdq } = makeEnv();
    const response = await call(env, { method: "POST", path: "/cmd", body: { cmd: "batch", args } });
    assert.equal(response.status, 400, `${JSON.stringify(args)}는 400이어야 한다`);
    assert.equal(cmdq.entries.size, 0);
  }
});

test("batch 스텝의 wait와 light_mode가 끝까지 통과한다", async () => {
  const { env } = makeEnv();
  const response = await call(env, {
    method: "POST",
    path: "/cmd",
    body: {
      cmd: "batch",
      args: {
        steps: [
          { type: "wait", ms: 0 },
          { type: "wait", args: { ms: 30_000 } },
          { type: "light_mode", enabled: false },
          { type: "sleep", args: { standby: true } },
        ],
      },
    },
  });
  assert.equal(response.status, 202);
});

test("light_mode는 enabled 불리언이 필수다", async () => {
  assert.equal((await call(envOf(), { method: "POST", path: "/cmd", body: { cmd: "light_mode", args: { enabled: true } } })).status, 202);
  assert.equal((await call(envOf(), { method: "POST", path: "/cmd", body: { cmd: "light_mode", args: { enabled: false } } })).status, 202);
  assert.equal((await call(envOf(), { method: "POST", path: "/cmd", body: { cmd: "light_mode", args: {} } })).status, 400);
  assert.equal((await call(envOf(), { method: "POST", path: "/cmd", body: { cmd: "light_mode", args: { enabled: "true" } } })).status, 400);
});

// ---- v0.6.0 KV 최적화 — 결과 캐시·해시 비교 -------------------------------

test("결과 캐시 TTL은 2분 이상이다", () => {
  assert.ok(RESULT_CACHE_TTL_SECONDS >= 120);
});

test("같은 내용 해시는 같고 다른 내용은 다르다", () => {
  assert.equal(contentHash("{\"a\":1}"), contentHash("{\"a\":1}"));
  assert.notEqual(contentHash("{\"a\":1}"), contentHash("{\"a\":2}"));
});

test("결과를 두 번 읽어도 KV get은 한 번 — 메모리 캐시", async () => {
  const { env, results } = makeEnv();
  await call(env, { method: "POST", path: "/result", body: { id: "cache1", cmd: "state", ok: true, data: { n: 1 } } });
  results.resetCounts();
  // 첫 조회는 saveResult가 채운 메모리 캐시에서 바로 나온다.
  assert.equal((await call(env, { path: "/result/cache1" })).status, 200);
  assert.equal((await call(env, { path: "/result/cache1" })).status, 200);
  assert.equal(results.counts.get, 0, "저장 직후 조회는 KV get 0회");
})

test("KV에서 읽은 결과는 두 번째 조회 때 KV get을 다시 하지 않는다", async () => {
  const { env, results } = makeEnv();
  await results.put(resultKey("seeded1"), JSON.stringify({ id: "seeded1", cmd: "state", ok: true, data: { v: 1 }, error: null, at: 1 }), { expirationTtl: 600 });
  results.resetCounts();
  assert.equal((await call(env, { path: "/result/seeded1" })).status, 200);
  assert.equal((await call(env, { path: "/result/seeded1" })).status, 200);
  assert.equal(results.counts.get, 1, "첫 조회만 KV get 1회");
});

test("같은 결과를 다시 저장하면 해시 비교로 KV put을 건너뛴다", async () => {
  const { env, results } = makeEnv();
  const body = { id: "dup1", cmd: "state", ok: true, data: { value: 1 } };
  await call(env, { method: "POST", path: "/result", body });
  assert.equal(results.counts.put, 1);
  await call(env, { method: "POST", path: "/result", body });
  assert.equal(results.counts.put, 1, "같은 내용 재전송은 put 0회");

  // 내용이 바뀌면 다시 쓴다.
  await call(env, { method: "POST", path: "/result", body: { ...body, data: { value: 2 } } });
  assert.equal(results.counts.put, 2);
});

test("같은 내용의 결과는 서버 시각(at)이 달라도 KV put을 건너뛴다", async () => {
  const { env, results } = makeEnv();
  const base = { id: "dup_at", cmd: "state" as const, ok: true, data: { value: 1 }, error: null };
  await saveResult(env, { ...base, at: 1_000 });
  await saveResult(env, { ...base, at: 2_000 });
  assert.equal(results.counts.put, 1, "at만 다른 같은 내용은 put 0회");
  await saveResult(env, { ...base, data: { value: 2 }, at: 3_000 });
  assert.equal(results.counts.put, 2, "내용이 바뀌면 다시 쓴다");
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

// ---- 왕복(엔드투엔드) -----------------------------------------------------

test("v0.4.0 전원 명령 왕복 — sleep 결과에 serviceRunning·screenAwake·standby·activityVisible이 실린다", async () => {
  const { env } = makeEnv();
  await call(env, { method: "POST", path: "/cmd", body: { id: "sleep1", cmd: "sleep", args: { standby: true } } });

  const next = await jsonOf<{ command: { id: string; cmd: string; args: { standby: boolean } } }>(
    await call(env, { path: "/next" }),
  );
  assert.equal(next.command.id, "sleep1");
  assert.equal(next.command.cmd, "sleep");
  assert.equal(next.command.args.standby, true);

  const data = { serviceRunning: true, screenAwake: false, standby: true, activityVisible: false };
  const saved = await call(env, {
    method: "POST",
    path: "/result",
    body: { id: "sleep1", cmd: "sleep", ok: true, data },
  });
  assert.equal(saved.status, 201);

  const read = await jsonOf<{ cmd: string; ok: boolean; data: typeof data }>(
    await call(env, { path: "/result/sleep1" }),
  );
  assert.equal(read.cmd, "sleep");
  assert.deepEqual(read.data, data);
});

test("cmd → next → result → result/:id 왕복", async () => {
  const { env, cmdq, results } = makeEnv();

  const queued = await call(env, { method: "POST", path: "/cmd", body: { id: "e2e", cmd: "state" } });
  assert.equal(queued.status, 202);

  const next = await jsonOf<{ command: { id: string; cmd: string } }>(await call(env, { path: "/next" }));
  assert.equal(next.command.id, "e2e");

  const saved = await call(env, {
    method: "POST",
    path: "/result",
    body: { id: "e2e", cmd: "state", ok: true, data: { url: "https://x.example" } },
  });
  assert.equal(saved.status, 201);

  const read = await jsonOf<{ id: string; ok: boolean }>(await call(env, { path: "/result/e2e" }));
  assert.equal(read.id, "e2e");
  assert.equal(read.ok, true);

  assert.equal(cmdq.counts.list + results.counts.list, 0, "왕복 전체에서 list 0회");
  assert.equal((await call(env, { path: "/next" })).status, 204);
});

// ---- v0.7.0 PR B — /status(메모리 관측) · commandId/만료/타임라인 · kvEstimate · batch 1회 KV ----

test("v0.7.0 /status는 Bearer 토큰이 필요하고 GET만 허용한다", async () => {
  const { env } = makeEnv();
  assert.equal((await call(env, { token: null, path: "/status" })).status, 401);
  assert.equal((await call(env, { token: "wrong-token", path: "/status" })).status, 401);
  const post = await call(env, { method: "POST", path: "/status" });
  assert.equal(post.status, 405);
  assert.equal(post.headers.get("allow"), "GET");
});

test("/status — 관측 전에는 OFFLINE·null·기기 상태 UNKNOWN이며 KV 쓰기 0회", async () => {
  const { env, cmdq } = makeEnv();
  cmdq.resetCounts();
  const response = await call(env, { path: "/status" });
  assert.equal(response.status, 200);
  assert.equal(response.headers.get("cache-control"), "no-store");
  const body = await jsonOf<any>(response);
  assert.equal(body.ok, true);
  assert.equal(body.service, "kkabi-remote-web-relay");
  assert.equal(body.volatile, true);
  assert.equal(body.observationSource, "isolate_memory");
  assert.equal(body.observed, false);
  assert.equal(body.alive, false);
  assert.equal(body.health, "OFFLINE");
  assert.equal(body.lastPollAt, null);
  assert.equal(body.lastCommandAt, null);
  assert.equal(body.lastCommandFinishedAt, null);
  assert.equal(body.lastErrorAt, null);
  assert.equal(body.mode, null);
  assert.equal(body.queueLen, 0);
  assert.equal(body.process, "UNKNOWN");
  assert.equal(body.poll, "UNKNOWN");
  assert.equal(body.webview, "UNKNOWN");
  assert.equal(body.screen, "UNKNOWN");
  assert.equal(body.ageMs, null);
  assert.equal(body.kvEstimate.put, 0);
  assert.equal(body.kvEstimate.delete, 0);
  assert.equal(body.kvEstimate.list, 0);
  assert.equal(cmdq.counts.put, 0);
  assert.equal(cmdq.counts.delete, 0);
  assert.equal(cmdq.counts.list, 0);
});

test("/next 뒤 /status — ONLINE·alive·mode idle, 폴링은 KV에 아무것도 쓰지 않는다", async () => {
  const { env, cmdq } = makeEnv();
  cmdq.resetCounts();
  assert.equal((await call(env, { path: "/next" })).status, 204);
  assert.equal(cmdq.counts.put, 0, "관측은 메모리에만 — KV put 0회");
  assert.deepEqual(cmdq.keys(), []);

  const body = await jsonOf<any>(await call(env, { path: "/status" }));
  assert.equal(body.observed, true);
  assert.equal(body.alive, true);
  assert.equal(body.health, "ONLINE");
  assert.equal(body.mode, "idle");
  assert.equal(body.queueLen, 0);
  assert.ok(body.lastPollAt > 0);
  assert.ok(body.ageMs >= 0 && body.ageMs < 10_000);
  assert.equal(cmdq.counts.get, 1, "/next의 queue get 1회뿐(/status는 메모리 사용)");
  assert.equal(cmdq.counts.put, 0);
  assert.equal(cmdq.counts.delete, 0);
  assert.equal(cmdq.counts.list, 0);
});

test("/status — queueLen·lastCommandAt·lastCommandFinishedAt·lastErrorAt를 기록한다", async () => {
  const { env } = makeEnv();
  await call(env, { path: "/next" }); // 첫 관측 idle
  await call(env, { method: "POST", path: "/cmd", body: { id: "s1", cmd: "state" } });
  await call(env, { method: "POST", path: "/cmd", body: { id: "s2", cmd: "state" } });
  let status = await jsonOf<any>(await call(env, { path: "/status" }));
  assert.equal(status.queueLen, 2);
  assert.equal(status.mode, "idle");

  const next = await jsonOf<{ command: { id: string; pickedUpAt: number } }>(await call(env, { path: "/next" }));
  assert.equal(next.command.id, "s1");
  assert.ok(next.command.pickedUpAt > 0, "Worker가 건넨 시각(pickedUpAt)이 응답에 붙는다");
  status = await jsonOf<any>(await call(env, { path: "/status" }));
  assert.equal(status.queueLen, 1);
  assert.equal(status.mode, "active", "명령을 건넨 직후 active");
  assert.equal(status.lastCommandAt, next.command.pickedUpAt);
  assert.equal(status.lastCommandFinishedAt, null);
  assert.equal(status.lastErrorAt, null);

  await call(env, { method: "POST", path: "/result", body: { id: "s1", cmd: "state", ok: false, error: "boom" } });
  status = await jsonOf<any>(await call(env, { path: "/status" }));
  const firstFinished = status.lastCommandFinishedAt;
  assert.ok(firstFinished > 0);
  assert.equal(status.lastErrorAt, firstFinished, "실패 결과(ok:false)면 lastErrorAt도 함께 기록");

  await call(env, { method: "POST", path: "/result", body: { id: "s2", cmd: "state", ok: true, data: {} } });
  status = await jsonOf<any>(await call(env, { path: "/status" }));
  assert.ok(status.lastCommandFinishedAt >= firstFinished);
  assert.equal(status.lastErrorAt, firstFinished, "성공 결과는 lastErrorAt을 바꾸지 않는다");
});

test("health 경계 — <10초 ONLINE·10~30초 STALE·>30초 OFFLINE", () => {
  assert.equal(healthFromAge(null), "OFFLINE");
  assert.equal(healthFromAge(0), "ONLINE");
  assert.equal(healthFromAge(9_999), "ONLINE");
  assert.equal(healthFromAge(10_000), "STALE");
  assert.equal(healthFromAge(30_000), "STALE");
  assert.equal(healthFromAge(30_001), "OFFLINE");
});

test("inferRelayMode — 힌트 > 명령 수신 > 폴링 간격 순서, 같은 ms는 이전 모드 유지", () => {
  assert.equal(inferRelayMode(null, 1000, false, null), "idle");
  assert.equal(inferRelayMode(null, 1000, true, null), "active");
  assert.equal(inferRelayMode(1000, 1750, false, null), "active", "750ms 간격");
  assert.equal(inferRelayMode(1000, 8000, false, null), "idle", "7초 간격");
  assert.equal(inferRelayMode(1000, 1000, false, null, "active"), "active", "같은 ms(poke)는 이전 모드 유지");
  assert.equal(inferRelayMode(1000, 1750, false, "idle"), "idle", "힌트가 간격 추정보다 우선");
  assert.equal(inferRelayMode(1000, 30_000, false, "active"), "active");
  assert.equal(inferRelayMode(null, 1000, true, "idle"), "idle", "힌트가 명령 수신보다 우선");
});

test("recordPoll 가짜 시각 — health·mode 전이와 /status 산출을 검증한다", async () => {
  const { env } = makeEnv();
  const t0 = 1_800_000_000_000;
  recordPoll(env, t0, {});
  let status = await readRelayStatus(env, t0 + 5_000);
  assert.equal(status.health, "ONLINE");
  assert.equal(status.alive, true);
  assert.equal(status.mode, "idle");
  assert.equal(status.observed, true);

  recordPoll(env, t0 + 5_000, {}); // 5초 간격 → 여전히 idle
  recordPoll(env, t0 + 5_750, {}); // 750ms 간격 → active
  status = await readRelayStatus(env, t0 + 6_000);
  assert.equal(status.mode, "active");
  assert.equal(status.health, "ONLINE");

  status = await readRelayStatus(env, t0 + 16_000); // 마지막 폴링(5,750)에서 10,250ms → STALE
  assert.equal(status.health, "STALE");
  assert.equal(status.alive, true);

  recordPoll(env, t0 + 23_750, { modeHint: "active" }); // 7초 간격이지만 힌트 active 우선
  status = await readRelayStatus(env, t0 + 54_000); // 마지막 폴링에서 30,250ms → OFFLINE
  assert.equal(status.mode, "active");
  assert.equal(status.health, "OFFLINE");
  assert.equal(status.alive, false);

  recordPoll(env, t0 + 54_750, { modeHint: "idle" }); // 750ms 간격이지만 힌트 idle 우선
  status = await readRelayStatus(env, t0 + 60_000);
  assert.equal(status.mode, "idle");
  assert.equal(status.health, "ONLINE");
});

test("v0.7.0 KV 쓰기 0 — 관측 상태는 메모리에만, /next·/status는 put·delete 0회", async () => {
  const { env, cmdq } = makeEnv();
  const t0 = 1_800_000_000_000;
  cmdq.resetCounts();
  recordPoll(env, t0, {});
  // 1시간(3600초) 유휴 7초 폴링 + active 전이 + 30초 유예 창 + idle 복귀
  for (let t = t0 + 7_000; t <= t0 + 3_600_000; t += 7_000) recordPoll(env, t, {});
  const tActive = t0 + 3_607_000;
  recordPoll(env, tActive, { returnedCommand: true });
  for (let t = tActive + 750; t <= tActive + 30_000; t += 750) recordPoll(env, t, {});
  recordPoll(env, tActive + 37_000, {});
  assert.equal(cmdq.counts.get, 0, "recordPoll은 KV get 0");
  assert.equal(cmdq.counts.put, 0, "1시간 폴링+모드 전이에도 KV put 0회");
  assert.equal(cmdq.counts.delete, 0);
  assert.equal(cmdq.counts.list, 0);
  assert.deepEqual(cmdq.keys(), [], "status 같은 관측 키를 KV에 만들지 않는다");

  // HTTP 경로: /next + /status — queue get 1회뿐, put/delete 0
  const fresh = makeEnv();
  fresh.cmdq.resetCounts();
  assert.equal((await call(fresh.env, { path: "/next" })).status, 204);
  const status = await jsonOf<any>(await call(fresh.env, { path: "/status" }));
  assert.equal(status.volatile, true);
  assert.equal(status.observationSource, "isolate_memory");
  assert.equal(fresh.cmdq.counts.get, 1, "queue get 1회뿐(/status는 메모리 사용)");
  assert.equal(fresh.cmdq.counts.put, 0);
  assert.equal(fresh.cmdq.counts.delete, 0);
  assert.equal(fresh.cmdq.counts.list, 0);
  assert.deepEqual(fresh.cmdq.keys(), []);
});

test("기기 상태 선택 필드 — /next 쿼리·헤더·/result 본문에서 받아 /status로 그대로 돌려준다", async () => {
  const { env } = makeEnv();
  await call(env, { path: "/next?process=RUNNING&poll=ACTIVE&webview=READY&screen=VISIBLE" });
  let status = await jsonOf<any>(await call(env, { path: "/status" }));
  assert.equal(status.process, "RUNNING");
  assert.equal(status.poll, "ACTIVE");
  assert.equal(status.webview, "READY");
  assert.equal(status.screen, "VISIBLE");

  // 헤더(X-Relay-*)로도 받고, 모르는 값은 무시해 기존 값을 유지한다.
  await call(env, {
    path: "/next",
    headers: {
      "x-relay-webview": "HUNG",
      "x-relay-screen": "black_overlay",
      "x-relay-process": "bogus",
    },
  });
  status = await jsonOf<any>(await call(env, { path: "/status" }));
  assert.equal(status.webview, "HUNG");
  assert.equal(status.screen, "BLACK_OVERLAY");
  assert.equal(status.process, "RUNNING", "모르는 값은 무시");
  assert.equal(status.poll, "ACTIVE");

  // /result 본문 최상위 필드
  await call(env, {
    method: "POST",
    path: "/result",
    body: { id: "d1", cmd: "state", ok: true, data: {}, process: "STOPPED", screen: "OFF", webview: "LOADING" },
  });
  status = await jsonOf<any>(await call(env, { path: "/status" }));
  assert.equal(status.process, "STOPPED");
  assert.equal(status.screen, "OFF");
  assert.equal(status.webview, "LOADING");
  assert.equal(status.poll, "ACTIVE", "보내지 않은 필드는 유지");
});

test("sanitizeDeviceStatus·parseModeHint — 정해진 열거형만 받는다", () => {
  assert.deepEqual(sanitizeDeviceStatus({ process: "running", screen: "black-overlay", webview: "nope", poll: 3 }), {
    process: "RUNNING",
    screen: "BLACK_OVERLAY",
  });
  assert.deepEqual(sanitizeDeviceStatus("not an object"), {});
  assert.deepEqual(sanitizeDeviceStatus([]), {});
  assert.equal(parseModeHint("active"), "active");
  assert.equal(parseModeHint(" ACTIVE "), "active");
  assert.equal(parseModeHint("idle"), "idle");
  assert.equal(parseModeHint("standby"), "idle");
  assert.equal(parseModeHint("running"), null);
  assert.equal(parseModeHint(null), null);
});

test("/next의 mode 힌트가 폴링 간격 추정보다 우선한다", async () => {
  const { env } = makeEnv();
  await call(env, { path: "/next" });
  await call(env, { path: "/next?mode=active" });
  let status = await jsonOf<any>(await call(env, { path: "/status" }));
  assert.equal(status.mode, "active");
  await call(env, { path: "/next?mode=standby" });
  status = await jsonOf<any>(await call(env, { path: "/status" }));
  assert.equal(status.mode, "idle", "standby 힌트는 idle로 본다");
});

test("/status — 메모리가 빈 아이솔레이트에서도 읽기 전용으로 queueLen만 세고 put·delete는 0회", async () => {
  const { env, cmdq } = makeEnv();
  const now = Date.now();
  await cmdq.put(
    QUEUE_KEY,
    JSON.stringify([
      { id: "q1", cmd: "state", args: {}, at: now - 1_000 },
      { id: "q2", cmd: "state", args: {}, at: now - 1_000, expiresAt: now - 1 }, // 만료 → 세지 않음
    ]),
    { expirationTtl: 120 },
  );
  cmdq.resetCounts();
  const body = await jsonOf<any>(await call(env, { path: "/status" }));
  assert.equal(body.observed, false);
  assert.equal(body.source, undefined, "KV 상태 레코드 폴백은 없다(관측은 메모리 전용)");
  assert.equal(body.queueLen, 1, "만료된 q2는 제외");
  assert.equal(body.health, "OFFLINE");
  assert.equal(body.alive, false);
  assert.equal(cmdq.counts.get, 1, "queue read-only get 1회");
  assert.equal(cmdq.counts.put, 0);
  assert.equal(cmdq.counts.delete, 0, "/status는 읽기 전용");
  assert.equal(cmdq.counts.list, 0);
  // 두 번째 호출은 메모리에 기억한 queueLen을 쓴다 → 추가 KV get 0
  await call(env, { path: "/status" });
  assert.equal(cmdq.counts.get, 1);
});

test("kvEstimate — 이 런타임의 KV 호출 수를 메모리에서 세고 KV에는 저장하지 않는다", async () => {
  const { env, cmdq } = makeEnv();
  let status = await jsonOf<any>(await call(env, { path: "/status" }));
  const base = status.kvEstimate;
  assert.ok(base.get >= 1);
  assert.equal(base.put, 0);

  await call(env, { method: "POST", path: "/cmd", body: { id: "k1", cmd: "state" } }); // queue get 1 + put 1
  await call(env, { path: "/next" }); // queue get 1 + delete 1 (첫 관측 → active 기준선, KV 쓰기 없음)
  await call(env, { method: "POST", path: "/result", body: { id: "k1", cmd: "state", ok: true, data: {} } }); // results put 1
  await call(env, { path: "/result/k1" }); // 메모리 캐시 hit → get 0
  status = await jsonOf<any>(await call(env, { path: "/status" })); // 메모리 사용 → KV 0
  assert.equal(status.kvEstimate.get - base.get, 2);
  assert.equal(status.kvEstimate.put - base.put, 2);
  assert.equal(status.kvEstimate.delete - base.delete, 1);
  assert.equal(status.kvEstimate.list, 0);
  assert.ok(status.kvEstimate.since > 0);
  for (const entry of [...cmdq.entries.values()]) {
    assert.ok(!entry.value.includes("kvEstimate"), "kvEstimate는 KV에 저장하지 않는다");
  }
});

test("없는 결과 404에는 재조회 안내(Retry-After·hint)가 붙고, 조회 응답에 x-result-source 헤더가 있다", async () => {
  const { env, results } = makeEnv();
  const missing = await call(env, { path: "/result/nope2" });
  assert.equal(missing.status, 404);
  assert.equal(missing.headers.get("retry-after"), "1");
  const missingBody = await jsonOf<any>(missing);
  assert.equal(missingBody.ok, false);
  assert.equal(missingBody.error, "not_found");
  assert.match(missingBody.hint, /다시 조회/);

  await call(env, { method: "POST", path: "/result", body: { id: "src1", cmd: "state", ok: true, data: {} } });
  const mem = await call(env, { path: "/result/src1" });
  assert.equal(mem.headers.get("x-result-source"), "memory");

  // 다른 아이솔레이트가 쓴 것처럼 KV에만 있고 메모리 캐시에는 없는 결과
  await results.put(
    resultKey("src2"),
    JSON.stringify({ id: "src2", cmd: "state", ok: true, data: {}, error: null, at: 1 }),
    { expirationTtl: 600 },
  );
  const kvFirst = await call(env, { path: "/result/src2" });
  assert.equal(kvFirst.headers.get("x-result-source"), "kv");
  const memSecond = await call(env, { path: "/result/src2" });
  assert.equal(memSecond.headers.get("x-result-source"), "memory");
});

test("v0.7.0 — commandId 별칭·issuedAt·expiresAt·attempt를 받고 pickedUpAt을 응답에 붙인다", async () => {
  const { env, cmdq } = makeEnv();
  const issuedAt = Date.now() - 500;
  const expiresAt = Date.now() + 60_000;
  const res = await call(env, {
    method: "POST",
    path: "/cmd",
    body: { commandId: "cid-1", cmd: "state", issuedAt, expiresAt, attempt: 2 },
  });
  assert.equal(res.status, 202);
  const body = await jsonOf<{ id: string }>(res);
  assert.equal(body.id, "cid-1");
  const at = (queueOf(cmdq) as any[])[0].at;
  assert.deepEqual((queueOf(cmdq) as any[])[0], {
    id: "cid-1",
    cmd: "state",
    args: {},
    at,
    issuedAt,
    expiresAt,
    attempt: 2,
  });

  const next = await jsonOf<any>(await call(env, { path: "/next" }));
  assert.equal(next.command.id, "cid-1");
  assert.equal(next.command.issuedAt, issuedAt);
  assert.equal(next.command.expiresAt, expiresAt);
  assert.equal(next.command.attempt, 2);
  assert.ok(next.command.pickedUpAt > 0, "기존 필드(id·cmd·args·at)에 pickedUpAt이 선택적으로 더해진다");
});

test("v0.7.0 — 잘못된 issuedAt·expiresAt·attempt·commandId는 400, 만료된 명령은 EXPIRED로 건너뛴다", async () => {
  const { env, cmdq } = makeEnv();
  const now = Date.now();
  const badBodies: Record<string, unknown>[] = [
    { cmd: "state", expiresAt: now - 1 },
    { cmd: "state", expiresAt: "soon" },
    { cmd: "state", issuedAt: -1 },
    { cmd: "state", issuedAt: "now" },
    { cmd: "state", attempt: 0 },
    { cmd: "state", attempt: 1.5 },
    { cmd: "state", attempt: "2" },
    { cmd: "state", attempt: 101 },
    { cmd: "state", attempt: null },
    { commandId: "bad id!", cmd: "state" },
  ];
  for (const body of badBodies) {
    const response = await call(env, { method: "POST", path: "/cmd", body });
    assert.equal(response.status, 400, `${JSON.stringify(body)}는 400이어야 한다`);
  }
  assert.equal(cmdq.entries.size, 0);

  // KV에 직접 쌓인 항목 중 expiresAt이 지난 것만 건너뛰고(EXPIRED), 남은 항목은 이어서 준다.
  await cmdq.put(
    QUEUE_KEY,
    JSON.stringify([
      { id: "gone", cmd: "state", args: {}, at: now, expiresAt: now - 1 },
      { id: "live", cmd: "state", args: {}, at: now, attempt: 3, issuedAt: now - 10 },
    ]),
    { expirationTtl: 120 },
  );
  const first = await jsonOf<any>(await call(env, { path: "/next" }));
  assert.equal(first.command.id, "live");
  assert.equal(first.command.attempt, 3);
  assert.equal(first.command.issuedAt, now - 10);
  assert.equal(cmdq.entries.has(QUEUE_KEY), false, "만료 항목은 함께 정리된다");
});

test("v0.7.0 — 결과의 issuedAt·pickedUpAt·executedAt·reportedAt 선택 타임스탬프를 보존해 돌려준다", async () => {
  const { env } = makeEnv();
  const posted = await call(env, {
    method: "POST",
    path: "/result",
    body: {
      id: "ts1",
      cmd: "batch",
      ok: true,
      data: [],
      issuedAt: 100,
      pickedUpAt: 200,
      executedAt: 300,
      reportedAt: 400,
    },
  });
  assert.equal(posted.status, 201);
  const read = await jsonOf<any>(await call(env, { path: "/result/ts1" }));
  assert.equal(read.issuedAt, 100);
  assert.equal(read.pickedUpAt, 200);
  assert.equal(read.executedAt, 300);
  assert.equal(read.reportedAt, 400);
  assert.ok(read.at > 0, "서버 수신 시각 at은 그대로");

  const bad = await call(env, {
    method: "POST",
    path: "/result",
    body: { id: "ts2", ok: true, executedAt: "yesterday" },
  });
  assert.equal(bad.status, 400);
});

test("v0.7.0 — batch는 명령 1건·결과 1건으로 저장되고 결과 KV put은 1회뿐이다", async () => {
  const { env, cmdq, results } = makeEnv();
  const steps = [
    { type: "open", url: "https://main.optic.or.kr/edu/" },
    { type: "wait", ms: 500 },
    { type: "click", args: { x: 540, y: 830 } },
    { type: "eval", args: { js: "document.title" } },
  ];
  cmdq.resetCounts();
  const queued = await call(env, {
    method: "POST",
    path: "/cmd",
    body: { id: "batch-1", cmd: "batch", args: { steps } },
  });
  assert.equal(queued.status, 202);
  assert.equal(cmdq.counts.put, 1, "batch 명령은 큐 put 1회");
  assert.equal(cmdq.counts.get, 1);

  const next = await jsonOf<any>(await call(env, { path: "/next" }));
  assert.equal(next.command.id, "batch-1");
  assert.equal(next.command.args.steps.length, 4);
  assert.equal(cmdq.counts.delete, 1, "큐에서 꺼낼 때 delete 1회");
  assert.equal(cmdq.counts.put, 1, "꺼내기에서 추가 put 없음(관측 상태도 KV 쓰기 없음)");

  const stepResults = steps.map((step, index) => ({
    index,
    type: step.type,
    ok: true,
    durationMs: 100 + index,
    value: index === 3 ? "보수교육" : null,
    error: null,
  }));
  results.resetCounts();
  const saved = await call(env, {
    method: "POST",
    path: "/result",
    body: { id: "batch-1", cmd: "batch", ok: true, data: stepResults },
  });
  assert.equal(saved.status, 201);
  assert.equal(results.counts.put, 1, "batch 결과 전체가 1회 put으로 합산 저장");

  // 같은 결과를 다시 보내도(서버 시각만 다름) 해시 비교로 put 0회 — 재전송 안전
  const resent = await call(env, {
    method: "POST",
    path: "/result",
    body: { id: "batch-1", cmd: "batch", ok: true, data: stepResults },
  });
  assert.equal(resent.status, 201);
  assert.equal(results.counts.put, 1, "중복 전송은 KV put 0회");

  results.resetCounts();
  const first = await jsonOf<any>(await call(env, { path: "/result/batch-1" }));
  assert.equal(first.data.length, 4);
  assert.equal(first.data[3].value, "보수교육");
  const second = await jsonOf<any>(await call(env, { path: "/result/batch-1" }));
  assert.equal(second.data.length, 4);
  assert.equal(results.counts.get, 0, "저장 직후 조회는 메모리 캐시 → KV get 0회");

  const status = await jsonOf<any>(await call(env, { path: "/status" }));
  assert.equal(status.queueLen, 0);
});

// ---- v0.7.1 — 명령 계약 자동 검증 · 중복 명령 · batch 요약 --------------------------

function readContractSpec() {
  const url = new URL("../../contracts/commands.json", import.meta.url);
  return parseContractSpec(JSON.parse(readFileSync(url, "utf-8")));
}

test("v0.7.1 — Worker 명령 목록이 contracts/commands.json 과 같아야 한다 (불일치면 실패)", () => {
  const spec = readContractSpec();
  const problems = checkContract(spec, {
    allowed: ALLOWED_COMMANDS,
    batchStepCommands: BATCH_STEP_COMMANDS,
    maxBatchSteps: MAX_BATCH_STEPS,
    maxBatchTimeoutMs: MAX_BATCH_TIMEOUT_MS,
  });
  assert.deepEqual(problems, [], `계약 불일치: ${problems.join(" / ")}`);
  assert.equal(spec.allowed.length, ALLOWED_COMMANDS.length);
  assert.equal(spec.batchStepCommands.length, BATCH_STEP_COMMANDS.length);
});

test("v0.7.1 — 한쪽에만 명령이 있으면 계약 검사가 불일치를 검출한다", () => {
  const spec = readContractSpec();
  // Android에만 있는 명령(Worker 누락 시뮬레이션)
  const missingInWorker = checkContract(spec, {
    allowed: ALLOWED_COMMANDS.filter((cmd) => cmd !== "oled"),
    batchStepCommands: BATCH_STEP_COMMANDS,
    maxBatchSteps: MAX_BATCH_STEPS,
    maxBatchTimeoutMs: MAX_BATCH_TIMEOUT_MS,
  });
  assert.ok(missingInWorker.some((p) => p.includes("oled")), missingInWorker.join(" / "));

  // Worker에만 있는 명령(Android 누락 시뮬레이션)
  const extraInWorker = checkContract(spec, {
    allowed: [...ALLOWED_COMMANDS, "reboot"],
    batchStepCommands: [...BATCH_STEP_COMMANDS, "reboot"],
    maxBatchSteps: MAX_BATCH_STEPS,
    maxBatchTimeoutMs: MAX_BATCH_TIMEOUT_MS,
  });
  assert.ok(extraInWorker.some((p) => p.includes("reboot")), extraInWorker.join(" / "));

  // batch 스텝 목록·상한 불일치도 잡는다
  const stepMismatch = checkContract(spec, {
    allowed: ALLOWED_COMMANDS,
    batchStepCommands: BATCH_STEP_COMMANDS.filter((cmd) => cmd !== "tap_selector"),
    maxBatchSteps: 31,
    maxBatchTimeoutMs: MAX_BATCH_TIMEOUT_MS,
  });
  assert.ok(stepMismatch.some((p) => p.includes("tap_selector")));
  assert.ok(stepMismatch.some((p) => p.includes("maxBatchSteps")));
});

test("v0.7.1 — oled·tap_selector 허용, batch 스텝 oled 허용, 잘못된 인자는 400", async () => {
  const { env } = makeEnv();
  for (const [index, body] of [
    { cmd: "oled", args: {} },
    { cmd: "oled", args: { enabled: true } },
    { cmd: "tap_selector", args: { selector: "#go" } },
    { cmd: "batch", args: { steps: [{ type: "oled", enabled: true }] } },
    { cmd: "batch", args: { steps: [{ type: "tap_selector", selector: "#go" }] } },
  ].entries()) {
    const response = await call(env, { method: "POST", path: "/cmd", body: { id: `v071-ok-${index}`, ...body } });
    assert.equal(response.status, 202, `${JSON.stringify(body)} → ${response.status}`);
  }
  for (const [index, body] of [
    { cmd: "oled", args: { enabled: "true" } },
    { cmd: "oled", args: { enabled: 0 } },
    { cmd: "tap_selector", args: {} },
    { cmd: "tap_selector", args: { selector: "" } },
    { cmd: "tap_selector", args: { selector: "#a", x: "1" } },
    { cmd: "batch", args: { steps: [{ type: "oled", enabled: "yes" }] } },
    { cmd: "batch", args: { steps: [{ type: "tap_selector", args: {} }] } },
  ].entries()) {
    const badEnv = makeEnv();
    const response = await call(badEnv.env, { method: "POST", path: "/cmd", body: { id: `v071-bad-${index}`, ...body } });
    assert.equal(response.status, 400, `${JSON.stringify(body)} → ${response.status}`);
  }
});

test("v0.7.1 — batch의 autoOled 옵션과 스텝 옵션(skipIf·retries·retryDelayMs) 계약", async () => {
  const { env } = makeEnv();
  const ok = await call(env, {
    method: "POST",
    path: "/cmd",
    body: {
      id: "v071-batch-opts",
      cmd: "batch",
      args: {
        autoOled: false,
        autoOledOnErrors: true,
        steps: [
          { type: "wait", ms: 10, skipIf: "#done", retries: 1, retryDelayMs: 250 },
          { type: "state" },
        ],
      },
    },
  });
  assert.equal(ok.status, 202);
  for (const [index, args] of [
    { autoOled: "yes", steps: [{ type: "state" }] },
    { autoOledOnErrors: 1, steps: [{ type: "state" }] },
    { steps: [{ type: "state", skipIf: "" }] },
    { steps: [{ type: "state", skipIf: 3 }] },
    { steps: [{ type: "state", retries: -1 }] },
    { steps: [{ type: "state", retries: MAX_STEP_RETRIES + 1 }] },
    { steps: [{ type: "state", retries: 1.5 }] },
    { steps: [{ type: "state", retryDelayMs: -1 }] },
    { steps: [{ type: "state", retryDelayMs: 5_001 }] },
  ].entries()) {
    const badEnv = makeEnv();
    const response = await call(badEnv.env, { method: "POST", path: "/cmd", body: { id: `v071-opts-bad-${index}`, cmd: "batch", args } });
    assert.equal(response.status, 400, `${JSON.stringify(args)} → ${response.status}`);
  }
});

test("v0.7.1 — 같은 commandId를 두 번 넣어도 큐에는 한 번만 (duplicate:true, put 추가 0)", async () => {
  const { env, cmdq } = makeEnv();
  const first = await call(env, { method: "POST", path: "/cmd", body: { id: "dup-1", cmd: "state" } });
  assert.equal(first.status, 202);
  assert.equal((await jsonOf<{ duplicate?: boolean }>(first)).duplicate, undefined);
  const putsAfterFirst = cmdq.counts.put;
  const second = await call(env, { method: "POST", path: "/cmd", body: { id: "dup-1", cmd: "state" } });
  assert.equal(second.status, 202);
  assert.equal((await jsonOf<{ duplicate?: boolean }>(second)).duplicate, true);
  assert.equal(cmdq.counts.put, putsAfterFirst, "중복 POST /cmd는 KV put을 더 하지 않는다");
  const queued = queueOf(cmdq) as { id: string }[];
  assert.deepEqual(queued.map((item) => item.id), ["dup-1"]);

  // 같은 id로 다른 내용을 보내도 이미 대기 중인 원래 명령을 유지한다(재실행 금지).
  const conflicting = await call(env, { method: "POST", path: "/cmd", body: { id: "dup-1", cmd: "open", args: { url: "https://a.example" } } });
  assert.equal(conflicting.status, 202);
  assert.equal((await jsonOf<{ duplicate?: boolean }>(conflicting)).duplicate, true);
  assert.equal((queueOf(cmdq) as { cmd: string }[])[0].cmd, "state");
});

test("v0.7.1 — 결과의 batch 요약과 duplicate 표시를 검증·보존한다", async () => {
  const { env, results } = makeEnv();
  const summary = {
    batchId: "b1",
    status: "COMPLETED",
    expectedCount: 12,
    completedCount: 11,
    failedCount: 0,
    skippedCount: 1,
    startedAt: 1_000,
    completedAt: 2_000,
    oledRequested: true,
  };
  const saved = await call(env, {
    method: "POST",
    path: "/result",
    body: { id: "b1", cmd: "batch", ok: true, data: [], batch: summary },
  });
  assert.equal(saved.status, 201);
  const stored = await jsonOf<any>(await call(env, { path: "/result/b1" }));
  assert.deepEqual(stored.batch, summary);
  assert.equal(stored.duplicate, undefined);

  // duplicate:true 재전송은 내용 해시에서 duplicate를 빼므로 KV put 0회.
  const putsBefore = results.counts.put;
  const resent = await call(env, {
    method: "POST",
    path: "/result",
    body: { id: "b1", cmd: "batch", ok: true, data: [], batch: summary, duplicate: true },
  });
  assert.equal(resent.status, 201);
  assert.equal((await jsonOf<{ duplicate?: boolean }>(resent)).duplicate, true);
  assert.equal(results.counts.put, putsBefore, "duplicate 재전송은 KV put 0회");
  const reread = await jsonOf<any>(await call(env, { path: "/result/b1" }));
  assert.deepEqual(reread.batch, summary, "저장된 결과 내용은 그대로다(재전송 표시는 응답에만)");

  // 잘못된 batch 요약은 400
  for (const [index, badBatch] of [
    "nope",
    { status: "DONE", expectedCount: 1, completedCount: 1, failedCount: 0, skippedCount: 0, startedAt: 1, completedAt: 2, oledRequested: false },
    { ...summary, expectedCount: -1 },
    { ...summary, completedCount: 1.5 },
    { ...summary, oledRequested: "yes" },
    { ...summary, batchId: "bad id!" },
  ].entries()) {
    const badEnv = makeEnv();
    const response = await call(badEnv.env, {
      method: "POST",
      path: "/result",
      body: { id: `bad-batch-${index}`, cmd: "batch", ok: false, data: [], batch: badBatch },
    });
    assert.equal(response.status, 400, `${JSON.stringify(badBatch)} → ${response.status}`);
  }
  const parsed = parseResultInput({ id: "x", cmd: "batch", ok: true, batch: summary }, 10);
  assert.equal(parsed.ok, true);
  assert.equal(BATCH_STATUS_VALUES.includes("OLED_ON"), true);
  assert.equal(sanitizeBatchSummary(summary).ok, true);
});

// ---- v0.8.0 — 원격 파일 업로드 (POST /upload · GET /file/:id · upload_file) ---------------

const UPLOAD_FILE_ID = "0123456789abcdef0123456789abcdef";

function base64Of(text: string): string {
  const bytes = new TextEncoder().encode(text);
  let binary = "";
  for (const byte of bytes) binary += String.fromCharCode(byte);
  return btoa(binary);
}

async function uploadText(env: Env, text: string, filename = "sample.txt", mime = "text/plain") {
  return call(env, {
    method: "POST",
    path: "/upload",
    body: { filename, mime, data: base64Of(text) },
  });
}

test("v0.8.0 — 파일명 정제: 경로 탈출·제어문자·예약 문자를 막고 확장자를 지킨다", () => {
  assert.equal(sanitizeFileName("../../etc/passwd"), "passwd");
  assert.equal(sanitizeFileName("..\\..\\evil.txt"), "evil.txt");
  assert.equal(sanitizeFileName("\u0000a/b:c*d?.png"), "b_c_d_.png");
  assert.equal(sanitizeFileName("   ...   "), "file");
  assert.equal(sanitizeFileName(".."), "file");
  assert.equal(sanitizeFileName("photo.JPG"), "photo.JPG");
  assert.equal(sanitizeFileName("안경 견적서.pdf"), "안경 견적서.pdf");
  assert.equal(sanitizeFileName("  .hidden  "), "hidden");

  const long = sanitizeFileName("a".repeat(200) + ".jpeg");
  assert.ok(long !== null);
  assert.equal(long!.length, 120);
  assert.ok(long!.endsWith(".jpeg"), long!);

  // 타입·길이 규칙
  assert.equal(sanitizeFileName(null), null);
  assert.equal(sanitizeFileName(123), null);
  assert.equal(sanitizeFileName(""), null);
  assert.equal(sanitizeFileName("   "), null);
  assert.equal(sanitizeFileName("a".repeat(MAX_UPLOAD_FILENAME_LENGTH + 1)), null);
});

test("v0.8.0 — MIME 화이트리스트: 소문자·파라미터 제거 후 허용 목록만 통과", () => {
  assert.equal(normalizeUploadMime("IMAGE/JPEG; charset=utf-8"), "image/jpeg");
  assert.equal(normalizeUploadMime(" image/png "), "image/png");
  assert.equal(normalizeUploadMime("image/webp"), "image/webp");
  assert.equal(normalizeUploadMime("application/pdf"), "application/pdf");
  assert.equal(normalizeUploadMime("text/plain"), "text/plain");
  assert.equal(normalizeUploadMime("image/gif"), null);
  assert.equal(normalizeUploadMime("text/html"), null);
  assert.equal(normalizeUploadMime("application/x-msdownload"), null);
  assert.equal(normalizeUploadMime(null), null);
  assert.deepEqual([...ALLOWED_UPLOAD_MIME_TYPES], ["image/jpeg", "image/png", "image/webp", "application/pdf", "text/plain"]);
});

test("v0.8.0 — base64 크기 계산: 잘못된 형식·상한 초과를 거부한다", () => {
  assert.equal(base64DecodedSize(btoa("hello")), 5);
  assert.equal(base64DecodedSize(btoa("a")), 1);
  assert.equal(base64DecodedSize("not base64!"), null);
  assert.equal(base64DecodedSize("abc"), null);
  assert.equal(base64DecodedSize(""), null);
  assert.equal(base64DecodedSize("A".repeat(MAX_UPLOAD_BASE64_CHARS + 4)), null);

  // 정확히 4MiB(패딩 포함 최대 길이)는 통과, 그보다 크면 거부
  const exact = "A".repeat(MAX_UPLOAD_BASE64_CHARS - 2) + "==";
  assert.equal(exact.length, MAX_UPLOAD_BASE64_CHARS);
  assert.equal(base64DecodedSize(exact), MAX_UPLOAD_FILE_BYTES);
  const over = parseUploadInput({ filename: "big.bin", mime: "application/pdf", data: "A".repeat(MAX_UPLOAD_BASE64_CHARS + 4) });
  assert.equal(over.ok, false);
  assert.equal((over as { status: number }).status, 413);
});

test("v0.8.0 — POST /upload 본문 검증: 성공은 정제된 메타를, 잘못된 입력은 400/413을 돌려준다", () => {
  const ok = parseUploadInput({ filename: "../../사진 1.png", mime: "image/png", data: btoa("PNGDATA") });
  assert.equal(ok.ok, true);
  const value = (ok as { ok: true; value: { filename: string; mime: string; size: number } }).value;
  assert.equal(value.filename, "사진 1.png");
  assert.equal(value.mime, "image/png");
  assert.equal(value.size, 7);

  const bad = [
    { filename: "a.txt", mime: "image/gif", data: btoa("x") },
    { filename: "a.txt", mime: "text/plain", data: "%%%not-base64%%%" },
    { filename: "a.txt", mime: "text/plain", data: "" },
    { filename: "", mime: "text/plain", data: btoa("x") },
    { filename: "a.txt", data: btoa("x") },
    null,
    [],
  ];
  for (const body of bad) {
    const parsed = parseUploadInput(body);
    assert.equal(parsed.ok, false, JSON.stringify(body));
    assert.equal((parsed as { status: number }).status, 400);
  }
  // 빈 파일(0바이트)은 400
  const emptyBytes = parseUploadInput({ filename: "a.txt", mime: "text/plain", data: "====" });
  assert.equal(emptyBytes.ok, false);
});

test("v0.8.0 — POST /upload: 201로 file_id를 발급하고 파일은 file:<id> 임시 키에만 저장한다(큐 무변경, list 0회)", async () => {
  const { env, cmdq, results } = makeEnv();
  const text = "안녕하세요, 원격 파일 업로드 테스트입니다.";
  const before = Date.now();
  const response = await uploadText(env, text, "../../업로드 테스트.txt", "TEXT/PLAIN; charset=utf-8");
  assert.equal(response.status, 201);
  const body = await jsonOf<{
    ok: boolean;
    file_id: string;
    filename: string;
    mime: string;
    size: number;
    ttlSeconds: number;
    expiresAt: number;
  }>(response);
  assert.equal(body.ok, true);
  assert.match(body.file_id, FILE_ID_PATTERN);
  assert.equal(body.filename, "업로드 테스트.txt");
  assert.equal(body.mime, "text/plain");
  assert.equal(body.size, new TextEncoder().encode(text).length);
  assert.equal(body.ttlSeconds, DEFAULT_FILE_TTL_SECONDS);
  assert.ok(body.expiresAt > before, "만료 시각은 현재보다 뒤여야 한다");
  assert.ok(body.expiresAt <= before + DEFAULT_FILE_TTL_SECONDS * 1000 + 5_000);

  // 파일 본문은 RESULTS의 file:<id> 키 하나에만 있고, 명령 큐 CMDP는 비어 있다(대용량 본문이 큐에 안 들어간다).
  assert.deepEqual(cmdq.keys(), []);
  assert.deepEqual(results.keys(), [fileKey(body.file_id)]);
  assert.equal(results.entries.has(`${FILE_PREFIX}${body.file_id}`), true);
  const entry = results.entries.get(fileKey(body.file_id))!;
  assert.ok(entry.expiresAt !== null, "임시 키에 TTL이 걸려야 한다");
  const ttlSec = (entry.expiresAt! - Date.now()) / 1000;
  assert.ok(ttlSec > DEFAULT_FILE_TTL_SECONDS - 20 && ttlSec <= DEFAULT_FILE_TTL_SECONDS, `TTL ${ttlSec}`);
  const stored = JSON.parse(entry.value) as { file_id: string; data: string; filename: string; mime: string };
  assert.equal(stored.file_id, body.file_id);
  assert.equal(stored.data, base64Of(text));
  assert.equal(stored.filename, "업로드 테스트.txt");
  assert.equal(cmdq.counts.list + results.counts.list, 0, "업로드에서도 list 0회");
  assert.equal(cmdq.counts.put + cmdq.counts.get + cmdq.counts.delete, 0, "업로드는 명령 큐 KV를 건드리지 않는다");
});

test("v0.8.0 — POST /upload 검증: 토큰 401, 나쁜 MIME·base64 400, 과대 본문 413", async () => {
  const { env, results } = makeEnv();
  const unauthorized = await call(env, { method: "POST", path: "/upload", token: null, body: { filename: "a.txt", mime: "text/plain", data: base64Of("x") } });
  assert.equal(unauthorized.status, 401);

  for (const [index, body] of [
    { filename: "a.gif", mime: "image/gif", data: base64Of("x") },
    { filename: "a.txt", mime: "text/plain", data: "not base64!!" },
    { filename: "a.txt", mime: "text/plain", data: "" },
    { filename: "", mime: "text/plain", data: base64Of("x") },
    { mime: "text/plain", data: base64Of("x") },
  ].entries()) {
    const response = await call(env, { method: "POST", path: "/upload", body });
    assert.equal(response.status, 400, `${index}: ${JSON.stringify(body)} → ${response.status}`);
  }

  // 4MiB를 넘는 base64(5.6MB 문자열) — 본문 상한 안이지만 디코드 용량 초과 → 413
  const oversized = "A".repeat(MAX_UPLOAD_BASE64_CHARS + 4);
  const tooBig = await call(env, {
    method: "POST",
    path: "/upload",
    body: { filename: "big.pdf", mime: "application/pdf", data: oversized },
  });
  assert.equal(tooBig.status, 413);

  // 본문 자체가 상한을 넘으면 413
  const giant = await call(env, { method: "POST", path: "/upload", rawBody: "x".repeat(MAX_UPLOAD_BODY_BYTES + 1) });
  assert.equal(giant.status, 413);

  // 잘못된 요청은 아무것도 저장하지 않는다
  assert.equal(results.entries.size, 0);

  // 메서드 오류
  assert.equal((await call(env, { path: "/upload" })).status, 405);
});

test("v0.8.0 — GET /file/:id: 단발 조회 — 한 번 읽으면 삭제되고 두 번째는 404", async () => {
  const { env, results } = makeEnv();
  const text = "단발 조회 테스트 파일";
  const uploaded = await jsonOf<{ file_id: string; filename: string; mime: string; size: number }>(await uploadText(env, text, "note.txt", "text/plain"));
  const id = uploaded.file_id;
  assert.equal(results.entries.size, 1);

  const first = await call(env, { path: `/file/${id}` });
  assert.equal(first.status, 200);
  const body = await jsonOf<{ ok: boolean; file_id: string; filename: string; mime: string; size: number; data: string }>(first);
  assert.equal(body.ok, true);
  assert.equal(body.file_id, id);
  assert.equal(body.filename, "note.txt");
  assert.equal(body.mime, "text/plain");
  assert.equal(body.size, uploaded.size);
  assert.equal(body.data, base64Of(text));
  assert.equal(results.entries.has(fileKey(id)), false, "소비 후 즉시 키 삭제");
  assert.equal(results.counts.delete, 1);

  const putsBefore = results.counts.put;
  const second = await call(env, { path: `/file/${id}` });
  assert.equal(second.status, 404);
  const missing = await jsonOf<{ ok: boolean; error: string; hint: string }>(second);
  assert.equal(missing.ok, false);
  assert.equal(missing.error, "not_found");
  assert.ok(missing.hint.length > 0);
  assert.equal(results.counts.put, putsBefore, "404 경로에서 KV put 0회");
  assert.equal(results.counts.get, 1, "두 번째 조회는 claim로 KV get 0회(총 get 1회)");
});

test("v0.8.0 — GET /file/:id: 첫 KV get이 null이어도(최종일관성) claim을 풀어 두 번째 조회에서 200으로 회복하고 세 번째는 404", async () => {
  const { env, results } = makeEnv();
  const text = "최종일관성 회복 테스트 파일";
  const uploaded = await jsonOf<{ file_id: string }>(await uploadText(env, text, "stale.txt", "text/plain"));
  const id = uploaded.file_id;
  assert.equal(results.counts.get, 0, "업로드 put은 get 0회");

  // 첫 get만 null — 다른 아이솔레이트에 아직 전파되지 않은 상황. 키 자체는 살아 있어야 한다.
  results.staleNullOnce.add(fileKey(id));
  const first = await call(env, { path: `/file/${id}` });
  assert.equal(first.status, 404);
  assert.equal(results.counts.get, 1, "첫 조회는 KV get 1회");
  assert.equal(results.counts.delete, 0, "null이면 삭제하지 않는다");
  assert.equal(results.entries.has(fileKey(id)), true, "파일은 아직 KV에 남아 있다");

  // claim이 풀려 두 번째 조회가 다시 KV를 읽는다 → 200 성공 + 즉시 삭제.
  const second = await call(env, { path: `/file/${id}` });
  assert.equal(second.status, 200);
  const body = await jsonOf<{ ok: boolean; file_id: string; filename: string; mime: string; size: number; data: string }>(second);
  assert.equal(body.ok, true);
  assert.equal(body.file_id, id);
  assert.equal(body.filename, "stale.txt");
  assert.equal(body.mime, "text/plain");
  assert.equal(body.data, base64Of(text));
  assert.equal(results.entries.has(fileKey(id)), false, "소비 후 즉시 키 삭제");
  assert.equal(results.counts.get, 2, "두 번째 조회가 KV를 다시 읽었다");
  assert.equal(results.counts.delete, 1, "삭제 1회");

  // 성공 뒤에는 claim이 남아 세 번째 조회는 KV get 0회로 404.
  const third = await call(env, { path: `/file/${id}` });
  assert.equal(third.status, 404);
  assert.equal(results.counts.get, 2, "세 번째 조회는 claim로 KV get 0회");
  assert.equal(results.counts.delete, 1);
  assert.equal(results.counts.list, 0);
});

test("v0.8.0 — GET /file/:id: KV 조회 일시 오류(503) 뒤에도 claim이 풀려 다음 재시도가 200으로 회복한다", async () => {
  const { env, results } = makeEnv();
  const text = "일시 오류 회복 테스트";
  const uploaded = await jsonOf<{ file_id: string }>(await uploadText(env, text, "retry.txt", "text/plain"));
  const id = uploaded.file_id;

  results.failGetOnce.add(fileKey(id));
  const failed = await call(env, { path: `/file/${id}` });
  assert.equal(failed.status, 503);
  assert.equal(results.entries.has(fileKey(id)), true, "예외 경로에서는 파일을 지우지 않는다");

  // claim이 남아 있으면 여기서 404로 막힌다 — 풀려 있어야 200으로 회복한다.
  const retried = await call(env, { path: `/file/${id}` });
  assert.equal(retried.status, 200);
  const body = await jsonOf<{ data: string }>(retried);
  assert.equal(body.data, base64Of(text));
  assert.equal(results.entries.has(fileKey(id)), false, "성공 후 삭제");
  assert.equal((await call(env, { path: `/file/${id}` })).status, 404);
  assert.equal(results.counts.list, 0);
});

test("v0.8.0 — GET /file/:id: 만료·깨진 레코드 경로에서도 claim을 남기지 않는다", async () => {
  const { env, results } = makeEnv();
  const brokenId = newFileId();
  await results.put(fileKey(brokenId), "{not-json", { expirationTtl: 600 });
  assert.equal((await call(env, { path: `/file/${brokenId}` })).status, 404);
  assert.equal(results.entries.has(fileKey(brokenId)), false, "깨진 레코드는 정리");
  // claim이 남지 않아 다음 조회도 KV get이 1회 늘어난다.
  const getsBefore = results.counts.get;
  assert.equal((await call(env, { path: `/file/${brokenId}` })).status, 404);
  assert.equal(results.counts.get - getsBefore, 1, "깨진 레코드 404 뒤 claim이 풀려 재조회 가능");
  assert.equal(results.counts.list, 0);
});

test("v0.8.0 — GET /file/:id: 동시 소비 경합 — 같은 아이솔레이트의 동시 요청 중 하나만 성공한다", async () => {
  const { env, results } = makeEnv();
  const text = "동시 소비 테스트";
  const uploaded = await jsonOf<{ file_id: string }>(await uploadText(env, text));
  const id = uploaded.file_id;
  const getsBefore = results.counts.get;
  const deletesBefore = results.counts.delete;

  const [a, b] = await Promise.all([call(env, { path: `/file/${id}` }), call(env, { path: `/file/${id}` })]);
  const statuses = [a.status, b.status].sort();
  assert.deepEqual(statuses, [200, 404], "동시에 두 요청이 와도 하나만 200");
  assert.equal(results.counts.get - getsBefore, 1, "동시 요청에서도 KV get은 1회");
  assert.equal(results.counts.delete - deletesBefore, 1, "KV delete도 1회");
  const winners = [a, b].filter((response) => response.status === 200);
  const got = await jsonOf<{ data: string }>(winners[0]);
  assert.equal(got.data, base64Of(text));
});

test("v0.8.0 — GET /file/:id: 만료·형식 오류·미존재·메서드 오류를 거부한다", async () => {
  const { env, results } = makeEnv();

  // 만료된 레코드(expires_at이 과거) → 404 + 키 삭제
  const expiredId = newFileId();
  await saveFile(env, {
    file_id: expiredId,
    filename: "old.txt",
    mime: "text/plain",
    size: 4,
    data: base64Of("old!"),
    created_at: Date.now() - 700_000,
    expires_at: Date.now() - 1_000,
  });
  const expired = await call(env, { path: `/file/${expiredId}` });
  assert.equal(expired.status, 404);
  assert.equal(results.entries.has(fileKey(expiredId)), false, "만료 파일은 정리된다");

  // 존재하지 않는 유효 형식 id → 404
  assert.equal((await call(env, { path: `/file/${newFileId()}` })).status, 404);

  // 형식 오류(대문자·짧음·기호) → 400
  for (const bad of ["ABC", "0123456789ABCDEF0123456789ABCDEF", "0123456789abcdef0123456789abcde", "zzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzz", "0123456789abcdef0123456789abcdef/extra"]) {
    const response = await call(env, { path: `/file/${bad}` });
    assert.ok(response.status === 400 || response.status === 404, `${bad} → ${response.status}`);
  }
  assert.equal((await call(env, { path: "/file/0123456789ABCDEF0123456789ABCDEF" })).status, 400);
  assert.equal((await call(env, { path: "/file/zzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzz" })).status, 400);

  // 메서드·인증
  const uploaded = await jsonOf<{ file_id: string }>(await uploadText(env, "auth"));
  assert.equal((await call(env, { method: "POST", path: `/file/${uploaded.file_id}` })).status, 405);
  assert.equal((await call(env, { token: null, path: `/file/${uploaded.file_id}` })).status, 401);
  assert.equal((await call(env, { token: "wrong-token", path: `/file/${uploaded.file_id}` })).status, 401);
  assert.equal(results.counts.list, 0);
});

test("v0.8.0 — POST /cmd: upload_file(및 set_file_input 별칭) 인자 검증과 큐 저장(본문 없이 file_id만)", async () => {
  const { env, cmdq } = makeEnv();
  const baseArgs = {
    file_id: UPLOAD_FILE_ID,
    filename: "../../사진.png",
    mime: "image/png",
    selector: "#file-input",
    timeout_ms: 20_000,
  };

  for (const [index, cmd] of ["upload_file", "set_file_input"].entries()) {
    const response = await call(env, {
      method: "POST",
      path: "/cmd",
      body: { id: `up-${index}`, cmd, args: cmd === "upload_file" ? baseArgs : { ...baseArgs, timeoutMs: undefined } },
    });
    assert.equal(response.status, 202, `${cmd} → ${response.status}`);
  }
  const queued = queueOf(cmdq) as { id: string; cmd: string; args: Record<string, unknown> }[];
  assert.deepEqual(queued.map((item) => item.cmd), ["upload_file", "set_file_input"]);
  assert.equal(queued[0].args.file_id, UPLOAD_FILE_ID);
  assert.equal(queued[0].args.filename, "../../사진.png");
  assert.equal("data" in queued[0].args, false, "큐에는 파일 본문이 들어가지 않는다");
  assert.deepEqual(cmdq.keys(), [QUEUE_KEY], "명령은 여전히 단일 queue 키에만");

  // timeoutMs 별칭 허용
  const aliasTimeout = await call(env, {
    method: "POST",
    path: "/cmd",
    body: { id: "up-alias", cmd: "upload_file", args: { ...baseArgs, timeout_ms: undefined, timeoutMs: DEFAULT_UPLOAD_TIMEOUT_MS } },
  });
  assert.equal(aliasTimeout.status, 202);

  // 잘못된 인자 → 400
  const badCases: Record<string, unknown>[] = [
    { ...baseArgs, file_id: "ABCDEF0123456789abcdef0123456789" },
    { ...baseArgs, file_id: "abc" },
    { ...baseArgs, file_id: 123 },
    { ...baseArgs, filename: "" },
    { ...baseArgs, filename: "a".repeat(MAX_UPLOAD_FILENAME_LENGTH + 1) },
    { ...baseArgs, mime: "image/gif" },
    { ...baseArgs, mime: "text/html" },
    { ...baseArgs, selector: "" },
    { ...baseArgs, selector: 42 },
    { ...baseArgs, selector: "a".repeat(2_001) },
    { ...baseArgs, timeout_ms: 999 },
    { ...baseArgs, timeout_ms: 30_001 },
    { ...baseArgs, timeout_ms: 15_000.5 },
    { ...baseArgs, timeout_ms: "15000" },
  ];
  for (const [index, args] of badCases.entries()) {
    const response = await call(env, { method: "POST", path: "/cmd", body: { id: `up-bad-${index}`, cmd: "upload_file", args } });
    assert.equal(response.status, 400, `${JSON.stringify(args)} → ${response.status}`);
  }

  // upload_file은 batch 스텝이 아니다
  const batch = await call(env, {
    method: "POST",
    path: "/cmd",
    body: { id: "up-batch", cmd: "batch", args: { steps: [{ type: "upload_file", ...baseArgs }] } },
  });
  assert.equal(batch.status, 400);

  // 직접 검증 함수: 인자 없음/누락
  assert.ok(validateUploadCommandArgs({}) !== null);
  assert.ok(validateUploadCommandArgs(baseArgs) === null);
  assert.equal(DEFAULT_UPLOAD_TIMEOUT_MS, 15_000);
});

test("v0.8.0 — 왕복: /upload → /cmd upload_file → /next → /file/:id → /result (전체 경로 list 0회, 본문은 큐에 없음)", async () => {
  const { env, cmdq, results } = makeEnv();
  const text = "왕복 테스트 문서 내용";
  const uploaded = await jsonOf<{ file_id: string; filename: string; mime: string; size: number }>(
    await uploadText(env, text, "report.txt", "text/plain"),
  );

  const cmd = await call(env, {
    method: "POST",
    path: "/cmd",
    body: {
      id: "rt-upload-1",
      cmd: "upload_file",
      args: { file_id: uploaded.file_id, filename: uploaded.filename, mime: uploaded.mime, selector: "input[type=file]" },
    },
  });
  assert.equal(cmd.status, 202);

  // 기기가 다음 명령을 꺼낸다 — 큐 응답에는 file_id만 있고 파일 본문은 없다.
  const next = await call(env, { path: "/next" });
  assert.equal(next.status, 200);
  const nextBody = await jsonOf<{ command: { id: string; cmd: string; args: Record<string, unknown> } }>(next);
  assert.equal(nextBody.command.cmd, "upload_file");
  assert.equal(nextBody.command.args.file_id, uploaded.file_id);
  assert.equal("data" in nextBody.command.args, false);

  // 기기가 파일을 단발 조회한다.
  const file = await call(env, { path: `/file/${uploaded.file_id}` });
  assert.equal(file.status, 200);
  const fileBody = await jsonOf<{ data: string; filename: string }>(file);
  assert.equal(fileBody.data, base64Of(text));
  assert.equal(fileBody.filename, "report.txt");
  assert.equal((await call(env, { path: `/file/${uploaded.file_id}` })).status, 404);

  // 결과를 보고한다.
  const result = await call(env, {
    method: "POST",
    path: "/result",
    body: { id: "rt-upload-1", cmd: "upload_file", ok: true, data: { file_id: uploaded.file_id, attached: true } },
  });
  assert.equal(result.status, 201);

  assert.equal(cmdq.counts.list + results.counts.list, 0, "왕복 전체에서 KV list 0회");
  assert.deepEqual(cmdq.keys(), [], "큐 키는 비워졌다(파일 본문이 큐에 들어간 적 없음)");
  assert.equal(results.keys().some((key) => key.startsWith(FILE_PREFIX)), false, "파일 키는 소비 후 삭제됐다");
});

test("v0.8.0 — 파일 TTL은 60~600초로 클램프되고, 파일 저장 실패(put 오류)는 503으로 알린다", async () => {
  const { env, results } = makeEnv();
  env.FILE_TTL_SECONDS = "5";
  const short = await jsonOf<{ ttlSeconds: number }>(await uploadText(env, "ttl"));
  assert.equal(short.ttlSeconds, 60, "최소 60초");

  env.FILE_TTL_SECONDS = "999999";
  const long = await jsonOf<{ ttlSeconds: number }>(await uploadText(env, "ttl2"));
  assert.equal(long.ttlSeconds, 600, "최대 600초");

  // KV put 실패 → 503 (성공을 주장하지 않는다)
  const { env: failing, results: failingResults } = makeEnv();
  // 다음 put 키(file:... )를 실패시킨다 — file_id를 먼저 알 수 없으므로 put 자체를 막는다.
  failingResults.failPutKeys.add(fileKey("x"));
  const originalPut = failingResults.put.bind(failingResults);
  failingResults.put = async (key: string, value: string, options?: { expirationTtl?: number }) => {
    if (key.startsWith(FILE_PREFIX)) throw new Error("kv put limit");
    return originalPut(key, value, options);
  };
  const failed = await uploadText(failing, "fail");
  assert.equal(failed.status, 503);
  assert.equal(failingResults.entries.size, 0);
  assert.equal(results.counts.list, 0);
});

test("v0.8.0 — consumeFile 직접 호출: 저장→소비→소비 후 재호출은 null(같은 아이솔레이트)", async () => {
  const { env, results } = makeEnv();
  const id = newFileId();
  await saveFile(env, {
    file_id: id,
    filename: "direct.txt",
    mime: "text/plain",
    size: 2,
    data: base64Of("hi"),
    created_at: Date.now(),
    expires_at: Date.now() + 60_000,
  });
  const first = await consumeFile(env, id, Date.now());
  assert.ok(first !== null);
  assert.equal(first!.data, base64Of("hi"));
  assert.equal(results.entries.has(fileKey(id)), false);
  const getsAfter = results.counts.get;
  const second = await consumeFile(env, id, Date.now());
  assert.equal(second, null);
  assert.equal(results.counts.get, getsAfter, "이미 소비한 id는 KV get 0회로 거부");
  assert.equal(results.counts.list, 0);
});

// ---- v0.8.1 — upload_file 가드·검증 강화 ------------------------------------------------

test("v0.8.1 — normalizeUploadMime: 혼합 MIME·제어문자·빈/오류 파라미터·과도한 길이를 거부한다", () => {
  // 정상(파라미터 허용)
  assert.equal(normalizeUploadMime("IMAGE/PNG; charset=utf-8"), "image/png");
  assert.equal(normalizeUploadMime("application/pdf; x=1"), "application/pdf");
  assert.equal(normalizeUploadMime('text/plain; charset="utf-8"'), "text/plain");

  const bad: unknown[] = [
    "image/png, image/jpeg", // 혼합 MIME
    "image/png text/plain",
    "image/png; charset=utf-8, text/html",
    "image/png;", // 빈 파라미터
    "image/png;;charset=utf-8",
    "image/png; charset", // '=' 없음
    "image/png; =utf-8",
    "image/png; charset=utf;8",
    "image/png; charset=",
    "image/png;\r\nX-Injected: 1", // 제어문자
    "image/png; charset=ut\u0000f-8",
    "image/png; charset=ut\ud800-8", // 짝 없는 서로게이트
    "image/gif",
    "text/html",
    "",
    "   ",
    null,
    42,
    "image/png; x=" + "a".repeat(MAX_UPLOAD_MIME_LENGTH),
  ];
  for (const raw of bad) {
    assert.equal(normalizeUploadMime(raw), null, `거부돼야 한다: ${JSON.stringify(raw)}`);
  }
  assert.ok("image/png; x=".length + MAX_UPLOAD_MIME_LENGTH > MAX_UPLOAD_MIME_LENGTH);
});

test("v0.8.1 — validateUploadCommandArgs: 빈 값·형식 오류·제어문자·혼합 MIME·크기 상한·본문 포함을 400으로 거부한다", () => {
  const valid = {
    file_id: UPLOAD_FILE_ID,
    filename: "사진.png",
    mime: "image/png",
    selector: "#file-input",
    timeout_ms: 15_000,
    size: 1_234,
  };
  assert.equal(validateUploadCommandArgs(valid), null);
  // 경계값은 통과한다.
  assert.equal(validateUploadCommandArgs({ ...valid, filename: "a".repeat(MAX_UPLOAD_FILENAME_LENGTH) }), null);
  assert.equal(validateUploadCommandArgs({ ...valid, selector: "a".repeat(2_000) }), null);
  assert.equal(validateUploadCommandArgs({ ...valid, timeout_ms: 1_000 }), null);
  assert.equal(validateUploadCommandArgs({ ...valid, timeout_ms: 30_000 }), null);
  assert.equal(validateUploadCommandArgs({ ...valid, timeout_ms: undefined, timeoutMs: 15_000 }), null);
  assert.equal(validateUploadCommandArgs({ ...valid, timeoutMs: 15_000 }), null); // 둘 다 같은 값
  assert.equal(validateUploadCommandArgs({ ...valid, size: 1 }), null);
  assert.equal(validateUploadCommandArgs({ ...valid, size: MAX_UPLOAD_FILE_BYTES }), null);

  const bad: Record<string, unknown>[] = [
    // args 자체
    null as unknown as Record<string, unknown>,
    [] as unknown as Record<string, unknown>,
    "args" as unknown as Record<string, unknown>,
    // file_id
    { ...valid, file_id: "ABCDEF0123456789abcdef0123456789" },
    { ...valid, file_id: "0123456789abcdef0123456789abcde" },
    { ...valid, file_id: ` ${UPLOAD_FILE_ID}` },
    { ...valid, file_id: `${UPLOAD_FILE_ID}\n` },
    { ...valid, file_id: "0123456789abcdef0123456789abcdeg" },
    { ...valid, file_id: 123 },
    { ...valid, file_id: null },
    { ...valid, file_id: undefined },
    // filename
    { ...valid, filename: "" },
    { ...valid, filename: "   " },
    { ...valid, filename: "a".repeat(MAX_UPLOAD_FILENAME_LENGTH + 1) },
    { ...valid, filename: "a\nb.txt" },
    { ...valid, filename: "a\u0000b.txt" },
    { ...valid, filename: "a\u007fb.txt" },
    { ...valid, filename: "a\ud800.txt" },
    { ...valid, filename: 42 },
    { ...valid, filename: null },
    { ...valid, filename: undefined },
    // mime
    { ...valid, mime: "image/gif" },
    { ...valid, mime: "image/png, image/jpeg" },
    { ...valid, mime: "image/png; charset=utf-8\r\nX: y" },
    { ...valid, mime: "image/png;" },
    { ...valid, mime: "image/png; charset" },
    { ...valid, mime: "" },
    { ...valid, mime: 42 },
    { ...valid, mime: undefined },
    // selector
    { ...valid, selector: "" },
    { ...valid, selector: "   " },
    { ...valid, selector: "a".repeat(2_001) },
    { ...valid, selector: "#a\u0000b" },
    { ...valid, selector: "#a\nb" },
    { ...valid, selector: "#a\udc00b" },
    { ...valid, selector: 42 },
    { ...valid, selector: null },
    // size
    { ...valid, size: 0 },
    { ...valid, size: -1 },
    { ...valid, size: MAX_UPLOAD_FILE_BYTES + 1 },
    { ...valid, size: 1.5 },
    { ...valid, size: "1024" },
    { ...valid, size: null },
    // timeout
    { ...valid, timeout_ms: 999 },
    { ...valid, timeout_ms: 30_001 },
    { ...valid, timeout_ms: 15_000.5 },
    { ...valid, timeout_ms: Number.NaN },
    { ...valid, timeout_ms: Number.POSITIVE_INFINITY },
    { ...valid, timeout_ms: "15000" },
    { ...valid, timeoutMs: 0 },
    { ...valid, timeout_ms: 15_000, timeoutMs: 20_000 }, // 서로 다른 값
    // 파일 본문·허용되지 않은 키
    { ...valid, data: btoa("x") },
    { ...valid, data: "" },
    { ...valid, content: "x" },
    { ...valid, ...JSON.parse('{"__proto__":{"polluted":true}}') } as Record<string, unknown>,
  ];
  for (const [index, args] of bad.entries()) {
    const error = validateUploadCommandArgs(args);
    assert.ok(error !== null, `#$index 400으로 거부돼야 한다: ${JSON.stringify(args)}`);
  }
});

test("v0.8.1 — POST /cmd: 강화된 upload_file 검증이 실제 라우트에서 400을 돌려준다", async () => {
  const { env } = makeEnv();
  const baseArgs = { file_id: UPLOAD_FILE_ID, filename: "사진.png", mime: "image/png", selector: ".upload", timeout_ms: 15_000 };
  assert.equal(
    (await call(env, { method: "POST", path: "/cmd", body: { id: "up-v081-ok", cmd: "upload_file", args: baseArgs } })).status,
    202,
  );
  const badCases: Record<string, unknown>[] = [
    { ...baseArgs, mime: "image/png, application/pdf" },
    { ...baseArgs, mime: "image/png; charset" },
    { ...baseArgs, filename: "report.pdf\r\n" },
    { ...baseArgs, filename: "\ud800.txt" },
    { ...baseArgs, selector: "#file\u0000" },
    { ...baseArgs, size: MAX_UPLOAD_FILE_BYTES + 1 },
    { ...baseArgs, timeout_ms: 15_000, timeoutMs: 20_000 },
    { ...baseArgs, data: "QUJD" },
    { ...baseArgs, extra: "nope" },
  ];
  for (const [index, args] of badCases.entries()) {
    const response = await call(env, { method: "POST", path: "/cmd", body: { id: `up-v081-bad-${index}`, cmd: "upload_file", args } });
    assert.equal(response.status, 400, `#${index} → ${response.status}: ${JSON.stringify(args)}`);
  }
  // POST /upload도 같은 MIME 규칙을 쓴다.
  const badMime = await call(env, {
    method: "POST",
    path: "/upload",
    body: { filename: "a.png", mime: "image/png; charset", data: base64Of("x") },
  });
  assert.equal(badMime.status, 400);
});


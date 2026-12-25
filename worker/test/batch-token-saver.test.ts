/**
 * PR-T2 테스트 — `batch` 토큰 절약 옵트인 인자 검증과 compact 결과 호환.
 *
 * 검증 범위:
 *   1. `validateBatchArgs` — 선택 불리언 3종(`screenshotOnErrorOnly` · `summary` · `compact`)의
 *      true/false/미지정 통과, 비-불리언("yes"·1·0·{}·[]·null) 명확한 400 거부, 기존 인자 하위 호환.
 *   2. `parseBatchTokenSaverOptions` — 미지정 기본 false, 지정한 값만 true.
 *   3. HTTP — `POST /cmd` 로 들어온 batch 새 인자가 202 로 통과·`/next` 로 그대로 전달되고,
 *      잘못된 타입은 400 + 명확한 이유를 돌려준다.
 *   4. `worker/src/compact.ts` 호환 — Android 가 `summary`/`compact` 로 압축한 batch 결과
 *      (`data = { ok, stepCount, passedCount, failedCount, failedStepIndex, summary, steps[] }`)를
 *      `POST /result`·`GET /result/:id?compact=1` 이 그대로 다루고, 그 안에 `op: "eval"` 스텝이 있으면
 *      `resultContainsEval` 이 true 라서 ETag/304/sinceHash 캐싱에서 제외된다.
 */

import assert from "node:assert/strict";
import { test } from "node:test";

import worker, { type Env } from "../src/index.ts";
import {
  BATCH_TOKEN_SAVER_FIELDS,
  parseBatchTokenSaverOptions,
  validateBatchArgs,
  type RelayResult,
} from "../src/commands.ts";
import {
  compactResult,
  contentEtag,
  formatEtag,
  matchesIfNoneMatch,
  resultContainsEval,
  utf8ByteLength,
} from "../src/compact.ts";

const TOKEN = "test-token-0123456789abcdef";
const BASE = "https://relay.example.workers.dev";

// ---- 메모리 KV 하네스 (token-saver.test.ts 와 같은 방식) ----------------------

interface Entry {
  value: string;
  expiresAt: number | null;
}

class FakeKV {
  readonly entries = new Map<string, Entry>();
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
    throw new Error("KV list는 무료 플랜 한도 때문에 쓰지 않는다");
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

function call(
  env: Env,
  options: { method?: string; body?: unknown; path?: string; headers?: Record<string, string> } = {},
): Promise<Response> {
  const { method = "GET", body, path = "/", headers: extra } = options;
  const headers = new Headers();
  headers.set("authorization", `Bearer ${TOKEN}`);
  if (extra) for (const [key, value] of Object.entries(extra)) headers.set(key, value);
  let payload: string | undefined;
  if (body !== undefined) {
    payload = JSON.stringify(body);
    headers.set("content-type", "application/json");
  }
  return worker.fetch(new Request(`${BASE}${path}`, { method, headers, body: payload }), env);
}

async function bodyOf(response: Response): Promise<{ bytes: number; text: string }> {
  const buffer = await response.arrayBuffer();
  return { bytes: buffer.byteLength, text: new TextDecoder().decode(buffer) };
}

const BATCH_STEPS = [
  { type: "open", url: "https://main.optic.or.kr/edu/" },
  { type: "wait", ms: 500 },
  { type: "screenshot" },
];

// ---- 1. validateBatchArgs ----------------------------------------------------

test("PR-T2 validateBatchArgs — screenshotOnErrorOnly·summary·compact 는 true/false/미지정 통과", () => {
  assert.deepEqual([...BATCH_TOKEN_SAVER_FIELDS], ["screenshotOnErrorOnly", "summary", "compact"]);
  assert.equal(validateBatchArgs({ steps: BATCH_STEPS }), null, "미지정 = 기존 동작 그대로 통과");

  for (const field of BATCH_TOKEN_SAVER_FIELDS) {
    assert.equal(validateBatchArgs({ steps: BATCH_STEPS, [field]: true }), null, `${field}=true`);
    assert.equal(validateBatchArgs({ steps: BATCH_STEPS, [field]: false }), null, `${field}=false`);
  }
  assert.equal(
    validateBatchArgs({
      steps: BATCH_STEPS,
      screenshotOnErrorOnly: true,
      summary: true,
      compact: true,
      stopOnError: false,
      timeoutMs: 10_000,
      autoOled: false,
      autoOledOnErrors: true,
    }),
    null,
  );
});

test("PR-T2 validateBatchArgs — 비-불리언(\"yes\"·1·0·{}·[]·null)은 이름을 밝혀 거부한다", () => {
  const badValues: Array<[string, unknown]> = [
    ["문자열", "yes"],
    ["문자열 true", "true"],
    ["숫자 1", 1],
    ["숫자 0", 0],
    ["객체", { on: true }],
    ["배열", [true]],
    ["null", null],
  ];
  for (const field of BATCH_TOKEN_SAVER_FIELDS) {
    for (const [label, bad] of badValues) {
      const error = validateBatchArgs({ steps: BATCH_STEPS, [field]: bad });
      assert.equal(
        error,
        `batch의 ${field}는 true/false여야 합니다`,
        `${field} ${label} → 이유가 필드 이름과 true/false 를 담아야 한다`,
      );
    }
  }
});

test("PR-T2 validateBatchArgs — 기존 batch 인자 검증·기본값은 그대로다", () => {
  assert.equal(validateBatchArgs({ steps: BATCH_STEPS, stopOnError: "yes" }), "batch의 stopOnError는 true/false여야 합니다");
  assert.equal(validateBatchArgs({ steps: BATCH_STEPS, timeoutMs: 0 }), "batch의 timeoutMs는 양수여야 합니다");
  assert.equal(validateBatchArgs({ steps: [] }), "batch에는 steps 배열(1개 이상)이 필요합니다");
});

test("PR-T2 parseBatchTokenSaverOptions — 미지정은 false, 지정한 값만 true", () => {
  assert.deepEqual(parseBatchTokenSaverOptions({}), { screenshotOnErrorOnly: false, summary: false, compact: false });
  assert.deepEqual(
    parseBatchTokenSaverOptions({ screenshotOnErrorOnly: true }),
    { screenshotOnErrorOnly: true, summary: false, compact: false },
  );
  assert.deepEqual(
    parseBatchTokenSaverOptions({ summary: true, compact: true }),
    { screenshotOnErrorOnly: false, summary: true, compact: true },
  );
  assert.deepEqual(
    parseBatchTokenSaverOptions({ screenshotOnErrorOnly: false, summary: false, compact: false }),
    { screenshotOnErrorOnly: false, summary: false, compact: false },
  );
});

// ---- 2. HTTP /cmd — 실제 라우트에서 202/400 --------------------------------

test("PR-T2 POST /cmd — batch 새 옵션 인자를 202 로 받고 /next 로 그대로 내려준다", async () => {
  const { env } = makeEnv();
  const response = await call(env, {
    method: "POST",
    path: "/cmd",
    body: {
      id: "batch-t2-ok",
      cmd: "batch",
      args: {
        steps: BATCH_STEPS,
        stopOnError: false,
        screenshotOnErrorOnly: true,
        summary: true,
        compact: true,
      },
    },
  });
  const accepted = await bodyOf(response);
  assert.equal(response.status, 202, accepted.text);
  assert.equal(JSON.parse(accepted.text).ok, true);

  const next = await call(env, { path: "/next" });
  assert.equal(next.status, 200);
  const delivered = JSON.parse(await next.text()) as {
    command: { cmd: string; args: Record<string, unknown> };
  };
  assert.equal(delivered.command.cmd, "batch");
  assert.equal(delivered.command.args.screenshotOnErrorOnly, true);
  assert.equal(delivered.command.args.summary, true);
  assert.equal(delivered.command.args.compact, true);
  assert.equal(delivered.command.args.stopOnError, false);
  assert.deepEqual(delivered.command.args.steps, BATCH_STEPS);
});

test("PR-T2 POST /cmd — batch 옵션 타입이 틀리면 400 과 명확한 이유를 돌려준다", async () => {
  const { env } = makeEnv();
  for (const [field, bad] of [
    ["screenshotOnErrorOnly", "yes"],
    ["screenshotOnErrorOnly", 1],
    ["summary", {}],
    ["compact", "1"],
  ] as Array<[string, unknown]>) {
    const response = await call(env, {
      method: "POST",
      path: "/cmd",
      body: { id: `batch-t2-bad-${field}`, cmd: "batch", args: { steps: BATCH_STEPS, [field]: bad } },
    });
    const body = JSON.parse(await response.text()) as { ok: boolean; error: string };
    assert.equal(response.status, 400, `${field} ${JSON.stringify(bad)}`);
    assert.equal(body.ok, false);
    assert.equal(body.error, `batch의 ${field}는 true/false여야 합니다`);
  }
});

test("PR-T2 POST /cmd — 옵션이 없는 기존 batch 요청은 그대로 통과한다", async () => {
  const { env } = makeEnv();
  const response = await call(env, {
    method: "POST",
    path: "/cmd",
    body: { id: "batch-legacy", cmd: "batch", args: { steps: BATCH_STEPS } },
  });
  assert.equal(response.status, 202);
  const next = JSON.parse(await (await call(env, { path: "/next" })).text()) as {
    command: { args: Record<string, unknown> };
  };
  assert.deepEqual(Object.keys(next.command.args), ["steps"]);
});

// ---- 3. compact.ts — Android 압축 batch 결과 호환 ---------------------------

function compactBatchResultData(withEval: boolean): Record<string, unknown> {
  return {
    ok: !withEval ? true : false,
    stepCount: 5,
    passedCount: 4,
    failedCount: 1,
    failedStepIndex: 3,
    summary: "4/5 done · 1 failed (step 4 click): 요소를 찾지 못했습니다: #play",
    steps: [
      { index: 0, op: "open", ok: true, durationMs: 120 },
      { index: 1, op: withEval ? "eval" : "wait", ok: true, durationMs: 20 },
      { index: 2, op: "state", ok: true, durationMs: 35 },
      { index: 3, op: "click", ok: false, durationMs: 40, error: "요소를 찾지 못했습니다: #play" },
      { index: 4, op: "screenshot", ok: true, durationMs: 12, skipped: true },
    ],
  };
}

function compactBatchResult(id: string, withEval: boolean): RelayResult {
  return {
    id,
    cmd: "batch",
    ok: false,
    data: compactBatchResultData(withEval),
    error: "4번째 스텝(click) 실패: 요소를 찾지 못했습니다: #play",
    at: 1_767_000_000_000,
  };
}

test("PR-T2 resultContainsEval — 압축 batch 결과의 data.steps[].op 도 본다", () => {
  assert.equal(resultContainsEval(compactBatchResult("b-eval", true)), true);
  assert.equal(resultContainsEval(compactBatchResult("b-noeval", false)), false);
  // 기존 배열 모양 batch 결과
  const arrayResult: RelayResult = {
    id: "b-array",
    cmd: "batch",
    ok: true,
    data: [
      { index: 0, type: "open", ok: true, durationMs: 1, value: {}, error: null },
      { index: 1, type: "eval", ok: true, durationMs: 1, value: {}, error: null },
    ],
    error: null,
    at: 1_767_000_000_000,
  };
  assert.equal(resultContainsEval(arrayResult), true);
  // cmd 자체가 eval · 객체 data 의 op/type/cmd
  assert.equal(
    resultContainsEval({ id: "e1", cmd: "eval", ok: true, data: { result: 1 }, error: null, at: 1 }),
    true,
  );
  assert.equal(
    resultContainsEval({ id: "e2", cmd: "state", ok: true, data: { op: "eval" }, error: null, at: 1 }),
    true,
  );
});

test("PR-T2 compactResult — 압축 batch 결과를 그대로 다루고 textSnippet 에 요약 스칼라를 담는다", () => {
  const result = compactBatchResult("b-compact", false);
  const compact = compactResult(result, 1000);
  assert.equal(compact.cmd, "batch");
  assert.equal(compact.ok, false);
  assert.equal(compact.fullBytes, utf8ByteLength(JSON.stringify(result)));
  // 원본 키 구조 유지 — data 는 객체 그대로, steps 배열 보존
  const data = compact.data as Record<string, unknown>;
  assert.equal(data.stepCount, 5);
  assert.equal(data.passedCount, 4);
  assert.equal(data.failedCount, 1);
  assert.equal(data.failedStepIndex, 3);
  assert.equal(data.summary, "4/5 done · 1 failed (step 4 click): 요소를 찾지 못했습니다: #play");
  assert.equal((data.steps as unknown[]).length, 5);
  // error 가 있는 결과의 textSnippet 은 간결한 오류 문구 중심(비밀값 마스킹 포함)
  assert.equal(compact.textSnippet, "4번째 스텝(click) 실패: 요소를 찾지 못했습니다: #play");
  assert.equal(compact.omittedFields, undefined, "작은 압축 batch 는 생략 필드 없음");
  assert.equal(compact.screenshotBytes, undefined);
  assert.equal(compact.ringLogCount, undefined);
});

test("PR-T2 compactResult — 압축 batch 의 실패 error 에 든 합성 비밀값을 마스킹한다", () => {
  const result: RelayResult = {
    id: "b-secret",
    cmd: "batch",
    ok: false,
    data: {
      ok: false,
      stepCount: 1,
      passedCount: 0,
      failedCount: 1,
      failedStepIndex: 0,
      summary: "요소 실패: Authorization: Bearer SYNTHETIC_TOKEN_1234567890",
      steps: [
        {
          index: 0,
          op: "click",
          ok: false,
          durationMs: 15,
          error: "Authorization: Bearer SYNTHETIC_TOKEN_1234567890 · api_key=sk_test_SYNTHETIC_KEY_987654",
        },
      ],
    },
    error: "1번째 스텝(click) 실패: Authorization: Bearer SYNTHETIC_TOKEN_1234567890",
    at: 1_767_000_000_000,
  };
  const compact = compactResult(result, 1000);
  const serialized = JSON.stringify(compact);
  assert.equal(serialized.includes("SYNTHETIC_TOKEN_1234567890"), false, serialized);
  assert.equal(serialized.includes("sk_test_SYNTHETIC_KEY_987654"), false, serialized);
  assert.equal(serialized.includes("***"), true);
  assert.equal(compact.textSnippet.includes("SYNTHETIC"), false);
});

test("PR-T2 GET /result/:id — eval 스텝이 든 압축 batch 결과는 ETag/304/sinceHash 제외, 아니면 캐싱 유지", async () => {
  const { env } = makeEnv();

  // eval 스텝이 든 압축 batch 결과 → ETag 없음, If-None-Match:* 에도 200, sinceHash 무시
  const withEvalBody = compactBatchResult("batch-t2-eval", true);
  assert.equal(
    (await call(env, { method: "POST", path: "/result", body: withEvalBody })).status,
    201,
  );
  const evalFull = await call(env, { path: "/result/batch-t2-eval" });
  assert.equal(evalFull.status, 200);
  assert.equal(evalFull.headers.get("etag"), null, "eval 스텝이 든 압축 batch 결과에는 ETag 금지");
  const eval304 = await call(env, {
    path: "/result/batch-t2-eval?compact=1",
    headers: { "if-none-match": "*" },
  });
  assert.equal(eval304.status, 200, "If-None-Match:* 에도 304 미응답");
  assert.equal(eval304.headers.get("etag"), null);
  const evalCompact = JSON.parse(await eval304.text()) as { data: { steps: unknown[] } };
  assert.equal(evalCompact.data.steps.length, 5);
  const evalSince = await call(env, {
    path: `/result/batch-t2-eval?sinceHash=${"a".repeat(64)}`,
  });
  assert.equal(evalSince.status, 200);
  assert.notEqual(JSON.parse(await evalSince.text()).unchanged, true, "eval 결과는 sinceHash 미적용");

  // eval 스텝이 없는 압축 batch 결과 → ETag 발급, If-None-Match 일치 시 304(본문 0)
  const noEvalBody = compactBatchResult("batch-t2-noeval", false);
  assert.equal((await call(env, { method: "POST", path: "/result", body: noEvalBody })).status, 201);
  const first = await call(env, { path: "/result/batch-t2-noeval?compact=1" });
  assert.equal(first.status, 200);
  const etag = first.headers.get("etag");
  assert.ok(etag && etag.startsWith('"sha256:'), `etag=${etag}`);
  const firstBody = JSON.parse(await first.text()) as { data: { stepCount: number }; textSnippet: string };
  assert.equal(firstBody.data.stepCount, 5);
  assert.equal(firstBody.textSnippet.includes("4번째 스텝(click) 실패"), true, firstBody.textSnippet);

  const second = await call(env, {
    path: "/result/batch-t2-noeval?compact=1",
    headers: { "if-none-match": etag },
  });
  assert.equal(second.status, 304);
  assert.equal((await second.arrayBuffer()).byteLength, 0, "304 본문 0바이트");

  // 해시는 저장된 결과(full 응답) JSON 그대로의 결정적 해시 — sinceHash 불일치로 full 응답+ETag 를 받는다.
  const fullFirst = await call(env, { path: `/result/batch-t2-noeval?sinceHash=${"0".repeat(64)}` });
  const fullPayload = JSON.parse(await fullFirst.text());
  const { etag: expectedEtag, hash } = await contentEtag("result", fullPayload);
  assert.equal(etag, expectedEtag);
  assert.equal(expectedEtag, formatEtag(hash));
  // compact 와 full 조회의 ETag 는 같은 리소스 상태 해시다.
  assert.equal(fullFirst.headers.get("etag"), etag);
});

test("PR-T2 GET /result/:id — 압축 batch 결과의 After 크기가 Before 보다 크게 작다", async () => {
  const { env } = makeEnv();
  // Android 기본(옵션 없음) 결과 배열과 압축 요약 결과를 비교(합성 fixture)
  const base64 = "D".repeat(158_004);
  const beforeData = [
    { index: 0, type: "open", ok: true, durationMs: 10, value: { url: "https://main.optic.or.kr/edu/" }, error: null },
    { index: 1, type: "wait", ok: true, durationMs: 500, value: { waitedMs: 1500 }, error: null },
    { index: 2, type: "click", ok: true, durationMs: 40, value: { ok: true }, error: null },
    { index: 3, type: "eval", ok: true, durationMs: 20, value: { result: "대한안경사협회" }, error: null },
    {
      index: 4,
      type: "screenshot",
      ok: true,
      durationMs: 180,
      value: { format: "jpeg", width: 486, height: 1080, quality: 60, base64 },
      error: null,
    },
  ];
  const beforeResult: RelayResult = {
    id: "batch-t2-before",
    cmd: "batch",
    ok: true,
    data: beforeData,
    error: null,
    at: 1_767_000_000_000,
  };
  const afterResult: RelayResult = {
    id: "batch-t2-after",
    cmd: "batch",
    ok: true,
    data: {
      ok: true,
      stepCount: 5,
      passedCount: 5,
      failedCount: 0,
      failedStepIndex: null,
      summary: "5/5 done",
      steps: [
        { index: 0, op: "open", ok: true, durationMs: 10 },
        { index: 1, op: "wait", ok: true, durationMs: 500 },
        { index: 2, op: "click", ok: true, durationMs: 40 },
        { index: 3, op: "eval", ok: true, durationMs: 20, detail: "대한안경사협회" },
        { index: 4, op: "screenshot", ok: true, durationMs: 180, skipped: true },
      ],
    },
    error: null,
    at: 1_767_000_000_000,
  };
  assert.equal((await call(env, { method: "POST", path: "/result", body: beforeResult })).status, 201);
  assert.equal((await call(env, { method: "POST", path: "/result", body: afterResult })).status, 201);
  const before = await bodyOf(await call(env, { path: "/result/batch-t2-before" }));
  const after = await bodyOf(await call(env, { path: "/result/batch-t2-after?compact=1&maxChars=1000" }));
  assert.equal(before.text.includes(base64), true);
  assert.equal(after.text.includes(base64), false);
  assert.ok(after.bytes < before.bytes / 50, `after=${after.bytes} before=${before.bytes}`);
  const parsedAfter = JSON.parse(after.text) as { data: { stepCount: number; summary: string }; textSnippet: string };
  assert.equal(parsedAfter.data.stepCount, 5);
  assert.equal(parsedAfter.data.summary, "5/5 done");
  // error 가 없는 성공 결과의 textSnippet 은 data 요약 스칼라를 담는다.
  assert.equal(parsedAfter.textSnippet.includes("stepCount=5"), true, parsedAfter.textSnippet);
  assert.equal(parsedAfter.textSnippet.includes("summary=5/5 done"), true, parsedAfter.textSnippet);
});

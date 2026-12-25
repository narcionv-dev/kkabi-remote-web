/**
 * PR-T1 토큰 절약 옵트인 응답 테스트 — `?compact=1` · `?maxChars=` · `ETag/304` · `?sinceHash=` · 비밀값 마스킹.
 *
 * 검증 범위:
 *   1. 순수 모듈(`src/compact.ts`) — maxChars 클램프, UTF-8/코드포인트 안전 절단(ASCII·한글·日本語·中文·emoji·
 *      긴 문자열·빈 문자열·고아 서로게이트), secret masking(synthetic placeholder), canonicalJson·SHA-256 ETag,
 *      If-None-Match/sinceHash 파싱, eval 결과 판별
 *   2. HTTP(`src/index.ts`) — 기본 호출 100% 하위 호환, `GET /status?compact=1`, `GET /result/:id?compact=1`,
 *      Before/After 바이트 수(스크린샷 base64 1/10 이상 절감), `maxChars=100` 전 문자권, ETag 결정론·304(본문 0),
 *      `sinceHash` unchanged/changed, **`eval` 결과 304/캐싱 금지**, 비밀값 비노출
 *
 * 실제 라우트는 `GET /status`·`GET /result/:id` 뿐이다(`/state`·`/eval`·`/logs` 라우트 없음 — `eval` 은 명령 종류).
 */

import assert from "node:assert/strict";
import { test } from "node:test";

import worker, { type Env } from "../src/index.ts";
import type { RelayResult } from "../src/commands.ts";
import type { RelayStatusResponse } from "../src/store.ts";
import {
  DEFAULT_MAX_CHARS,
  MAX_MAX_CHARS,
  MIN_MAX_CHARS,
  base64DecodedBytes,
  canonicalJson,
  compactResult,
  compactStatus,
  contentEtag,
  formatEtag,
  htmlToText,
  isCompactRequested,
  looksLikeBase64Image,
  maskSecrets,
  matchesIfNoneMatch,
  parseMaxChars,
  parseSinceHash,
  resultContainsEval,
  sha256Hex,
  truncateCodePoints,
  utf8ByteLength,
  type CompactResultResponse,
  type CompactStatusResponse,
} from "../src/compact.ts";

const TOKEN = "test-token-0123456789abcdef";
const BASE = "https://relay.example.workers.dev";

/** 짝 없는 서로게이트(깨진 문자)가 하나라도 있으면 매치. */
const LONE_SURROGATE = /[\uD800-\uDBFF](?![\uDC00-\uDFFF])|(?<![\uD800-\uDBFF])[\uDC00-\uDFFF]/;

// ---- 메모리 KV 하네스 (worker.test.ts 와 같은 방식, `list` 없음) --------------

interface Entry {
  value: string;
  expiresAt: number | null;
}

class FakeKV {
  readonly entries = new Map<string, Entry>();
  readonly counts = { get: 0, put: 0, delete: 0, list: 0 };
  private readonly clock: () => number;

  constructor(clock: () => number = () => Date.now()) {
    this.clock = clock;
  }

  async get(key: string): Promise<string | null> {
    this.counts.get += 1;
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

interface CallOptions {
  method?: string;
  body?: unknown;
  path?: string;
  headers?: Record<string, string>;
}

function call(env: Env, options: CallOptions = {}): Promise<Response> {
  const { method = "GET", body, path = "/", headers: extra } = options;
  const headers = new Headers();
  headers.set("authorization", `Bearer ${TOKEN}`);
  if (extra) {
    for (const [key, value] of Object.entries(extra)) headers.set(key, value);
  }
  let payload: string | undefined;
  if (body !== undefined) {
    payload = JSON.stringify(body);
    headers.set("content-type", "application/json");
  }
  const request = new Request(`${BASE}${path}`, { method, headers, body: payload });
  return worker.fetch(request, env);
}

async function postResult(env: Env, body: Record<string, unknown>): Promise<void> {
  const response = await call(env, { method: "POST", path: "/result", body });
  assert.equal(response.status, 201, `POST /result 실패: ${await response.clone().text()}`);
}

async function bodyBytes(response: Response): Promise<{ bytes: number; text: string }> {
  const buffer = await response.arrayBuffer();
  return { bytes: buffer.byteLength, text: new TextDecoder().decode(buffer) };
}

/** 합성 PNG 바이트(고정 패턴 + PNG 매직) — 실제 이미지·비밀값이 아닌 테스트용 placeholder. */
function syntheticPngBytes(size: number): Buffer {
  const buffer = Buffer.alloc(size);
  for (let i = 0; i < size; i += 1) buffer[i] = (i * 31 + 17) % 256;
  buffer.set([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a], 0);
  return buffer;
}

// ---- 1. 순수 모듈: maxChars · compact 파싱 -----------------------------------

test("PR-T1 parseMaxChars — 기본 1000, 100~4000 클램프, 테스트용 100 허용", () => {
  assert.equal(DEFAULT_MAX_CHARS, 1000);
  assert.equal(MIN_MAX_CHARS, 100);
  assert.equal(MAX_MAX_CHARS, 4000);
  assert.equal(parseMaxChars(null), 1000);
  assert.equal(parseMaxChars(undefined), 1000);
  assert.equal(parseMaxChars(""), 1000);
  assert.equal(parseMaxChars("abc"), 1000);
  assert.equal(parseMaxChars("1.5"), 1000);
  assert.equal(parseMaxChars("100"), 100);
  assert.equal(parseMaxChars("800"), 800);
  assert.equal(parseMaxChars("1200"), 1200);
  assert.equal(2000 as number, parseMaxChars("2000"));
  assert.equal(parseMaxChars("50"), 100, "과소값은 최소 100으로 클램프");
  assert.equal(parseMaxChars("-5"), 100, "음수도 최소 100으로 클램프");
  assert.equal(parseMaxChars("4000"), 4000);
  assert.equal(parseMaxChars("999999"), 4000, "과대값은 최대 4000으로 클램프");
  assert.equal(parseMaxChars(" 200 "), 200, "앞뒤 공백 허용");
});

test("PR-T1 isCompactRequested — compact=1/true/값없음 만 켜짐, 0·없음은 꺼짐", () => {
  const flag = (query: string) => isCompactRequested(new URL(`${BASE}/status${query}`));
  assert.equal(flag(""), false);
  assert.equal(flag("?compact=0"), false);
  assert.equal(flag("?compact=false"), false);
  assert.equal(flag("?compact=1"), true);
  assert.equal(flag("?compact=true"), true);
  assert.equal(flag("?compact=YES"), true);
  assert.equal(flag("?compact=on"), true);
  assert.equal(flag("?compact"), true);
  assert.equal(flag("?compact=1&maxChars=100"), true);
});

// ---- 2. 순수 모듈: maxChars=100 UTF-8·코드포인트 안전 절단 -------------------

test("PR-T1 maxChars=100 — ASCII·한글·日本語·中文·emoji·혼합 모두 100 코드포인트에서 안전 절단", () => {
  const cases: Array<{ name: string; text: string }> = [
    { name: "ASCII", text: "A".repeat(500) },
    { name: "한글", text: "가".repeat(500) },
    { name: "日本語", text: "あ".repeat(500) },
    { name: "中文", text: "汉".repeat(500) },
    { name: "emoji", text: "😀".repeat(500) },
    { name: "혼합", text: "가A😀あ汉".repeat(200) },
  ];
  for (const { name, text } of cases) {
    const result = truncateCodePoints(text, 100);
    assert.equal(Array.from(result.text).length, 100, `${name}: 100 코드포인트`);
    assert.equal(result.truncated, true, `${name}: 잘림 표시`);
    assert.equal(result.totalChars, Array.from(text).length, `${name}: 전체 코드포인트 수`);
    assert.equal(LONE_SURROGATE.test(result.text), false, `${name}: 고아 서로게이트 0`);
    assert.doesNotThrow(() => encodeURIComponent(result.text), `${name}: UTF-8 인코딩 가능`);
    assert.equal(
      Buffer.from(new TextEncoder().encode(result.text)).toString("utf8"),
      result.text,
      `${name}: UTF-8 라운드트립`,
    );
  }
  // 절단 길이 이하면 그대로
  const short = truncateCodePoints("짧은 글😀", 100);
  assert.equal(short.text, "짧은 글😀");
  assert.equal(short.truncated, false);
  assert.equal(short.totalChars, 5);
});

test("PR-T1 maxChars=100 — emoji 서로게이트 페어 경계에서 절대 반으로 자르지 않는다", () => {
  const emoji = "😀".repeat(101);
  const cut = truncateCodePoints(emoji, 100);
  assert.equal(Array.from(cut.text).length, 100);
  assert.equal(cut.text.length, 200, "서로게이트 페어 100개 = UTF-16 200 단위");
  assert.equal(cut.truncated, true);
  assert.equal(LONE_SURROGATE.test(cut.text), false);

  // 앞에 ASCII 1자 + emoji 99개 = 코드포인트 100개 (UTF-16 199단위) — 경계 정확히 끝
  const mixed = `a${"😀".repeat(100)}`;
  const cutMixed = truncateCodePoints(mixed, 100);
  assert.equal(Array.from(cutMixed.text).length, 100);
  assert.equal(cutMixed.text.codePointAt(cutMixed.text.length - 2), 0x1f600);
  assert.equal(LONE_SURROGATE.test(cutMixed.text), false);

  // 이미 깨진 입력(고아 상위 서로게이트)은 U+FFFD 로 치환 — 깨진 UTF-8 을 만들지 않는다
  const broken = truncateCodePoints(`abc\uD83Ddef`, 100);
  assert.equal(LONE_SURROGATE.test(broken.text), false);
  assert.ok(broken.text.includes("\uFFFD"));
});

test("PR-T1 maxChars=100 — 빈 문자열·경계·0·null 안전 처리", () => {
  const empty = truncateCodePoints("", 100);
  assert.deepEqual(empty, { text: "", truncated: false, totalChars: 0 });

  const exact = truncateCodePoints("가".repeat(100), 100);
  assert.equal(exact.text, "가".repeat(100));
  assert.equal(exact.truncated, false, "정확히 100 코드포인트면 안 자름");

  const over = truncateCodePoints("가".repeat(101), 100);
  assert.equal(over.text, "가".repeat(100));
  assert.equal(over.truncated, true);

  const zero = truncateCodePoints("abc", 0);
  assert.deepEqual(zero, { text: "", truncated: true, totalChars: 3 });

  // data 가 null 인 결과 — 구조 보존(null), 빈 스니펫, 잘림 없음
  const result: RelayResult = { id: "null1", cmd: "state", ok: true, data: null, error: null, at: 1 };
  const compact = compactResult(result, 100);
  assert.equal(compact.data, null);
  assert.equal(compact.textSnippet, "");
  assert.equal(compact.truncated, false);

  // null / undefined maxChars 는 기본값으로
  assert.equal(parseMaxChars(null), DEFAULT_MAX_CHARS);
  assert.equal(parseMaxChars(undefined), DEFAULT_MAX_CHARS);
});

// ---- 3. 순수 모듈: synthetic secret masking ---------------------------------

test("PR-T1 secret masking — API key·Bearer·Cookie·Authorization·Worker secret·PAT 등 synthetic placeholder 를 *** 로", () => {
  const samples: Array<{ label: string; input: string; secrets: string[] }> = [
    {
      label: "API key (OpenAI 스타일)",
      input: "api_key=sk-test-PLACEHOLDER1234567890ABCDEF",
      secrets: ["sk-test-PLACEHOLDER1234567890ABCDEF"],
    },
    {
      label: "API key (Google 스타일)",
      input: "key: AIzaSyPLACEHOLDER0123456789abcdefghijk",
      secrets: ["AIzaSyPLACEHOLDER0123456789abcdefghijk"],
    },
    {
      label: "Bearer token",
      input: "Authorization: Bearer placeholder-token-1234567890",
      secrets: ["placeholder-token-1234567890"],
    },
    {
      label: "Authorization Basic",
      input: "Authorization: Basic dXNlcjpwYXNzd29yZA==",
      secrets: ["dXNlcjpwYXNzd29yZA=="],
    },
    {
      label: "Cookie",
      input: "Cookie: session=placeholder-session-1234; sid=placeholder-sid-5678",
      secrets: ["placeholder-session-1234", "placeholder-sid-5678"],
    },
    {
      label: "Set-Cookie",
      input: "Set-Cookie: sid=placeholder-sid-9999; HttpOnly",
      secrets: ["placeholder-sid-9999"],
    },
    {
      label: "Worker secret (RELAY_TOKEN)",
      input: "RELAY_TOKEN=worker-secret-placeholder-1234",
      secrets: ["worker-secret-placeholder-1234"],
    },
    {
      label: "Worker secret (WORKER_SECRET)",
      input: "WORKER_SECRET: worker-secret-placeholder-5678",
      secrets: ["worker-secret-placeholder-5678"],
    },
    {
      label: "GitHub PAT (ghp_)",
      input: "token ghp_PLACEHOLDER0123456789abcdefghijABCD",
      secrets: ["ghp_PLACEHOLDER0123456789abcdefghijABCD"],
    },
    {
      label: "GitHub PAT (github_pat_)",
      input: "github_pat_PLACEHOLDER_0123456789abcdefghij",
      secrets: ["github_pat_PLACEHOLDER_0123456789abcdefghij"],
    },
    {
      label: "JWT",
      input: "eyJhbGciOiJub25lIn0.eyJzdWIiOiJwbGFjZWhvbGRlciJ9.placeholder_signature_1234",
      secrets: ["eyJhbGciOiJub25lIn0", "placeholder_signature_1234"],
    },
    {
      label: "URL query token",
      input: "https://example.invalid/page?token=placeholder-query-1234&x=1",
      secrets: ["placeholder-query-1234"],
    },
    {
      label: "JSON password",
      input: '{"password": "placeholder-password-1234"}',
      secrets: ["placeholder-password-1234"],
    },
    {
      label: "Slack token",
      input: "xoxb-placeholder-1234567890",
      secrets: ["xoxb-placeholder-1234567890"],
    },
  ];
  for (const { label, input, secrets } of samples) {
    const masked = maskSecrets(input);
    assert.ok(masked.includes("***"), `${label}: *** 포함`);
    for (const secret of secrets) {
      assert.equal(masked.includes(secret), false, `${label}: 비밀값 잔존 (${secret})`);
    }
  }
  // 일반 문장은 건드리지 않는다
  assert.equal(maskSecrets("Bearer of good news"), "Bearer of good news");
  assert.equal(maskSecrets("basic understanding"), "basic understanding");
  assert.equal(maskSecrets("안녕하세요. 평범한 로그입니다."), "안녕하세요. 평범한 로그입니다.");
});

test("PR-T1 secret masking — compactResult 가 data·error·snippet·객체 필드의 비밀값을 가린다", () => {
  const result: RelayResult = {
    id: "secret1",
    cmd: "state",
    ok: false,
    data: {
      url: "https://example.invalid/callback?token=placeholder-query-9999",
      api_key: "plain-api-key-placeholder",
      headers: "Authorization: Bearer placeholder-bearer-9999\nCookie: sid=placeholder-cookie-9999",
      note: "RELAY_TOKEN=placeholder-worker-secret-9999",
      safe: "그대로 남는 값",
    },
    error: "ghp_PLACEHOLDER_SECRET_0123456789 failed",
    at: 1_700_000_000_000,
  };
  const compact = compactResult(result, 1000);
  const serialized = JSON.stringify(compact);
  for (const secret of [
    "placeholder-query-9999",
    "plain-api-key-placeholder",
    "placeholder-bearer-9999",
    "placeholder-cookie-9999",
    "placeholder-worker-secret-9999",
    "ghp_PLACEHOLDER_SECRET_0123456789",
  ]) {
    assert.equal(serialized.includes(secret), false, `비밀값 노출: ${secret}`);
  }
  assert.ok(serialized.includes("***"));
  assert.equal((compact.data as Record<string, unknown>).safe, "그대로 남는 값");
  assert.equal((compact.data as Record<string, unknown>).api_key, "***");
  assert.ok(compact.textSnippet.includes("***") || compact.textSnippet.length > 0);
});

// ---- 4. 순수 모듈: base64·HTML·canonicalJson·ETag 헬퍼 -----------------------

test("PR-T1 base64DecodedBytes·looksLikeBase64Image·htmlToText", () => {
  const raw = syntheticPngBytes(1200);
  const b64 = raw.toString("base64");
  assert.equal(base64DecodedBytes(b64), 1200);
  assert.equal(base64DecodedBytes(`data:image/png;base64,${b64}`), 1200);
  assert.equal(base64DecodedBytes(""), 0);
  assert.equal(base64DecodedBytes("QUJD"), 3);

  assert.equal(looksLikeBase64Image(b64), true);
  assert.equal(looksLikeBase64Image(`data:image/jpeg;base64,AAAA`), true);
  assert.equal(looksLikeBase64Image("short"), false);
  assert.equal(looksLikeBase64Image(syntheticPngBytes(300).toString("base64")), true);
  assert.equal(looksLikeBase64Image("A".repeat(300)), false, "0x00 반복으로 디코드되는 'AAAA…' 는 텍스트 — 스크린샷 오탐 금지");
  assert.equal(looksLikeBase64Image("A".repeat(300) + " with space"), false);

  const html = "<html><head><title>제목</title><style>.a{}</style></head><body><script>alert(1)</script><h1>본문</h1></body></html>";
  const text = htmlToText(html);
  assert.ok(text.includes("제목"));
  assert.ok(text.includes("본문"));
  assert.equal(text.includes("<"), false);
  assert.equal(text.includes("alert"), false);
});

test("PR-T1 canonicalJson — 키 순서 무관 결정적, 최상위 제외 키만 빼고 정렬", () => {
  assert.equal(canonicalJson({ b: 1, a: 2 }), canonicalJson({ a: 2, b: 1 }));
  assert.equal(canonicalJson({ b: 1, a: 2 }), '{"a":2,"b":1}');
  assert.equal(canonicalJson({ a: 1, skip: 2 }, new Set(["skip"])), '{"a":1}');
  assert.equal(
    canonicalJson({ a: { y: 1, x: 2 }, skip: 3 }, new Set(["skip"])),
    '{"a":{"x":2,"y":1}}',
    "제외 키는 최상위에서만 적용",
  );
  assert.equal(canonicalJson([{ b: 1, a: 2 }]), '[{"a":2,"b":1}]');
  assert.equal(canonicalJson(undefined as unknown), "null");
});

test("PR-T1 contentEtag — /status 는 time·ageMs·kvEstimate 를 빼고 같은 내용이면 같은 해시", async () => {
  const base: RelayStatusResponse = {
    ok: true,
    service: "kkabi-remote-web-relay",
    time: 1,
    volatile: true,
    observationSource: "isolate_memory",
    observationNote: "note",
    observed: true,
    alive: true,
    health: "ONLINE",
    lastPollAt: 1000,
    lastCommandAt: null,
    lastCommandFinishedAt: null,
    lastErrorAt: null,
    mode: "idle",
    queueLen: 0,
    process: "RUNNING",
    poll: "IDLE",
    webview: "READY",
    screen: "VISIBLE",
    ageMs: 10,
    kvEstimate: { get: 1, put: 0, delete: 0, list: 0, since: 1 },
  };
  const first = await contentEtag("status", base);
  const second = await contentEtag("status", {
    ...base,
    time: 9_999,
    ageMs: 8_888,
    kvEstimate: { get: 99, put: 7, delete: 3, list: 0, since: 12345 },
  });
  assert.equal(first.hash, second.hash, "비결정적 필드가 달라도 같은 해시");
  assert.match(first.hash, /^[0-9a-f]{64}$/);
  assert.equal(first.etag, `"sha256:${first.hash}"`);
  assert.equal(first.etag, formatEtag(first.hash));

  const pollMoved = await contentEtag("status", { ...base, lastPollAt: 5000, ageMs: 4000 });
  assert.equal(pollMoved.hash, first.hash, "lastPollAt·ageMs 는 기기 폴링마다 바뀌므로 해시에서 제외");

  const changed = await contentEtag("status", { ...base, queueLen: 1 });
  assert.notEqual(changed.hash, first.hash, "내용이 바뀌면 다른 해시");

  const healthChanged = await contentEtag("status", { ...base, health: "OFFLINE", alive: false });
  assert.notEqual(healthChanged.hash, first.hash, "health 변화는 해시에 반영");

  // result 해시는 저장된 결과 그대로(키 정렬)
  const resultA: RelayResult = { id: "r1", cmd: "state", ok: true, data: { b: 1, a: 2 }, error: null, at: 5 };
  const resultB: RelayResult = { at: 5, error: null, data: { a: 2, b: 1 }, ok: true, cmd: "state", id: "r1" };
  const etagA = await contentEtag("result", resultA);
  const etagB = await contentEtag("result", resultB);
  assert.equal(etagA.hash, etagB.hash);
  assert.equal(etagA.hash, await sha256Hex(canonicalJson(resultA)));
});

test("PR-T1 If-None-Match·sinceHash 파싱 — 정확 일치·약한 ETag·목록·*·접두사 허용, 잘못된 값 무시", async () => {
  const hash = await sha256Hex("x");
  const etag = formatEtag(hash);
  assert.equal(matchesIfNoneMatch(null, etag, hash), false);
  assert.equal(matchesIfNoneMatch("", etag, hash), false);
  assert.equal(matchesIfNoneMatch(etag, etag, hash), true);
  assert.equal(matchesIfNoneMatch(`W/${etag}`, etag, hash), true);
  assert.equal(matchesIfNoneMatch(hash, etag, hash), true, "따옴표 없는 hex 도 허용");
  assert.equal(matchesIfNoneMatch(`"other", ${etag}`, etag, hash), true, "쉼표 목록");
  assert.equal(matchesIfNoneMatch("*", etag, hash), true);
  assert.equal(matchesIfNoneMatch('"sha256:deadbeef"', etag, hash), false);
  assert.equal(matchesIfNoneMatch('W/"sha256:deadbeef"', etag, hash), false);

  assert.equal(parseSinceHash(null), null);
  assert.equal(parseSinceHash("not-a-hash"), null);
  assert.equal(parseSinceHash("deadbeef"), null, "64자리 hex 가 아니면 무시");
  assert.equal(parseSinceHash(hash), hash);
  assert.equal(parseSinceHash(`"${hash}"`), hash);
  assert.equal(parseSinceHash(`sha256:${hash.toUpperCase()}`), hash, "접두사·대문자 허용");
  assert.equal(parseSinceHash(etag), hash);
});

test("PR-T1 resultContainsEval — eval 명령·batch eval 스텝 결과는 캐싱·304 제외 대상", () => {
  const base = { id: "e1", ok: true, error: null, at: 1 };
  assert.equal(resultContainsEval({ ...base, cmd: "eval", data: "1+1" } as RelayResult), true);
  assert.equal(resultContainsEval({ ...base, cmd: "state", data: { url: "https://a" } } as RelayResult), false);
  assert.equal(
    resultContainsEval({
      ...base,
      cmd: "batch",
      data: [
        { index: 0, type: "state", ok: true, durationMs: 5, value: {}, error: null },
        { index: 1, type: "eval", ok: true, durationMs: 5, value: "ok", error: null },
      ],
    } as RelayResult),
    true,
    "batch 안에 eval 스텝이 있으면 제외",
  );
  assert.equal(
    resultContainsEval({
      ...base,
      cmd: "batch",
      data: [{ index: 0, type: "state", ok: true, durationMs: 5, value: {}, error: null }],
    } as RelayResult),
    false,
  );
  assert.equal(resultContainsEval({ ...base, cmd: null, data: null } as RelayResult), false);
});

// ---- 5. HTTP: 기본 호출 100% 하위 호환 --------------------------------------

test("PR-T1 하위 호환 — 파라미터 없는 /status·/result/:id 는 기존 응답 그대로(ETag·compact 필드 없음)", async () => {
  const { env } = makeEnv();
  await postResult(env, {
    id: "compat1",
    cmd: "state",
    ok: true,
    data: { url: "https://example.invalid" },
    error: null,
    issuedAt: 100,
  });

  const statusRes = await call(env, { path: "/status" });
  assert.equal(statusRes.status, 200);
  assert.equal(statusRes.headers.get("etag"), null, "기본 /status 응답에는 ETag 를 붙이지 않는다");
  const status = (await statusRes.json()) as Record<string, unknown>;
  assert.deepEqual(
    Object.keys(status).sort(),
    [
      "ageMs",
      "alive",
      "health",
      "kvEstimate",
      "lastCommandAt",
      "lastCommandFinishedAt",
      "lastErrorAt",
      "lastPollAt",
      "mode",
      "observationNote",
      "observationSource",
      "observed",
      "ok",
      "poll",
      "process",
      "queueLen",
      "screen",
      "service",
      "time",
      "volatile",
      "webview",
    ].sort(),
    "기존 /status 필드 그대로",
  );
  assert.equal("textSnippet" in status, false);
  assert.equal("omittedFields" in status, false);
  assert.equal(typeof status.observationNote, "string");
  assert.equal(typeof status.time, "number");

  const resultRes = await call(env, { path: "/result/compat1" });
  assert.equal(resultRes.status, 200);
  assert.equal(resultRes.headers.get("etag"), null, "기본 /result/:id 응답에는 ETag 를 붙이지 않는다");
  assert.ok(resultRes.headers.get("x-result-source"));
  const result = (await resultRes.json()) as Record<string, unknown>;
  assert.deepEqual(Object.keys(result).sort(), ["at", "cmd", "data", "error", "id", "issuedAt", "ok"].sort());
  assert.deepEqual(result.data, { url: "https://example.invalid" });

  // 404·/health 도 그대로
  const notFound = await call(env, { path: "/result/missing1" });
  assert.equal(notFound.status, 404);
  assert.equal(notFound.headers.get("etag"), null);
  assert.equal(notFound.headers.get("retry-after"), "1");
  const missing = (await notFound.json()) as Record<string, unknown>;
  assert.equal(missing.error, "not_found");
  assert.equal("textSnippet" in missing, false);

  const health = await call(env, { path: "/health" });
  assert.equal(health.status, 200);
  assert.equal(health.headers.get("etag"), null);
  const healthBody = (await health.json()) as Record<string, unknown>;
  assert.deepEqual(Object.keys(healthBody).sort(), ["backend", "backendReason", "ok", "service", "time"]);
});

test("PR-T1 하위 호환 — maxChars 만 있고 compact=1 이 없으면 기존 응답 그대로", async () => {
  const { env } = makeEnv();
  await postResult(env, { id: "compat2", cmd: "state", ok: true, data: "가".repeat(500), error: null });
  const response = await call(env, { path: "/result/compat2?maxChars=100" });
  assert.equal(response.status, 200);
  assert.equal(response.headers.get("etag"), null);
  const body = (await response.json()) as Record<string, unknown>;
  assert.equal(body.data, "가".repeat(500), "maxChars 단독으로는 절단하지 않는다");
  assert.equal("textSnippet" in body, false);
});

// ---- 6. HTTP: compact=1 (status·result) + Before/After 바이트 측정 -----------

test("PR-T1 /status?compact=1 — 안내문·추정치 생략, Before/After 바이트 실측 절감", async () => {
  const { env } = makeEnv();
  await call(env, { path: "/next" });

  const full = await call(env, { path: "/status" });
  const fullText = await full.text();
  const compactRes = await call(env, { path: "/status?compact=1" });
  assert.equal(compactRes.status, 200);
  assert.ok(compactRes.headers.get("etag")?.startsWith('"sha256:'));
  const compactText = await compactRes.text();
  const compact = JSON.parse(compactText) as CompactStatusResponse & Record<string, unknown>;

  assert.equal(compact.ok, true);
  assert.equal(typeof compact.textSnippet, "string");
  assert.ok(compact.textSnippet.includes("health="));
  assert.equal(compact.truncated, true, "안내문 등을 생략했으므로 축소 표시");
  // full 과 compact 를 따로 호출하면 그 사이 ageMs 자릿수(한 자리→두 자리) 등으로 몇 바이트 달라질 수 있다
  assert.ok(
    Math.abs(compact.fullBytes - utf8ByteLength(fullText)) <= 16,
    `fullBytes(${compact.fullBytes}) 는 원본 응답 UTF-8 바이트(${utf8ByteLength(fullText)})와 비슷해야 한다`,
  );
  assert.deepEqual([...compact.omittedFields].sort(), ["kvEstimate", "observationNote", "service", "time"]);
  assert.equal("observationNote" in compact, false);
  assert.equal("kvEstimate" in compact, false);
  assert.equal("time" in compact, false);
  assert.equal("service" in compact, false);
  assert.equal(compact.health, "ONLINE");
  assert.equal(compact.alive, true);
  assert.equal(compact.lastPollAt !== null, true);

  const fullBytes = utf8ByteLength(fullText);
  const compactBytes = utf8ByteLength(compactText);
  assert.ok(compactBytes < fullBytes, "compact 가 더 작아야 한다");
  assert.ok(
    compactBytes * 3 <= fullBytes * 2,
    `1/3 이상 줄어야 한다 (full=${fullBytes}, compact=${compactBytes})`,
  );
  console.log(`[PR-T1] GET /status  full=${fullBytes}B → compact=${compactBytes}B (${((compactBytes / fullBytes) * 100).toFixed(1)}%)`);
});

test("PR-T1 /result/:id?compact=1 — 스크린샷 base64 제거로 1/10 이상 절감(실측)", async () => {
  const { env } = makeEnv();
  const rawBytes = 120_000;
  const base64 = syntheticPngBytes(rawBytes).toString("base64");
  await postResult(env, {
    id: "shot1",
    cmd: "screenshot",
    ok: true,
    data: { screenshot: base64, width: 1080, height: 2400, format: "jpeg" },
    error: null,
  });

  const fullRes = await call(env, { path: "/result/shot1" });
  const fullText = await fullRes.text();
  const compactRes = await call(env, { path: "/result/shot1?compact=1" });
  assert.equal(compactRes.status, 200);
  assert.ok(compactRes.headers.get("etag")?.startsWith('"sha256:'));
  const compactText = await compactRes.text();
  const compact = JSON.parse(compactText) as CompactResultResponse;
  const compactData = compact.data as Record<string, unknown>;

  const fullBytes = utf8ByteLength(fullText);
  const compactBytes = utf8ByteLength(compactText);
  assert.ok(fullBytes >= base64.length, "원본은 base64 전체 포함");
  assert.ok(compactBytes * 10 <= fullBytes, `1/10 이상 절감이어야 한다 (full=${fullBytes}, compact=${compactBytes})`);
  assert.equal(compact.screenshotBytes, rawBytes, "디코드 원본 바이트 수");
  assert.equal(compact.base64Chars, base64.length, "생략한 base64 문자 수");
  assert.deepEqual(compact.omittedFields, ["data.screenshot"]);
  assert.equal(compactData.screenshot, "[omitted]", "키 구조 유지 + 짧은 placeholder");
  assert.equal(compactData.width, 1080);
  assert.equal(compactData.height, 2400);
  assert.equal(compactData.format, "jpeg");
  assert.equal(compact.truncated, true);
  assert.equal(compact.fullBytes, fullBytes);
  assert.ok(compact.textSnippet.length > 0 && compact.textSnippet.length <= DEFAULT_MAX_CHARS);
  assert.equal(compactText.includes("QUFB"), false, "base64 조각도 응답에 남지 않는다");
  console.log(
    `[PR-T1] GET /result/:id (screenshot ${rawBytes}B raw / ${base64.length}B base64)  full=${fullBytes}B → compact=${compactBytes}B (${(compactBytes / fullBytes).toFixed(4)}x)`,
  );
});

test("PR-T1 /result/:id?compact=1 — HTML/DOM·stack 제거 + 텍스트 단서, 필드 단위 절단 구조 보존", async () => {
  const { env } = makeEnv();
  const html = `<html><head><title>상품 페이지</title><style>body{color:red}</style></head><body><script>window.secret()</script><div><h1>가격표</h1><p>${"항목 ".repeat(600)}</p></div></body></html>`;
  const stack = `Error: boom\n    at step1 (app.js:1:1)\n${"    at frame (app.js:2:2)\n".repeat(400)}`;
  await postResult(env, {
    id: "html1",
    cmd: "state",
    ok: false,
    data: {
      html,
      stack,
      message: "페이지 오류",
      nested: { list: [1, 2, 3], label: "보존" },
      longText: "가".repeat(5000),
    },
    error: "boom",
  });

  const fullText = await (await call(env, { path: "/result/html1" })).text();
  const compactRes = await call(env, { path: "/result/html1?compact=1" });
  const compactText = await compactRes.text();
  const compact = JSON.parse(compactText) as CompactResultResponse;
  const data = compact.data as Record<string, unknown>;

  assert.equal(compact.ok, false);
  assert.equal(compact.error, "boom");
  assert.deepEqual([...(compact.omittedFields ?? [])].sort(), ["data.html", "data.stack"].sort());
  assert.equal(data.html, "[omitted]", "HTML/DOM 키 구조 유지 + placeholder");
  assert.equal(data.stack, "[omitted]", "stack 키 구조 유지 + placeholder");
  assert.equal(data.message, "페이지 오류");
  assert.deepEqual(data.nested, { list: [1, 2, 3], label: "보존" }, "JSON 구조 보존");
  assert.equal(Array.from(data.longText as string).length, DEFAULT_MAX_CHARS, "긴 문자열 필드는 기본 1000 에서 절단");
  assert.equal(compact.truncated, true);
  assert.ok(compact.textSnippet.includes("상품 페이지"), "HTML 텍스트 단서가 스니펫에 반영");
  assert.ok(compact.textSnippet.includes("가격표"));
  assert.equal(compactText.includes("<h1>"), false, "HTML 태그 제거");
  assert.equal(compactText.includes("window.secret"), false, "script 내용 제거");
  assert.equal(compactText.includes("at step1"), false, "stack 제거");  assert.ok(utf8ByteLength(compactText) * 5 <= utf8ByteLength(fullText), "HTML·stack·긴 문자열 절감");
  console.log(
    `[PR-T1] GET /result/:id (HTML ${utf8ByteLength(html)}B + stack ${utf8ByteLength(stack)}B + longText 5000자)  full=${utf8ByteLength(fullText)}B → compact=${utf8ByteLength(compactText)}B`,
  );
});

test("PR-T1 /result/:id?compact=1 — eval 결과의 긴 HTML(data.result 등 임의 키·문자열 data)도 placeholder + 텍스트 단서로 축약", async () => {
  const { env } = makeEnv();
  const html = `<div>${'<p class="row">안경렌즈 견적 결과</p>'.repeat(400)}</div>`;
  await postResult(env, { id: "evalhtml", cmd: "eval", ok: true, data: { result: html, count: 400 }, error: null });
  const fullText = await (await call(env, { path: "/result/evalhtml" })).text();
  const compactText = await (await call(env, { path: "/result/evalhtml?compact=1" })).text();
  const compact = JSON.parse(compactText) as CompactResultResponse;
  const data = compact.data as Record<string, unknown>;
  assert.equal(data.result, "[omitted]");
  assert.equal(data.count, 400);
  assert.deepEqual(compact.omittedFields, ["data.result"]);
  assert.ok(compact.textSnippet.includes("안경렌즈 견적 결과"), "HTML 텍스트 단서");
  assert.equal(compactText.includes("<p class="), false);
  assert.ok(utf8ByteLength(compactText) * 5 <= utf8ByteLength(fullText), "HTML 축약");

  // data 자체가 HTML 문자열인 경우
  await postResult(env, { id: "evalhtml2", cmd: "eval", ok: true, data: `<!doctype html><html><body>${html}</body></html>`, error: null });
  const htmlString = (await (await call(env, { path: "/result/evalhtml2?compact=1" })).json()) as CompactResultResponse;
  assert.equal(htmlString.data, "[omitted]");
  assert.deepEqual(htmlString.omittedFields, ["data"]);
  assert.ok(htmlString.textSnippet.includes("안경렌즈 견적 결과"));
  assert.equal(JSON.stringify(htmlString).includes("<div>"), false);
});

test("PR-T1 /result/:id?compact=1 — base64 문자열 data·data URL·batch 스텝 스크린샷도 생략한다", async () => {
  const { env } = makeEnv();
  const b64 = syntheticPngBytes(3000).toString("base64");
  await postResult(env, { id: "b64data", cmd: "screenshot", ok: true, data: b64, error: null });
  const direct = (await (await call(env, { path: "/result/b64data?compact=1" })).json()) as CompactResultResponse;
  assert.equal(direct.screenshotBytes, 3000);
  assert.equal(direct.base64Chars, b64.length);
  assert.deepEqual(direct.omittedFields, ["data"]);
  assert.equal(direct.data, "[omitted]");
  assert.equal(JSON.stringify(direct).includes(b64.slice(0, 64)), false);

  await postResult(env, {
    id: "batchshot",
    cmd: "batch",
    ok: true,
    data: [
      { index: 0, type: "state", ok: true, durationMs: 3, value: { url: "https://example.invalid" }, error: null },
      { index: 1, type: "screenshot", ok: true, durationMs: 9, value: { screenshot: `data:image/png;base64,${b64}` }, error: null },
    ],
    error: null,
    batch: {
      batchId: "b1",
      status: "COMPLETED",
      expectedCount: 2,
      completedCount: 2,
      failedCount: 0,
      skippedCount: 0,
      startedAt: 1,
      completedAt: 2,
      oledRequested: false,
    },
  });
  const batch = (await (await call(env, { path: "/result/batchshot?compact=1" })).json()) as CompactResultResponse;
  const steps = batch.data as Array<{ ok: boolean; value: Record<string, unknown> }>;
  assert.equal(batch.screenshotBytes, 3000);
  assert.equal(batch.base64Chars, 22 + b64.length, "data URL 접두사 포함 base64 문자 수");
  assert.deepEqual(batch.omittedFields, ["data[1].value.screenshot"]);
  assert.equal(steps[1].value.screenshot, "[omitted]");
  assert.equal(steps[0].ok, true);
  assert.equal(batch.batch?.status, "COMPLETED");
});

test("PR-T1 /result/:id?compact=1 — state 의 ringLog 제외 + ringLogCount(실측 90.1% 병목), batch 스텝 안의 ringLog/base64 도 축약", async () => {
  const { env } = makeEnv();
  const ringLog = Array.from({ length: 200 }, (_, i) => ({
    at: 1_700_000_000_000 + i * 1000,
    kind: i % 2 === 0 ? "POLL" : "RESULT_SUCCESS",
    detail: `명령 결과 처리 상세 로그 ${i} — ${"가".repeat(40)}`,
  }));
  const stateData = {
    url: "https://shop.example/item/1",
    title: "상품 상세",
    readyState: "complete",
    viewport: { w: 1080, h: 2400 },
    device: { battery: 88, mode: "idle" },
    ringLog,
  };
  await postResult(env, { id: "ring1", cmd: "state", ok: true, data: stateData, error: null });

  const fullText = await (await call(env, { path: "/result/ring1" })).text();
  const compactRes = await call(env, { path: "/result/ring1?compact=1" });
  assert.equal(compactRes.status, 200);
  const compactText = await compactRes.text();
  const compact = JSON.parse(compactText) as CompactResultResponse;
  const data = compact.data as Record<string, unknown>;

  assert.equal("ringLog" in data, false, "compact 에서 ringLog 통째로 제외");
  assert.equal(compact.ringLogCount, 200, "건수 메타만 남김");
  assert.deepEqual(compact.omittedFields, ["data.ringLog"]);
  assert.equal(data.url, "https://shop.example/item/1");
  assert.equal(data.title, "상품 상세");
  assert.deepEqual(data.viewport, { w: 1080, h: 2400 });
  assert.deepEqual(data.device, { battery: 88, mode: "idle" });
  assert.equal(compactText.includes("명령 결과 처리 상세 로그"), false, "로그 내용 미포함");
  assert.equal(compactText.includes("POLL"), false);
  assert.equal(compact.truncated, true);
  assert.equal(compact.fullBytes, utf8ByteLength(fullText));
  const fullBytes = utf8ByteLength(fullText);
  const compactBytes = utf8ByteLength(compactText);
  assert.ok(fullBytes >= 10_000, "원본은 ringLog 200건 포함");
  assert.ok(compactBytes * 5 <= fullBytes, `ringLog 200건 제외로 1/5 이하 (full=${fullBytes}, compact=${compactBytes})`);
  console.log(`[PR-T1] GET /result/:id (state + ringLog 200건)  full=${fullBytes}B → compact=${compactBytes}B (${((compactBytes / fullBytes) * 100).toFixed(1)}%)`);

  // 빈 ringLog 는 그대로 둔다(생략 문구·건수 메타 없음)
  await postResult(env, { id: "ring0", cmd: "state", ok: true, data: { url: "https://a.example", ringLog: [] }, error: null });
  const ring0 = (await (await call(env, { path: "/result/ring0?compact=1" })).json()) as CompactResultResponse;
  assert.deepEqual((ring0.data as Record<string, unknown>).ringLog, []);
  assert.equal(ring0.ringLogCount, undefined);

  // batch 스텝 value 안의 ringLog·base64 도 축약된다
  const b64 = syntheticPngBytes(3000).toString("base64");
  await postResult(env, {
    id: "batch-ring",
    cmd: "batch",
    ok: true,
    data: [
      { index: 0, type: "state", ok: true, durationMs: 4, value: stateData, error: null },
      { index: 1, type: "screenshot", ok: true, durationMs: 8, value: { format: "jpeg", width: 1080, height: 2400, quality: 60, base64: b64 }, error: null },
    ],
    error: null,
  });
  const batchText = await (await call(env, { path: "/result/batch-ring?compact=1" })).text();
  const batch = JSON.parse(batchText) as CompactResultResponse;
  const steps = batch.data as Array<{ value: Record<string, unknown> }>;
  assert.equal(batch.ringLogCount, 200);
  assert.equal(batch.screenshotBytes, 3000);
  assert.equal(batch.base64Chars, b64.length);
  assert.deepEqual([...(batch.omittedFields ?? [])].sort(), ["data[0].value.ringLog", "data[1].value.base64"].sort());
  assert.equal("ringLog" in steps[0].value, false);
  assert.equal(steps[1].value.base64, "[omitted]");
  assert.equal(batchText.includes("명령 결과 처리 상세 로그"), false);
  assert.equal(batchText.includes(b64.slice(0, 64)), false);
});

// ---- 7. HTTP: maxChars=100 전 문자권 ----------------------------------------

test("PR-T1 maxChars=100 HTTP — ASCII·한글·日本語·中文·emoji·긴 문자열·빈 문자열·null", async () => {
  const { env } = makeEnv();
  const longCases: Array<{ id: string; name: string; text: string }> = [
    { id: "ma", name: "ASCII", text: "A".repeat(5000) },
    { id: "mh", name: "한글", text: "가".repeat(5000) },
    { id: "mj", name: "日本語", text: "あ".repeat(5000) },
    { id: "mc", name: "中文", text: "汉".repeat(5000) },
    { id: "me", name: "emoji", text: "😀".repeat(5000) },
    { id: "mm", name: "혼합 긴 문자열", text: "가A😀あ汉".repeat(1000) },
  ];
  for (const { id, name, text } of longCases) {
    await postResult(env, { id, cmd: "eval", ok: true, data: text, error: null });
    const response = await call(env, { path: `/result/${id}?compact=1&maxChars=100` });
    assert.equal(response.status, 200);
    const compact = (await response.json()) as CompactResultResponse;
    assert.equal(Array.from(compact.textSnippet).length, 100, `${name}: textSnippet 100 코드포인트`);
    assert.equal(Array.from(compact.data as string).length, 100, `${name}: data 필드 100 코드포인트`);
    assert.equal(compact.truncated, true, `${name}: truncated`);
    assert.equal(LONE_SURROGATE.test(compact.textSnippet), false, `${name}: 깨진 문자 0`);
    assert.equal(LONE_SURROGATE.test(compact.data as string), false, `${name}: 깨진 문자 0 (data)`);
    assert.doesNotThrow(() => encodeURIComponent(compact.textSnippet));
  }

  // 빈 문자열
  await postResult(env, { id: "mempty", cmd: "state", ok: true, data: "", error: null });
  const empty = (await (await call(env, { path: "/result/mempty?compact=1&maxChars=100" })).json()) as CompactResultResponse;
  assert.equal(empty.data, "");
  assert.equal(empty.textSnippet, "");
  assert.equal(empty.truncated, false);

  // null
  await postResult(env, { id: "mnull", cmd: "state", ok: true, data: null, error: null });
  const nullResult = (await (await call(env, { path: "/result/mnull?compact=1&maxChars=100" })).json()) as CompactResultResponse;
  assert.equal(nullResult.data, null);
  assert.equal(nullResult.textSnippet, "");
  assert.equal(nullResult.truncated, false);

  // 클램프 — maxChars=50 → 100, maxChars=999999 → 4000, maxChars=abc → 1000(기본)
  const clampLow = (await (await call(env, { path: "/result/ma?compact=1&maxChars=50" })).json()) as CompactResultResponse;
  assert.equal(Array.from(clampLow.textSnippet).length, 100, "50 → 최소 100 클램프");
  const clampHigh = (await (await call(env, { path: "/result/ma?compact=1&maxChars=999999" })).json()) as CompactResultResponse;
  assert.equal(Array.from(clampHigh.textSnippet).length, 4000, "999999 → 최대 4000 클램프");
  const invalid = (await (await call(env, { path: "/result/ma?compact=1&maxChars=abc" })).json()) as CompactResultResponse;
  assert.equal(Array.from(invalid.textSnippet).length, DEFAULT_MAX_CHARS, "잘못된 값 → 기본 1000");
});

// ---- 8. HTTP: secret masking ------------------------------------------------

test("PR-T1 HTTP compact 비밀값 비노출 — 기본 응답은 그대로(마스킹은 compact 응답에만)", async () => {
  const { env } = makeEnv();
  const secrets = {
    apiKey: "sk-test-PLACEHOLDER-0123456789ABCDEF",
    bearer: "placeholder-bearer-token-9876543210",
    cookie: "placeholder-cookie-abcdef123456",
    relayToken: "placeholder-relay-token-112233445566",
    pat: "ghp_PLACEHOLDER0123456789abcdefghijABCD",
  };
  await postResult(env, {
    id: "mask1",
    cmd: "state",
    ok: false,
    data: {
      error_log: `Authorization: Bearer ${secrets.bearer}\nCookie: sid=${secrets.cookie}`,
      api_key: secrets.apiKey,
      note: `RELAY_TOKEN=${secrets.relayToken} and ${secrets.pat}`,
    },
    error: `Cookie: sid=${secrets.cookie}`,
  });

  const fullText = await (await call(env, { path: "/result/mask1" })).text();
  assert.ok(fullText.includes(secrets.apiKey), "기본 응답(no compact)은 원본 그대로 — 하위 호환");

  const compactText = await (await call(env, { path: "/result/mask1?compact=1" })).text();
  assert.ok(compactText.includes("***"));
  for (const [label, secret] of Object.entries(secrets)) {
    assert.equal(compactText.includes(secret), false, `compact 응답에 비밀값 노출: ${label}`);
  }
  // compact 응답 헤더에도 비밀값 없음
  const compactRes = await call(env, { path: "/result/mask1?compact=1" });
  for (const [, value] of compactRes.headers) {
    for (const secret of Object.values(secrets)) assert.equal(value.includes(secret), false);
  }
});

// ---- 9. HTTP: ETag / 304 ----------------------------------------------------

test("PR-T1 ETag 결정론 — /status?compact=1 두 번 호출(시각·ageMs 변함)이 같은 ETag", async () => {
  const { env } = makeEnv();
  await call(env, { path: "/next" });

  const full1 = (await (await call(env, { path: "/status" })).json()) as RelayStatusResponse;
  const firstRes = await call(env, { path: "/status?compact=1" });
  const firstBody = (await firstRes.json()) as Record<string, unknown>;
  await new Promise((resolve) => setTimeout(resolve, 20));
  const full2 = (await (await call(env, { path: "/status" })).json()) as RelayStatusResponse;
  const secondRes = await call(env, { path: "/status?compact=1" });
  const secondBody = (await secondRes.json()) as Record<string, unknown>;

  const firstEtag = firstRes.headers.get("etag");
  const secondEtag = secondRes.headers.get("etag");
  assert.ok(firstEtag?.startsWith('"sha256:'));
  assert.match(firstEtag as string, /^"sha256:[0-9a-f]{64}"$/);
  assert.equal(firstEtag, secondEtag, "내용이 같으면 같은 ETag");
  assert.notEqual(full1.time, full2.time, "time 은 실제로 달라졌다");
  assert.notEqual(full1.ageMs, full2.ageMs, "ageMs 는 실제로 달라졌다");
  assert.notEqual(firstBody.ageMs, secondBody.ageMs, "compact 의 ageMs 도 실제로 달라졌다");
  assert.equal("time" in firstBody, false, "compact 에는 비결정적 time 이 없다");

  // 기기 폴링(lastPollAt)이 갱신돼도 내용이 같으면 ETag 유지
  await call(env, { path: "/next" });
  const afterPollRes = await call(env, { path: "/status?compact=1" });
  assert.equal(afterPollRes.headers.get("etag"), firstEtag, "lastPollAt 갱신만으로는 ETag 불변");
  await afterPollRes.arrayBuffer();

  // 의미 있는 내용 변화(대기 명령 추가 → queueLen) → ETag 변화
  await call(env, { method: "POST", path: "/cmd", body: { cmd: "state" } });
  const thirdRes = await call(env, { path: "/status?compact=1" });
  const thirdBody = (await thirdRes.json()) as Record<string, unknown>;
  const thirdEtag = thirdRes.headers.get("etag");
  assert.equal(thirdBody.queueLen, 1);
  assert.ok(thirdEtag?.startsWith('"sha256:'));
  assert.notEqual(thirdEtag, firstEtag, "내용 변화 → ETag 변화");
});

test("PR-T1 If-None-Match → 304 Not Modified(본문 0바이트) — /status·If-None-Match 변형 허용", async () => {
  const { env } = makeEnv();
  await call(env, { path: "/next" });

  const first = await call(env, { path: "/status?compact=1" });
  const etag = first.headers.get("etag") as string;
  await first.arrayBuffer();

  const notModified = await call(env, { path: "/status?compact=1", headers: { "if-none-match": etag } });
  assert.equal(notModified.status, 304);
  assert.equal(notModified.headers.get("etag"), etag);
  const body = await bodyBytes(notModified);
  assert.equal(body.bytes, 0, "304 본문은 0바이트");
  assert.equal(body.text, "");

  // 약한 ETag·쉼표 목록·bare hash·* 도 일치
  for (const header of [`W/${etag}`, `"sha256:0000000000000000000000000000000000000000000000000000000000000000", ${etag}`, etag.slice(1, -1), "*"]) {
    const res = await call(env, { path: "/status?compact=1", headers: { "if-none-match": header } });
    assert.equal(res.status, 304, `If-None-Match: ${header}`);
    assert.equal((await bodyBytes(res)).bytes, 0);
  }

  // 다른 ETag → 200 본문 정상
  const mismatch = await call(env, {
    path: "/status?compact=1",
    headers: { "if-none-match": '"sha256:0000000000000000000000000000000000000000000000000000000000000000"' },
  });
  assert.equal(mismatch.status, 200);
  assert.ok((await bodyBytes(mismatch)).bytes > 0);

  // 기본 응답(compact 없음)에도 If-None-Match 는 동작하고 304 는 0바이트
  const fullNotModified = await call(env, { path: "/status", headers: { "if-none-match": etag } });
  assert.equal(fullNotModified.status, 304);
  assert.equal((await bodyBytes(fullNotModified)).bytes, 0);
});

test("PR-T1 /result/:id ETag — compact·full 이 같은 해시, If-None-Match → 304(0바이트), 다른 내용은 200", async () => {
  const { env } = makeEnv();
  await postResult(env, { id: "res1", cmd: "state", ok: true, data: { url: "https://a.example", n: 1 }, error: null });
  await postResult(env, { id: "res2", cmd: "state", ok: true, data: { url: "https://b.example", n: 2 }, error: null });

  const compactRes = await call(env, { path: "/result/res1?compact=1" });
  const compactEtag = compactRes.headers.get("etag");
  assert.ok(compactEtag?.startsWith('"sha256:'));
  await compactRes.arrayBuffer();

  // 기본 호출은 ETag 없음(하위 호환) — sinceHash 를 붙인 full 조회에는 같은 ETag 가 붙는다
  const plainFull = await call(env, { path: "/result/res1" });
  assert.equal(plainFull.headers.get("etag"), null);
  await plainFull.arrayBuffer();
  const fullRes = await call(env, { path: `/result/res1?sinceHash=${"0".repeat(64)}` });
  assert.equal(fullRes.headers.get("etag"), compactEtag, "compact·full 이 같은 리소스 상태 해시");
  const fullBody = (await fullRes.json()) as RelayResult;
  assert.equal(fullBody.id, "res1");
  assert.equal("unchanged" in fullBody, false);

  const second = await call(env, { path: "/result/res1?compact=1" });
  assert.equal(second.headers.get("etag"), compactEtag, "재조회에도 같은 ETag");
  await second.arrayBuffer();

  const notModified = await call(env, { path: "/result/res1", headers: { "if-none-match": compactEtag as string } });
  assert.equal(notModified.status, 304);
  assert.equal(notModified.headers.get("etag"), compactEtag);
  assert.equal((await bodyBytes(notModified)).bytes, 0);

  const other = await call(env, { path: "/result/res2", headers: { "if-none-match": compactEtag as string } });
  assert.equal(other.status, 200);
  assert.notEqual(other.headers.get("etag"), compactEtag);
  const otherBody = (await other.json()) as RelayResult;
  assert.equal(otherBody.id, "res2");

  // x-result-source 는 opt-in 응답에도 유지
  const withSource = await call(env, { path: "/result/res1?compact=1" });
  assert.ok(withSource.headers.get("x-result-source"));
});

// ---- 10. HTTP: sinceHash ----------------------------------------------------

test("PR-T1 ?sinceHash= 일치 → { ok:true, unchanged:true, hash } 초경량 JSON (status·result)", async () => {
  const { env } = makeEnv();
  await call(env, { path: "/next" });
  await postResult(env, { id: "sh1", cmd: "state", ok: true, data: { url: "https://a.example" }, error: null });

  // /status
  const statusRes = await call(env, { path: "/status?compact=1" });
  const statusEtag = statusRes.headers.get("etag") as string;
  const statusHash = parseSinceHash(statusEtag) as string;
  await statusRes.arrayBuffer();

  for (const query of [`sinceHash=${statusHash}`, `sinceHash=${statusHash}&compact=1`, `sinceHash=${encodeURIComponent(statusEtag)}`, `sinceHash=sha256:${statusHash}`]) {
    const unchangedRes = await call(env, { path: `/status?${query}` });
    assert.equal(unchangedRes.status, 200, query);
    const text = await unchangedRes.text();
    assert.deepEqual(JSON.parse(text), { ok: true, unchanged: true, hash: statusHash }, query);
    assert.equal(unchangedRes.headers.get("etag"), statusEtag);
    assert.ok(utf8ByteLength(text) <= 120, "초경량 JSON");
  }

  // /result/:id
  const resultRes = await call(env, { path: "/result/sh1?compact=1" });
  const resultEtag = resultRes.headers.get("etag") as string;
  const resultHash = parseSinceHash(resultEtag) as string;
  await resultRes.arrayBuffer();

  const unchangedResult = await call(env, { path: `/result/sh1?sinceHash=${resultHash}` });
  assert.equal(unchangedResult.status, 200);
  const unchangedText = await unchangedResult.text();
  assert.deepEqual(JSON.parse(unchangedText), { ok: true, unchanged: true, hash: resultHash });
  assert.equal(unchangedResult.headers.get("etag"), resultEtag);
  assert.ok(utf8ByteLength(unchangedText) <= 120);

  // compact=1 과 함께 써도 unchanged 가 우선
  const unchangedCompact = await call(env, { path: `/result/sh1?compact=1&sinceHash=${resultHash}` });
  assert.deepEqual(await unchangedCompact.json(), { ok: true, unchanged: true, hash: resultHash });
});

test("PR-T1 ?sinceHash= 불일치·무효 → 정상 응답(compact 면 compact), 상태 변화 시 새 hash", async () => {
  const { env } = makeEnv();
  await postResult(env, { id: "sh2", cmd: "state", ok: true, data: { url: "https://a.example" }, error: null });
  const first = await call(env, { path: "/result/sh2?compact=1" });
  const etag = first.headers.get("etag") as string;
  const hash = parseSinceHash(etag) as string;
  await first.arrayBuffer();

  // 불일치(다른 hash)
  const otherHash = "0".repeat(64);
  const changedFull = await call(env, { path: `/result/sh2?sinceHash=${otherHash}` });
  assert.equal(changedFull.status, 200);
  const changedFullBody = (await changedFull.json()) as RelayResult;
  assert.equal(changedFullBody.id, "sh2");
  assert.equal("unchanged" in changedFullBody, false);
  assert.equal(changedFull.headers.get("etag"), etag, "바뀐 내용의 새 ETag 를 돌려준다");

  const changedCompact = await call(env, { path: `/result/sh2?compact=1&sinceHash=${otherHash}` });
  assert.equal(changedCompact.status, 200);
  const changedCompactBody = (await changedCompact.json()) as CompactResultResponse;
  assert.equal(changedCompactBody.id, "sh2");
  assert.equal(typeof changedCompactBody.textSnippet, "string");
  assert.equal(changedCompact.headers.get("etag"), etag);

  // 무효 sinceHash 는 무시하고 기본 응답 그대로
  const invalid = await call(env, { path: "/result/sh2?sinceHash=not-a-hash" });
  assert.equal(invalid.status, 200);
  assert.equal(invalid.headers.get("etag"), null);
  const invalidBody = (await invalid.json()) as RelayResult;
  assert.equal(invalidBody.id, "sh2");

  // /status — /next 로 상태가 바뀌면 sinceHash 불일치 → 정상 status 응답
  const before = await call(env, { path: "/status?compact=1" });
  const beforeHash = parseSinceHash(before.headers.get("etag") as string) as string;
  await before.arrayBuffer();
  await call(env, { path: "/next" });
  const after = await call(env, { path: `/status?sinceHash=${beforeHash}` });
  assert.equal(after.status, 200);
  const afterBody = (await after.json()) as RelayStatusResponse;
  assert.equal(afterBody.ok, true);
  assert.equal("unchanged" in afterBody, false);
  assert.notEqual(parseSinceHash(after.headers.get("etag") as string), beforeHash);
});

// ---- 11. HTTP: eval 결과 304/캐싱 금지 --------------------------------------

test("PR-T1 eval 결과는 ETag 미발급·304 미응답·sinceHash 무시(compact=1 은 허용)", async () => {
  const { env } = makeEnv();
  await postResult(env, {
    id: "eval1",
    cmd: "eval",
    ok: true,
    data: { result: "1+1=2", html: "<div>hello</div>" },
    error: null,
  });

  // 기본 호출: ETag 없음
  const plain = await call(env, { path: "/result/eval1" });
  assert.equal(plain.status, 200);
  assert.equal(plain.headers.get("etag"), null, "eval 결과에는 ETag 를 붙이지 않는다");
  await plain.arrayBuffer();

  // compact=1: 축소는 되지만 ETag 없음
  const compactRes = await call(env, { path: "/result/eval1?compact=1" });
  assert.equal(compactRes.status, 200);
  assert.equal(compactRes.headers.get("etag"), null, "eval compact 응답에도 ETag 없음");
  const compact = (await compactRes.json()) as CompactResultResponse;
  assert.equal(compact.id, "eval1");
  assert.equal(typeof compact.textSnippet, "string");
  assert.equal((compact.data as Record<string, unknown>).html, "[omitted]", "HTML 은 placeholder");
  assert.equal((compact.data as Record<string, unknown>).result, "1+1=2");

  // If-None-Match: * → 200 (304 금지)
  const wildcard = await call(env, { path: "/result/eval1", headers: { "if-none-match": "*" } });
  assert.equal(wildcard.status, 200, "eval 결과는 If-None-Match: * 에도 304 를 돌려주지 않는다");
  assert.equal((await bodyBytes(wildcard)).bytes > 0, true);

  // 다른 결과에서 받은 그럴듯한 ETag 로 If-None-Match 해도 304 금지
  await postResult(env, { id: "ok1", cmd: "state", ok: true, data: { url: "https://a.example" }, error: null });
  const okEtag = (await call(env, { path: "/result/ok1?compact=1" })).headers.get("etag") as string;
  const forged = await call(env, { path: "/result/eval1", headers: { "if-none-match": okEtag } });
  assert.equal(forged.status, 200);
  assert.equal(forged.headers.get("etag"), null);
  const forgedBody = (await forged.json()) as RelayResult;
  assert.equal(forgedBody.id, "eval1");
  assert.equal("unchanged" in forgedBody, false);

  // sinceHash 가 우연히 일치해도 unchanged 금지 — 정상 응답을 돌려준다
  const canonical = canonicalJson({ id: "eval1", cmd: "eval", ok: true, data: { result: "1+1=2", html: "<div>hello</div>" }, error: null, at: 0 });
  assert.ok(canonical.length > 0);
  for (const probe of ["a".repeat(64), "0".repeat(64)]) {
    const res = await call(env, { path: `/result/eval1?sinceHash=${probe}` });
    assert.equal(res.status, 200);
    assert.equal(res.headers.get("etag"), null);
    const body = (await res.json()) as Record<string, unknown>;
    assert.equal(body.unchanged, undefined, "eval 결과는 sinceHash 로 unchanged 를 돌려주지 않는다");
    assert.equal(body.id, "eval1");
  }
  // 실제 해시를 알아도 거부: eval 결과의 내용 해시를 sinceHash 로 보내도 unchanged 를 내주지 않는다
  const realHash = (await contentEtag("result", {
    id: "eval1",
    cmd: "eval",
    ok: true,
    data: { result: "1+1=2", html: "<div>hello</div>" },
    error: null,
    at: 0,
  })).hash;
  const probing = await call(env, { path: `/result/eval1?sinceHash=${realHash}` });
  assert.equal(probing.status, 200);
  const probingBody = (await probing.json()) as Record<string, unknown>;
  assert.equal(probingBody.unchanged, undefined);
  assert.equal(probingBody.id, "eval1");
});

test("PR-T1 batch 안에 eval 스텝이 있으면 결과 캐싱 금지, 없으면 ETag/304 정상", async () => {
  const { env } = makeEnv();
  const withEval = [
    { index: 0, type: "state", ok: true, durationMs: 2, value: { url: "https://a" }, error: null },
    { index: 1, type: "eval", ok: true, durationMs: 4, value: "document.title", error: null },
  ];
  await postResult(env, { id: "batch-eval", cmd: "batch", ok: true, data: withEval, error: null });
  const evalRes = await call(env, { path: "/result/batch-eval?compact=1" });
  assert.equal(evalRes.headers.get("etag"), null, "eval 스텝이 든 batch 결과는 ETag 금지");
  await evalRes.arrayBuffer();
  const evalWildcard = await call(env, { path: "/result/batch-eval", headers: { "if-none-match": "*" } });
  assert.equal(evalWildcard.status, 200, "304 금지");
  await evalWildcard.arrayBuffer();

  const withoutEval = [{ index: 0, type: "state", ok: true, durationMs: 2, value: { url: "https://a" }, error: null }];
  await postResult(env, { id: "batch-ok", cmd: "batch", ok: true, data: withoutEval, error: null });
  const okRes = await call(env, { path: "/result/batch-ok?compact=1" });
  const okEtag = okRes.headers.get("etag") as string;
  assert.ok(okEtag?.startsWith('"sha256:'));
  await okRes.arrayBuffer();
  const notModified = await call(env, { path: "/result/batch-ok", headers: { "if-none-match": okEtag } });
  assert.equal(notModified.status, 304);
  assert.equal((await bodyBytes(notModified)).bytes, 0);
});

// ---- 12. HTTP: KV 사용량·404 ------------------------------------------------

test("PR-T1 compact·304·unchanged 는 KV 읽기·쓰기·삭제를 늘리지 않는다", async () => {
  const { env, cmdq, results } = makeEnv();
  await call(env, { path: "/next" });
  await postResult(env, { id: "kv1", cmd: "state", ok: true, data: { url: "https://a" }, error: null });

  const before = { get: results.counts.get, put: results.counts.put, del: results.counts.delete };
  const compactRes = await call(env, { path: "/result/kv1?compact=1" });
  const etag = compactRes.headers.get("etag") as string;
  await compactRes.arrayBuffer();
  const notModified = await call(env, { path: "/result/kv1?compact=1", headers: { "if-none-match": etag } });
  assert.equal(notModified.status, 304);
  await notModified.arrayBuffer();
  const unchanged = await call(env, { path: `/result/kv1?sinceHash=${parseSinceHash(etag)}` });
  assert.equal((await unchanged.json() as { unchanged: boolean }).unchanged, true);

  assert.equal(results.counts.get, before.get, "메모리 캐시 적중 — KV get 추가 0");
  assert.equal(results.counts.put, before.put);
  assert.equal(results.counts.delete, before.del);

  const cmdqBefore = { get: cmdq.counts.get, put: cmdq.counts.put, del: cmdq.counts.delete };
  await call(env, { path: "/status?compact=1" });
  await call(env, { path: "/status", headers: { "if-none-match": "*" } });
  assert.equal(cmdq.counts.put, cmdqBefore.put, "/status 는 KV put 0");
  assert.equal(cmdq.counts.delete, cmdqBefore.del, "/status 는 KV delete 0");
  assert.equal(cmdq.counts.list, 0, "list 0");
});

test("PR-T1 없는 결과 + compact=1·If-None-Match → 기존 404 그대로(ETag 없음)", async () => {
  const { env } = makeEnv();
  const res = await call(env, { path: "/result/nope?compact=1", headers: { "if-none-match": "*" } });
  assert.equal(res.status, 404);
  assert.equal(res.headers.get("etag"), null);
  assert.equal(res.headers.get("retry-after"), "1");
  const body = (await res.json()) as Record<string, unknown>;
  assert.equal(body.error, "not_found");
  assert.equal("textSnippet" in body, false);
});

// ---- 13. mm 단위 계약 확인 ---------------------------------------------------

test("PR-T1 compactStatus 단독 — 생략 필드·스니펫·maxChars 절단", async () => {
  const status: RelayStatusResponse = {
    ok: true,
    service: "kkabi-remote-web-relay",
    time: 1,
    volatile: true,
    observationSource: "isolate_memory",
    observationNote: "x".repeat(500),
    observed: true,
    alive: true,
    health: "ONLINE",
    lastPollAt: 1000,
    lastCommandAt: 900,
    lastCommandFinishedAt: 950,
    lastErrorAt: null,
    mode: "active",
    queueLen: 2,
    process: "RUNNING",
    poll: "ACTIVE",
    webview: "READY",
    screen: "VISIBLE",
    ageMs: 50,
    kvEstimate: { get: 10, put: 2, delete: 1, list: 0, since: 1 },
  };
  const compact = compactStatus(status, 40);
  assert.equal(compact.textSnippet.length, 40);
  assert.equal(compact.truncated, true);
  assert.equal("observationNote" in compact, false);
  const wide = compactStatus(status, 1000);
  assert.equal(wide.truncated, true, "필드를 생략했으므로 true");
  assert.ok(wide.textSnippet.includes("health=ONLINE"));
  assert.equal(wide.fullBytes, utf8ByteLength(JSON.stringify(status)));
  assert.ok(utf8ByteLength(JSON.stringify(wide)) < wide.fullBytes, "생략으로 더 작아진다");
});

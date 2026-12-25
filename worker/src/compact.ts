/**
 * 토큰 절약 옵트인 응답(PR-T1) — `?compact=1` · `?maxChars=` · `ETag`/`304` · `?sinceHash=`.
 *
 * AI 에이전트가 `GET /status`·`GET /result/:id`를 반복 조회할 때 JSON 전체를 매번 컨텍스트에 넣어
 * 토큰을 낭비하는 문제(긴 `observationNote`, HTML/DOM 덤프, stack trace, screenshot base64)를 줄인다.
 *
 * ## 절대 원칙 — 전부 opt-in, 기본 호출 100% 하위 호환
 * 쿼리 파라미터(`compact=1`, `maxChars`, `sinceHash`)도 `If-None-Match` 헤더도 없이 호출하면
 * 기존 JSON 응답 형식·헤더·상태 코드를 **그대로** 유지한다(이 모듈은 그때 호출되지 않는다).
 *
 * ## 실제 라우트 대조 (v2/v3 프롬프트의 `/state`·`/eval`·`/logs` 는 라우트가 아니다)
 * - `worker/src/index.ts`에 존재하는 라우트: `POST /cmd`·`GET /next`·`POST /result`·
 *   `GET /result/:id`·`POST /upload`·`GET /file/:id`·`GET /status`·`GET /health`·`GET /`.
 * - 그래서 조회성 폴링 라우트인 **`GET /status`·`GET /result/:id`** 에만 적용한다.
 * - `eval`은 별도 라우트가 아니라 **명령 종류**다(`cmd: "eval"`, batch 스텝 `type: "eval"`).
 *   그 결과(`GET /result/:id`)는 부작용(스크립트 실행)이 낳은 결과이므로 **ETag 발급·304·sinceHash·
 *   캐싱을 하지 않는다**(`resultContainsEval`). `compact=1` 축소 조회는 허용한다.
 *
 * ## 무엇을 하나
 * - `compact=1`: `{ textSnippet, truncated, fullBytes, omittedFields, screenshotBytes }` 를 덧붙이고
 *   - screenshot/base64(키 이름 패턴 또는 `data:image/`·긴 base64)는 `screenshotBytes`(디코드된 원본
 *     바이트 추정) + `omittedFields` 로 대체하고 제거
 *   - HTML/DOM·stack trace 필드는 제거하고 텍스트 단서(`htmlToText`)를 `textSnippet` 에 반영
 *   - 나머지 문자열 필드는 **코드포인트(서로게이트 페어) 단위**로 안전하게 `maxChars` 이하 절단
 *   - 모든 문자열에서 synthetic secret(API key·Bearer·Cookie·Authorization·Worker secret·PAT 등)
 *     을 `***` 로 마스킹 — 마스킹을 절단보다 먼저 해서 잘린 토큰 조각도 남기지 않는다
 * - `maxChars`: 기본 1000, 100~4000 클램프(테스트용 `maxChars=100` 지원 — 최소값이 100).
 * - `ETag: "sha256:<hex>"`: 결정적 정규화 JSON(키 정렬, 비결정적 필드 제외)의 SHA-256.
 *   `If-None-Match` 일치 시 `304 Not Modified`(본문 0바이트), `?sinceHash=<hex>` 일치 시
 *   `{ ok: true, unchanged: true, hash }` 초경량 JSON.
 */

import type { RelayResult } from "./commands.ts";
import type { RelayStatusResponse } from "./store.ts";

// ---- 쿼리 파라미터 · 클램프 -------------------------------------------------

export const COMPACT_QUERY_PARAM = "compact";
export const MAX_CHARS_QUERY_PARAM = "maxChars";
export const SINCE_HASH_QUERY_PARAM = "sinceHash";

/** `maxChars` 기본값(문자 = 유니코드 코드포인트 수). */
export const DEFAULT_MAX_CHARS = 1000;
/** 최소값 — 테스트용 `maxChars=100` 을 지원한다. 이보다 작은 값은 100으로 클램프. */
export const MIN_MAX_CHARS = 100;
/** 최대값 — 이보다 큰 값은 4000으로 클램프. */
export const MAX_MAX_CHARS = 4000;

export const SHA256_ETAG_PREFIX = "sha256:";
/** 비밀값 마스킹 치환 문자열. */
export const MASK = "***";

/** `?compact=1`(또는 true/yes/on/값 없음)이면 true. `0`·`false`·없음은 false. */
export function isCompactRequested(url: URL): boolean {
  const raw = url.searchParams.get(COMPACT_QUERY_PARAM);
  if (raw === null) return false;
  const value = raw.trim().toLowerCase();
  return value === "" || value === "1" || value === "true" || value === "yes" || value === "on";
}

/**
 * `?maxChars=` 파싱 — 정수가 아니면 기본값 1000, 숫자면 100~4000으로 클램프.
 * (과소 `maxChars=50` → 100, 과대 `maxChars=999999` → 4000, `abc`/없음 → 1000)
 */
export function parseMaxChars(raw: string | null | undefined): number {
  if (raw === null || raw === undefined) return DEFAULT_MAX_CHARS;
  const trimmed = raw.trim();
  if (!/^[+-]?\d+$/.test(trimmed)) return DEFAULT_MAX_CHARS;
  const value = Number.parseInt(trimmed, 10);
  if (!Number.isFinite(value)) return DEFAULT_MAX_CHARS;
  if (value < MIN_MAX_CHARS) return MIN_MAX_CHARS;
  if (value > MAX_MAX_CHARS) return MAX_MAX_CHARS;
  return value;
}

export function maxCharsFromUrl(url: URL): number {
  return parseMaxChars(url.searchParams.get(MAX_CHARS_QUERY_PARAM));
}

// ---- UTF-8 · 코드포인트 안전 절단 -------------------------------------------

const textEncoder = new TextEncoder();

/** 문자열의 UTF-8 바이트 수. */
export function utf8ByteLength(text: string): number {
  return textEncoder.encode(text).length;
}

export interface TruncatedText {
  /** maxChars 코드포인트까지 자른 문자열(서로게이트 페어·고아 서로게이트 안전). */
  text: string;
  /** 잘렸는가. */
  truncated: boolean;
  /** 원본 문자열 전체 코드포인트 수. */
  totalChars: number;
}

/**
 * 문자열을 **코드포인트(유니코드 스칼라 값) 단위**로 안전하게 자른다.
 * - 이모지처럼 서로게이트 페어인 문자는 절대 반으로 자르지 않는다(깨진 문자 0).
 * - 입력에 이미 고아 서로게이트(짝 없는 상위/하위)가 있으면 U+FFFD 로 바꿔 UTF-8 인코딩이
 *   깨진 바이트를 만들지 않게 한다.
 * - `maxChars <= 0` 이면 빈 문자열.
 */
export function truncateCodePoints(input: string, maxChars: number): TruncatedText {
  const limit = Math.max(0, Math.trunc(maxChars));
  const out: string[] = [];
  let count = 0;
  let i = 0;
  while (i < input.length) {
    const code = input.charCodeAt(i);
    let cp: number;
    let width = 1;
    if (code >= 0xd800 && code <= 0xdbff) {
      const next = i + 1 < input.length ? input.charCodeAt(i + 1) : 0;
      if (next >= 0xdc00 && next <= 0xdfff) {
        cp = ((code - 0xd800) << 10) + (next - 0xdc00) + 0x10000;
        width = 2;
      } else {
        cp = 0xfffd;
      }
    } else if (code >= 0xdc00 && code <= 0xdfff) {
      cp = 0xfffd;
    } else {
      cp = code;
    }
    if (count < limit) out.push(String.fromCodePoint(cp));
    count += 1;
    i += width;
  }
  return { text: out.join(""), truncated: count > limit, totalChars: count };
}

// ---- 비밀값 마스킹 (synthetic placeholder 전용 패턴) -------------------------

/**
 * 문자열 안의 비밀값 패턴을 `***` 로 바꾼다. 로그·compact 응답·textSnippet 에만 쓰며
 * 원본 저장 값은 건드리지 않는다(기본 응답 100% 하위 호환).
 *
 * 대상: Authorization/Proxy-Authorization 헤더, Bearer/Basic 자격 증명, Cookie/Set-Cookie,
 * JWT(`eyJ…`), GitHub PAT(`ghp_…`·`github_pat_…`), OpenAI/Stripe 키(`sk-…`·`sk_live_…`),
 * AWS Access Key ID(`AKIA…`), Google API key(`AIza…`), Slack 토큰(`xox…`),
 * `api_key=`·`relay_token=`·`worker_secret=`·`token=`·`password=` 같은 key=value 형태.
 */
export function maskSecrets(input: string): string {
  if (input.length === 0) return input;
  let out = input;

  // Authorization / Proxy-Authorization 헤더 — 스킴(Bearer·Basic 등)은 남기고 값만 가린다.
  out = out.replace(
    /((?:proxy-)?authorization["']?\s*[:=]\s*["']?)(?:(bearer|basic|token|digest)\s+)?[^"'\r\n,;}]+/gi,
    (_m, prefix: string, scheme?: string) => `${prefix}${scheme ? `${scheme} ` : ""}${MASK}`,
  );

  // Bearer <token> (헤더 문맥 없이 단독으로 나온 경우)
  out = out.replace(/\b(bearer)\s+[A-Za-z0-9._~+/=-]{6,}/gi, (_m, scheme: string) => `${scheme} ${MASK}`);

  // Basic <base64> — 자격 증명처럼 보이는 토큰(숫자·+/= 포함)만. 일반 영문 "basic …" 문장은 보호.
  out = out.replace(
    /\b(basic)\s+(?=[A-Za-z0-9+/]*[0-9+/=])[A-Za-z0-9+/]{8,}={0,2}/gi,
    (_m, scheme: string) => `${scheme} ${MASK}`,
  );

  // Cookie / Set-Cookie
  out = out.replace(/("?(?:set-)?cookie"?\s*[:=]\s*["']?)[^"'\r\n]+/gi, (_m, prefix: string) => `${prefix}${MASK}`);

  // JWT
  out = out.replace(/\beyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\b/g, MASK);

  // GitHub PAT·토큰 (synthetic placeholder 는 밑줄이 섞일 수 있어 `_` 허용)
  out = out.replace(/\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9_]{10,}\b/g, MASK);
  out = out.replace(/\bgithub_pat_[A-Za-z0-9_]{10,}\b/g, MASK);

  // OpenAI·Stripe 스타일 키
  out = out.replace(/\bsk-(?:proj-)?[A-Za-z0-9_-]{8,}\b/g, MASK);
  out = out.replace(/\b(?:sk|pk|rk)_(?:live|test)_[A-Za-z0-9]{8,}\b/g, MASK);

  // AWS Access Key ID · Google API key · Slack token
  out = out.replace(/\b(?:AKIA|ASIA)[0-9A-Z]{16}\b/g, MASK);
  out = out.replace(/\bAIza[0-9A-Za-z_-]{20,}\b/g, MASK);
  out = out.replace(/\bxox[abprs]-[A-Za-z0-9-]{8,}\b/g, MASK);

  // key=value / "key": "value" 형태 — API key·토큰·Worker secret(RELAY_TOKEN 등)·비밀번호
  out = out.replace(
    /\b((?:api[_-]?key|apikey|access[_-]?token|refresh[_-]?token|auth[_-]?token|id[_-]?token|session[_-]?token|secret[_-]?key|client[_-]?secret|relay[_-]?token|worker[_-]?(?:secret|token)|github[_-]?token|personal[_-]?access[_-]?token|pat|token|password|passwd|pwd|secret)["']?\s*[:=]\s*["']?)([^\s"'&,;}]+)/gi,
    (_m, prefix: string) => `${prefix}${MASK}`,
  );

  return out;
}

// ---- 필드 판별 ---------------------------------------------------------------

function isPlainObject(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

/** 이름 자체가 비밀값을 담는 필드 — 값 패턴과 무관하게 문자열이면 통째로 마스킹한다. */
const SECRET_KEY_PATTERN =
  /^(?:api[_-]?key|apikey|access[_-]?token|refresh[_-]?token|auth[_-]?token|id[_-]?token|session[_-]?token|secret[_-]?key|client[_-]?secret|relay[_-]?token|worker[_-]?(?:secret|token)|github[_-]?token|personal[_-]?access[_-]?token|pat|token|password|passwd|pwd|secret|authorization|cookie|set-cookie)$/i;

/** screenshot/base64 를 담는 필드 이름. */
const SCREENSHOT_KEY_PATTERN =
  /^(?:screenshot|screen_?shot|screenshot_?base64|screenshot_?data|image|image_?base64|image_?data|png|png_?base64|jpeg|jpeg_?base64|jpg|webp|base64|data_?url|dataurl)$/i;

/** HTML/DOM 덤프를 담는 필드 이름. */
const HTML_KEY_PATTERN =
  /^(?:html|dom|outer_?html|inner_?html|document_?html|page_?html|body_?html|raw_?html|html_?dump|dom_?dump)$/i;

/** stack trace 를 담는 필드 이름. */
const STACK_KEY_PATTERN = /^(?:stack|stack_?trace|trace_?back|traceback)$/i;

/**
 * 키 이름과 무관하게 긴 HTML/DOM 마크업 문자열인가 — `eval` 결과 `data.result` 처럼
 * 임의 키에 큰 HTML 이 들어오는 경우(`cmd: "eval"`)를 잡기 위함.
 * (256자 미만은 건드리지 않고, 문서 수준 테그로 시작하거나 테그가 8개 이상이면 true)
 */
export function looksLikeHtmlMarkup(value: string): boolean {
  if (value.length < 256) return false;
  const head = value.trimStart().slice(0, 64).toLowerCase();
  if (/^<(!doctype|html|head|body|div|main|section|article|table|ul|ol|form|script|style|svg|template)\b/.test(head)) {
    return true;
  }
  const tags = value.match(/<[a-z][a-z0-9-]*(\s[^<>]*)?>/gi);
  return tags !== null && tags.length >= 8;
}

/**
 * `data:image/...;base64,…` 이거나 길고 공백 없는 base64 문자열인가(스크린샷 추정).
 *
 * 일반 텍스트가 base64 처럼 보이는 오탐(`"A".repeat(5000)` → `AAAA…` → 0x00 반복)을 막기 위해
 * 앞부분 48바이트를 디코드해 ① 이미지 매직(PNG·JPEG·GIF·WebP·BMP)이거나 ② 바이트가 단일값 반복이
 * 아니고 ③ 출력 가능한 ASCII 비율이 90% 미만인 이진 데이터일 때만 true.
 */
export function looksLikeBase64Image(value: string): boolean {
  if (value.startsWith("data:image/")) return true;
  if (value.length < 256) return false;
  if (/\s/.test(value)) return false;
  if (!/^[A-Za-z0-9+/]+={0,2}$/.test(value)) return false;
  if (value.length % 4 !== 0) return false;
  return base64PrefixLooksBinary(value);
}

function base64PrefixLooksBinary(value: string): boolean {
  try {
    const prefixLength = 64 - (64 % 4);
    const decoded = atob(value.slice(0, prefixLength));
    if (decoded.length < 8) return false;
    const b = (i: number) => decoded.charCodeAt(i);
    if (b(0) === 0x89 && b(1) === 0x50 && b(2) === 0x4e && b(3) === 0x47) return true; // PNG
    if (b(0) === 0xff && b(1) === 0xd8 && b(2) === 0xff) return true; // JPEG
    if (decoded.startsWith("GIF8")) return true;
    if (decoded.startsWith("RIFF")) return true; // WebP
    if (decoded.startsWith("BM")) return true;
    let same = true;
    let printable = 0;
    const first = b(0);
    for (let i = 0; i < decoded.length; i += 1) {
      const code = b(i);
      if (code !== first) same = false;
      if ((code >= 0x20 && code <= 0x7e) || code === 0x0a || code === 0x0d || code === 0x09) printable += 1;
    }
    if (same) return false;
    return printable / decoded.length < 0.9;
  } catch {
    return false;
  }
}

/** base64(또는 data URL)의 디코드된 원본 바이트 수 추정. 형식이 잘못돼도 예외를 던지지 않는다. */
export function base64DecodedBytes(value: string): number {
  let body = value;
  if (body.startsWith("data:")) {
    const marker = body.indexOf(";base64,");
    if (marker >= 0) body = body.slice(marker + ";base64,".length);
  }
  const clean = body.replace(/\s+/g, "");
  if (clean.length === 0) return 0;
  let padding = 0;
  if (clean.endsWith("==")) padding = 2;
  else if (clean.endsWith("=")) padding = 1;
  return Math.max(0, Math.floor((clean.length * 3) / 4) - padding);
}

/** HTML/DOM 에서 화면 텍스트 단서만 남긴다(script·style·태그 제거, 공백 정리). */
export function htmlToText(html: string): string {
  return html
    .replace(/<script\b[^>]*>[\s\S]*?<\/script>/gi, " ")
    .replace(/<style\b[^>]*>[\s\S]*?<\/style>/gi, " ")
    .replace(/<!--[\s\S]*?-->/g, " ")
    .replace(/<[^>]+>/g, " ")
    .replace(/&nbsp;/gi, " ")
    .replace(/&amp;/gi, "&")
    .replace(/&lt;/gi, "<")
    .replace(/&gt;/gi, ">")
    .replace(/&quot;/gi, '"')
    .replace(/&#39;/g, "'")
    .replace(/\s+/g, " ")
    .trim();
}

// ---- 결과 압축 ---------------------------------------------------------------

export interface CompactResultResponse {
  id: string;
  cmd: RelayResult["cmd"];
  ok: boolean;
  error: string | null;
  at: number;
  issuedAt?: number;
  pickedUpAt?: number;
  executedAt?: number;
  reportedAt?: number;
  duplicate?: true;
  batch?: RelayResult["batch"];
  /** 필드 단위로 절단·마스킹한 data(스크린샷 base64 는 `"[omitted]"` placeholder, ringLog 는 생략). */
  data?: unknown;
  /** 응답 핵심 텍스트(≤ maxChars 코드포인트, 비밀값 마스킹). */
  textSnippet: string;
  /** 문자열이 잘렸거나 큰 필드가 생략됐으면 true. */
  truncated: boolean;
  /** compact 전 원본 JSON 응답의 UTF-8 바이트 수. */
  fullBytes: number;
  /** 생략한 필드 경로 목록(예: `data.screenshot`, `data.ringLog`). 생략한 필드가 있을 때만 포함. */
  omittedFields?: string[];
  /** 생략한 스크린샷 base64 의 디코드된 원본 바이트 합. 스크린샷을 생략했을 때만 포함. */
  screenshotBytes?: number;
  /** 생략한 스크린샷 base64 문자열의 문자 수 합(`Base64.NO_WRAP` 기준. data URL 접두사 포함). */
  base64Chars?: number;
  /** 생략한 `ringLog` 항목 수 합(state 결과의 로그 링버퍼 — 최대 200건). 있으면 포함. */
  ringLogCount?: number;
}

interface CompactionState {
  omittedFields: string[];
  screenshotBytes: number;
  base64Chars: number;
  ringLogCount: number;
  truncated: boolean;
  textParts: string[];
}

/** 생략한 큰 필드 자리에 남기는 짧은 placeholder. */
export const OMITTED_PLACEHOLDER = "[omitted]";

/** `state` 결과의 로그 링버퍼 필드 — `data.ringLog`(항목 `{at, kind, detail}` 의 배열, 최대 200건). */
const RING_LOG_KEY_PATTERN = /^ring_?log$/i;

function compactValue(value: unknown, path: string, maxChars: number, state: CompactionState): unknown {
  if (typeof value === "string") {
    const t = truncateCodePoints(maskSecrets(value), maxChars);
    if (t.truncated) state.truncated = true;
    return t.text;
  }
  if (Array.isArray(value)) {
    return value.map((item, index) => compactValue(item, `${path}[${index}]`, maxChars, state));
  }
  if (isPlainObject(value)) {
    const out: Record<string, unknown> = {};
    for (const [key, raw] of Object.entries(value)) {
      if (raw === undefined) continue;
      const fieldPath = path ? `${path}.${key}` : key;
      // state 결과의 로그 링버퍼(최대 200건×160자) — compact 에서는 통째로 제외하고 건수만 남긴다.
      if (
        RING_LOG_KEY_PATTERN.test(key) &&
        ((Array.isArray(raw) && raw.length > 0) || (typeof raw === "string" && raw.length > 0))
      ) {
        state.omittedFields.push(fieldPath);
        state.ringLogCount += Array.isArray(raw) ? raw.length : 1;
        state.truncated = true;
        continue;
      }
      if (typeof raw === "string") {
        if (SECRET_KEY_PATTERN.test(key) && raw.length > 0) {
          out[key] = MASK;
          continue;
        }
        if (SCREENSHOT_KEY_PATTERN.test(key) || looksLikeBase64Image(raw)) {
          state.screenshotBytes += base64DecodedBytes(raw);
          state.base64Chars += raw.length;
          state.omittedFields.push(fieldPath);
          state.truncated = true;
          // 원본 키 구조는 유지 — 큰 base64 만 짧은 placeholder 로 바꾼다.
          out[key] = OMITTED_PLACEHOLDER;
          continue;
        }
        if (HTML_KEY_PATTERN.test(key) || looksLikeHtmlMarkup(raw)) {
          state.omittedFields.push(fieldPath);
          state.truncated = true;
          const text = htmlToText(raw);
          if (text.length > 0) state.textParts.push(text);
          out[key] = OMITTED_PLACEHOLDER;
          continue;
        }
        if (STACK_KEY_PATTERN.test(key)) {
          state.omittedFields.push(fieldPath);
          state.truncated = true;
          out[key] = OMITTED_PLACEHOLDER;
          continue;
        }
        out[key] = compactValue(raw, fieldPath, maxChars, state);
        continue;
      }
      // 객체 안의 스크린샷 키(예: { screenshot: { base64: "…" } })는 안쪽 base64 감지로 처리된다.
      out[key] = compactValue(raw, fieldPath, maxChars, state);
    }
    return out;
  }
  return value;
}

/**
 * 스니펫용 짧은 data 요약 — 원본 압축 `data` 를 JSON 으로 그대로 복제하지 않는다(중복 토큰 방지).
 * - 문자열: 그대로(placeholder 는 빈 문자열)
 * - 객체: 최상위 스칼라 필드만 `key=value` 로(중첩 객체·배열은 생략)
 * - 배열(batch 스텝): `type✓/✗` 목록
 */
function summarizeDataForSnippet(data: unknown): string {
  if (typeof data === "string") return data === OMITTED_PLACEHOLDER ? "" : data;
  if (isPlainObject(data)) {
    const parts: string[] = [];
    for (const [key, value] of Object.entries(data)) {
      if (value === null || typeof value === "number" || typeof value === "boolean") {
        parts.push(`${key}=${value}`);
      } else if (typeof value === "string") {
        parts.push(`${key}=${value}`);
      }
    }
    return parts.join(" ");
  }
  if (Array.isArray(data)) {
    const steps = data.filter(
      (item): item is { type: string; ok: boolean } =>
        isPlainObject(item) && typeof item.type === "string" && typeof item.ok === "boolean",
    );
    if (steps.length === data.length && steps.length > 0) {
      return `steps ${steps.length}: ${steps.map((s) => `${s.type}${s.ok ? "✓" : "✗"}`).join(" ")}`;
    }
    return JSON.stringify(data);
  }
  return String(data);
}

/**
 * `GET /result/:id?compact=1` 응답을 만든다.
 * 원본 `RelayResult` 구조(`id`·`cmd`·`ok`·`error`·`at`·타임라인·`batch`·`data`)를 유지한 채
 * 문자열만 안전 절단·마스킹하고, screenshot/HTML/DOM/stack 은 요약으로 대체한다.
 */
export function compactResult(result: RelayResult, maxChars: number = DEFAULT_MAX_CHARS): CompactResultResponse {
  const fullBytes = utf8ByteLength(JSON.stringify(result));
  const state: CompactionState = {
    omittedFields: [],
    screenshotBytes: 0,
    base64Chars: 0,
    ringLogCount: 0,
    truncated: false,
    textParts: [],
  };

  let errorText: string | null = null;
  if (result.error !== null && result.error !== undefined) {
    const t = truncateCodePoints(maskSecrets(String(result.error)), maxChars);
    if (t.truncated) state.truncated = true;
    errorText = t.text;
    if (t.text.length > 0) state.textParts.push(t.text);
  }

  let data: unknown;
  if (typeof result.data === "string") {
    if (looksLikeBase64Image(result.data)) {
      state.screenshotBytes += base64DecodedBytes(result.data);
      state.base64Chars += result.data.length;
      state.omittedFields.push("data");
      state.truncated = true;
      data = OMITTED_PLACEHOLDER;
    } else if (looksLikeHtmlMarkup(result.data)) {
      state.omittedFields.push("data");
      state.truncated = true;
      const text = htmlToText(result.data);
      if (text.length > 0) state.textParts.push(text);
      data = OMITTED_PLACEHOLDER;
    } else {
      const t = truncateCodePoints(maskSecrets(result.data), maxChars);
      if (t.truncated) state.truncated = true;
      data = t.text;
      if (t.text.length > 0) state.textParts.push(t.text);
    }
  } else if (result.data === null || result.data === undefined) {
    data = result.data ?? null;
  } else {
    if (isPlainObject(result.data) || Array.isArray(result.data)) {
      data = compactValue(result.data, "data", maxChars, state);
    } else {
      data = result.data;
    }
  }

  // textSnippet — error·문자열 data·HTML 단서가 없으면 압축된 data 의 짧은 요약으로 대신한다.
  const snippetParts = [...state.textParts];
  if (snippetParts.length === 0 && data !== undefined && data !== null) {
    const summary = summarizeDataForSnippet(data);
    if (summary.length > 0) snippetParts.push(summary);
  }
  const snippet = truncateCodePoints(maskSecrets(snippetParts.join(" · ")), maxChars);
  if (snippet.truncated) state.truncated = true;

  return {
    id: result.id,
    cmd: result.cmd,
    ok: result.ok,
    error: errorText,
    at: result.at,
    ...(result.issuedAt !== undefined ? { issuedAt: result.issuedAt } : {}),
    ...(result.pickedUpAt !== undefined ? { pickedUpAt: result.pickedUpAt } : {}),
    ...(result.executedAt !== undefined ? { executedAt: result.executedAt } : {}),
    ...(result.reportedAt !== undefined ? { reportedAt: result.reportedAt } : {}),
    ...(result.duplicate === true ? { duplicate: true as const } : {}),
    ...(result.batch !== undefined ? { batch: result.batch } : {}),
    ...(data !== undefined ? { data } : {}),
    textSnippet: snippet.text,
    truncated: state.truncated,
    fullBytes,
    ...(state.omittedFields.length > 0 ? { omittedFields: state.omittedFields } : {}),
    ...(state.screenshotBytes > 0 ? { screenshotBytes: state.screenshotBytes } : {}),
    ...(state.base64Chars > 0 ? { base64Chars: state.base64Chars } : {}),
    ...(state.ringLogCount > 0 ? { ringLogCount: state.ringLogCount } : {}),
  };
}

// ---- 상태 압축 ---------------------------------------------------------------

/** compact `/status` 에서 항상 생략하는 필드(긴 안내문·비결정적·요청 구동 값·상수 이름). */
export const STATUS_COMPACT_OMIT_FIELDS = ["service", "time", "observationNote", "kvEstimate"] as const;

export type CompactStatusResponse = Omit<
  RelayStatusResponse,
  "service" | "time" | "observationNote" | "kvEstimate"
> & {
  textSnippet: string;
  truncated: boolean;
  fullBytes: number;
  omittedFields: string[];
};

/** `GET /status?compact=1` 응답을 만든다 — 생사 판단에 쓰는 필드만 남기고 안내문·추정치는 생략. */
export function compactStatus(status: RelayStatusResponse, maxChars: number = DEFAULT_MAX_CHARS): CompactStatusResponse {
  const fullBytes = utf8ByteLength(JSON.stringify(status));
  const summary =
    `health=${status.health} alive=${status.alive} mode=${status.mode ?? "null"} queueLen=${status.queueLen} ` +
    `screen=${status.screen} webview=${status.webview} ageMs=${status.ageMs ?? "null"}`;
  const snippet = truncateCodePoints(maskSecrets(summary), maxChars);
  const omittedFields = [...STATUS_COMPACT_OMIT_FIELDS];
  return {
    ok: status.ok,
    volatile: status.volatile,
    observationSource: status.observationSource,
    observed: status.observed,
    alive: status.alive,
    health: status.health,
    lastPollAt: status.lastPollAt,
    lastCommandAt: status.lastCommandAt,
    lastCommandFinishedAt: status.lastCommandFinishedAt,
    lastErrorAt: status.lastErrorAt,
    mode: status.mode,
    queueLen: status.queueLen,
    process: status.process,
    poll: status.poll,
    webview: status.webview,
    screen: status.screen,
    ageMs: status.ageMs,
    textSnippet: snippet.text,
    truncated: snippet.truncated || omittedFields.length > 0,
    fullBytes,
    omittedFields,
  };
}

// ---- ETag / 304 / sinceHash --------------------------------------------------

/**
 * `/status` 해시에서 제외하는 비결정적 필드.
 * - `time`·`ageMs`: 호출마다 달라진다.
 * - `lastPollAt`: 기기 `/next` 폴링마다 갱신된다(내용이 그대로여도 해시가 매 폴링 달라져 304 가 안 떨어짐).
 * - `kvEstimate`: 이 아이솔레이트가 시도한 KV 호출 수·시작 시각이라 요청 자체로 변한다.
 * `health`·`alive` 는 `lastPollAt`/`ageMs` 에서 파생되지만 상태의 의미 있는 변화
 * (ONLINE→STALE→OFFLINE)이므로 남긴다.
 */
export const STATUS_ETAG_OMIT_KEYS: ReadonlySet<string> = new Set(["time", "ageMs", "lastPollAt", "kvEstimate"]);

/** 키를 사전순 정렬한 결정적 JSON 직렬화(객체 최상위에서 `omitKeys` 만 제외, `undefined` 생략). */
export function canonicalJson(value: unknown, omitKeys?: ReadonlySet<string>): string {
  return canonicalInner(value, omitKeys);
}

function canonicalInner(value: unknown, omitKeys?: ReadonlySet<string>): string {
  if (value === null || typeof value !== "object") {
    return JSON.stringify(value) ?? "null";
  }
  if (Array.isArray(value)) {
    return `[${value.map((item) => canonicalInner(item)).join(",")}]`;
  }
  const obj = value as Record<string, unknown>;
  const keys = Object.keys(obj)
    .filter((key) => obj[key] !== undefined && !(omitKeys?.has(key) ?? false))
    .sort();
  return `{${keys.map((key) => `${JSON.stringify(key)}:${canonicalInner(obj[key])}`).join(",")}}`;
}

export async function sha256Hex(text: string): Promise<string> {
  const digest = await crypto.subtle.digest("SHA-256", textEncoder.encode(text));
  const bytes = new Uint8Array(digest);
  let hex = "";
  for (const byte of bytes) hex += byte.toString(16).padStart(2, "0");
  return hex;
}

/** 해시 → HTTP ETag 헤더 값(쌍따옴표 포함): `"sha256:<64hex>"`. */
export function formatEtag(hash: string): string {
  return `"${SHA256_ETAG_PREFIX}${hash}"`;
}

/** ETag 토큰 하나(약한 `W/`·쌍따옴표·`sha256:` 접두사 가능)에서 64자리 hex 를 꺼낸다. */
export function normalizeEtagToken(token: string): string {
  let value = token.trim();
  if (value.startsWith("W/") || value.startsWith("w/")) value = value.slice(2).trim();
  if (value.length >= 2 && value.startsWith('"') && value.endsWith('"')) value = value.slice(1, -1);
  if (value.toLowerCase().startsWith(SHA256_ETAG_PREFIX)) value = value.slice(SHA256_ETAG_PREFIX.length);
  return value.trim().toLowerCase();
}

/** `If-None-Match` 헤더(쉼표 구분 목록·`*`·약한 ETag 허용)가 현재 해시와 일치하는가. */
export function matchesIfNoneMatch(header: string | null | undefined, etag: string, hash: string): boolean {
  if (header === null || header === undefined) return false;
  const trimmed = header.trim();
  if (trimmed.length === 0) return false;
  for (const raw of trimmed.split(",")) {
    const token = raw.trim();
    if (token.length === 0) continue;
    if (token === "*") return true;
    if (token === etag) return true;
    if (normalizeEtagToken(token) === hash) return true;
  }
  return false;
}

/** `?sinceHash=` 값 정규화 — 64자리 hex 가 아니면 null(무시하고 정상 응답). */
export function parseSinceHash(raw: string | null | undefined): string | null {
  if (raw === null || raw === undefined) return null;
  const normalized = normalizeEtagToken(raw);
  return /^[0-9a-f]{64}$/.test(normalized) ? normalized : null;
}

export type TokenSaverResource = "status" | "result";

export interface ContentEtag {
  hash: string;
  etag: string;
}

/**
 * 리소스의 결정적 ETag — 같은 내용이면 같은 해시.
 * - `status`: 비결정적 필드(`STATUS_ETAG_OMIT_KEYS`)를 뺀 정규화 JSON
 * - `result`: 저장된 결과 JSON 그대로(이미 내용 고정, 키 정렬만)
 */
export async function contentEtag(resource: TokenSaverResource, payload: unknown): Promise<ContentEtag> {
  const canonical =
    resource === "status" ? canonicalJson(payload, STATUS_ETAG_OMIT_KEYS) : canonicalJson(payload);
  const hash = await sha256Hex(canonical);
  return { hash, etag: formatEtag(hash) };
}

/**
 * `eval` 결과인가 — ETag/304/sinceHash/캐싱 제외 대상.
 * `eval` 은 라우트가 아니라 명령 종류라서 결과의 `cmd` 또는 `batch` 결과 배열의 스텝 `type` 으로 판별한다.
 * PR-T2 — 앱이 opt-in `summary`/`compact` 로 압축한 batch 결과는 `data` 가 객체이고
 * 스텝 목록이 `data.steps[]`(`{ op, ok, ... }`)에 있으므로 그 배열의 `op`/`type`/`cmd` 도 본다.
 */
export function resultContainsEval(result: RelayResult): boolean {
  if (result.cmd === "eval") return true;
  const data = result.data;
  if (Array.isArray(data)) {
    return data.some(isEvalStep);
  }
  if (isPlainObject(data)) {
    if (isEvalStep(data)) return true;
    if (Array.isArray(data.steps)) return data.steps.some(isEvalStep);
  }
  return false;
}

function isEvalStep(step: unknown): boolean {
  if (!isPlainObject(step)) return false;
  return step.type === "eval" || step.cmd === "eval" || step.op === "eval";
}

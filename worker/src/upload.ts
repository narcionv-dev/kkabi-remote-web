/**
 * 원격 파일 업로드(v0.8.0) — `POST /upload`·`GET /file/:id`·`upload_file` 명령 인자 검증.
 *
 * ## 왜 별도 임시 키인가
 * 대용량 파일(base64, 최대 4MB → base64 약 5.3MB)을 명령 큐(`queue` 키의 JSON 배열)에 넣으면
 * `/next` 폴링이 매번 그 큰 배열을 읽고 써서 KV 읽기·쓰기와 응답 크기가 급증한다.
 * 그래서 파일 본문은 `RESULTS` KV의 개별 임시 키 `file:<file_id>`에만 두고(짧은 TTL 600초),
 * 큐에는 `upload_file` 명령(`file_id`·`filename`·`mime`)만 넣는다.
 *
 * ## 단발 조회
 * `GET /file/:id`는 읽자마자 키를 삭제한다(소비). 존재하지 않거나 만료·이미 소비된 파일은 404.
 * Cloudflare KV에는 원자적 pop/CAS가 없어, 서로 다른 아이솔레이트가 정확히 동시에 같은 키를 읽는
 * 이론적 경합 창은 남는다(같은 아이솔레이트 안의 동시 요청은 `store.ts`의 `claimedFiles`로 막는다).
 * 128비트 랜덤 `file_id`·600초 TTL·Bearer 인증이 그 창을 충분히 좁힌다.
 *
 * 이 파일은 순수 검증 함수만 둔다(KV·fetch 접근 없음 — Worker 테스트에서 직접 부를 수 있게).
 */

export type UploadParsed<T> = { ok: true; value: T } | { ok: false; status: number; error: string };

/** `POST /upload`·`upload_file` 명령 모두에서 허용하는 MIME 화이트리스트. */
export const ALLOWED_UPLOAD_MIME_TYPES = [
  "image/jpeg",
  "image/png",
  "image/webp",
  "application/pdf",
  "text/plain",
] as const;

/** 업로드 원본(디코드된 바이트) 상한 — 4 MiB. */
export const MAX_UPLOAD_FILE_BYTES = 4 * 1024 * 1024;
/** 표준 base64 문자열 최대 길이(4 MiB 원본 기준, 패딩 포함). */
export const MAX_UPLOAD_BASE64_CHARS = Math.ceil(MAX_UPLOAD_FILE_BYTES / 3) * 4;
/** `POST /upload` JSON 본문 상한 — base64 + 메타데이터 여유분. */
export const MAX_UPLOAD_BODY_BYTES = MAX_UPLOAD_BASE64_CHARS + 64 * 1024;

/** 업로드 요청의 원본 filename 상한(정제 전, 문자 수). */
export const MAX_UPLOAD_FILENAME_LENGTH = 255;
/** 정제 뒤 저장·응답하는 filename 상한. */
export const MAX_SANITIZED_FILENAME_LENGTH = 120;
/** `upload_file.selector` 상한(다른 selector 인자와 같은 값). */
export const MAX_UPLOAD_SELECTOR_LENGTH = 2_000;
/** MIME 원문(파라미터 포함) 상한 — 비정상적으로 긴 파라미터 문자열을 거부한다. */
export const MAX_UPLOAD_MIME_LENGTH = 128;

/** `upload_file` 명령 args가 가질 수 있는 키 — 파일 본문(data)은 `POST /upload`로만 보낸다. */
const UPLOAD_COMMAND_ARG_KEYS: ReadonlySet<string> = new Set([
  "file_id",
  "filename",
  "mime",
  "selector",
  "timeout_ms",
  "timeoutMs",
  "size",
]);

/** MIME 파라미터 한 개 — `token=token` 또는 `token="quoted-safe"`만 허용한다. */
const MIME_PARAM_PATTERN = /^[A-Za-z0-9!#$&^_.+-]+=(?:[A-Za-z0-9!#$&^_.+-]+|"[A-Za-z0-9 !#$&^_.+*/=?@\[\]-]*")$/;

/** `upload_file.timeout_ms`(파일 선택기 대기 상한) 기본·허용 범위. */
export const DEFAULT_UPLOAD_TIMEOUT_MS = 15_000;
export const MIN_UPLOAD_TIMEOUT_MS = 1_000;
export const MAX_UPLOAD_TIMEOUT_MS = 30_000;

/** `file_id`는 16바이트 랜덤의 소문자 16진수 32자리 — 추측 불가. */
export const FILE_ID_PATTERN = /^[a-f0-9]{32}$/;

/** 임시 파일 키 TTL(초). 기본 600초(10분), 60~600초로 클램프한다. */
export const DEFAULT_FILE_TTL_SECONDS = 600;
export const MIN_FILE_TTL_SECONDS = 60;
export const MAX_FILE_TTL_SECONDS = 600;

const FILENAME_RESERVED = /[<>:"|?*]/;

function isPlainObject(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

/**
 * 제어문자(`\u0000-\u001F`, `\u007F`)나 짝이 맞지 않는 UTF-16 서로게이트가 있는지 본다.
 * selector·MIME·명령 filename처럼 "정상 문자열"이어야 하는 값의 거부에 쓴다.
 */
function hasControlOrUnpaired(text: string): boolean {
  for (let i = 0; i < text.length; i += 1) {
    const code = text.charCodeAt(i);
    if (code < 0x20 || code === 0x7f) return true;
    if (code >= 0xd800 && code <= 0xdbff) {
      const next = text.charCodeAt(i + 1);
      if (!(next >= 0xdc00 && next <= 0xdfff)) return true;
      i += 1;
    } else if (code >= 0xdc00 && code <= 0xdfff) {
      return true;
    }
  }
  return false;
}

function uploadBad(error: string, status = 400): UploadParsed<never> {
  return { ok: false, status, error };
}

/** 확장자를 살리면서 이름을 [maxLength]자 안으로 줄인다. */
function truncateFileName(name: string, maxLength: number): string {
  if (name.length <= maxLength) return name;
  const dot = name.lastIndexOf(".");
  const hasShortExtension = dot > 0 && name.length - dot <= 16;
  if (hasShortExtension) {
    const ext = name.slice(dot);
    const keep = Math.max(1, maxLength - ext.length);
    return trimLoneSurrogate(name.slice(0, keep)) + ext;
  }
  return trimLoneSurrogate(name.slice(0, maxLength));
}

/** UTF-16 서로게이트 쌍을 반으로 자르지 않는다. */
function trimLoneSurrogate(text: string): string {
  if (text.length === 0) return text;
  const last = text.charCodeAt(text.length - 1);
  if (last >= 0xd800 && last <= 0xdbff) return text.slice(0, -1);
  return text;
}

/**
 * 파일명 정제 — 경로 탈출·제어문자·예약 문자를 제거해 **안전한 파일 이름 하나**로 만든다.
 *
 * - 문자열이 아니거나 비었거나 `MAX_UPLOAD_FILENAME_LENGTH`를 넘으면 `null`(거부).
 * - `../../etc/passwd` → `passwd`, `..\\..\\evil.txt` → `evil.txt` (마지막 경로 조각만).
 * - 제어문자(`\u0000-\u001F`, `\u007F`)는 지우고, `< > : " | ? *`는 `_`로 바꾼다.
 * - 앞뒤 점·공백을 지워 `.`·`..`·숨김 파일 꼴을 없앤다. 남는 게 없으면 `file`.
 * - `MAX_SANITIZED_FILENAME_LENGTH`(120자)로 줄이되 확장자는 유지한다.
 */
export function sanitizeFileName(raw: unknown): string | null {
  if (typeof raw !== "string") return null;
  const trimmed = raw.trim();
  if (trimmed.length === 0 || trimmed.length > MAX_UPLOAD_FILENAME_LENGTH) return null;

  const base = trimmed.split(/[\\/]/).pop() ?? "";
  let cleaned = "";
  for (const ch of base) {
    const code = ch.codePointAt(0) ?? 0;
    if (code < 0x20 || code === 0x7f) continue;
    cleaned += FILENAME_RESERVED.test(ch) ? "_" : ch;
  }
  cleaned = cleaned.trim().replace(/^\.+/, "").replace(/\.+$/, "").trim();
  if (cleaned.length === 0) cleaned = "file";
  return truncateFileName(cleaned, MAX_SANITIZED_FILENAME_LENGTH);
}

/**
 * MIME 정규화 — 소문자로 맞추고 `; charset=…` 같은 파라미터를 떼어 화이트리스트와 비교한다.
 * 허용 목록에 없거나 형식이 비정상이면 `null`.
 *
 * v0.8.1 강화: `image/png, text/html` 같은 혼합 MIME·제어문자(CR/LF 등)·짝 없는 서로게이트·
 * 빈/형식 오류 파라미터(`image/png;`, `image/png; charset`)·과도하게 긴 원문(128자 초과)을 거부한다.
 */
export function normalizeUploadMime(raw: unknown): string | null {
  if (typeof raw !== "string") return null;
  if (raw.length === 0 || raw.length > MAX_UPLOAD_MIME_LENGTH) return null;
  if (hasControlOrUnpaired(raw)) return null;
  const parts = raw.split(";");
  const base = parts[0].trim().toLowerCase();
  if (!(ALLOWED_UPLOAD_MIME_TYPES as readonly string[]).includes(base)) return null;
  for (const part of parts.slice(1)) {
    if (!MIME_PARAM_PATTERN.test(part.trim())) return null;
  }
  return base;
}

/**
 * 표준 base64 문자 집합 검사 — 큰 문자열(최대 5.6MB)에서 정규식 역추적·스택 초과를 피하려고
 * 코드 포인트를 한 번 훑는다(O(n)). '='는 끝의 패딩 1~2자만 허용한다.
 */
function isStandardBase64(data: string, padding: number): boolean {
  const end = data.length - padding;
  for (let i = 0; i < end; i += 1) {
    const code = data.charCodeAt(i);
    const valid =
      (code >= 65 && code <= 90) || // A-Z
      (code >= 97 && code <= 122) || // a-z
      (code >= 48 && code <= 57) || // 0-9
      code === 43 || // +
      code === 47; // /
    if (!valid) return false;
  }
  for (let i = end; i < data.length; i += 1) {
    if (data.charCodeAt(i) !== 61) return false; // =
  }
  return true;
}

/**
 * 표준 base64 문자열의 디코드 크기(바이트). 형식이 틀리거나 상한을 넘으면 `null`.
 * (전체 디코드를 하지 않고 길이·패딩·문자 집합만으로 크기를 먼저 계산한다.)
 */
export function base64DecodedSize(data: string): number | null {
  if (data.length === 0 || data.length % 4 !== 0) return null;
  if (data.length > MAX_UPLOAD_BASE64_CHARS) return null;
  let padding = 0;
  if (data.endsWith("==")) padding = 2;
  else if (data.endsWith("=")) padding = 1;
  if (!isStandardBase64(data, padding)) return null;
  const size = (data.length / 4) * 3 - padding;
  if (size > MAX_UPLOAD_FILE_BYTES) return null;
  return size;
}

export interface UploadInput {
  filename: string;
  mime: string;
  size: number;
  data: string;
}

/**
 * `POST /upload` 본문 검증: `{ filename, mime, data(base64) }`.
 * 성공하면 정제된 filename·정규화된 mime·계산된 size(바이트)를 돌려준다.
 */
export function parseUploadInput(body: unknown): UploadParsed<UploadInput> {
  if (!isPlainObject(body)) return uploadBad("요청 본문이 JSON 객체가 아닙니다");

  const filename = sanitizeFileName(body.filename);
  if (filename === null) {
    return uploadBad(`filename은 1~${MAX_UPLOAD_FILENAME_LENGTH}자 문자열이어야 합니다`);
  }

  const mime = normalizeUploadMime(body.mime);
  if (mime === null) {
    return uploadBad(`mime은 ${ALLOWED_UPLOAD_MIME_TYPES.join(", ")} 중 하나여야 합니다`);
  }

  const data = body.data;
  if (typeof data !== "string" || data.length === 0) {
    return uploadBad("data(base64 문자열)가 필요합니다");
  }
  if (data.length > MAX_UPLOAD_BASE64_CHARS) {
    return uploadBad(`파일이 너무 큽니다(최대 ${MAX_UPLOAD_FILE_BYTES} bytes)`, 413);
  }
  const size = base64DecodedSize(data);
  if (size === null) {
    // 길이는 상한 안인데 형식이 틀렸거나, 4MiB를 넘기는 base64일 수 있다.
    const approx = Math.floor((data.length / 4) * 3);
    if (approx > MAX_UPLOAD_FILE_BYTES) {
      return uploadBad(`파일이 너무 큽니다(최대 ${MAX_UPLOAD_FILE_BYTES} bytes)`, 413);
    }
    return uploadBad("data가 올바른 base64 문자열이 아닙니다");
  }
  if (size <= 0) return uploadBad("빈 파일은 업로드할 수 없습니다");

  return { ok: true, value: { filename, mime, size, data } };
}

/**
 * `upload_file`·`set_file_input` 명령 인자 검증(Worker 쪽 1차 검사 — 앱도 같은 규칙으로 한 번 더 본다).
 * 인자: `{ file_id, filename, mime, selector?, timeout_ms?, size? }` (timeout_ms는 `timeoutMs` 별칭 허용).
 *
 * v0.8.1 강화:
 * - 허용되지 않은 키(특히 파일 본문 `data`) 거부 — 본문은 `POST /upload`로만 옮긴다(큐 비대화 방지).
 * - `file_id`: 32자리 소문자 16진수만(대문자·공백·길이 오류 거부).
 * - `filename`: 제어문자·짝 없는 서로게이트·빈 값·255자 초과·비문자열 거부.
 * - `mime`: 화이트리스트 밖·혼합 MIME·제어문자·잘못된 파라미터·128자 초과 거부.
 * - `selector`: 빈 값·비문자열·2,000자 초과·제어문자·짝 없는 서로게이트 거부.
 * - `size`(선택): 1~4MiB 정수만 허용(범위 밖·소수·문자열 거부).
 * - `timeout_ms`·`timeoutMs`: 1,000~30,000 정수, 둘 다 있으면 같은 값이어야 한다.
 */
export function validateUploadCommandArgs(args: Record<string, unknown>): string | null {
  if (!isPlainObject(args)) return "upload_file의 args는 JSON 객체여야 합니다";

  if (args.data !== undefined) {
    return "upload_file 인자에는 파일 본문(data)을 넣을 수 없습니다 — POST /upload로 먼저 올리세요";
  }
  for (const key of Object.keys(args)) {
    if (!UPLOAD_COMMAND_ARG_KEYS.has(key)) {
      return `upload_file에는 허용되지 않은 인자가 있습니다: ${key}`;
    }
  }

  const fileId = args.file_id;
  if (typeof fileId !== "string" || !FILE_ID_PATTERN.test(fileId)) {
    return "upload_file의 file_id는 32자리 소문자 16진수여야 합니다";
  }

  const filename = args.filename;
  if (typeof filename !== "string") {
    return `upload_file의 filename은 1~${MAX_UPLOAD_FILENAME_LENGTH}자 문자열이어야 합니다`;
  }
  if (hasControlOrUnpaired(filename)) {
    return "upload_file의 filename에는 제어문자나 잘못된 유니코드를 넣을 수 없습니다";
  }
  if (sanitizeFileName(filename) === null) {
    return `upload_file의 filename은 1~${MAX_UPLOAD_FILENAME_LENGTH}자 문자열이어야 합니다`;
  }

  if (normalizeUploadMime(args.mime) === null) {
    return `upload_file의 mime은 ${ALLOWED_UPLOAD_MIME_TYPES.join(", ")} 중 하나여야 합니다`;
  }

  if (args.selector !== undefined) {
    if (typeof args.selector !== "string" || args.selector.trim().length === 0) {
      return "upload_file의 selector는 비어 있지 않은 문자열이어야 합니다";
    }
    if (args.selector.length > MAX_UPLOAD_SELECTOR_LENGTH) return "selector가 너무 깁니다";
    if (hasControlOrUnpaired(args.selector)) {
      return "upload_file의 selector에는 제어문자나 잘못된 유니코드를 넣을 수 없습니다";
    }
  }

  if (args.size !== undefined) {
    const size = args.size;
    if (typeof size !== "number" || !Number.isInteger(size) || size <= 0 || size > MAX_UPLOAD_FILE_BYTES) {
      return `upload_file의 size는 1~${MAX_UPLOAD_FILE_BYTES} 사이의 정수(bytes)여야 합니다`;
    }
  }

  for (const key of ["timeout_ms", "timeoutMs"] as const) {
    const raw = args[key];
    if (raw === undefined) continue;
    if (
      typeof raw !== "number" ||
      !Number.isInteger(raw) ||
      raw < MIN_UPLOAD_TIMEOUT_MS ||
      raw > MAX_UPLOAD_TIMEOUT_MS
    ) {
      return `upload_file의 ${key}는 ${MIN_UPLOAD_TIMEOUT_MS}~${MAX_UPLOAD_TIMEOUT_MS} 사이의 정수(ms)여야 합니다`;
    }
  }
  if (
    args.timeout_ms !== undefined &&
    args.timeoutMs !== undefined &&
    args.timeout_ms !== args.timeoutMs
  ) {
    return "upload_file의 timeout_ms와 timeoutMs가 서로 다릅니다 — 하나만 보내세요";
  }
  return null;
}

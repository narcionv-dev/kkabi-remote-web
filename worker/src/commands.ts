/**
 * 명령·결과 JSON의 형식 검증.
 *
 * 앱(② 폴링 클라이언트)과 이 Worker가 함께 쓰는 계약은 README의 "명령 API" 표와 같다.
 *   명령: { id, cmd, args, at }   결과: { id, cmd, ok, data, error, at }
 * 잘못된 요청은 저장하지 않고 400으로 돌려 이유를 알려 준다.
 */

import { validateUploadCommandArgs } from "./upload.ts";

export const ALLOWED_COMMANDS = [
  "open",
  "click",
  "tap_selector",
  "type",
  "scroll",
  "eval",
  "state",
  "screenshot",
  "sleep",
  "wake",
  "standby",
  "resume",
  "oled",
  "batch",
  "light_mode",
  "torrent_add",
  "torrent_status",
  "torrent_pause",
  "torrent_resume",
  "torrent_remove",
  // v0.8.0 — 원격 파일 업로드(파일은 POST /upload → file:<id> 임시 키, 명령에는 file_id만)
  "upload_file",
  "set_file_input",
] as const;

export type CommandName = (typeof ALLOWED_COMMANDS)[number];

/** 웹 조작 명령. 브라우저 안에서만 동작한다. */
export const WEB_COMMANDS: readonly CommandName[] = ["open", "click", "tap_selector", "type", "scroll", "eval", "screenshot"];

/**
 * 전원·폴링 제어 명령(v0.4.0).
 *
 * `sleep`은 서비스를 끄지 않는다 — 화면 꺼짐 방지만 놓고 저빈도(30초) 폴링으로 들어가
 * 외부에서 `wake`를 계속 받을 수 있다. 완전 정지는 알림의 "중지"(ACTION_STOP)뿐이다.
 */
export const POWER_COMMANDS: readonly CommandName[] = ["sleep", "wake", "standby", "resume", "oled"];

/**
 * `batch` 한 번으로 묶어 보낼 수 있는 스텝 종류(v0.6.0).
 *
 * `batch`(중첩)와 토렌트 5종은 넣지 않는다 — 토렌트는 비동기 핸들·정책 확인이 얽혀 있고, 중첩 배치는
 * 결과 배열이 중첩돼 소비자(원격)가 다루기 어렵다. `wait`는 앱이 지정한 ms만큼 기다리는 스텝이다.
 */
export const BATCH_STEP_COMMANDS = [
  "open",
  "wait",
  "click",
  "tap_selector",
  "type",
  "scroll",
  "eval",
  "state",
  "screenshot",
  "sleep",
  "wake",
  "standby",
  "resume",
  "oled",
  "light_mode",
] as const;

/** 한 batch에 넣을 수 있는 스텝 수 상한. */
export const MAX_BATCH_STEPS = 30;
/** batch 전체 타임아웃 상한(ms). 앱도 같은 값으로 클램프한다. */
export const MAX_BATCH_TIMEOUT_MS = 30_000;
export const DEFAULT_BATCH_TIMEOUT_MS = 30_000;
/** v0.7.1 — batch 스텝 하나가 일시 실패했을 때 다시 시도할 수 있는 최대 횟수. */
export const MAX_STEP_RETRIES = 3;
/** v0.7.1 — 스텝 재시도 전 대기 상한(ms). */
export const MAX_STEP_RETRY_DELAY_MS = 5_000;

/**
 * PR-T2 — `batch` 토큰 절약 옵트인 인자(모두 선택 불리언, 기본 false).
 *
 * - `screenshotOnErrorOnly`: batch 안 `screenshot` 스텝을 **앞선 스텝이 실패했을 때만** 실제 촬영·인코딩한다.
 *   아직 실패가 없으면 촬영/base64 없이 `{ skipped: true, reason: "screenshotOnErrorOnly" }` 메타만 남긴다.
 * - `summary` / `compact`: batch 결과 `data` 를 스텝별 원본 `value` 대신 짧은 요약
 *   `{ ok, stepCount, passedCount, failedCount, failedStepIndex, summary, steps[] }` 으로 압축한다.
 *   Worker 는 실행하지 않고 검증만 하며, 실제 실행·압축은 Android `WebCommandRunner.batch()` 가 한다.
 */
export const BATCH_TOKEN_SAVER_FIELDS = ["screenshotOnErrorOnly", "summary", "compact"] as const;
export type BatchTokenSaverField = (typeof BATCH_TOKEN_SAVER_FIELDS)[number];

export interface BatchTokenSaverOptions {
  screenshotOnErrorOnly: boolean;
  summary: boolean;
  compact: boolean;
}

/** `batch` args 의 PR-T2 옵트인 불리언 3종을 읽는다(미지정 → false). 타입 검증은 validateBatchArgs 가 한다. */
export function parseBatchTokenSaverOptions(args: Record<string, unknown>): BatchTokenSaverOptions {
  return {
    screenshotOnErrorOnly: args.screenshotOnErrorOnly === true,
    summary: args.summary === true,
    compact: args.compact === true,
  };
}

/**
 * 원격 토렌트 명령(v0.5.0 PR A — 프로토콜·검증 계약).
 *
 * PR A는 명령 계약(검증·큐 저장)만 넣는다. 실제 다운로드 실행은 PR B의 앱 `TorrentManager`가 맡는다.
 * 구 앱(≤0.4.1)은 모르는 명령을 실패 결과(`허용되지 않은 명령입니다`)로 돌려주므로 새 Worker를 먼저 배포해도 안전하다.
 */
export const TORRENT_COMMANDS: readonly CommandName[] = [
  "torrent_add",
  "torrent_status",
  "torrent_pause",
  "torrent_resume",
  "torrent_remove",
];

/**
 * 원격 파일 업로드 명령(v0.8.0) — `upload_file`이 본명이고 `set_file_input`은 같은 동작의 별칭이다.
 * `batch` 스텝으로는 넣지 않는다(파일 선택기 콜백을 기다리는 대화형 명령이라 순차 스텝에 맞지 않음).
 */
export const UPLOAD_FILE_COMMANDS: readonly CommandName[] = ["upload_file", "set_file_input"];

/** 마그넷 URI 상한(문자). */
export const MAX_MAGNET_URI_LENGTH = 4_096;
/** HTTPS `.torrent` URL 상한(문자). */
export const MAX_TORRENT_URL_LENGTH = 2_048;
/** 표시용 이름 상한(문자). */
export const MAX_TORRENT_NAME_LENGTH = 120;
/** 작업 id는 정보 해시(infohash) 앞 12자리 소문자 16진수. */
export const TORRENT_ID_PATTERN = /^[a-f0-9]{12}$/;

/** 명령 id는 앱의 중복 실행 방지 키로도 쓰이므로 문자 집합을 좁혀 둔다. */
export const ID_PATTERN = /^[A-Za-z0-9_-]{1,64}$/;

export interface RelayCommand {
  id: string;
  cmd: CommandName;
  args: Record<string, unknown>;
  at: number;
  /**
   * v0.7.0 (선택) — 클라이언트가 명령을 만든 시각(epoch ms). 있으면 그대로 보존한다.
   * 서버 수신 시각 `at`, Worker가 건낸 시각 `pickedUpAt`(응답에 추가)과 함께
   * 대기·실행·네트워크 지연을 한 번의 조회로 나눠 볼 수 있다.
   */
  issuedAt?: number;
  /**
   * v0.7.0 (선택) — 이 시각(epoch ms)이 지나면 Worker가 건너뛰고(EXPIRED) 기기에 넘기지 않는다.
   * 명령 TTL(`at` + `COMMAND_TTL_SECONDS`)과 별개로 "이번 시도는 이때까지만" 같은 상한을 둘 때 쓴다.
   * 없는 기존 항목·요청은 그대로 동작한다(하위호환).
   */
  expiresAt?: number;
  /**
   * v0.7.0 (선택) — 전달 시도 횟수(정보용, 1~100). Worker는 값을 보존해 그대로 돌려줄 뿐
   * 재시도 자체를 만들지는 않는다(기존 앱은 이 필드를 몰라도 무시한다).
   */
  attempt?: number;
}

export interface RelayResult {
  id: string;
  cmd: CommandName | null;
  ok: boolean;
  data: unknown;
  error: string | null;
  at: number;
  /** v0.7.0 (선택) — 앱이 결과에 실어 보낸 타임라인. 있으면 숫자 그대로 보존한다. */
  issuedAt?: number;
  pickedUpAt?: number;
  executedAt?: number;
  reportedAt?: number;
  /**
   * v0.7.1 (선택) — 같은 commandId가 재배달돼 앱이 **다시 실행하지 않고 기존 결과를 재전송**한 것.
   * `true`일 때만 싣는다(기존 결과와 같은 내용 — 결과 해시 비교에서는 제외한다).
   */
  duplicate?: boolean;
  /**
   * v0.7.1 (선택) — `batch` 완료 상태머신 요약(P0). 기존 `data`(스텝 배열) 계약은 그대로 두고
   * 최상위 선택 필드로만 더한다. 모르는 소비자는 무시하면 된다.
   */
  batch?: BatchSummary;
}

/** `batch` 완료 상태머신 상태(v0.7.1 P0) — `app`의 BatchState와 같은 문자열. */
export const BATCH_STATUS_VALUES = [
  "IDLE",
  "RUNNING",
  "VERIFYING",
  "COMPLETED",
  "COMPLETED_WITH_ERRORS",
  "FAILED",
  "PAUSED",
  "RESUMING",
  "OLED_ON",
] as const;
export type BatchStatus = (typeof BATCH_STATUS_VALUES)[number];

/** `batch` 결과 요약 — counts는 0 이상 정수, 시각은 epoch ms. */
export interface BatchSummary {
  batchId?: string;
  status: BatchStatus;
  expectedCount: number;
  completedCount: number;
  failedCount: number;
  skippedCount: number;
  startedAt: number;
  completedAt: number;
  oledRequested: boolean;
}

/** 결과에 보존하는 v0.7.0 선택 타임스탬프 필드 이름. */
export const RESULT_TIMESTAMP_FIELDS = ["issuedAt", "pickedUpAt", "executedAt", "reportedAt"] as const;

export type Parsed<T> = { ok: true; value: T } | { ok: false; status: number; error: string };

export function isCommandName(value: unknown): value is CommandName {
  return typeof value === "string" && (ALLOWED_COMMANDS as readonly string[]).includes(value);
}

function isPlainObject(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function bad(error: string, status = 400): Parsed<never> {
  return { ok: false, status, error };
}

/**
 * `POST /cmd` 본문을 검증한다. `id`가 없으면 서버가 만든다(uuid).
 * 명령별 인자도 여기서 확인한다 — 앱이 곧바로 실행할 수 있는 형태만 큐에 넣는다.
 */
export function parseCommandInput(body: unknown, now: number): Parsed<RelayCommand> {
  if (!isPlainObject(body)) return bad("요청 본문이 JSON 객체가 아닙니다");

  const cmd = body.cmd ?? body.command;
  if (!isCommandName(cmd)) {
    return bad(`허용되지 않은 명령입니다 (${ALLOWED_COMMANDS.join(", ")})`);
  }

  // v0.7.0 — `commandId` 별칭 허용(하위호환: 기존 `id`가 있으면 그대로 우선).
  const rawId = body.id ?? body.commandId ?? crypto.randomUUID();
  if (typeof rawId !== "string" || !ID_PATTERN.test(rawId)) {
    return bad("id는 영문·숫자·-·_ 1~64자여야 합니다");
  }

  const rawArgs = body.args ?? {};
  if (!isPlainObject(rawArgs)) return bad("args는 JSON 객체여야 합니다");

  const argError = validateArgs(cmd, rawArgs);
  if (argError) return bad(argError);

  // v0.7.0 (선택) — 발급 시각·만료 시각·시도 횟수. 없으면 기존과 같은 모양 그대로 둔다.
  let issuedAt: number | undefined;
  if (body.issuedAt !== undefined) {
    if (typeof body.issuedAt !== "number" || !Number.isFinite(body.issuedAt) || body.issuedAt < 0) {
      return bad("issuedAt은 0 이상의 epoch ms 숫자여야 합니다");
    }
    issuedAt = body.issuedAt;
  }
  let expiresAt: number | undefined;
  if (body.expiresAt !== undefined) {
    if (typeof body.expiresAt !== "number" || !Number.isFinite(body.expiresAt)) {
      return bad("expiresAt은 epoch ms 숫자여야 합니다");
    }
    if (body.expiresAt <= now) return bad("expiresAt은 현재 시각보다 뒤여야 합니다");
    expiresAt = body.expiresAt;
  }
  let attempt: number | undefined;
  if (body.attempt !== undefined) {
    if (typeof body.attempt !== "number" || !Number.isInteger(body.attempt) || body.attempt < 1 || body.attempt > 100) {
      return bad("attempt는 1~100 사이의 정수여야 합니다");
    }
    attempt = body.attempt;
  }

  const value: RelayCommand = { id: rawId, cmd, args: rawArgs, at: now };
  if (issuedAt !== undefined) value.issuedAt = issuedAt;
  if (expiresAt !== undefined) value.expiresAt = expiresAt;
  if (attempt !== undefined) value.attempt = attempt;
  return { ok: true, value };
}

// ---- v0.7.0 선택적 기기 상태(process·poll·webview·screen) ------------------
//
// 앱이 `/next`(쿼리 또는 `X-Relay-*` 헤더)나 `/result`(본문 최상위 필드 또는 헤더)에
// 실어 보내면 Worker가 그대로 저장·반환한다. 보내지 않는 기존 앱(v0.6.0 이하)은
// 모두 "UNKNOWN"으로 보이며 계약은 100% 그대로다. 값은 정해진 열거형만 받는다.

export const RELAY_PROCESS_VALUES = ["RUNNING", "STOPPED", "UNKNOWN"] as const;
export const RELAY_POLL_VALUES = ["ACTIVE", "IDLE", "STALLED", "UNKNOWN"] as const;
export const RELAY_WEBVIEW_VALUES = ["READY", "LOADING", "HUNG", "UNKNOWN"] as const;
export const RELAY_SCREEN_VALUES = ["VISIBLE", "BLACK_OVERLAY", "OFF", "UNKNOWN"] as const;

export type RelayProcess = (typeof RELAY_PROCESS_VALUES)[number];
export type RelayPoll = (typeof RELAY_POLL_VALUES)[number];
export type RelayWebview = (typeof RELAY_WEBVIEW_VALUES)[number];
export type RelayScreen = (typeof RELAY_SCREEN_VALUES)[number];

export interface DeviceStatus {
  process: RelayProcess;
  poll: RelayPoll;
  webview: RelayWebview;
  screen: RelayScreen;
}

export const UNKNOWN_DEVICE_STATUS: Readonly<DeviceStatus> = Object.freeze({
  process: "UNKNOWN",
  poll: "UNKNOWN",
  webview: "UNKNOWN",
  screen: "UNKNOWN",
});

function pickEnum<T extends string>(value: unknown, allowed: readonly T[]): T | undefined {
  if (typeof value !== "string") return undefined;
  const normalized = value.trim().toUpperCase().replace(/[\s-]+/g, "_");
  return (allowed as readonly string[]).includes(normalized) ? (normalized as T) : undefined;
}

/**
 * 기기 상태 값에서 아는 필드만 골라 정규화한다(모르는 값·타입은 버린다).
 * 반환값은 Partial — 보내지 않은 필드는 기존에 기억하던 값이 유지된다.
 */
export function sanitizeDeviceStatus(raw: unknown): Partial<DeviceStatus> {
  if (!isPlainObject(raw)) return {};
  const out: Partial<DeviceStatus> = {};
  const process = pickEnum(raw.process, RELAY_PROCESS_VALUES);
  if (process !== undefined) out.process = process;
  const poll = pickEnum(raw.poll, RELAY_POLL_VALUES);
  if (poll !== undefined) out.poll = poll;
  const webview = pickEnum(raw.webview, RELAY_WEBVIEW_VALUES);
  if (webview !== undefined) out.webview = webview;
  const screen = pickEnum(raw.screen, RELAY_SCREEN_VALUES);
  if (screen !== undefined) out.screen = screen;
  return out;
}

// ---- v0.7.0 선택적 모드 힌트 -----------------------------------------------

/** `/status`의 `mode` — 앱이 신고하거나 Worker가 폴링 간격으로 추정한 마지막 모드. */
export type RelayMode = "active" | "idle";

/**
 * 앱이 `/next?mode=` 또는 `X-Relay-Mode` 헤더로 알려 준 모드 힌트.
 * `active` → active, `idle`·`standby` → idle. 그 밖의 값은 무시(null).
 */
export function parseModeHint(value: unknown): RelayMode | null {
  if (typeof value !== "string") return null;
  const normalized = value.trim().toLowerCase();
  if (normalized === "active") return "active";
  if (normalized === "idle" || normalized === "standby") return "idle";
  return null;
}

/** 명령별 필수 인자. 앱도 같은 규칙으로 한 번 더 확인한다. */
/** `type`으로 넣을 수 있는 글자 수 상한. 폼 한 칸을 넘는 값은 거부한다. */
export const MAX_TYPE_TEXT_LENGTH = 10_000;
/** 스크롤 좌표 상한(px). 오타로 만든 거대한 값이 WebView를 붙잡지 않게 한다. */
export const MAX_SCROLL_COORDINATE = 1_000_000;
const SCROLL_BEHAVIORS = ["instant", "smooth", "auto"] as const;

/** 마그넷·URL에 들어가면 안 되는 공백·제어문자. */
const TORRENT_BAD_CHARS = /[\s\u0000-\u001F\u007F]/;
/** v1 정보 해시: `urn:btih:` 뒤 40자리 hex 또는 32자리 base32. */
const MAGNET_XT_BTIH = /^urn:btih:(?:[0-9a-f]{40}|[a-z2-7]{32})$/i;
/** v2 정보 해시: `urn:btmh:1220` + 64자리 hex(multihash 1220 = sha2-256). */
const MAGNET_XT_BTMH = /^urn:btmh:1220[0-9a-f]{64}$/i;

function isNonEmptyString(value: unknown): value is string {
  return typeof value === "string" && value.trim().length > 0;
}

function isCoordinate(value: unknown): boolean {
  return typeof value === "number" && Number.isFinite(value) && value >= 0 && value <= MAX_SCROLL_COORDINATE;
}

/** 마그넷 query에서 `xt`(또는 `xt.1` 등)가 v1 hex·v1 base32·v2 hex 해시를 담고 있는지 본다. */
function hasValidMagnetXt(uri: string): boolean {
  const queryStart = uri.indexOf("?");
  if (queryStart < 0) return false;
  for (const part of uri.slice(queryStart + 1).split("&")) {
    const eq = part.indexOf("=");
    if (eq <= 0) continue;
    const key = part.slice(0, eq).toLowerCase();
    if (key !== "xt" && !key.startsWith("xt.")) continue;
    let value = part.slice(eq + 1);
    try {
      value = decodeURIComponent(value);
    } catch {
      // 잘못된 % 인코딩은 원문 그대로 검사해 거부한다.
    }
    if (MAGNET_XT_BTIH.test(value) || MAGNET_XT_BTMH.test(value)) return true;
  }
  return false;
}

/**
 * `torrent_add.uri` 검증 — 앱(`TorrentPolicy.checkSource`)과 같은 규칙이다.
 *
 * - 마그넷: 4096자 이하, 공백·제어문자 불가, `magnet:?`로 시작, v1(hex 40/base32 32) 또는
 *   v2(`urn:btmh:1220` + hex 64) `xt` 해시 필수
 * - `.torrent` URL: 2048자 이하, `https://`만, URL 파싱 성공, userinfo 없음, 경로가 `.torrent`로 끝남
 *
 * 통과하면 null, 아니면 사람이 읽을 한국어 이유.
 */
export function validateTorrentUri(uri: unknown): string | null {
  if (typeof uri !== "string" || uri.length === 0) {
    return "torrent_add에는 uri 문자열이 필요합니다";
  }

  if (/^magnet:/i.test(uri)) {
    if (uri.length > MAX_MAGNET_URI_LENGTH) {
      return `마그넷 주소가 너무 깁니다(최대 ${MAX_MAGNET_URI_LENGTH}자)`;
    }
    if (TORRENT_BAD_CHARS.test(uri)) return "마그넷 주소에는 공백·제어문자를 넣을 수 없습니다";
    if (!/^magnet:\?/i.test(uri)) return "마그넷 주소는 magnet:? 로 시작해야 합니다";
    if (!hasValidMagnetXt(uri)) {
      return "마그넷 주소에는 xt=urn:btih(40 hex 또는 32 base32) 또는 xt=urn:btmh:1220(64 hex) 정보 해시가 필요합니다";
    }
    return null;
  }

  if (uri.length > MAX_TORRENT_URL_LENGTH) {
    return `torrent URL이 너무 깁니다(최대 ${MAX_TORRENT_URL_LENGTH}자)`;
  }
  if (TORRENT_BAD_CHARS.test(uri)) return "torrent URL에는 공백·제어문자를 넣을 수 없습니다";
  if (!/^https:\/\//i.test(uri)) return "torrent URL은 https:// 로 시작해야 합니다";

  let parsed: URL;
  try {
    parsed = new URL(uri);
  } catch {
    return "torrent URL 형식이 올바르지 않습니다";
  }
  if (parsed.protocol !== "https:") return "torrent URL은 https:// 로 시작해야 합니다";
  if (parsed.username !== "" || parsed.password !== "") {
    return "torrent URL에 사용자 정보(username/password)를 넣을 수 없습니다";
  }
  if (parsed.hostname.length === 0) return "torrent URL에 호스트가 필요합니다";
  if (!parsed.pathname.toLowerCase().endsWith(".torrent")) {
    return "torrent URL의 경로는 .torrent로 끝나야 합니다";
  }
  return null;
}

/**
 * `batch` 인자 검증 — 스텝 배열·상한·스텝별 인자를 여기서 한 번 더 확인한다.
 *
 * 스텝 모양(둘 다 허용):
 *   { "type": "open", "url": "https://…" }              (평평한 인자)
 *   { "type": "click", "args": { "selector": "#a" } }  (args 객체)
 * 결과의 `index`는 0부터 시작하는 `steps` 배열 위치다.
 */
export function validateBatchArgs(args: Record<string, unknown>): string | null {
  const steps = args.steps;
  if (!Array.isArray(steps) || steps.length === 0) {
    return "batch에는 steps 배열(1개 이상)이 필요합니다";
  }
  if (steps.length > MAX_BATCH_STEPS) {
    return `batch의 steps는 최대 ${MAX_BATCH_STEPS}개입니다`;
  }
  if (args.stopOnError !== undefined && typeof args.stopOnError !== "boolean") {
    return "batch의 stopOnError는 true/false여야 합니다";
  }
  if (
    args.timeoutMs !== undefined &&
    (typeof args.timeoutMs !== "number" || !Number.isFinite(args.timeoutMs) || args.timeoutMs <= 0)
  ) {
    return "batch의 timeoutMs는 양수여야 합니다";
  }
  // v0.7.1 — 완료 검증 뒤 자동 oled 전환 여부(기본 true)와 실패 항목이 있어도 COMPLETED_WITH_ERRORS에서
  // 자동 전환할지(기본 false). 둘 다 있으면 불리언만 받는다.
  if (args.autoOled !== undefined && typeof args.autoOled !== "boolean") {
    return "batch의 autoOled는 true/false여야 합니다";
  }
  if (args.autoOledOnErrors !== undefined && typeof args.autoOledOnErrors !== "boolean") {
    return "batch의 autoOledOnErrors는 true/false여야 합니다";
  }
  // PR-T2 — 토큰 절약 옵트인 불리언 3종(미지정 = 기존 동작 그대로). 잘못된 타입만 거부한다.
  for (const field of BATCH_TOKEN_SAVER_FIELDS) {
    if (args[field] !== undefined && typeof args[field] !== "boolean") {
      return `batch의 ${field}는 true/false여야 합니다`;
    }
  }

  for (let index = 0; index < steps.length; index += 1) {
    const error = validateBatchStep(steps[index], index);
    if (error) return error;
  }
  return null;
}

function stepArgsOf(raw: Record<string, unknown>): Record<string, unknown> {
  const merged: Record<string, unknown> = {};
  for (const [key, value] of Object.entries(raw)) {
    if (key === "type" || key === "cmd" || key === "args") continue;
    merged[key] = value;
  }
  if (raw.args !== undefined) {
    // 검증 단계에서 args가 객체인지 먼저 확인한다.
    const nested = raw.args as Record<string, unknown>;
    for (const [key, value] of Object.entries(nested)) merged[key] = value;
  }
  return merged;
}

export function validateBatchStep(raw: unknown, index: number): string | null {
  const label = `batch steps[${index}]`;
  if (!isPlainObject(raw)) return `${label}는 JSON 객체여야 합니다`;

  const rawType = raw.type ?? raw.cmd;
  if (typeof rawType !== "string" || !(BATCH_STEP_COMMANDS as readonly string[]).includes(rawType)) {
    return `${label}의 type이 올바르지 않습니다 (${BATCH_STEP_COMMANDS.join(", ")})`;
  }
  if (raw.args !== undefined && !isPlainObject(raw.args)) {
    return `${label}.args는 JSON 객체여야 합니다`;
  }

  const stepArgs = stepArgsOf(raw);
  // v0.7.1 — 스텝 선택 옵션: skipIf(이미 완료된 요소면 건너뜀) · retries(일시 실패 재시도 0~3) · retryDelayMs(0~5000).
  if (stepArgs.skipIf !== undefined) {
    if (typeof stepArgs.skipIf !== "string" || stepArgs.skipIf.trim().length === 0) {
      return `${label}의 skipIf는 비어 있지 않은 selector 문자열이어야 합니다`;
    }
    if (stepArgs.skipIf.length > 2_000) return `${label}의 skipIf가 너무 깁니다`;
  }
  if (stepArgs.retries !== undefined) {
    if (typeof stepArgs.retries !== "number" || !Number.isInteger(stepArgs.retries) || stepArgs.retries < 0 || stepArgs.retries > MAX_STEP_RETRIES) {
      return `${label}의 retries는 0~${MAX_STEP_RETRIES} 사이의 정수여야 합니다`;
    }
  }
  if (stepArgs.retryDelayMs !== undefined) {
    if (
      typeof stepArgs.retryDelayMs !== "number" ||
      !Number.isFinite(stepArgs.retryDelayMs) ||
      stepArgs.retryDelayMs < 0 ||
      stepArgs.retryDelayMs > MAX_STEP_RETRY_DELAY_MS
    ) {
      return `${label}의 retryDelayMs는 0~${MAX_STEP_RETRY_DELAY_MS} 사이의 숫자여야 합니다`;
    }
  }
  if (rawType === "wait") {
    const ms = stepArgs.ms;
    if (typeof ms !== "number" || !Number.isFinite(ms) || ms < 0 || ms > MAX_BATCH_TIMEOUT_MS) {
      return `${label}(wait)의 ms는 0~${MAX_BATCH_TIMEOUT_MS} 사이의 숫자여야 합니다`;
    }
    return null;
  }
  return validateArgs(rawType as CommandName, stepArgs);
}

/** 작업 id — 정보 해시 앞 12자리 소문자 16진수. */
export function isValidTorrentId(value: unknown): value is string {
  return typeof value === "string" && TORRENT_ID_PATTERN.test(value);
}

/** 명령별 필수 인자. 앱도 같은 규칙으로 한 번 더 확인한다. */
export function validateArgs(cmd: CommandName, args: Record<string, unknown>): string | null {
  switch (cmd) {
    case "open": {
      const url = args.url;
      if (typeof url !== "string" || url.trim().length === 0) return "open에는 url 문자열이 필요합니다";
      if (!/^https:\/\//i.test(url.trim())) return "open의 url은 https:// 로 시작해야 합니다";
      return null;
    }
    case "click": {
      const selector = args.selector;
      const hasSelector = isNonEmptyString(selector);
      const hasPoint = typeof args.x === "number" && typeof args.y === "number";
      if (!hasSelector && !hasPoint) return "click에는 selector 또는 x·y 좌표가 필요합니다";
      if (hasSelector && typeof selector === "string" && selector.length > 2_000) return "selector가 너무 깁니다";
      return null;
    }
    case "tap_selector": {
      // v0.7.0 PR A 정합 — 앱 `tap_selector`와 같은 규칙: selector 필수, 선택 좌표는 범위만 확인한다.
      const selector = args.selector;
      if (!isNonEmptyString(selector)) return "tap_selector에는 selector 문자열이 필요합니다";
      if (selector.length > 2_000) return "selector가 너무 깁니다";
      if (args.x !== undefined && !isCoordinate(args.x)) return "tap_selector의 x는 0 이상의 숫자여야 합니다";
      if (args.y !== undefined && !isCoordinate(args.y)) return "tap_selector의 y는 0 이상의 숫자여야 합니다";
      return null;
    }
    case "type": {
      const selector = args.selector;
      if (!isNonEmptyString(selector)) return "type에는 selector 문자열이 필요합니다";
      if (typeof selector === "string" && selector.length > 2_000) return "selector가 너무 깁니다";
      if (typeof args.text !== "string") return "type에는 text 문자열이 필요합니다";
      if ((args.text as string).length > MAX_TYPE_TEXT_LENGTH) {
        return `type의 text는 ${MAX_TYPE_TEXT_LENGTH}자까지 넣을 수 있습니다`;
      }
      if (args.submit !== undefined && typeof args.submit !== "boolean") return "type의 submit은 true/false여야 합니다";
      if (args.clear !== undefined && typeof args.clear !== "boolean") return "type의 clear는 true/false여야 합니다";
      return null;
    }
    case "scroll": {
      const hasSelector = isNonEmptyString(args.selector);
      if (hasSelector && typeof args.selector === "string" && args.selector.length > 2_000) {
        return "selector가 너무 깁니다";
      }
      const hasPoint = args.x !== undefined || args.y !== undefined;
      if (!hasSelector && !hasPoint) return "scroll에는 selector 또는 x·y 좌표가 필요합니다";
      if (hasPoint) {
        if (args.x !== undefined && !isCoordinate(args.x)) return "scroll의 x는 0 이상의 숫자여야 합니다";
        if (args.y !== undefined && !isCoordinate(args.y)) return "scroll의 y는 0 이상의 숫자여야 합니다";
      }
      if (args.behavior !== undefined && !(SCROLL_BEHAVIORS as readonly unknown[]).includes(args.behavior)) {
        return `scroll의 behavior는 ${SCROLL_BEHAVIORS.join("/")} 중 하나여야 합니다`;
      }
      return null;
    }
    case "eval": {
      const js = args.js;
      if (typeof js !== "string" || js.trim().length === 0) return "eval에는 js 문자열이 필요합니다";
      if (js.length > 200_000) return "js가 너무 큽니다";
      return null;
    }
    case "sleep": {
      if (args.standby !== undefined && typeof args.standby !== "boolean") return "sleep의 standby는 true/false여야 합니다";
      return null;
    }
    case "light_mode": {
      if (typeof args.enabled !== "boolean") return "light_mode의 enabled는 true/false여야 합니다";
      return null;
    }
    case "oled": {
      // v0.7.0 PR A 정합 — `enabled`는 선택(기본 true), 있으면 불리언만 받는다.
      if (args.enabled !== undefined && typeof args.enabled !== "boolean") {
        return "oled의 enabled는 true/false여야 합니다";
      }
      return null;
    }
    case "batch": {
      return validateBatchArgs(args);
    }
    case "torrent_add": {
      const uriError = validateTorrentUri(args.uri);
      if (uriError) return uriError;
      if (args.name !== undefined) {
        if (typeof args.name !== "string") return "torrent_add의 name은 문자열이어야 합니다";
        const cleaned = args.name.replace(/[\u0000-\u001F\u007F]/g, "").trim();
        if (cleaned.length < 1 || cleaned.length > MAX_TORRENT_NAME_LENGTH) {
          return `torrent_add의 name은 1~${MAX_TORRENT_NAME_LENGTH}자여야 합니다`;
        }
      }
      return null;
    }
    case "torrent_status": {
      if (args.id !== undefined && !isValidTorrentId(args.id)) {
        return "torrent_status의 id는 12자리 소문자 16진수여야 합니다";
      }
      return null;
    }
    case "torrent_pause":
    case "torrent_resume": {
      if (!isValidTorrentId(args.id)) return `${cmd}에는 12자리 소문자 16진수 id가 필요합니다`;
      return null;
    }
    case "torrent_remove": {
      if (!isValidTorrentId(args.id)) return "torrent_remove에는 12자리 소문자 16진수 id가 필요합니다";
      if (args.deleteFiles !== undefined && typeof args.deleteFiles !== "boolean") {
        return "torrent_remove의 deleteFiles는 true/false여야 합니다";
      }
      return null;
    }
    case "upload_file":
    case "set_file_input":
      // v0.8.0 — 원격 파일 업로드(파일은 POST /upload 로 먼저 올리고, 명령에는 file_id·메타만).
      return validateUploadCommandArgs(args);
    case "state":
    case "screenshot":
    case "wake":
    case "standby":
    case "resume":
      return null;
    default:
      return "허용되지 않은 명령입니다";
  }
}

/**
 * `POST /result` 본문을 검증한다. 앱이 보내는 `{ id, cmd, ok, data, error, at }`.
 * `data`는 자유 형식(문자열·객체·base64 등)이므로 여기서는 크기만 본다.
 */
export function parseResultInput(body: unknown, now: number, maxDataChars = 8_000_000): Parsed<RelayResult> {
  if (!isPlainObject(body)) return bad("요청 본문이 JSON 객체가 아닙니다");

  const id = body.id;
  if (typeof id !== "string" || !ID_PATTERN.test(id)) return bad("id가 올바르지 않습니다");

  if (typeof body.ok !== "boolean") return bad("ok는 true/false여야 합니다");

  const cmd = body.cmd ?? null;
  if (cmd !== null && !isCommandName(cmd)) return bad("cmd가 올바르지 않습니다");

  const data = body.data ?? null;
  const dataLength = JSON.stringify(data)?.length ?? 0;
  if (dataLength > maxDataChars) return bad("data가 너무 큽니다", 413);

  const rawError = body.error ?? null;
  if (rawError !== null && typeof rawError !== "string") return bad("error는 문자열이어야 합니다");

  // v0.7.0 (선택) — 앱이 실어 보낸 타임라인 타임스탬프(숫자만, 없으면 생략).
  const timestamps: Partial<Record<(typeof RESULT_TIMESTAMP_FIELDS)[number], number>> = {};
  for (const field of RESULT_TIMESTAMP_FIELDS) {
    const raw = body[field];
    if (raw === undefined || raw === null) continue;
    if (typeof raw !== "number" || !Number.isFinite(raw) || raw < 0) {
      return bad(`${field}는 0 이상의 epoch ms 숫자여야 합니다`);
    }
    timestamps[field] = raw;
  }

  // v0.7.1 (선택) — 중복 commandId 재전송 표시.
  if (body.duplicate !== undefined && typeof body.duplicate !== "boolean") {
    return bad("duplicate는 true/false여야 합니다");
  }

  // v0.7.1 (선택) — batch 완료 상태 요약.
  let batchSummary: BatchSummary | undefined;
  if (body.batch !== undefined && body.batch !== null) {
    const parsedBatch = sanitizeBatchSummary(body.batch);
    if (!parsedBatch.ok) return parsedBatch;
    batchSummary = parsedBatch.value;
  }

  return {
    ok: true,
    value: {
      id,
      cmd: cmd as CommandName | null,
      ok: body.ok,
      data,
      error: rawError,
      at: now,
      ...timestamps,
      ...(body.duplicate === true ? { duplicate: true } : {}),
      ...(batchSummary !== undefined ? { batch: batchSummary } : {}),
    },
  };
}

/** `POST /result`의 선택 `batch` 요약 검증(0 이상 정수·알려진 상태만). */
export function sanitizeBatchSummary(raw: unknown): Parsed<BatchSummary> {
  if (!isPlainObject(raw)) return bad("batch는 JSON 객체여야 합니다");
  const status = pickEnum(raw.status, BATCH_STATUS_VALUES);
  if (status === undefined) return bad(`batch.status는 ${BATCH_STATUS_VALUES.join(", ")} 중 하나여야 합니다`);
  const counts: Record<"expectedCount" | "completedCount" | "failedCount" | "skippedCount", number> = {
    expectedCount: 0,
    completedCount: 0,
    failedCount: 0,
    skippedCount: 0,
  };
  for (const field of ["expectedCount", "completedCount", "failedCount", "skippedCount"] as const) {
    const value = raw[field];
    if (typeof value !== "number" || !Number.isInteger(value) || value < 0) {
      return bad(`batch.${field}는 0 이상의 정수여야 합니다`);
    }
    counts[field] = value;
  }
  const times: Record<"startedAt" | "completedAt", number> = { startedAt: 0, completedAt: 0 };
  for (const field of ["startedAt", "completedAt"] as const) {
    const value = raw[field];
    if (typeof value !== "number" || !Number.isFinite(value) || value < 0) {
      return bad(`batch.${field}는 0 이상의 epoch ms 숫자여야 합니다`);
    }
    times[field] = value;
  }
  if (typeof raw.oledRequested !== "boolean") return bad("batch.oledRequested는 true/false여야 합니다");
  if (raw.batchId !== undefined && (typeof raw.batchId !== "string" || !ID_PATTERN.test(raw.batchId))) {
    return bad("batch.batchId는 영문·숫자·-·_ 1~64자여야 합니다");
  }
  return {
    ok: true,
    value: {
      ...(typeof raw.batchId === "string" ? { batchId: raw.batchId } : {}),
      status,
      ...counts,
      ...times,
      oledRequested: raw.oledRequested,
    },
  };
}

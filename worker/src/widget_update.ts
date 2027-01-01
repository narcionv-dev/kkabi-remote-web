/**
 * 위젯 원격 업데이트 고정 명령 — `POST /widget/update-apply` · `GET /widget/update-apply/next`.
 *
 * S26 Ultra 홈 화면 위젯의 "1탭 원격 업데이트" 버튼이 호출하는 **고정 명령** 엔드포인트다.
 * 임의 명령·파라미터를 받지 않는다(본문은 빈 본문 또는 `{}` 뿐) — S21 은 이 요청을 받으면
 * 자기 `self_update` 의 안전한 apply 경로(테스트 통과 후에만 재시작, 실패 시 롤백)만 실행한다.
 *
 * - 저장: `RESULTS` KV의 단일 키 `s21_update_apply_request` 하나만 쓴다(기존 `/metrics` 키 등 불변).
 *   - `POST` 성공 시 `{ pending: true, requested_at, cooldown_until }` 를 TTL 300초로 저장한다.
 *   - 쿨다운 60초: 마지막 요청(소비 후 포함)로부터 60초 안의 `POST` 는 429 `cooldown` + `retry_after_sec`.
 *   - `GET .../next` 는 `pending: true` 인 레코드를 **`pending: false` 로 바꿔 쿨다운 타임스탬프만 남기고**
 *     TTL(요청 시각 기준 300초, 최소 60초)을 유지한 채 200으로 돌려준다(at-most-once 소비).
 *     대기 요청이 없으면 204. 소비 뒤에도 남은 쿨다운 안에서는 새 `POST` 가 429 로 막힌다.
 * - 인증: 두 경로 모두 기존 릴레이 토큰(`RELAY_TOKEN`)만 허용한다(무인증·불일치 401).
 *   `METRICS_READ_TOKEN` 같은 읽기 전용 토큰은 쓰지 않는다.
 * - KV 최종 일관성(¬최대 60초) 때문에 방금 쓴 요청이 `GET .../next` 에 잠시 안 보일 수 있다(204).
 *   다음 폴링에서 다시 확인되며, 소비 표시(`pending: false`) 뒤 재조회는 204 이다.
 */

import { isAuthorized } from "./auth.ts";

export const UPDATE_APPLY_KEY = "s21_update_apply_request";
export const UPDATE_APPLY_TTL_SECONDS = 300;
export const UPDATE_APPLY_COOLDOWN_SECONDS = 60;
/** 본문 상한 — 빈 본문 또는 `{}` 만 허용하므로 아주 작다. */
export const MAX_UPDATE_APPLY_BODY_BYTES = 256;

export interface WidgetUpdateEnv {
  RESULTS: KVNamespace;
  RELAY_TOKEN?: string;
}

/** `s21_update_apply_request` KV 값. 쿨다운·대기 여부만 담는다(명령 문자열 없음). */
export interface UpdateApplyRecord {
  pending: boolean;
  requested_at: number;
  cooldown_until: number;
  consumed_at?: number;
}

const JSON_HEADERS: Record<string, string> = {
  "content-type": "application/json; charset=utf-8",
  "cache-control": "no-store",
};

const NO_STORE_HEADERS: Record<string, string> = { "cache-control": "no-store" };

function json(body: unknown, status = 200, extraHeaders: Record<string, string> = {}): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { ...JSON_HEADERS, ...extraHeaders },
  });
}

function unauthorized(): Response {
  return json({ ok: false, error: "unauthorized" }, 401, {
    "www-authenticate": 'Bearer realm="kkabi-remote-web"',
  });
}

function storageError(): Response {
  return json({ ok: false, error: "storage_error" }, 503);
}

function isFiniteNumber(value: unknown): value is number {
  return typeof value === "number" && Number.isFinite(value);
}

/** KV에 저장된 JSON을 레코드로 읽는다. 형식이 어긋나면 null(대기 요청 없음으로 처리). */
export function parseUpdateApplyRecord(raw: string | null): UpdateApplyRecord | null {
  if (raw === null) return null;
  let parsed: unknown;
  try {
    parsed = JSON.parse(raw);
  } catch {
    return null;
  }
  if (typeof parsed !== "object" || parsed === null || Array.isArray(parsed)) return null;
  const record = parsed as Record<string, unknown>;
  const requestedAt = record.requested_at;
  const cooldownUntil = record.cooldown_until;
  if (!isFiniteNumber(requestedAt) || !isFiniteNumber(cooldownUntil)) return null;
  const base: UpdateApplyRecord = {
    pending: record.pending === true,
    requested_at: requestedAt,
    cooldown_until: cooldownUntil,
  };
  if (isFiniteNumber(record.consumed_at)) base.consumed_at = record.consumed_at;
  return base;
}

export type UpdateApplyBodyCheck = { ok: true } | { ok: false; error: string };

/**
 * `POST /widget/update-apply` 본문 검사 — 빈 본문(공백만 포함) 또는 빈 JSON 객체 `{}` 만 허용한다.
 * 그 외(임의 필드·배열·문자열·숫자·null·잘못된 JSON·상한 초과)는 전부 거부한다.
 */
export async function readUpdateApplyBody(request: Request): Promise<UpdateApplyBodyCheck> {
  const declared = Number.parseInt(request.headers.get("content-length") ?? "", 10);
  if (Number.isFinite(declared) && declared > MAX_UPDATE_APPLY_BODY_BYTES) {
    return { ok: false, error: "invalid_body" };
  }
  let text: string;
  try {
    text = await request.text();
  } catch {
    return { ok: false, error: "invalid_body" };
  }
  if (text.length > MAX_UPDATE_APPLY_BODY_BYTES) return { ok: false, error: "invalid_body" };
  const trimmed = text.trim();
  if (trimmed.length === 0) return { ok: true };
  let parsed: unknown;
  try {
    parsed = JSON.parse(trimmed);
  } catch {
    return { ok: false, error: "invalid_body" };
  }
  if (typeof parsed !== "object" || parsed === null || Array.isArray(parsed)) {
    return { ok: false, error: "invalid_body" };
  }
  if (Object.keys(parsed as Record<string, unknown>).length !== 0) {
    return { ok: false, error: "invalid_body" };
  }
  return { ok: true };
}

async function readRecord(kv: KVNamespace): Promise<UpdateApplyRecord | null> {
  const raw = await kv.get(UPDATE_APPLY_KEY);
  return parseUpdateApplyRecord(raw);
}

/**
 * `POST /widget/update-apply` — 업데이트 적용 요청 1건을 대기열(단일 키)에 넣는다.
 * 인증 401 → 본문 400 → 쿨다운 429 → 저장 202(또는 KV 오류 503).
 */
export async function handleUpdateApplyRequest(
  request: Request,
  env: WidgetUpdateEnv,
  now: number = Date.now(),
): Promise<Response> {
  if (request.method.toUpperCase() !== "POST") {
    return json({ ok: false, error: "method_not_allowed" }, 405, { allow: "POST" });
  }
  if (!(await isAuthorized(request, env.RELAY_TOKEN))) return unauthorized();

  const body = await readUpdateApplyBody(request);
  if (!body.ok) return json({ ok: false, error: body.error }, 400);

  let existing: UpdateApplyRecord | null;
  try {
    existing = await readRecord(env.RESULTS);
  } catch {
    return storageError();
  }
  if (existing !== null && now < existing.cooldown_until) {
    const retryAfterSec = Math.max(1, Math.ceil((existing.cooldown_until - now) / 1000));
    return json(
      { ok: false, error: "cooldown", retry_after_sec: retryAfterSec },
      429,
      { "retry-after": String(retryAfterSec) },
    );
  }

  const record: UpdateApplyRecord = {
    pending: true,
    requested_at: now,
    cooldown_until: now + UPDATE_APPLY_COOLDOWN_SECONDS * 1000,
  };
  try {
    await env.RESULTS.put(UPDATE_APPLY_KEY, JSON.stringify(record), {
      expirationTtl: UPDATE_APPLY_TTL_SECONDS,
    });
  } catch {
    return storageError();
  }
  return json({ ok: true, queued: true, cooldown_sec: UPDATE_APPLY_COOLDOWN_SECONDS }, 202);
}

/**
 * `GET /widget/update-apply/next` — S21 폴링용. 대기 요청을 at-most-once 로 소비한다.
 * 대기 요청이 있으면 `pending: false` 로 바꿔 저장(쿨다운 타임스탬프 유지)하고 200,
 * 없으면 204. 소비 저장이 실패하면 503(요청을 잃지 않게 성공으로 보고하지 않는다).
 */
export async function handleUpdateApplyNext(
  request: Request,
  env: WidgetUpdateEnv,
  now: number = Date.now(),
): Promise<Response> {
  if (request.method.toUpperCase() !== "GET") {
    return json({ ok: false, error: "method_not_allowed" }, 405, { allow: "GET" });
  }
  if (!(await isAuthorized(request, env.RELAY_TOKEN))) return unauthorized();

  let record: UpdateApplyRecord | null;
  try {
    record = await readRecord(env.RESULTS);
  } catch {
    return storageError();
  }
  if (record === null || record.pending !== true) {
    return new Response(null, { status: 204, headers: NO_STORE_HEADERS });
  }

  const consumed: UpdateApplyRecord = {
    pending: false,
    requested_at: record.requested_at,
    cooldown_until: record.cooldown_until,
    consumed_at: now,
  };
  // 요청 시각 기준 남은 TTL(최소 60초 — KV expirationTtl 하한)을 유지해 남은 쿨다운을 지킨다.
  const expiresAt = record.requested_at + UPDATE_APPLY_TTL_SECONDS * 1000;
  const ttl = Math.min(
    UPDATE_APPLY_TTL_SECONDS,
    Math.max(UPDATE_APPLY_COOLDOWN_SECONDS, Math.ceil((expiresAt - now) / 1000)),
  );
  try {
    await env.RESULTS.put(UPDATE_APPLY_KEY, JSON.stringify(consumed), { expirationTtl: ttl });
  } catch {
    return storageError();
  }
  return json(
    { ok: true, pending: true, requested_at: record.requested_at, consumed_at: now },
    200,
  );
}

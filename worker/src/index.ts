/**
 * 까비 리모트 웹 중계 Worker.
 *
 *   POST /cmd        명령 넣기            { cmd, args?, id?|commandId?, expiresAt?, attempt? } → { ok, id, at }
 *   GET  /next       대기 명령 1건 꺼내기 → { command } | 204   (선택: ?process&poll&webview&screen&mode / X-Relay-* 헤더)
 *   POST /result     실행 결과 넣기        { id, cmd?, ok, data?, error?, process?, poll?, webview?, screen? } → { ok }
 *   GET  /result/:id 실행 결과 읽기        → { id, cmd, ok, data, error, at }
 *                    선택(PR-T1, opt-in): ?compact=1 · ?maxChars=100~4000 · ?sinceHash=<hex> · If-None-Match → 304
 *   GET  /status     마지막 관측 상태(v0.7.0) → { ok, alive, health, lastPollAt, lastCommandAt, lastCommandFinishedAt, lastErrorAt, mode, queueLen, process, poll, webview, screen, ageMs, source, kvEstimate }
 *                    선택(PR-T1, opt-in): ?compact=1 · ?maxChars=100~4000 · ?sinceHash=<hex> · If-None-Match → 304
 *   POST /upload     원격 파일 올리기(v0.8.0)  { filename, mime, data(base64) } → { ok, file_id, filename, mime, size, ttlSeconds, expiresAt }
 *   GET  /file/:id   원격 파일 단발 조회(v0.8.0) → { ok, file_id, filename, mime, size, data(base64) } · 읽고 즉시 삭제 · 없으면 404
 *   GET  /health     설정 확인(앱에서 연결 점검용) → { ok, service, time }
 *   POST /metrics    S21 지표(최신 1건) 덮어쓰기 → { ok, key, at }  (RELAY_TOKEN 필요 · 본문 최대 16KB)
 *   GET  /metrics    S21 지표 최신 JSON → 지표 JSON · 없으면 404  (METRICS_READ_TOKEN 또는 RELAY_TOKEN)
 *   POST /widget/update-apply      위젯 1탭 원격 업데이트 고정 명령(빈 본문 또는 `{}` 만) → 202 · 쿨다운 429 (RELAY_TOKEN)
 *   GET  /widget/update-apply/next S21 폴링용 대기 요청 1건 소비(at-most-once) → 200 · 없으면 204 (RELAY_TOKEN)
 *
 * 모든 경로가 `Authorization: Bearer <RELAY_TOKEN>`을 요구한다. 토큰이 틀리면 401.
 * (`GET /metrics`만 예외로, METRICS_READ_TOKEN이 설정돼 있으면 그 토큰만 허용한다.)
 * 앱이 동적 폴링(작업 중 0.75초·유휴 7초·대기 30초)으로 /next를 폴링해 명령을 가져가므로
 * 기기 쪽 인바운드 포트를 열 필요가 없다.
 *
 * v0.9.0 DO 1단계 — 명령 큐는 `createCommandBackend(env)`가 고른다. 기본은 KV(`store.ts` 그대로)이고,
 * `COMMAND_BACKEND`·`COMMAND_DO`·`RELAY_ID`·`DO_RELAY_ALLOWLIST`를 옵트인한 배포(relay 1대)만
 * SQLite Durable Object(`CommandQueueDO`)를 쓴다. 결과·업로드 임시 파일은 양쪽 모두 KV(`RESULTS`)다.
 */

import { isAuthorized } from "./auth.ts";
import { METRICS_KEY, isMetricsReadAuthorized, readMetricsBody } from "./metrics.ts";
import { handleUpdateApplyNext, handleUpdateApplyRequest } from "./widget_update.ts";
import { createCommandBackend, resolveBackendSelection } from "./backend/factory.ts";
import type { CommandBackendEnv } from "./backend/types.ts";
import {
  parseCommandInput,
  parseModeHint,
  parseResultInput,
  sanitizeDeviceStatus,
  type DeviceStatus,
  type RelayResult,
} from "./commands.ts";
import {
  consumeFile,
  fileTtlSeconds,
  newFileId,
  saveFile,
  type Env,
  type RelayStatusResponse,
  type StoredFile,
} from "./store.ts";
import {
  SINCE_HASH_QUERY_PARAM,
  compactResult,
  compactStatus,
  contentEtag,
  isCompactRequested,
  matchesIfNoneMatch,
  maxCharsFromUrl,
  parseSinceHash,
  resultContainsEval,
  type TokenSaverResource,
} from "./compact.ts";
import { FILE_ID_PATTERN, MAX_UPLOAD_BODY_BYTES, parseUploadInput } from "./upload.ts";

export type { Env } from "./store.ts";
// Wrangler가 `[[durable_objects.bindings]] class_name = "CommandQueueDO"`를 찾으려면 진입점에서 export해야 한다.
export { CommandQueueDO } from "./backend/command-queue-do.ts";

/** 본문 상한. 스크린샷 base64(약 200KB)를 넉넉히 담고도 남는다. */
const MAX_BODY_BYTES = 8 * 1024 * 1024;

const JSON_HEADERS: Record<string, string> = {
  "content-type": "application/json; charset=utf-8",
  "cache-control": "no-store",
};

function json(body: unknown, status = 200, extraHeaders: Record<string, string> = {}): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { ...JSON_HEADERS, ...extraHeaders },
  });
}

function fail(status: number, error: string, extraHeaders: Record<string, string> = {}): Response {
  return json({ ok: false, error }, status, extraHeaders);
}

/**
 * v0.7.0 선택적 기기 상태(process·poll·webview·screen)와 mode 힌트를 요청에서 꺼낸다.
 * 우선순위: 본문(또는 쿼리) > `X-Relay-*` 헤더. 없거나 모르는 값이면 버린다(하위호환).
 */
function optionalField(
  source: Record<string, unknown> | null,
  request: Request,
  url: URL | null,
  key: string,
): unknown {
  if (source !== null && source[key] !== undefined) return source[key];
  if (url !== null && url.searchParams.has(key)) return url.searchParams.get(key);
  return request.headers.get(`x-relay-${key}`);
}

function deviceStatusOf(request: Request, url: URL | null, source: Record<string, unknown> | null): Partial<DeviceStatus> {
  return sanitizeDeviceStatus({
    process: optionalField(source, request, url, "process"),
    poll: optionalField(source, request, url, "poll"),
    webview: optionalField(source, request, url, "webview"),
    screen: optionalField(source, request, url, "screen"),
  });
}

/**
 * PR-T1 — 토큰 절약 옵트인 응답(compact·maxChars·ETag/304·sinceHash).
 *
 * 쿼리 파라미터(`compact=1`·`maxChars`·`sinceHash`)도 `If-None-Match` 헤더도 없으면 기존 응답을
 * 글자 하나 바꾸지 않고 그대로 돌려준다(기본 호출 100% 하위 호환).
 * - `cacheable=false`(eval 결과): ETag 미발급·304 미응답·sinceHash 무시. `compact=1` 축소 조회만 허용.
 * - `cacheable=true`: 결정적 `ETag: "sha256:<hex>"` 부착, `If-None-Match` 일치 시 본문 0바이트 `304`,
 *   `sinceHash` 일치 시 `{ ok: true, unchanged: true, hash }`, `compact=1` 이면 축소 JSON.
 */
async function withTokenSaver(
  request: Request,
  url: URL,
  resource: TokenSaverResource,
  payload: unknown,
  options: { cacheable: boolean; extraHeaders?: Record<string, string> },
): Promise<Response> {
  const extraHeaders = options.extraHeaders ?? {};
  const compactRequested = isCompactRequested(url);
  const sinceHash = parseSinceHash(url.searchParams.get(SINCE_HASH_QUERY_PARAM));
  const ifNoneMatch = request.headers.get("if-none-match");

  const compactBody = (): unknown =>
    resource === "status"
      ? compactStatus(payload as RelayStatusResponse, maxCharsFromUrl(url))
      : compactResult(payload as RelayResult, maxCharsFromUrl(url));

  // 기본 호출(옵트인 파라미터·헤더 전부 없음) — 기존 응답 그대로.
  if (!compactRequested && sinceHash === null && ifNoneMatch === null) {
    return json(payload, 200, extraHeaders);
  }

  // eval 결과 등 부작용이 있는 결과 — 캐싱·304 금지(compact 만 허용).
  if (!options.cacheable) {
    return json(compactRequested ? compactBody() : payload, 200, extraHeaders);
  }

  const { hash, etag } = await contentEtag(resource, payload);

  if (matchesIfNoneMatch(ifNoneMatch, etag, hash)) {
    return new Response(null, {
      status: 304,
      headers: { "cache-control": "no-store", etag },
    });
  }

  const headers = { ...extraHeaders, etag };
  if (sinceHash !== null && sinceHash === hash) {
    return json({ ok: true, unchanged: true, hash }, 200, headers);
  }
  return json(compactRequested ? compactBody() : payload, 200, headers);
}

async function readJsonBody(
  request: Request,
  maxBytes: number = MAX_BODY_BYTES,
): Promise<{ ok: true; value: unknown } | { ok: false; response: Response }> {
  const declared = Number.parseInt(request.headers.get("content-length") ?? "", 10);
  if (Number.isFinite(declared) && declared > maxBytes) {
    return { ok: false, response: fail(413, "본문이 너무 큽니다") };
  }

  const text = await request.text();
  if (text.length === 0) return { ok: false, response: fail(400, "요청 본문이 비어 있습니다") };
  if (text.length > maxBytes) return { ok: false, response: fail(413, "본문이 너무 큽니다") };

  try {
    return { ok: true, value: JSON.parse(text) };
  } catch {
    return { ok: false, response: fail(400, "JSON 형식이 아닙니다") };
  }
}

export default {
  async fetch(request: Request, env: Env): Promise<Response> {
    const url = new URL(request.url);
    const path = url.pathname.replace(/\/+$/, "") || "/";
    const method = request.method.toUpperCase();

    // ---- /metrics : S21 위젯용 최신 지표 JSON -----------------------------
    // GET은 METRICS_READ_TOKEN(설정 시)만, POST는 기존 RELAY_TOKEN만 허용한다.
    if (path === "/metrics") {
      if (method === "GET") {
        if (!(await isMetricsReadAuthorized(request, env))) {
          return fail(401, "unauthorized", { "www-authenticate": 'Bearer realm="kkabi-remote-web"' });
        }
        let stored: string | null;
        try {
          stored = await env.RESULTS.get(METRICS_KEY);
        } catch {
          return fail(503, "지표 저장소에서 읽지 못했습니다 — 잠시 뒤 다시 시도하세요");
        }
        if (stored === null) {
          return json({ ok: false, error: "not_found", hint: "아직 POST /metrics 로 올라온 지표가 없습니다." }, 404);
        }
        return new Response(stored, { status: 200, headers: JSON_HEADERS });
      }
      if (!(await isAuthorized(request, env.RELAY_TOKEN))) {
        return fail(401, "unauthorized", { "www-authenticate": 'Bearer realm="kkabi-remote-web"' });
      }
      if (method !== "POST") return fail(405, "method_not_allowed", { allow: "GET, POST" });
      const metricsBody = await readMetricsBody(request);
      if (!metricsBody.ok) return fail(metricsBody.status, metricsBody.error);
      try {
        await env.RESULTS.put(METRICS_KEY, metricsBody.serialized);
      } catch {
        return fail(503, "지표를 저장하지 못했습니다 — 잠시 뒤 다시 시도하세요");
      }
      return json({ ok: true, key: METRICS_KEY, at: Date.now() });
    }

    // ---- /widget/update-apply : 위젯 1탭 원격 업데이트 고정 명령 --------------
    // 두 경로 모두 RELAY_TOKEN 인증을 각 핸들러 안에서 검사한다(임의 명령·본문 불가).
    if (path === "/widget/update-apply") {
      return handleUpdateApplyRequest(request, env);
    }
    if (path === "/widget/update-apply/next") {
      return handleUpdateApplyNext(request, env);
    }

    if (!(await isAuthorized(request, env.RELAY_TOKEN))) {
      return fail(401, "unauthorized", { "www-authenticate": 'Bearer realm="kkabi-remote-web"' });
    }

    // v0.9.0 DO 1단계 — 기본은 KV. 옵트인 게이트를 모두 통과한 배포만 DO를 쓴다(factory.ts).
    const backendEnv = env as unknown as CommandBackendEnv;
    const backend = createCommandBackend(backendEnv);

    // ---- POST /cmd : 명령 넣기 -------------------------------------------
    if (path === "/cmd") {
      if (method !== "POST") return fail(405, "method_not_allowed", { allow: "POST" });

      const body = await readJsonBody(request);
      if (!body.ok) return body.response;

      const parsed = parseCommandInput(body.value, Date.now());
      if (!parsed.ok) return fail(parsed.status, parsed.error);

      const enqueued = await backend.enqueueCommand(parsed.value);
      if (!enqueued.ok) {
        if (enqueued.reason === "queue_paused") {
          return json({ ok: false, error: "queue_paused" }, 409);
        }
        return fail(429, "명령 큐가 가득 찼습니다(최대 32건) — 잠시 뒤 다시 시도하세요");
      }
      return json(
        {
          ok: true,
          id: parsed.value.id,
          cmd: parsed.value.cmd,
          at: parsed.value.at,
          ...(enqueued.duplicate === true ? { duplicate: true } : {}),
        },
        202,
      );
    }

    // ---- GET /next : 대기 명령 1건 ---------------------------------------
    if (path === "/next") {
      if (method !== "GET") return fail(405, "method_not_allowed", { allow: "GET" });

      const now = Date.now();
      const command = await backend.takeNextCommand(now);
      // v0.7.0 — 생사 확인용 관측(메모리만; KV 쓰기 0회).
      backend.recordPoll(now, {
        returnedCommand: command !== null,
        modeHint: parseModeHint(optionalField(null, request, url, "mode")),
        device: deviceStatusOf(request, url, null),
      });
      if (command === null) return new Response(null, { status: 204, headers: { "cache-control": "no-store" } });
      // v0.7.0 — Worker가 기기에 건낸 시각(pickedUpAt)을 응답에 덧붙인다(기존 앱은 모르는 필드를 무시).
      return json({ command: { ...command, pickedUpAt: now } });
    }

    // ---- POST /result : 실행 결과 넣기 -----------------------------------
    if (path === "/result") {
      if (method !== "POST") return fail(405, "method_not_allowed", { allow: "POST" });

      const body = await readJsonBody(request);
      if (!body.ok) return body.response;

      const now = Date.now();
      const parsed = parseResultInput(body.value, now);
      if (!parsed.ok) return fail(parsed.status, parsed.error);

      await backend.saveResult(parsed.value);
      const source = typeof body.value === "object" && body.value !== null && !Array.isArray(body.value)
        ? (body.value as Record<string, unknown>)
        : null;
      backend.recordResult(now, { ok: parsed.value.ok, device: deviceStatusOf(request, url, source) });
      return json(
        {
          ok: true,
          id: parsed.value.id,
          at: parsed.value.at,
          ...(parsed.value.duplicate === true ? { duplicate: true } : {}),
        },
        201,
      );
    }

    // ---- GET /result/:id : 실행 결과 읽기 --------------------------------
    if (path.startsWith("/result/")) {
      if (method !== "GET") return fail(405, "method_not_allowed", { allow: "GET" });

      const id = decodeURIComponent(path.slice("/result/".length));
      if (id.length === 0 || id.includes("/")) return fail(400, "id가 올바르지 않습니다");

      const outcome = await backend.readResultWithSource(id);
      if (outcome.result === null) {
        // KV 최종일관성(¬최대 60초)으로 방금 쓴 결과가 잠시 안 보일 수 있다 → 재조회 안내 헤더·힌트.
        return json(
          {
            ok: false,
            error: "not_found",
            hint: "결과가 아직 반영되지 않았을 수 있습니다. KV 최종일관성 실측상 결과 반영에 45~105초 걸리므로 잠시 뒤 다시 조회하세요. 명령을 다시 보내야 하면 새 id가 아니라 같은 commandId로 보내세요(재실행 없이 기존 결과를 재전송합니다).",
          },
          404,
          { "retry-after": "1" },
        );
      }
      return withTokenSaver(request, url, "result", outcome.result, {
        // eval 은 라우트가 아니라 명령 종류다 — 그 결과는 부작용이 있어 ETag/304/sinceHash 제외.
        cacheable: !resultContainsEval(outcome.result),
        extraHeaders: outcome.source ? { "x-result-source": outcome.source } : {},
      });
    }

    // ---- POST /upload : 원격 파일 올리기(v0.8.0) -------------------------
    // 파일 본문(base64)은 큐가 아니라 RESULTS KV의 `file:<file_id>` 임시 키에만 둔다.
    if (path === "/upload") {
      if (method !== "POST") return fail(405, "method_not_allowed", { allow: "POST" });

      const body = await readJsonBody(request, MAX_UPLOAD_BODY_BYTES);
      if (!body.ok) return body.response;

      const parsed = parseUploadInput(body.value);
      if (!parsed.ok) return fail(parsed.status, parsed.error);

      const now = Date.now();
      const ttl = fileTtlSeconds(env);
      const record: StoredFile = {
        file_id: newFileId(),
        filename: parsed.value.filename,
        mime: parsed.value.mime,
        size: parsed.value.size,
        data: parsed.value.data,
        created_at: now,
        expires_at: now + ttl * 1000,
      };
      try {
        await saveFile(env, record);
      } catch {
        // KV put 한도 초과·일시 오류 — 파일을 잃었으니 성공으로 보고하지 않는다.
        return fail(503, "파일 저장소에 저장하지 못했습니다 — 잠시 뒤 다시 시도하세요");
      }
      return json(
        {
          ok: true,
          file_id: record.file_id,
          filename: record.filename,
          mime: record.mime,
          size: record.size,
          ttlSeconds: ttl,
          expiresAt: record.expires_at,
        },
        201,
      );
    }

    // ---- GET /file/:id : 원격 파일 단발 조회(v0.8.0) ----------------------
    // 읽자마자 키를 삭제한다(소비). 없거나 만료·이미 소비된 파일은 404.
    if (path.startsWith("/file/")) {
      if (method !== "GET") return fail(405, "method_not_allowed", { allow: "GET" });

      let id: string;
      try {
        id = decodeURIComponent(path.slice("/file/".length));
      } catch {
        return fail(400, "file_id가 올바르지 않습니다");
      }
      if (!FILE_ID_PATTERN.test(id)) {
        return fail(400, "file_id가 올바르지 않습니다(32자리 소문자 16진수)");
      }

      let file: StoredFile | null;
      try {
        file = await consumeFile(env, id, Date.now());
      } catch {
        return fail(503, "파일 저장소에서 읽지 못했습니다 — 잠시 뒤 다시 시도하세요");
      }
      if (file === null) {
        return json(
          {
            ok: false,
            error: "not_found",
            hint: "파일이 없거나 만료되었거나 이미 사용되었습니다(단발 조회 — 한 번 받으면 삭제됩니다).",
          },
          404,
        );
      }
      return json({
        ok: true,
        file_id: file.file_id,
        filename: file.filename,
        mime: file.mime,
        size: file.size,
        data: file.data,
      });
    }

    // ---- GET /status : 마지막 관측 상태(v0.7.0) --------------------------
    if (path === "/status") {
      if (method !== "GET") return fail(405, "method_not_allowed", { allow: "GET" });
      const status = await backend.readStatus(Date.now());
      return withTokenSaver(request, url, "status", status, { cacheable: true });
    }

    // ---- GET /health : 설정 확인 -----------------------------------------
    if (path === "/health") {
      if (method !== "GET") return fail(405, "method_not_allowed", { allow: "GET" });
      // v0.9.0 DO 1단계 — `backend`(kv|do)와 선택 이유를 덧붙인다(추가 필드, 기존 소비자 무시 가능).
      const selection = resolveBackendSelection(backendEnv);
      return json({
        ok: true,
        service: "kkabi-remote-web-relay",
        time: Date.now(),
        backend: backend.mode,
        backendReason: selection.reason,
      });
    }

    if (path === "/") return json({ ok: true, service: "kkabi-remote-web-relay" });
    return fail(404, "not_found");
  },
};

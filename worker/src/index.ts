/**
 * 까비 리모트 웹 중계 Worker.
 *
 *   POST /cmd        명령 넣기            { cmd, args?, id? }  → { ok, id, at }
 *   GET  /next       대기 명령 1건 꺼내기 → { command } | 204
 *   POST /result     실행 결과 넣기        { id, cmd?, ok, data?, error?, at? } → { ok }
 *   GET  /result/:id 실행 결과 읽기        → { id, cmd, ok, data, error, at }
 *   GET  /health     설정 확인(앱에서 연결 점검용) → { ok, service, time }
 *
 * 모든 경로가 `Authorization: Bearer <RELAY_TOKEN>`을 요구한다. 토큰이 틀리면 401.
 * 앱이 3초마다 /next를 폴링해 명령을 가져가므로 기기 쪽 인바운드 포트를 열 필요가 없다.
 */

import { isAuthorized } from "./auth.ts";
import { parseCommandInput, parseResultInput } from "./commands.ts";
import {
  enqueueCommand,
  readResult,
  saveResult,
  takeNextCommand,
  type Env,
} from "./store.ts";

export type { Env } from "./store.ts";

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

async function readJsonBody(request: Request): Promise<{ ok: true; value: unknown } | { ok: false; response: Response }> {
  const declared = Number.parseInt(request.headers.get("content-length") ?? "", 10);
  if (Number.isFinite(declared) && declared > MAX_BODY_BYTES) {
    return { ok: false, response: fail(413, "본문이 너무 큽니다") };
  }

  const text = await request.text();
  if (text.length === 0) return { ok: false, response: fail(400, "요청 본문이 비어 있습니다") };
  if (text.length > MAX_BODY_BYTES) return { ok: false, response: fail(413, "본문이 너무 큽니다") };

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

    if (!(await isAuthorized(request, env.RELAY_TOKEN))) {
      return fail(401, "unauthorized", { "www-authenticate": 'Bearer realm="kkabi-remote-web"' });
    }

    // ---- POST /cmd : 명령 넣기 -------------------------------------------
    if (path === "/cmd") {
      if (method !== "POST") return fail(405, "method_not_allowed", { allow: "POST" });

      const body = await readJsonBody(request);
      if (!body.ok) return body.response;

      const parsed = parseCommandInput(body.value, Date.now());
      if (!parsed.ok) return fail(parsed.status, parsed.error);

      const enqueued = await enqueueCommand(env, parsed.value);
      if (!enqueued.ok) return fail(429, "명령 큐가 가득 찼습니다(최대 32건) — 잠시 뒤 다시 시도하세요");
      return json({ ok: true, id: parsed.value.id, cmd: parsed.value.cmd, at: parsed.value.at }, 202);
    }

    // ---- GET /next : 대기 명령 1건 ---------------------------------------
    if (path === "/next") {
      if (method !== "GET") return fail(405, "method_not_allowed", { allow: "GET" });

      const command = await takeNextCommand(env);
      if (command === null) return new Response(null, { status: 204, headers: { "cache-control": "no-store" } });
      return json({ command });
    }

    // ---- POST /result : 실행 결과 넣기 -----------------------------------
    if (path === "/result") {
      if (method !== "POST") return fail(405, "method_not_allowed", { allow: "POST" });

      const body = await readJsonBody(request);
      if (!body.ok) return body.response;

      const parsed = parseResultInput(body.value, Date.now());
      if (!parsed.ok) return fail(parsed.status, parsed.error);

      await saveResult(env, parsed.value);
      return json({ ok: true, id: parsed.value.id, at: parsed.value.at }, 201);
    }

    // ---- GET /result/:id : 실행 결과 읽기 --------------------------------
    if (path.startsWith("/result/")) {
      if (method !== "GET") return fail(405, "method_not_allowed", { allow: "GET" });

      const id = decodeURIComponent(path.slice("/result/".length));
      if (id.length === 0 || id.includes("/")) return fail(400, "id가 올바르지 않습니다");

      const result = await readResult(env, id);
      if (result === null) return fail(404, "not_found");
      return json(result);
    }

    // ---- GET /health : 설정 확인 -----------------------------------------
    if (path === "/health") {
      if (method !== "GET") return fail(405, "method_not_allowed", { allow: "GET" });
      return json({ ok: true, service: "kkabi-remote-web-relay", time: Date.now() });
    }

    if (path === "/") return json({ ok: true, service: "kkabi-remote-web-relay" });
    return fail(404, "not_found");
  },
};

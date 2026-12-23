/**
 * 명령 백엔드 선택 (v0.9.0 PR 3).
 *
 * `env.COMMAND_BACKEND` 값으로 KV·DO·auto를 고른다.
 *   - 값이 없거나 비었거나 모르는 값 → 안전하게 기본값 `kv`
 *   - `kv` → `KVCommandBackend` (기존 KV 동작 그대로)
 *   - `do` → `DOCommandBackend` (PR 3에서는 골격 — 호출 시 `not_implemented`)
 *   - `auto` → `COMMAND_DO` 바인딩이 있으면 DO, 없으면 KV
 *
 * PR 3에서는 `wrangler.toml`에 DO 바인딩을 추가하지 않으므로(PR 4) 어떤 설정도
 * 기존 KV 동작을 바꾸지 않는다. 실제 Worker 라우트 배선과 KV fallback은 PR 8에서 한다.
 */

import type { Env as KvStoreEnv } from "../store.ts";
import { DOCommandBackend, isDoBindingAvailable } from "./do-backend.ts";
import { KVCommandBackend } from "./kv-backend.ts";
import {
  COMMAND_BACKEND_MODES,
  DEFAULT_COMMAND_BACKEND_MODE,
  type CommandBackend,
  type CommandBackendEnv,
  type CommandBackendMode,
} from "./types.ts";

/**
 * `env.COMMAND_BACKEND`를 정규화한다(앞뒤 공백 제거·소문자).
 * 없거나 허용 목록(`kv`·`do`·`auto`) 밖이면 기본값 `kv`.
 */
export function resolveBackendMode(env: CommandBackendEnv | null | undefined): CommandBackendMode {
  const raw = env?.COMMAND_BACKEND;
  if (typeof raw !== "string") return DEFAULT_COMMAND_BACKEND_MODE;
  const normalized = raw.trim().toLowerCase();
  if ((COMMAND_BACKEND_MODES as readonly string[]).includes(normalized)) {
    return normalized as CommandBackendMode;
  }
  return DEFAULT_COMMAND_BACKEND_MODE;
}

/** `auto`는 DO 바인딩이 있을 때만 DO를 고른다. 실제 사용할 백엔드(`kv` | `do`). */
export function resolveEffectiveBackend(
  mode: CommandBackendMode,
  env: CommandBackendEnv | null | undefined,
): "kv" | "do" {
  if (mode === "do") return "do";
  if (mode === "auto") return isDoBindingAvailable(env) ? "do" : "kv";
  return "kv";
}

/** 환경에 맞는 `CommandBackend` 인스턴스를 만든다(생성 시 저장소 호출 0회). */
export function createCommandBackend(env: CommandBackendEnv): CommandBackend {
  const effective = resolveEffectiveBackend(resolveBackendMode(env), env);
  if (effective === "do") return new DOCommandBackend(env);
  // 실제 Worker env는 store.ts의 Env(CMDQ·RESULTS·RELAY_TOKEN)를 항상 갖는다.
  return new KVCommandBackend(env as unknown as KvStoreEnv);
}

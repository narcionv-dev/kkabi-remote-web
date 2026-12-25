/**
 * 명령 백엔드 선택 (v0.9.0 PR 3 → DO 1단계 relay 1대 옵트인).
 *
 * `env.COMMAND_BACKEND` 값으로 KV·DO·auto를 고른다.
 *   - 값이 없거나 비었거나 모르는 값 → 안전하게 기본값 `kv`
 *   - `kv` → `KVCommandBackend` (기존 KV 동작 그대로)
 *   - `do` → `DOCommandBackend` (아래 게이트를 모두 통과해야 실제로 사용)
 *   - `auto` → `COMMAND_DO` 바인딩이 있으면 DO, 없으면 KV
 *
 * ## DO 1단계 안전장치 (relay 1대 선전환)
 * DO로 가려면 **세 가지가 모두** 참이어야 한다. 하나라도 아니면 조용히 KV로 남는다
 * (기본 배포·잘못된 설정으로 기존 KV 동작이 깨지지 않게 — KV 즉시 롤백 경로).
 *   1. `COMMAND_BACKEND`가 `do` 또는 `auto`
 *   2. `COMMAND_DO` Durable Object 바인딩이 있음(`isDoBindingAvailable`)
 *   3. `DO_RELAY_ALLOWLIST`가 비어 있거나(게이트 없음), 이 배포의 `RELAY_ID`(기본 `default`)를 포함
 *
 * 주민균 님 계정 기준선 확인 전 기본 배포에는 DO 바인딩이 없고 `COMMAND_BACKEND`도 없다 →
 * 항상 KV. relay 1대만 켜려면 그 배포에 `COMMAND_BACKEND=auto`, `RELAY_ID=relay`,
 * `DO_RELAY_ALLOWLIST=relay`를 넣고 `wrangler.toml`의 DO 바인딩·마이그레이션 주석을 해제한다.
 */

import type { Env as KvStoreEnv } from "../store.ts";
import { DOCommandBackend, isDoBindingAvailable } from "./do-backend.ts";
import { KVCommandBackend } from "./kv-backend.ts";
import {
  COMMAND_BACKEND_MODES,
  DEFAULT_COMMAND_BACKEND_MODE,
  DEFAULT_RELAY_ID,
  type CommandBackend,
  type CommandBackendEnv,
  type CommandBackendMode,
} from "./types.ts";

/** DO를 쓰지 않은 이유 — 로그·문서·테스트가 구분한다. */
export type BackendSelectionReason =
  | "kv_default" // COMMAND_BACKEND 없음/잘못된 값 → kv
  | "kv_flag" // COMMAND_BACKEND=kv
  | "do_enabled" // do/auto + 바인딩 + allowlist 통과
  | "do_binding_missing" // do/auto 요청이지만 COMMAND_DO 바인딩 없음 → KV 폴백
  | "do_relay_not_allowlisted"; // DO_RELAY_ALLOWLIST에 이 RELAY_ID가 없음 → KV 유지

export interface BackendSelection {
  /** 정규화된 설정 모드(`kv`|`do`|`auto`) */
  mode: CommandBackendMode;
  /** 실제로 사용할 백엔드 */
  effective: "kv" | "do";
  /** 이 배포의 릴레이 식별자(정규화). */
  relayId: string;
  reason: BackendSelectionReason;
}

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

/** 이 배포의 릴레이 id(`RELAY_ID`, 없으면 `default`) — 소문자 정규화. */
export function resolveRelayId(env: CommandBackendEnv | null | undefined): string {
  const raw = env?.RELAY_ID;
  if (typeof raw !== "string") return DEFAULT_RELAY_ID;
  const normalized = raw.trim().toLowerCase();
  return normalized.length > 0 ? normalized : DEFAULT_RELAY_ID;
}

/**
 * `DO_RELAY_ALLOWLIST` 게이트.
 * - 비어 있거나 없으면 게이트 없음(true) — 기존 `COMMAND_BACKEND=do|auto` 동작.
 * - 값이 있으면 쉼표 목록에 이 배포의 `RELAY_ID`가 있어야 true.
 */
export function isRelayAllowedForDo(env: CommandBackendEnv | null | undefined): boolean {
  const raw = env?.DO_RELAY_ALLOWLIST;
  if (typeof raw !== "string" || raw.trim().length === 0) return true;
  const allowed = raw
    .split(",")
    .map((entry) => entry.trim().toLowerCase())
    .filter((entry) => entry.length > 0);
  if (allowed.length === 0) return true;
  return allowed.includes(resolveRelayId(env));
}

/** 환경을 평가해 어떤 백엔드를 쓸지와 그 이유를 돌려준다(저장소 호출 0회). */
export function resolveBackendSelection(env: CommandBackendEnv | null | undefined): BackendSelection {
  const mode = resolveBackendMode(env);
  const relayId = resolveRelayId(env);
  if (mode === "kv") {
    const raw = env?.COMMAND_BACKEND;
    const reason: BackendSelectionReason =
      typeof raw === "string" && raw.trim().toLowerCase() === "kv" ? "kv_flag" : "kv_default";
    return { mode, effective: "kv", relayId, reason };
  }
  if (!isRelayAllowedForDo(env)) {
    return { mode, effective: "kv", relayId, reason: "do_relay_not_allowlisted" };
  }
  if (!isDoBindingAvailable(env)) {
    return { mode, effective: "kv", relayId, reason: "do_binding_missing" };
  }
  return { mode, effective: "do", relayId, reason: "do_enabled" };
}

/**
 * 실제 사용할 백엔드(`kv` | `do`). `do`·`auto`라도 바인딩이 없거나 허용 목록 밖이면 `kv`.
 * (PR 3의 "do는 모드만 보고 do"를 DO 1단계에서 안전 폴백으로 바꿨다.)
 */
export function resolveEffectiveBackend(
  mode: CommandBackendMode,
  env: CommandBackendEnv | null | undefined,
): "kv" | "do" {
  return resolveBackendSelection({ ...(env ?? {}), COMMAND_BACKEND: mode }).effective;
}

/** 환경에 맞는 `CommandBackend` 인스턴스를 만든다(생성 시 저장소 호출 0회). */
export function createCommandBackend(env: CommandBackendEnv): CommandBackend {
  const selection = resolveBackendSelection(env);
  if (selection.effective === "do") return new DOCommandBackend(env);
  // 실제 Worker env는 store.ts의 Env(CMDQ·RESULTS·RELAY_TOKEN)를 항상 갖는다.
  return new KVCommandBackend(env as unknown as KvStoreEnv);
}

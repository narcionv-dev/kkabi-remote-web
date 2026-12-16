/**
 * KV 저장소 계층 — 명령 큐(`CMDQ`)와 결과(`RESULTS`).
 *
 * ## 큐 순서
 * 키를 `cmd:<13자리 ms>:<id>`로 만든다. KV `list()`는 키 이름 사전순으로 돌려주므로
 * 13자리로 0을 채운 시각을 앞에 두면 곧 **먼저 들어온 명령이 먼저** 나온다.
 *
 * ## 한 번만 꺼내기
 * KV에는 원자적 pop/CAS가 없다. 그래서 꺼낼 때
 *   1) `claim:<id>` 키에 내 토큰을 TTL과 함께 쓰고
 *   2) 곧바로 다시 읽어 내 값이 남아 있는지 확인한 뒤
 *   3) `cmd:` 키를 지운다.
 * 동시에 두 폴러가 같은 명령을 집으려 하면 한쪽은 2)단계에서 자기 토큰이 아닌 값을 보게 되어
 * 건너뛴다. 모든 경우를 막는 완전한 원자성은 아니라서, 앱도 최근 처리 id 집합으로 한 번 더
 * 걸러 이중 실행을 막는다(README "중복 실행 방지" 참고). 엄격한 원자성이 필요해지면
 * Durable Object로 옮기면 되고, API 계약은 그대로 둘 수 있다.
 */

import { isCommandName, type RelayCommand, type RelayResult } from "./commands.ts";

export interface Env {
  CMDQ: KVNamespace;
  RESULTS: KVNamespace;
  RELAY_TOKEN: string;
  COMMAND_TTL_SECONDS?: string;
  RESULT_TTL_SECONDS?: string;
}

export const DEFAULT_COMMAND_TTL_SECONDS = 120;
export const DEFAULT_RESULT_TTL_SECONDS = 600;
export const COMMAND_PREFIX = "cmd:";
export const CLAIM_PREFIX = "claim:";
export const RESULT_PREFIX = "result:";

function positiveInt(raw: string | undefined, fallback: number): number {
  const value = Number.parseInt((raw ?? "").trim(), 10);
  return Number.isFinite(value) && value > 0 ? value : fallback;
}

export function commandTtlSeconds(env: Env): number {
  return positiveInt(env.COMMAND_TTL_SECONDS, DEFAULT_COMMAND_TTL_SECONDS);
}

export function resultTtlSeconds(env: Env): number {
  return positiveInt(env.RESULT_TTL_SECONDS, DEFAULT_RESULT_TTL_SECONDS);
}

/** `cmd:0001730000000000:<id>` — 사전순 = 시간순. */
export function commandKey(at: number, id: string): string {
  return `${COMMAND_PREFIX}${String(Math.trunc(at)).padStart(13, "0")}:${id}`;
}

export function resultKey(id: string): string {
  return `${RESULT_PREFIX}${id}`;
}

export async function enqueueCommand(env: Env, command: RelayCommand): Promise<void> {
  await env.CMDQ.put(commandKey(command.at, command.id), JSON.stringify(command), {
    expirationTtl: commandTtlSeconds(env),
  });
}

/**
 * 대기 중인 명령 1건을 꺼낸다. 없으면 null.
 * 만료·깨진 항목은 지우고 다음 것을 본다.
 */
export async function takeNextCommand(env: Env): Promise<RelayCommand | null> {
  const ttl = commandTtlSeconds(env);
  const listed = await env.CMDQ.list({ prefix: COMMAND_PREFIX, limit: 20 });

  for (const entry of listed.keys) {
    const raw = await env.CMDQ.get(entry.name);
    if (raw === null) continue; // TTL 만료

    let parsed: unknown;
    try {
      parsed = JSON.parse(raw);
    } catch {
      await env.CMDQ.delete(entry.name);
      continue;
    }

    const command = parsed as Partial<RelayCommand>;
    if (typeof command?.id !== "string" || !isCommandName(command.cmd)) {
      await env.CMDQ.delete(entry.name);
      continue;
    }

    const claimKey = `${CLAIM_PREFIX}${command.id}`;
    const token = crypto.randomUUID();
    await env.CMDQ.put(claimKey, token, { expirationTtl: ttl });
    const confirmed = await env.CMDQ.get(claimKey);
    if (confirmed !== token) continue; // 다른 폴러가 먼저 집었다

    await env.CMDQ.delete(entry.name);
    return {
      id: command.id,
      cmd: command.cmd,
      args: (command.args ?? {}) as Record<string, unknown>,
      at: typeof command.at === "number" ? command.at : 0,
    };
  }

  return null;
}

export async function saveResult(env: Env, result: RelayResult): Promise<void> {
  await env.RESULTS.put(resultKey(result.id), JSON.stringify(result), {
    expirationTtl: resultTtlSeconds(env),
  });
}

export async function readResult(env: Env, id: string): Promise<RelayResult | null> {
  const raw = await env.RESULTS.get(resultKey(id));
  if (raw === null) return null;
  try {
    return JSON.parse(raw) as RelayResult;
  } catch {
    return null;
  }
}

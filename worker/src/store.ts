/**
 * KV 저장소 계층 — 명령 큐(`CMDQ`)와 결과(`RESULTS`).
 *
 * ## 왜 단일 키 큐인가 (list 금지)
 * Cloudflare KV 무료 플랜은 `list`가 **1,000회/일**인데 `get`은 **100,000회/일**입니다.
 * 앱이 3초마다 `GET /next`로 폴링하면 `list`만으로 하루 28,800회가 나가 한도를 넘고,
 * 한도를 넘는 순간 `list`가 예외를 던져 `GET /next`가 500으로 막힙니다(2026-12-16 실장애).
 * 그래서 큐는 **키 하나(`queue`)에 `RelayCommand[]` JSON 배열**로 두고 `get`·`put`·`delete`만 씁니다.
 * 비어 있는 큐의 폴링은 `get` 1회뿐이고 쓰기·삭제는 0회입니다.
 *
 * ## 순서
 * 배열은 `at`(넣은 시각) 오름차순으로 정렬해 두고, 꺼낼 때 앞에서 하나씩 가져갑니다.
 * (`at`이 같으면 `id` 사전순 — 결정적 순서를 위해.)
 *
 * ## 한계
 * KV에는 원자적 pop/CAS가 없습니다. 키 하나를 읽고-고쳐-쓰는 방식이라 동시에 두 폴러가
 * 같은 명령을 집을 수 있습니다. 그래서 앱도 최근 처리 id 집합(`RecentCommandIds`)으로
 * 한 번 더 걸러 이중 실행을 막습니다(README "중복 실행 방지" 참고).
 * 엄격한 1회 실행이 필요해지면 Durable Object로 옮기면 되고, API 계약은 그대로 둘 수 있습니다.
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
/**
 * 대기 명령 상한(v0.5.0 PR A).
 *
 * 앱이 30초 대기(저전력) 중일 때도 큐가 무한정 불어나 KV 값·비용이 커지지 않게 막는다.
 * 만료된 항목은 자리에서 제외하고 센다. 상한을 넘으면 `POST /cmd`가 429로 거부한다.
 */
export const MAX_QUEUE_LENGTH = 32;
/** 대기 명령 전체를 담는 단일 키. `list` 없이 여기만 읽고 쓴다. */
export const QUEUE_KEY = "queue";
export const RESULT_PREFIX = "result:";
/** Cloudflare KV `expirationTtl`의 최소값(초). 이보다 작으면 put이 거부된다. */
const MIN_KV_TTL_SECONDS = 60;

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

/** KV 키 자체의 TTL — 만료 정리를 기다리지 않고 키가 통째로 사라지게 한다. */
function kvTtlSeconds(env: Env): number {
  return Math.max(MIN_KV_TTL_SECONDS, commandTtlSeconds(env));
}

export function resultKey(id: string): string {
  return `${RESULT_PREFIX}${id}`;
}

type QueueLoad =
  | { state: "empty" }
  | { state: "broken" }
  | { state: "ok"; items: RelayCommand[] };

/** 배열 안의 값 하나를 검증해 명령으로 정규화한다. 깨진 값은 null. */
function normalizeCommand(value: unknown): RelayCommand | null {
  if (typeof value !== "object" || value === null || Array.isArray(value)) return null;
  const candidate = value as Partial<RelayCommand>;
  if (typeof candidate.id !== "string" || candidate.id.length === 0) return null;
  if (!isCommandName(candidate.cmd)) return null;

  const rawArgs = candidate.args;
  const args =
    typeof rawArgs === "object" && rawArgs !== null && !Array.isArray(rawArgs)
      ? (rawArgs as Record<string, unknown>)
      : {};

  return {
    id: candidate.id,
    cmd: candidate.cmd,
    args,
    at: typeof candidate.at === "number" && Number.isFinite(candidate.at) ? candidate.at : 0,
  };
}

/** `queue` 키를 읽어 유효한 모양의 항목만 남긴다. */
async function loadQueue(env: Env): Promise<QueueLoad> {
  const raw = await env.CMDQ.get(QUEUE_KEY);
  if (raw === null) return { state: "empty" };

  let parsed: unknown;
  try {
    parsed = JSON.parse(raw);
  } catch {
    return { state: "broken" };
  }
  if (!Array.isArray(parsed)) return { state: "broken" };

  const items: RelayCommand[] = [];
  for (const entry of parsed) {
    const command = normalizeCommand(entry);
    if (command !== null) items.push(command);
  }
  return { state: "ok", items };
}

function isExpired(command: RelayCommand, ttl: number, now: number): boolean {
  return command.at + ttl * 1000 < now;
}

function byAge(a: RelayCommand, b: RelayCommand): number {
  if (a.at !== b.at) return a.at - b.at;
  return a.id < b.id ? -1 : a.id > b.id ? 1 : 0;
}

export type EnqueueResult = { ok: true } | { ok: false; reason: "queue_full" };

/**
 * 명령을 큐에 넣는다. 만료된 항목은 이때 함께 정리한다.
 * `get` 1회 + `put` 1회 — `list`는 쓰지 않는다.
 *
 * 대기 명령이 [MAX_QUEUE_LENGTH]건 이상이면(만료분 제외) 넣지 않고 `queue_full`을 돌려준다.
 * 호출자(`index.ts`)가 429로 응답한다.
 */
export async function enqueueCommand(env: Env, command: RelayCommand): Promise<EnqueueResult> {
  const ttl = commandTtlSeconds(env);
  const now = Date.now();

  const loaded = await loadQueue(env);
  const items = loaded.state === "ok" ? loaded.items.filter((item) => !isExpired(item, ttl, now)) : [];
  if (items.length >= MAX_QUEUE_LENGTH) return { ok: false, reason: "queue_full" };
  items.push(command);
  items.sort(byAge);

  await env.CMDQ.put(QUEUE_KEY, JSON.stringify(items), { expirationTtl: kvTtlSeconds(env) });
  return { ok: true };
}

/**
 * 대기 중인 명령 1건을 꺼낸다. 없으면 null.
 * - 큐가 비었으면: `get` 1회로 끝난다(쓰기·삭제 0회).
 * - 만료·깨진 항목이 섞여 있으면: 걸러내고 남은 배열을 다시 쓴다(남은 게 없으면 키를 지운다).
 */
export async function takeNextCommand(env: Env): Promise<RelayCommand | null> {
  const ttl = commandTtlSeconds(env);
  const now = Date.now();

  const loaded = await loadQueue(env);
  if (loaded.state === "empty") return null;
  if (loaded.state === "broken") {
    await env.CMDQ.delete(QUEUE_KEY);
    return null;
  }

  const live = loaded.items.filter((item) => !isExpired(item, ttl, now));
  // enqueue가 정렬해 두지만, 배열이 밖에서 바뀌었을 수 있으니 꺼낼 때도 순서를 보장한다.
  live.sort(byAge);
  if (live.length === 0) {
    // 배열 자체는 있었지만 쓸 수 있는 항목이 없다 → 키를 비운다(빈 배열이면 그대로 둔다).
    if (loaded.items.length > 0) await env.CMDQ.delete(QUEUE_KEY);
    return null;
  }

  const [next, ...rest] = live;
  if (rest.length === 0) {
    await env.CMDQ.delete(QUEUE_KEY);
  } else {
    await env.CMDQ.put(QUEUE_KEY, JSON.stringify(rest), { expirationTtl: kvTtlSeconds(env) });
  }
  return next;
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

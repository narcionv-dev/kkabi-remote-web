/**
 * Android ↔ Worker 명령 계약 자동 검증(v0.7.1 P0).
 *
 * v0.7.0에서 Android에 `tap_selector`·`oled`를 추가했는데 Worker의 `ALLOWED_COMMANDS`·
 * `BATCH_STEP_COMMANDS`·`validateArgs`가 함께 바뀌지 않아 `POST /cmd`가 400을 돌려준 일이 있었다.
 * 이제 단일 스펙 파일(`contracts/commands.json`)을 Worker 테스트와 Android 테스트가 **둘 다** 읽어,
 * 한쪽에만 명령이 있으면 테스트가 실패한다.
 *
 * 이 파일은 JSON을 직접 읽지 않는다(Worker 런타임 번들이 JSON import에 기대지 않게).
 * 테스트가 파일을 읽어 `checkContract`에 넘긴다.
 */

export interface CommandContractSpec {
  contractVersion?: string;
  allowed: readonly string[];
  batchStepCommands: readonly string[];
  batchOnlyStepCommands?: readonly string[];
  maxBatchSteps?: number;
  maxBatchTimeoutMs?: number;
}

export interface CommandContractInput {
  allowed: readonly string[];
  batchStepCommands: readonly string[];
  maxBatchSteps: number;
  maxBatchTimeoutMs: number;
}

export function parseContractSpec(raw: unknown): CommandContractSpec {
  if (typeof raw !== "object" || raw === null || Array.isArray(raw)) {
    throw new Error("contract JSON은 객체여야 합니다");
  }
  const obj = raw as Record<string, unknown>;
  const allowed = obj.allowed;
  const batchStepCommands = obj.batchStepCommands;
  if (!Array.isArray(allowed) || !allowed.every((v) => typeof v === "string")) {
    throw new Error("contract.allowed는 문자열 배열이어야 합니다");
  }
  if (!Array.isArray(batchStepCommands) || !batchStepCommands.every((v) => typeof v === "string")) {
    throw new Error("contract.batchStepCommands는 문자열 배열이어야 합니다");
  }
  return {
    contractVersion: typeof obj.contractVersion === "string" ? obj.contractVersion : undefined,
    allowed: allowed as string[],
    batchStepCommands: batchStepCommands as string[],
    batchOnlyStepCommands: Array.isArray(obj.batchOnlyStepCommands)
      ? (obj.batchOnlyStepCommands as unknown[]).filter((v): v is string => typeof v === "string")
      : undefined,
    maxBatchSteps: typeof obj.maxBatchSteps === "number" ? obj.maxBatchSteps : undefined,
    maxBatchTimeoutMs: typeof obj.maxBatchTimeoutMs === "number" ? obj.maxBatchTimeoutMs : undefined,
  };
}

/**
 * 계약 스펙과 한쪽 구현(Worker 또는 Android)을 비교해 불일치 목록을 돌려준다.
 * 빈 배열이면 완전히 같은 계약이다.
 */
export function checkContract(spec: CommandContractSpec, impl: CommandContractInput): string[] {
  const problems: string[] = [];

  const specAllowed = new Set(spec.allowed);
  const implAllowed = new Set(impl.allowed);
  for (const cmd of spec.allowed) {
    if (!implAllowed.has(cmd)) problems.push(`allowed: 스펙에 있으나 구현에 없음 (${cmd})`);
  }
  for (const cmd of impl.allowed) {
    if (!specAllowed.has(cmd)) problems.push(`allowed: 구현에 있으나 스펙에 없음 (${cmd})`);
  }
  if (impl.allowed.length !== implAllowed.size) problems.push("allowed: 구현 목록에 중복이 있습니다");

  const specSteps = new Set(spec.batchStepCommands);
  const implSteps = new Set(impl.batchStepCommands);
  for (const cmd of spec.batchStepCommands) {
    if (!implSteps.has(cmd)) problems.push(`batchStepCommands: 스펙에 있으나 구현에 없음 (${cmd})`);
  }
  for (const cmd of impl.batchStepCommands) {
    if (!specSteps.has(cmd)) problems.push(`batchStepCommands: 구현에 있으나 스펙에 없음 (${cmd})`);
  }
  if (impl.batchStepCommands.length !== implSteps.size) problems.push("batchStepCommands: 구현 목록에 중복이 있습니다");

  if (spec.maxBatchSteps !== undefined && spec.maxBatchSteps !== impl.maxBatchSteps) {
    problems.push(`maxBatchSteps: 스펙 ${spec.maxBatchSteps} ≠ 구현 ${impl.maxBatchSteps}`);
  }
  if (spec.maxBatchTimeoutMs !== undefined && spec.maxBatchTimeoutMs !== impl.maxBatchTimeoutMs) {
    problems.push(`maxBatchTimeoutMs: 스펙 ${spec.maxBatchTimeoutMs} ≠ 구현 ${impl.maxBatchTimeoutMs}`);
  }
  return problems;
}

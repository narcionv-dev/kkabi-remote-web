package com.kkabi.remoteweb.relay

/**
 * Android ↔ Worker 명령 계약 자동 검증(v0.7.1 P0 — 순수 Kotlin).
 *
 * 단일 스펙 파일 `contracts/commands.json`을 Android 테스트와 Worker 테스트가 **둘 다** 읽는다.
 * 새 명령을 Android(`CommandName`)나 `BatchPolicy.STEP_COMMANDS`에만 추가하면 이 계약 비교가
 * 불일치를 검출해 테스트가 실패한다(반대 방향도 마찬가지).
 *
 * Android 클래스에 기대지 않아 JVM 단위 테스트로 그대로 검증한다.
 */
data class CommandContractSpec(
    val contractVersion: String?,
    val allowed: List<String>,
    val batchStepCommands: List<String>,
    val maxBatchSteps: Int?,
    val maxBatchTimeoutMs: Long?,
) {
    companion object {
        fun parse(json: String): CommandContractSpec? {
            val root = Json.parseOrNull(json) as? Map<*, *> ?: return null
            val allowed = root.stringList("allowed") ?: return null
            val batchSteps = root.stringList("batchStepCommands") ?: return null
            val version = root["contractVersion"] as? String
            val maxSteps = (root["maxBatchSteps"] as? Number)?.toInt()
            val maxTimeout = (root["maxBatchTimeoutMs"] as? Number)?.toLong()
            return CommandContractSpec(version, allowed, batchSteps, maxSteps, maxTimeout)
        }

        private fun Map<*, *>.stringList(key: String): List<String>? {
            val raw = this[key] as? List<*> ?: return null
            if (raw.any { it !is String }) return null
            return raw.map { it as String }
        }
    }
}

/** 한쪽 구현(Android 또는 Worker)의 명령 목록·상한. */
data class CommandContractImpl(
    val allowed: List<String>,
    val batchStepCommands: List<String>,
    val maxBatchSteps: Int,
    val maxBatchTimeoutMs: Long,
)

object CommandContract {

    /**
     * 스펙과 구현을 비교해 불일치를 목록으로 돌려준다. 빈 목록이면 완전히 같다.
     * Worker의 `checkContract`(`worker/src/contract.ts`)와 같은 규칙이다.
     */
    fun diff(spec: CommandContractSpec, impl: CommandContractImpl): List<String> {
        val problems = ArrayList<String>()
        val specAllowed = spec.allowed.toSet()
        val implAllowed = impl.allowed.toSet()
        for (cmd in spec.allowed) if (cmd !in implAllowed) problems += "allowed: 스펙에 있으나 구현에 없음 ($cmd)"
        for (cmd in impl.allowed) if (cmd !in specAllowed) problems += "allowed: 구현에 있으나 스펙에 없음 ($cmd)"
        if (impl.allowed.size != implAllowed.size) problems += "allowed: 구현 목록에 중복이 있습니다"

        val specSteps = spec.batchStepCommands.toSet()
        val implSteps = impl.batchStepCommands.toSet()
        for (cmd in spec.batchStepCommands) if (cmd !in implSteps) problems += "batchStepCommands: 스펙에 있으나 구현에 없음 ($cmd)"
        for (cmd in impl.batchStepCommands) if (cmd !in specSteps) problems += "batchStepCommands: 구현에 있으나 스펙에 없음 ($cmd)"
        if (impl.batchStepCommands.size != implSteps.size) problems += "batchStepCommands: 구현 목록에 중복이 있습니다"

        spec.maxBatchSteps?.let { if (it != impl.maxBatchSteps) problems += "maxBatchSteps: 스펙 $it ≠ 구현 ${impl.maxBatchSteps}" }
        spec.maxBatchTimeoutMs?.let {
            if (it != impl.maxBatchTimeoutMs) problems += "maxBatchTimeoutMs: 스펙 $it ≠ 구현 ${impl.maxBatchTimeoutMs}"
        }
        return problems
    }

    /** 지금 Android 구현(CommandName·BatchPolicy)을 계약 비교 모양으로 돌려준다. */
    fun androidImpl(): CommandContractImpl = CommandContractImpl(
        allowed = CommandName.entries.map { it.wire },
        batchStepCommands = BatchPolicy.STEP_COMMANDS,
        maxBatchSteps = BatchPolicy.MAX_STEPS,
        maxBatchTimeoutMs = BatchPolicy.MAX_TIMEOUT_MS,
    )
}

package com.kkabi.remoteweb.relay

/**
 * `batch` 명령(v0.6.0 — 속도·KV 절약) 해석·검증과 결과 조립(순수 Kotlin).
 *
 * 하나의 명령에 여러 스텝을 담아 폰 안에서 순차 실행하면, 스텝마다 `/cmd → /next → /result`로
 * 왕복하던 것을 **명령 1건 + 결과 1건**(POST `/result` 1회)으로 줄일 수 있다. Cloudflare KV 호출도
 * 그만큼 줄어든다.
 *
 * 요청 모양:
 * ```json
 * {
 *   "cmd": "batch",
 *   "args": {
 *     "stopOnError": true,
 *     "timeoutMs": 30000,
 *     "steps": [
 *       { "type": "open", "url": "https://main.optic.or.kr/edu/" },
 *       { "type": "wait", "ms": 3000 },
 *       { "type": "click", "selector": "#play" },
 *       { "type": "eval", "args": { "js": "document.title" } }
 *     ]
 *   }
 * }
 * ```
 * 스텝 인자는 평평하게(`"selector": "#a"`) 써도 되고 `"args": {...}` 안에 넣어도 된다.
 * `stopOnError` 기본값은 `true`, `timeoutMs`는 기본·상한 모두 30,000ms다(더 크게 보내도 30,000으로 클램프).
 * 전체 타임아웃 안에 못 끝내면 그 시점의 스텝을 실패로 기록하고 남은 스텝은 실행하지 않는다.
 *
 * 결과 `data`는 스텝 결과의 **JSON 배열 하나**다. 항목은
 * `{ index, type, ok, durationMs, value, error }`이고 `index`는 0부터 시작한다.
 * `value`는 성공한 스텝의 데이터(단일 명령의 `data`와 같은 모양), 실패하면 `null`이고 `error`에 이유가 들어간다.
 */
sealed class BatchParse {
    data class Ok(val request: BatchRequest) : BatchParse()
    data class Invalid(val reason: String) : BatchParse()
}

data class BatchStep(
    val index: Int,
    val type: String,
    val cmd: CommandName?,
    val args: Map<String, Any?>,
    /** `wait` 스텝이면 기다릴 ms, 아니면 0. */
    val waitMs: Long = 0L,
    /** v0.7.1 (선택) — 이 CSS selector가 문서에 이미 있으면(=이미 완료된 표시) 스텝을 건너뛴다. */
    val skipIf: String? = null,
    /** v0.7.1 (선택) — 일시 실패 시 다시 시도할 횟수(0~3, 기본 0). */
    val retries: Int = 0,
    /** v0.7.1 (선택) — 재시도 전 대기(ms, 0~5000, 기본 300). */
    val retryDelayMs: Long = BatchPolicy.DEFAULT_STEP_RETRY_DELAY_MS,
) {
    val isWait: Boolean get() = type == BatchPolicy.STEP_WAIT
}

data class BatchRequest(
    val steps: List<BatchStep>,
    val stopOnError: Boolean,
    val timeoutMs: Long,
    /** v0.7.1 — 완료 검증을 통과한 뒤 자동으로 `oled:true`(BLACK_OVERLAY)를 켤지(기본 true). */
    val autoOled: Boolean = BatchPolicy.DEFAULT_AUTO_OLED,
    /** v0.7.1 — 실패 항목이 남은 `COMPLETED_WITH_ERRORS`에서도 자동 전환할지(기본 false). */
    val autoOledOnErrors: Boolean = false,
)

object BatchPolicy {

    const val MAX_STEPS = 30
    /** 전체 타임아웃 상한 — 이보다 큰 값은 30초로 클램프한다. */
    const val MAX_TIMEOUT_MS = 30_000L
    const val DEFAULT_TIMEOUT_MS = 30_000L
    const val DEFAULT_STOP_ON_ERROR = true
    const val STEP_WAIT = "wait"
    /** v0.7.1 — 스텝 재시도 횟수 상한. */
    const val MAX_STEP_RETRIES = 3
    /** v0.7.1 — 재시도 대기 상한(ms). */
    const val MAX_STEP_RETRY_DELAY_MS = 5_000L
    const val DEFAULT_STEP_RETRY_DELAY_MS = 300L
    /** v0.7.1 — batch 완료 뒤 자동 OLED 기본값(완료 검증을 통과했을 때만 실제로 켜진다). */
    const val DEFAULT_AUTO_OLED = true

    /** 한 배치에 넣을 수 있는 스텝 종류 — 중첩 `batch`와 토렌트 명령은 제외한다. */
    val STEP_COMMANDS: List<String> = listOf(
        "open", "wait", "click", "tap_selector", "type", "scroll", "eval", "state", "screenshot",
        "sleep", "wake", "standby", "resume", "oled", "light_mode",
    )

    fun parse(command: RelayCommand): BatchParse {
        if (command.cmd != CommandName.BATCH) {
            return BatchParse.Invalid("batch 명령이 아닙니다")
        }
        val args = command.args
        val rawSteps = args["steps"]
        if (rawSteps !is List<*>) {
            return BatchParse.Invalid("batch에는 steps 배열(1개 이상)이 필요합니다")
        }
        if (rawSteps.isEmpty()) {
            return BatchParse.Invalid("batch에는 steps 배열(1개 이상)이 필요합니다")
        }
        if (rawSteps.size > MAX_STEPS) {
            return BatchParse.Invalid("batch의 steps는 최대 ${MAX_STEPS}개입니다")
        }

        val stopOnError = when (val raw = args["stopOnError"]) {
            null -> DEFAULT_STOP_ON_ERROR
            is Boolean -> raw
            else -> return BatchParse.Invalid("batch의 stopOnError는 true/false여야 합니다")
        }

        val timeoutMs = when (val raw = args["timeoutMs"]) {
            null -> DEFAULT_TIMEOUT_MS
            is Number -> {
                val value = raw.toDouble()
                if (value.isNaN() || value.isInfinite() || value <= 0.0) {
                    return BatchParse.Invalid("batch의 timeoutMs는 양수여야 합니다")
                }
                value.toLong().coerceIn(1L, MAX_TIMEOUT_MS)
            }
            else -> return BatchParse.Invalid("batch의 timeoutMs는 양수여야 합니다")
        }

        val autoOled = when (val raw = args["autoOled"]) {
            null -> DEFAULT_AUTO_OLED
            is Boolean -> raw
            else -> return BatchParse.Invalid("batch의 autoOled는 true/false여야 합니다")
        }
        val autoOledOnErrors = when (val raw = args["autoOledOnErrors"]) {
            null -> false
            is Boolean -> raw
            else -> return BatchParse.Invalid("batch의 autoOledOnErrors는 true/false여야 합니다")
        }

        val steps = ArrayList<BatchStep>(rawSteps.size)
        for (index in rawSteps.indices) {
            val parsed = parseStep(rawSteps[index], index, command)
            if (parsed is StepParse.Invalid) return BatchParse.Invalid(parsed.reason)
            steps.add((parsed as StepParse.Ok).step)
        }
        return BatchParse.Ok(
            BatchRequest(
                steps = steps,
                stopOnError = stopOnError,
                timeoutMs = timeoutMs,
                autoOled = autoOled,
                autoOledOnErrors = autoOledOnErrors,
            ),
        )
    }

    private sealed class StepParse {
        data class Ok(val step: BatchStep) : StepParse()
        data class Invalid(val reason: String) : StepParse()
    }

    private fun parseStep(raw: Any?, index: Int, parent: RelayCommand): StepParse {
        val label = "batch steps[$index]"
        val map = when (raw) {
            is Map<*, *> -> raw.entries.associate { it.key.toString() to it.value }
            else -> return StepParse.Invalid("$label 는 JSON 객체여야 합니다")
        }
        val rawType = (map["type"] as? String) ?: (map["cmd"] as? String)
        if (rawType.isNullOrBlank() || rawType !in STEP_COMMANDS) {
            return StepParse.Invalid("$label 의 type이 올바르지 않습니다 (${STEP_COMMANDS.joinToString(", ")})")
        }

        val nested = map["args"]
        if (nested != null && nested !is Map<*, *>) {
            return StepParse.Invalid("$label.args는 JSON 객체여야 합니다")
        }
        val stepArgs = LinkedHashMap<String, Any?>()
        for ((key, value) in map) {
            if (key == "type" || key == "cmd" || key == "args") continue
            stepArgs[key] = value
        }
        if (nested is Map<*, *>) {
            for ((key, value) in nested) stepArgs[key.toString()] = value
        }

        // v0.7.1 — 스텝 선택 옵션(skipIf·retries·retryDelayMs).
        val skipIf = when (val raw = stepArgs["skipIf"]) {
            null -> null
            is String -> raw.trim().takeIf { it.isNotEmpty() }
                ?: return StepParse.Invalid("$label 의 skipIf는 비어 있지 않은 selector 문자열이어야 합니다")
            else -> return StepParse.Invalid("$label 의 skipIf는 비어 있지 않은 selector 문자열이어야 합니다")
        }
        if (skipIf != null && skipIf.length > 2_000) {
            return StepParse.Invalid("$label 의 skipIf가 너무 깁니다")
        }
        val retries = when (val raw = stepArgs["retries"]) {
            null -> 0
            is Number -> {
                val value = raw.toDouble()
                if (value.isNaN() || value.isInfinite() || value != value.toLong().toDouble() || value < 0.0 || value > MAX_STEP_RETRIES.toDouble()) {
                    return StepParse.Invalid("$label 의 retries는 0~$MAX_STEP_RETRIES 사이의 정수여야 합니다")
                }
                value.toInt()
            }
            else -> return StepParse.Invalid("$label 의 retries는 0~$MAX_STEP_RETRIES 사이의 정수여야 합니다")
        }
        val retryDelayMs = when (val raw = stepArgs["retryDelayMs"]) {
            null -> DEFAULT_STEP_RETRY_DELAY_MS
            is Number -> {
                val value = raw.toDouble()
                if (value.isNaN() || value.isInfinite() || value < 0.0 || value > MAX_STEP_RETRY_DELAY_MS.toDouble()) {
                    return StepParse.Invalid("$label 의 retryDelayMs는 0~$MAX_STEP_RETRY_DELAY_MS 사이의 숫자여야 합니다")
                }
                value.toLong()
            }
            else -> return StepParse.Invalid("$label 의 retryDelayMs는 0~$MAX_STEP_RETRY_DELAY_MS 사이의 숫자여야 합니다")
        }

        if (rawType == STEP_WAIT) {
            val msRaw = stepArgs["ms"]
            val ms = (msRaw as? Number)?.toDouble()
            if (ms == null || ms.isNaN() || ms.isInfinite() || ms < 0.0 || ms > MAX_TIMEOUT_MS.toDouble()) {
                return StepParse.Invalid(
                    "$label(wait)의 ms는 0~${MAX_TIMEOUT_MS} 사이의 숫자여야 합니다",
                )
            }
            return StepParse.Ok(
                BatchStep(
                    index = index,
                    type = STEP_WAIT,
                    cmd = null,
                    args = stepArgs,
                    waitMs = ms.toLong(),
                    skipIf = skipIf,
                    retries = retries,
                    retryDelayMs = retryDelayMs,
                ),
            )
        }

        val cmd = CommandName.fromWire(rawType)
            ?: return StepParse.Invalid("$label 의 type이 올바르지 않습니다: $rawType")
        val synthetic = RelayCommand(id = parent.id, cmd = cmd, args = stepArgs, at = parent.at)
        val invalid = CommandParser.validate(synthetic)
        if (invalid != null) return StepParse.Invalid("$label($rawType): $invalid")
        return StepParse.Ok(
            BatchStep(
                index = index,
                type = rawType,
                cmd = cmd,
                args = stepArgs,
                skipIf = skipIf,
                retries = retries,
                retryDelayMs = retryDelayMs,
            ),
        )
    }

    /** 스텝 결과 한 항목. 필드는 항상 모두 들어간다(성공이면 error=null, 실패면 value=null). */
    fun stepResult(
        index: Int,
        type: String,
        ok: Boolean,
        durationMs: Long,
        value: Any?,
        error: String?,
    ): Map<String, Any?> = linkedMapOf(
        "index" to index,
        "type" to type,
        "ok" to ok,
        "durationMs" to durationMs.coerceAtLeast(0L),
        "value" to if (ok) value else null,
        "error" to if (ok) null else error,
    )

    /**
     * 스텝 결과 배열을 최종 [CommandOutcome.Batch]로 묶는다.
     * 하나라도 실패하면 전체 `ok=false`이고, 첫 실패 스텝을 사람이 읽을 수 있는 문구로 남긴다.
     */
    fun outcome(results: List<Map<String, Any?>>): CommandOutcome.Batch {
        val failed = results.firstOrNull { it["ok"] != true }
        if (failed == null) return CommandOutcome.Batch(results, ok = true, error = null)
        val index = (failed["index"] as? Number)?.toInt() ?: 0
        val type = failed["type"]?.toString().orEmpty()
        val reason = failed["error"]?.toString().orEmpty().ifBlank { "스텝 실패" }
        return CommandOutcome.Batch(
            steps = results,
            ok = false,
            error = "${index + 1}번째 스텝($type) 실패: $reason",
        )
    }

    /** 전체 타임아웃으로 끊겼을 때 남는 실패 사유. */
    fun timeoutError(timeoutMs: Long): String = "배치 전체 시간 초과(${timeoutMs}ms)"

    /**
     * v0.7.1 — 완료 검증(P0). "마지막 tap이 성공했다"가 아니라 **모든 예정 스텝의 결과가 계산됐는지**를 본다.
     * - 결과 개수가 예정 수와 같고, `index`가 0..expected-1을 빠짐·중복 없이 덮으며,
     * - 각 항목에 불리언 `ok`와 오류 문자열(실패일 때 비어 있지 않음)이 있는가.
     */
    data class BatchVerification(val ok: Boolean, val reason: String?, val processed: Int)

    fun verifyResults(results: List<Map<String, Any?>>, expectedCount: Int): BatchVerification {
        if (results.size != expectedCount) {
            return BatchVerification(
                ok = false,
                reason = "결과 개수 불일치(예정 ${expectedCount}, 기록 ${results.size})",
                processed = results.size,
            )
        }
        val seen = HashSet<Int>()
        for (item in results) {
            val index = (item["index"] as? Number)?.toInt()
                ?: return BatchVerification(false, "결과 항목에 index가 없습니다", results.size)
            if (index < 0 || index >= expectedCount) {
                return BatchVerification(false, "결과 index 범위 초과($index)", results.size)
            }
            if (!seen.add(index)) return BatchVerification(false, "결과 index 중복($index)", results.size)
            if (item["ok"] !is Boolean) return BatchVerification(false, "결과 ok가 불리언이 아닙니다($index)", results.size)
            if (item["ok"] == false && (item["error"]?.toString().isNullOrBlank())) {
                return BatchVerification(false, "실패 결과에 이유가 없습니다($index)", results.size)
            }
        }
        return BatchVerification(ok = true, reason = null, processed = results.size)
    }

    /**
     * v0.7.1 — 자동 `oled:true` 전환 조건(P0 §6).
     * `COMPLETED`(또는 `autoOledOnErrors`가 켜진 `COMPLETED_WITH_ERRORS`) AND
     * 예정 == 완료+실패+건너뜀 AND pendingCommands == 0 AND pendingRetries == 0 AND 최종 결과 검증 완료.
     * `FAILED`·`PAUSED`·`RUNNING` 등에서는 절대 켜지 않는다.
     */
    fun shouldAutoOled(
        status: BatchState,
        expectedCount: Int,
        completedCount: Int,
        failedCount: Int,
        skippedCount: Int,
        pendingCommands: Int,
        pendingRetries: Int,
        verified: Boolean,
        autoOled: Boolean,
        autoOledOnErrors: Boolean = false,
    ): Boolean {
        if (!autoOled) return false
        val statusAllows = status == BatchState.COMPLETED ||
            (status == BatchState.COMPLETED_WITH_ERRORS && autoOledOnErrors)
        if (!statusAllows) return false
        if (!verified) return false
        if (pendingCommands != 0 || pendingRetries != 0) return false
        if (expectedCount != completedCount + failedCount + skippedCount) return false
        if (expectedCount <= 0) return false
        return true
    }
}

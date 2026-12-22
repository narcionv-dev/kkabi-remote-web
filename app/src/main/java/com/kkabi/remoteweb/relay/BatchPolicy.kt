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
) {
    val isWait: Boolean get() = type == BatchPolicy.STEP_WAIT
}

data class BatchRequest(
    val steps: List<BatchStep>,
    val stopOnError: Boolean,
    val timeoutMs: Long,
)

object BatchPolicy {

    const val MAX_STEPS = 30
    /** 전체 타임아웃 상한 — 이보다 큰 값은 30초로 클램프한다. */
    const val MAX_TIMEOUT_MS = 30_000L
    const val DEFAULT_TIMEOUT_MS = 30_000L
    const val DEFAULT_STOP_ON_ERROR = true
    const val STEP_WAIT = "wait"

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

        val steps = ArrayList<BatchStep>(rawSteps.size)
        for (index in rawSteps.indices) {
            val parsed = parseStep(rawSteps[index], index, command)
            if (parsed is StepParse.Invalid) return BatchParse.Invalid(parsed.reason)
            steps.add((parsed as StepParse.Ok).step)
        }
        return BatchParse.Ok(BatchRequest(steps = steps, stopOnError = stopOnError, timeoutMs = timeoutMs))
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

        if (rawType == STEP_WAIT) {
            val msRaw = stepArgs["ms"]
            val ms = (msRaw as? Number)?.toDouble()
            if (ms == null || ms.isNaN() || ms.isInfinite() || ms < 0.0 || ms > MAX_TIMEOUT_MS.toDouble()) {
                return StepParse.Invalid(
                    "$label(wait)의 ms는 0~${MAX_TIMEOUT_MS} 사이의 숫자여야 합니다",
                )
            }
            return StepParse.Ok(
                BatchStep(index = index, type = STEP_WAIT, cmd = null, args = stepArgs, waitMs = ms.toLong()),
            )
        }

        val cmd = CommandName.fromWire(rawType)
            ?: return StepParse.Invalid("$label 의 type이 올바르지 않습니다: $rawType")
        val synthetic = RelayCommand(id = parent.id, cmd = cmd, args = stepArgs, at = parent.at)
        val invalid = CommandParser.validate(synthetic)
        if (invalid != null) return StepParse.Invalid("$label($rawType): $invalid")
        return StepParse.Ok(BatchStep(index = index, type = rawType, cmd = cmd, args = stepArgs))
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
}

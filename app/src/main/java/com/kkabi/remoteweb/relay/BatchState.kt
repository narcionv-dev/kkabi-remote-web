package com.kkabi.remoteweb.relay

/**
 * `batch` 완료 상태머신(v0.7.1 P0 — 순수 Kotlin).
 *
 * "마지막 tap이 실행됐다"와 "딸깍 작업이 정말 끝났다"를 구분하기 위한 상태다.
 * ```
 * IDLE → RUNNING → VERIFYING → COMPLETED / COMPLETED_WITH_ERRORS → (자동 oled) → OLED_ON
 *          │  └──(일시 실패·재시도 대기)──→ PAUSED → RESUMING → RUNNING
 *          └──(중단·시간 초과·검증 실패)──→ FAILED
 * ```
 * - 자동 OLED(`oled:true`)는 **VERIFYING을 통과한 COMPLETED**(또는 `autoOledOnErrors`가 켜졌을 때
 *   `COMPLETED_WITH_ERRORS`)이고, 예정 스텝 수 = 완료+실패+건너뜀, 대기 중 재시도·명령 0, 결과 검증 완료일
 *   때만 요청한다. `FAILED`·`PAUSED`에서는 절대 켜지 않는다.
 * - `batch.status` 등 결과 요약은 `POST /result`의 선택 최상위 필드 `batch`로 실린다(기존 `data` 배열 계약 유지).
 */
enum class BatchState(val wire: String) {
    IDLE("IDLE"),
    RUNNING("RUNNING"),
    VERIFYING("VERIFYING"),
    COMPLETED("COMPLETED"),
    COMPLETED_WITH_ERRORS("COMPLETED_WITH_ERRORS"),
    FAILED("FAILED"),
    PAUSED("PAUSED"),
    RESUMING("RESUMING"),
    OLED_ON("OLED_ON"),
    ;

    /** 더 이상 진행하지 않는 끝 상태. */
    val terminal: Boolean
        get() = this == COMPLETED || this == COMPLETED_WITH_ERRORS || this == FAILED || this == OLED_ON

    companion object {
        fun fromWire(raw: String?): BatchState? = entries.firstOrNull { it.wire == raw }
    }
}

/** batch 진행 스냅샷 — `toResultMap()`이 `POST /result`의 `batch` 필드가 된다. */
data class BatchProgress(
    val batchId: String,
    val status: BatchState,
    val expectedCount: Int,
    val completedCount: Int,
    val failedCount: Int,
    val skippedCount: Int,
    val startedAt: Long,
    val completedAt: Long,
    val oledRequested: Boolean,
    val verified: Boolean,
)

/**
 * 한 batch의 상태를 들고 가는 순수 상태머신. 스레드 안전은 호출자(메인 핸들러)가 보장한다.
 *
 * @param expectedCount 예정 스텝 수(`steps.size`)
 * @param autoOled 완료 검증 뒤 `oled:true` 자동 전환 여부(기본 true)
 * @param autoOledOnErrors `COMPLETED_WITH_ERRORS`에서도 자동 전환할지(기본 false)
 */
class BatchStateMachine(
    private val batchId: String,
    val expectedCount: Int,
    private val startedAt: Long,
    private val autoOled: Boolean = true,
    private val autoOledOnErrors: Boolean = false,
) {
    private var state: BatchState = BatchState.IDLE
    private var completedCount: Int = 0
    private var failedCount: Int = 0
    private var skippedCount: Int = 0
    private var pendingRetries: Int = 0
    private var oledRequested: Boolean = false
    private var completedAt: Long = 0L
    private var verified: Boolean = false
    private var pausedReason: String? = null

    val current: BatchState get() = state
    val pendingRetryCount: Int get() = pendingRetries
    val processedCount: Int get() = completedCount + failedCount + skippedCount
    val pauseReason: String? get() = pausedReason
    val isOledRequested: Boolean get() = oledRequested

    /** IDLE → RUNNING. */
    fun start(): Boolean {
        if (state != BatchState.IDLE) return false
        state = BatchState.RUNNING
        return true
    }

    /** RUNNING에서 한 스텝이 성공했다. */
    fun onStepCompleted(): Boolean {
        if (state != BatchState.RUNNING) return false
        completedCount += 1
        return true
    }

    /** RUNNING에서 한 스텝을 이미 완료돼 있어 건너뛰었다(`skipIf`). */
    fun onStepSkipped(): Boolean {
        if (state != BatchState.RUNNING) return false
        skippedCount += 1
        return true
    }

    /** RUNNING에서 한 스텝이 재시도까지 다 실패했다. */
    fun onStepFailed(): Boolean {
        if (state != BatchState.RUNNING) return false
        failedCount += 1
        return true
    }

    /**
     * 일시 실패로 그 스텝을 곧 다시 시도한다 — RUNNING → PAUSED(대기 중 재시도 1).
     * 전체 타임아웃 안에서만 쓴다. 재시도 횟수가 남지 않으면 [onStepFailed]를 쓴다.
     */
    fun onStepRetryScheduled(reason: String? = null): Boolean {
        if (state != BatchState.RUNNING) return false
        pendingRetries += 1
        pausedReason = reason
        state = BatchState.PAUSED
        return true
    }

    /** 재시도 시각이 됐다 — PAUSED → RESUMING. 실제 실행을 시작하면 [onRetryStarted]로 RUNNING. */
    fun onRetryStarting(): Boolean {
        if (state != BatchState.PAUSED) return false
        state = BatchState.RESUMING
        return true
    }

    /** RESUMING → RUNNING(재시도 스텝 실행 시작). */
    fun onRetryStarted(): Boolean {
        if (state != BatchState.RESUMING) return false
        if (pendingRetries > 0) pendingRetries -= 1
        pausedReason = null
        state = BatchState.RUNNING
        return true
    }

    /** 모든 예정 스텝이 처리됐다 — RUNNING → VERIFYING. */
    fun beginVerify(): Boolean {
        if (state != BatchState.RUNNING) return false
        state = BatchState.VERIFYING
        return true
    }

    /**
     * 완료 검증. 다음을 모두 만족해야 COMPLETED/COMPLETED_WITH_ERRORS다.
     * - 예정 스텝 수 == 완료 + 실패 + 건너뜀
     * - 대기 중 재시도 0, 대기 중 명령(pendingCommands) 0
     * - 마지막 스텝 결과 확인됨(lastResultConfirmed)
     * 하나라도 어긋나면 FAILED(또는 대기 중 재시도가 있으면 PAUSED)로 닫는다.
     */
    fun verify(
        pendingCommands: Int = 0,
        lastResultConfirmed: Boolean = true,
        now: Long = 0L,
    ): BatchState {
        if (state != BatchState.VERIFYING) return state
        if (pendingRetries > 0 || pendingCommands > 0) {
            state = BatchState.PAUSED
            pausedReason = "검증 시점에 대기 중 작업이 있습니다"
            return state
        }
        val accounted = expectedCount == completedCount + failedCount + skippedCount
        if (!accounted || !lastResultConfirmed) {
            state = BatchState.FAILED
            completedAt = now
            verified = false
            return state
        }
        verified = true
        completedAt = now
        state = if (failedCount == 0) BatchState.COMPLETED else BatchState.COMPLETED_WITH_ERRORS
        return state
    }

    /** 중단·시간 초과·검증 불가 — FAILED. 이미 끝 상태면 그대로 둔다. */
    fun fail(now: Long = 0L): BatchState {
        if (state.terminal) return state
        state = BatchState.FAILED
        completedAt = now
        verified = false
        return state
    }

    /**
     * 완료 검증을 통과한 batch에서만 자동 `oled:true`를 허용한다.
     * 조건: COMPLETED(또는 autoOledOnErrors가 켜진 COMPLETED_WITH_ERRORS) · autoOled ·
     * 예정 == 완료+실패+건너뜀 · pendingCommands 0 · pendingRetries 0 · verified · 아직 요청 전.
     */
    fun requestOled(now: Long, pendingCommands: Int = 0): Boolean {
        if (oledRequested) return true
        val allows = BatchPolicy.shouldAutoOled(
            status = state,
            expectedCount = expectedCount,
            completedCount = completedCount,
            failedCount = failedCount,
            skippedCount = skippedCount,
            pendingCommands = pendingCommands,
            pendingRetries = pendingRetries,
            verified = verified,
            autoOled = autoOled,
            autoOledOnErrors = autoOledOnErrors,
        )
        if (!allows) return false
        oledRequested = true
        if (state == BatchState.COMPLETED || state == BatchState.COMPLETED_WITH_ERRORS) {
            state = BatchState.OLED_ON
        }
        if (completedAt == 0L) completedAt = now
        return true
    }

    fun progress(): BatchProgress = BatchProgress(
        batchId = batchId,
        status = state,
        expectedCount = expectedCount,
        completedCount = completedCount,
        failedCount = failedCount,
        skippedCount = skippedCount,
        startedAt = startedAt,
        completedAt = completedAt,
        oledRequested = oledRequested,
        verified = verified,
    )

    /** `POST /result`의 선택 최상위 필드 `batch`가 되는 요약 맵. 필드를 항상 모두 포함한다. */
    fun toResultMap(): Map<String, Any?> {
        val p = progress()
        return linkedMapOf(
            "batchId" to p.batchId,
            "status" to p.status.wire,
            "expectedCount" to p.expectedCount,
            "completedCount" to p.completedCount,
            "failedCount" to p.failedCount,
            "skippedCount" to p.skippedCount,
            "startedAt" to p.startedAt,
            "completedAt" to p.completedAt,
            "oledRequested" to p.oledRequested,
        )
    }
}

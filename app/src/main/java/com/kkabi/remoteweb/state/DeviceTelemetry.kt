package com.kkabi.remoteweb.state

/**
 * v0.7.1 P2 최소 유틸 — 데이터 사용량(TrafficStats)과 배터리/발열 참고 지표(순수 Kotlin).
 *
 * 이번 버전에서는 **관찰·표시만** 한다(자동 일시정지 같은 동작 개입은 v0.8.x 후보).
 * 값·정책은 Android 클래스에 기대지 않아 JVM 테스트로 검증한다.
 */
data class TrafficSnapshot(
    val sessionRxBytes: Long,
    val sessionTxBytes: Long,
    val todayRxBytes: Long,
    val todayTxBytes: Long,
) {
    fun toStateMap(): Map<String, Any?> = linkedMapOf(
        "sessionRx" to sessionRxBytes,
        "sessionTx" to sessionTxBytes,
        "todayRx" to todayRxBytes,
        "todayTx" to todayTxBytes,
    )
}

object TrafficPolicy {
    /** 기기 재부팅 등으로 현재 누적값이 기준선보다 작아지면 0으로 본다(음수 금지). */
    fun delta(current: Long, baseline: Long): Long {
        if (current < 0 || baseline < 0) return 0L
        return (current - baseline).coerceAtLeast(0L)
    }

    fun snapshot(
        totalRx: Long,
        totalTx: Long,
        sessionBaseRx: Long,
        sessionBaseTx: Long,
        todayBaseRx: Long,
        todayBaseTx: Long,
    ): TrafficSnapshot = TrafficSnapshot(
        sessionRxBytes = delta(totalRx, sessionBaseRx),
        sessionTxBytes = delta(totalTx, sessionBaseTx),
        todayRxBytes = delta(totalRx, todayBaseRx),
        todayTxBytes = delta(totalTx, todayBaseTx),
    )

    /** 날짜가 바뀌었으면 오늘의 기준선을 현재 누적값으로 다시 잡는다. */
    fun todayBaseline(todayKey: String, storedKey: String?, totalRx: Long, totalTx: Long): Pair<Long, Long>? =
        if (storedKey == todayKey) null else Pair(totalRx.coerceAtLeast(0L), totalTx.coerceAtLeast(0L))
}

/** 배터리·충전·발열 상태 참고값. `thermalStatus`는 Android `PowerManager.THERMAL_STATUS_*` 값이다. */
data class PowerSample(
    val batteryPercent: Int,
    val charging: Boolean,
    val thermalStatus: Int,
)

object PowerGuardPolicy {
    const val THERMAL_NONE = 0
    const val THERMAL_LIGHT = 1
    const val THERMAL_MODERATE = 2
    const val THERMAL_SEVERE = 4
    const val THERMAL_CRITICAL = 5
    const val THERMAL_EMERGENCY = 6
    const val THERMAL_SHUTDOWN = 7

    fun evaluate(sample: PowerSample): Map<String, Any?> {
        val thermal = when {
            sample.thermalStatus >= THERMAL_SEVERE -> "SEVERE"
            sample.thermalStatus >= THERMAL_MODERATE -> "MODERATE"
            sample.thermalStatus >= THERMAL_LIGHT -> "LIGHT"
            else -> "NONE"
        }
        val level = when {
            sample.thermalStatus >= THERMAL_SEVERE || (sample.batteryPercent in 0..9 && !sample.charging) -> "CRITICAL"
            sample.thermalStatus >= THERMAL_MODERATE || (sample.batteryPercent in 0..19 && !sample.charging) -> "WARN"
            else -> "OK"
        }
        return linkedMapOf(
            "batteryPercent" to sample.batteryPercent.coerceIn(0, 100),
            "charging" to sample.charging,
            "thermal" to thermal,
            "level" to level,
        )
    }
}

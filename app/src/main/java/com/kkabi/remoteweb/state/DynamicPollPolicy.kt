package com.kkabi.remoteweb.state

/**
 * 동적 폴링 간격 정책(v0.6.0 — 속도·KV 절약).
 *
 * 고정 3초 폴링은 대기 중에도 하루 28,800회의 `GET /next`를 만든다. 그래서 다음처럼 나눈다.
 *
 * | 상황 | 간격 | 뜻 |
 * | --- | --- | --- |
 * | 명령 실행 중 | 0.75초 | 결과를 빨리 돌려주고 다음 명령도 바로 받는다 |
 * | 마지막 명령 완료 후 30초 유예 창(`activeUntil`) | 0.75초 | 연속 동작(클릭→입력→확인)을 빠르게 이어 간다 |
 * | 유휴(활성 모드, 유예 창 밖) | 7초 | 새 명령이 와도 몇 초 안에 받고, 요청 수는 약 1/4로 줄인다 |
 * | 저전력 대기(`sleep`·`standby`) | 30초 | `wake`·`resume`은 계속 받는다 |
 *
 * 유예 창은 마지막 명령이 **끝난 시각**부터 30초다([activeUntil]). 명령을 하나 받을 때마다
 * 창이 다시 30초로 늘어나므로 연달아 보내는 작업은 0.75초 간격으로 이어진다.
 *
 * Android 클래스에 기대지 않아 JVM 단위 테스트로 그대로 검증한다.
 */
object DynamicPollPolicy {

    /** 작업 실행 중·유예 창 안의 확인 간격(ms) — 0.5~1초 범위 안. */
    const val ACTIVE_INTERVAL_MILLIS = 750L

    /** 유휴(활성 모드) 확인 간격(ms) — 5~10초 범위 안. */
    const val IDLE_INTERVAL_MILLIS = 7_000L

    /** 마지막 명령 완료 뒤 빠른 확인을 유지하는 유예 창(ms). */
    const val GRACE_WINDOW_MILLIS = 30_000L

    /** 저전력 대기(`sleep`·`standby`) 확인 간격(ms). */
    const val STANDBY_INTERVAL_MILLIS = 30_000L

    /** 폴링 간격으로 허용하는 하한(ms) — 실수로 0에 가까운 간격을 만들지 않는다. */
    const val MIN_INTERVAL_MILLIS = 500L

    /** 명령이 [completedAtMillis]에 끝났을 때 유예 창이 끝나는 시각. */
    fun activeUntil(completedAtMillis: Long): Long = completedAtMillis + GRACE_WINDOW_MILLIS

    /** 지금이 유예 창 안인가. */
    fun isGraceActive(nowMillis: Long, activeUntilMillis: Long): Boolean =
        activeUntilMillis > 0L && nowMillis < activeUntilMillis

    /**
     * 지금 확인해야 할 간격(ms).
     *
     * @param executing 명령을 실행 중인가
     * @param standby 저전력 대기(`sleep`·`standby`)인가 — 대기 중에는 유예 창보다 30초가 우선이다
     */
    fun intervalMillis(
        nowMillis: Long,
        activeUntilMillis: Long,
        executing: Boolean,
        standby: Boolean,
    ): Long = when {
        standby -> STANDBY_INTERVAL_MILLIS
        executing || isGraceActive(nowMillis, activeUntilMillis) -> ACTIVE_INTERVAL_MILLIS
        else -> IDLE_INTERVAL_MILLIS
    }.coerceAtLeast(MIN_INTERVAL_MILLIS)
}

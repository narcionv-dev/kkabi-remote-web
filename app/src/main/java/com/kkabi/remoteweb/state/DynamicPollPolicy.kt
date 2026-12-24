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
 * **v0.8.4 0.75초 폴링 상한** — DO+REST 1단계에서 0.75초 폴링이 하루 종일 이어지면 115,200회/일로
 * 무료 요청 한도를 넘기 쉽다. 그래서 초고빈도(0.75초) 구간에는 [PollCapGuard]가 두 상한을 건다:
 * ① 빠른 폴링 중 연속 빈 응답 [MAX_EMPTY_FAST_POLLS]회, ② 한 번 열린 빠른 폴링 구간 누적
 * [MAX_FAST_BURST_MILLIS]. 상한에 걸리면 [FALLBACK_INTERVAL_MILLIS](3초) 이상으로 내리고,
 * 마지막 명령 뒤 [FAST_RESET_QUIET_MILLIS] 동안 조용하면 새 burst를 허용한다.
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

    /** v0.8.4 — 한 번 열린 빠른(0.75초) 폴링 구간의 누적 상한(ms). 넘기면 3초 이상으로 내린다. */
    const val MAX_FAST_BURST_MILLIS = 60_000L

    /** v0.8.4 — 빠른 폴링 중 연속 빈 응답(명령 없음) 허용 횟수. 넘기면 3초 이상으로 내린다. */
    const val MAX_EMPTY_FAST_POLLS = 8

    /** v0.8.4 — 상한에 걸렸을 때의 최소 간격(ms) — 기본 유휴 7초보다 빠르되 3초 아래로는 내리지 않는다. */
    const val FALLBACK_INTERVAL_MILLIS = 3_000L

    /** v0.8.4 — 상한을 풀기 전 필요한 조용한 시간(ms). 마지막 명령 뒤 이만큼 지나야 새 burst를 연다. */
    const val FAST_RESET_QUIET_MILLIS = 60_000L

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

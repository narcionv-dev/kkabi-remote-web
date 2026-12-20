package com.kkabi.remoteweb.relay

/**
 * 폴링 실패 시 지수 백오프.
 *
 * 정상 주기는 동적 폴링(작업 중·유예 창 0.75초 / 유휴 7초)이지만, 릴레이가 죽었거나 회선이 끊긴
 * 상태에서 계속 두드리면 배터리와 Worker 요청 한도만 축낸다. 실패가 이어지면 3초 → 6초 → 12초 …
 * 최대 60초까지 늘리고, 성공하는 순간 [reset]으로 3초로 돌아온다.
 */
class PollBackoff(
    private val baseMillis: Long = BASE_MILLIS,
    private val maxMillis: Long = MAX_MILLIS,
    private val factor: Int = 2,
) {

    private var failures: Int = 0

    val attempt: Int get() = failures

    /** 다음 시도까지 기다릴 시간(ms). 호출할 때마다 실패 횟수가 하나 늘어난다. */
    fun nextDelayMillis(): Long {
        failures += 1
        var delay = baseMillis
        repeat(failures - 1) {
            if (delay >= maxMillis) return@repeat
            delay *= factor.toLong()
        }
        return delay.coerceIn(baseMillis, maxMillis)
    }

    fun reset() {
        failures = 0
    }

    companion object {
        const val BASE_MILLIS = 3_000L
        const val MAX_MILLIS = 60_000L
    }
}

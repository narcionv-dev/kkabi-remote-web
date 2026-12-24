package com.kkabi.remoteweb.state

/**
 * v0.8.4 — 0.75초 초고빈도 폴링 상한 가드.
 *
 * `DynamicPollPolicy`는 명령 직후 30초 유예 창 동안 0.75초 폴링을 허용한다. 명령이 계속
 * 들어오면 유예 창이 매번 다시 열려 0.75초 폴링이 끝없이 이어질 수 있고, 750ms 폴링은
 * 하루 115,200회로 Cloudflare DO 무료 요청 한도(10만/일)를 넘는다. 그래서 [RelayPoller]는
 * 간격을 정할 때 이 가드를 함께 통과시킨다.
 *
 * - **짧은 burst**: 빠른 폴링 중 빈 응답(명령 없음)이 [maxEmptyFastPolls]회 연속이면
 *   (기본 8회 ≈ 6초) [fallbackIntervalMillis](기본 3초) 이상으로 내린다. 명령을 받으면
 *   빈 응답 횟수는 다시 0이 되어 연달아 오는 명령은 그대로 0.75초로 받는다.
 * - **누적 상한**: 한 번 열린 빠른 폴링 구간이 [maxFastBurstMillis](기본 60초)를 넘기면
 *   명령이 계속 와도 0.75초로 고착되지 않도록 3초 이상으로 내린다.
 * - **복귀**: 원래 간격이 유휴([DynamicPollPolicy.IDLE_INTERVAL_MILLIS] 등 빠른 간격이 아닌 값)이고
 *   마지막 명령 뒤 [resetQuietMillis](기본 60초)가 지나면 상한과 burst를 풀어, 다음 명령부터
 *   다시 0.75초 burst를 쓸 수 있다.
 *
 * 상태는 폴러 스레드가 갱신하고 화면·`state` 조회가 읽으므로 [Synchronized]로 보호한다.
 * Android 클래스에 기대지 않아 JVM 단위 테스트로 검증한다.
 */
class PollCapGuard(
    private val maxFastBurstMillis: Long = DynamicPollPolicy.MAX_FAST_BURST_MILLIS,
    private val maxEmptyFastPolls: Int = DynamicPollPolicy.MAX_EMPTY_FAST_POLLS,
    private val fallbackIntervalMillis: Long = DynamicPollPolicy.FALLBACK_INTERVAL_MILLIS,
    private val resetQuietMillis: Long = DynamicPollPolicy.FAST_RESET_QUIET_MILLIS,
) {

    /** 지금 빠른(0.75초) 폴링 구간이 시작된 시각. [NO_TIME]이면 아직 구간이 없다. */
    private var fastBurstSinceMillis: Long = NO_TIME

    /** 현재 빠른 폴링 구간에서 이어지고 있는 빈 응답(명령 없음) 횟수. */
    private var emptyFastPolls: Int = 0

    /** 상한에 걸려 조용한 시간이 지날 때까지 빠른 간격을 막고 있는가. */
    private var capped: Boolean = false

    /** 마지막으로 명령을 받은(또는 처리한) 시각. [NO_TIME]이면 아직 없다. */
    private var lastCommandAtMillis: Long = NO_TIME

    private var capReasonText: String? = null

    /** 지금 상한이 걸려 있으면 그 이유. 풀렸으면 `null`. */
    @Synchronized
    fun capReason(): String? = capReasonText

    /** 명령을 받았거나 처리 결과를 돌려줄 때 알린다 — 빈 응답 횟수를 0으로 되돌린다. */
    @Synchronized
    fun noteCommand(nowMillis: Long) {
        lastCommandAtMillis = nowMillis
        emptyFastPolls = 0
    }

    /**
     * 이번 폴링 결과를 반영하고 다음 확인 간격을 정한다.
     *
     * @param baseIntervalMillis [DynamicPollPolicy]가 정한 원래 간격
     * @param standby 저전력 대기인가 — 대기 간격(30초)은 상한과 무관하게 그대로 쓴다
     * @param emptyPoll 이번 응답이 명령 없는 빈 응답이었는가. 명령 처리 완료 직후처럼 새 폴링
     *   응답이 아니면 `false`로 부른다(빈 응답 횟수를 늘리지 않는다).
     */
    @Synchronized
    fun nextInterval(
        nowMillis: Long,
        baseIntervalMillis: Long,
        standby: Boolean,
        emptyPoll: Boolean,
    ): Long {
        maybeResetLocked(nowMillis, baseIntervalMillis)
        if (standby) return baseIntervalMillis
        if (baseIntervalMillis > DynamicPollPolicy.ACTIVE_INTERVAL_MILLIS) return baseIntervalMillis

        // 빠른 간격을 요청하는 구간만 burst로 센다.
        if (fastBurstSinceMillis == NO_TIME) {
            fastBurstSinceMillis = nowMillis
            emptyFastPolls = if (emptyPoll) 1 else 0
        } else if (emptyPoll) {
            emptyFastPolls += 1
        }
        if (!capped) {
            when {
                emptyFastPolls >= maxEmptyFastPolls -> {
                    capped = true
                    capReasonText = "연속 빈 폴링 ${emptyFastPolls}회"
                }

                nowMillis - fastBurstSinceMillis >= maxFastBurstMillis -> {
                    capped = true
                    capReasonText = "빠른 폴링 누적 상한 도달(${nowMillis - fastBurstSinceMillis}ms)"
                }
            }
        }
        return if (capped) maxOf(baseIntervalMillis, fallbackIntervalMillis) else baseIntervalMillis
    }

    /**
     * 화면·`state` 표시용 — 상태를 바꾸지 않고 지금 적용될 간격만 미리 계산한다.
     */
    @Synchronized
    fun previewInterval(nowMillis: Long, baseIntervalMillis: Long, standby: Boolean): Long {
        if (standby) return baseIntervalMillis
        if (baseIntervalMillis > DynamicPollPolicy.ACTIVE_INTERVAL_MILLIS) return baseIntervalMillis
        if (capped) return maxOf(baseIntervalMillis, fallbackIntervalMillis)
        val since = fastBurstSinceMillis
        if (since != NO_TIME && nowMillis - since >= maxFastBurstMillis) {
            return maxOf(baseIntervalMillis, fallbackIntervalMillis)
        }
        if (emptyFastPolls >= maxEmptyFastPolls) return maxOf(baseIntervalMillis, fallbackIntervalMillis)
        return baseIntervalMillis
    }

    /** 폴러 시작·중지 때 상태를 비운다. */
    @Synchronized
    fun reset() {
        fastBurstSinceMillis = NO_TIME
        emptyFastPolls = 0
        capped = false
        lastCommandAtMillis = NO_TIME
        capReasonText = null
    }

    /**
     * 원래 간격이 유휴이고 마지막 명령 뒤 [resetQuietMillis]가 지났으면 상한을 푼다.
     * 빠른 간격이 요청되는 구간(유예 창 안)에서는 풀지 않는다.
     */
    private fun maybeResetLocked(nowMillis: Long, baseIntervalMillis: Long) {
        if (fastBurstSinceMillis == NO_TIME && !capped) return
        if (baseIntervalMillis <= DynamicPollPolicy.ACTIVE_INTERVAL_MILLIS) return
        val reference = if (lastCommandAtMillis != NO_TIME) lastCommandAtMillis else fastBurstSinceMillis
        if (reference != NO_TIME && nowMillis - reference >= resetQuietMillis) {
            fastBurstSinceMillis = NO_TIME
            emptyFastPolls = 0
            capped = false
            lastCommandAtMillis = NO_TIME
            capReasonText = null
        }
    }

    private companion object {
        const val NO_TIME = -1L
    }
}

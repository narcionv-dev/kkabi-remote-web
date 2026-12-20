package com.kkabi.remoteweb.state

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class DynamicPollPolicyTest {

    @Test
    fun `상수 범위 — 작업 중 0_5~1초, 유휴 5~10초, 유예 30초`() {
        assertTrue(DynamicPollPolicy.ACTIVE_INTERVAL_MILLIS in 500L..1_000L)
        assertTrue(DynamicPollPolicy.IDLE_INTERVAL_MILLIS in 5_000L..10_000L)
        assertEquals(30_000L, DynamicPollPolicy.GRACE_WINDOW_MILLIS)
        assertEquals(30_000L, DynamicPollPolicy.STANDBY_INTERVAL_MILLIS)
    }

    @Test
    fun `명령 실행 중에는 0_75초로 확인한다`() {
        assertEquals(
            750L,
            DynamicPollPolicy.intervalMillis(
                nowMillis = 1_000L,
                activeUntilMillis = 0L,
                executing = true,
                standby = false,
            ),
        )
    }

    @Test
    fun `마지막 명령 완료 뒤 30초 유예 창 안이면 0_75초다`() {
        val completedAt = 10_000L
        val until = DynamicPollPolicy.activeUntil(completedAt)
        assertEquals(40_000L, until)
        assertTrue(DynamicPollPolicy.isGraceActive(completedAt + 1L, until))
        assertTrue(DynamicPollPolicy.isGraceActive(completedAt + 29_999L, until))
        assertEquals(
            750L,
            DynamicPollPolicy.intervalMillis(completedAt + 29_000L, until, executing = false, standby = false),
        )
    }

    @Test
    fun `유예 창이 끝나면 7초 유휴 간격으로 돌아간다`() {
        val until = DynamicPollPolicy.activeUntil(10_000L)
        assertFalse(DynamicPollPolicy.isGraceActive(until, until))
        assertEquals(
            7_000L,
            DynamicPollPolicy.intervalMillis(until, until, executing = false, standby = false),
        )
        assertEquals(
            7_000L,
            DynamicPollPolicy.intervalMillis(until + 60_000L, until, executing = false, standby = false),
        )
    }

    @Test
    fun `유예 창은 매 명령 완료마다 30초씩 다시 열린다`() {
        val first = DynamicPollPolicy.activeUntil(10_000L)
        val second = DynamicPollPolicy.activeUntil(first - 2_000L) // 창 안에서 명령이 완료됨
        assertEquals(30_000L + 38_000L, second)
        assertEquals(750L, DynamicPollPolicy.intervalMillis(first, second, executing = false, standby = false))
    }

    @Test
    fun `저전력 대기 중에는 유예 창이 있어도 30초가 우선이다`() {
        val until = DynamicPollPolicy.activeUntil(10_000L)
        assertEquals(
            30_000L,
            DynamicPollPolicy.intervalMillis(10_001L, until, executing = false, standby = true),
        )
        assertEquals(
            30_000L,
            DynamicPollPolicy.intervalMillis(10_001L, until, executing = true, standby = true),
        )
    }

    @Test
    fun `간격은 하한 500ms 아래로 내려가지 않는다`() {
        assertTrue(DynamicPollPolicy.MIN_INTERVAL_MILLIS >= 500L)
        assertTrue(DynamicPollPolicy.intervalMillis(0L, 0L, executing = true, standby = false) >= 500L)
    }
}

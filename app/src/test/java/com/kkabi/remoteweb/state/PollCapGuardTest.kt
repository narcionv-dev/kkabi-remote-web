package com.kkabi.remoteweb.state

import org.junit.Assert.assertEquals
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * v0.8.4 — 0.75초 초고빈도 폴링 상한 가드 테스트.
 */
class PollCapGuardTest {

    private val fast = DynamicPollPolicy.ACTIVE_INTERVAL_MILLIS
    private val idle = DynamicPollPolicy.IDLE_INTERVAL_MILLIS
    private val fallback = DynamicPollPolicy.FALLBACK_INTERVAL_MILLIS

    @Test
    fun `상수 — 상한 8회·60초, 복귀 3초 이상, 유예 60초`() {
        assertTrue(DynamicPollPolicy.MAX_EMPTY_FAST_POLLS in 4..12)
        assertTrue(DynamicPollPolicy.MAX_FAST_BURST_MILLIS in 30_000L..120_000L)
        assertTrue(fallback >= 3_000L)
        assertTrue(DynamicPollPolicy.FAST_RESET_QUIET_MILLIS >= 30_000L)
    }

    @Test
    fun `정상 — 명령 처리 직후 첫 폴링은 0_75초를 유지한다`() {
        val guard = PollCapGuard()
        val now = 10_000L
        guard.noteCommand(now)
        assertEquals(fast, guard.nextInterval(now, fast, standby = false, emptyPoll = false))
        assertNull(guard.capReason())
    }

    @Test
    fun `연속 빈 응답이 8회면 0_75초 대신 3초 이상으로 내린다`() {
        val guard = PollCapGuard()
        var now = 10_000L
        var interval = fast
        for (i in 1..DynamicPollPolicy.MAX_EMPTY_FAST_POLLS) {
            interval = guard.nextInterval(now, fast, standby = false, emptyPoll = true)
            if (i < DynamicPollPolicy.MAX_EMPTY_FAST_POLLS) {
                assertEquals("빈 응답 ${i}회는 아직 0.75초", fast, interval)
            }
            now += fast
        }
        assertEquals(fallback, interval)
        assertTrue(interval >= 3_000L)
        assertNotNull(guard.capReason())
    }

    @Test
    fun `명령이 오면 빈 응답 횟수가 초기화되어 다시 0_75초 burst를 쓴다`() {
        val guard = PollCapGuard()
        var now = 10_000L
        repeat(4) {
            guard.nextInterval(now, fast, standby = false, emptyPoll = true)
            now += fast
        }
        guard.noteCommand(now)
        assertEquals(fast, guard.nextInterval(now, fast, standby = false, emptyPoll = false))
        for (i in 1 until DynamicPollPolicy.MAX_EMPTY_FAST_POLLS) {
            now += fast
            assertEquals(fast, guard.nextInterval(now, fast, standby = false, emptyPoll = true))
        }
        now += fast
        assertEquals(fallback, guard.nextInterval(now, fast, standby = false, emptyPoll = true))
    }

    @Test
    fun `빠른 폴링 구간이 60초를 넘기면 명령이 계속 와도 3초로 내린다`() {
        val guard = PollCapGuard(maxFastBurstMillis = 60_000L)
        val start = 10_000L
        guard.noteCommand(start)
        assertEquals(fast, guard.nextInterval(start, fast, standby = false, emptyPoll = false))

        val mid = start + 30_000L
        guard.noteCommand(mid)
        assertEquals(fast, guard.nextInterval(mid, fast, standby = false, emptyPoll = false))

        val justBefore = start + 59_999L
        guard.noteCommand(justBefore)
        assertEquals(fast, guard.nextInterval(justBefore, fast, standby = false, emptyPoll = false))

        val atCap = start + 60_000L
        guard.noteCommand(atCap)
        assertEquals(fallback, guard.nextInterval(atCap, fast, standby = false, emptyPoll = false))
        assertNotNull(guard.capReason())
    }

    @Test
    fun `상한 뒤에도 명령이 이어지면 조용해질 때까지 3초 이상을 유지한다`() {
        val guard = PollCapGuard()
        val start = 10_000L
        guard.noteCommand(start)
        guard.nextInterval(start, fast, standby = false, emptyPoll = false)
        var now = start
        for (i in 1..DynamicPollPolicy.MAX_EMPTY_FAST_POLLS) {
            now += fast
            guard.nextInterval(now, fast, standby = false, emptyPoll = true)
        }
        assertEquals(fallback, guard.nextInterval(now, fast, standby = false, emptyPoll = false))

        // 상한 뒤 새 명령이 와도 빈 응답 카운트만 풀릴 뿐 상한은 유지된다.
        now += 3_000L
        guard.noteCommand(now)
        assertEquals(fallback, guard.nextInterval(now, fast, standby = false, emptyPoll = false))
    }

    @Test
    fun `조용한 60초가 지나면 상한을 풀고 새 burst를 허용한다`() {
        val guard = PollCapGuard()
        val start = 10_000L
        guard.noteCommand(start)
        guard.nextInterval(start, fast, standby = false, emptyPoll = false)
        var now = start
        for (i in 1..DynamicPollPolicy.MAX_EMPTY_FAST_POLLS) {
            now += fast
            guard.nextInterval(now, fast, standby = false, emptyPoll = true)
        }
        assertNotNull(guard.capReason())

        // 마지막 명령(start) 뒤 60초가 지나고 원래 간격이 유휴(7초)면 상한이 풀린다.
        val quiet = start + DynamicPollPolicy.FAST_RESET_QUIET_MILLIS
        assertEquals(idle, guard.nextInterval(quiet, idle, standby = false, emptyPoll = false))
        assertNull(guard.capReason())

        guard.noteCommand(quiet)
        assertEquals(fast, guard.nextInterval(quiet, fast, standby = false, emptyPoll = false))
    }

    @Test
    fun `조용하기 전에는 유휴 폴링에서 상한을 풀지 않는다`() {
        val guard = PollCapGuard()
        val start = 10_000L
        guard.noteCommand(start)
        guard.nextInterval(start, fast, standby = false, emptyPoll = false)
        var now = start
        for (i in 1..DynamicPollPolicy.MAX_EMPTY_FAST_POLLS) {
            now += fast
            guard.nextInterval(now, fast, standby = false, emptyPoll = true)
        }
        val tooEarly = start + DynamicPollPolicy.FAST_RESET_QUIET_MILLIS - 1L
        assertEquals(idle, guard.nextInterval(tooEarly, idle, standby = false, emptyPoll = false))
        assertNotNull(guard.capReason())
    }

    @Test
    fun `저전력 대기 30초 간격은 상한과 무관하게 그대로다`() {
        val guard = PollCapGuard()
        val standby = DynamicPollPolicy.STANDBY_INTERVAL_MILLIS
        repeat(20) {
            assertEquals(standby, guard.nextInterval(10_000L + it * 30_000L, standby, standby = true, emptyPoll = true))
        }
        assertNull(guard.capReason())
    }

    @Test
    fun `previewInterval은 상태를 바꾸지 않고 상한을 반영한다`() {
        val guard = PollCapGuard()
        val now = 10_000L
        assertEquals(fast, guard.previewInterval(now, fast, standby = false))
        assertNull(guard.capReason())

        var t = now
        for (i in 1..DynamicPollPolicy.MAX_EMPTY_FAST_POLLS) {
            guard.nextInterval(t, fast, standby = false, emptyPoll = true)
            t += fast
        }
        assertEquals(fallback, guard.previewInterval(t, fast, standby = false))
        // preview는 상태를 바꾸지 않는다 — 호출 전후로 같은 값을 유지한다.
        assertEquals(fallback, guard.previewInterval(t, fast, standby = false))
        assertNotNull(guard.capReason())
    }

    @Test
    fun `reset은 상한과 burst 상태를 모두 비운다`() {
        val guard = PollCapGuard()
        val now = 10_000L
        repeat(DynamicPollPolicy.MAX_EMPTY_FAST_POLLS + 2) {
            guard.nextInterval(now + it * fast, fast, standby = false, emptyPoll = true)
        }
        assertNotNull(guard.capReason())
        guard.reset()
        assertNull(guard.capReason())
        assertEquals(fast, guard.nextInterval(now, fast, standby = false, emptyPoll = false))
    }

    @Test
    fun `상한이 없으면 하루 100k를 넘기지만 3초 상한이면 무료 한도 안이다`() {
        val dayMillis = 24L * 60L * 60L * 1000L
        val fastPerDay = dayMillis / fast
        val cappedPerDay = dayMillis / fallback
        assertTrue("750ms 고착 = $fastPerDay 회/일", fastPerDay > 100_000L)
        assertTrue("3초 상한 = $cappedPerDay 회/일", cappedPerDay < 100_000L)
    }
}

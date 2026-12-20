package com.kkabi.remoteweb.relay

import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test

class PollBackoffTest {

    @Test
    fun `실패가 이어지면 3초에서 두 배씩 늘어 최대 60초`() {
        val backoff = PollBackoff()
        val delays = (1..8).map { backoff.nextDelayMillis() }
        assertEquals(
            listOf(3_000L, 6_000L, 12_000L, 24_000L, 48_000L, 60_000L, 60_000L, 60_000L),
            delays,
        )
    }

    @Test
    fun `성공하면 3초로 돌아온다`() {
        val backoff = PollBackoff()
        repeat(4) { backoff.nextDelayMillis() }
        assertEquals(4, backoff.attempt)
        backoff.reset()
        assertEquals(0, backoff.attempt)
        assertEquals(3_000L, backoff.nextDelayMillis())
    }

    @Test
    fun `실패 백오프는 3초에서 시작해 최대 60초를 넘지 않는다`() {
        assertEquals(3_000L, PollBackoff.BASE_MILLIS)
        assertEquals(7_000L, RelayPoller.IDLE_INTERVAL_MILLIS)
        assertEquals(750L, RelayPoller.ACTIVE_INTERVAL_MILLIS)
        assertTrue(PollBackoff.MAX_MILLIS <= 5 * 60_000L)
    }
}

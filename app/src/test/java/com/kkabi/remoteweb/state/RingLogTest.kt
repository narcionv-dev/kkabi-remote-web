package com.kkabi.remoteweb.state

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class RingLogTest {

    @Test
    fun `최대 200개만 보관하고 가장 오래된 것부터 밀려난다`() {
        var now = 1_000L
        val log = RingLog(clock = { now })
        for (i in 1..250) {
            now = 1_000L + i
            log.add(RingLogKind.POLL, "poll $i")
        }
        assertEquals(200, log.size())
        val snapshot = log.snapshot()
        assertEquals("poll 51", snapshot.first().detail)
        assertEquals("poll 250", snapshot.last().detail)
        assertEquals("최신이 앞", "poll 250", log.recent(limit = 1).first().detail)
        assertEquals(200, log.toStateList().size)
        log.clear()
        assertEquals(0, log.size())
    }

    @Test
    fun `로그에는 민감정보를 남기지 않는다 — Bearer·토큰·쿠키·세션·비밀번호 제거`() {
        val log = RingLog(clock = { 1L })
        log.add(RingLogKind.RESULT_FAILED, "Authorization: Bearer abc.def.ghi token=secret123 cookie=SID=xyz")
        log.add(RingLogKind.POLL, "api_key=KEY123 password: hunter2 sessionid=abc")
        log.add(RingLogKind.TAP_SELECTOR, "tap\nsecond line " + "x".repeat(400))
        val all = log.toStateList().joinToString(" ") { it.toString() }
        for (forbidden in listOf("abc.def.ghi", "secret123", "SID=xyz", "KEY123", "hunter2")) {
            assertFalse("'$forbidden' 가 로그에 남으면 안 된다: $all", all.contains(forbidden))
        }
        assertTrue(all.contains("Bearer ***"))
        assertFalse(log.snapshot()[2].detail.contains("\n"))
        assertTrue(log.snapshot()[2].detail.length <= RingLog.MAX_DETAIL_LENGTH)
    }

    @Test
    fun `상태 맵은 at kind detail 만 담는다`() {
        val log = RingLog(clock = { 42L })
        log.add(RingLogKind.OLED_ON, "oled enabled=true")
        val map = log.toStateList().single()
        assertEquals(setOf("at", "kind", "detail"), map.keys)
        assertEquals(42L, map["at"])
        assertEquals("OLED_ON", map["kind"])
        assertEquals("oled enabled=true", map["detail"])
        // 모든 로그 종류가 wire 문자열을 갖는다.
        assertTrue(RingLogKind.entries.all { it.wire.isNotBlank() })
    }
}

package com.kkabi.remoteweb.state

import com.kkabi.remoteweb.relay.RelayPoller
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class RemoteModeTest {

    @Test
    fun `활성은 유휴 7초, 저전력 대기는 30초 기준 간격이다`() {
        assertEquals(7_000L, RemoteMode.ACTIVE.pollIntervalMillis)
        assertEquals(30_000L, RemoteMode.STANDBY.pollIntervalMillis)
        assertEquals(RemoteMode.ACTIVE.pollIntervalMillis, RelayPoller.IDLE_INTERVAL_MILLIS)
        assertEquals(RemoteMode.STANDBY.pollIntervalMillis, RelayPoller.STANDBY_INTERVAL_MILLIS)
        assertEquals(750L, RelayPoller.ACTIVE_INTERVAL_MILLIS)
        assertEquals(30_000L, RelayPoller.GRACE_WINDOW_MILLIS)
    }

    @Test
    fun `기본값은 활성이다`() {
        assertEquals(RemoteMode.ACTIVE, RemoteMode.DEFAULT)
    }

    @Test
    fun `standby 플래그는 저전력 대기에서만 참이다`() {
        assertTrue(RemoteMode.STANDBY.standby)
        assertFalse(RemoteMode.ACTIVE.standby)
    }

    @Test
    fun `중계 값 해석은 대소문자와 공백을 견딘다`() {
        assertEquals(RemoteMode.ACTIVE, RemoteMode.fromWire("active"))
        assertEquals(RemoteMode.STANDBY, RemoteMode.fromWire(" standBy "))
        assertNull(RemoteMode.fromWire("sleep"))
        assertNull(RemoteMode.fromWire(null))
    }

    @Test
    fun `저장 enum 이름도 해석한다`() {
        assertEquals(RemoteMode.STANDBY, RemoteMode.fromName("STANDBY"))
        assertEquals(RemoteMode.ACTIVE, RemoteMode.fromName("active"))
        assertNull(RemoteMode.fromName("pause"))
    }

    @Test
    fun `모드 이름표에 폴링 주기가 드러난다`() {
        assertEquals("활성(0.75~7초 폴링)", RemoteMode.ACTIVE.intervalLabel)
        assertEquals("저전력 대기(30초 폴링)", RemoteMode.STANDBY.intervalLabel)
        assertEquals("활성(0.75~7초)", RemoteMode.ACTIVE.chipLabel)
        assertEquals("절전(30초)", RemoteMode.STANDBY.chipLabel)
        assertEquals("active", RemoteMode.ACTIVE.wire)
        assertEquals("standby", RemoteMode.STANDBY.wire)
    }
}

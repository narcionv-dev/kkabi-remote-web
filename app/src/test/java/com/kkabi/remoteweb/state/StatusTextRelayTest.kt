package com.kkabi.remoteweb.state

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Test

class StatusTextRelayTest {

    @Test
    fun `설정이 없으면 미설정으로 표시한다`() {
        assertEquals("릴레이: 미설정", StatusText.relayLine(RemoteSnapshot()))
        assertEquals(
            "릴레이: 미설정",
            StatusText.relayLine(RemoteSnapshot(relayUrl = "https://relay.example.workers.dev")),
        )
    }

    @Test
    fun `URL과 토큰이 모두 있으면 설정됨으로 표시한다`() {
        val snapshot = RemoteSnapshot(
            relayUrl = "https://relay.example.workers.dev",
            relayConfigured = true,
        )
        assertEquals("릴레이: 설정됨 · https://relay.example.workers.dev", StatusText.relayLine(snapshot))
    }

    @Test
    fun `알림 본문에는 토큰도 URL도 없다`() {
        val snapshot = RemoteSnapshot(
            phase = ServicePhase.RUNNING,
            url = "https://vod.optic.or.kr/play",
            relayUrl = "https://relay.example.workers.dev",
            relayConfigured = true,
        )
        val body = StatusText.notificationBody(snapshot)
        assertEquals("재생 정보 없음 · 활성", body)
        assertFalse(body.contains("vod.optic.or.kr"))
        assertFalse(body.contains("relay.example.workers.dev"))
    }
}

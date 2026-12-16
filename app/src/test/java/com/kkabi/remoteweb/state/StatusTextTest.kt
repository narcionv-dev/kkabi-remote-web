package com.kkabi.remoteweb.state

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class StatusTextTest {

    @Test
    fun `알림 제목에 단계가 들어간다`() {
        assertEquals("까비 리모트 웹 · 실행 중", StatusText.notificationTitle(ServicePhase.RUNNING))
        assertEquals("까비 리모트 웹 · 중지됨", StatusText.notificationTitle(ServicePhase.IDLE))
    }

    @Test
    fun `알림 본문은 재생 상태와 URL을 함께 보여준다`() {
        val snapshot = RemoteSnapshot(
            phase = ServicePhase.RUNNING,
            url = "https://vod.optic.or.kr/play",
            playback = PlaybackStatus(65.0, 600.0, false, 4),
        )
        assertEquals(
            "재생 중 · 01:05 / 10:00 · https://vod.optic.or.kr/play",
            StatusText.notificationBody(snapshot),
        )
    }

    @Test
    fun `정보가 없을 때도 문구가 비지 않는다`() {
        val body = StatusText.notificationBody(RemoteSnapshot())
        assertEquals("재생 정보 없음 · 주소 없음", body)
    }

    @Test
    fun `연결 줄은 단계별로 다르다`() {
        assertEquals("연결됨 · 백그라운드 재생 유지", StatusText.connectionLine(RemoteSnapshot(ServicePhase.RUNNING)))
        assertEquals("중지됨", StatusText.connectionLine(RemoteSnapshot(ServicePhase.IDLE)))
        assertTrue(StatusText.connectionLine(RemoteSnapshot(ServicePhase.STARTING)).contains("시작"))
    }
}

class NotificationThrottleTest {

    @Test
    fun `같은 내용은 다시 보내지 않는다`() {
        val throttle = NotificationThrottle(minIntervalMillis = 2_000L)
        assertTrue(throttle.shouldPublish("a", 0L))
        assertFalse(throttle.shouldPublish("a", 10_000L))
    }

    @Test
    fun `내용이 달라도 간격이 짧으면 미룬다`() {
        val throttle = NotificationThrottle(minIntervalMillis = 2_000L)
        assertTrue(throttle.shouldPublish("a", 1_000L))
        assertFalse(throttle.shouldPublish("b", 1_500L))
        assertTrue(throttle.shouldPublish("b", 3_200L))
    }

    @Test
    fun `force는 간격을 무시한다`() {
        val throttle = NotificationThrottle(minIntervalMillis = 2_000L)
        assertTrue(throttle.shouldPublish("a", 0L))
        assertTrue(throttle.shouldPublish("a", 10L, force = true))
    }

    @Test
    fun `reset 뒤에는 처음부터 다시 센다`() {
        val throttle = NotificationThrottle(minIntervalMillis = 2_000L)
        assertTrue(throttle.shouldPublish("a", 0L))
        throttle.reset()
        assertTrue(throttle.shouldPublish("a", 10L))
    }
}

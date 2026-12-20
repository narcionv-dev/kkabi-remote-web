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
    fun `알림 본문은 재생 상태와 모드만 보여준다 — URL은 상주 알림에 넣지 않는다`() {
        val snapshot = RemoteSnapshot(
            phase = ServicePhase.RUNNING,
            url = "https://vod.optic.or.kr/play",
            playback = PlaybackStatus(65.0, 600.0, false, 4),
        )
        val body = StatusText.notificationBody(snapshot)
        assertEquals("재생 중 · 01:05 / 10:00 · 활성", body)
        assertFalse(body.contains("https://"))
        assertFalse(body.contains("optic.or.kr"))
    }

    @Test
    fun `저전력 대기 중이면 알림 본문에 모드가 드러난다`() {
        val body = StatusText.notificationBody(
            RemoteSnapshot(phase = ServicePhase.RUNNING, mode = RemoteMode.STANDBY),
        )
        assertEquals("재생 정보 없음 · 저전력 대기", body)
    }

    @Test
    fun `정보가 없을 때도 문구가 비지 않는다`() {
        val body = StatusText.notificationBody(RemoteSnapshot())
        assertEquals("재생 정보 없음 · 활성", body)
    }

    @Test
    fun `모드 줄은 폴링 간격과 화면 꺼짐 방지 상태를 보여준다`() {
        assertEquals(
            "모드: 활성(0.75~7초 폴링) · 화면 꺼짐 방지 ON",
            StatusText.modeLine(RemoteSnapshot()),
        )
        assertEquals(
            "모드: 저전력 대기(30초 폴링) · 화면 꺼짐 방지 OFF(슬립) · 대기 중에도 wake 수신",
            StatusText.modeLine(RemoteSnapshot(screenAwake = false, mode = RemoteMode.STANDBY)),
        )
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

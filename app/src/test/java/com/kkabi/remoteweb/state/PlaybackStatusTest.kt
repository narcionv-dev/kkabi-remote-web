package com.kkabi.remoteweb.state

import org.junit.Assert.assertEquals
import org.junit.Test

class PlaybackStatusTest {

    @Test
    fun `시계 표기는 분초와 시분초를 구분한다`() {
        assertEquals("00:00", PlaybackStatus.formatClock(0.0))
        assertEquals("00:07", PlaybackStatus.formatClock(7.4))
        assertEquals("02:03", PlaybackStatus.formatClock(123.0))
        assertEquals("1:02:03", PlaybackStatus.formatClock(3723.0))
    }

    @Test
    fun `잘못된 시간 값은 00_00으로`() {
        assertEquals("00:00", PlaybackStatus.formatClock(-5.0))
        assertEquals("00:00", PlaybackStatus.formatClock(Double.NaN))
        assertEquals("00:00", PlaybackStatus.formatClock(Double.POSITIVE_INFINITY))
    }

    @Test
    fun `재생 중 라벨에는 현재 시간과 전체 시간이 함께 나온다`() {
        val playing = PlaybackStatus(currentTimeSec = 12.0, durationSec = 600.0, paused = false, readyState = 3)
        assertEquals("재생 중 · 00:12 / 10:00", playing.label)
    }

    @Test
    fun `일시정지와 준비 중을 구분한다`() {
        val paused = PlaybackStatus(currentTimeSec = 12.0, durationSec = 600.0, paused = true, readyState = 3)
        assertEquals("일시정지 · 00:12 / 10:00", paused.label)
        val idle = PlaybackStatus(readyState = 0)
        assertEquals("준비 중", idle.label)
    }

    @Test
    fun `전체 길이를 모르면 현재 시간만 보여준다`() {
        val live = PlaybackStatus(currentTimeSec = 61.0, durationSec = 0.0, paused = false, readyState = 2)
        assertEquals("재생 중 · 01:01", live.label)
        assertEquals("재생 중", PlaybackStatus(paused = false, readyState = 2).label)
    }

    @Test
    fun `isPlaying은 일시정지와 준비 상태를 모두 본다`() {
        assertEquals(false, PlaybackStatus(paused = true, readyState = 3).isPlaying)
        assertEquals(false, PlaybackStatus(paused = false, readyState = 1).isPlaying)
        assertEquals(true, PlaybackStatus(paused = false, readyState = 2).isPlaying)
    }
}

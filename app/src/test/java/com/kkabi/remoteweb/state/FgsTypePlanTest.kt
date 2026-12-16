package com.kkabi.remoteweb.state

import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Test

class FgsTypePlanTest {

    private fun playing(paused: Boolean = false, readyState: Int = 4) =
        PlaybackStatus(currentTimeSec = 12.0, durationSec = 600.0, paused = paused, readyState = readyState)

    @Test
    fun `재생 중이면 mediaPlayback`() {
        assertEquals(FgsMode.MEDIA_PLAYBACK, FgsTypePlan.desiredMode(playing()))
    }

    @Test
    fun `일시정지면 dataSync`() {
        assertEquals(FgsMode.DATA_SYNC, FgsTypePlan.desiredMode(playing(paused = true)))
    }

    @Test
    fun `영상이 없거나 상태를 모르면 dataSync`() {
        assertEquals(FgsMode.DATA_SYNC, FgsTypePlan.desiredMode(null))
    }

    @Test
    fun `버퍼링으로 readyState가 낮아도 재생 중이면 mediaPlayback`() {
        assertEquals(FgsMode.MEDIA_PLAYBACK, FgsTypePlan.desiredMode(playing(readyState = 0)))
        assertEquals(FgsMode.MEDIA_PLAYBACK, FgsTypePlan.desiredMode(playing(readyState = 2)))
    }

    @Test
    fun `같은 타입이면 startForeground를 다시 부르지 않는다`() {
        assertEquals(FgsMode.DATA_SYNC, FgsTypePlan.nextMode(FgsMode.MEDIA_PLAYBACK, playing(paused = true)))
        assertNull(FgsTypePlan.nextMode(FgsMode.MEDIA_PLAYBACK, playing()))
        assertNull(FgsTypePlan.nextMode(FgsMode.DATA_SYNC, playing(paused = true)))
        assertNull(FgsTypePlan.nextMode(FgsMode.DATA_SYNC, null))
    }

    @Test
    fun `재생이 끝나 video가 사라지면 dataSync로 복귀한다`() {
        assertEquals(FgsMode.DATA_SYNC, FgsTypePlan.nextMode(FgsMode.MEDIA_PLAYBACK, null))
    }

    @Test
    fun `타입 값은 ServiceInfo 상수와 같다`() {
        // android.content.pm.ServiceInfo.FOREGROUND_SERVICE_TYPE_DATA_SYNC = 1
        // android.content.pm.ServiceInfo.FOREGROUND_SERVICE_TYPE_MEDIA_PLAYBACK = 2
        assertEquals(1, FgsTypePlan.typeOf(FgsMode.DATA_SYNC))
        assertEquals(2, FgsTypePlan.typeOf(FgsMode.MEDIA_PLAYBACK))
        assertEquals(1, FgsTypePlan.TYPE_DATA_SYNC)
        assertEquals(2, FgsTypePlan.TYPE_MEDIA_PLAYBACK)
    }

    @Test
    fun `재생과 정지를 오가면 매번 한 번씩만 전환한다`() {
        var mode = FgsMode.DATA_SYNC
        // 재생 시작 → mediaPlayback으로 한 번
        FgsTypePlan.nextMode(mode, playing())?.let { mode = it }
        assertEquals(FgsMode.MEDIA_PLAYBACK, mode)
        // 계속 재생 중 → 전환 없음
        assertNull(FgsTypePlan.nextMode(mode, playing()))
        // 일시정지 → dataSync
        FgsTypePlan.nextMode(mode, playing(paused = true))?.let { mode = it }
        assertEquals(FgsMode.DATA_SYNC, mode)
        // 계속 정지 → 전환 없음
        assertNull(FgsTypePlan.nextMode(mode, playing(paused = true)))
    }
}

package com.kkabi.remoteweb.state

import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Test

class PlaybackProbeTest {

    @Test
    fun `evaluateJavascript가 감싼 문자열을 풀어서 읽는다`() {
        val raw = "\"{\\\"t\\\":12.5,\\\"d\\\":600,\\\"p\\\":false,\\\"r\\\":4}\""
        val parsed = PlaybackProbe.parse(raw)
        assertEquals(PlaybackStatus(12.5, 600.0, false, 4), parsed)
    }

    @Test
    fun `포장되지 않은 JSON도 읽는다`() {
        val parsed = PlaybackProbe.parse("""{"t":1,"d":2,"p":true,"r":2}""")
        assertEquals(PlaybackStatus(1.0, 2.0, true, 2), parsed)
    }

    @Test
    fun `video가 없으면 null`() {
        assertNull(PlaybackProbe.parse("null"))
        assertNull(PlaybackProbe.parse("\"null\""))
        assertNull(PlaybackProbe.parse(null))
        assertNull(PlaybackProbe.parse(""))
    }

    @Test
    fun `이상한 값은 0과 일시정지로 보정한다`() {
        val parsed = PlaybackProbe.parse("""{"t":-3,"d":"x","r":9}""")
        assertEquals(PlaybackStatus(0.0, 0.0, true, 4), parsed)
    }

    @Test
    fun `스크립트는 video를 찾고 JSON 문자열을 돌려준다`() {
        assertEquals(true, PlaybackProbe.SCRIPT.contains("querySelector('video')"))
        assertEquals(true, PlaybackProbe.SCRIPT.contains("JSON.stringify"))
    }
}

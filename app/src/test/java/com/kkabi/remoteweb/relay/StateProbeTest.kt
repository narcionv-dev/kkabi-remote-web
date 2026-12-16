package com.kkabi.remoteweb.relay

import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class StateProbeTest {

    @Test
    fun `evaluateJavascript가 감싼 문자열을 풀어 video 상태를 읽는다`() {
        val inner = """{"url":"https://vod.optic.or.kr/play","title":"보수교육","readyState":"complete","video":{"currentTime":12.5,"duration":2520,"paused":false,"readyState":4,"muted":true}}"""
        val raw = "\"" + inner.replace("\"", "\\\"") + "\""

        val data = StateProbe.parse(raw)
        assertTrue(data != null)
        assertEquals("https://vod.optic.or.kr/play", data!!["url"])
        @Suppress("UNCHECKED_CAST")
        val video = data["video"] as Map<String, Any?>
        assertEquals(12.5, (video["currentTime"] as Number).toDouble(), 0.0)
        assertEquals(2520.0, (video["duration"] as Number).toDouble(), 0.0)
        assertEquals(false, video["paused"])
        assertEquals(4, video["readyState"])
    }

    @Test
    fun `영상이 없으면 video는 null`() {
        val data = StateProbe.parse("""{"url":"https://a.example","title":"t","readyState":"loading","video":null}""")
        assertTrue(data != null)
        assertNull(data!!["video"])
    }

    @Test
    fun `JSON이 아니면 null`() {
        assertNull(StateProbe.parse(null))
        assertNull(StateProbe.parse(""))
        assertNull(StateProbe.parse("null"))
        assertNull(StateProbe.parse("not json"))
    }

    @Test
    fun `요약 문구는 재생·시간을 보여 준다`() {
        val data = mapOf<String, Any?>(
            "video" to mapOf<String, Any?>("currentTime" to 12.0, "duration" to 2520.0, "paused" to false),
        )
        assertEquals("재생 중 · 00:12 / 42:00", StateProbe.summary(data))
        assertEquals("영상 없음", StateProbe.summary(mapOf("video" to null)))
        assertEquals("상태 없음", StateProbe.summary(null))
    }
}

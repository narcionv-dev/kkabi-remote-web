package com.kkabi.remoteweb.relay

import com.kkabi.remoteweb.state.RemoteMode
import com.kkabi.remoteweb.state.RemotePowerPlan
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Test

class StateProbeMergeTest {

    private val device = RemotePowerPlan.statusData(
        serviceRunning = true,
        screenAwake = false,
        mode = RemoteMode.STANDBY,
        activityVisible = false,
    )

    @Test
    fun `페이지 정보와 기기 상태를 한 객체로 묶는다`() {
        val page = mapOf<String, Any?>(
            "url" to "https://main.optic.or.kr/edu/",
            "title" to "교육센터",
            "readyState" to "complete",
            "video" to mapOf("paused" to false, "currentTime" to 12.5),
        )
        val merged = StateProbe.merge(page, fallbackUrl = "", fallbackTitle = "", device = device)
        assertEquals("https://main.optic.or.kr/edu/", merged["url"])
        assertEquals("교육센터", merged["title"])
        assertEquals("complete", merged["readyState"])
        assertEquals(mapOf("paused" to false, "currentTime" to 12.5), merged["video"])
        assertEquals(true, merged["serviceRunning"])
        assertEquals(false, merged["screenAwake"])
        assertEquals(true, merged["standby"])
        assertEquals(false, merged["activityVisible"])
        assertEquals("standby", merged["mode"])
    }

    @Test
    fun `JS를 못 읽으면 WebView가 아는 주소와 제목으로 대신한다`() {
        val merged = StateProbe.merge(null, fallbackUrl = "https://a.example/", fallbackTitle = "제목", device = device)
        assertEquals("https://a.example/", merged["url"])
        assertEquals("제목", merged["title"])
        assertNull(merged["video"])
        assertEquals(true, merged["serviceRunning"])
    }

    @Test
    fun `빈 URL은 대체 값으로 채운다`() {
        val page = mapOf<String, Any?>("url" to "", "title" to "", "video" to null)
        val merged = StateProbe.merge(page, "https://b.example/", "fallback", device)
        assertEquals("https://b.example/", merged["url"])
        assertEquals("", merged["title"])
    }

    @Test
    fun `readyState가 없으면 키를 만들지 않는다`() {
        val merged = StateProbe.merge(mapOf("url" to "https://c.example/"), "", "", device)
        assertEquals(false, merged.containsKey("readyState"))
        assertNull(merged["video"])
    }

    @Test
    fun `기기 상태 값이 페이지 값과 겹쳐도 기기 값을 유지한다`() {
        val page = mapOf<String, Any?>("url" to "https://d.example/", "serviceRunning" to false)
        val merged = StateProbe.merge(page, "", "", device)
        assertEquals(true, merged["serviceRunning"])
    }
}

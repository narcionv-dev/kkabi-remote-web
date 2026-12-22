package com.kkabi.remoteweb.relay

import com.kkabi.remoteweb.state.RemoteMode
import com.kkabi.remoteweb.state.RemotePowerPlan
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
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

    @Test
    fun `state 응답에는 viewport·screen·dpr·scrollX·scrollY가 기본으로 들어간다 - JS를 못 읽어도 포함`() {
        val base = com.kkabi.remoteweb.geometry.ViewportInfo(
            viewportWidthCss = 980f,
            viewportHeightCss = 1600f,
            dpr = 1.1f,
            scrollX = 0f,
            scrollY = 240f,
            screenWidthPx = 1080,
            screenHeightPx = 2400,
            webViewWidthPx = 1080,
            webViewHeightPx = 1920,
        )
        val merged = StateProbe.merge(null, "https://a.example/", "제목", device, viewport = base)
        assertEquals(mapOf("width" to 980, "height" to 1600), merged["viewport"])
        assertEquals(mapOf("width" to 1080, "height" to 2400), merged["screen"])
        assertEquals(1.1, (merged["dpr"] as Number).toDouble(), 0.0)
        assertEquals(0.0, (merged["scrollX"] as Number).toDouble(), 0.0)
        assertEquals(240.0, (merged["scrollY"] as Number).toDouble(), 0.0)
        // 타임아웃 fallback이 아니면 webview·timedOut 키가 없다.
        assertFalse(merged.containsKey("webview"))
        assertFalse(merged.containsKey("timedOut"))
    }

    @Test
    fun `JS 프로브의 viewport·dpr·scroll을 메타데이터에 채우고 물리 screen은 유지한다`() {
        val base = com.kkabi.remoteweb.geometry.ViewportInfo(
            screenWidthPx = 1080,
            screenHeightPx = 2400,
            webViewWidthPx = 1080,
            webViewHeightPx = 1920,
        )
        val page = mapOf<String, Any?>(
            "url" to "https://b.example/",
            "title" to "t",
            "video" to null,
            "viewport" to mapOf("width" to 412, "height" to 732),
            "screen" to mapOf("width" to 412, "height" to 915),
            "dpr" to 2.625,
            "scrollX" to 3,
            "scrollY" to 55.5,
        )
        val merged = StateProbe.merge(page, "", "", device, viewport = base)
        assertEquals(mapOf("width" to 412, "height" to 732), merged["viewport"])
        assertEquals(mapOf("width" to 1080, "height" to 2400), merged["screen"])
        assertEquals(2.625, (merged["dpr"] as Number).toDouble(), 0.0)
        assertEquals(55.5, (merged["scrollY"] as Number).toDouble(), 0.0)
    }

    @Test
    fun `state 타임아웃 fallback은 webview HUNG과 timedOut을 실는다`() {
        val base = com.kkabi.remoteweb.geometry.ViewportInfo(viewportWidthCss = 412f, viewportHeightCss = 732f, dpr = 2.6f, screenWidthPx = 1080, screenHeightPx = 2400)
        val merged = StateProbe.merge(
            page = null,
            fallbackUrl = "https://c.example/",
            fallbackTitle = "제목",
            device = device,
            viewport = base,
            webview = "HUNG",
            timedOut = true,
        )
        assertEquals("HUNG", merged["webview"])
        assertEquals(true, merged["timedOut"])
        assertEquals("https://c.example/", merged["url"])
        assertEquals("제목", merged["title"])
        assertEquals(mapOf("width" to 412, "height" to 732), merged["viewport"])
        assertEquals(mapOf("width" to 1080, "height" to 2400), merged["screen"])
        // 기기 상태도 그대로 들어간다.
        assertEquals(true, merged["serviceRunning"])
    }
}

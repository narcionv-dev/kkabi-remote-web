package com.kkabi.remoteweb.geometry

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class ViewportTest {

    private fun info(
        viewportW: Float = 980f,
        viewportH: Float = 1600f,
        dpr: Float = 1.1f,
        webW: Int = 1080,
        webH: Int = 1920,
        screenW: Int = 1080,
        screenH: Int = 2400,
    ) = ViewportInfo(
        viewportWidthCss = viewportW,
        viewportHeightCss = viewportH,
        dpr = dpr,
        webViewWidthPx = webW,
        webViewHeightPx = webH,
        screenWidthPx = screenW,
        screenHeightPx = screenH,
    )

    @Test
    fun `CSS 중앙 좌표를 뷰포트 비율로 WebView px에 옮긴다 - 개요 축소 반영`() {
        // 데스크톱 개요: 980 CSS px 폭이 1080 px WebView 폭에 맞춰져 있다 → 배율 1080/980.
        val web = CoordinateMapper.cssToWebView(490f, 800f, info())
        assertNotNull(web)
        assertEquals(540f, web!!.x, 0.01f)
        assertEquals(960f, web.y, 0.01f)
    }

    @Test
    fun `visualViewport가 있으면 보이는 영역과 오프셋을 기준으로 바꾼다`() {
        val zoomed = info(viewportW = 980f, viewportH = 1600f).copy(
            visualViewportWidthCss = 490f,
            visualViewportHeightCss = 800f,
            visualViewportOffsetX = 200f,
            visualViewportOffsetY = 100f,
        )
        val web = CoordinateMapper.cssToWebView(445f, 500f, zoomed)
        assertNotNull(web)
        assertEquals(540f, web!!.x, 0.01f)
        assertEquals(960f, web.y, 0.01f)
    }

    @Test
    fun `뷰포트 정보가 없으면 dpr로 대신한다`() {
        val fallback = info(viewportW = 0f, viewportH = 0f, dpr = 2.5f)
        val web = CoordinateMapper.cssToWebView(100f, 50f, fallback)
        assertEquals(250f, web!!.x, 0.01f)
        assertEquals(125f, web.y, 0.01f)
    }

    @Test
    fun `dpr도 없으면 pageScale 곱하기 density를 쓴다 - WebView getScale 반영`() {
        val fallback = info(viewportW = 0f, viewportH = 0f, dpr = 0f).copy(pageScale = 0.5f, density = 3f)
        val web = CoordinateMapper.cssToWebView(100f, 50f, fallback)
        assertEquals(150f, web!!.x, 0.01f)
        assertEquals(75f, web.y, 0.01f)
    }

    @Test
    fun `인셋이 있으면 WebView 콘텐츠 영역 기준으로 계산한다`() {
        val insets = info().copy(insetLeft = 10, insetTop = 20, insetRight = 10, insetBottom = 20)
        val web = CoordinateMapper.cssToWebView(490f, 800f, insets)!!
        // 콘텐츠 폭 1060의 가운데 → 10 + 530 = 540, 콘텐츠 높이 1880의 가운데 → 20 + 940 = 960.
        assertEquals(540f, web.x, 0.01f)
        assertEquals(960f, web.y, 0.01f)
    }

    @Test
    fun `뷰포트도 배율도 없으면 변환하지 못한다`() {
        val empty = ViewportInfo()
        assertNull(CoordinateMapper.cssToWebView(10f, 20f, empty))
        assertFalse(CoordinateMapper.isInsideWebView(0f, 0f, empty))
    }

    @Test
    fun `WebView 좌표와 화면 절대 좌표를 오간다`() {
        val screen = CoordinateMapper.webViewToScreen(540f, 960f, originX = 0, originY = 100)
        assertEquals(540f, screen.x, 0f)
        assertEquals(1060f, screen.y, 0f)
        val back = CoordinateMapper.screenToWebView(screen.x, screen.y, 0, 100)
        assertEquals(540f, back.x, 0f)
        assertEquals(960f, back.y, 0f)
        val direct = CoordinateMapper.cssToScreen(490f, 800f, info(), 0, 100)
        assertEquals(540f, direct!!.x, 0.01f)
        assertEquals(1060f, direct.y, 0.01f)
    }

    @Test
    fun `WebView 뷰 범위 안팎을 판정한다`() {
        val v = info()
        assertTrue(CoordinateMapper.isInsideWebView(0f, 0f, v))
        assertTrue(CoordinateMapper.isInsideWebView(1079f, 1919f, v))
        assertFalse(CoordinateMapper.isInsideWebView(1080f, 10f, v))
        assertFalse(CoordinateMapper.isInsideWebView(-1f, 10f, v))
    }

    @Test
    fun `state 메타데이터는 viewport·screen·dpr·scrollX·scrollY를 기본으로 담는다`() {
        val meta = info().copy(scrollX = 12.34f, scrollY = 560.78f).toStateMetadata()
        assertEquals(setOf("viewport", "screen", "dpr", "scrollX", "scrollY"), meta.keys)
        val vp = meta["viewport"] as Map<*, *>
        assertEquals(980, vp["width"])
        assertEquals(1600, vp["height"])
        val screen = meta["screen"] as Map<*, *>
        assertEquals(1080, screen["width"])
        assertEquals(2400, screen["height"])
        assertEquals(1.1, (meta["dpr"] as Number).toDouble(), 0.0)
        assertEquals(12.3, (meta["scrollX"] as Number).toDouble(), 0.0)
        assertEquals(560.8, (meta["scrollY"] as Number).toDouble(), 0.0)
    }

    @Test
    fun `JS 프로브 값을 얹되 물리 화면 크기는 Kotlin 값을 유지한다`() {
        val base = info(screenW = 1080, screenH = 2400, webW = 1080, webH = 1920)
        val page = mapOf<String, Any?>(
            "viewport" to mapOf("width" to 412, "height" to 732),
            "screen" to mapOf("width" to 412, "height" to 915), // JS window.screen은 DIP — 물리 px로 쓰지 않는다
            "dpr" to 2.625,
            "scrollX" to 0,
            "scrollY" to 120.5,
            "visualViewport" to mapOf("width" to 412, "height" to 732, "offsetLeft" to 0, "offsetTop" to 0, "scale" to 1),
        )
        val merged = base.mergedWithPage(page)
        assertEquals(412f, merged.viewportWidthCss, 0f)
        assertEquals(732f, merged.viewportHeightCss, 0f)
        assertEquals(2.625f, merged.dpr, 0f)
        assertEquals(120.5f, merged.scrollY, 0f)
        assertEquals(1080, merged.screenWidthPx)
        assertEquals(2400, merged.screenHeightPx)
        assertEquals(1080, merged.webViewWidthPx)
        // 물리 화면은 그대로 1080x2400
        val meta = merged.toStateMetadata()
        assertEquals(1080, (meta["screen"] as Map<*, *>)["width"])
        assertEquals(2400, (meta["screen"] as Map<*, *>)["height"])
    }

    @Test
    fun `ViewportCache는 화면·WebView·프로브 값을 한 곳에 모으고 reset한다`() {
        ViewportCache.reset()
        ViewportCache.updateScreen(1080, 2340)
        ViewportCache.updateWebView(1080, 1920, pageScale = 0.4f, density = 3f)
        ViewportCache.updateFromPage(
            mapOf(
                "viewport" to mapOf("width" to 980, "height" to 1500),
                "dpr" to 1.1,
                "scrollX" to 0,
                "scrollY" to 42,
            ),
        )
        val snap = ViewportCache.snapshot()
        assertEquals(1080, snap.screenWidthPx)
        assertEquals(2340, snap.screenHeightPx)
        assertEquals(1080, snap.webViewWidthPx)
        assertEquals(1920, snap.webViewHeightPx)
        assertEquals(980f, snap.viewportWidthCss, 0f)
        assertEquals(42f, snap.scrollY, 0f)
        assertEquals(0.4f, snap.pageScale, 0f)
        assertEquals(3f, snap.density, 0f)
        ViewportCache.reset()
        assertEquals(ViewportInfo(), ViewportCache.snapshot())
    }

    @Test
    fun `CoordinateSpace는 대소문자를 가리지 않고 CSS·WEBVIEW·SCREEN만 받는다`() {
        assertEquals(CoordinateSpace.CSS, CoordinateSpace.fromWire("css"))
        assertEquals(CoordinateSpace.WEBVIEW, CoordinateSpace.fromWire("WebView"))
        assertEquals(CoordinateSpace.SCREEN, CoordinateSpace.fromWire(" SCREEN "))
        assertNull(CoordinateSpace.fromWire("dp"))
        assertNull(CoordinateSpace.fromWire(null))
    }
}

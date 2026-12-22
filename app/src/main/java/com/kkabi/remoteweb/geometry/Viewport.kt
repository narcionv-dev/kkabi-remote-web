package com.kkabi.remoteweb.geometry

import kotlin.math.abs
import kotlin.math.roundToInt

/**
 * 좌표계 — `tap_selector`·`click`·`state` 메타데이터가 함께 쓰는 단일 중앙 모듈(v0.7.0).
 *
 * - [CSS]     : 페이지 안의 CSS px(뷰포트 기준 — `getBoundingClientRect()`·`scrollX/Y`·`dpr`의 세계)
 * - [WEBVIEW] : `WebView` 뷰 좌표(px) — `MotionEvent`를 `webView.dispatchTouchEvent()`에 넘기는 값
 * - [SCREEN]  : 기기 화면 절대 px(`view.getLocationOnScreen()` 기준)
 *
 * 세 좌표계 사이 변환은 전부 [CoordinateMapper] 한 곳에서만 한다.
 */
enum class CoordinateSpace(val wire: String) {
    CSS("CSS"),
    WEBVIEW("WEBVIEW"),
    SCREEN("SCREEN"),
    ;

    companion object {
        fun fromWire(raw: String?): CoordinateSpace? =
            raw?.trim()?.uppercase()?.let { value -> entries.firstOrNull { it.wire == value } }
    }
}

/** 소수점이 붙지 않는 간단한 좌표 값(순수 Kotlin — JVM 테스트에서 그대로 쓴다). */
data class Point2(val x: Float, val y: Float)

/**
 * viewport 캐시 한 벌. JS 프로브(`StateProbe.SCRIPT`)와 `tap_selector` 프로브가 같은 값을 채우고,
 * `state` 응답의 `viewport`·`screen`·`dpr`·`scrollX`·`scrollY`와 좌표 변환이 이 값을 **같이** 쓴다.
 *
 * - `viewport*Css` : CSS px 뷰포트(`window.innerWidth/Height`)
 * - `visualViewport*Css` / `visualViewportOffset*` : 핀치 줌이 있을 때 보이는 영역(없으면 0)
 * - `screen*Px` : 기기 화면 **물리 px**(`DisplayMetrics.widthPixels/heightPixels`)
 * - `webView*Px` : WebView 뷰 크기(px). 화면에 없으면 `ScreenCapture.ensureMeasured`가 정한 1080×1920
 * - `pageScale` : `WebView.getScale()`(개요 모드 배율) · `density` : `DisplayMetrics.density`
 * - `inset*` : WebView 안쪽 인셋(px, 보통 0). WebView가 시스템 바 아래까지 그려질 때만 채운다.
 */
data class ViewportInfo(
    val viewportWidthCss: Float = 0f,
    val viewportHeightCss: Float = 0f,
    val dpr: Float = 0f,
    val scrollX: Float = 0f,
    val scrollY: Float = 0f,
    val visualViewportWidthCss: Float = 0f,
    val visualViewportHeightCss: Float = 0f,
    val visualViewportOffsetX: Float = 0f,
    val visualViewportOffsetY: Float = 0f,
    val screenWidthPx: Int = 0,
    val screenHeightPx: Int = 0,
    val webViewWidthPx: Int = 0,
    val webViewHeightPx: Int = 0,
    val pageScale: Float = 0f,
    val density: Float = 0f,
    val insetLeft: Int = 0,
    val insetTop: Int = 0,
    val insetRight: Int = 0,
    val insetBottom: Int = 0,
) {

    /** 변환에 쓰는 뷰포트 폭(CSS px) — 핀치 줌이 있으면 보이는 영역이 우선이다. */
    val effectiveViewportWidthCss: Float get() = if (visualViewportWidthCss > 0f) visualViewportWidthCss else viewportWidthCss
    val effectiveViewportHeightCss: Float get() = if (visualViewportHeightCss > 0f) visualViewportHeightCss else viewportHeightCss

    /** WebView 안쪽(인셋을 뺀) 실제 콘텐츠 크기(px). */
    val contentWidthPx: Int get() = (webViewWidthPx - insetLeft - insetRight).coerceAtLeast(0)
    val contentHeightPx: Int get() = (webViewHeightPx - insetTop - insetBottom).coerceAtLeast(0)

    /**
     * `state` 응답에 **기본으로** 싣는 좌표 메타데이터(하위호환 키는 그대로 두고 더한다).
     * `viewport`는 CSS px, `screen`은 물리 px다.
     */
    fun toStateMetadata(): Map<String, Any?> = linkedMapOf(
        "viewport" to linkedMapOf<String, Any?>(
            "width" to viewportWidthCss.roundToInt().coerceAtLeast(0),
            "height" to viewportHeightCss.roundToInt().coerceAtLeast(0),
        ),
        "screen" to linkedMapOf<String, Any?>(
            "width" to screenWidthPx.coerceAtLeast(0),
            "height" to screenHeightPx.coerceAtLeast(0),
        ),
        "dpr" to round3(dpr.toDouble()),
        "scrollX" to round1(scrollX.toDouble()),
        "scrollY" to round1(scrollY.toDouble()),
    )

    /**
     * JS 프로브 결과(뷰포트·DPR·스크롤·visualViewport)를 얹은 새 값.
     * 물리 화면·WebView 크기·인셋·배율처럼 Kotlin이 아는 값은 그대로 둔다.
     * (JS `window.screen`은 DIP 단위라 물리 px인 `screen`에는 쓰지 않는다.)
     */
    fun mergedWithPage(page: Map<String, Any?>?): ViewportInfo {
        if (page == null) return this
        val vp = page["viewport"] as? Map<*, *>
        val vv = page["visualViewport"] as? Map<*, *>
        val hasVisualKey = page.containsKey("visualViewport")
        val width = number(vp, "width")
        val height = number(vp, "height")
        val nextDpr = number(page, "dpr")
        val nextScrollX = number(page, "scrollX")
        val nextScrollY = number(page, "scrollY")
        return copy(
            viewportWidthCss = width ?: viewportWidthCss,
            viewportHeightCss = height ?: viewportHeightCss,
            dpr = nextDpr ?: dpr,
            scrollX = nextScrollX ?: scrollX,
            scrollY = nextScrollY ?: scrollY,
            visualViewportWidthCss = if (hasVisualKey) (number(vv, "width") ?: 0f) else visualViewportWidthCss,
            visualViewportHeightCss = if (hasVisualKey) (number(vv, "height") ?: 0f) else visualViewportHeightCss,
            visualViewportOffsetX = if (hasVisualKey) (number(vv, "offsetLeft") ?: 0f) else visualViewportOffsetX,
            visualViewportOffsetY = if (hasVisualKey) (number(vv, "offsetTop") ?: 0f) else visualViewportOffsetY,
        )
    }

    private companion object {
        fun number(map: Map<*, *>?, key: String): Float? {
            val value = (map?.get(key) as? Number)?.toFloat() ?: return null
            return value.takeIf { it.isFinite() }
        }

        fun round1(value: Double): Double = (value * 10.0).roundToInt() / 10.0

        fun round2(value: Double): Double = (value * 100.0).roundToInt() / 100.0

        fun round3(value: Double): Double = (value * 1000.0).roundToInt() / 1000.0
    }
}

/**
 * 단일 중앙 좌표 변환 모듈.
 *
 * CSS px → WebView px은 **보이는 뷰포트 폭에 대한 비율**(`(css - visualOffset) / visualWidth * contentWidth + inset`)
 * 로 바꾼다. 개요 모드(`useWideViewPort` + `loadWithOverviewMode`)로 페이지가 축소돼 있어도 비율이
 * 그대로 맞고, 핀치 줌이 있으면 `visualViewport`가 기준이 된다. 뷰포트를 아직 모르면
 * `dpr`(=`WebView.devicePixelRatio`), 그다음 `pageScale * density`(`WebView.getScale()` 기반) 순으로 대신한다.
 */
object CoordinateMapper {

    fun cssToWebView(cssX: Float, cssY: Float, info: ViewportInfo): Point2? {
        if (!cssX.isFinite() || !cssY.isFinite()) return null
        val vw = info.effectiveViewportWidthCss
        val vh = info.effectiveViewportHeightCss
        val contentW = info.contentWidthPx
        val contentH = info.contentHeightPx
        if (vw > 0f && vh > 0f && contentW > 0 && contentH > 0) {
            val ratioX = (cssX - info.visualViewportOffsetX) / vw
            val ratioY = (cssY - info.visualViewportOffsetY) / vh
            return Point2(info.insetLeft + ratioX * contentW, info.insetTop + ratioY * contentH)
        }
        val factor = cssToWebViewScale(info)
        if (factor > 0f) return Point2(info.insetLeft + cssX * factor, info.insetTop + cssY * factor)
        return null
    }

    /** CSS px 한 단위가 WebView px 몇 개인가 — 뷰포트가 없을 때의 대체 배율. */
    fun cssToWebViewScale(info: ViewportInfo): Float = when {
        info.dpr > 0f -> info.dpr
        info.pageScale > 0f && info.density > 0f -> info.pageScale * info.density
        else -> 0f
    }

    fun webViewToCss(webX: Float, webY: Float, info: ViewportInfo): Point2? {
        val vw = info.effectiveViewportWidthCss
        val vh = info.effectiveViewportHeightCss
        val contentW = info.contentWidthPx
        val contentH = info.contentHeightPx
        if (vw > 0f && vh > 0f && contentW > 0 && contentH > 0) {
            val ratioX = (webX - info.insetLeft) / contentW
            val ratioY = (webY - info.insetTop) / contentH
            return Point2(ratioX * vw + info.visualViewportOffsetX, ratioY * vh + info.visualViewportOffsetY)
        }
        val factor = cssToWebViewScale(info)
        if (factor > 0f) return Point2((webX - info.insetLeft) / factor, (webY - info.insetTop) / factor)
        return null
    }

    /** WebView 뷰 px → 기기 화면 절대 px. [originX]·[originY]는 `view.getLocationOnScreen()` 값. */
    fun webViewToScreen(webX: Float, webY: Float, originX: Int, originY: Int): Point2 =
        Point2(webX + originX, webY + originY)

    /** 기기 화면 절대 px → WebView 뷰 px. */
    fun screenToWebView(screenX: Float, screenY: Float, originX: Int, originY: Int): Point2 =
        Point2(screenX - originX, screenY - originY)

    /** CSS px → 기기 화면 절대 px. */
    fun cssToScreen(cssX: Float, cssY: Float, info: ViewportInfo, originX: Int, originY: Int): Point2? =
        cssToWebView(cssX, cssY, info)?.let { webViewToScreen(it.x, it.y, originX, originY) }

    /** WebView 뷰 안에 들어오는 좌표인가(가장자리 포함). */
    fun isInsideWebView(webX: Float, webY: Float, info: ViewportInfo): Boolean {
        if (info.webViewWidthPx <= 0 || info.webViewHeightPx <= 0) return false
        return webX >= 0f && webY >= 0f &&
            webX < info.webViewWidthPx.toFloat() && webY < info.webViewHeightPx.toFloat()
    }

    /** 두 값이 사실상 같은지(0.5px 이내). */
    fun nearlyEqual(a: Float, b: Float): Boolean = abs(a - b) <= 0.5f
}

/**
 * 마지막으로 관찰한 viewport 캐시(프로세스 단일).
 *
 * `state` 프로브와 `tap_selector` 프로브가 둘 다 이 캐시를 갱신하고, `state` 응답 메타데이터·
 * 좌표 변환이 같은 스냅샷을 읽는다. 값만 들고 있어 Activity·Window 참조로 인한 누수가 없다.
 */
object ViewportCache {

    @Volatile
    private var current: ViewportInfo = ViewportInfo()

    @Synchronized
    fun snapshot(): ViewportInfo = current

    @Synchronized
    fun set(info: ViewportInfo) {
        current = info
    }

    /** 기기 화면 물리 px. */
    @Synchronized
    fun updateScreen(widthPx: Int, heightPx: Int): ViewportInfo {
        current = current.copy(
            screenWidthPx = widthPx.coerceAtLeast(0),
            screenHeightPx = heightPx.coerceAtLeast(0),
        )
        return current
    }

    /** WebView 뷰 크기(px)·배율·밀도·인셋. */
    @Synchronized
    fun updateWebView(
        widthPx: Int,
        heightPx: Int,
        pageScale: Float = current.pageScale,
        density: Float = current.density,
        insetLeft: Int = current.insetLeft,
        insetTop: Int = current.insetTop,
        insetRight: Int = current.insetRight,
        insetBottom: Int = current.insetBottom,
    ): ViewportInfo {
        current = current.copy(
            webViewWidthPx = widthPx.coerceAtLeast(0),
            webViewHeightPx = heightPx.coerceAtLeast(0),
            pageScale = pageScale.takeIf { it.isFinite() && it > 0f } ?: current.pageScale,
            density = density.takeIf { it.isFinite() && it > 0f } ?: current.density,
            insetLeft = insetLeft.coerceAtLeast(0),
            insetTop = insetTop.coerceAtLeast(0),
            insetRight = insetRight.coerceAtLeast(0),
            insetBottom = insetBottom.coerceAtLeast(0),
        )
        return current
    }

    /** JS 프로브(viewport·dpr·scroll·visualViewport) 결과를 캐시에 반영한다. */
    @Synchronized
    fun updateFromPage(page: Map<String, Any?>?): ViewportInfo {
        current = current.mergedWithPage(page)
        return current
    }

    @Synchronized
    fun reset() {
        current = ViewportInfo()
    }
}

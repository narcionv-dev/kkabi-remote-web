package com.kkabi.remoteweb.state

import org.junit.Assert.assertEquals
import org.junit.Test

class HealthPolicyTest {

    @Test
    fun `Worker 상태 — 10초 미만 ONLINE, 30초 이하 STALE, 그 뒤·관측 없음 OFFLINE`() {
        val now = 100_000L
        assertEquals(WorkerHealth.OFFLINE, HealthPolicy.workerHealth(null, now))
        assertEquals(WorkerHealth.ONLINE, HealthPolicy.workerHealth(now - 9_999L, now))
        assertEquals(WorkerHealth.STALE, HealthPolicy.workerHealth(now - 10_000L, now))
        assertEquals(WorkerHealth.STALE, HealthPolicy.workerHealth(now - 30_000L, now))
        assertEquals(WorkerHealth.OFFLINE, HealthPolicy.workerHealth(now - 30_001L, now))
    }

    @Test
    fun `Android 연결 — 마지막 성공 응답이 90초 안이면 CONNECTED, 없거나 오래되면 DISCONNECTED`() {
        val now = 500_000L
        assertEquals(AndroidLink.DISCONNECTED, HealthPolicy.androidLink(null, now))
        assertEquals(AndroidLink.CONNECTED, HealthPolicy.androidLink(now - 90_000L, now))
        assertEquals(AndroidLink.DISCONNECTED, HealthPolicy.androidLink(now - 90_001L, now))
    }

    @Test
    fun `WebView 건강 — 생존과 watchdog 단계로 HEALTHY·RECOVERING·HUNG 을 가른다`() {
        assertEquals(WebViewHealth.HUNG, HealthPolicy.webViewHealth(alive = false, WatchdogPhase.OK))
        assertEquals(WebViewHealth.HEALTHY, HealthPolicy.webViewHealth(true, WatchdogPhase.OK))
        assertEquals(WebViewHealth.HEALTHY, HealthPolicy.webViewHealth(true, WatchdogPhase.PING))
        assertEquals(WebViewHealth.HEALTHY, HealthPolicy.webViewHealth(true, WatchdogPhase.RECOVERED))
        assertEquals(WebViewHealth.RECOVERING, HealthPolicy.webViewHealth(true, WatchdogPhase.RELOAD))
        assertEquals(WebViewHealth.RECOVERING, HealthPolicy.webViewHealth(true, WatchdogPhase.RECREATE))
        assertEquals(WebViewHealth.HUNG, HealthPolicy.webViewHealth(true, WatchdogPhase.HUNG))
        assertEquals(WebViewHealth.HUNG, HealthPolicy.webViewHealth(true, WatchdogPhase.PAUSED))
        assertEquals("READY", HealthPolicy.webViewHint(WebViewHealth.HEALTHY))
        assertEquals("LOADING", HealthPolicy.webViewHint(WebViewHealth.RECOVERING))
        assertEquals("HUNG", HealthPolicy.webViewHint(WebViewHealth.HUNG))
    }

    @Test
    fun `네 축은 서로를 대신하지 않는다 — Worker ONLINE 이어도 WebView HUNG, 화면 BLACK_OVERLAY 여도 WebView HEALTHY`() {
        val now = 10_000L
        val worker = HealthPolicy.workerHealth(now - 1_000L, now)
        val android = HealthPolicy.androidLink(now - 1_000L, now)
        val webview = HealthPolicy.webViewHealth(true, WatchdogPhase.HUNG)
        val screen = HealthPolicy.screenState(true, true, ScreenAwakeSettings(blackOverlay = true))
        val map = HealthPolicy.healthMap(worker, android, webview, screen)
        assertEquals("ONLINE", map["worker"])
        assertEquals("CONNECTED", map["android"])
        assertEquals("HUNG", map["webview"])
        assertEquals("BLACK_OVERLAY", map["screen"])
        assertEquals(setOf("worker", "android", "webview", "screen"), map.keys)

        // 반대 조합도 독립적이다.
        val healthyWebViewInDark = HealthPolicy.healthMap(
            WorkerHealth.OFFLINE,
            AndroidLink.DISCONNECTED,
            HealthPolicy.webViewHealth(true, WatchdogPhase.OK),
            ScreenState.BLACK_OVERLAY,
        )
        assertEquals("OFFLINE", healthyWebViewInDark["worker"])
        assertEquals("DISCONNECTED", healthyWebViewInDark["android"])
        assertEquals("HEALTHY", healthyWebViewInDark["webview"])
        assertEquals("BLACK_OVERLAY", healthyWebViewInDark["screen"])
    }
}

package com.kkabi.remoteweb.state

/**
 * 상태 축 분리(v0.7.1 P1 — 순수 Kotlin).
 *
 * 한 상태가 다른 상태를 뜻한다고 가정하지 않는다:
 * ```
 * WORKER   ONLINE | STALE | OFFLINE          (Worker가 마지막으로 폴링을 본 지 얼마나 지났나)
 * ANDROID  CONNECTED | DISCONNECTED          (앱이 Worker에 마지막으로 성공한 HTTP 응답이 언제였나)
 * WEBVIEW  HEALTHY | HUNG | RECOVERING       (watchdog 단계 + WebView 생존)
 * SCREEN   ACTIVE | DIMMED | BLACK_OVERLAY | SCREEN_OFF
 * ```
 * 예: Worker ONLINE 이어도 WebView 는 HUNG 일 수 있고, SCREEN 이 BLACK_OVERLAY 여도 WEBVIEW 는 HEALTHY 다.
 * Android 클래스에 기대지 않아 JVM 단위 테스트로 그대로 검증한다.
 */
enum class WorkerHealth(val wire: String) {
    ONLINE("ONLINE"),
    STALE("STALE"),
    OFFLINE("OFFLINE"),
}

enum class AndroidLink(val wire: String) {
    CONNECTED("CONNECTED"),
    DISCONNECTED("DISCONNECTED"),
}

enum class WebViewHealth(val wire: String) {
    HEALTHY("HEALTHY"),
    HUNG("HUNG"),
    RECOVERING("RECOVERING"),
}

enum class ScreenState(val wire: String) {
    ACTIVE("ACTIVE"),
    DIMMED("DIMMED"),
    BLACK_OVERLAY("BLACK_OVERLAY"),
    SCREEN_OFF("SCREEN_OFF"),
    ;

    companion object {
        fun fromWire(raw: String?): ScreenState? = entries.firstOrNull { it.wire == raw }
    }
}

object HealthPolicy {

    /** Worker `/status`의 ONLINE 기준과 같은 값(10초). */
    const val WORKER_ONLINE_MS = 10_000L
    /** Worker `/status`의 STALE 상한과 같은 값(30초). */
    const val WORKER_STALE_MS = 30_000L
    /** 앱↔Worker 링크 절단 판정 — 저전력 대기(30초 폴링)+재시도 여유를 포함한 90초. */
    const val ANDROID_LINK_TIMEOUT_MS = 90_000L

    /** 마지막 성공 폴링 관측 시각으로 Worker 상태를 정한다. */
    fun workerHealth(lastObservedPollAt: Long?, now: Long): WorkerHealth {
        if (lastObservedPollAt == null) return WorkerHealth.OFFLINE
        val age = now - lastObservedPollAt
        return when {
            age < WORKER_ONLINE_MS -> WorkerHealth.ONLINE
            age <= WORKER_STALE_MS -> WorkerHealth.STALE
            else -> WorkerHealth.OFFLINE
        }
    }

    /** 앱이 마지막으로 Worker에 성공 응답을 받은 시각으로 연결 상태를 정한다. */
    fun androidLink(lastHttpOkAt: Long?, now: Long): AndroidLink {
        if (lastHttpOkAt == null) return AndroidLink.DISCONNECTED
        return if (now - lastHttpOkAt <= ANDROID_LINK_TIMEOUT_MS) AndroidLink.CONNECTED else AndroidLink.DISCONNECTED
    }

    /** watchdog 단계 + WebView 생존으로 WebView 건강을 정한다. */
    fun webViewHealth(alive: Boolean, phase: WatchdogPhase): WebViewHealth {
        if (!alive) return WebViewHealth.HUNG
        return when (phase) {
            WatchdogPhase.OK, WatchdogPhase.PING, WatchdogPhase.RECOVERED -> WebViewHealth.HEALTHY
            WatchdogPhase.RELOAD, WatchdogPhase.RECREATE -> WebViewHealth.RECOVERING
            WatchdogPhase.HUNG, WatchdogPhase.PAUSED -> WebViewHealth.HUNG
        }
    }

    /**
     * 화면 상태.
     * - Activity가 앞에 없으면 SCREEN_OFF(실제 화면 꺼짐/백그라운드)
     * - 서비스가 실행 중이 아니면 검정 덮개는 절대 남지 않는다 → ACTIVE (stale overlay 방지)
     * - 실행 중 + `blackOverlay` → BLACK_OVERLAY (화면은 켜 둔 채 검정 덮개)
     * - 실행 중 + `keepScreenOn && dimScreen` → DIMMED
     */
    fun screenState(active: Boolean, running: Boolean, settings: ScreenAwakeSettings): ScreenState {
        if (!active) return ScreenState.SCREEN_OFF
        if (!running) return ScreenState.ACTIVE
        if (settings.blackOverlay) return ScreenState.BLACK_OVERLAY
        if (settings.keepScreenOn && settings.dimScreen) return ScreenState.DIMMED
        return ScreenState.ACTIVE
    }

    /** `state` 응답의 `health` 맵 — 네 축을 따로 싣는다(한 축이 다른 축을 뜻하지 않는다). */
    fun healthMap(
        worker: WorkerHealth,
        android: AndroidLink,
        webview: WebViewHealth,
        screen: ScreenState,
    ): Map<String, Any?> = linkedMapOf(
        "worker" to worker.wire,
        "android" to android.wire,
        "webview" to webview.wire,
        "screen" to screen.wire,
    )

    /** Worker `/next` 힌트의 `webview` 값(READY/LOADING/HUNG). */
    fun webViewHint(health: WebViewHealth): String = when (health) {
        WebViewHealth.HEALTHY -> "READY"
        WebViewHealth.RECOVERING -> "LOADING"
        WebViewHealth.HUNG -> "HUNG"
    }

    /** Worker `/next` 힌트의 `screen` 값(VISIBLE/BLACK_OVERLAY/OFF). */
    fun screenHint(screen: ScreenState): String = when (screen) {
        ScreenState.BLACK_OVERLAY -> "BLACK_OVERLAY"
        ScreenState.SCREEN_OFF -> "OFF"
        ScreenState.ACTIVE, ScreenState.DIMMED -> "VISIBLE"
    }
}

package com.kkabi.remoteweb.state

/**
 * WebView watchdog 상태(v0.7.0 P0-1 — 순수 Kotlin 정책).
 *
 * 원칙: **무한 대기·무한 재생성 금지.** `JS ping → 응답성 확인 → 실패 시에만 reload → 재실패 시에만
 * recreate → 그래도 안 되면 HUNG으로 두고 cooldown 뒤에 다시 확인.` 회복 순간은 `HUNG → RECOVERED`로
 * 기록한다(`hungCount`·`recoveredCount`·`lastHungAt`·`lastRecoveredAt`).
 *
 * 정책은 시간·불리언만 받는 순수 클래스라 JVM 단위 테스트로 그대로 검증하고, 실제 `evaluateJavascript`
 * ping·`reload()`·재생성은 서비스([com.kkabi.remoteweb.service.RemoteService])의 전용 watchdog 스레드가
 * 메인 스레드로 넘겨 수행한다. 그래서 폴링([com.kkabi.remoteweb.relay.RelayPoller])과 WebView 수명이
 * 분리된다 — WebView가 멈춰도 Android 폴링·HTTP는 계속 돈다.
 */
enum class WatchdogPhase(val wire: String) {
    OK("OK"),
    PING("PING"),
    RELOAD("RELOAD"),
    RECREATE("RECREATE"),
    RECOVERED("RECOVERED"),
    HUNG("HUNG"),
}

/** watchdog 스레드가 메인 스레드에 시키는 동작. */
enum class WatchdogAction {
    NONE,
    SEND_PING,
    RELOAD,
    RECREATE,
}

data class WatchdogStatus(
    val phase: WatchdogPhase,
    val hungCount: Int,
    val recoveredCount: Int,
    val attempts: Int,
    val lastPingOkAtMillis: Long,
    val lastHungAtMillis: Long,
    val lastRecoveredAtMillis: Long,
    val pingIntervalMillis: Long,
    val pingTimeoutMillis: Long,
    val recoveryTimeoutMillis: Long,
) {
    /** `state` 응답의 `watchdog` 값 — 민감정보 없음. */
    fun toStateMap(): Map<String, Any?> = linkedMapOf(
        "phase" to phase.wire,
        "hungCount" to hungCount,
        "recoveredCount" to recoveredCount,
        "attempts" to attempts,
        "lastPingOkAt" to lastPingOkAtMillis,
        "lastHungAt" to lastHungAtMillis,
        "lastRecoveredAt" to lastRecoveredAtMillis,
        "pingIntervalMillis" to pingIntervalMillis,
        "pingTimeoutMillis" to pingTimeoutMillis,
        "recoveryTimeoutMillis" to recoveryTimeoutMillis,
    )
}

/**
 * @param pingIntervalMillis 정상일 때 JS ping 간격(기본 15초)
 * @param pingTimeoutMillis ping 응답 제한(기본 5초) — 넘기면 HUNG → RELOAD
 * @param recoveryTimeoutMillis reload/recreate 뒤 회복 확인 제한(기본 20초) — 넘기면 다음 단계
 * @param cooldownMillis HUNG으로 끝난 뒤 다음 ping까지 쉬는 시간(기본 60초)
 * @param maxAttempts 총 복구 시도 횟수(기본 2 = RELOAD 1회 + RECREATE 1회)
 */
class WebViewWatchdog(
    val pingIntervalMillis: Long = DEFAULT_PING_INTERVAL_MILLIS,
    val pingTimeoutMillis: Long = DEFAULT_PING_TIMEOUT_MILLIS,
    val recoveryTimeoutMillis: Long = DEFAULT_RECOVERY_TIMEOUT_MILLIS,
    val cooldownMillis: Long = DEFAULT_COOLDOWN_MILLIS,
    private val maxAttempts: Int = DEFAULT_MAX_ATTEMPTS,
) {

    private var phase: WatchdogPhase = WatchdogPhase.OK
    private var phaseStartedAt: Long = 0L
    private var lastPingSentAt: Long = 0L
    private var lastPingOkAt: Long = 0L
    private var lastHungAt: Long = 0L
    private var lastRecoveredAt: Long = 0L
    private var hungCount: Int = 0
    private var recoveredCount: Int = 0
    private var attempts: Int = 0
    private var inRecovery: Boolean = false
    private var awaitingPing: Boolean = false
    private var cooldownUntil: Long = 0L

    /**
     * 매 tick(서비스 watchdog 스레드, 보통 1초)에서 부른다.
     * 서비스가 멈췄거나 WebView가 없으면 아무 것도 하지 않는다.
     */
    @Synchronized
    fun onTick(now: Long, running: Boolean, webViewAlive: Boolean): WatchdogAction {
        if (!running || !webViewAlive) {
            if (awaitingPing || inRecovery) {
                phase = WatchdogPhase.OK
                awaitingPing = false
                inRecovery = false
                attempts = 0
                lastPingSentAt = 0L
            }
            return WatchdogAction.NONE
        }
        when (phase) {
            WatchdogPhase.OK, WatchdogPhase.RECOVERED -> {
                if (lastPingSentAt == 0L || now - lastPingSentAt >= pingIntervalMillis) {
                    phase = WatchdogPhase.PING
                    phaseStartedAt = now
                    awaitingPing = true
                    return WatchdogAction.SEND_PING
                }
            }

            WatchdogPhase.PING -> {
                if (now - phaseStartedAt > pingTimeoutMillis) {
                    // 무응답 → HUNG 기록 후 1차 복구(reload).
                    hungCount += 1
                    lastHungAt = now
                    inRecovery = true
                    attempts = 1
                    awaitingPing = false
                    phase = WatchdogPhase.RELOAD
                    phaseStartedAt = now
                    return WatchdogAction.RELOAD
                }
            }

            WatchdogPhase.RELOAD, WatchdogPhase.RECREATE -> {
                if (now - phaseStartedAt > recoveryTimeoutMillis) {
                    if (attempts < maxAttempts) {
                        attempts += 1
                        phase = WatchdogPhase.RECREATE
                        phaseStartedAt = now
                        return WatchdogAction.RECREATE
                    }
                    // 두 번 다 실패 — HUNG으로 두고 cooldown 뒤에 다시 확인한다(무한 재생성 금지).
                    phase = WatchdogPhase.HUNG
                    phaseStartedAt = now
                    cooldownUntil = now + cooldownMillis
                    awaitingPing = false
                    return WatchdogAction.NONE
                }
            }

            WatchdogPhase.HUNG -> {
                if (now >= cooldownUntil) {
                    // cooldown이 끝나면 바로 다시 확인(ping)부터 시작한다.
                    phase = WatchdogPhase.PING
                    phaseStartedAt = now
                    awaitingPing = true
                    attempts = 0
                    inRecovery = false
                    lastPingSentAt = now
                    return WatchdogAction.SEND_PING
                }
            }
        }
        return WatchdogAction.NONE
    }

    /** ping을 보낸 직후(메인 스레드로 넘긴 시점) 기록한다. */
    @Synchronized
    fun onPingSent(now: Long) {
        lastPingSentAt = now
        if (phase == WatchdogPhase.OK || phase == WatchdogPhase.RECOVERED) {
            phase = WatchdogPhase.PING
            phaseStartedAt = now
            awaitingPing = true
        }
    }

    /**
     * ping 응답(JS 콜백) 또는 복구 reload/recreate 뒤 `onPageFinished`가 왔을 때.
     * 복구 중이었다면 `RECOVERED`로 기록하고 `true`를 돌려준다.
     */
    @Synchronized
    fun onPingOk(now: Long): Boolean {
        lastPingOkAt = now
        awaitingPing = false
        lastPingSentAt = now
        if (inRecovery) {
            phase = WatchdogPhase.RECOVERED
            phaseStartedAt = now
            lastRecoveredAt = now
            recoveredCount += 1
            attempts = 0
            inRecovery = false
            return true
        }
        if (phase == WatchdogPhase.PING) {
            phase = WatchdogPhase.OK
            phaseStartedAt = now
            return true
        }
        return false
    }

    /**
     * `onRenderProcessGone`(렌더러 프로세스가 죽음) — 즉시 HUNG을 기록하고 **재생성** 단계로 넘긴다.
     * 이미 어떤 복구 단계에 있었더라도 한 번 더 HUNG으로 세지 않고 재생성만 준비한다.
     */
    @Synchronized
    fun onRenderProcessGone(now: Long) {
        if (!inRecovery) {
            hungCount += 1
            lastHungAt = now
        }
        inRecovery = true
        awaitingPing = false
        attempts = if (attempts < maxAttempts) attempts + 1 else maxAttempts
        phase = WatchdogPhase.RECREATE
        phaseStartedAt = now
    }

    /** 복구 단계(RELOAD/RECREATE)에서 reload/recreate를 실제로 시작한 시각을 갱신한다. */
    @Synchronized
    fun onRecoveryStarted(now: Long) {
        if (phase == WatchdogPhase.RELOAD || phase == WatchdogPhase.RECREATE) phaseStartedAt = now
    }

    @Synchronized
    fun status(): WatchdogStatus = WatchdogStatus(
        phase = phase,
        hungCount = hungCount,
        recoveredCount = recoveredCount,
        attempts = attempts,
        lastPingOkAtMillis = lastPingOkAt,
        lastHungAtMillis = lastHungAt,
        lastRecoveredAtMillis = lastRecoveredAt,
        pingIntervalMillis = pingIntervalMillis,
        pingTimeoutMillis = pingTimeoutMillis,
        recoveryTimeoutMillis = recoveryTimeoutMillis,
    )

    @Synchronized
    fun reset() {
        phase = WatchdogPhase.OK
        phaseStartedAt = 0L
        lastPingSentAt = 0L
        lastPingOkAt = 0L
        lastHungAt = 0L
        lastRecoveredAt = 0L
        hungCount = 0
        recoveredCount = 0
        attempts = 0
        inRecovery = false
        awaitingPing = false
        cooldownUntil = 0L
    }

    companion object {
        const val DEFAULT_PING_INTERVAL_MILLIS = 15_000L
        const val DEFAULT_PING_TIMEOUT_MILLIS = 5_000L
        const val DEFAULT_RECOVERY_TIMEOUT_MILLIS = 20_000L
        const val DEFAULT_COOLDOWN_MILLIS = 60_000L
        const val DEFAULT_MAX_ATTEMPTS = 2

        /** watchdog가 보내는 JS ping — 응답이 오면 WebView 렌더러·JS가 살아 있다는 뜻이다. */
        const val PING_SCRIPT = "(function(){return 'pong';})()"
    }
}

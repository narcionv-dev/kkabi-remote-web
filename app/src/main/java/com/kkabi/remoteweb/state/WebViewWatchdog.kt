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
    /** v0.7.1 — 반복 복구가 상한을 넘어 자동 복구를 멈춘 상태(수동 resume·서비스 재시작까지). */
    PAUSED("PAUSED"),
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
    /** v0.7.1 — 안정 구간 없이 이어진 복구 횟수(백오프 단계). */
    val recoveryStreak: Int = 0,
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
        "recoveryStreak" to recoveryStreak,
        "paused" to (phase == WatchdogPhase.PAUSED),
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
 * @param backoffDelays v0.7.1 복구 백오프 — 연속 복구 1회차 0ms(즉시), 2회차 10초, 3회차 30초, 4회차 2분.
 *   그보다 더 이어지면(5회차) `PAUSED`로 자동 복구를 멈춘다(무한 재생성·무한 crash loop 방지).
 * @param stableResetMillis v0.7.1 — 이만큼 정상 상태가 유지되면 recovery streak를 0으로 되돌린다(5분).
 */
class WebViewWatchdog(
    val pingIntervalMillis: Long = DEFAULT_PING_INTERVAL_MILLIS,
    val pingTimeoutMillis: Long = DEFAULT_PING_TIMEOUT_MILLIS,
    val recoveryTimeoutMillis: Long = DEFAULT_RECOVERY_TIMEOUT_MILLIS,
    val cooldownMillis: Long = DEFAULT_COOLDOWN_MILLIS,
    private val maxAttempts: Int = DEFAULT_MAX_ATTEMPTS,
    private val backoffDelays: List<Long> = DEFAULT_BACKOFF_DELAYS,
    val stableResetMillis: Long = DEFAULT_STABLE_RESET_MILLIS,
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
    /** v0.7.1 — 백오프 대기 중이라 아직 복구 동작을 시작하지 않은 상태. */
    private var pendingRecovery: Boolean = false
    /** 백오프가 끝나면 할 복구 동작(RELOAD 또는 RECREATE). */
    private var pendingAction: WatchdogAction = WatchdogAction.RELOAD
    /** v0.7.1 — 안정 구간 없이 이어진 복구 횟수. */
    private var recoveryStreak: Int = 0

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
                    // 무응답 → HUNG 기록 후 복구. 연속 복구면 백오프만큼 기다렸다가 시작한다.
                    return beginRecovery(now, WatchdogAction.RELOAD, firstAttempt = true)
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
                    inRecovery = false
                    pendingRecovery = false
                    return WatchdogAction.NONE
                }
            }

            WatchdogPhase.HUNG -> {
                if (now >= cooldownUntil) {
                    if (pendingRecovery) {
                        // 백오프 대기 끝 — 예정했던 복구를 이제 시작한다(재시도 횟수는 beginRecovery가 이미 셈).
                        pendingRecovery = false
                        if (pendingAction == WatchdogAction.RECREATE) {
                            phase = WatchdogPhase.RECREATE
                            phaseStartedAt = now
                            return WatchdogAction.RECREATE
                        }
                        inRecovery = true
                        attempts = 1
                        phase = WatchdogPhase.RELOAD
                        phaseStartedAt = now
                        return WatchdogAction.RELOAD
                    }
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

            WatchdogPhase.PAUSED -> return WatchdogAction.NONE
        }
        return WatchdogAction.NONE
    }

    /**
     * v0.7.1 — 새 복구 시작. 연속 streak을 세고 백오프 표를 본다.
     * 1회차(0ms)는 즉시 복구, 2회차 10초·3회차 30초·4회차 2분 대기, 5회차부터 PAUSED.
     */
    private fun beginRecovery(now: Long, action: WatchdogAction, firstAttempt: Boolean): WatchdogAction {
        if (firstAttempt) {
            hungCount += 1
            lastHungAt = now
            awaitingPing = false
            attempts = 0
        }
        recoveryStreak += 1
        if (recoveryStreak > backoffDelays.size) {
            phase = WatchdogPhase.PAUSED
            phaseStartedAt = now
            inRecovery = false
            pendingRecovery = false
            awaitingPing = false
            return WatchdogAction.NONE
        }
        val delay = backoffDelays[recoveryStreak - 1].coerceAtLeast(0L)
        if (delay == 0L) {
            pendingRecovery = false
            if (action == WatchdogAction.RECREATE) {
                inRecovery = true
                attempts = if (attempts < maxAttempts) attempts + 1 else maxAttempts
                phase = WatchdogPhase.RECREATE
                phaseStartedAt = now
                return WatchdogAction.RECREATE
            }
            inRecovery = true
            attempts = 1
            phase = WatchdogPhase.RELOAD
            phaseStartedAt = now
            return WatchdogAction.RELOAD
        }
        // 백오프 대기 — HUNG으로 두고 cooldownUntil 뒤에 pendingAction을 시작한다.
        phase = WatchdogPhase.HUNG
        phaseStartedAt = now
        cooldownUntil = now + delay
        pendingRecovery = true
        pendingAction = action
        inRecovery = false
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
            pendingRecovery = false
            maybeResetStreak(now)
            return true
        }
        if (phase == WatchdogPhase.PING) {
            phase = WatchdogPhase.OK
            phaseStartedAt = now
            maybeResetStreak(now)
            return true
        }
        if (phase == WatchdogPhase.OK || phase == WatchdogPhase.RECOVERED) maybeResetStreak(now)
        return false
    }

    /** v0.7.1 — 마지막 HUNG 뒤 [stableResetMillis] 동안 정상이면 연속 복구 횟수를 되돌린다. */
    private fun maybeResetStreak(now: Long) {
        if (recoveryStreak == 0) return
        if (hungCount == 0 || now - lastHungAt >= stableResetMillis) recoveryStreak = 0
    }

    /**
     * `onRenderProcessGone`(렌더러 프로세스가 죽음) — 즉시 HUNG을 기록하고 **재생성** 단계로 넘긴다.
     * 이미 어떤 복구 단계에 있었더라도 한 번 더 HUNG으로 세지 않고 재생성만 준비한다.
     */
    @Synchronized
    fun onRenderProcessGone(now: Long) {
        // v0.7.1 — 렌더러 크래시도 연속 복구 횟수에 넣는다(반복 crash → 백오프 → 5회차 PAUSED).
        val firstInCycle = !inRecovery
        if (firstInCycle) {
            hungCount += 1
            lastHungAt = now
        }
        awaitingPing = false
        // 렌더러 크래시는 그 자체로 한 번의 복구 사이클이다(새 WebView가 또 죽어도 매번 센다 → 반복 crash PAUSED).
        recoveryStreak += 1
        if (recoveryStreak > backoffDelays.size) {
            phase = WatchdogPhase.PAUSED
            phaseStartedAt = now
            inRecovery = false
            pendingRecovery = false
            return
        }
        val delay = backoffDelays[(recoveryStreak - 1).coerceAtLeast(0)].coerceAtLeast(0L)
        if (delay > 0L) {
            phase = WatchdogPhase.HUNG
            phaseStartedAt = now
            cooldownUntil = now + delay
            pendingRecovery = true
            pendingAction = WatchdogAction.RECREATE
            inRecovery = false
            return
        }
        inRecovery = true
        attempts = if (attempts < maxAttempts) attempts + 1 else maxAttempts
        phase = WatchdogPhase.RECREATE
        phaseStartedAt = now
    }

    /** v0.7.1 — PAUSED를 수동으로 풀고 다음 tick부터 다시 확인한다. */
    @Synchronized
    fun resume(now: Long) {
        if (phase != WatchdogPhase.PAUSED) return
        phase = WatchdogPhase.OK
        phaseStartedAt = now
        lastPingSentAt = 0L
        attempts = 0
        inRecovery = false
        pendingRecovery = false
        awaitingPing = false
        recoveryStreak = 0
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
        recoveryStreak = recoveryStreak,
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
        pendingRecovery = false
        pendingAction = WatchdogAction.RELOAD
        recoveryStreak = 0
    }

    companion object {
        const val DEFAULT_PING_INTERVAL_MILLIS = 15_000L
        const val DEFAULT_PING_TIMEOUT_MILLIS = 5_000L
        const val DEFAULT_RECOVERY_TIMEOUT_MILLIS = 20_000L
        const val DEFAULT_COOLDOWN_MILLIS = 60_000L
        const val DEFAULT_MAX_ATTEMPTS = 2
        /** v0.7.1 복구 백오프: 1회차 즉시 · 2회차 10초 · 3회차 30초 · 4회차 2분 · 5회차 PAUSED. */
        val DEFAULT_BACKOFF_DELAYS: List<Long> = listOf(0L, 10_000L, 30_000L, 120_000L)
        /** v0.7.1 — 이만큼 정상이 유지되면 연속 복구 횟수 초기화(5분). */
        const val DEFAULT_STABLE_RESET_MILLIS = 5 * 60 * 1000L

        /** watchdog가 보내는 JS ping — 응답이 오면 WebView 렌더러·JS가 살아 있다는 뜻이다. */
        const val PING_SCRIPT = "(function(){return 'pong';})()"
    }
}

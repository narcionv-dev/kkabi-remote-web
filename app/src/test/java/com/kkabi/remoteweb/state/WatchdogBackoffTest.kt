package com.kkabi.remoteweb.state

import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test

class WatchdogBackoffTest {

    private fun watchdog(
        backoff: List<Long> = listOf(0L, 1_000L, 3_000L, 12_000L),
        stableResetMillis: Long = 5_000L,
    ) = WebViewWatchdog(
        pingIntervalMillis = 100L,
        pingTimeoutMillis = 50L,
        recoveryTimeoutMillis = 50L,
        cooldownMillis = 100L,
        maxAttempts = 2,
        backoffDelays = backoff,
        stableResetMillis = stableResetMillis,
    )

    /** RELOAD/RECREATE가 시작된 시점 [start]에서 복구 실패 → HUNG cooldown → 다음 ping(SEND_PING)까지 진행. */
    private fun driveToNextPing(w: WebViewWatchdog, start: Long): Long {
        var t = start
        w.onRecoveryStarted(t)
        t += 51
        assertEquals(WatchdogAction.RECREATE, w.onTick(t, running = true, webViewAlive = true))
        w.onRecoveryStarted(t)
        t += 51
        assertEquals(WatchdogAction.NONE, w.onTick(t, running = true, webViewAlive = true))
        assertEquals(WatchdogPhase.HUNG, w.status().phase)
        t += 100 // cooldown
        assertEquals(WatchdogAction.SEND_PING, w.onTick(t, running = true, webViewAlive = true))
        return t
    }

    @Test
    fun `Watchdog backoff — 1회차 즉시, 2회차 10초(테스트 1초), 3회차 30초(3초), 4회차 2분(12초), 5회차 PAUSED`() {
        val delays = listOf(0L, 1_000L, 3_000L, 12_000L)
        val w = watchdog(backoff = delays)
        assertEquals(WatchdogAction.SEND_PING, w.onTick(100L, true, true))
        w.onPingSent(100L)

        // 1회차 — 즉시 RELOAD
        var t = 100L + 51L
        assertEquals(WatchdogAction.RELOAD, w.onTick(t, true, true))
        assertEquals(1, w.status().recoveryStreak)
        assertEquals(WatchdogPhase.RELOAD, w.status().phase)
        assertEquals(1, w.status().hungCount)

        for (cycle in 2..5) {
            t = driveToNextPing(w, t) // SEND_PING 시점
            val timeoutAt = t + 51L
            val action = w.onTick(timeoutAt, true, true)
            if (cycle <= 4) {
                val delay = delays[cycle - 1]
                // 백오프 대기: 즉시 복구하지 않고 HUNG으로 기다린다.
                assertEquals("cycle $cycle 는 백오프 대기", WatchdogAction.NONE, action)
                assertEquals(BatchPhasePlaceholder.HUNG_VALUE, w.status().phase.wire)
                assertEquals(cycle, w.status().recoveryStreak)
                assertEquals(WatchdogAction.NONE, w.onTick(timeoutAt + delay - 1, true, true))
                assertEquals(WatchdogAction.RELOAD, w.onTick(timeoutAt + delay, true, true))
                t = timeoutAt + delay
            } else {
                // 5회차 — 자동 복구를 멈춘다.
                assertEquals(WatchdogAction.NONE, action)
                assertEquals(WatchdogPhase.PAUSED, w.status().phase)
                assertTrue(w.status().toStateMap()["paused"] == true)
                assertEquals(WatchdogAction.NONE, w.onTick(timeoutAt + 1_000_000, true, true))
                assertEquals(WatchdogPhase.PAUSED, w.status().phase)
            }
        }

        // 수동 resume — 다시 확인(ping)부터 시작한다.
        w.resume(now = 999_000L)
        assertEquals(WatchdogPhase.OK, w.status().phase)
        assertEquals(0, w.status().recoveryStreak)
        assertEquals(WatchdogAction.SEND_PING, w.onTick(999_100L, true, true))
    }

    @Test
    fun `Watchdog backoff — 기본 백오프 표는 0·10초·30초·2분이고 안정 5분 뒤 counter가 초기화된다`() {
        assertEquals(listOf(0L, 10_000L, 30_000L, 120_000L), WebViewWatchdog.DEFAULT_BACKOFF_DELAYS)
        assertEquals(5 * 60 * 1000L, WebViewWatchdog.DEFAULT_STABLE_RESET_MILLIS)

        val w = watchdog(stableResetMillis = 5_000L)
        w.onTick(100L, true, true)
        w.onPingSent(100L)
        assertEquals(WatchdogAction.RELOAD, w.onTick(151L, true, true))
        assertEquals(1, w.status().recoveryStreak)
        // 복구 성공 → RECOVERED. 아직 안정 시간이 지나지 않았으니 streak 유지.
        assertTrue(w.onPingOk(200L))
        assertEquals(WatchdogPhase.RECOVERED, w.status().phase)
        assertEquals(1, w.status().recoveryStreak)

        // 안정 시간이 지난 ping 응답이 오면 streak 초기화 → 다음 장애는 다시 즉시 복구.
        w.onPingOk(200L + 5_000L)
        assertEquals(0, w.status().recoveryStreak)
        assertEquals(WatchdogAction.SEND_PING, w.onTick(200L + 5_100L, true, true))
        assertEquals(WatchdogAction.RELOAD, w.onTick(200L + 5_151L, true, true))
        assertEquals("streak 리셋 뒤이므로 1회차(즉시)", 1, w.status().recoveryStreak)
    }

    @Test
    fun `Watchdog backoff — 반복 WebView crash(onRenderProcessGone)도 세다가 5회차에 PAUSED`() {
        val w = watchdog()
        w.onRenderProcessGone(1_000L)
        assertEquals(WatchdogPhase.RECREATE, w.status().phase)
        assertEquals(1, w.status().recoveryStreak)

        // 두 번째 crash — 1초 백오프(HUNG 대기) 뒤 RECREATE
        w.onRenderProcessGone(2_000L)
        assertEquals(WatchdogPhase.HUNG, w.status().phase)
        assertEquals(2, w.status().recoveryStreak)
        assertEquals(WatchdogAction.NONE, w.onTick(2_999L, true, true))
        assertEquals(WatchdogAction.RECREATE, w.onTick(3_000L, true, true))
        assertEquals(WatchdogPhase.RECREATE, w.status().phase)

        // 세 번째(3초), 네 번째(12초)를 거쳐 다섯 번째는 PAUSED.
        w.onRenderProcessGone(4_000L)
        assertEquals(3, w.status().recoveryStreak)
        assertEquals(WatchdogAction.NONE, w.onTick(6_999L, true, true))
        assertEquals(WatchdogAction.RECREATE, w.onTick(7_000L, true, true))
        w.onRenderProcessGone(8_000L)
        assertEquals(4, w.status().recoveryStreak)
        assertEquals(WatchdogAction.RECREATE, w.onTick(20_000L, true, true))
        w.onRenderProcessGone(21_000L)
        assertEquals(WatchdogPhase.PAUSED, w.status().phase)
        assertEquals(5, w.status().recoveryStreak)
        assertEquals(WatchdogAction.NONE, w.onTick(100_000L, true, true))
    }
}

private object BatchPhasePlaceholder {
    const val HUNG_VALUE = "HUNG"
}

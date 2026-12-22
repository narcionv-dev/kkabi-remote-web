package com.kkabi.remoteweb.state

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class WebViewWatchdogTest {

    private fun watchdog(
        pingInterval: Long = 15_000L,
        pingTimeout: Long = 5_000L,
        recoveryTimeout: Long = 20_000L,
        cooldown: Long = 60_000L,
        maxAttempts: Int = 2,
    ) = WebViewWatchdog(pingInterval, pingTimeout, recoveryTimeout, cooldown, maxAttempts)

    @Test
    fun `정상일 때는 일정 간격마다 JS ping만 보내고 reload하지 않는다`() {
        val w = watchdog()
        assertEquals(WatchdogAction.SEND_PING, w.onTick(15_000L, running = true, webViewAlive = true))
        w.onPingSent(15_000L)
        assertTrue("ping 응답은 PING→OK 전이", w.onPingOk(16_000L))
        assertEquals(WatchdogPhase.OK, w.status().phase)
        assertEquals(0, w.status().recoveredCount)
        assertEquals(16_000L, w.status().lastPingOkAtMillis)
        // ping 간격 전에는 아무 것도 하지 않는다.
        assertEquals(WatchdogAction.NONE, w.onTick(25_000L, true, true))
        // 간격이 지나면 다시 ping
        assertEquals(WatchdogAction.SEND_PING, w.onTick(31_000L, true, true))
    }

    @Test
    fun `ping 무응답이면 HUNG을 기록하고 reload 한 번만 한다`() {
        val w = watchdog()
        assertEquals(WatchdogAction.SEND_PING, w.onTick(15_000L, true, true))
        w.onPingSent(15_000L)
        // pingTimeout(5초) 이내에는 기다린다.
        assertEquals(WatchdogAction.NONE, w.onTick(19_000L, true, true))
        assertEquals(WatchdogAction.RELOAD, w.onTick(20_001L, true, true))
        val status = w.status()
        assertEquals(WatchdogPhase.RELOAD, status.phase)
        assertEquals(1, status.hungCount)
        assertEquals(20_001L, status.lastHungAtMillis)
        // 복구 중에는 reload를 반복하지 않는다.
        assertEquals(WatchdogAction.NONE, w.onTick(25_000L, true, true))
    }

    @Test
    fun `reload 뒤 회복 확인이 안 되면 recreate로 한 번 넘어가고 그래도 안 되면 HUNG으로 멈춘다`() {
        val w = watchdog()
        w.onTick(15_000L, true, true)
        w.onPingSent(15_000L)
        assertEquals(WatchdogAction.RELOAD, w.onTick(20_001L, true, true))
        w.onRecoveryStarted(20_001L)
        // recoveryTimeout(20초) 경과 → recreate
        assertEquals(WatchdogAction.RECREATE, w.onTick(40_002L, true, true))
        w.onRecoveryStarted(40_002L)
        // 다시 20초 경과 → 더 이상 재생성하지 않고 HUNG + cooldown
        assertEquals(WatchdogAction.NONE, w.onTick(60_003L, true, true))
        assertEquals(WatchdogPhase.HUNG, w.status().phase)
        assertEquals(1, w.status().hungCount)
        // cooldown(60초) 안에는 아무 것도 안 한다.
        assertEquals(WatchdogAction.NONE, w.onTick(70_000L, true, true))
        // cooldown 뒤 다시 ping부터 시작한다.
        assertEquals(WatchdogAction.SEND_PING, w.onTick(120_004L, true, true))
    }

    @Test
    fun `복구 중 ping 응답이나 page finished가 오면 HUNG에서 RECOVERED로 기록한다`() {
        val w = watchdog()
        w.onTick(15_000L, true, true)
        w.onPingSent(15_000L)
        assertEquals(WatchdogAction.RELOAD, w.onTick(20_001L, true, true))
        assertTrue("복구 중 응답은 RECOVERED 전이", w.onPingOk(22_000L))
        val status = w.status()
        assertEquals(WatchdogPhase.RECOVERED, status.phase)
        assertEquals(1, status.recoveredCount)
        assertEquals(22_000L, status.lastRecoveredAtMillis)
        assertEquals(1, status.hungCount)
    }

    @Test
    fun `렌더러 프로세스가 죽으면 HUNG을 기록하고 재생성 단계로 간다`() {
        val w = watchdog()
        w.onRenderProcessGone(50_000L)
        val status = w.status()
        assertEquals(WatchdogPhase.RECREATE, status.phase)
        assertEquals(1, status.hungCount)
        assertEquals(50_000L, status.lastHungAtMillis)
        assertTrue(w.onPingOk(51_000L))
        assertEquals(WatchdogPhase.RECOVERED, w.status().phase)
        assertEquals(1, w.status().recoveredCount)
    }

    @Test
    fun `서비스가 멈추거나 WebView가 없으면 아무 것도 하지 않는다`() {
        val w = watchdog()
        assertEquals(WatchdogAction.NONE, w.onTick(15_000L, running = false, webViewAlive = true))
        assertEquals(WatchdogAction.NONE, w.onTick(15_000L, running = true, webViewAlive = false))
        assertEquals(WatchdogPhase.OK, w.status().phase)
        // 복구 중에 서비스가 멈추면 깨끗이 초기화된다.
        w.onTick(15_000L, true, true)
        w.onPingSent(15_000L)
        assertEquals(WatchdogAction.RELOAD, w.onTick(20_001L, true, true))
        assertEquals(WatchdogAction.NONE, w.onTick(21_000L, running = false, webViewAlive = true))
        assertEquals(WatchdogPhase.OK, w.status().phase)
        assertEquals(0, w.status().attempts)
    }

    @Test
    fun `설정한 timeout 값을 그대로 쓰고 상태 map에는 민감정보가 없다`() {
        val w = watchdog(pingInterval = 1_000L, pingTimeout = 300L, recoveryTimeout = 500L, cooldown = 2_000L)
        assertEquals(WatchdogAction.SEND_PING, w.onTick(1_000L, true, true))
        w.onPingSent(1_000L)
        assertEquals(WatchdogAction.RELOAD, w.onTick(1_301L, true, true))
        val map = w.status().toStateMap()
        assertEquals("RELOAD", map["phase"])
        assertEquals(1_000L, map["pingIntervalMillis"])
        assertEquals(300L, map["pingTimeoutMillis"])
        assertEquals(500L, map["recoveryTimeoutMillis"])
        val json = com.kkabi.remoteweb.relay.Json.stringify(map).lowercase()
        for (forbidden in listOf("token", "bearer", "cookie", "secret")) {
            assertFalse(json.contains(forbidden))
        }
        w.reset()
        assertEquals(WatchdogPhase.OK, w.status().phase)
        assertEquals(0, w.status().hungCount)
    }
}

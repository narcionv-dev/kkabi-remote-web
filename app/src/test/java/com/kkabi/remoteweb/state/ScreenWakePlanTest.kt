package com.kkabi.remoteweb.state

import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * v0.8.5 — 슬립·자동 깨움(화면 꺼짐 안전 깨우기 · OLED BLACK_OVERLAY 수면 복구 · 상태 보고) 순수 로직 테스트.
 */
class ScreenWakePlanTest {

    // --- 깨우기 판단 -------------------------------------------------------

    @Test
    fun `화면이 이미 켜져 있으면 already_interactive 이고 OS 깨우기를 하지 않는다`() {
        for (secure in listOf(false, true)) {
            val decision = ScreenWakePlan.decide(screenInteractive = true, keyguardSecure = secure)
            assertEquals(WakeResult.ALREADY_INTERACTIVE, decision.result)
            assertEquals("already_interactive", decision.wakeResult)
            assertFalse(decision.requestWakeup)
            assertFalse(decision.showWhenLocked)
            assertFalse(decision.turnScreenOn)
        }
    }

    @Test
    fun `화면 꺼짐과 보안 잠금이면 keyguard_secure 이고 절대 깨우지 않는다`() {
        val decision = ScreenWakePlan.decide(screenInteractive = false, keyguardSecure = true)
        assertEquals(WakeResult.KEYGUARD_SECURE, decision.result)
        assertEquals("keyguard_secure", decision.wakeResult)
        assertFalse("PIN·패턴 잠금은 절대 우회하지 않는다", decision.requestWakeup)
        assertFalse(decision.showWhenLocked)
        assertFalse(decision.turnScreenOn)
    }

    @Test
    fun `화면 꺼짐과 잠금 없음이면 wakeup_requested 이고 안전하게 깨운다`() {
        val decision = ScreenWakePlan.decide(screenInteractive = false, keyguardSecure = false)
        assertEquals(WakeResult.WAKEUP_REQUESTED, decision.result)
        assertEquals("wakeup_requested", decision.wakeResult)
        assertTrue(decision.requestWakeup)
        assertTrue("setShowWhenLocked(true) 를 건다", decision.showWhenLocked)
        assertTrue("setTurnScreenOn(true) 을 건다", decision.turnScreenOn)
    }

    @Test
    fun `wakeResult 문자열 헬퍼는 상태 값과 같다`() {
        assertEquals("already_interactive", ScreenWakePlan.wakeResult(true, true))
        assertEquals("keyguard_secure", ScreenWakePlan.wakeResult(false, true))
        assertEquals("wakeup_requested", ScreenWakePlan.wakeResult(false, false))
    }

    @Test
    fun `wakeup WakeLock 은 5초 이하로 제한되고 태그가 있다`() {
        assertEquals(5_000L, ScreenWakePlan.WAKEUP_LOCK_TIMEOUT_MILLIS)
        assertTrue(ScreenWakePlan.WAKEUP_LOCK_TIMEOUT_MILLIS in 1..5_000L)
        assertTrue(ScreenWakePlan.WAKEUP_LOCK_TAG.isNotBlank())
    }

    @Test
    fun `WakeResult wire 문자열 왕복 변환`() {
        WakeResult.entries.forEach { result ->
            assertEquals(result, WakeResult.fromWire(result.wire))
        }
        assertNull(WakeResult.fromWire(null))
        assertNull(WakeResult.fromWire("unknown"))
    }

    // --- OLED BLACK_OVERLAY 수면 복구 -----------------------------------------

    private val sleepSettings = ScreenAwakeSettings(
        keepScreenOn = false,
        dimScreen = true,
        blackOverlay = true,
    )

    @Test
    fun `포그라운드 복귀 - 실행 중이고 저장값 blackOverlay 면 keepScreenOn·밝기 0_004f·검정 덮개를 되살린다`() {
        val plan = ScreenAwakePolicy.foregroundPlan(sleepSettings, serviceRunning = true)
        assertTrue(plan.keepScreenOn)
        assertTrue(plan.blackOverlay)
        assertEquals(ScreenAwakePolicy.OVERLAY_BRIGHTNESS, plan.brightness)
        assertEquals(0.004f, plan.brightness!!, 0f)
        assertEquals(ScreenAwakePolicy.OVERLAY_BRIGHTNESS, ScreenAwakePolicy.brightnessOverride(plan), 0f)
        assertEquals(ScreenState.BLACK_OVERLAY, HealthPolicy.screenState(true, true, sleepSettings))
    }

    @Test
    fun `BLACK_OVERLAY 복구 필요 여부 - 꺼져 있다 되살리고 이미 켜져 있거나 다른 조건이면 아니다`() {
        assertTrue(ScreenAwakePolicy.overlayRecoveryNeeded(false, sleepSettings, serviceRunning = true))
        assertFalse(ScreenAwakePolicy.overlayRecoveryNeeded(true, sleepSettings, serviceRunning = true))
        assertFalse(
            ScreenAwakePolicy.overlayRecoveryNeeded(
                false,
                ScreenAwakeSettings(blackOverlay = false),
                serviceRunning = true,
            ),
        )
        assertFalse(
            "서비스가 멈췄으면 복구하지 않는다",
            ScreenAwakePolicy.overlayRecoveryNeeded(false, sleepSettings, serviceRunning = false),
        )
    }

    @Test
    fun `v0_7_1 불변 - 서비스가 멈추면 저장값 blackOverlay 가 켜져 있어도 검정 덮개를 내린다`() {
        val plan = ScreenAwakePolicy.foregroundPlan(sleepSettings, serviceRunning = false)
        assertFalse(plan.keepScreenOn)
        assertFalse("stale overlay 금지", plan.blackOverlay)
        assertNull(plan.brightness)
        assertEquals(ScreenAwakePolicy.BRIGHTNESS_OVERRIDE_NONE, ScreenAwakePolicy.brightnessOverride(plan), 0f)
        assertFalse(RemotePowerPlan.onServiceStop(sleepSettings).blackOverlay)
        assertEquals(ScreenState.ACTIVE, HealthPolicy.screenState(true, false, sleepSettings))
    }

    // --- statusData 선택 키 -------------------------------------------------

    @Test
    fun `statusData 는 화면·잠금·깨우기 키를 전달하지 않으면 넣지 않는다`() {
        val data = RemotePowerPlan.statusData(
            serviceRunning = true,
            screenAwake = false,
            mode = RemoteMode.STANDBY,
            activityVisible = true,
            blackOverlay = true,
            dimScreen = true,
        )
        assertFalse(data.containsKey("screenInteractive"))
        assertFalse(data.containsKey("keyguardSecure"))
        assertFalse(data.containsKey("wakeResult"))
        assertEquals(
            setOf(
                "serviceRunning", "screenAwake", "standby", "activityVisible", "mode",
                "pollIntervalMillis", "blackOverlay", "dimScreen",
            ),
            data.keys,
        )
    }

    @Test
    fun `statusData 는 전달한 화면·잠금·깨우기 값을 싣는다`() {
        val data = RemotePowerPlan.statusData(
            serviceRunning = true,
            screenAwake = true,
            mode = RemoteMode.ACTIVE,
            activityVisible = true,
            screenInteractive = false,
            keyguardSecure = true,
            wakeResult = "keyguard_secure",
        )
        assertEquals(false, data["screenInteractive"])
        assertEquals(true, data["keyguardSecure"])
        assertEquals("keyguard_secure", data["wakeResult"])
    }

    @Test
    fun `statusData 는 넘긴 키만 싣는다 - screenInteractive 만 넘기면 나머지 두 키는 없다`() {
        val data = RemotePowerPlan.statusData(
            serviceRunning = true,
            screenAwake = true,
            mode = RemoteMode.ACTIVE,
            activityVisible = true,
            screenInteractive = false,
        )
        assertTrue(data.containsKey("screenInteractive"))
        assertFalse(data.containsKey("keyguardSecure"))
        assertFalse(data.containsKey("wakeResult"))
    }

    @Test
    fun `statusData 는 wakeResult 만 넘겨도 그 키만 더한다`() {
        val data = RemotePowerPlan.statusData(
            serviceRunning = true,
            screenAwake = true,
            mode = RemoteMode.ACTIVE,
            activityVisible = true,
            wakeResult = "wakeup_requested",
        )
        assertEquals("wakeup_requested", data["wakeResult"])
        assertFalse(data.containsKey("screenInteractive"))
        assertFalse(data.containsKey("keyguardSecure"))
    }

    // --- ScreenWakeWindow 다리(WeakReference 등록) -----------------------------

    @After
    fun tearDown() {
        ScreenWakeWindow.clear()
    }

    @Test
    fun `ScreenWakeWindow 는 등록된 창에만 깨우기를 요청하고 해제되면 아무 일도 하지 않는다`() {
        var calls = 0
        val host = ScreenWakeWindow.Host { calls += 1 }
        ScreenWakeWindow.register(host)
        assertTrue(ScreenWakeWindow.request())
        assertEquals(1, calls)
        ScreenWakeWindow.unregister(host)
        assertFalse(ScreenWakeWindow.request())
        assertEquals(1, calls)
    }

    @Test
    fun `ScreenWakeWindow 는 다른 호스트로 바뀌면 옛 호스트 해제가 새 등록을 지우지 않는다`() {
        var oldCalls = 0
        var newCalls = 0
        val old = ScreenWakeWindow.Host { oldCalls += 1 }
        val fresh = ScreenWakeWindow.Host { newCalls += 1 }
        ScreenWakeWindow.register(old)
        ScreenWakeWindow.register(fresh)
        ScreenWakeWindow.unregister(old)
        assertTrue(ScreenWakeWindow.request())
        assertEquals(0, oldCalls)
        assertEquals(1, newCalls)
    }
}

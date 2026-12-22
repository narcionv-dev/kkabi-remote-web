package com.kkabi.remoteweb.state

import com.kkabi.remoteweb.relay.DeviceControl
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class RemotePowerPlanTest {

    @Test
    fun `sleep은 화면 꺼짐 방지를 끄고 BLACK_OVERLAY를 켜며 밝기 설정 값은 보존한다`() {
        val before = ScreenAwakeSettings(keepScreenOn = true, dimScreen = true)
        val after = RemotePowerPlan.onSleep(before)
        assertFalse(after.keepScreenOn)
        assertTrue(after.dimScreen)
        assertTrue(after.blackOverlay)
    }

    @Test
    fun `sleep 뒤에는 BLACK_OVERLAY로 덮되 화면은 켜 둔다 - visibilityState visible 유지`() {
        val after = RemotePowerPlan.onSleep(ScreenAwakeSettings())
        // BLACK_OVERLAY는 화면을 끄지 않고 덮는다 — Activity가 살아 있어야 visibilityState=visible다.
        val plan = ScreenAwakePolicy.plan(after, active = true, running = true)
        assertTrue(plan.keepScreenOn)
        assertTrue(plan.blackOverlay)
        assertEquals(ScreenAwakePolicy.OVERLAY_BRIGHTNESS, ScreenAwakePolicy.brightnessOverride(plan), 0f)
        assertTrue(ScreenAwakePolicy.brightnessOverride(plan) in ScreenAwakePolicy.DIM_BRIGHTNESS_SAFE_MIN..ScreenAwakePolicy.DIM_BRIGHTNESS)
    }

    @Test
    fun `sleep 뒤 앱을 벗어나면 밝기를 -1f로 원복하고 덮개를 내린다`() {
        val after = RemotePowerPlan.onSleep(ScreenAwakeSettings())
        val plan = ScreenAwakePolicy.plan(after, active = false, running = true)
        assertFalse(plan.keepScreenOn)
        assertFalse(plan.blackOverlay)
        assertEquals(ScreenAwakePolicy.BRIGHTNESS_OVERRIDE_NONE, ScreenAwakePolicy.brightnessOverride(plan), 0f)
    }

    @Test
    fun `wake는 BLACK_OVERLAY를 끄고 화면 꺼짐 방지를 다시 잡는다`() {
        val after = RemotePowerPlan.onWake(ScreenAwakeSettings(keepScreenOn = false, blackOverlay = true))
        assertFalse(after.blackOverlay)
        assertTrue(after.keepScreenOn)
        val plan = ScreenAwakePolicy.plan(after, active = true, running = true)
        assertTrue(plan.keepScreenOn)
        assertFalse(plan.blackOverlay)
        assertEquals(ScreenAwakePolicy.DIM_BRIGHTNESS, ScreenAwakePolicy.brightnessOverride(plan), 0f)
    }

    @Test
    fun `oled 명령은 BLACK_OVERLAY만 켜고 끄며 폴링 모드 설정은 건드리지 않는다`() {
        val base = ScreenAwakeSettings(keepScreenOn = true, dimScreen = true, blackOverlay = false)
        val on = RemotePowerPlan.onOled(base, enabled = true)
        assertTrue(on.blackOverlay)
        assertTrue(on.keepScreenOn)
        assertTrue(on.dimScreen)
        val off = RemotePowerPlan.onOled(on, enabled = false)
        assertFalse(off.blackOverlay)
        assertEquals(base, off)
    }

    @Test
    fun `v0_7_1 BLACK_OVERLAY는 서비스가 멈추면 남지 않는다 (stale overlay 방지)`() {
        // 예전에는 저장값 blackOverlay=true 만 보고 서비스 중지 뒤에도 덮어 검은 화면이 남았다.
        val plan = ScreenAwakePolicy.plan(
            ScreenAwakeSettings(keepScreenOn = false, blackOverlay = true),
            active = true,
            running = false,
        )
        assertFalse(plan.keepScreenOn)
        assertFalse(plan.blackOverlay)
        assertEquals(ScreenAwakePolicy.BRIGHTNESS_OVERRIDE_NONE, ScreenAwakePolicy.brightnessOverride(plan), 0f)
        assertEquals(
            ScreenState.ACTIVE,
            HealthPolicy.screenState(active = true, running = false, ScreenAwakeSettings(blackOverlay = true)),
        )
    }

    @Test
    fun `sleep은 기본적으로 저전력 대기로 내려간다`() {
        assertEquals(RemoteMode.STANDBY, RemotePowerPlan.modeAfterSleep(standby = true, current = RemoteMode.ACTIVE))
    }

    @Test
    fun `standby false면 화면만 끄고 지금 모드를 유지한다`() {
        assertEquals(RemoteMode.ACTIVE, RemotePowerPlan.modeAfterSleep(standby = false, current = RemoteMode.ACTIVE))
        assertEquals(RemoteMode.STANDBY, RemotePowerPlan.modeAfterSleep(standby = false, current = RemoteMode.STANDBY))
    }

    @Test
    fun `state 응답용 기기 상태에 네 가지 값이 모두 들어간다`() {
        val data = RemotePowerPlan.statusData(
            serviceRunning = true,
            screenAwake = false,
            mode = RemoteMode.STANDBY,
            activityVisible = true,
        )
        assertEquals(true, data["serviceRunning"])
        assertEquals(false, data["screenAwake"])
        assertEquals(true, data["standby"])
        assertEquals(true, data["activityVisible"])
        assertEquals("standby", data["mode"])
        assertEquals(30_000L, data["pollIntervalMillis"])
    }

    @Test
    fun `서비스가 없으면 serviceRunning false로 보고한다`() {
        val data = DeviceControl.idleStatus()
        assertEquals(false, data["serviceRunning"])
        assertEquals(false, data["standby"])
        assertEquals(false, data["activityVisible"])
        assertEquals("active", data["mode"])
    }

    @Test
    fun `기기 상태에는 URL·토큰·페이지 내용이 없다`() {
        val data = RemotePowerPlan.statusData(true, true, RemoteMode.ACTIVE, false)
        assertEquals(
            setOf("serviceRunning", "screenAwake", "standby", "activityVisible", "mode", "pollIntervalMillis"),
            data.keys,
        )
    }

    @Test
    fun `동적 폴링 간격·유예 창·경량 모드는 전달했을 때만 싣는다`() {
        val data = RemotePowerPlan.statusData(
            serviceRunning = true,
            screenAwake = true,
            mode = RemoteMode.ACTIVE,
            activityVisible = true,
            pollIntervalMillis = 750L,
            activeUntilMillis = 123_456L,
            lightMode = true,
        )
        assertEquals(750L, data["pollIntervalMillis"])
        assertEquals(123_456L, data["activeUntil"])
        assertEquals(true, data["lightMode"])
    }

    @Test
    fun `v0_7_0 상태는 BLACK_OVERLAY·밝기 적용값·명령 ACK·watchdog·토큰 백엔드를 선택인자로 싣는다`() {
        val data = RemotePowerPlan.statusData(
            serviceRunning = true,
            screenAwake = false,
            mode = RemoteMode.STANDBY,
            activityVisible = true,
            blackOverlay = true,
            dimScreen = true,
            brightnessApplied = 0.004f,
            commandAck = mapOf("commandId" to "c1", "state" to "SUCCEEDED"),
            watchdog = mapOf("phase" to "OK"),
            secretBackend = "memory",
        )
        assertEquals(true, data["blackOverlay"])
        assertEquals(true, data["dimScreen"])
        assertEquals(0.004f, data["brightnessApplied"])
        assertEquals("c1", (data["commandAck"] as Map<*, *>)["commandId"])
        assertEquals("OK", (data["watchdog"] as Map<*, *>)["phase"])
        assertEquals("memory", data["secretBackend"])
    }
}

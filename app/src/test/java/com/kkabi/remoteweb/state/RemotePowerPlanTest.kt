package com.kkabi.remoteweb.state

import com.kkabi.remoteweb.relay.DeviceControl
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class RemotePowerPlanTest {

    @Test
    fun `sleep은 화면 꺼짐 방지만 끄고 밝기 설정 값은 보존한다`() {
        val before = ScreenAwakeSettings(keepScreenOn = true, dimScreen = true)
        val after = RemotePowerPlan.onSleep(before)
        assertFalse(after.keepScreenOn)
        assertTrue(after.dimScreen)
    }

    @Test
    fun `sleep 뒤 밝기는 기기 기본값으로 원복된다`() {
        val after = RemotePowerPlan.onSleep(ScreenAwakeSettings())
        // 화면이 앞에 있고 서비스가 돌아도 꺼짐 방지가 꺼졌으므로 밝기를 잡지 않는다.
        val plan = ScreenAwakePolicy.plan(after, active = true, running = true)
        assertFalse(plan.keepScreenOn)
        assertEquals(-1f, ScreenAwakePolicy.brightnessOverride(plan), 0f)
        assertEquals(ScreenAwakePolicy.BRIGHTNESS_OVERRIDE_NONE, ScreenAwakePolicy.brightnessOverride(plan), 0f)
    }

    @Test
    fun `wake는 화면 꺼짐 방지를 다시 잡는다`() {
        val after = RemotePowerPlan.onWake(ScreenAwakeSettings(keepScreenOn = false))
        assertTrue(after.keepScreenOn)
        val plan = ScreenAwakePolicy.plan(after, active = true, running = true)
        assertTrue(plan.keepScreenOn)
        assertEquals(ScreenAwakePolicy.DIM_BRIGHTNESS, ScreenAwakePolicy.brightnessOverride(plan), 0f)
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
}

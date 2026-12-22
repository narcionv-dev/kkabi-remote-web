package com.kkabi.remoteweb.state

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class ScreenAwakePolicyTest {

    @Test
    fun `기본 설정은 둘 다 켜져 있다`() {
        val settings = ScreenAwakeSettings.DEFAULT
        assertTrue(settings.keepScreenOn)
        assertTrue(settings.dimScreen)
    }

    @Test
    fun `저장된 값이 없을 때 기본값 생성도 ON이다`() {
        assertEquals(ScreenAwakeSettings(), ScreenAwakeSettings.DEFAULT)
    }

    @Test
    fun `실행 중이고 화면이 앞에 있으면 화면을 켜 두고 최저 밝기로 낮춘다`() {
        val plan = ScreenAwakePolicy.plan(ScreenAwakeSettings(), active = true, running = true)
        assertTrue(plan.keepScreenOn)
        assertEquals(ScreenAwakePolicy.DIM_BRIGHTNESS, plan.brightness)
        assertEquals(0.01f, ScreenAwakePolicy.brightnessOverride(plan))
    }

    @Test
    fun `최저 밝기를 끄면 켜 둔 채 밝기는 건드리지 않는다`() {
        val plan = ScreenAwakePolicy.plan(
            ScreenAwakeSettings(keepScreenOn = true, dimScreen = false),
            active = true,
            running = true,
        )
        assertTrue(plan.keepScreenOn)
        assertNull(plan.brightness)
        assertEquals(-1f, ScreenAwakePolicy.brightnessOverride(plan))
    }

    @Test
    fun `화면 꺼짐 방지를 끄면 아무것도 잡지 않는다`() {
        val plan = ScreenAwakePolicy.plan(
            ScreenAwakeSettings(keepScreenOn = false, dimScreen = true),
            active = true,
            running = true,
        )
        assertFalse(plan.keepScreenOn)
        assertNull(plan.brightness)
    }

    @Test
    fun `서비스가 중지되면 플래그와 밝기를 모두 놓는다`() {
        listOf(ServicePhase.IDLE, ServicePhase.STOPPING).forEach { phase ->
            val snapshot = RemoteSnapshot(phase = phase)
            assertFalse(snapshot.running)
            val plan = ScreenAwakePolicy.plan(
                ScreenAwakeSettings(),
                active = true,
                running = snapshot.running,
            )
            assertFalse("$phase 에서는 화면을 잡지 않아야 한다", plan.keepScreenOn)
            assertEquals(ScreenAwakePolicy.BRIGHTNESS_OVERRIDE_NONE, ScreenAwakePolicy.brightnessOverride(plan))
        }
    }

    @Test
    fun `시작 중에도 (실행 중으로 보고) 화면을 잡는다`() {
        val snapshot = RemoteSnapshot(phase = ServicePhase.STARTING)
        assertTrue(snapshot.running)
        assertTrue(ScreenAwakePolicy.plan(ScreenAwakeSettings(), active = true, running = snapshot.running).keepScreenOn)
    }

    @Test
    fun `앱을 벗어나면 밝기를 기기 기본값으로 되돌린다`() {
        val plan = ScreenAwakePolicy.plan(ScreenAwakeSettings(), active = false, running = true)
        assertFalse(plan.keepScreenOn)
        assertNull(plan.brightness)
        assertEquals(-1f, ScreenAwakePolicy.brightnessOverride(plan))
    }

    @Test
    fun `밝기 복원 값은 WindowManager 상수 -1f 이다`() {
        // WindowManager.LayoutParams.BRIGHTNESS_OVERRIDE_NONE = -1f
        assertEquals(-1f, ScreenAwakePolicy.BRIGHTNESS_OVERRIDE_NONE)
        assertEquals(
            -1f,
            ScreenAwakePolicy.brightnessOverride(ScreenAwakePlan(keepScreenOn = false, brightness = null)),
        )
    }

    @Test
    fun `최저 밝기 값은 0_004f~0_01f 안전 범위로 가둔다 - 0f를 쓰지 않는다`() {
        assertEquals(0.004f, ScreenAwakePolicy.clampDim(0f), 0f)
        assertEquals(0.004f, ScreenAwakePolicy.clampDim(-1f), 0f)
        assertEquals(0.004f, ScreenAwakePolicy.clampDim(0.001f), 0f)
        assertEquals(0.01f, ScreenAwakePolicy.clampDim(0.5f), 0f)
        assertEquals(0.007f, ScreenAwakePolicy.clampDim(0.007f), 0f)
        assertEquals(ScreenAwakePolicy.DIM_BRIGHTNESS, ScreenAwakePolicy.clampDim(Float.NaN), 0f)
        assertTrue(ScreenAwakePolicy.OVERLAY_BRIGHTNESS >= 0.004f)
        assertTrue(ScreenAwakePolicy.OVERLAY_BRIGHTNESS <= 0.01f)
    }

    @Test
    fun `BLACK_OVERLAY는 화면을 켜 둔 채 밝기만 낮추고 덮개를 보여야 한다고 알린다`() {
        val plan = ScreenAwakePolicy.plan(
            ScreenAwakeSettings(keepScreenOn = false, dimScreen = false, blackOverlay = true),
            active = true,
            running = true,
        )
        assertTrue(plan.keepScreenOn)
        assertTrue(plan.blackOverlay)
        assertEquals(ScreenAwakePolicy.OVERLAY_BRIGHTNESS, ScreenAwakePolicy.brightnessOverride(plan), 0f)
    }

    @Test
    fun `같은 설정으로 다시 계산해도 결과가 같다`() {
        // 1초마다 상태를 다시 그려도 플래그·밝기를 새로 만들지 않도록 값이 안정적이어야 한다.
        val settings = ScreenAwakeSettings()
        val first = ScreenAwakePolicy.plan(settings, active = true, running = true)
        val second = ScreenAwakePolicy.plan(settings, active = true, running = true)
        assertEquals(first, second)
    }
}

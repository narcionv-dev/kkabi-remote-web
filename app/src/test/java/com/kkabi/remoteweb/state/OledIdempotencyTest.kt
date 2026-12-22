package com.kkabi.remoteweb.state

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertSame
import org.junit.Assert.assertTrue
import org.junit.Test

class OledIdempotencyTest {

    @Test
    fun `OLED duplicate — 이미 BLACK_OVERLAY 면 oled true 를 또 받아도 변경 없음`() {
        val base = ScreenAwakeSettings(keepScreenOn = true, dimScreen = true, blackOverlay = false)
        val first = RemotePowerPlan.oledTransition(base, enabled = true)
        assertTrue(first.changed)
        assertTrue(first.settings.blackOverlay)

        val second = RemotePowerPlan.oledTransition(first.settings, enabled = true)
        assertFalse("이미 목표 상태면 재처리하지 않는다", second.changed)
        assertEquals(first.settings, second.settings)
        assertSame(first.settings, second.settings)

        val third = RemotePowerPlan.oledTransition(second.settings, enabled = true)
        assertFalse(third.changed)

        // oled:false 도 같은 방식으로 idempotent
        val off = RemotePowerPlan.oledTransition(first.settings, enabled = false)
        assertTrue(off.changed)
        assertFalse(off.settings.blackOverlay)
        val offAgain = RemotePowerPlan.oledTransition(off.settings, enabled = false)
        assertFalse(offAgain.changed)
        assertEquals(off.settings, offAgain.settings)
    }

    @Test
    fun `OLED 은 폴링 모드·화면 꺼짐 방지 설정을 건드리지 않고 BLACK_OVERLAY 만 목표로 한다`() {
        val state = ScreenAwakeSettings(keepScreenOn = false, dimScreen = false, blackOverlay = false)
        val on = RemotePowerPlan.oledTransition(state, enabled = true).settings
        assertEquals(ScreenAwakeSettings(keepScreenOn = false, dimScreen = false, blackOverlay = true), on)
        // BLACK_OVERLAY 중에도 화면 상태는 BLACK_OVERLAY(화면 OFF 아님)
        assertEquals(ScreenState.BLACK_OVERLAY, HealthPolicy.screenState(true, true, on))
        assertEquals(ScreenState.ACTIVE, HealthPolicy.screenState(true, true, state))
    }
}

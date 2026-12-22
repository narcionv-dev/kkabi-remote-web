package com.kkabi.remoteweb.state

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * v0.7.1 — BLACK_OVERLAY 생명주기 검증(순수 정책).
 * onCreate/onStart/onResume/onPause/onStop/onDestroy/Activity recreate/Service reconnect/Service stop/App restart
 * 각 상황에서 화면 상태와 덮개 표시 여부를 [HealthPolicy.screenState]·[ScreenAwakePolicy.plan]으로 확인한다.
 */
class ScreenOverlayLifecycleTest {

    private val overlayOn = ScreenAwakeSettings(keepScreenOn = false, dimScreen = true, blackOverlay = true)
    private val normal = ScreenAwakeSettings(keepScreenOn = true, dimScreen = true, blackOverlay = false)

    private fun state(active: Boolean, running: Boolean, settings: ScreenAwakeSettings) =
        HealthPolicy.screenState(active, running, settings)

    private fun plan(active: Boolean, running: Boolean, settings: ScreenAwakeSettings) =
        ScreenAwakePolicy.plan(settings, active, running)

    @Test
    fun `Activity 생명주기 — onCreate(onStart 전)에는 덮지 않고 onStart·onResume에만 BLACK_OVERLAY`() {
        // onCreate: 아직 started 아님 → SCREEN_OFF, 덮개 없음
        assertEquals(ScreenState.SCREEN_OFF, state(active = false, running = true, overlayOn))
        assertFalse(plan(false, true, overlayOn).blackOverlay)
        // onStart ~ onResume: 실행 중이면 BLACK_OVERLAY
        assertEquals(ScreenState.BLACK_OVERLAY, state(active = true, running = true, overlayOn))
        val p = plan(true, true, overlayOn)
        assertTrue(p.blackOverlay)
        assertTrue("검정 덮개 중에도 화면은 켜 둔다(visibilityState=visible)", p.keepScreenOn)
        assertEquals(ScreenAwakePolicy.OVERLAY_BRIGHTNESS, ScreenAwakePolicy.brightnessOverride(p), 0f)
        // onPause(onStop 전): 여전히 active → 덮개 유지
        assertEquals(ScreenState.BLACK_OVERLAY, state(active = true, running = true, overlayOn))
    }

    @Test
    fun `onStop 이면 덮개를 내리고 밝기를 원복한다`() {
        assertEquals(ScreenState.SCREEN_OFF, state(active = false, running = true, overlayOn))
        val p = plan(active = false, running = true, overlayOn)
        assertFalse(p.blackOverlay)
        assertFalse(p.keepScreenOn)
        assertEquals(ScreenAwakePolicy.BRIGHTNESS_OVERRIDE_NONE, ScreenAwakePolicy.brightnessOverride(p), 0f)
    }

    @Test
    fun `Activity recreate — 새 Activity가 만들어져도 서비스가 실행 중이고 저장값이 켜져 있으면 다시 덮는다`() {
        // recreate: 기존 Activity onDestroy(active=false) → 새 Activity onCreate(active=false) → onStart(active=true)
        assertEquals(ScreenState.SCREEN_OFF, state(false, true, overlayOn))
        assertFalse(plan(false, true, overlayOn).blackOverlay)
        assertEquals(ScreenState.BLACK_OVERLAY, state(true, true, overlayOn))
        assertTrue(plan(true, true, overlayOn).blackOverlay)
    }

    @Test
    fun `Service stop — 서비스가 멈추면 Activity가 앞에 있어도 검은 화면이 남지 않는다`() {
        assertEquals(ScreenState.ACTIVE, state(active = true, running = false, overlayOn))
        val p = plan(active = true, running = false, overlayOn)
        assertFalse("stale overlay 금지", p.blackOverlay)
        assertFalse(p.keepScreenOn)
        assertEquals(ScreenAwakePolicy.BRIGHTNESS_OVERRIDE_NONE, ScreenAwakePolicy.brightnessOverride(p), 0f)
    }

    @Test
    fun `Service stop 은 저장값에서도 blackOverlay 를 지운다`() {
        val cleared = RemotePowerPlan.onServiceStop(overlayOn)
        assertFalse(cleared.blackOverlay)
        assertEquals(overlayOn.dimScreen, cleared.dimScreen)
        assertEquals(overlayOn.keepScreenOn, cleared.keepScreenOn)
        // 이미 꺼져 있으면 그대로다.
        assertEquals(normal, RemotePowerPlan.onServiceStop(normal))
    }

    @Test
    fun `Service reconnect — 정지 뒤 다시 시작하면 저장값이 꺼져 있어 덮지 않고, 켜면 다시 덮는다`() {
        // 정지 때 onServiceStop 으로 지워진 상태
        val afterStop = RemotePowerPlan.onServiceStop(overlayOn)
        assertEquals(ScreenState.ACTIVE, state(true, false, afterStop))
        assertEquals(ScreenState.ACTIVE, state(true, true, afterStop))
        assertFalse(plan(true, true, afterStop).blackOverlay)
        // 다시 oled:true → BLACK_OVERLAY
        val reOn = RemotePowerPlan.oledTransition(afterStop, enabled = true)
        assertTrue(reOn.changed)
        assertEquals(ScreenState.BLACK_OVERLAY, state(true, true, reOn.settings))
        assertTrue(plan(true, true, reOn.settings).blackOverlay)
    }

    @Test
    fun `App restart — 서비스가 없는 동안 저장값이 남아 있어도 Activity 는 검게 덮이지 않는다`() {
        // 프로세스가 정리 없이 죽어 저장값 blackOverlay=true 가 남은 상황을 가정
        assertEquals(ScreenState.ACTIVE, state(active = true, running = false, overlayOn))
        assertFalse(plan(active = true, running = false, overlayOn).blackOverlay)
        // 서비스가 START_STICKY 로 다시 살아나면 그때 다시 덮는다.
        assertEquals(ScreenState.BLACK_OVERLAY, state(active = true, running = true, overlayOn))
        assertTrue(plan(active = true, running = true, overlayOn).blackOverlay)
    }

    @Test
    fun `화면 상태 네 가지 — ACTIVE·DIMMED·BLACK_OVERLAY·SCREEN_OFF 를 구분한다`() {
        assertEquals(ScreenState.ACTIVE, state(true, true, ScreenAwakeSettings(keepScreenOn = false)))
        assertEquals(ScreenState.DIMMED, state(true, true, ScreenAwakeSettings(keepScreenOn = true, dimScreen = true)))
        assertEquals(ScreenState.ACTIVE, state(true, true, ScreenAwakeSettings(keepScreenOn = true, dimScreen = false)))
        assertEquals(ScreenState.BLACK_OVERLAY, state(true, true, overlayOn))
        assertEquals(ScreenState.SCREEN_OFF, state(false, true, overlayOn))
        assertEquals(ScreenState.SCREEN_OFF, state(false, false, normal))
    }

    @Test
    fun `BLACK_OVERLAY 여도 화면이 꺼진 것처럼 다루지 않는다 — visibilityState 유지`() {
        val p = plan(true, true, overlayOn)
        assertTrue(p.keepScreenOn)
        assertTrue(p.blackOverlay)
        assertTrue(ScreenAwakePolicy.brightnessOverride(p) != ScreenAwakePolicy.BRIGHTNESS_OVERRIDE_NONE)
        // 힌트 매핑: BLACK_OVERLAY → BLACK_OVERLAY, SCREEN_OFF → OFF, 나머지 → VISIBLE
        assertEquals("BLACK_OVERLAY", HealthPolicy.screenHint(ScreenState.BLACK_OVERLAY))
        assertEquals("OFF", HealthPolicy.screenHint(ScreenState.SCREEN_OFF))
        assertEquals("VISIBLE", HealthPolicy.screenHint(ScreenState.ACTIVE))
        assertEquals("VISIBLE", HealthPolicy.screenHint(ScreenState.DIMMED))
    }
}

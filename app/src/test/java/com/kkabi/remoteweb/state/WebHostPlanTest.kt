package com.kkabi.remoteweb.state

import org.junit.Assert.assertEquals
import org.junit.Test

/**
 * v0.4.0 PR #6 검수 지적(화면 표시 회귀)의 회귀 테스트.
 *
 * 1) 앱 화면을 보는 중에 서비스가 WebView를 만들면 화면 자리에 붙어야 한다(빈 검정 영역 방지).
 * 2) 상태 갱신이 반복돼도 이미 붙은 WebView를 다시 옮기지 않는다(깜빡임·포커스 손실 방지).
 * 3) 서비스가 WebView를 얻을 때 화면에 붙어 있는 것을 떼어내지 않는다.
 */
class WebHostPlanTest {

    // ---- 화면(render) ------------------------------------------------------

    @Test
    fun `서비스 실행 중 WebView가 살아 있으면 화면 자리에 붙인다`() {
        assertEquals(
            WebHostAction.ATTACH_SCREEN,
            WebHostPlan.onRender(running = true, alive = true, screenActive = true, onScreen = false),
        )
    }

    @Test
    fun `이미 화면에 붙어 있으면 다시 옮기지 않는다`() {
        // 폴링 3초 주기·명령마다 render가 여러 번 불리므로 여기서 LEAVE가 아니면 화면이 흔들린다.
        assertEquals(
            WebHostAction.LEAVE,
            WebHostPlan.onRender(running = true, alive = true, screenActive = true, onScreen = true),
        )
    }

    @Test
    fun `서비스가 멈춘 뒤에는 화면이 빈 WebView를 붙이지 않는다`() {
        assertEquals(
            WebHostAction.LEAVE,
            WebHostPlan.onRender(running = false, alive = true, screenActive = true, onScreen = false),
        )
        assertEquals(
            WebHostAction.LEAVE,
            WebHostPlan.onRender(running = false, alive = false, screenActive = true, onScreen = false),
        )
    }

    @Test
    fun `화면이 뒤로 간 뒤 늦게 온 상태 갱신은 다시 붙이지 않는다`() {
        // onStop이 park()로 옮겨 둔 WebView를 되돌리면 백그라운드 유지가 깨진다.
        assertEquals(
            WebHostAction.LEAVE,
            WebHostPlan.onRender(running = true, alive = true, screenActive = false, onScreen = false),
        )
    }

    // ---- 서비스(ensureWebView) --------------------------------------------

    @Test
    fun `방금 만든 WebView는 서비스 오프스크린 호스트에 먼저 붙인다`() {
        assertEquals(
            WebHostAction.PARK_OFFSCREEN,
            WebHostPlan.onServiceObtain(alive = true, onScreen = false, onParkHost = false),
        )
    }

    @Test
    fun `화면에 붙어 있는 WebView는 서비스가 떼어내지 않는다`() {
        // 앱을 보는 중에 시작·열기(ACTION_START·ACTION_OPEN)를 다시 눌러도 화면이 그대로여야 한다.
        assertEquals(
            WebHostAction.LEAVE,
            WebHostPlan.onServiceObtain(alive = true, onScreen = true, onParkHost = false),
        )
    }

    @Test
    fun `이미 오프스크린 호스트에 있으면 아무 것도 하지 않는다`() {
        // 서비스가 여러 번 시작 인텐트를 받아도 removeView(addView 반복이 없다(idempotent).
        assertEquals(
            WebHostAction.LEAVE,
            WebHostPlan.onServiceObtain(alive = true, onScreen = false, onParkHost = true),
        )
    }

    @Test
    fun `WebView가 없으면 서비스도 화면도 건드리지 않는다`() {
        assertEquals(
            WebHostAction.LEAVE,
            WebHostPlan.onServiceObtain(alive = false, onScreen = false, onParkHost = false),
        )
    }
}

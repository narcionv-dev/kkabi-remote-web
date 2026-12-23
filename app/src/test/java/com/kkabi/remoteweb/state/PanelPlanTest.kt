package com.kkabi.remoteweb.state

import org.junit.Assert.assertEquals
import org.junit.Test

class PanelPlanTest {

    @Test
    fun `설정 패널은 실행 중이면 기본으로 접힌다`() {
        assertEquals(true, PanelPlan.settingsCollapsed(userChoice = null, running = true))
        assertEquals(false, PanelPlan.settingsCollapsed(userChoice = null, running = false))
    }

    @Test
    fun `사용자가 고른 값이 있으면 그 값을 따른다`() {
        assertEquals(false, PanelPlan.settingsCollapsed(userChoice = false, running = true))
        assertEquals(true, PanelPlan.settingsCollapsed(userChoice = true, running = false))
    }

    @Test
    fun `자세히 패널은 v0_8_2부터 기본으로 접힌다`() {
        assertEquals(true, PanelPlan.detailsCollapsed(userChoice = null))
        assertEquals(false, PanelPlan.detailsCollapsed(userChoice = false))
        assertEquals(true, PanelPlan.detailsCollapsed(userChoice = true))
    }

    @Test
    fun `일반 화면은 고른 패널 상태를 그대로 보여 준다`() {
        val allOpen = PanelPlan.chrome(fullscreen = false, settingsCollapsed = false, detailsCollapsed = false)
        assertEquals(true, allOpen.statusCardVisible)
        assertEquals(true, allOpen.urlRowVisible)
        assertEquals(true, allOpen.actionRowVisible)
        assertEquals(true, allOpen.settingsPanelVisible)
        assertEquals(true, allOpen.detailsPanelVisible)
        assertEquals(false, allOpen.controlsChipVisible)

        val collapsed = PanelPlan.chrome(fullscreen = false, settingsCollapsed = true, detailsCollapsed = true)
        assertEquals(true, collapsed.statusCardVisible)
        assertEquals(false, collapsed.settingsPanelVisible)
        assertEquals(false, collapsed.detailsPanelVisible)
        assertEquals(false, collapsed.controlsChipVisible)
    }

    @Test
    fun `전체화면은 상단 컨트롤을 모두 숨기고 복귀 칩만 남긴다`() {
        val chrome = PanelPlan.chrome(fullscreen = true, settingsCollapsed = false, detailsCollapsed = false)
        assertEquals(false, chrome.statusCardVisible)
        assertEquals(false, chrome.urlRowVisible)
        assertEquals(false, chrome.actionRowVisible)
        assertEquals(false, chrome.settingsPanelVisible)
        assertEquals(false, chrome.detailsPanelVisible)
        assertEquals(true, chrome.controlsChipVisible)
    }
}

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
    fun `자세히 패널은 기본으로 펼쳐 둔다`() {
        assertEquals(false, PanelPlan.detailsCollapsed(userChoice = null))
        assertEquals(true, PanelPlan.detailsCollapsed(userChoice = true))
    }
}

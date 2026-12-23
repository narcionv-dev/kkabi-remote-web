package com.kkabi.remoteweb.state

import org.junit.Assert.assertEquals
import org.junit.Test

class StatusChipPlanTest {

    @Test
    fun `릴레이 칩은 설정 여부에 따라 색조가 바뀐다`() {
        val on = StatusChipPlan.relay(RemoteSnapshot(relayConfigured = true))
        assertEquals(ChipKey.RELAY, on.key)
        assertEquals("릴레이 연결됨", on.label)
        assertEquals(ChipTone.OK, on.tone)

        val off = StatusChipPlan.relay(RemoteSnapshot(relayConfigured = false))
        assertEquals("릴레이 미설정", off.label)
        assertEquals(ChipTone.MUTED, off.tone)
    }

    @Test
    fun `화면 칩은 화면 유지 여부를 보여 준다`() {
        val on = StatusChipPlan.screen(RemoteSnapshot(screenAwake = true))
        assertEquals("화면 유지", on.label)
        assertEquals(ChipTone.INFO, on.tone)

        val off = StatusChipPlan.screen(RemoteSnapshot(screenAwake = false))
        assertEquals("화면 꺼짐 방지 OFF", off.label)
        assertEquals(ChipTone.MUTED, off.tone)
    }

    @Test
    fun `모드 칩은 활성과 절전을 색으로 구분한다`() {
        val active = StatusChipPlan.mode(RemoteSnapshot(mode = RemoteMode.ACTIVE))
        assertEquals("활성(0.75~7초)", active.label)
        assertEquals(ChipTone.INFO, active.tone)

        val standby = StatusChipPlan.mode(RemoteSnapshot(mode = RemoteMode.STANDBY))
        assertEquals("절전(30초)", standby.label)
        assertEquals(ChipTone.WARN, standby.tone)
    }

    @Test
    fun `한 줄 칩 문구는 낱개 칩 라벨을 그대로 이어 붙인 것과 같다`() {
        val snapshot = RemoteSnapshot(relayConfigured = true, screenAwake = true, mode = RemoteMode.ACTIVE)
        assertEquals(
            StatusChipPlan.chips(snapshot).joinToString(" · ") { it.label },
            StatusText.stateChips(snapshot),
        )
        assertEquals(
            "릴레이 연결됨 · 화면 유지 · 활성(0.75~7초)",
            StatusText.stateChips(snapshot),
        )
    }
}

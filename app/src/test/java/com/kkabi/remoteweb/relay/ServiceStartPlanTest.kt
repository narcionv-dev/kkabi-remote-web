package com.kkabi.remoteweb.relay

import org.junit.Assert.assertEquals
import org.junit.Test

class ServiceStartPlanTest {

    @Test
    fun `중지 인텐트는 WebView를 만들기 전에 중지로 판정된다`() {
        assertEquals(
            ServiceStartAction.Stop,
            ServiceStartPlan.decide(ServiceStartPlan.ACTION_STOP, extraUrl = "https://a.example", lastUrl = "https://b.example"),
        )
    }

    @Test
    fun `열기 인텐트는 그 주소를 연다`() {
        val action = ServiceStartPlan.decide(ServiceStartPlan.ACTION_OPEN, extraUrl = "https://a.example", lastUrl = "https://b.example")
        assertEquals(ServiceStartAction.Open("https://a.example"), action)
    }

    @Test
    fun `START_STICKY로 인텐트가 null이면 마지막 주소를 복구한다`() {
        assertEquals(
            ServiceStartAction.Resume("https://b.example"),
            ServiceStartPlan.decide(action = null, extraUrl = null, lastUrl = "  https://b.example  "),
        )
    }

    @Test
    fun `인텐트가 null이고 마지막 주소도 없으면 복구할 것이 없다`() {
        assertEquals(ServiceStartAction.Resume(null), ServiceStartPlan.decide(action = null, extraUrl = null, lastUrl = null))
        assertEquals(ServiceStartAction.Resume(null), ServiceStartPlan.decide(action = null, extraUrl = null, lastUrl = "   "))
    }

    @Test
    fun `시작 인텐트도 마지막 주소 복구로 이어진다`() {
        assertEquals(
            ServiceStartAction.Resume("https://c.example"),
            ServiceStartPlan.decide(ServiceStartPlan.ACTION_START, extraUrl = null, lastUrl = "https://c.example"),
        )
    }

    @Test
    fun `릴레이 상태 문구`() {
        assertEquals("설정 필요", RelayStatus.NotConfigured.label)
        assertEquals("대기 중", RelayStatus.Idle(1L).label)
        assertEquals("페이지 열기 실행", RelayStatus.Executing(CommandName.OPEN).label)
        assertEquals("오류: 연결 실패", RelayStatus.Error("연결 실패").label)
        assertEquals("중지됨", RelayStatus.Stopped.label)
    }
}

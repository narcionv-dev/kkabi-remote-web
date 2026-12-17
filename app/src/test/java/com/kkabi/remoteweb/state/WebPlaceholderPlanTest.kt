package com.kkabi.remoteweb.state

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class WebPlaceholderPlanTest {

    private val relay = "https://kkabi-remote-web-relay-kkaba.narcionv.workers.dev"
    private val now = 1_800_000_000_000L

    private fun plan(
        phase: ServicePhase = ServicePhase.RUNNING,
        pageUrl: String? = "about:blank",
        pageError: String = "",
        relayConfigured: Boolean = true,
        lastCommand: String = "원격 깨우기: 화면 꺼짐 방지 ON · 활성(3초 폴링)",
        lastCommandAtMillis: Long = now - 3 * 60_000L,
    ) = WebPlaceholderPlan.plan(
        phase = phase,
        pageUrl = pageUrl,
        relayUrl = relay,
        pageError = pageError,
        relayConfigured = relayConfigured,
        lastCommand = lastCommand,
        lastCommandAtMillis = lastCommandAtMillis,
        nowMillis = now,
    )

    @Test
    fun `멈춘 서비스는 시작 안내를 보여 준다`() {
        val ui = plan(phase = ServicePhase.IDLE, pageUrl = "")
        assertEquals(PlaceholderKind.STOPPED, ui.kind)
        assertTrue(ui.visible)
        assertTrue(ui.message.contains("시작"))
    }

    @Test
    fun `빈 화면에서 실행 중이면 원격 대기 중 카드`() {
        val ui = plan()
        assertEquals(PlaceholderKind.WAITING, ui.kind)
        assertTrue(ui.visible)
        assertEquals("원격 대기 중", ui.title)
        assertTrue(ui.message.contains("명령이 오면"))
    }

    @Test
    fun `카드에 연결 상태와 마지막 명령 시각이 함께 보인다`() {
        val ui = plan()
        assertTrue(ui.detail.contains("릴레이 연결됨"))
        assertTrue(ui.detail.contains("마지막 명령"))
        assertTrue(ui.detail.contains("3분 전"))
    }

    @Test
    fun `릴레이가 없으면 설정을 안내한다`() {
        val ui = plan(relayConfigured = false, lastCommand = "없음", lastCommandAtMillis = 0L)
        assertEquals(PlaceholderKind.WAITING, ui.kind)
        assertEquals("연결 대기 중", ui.title)
        assertTrue(ui.message.contains("릴레이"))
        assertTrue(ui.detail.contains("릴레이 미설정"))
    }

    @Test
    fun `중계 주소가 웹 화면에 열려 있으면 그 사실을 알려 준다`() {
        val ui = plan(pageUrl = relay)
        assertEquals(PlaceholderKind.RELAY_ADDRESS, ui.kind)
        assertTrue(ui.title.contains("릴레이 주소"))
        assertTrue(ui.message.contains("통로"))
    }

    @Test
    fun `workers_dev 주소도 중계 주소로 안내한다`() {
        val ui = plan(pageUrl = "https://other-relay.someone.workers.dev/")
        assertEquals(PlaceholderKind.RELAY_ADDRESS, ui.kind)
    }

    @Test
    fun `로딩 실패는 실패 사유와 새로고침 안내를 보여 준다`() {
        val ui = plan(pageUrl = "about:blank", pageError = "net::ERR_SSL_PROTOCOL_ERROR")
        assertEquals(PlaceholderKind.PAGE_ERROR, ui.kind)
        assertEquals("페이지를 열지 못했어요", ui.title)
        assertTrue(ui.message.contains("ERR_SSL_PROTOCOL_ERROR"))
        assertTrue(ui.detail.contains("새로고침"))
    }

    @Test
    fun `실제 페이지가 떠 있으면 카드를 덮지 않는다`() {
        val ui = plan(pageUrl = "https://main.optic.or.kr/edu/myclass/player.asp?lid=12&cid=11")
        assertEquals(PlaceholderKind.HIDDEN, ui.kind)
        assertFalse(ui.visible)
        assertEquals("", ui.title)
    }

    @Test
    fun `시작 중에도 대기 카드를 보여 준다`() {
        assertEquals(PlaceholderKind.WAITING, plan(phase = ServicePhase.STARTING).kind)
    }
}

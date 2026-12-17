package com.kkabi.remoteweb.state

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class UrlDisplayTest {

    private val relay = "https://kkabi-remote-web-relay-kkaba.narcionv.workers.dev"

    @Test
    fun `빈 주소와 about blank는 빈 화면으로 본다`() {
        assertTrue(UrlDisplay.isBlankUrl(null))
        assertTrue(UrlDisplay.isBlankUrl(""))
        assertTrue(UrlDisplay.isBlankUrl("   "))
        assertTrue(UrlDisplay.isBlankUrl("about:blank"))
        assertTrue(UrlDisplay.isBlankUrl(" ABOUT:BLANK "))
        assertFalse(UrlDisplay.isBlankUrl("https://main.optic.or.kr/edu/"))
    }

    @Test
    fun `호스트만 뽑는다`() {
        assertEquals("main.optic.or.kr", UrlDisplay.hostOf("https://main.optic.or.kr/edu/myclass/x.asp?lid=16#a"))
        assertEquals("main.optic.or.kr", UrlDisplay.hostOf("https://MAIN.optic.or.kr:443/"))
        assertEquals("relay.example.workers.dev", UrlDisplay.hostOf("relay.example.workers.dev/cmd"))
        assertNull(UrlDisplay.hostOf(""))
        assertNull(UrlDisplay.hostOf("about:blank"))
    }

    @Test
    fun `설정한 중계 주소와 workers_dev는 중계 주소로 본다`() {
        assertTrue(UrlDisplay.isRelayAddress(relay, relay))
        assertTrue(UrlDisplay.isRelayAddress("$relay/", relay))
        assertTrue(UrlDisplay.isRelayAddress("$relay/health", relay))
        // 다른 Worker라도 workers.dev면 같은 혼동이 생긴다.
        assertTrue(UrlDisplay.isRelayAddress("https://other-relay.someone.workers.dev", ""))
        assertFalse(UrlDisplay.isRelayAddress("https://main.optic.or.kr/edu/", relay))
        assertFalse(UrlDisplay.isRelayAddress("", relay))
    }

    @Test
    fun `주소 입력칸에는 중계 주소와 빈 화면을 넣지 않는다`() {
        assertEquals("", UrlDisplay.forAddressField(relay, relay))
        assertEquals("", UrlDisplay.forAddressField("about:blank", relay))
        assertEquals("", UrlDisplay.forAddressField("", relay))
        assertEquals(
            "https://main.optic.or.kr/edu/",
            UrlDisplay.forAddressField("https://main.optic.or.kr/edu/", relay),
        )
    }

    @Test
    fun `상세 줄은 중계 주소를 사람이 읽을 말로 바꾼다`() {
        assertEquals("아직 열린 페이지 없음", UrlDisplay.forScreen("about:blank", relay))
        assertEquals("중계 서버 주소(웹 화면 아님)", UrlDisplay.forScreen(relay, relay))
        assertEquals("https://a.test/page", UrlDisplay.forScreen("https://a.test/page", relay))
    }
}

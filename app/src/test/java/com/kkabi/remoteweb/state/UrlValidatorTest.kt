package com.kkabi.remoteweb.state

import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class UrlValidatorTest {

    @Test
    fun `빈 입력은 거부한다`() {
        assertTrue(UrlValidator.check(null) is UrlCheck.Invalid)
        assertTrue(UrlValidator.check("") is UrlCheck.Invalid)
        assertTrue(UrlValidator.check("   ") is UrlCheck.Invalid)
    }

    @Test
    fun `스킴이 없으면 https를 붙인다`() {
        val checked = UrlValidator.check("vod.optic.or.kr/play")
        assertEquals(UrlCheck.Valid("https://vod.optic.or.kr/play"), checked)
    }

    @Test
    fun `이미 https면 그대로 둔다`() {
        assertEquals(
            UrlCheck.Valid("https://vod.optic.or.kr/play?x=1"),
            UrlValidator.check("  https://vod.optic.or.kr/play?x=1  "),
        )
    }

    @Test
    fun `http는 조용히 승격하지 않고 거부한다`() {
        val checked = UrlValidator.check("http://vod.optic.or.kr")
        assertTrue(checked is UrlCheck.Invalid)
        assertTrue((checked as UrlCheck.Invalid).reason.contains("HTTPS"))
    }

    @Test
    fun `다른 스킴과 공백은 거부한다`() {
        assertTrue(UrlValidator.check("ftp://example.com") is UrlCheck.Invalid)
        assertTrue(UrlValidator.check("https://exa mple.com") is UrlCheck.Invalid)
    }

    @Test
    fun `도메인이 아닌 입력은 거부한다`() {
        assertTrue(UrlValidator.check("hello") is UrlCheck.Invalid)
        assertTrue(UrlValidator.check("https://") is UrlCheck.Invalid)
        assertTrue(UrlValidator.check("https://user@example.com") is UrlCheck.Invalid)
    }

    @Test
    fun `포트가 있으면 유지한다`() {
        assertEquals(
            UrlCheck.Valid("https://example.com:8443/x"),
            UrlValidator.check("example.com:8443/x"),
        )
    }

    @Test
    fun `normalizeOrNull은 성공한 주소만 돌려준다`() {
        assertEquals("https://vod.optic.or.kr/", UrlValidator.normalizeOrNull("vod.optic.or.kr/"))
        assertNull(UrlValidator.normalizeOrNull("http://vod.optic.or.kr"))
    }
}

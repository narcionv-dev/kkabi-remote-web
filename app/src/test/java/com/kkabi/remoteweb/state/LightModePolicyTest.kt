package com.kkabi.remoteweb.state

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class LightModePolicyTest {

    @Test
    fun `이미지·캡차 selector를 알아본다`() {
        listOf(
            "img",
            "img.captcha",
            "#captchaImg",
            ".g-recaptcha",
            "iframe[src*='captcha']",
            "canvas#kaptcha",
            "div[class*=image]",
            "button[aria-label=보안문자]",
        ).forEach { assertTrue("$it", LightModePolicy.isImageOrCaptchaSelector(it)) }

        listOf(null, "", "#play", "#email", "button.submit", "input[name=id]").forEach {
            assertFalse("$it", LightModePolicy.isImageOrCaptchaSelector(it))
        }
    }

    @Test
    fun `경량 모드일 때만 이미지·캡차 실패에 폴백한다`() {
        assertTrue(LightModePolicy.shouldFallbackOnFailure(true, "#captchaImg", "요소를 찾지 못했습니다"))
        assertTrue(LightModePolicy.shouldFallbackOnFailure(true, "img", "요소를 찾지 못했습니다"))
        assertTrue(LightModePolicy.shouldFallbackOnFailure(true, "#play", "이미지를 불러오지 못했습니다"))
        // 경량 모드가 꺼져 있으면 이미지 selector 실패라도 자동 폴백하지 않는다.
        assertFalse(LightModePolicy.shouldFallbackOnFailure(false, "#captchaImg", "요소를 찾지 못했습니다"))
        // 일반 버튼 실패는 이미지 차단과 무관하다.
        assertFalse(LightModePolicy.shouldFallbackOnFailure(true, "#play", "요소를 찾지 못했습니다"))
        assertFalse(LightModePolicy.shouldFallbackOnFailure(true, "#email", "입력할 수 없는 요소입니다: DIV"))
    }

    @Test
    fun `프로브 결과를 읽어 캡차가 있으면 폴백한다`() {
        val inner = """{"captcha":true,"brokenImages":3,"needsImages":true}"""
        val raw = "\"" + inner.replace("\"", "\\\"") + "\""
        val probe = LightModePolicy.parseProbe(raw)
        assertNotNull(probe)
        assertEquals(true, probe!!.captcha)
        assertEquals(3, probe.brokenImages)
        assertTrue(LightModePolicy.shouldFallbackOnProbe(true, probe))
        assertFalse(LightModePolicy.shouldFallbackOnProbe(false, probe))

        val clean = LightModePolicy.parseProbe("""{"captcha":false,"brokenImages":5,"needsImages":false}""")
        assertNotNull(clean)
        assertFalse(LightModePolicy.shouldFallbackOnProbe(true, clean))
        assertFalse(LightModePolicy.shouldFallbackOnProbe(true, null))
    }

    @Test
    fun `프로브 결과가 깨졌으면 null이다`() {
        assertNull(LightModePolicy.parseProbe(null))
        assertNull(LightModePolicy.parseProbe(""))
        assertNull(LightModePolicy.parseProbe("null"))
        assertNull(LightModePolicy.parseProbe("not json"))
        assertNull(LightModePolicy.parseProbe("[]"))
    }

    @Test
    fun `프로브 스크립트는 캡차 요소와 이미지를 찾고 한 줄이다`() {
        assertTrue(LightModePolicy.PROBE_SCRIPT.contains("captcha"))
        assertTrue(LightModePolicy.PROBE_SCRIPT.contains("naturalWidth"))
        assertTrue(LightModePolicy.PROBE_SCRIPT.contains("JSON.stringify"))
        assertFalse(LightModePolicy.PROBE_SCRIPT.contains("\n"))
    }
}

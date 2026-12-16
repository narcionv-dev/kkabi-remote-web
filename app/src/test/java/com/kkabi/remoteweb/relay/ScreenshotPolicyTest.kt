package com.kkabi.remoteweb.relay

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class ScreenshotPolicyTest {

    @Test
    fun `설정에서 막으면 거부하고 이유를 알려 준다`() {
        val decision = ScreenshotPolicy.decide(blockedBySetting = true, passwordFieldFocused = false)
        assertTrue(decision is CaptureDecision.Deny)
        assertTrue((decision as CaptureDecision.Deny).reason.contains("설정"))
    }

    @Test
    fun `비밀번호 입력 중이면 거부한다`() {
        val decision = ScreenshotPolicy.decide(blockedBySetting = false, passwordFieldFocused = true)
        assertTrue(decision is CaptureDecision.Deny)
        assertTrue((decision as CaptureDecision.Deny).reason.contains("비밀번호"))
    }

    @Test
    fun `두 조건이 모두 없으면 허용`() {
        assertEquals(CaptureDecision.Allow, ScreenshotPolicy.decide(blockedBySetting = false, passwordFieldFocused = false))
    }

    @Test
    fun `설정 차단이 비밀번호보다 먼저 알려진다`() {
        val decision = ScreenshotPolicy.decide(blockedBySetting = true, passwordFieldFocused = true)
        assertTrue((decision as CaptureDecision.Deny).reason.contains("설정"))
    }

    @Test
    fun `비밀번호 포커스 스크립트 결과를 해석한다`() {
        assertTrue(ScreenshotPolicy.passwordFocused("\"yes\""))
        assertTrue(ScreenshotPolicy.passwordFocused("yes"))
        assertFalse(ScreenshotPolicy.passwordFocused("\"no\""))
        assertFalse(ScreenshotPolicy.passwordFocused(null))
        assertFalse(ScreenshotPolicy.passwordFocused(""))
    }

    @Test
    fun `긴 변이 1080을 넘으면 비율을 지켜 줄인다`() {
        assertEquals(498 to 1080, ScreenshotPolicy.scaledSize(1080, 2340))
        assertEquals(1080 to 608, ScreenshotPolicy.scaledSize(2160, 1216))
        assertEquals(540 to 960, ScreenshotPolicy.scaledSize(540, 960))
        assertEquals(0 to 0, ScreenshotPolicy.scaledSize(0, 100))
    }

    @Test
    fun `압축 기본값은 품질 60`() {
        assertEquals(60, ScreenshotPolicy.JPEG_QUALITY)
        assertEquals(1080, ScreenshotPolicy.MAX_EDGE_PX)
    }
}

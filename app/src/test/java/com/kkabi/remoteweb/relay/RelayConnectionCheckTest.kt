package com.kkabi.remoteweb.relay

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class RelayConnectionCheckTest {

    private val token = "0123456789abcdef0123456789abcdef"

    @Test
    fun `입력한 URL과 토큰이 있으면 그것으로 테스트한다`() {
        val pre = RelayConnectionCheck.precheck("https://relay.example.workers.dev", "  $token  ", "stored-token-should-not-be-used")
        assertTrue(pre is RelayTestPrecheck.Ready)
        pre as RelayTestPrecheck.Ready
        assertEquals("https://relay.example.workers.dev", pre.url)
        assertEquals(token, pre.token)
    }

    @Test
    fun `토큰을 비우면 저장된 토큰으로 테스트한다`() {
        val pre = RelayConnectionCheck.precheck("https://relay.example.workers.dev", "", token)
        assertTrue(pre is RelayTestPrecheck.Ready)
        assertEquals(token, (pre as RelayTestPrecheck.Ready).token)
    }

    @Test
    fun `토큰이 어디에도 없으면 입력을 요구한다`() {
        val pre = RelayConnectionCheck.precheck("https://relay.example.workers.dev", "   ", null)
        assertTrue(pre is RelayTestPrecheck.Invalid)
        assertTrue((pre as RelayTestPrecheck.Invalid).message.contains("토큰"))
    }

    @Test
    fun `http 주소는 거부한다`() {
        val pre = RelayConnectionCheck.precheck("http://relay.example.workers.dev", token, null)
        assertTrue(pre is RelayTestPrecheck.Invalid)
    }

    @Test
    fun `너무 짧은 토큰은 거부한다`() {
        val pre = RelayConnectionCheck.precheck("https://relay.example.workers.dev", "short", null)
        assertTrue(pre is RelayTestPrecheck.Invalid)
    }

    @Test
    fun `정상 응답은 정상 연결로 표시한다`() {
        val result = RelayConnectionCheck.describe(RelayResponse.Ok(200, "{\"ok\":true}"))
        assertTrue(result.ok)
        assertEquals(RelayTestTone.OK, result.tone)
        assertTrue(result.message.startsWith(RelayConnectionCheck.RESULT_OK_PREFIX))
        assertTrue(result.message.contains("200"))
    }

    @Test
    fun `401과 403은 인증 오류로 안내한다`() {
        val r401 = RelayConnectionCheck.describe(RelayResponse.Failed("인증 실패 — 토큰을 확인하세요", retryable = false, status = 401))
        assertFalse(r401.ok)
        assertEquals(RelayTestTone.ERROR, r401.tone)
        assertTrue(r401.message.contains("인증 오류"))
        assertTrue(r401.message.contains("401"))

        val r403 = RelayConnectionCheck.describe(RelayResponse.Failed("인증 실패 — 토큰을 확인하세요", retryable = false, status = 403))
        assertTrue(r403.message.contains("인증 오류"))
    }

    @Test
    fun `연결 실패와 시간 초과를 구분한다`() {
        val net = RelayConnectionCheck.describe(RelayResponse.Failed("연결 실패(ConnectException)", retryable = true))
        assertTrue(net.message.contains("주소·네트워크 오류"))

        val timeout = RelayConnectionCheck.describe(RelayResponse.Failed("시간 초과", retryable = true))
        assertTrue(timeout.message.contains("시간 초과"))
    }

    @Test
    fun `결과 문구에는 토큰이나 URL이 들어가지 않는다`() {
        val responses = listOf(
            RelayResponse.Ok(200, "{\"ok\":true}"),
            RelayResponse.Failed("인증 실패 — 토큰을 확인하세요", retryable = false, status = 401),
            RelayResponse.Failed("연결 실패(UnknownHostException)", retryable = true),
            RelayResponse.Failed("시간 초과", retryable = true),
            RelayResponse.Failed("릴레이 오류(500)", retryable = true, status = 500),
        )
        for (response in responses) {
            val message = RelayConnectionCheck.describe(response).message
            assertFalse(message.contains(token))
            assertFalse(message.contains("Authorization"))
            assertFalse(message.contains("Bearer"))
        }
    }
}

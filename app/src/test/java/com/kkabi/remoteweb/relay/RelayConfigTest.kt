package com.kkabi.remoteweb.relay

import com.kkabi.remoteweb.state.UrlCheck
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class RelayConfigTest {

    private val token = "a".repeat(32)

    @Test
    fun `릴레이 URL은 https만 허용하고 스킴 없으면 https를 붙인다`() {
        val checked = RelayConfigValidator.checkUrl("relay.mycompany.workers.dev")
        assertEquals(UrlCheck.Valid("https://relay.mycompany.workers.dev"), checked)
        assertTrue(RelayConfigValidator.checkUrl("http://relay.mycompany.workers.dev") is UrlCheck.Invalid)
    }

    @Test
    fun `토큰은 비어 있으면 안 되고 최소 길이를 요구한다`() {
        assertTrue(RelayConfigValidator.checkToken(null) is RelayCheck.No)
        assertTrue(RelayConfigValidator.checkToken("   ") is RelayCheck.No)
        assertTrue(RelayConfigValidator.checkToken("short") is RelayCheck.No)
        assertTrue(RelayConfigValidator.checkToken("has space in token value") is RelayCheck.No)
        assertEquals(RelayCheck.Ok, RelayConfigValidator.checkToken(token))
    }

    @Test
    fun `저장된 토큰이 있으면 빈 입력을 허용한다`() {
        assertEquals(
            RelayCheck.Ok,
            RelayConfigValidator.check("https://relay.example.workers.dev", "", hasStoredToken = true),
        )
        assertTrue(
            RelayConfigValidator.check("https://relay.example.workers.dev", "", hasStoredToken = false) is RelayCheck.No,
        )
    }

    @Test
    fun `URL이 틀리면 토큰보다 먼저 알려 준다`() {
        val checked = RelayConfigValidator.check("http://relay.example.workers.dev", token, hasStoredToken = false)
        assertTrue(checked is RelayCheck.No)
        assertTrue((checked as RelayCheck.No).reason.contains("HTTPS"))
    }

    @Test
    fun `isConfigured는 URL과 토큰이 모두 있어야 참`() {
        assertFalse(RelayConfig().isConfigured)
        assertFalse(RelayConfig(relayUrl = "https://relay.example.workers.dev").isConfigured)
        assertFalse(RelayConfig(tokenConfigured = true).isConfigured)
        assertTrue(RelayConfig("https://relay.example.workers.dev", tokenConfigured = true).isConfigured)
    }
}

class SecretMaskingTest {

    @Test
    fun `원문 문자를 남기지 않는다`() {
        val secret = "super-secret-token-value-1234"
        val masked = SecretMasking.mask(secret)
        assertFalse(masked.contains("super"))
        assertFalse(masked.contains("1234"))
        assertTrue(masked.contains(secret.length.toString()))
        assertEquals("미설정", SecretMasking.mask(null))
        assertEquals("미설정", SecretMasking.mask("  "))
    }

    @Test
    fun `설정 상태 문구`() {
        assertEquals("설정됨", SecretMasking.stateLabel(true))
        assertEquals("미설정", SecretMasking.stateLabel(false))
    }
}

class InMemorySecretStoreTest {

    @Test
    fun `저장과 삭제`() {
        val store = InMemorySecretStore()
        assertEquals(null, store.getToken())
        store.setToken("  token-value  ")
        assertEquals("token-value", store.getToken())
        store.setToken("   ")
        assertEquals(null, store.getToken())
        assertEquals("memory", store.backend)
    }
}

package com.kkabi.remoteweb.relay

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class ResultPayloadTest {

    private val command = RelayCommand(id = "c1", cmd = CommandName.STATE, args = emptyMap(), at = 1L)

    @Test
    fun `성공 결과는 ok=true이고 data를 담는다`() {
        val json = ResultPayload.encode(
            command,
            CommandOutcome.Success(mapOf("url" to "https://a.example", "video" to null)),
            at = 1730000000000L,
        )
        @Suppress("UNCHECKED_CAST")
        val map = Json.parse(json) as Map<String, Any?>
        assertEquals("c1", map["id"])
        assertEquals("state", map["cmd"])
        assertEquals(true, map["ok"])
        assertEquals("https://a.example", (map["data"] as Map<*, *>)["url"])
        assertNull(map["error"])
        assertEquals(1730000000000L, map["at"])
    }

    @Test
    fun `실패 결과는 ok=false이고 error를 담는다`() {
        val json = ResultPayload.encode(command, CommandOutcome.Failure("HTTPS 주소만 열 수 있습니다"), at = 2L)
        @Suppress("UNCHECKED_CAST")
        val map = Json.parse(json) as Map<String, Any?>
        assertEquals(false, map["ok"])
        assertEquals("HTTPS 주소만 열 수 있습니다", map["error"])
        assertNull(map["data"])
    }

    @Test
    fun `스크린샷 결과는 base64를 그대로 담는다`() {
        val json = ResultPayload.encode(
            RelayCommand(id = "shot", cmd = CommandName.SCREENSHOT),
            CommandOutcome.Success(mapOf("format" to "jpeg", "width" to 1080, "height" to 720, "quality" to 60, "base64" to "/9j/4AAQ")),
            at = 3L,
        )
        @Suppress("UNCHECKED_CAST")
        val data = (Json.parse(json) as Map<String, Any?>)["data"] as Map<String, Any?>
        assertEquals("/9j/4AAQ", data["base64"])
        assertEquals(60, data["quality"])
    }

    @Test
    fun `결과 본문에는 토큰 같은 비밀 키가 없다`() {
        val json = ResultPayload.encode(command, CommandOutcome.Success(mapOf("url" to "https://a.example")), at = 4L)
        for (forbidden in listOf("token", "authorization", "bearer", "secret", "cookie")) {
            assertFalse("결과에 '$forbidden'이 들어가면 안 된다: $json", json.lowercase().contains(forbidden))
        }
    }

    @Test
    fun `너무 큰 결과는 데이터 없이 실패로 바꾼다`() {
        val huge = "x".repeat(ResultPayload.MAX_BODY_CHARS + 100)
        val json = ResultPayload.encode(RelayCommand(id = "big", cmd = CommandName.SCREENSHOT), CommandOutcome.Success(mapOf("base64" to huge)), at = 5L)
        assertTrue(json.length < 5_000)
        @Suppress("UNCHECKED_CAST")
        val map = Json.parse(json) as Map<String, Any?>
        assertEquals(false, map["ok"])
        assertTrue((map["error"] as String).contains("너무 큽니다"))
    }
}

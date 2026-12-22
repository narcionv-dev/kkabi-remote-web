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
    fun `batch 결과는 data가 단일 JSON 배열이고 스텝별 기록을 담는다`() {
        val steps = listOf(
            BatchPolicy.stepResult(0, "open", true, 1200, mapOf("url" to "https://a.example"), null),
            BatchPolicy.stepResult(1, "click", false, 30, null, "요소를 찾지 못했습니다"),
        )
        val outcome = BatchPolicy.outcome(steps)
        val json = ResultPayload.encode(RelayCommand(id = "b1", cmd = CommandName.BATCH), outcome, at = 9L)
        @Suppress("UNCHECKED_CAST")
        val map = Json.parse(json) as Map<String, Any?>
        assertEquals("batch", map["cmd"])
        assertEquals(false, map["ok"])
        assertEquals("2번째 스텝(click) 실패: 요소를 찾지 못했습니다", map["error"])
        @Suppress("UNCHECKED_CAST")
        val data = map["data"] as List<Map<String, Any?>>
        assertEquals(2, data.size)
        assertEquals(0, data[0]["index"])
        assertEquals("open", data[0]["type"])
        assertEquals(true, data[0]["ok"])
        assertEquals(1200L, (data[0]["durationMs"] as Number).toLong())
        assertNull(data[0]["error"])
        assertEquals("click", data[1]["type"])
        assertEquals(false, data[1]["ok"])
        assertNull(data[1]["value"])
        assertEquals("요소를 찾지 못했습니다", data[1]["error"])
    }

    @Test
    fun `모든 스텝이 성공한 batch는 ok true error null이다`() {
        val outcome = BatchPolicy.outcome(
            listOf(BatchPolicy.stepResult(0, "state", true, 5, mapOf("ok" to true), null)),
        )
        val json = ResultPayload.encode(RelayCommand(id = "b2", cmd = CommandName.BATCH), outcome, at = 10L)
        @Suppress("UNCHECKED_CAST")
        val map = Json.parse(json) as Map<String, Any?>
        assertEquals(true, map["ok"])
        assertNull(map["error"])
        assertTrue(map["data"] is List<*>)
    }

    @Test
    fun `ACK 타임라인은 issuedAt·pickedUpAt·executedAt·reportedAt을 본문 최상위에 플랫으로 싣는다`() {
        val ack = CommandAckRecord(
            id = "c1",
            cmd = CommandName.TAP_SELECTOR,
            state = AckState.SUCCEEDED,
            issuedAtMillis = 1_000L,
            pickedUpAtMillis = 1_100L,
            executedAtMillis = 1_200L,
            reportedAtMillis = 1_300L,
        )
        val json = ResultPayload.encode(
            RelayCommand(id = "c1", cmd = CommandName.TAP_SELECTOR, at = 1_050L),
            CommandOutcome.Success(mapOf("clicked" to true)),
            at = 1_300L,
            ack = ack,
            deviceStatus = mapOf("process" to "RUNNING", "poll" to "ACTIVE", "webview" to "READY", "screen" to "BLACK_OVERLAY"),
        )
        @Suppress("UNCHECKED_CAST")
        val map = Json.parse(json) as Map<String, Any?>
        assertEquals(1_000L, (map["issuedAt"] as Number).toLong())
        assertEquals(1_100L, (map["pickedUpAt"] as Number).toLong())
        assertEquals(1_200L, (map["executedAt"] as Number).toLong())
        assertEquals(1_300L, (map["reportedAt"] as Number).toLong())
        assertEquals("SUCCEEDED", map["state"])
        assertEquals("RUNNING", map["process"])
        assertEquals("ACTIVE", map["poll"])
        assertEquals("READY", map["webview"])
        assertEquals("BLACK_OVERLAY", map["screen"])
        // 기존 계약 필드는 그대로다.
        assertEquals("c1", map["id"])
        assertEquals("tap_selector", map["cmd"])
        assertEquals(true, map["ok"])
        assertEquals(1_300L, (map["at"] as Number).toLong())
    }

    @Test
    fun `ACK가 없으면 타임라인 필드를 더하지 않아 기존 본문과 같다`() {
        val json = ResultPayload.encode(command, CommandOutcome.Success(mapOf("url" to "https://a.example")), at = 4L)
        @Suppress("UNCHECKED_CAST")
        val map = Json.parse(json) as Map<String, Any?>
        assertEquals(setOf("id", "cmd", "ok", "data", "error", "at"), map.keys)
    }

    @Test
    fun `실패 결과에도 ACK 상태와 타임라인이 실린다`() {
        val ack = CommandAckRecord(
            id = "c1",
            cmd = CommandName.CLICK,
            state = AckState.TIMEOUT,
            issuedAtMillis = 10L,
            pickedUpAtMillis = 20L,
            executedAtMillis = 30L,
            reportedAtMillis = 40L,
            error = "시간 초과",
        )
        val json = ResultPayload.encode(
            RelayCommand(id = "c1", cmd = CommandName.CLICK, at = 10L),
            CommandOutcome.Failure("시간 초과", timedOut = true),
            at = 40L,
            ack = ack,
        )
        @Suppress("UNCHECKED_CAST")
        val map = Json.parse(json) as Map<String, Any?>
        assertEquals(false, map["ok"])
        assertEquals("TIMEOUT", map["state"])
        assertEquals(40L, (map["reportedAt"] as Number).toLong())
        assertNull(map["data"])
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

package com.kkabi.remoteweb.relay

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class BatchPolicyTest {

    private fun batchCommand(args: Map<String, Any?>): RelayCommand =
        RelayCommand(id = "b1", cmd = CommandName.BATCH, args = args, at = 1L)

    @Test
    fun `batch 스텝을 평평한 인자와 args 객체 둘 다로 읽는다`() {
        val parsed = BatchPolicy.parse(
            batchCommand(
                mapOf(
                    "steps" to listOf(
                        mapOf("type" to "open", "url" to "https://main.optic.or.kr/edu/"),
                        mapOf("type" to "wait", "ms" to 3_000),
                        mapOf("type" to "click", "args" to mapOf("selector" to "#play")),
                        mapOf("cmd" to "eval", "args" to mapOf("js" to "1+1")),
                        mapOf("type" to "state"),
                    ),
                ),
            ),
        )
        assertTrue(parsed is BatchParse.Ok)
        val request = (parsed as BatchParse.Ok).request
        assertEquals(5, request.steps.size)
        assertEquals(true, request.stopOnError)
        assertEquals(BatchPolicy.DEFAULT_TIMEOUT_MS, request.timeoutMs)
        assertEquals("open", request.steps[0].type)
        assertEquals(CommandName.OPEN, request.steps[0].cmd)
        assertEquals("https://main.optic.or.kr/edu/", request.steps[0].args["url"])
        assertEquals("wait", request.steps[1].type)
        assertTrue(request.steps[1].isWait)
        assertEquals(3_000L, request.steps[1].waitMs)
        assertEquals("#play", request.steps[2].args["selector"])
        assertEquals(CommandName.EVAL, request.steps[3].cmd)
        assertEquals(CommandName.STATE, request.steps[4].cmd)
        assertEquals(listOf(0, 1, 2, 3, 4), request.steps.map { it.index })
    }

    @Test
    fun `stopOnError 기본은 true이고 false도 받는다`() {
        val off = BatchPolicy.parse(
            batchCommand(mapOf("stopOnError" to false, "steps" to listOf(mapOf("type" to "state")))),
        ) as BatchParse.Ok
        assertFalse(off.request.stopOnError)
        val on = BatchPolicy.parse(
            batchCommand(mapOf("stopOnError" to true, "steps" to listOf(mapOf("type" to "state")))),
        ) as BatchParse.Ok
        assertTrue(on.request.stopOnError)
    }

    @Test
    fun `전체 타임아웃은 30초 상한으로 클램프한다`() {
        val short = BatchPolicy.parse(
            batchCommand(mapOf("timeoutMs" to 15_000, "steps" to listOf(mapOf("type" to "state")))),
        ) as BatchParse.Ok
        assertEquals(15_000L, short.request.timeoutMs)

        val huge = BatchPolicy.parse(
            batchCommand(mapOf("timeoutMs" to 120_000, "steps" to listOf(mapOf("type" to "state")))),
        ) as BatchParse.Ok
        assertEquals(30_000L, huge.request.timeoutMs)
        assertEquals(BatchPolicy.MAX_TIMEOUT_MS, huge.request.timeoutMs)
    }

    @Test
    fun `잘못된 batch 인자는 이유를 남기고 거부한다`() {
        fun reasonOf(args: Map<String, Any?>): String =
            (BatchPolicy.parse(batchCommand(args)) as BatchParse.Invalid).reason

        assertTrue(reasonOf(emptyMap()).contains("steps"))
        assertTrue(reasonOf(mapOf("steps" to emptyList<Any>())).contains("steps"))
        assertTrue(
            reasonOf(mapOf("steps" to List(BatchPolicy.MAX_STEPS + 1) { mapOf("type" to "state") })).contains("30"),
        )
        assertTrue(reasonOf(mapOf("steps" to "state")).contains("steps"))
        assertTrue(reasonOf(mapOf("steps" to listOf("nope"))).contains("객체"))
        val nested = mapOf(
            "steps" to listOf(
                mapOf(
                    "type" to "batch",
                    "args" to mapOf("steps" to listOf(mapOf("type" to "state"))),
                ),
            ),
        )
        assertTrue(reasonOf(nested).contains("type"))
        assertTrue(reasonOf(mapOf("steps" to listOf(mapOf("type" to "torrent_add")))).contains("type"))
        assertTrue(reasonOf(mapOf("steps" to listOf(mapOf("type" to "wait")))).contains("ms"))
        assertTrue(reasonOf(mapOf("steps" to listOf(mapOf("type" to "wait", "ms" to -1)))).contains("ms"))
        assertTrue(reasonOf(mapOf("steps" to listOf(mapOf("type" to "wait", "ms" to 30_001)))).contains("ms"))
        assertTrue(reasonOf(mapOf("steps" to listOf(mapOf("type" to "open", "url" to "http://a.example")))).contains("HTTPS"))
        assertTrue(reasonOf(mapOf("steps" to listOf(mapOf("type" to "click")))).contains("selector"))
        assertTrue(
            reasonOf(mapOf("steps" to listOf(mapOf("type" to "state")), "stopOnError" to "yes")).contains("stopOnError"),
        )
        assertTrue(reasonOf(mapOf("steps" to listOf(mapOf("type" to "state")), "timeoutMs" to 0)).contains("timeoutMs"))
        assertTrue(reasonOf(mapOf("steps" to listOf(mapOf("type" to "state")), "timeoutMs" to "30s")).contains("timeoutMs"))
        assertTrue(
            reasonOf(mapOf("steps" to listOf(mapOf("type" to "light_mode", "enabled" to "yes")))).contains("enabled"),
        )
    }

    @Test
    fun `batch 스텝 결과 항목에는 index type ok durationMs value error가 모두 있다`() {
        val ok = BatchPolicy.stepResult(0, "open", ok = true, durationMs = 1234, value = mapOf("url" to "https://a"), error = null)
        assertEquals(
            listOf("index", "type", "ok", "durationMs", "value", "error"),
            ok.keys.toList(),
        )
        assertEquals(0, ok["index"])
        assertEquals("open", ok["type"])
        assertEquals(true, ok["ok"])
        assertEquals(1234L, ok["durationMs"])
        assertNotNull(ok["value"])
        assertNull(ok["error"])

        val fail = BatchPolicy.stepResult(2, "click", ok = false, durationMs = -5, value = mapOf("x" to 1), error = "요소를 찾지 못했습니다")
        assertEquals(0L, fail["durationMs"])
        assertNull(fail["value"])
        assertEquals("요소를 찾지 못했습니다", fail["error"])
    }

    @Test
    fun `모든 스텝이 성공하면 전체 ok true, 하나라도 실패하면 첫 실패를 요약한다`() {
        val results = listOf(
            BatchPolicy.stepResult(0, "open", true, 100, mapOf("url" to "https://a"), null),
            BatchPolicy.stepResult(1, "click", true, 50, mapOf("tag" to "A"), null),
        )
        val success = BatchPolicy.outcome(results)
        assertTrue(success.ok)
        assertNull(success.error)
        assertEquals(results, success.steps)

        val failed = results + BatchPolicy.stepResult(2, "click", false, 30, null, "요소를 찾지 못했습니다")
        val outcome = BatchPolicy.outcome(failed)
        assertFalse(outcome.ok)
        assertEquals("3번째 스텝(click) 실패: 요소를 찾지 못했습니다", outcome.error)
        assertEquals(3, outcome.steps.size)
    }

    @Test
    fun `시간 초과 사유는 설정 타임아웃을 담는다`() {
        assertEquals("배치 전체 시간 초과(30000ms)", BatchPolicy.timeoutError(30_000L))
    }
}

class BatchCommandParsingTest {

    @Test
    fun `Worker 응답에서 batch 명령을 읽는다`() {
        val body = """{"command":{"id":"b1","cmd":"batch","args":{"steps":[{"type":"open","url":"https://a.example"},{"type":"wait","ms":500}],"stopOnError":true,"timeoutMs":10000}}}"""
        val parsed = CommandParser.parseEnvelope(body)
        assertTrue("$parsed", parsed is CommandParse.Ok)
        val command = (parsed as CommandParse.Ok).command
        assertEquals(CommandName.BATCH, command.cmd)
        assertTrue(command.batchStopOnError)
        val request = (BatchPolicy.parse(command) as BatchParse.Ok).request
        assertEquals(10_000L, request.timeoutMs)
        assertEquals(2, request.steps.size)
    }

    @Test
    fun `허용되지 않은 batch 스텝이 있으면 CommandParser가 거부한다`() {
        val body = """{"command":{"id":"b1","cmd":"batch","args":{"steps":[{"type":"reboot"}]}}}"""
        val parsed = CommandParser.parseEnvelope(body)
        assertTrue(parsed is CommandParse.Bad)
        assertTrue((parsed as CommandParse.Bad).reason.contains("type"))
    }

    @Test
    fun `light_mode 명령은 enabled 불리언이 필수다`() {
        val ok = CommandParser.parseEnvelope(
            """{"command":{"id":"l1","cmd":"light_mode","args":{"enabled":true}}}""",
        )
        assertTrue(ok is CommandParse.Ok)
        assertTrue((ok as CommandParse.Ok).command.lightModeEnabled)

        val off = CommandParser.parseEnvelope(
            """{"command":{"id":"l2","cmd":"light_mode","args":{"enabled":false}}}""",
        ) as CommandParse.Ok
        assertFalse(off.command.lightModeEnabled)

        val bad = CommandParser.parseEnvelope(
            """{"command":{"id":"l3","cmd":"light_mode","args":{"enabled":"yes"}}}""",
        )
        assertTrue(bad is CommandParse.Bad)
    }

    @Test
    fun `batch와 light_mode에도 한글 이름표가 있다`() {
        assertEquals("배치 실행", CommandName.BATCH.label)
        assertEquals("경량 모드", CommandName.LIGHT_MODE.label)
    }

    @Test
    fun `v0_7_0 batch 스텝은 tap_selector와 oled를 받는다`() {
        assertTrue(BatchPolicy.STEP_COMMANDS.contains("tap_selector"))
        assertTrue(BatchPolicy.STEP_COMMANDS.contains("oled"))
        val body = """{"command":{"id":"b7","cmd":"batch","args":{"steps":[{"type":"tap_selector","selector":"#pay"},{"type":"oled","args":{"enabled":true}},{"type":"oled"}]}}}"""
        val parsed = CommandParser.parseEnvelope(body)
        assertTrue(parsed is CommandParse.Ok)
        val request = (BatchPolicy.parse((parsed as CommandParse.Ok).command) as BatchParse.Ok).request
        assertEquals(3, request.steps.size)
        assertEquals(CommandName.TAP_SELECTOR, request.steps[0].cmd)
        assertEquals(CommandName.OLED, request.steps[1].cmd)
        assertEquals(CommandName.OLED, request.steps[2].cmd)

        // tap_selector인데 selector가 없으면 batch 자체가 거부된다.
        val bad = CommandParser.parseEnvelope(
            """{"command":{"id":"b8","cmd":"batch","args":{"steps":[{"type":"tap_selector"}]}}}""",
        )
        assertTrue(bad is CommandParse.Bad)
        assertTrue((bad as CommandParse.Bad).reason.contains("selector"))
    }
}

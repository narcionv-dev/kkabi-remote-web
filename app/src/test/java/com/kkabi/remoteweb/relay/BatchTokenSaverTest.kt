package com.kkabi.remoteweb.relay

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * PR-T2 — `batch` 토큰 절약 옵트인(`screenshotOnErrorOnly` · `summary` · `compact`) 단위 테스트.
 *
 * 실제 `WebCommandRunner.batch()` 는 안드로이드 WebView/PixelCopy 에 기대므로 JVM 단위 테스트에서는
 * 같은 순수 정책(`BatchPolicy.parse` · `BatchScreenshotGate` · `BatchPolicy.stepResult/outcome/compactSummary` ·
 * `ResultPayload.encode`)으로 배치 흐름을 그대로 재현해 검증한다.
 */
class BatchTokenSaverTest {

    private fun batchCommand(args: Map<String, Any?>): RelayCommand =
        RelayCommand(id = "b1", cmd = CommandName.BATCH, args = args, at = 1L)

    private fun parseOk(args: Map<String, Any?>): BatchRequest =
        (BatchPolicy.parse(batchCommand(args)) as BatchParse.Ok).request

    private fun fiveStepArgs(extra: Map<String, Any?> = emptyMap()): Map<String, Any?> =
        mapOf(
            "steps" to listOf(
                mapOf("type" to "open", "url" to "https://main.optic.or.kr/edu/"),
                mapOf("type" to "wait", "ms" to 1_500),
                mapOf("type" to "click", "selector" to "#play"),
                mapOf("type" to "eval", "js" to "document.title"),
                mapOf("type" to "screenshot"),
            ),
        ) + extra

    /** `WebCommandRunner.batch()` 의 스텝 루프를 순수 정책만으로 재현한다(촬영/인코딩 횟수를 센다). */
    private class BatchSim(
        val request: BatchRequest,
        val failureIndexes: Set<Int> = emptySet(),
        val stepValues: Map<Int, Any?> = emptyMap(),
        val stepErrors: Map<Int, String> = emptyMap(),
        val screenshotBase64: String = "A".repeat(0),
    ) {
        val gate = BatchScreenshotGate(request.screenshotOnErrorOnly)
        var captureCount = 0
        var encodeCount = 0
        val results = ArrayList<Map<String, Any?>>()

        fun run(): List<Map<String, Any?>> {
            for (step in request.steps) {
                val ok = step.index !in failureIndexes
                if (step.cmd == CommandName.SCREENSHOT && gate.shouldSkipScreenshotStep()) {
                    // PR-T2 — 촬영·인코딩을 건너뛰고 스킵 메타만 남긴다.
                    results.add(BatchPolicy.stepResult(step.index, step.type, true, 12, gate.skippedValue(), null))
                    gate.onStepResult(true)
                    continue
                }
                if (ok && step.cmd == CommandName.SCREENSHOT) {
                    captureCount += 1
                    encodeCount += 1
                }
                val value = if (ok) stepValues[step.index] ?: defaultValue(step) else null
                val error = if (ok) null else stepErrors[step.index] ?: "요소를 찾지 못했습니다(${step.type})"
                results.add(BatchPolicy.stepResult(step.index, step.type, ok, 10L + step.index, value, error))
                gate.onStepResult(ok)
                if (!ok && request.stopOnError) break
            }
            return results
        }

        private fun defaultValue(step: BatchStep): Any? = if (step.isWait) {
            mapOf("waitedMs" to step.waitMs)
        } else when (step.cmd) {
            CommandName.OPEN -> mapOf("url" to "https://main.optic.or.kr/edu/")
            CommandName.EVAL -> mapOf("result" to "대한안경사협회 사이버 보수교육")
            CommandName.SCREENSHOT -> mapOf(
                "format" to "jpeg",
                "width" to 486,
                "height" to 1080,
                "quality" to 60,
                "base64" to screenshotBase64,
            )
            else -> mapOf("ok" to true)
        }
    }

    // ---- 1. 인자 파싱·타입 검증 -------------------------------------------------

    @Test
    fun `screenshotOnErrorOnly는 미지정이면 false이고 true false를 받는다`() {
        assertFalse(parseOk(fiveStepArgs()).screenshotOnErrorOnly)
        assertTrue(parseOk(fiveStepArgs(mapOf("screenshotOnErrorOnly" to true))).screenshotOnErrorOnly)
        assertFalse(parseOk(fiveStepArgs(mapOf("screenshotOnErrorOnly" to false))).screenshotOnErrorOnly)
    }

    @Test
    fun `summary와 compact는 미지정이면 false이고 true false를 받는다`() {
        val defaults = parseOk(fiveStepArgs())
        assertFalse(defaults.summary)
        assertFalse(defaults.compact)
        assertFalse(defaults.wantsSummary)

        val summary = parseOk(fiveStepArgs(mapOf("summary" to true)))
        assertTrue(summary.summary)
        assertFalse(summary.compact)
        assertTrue(summary.wantsSummary)

        val compact = parseOk(fiveStepArgs(mapOf("compact" to true)))
        assertFalse(compact.summary)
        assertTrue(compact.compact)
        assertTrue(compact.wantsSummary)

        assertFalse(parseOk(fiveStepArgs(mapOf("summary" to false))).wantsSummary)
        assertFalse(parseOk(fiveStepArgs(mapOf("compact" to false))).wantsSummary)
    }

    @Test
    fun `PR-T2 옵션 3종은 불리언이 아니면 이름을 밝혀 거부한다`() {
        fun reasonOf(extra: Map<String, Any?>): String =
            (BatchPolicy.parse(batchCommand(fiveStepArgs(extra))) as BatchParse.Invalid).reason

        for (bad in listOf<Any>("yes", 1, 0, mapOf("x" to 1), listOf(true))) {
            assertTrue(reasonOf(mapOf("screenshotOnErrorOnly" to bad)).contains("screenshotOnErrorOnly"))
            assertTrue(reasonOf(mapOf("summary" to bad)).contains("summary"))
            assertTrue(reasonOf(mapOf("compact" to bad)).contains("compact"))
        }
        assertTrue(reasonOf(mapOf("screenshotOnErrorOnly" to "yes")).contains("true/false"))
    }

    @Test
    fun `Worker 응답 JSON의 batch 옵션을 CommandParser와 BatchPolicy가 읽는다`() {
        val body = """{"command":{"id":"b1","cmd":"batch","args":{"steps":[{"type":"open","url":"https://a.example"},{"type":"screenshot"}],"stopOnError":false,"screenshotOnErrorOnly":true,"summary":true,"compact":true}}}"""
        val parsed = CommandParser.parseEnvelope(body)
        assertTrue("$parsed", parsed is CommandParse.Ok)
        val request = (BatchPolicy.parse((parsed as CommandParse.Ok).command) as BatchParse.Ok).request
        assertTrue(request.screenshotOnErrorOnly)
        assertTrue(request.summary)
        assertTrue(request.compact)
        assertTrue(request.wantsSummary)
        assertFalse(request.stopOnError)
    }

    // ---- 2. screenshotOnErrorOnly ------------------------------------------------

    @Test
    fun `screenshotOnErrorOnly true + 5-5 성공 batch는 촬영·인코딩 0회이고 base64가 없다`() {
        val request = parseOk(
            fiveStepArgs(mapOf("screenshotOnErrorOnly" to true, "summary" to true)),
        )
        val sim = BatchSim(request, screenshotBase64 = "A".repeat(158_004))
        val results = sim.run()
        assertEquals(0, sim.captureCount)
        assertEquals(0, sim.encodeCount)
        assertEquals(5, results.size)
        assertTrue(results.all { it["ok"] == true })

        // screenshot 스텝은 촬영 대신 스킵 메타만 남긴다.
        val shot = results.last()
        assertEquals("screenshot", shot["type"])
        @Suppress("UNCHECKED_CAST")
        val shotValue = shot["value"] as Map<String, Any?>
        assertEquals(listOf("skipped", "reason"), shotValue.keys.toList())
        assertEquals(true, shotValue["skipped"])
        assertEquals("screenshotOnErrorOnly", shotValue["reason"])
        assertFalse(Json.stringify(results).contains("base64"))

        val outcome = BatchPolicy.outcome(results)
        assertTrue(outcome.ok)
        assertNull(outcome.error)
        val compact = BatchPolicy.compactSummary(results, outcome.ok, outcome.error)
        assertEquals(5, compact["stepCount"])
        assertEquals(5, compact["passedCount"])
        assertEquals(0, compact["failedCount"])
        assertNull(compact["failedStepIndex"])
        assertEquals("5/5 done", compact["summary"])
        val compactJson = Json.stringify(compact)
        assertFalse(compactJson.contains("base64"))
        assertEquals("true", (compact as Map<*, *>)["ok"].toString())
    }

    @Test
    fun `screenshotOnErrorOnly true + 4-5 실패 batch는 실패 뒤 screenshot 스텝 1회만 촬영한다`() {
        val request = parseOk(
            fiveStepArgs(
                mapOf(
                    "screenshotOnErrorOnly" to true,
                    "summary" to true,
                    "stopOnError" to false,
                ),
            ),
        )
        val sim = BatchSim(
            request,
            failureIndexes = setOf(2),
            stepErrors = mapOf(2 to "요소를 찾지 못했습니다: #play"),
            screenshotBase64 = "B".repeat(73_844),
        )
        val results = sim.run()
        assertEquals(1, sim.captureCount)
        assertEquals(1, sim.encodeCount)
        assertEquals(5, results.size)
        assertEquals(4, results.count { it["ok"] == true })
        assertEquals(1, results.count { it["ok"] == false })

        // 실패 스텝은 원본 error 를 남기고, 그 뒤 screenshot 스텝은 실제 촬영 결과를 싣는다.
        @Suppress("UNCHECKED_CAST")
        val failed = results[2]
        assertEquals("요소를 찾지 못했습니다: #play", failed["error"])
        assertNull(failed["value"])
        @Suppress("UNCHECKED_CAST")
        val shotValue = results[4]["value"] as Map<String, Any?>
        assertEquals(73_844, (shotValue["base64"] as String).length)

        val outcome = BatchPolicy.outcome(results)
        assertFalse(outcome.ok)
        assertEquals("3번째 스텝(click) 실패: 요소를 찾지 못했습니다: #play", outcome.error)
        val compact = BatchPolicy.compactSummary(results, outcome.ok, outcome.error)
        assertEquals(false, compact["ok"])
        assertEquals(5, compact["stepCount"])
        assertEquals(4, compact["passedCount"])
        assertEquals(1, compact["failedCount"])
        assertEquals(2, compact["failedStepIndex"])
        val summary = compact["summary"] as String
        assertTrue(summary, summary.startsWith("4/5 done · 1 failed (step 3 click): 요소를 찾지 못했습니다: #play"))
        @Suppress("UNCHECKED_CAST")
        val rows = compact["steps"] as List<Map<String, Any?>>
        assertEquals(false, rows[2]["ok"])
        assertEquals("요소를 찾지 못했습니다: #play", rows[2]["error"])
        assertFalse(Json.stringify(compact).contains("base64"))
    }

    @Test
    fun `screenshotOnErrorOnly 미지정과 false는 기존처럼 screenshot 스텝을 항상 촬영한다`() {
        for (extra in listOf(emptyMap(), mapOf("screenshotOnErrorOnly" to false))) {
            val request = parseOk(fiveStepArgs(extra))
            assertFalse(request.screenshotOnErrorOnly)
            val sim = BatchSim(request, screenshotBase64 = "C".repeat(1_000))
            val results = sim.run()
            assertEquals(1, sim.captureCount)
            assertEquals(1, sim.encodeCount)
            @Suppress("UNCHECKED_CAST")
            val shotValue = results[4]["value"] as Map<String, Any?>
            assertEquals(1_000, (shotValue["base64"] as String).length)
            // 옵션 미지정이면 compactData 도 없다(기존 data 배열 그대로).
            val outcome = BatchPolicy.outcome(results)
            assertNull(outcome.compactData)
            val body = ResultPayload.encode(batchCommand(extra), outcome, at = 1_000L)
            assertTrue(body.contains("\"data\":[{"))
            assertTrue(body.contains("\"base64\""))
        }
    }

    @Test
    fun `BatchScreenshotGate는 실패를 기록할 때까지 스킵하고 실패 뒤에는 계속 촬영한다`() {
        val disabled = BatchScreenshotGate(false)
        assertFalse(disabled.shouldSkipScreenshotStep())
        disabled.onStepResult(true)
        assertFalse(disabled.shouldSkipScreenshotStep())
        disabled.onStepResult(false)
        assertFalse(disabled.shouldSkipScreenshotStep())

        val enabled = BatchScreenshotGate(true)
        assertTrue(enabled.shouldSkipScreenshotStep())
        enabled.onStepResult(true)
        assertTrue(enabled.shouldSkipScreenshotStep())
        enabled.onStepResult(false)
        assertFalse(enabled.shouldSkipScreenshotStep())
        enabled.onStepResult(true)
        assertFalse(enabled.shouldSkipScreenshotStep())

        val skipped = enabled.skippedValue()
        assertEquals(listOf("skipped", "reason"), skipped.keys.toList())
        assertEquals(true, skipped["skipped"])
        assertEquals("screenshotOnErrorOnly", skipped["reason"])
        assertEquals(BatchScreenshotGate.skippedValueOf(), skipped)
    }

    // ---- 3. summary / compact ----------------------------------------------------

    @Test
    fun `summary 나 compact opt-in 시 ringLog base64 긴 HTML을 제외하고 실패 스텝 정보를 보존한다`() {
        // 5스텝: open / eval(긴 HTML) / state(ringLog 200건) / click(실패) / screenshot(base64)
        val steps = listOf(
            mapOf("type" to "open", "url" to "https://main.optic.or.kr/edu/"),
            mapOf("type" to "eval", "js" to "document.documentElement.outerHTML"),
            mapOf("type" to "state"),
            mapOf("type" to "click", "selector" to "#play"),
            mapOf("type" to "screenshot"),
        )
        val ringLog = List(200) { i ->
            mapOf(
                "at" to 1_767_000_000_000L + i,
                "kind" to "POLL",
                "detail" to ("폴링 응답 대기 중 상태 기록 " + "가".repeat(140) + i),
            )
        }
        val longHtml = "<html><body>" + "<div class=\"row\"><span>항목</span></div>".repeat(2_000) + "</body></html>"
        val base64 = "D".repeat(158_004)
        val stateValue = mapOf(
            "url" to "https://main.optic.or.kr/edu/",
            "title" to "사이버 보수교육",
            "ringLog" to ringLog,
        )

        for (flag in listOf("summary", "compact")) {
            val request = parseOk(
                mapOf(
                    "steps" to steps,
                    flag to true,
                    "stopOnError" to false,
                    "screenshotOnErrorOnly" to true,
                ),
            )
            val sim = BatchSim(
                request,
                failureIndexes = setOf(3),
                stepValues = mapOf(1 to mapOf("result" to longHtml), 2 to stateValue),
                stepErrors = mapOf(3 to "요소를 찾지 못했습니다: #play (Authorization: Bearer abcdef123456, password=hunter2)"),
                screenshotBase64 = base64,
            )
            val results = sim.run()
            // screenshotOnErrorOnly=true 이고 실패(3) 뒤의 screenshot 이므로 1회 촬영된다.
            assertEquals(1, sim.captureCount)
            @Suppress("UNCHECKED_CAST")
            val shotValue = results[4]["value"] as Map<String, Any?>
            assertEquals(158_004, (shotValue["base64"] as String).length)

            // Before — 기존 기본 batch 결과(스텝 배열 원본)
            val before = Json.stringify(results)
            assertTrue(before.contains("ringLog"))
            assertTrue(before.contains("<html>"))
            assertTrue(before.contains(base64))

            // After — opt-in 요약
            val outcome = BatchPolicy.outcome(results)
            val compact = BatchPolicy.compactSummary(results, outcome.ok, outcome.error)
            val after = Json.stringify(compact)

            assertFalse(after.contains("ringLog"))
            assertFalse(after.contains("<html>"))
            assertFalse(after.contains("<div"))
            assertFalse(after.contains(base64))
            assertFalse(after.contains("\"value\""))
            assertTrue(after.length < 1_000)
            assertTrue("after=${after.length} before=${before.length}", before.length > after.length * 100)

            assertEquals(
                listOf("ok", "stepCount", "passedCount", "failedCount", "failedStepIndex", "summary", "steps"),
                compact.keys.toList(),
            )
            assertEquals(false, compact["ok"])
            assertEquals(5, compact["stepCount"])
            assertEquals(4, compact["passedCount"])
            assertEquals(1, compact["failedCount"])
            assertEquals(3, compact["failedStepIndex"])
            val summary = compact["summary"] as String
            assertTrue(summary, summary.startsWith("4/5 done · 1 failed (step 4 click)"))
            // 비밀값 마스킹 — 실패 스텝 error·summary 어디에도 원문 비밀이 남지 않는다.
            assertFalse(summary.contains("abcdef123456"))
            assertFalse(summary.contains("hunter2"))
            assertTrue(summary.contains("Bearer ***"))
            @Suppress("UNCHECKED_CAST")
            val rows = compact["steps"] as List<Map<String, Any?>>
            assertEquals(5, rows.size)
            // 실패 스텝 정보 보존(오류 메시지 + 마스킹)
            assertEquals(false, rows[3]["ok"])
            assertTrue((rows[3]["error"] as String).contains("요소를 찾지 못했습니다: #play"))
            assertFalse((rows[3]["error"] as String).contains("abcdef123456"))
            // 성공 스텝: 원본 value 제거 — state/screenshot 은 detail 없음, 짧은 eval 스칼라만 detail
            assertEquals(listOf("index", "op", "ok", "durationMs"), rows[0].keys.toList())
            assertNull(rows[2]["detail"])
            assertNull(rows[4]["detail"])
            assertEquals("click", rows[3]["op"])
            assertEquals(3, rows[3]["index"])

            // ResultPayload — opt-in 이면 data 가 요약 객체로 실린다.
            val payload = ResultPayload.encode(
                batchCommand(mapOf(flag to true)),
                outcome.copy(compactData = compact),
                at = 1_000L,
            )
            assertTrue(payload.contains("\"data\":{\"ok\":false,\"stepCount\":5"))
            assertFalse(payload.contains(base64))
            assertFalse(payload.contains("ringLog"))

            println("MEASURE flag=$flag beforeChars=${before.length} afterChars=${after.length} beforeBytes=${before.toByteArray().size} afterBytes=${after.toByteArray().size}")
        }
    }

    @Test
    fun `summary opt-in 요약은 스칼라 eval 결과와 skipIf 스킵을 짧게 남긴다`() {
        val results = listOf(
            BatchPolicy.stepResult(0, "open", true, 100, mapOf("url" to "https://a.example"), null),
            BatchPolicy.stepResult(1, "eval", true, 20, mapOf("result" to "대한안경사협회"), null),
            BatchPolicy.stepResult(2, "click", true, 30, mapOf("skipped" to true, "skipIf" to "#done"), null),
            BatchPolicy.stepResult(3, "screenshot", true, 12, BatchScreenshotGate.skippedValueOf(), null),
        )
        val compact = BatchPolicy.compactSummary(results, ok = true, error = null)
        @Suppress("UNCHECKED_CAST")
        val rows = compact["steps"] as List<Map<String, Any?>>
        assertNull(rows[0]["detail"])
        assertEquals("대한안경사협회", rows[1]["detail"])
        assertEquals(true, rows[2]["skipped"])
        assertNull(rows[2]["detail"])
        assertEquals(true, rows[3]["skipped"])
        assertEquals("4/4 done", compact["summary"])
        assertNull(compact["failedStepIndex"])
    }

    @Test
    fun `긴 성공 텍스트와 큰 객체 값은 detail 없이 버린다`() {
        val longText = "가".repeat(500)
        val results = listOf(
            BatchPolicy.stepResult(0, "eval", true, 5, mapOf("result" to longText), null),
            BatchPolicy.stepResult(1, "eval", true, 5, mapOf("result" to 42), null),
            BatchPolicy.stepResult(2, "state", true, 5, mapOf("url" to "https://a", "ringLog" to emptyList<Any>()), null),
        )
        val compact = BatchPolicy.compactSummary(results, ok = true, error = null)
        val after = Json.stringify(compact)
        assertFalse(after.contains(longText))
        assertFalse(after.contains("ringLog"))
        @Suppress("UNCHECKED_CAST")
        val rows = compact["steps"] as List<Map<String, Any?>>
        assertNull(rows[0]["detail"])
        assertEquals("42", rows[1]["detail"])
        assertNull(rows[2]["detail"])
    }

    @Test
    fun `옵션 없는 batch 결과 구조는 그대로다`() {
        val results = listOf(
            BatchPolicy.stepResult(0, "open", true, 10, mapOf("url" to "https://a.example"), null),
            BatchPolicy.stepResult(1, "wait", true, 1_500, mapOf("waitedMs" to 1_500L), null),
        )
        val outcome = BatchPolicy.outcome(results)
        assertTrue(outcome.ok)
        assertNull(outcome.compactData)
        assertEquals(results, outcome.steps)
        assertEquals(
            listOf("index", "type", "ok", "durationMs", "value", "error"),
            outcome.steps[0].keys.toList(),
        )
        val body = ResultPayload.encode(batchCommand(emptyMap()), outcome, at = 2_000L)
        assertTrue(body.contains("\"cmd\":\"batch\""))
        assertTrue(body.contains("\"data\":[{\"index\":0,\"type\":\"open\""))
        assertFalse(body.contains("stepCount"))
    }

    @Test
    fun `compactData가 있으면 ResultPayload data로 요약이 실리고 batch 상태 요약은 그대로 실린다`() {
        val results = listOf(
            BatchPolicy.stepResult(0, "state", true, 10, mapOf("ringLog" to List(200) { "x".repeat(160) }), null),
        )
        val outcome = BatchPolicy.outcome(results)
        val compact = BatchPolicy.compactSummary(results, outcome.ok, outcome.error)
        val summary = mapOf("batchId" to "b1", "status" to "COMPLETED")
        val encoded = ResultPayload.encode(
            batchCommand(mapOf("compact" to true)),
            outcome.copy(summary = summary, compactData = compact),
            at = 2_000L,
        )
        assertTrue(encoded.contains("\"data\":{\"ok\":true,\"stepCount\":1,\"passedCount\":1,\"failedCount\":0,\"failedStepIndex\":null,\"summary\":\"1/1 done\""))
        assertTrue(encoded.contains("\"batch\":{\"batchId\":\"b1\",\"status\":\"COMPLETED\"}"))
        assertFalse(encoded.contains("ringLog"))
    }

    @Test
    fun `실패 스텝이 없으면 failedStepIndex는 null이고 summary는 완료 문구다`() {
        val results = List(5) { i -> BatchPolicy.stepResult(i, "wait", true, 5, mapOf("waitedMs" to 5), null) }
        val compact = BatchPolicy.compactSummary(results, ok = true, error = null)
        assertNull(compact["failedStepIndex"])
        assertEquals("5/5 done", compact["summary"])
        assertEquals(5, compact["passedCount"])
        assertEquals(0, compact["failedCount"])
    }

    // ---- 4. Before/After 측정(합성 fixture 실측 — PR 본문 수치용) ------------------

    @Test
    fun `PR-T2 Before After 측정 - 합성 fixture 실측`() {
        val ringLog = List(200) { i ->
            mapOf(
                "at" to 1_767_000_000_000L + i,
                "kind" to "POLL",
                "detail" to ("폴링 응답 대기 중 상태 기록 " + "가".repeat(140) + i),
            )
        }
        val stateValue = mapOf(
            "url" to "https://main.optic.or.kr/edu/",
            "title" to "사이버 보수교육",
            "ringLog" to ringLog,
        )
        val base64 = "D".repeat(158_004) // raw 118,502 B (486×1080 JPEG q60, 진단서 최대) → base64 158,004 chars
        val base64Small = "E".repeat(73_844) // raw 55,382 B (진단서 최소) → base64 73,844 chars
        val rawBytes = 118_502
        val rawBytesSmall = 55_382

        fun row(name: String, results: List<Map<String, Any?>>, sim: BatchSim, summaryRequested: Boolean) {
            val outcome = BatchPolicy.outcome(results)
            val compact = if (summaryRequested) BatchPolicy.compactSummary(results, outcome.ok, outcome.error) else null
            val body = ResultPayload.encode(
                batchCommand(emptyMap()),
                outcome.copy(compactData = compact),
                at = 1_000L,
            )
            val base64Chars = Regex("\"base64\":\"([^\"]*)\"").find(body)?.groupValues?.get(1)?.length ?: 0
            println(
                "MEASURE_T2 scenario=$name captures=${sim.captureCount} encodes=${sim.encodeCount} " +
                    "base64Chars=$base64Chars jsonChars=${body.length} jsonBytes=${body.toByteArray().size} " +
                    "ok=${outcome.ok}",
            )
        }

        // A. 5/5 성공 [open, wait, click, eval, state(ringLog 200)] — 옵션 미지정 vs summary
        val aSteps = listOf(
            mapOf("type" to "open", "url" to "https://main.optic.or.kr/edu/"),
            mapOf("type" to "wait", "ms" to 1_500),
            mapOf("type" to "click", "selector" to "#play"),
            mapOf("type" to "eval", "js" to "document.title"),
            mapOf("type" to "state"),
        )
        val aValues = mapOf(4 to stateValue)
        val aDefault = parseOk(mapOf("steps" to aSteps))
        val aSimDefault = BatchSim(aDefault, stepValues = aValues)
        row("A_5of5_state_default", aSimDefault.run(), aSimDefault, summaryRequested = false)
        val aSummary = parseOk(mapOf("steps" to aSteps, "summary" to true))
        val aSimSummary = BatchSim(aSummary, stepValues = aValues)
        row("A_5of5_state_summary", aSimSummary.run(), aSimSummary, summaryRequested = true)

        // B. 5/5 성공 [open, wait, click, eval, screenshot] — 미지정(항상 촬영) vs screenshotOnErrorOnly=true (+summary)
        val bSteps = listOf(
            mapOf("type" to "open", "url" to "https://main.optic.or.kr/edu/"),
            mapOf("type" to "wait", "ms" to 1_500),
            mapOf("type" to "click", "selector" to "#play"),
            mapOf("type" to "eval", "js" to "document.title"),
            mapOf("type" to "screenshot"),
        )
        val bDefault = parseOk(mapOf("steps" to bSteps))
        val bSimDefault = BatchSim(bDefault, screenshotBase64 = base64)
        row("B_5of5_shot_default", bSimDefault.run(), bSimDefault, summaryRequested = false)
        val bShotOnly = parseOk(mapOf("steps" to bSteps, "screenshotOnErrorOnly" to true, "summary" to true))
        val bSimShotOnly = BatchSim(bShotOnly, screenshotBase64 = base64)
        row("B_5of5_shot_onErrorOnly_summary", bSimShotOnly.run(), bSimShotOnly, summaryRequested = true)
        val bShotOnlyNoSummary = parseOk(mapOf("steps" to bSteps, "screenshotOnErrorOnly" to true))
        val bSimShotOnlyNoSummary = BatchSim(bShotOnlyNoSummary, screenshotBase64 = base64)
        row("B_5of5_shot_onErrorOnly_nosummary", bSimShotOnlyNoSummary.run(), bSimShotOnlyNoSummary, summaryRequested = false)
        val bSimDefaultSmall = BatchSim(bDefault, screenshotBase64 = base64Small)
        row("B_5of5_shot_default_small", bSimDefaultSmall.run(), bSimDefaultSmall, summaryRequested = false)
        val bSimShotOnlySummarySmall = BatchSim(bShotOnly, screenshotBase64 = base64Small)
        row("B_5of5_shot_onErrorOnly_summary_small", bSimShotOnlySummarySmall.run(), bSimShotOnlySummarySmall, summaryRequested = true)

        // C. 4/5 실패 [open, wait, click(실패), eval, screenshot] stopOnError=false
        val cArgs = mapOf("steps" to bSteps, "stopOnError" to false)
        val cDefault = parseOk(cArgs)
        val cSimDefault = BatchSim(cDefault, failureIndexes = setOf(2), screenshotBase64 = base64)
        row("C_4of5_shot_default", cSimDefault.run(), cSimDefault, summaryRequested = false)
        val cShotOnly = parseOk(cArgs + mapOf("screenshotOnErrorOnly" to true, "summary" to true))
        val cSimShotOnly = BatchSim(cShotOnly, failureIndexes = setOf(2), screenshotBase64 = base64)
        row("C_4of5_shot_onErrorOnly_summary", cSimShotOnly.run(), cSimShotOnly, summaryRequested = true)
        val cShotOnlyNoSummary = parseOk(cArgs + mapOf("screenshotOnErrorOnly" to true))
        val cSimShotOnlyNoSummary = BatchSim(cShotOnlyNoSummary, failureIndexes = setOf(2), screenshotBase64 = base64)
        row("C_4of5_shot_onErrorOnly_nosummary", cSimShotOnlyNoSummary.run(), cSimShotOnlyNoSummary, summaryRequested = false)

        // D. 4/5 실패인데 screenshot 스텝이 실패보다 앞 [open, screenshot, click(실패), wait, eval] → 촬영 0회
        val dSteps = listOf(
            mapOf("type" to "open", "url" to "https://main.optic.or.kr/edu/"),
            mapOf("type" to "screenshot"),
            mapOf("type" to "click", "selector" to "#play"),
            mapOf("type" to "wait", "ms" to 500),
            mapOf("type" to "eval", "js" to "document.title"),
        )
        val dRequest = parseOk(mapOf("steps" to dSteps, "stopOnError" to false, "screenshotOnErrorOnly" to true, "summary" to true))
        val dSim = BatchSim(dRequest, failureIndexes = setOf(2), screenshotBase64 = base64)
        val dResults = dSim.run()
        row("D_4of5_shot_before_failure", dResults, dSim, summaryRequested = true)

        assertEquals(0, bSimShotOnly.captureCount)
        assertEquals(1, bSimDefault.captureCount)
        assertEquals(1, cSimShotOnly.captureCount)
        assertEquals(1, cSimDefault.captureCount)
        assertEquals(0, dSim.captureCount)
        // raw 118,502 B → base64 158,004 chars · raw 55,382 B → base64 73,844 chars (×4/3, 3바이트 묶음 올림)
        assertEquals(158_004, (rawBytes + 2) / 3 * 4)
        assertEquals(73_844, (rawBytesSmall + 2) / 3 * 4)
    }
}

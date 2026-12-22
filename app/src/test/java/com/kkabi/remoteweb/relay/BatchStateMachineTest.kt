package com.kkabi.remoteweb.relay

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class BatchStateMachineTest {

    private fun machine(
        expected: Int = 3,
        autoOled: Boolean = true,
        autoOledOnErrors: Boolean = false,
    ) = BatchStateMachine(
        batchId = "batch-1",
        expectedCount = expected,
        startedAt = 1_000L,
        autoOled = autoOled,
        autoOledOnErrors = autoOledOnErrors,
    )

    @Test
    fun `Batch COMPLETE — 모든 스텝이 성공하면 검증을 거쳐 COMPLETED 이고 그때만 OLED 를 요청한다`() {
        val m = machine(expected = 3)
        assertEquals(BatchState.IDLE, m.current)
        assertTrue(m.start())
        assertEquals(BatchState.RUNNING, m.current)
        assertTrue(m.onStepCompleted())
        assertTrue(m.onStepCompleted())
        assertTrue(m.onStepCompleted())
        assertTrue(m.beginVerify())
        assertEquals(BatchState.VERIFYING, m.current)
        assertEquals(BatchState.COMPLETED, m.verify(pendingCommands = 0, lastResultConfirmed = true, now = 2_000L))
        assertFalse("검증 전에는 OLED 금지", m.isOledRequested)
        assertTrue(m.requestOled(now = 2_000L))
        assertEquals(BatchState.OLED_ON, m.current)
        val map = m.toResultMap()
        assertEquals("batch-1", map["batchId"])
        assertEquals("OLED_ON", map["status"])
        assertEquals(3, map["expectedCount"])
        assertEquals(3, map["completedCount"])
        assertEquals(0, map["failedCount"])
        assertEquals(0, map["skippedCount"])
        assertEquals(1_000L, map["startedAt"])
        assertEquals(2_000L, map["completedAt"])
        assertEquals(true, map["oledRequested"])
        assertEquals(
            listOf(
                "batchId", "status", "expectedCount", "completedCount", "failedCount",
                "skippedCount", "startedAt", "completedAt", "oledRequested",
            ),
            map.keys.toList(),
        )
    }

    @Test
    fun `Batch FAILED — 예정 수가 맞지 않거나 결과가 확인되지 않으면 FAILED 이고 OLED 를 켜지 않는다`() {
        // stopOnError로 중간에 멈춘 경우: 예정 3, 처리 1.
        val stopped = machine(expected = 3)
        stopped.start()
        stopped.onStepCompleted()
        stopped.onStepFailed()
        stopped.beginVerify()
        assertEquals(BatchState.FAILED, stopped.verify(pendingCommands = 0, lastResultConfirmed = true, now = 5_000L))
        assertFalse(stopped.requestOled(now = 5_000L))
        assertEquals(false, stopped.toResultMap()["oledRequested"])
        assertEquals("FAILED", stopped.toResultMap()["status"])

        // 모든 스텝은 셌지만 마지막 결과가 확인되지 않은 경우.
        val unconfirmed = machine(expected = 2)
        unconfirmed.start()
        unconfirmed.onStepCompleted()
        unconfirmed.onStepCompleted()
        unconfirmed.beginVerify()
        assertEquals(BatchState.FAILED, unconfirmed.verify(pendingCommands = 0, lastResultConfirmed = false, now = 6_000L))
        assertFalse(unconfirmed.requestOled(now = 6_000L))

        // pendingCommands가 남아 있으면 VERIFYING → PAUSED(자동 OLED 금지).
        val pending = machine(expected = 1)
        pending.start()
        pending.onStepCompleted()
        pending.beginVerify()
        assertEquals(BatchState.PAUSED, pending.verify(pendingCommands = 1, lastResultConfirmed = true, now = 7_000L))
        assertFalse(pending.requestOled(now = 7_000L))
        assertEquals(BatchState.FAILED, pending.fail(now = 7_100L))
        assertFalse(pending.requestOled(now = 7_100L))
    }

    @Test
    fun `Batch PAUSED — 일시 실패 재시도는 PAUSED 에서 RESUMING 을 거쳐 RUNNING 으로 돌아오고 그동안 OLED 는 없다`() {
        val m = machine(expected = 2)
        m.start()
        m.onStepCompleted()
        assertTrue(m.onStepRetryScheduled("network"))
        assertEquals(BatchState.PAUSED, m.current)
        assertEquals(1, m.pendingRetryCount)
        assertFalse("PAUSED 에서는 OLED 금지", m.requestOled(now = 3_000L))
        assertTrue(m.onRetryStarting())
        assertEquals(BatchState.RESUMING, m.current)
        assertFalse("RESUMING 에서도 OLED 금지", m.requestOled(now = 3_100L))
        assertTrue(m.onRetryStarted())
        assertEquals(BatchState.RUNNING, m.current)
        assertEquals(0, m.pendingRetryCount)
        // 재시도 성공 → 완료 검증 → COMPLETED → OLED
        assertTrue(m.onStepCompleted())
        assertTrue(m.beginVerify())
        assertEquals(BatchState.COMPLETED, m.verify(now = 4_000L))
        assertTrue(m.requestOled(now = 4_000L))
        assertEquals(BatchState.OLED_ON, m.current)
        assertEquals(true, m.toResultMap()["oledRequested"])
    }

    @Test
    fun `COMPLETED_WITH_ERRORS — 실패가 남아도 전부 처리했으면 종료로 보고 autoOledOnErrors 일 때만 OLED`() {
        fun finished(allowOnErrors: Boolean): BatchStateMachine {
            val m = machine(expected = 3, autoOledOnErrors = allowOnErrors)
            m.start()
            m.onStepCompleted()
            m.onStepSkipped()
            m.onStepFailed()
            m.beginVerify()
            assertEquals(BatchState.COMPLETED_WITH_ERRORS, m.verify(now = 2_000L))
            return m
        }

        val strict = finished(allowOnErrors = false)
        assertFalse(strict.requestOled(now = 2_000L))
        assertEquals(BatchState.COMPLETED_WITH_ERRORS, strict.current)
        assertFalse(strict.toResultMap()["oledRequested"] as Boolean)

        val permissive = finished(allowOnErrors = true)
        assertTrue(permissive.requestOled(now = 2_000L))
        assertEquals(BatchState.OLED_ON, permissive.current)
        assertEquals(true, permissive.toResultMap()["oledRequested"])
    }

    @Test
    fun `autoOled false 면 COMPLETED 여도 자동 OLED 를 요청하지 않는다`() {
        val m = machine(expected = 1, autoOled = false)
        m.start()
        m.onStepCompleted()
        m.beginVerify()
        assertEquals(BatchState.COMPLETED, m.verify(now = 2_000L))
        assertFalse(m.requestOled(now = 2_000L))
        assertEquals(BatchState.COMPLETED, m.current)
        assertEquals(false, m.toResultMap()["oledRequested"])
    }

    @Test
    fun `shouldAutoOled 조건 — 상태·검증·카운트·대기 0 을 모두 만족해야 한다`() {
        fun check(
            status: BatchState = BatchState.COMPLETED,
            expected: Int = 3,
            completed: Int = 3,
            failed: Int = 0,
            skipped: Int = 0,
            pendingCommands: Int = 0,
            pendingRetries: Int = 0,
            verified: Boolean = true,
            autoOled: Boolean = true,
            autoOledOnErrors: Boolean = false,
        ) = BatchPolicy.shouldAutoOled(
            status, expected, completed, failed, skipped, pendingCommands, pendingRetries, verified, autoOled, autoOledOnErrors,
        )

        assertTrue(check())
        assertTrue(check(status = BatchState.COMPLETED, completed = 2, skipped = 1))
        assertFalse(check(status = BatchState.FAILED))
        assertFalse(check(status = BatchState.PAUSED))
        assertFalse(check(status = BatchState.RUNNING))
        assertFalse(check(status = BatchState.VERIFYING))
        assertFalse(check(verified = false))
        assertFalse(check(pendingCommands = 1))
        assertFalse(check(pendingRetries = 1))
        assertFalse(check(expected = 3, completed = 2))
        assertFalse(check(autoOled = false))
        assertFalse(check(status = BatchState.COMPLETED_WITH_ERRORS, completed = 2, failed = 1))
        assertTrue(check(status = BatchState.COMPLETED_WITH_ERRORS, completed = 2, failed = 1, autoOledOnErrors = true))
        assertFalse(check(expected = 0, completed = 0))
    }

    @Test
    fun `verifyResults — 빠진 index·중복·이유 없는 실패를 잡아낸다`() {
        val good = listOf(
            BatchPolicy.stepResult(0, "open", true, 10, mapOf("url" to "https://a"), null),
            BatchPolicy.stepResult(1, "tap_selector", true, 20, mapOf("verified" to true), null),
            BatchPolicy.stepResult(2, "state", false, 30, null, "스텝 실패"),
        )
        assertTrue(BatchPolicy.verifyResults(good, 3).ok)

        val missing = good.take(2)
        assertFalse(BatchPolicy.verifyResults(missing, 3).ok)

        val duplicate = listOf(good[0], good[0], good[2])
        assertFalse(BatchPolicy.verifyResults(duplicate, 3).ok)

        val noReason = good.dropLast(1) + BatchPolicy.stepResult(2, "state", false, 30, null, "")
        assertFalse(BatchPolicy.verifyResults(noReason, 3).ok)

        val badIndex = listOf(
            BatchPolicy.stepResult(0, "state", true, 1, null, null),
            BatchPolicy.stepResult(0, "state", true, 1, null, null),
        )
        assertFalse(BatchPolicy.verifyResults(badIndex, 2).ok)
    }

    @Test
    fun `batch 파서 — autoOled·skipIf·retries·retryDelayMs 를 읽고 잘못된 값은 거부한다`() {
        fun command(args: Map<String, Any?>) = RelayCommand(id = "b", cmd = CommandName.BATCH, args = args)

        val parsed = BatchPolicy.parse(
            command(
                mapOf(
                    "autoOled" to false,
                    "autoOledOnErrors" to true,
                    "steps" to listOf(
                        mapOf("type" to "tap_selector", "selector" to "#pay", "skipIf" to "#done", "retries" to 2, "retryDelayMs" to 500),
                        mapOf("type" to "wait", "ms" to 0, "skipIf" to "#skip"),
                    ),
                ),
            ),
        ) as BatchParse.Ok
        assertFalse(parsed.request.autoOled)
        assertTrue(parsed.request.autoOledOnErrors)
        assertEquals("#done", parsed.request.steps[0].skipIf)
        assertEquals(2, parsed.request.steps[0].retries)
        assertEquals(500L, parsed.request.steps[0].retryDelayMs)
        assertEquals("#skip", parsed.request.steps[1].skipIf)

        // 기본값
        val defaults = BatchPolicy.parse(command(mapOf("steps" to listOf(mapOf("type" to "state"))))) as BatchParse.Ok
        assertTrue(defaults.request.autoOled)
        assertFalse(defaults.request.autoOledOnErrors)
        assertNull(defaults.request.steps[0].skipIf)
        assertEquals(0, defaults.request.steps[0].retries)
        assertEquals(BatchPolicy.DEFAULT_STEP_RETRY_DELAY_MS, defaults.request.steps[0].retryDelayMs)

        fun invalidReason(args: Map<String, Any?>): String =
            (BatchPolicy.parse(command(args)) as BatchParse.Invalid).reason

        val base = listOf(mapOf("type" to "state"))
        assertTrue(invalidReason(mapOf("steps" to base, "autoOled" to "yes")).contains("autoOled"))
        assertTrue(invalidReason(mapOf("steps" to base, "autoOledOnErrors" to 1)).contains("autoOledOnErrors"))
        assertTrue(invalidReason(mapOf("steps" to listOf(mapOf("type" to "state", "skipIf" to "")))).contains("skipIf"))
        assertTrue(invalidReason(mapOf("steps" to listOf(mapOf("type" to "state", "skipIf" to 5)))).contains("skipIf"))
        assertTrue(invalidReason(mapOf("steps" to listOf(mapOf("type" to "state", "retries" to -1)))).contains("retries"))
        assertTrue(invalidReason(mapOf("steps" to listOf(mapOf("type" to "state", "retries" to 4)))).contains("retries"))
        assertTrue(invalidReason(mapOf("steps" to listOf(mapOf("type" to "state", "retries" to 1.5)))).contains("retries"))
        assertTrue(invalidReason(mapOf("steps" to listOf(mapOf("type" to "state", "retryDelayMs" to 5_001)))).contains("retryDelayMs"))
        assertTrue(invalidReason(mapOf("steps" to listOf(mapOf("type" to "state", "retryDelayMs" to -1)))).contains("retryDelayMs"))
        assertTrue(invalidReason(mapOf("steps" to listOf(mapOf("type" to "state", "retryDelayMs" to "fast")))).contains("retryDelayMs"))
    }
}

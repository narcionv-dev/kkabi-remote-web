package com.kkabi.remoteweb.relay

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class CommandDuplicateTest {

    private val tap = RelayCommand(id = "abc123", cmd = CommandName.TAP_SELECTOR, args = mapOf("selector" to "#pay"), at = 1_000L)

    @Test
    fun `Command duplicate — 이미 성공한 commandId는 재실행 없이 기존 결과를 duplicate true로 재전송한다`() {
        var now = 1_000L
        val tracker = CommandAckTracker(clock = { now })
        assertTrue(tracker.onReceived("abc123", CommandName.TAP_SELECTOR, issuedAtMillis = 900L))
        now = 1_100L
        assertTrue(tracker.onRunning("abc123"))
        now = 1_200L
        val outcome = CommandOutcome.Success(mapOf("clicked" to true, "verified" to true))
        val finished = tracker.finishFromOutcome("abc123", outcome)!!
        assertEquals(AckState.SUCCEEDED, finished.state)
        assertEquals("executedAt 은 RUNNING 이 시작된 시각", 1_100L, finished.executedAtMillis)
        assertEquals(true, finished.resultOk)

        // 결과 본문을 기억(실제 폴러가 POST 직전에 부른다).
        val ack = finished.copy(reportedAtMillis = 1_300L)
        val original = ResultPayload.encode(tap, outcome, at = 1_300L, ack = ack)
        val stored = tracker.recordResultBody("abc123", original, ok = true, error = null)!!
        assertEquals(AckState.SUCCEEDED, stored.state)
        assertNotNull(stored.resultJson)

        // 중복 재배달: onReceived는 false(재실행 금지), terminalFor가 끝난 기록을 준다.
        assertFalse(tracker.onReceived("abc123", CommandName.TAP_SELECTOR))
        val terminal = tracker.terminalFor("abc123")
        assertNotNull(terminal)
        val duplicateBody = ResultPayload.encodeDuplicate(terminal!!, tap, at = 2_000L)
        val map = Json.parse(duplicateBody) as Map<*, *>
        assertEquals("abc123", map["id"])
        assertEquals("tap_selector", map["cmd"])
        assertEquals(true, map["ok"])
        assertEquals(true, map["duplicate"])
        assertEquals("SUCCEEDED", map["state"])
        assertEquals(true, (map["data"] as Map<*, *>)["verified"])
        // 원본에 있던 타임라인도 그대로다.
        assertEquals(1_100L, (map["executedAt"] as Number).toLong())
        for (forbidden in listOf("token", "authorization", "bearer", "cookie", "secret")) {
            assertFalse("재전송 본문에 '$forbidden' 금지: $duplicateBody", duplicateBody.lowercase().contains(forbidden))
        }
    }

    @Test
    fun `실행 중이거나 모르는 commandId는 재전송 대상이 아니다`() {
        val tracker = CommandAckTracker()
        assertNull(tracker.terminalFor("nope"))
        tracker.onReceived("r1", CommandName.CLICK)
        assertNull("RECEIVED는 끝나지 않았다", tracker.terminalFor("r1"))
        tracker.onRunning("r1")
        assertNull("RUNNING은 끝나지 않았다", tracker.terminalFor("r1"))
        tracker.onFinished("r1", AckState.TIMEOUT, "시간 초과")
        assertEquals(AckState.TIMEOUT, tracker.terminalFor("r1")!!.state)
    }

    @Test
    fun `큰 결과는 본문을 저장하지 않고 ok error state 압축 본문으로 재전송한다 — 메모리 상한 유지`() {
        val tracker = CommandAckTracker()
        tracker.onReceived("big", CommandName.SCREENSHOT)
        tracker.onRunning("big")
        tracker.finishFromOutcome("big", CommandOutcome.Success(mapOf("format" to "jpeg")))
        val huge = "x".repeat(CommandAckTracker.MAX_STORED_RESULT_CHARS + 10)
        val record = tracker.recordResultBody("big", huge, ok = true, error = null)!!
        assertNull(record.resultJson)
        assertEquals(true, record.resultOk)
        val command = RelayCommand(id = "big", cmd = CommandName.SCREENSHOT, at = 10L)
        val body = ResultPayload.encodeDuplicate(record, command, at = 20L)
        val map = Json.parse(body) as Map<*, *>
        assertEquals("big", map["id"])
        assertEquals(true, map["ok"])
        assertEquals(true, map["duplicate"])
        assertNull(map["data"])
        assertEquals("SUCCEEDED", map["state"])
        assertTrue("압축 본문은 작아야 한다", body.length < 1_000)
    }

    @Test
    fun `실패한 명령도 기존 실패 결과를 그대로 재전송한다`() {
        val tracker = CommandAckTracker()
        tracker.onReceived("f1", CommandName.OPEN)
        tracker.onRunning("f1")
        val outcome = CommandOutcome.Failure("HTML 로딩 실패")
        val record = tracker.finishFromOutcome("f1", outcome)!!
        assertEquals(false, record.resultOk)
        assertEquals("HTML 로딩 실패", record.resultError)
        val stored = tracker.recordResultBody("f1", ResultPayload.encode(RelayCommand(id = "f1", cmd = CommandName.OPEN), outcome, 5L, record), ok = false, error = outcome.error)!!
        val body = ResultPayload.encodeDuplicate(stored, RelayCommand(id = "f1", cmd = CommandName.OPEN), at = 6L)
        val map = Json.parse(body) as Map<*, *>
        assertEquals(false, map["ok"])
        assertEquals("HTML 로딩 실패", map["error"])
        assertEquals(true, map["duplicate"])
    }

    @Test
    fun `PollPlanner 중복 id Skip은 명령을 함께 실어 폴러가 기존 결과를 재전송하게 한다`() {
        val recent = RecentCommandIds()
        val body = """{"command":{"id":"dup1","cmd":"state","args":{}}}"""
        PollPlanner.plan(RelayResponse.Ok(200, body), recent)
        val second = PollPlanner.plan(RelayResponse.Ok(200, body), recent)
        assertTrue(second is PollStep.Skip)
        assertEquals("dup1", (second as PollStep.Skip).command?.id)
    }

    @Test
    fun `batch 결과 요약은 결과 본문 최상위 선택 필드 batch로 실린다 — data 배열 계약은 그대로`() {
        val steps = listOf(BatchPolicy.stepResult(0, "state", true, 5, mapOf("ok" to true), null))
        val summary = BatchStateMachine("b1", expectedCount = 1, startedAt = 100L).apply {
            start()
            onStepCompleted()
            beginVerify()
            verify(now = 200L)
            requestOled(now = 200L)
        }.toResultMap()
        val outcome = BatchPolicy.outcome(steps).copy(summary = summary)
        val body = ResultPayload.encode(RelayCommand(id = "b1", cmd = CommandName.BATCH), outcome, at = 200L)
        val map = Json.parse(body) as Map<*, *>
        assertTrue(map["data"] is List<*>)
        val batch = map["batch"] as Map<*, *>
        assertEquals("b1", batch["batchId"])
        assertEquals("OLED_ON", batch["status"])
        assertEquals(1, batch["expectedCount"])
        assertEquals(1, batch["completedCount"])
        assertEquals(true, batch["oledRequested"])

        // 요약이 없으면 기존 본문에 batch 키가 없다.
        val plain = ResultPayload.encode(
            RelayCommand(id = "b2", cmd = CommandName.BATCH),
            BatchPolicy.outcome(steps),
            at = 200L,
        )
        assertFalse((Json.parse(plain) as Map<*, *>).containsKey("batch"))
    }
}

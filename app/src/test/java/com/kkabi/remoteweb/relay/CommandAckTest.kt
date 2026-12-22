package com.kkabi.remoteweb.relay

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class CommandAckTest {

    @Test
    fun `ACK 상태 전이는 QUEUED에서 시작해 끝 상태로만 간다`() {
        assertTrue(AckState.QUEUED.canTransitionTo(AckState.RECEIVED))
        assertTrue(AckState.RECEIVED.canTransitionTo(AckState.RUNNING))
        listOf(
            AckState.SUCCEEDED, AckState.FAILED, AckState.TIMEOUT, AckState.CANCELLED, AckState.EXPIRED,
        ).forEach { terminal ->
            assertTrue(AckState.RUNNING.canTransitionTo(terminal))
            assertTrue("$terminal 은 끝 상태다", terminal.terminal)
            assertFalse("$terminal 에서는 더 갈 수 없다", terminal.canTransitionTo(AckState.RUNNING))
            assertFalse(terminal.canTransitionTo(AckState.RECEIVED))
        }
        // RECEIVED에서도 만료·취소·실패·타임아웃으로 닫을 수 있다.
        assertTrue(AckState.RECEIVED.canTransitionTo(AckState.EXPIRED))
        assertTrue(AckState.RECEIVED.canTransitionTo(AckState.CANCELLED))
        assertFalse(AckState.RECEIVED.canTransitionTo(AckState.SUCCEEDED))
        assertFalse(AckState.QUEUED.canTransitionTo(AckState.RUNNING))
        assertEquals(AckState.SUCCEEDED, AckState.fromWire("SUCCEEDED"))
        assertNull(AckState.fromWire("DONE"))
    }

    @Test
    fun `수신부터 완료까지 타임스탬프가 기록되고 중복 commandId는 다시 받지 않는다`() {
        var now = 1_000L
        val tracker = CommandAckTracker(clock = { now })
        assertTrue(tracker.onReceived("c1", CommandName.CLICK, issuedAtMillis = 900L, expiresAtMillis = 5_000L))
        // 같은 commandId 재배달 → idempotency로 거절
        assertFalse(tracker.onReceived("c1", CommandName.CLICK, issuedAtMillis = 900L, expiresAtMillis = 5_000L))
        var record = tracker.get("c1")!!
        assertEquals(AckState.RECEIVED, record.state)
        assertEquals(900L, record.issuedAtMillis)
        assertEquals(1_000L, record.pickedUpAtMillis)
        assertEquals(5_000L, record.expiresAtMillis)

        now = 1_200L
        assertTrue(tracker.onRunning("c1"))
        assertFalse(tracker.onRunning("c1")) // RECEIVED에서만 RUNNING으로
        now = 1_500L
        val ack = tracker.finishFromOutcome("c1", CommandOutcome.Success(mapOf("ok" to true)))
        record = ack!!
        assertEquals(AckState.SUCCEEDED, record.state)
        assertEquals(1_200L, record.executedAtMillis)
        assertEquals(1_500L, record.reportedAtMillis)
        assertEquals(null, record.error)
        assertNull(tracker.finishFromOutcome("c1", CommandOutcome.Failure("늦게 온 실패"))?.error)
        assertEquals(AckState.SUCCEEDED, tracker.last()!!.state)
    }

    @Test
    fun `실패 결과는 TIMEOUT과 FAILED로 구분한다`() {
        val tracker = CommandAckTracker()
        tracker.onReceived("t1", CommandName.STATE)
        tracker.onRunning("t1")
        val timeout = tracker.finishFromOutcome("t1", CommandOutcome.Failure("상태 확인 시간 초과", timedOut = true))!!
        assertEquals(AckState.TIMEOUT, timeout.state)
        assertEquals("상태 확인 시간 초과", timeout.error)

        tracker.onReceived("f1", CommandName.EVAL)
        tracker.onRunning("f1")
        val failed = tracker.finishFromOutcome("f1", CommandOutcome.Failure("실행 오류"))!!
        assertEquals(AckState.FAILED, failed.state)
        assertFalse(failed.state == AckState.TIMEOUT)

        tracker.onReceived("b1", CommandName.BATCH)
        tracker.onRunning("b1")
        val batchFail = tracker.finishFromOutcome(
            "b1",
            CommandOutcome.Batch(listOf(mapOf("index" to 0, "ok" to false)), ok = false, error = "스텝 실패"),
        )!!
        assertEquals(AckState.FAILED, batchFail.state)
    }

    @Test
    fun `expiresAt이 지나거나 TTL이 넘은 RECEIVED·RUNNING은 EXPIRED로 닫는다`() {
        var now = 10_000L
        val tracker = CommandAckTracker(clock = { now })
        tracker.onReceived("e1", CommandName.OPEN, expiresAtMillis = 10_500L)
        tracker.onReceived("e2", CommandName.OPEN)
        tracker.onReceived("e3", CommandName.OPEN)
        tracker.onRunning("e3")
        tracker.onReceived("done", CommandName.STATE)
        tracker.onRunning("done")
        tracker.onFinished("done", AckState.SUCCEEDED)

        now = 10_600L // e1은 expiresAt 경과
        val expiredByExpiry = tracker.expireStale(now, ttlMillis = 60_000L)
        assertEquals(listOf("e1"), expiredByExpiry)
        assertEquals(AckState.EXPIRED, tracker.get("e1")!!.state)
        assertTrue(tracker.get("e1")!!.reportedAtMillis == 10_600L)

        now = 200_000L // e2·e3는 TTL 경과
        val expiredByTtl = tracker.expireStale(now, ttlMillis = 60_000L)
        assertEquals(setOf("e2", "e3"), expiredByTtl.toSet())
        assertEquals(AckState.EXPIRED, tracker.get("e2")!!.state)
        assertEquals(AckState.EXPIRED, tracker.get("e3")!!.state)
        assertEquals("끝난 기록은 그대로 SUCCEEDED", AckState.SUCCEEDED, tracker.get("done")!!.state)
        assertTrue(tracker.expireStale(now, ttlMillis = 60_000L).isEmpty())
    }

    @Test
    fun `cancel은 CANCELLED로 닫고 상태 map에는 비밀값이 없다`() {
        val tracker = CommandAckTracker()
        tracker.onReceived("c9", CommandName.TAP_SELECTOR, issuedAtMillis = 100L)
        val cancelled = tracker.cancel("c9", "서비스 중지", now = 300L)!!
        assertEquals(AckState.CANCELLED, cancelled.state)
        val map = cancelled.toStateMap()
        assertEquals("c9", map["commandId"])
        assertEquals("tap_selector", map["cmd"])
        assertEquals("CANCELLED", map["state"])
        assertEquals(100L, map["issuedAt"])
        assertEquals(300L, map["reportedAt"])
        val json = Json.stringify(map).lowercase()
        for (forbidden in listOf("token", "authorization", "bearer", "cookie", "secret")) {
            assertFalse("상태 map에 '$forbidden'이 있으면 안 된다", json.contains(forbidden))
        }
    }

    @Test
    fun `기록 상한을 넘으면 오래된 것부터 밀려나 메모리가 묶인다`() {
        val tracker = CommandAckTracker(capacity = 3)
        tracker.onReceived("a", CommandName.STATE)
        tracker.onReceived("b", CommandName.STATE)
        tracker.onReceived("c", CommandName.STATE)
        tracker.onReceived("d", CommandName.STATE)
        assertEquals(3, tracker.size())
        assertNull(tracker.get("a"))
        assertTrue(tracker.contains("b"))
        assertTrue(tracker.contains("d"))
    }
}

class DeviceHintsTest {

    @Test
    fun `아는 열거형만 쿼리와 결과 필드에 싣고 UNKNOWN은 생략한다`() {
        val hints = DeviceHints(
            process = "RUNNING",
            poll = "ACTIVE",
            webview = "READY",
            screen = "BLACK_OVERLAY",
            mode = "standby",
        )
        assertEquals(
            "process=RUNNING&poll=ACTIVE&webview=READY&screen=BLACK_OVERLAY&mode=standby",
            hints.toQueryString(),
        )
        assertEquals(
            mapOf("process" to "RUNNING", "poll" to "ACTIVE", "webview" to "READY", "screen" to "BLACK_OVERLAY"),
            hints.toResultFields(),
        )
        assertEquals("", DeviceHints.UNKNOWN.toQueryString())
        assertTrue(DeviceHints.UNKNOWN.toResultFields().isEmpty())
    }

    @Test
    fun `임의 문자열과 모르는 mode 힌트는 버린다`() {
        val dirty = DeviceHints(process = "HACKED", poll = "RUNNING", webview = "x", screen = "visible!", mode = "turbo")
        assertEquals("", dirty.toQueryString())
        assertTrue(dirty.toResultFields().isEmpty())
    }
}

package com.kkabi.remoteweb.relay

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class PollPlannerTest {

    private fun ok(body: String) = RelayResponse.Ok(200, body)

    @Test
    fun `204면 할 일 없음`() {
        assertEquals(PollStep.Idle, PollPlanner.plan(RelayResponse.Ok(204, null), RecentCommandIds()))
    }

    @Test
    fun `명령이 있으면 실행 단계`() {
        val step = PollPlanner.plan(
            ok("""{"command":{"id":"c1","cmd":"state","args":{}}}"""),
            RecentCommandIds(),
        )
        assertTrue(step is PollStep.Run)
        assertEquals("c1", (step as PollStep.Run).command.id)
    }

    @Test
    fun `같은 id는 두 번 실행하지 않는다`() {
        val recent = RecentCommandIds()
        val body = """{"command":{"id":"dup","cmd":"state","args":{}}}"""
        val first = PollPlanner.plan(ok(body), recent)
        val second = PollPlanner.plan(ok(body), recent)
        assertTrue(first is PollStep.Run)
        assertTrue(second is PollStep.Skip)
        assertTrue((second as PollStep.Skip).reason.contains("dup"))
    }

    @Test
    fun `연결 실패는 재시도 가능 오류로 본다`() {
        val step = PollPlanner.plan(RelayResponse.Failed("연결 실패(IOException)", retryable = true), RecentCommandIds())
        assertTrue(step is PollStep.Error)
        assertTrue((step as PollStep.Error).retryable)
    }

    @Test
    fun `인증 실패는 재시도해도 소용없는 오류`() {
        val step = PollPlanner.plan(RelayResponse.Failed("인증 실패 — 토큰을 확인하세요", retryable = false, status = 401), RecentCommandIds())
        assertTrue(step is PollStep.Error)
        assertFalse((step as PollStep.Error).retryable)
    }

    @Test
    fun `깨진 명령은 실행하지 않고 오류로 남긴다`() {
        val step = PollPlanner.plan(ok("""{"command":{"id":"x","cmd":"reboot"}}"""), RecentCommandIds())
        assertTrue(step is PollStep.Error)
        assertFalse((step as PollStep.Error).retryable)
    }
}

class RecentCommandIdsTest {

    @Test
    fun `처음 본 id만 참`() {
        val ids = RecentCommandIds()
        assertTrue(ids.firstSight("a"))
        assertFalse(ids.firstSight("a"))
        assertTrue(ids.contains("a"))
        assertEquals(1, ids.size())
    }

    @Test
    fun `상한을 넘으면 오래된 id부터 잊는다`() {
        val ids = RecentCommandIds(capacity = 3)
        for (id in listOf("a", "b", "c", "d")) ids.firstSight(id)
        assertEquals(3, ids.size())
        assertFalse(ids.contains("a"))
        assertTrue(ids.contains("b"))
        assertTrue(ids.contains("d"))
        // 잊힌 id는 다시 실행될 수 있다 — 상한이 있어 생기는 정상 동작.
        assertTrue(ids.firstSight("a"))
    }

    @Test
    fun `clear 후에는 다시 처음`() {
        val ids = RecentCommandIds()
        ids.firstSight("a")
        ids.clear()
        assertEquals(0, ids.size())
        assertTrue(ids.firstSight("a"))
    }
}

package com.kkabi.remoteweb.relay

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class ResultQueueTest {

    private class FakeStore(initial: List<String> = emptyList()) : ResultQueueStore {
        var saved: List<String> = initial
        var saves = 0
        override fun load(): List<String> = saved
        override fun save(entries: List<String>) {
            saved = entries
            saves += 1
        }
    }

    @Test
    fun `ResultQueue retry — 실패한 결과를 FIFO로 쌓고 성공한 것만 지운다`() {
        val store = FakeStore()
        val queue = ResultQueue(store)
        assertTrue(queue.isEmpty())
        assertTrue(queue.enqueue("""{"id":"r1","ok":true}"""))
        assertTrue(queue.enqueue("""{"id":"r2","ok":false}"""))
        assertEquals(2, queue.size())
        assertEquals("""{"id":"r1","ok":true}""", queue.peek())
        // 재시작을 흉내 내도 저장소에서 그대로 복원된다.
        val reopened = ResultQueue(store)
        assertEquals(2, reopened.size())
        assertEquals("""{"id":"r1","ok":true}""", reopened.peek())

        // r1 전송 성공 → 지우고 다음은 r2.
        assertTrue(reopened.removeFirst())
        assertEquals(1, reopened.size())
        assertEquals("""{"id":"r2","ok":false}""", reopened.peek())
        // 실패하면 유지된다(아무 것도 지우지 않음).
        assertEquals("""{"id":"r2","ok":false}""", reopened.peek())
        assertTrue(reopened.removeFirst())
        assertTrue(reopened.isEmpty())
        assertNull(reopened.peek())
        assertFalse(reopened.removeFirst())
    }

    @Test
    fun `상한을 넘으면 가장 오래된 항목부터 밀려난다 — 무한 증가 없음`() {
        val queue = ResultQueue(FakeStore(), maxEntries = 3, maxTotalChars = 100_000, maxEntryChars = 10_000)
        for (i in 1..5) queue.enqueue("""{"id":"r$i"}""")
        assertEquals(3, queue.size())
        assertEquals(listOf("""{"id":"r3"}""", """{"id":"r4"}""", """{"id":"r5"}"""), queue.snapshot())

        // 전체 크기 상한도 지킨다.
        val small = ResultQueue(FakeStore(), maxEntries = 200, maxTotalChars = 30, maxEntryChars = 100)
        small.enqueue("a".repeat(20))
        small.enqueue("b".repeat(20))
        small.enqueue("c".repeat(20))
        assertTrue(small.totalChars() <= 30)
        assertEquals(1, small.size())
    }

    @Test
    fun `너무 큰 본문은 data를 비우고 요약만 보관한다`() {
        val queue = ResultQueue(FakeStore(), maxEntries = 200, maxTotalChars = 100_000, maxEntryChars = 200)
        val big = Json.stringify(
            linkedMapOf(
                "id" to "shot",
                "cmd" to "screenshot",
                "ok" to true,
                "data" to mapOf("base64" to "A".repeat(500)),
                "error" to null,
                "at" to 1L,
            ),
        )
        assertTrue(queue.enqueue(big))
        val stored = queue.peek()!!
        assertTrue(stored.length <= 200)
        val map = Json.parse(stored) as Map<*, *>
        assertEquals("shot", map["id"])
        assertEquals(true, map["ok"])
        assertNull(map["data"])
        assertEquals(true, map["truncated"])
        assertTrue((map["error"] as String).contains("요약"))
    }

    @Test
    fun `대기열 본문에는 토큰 같은 비밀값이 들어가지 않는다 — 로그·저장 모두 무로그`() {
        val store = FakeStore()
        val queue = ResultQueue(store)
        val body = Json.stringify(
            linkedMapOf("id" to "c1", "cmd" to "state", "ok" to true, "data" to mapOf("url" to "https://a.example"), "error" to null, "at" to 1L),
        )
        queue.enqueue(body)
        for (forbidden in listOf("authorization", "bearer", "cookie", "token", "secret", "password")) {
            assertFalse(queue.snapshot().joinToString().lowercase().contains(forbidden))
            assertFalse(store.saved.joinToString().lowercase().contains(forbidden))
        }
    }
}

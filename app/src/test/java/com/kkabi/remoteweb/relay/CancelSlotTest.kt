package com.kkabi.remoteweb.relay

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertTrue
import org.junit.Test
import java.util.concurrent.CountDownLatch
import java.util.concurrent.atomic.AtomicInteger

/**
 * v0.8.4 — `CancelSlot` 좁은 경합 보강 테스트.
 *
 * PR #15 검수 메모: `cancel()`이 슬롯을 맵에서 먼저 지워 `uploadFile()`의 `set{}` 등록보다
 * 취소가 먼저 오면 취소 동작이 전달되지 않았다. 이제 취소는 슬롯을 지우지 않고,
 * 등록·취소가 어떤 순서로 겹쳐도 취소 동작은 정확히 한 번 실행된다.
 */
class CancelSlotTest {

    @Test
    fun `취소가 먼저 와도 늦게 등록한 취소 동작이 즉시 실행된다`() {
        val slot = CancelSlot()
        slot.cancel()
        assertTrue(slot.isCancelled)

        var runs = 0
        slot.set { runs += 1 }
        assertEquals(1, runs)
    }

    @Test
    fun `등록 뒤 취소를 여러 번 불러도 취소 동작은 한 번만 실행된다`() {
        val slot = CancelSlot()
        var runs = 0
        slot.set { runs += 1 }
        slot.cancel()
        slot.cancel()
        assertEquals(1, runs)
    }

    @Test
    fun `취소와 등록이 동시에 겹쳐도 취소 동작은 정확히 한 번이다`() {
        repeat(200) {
            val slot = CancelSlot()
            val runs = AtomicInteger(0)
            val start = CountDownLatch(1)
            val canceller = Thread {
                start.await()
                slot.cancel()
            }
            val setter = Thread {
                start.await()
                slot.set { runs.incrementAndGet() }
            }
            canceller.start()
            setter.start()
            start.countDown()
            canceller.join()
            setter.join()
            assertEquals(1, runs.get())
        }
    }

    @Test
    fun `레지스트리의 cancel은 슬롯을 지우지 않아 늦은 등록도 받는다`() {
        val registry = CancelSlotRegistry()
        val slot = registry.register("cmd-1")
        assertNotNull(slot)
        assertTrue(registry.cancel("cmd-1"))
        // cancel 뒤에도 맵에 남아 있다 — 메인 스레드의 늦은 set{}이 이 슬롯을 찾을 수 있다.
        assertEquals(1, registry.size())

        var runs = 0
        registry.slot("cmd-1")?.set { runs += 1 }
        assertEquals(1, runs)

        registry.remove("cmd-1")
        assertEquals(0, registry.size())
        assertFalse(registry.cancel("cmd-1"))
    }

    @Test
    fun `없는 commandId 취소는 false를 돌려준다`() {
        val registry = CancelSlotRegistry()
        assertFalse(registry.cancel("missing"))
    }
}

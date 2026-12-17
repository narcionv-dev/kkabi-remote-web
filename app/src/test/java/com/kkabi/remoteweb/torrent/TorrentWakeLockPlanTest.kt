package com.kkabi.remoteweb.torrent

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * 토렌트 전용 WakeLock 정책 검증(설계 §6.3) — 활성 작업이 있을 때만 락을 유지하고,
 * 완료·일시정지로 활성 수가 0이 되면 즉시 해제하며, `sleep`은 토렌트를 멈추지 않는다.
 */
class TorrentWakeLockPlanTest {

    @Test
    fun `활성 작업이 있을 때만 락을 잡는다`() {
        assertTrue(TorrentWakeLockPlan.shouldHold(1))
        assertTrue(TorrentWakeLockPlan.shouldHold(3))
        assertFalse(TorrentWakeLockPlan.shouldHold(0))
        assertFalse(TorrentWakeLockPlan.shouldHold(-1))
        assertEquals(TorrentWakeLockAction.ACQUIRE, TorrentWakeLockPlan.action(activeCount = 1, held = false))
        assertEquals(TorrentWakeLockAction.NONE, TorrentWakeLockPlan.action(activeCount = 1, held = true))
    }

    @Test
    fun `완료·일시정지·제거로 활성 수가 0이 되면 즉시 해제한다`() {
        assertEquals(TorrentWakeLockAction.RELEASE, TorrentWakeLockPlan.action(activeCount = 0, held = true))
        assertEquals(TorrentWakeLockAction.NONE, TorrentWakeLockPlan.action(activeCount = 0, held = false))
    }

    @Test
    fun `1초 tick에서는 활성인데 락이 풀렸을 때만 다시 잡는다`() {
        assertTrue(TorrentWakeLockPlan.shouldRenew(activeCount = 2, held = false))
        assertFalse(TorrentWakeLockPlan.shouldRenew(activeCount = 2, held = true))
        assertFalse(TorrentWakeLockPlan.shouldRenew(activeCount = 0, held = false))
    }

    @Test
    fun `활성 수는 metadata와 downloading만 센다`() {
        val tasks = listOf(
            TorrentTask("aaaaaaaaaaaa", "a", TorrentState.METADATA),
            TorrentTask("bbbbbbbbbbbb", "b", TorrentState.DOWNLOADING),
            TorrentTask("cccccccccccc", "c", TorrentState.PAUSED),
            TorrentTask("dddddddddddd", "d", TorrentState.COMPLETED),
            TorrentTask("eeeeeeeeeeee", "e", TorrentState.ERROR),
            TorrentTask("ffffffffffff", "f", TorrentState.INTERRUPTED),
            TorrentTask("111111111111", "g", TorrentState.QUEUED),
        )
        assertEquals(2, TorrentWakeLockPlan.activeCountOf(tasks))
        assertEquals(0, TorrentWakeLockPlan.activeCountOf(emptyList()))
    }

    @Test
    fun `sleep은 토렌트 다운로드를 멈추지 않는다`() {
        assertFalse(TorrentWakeLockPlan.sleepPausesTorrents())
    }
}

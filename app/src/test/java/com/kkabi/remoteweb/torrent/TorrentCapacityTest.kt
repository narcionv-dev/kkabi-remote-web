package com.kkabi.remoteweb.torrent

import com.kkabi.remoteweb.torrent.TorrentPolicy.CapacityDecision
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class TorrentCapacityTest {

    private val gib = 1024L * 1024 * 1024
    private var seq = 0

    private fun task(state: TorrentState): TorrentTask {
        seq += 1
        val id = seq.toString(16).padStart(12, '0')
        return TorrentTask(id = id, name = "t$seq", state = state)
    }

    private fun rejectReason(decision: CapacityDecision): String {
        assertTrue("거부되어야 한다: $decision", decision is CapacityDecision.Reject)
        return (decision as CapacityDecision.Reject).reason
    }

    @Test
    fun `동시 활성 3개를 넘으면 추가를 거부한다`() {
        val tasks = listOf(
            task(TorrentState.DOWNLOADING),
            task(TorrentState.DOWNLOADING),
            task(TorrentState.METADATA),
        )
        val decision = TorrentPolicy.evaluateAdd(tasks, wifiOnly = true, wifiConnected = true, freeSpaceBytes = 10 * gib)
        assertTrue(rejectReason(decision).contains("동시 다운로드 3개"))
    }

    @Test
    fun `일시정지·완료·오류·대기 작업은 활성 수에 세지 않는다`() {
        val tasks = listOf(
            task(TorrentState.PAUSED),
            task(TorrentState.COMPLETED),
            task(TorrentState.ERROR),
            task(TorrentState.INTERRUPTED),
            task(TorrentState.QUEUED),
            task(TorrentState.DOWNLOADING),
            task(TorrentState.METADATA),
        )
        assertEquals(
            CapacityDecision.Allow,
            TorrentPolicy.evaluateAdd(tasks, wifiOnly = true, wifiConnected = true, freeSpaceBytes = 10 * gib),
        )
    }

    @Test
    fun `전체 작업 10개를 넘으면 추가를 거부한다`() {
        val tasks = (1..10).map { task(if (it <= 2) TorrentState.DOWNLOADING else TorrentState.COMPLETED) }
        val decision = TorrentPolicy.evaluateAdd(tasks, wifiOnly = false, wifiConnected = false, freeSpaceBytes = 10 * gib)
        assertTrue(rejectReason(decision).contains("최대 10개"))
    }

    @Test
    fun `여유 공간이 1GiB보다 적으면 추가를 거부한다`() {
        val below = rejectReason(TorrentPolicy.evaluateAdd(emptyList(), false, false, TorrentLimits.MIN_FREE_BYTES - 1))
        assertTrue(below.contains("여유 공간"))
        assertEquals(
            CapacityDecision.Allow,
            TorrentPolicy.evaluateAdd(emptyList(), false, false, TorrentLimits.MIN_FREE_BYTES),
        )
    }

    @Test
    fun `Wi-Fi 전용인데 연결이 없으면 거부하고 설정이 꺼져 있으면 허용한다`() {
        val rejected = rejectReason(TorrentPolicy.evaluateAdd(emptyList(), wifiOnly = true, wifiConnected = false, freeSpaceBytes = 10 * gib))
        assertTrue(rejected.contains("Wi‑Fi"))
        assertEquals(
            CapacityDecision.Allow,
            TorrentPolicy.evaluateAdd(emptyList(), wifiOnly = true, wifiConnected = true, freeSpaceBytes = 10 * gib),
        )
        assertEquals(
            CapacityDecision.Allow,
            TorrentPolicy.evaluateAdd(emptyList(), wifiOnly = false, wifiConnected = false, freeSpaceBytes = 10 * gib),
        )
        assertTrue(TorrentPolicy.shouldAutoPauseOnWifiLoss(wifiOnly = true, wifiConnected = false))
        assertFalse(TorrentPolicy.shouldAutoPauseOnWifiLoss(wifiOnly = false, wifiConnected = false))
        assertTrue(TorrentPolicy.isLowSpace(TorrentLimits.MIN_FREE_BYTES - 1))
        assertFalse(TorrentPolicy.isLowSpace(TorrentLimits.MIN_FREE_BYTES))
        assertNull(TorrentPolicy.networkRejection(wifiOnly = false, wifiConnected = false))
    }

    @Test
    fun `작업당 4GiB와 전체 8GiB 상한을 넘으면 거부한다`() {
        val perTask = rejectReason(TorrentPolicy.evaluateSize(0L, 4 * gib + 1, freeSpaceBytes = 20 * gib))
        assertTrue(perTask.contains("최대 크기"))
        val total = rejectReason(TorrentPolicy.evaluateSize(existingReservedBytes = 6 * gib, newBytes = 3 * gib, freeSpaceBytes = 20 * gib))
        assertTrue(total.contains("전체 저장 상한"))
        assertEquals(
            CapacityDecision.Allow,
            TorrentPolicy.evaluateSize(0L, 4 * gib, freeSpaceBytes = 10 * gib),
        )
    }

    @Test
    fun `여유 공간은 새 크기의 1_10배에 현재 예약분을 더해 확인한다`() {
        val newBytes = 1 * gib
        // 1GiB × 1.10 = 1.1GiB
        val exactFree = kotlin.math.ceil(newBytes * 1.10).toLong()
        assertEquals(CapacityDecision.Allow, TorrentPolicy.evaluateSize(0L, newBytes, exactFree))
        val justShort = rejectReason(TorrentPolicy.evaluateSize(0L, newBytes, exactFree - 1))
        assertTrue(justShort.contains("여유 공간"))
        // 예약분 2GiB가 있으면 2GiB + 1.1GiB가 필요하다.
        assertEquals(
            CapacityDecision.Allow,
            TorrentPolicy.evaluateSize(2 * gib, newBytes, 2 * gib + exactFree),
        )
        assertTrue(
            TorrentPolicy.evaluateSize(2 * gib, newBytes, 2 * gib + exactFree - 1) is CapacityDecision.Reject,
        )
        assertTrue(TorrentPolicy.evaluateSize(0L, 0L, 10 * gib) is CapacityDecision.Reject)
    }

    @Test
    fun `기본 정책값은 확정안 그대로다`() {
        assertEquals(3, TorrentLimits.MAX_ACTIVE_TASKS)
        assertEquals(10, TorrentLimits.MAX_TASKS)
        assertEquals(8 * gib, TorrentLimits.TOTAL_LIMIT_BYTES)
        assertEquals(4 * gib, TorrentLimits.PER_TASK_MAX_BYTES)
        assertEquals(1 * gib, TorrentLimits.MIN_FREE_BYTES)
        assertEquals(16 * 1024, TorrentLimits.UPLOAD_LIMIT_BPS)
        assertEquals(2 * 1024 * 1024, TorrentLimits.MAX_TORRENT_FILE_BYTES)
        assertTrue(TorrentLimits.WIFI_ONLY_DEFAULT)
        assertFalse(TorrentLimits.SEEDING_ENABLED_DEFAULT)
        assertEquals(1.10, TorrentLimits.FREE_SPACE_MARGIN, 0.0001)
    }
}

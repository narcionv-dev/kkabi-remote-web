package com.kkabi.remoteweb.state

import java.time.ZoneId
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class RecentCommandTimelineTest {

    private val zone = ZoneId.of("Asia/Seoul")
    private val base = 1_800_000_000_000L

    private fun entry(at: Long, kind: RingLogKind, detail: String) = RingLogEntry(at, kind, detail)

    @Test
    fun `실행 시작과 결과가 한 줄로 합쳐진다`() {
        val entries = listOf(
            entry(base, RingLogKind.COMMAND_PICKUP, "open id=abc"),
            entry(base + 1_000, RingLogKind.RESULT_SUCCESS, "open ok=true http=201"),
        )
        val items = RecentCommandTimeline.build(entries, limit = 5)
        assertEquals(1, items.size)
        assertEquals("페이지 열기", items[0].commandLabel)
        assertEquals(RecentCommandStatus.SUCCESS, items[0].status)
        assertEquals(base, items[0].atMillis)
    }

    @Test
    fun `ok=false 결과는 실패로 보인다`() {
        val entries = listOf(
            entry(base, RingLogKind.COMMAND_PICKUP, "click id=abc"),
            entry(base + 10, RingLogKind.RESULT_SUCCESS, "click ok=false http=201"),
        )
        assertEquals(RecentCommandStatus.FAILED, RecentCommandTimeline.build(entries)[0].status)
    }

    @Test
    fun `보고 실패와 전송 대기를 구분한다`() {
        val entries = listOf(
            entry(base, RingLogKind.COMMAND_PICKUP, "state id=a"),
            entry(base + 10, RingLogKind.RESULT_FAILED, "state: 인증 실패 — 토큰을 확인하세요"),
            entry(base + 20, RingLogKind.COMMAND_PICKUP, "wake id=b"),
            entry(base + 30, RingLogKind.RESULT_QUEUED, "wake queued=1 added=true"),
        )
        val items = RecentCommandTimeline.build(entries)
        assertEquals(2, items.size)
        // 최신이 앞
        assertEquals("깨우기", items[0].commandLabel)
        assertEquals(RecentCommandStatus.QUEUED, items[0].status)
        assertEquals("상태 확인", items[1].commandLabel)
        assertEquals(RecentCommandStatus.REPORT_FAILED, items[1].status)
    }

    @Test
    fun `최대 5줄만 남기고 최신이 먼저다`() {
        val entries = mutableListOf<RingLogEntry>()
        for (i in 1..7) {
            entries += entry(base + i * 1_000L, RingLogKind.COMMAND_PICKUP, "state id=s$i")
            entries += entry(base + i * 1_000L + 500, RingLogKind.RESULT_SUCCESS, "state ok=true http=201")
        }
        val items = RecentCommandTimeline.build(entries, limit = 5)
        assertEquals(5, items.size)
        assertEquals(base + 7_000L, items.first().atMillis)
        assertEquals(base + 3_000L, items.last().atMillis)
    }

    @Test
    fun `줄 한줄은 시각 · 명령명 · 결과 상태 형식이다`() {
        val entries = listOf(
            entry(base, RingLogKind.COMMAND_PICKUP, "state id=abc"),
            entry(base + 1_000, RingLogKind.RESULT_SUCCESS, "state ok=true http=200"),
        )
        val line = RecentCommandTimeline.text(entries, zone)
        assertTrue(Regex("^\\d{2}:\\d{2}:\\d{2} · 상태 확인 · 성공$").matches(line))
    }

    @Test
    fun `기록이 없으면 최근 명령 없음`() {
        assertEquals("최근 명령 없음", RecentCommandTimeline.text(emptyList(), zone))
        assertEquals(0, RecentCommandTimeline.build(listOf(entry(base, RingLogKind.POLL, "poll OK"))).size)
    }

    @Test
    fun `민감한 detail 값은 타임라인에 나가지 않는다`() {
        val secret = "Bearer super-secret-token-123456"
        val entries = listOf(
            entry(base, RingLogKind.COMMAND_PICKUP, "type id=${secret}"),
            entry(base + 10, RingLogKind.RESULT_FAILED, "type: Authorization: Bearer tok_abcdef password=hunter2"),
            entry(base + 20, RingLogKind.COMMAND_PICKUP, "unknown_cmd id=${secret}"),
            entry(base + 30, RingLogKind.RESULT_SUCCESS, "unknown_cmd ok=false http=200"),
        )
        val text = RecentCommandTimeline.text(entries, zone)
        assertFalse(text.contains("super-secret-token"))
        assertFalse(text.contains("tok_abcdef"))
        assertFalse(text.contains("hunter2"))
        assertFalse(text.contains("Bearer"))
        // 모르는 명령 이름은 '명령'으로 바뀐다
        assertTrue(text.contains(" · 명령 · "))
    }

    @Test
    fun `결과만 남은 경우에도 결과 줄을 만든다`() {
        val entries = listOf(entry(base, RingLogKind.RESULT_SUCCESS, "wake ok=true http=201"))
        val items = RecentCommandTimeline.build(entries)
        assertEquals(1, items.size)
        assertEquals("깨우기", items[0].commandLabel)
        assertEquals(RecentCommandStatus.SUCCESS, items[0].status)
    }

    @Test
    fun `같은 명령이 연달아 오면 각각의 결과를 자기 자리에 붙인다`() {
        val entries = listOf(
            entry(base, RingLogKind.COMMAND_PICKUP, "state id=a"),
            entry(base + 1, RingLogKind.COMMAND_PICKUP, "state id=b"),
            entry(base + 2, RingLogKind.RESULT_SUCCESS, "state ok=true http=200"),
            entry(base + 3, RingLogKind.RESULT_SUCCESS, "state ok=false http=200"),
        )
        val items = RecentCommandTimeline.build(entries)
        assertEquals(2, items.size)
        assertEquals(RecentCommandStatus.FAILED, items[0].status)
        assertEquals(RecentCommandStatus.SUCCESS, items[1].status)
    }
}

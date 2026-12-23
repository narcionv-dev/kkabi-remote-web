package com.kkabi.remoteweb.state

import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test

/** 상단 요약(배지 옆 칩 · 폴링 · 마지막 명령) 문구와 상대 시각. */
class StatusTextUiTest {

    private val zone = java.time.ZoneId.of("Asia/Seoul")
    private val now = 1_800_000_000_000L

    @Test
    fun `상태 칩은 릴레이·화면·모드를 한 줄로 보여 준다`() {
        assertEquals(
            "릴레이 연결됨 · 화면 유지 · 활성(0.75~7초)",
            StatusText.stateChips(RemoteSnapshot(relayConfigured = true)),
        )
        assertEquals(
            "릴레이 미설정 · 화면 꺼짐 방지 OFF · 절전(30초)",
            StatusText.stateChips(
                RemoteSnapshot(relayConfigured = false, screenAwake = false, mode = RemoteMode.STANDBY),
            ),
        )
    }

    @Test
    fun `일시정지 중에는 폴링 줄이 일시정지됨을 알린다`() {
        val snapshot = RemoteSnapshot(relayConfigured = true, paused = true)
        assertEquals("폴링 · 일시정지됨(명령 수행 안 함)", StatusText.pollSummary(snapshot, zone))
        assertTrue(StatusText.pollLine(snapshot, zone).contains("일시정지됨"))
    }

    @Test
    fun `폴링 요약은 기록이 없을 때 안내로 바뀐다`() {
        assertEquals("폴링 · 릴레이 미설정", StatusText.pollSummary(RemoteSnapshot(), zone))
        assertEquals(
            "폴링 · 아직 기록 없음",
            StatusText.pollSummary(RemoteSnapshot(relayConfigured = true), zone),
        )
        val report = PollReport(phase = PollPhase.IDLE, lastPollAtMillis = now - 1_000L, nextDelayMillis = 3_000L)
        val line = StatusText.pollSummary(RemoteSnapshot(relayConfigured = true, poll = report), zone)
        assertTrue(line.startsWith("폴링 정상"))
    }

    @Test
    fun `폴링 요약은 오류를 숨기지 않는다`() {
        val report = PollReport(
            phase = PollPhase.ERROR,
            consecutiveFailures = 3,
            lastHttpStatus = 500,
            nextDelayMillis = 12_000L,
        )
        val line = StatusText.pollSummary(RemoteSnapshot(relayConfigured = true, poll = report), zone)
        assertTrue(line.contains("오류"))
        assertTrue(line.contains("HTTP 500"))
    }

    @Test
    fun `마지막 명령 줄에 얼마나 지났는지 함께 보인다`() {
        val snapshot = RemoteSnapshot(lastCommand = "페이지 열림", lastCommandAtMillis = now - 3 * 60_000L)
        assertEquals("마지막 명령 · 페이지 열림 · 3분 전", StatusText.commandSummary(snapshot, now))
    }

    @Test
    fun `명령 기록이 없으면 시각을 붙이지 않는다`() {
        assertEquals("마지막 명령 · 없음", StatusText.commandSummary(RemoteSnapshot(), now))
        assertEquals(
            "마지막 명령 · 페이지 열림",
            StatusText.commandSummary(RemoteSnapshot(lastCommand = "페이지 열림"), now),
        )
    }

    @Test
    fun `상대 시각은 구간별로 다르다`() {
        assertEquals("", StatusText.relativeTime(0L, now))
        assertEquals("방금", StatusText.relativeTime(now - 5_000L, now))
        assertEquals("3분 전", StatusText.relativeTime(now - 3 * 60_000L, now))
        assertEquals("2시간 전", StatusText.relativeTime(now - 2 * 3_600_000L, now))
        assertEquals("1일 전", StatusText.relativeTime(now - 30 * 3_600_000L, now))
    }

    @Test
    fun `시계가 뒤로 가도 음수가 되지 않는다`() {
        assertEquals("방금", StatusText.relativeTime(now + 60_000L, now))
    }
}

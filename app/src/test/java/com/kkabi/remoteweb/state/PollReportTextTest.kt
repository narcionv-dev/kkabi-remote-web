package com.kkabi.remoteweb.state

import java.time.ZoneOffset
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class PollReportTextTest {

    private val utc = ZoneOffset.UTC

    @Test
    fun `시각은 시분초로 표시한다`() {
        assertEquals("00:00:01", PollReportText.clock(1_000L, utc))
        assertEquals("07:13:20", PollReportText.clock(1_700_000_000_000L, ZoneOffset.ofHours(9)))
    }

    @Test
    fun `정상 대기는 최근 확인 시각과 다음 확인 간격을 보여 준다`() {
        val report = PollReport(
            phase = PollPhase.IDLE,
            lastPollAtMillis = 1_000L,
            lastHttpStatus = 204,
            nextDelayMillis = 3_000L,
        )
        assertEquals("폴링: 정상 대기 · 최근 00:00:01 · 3초 뒤 확인", PollReportText.line(report, utc))
    }

    @Test
    fun `명령 실행 중에는 명령 이름을 보여 준다`() {
        val report = PollReport(
            phase = PollPhase.EXECUTING,
            lastPollAtMillis = 1_000L,
            lastHttpStatus = 200,
            commandLabel = "상태 확인",
        )
        assertEquals("폴링: 상태 확인 실행 중 · 최근 00:00:01", PollReportText.line(report, utc))
    }

    @Test
    fun `오류는 사유·연속 횟수·HTTP 코드·다음 재시도를 함께 보여 준다`() {
        val report = PollReport(
            phase = PollPhase.ERROR,
            lastPollAtMillis = 1_000L,
            consecutiveFailures = 3,
            lastHttpStatus = 500,
            nextDelayMillis = 12_000L,
            reason = "릴레이 오류(500)",
        )
        assertEquals(
            "폴링: 오류 · 릴레이 오류(500) · 3회 연속 · HTTP 500 · 최근 00:00:01 · 12초 뒤 재시도",
            PollReportText.line(report, utc),
        )
    }

    @Test
    fun `응답을 못 받은 실패에는 HTTP 코드를 넣지 않는다`() {
        val report = PollReport(
            phase = PollPhase.ERROR,
            lastPollAtMillis = 1_000L,
            consecutiveFailures = 2,
            lastHttpStatus = 0,
            nextDelayMillis = 6_000L,
            reason = "연결 실패(ConnectException)",
        )
        val line = PollReportText.line(report, utc)
        assertTrue(line.contains("2회 연속"))
        assertFalse(line.contains("HTTP"))
        assertTrue(line.contains("6초 뒤 재시도"))
    }

    @Test
    fun `설정 전과 중지 상태는 짧은 문구로 끝낸다`() {
        assertEquals(
            "폴링: 릴레이 미설정",
            PollReportText.line(PollReport(PollPhase.NOT_CONFIGURED), utc),
        )
        assertEquals("폴링: 중지됨", PollReportText.line(PollReport(PollPhase.STOPPED), utc))
    }

    @Test
    fun `알림용 짧은 줄에는 필요한 것만 넣는다`() {
        val idle = PollReport(PollPhase.IDLE, lastPollAtMillis = 1_000L, nextDelayMillis = 3_000L)
        assertEquals("폴링 정상 · 최근 00:00:01", PollReportText.compact(idle, utc))

        val executing = PollReport(PollPhase.EXECUTING, lastPollAtMillis = 1_000L, commandLabel = "페이지 열기")
        assertEquals("폴링 페이지 열기 실행 중", PollReportText.compact(executing, utc))

        val error = PollReport(
            phase = PollPhase.ERROR,
            consecutiveFailures = 3,
            lastHttpStatus = 500,
            nextDelayMillis = 12_000L,
            reason = "릴레이 오류(500)",
        )
        assertEquals("폴링 오류 3회(HTTP 500) · 12초 뒤 재시도", PollReportText.compact(error, utc))
    }

    @Test
    fun `알림에는 설정 전·중지 상태를 넣지 않는다`() {
        assertNull(PollReportText.compact(PollReport(PollPhase.NOT_CONFIGURED), utc))
        assertNull(PollReportText.compact(PollReport(PollPhase.STOPPED), utc))
    }

    @Test
    fun `알림 본문에 폴링 상태가 한 줄 붙는다`() {
        val snapshot = RemoteSnapshot(
            phase = ServicePhase.RUNNING,
            url = "https://vod.optic.or.kr/play",
            playback = PlaybackStatus(65.0, 600.0, false, 4),
            poll = PollReport(PollPhase.IDLE, lastPollAtMillis = 1_000L, nextDelayMillis = 3_000L),
        )
        assertEquals(
            "재생 중 · 01:05 / 10:00 · https://vod.optic.or.kr/play\n폴링 정상 · 최근 00:00:01",
            StatusText.notificationBody(snapshot, utc),
        )
    }

    @Test
    fun `폴링 기록이 없으면 알림 본문은 예전 그대로다`() {
        assertEquals("재생 정보 없음 · 주소 없음", StatusText.notificationBody(RemoteSnapshot(), utc))
    }

    @Test
    fun `화면 폴링 줄은 설정 여부에 따라 안내가 다르다`() {
        assertEquals("폴링: 릴레이 미설정", StatusText.pollLine(RemoteSnapshot(), utc))
        assertEquals(
            "폴링: 아직 기록 없음(시작하면 3초마다 확인)",
            StatusText.pollLine(
                RemoteSnapshot(relayUrl = "https://relay.example.workers.dev", relayConfigured = true),
                utc,
            ),
        )
        assertEquals(
            "폴링: 정상 대기 · 최근 00:00:01 · 3초 뒤 확인",
            StatusText.pollLine(
                RemoteSnapshot(poll = PollReport(PollPhase.IDLE, 1_000L, 0, 204, 3_000L)),
                utc,
            ),
        )
    }

    @Test
    fun `폴링 상세에는 토큰이 들어가지 않는다`() {
        val report = PollReport(PollPhase.ERROR, 1_000L, 1, 401, 3_000L, reason = "인증 실패 — 토큰을 확인하세요")
        val text = PollReportText.line(report, utc) + PollReportText.compact(report, utc)
        assertFalse(text.contains("Bearer"))
        assertFalse(text.contains("Authorization"))
    }
}

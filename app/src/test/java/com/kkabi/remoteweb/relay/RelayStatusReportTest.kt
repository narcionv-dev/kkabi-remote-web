package com.kkabi.remoteweb.relay

import com.kkabi.remoteweb.state.PollPhase
import org.junit.Assert.assertEquals
import org.junit.Test

class RelayStatusReportTest {

    @Test
    fun `설정 전과 중지 상태는 그대로 옮긴다`() {
        assertEquals(PollPhase.NOT_CONFIGURED, RelayStatus.NotConfigured.report.phase)
        assertEquals(PollPhase.STOPPED, RelayStatus.Stopped.report.phase)
    }

    @Test
    fun `정상 대기는 최근 시각·HTTP 코드·다음 간격을 들고 간다`() {
        val report = RelayStatus.Idle(atMillis = 1_000L, httpStatus = 204, nextDelayMillis = 3_000L).report
        assertEquals(PollPhase.IDLE, report.phase)
        assertEquals(1_000L, report.lastPollAtMillis)
        assertEquals(204, report.lastHttpStatus)
        assertEquals(3_000L, report.nextDelayMillis)
        assertEquals(0, report.consecutiveFailures)
    }

    @Test
    fun `명령 실행은 명령 이름을 남긴다`() {
        val report = RelayStatus.Executing(CommandName.STATE, atMillis = 1_000L, httpStatus = 200).report
        assertEquals(PollPhase.EXECUTING, report.phase)
        assertEquals("상태 확인", report.commandLabel)
        assertEquals(200, report.lastHttpStatus)
    }

    @Test
    fun `오류는 연속 횟수·HTTP 코드·재시도 간격·사유를 남긴다`() {
        val report = RelayStatus.Error(
            reason = "릴레이 오류(500)",
            atMillis = 1_000L,
            failures = 3,
            httpStatus = 500,
            nextDelayMillis = 12_000L,
        ).report
        assertEquals(PollPhase.ERROR, report.phase)
        assertEquals(3, report.consecutiveFailures)
        assertEquals(500, report.lastHttpStatus)
        assertEquals(12_000L, report.nextDelayMillis)
        assertEquals("릴레이 오류(500)", report.reason)
        assertEquals(1_000L, report.lastPollAtMillis)
    }

    @Test
    fun `한 줄 요약 문구는 예전과 같다`() {
        assertEquals("설정 필요", RelayStatus.NotConfigured.label)
        assertEquals("대기 중", RelayStatus.Idle(1L).label)
        assertEquals("페이지 열기 실행", RelayStatus.Executing(CommandName.OPEN).label)
        assertEquals("오류: 연결 실패", RelayStatus.Error("연결 실패").label)
        assertEquals("중지됨", RelayStatus.Stopped.label)
    }

    @Test
    fun `상태 객체에 토큰이 들어가지 않는다`() {
        val status = RelayStatus.Error("인증 실패 — 토큰을 확인하세요", 1L, 1, 401, 3_000L)
        val text = status.label + status.report.toString()
        assertEquals(false, text.contains("Bearer"))
        assertEquals(false, text.contains("Authorization"))
    }
}

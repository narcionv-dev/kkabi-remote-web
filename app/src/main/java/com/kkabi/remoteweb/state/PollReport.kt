package com.kkabi.remoteweb.state

import java.time.Instant
import java.time.ZoneId
import java.time.format.DateTimeFormatter

/** 폴링이 지금 어떤 상태인지. 화면·알림 문구가 이 값을 따른다. */
enum class PollPhase {
    /** 릴레이 URL·토큰이 없어 폴링하지 않는다. */
    NOT_CONFIGURED,

    /** 정상 대기(대기 명령 없음). */
    IDLE,

    /** 명령 실행 중. */
    EXECUTING,

    /** 실패(연결·인증·HTTP·응답 형식). */
    ERROR,

    /** 서비스가 멈춰 폴링이 끝났다. */
    STOPPED,
}

/**
 * 폴링 상태 상세. 화면과 ForegroundService 알림에 "연결됐는지/언제 확인했는지"를 보여 주기 위한 값.
 *
 * **토큰·Authorization 헤더·민감 URL은 여기에 담지 않는다.** 시각·횟수·HTTP 코드·재시도 간격만 둔다.
 */
data class PollReport(
    val phase: PollPhase = PollPhase.NOT_CONFIGURED,
    /** 마지막으로 폴링이 끝난 시각(epoch ms). 0이면 아직 기록 없음. */
    val lastPollAtMillis: Long = 0L,
    /** 연속 실패 횟수(성공하면 0). */
    val consecutiveFailures: Int = 0,
    /** 마지막 HTTP 상태 코드. 0이면 응답을 받지 못했다(연결 실패 등). */
    val lastHttpStatus: Int = 0,
    /** 다음 확인까지 기다리는 시간(ms). 0이면 대기 없음. */
    val nextDelayMillis: Long = 0L,
    /** 실행 중인 명령 이름(예: `상태 확인`). */
    val commandLabel: String = "",
    /** 실패 사유 한 줄(토큰은 들어가지 않는다). */
    val reason: String = "",
)

/**
 * 폴링 상태를 화면·알림 문구로 바꾼다.
 *
 * - 화면: [line] — 최근 확인 시각·연속 실패·HTTP 코드·다음 재시도 간격을 모두 보여 준다.
 * - 알림: [compact] — 좁은 본문에 필요한 것만 짧게.
 *
 * 시각은 기기 시간대([zone])로 `HH:mm:ss` 형식이다. 테스트에서 시간대를 고정해 검증한다.
 */
object PollReportText {

    private val CLOCK = DateTimeFormatter.ofPattern("HH:mm:ss")

    fun clock(millis: Long, zone: ZoneId = ZoneId.systemDefault()): String =
        CLOCK.format(Instant.ofEpochMilli(millis).atZone(zone))

    /** 화면 상태 카드의 폴링 줄. 예: `폴링: 정상 대기 · 최근 13:12:33 · 7초 뒤 확인` */
    fun line(report: PollReport, zone: ZoneId = ZoneId.systemDefault()): String {
        val prefix = "폴링: "
        return when (report.phase) {
            PollPhase.NOT_CONFIGURED -> prefix + "릴레이 미설정"
            PollPhase.STOPPED -> prefix + "중지됨"
            PollPhase.IDLE -> prefix + listOfNotNull(
                "정상 대기",
                "최근 " + lastSeen(report, zone),
                secondsLabel(report.nextDelayMillis)?.let { "$it 뒤 확인" },
            ).joinToString(" · ")

            PollPhase.EXECUTING -> prefix + listOfNotNull(
                (report.commandLabel.ifBlank { "명령" }) + " 실행 중",
                "최근 " + lastSeen(report, zone),
            ).joinToString(" · ")

            PollPhase.ERROR -> prefix + listOfNotNull(
                "오류",
                report.reason.trim().takeIf { it.isNotEmpty() },
                "${report.consecutiveFailures.coerceAtLeast(1)}회 연속",
                report.lastHttpStatus.takeIf { it > 0 }?.let { "HTTP $it" },
                "최근 " + lastSeen(report, zone),
                secondsLabel(report.nextDelayMillis)?.let { "$it 뒤 재시도" },
            ).joinToString(" · ")
        }
    }

    /** 알림 본문에 덧붙이는 짧은 폴링 줄. 설정 전·중지 상태는 알림에 넣지 않는다(`null`). */
    fun compact(report: PollReport, zone: ZoneId = ZoneId.systemDefault()): String? =
        when (report.phase) {
            PollPhase.NOT_CONFIGURED, PollPhase.STOPPED -> null
            PollPhase.IDLE -> "폴링 정상 · 최근 " + lastSeen(report, zone)
            PollPhase.EXECUTING -> "폴링 " + (report.commandLabel.ifBlank { "명령" }) + " 실행 중"
            PollPhase.ERROR -> "폴링 오류 ${report.consecutiveFailures.coerceAtLeast(1)}회" +
                report.lastHttpStatus.takeIf { it > 0 }?.let { "(HTTP $it)" }.orEmpty() +
                secondsLabel(report.nextDelayMillis)?.let { " · $it 뒤 재시도" }.orEmpty()
        }

    private fun lastSeen(report: PollReport, zone: ZoneId): String =
        if (report.lastPollAtMillis > 0L) clock(report.lastPollAtMillis, zone) else "기록 없음"

    /** 300ms → `1초`, 3,000ms → `3초`, 12,000ms → `12초`. 0 이하면 `null`. */
    private fun secondsLabel(millis: Long): String? {
        if (millis <= 0L) return null
        val seconds = (millis + 999L) / 1000L
        return "${seconds}초"
    }
}

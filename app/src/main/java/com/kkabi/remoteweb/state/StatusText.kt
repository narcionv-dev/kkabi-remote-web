package com.kkabi.remoteweb.state

import com.kkabi.remoteweb.torrent.TorrentPolicy
import java.time.ZoneId

/** 화면·알림에 쓰는 고정 문구. 테스트에서 그대로 확인한다. */
object StatusText {

    fun phaseLabel(phase: ServicePhase): String = when (phase) {
        ServicePhase.IDLE -> "중지됨"
        ServicePhase.STARTING -> "시작 중"
        ServicePhase.RUNNING -> "실행 중"
        ServicePhase.STOPPING -> "정리 중"
    }

    /** 예: `까비 리모트 웹 · 실행 중` */
    fun notificationTitle(phase: ServicePhase): String = "까비 리모트 웹 · ${phaseLabel(phase)}"

    /**
     * 알림 본문. 재생 상태와 동작 모드만 보여 준다.
     *
     * **URL·페이지 내용·릴레이 토큰은 상주 알림에 넣지 않는다**(잠금화면·다른 앱에서 보이는 정보).
     * 주소는 앱 화면에서만 확인한다. 폴링 상태는 시각·횟수·HTTP 코드만 담은 한 줄을 덧붙인다.
     * 활성 토렌트가 있을 때만 요약 한 줄(`토렌트 1개 · 42% · 1.2 MB/s`)을 더한다 —
     * 파일 이름·마그넷·트래커도 넣지 않는다.
     */
    fun notificationBody(snapshot: RemoteSnapshot, zone: ZoneId = ZoneId.systemDefault()): String {
        val playback = snapshot.playback?.label ?: "재생 정보 없음"
        val lines = mutableListOf("$playback · ${snapshot.mode.label}")
        snapshot.poll?.let { report -> PollReportText.compact(report, zone)?.let { lines += it } }
        TorrentPolicy.notificationLine(snapshot.torrentSummary)?.let { lines += it }
        return lines.joinToString("\n")
    }

    /** 화면 상세 줄의 토렌트 요약 — `토렌트: 없음` / `토렌트: 1개 받는 중 · 42% · 1.2 MB/s`. */
    fun torrentLine(snapshot: RemoteSnapshot): String = TorrentPolicy.summaryLine(snapshot.torrentSummary)

    /** 화면 상태 카드의 첫 줄. */
    fun connectionLine(snapshot: RemoteSnapshot): String = when (snapshot.phase) {
        ServicePhase.RUNNING -> "연결됨 · 백그라운드 재생 유지"
        ServicePhase.STARTING -> "서비스 시작 중…"
        ServicePhase.STOPPING -> "정리 중…"
        ServicePhase.IDLE -> "중지됨"
    }

    /** 화면의 릴레이 설정 줄. 예: `릴레이: 설정됨 · https://relay.example.workers.dev · 대기 중` */
    fun relayLine(snapshot: RemoteSnapshot): String {
        val configured = snapshot.relayUrl.isNotBlank() && snapshot.relayConfigured
        if (!configured) return "릴레이: 미설정"
        val base = "릴레이: 설정됨 · ${snapshot.relayUrl}"
        return if (snapshot.relayNote.isBlank()) base else "$base · ${snapshot.relayNote}"
    }

    /**
     * 화면의 모드 줄. 예: `모드: 활성(0.75~7초 폴링) · 화면 꺼짐 방지 ON`
     * `sleep`·`standby`는 서비스를 끄지 않으므로, 완전 정지는 알림의 "중지"뿐임을 덧붙인다.
     */
    fun modeLine(snapshot: RemoteSnapshot): String {
        val screen = if (snapshot.screenAwake) "화면 꺼짐 방지 ON" else "화면 꺼짐 방지 OFF(슬립)"
        val base = "모드: ${snapshot.mode.intervalLabel} · $screen"
        return if (snapshot.standby) "$base · 대기 중에도 wake 수신" else base
    }

    /**
     * 상태 배지 옆 한 줄. 예: `릴레이 연결됨 · 화면 유지 · 활성(0.75~7초)`
     * 좁은 화면에서 두 줄까지 접히므로 항목은 세 개까지만 둔다.
     */
    fun stateChips(snapshot: RemoteSnapshot): String =
        StatusChipPlan.chips(snapshot).joinToString(" · ") { it.label }

    /**
     * 압축 폴링 줄(상단 요약). 알림용 [PollReportText.compact]를 그대로 쓰고, 기록이 없을 때만
     * 짧은 안내로 바꾼다 — 상세 줄은 [pollLine]이 따로 있다.
     */
    fun pollSummary(snapshot: RemoteSnapshot, zone: ZoneId = ZoneId.systemDefault()): String {
        if (snapshot.paused) return "폴링 · 일시정지됨(명령 수행 안 함)"
        val report = snapshot.poll
            ?: return if (snapshot.relayConfigured) "폴링 · 아직 기록 없음" else "폴링 · 릴레이 미설정"
        return PollReportText.compact(report, zone) ?: "폴링 · 중지됨"
    }

    /** 압축 명령 줄. 예: `마지막 명령 · 원격 깨우기 · 3분 전` */
    fun commandSummary(snapshot: RemoteSnapshot, nowMillis: Long): String {
        val command = snapshot.lastCommand.trim().ifBlank { "없음" }
        val whenText = relativeTime(snapshot.lastCommandAtMillis, nowMillis)
        return if (whenText.isEmpty()) "마지막 명령 · $command" else "마지막 명령 · $command · $whenText"
    }

    /**
     * 얼마나 지났는지: `방금` / `3분 전` / `2시간 전` / `1일 전`. 기록이 없으면(0 이하) 빈 문자열.
     * 기기 시계가 뒤로 가도 음수가 되지 않게 0으로 눌러 둔다.
     */
    fun relativeTime(atMillis: Long, nowMillis: Long): String {
        if (atMillis <= 0L) return ""
        val diff = (nowMillis - atMillis).coerceAtLeast(0L)
        if (diff < 60_000L) return "방금"
        val minutes = diff / 60_000L
        if (minutes < 60L) return "${minutes}분 전"
        val hours = minutes / 60L
        if (hours < 24L) return "${hours}시간 전"
        return "${hours / 24L}일 전"
    }

    /**
     * 화면의 폴링 상세 줄. 최근 폴링 시각·연속 실패/HTTP 코드·다음 재시도 간격을 보여 준다.
     * 폴링 기록이 아직 없으면 릴레이 설정 여부로 안내한다.
     */
    fun pollLine(snapshot: RemoteSnapshot, zone: ZoneId = ZoneId.systemDefault()): String {
        if (snapshot.paused) return "폴링: 일시정지됨(앱 화면의 ‘재개’를 누를 때까지 명령을 확인하지 않음)"
        val report = snapshot.poll
            ?: return if (snapshot.relayUrl.isNotBlank() && snapshot.relayConfigured) {
                "폴링: 아직 기록 없음(시작하면 작업 중 0.75초·유휴 7초 확인)"
            } else {
                "폴링: 릴레이 미설정"
            }
        return PollReportText.line(report, zone)
    }
}

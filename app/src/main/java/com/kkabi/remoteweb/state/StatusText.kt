package com.kkabi.remoteweb.state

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
     */
    fun notificationBody(snapshot: RemoteSnapshot, zone: ZoneId = ZoneId.systemDefault()): String {
        val playback = snapshot.playback?.label ?: "재생 정보 없음"
        val base = "$playback · ${snapshot.mode.label}"
        val poll = snapshot.poll?.let { PollReportText.compact(it, zone) } ?: return base
        return "$base\n$poll"
    }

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
     * 화면의 모드 줄. 예: `모드: 활성(3초 폴링) · 화면 꺼짐 방지 ON`
     * `sleep`·`standby`는 서비스를 끄지 않으므로, 완전 정지는 알림의 "중지"뿐임을 덧붙인다.
     */
    fun modeLine(snapshot: RemoteSnapshot): String {
        val screen = if (snapshot.screenAwake) "화면 꺼짐 방지 ON" else "화면 꺼짐 방지 OFF(슬립)"
        val base = "모드: ${snapshot.mode.intervalLabel} · $screen"
        return if (snapshot.standby) "$base · 대기 중에도 wake 수신" else base
    }

    /**
     * 화면의 폴링 상세 줄. 최근 폴링 시각·연속 실패/HTTP 코드·다음 재시도 간격을 보여 준다.
     * 폴링 기록이 아직 없으면 릴레이 설정 여부로 안내한다.
     */
    fun pollLine(snapshot: RemoteSnapshot, zone: ZoneId = ZoneId.systemDefault()): String {
        val report = snapshot.poll
            ?: return if (snapshot.relayUrl.isNotBlank() && snapshot.relayConfigured) {
                "폴링: 아직 기록 없음(시작하면 3초마다 확인)"
            } else {
                "폴링: 릴레이 미설정"
            }
        return PollReportText.line(report, zone)
    }
}

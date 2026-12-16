package com.kkabi.remoteweb.state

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
     * 알림 본문. URL과 재생 상태만 넣는다.
     * 중계 토큰은 여기에도, 이 함수를 부르는 쪽에도 넘기지 않는다.
     */
    fun notificationBody(snapshot: RemoteSnapshot): String {
        val url = snapshot.url.ifBlank { "주소 없음" }
        val playback = snapshot.playback?.label ?: "재생 정보 없음"
        return "$playback · $url"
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
}

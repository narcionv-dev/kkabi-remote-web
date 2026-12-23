package com.kkabi.remoteweb.state

/**
 * 상단 상태 배지의 색조. 실제 색 값은 Activity가 [com.kkabi.remoteweb.R.color]로 고른다 —
 * 이 파일은 Android 클래스에 기대지 않는 순수 Kotlin이라 JVM 단위 테스트로 그대로 검증한다.
 */
enum class BadgeTone {
    /** 서비스가 멈춘 상태(회색). */
    IDLE,

    /** 시작 중·연결 대기(호박색) — 아직 명령이 오지 않는 정상 대기. */
    WAITING,

    /** 실행 중(초록) — 폴링이 정상으로 돌고 있다. */
    RUNNING,

    /** 절전(파랑) — 저전력 30초 폴링. 서비스는 살아 있어 `wake`를 받는다. */
    STANDBY,

    /** 연결 오류(빨강) — 릴레이 응답이 실패하고 있다. */
    ERROR,

    /** v0.8.2 일시정지(호박색) — 앱 화면에서 명령 폴링을 잠시 멈춘 상태. */
    PAUSED,
}

/**
 * 화면 위쪽 상태 배지. 문구는 [label] 하나만 보고 그대로 표시한다.
 *
 * 사용자가 공기계를 한 번 볼 때 "지금 무슨 상태인지"를 한 단어로 알아야 하므로, 폴링 상세를
 * 읽지 않아도 되는 네 가지(중지 / 연결 대기 / 실행 중 / 절전)를 기본으로 두고, 같은 화면에서
 * 오류만 따로 드러낸다.
 */
enum class StatusBadge(val label: String, val tone: BadgeTone) {
    STOPPED("중지", BadgeTone.IDLE),
    STARTING("시작 중", BadgeTone.WAITING),
    WAITING("연결 대기", BadgeTone.WAITING),
    RUNNING("실행 중", BadgeTone.RUNNING),
    STANDBY("절전", BadgeTone.STANDBY),
    ERROR("연결 오류", BadgeTone.ERROR),

    PAUSED("일시정지", BadgeTone.PAUSED),
}

object StatusBadgePlan {

    fun badge(snapshot: RemoteSnapshot): StatusBadge = badge(
        phase = snapshot.phase,
        relayConfigured = snapshot.relayConfigured,
        standby = snapshot.standby,
        pollPhase = snapshot.poll?.phase,
        paused = snapshot.paused,
    )

    /**
     * 배지 판단.
     *
     * - 멈췄거나 정리 중 → [StatusBadge.STOPPED]
     * - 시작 중 → [StatusBadge.STARTING]
     * - 앱 화면에서 일시정지 → [StatusBadge.PAUSED] (명령을 받지 않는다는 사실을 먼저 알린다)
     * - 실행 중인데 릴레이가 설정되지 않음 → [StatusBadge.WAITING] ("연결 대기" — 명령을 받을 수 없다)
     * - 저전력 대기 → [StatusBadge.STANDBY] (오류보다 모드를 먼저 알려 준다: 30초 폴링이 정상 동작)
     * - 폴링이 실패 중 → [StatusBadge.ERROR]
     * - 그 밖 → [StatusBadge.RUNNING]
     */
    fun badge(
        phase: ServicePhase,
        relayConfigured: Boolean,
        standby: Boolean,
        pollPhase: PollPhase?,
        paused: Boolean = false,
    ): StatusBadge = when {
        phase == ServicePhase.IDLE || phase == ServicePhase.STOPPING -> StatusBadge.STOPPED
        phase == ServicePhase.STARTING -> StatusBadge.STARTING
        paused -> StatusBadge.PAUSED
        !relayConfigured -> StatusBadge.WAITING
        standby -> StatusBadge.STANDBY
        pollPhase == PollPhase.ERROR -> StatusBadge.ERROR
        else -> StatusBadge.RUNNING
    }
}

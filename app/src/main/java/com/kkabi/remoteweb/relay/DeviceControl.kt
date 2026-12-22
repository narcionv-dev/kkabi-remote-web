package com.kkabi.remoteweb.relay

/**
 * 중계 명령이 서비스 상태(화면 꺼짐 방지·폴링 모드)를 바꿀 때 쓰는 창구.
 *
 * 구현은 [com.kkabi.remoteweb.service.RemoteService]가 applicationContext만으로 맡는다.
 * **Activity·Window 참조를 넘기지 않는다**(서비스가 화면을 붙잡아 누수되는 것을 막는다).
 * 화면에 보이는 창의 밝기·플래그는 상태 저장값이 바뀌면 [com.kkabi.remoteweb.ui.MainActivity]가
 * 다음 `render`에서 스스로 반영한다.
 */
interface DeviceControl {
    /** 화면 꺼짐 방지를 놓고(밝기 원복) [standby]면 저전력 대기로 내린다. 서비스는 계속 돈다. */
    fun sleep(standby: Boolean): Map<String, Any?>

    /** 화면 꺼짐 방지를 다시 잡고 활성 폴링으로 돌아온다. */
    fun wake(): Map<String, Any?>

    /** 화면 설정은 그대로 두고 저전력 대기(30초 폴링)로 내린다. */
    fun standby(): Map<String, Any?>

    /** 화면 설정은 그대로 두고 활성(동적 0.75~7초 폴링)으로 돌아온다. */
    fun resume(): Map<String, Any?>

    /**
     * `oled` 명령(v0.7.0): OLED BLACK_OVERLAY(검정 덮개)만 켜고/끈다.
     * 화면은 켜 둔 채(`visibilityState=visible`) Activity 최상위 검정 뷰로 덮이며, 폴링 모드·화면 꺼짐 방지
     * 설정은 건드리지 않는다. `wake`도 덮개를 즉시 해제한다.
     */
    fun oled(enabled: Boolean): Map<String, Any?>

    /** `state` 응답에 싣는 기기 상태(`serviceRunning`·`screenAwake`·`standby`·`activityVisible`). */
    fun status(): Map<String, Any?>

    companion object {
        /** 서비스가 없을 때(테스트·정지 상태) 돌려주는 값. */
        fun idleStatus(torrent: com.kkabi.remoteweb.torrent.TorrentSummary? = null): Map<String, Any?> =
            com.kkabi.remoteweb.state.RemotePowerPlan.statusData(
                serviceRunning = false,
                screenAwake = false,
                mode = com.kkabi.remoteweb.state.RemoteMode.DEFAULT,
                activityVisible = false,
                torrent = torrent,
            )
    }
}

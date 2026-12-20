package com.kkabi.remoteweb.state

import com.kkabi.remoteweb.torrent.TorrentSummary

/**
 * `sleep`·`wake`·`standby`·`resume` 명령이 바꾸는 값과, `state` 응답에 싣는 기기 상태(순수 로직).
 *
 * - `sleep`: 화면 꺼짐 방지 저장값을 OFF로 바꾼다. 밝기는 [ScreenAwakePolicy.brightnessOverride]가
 *   `BRIGHTNESS_OVERRIDE_NONE`(-1f)을 돌려주어 기기 기본값으로 원복된다(액티비티 창이 살아 있으면
 *   상태 갱신 직후 바로 적용). 기본적으로 저전력 대기(STANDBY)로 내려가지만 폴링은 계속하므로
 *   외부 `wake`를 받을 수 있다. **서비스를 끄지는 않는다.**
 * - `wake`: 화면 꺼짐 방지를 다시 ON, 활성(ACTIVE) 폴링으로 복귀.
 * - `standby`/`resume`: 화면 설정은 그대로 두고 폴링 주기만 바꾼다.
 *
 * Android 클래스에 기대지 않아 JVM 단위 테스트로 그대로 검증한다.
 */
object RemotePowerPlan {

    /** `sleep`이 저장할 화면 설정: 꺼짐 방지만 놓는다(밝기 설정 값 자체는 보존). */
    fun onSleep(settings: ScreenAwakeSettings): ScreenAwakeSettings = settings.copy(keepScreenOn = false)

    /** `wake`가 저장할 화면 설정: 꺼짐 방지를 다시 잡는다. */
    fun onWake(settings: ScreenAwakeSettings): ScreenAwakeSettings = settings.copy(keepScreenOn = true)

    /**
     * `sleep` 뒤의 모드. [standby]가 true(기본값)면 저전력 대기, false면 지금 모드를 유지한다
     * (화면만 끄고 활성 폴링은 그대로).
     */
    fun modeAfterSleep(standby: Boolean, current: RemoteMode): RemoteMode =
        if (standby) RemoteMode.STANDBY else current

    /**
     * `state` 응답에 싣는 기기 상태. 중계로 "공기계가 켜져 있는지/잠들었는지"를 바로 확인하는 값이다.
     * URL·페이지 내용·토큰은 여기에 넣지 않는다.
     */
    fun statusData(
        serviceRunning: Boolean,
        screenAwake: Boolean,
        mode: RemoteMode,
        activityVisible: Boolean,
        torrent: TorrentSummary? = null,
        pollIntervalMillis: Long? = null,
        activeUntilMillis: Long? = null,
        lightMode: Boolean? = null,
    ): Map<String, Any?> {
        val data = linkedMapOf<String, Any?>(
            "serviceRunning" to serviceRunning,
            "screenAwake" to screenAwake,
            "standby" to mode.standby,
            "activityVisible" to activityVisible,
            "mode" to mode.wire,
            "pollIntervalMillis" to (pollIntervalMillis ?: mode.pollIntervalMillis),
        )
        // 동적 폴링 유예 창·경량 모드 상태는 서비스가 알려 줄 때만 싣는다(기존 호출부·테스트의 키 집합 유지).
        if (activeUntilMillis != null) data["activeUntil"] = activeUntilMillis
        if (lightMode != null) data["lightMode"] = lightMode
        // 토렌트 요약은 전달됐을 때만 싣는다(기존 호출부·테스트의 키 집합 유지).
        // 엔진이 없는 경우의 0 요약은 StateProbe.merge가 채운다.
        if (torrent != null) data["torrent"] = torrent.toStateMap()
        return data
    }
}

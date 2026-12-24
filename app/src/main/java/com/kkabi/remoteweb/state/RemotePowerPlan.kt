package com.kkabi.remoteweb.state

import com.kkabi.remoteweb.torrent.TorrentSummary

/**
 * `sleep`·`wake`·`standby`·`resume`·`oled` 명령이 바꾸는 값과, `state` 응답에 싣는 기기 상태(순수 로직).
 *
 * ## v0.7.0 — `sleep`을 OLED `BLACK_OVERLAY`(검정 덮개)로 확실히 체감되게
 * 12-22 실기기 피드백("일단 최저밝기랑 슬립모두안됨")의 원인은 `sleep`이 `FLAG_KEEP_SCREEN_ON`만
 * 놓았기 때문이다. 기기가 충전 중(`Stay awake`/긴 화면 꺼짐 시간)이면 화면이 그대로 켜져 있어
 * 아무 일도 일어나지 않았다. 이제 `sleep`은 **`blackOverlay=true`**(Activity 최상위 검정 뷰) +
 * `keepScreenOn=false` + (기본) 저전력 대기(30초 폴링)로 나간다. 검정 뷰가 덮여 있어도 Activity는
 * 살아 있으므로 WebView의 `document.visibilityState`는 `visible` 그대로다.
 *
 * - `sleep`: `blackOverlay = true`, `keepScreenOn = false`(설정 보존은 `dimScreen` 그대로), 모드는
 *   [modeAfterSleep] (standby=true면 STANDBY, false면 유지). `wake`를 계속 받는다 — 서비스는 안 끈다.
 * - `oled(enabled)`: `blackOverlay`만 켜고/끈다(폴링 모드·화면 꺼짐 방지 설정은 그대로).
 * - `wake`: `blackOverlay = false`, `keepScreenOn = true`, 활성(ACTIVE) 폴링으로 복귀.
 * - `standby`/`resume`: 화면 설정은 그대로 두고 폴링 주기만 바꾼다.
 *
 * Android 클래스에 기대지 않아 JVM 단위 테스트로 그대로 검증한다.
 */
object RemotePowerPlan {

    /** `sleep`이 저장할 화면 설정: BLACK_OVERLAY를 켜고 화면 꺼짐 방지 설정은 놓는다(밝기 설정 값은 보존). */
    fun onSleep(settings: ScreenAwakeSettings): ScreenAwakeSettings =
        settings.copy(keepScreenOn = false, blackOverlay = true)

    /** `wake`가 저장할 화면 설정: BLACK_OVERLAY를 끄고 화면 꺼짐 방지를 다시 잡는다. */
    fun onWake(settings: ScreenAwakeSettings): ScreenAwakeSettings =
        settings.copy(keepScreenOn = true, blackOverlay = false)

    /** `oled` 명령: BLACK_OVERLAY만 켜고/끈다. */
    fun onOled(settings: ScreenAwakeSettings, enabled: Boolean): ScreenAwakeSettings =
        settings.copy(blackOverlay = enabled)

    /**
     * v0.7.1 — `oled:true`를 목표 상태(BLACK_OVERLAY)로 만드는 idempotent 전이.
     * 이미 목표 상태면 설정을 바꾸지 않고 `changed=false`를 돌려준다(실제 UI 조작 반복 금지).
     */
    data class OledTransition(val settings: ScreenAwakeSettings, val changed: Boolean)

    fun oledTransition(settings: ScreenAwakeSettings, enabled: Boolean): OledTransition {
        if (settings.blackOverlay == enabled) return OledTransition(settings, changed = false)
        return OledTransition(settings.copy(blackOverlay = enabled), changed = true)
    }

    /**
     * v0.7.1 — 서비스 정지(cleanup/onDestroy) 때 저장값에서 BLACK_OVERLAY를 지운다.
     * 다시 Activity를 열었을 때 검은 화면이 남지 않게 한다(stale overlay 방지).
     */
    fun onServiceStop(settings: ScreenAwakeSettings): ScreenAwakeSettings =
        if (settings.blackOverlay) settings.copy(blackOverlay = false) else settings

    /**
     * `sleep` 뒤의 모드. [standby]가 true(기본값)면 저전력 대기, false면 지금 모드를 유지한다
     * (화면만 덮고 활성 폴링은 그대로).
     */
    fun modeAfterSleep(standby: Boolean, current: RemoteMode): RemoteMode =
        if (standby) RemoteMode.STANDBY else current

    /**
     * `state` 응답에 싣는 기기 상태. 중계로 "공기계가 켜져 있는지/잠들었는지"를 바로 확인하는 값이다.
     * URL·페이지 내용·토큰은 여기에 넣지 않는다.
     *
     * 선택 인자는 **전달했을 때만** 키를 더한다(기존 호출부·테스트의 키 집합 유지).
     * - `blackOverlay`: OLED BLACK_OVERLAY 표시 여부
     * - `dimScreen`: 최저 밝기 토글 설정값
     * - `brightnessApplied`: Activity 창에 실제로 적용된 `screenBrightness`(원복됐으면 `-1f`)
     * - `commandAck`: 마지막 명령 ACK 레코드(`id`·`cmd`·`state`·타임스탬프)
     * - `watchdog`: WebView watchdog 상태(`phase`·`hungCount`·`recoveredCount`…)
     * - `secretBackend`: 토큰 저장소 백엔드(`encrypted`/`memory` — `memory`면 경고)
     * - `screenInteractive`: 화면이 켜져 있는가(v0.8.5 — `PowerManager.isInteractive`)
     * - `keyguardSecure`: PIN·패턴·비밀번호 잠금이 있는가(v0.8.5 — `KeyguardManager.isKeyguardSecure`)
     * - `wakeResult`: 마지막 원격 깨우기 판단(`already_interactive`/`keyguard_secure`/`wakeup_requested`, v0.8.5)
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
        blackOverlay: Boolean? = null,
        dimScreen: Boolean? = null,
        brightnessApplied: Float? = null,
        commandAck: Map<String, Any?>? = null,
        watchdog: Map<String, Any?>? = null,
        secretBackend: String? = null,
        screenState: ScreenState? = null,
        health: Map<String, Any?>? = null,
        ringLog: List<Map<String, Any?>>? = null,
        traffic: Map<String, Any?>? = null,
        powerGuard: Map<String, Any?>? = null,
        screenInteractive: Boolean? = null,
        keyguardSecure: Boolean? = null,
        wakeResult: String? = null,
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
        if (blackOverlay != null) data["blackOverlay"] = blackOverlay
        if (dimScreen != null) data["dimScreen"] = dimScreen
        if (brightnessApplied != null) data["brightnessApplied"] = brightnessApplied
        if (commandAck != null) data["commandAck"] = commandAck
        if (watchdog != null) data["watchdog"] = watchdog
        if (secretBackend != null) data["secretBackend"] = secretBackend
        // v0.7.1 — 화면 축(ACTIVE/DIMMED/BLACK_OVERLAY/SCREEN_OFF)과 네 축 분리 health.
        if (screenState != null) data["screenState"] = screenState.wire
        if (health != null) data["health"] = health
        if (ringLog != null) data["ringLog"] = ringLog
        if (traffic != null) data["traffic"] = traffic
        if (powerGuard != null) data["powerGuard"] = powerGuard
        // v0.8.5 — 화면·잠금 상태와 마지막 깨우기 판단은 전달했을 때만 싣는다(기존 키 집합 유지).
        if (screenInteractive != null) data["screenInteractive"] = screenInteractive
        if (keyguardSecure != null) data["keyguardSecure"] = keyguardSecure
        if (wakeResult != null) data["wakeResult"] = wakeResult
        // 토렌트 요약은 전달됐을 때만 싣는다(기존 호출부·테스트의 키 집합 유지).
        // 엔진이 없는 경우의 0 요약은 StateProbe.merge가 채운다.
        if (torrent != null) data["torrent"] = torrent.toStateMap()
        return data
    }
}

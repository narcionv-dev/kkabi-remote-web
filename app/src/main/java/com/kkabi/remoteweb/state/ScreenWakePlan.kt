package com.kkabi.remoteweb.state

/**
 * v0.8.5 — 원격 `wake`·`sleep`·`oled:true` 가 화면 꺼짐 상태에서 할 수 있는 안전한 깨우기 판단(순수 로직).
 *
 * 화면이 꺼져 있으면 Activity 가 `onStop` 이라 `document.visibilityState` 가 `hidden` 이 되고,
 * 목록 로딩·시험 답안 POST 가 막힌다. 그래서 원격이 깨우기(또는 BLACK_OVERLAY 수면)를 요청했을 때:
 *
 * - `already_interactive` — 화면이 이미 켜져 있다. OS 깨우기가 필요 없다(덮개·화면 설정만 적용).
 * - `keyguard_secure` — 잠금화면이 PIN·패턴·비밀번호로 잠겨 있다. **절대 잠금화면을 우회하지 않는다.**
 *   OS 깨우기를 요청하지 않고 결과만 돌려주어 호출자가 "PIN/패턴 해제 필요"를 알 수 있게 한다.
 * - `wakeup_requested` — 화면은 꺼져 있지만 보안 잠금이 없다(스와이프/잠금 없음). 안전하게
 *   `setShowWhenLocked(true)` + `setTurnScreenOn(true)`(API 27+, API 26 은 같은 뜻의 창 플래그)와
 *   **최대 5초**짜리 짧은 wakeup WakeLock(기존 `WAKE_LOCK` 권한만 사용, 권한 추가 0)으로 화면을 켠다.
 *
 * Android 클래스에 기대지 않아 JVM 단위 테스트로 그대로 검증한다.
 */
enum class WakeResult(val wire: String) {
    ALREADY_INTERACTIVE("already_interactive"),
    KEYGUARD_SECURE("keyguard_secure"),
    WAKEUP_REQUESTED("wakeup_requested"),
    ;

    companion object {
        fun fromWire(raw: String?): WakeResult? = entries.firstOrNull { it.wire == raw }
    }
}

/**
 * 깨우기 판단 결과. [requestWakeup] 가 true 일 때만 창 표시·wakeup WakeLock 을 건다
 * ([showWhenLocked]·[turnScreenOn] 도 같은 순간에만 켠다).
 */
data class ScreenWakeDecision(
    val result: WakeResult,
    val requestWakeup: Boolean,
    val showWhenLocked: Boolean,
    val turnScreenOn: Boolean,
) {
    /** `state.wakeResult` 에 싣는 문자열. */
    val wakeResult: String get() = result.wire
}

object ScreenWakePlan {

    /** 깨우기용 짧은 WakeLock 최대 유지 시간(5초). */
    const val WAKEUP_LOCK_TIMEOUT_MILLIS: Long = 5_000L

    /** 깨우기용 WakeLock 태그(기존 `WAKE_LOCK` 권한만 쓴다 — 권한 추가 0). */
    const val WAKEUP_LOCK_TAG: String = "kkabiRemoteWeb:wakeup"

    /**
     * 지금 화면·잠금 상태에서 할 깨우기 행동을 정한다.
     *
     * @param screenInteractive `PowerManager.isInteractive` — 화면이 켜져 있는가
     * @param keyguardSecure `KeyguardManager.isKeyguardSecure` — PIN·패턴·비밀번호 잠금이 있는가
     */
    fun decide(screenInteractive: Boolean, keyguardSecure: Boolean): ScreenWakeDecision = when {
        screenInteractive -> ScreenWakeDecision(
            result = WakeResult.ALREADY_INTERACTIVE,
            requestWakeup = false,
            showWhenLocked = false,
            turnScreenOn = false,
        )

        keyguardSecure -> ScreenWakeDecision(
            result = WakeResult.KEYGUARD_SECURE,
            requestWakeup = false,
            showWhenLocked = false,
            turnScreenOn = false,
        )

        else -> ScreenWakeDecision(
            result = WakeResult.WAKEUP_REQUESTED,
            requestWakeup = true,
            showWhenLocked = true,
            turnScreenOn = true,
        )
    }

    /** `state.wakeResult` 문자열만 필요할 때. */
    fun wakeResult(screenInteractive: Boolean, keyguardSecure: Boolean): String =
        decide(screenInteractive, keyguardSecure).wakeResult
}

package com.kkabi.remoteweb.state

/**
 * 화면 켜 둠·최저 밝기·BLACK_OVERLAY 설정(사용자가 고른 값).
 *
 * 공기계는 보수교육 VOD를 오래 틀어 두는 용도라 기본 자동 슬립이 재생·폴링을 끊는다.
 * 그래서 `keepScreenOn`·`dimScreen` 둘 다 **기본값 ON**이고, 필요하면 화면의 체크박스로 끈다.
 *
 * **`blackOverlay`(v0.7.0 — OLED `BLACK_OVERLAY`)**: 화면을 실제로 끄면 Activity가 멈춰
 * `document.visibilityState`가 `hidden`이 되고, 그 상태에서 목록 로딩·폼 POST가 막힌다(12-17 보수교육
 * 실증). 그래서 화면은 켜 둔 채(=`visibilityState=visible` 유지) Activity 최상위에 순수 검정
 * `#000000` 뷰를 덮어 발열·전력·번인을 줄인다. 기본값은 OFF이고 원격 `sleep`·`oled` 또는 화면의
 * 체크박스로 켜며, 검정 뷰를 탭/롱프레스하거나 원격 `wake`로 즉시 해제한다.
 */
data class ScreenAwakeSettings(
    /** 실행 중일 때 화면이 자동으로 꺼지지 않게 한다(`FLAG_KEEP_SCREEN_ON`). */
    val keepScreenOn: Boolean = true,
    /** 화면을 켜 둔 채 밝기를 최소로 낮춘다(번인·발열·배터리 절감). */
    val dimScreen: Boolean = true,
    /** OLED BLACK_OVERLAY — 화면은 켜 둔 채 순수 검정으로 덮는다(슬립 대체). */
    val blackOverlay: Boolean = false,
) {
    companion object {
        /** 아무 설정도 저장돼 있지 않을 때의 값 — 기능은 켜져 있는 쪽이 안전하다. */
        val DEFAULT = ScreenAwakeSettings()
    }
}

/**
 * 지금 창(window)에 적용해야 할 화면 상태.
 *
 * [brightness]가 `null`이면 밝기를 건드리지 않는다는 뜻이고,
 * [ScreenAwakePolicy.brightnessOverride]가 `BRIGHTNESS_OVERRIDE_NONE`(-1f)으로 바꿔 준다.
 */
data class ScreenAwakePlan(
    val keepScreenOn: Boolean,
    val brightness: Float?,
    /** BLACK_OVERLAY(검정 덮개)를 지금 보여야 하는가. */
    val blackOverlay: Boolean = false,
)

/**
 * 화면 꺼짐 방지·최저 밝기·BLACK_OVERLAY 판단(순수 로직).
 *
 * `FLAG_KEEP_SCREEN_ON`은 액티비티 창에만 걸리므로 **화면이 앞에 있고([active]) 서비스가
 * 실행 중일 때([running])** 만 잡는다. 중지하거나 앱을 벗어나면 두 값을 모두 놓아
 * 시스템 기본 절전·기본 밝기로 돌아간다.
 *
 * ## v0.7.0 최저 밝기 수정
 * - 밝기 값은 `0.004f~0.01f` 범위의 **안전 최저값**만 쓴다. `0.0f`(=`BRIGHTNESS_OVERRIDE_OFF`)는
 *   기기·OS에 따라 "화면 꺼짐" 또는 무시로 처리돼 `visibilityState=hidden`을 부를 수 있어 쓰지 않는다.
 * - `blackOverlay`가 켜져 있으면 화면을 끄지 않고(켜 둔 채) 밝기를 `0.004f`로 낮추고 검정 뷰를 덮는다.
 * - 계산 결과가 안정적이라 1초마다 다시 그려도 창 속성을 반복 설정하지 않는다.
 *
 * Android 클래스에 기대지 않아 JVM 단위 테스트로 그대로 검증한다.
 */
object ScreenAwakePolicy {

    /** 최저 밝기 상한(0~1) — 번인·발열·배터리 절감용으로 쓰는 기본 최저값. */
    const val DIM_BRIGHTNESS: Float = 0.01f

    /** 최저 밝기 안전 하한 — 0.0f(꺼짐)를 피하기 위한 범위의 아래 끝. */
    const val DIM_BRIGHTNESS_SAFE_MIN: Float = 0.004f

    /** BLACK_OVERLAY가 덮인 동안의 밝기(범위 안의 가장 낮은 값). */
    const val OVERLAY_BRIGHTNESS: Float = DIM_BRIGHTNESS_SAFE_MIN

    /** `WindowManager.LayoutParams.BRIGHTNESS_OVERRIDE_NONE` — 시스템 기본 밝기를 쓰라는 값. */
    const val BRIGHTNESS_OVERRIDE_NONE: Float = -1f

    /** 밝기 값을 0.004f~0.01f 안전 범위로 가둔다. */
    fun clampDim(value: Float): Float =
        if (!value.isFinite()) DIM_BRIGHTNESS else value.coerceIn(DIM_BRIGHTNESS_SAFE_MIN, DIM_BRIGHTNESS)

    /**
     * 창에 적용할 계획.
     *
     * @param active 액티비티가 화면에 보이는 중인가(`onStart`~`onStop`)
     * @param running 서비스가 실행 중(시작 중 포함)인가
     */
    fun plan(settings: ScreenAwakeSettings, active: Boolean, running: Boolean): ScreenAwakePlan {
        if (!active) return ScreenAwakePlan(keepScreenOn = false, brightness = null, blackOverlay = false)
        // v0.7.1 — 서비스가 멈춘 뒤에는 BLACK_OVERLAY(검정 덮개)를 절대 남기지 않는다.
        // (예전에는 저장값 blackOverlay=true 만 보고 서비스 중지 뒤에도 Activity 를 검게 덮어
        //  "Service stop → Activity 표시 → 검은 화면" stale overlay 가 생겼다.)
        if (!running) return ScreenAwakePlan(keepScreenOn = false, brightness = null, blackOverlay = false)
        if (settings.blackOverlay) {
            // BLACK_OVERLAY: 화면이 꺼지면 visibilityState=hidden이 되어 POST가 막힌다 —
            // 화면을 켜 둔 채 밝기를 낮추고 최상위 검정 뷰로 덮는다.
            return ScreenAwakePlan(
                keepScreenOn = true,
                brightness = OVERLAY_BRIGHTNESS,
                blackOverlay = true,
            )
        }
        val keep = settings.keepScreenOn
        return ScreenAwakePlan(
            keepScreenOn = keep,
            brightness = if (keep && settings.dimScreen) DIM_BRIGHTNESS else null,
            blackOverlay = false,
        )
    }

    /**
     * v0.8.5 — Activity 가 포그라운드로 돌아올 때(`onStart`/`onResume`) 저장값에서 다시 계산하는 계획.
     *
     * Activity 가 멈춰 있는 동안 원격 `sleep`·`oled:true`(또는 자동 깨움)로 저장값 `blackOverlay` 가
     * 켜졌다면, 복귀하자마자 `keepScreenOn=true`·밝기 [OVERLAY_BRIGHTNESS](0.004f)·검정 덮개를
     * 다시 적용해 `document.visibilityState=visible` 을 유지한다. 서비스가 멈췄으면(v0.7.1 불변)
     * 저장값과 무관하게 검정 덮개를 내린다.
     */
    fun foregroundPlan(saved: ScreenAwakeSettings, serviceRunning: Boolean): ScreenAwakePlan =
        plan(saved, active = true, running = serviceRunning)

    /**
     * v0.8.5 — 지금 창에 덮개가 꺼져 있는데 저장값(`blackOverlay=true`)·서비스 실행 중이라
     * 포그라운드 복귀 때 다시 덮어야 하는가.
     */
    fun overlayRecoveryNeeded(
        currentlyShown: Boolean,
        saved: ScreenAwakeSettings,
        serviceRunning: Boolean,
    ): Boolean = !currentlyShown && foregroundPlan(saved, serviceRunning).blackOverlay

    /**
     * `WindowManager.LayoutParams.screenBrightness`에 넣을 값.
     * 계획에 밝기가 없으면 `-1f`(기기 기본 밝기)로 되돌린다 — 앱이 밝기를 덮어쓰지 않게.
     */
    fun brightnessOverride(plan: ScreenAwakePlan): Float =
        plan.brightness?.let { clampDim(it) } ?: BRIGHTNESS_OVERRIDE_NONE
}

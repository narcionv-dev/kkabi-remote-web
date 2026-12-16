package com.kkabi.remoteweb.state

/**
 * 화면 켜 둠·최저 밝기 설정(사용자가 고른 값).
 *
 * 공기계는 보수교육 VOD를 오래 틀어 두는 용도라 기본 자동 슬립이 재생·폴링을 끊는다.
 * 그래서 둘 다 **기본값 ON**이고, 필요하면 화면의 체크박스로 끈다.
 */
data class ScreenAwakeSettings(
    /** 실행 중일 때 화면이 자동으로 꺼지지 않게 한다(`FLAG_KEEP_SCREEN_ON`). */
    val keepScreenOn: Boolean = true,
    /** 화면을 켜 둔 채 밝기를 최소로 낮춘다(번인·발열·배터리 절감). */
    val dimScreen: Boolean = true,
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
)

/**
 * 화면 꺼짐 방지·최저 밝기 판단(순수 로직).
 *
 * `FLAG_KEEP_SCREEN_ON`은 액티비티 창에만 걸리므로 **화면이 앞에 있고([active]) 서비스가
 * 실행 중일 때([running])** 만 잡는다. 중지하거나 앱을 벗어나면 두 값을 모두 놓아
 * 시스템 기본 절전·기본 밝기로 돌아간다.
 *
 * Android 클래스에 기대지 않아 JVM 단위 테스트로 그대로 검증한다.
 */
object ScreenAwakePolicy {

    /** 켜 둔 채 낮출 밝기(0~1). 너무 낮으면 화면이 꺼진 것처럼 보여 0.01로 둔다. */
    const val DIM_BRIGHTNESS: Float = 0.01f

    /** `WindowManager.LayoutParams.BRIGHTNESS_OVERRIDE_NONE` — 시스템 기본 밝기를 쓰라는 값. */
    const val BRIGHTNESS_OVERRIDE_NONE: Float = -1f

    /**
     * 창에 적용할 계획.
     *
     * @param active 액티비티가 화면에 보이는 중인가(`onStart`~`onStop`)
     * @param running 서비스가 실행 중(시작 중 포함)인가
     */
    fun plan(settings: ScreenAwakeSettings, active: Boolean, running: Boolean): ScreenAwakePlan {
        val keep = active && running && settings.keepScreenOn
        return ScreenAwakePlan(
            keepScreenOn = keep,
            brightness = if (keep && settings.dimScreen) DIM_BRIGHTNESS else null,
        )
    }

    /**
     * `WindowManager.LayoutParams.screenBrightness`에 넣을 값.
     * 계획에 밝기가 없으면 `-1f`(기기 기본 밝기)로 되돌린다 — 앱이 밝기를 덮어쓰지 않게.
     */
    fun brightnessOverride(plan: ScreenAwakePlan): Float =
        plan.brightness ?: BRIGHTNESS_OVERRIDE_NONE
}

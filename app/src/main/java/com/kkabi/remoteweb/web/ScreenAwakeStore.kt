package com.kkabi.remoteweb.web

import android.content.Context
import com.kkabi.remoteweb.state.ScreenAwakeSettings

/**
 * 화면 켜 둠·최저 밝기·BLACK_OVERLAY 토글 저장소.
 *
 * 비밀이 아니라 일반 SharedPreferences(`screen_awake_settings`)에 두고, 화면 회전·재생성·
 * 앱 재시작 뒤에도 사용자가 고른 값이 유지되게 한다. 저장된 값이 없으면 [ScreenAwakeSettings.DEFAULT]
 * (켜 둠·최저 밝기 ON, BLACK_OVERLAY OFF)를 쓴다.
 *
 * Activity·Window 참조는 여기에 두지 않는다 — 값만 읽고 쓰므로 누수가 없다.
 */
object ScreenAwakeStore {

    private const val PREFS = "screen_awake_settings"
    private const val KEY_KEEP_SCREEN_ON = "keep_screen_on"
    private const val KEY_DIM_SCREEN = "dim_screen"
    private const val KEY_BLACK_OVERLAY = "black_overlay"

    private fun prefs(context: Context) =
        context.applicationContext.getSharedPreferences(PREFS, Context.MODE_PRIVATE)

    fun load(context: Context): ScreenAwakeSettings {
        val stored = prefs(context)
        return ScreenAwakeSettings(
            keepScreenOn = stored.getBoolean(KEY_KEEP_SCREEN_ON, ScreenAwakeSettings.DEFAULT.keepScreenOn),
            dimScreen = stored.getBoolean(KEY_DIM_SCREEN, ScreenAwakeSettings.DEFAULT.dimScreen),
            blackOverlay = stored.getBoolean(KEY_BLACK_OVERLAY, ScreenAwakeSettings.DEFAULT.blackOverlay),
        )
    }

    fun save(context: Context, settings: ScreenAwakeSettings) {
        prefs(context).edit()
            .putBoolean(KEY_KEEP_SCREEN_ON, settings.keepScreenOn)
            .putBoolean(KEY_DIM_SCREEN, settings.dimScreen)
            .putBoolean(KEY_BLACK_OVERLAY, settings.blackOverlay)
            .apply()
    }
}

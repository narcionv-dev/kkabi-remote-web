package com.kkabi.remoteweb.web

import android.content.Context

/**
 * 접었다 펼친 패널(설정·자세히) 선택 저장소.
 *
 * `null`은 "사용자가 아직 고르지 않음"이다. 그때는 [com.kkabi.remoteweb.state.PanelPlan]이
 * 상황(실행 중이면 설정 접기, 자세히는 접기 — v0.8.2)으로 정한다. 값만 읽고 쓰므로 Activity 참조는 없다.
 */
object UiPanelStore {

    private const val PREFS = "ui_panel_settings"
    private const val KEY_SETTINGS_COLLAPSED = "settings_collapsed"
    private const val KEY_DETAILS_COLLAPSED = "details_collapsed"

    private fun prefs(context: Context) =
        context.applicationContext.getSharedPreferences(PREFS, Context.MODE_PRIVATE)

    fun settingsCollapsed(context: Context): Boolean? = readNullable(prefs(context), KEY_SETTINGS_COLLAPSED)

    fun detailsCollapsed(context: Context): Boolean? = readNullable(prefs(context), KEY_DETAILS_COLLAPSED)

    fun saveSettingsCollapsed(context: Context, collapsed: Boolean?) =
        write(prefs(context), KEY_SETTINGS_COLLAPSED, collapsed)

    fun saveDetailsCollapsed(context: Context, collapsed: Boolean?) =
        write(prefs(context), KEY_DETAILS_COLLAPSED, collapsed)

    private fun readNullable(
        prefs: android.content.SharedPreferences,
        key: String,
    ): Boolean? = if (prefs.contains(key)) prefs.getBoolean(key, false) else null

    private fun write(
        prefs: android.content.SharedPreferences,
        key: String,
        value: Boolean?,
    ) {
        val editor = prefs.edit()
        if (value == null) editor.remove(key) else editor.putBoolean(key, value)
        editor.apply()
    }
}

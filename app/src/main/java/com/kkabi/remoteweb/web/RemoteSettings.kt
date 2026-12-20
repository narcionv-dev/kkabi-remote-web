package com.kkabi.remoteweb.web

import android.content.Context
import com.kkabi.remoteweb.state.UserAgentMode

/** 사용자가 고른 값(UA 모드, 마지막 주소, 경량 모드)만 남긴다. 토큰은 여기 두지 않는다(② 단계에서 EncryptedSharedPreferences). */
object RemoteSettings {

    private const val PREFS = "remote_web_settings"
    private const val KEY_UA_MODE = "ua_mode"
    private const val KEY_LAST_URL = "last_url"
    private const val KEY_LIGHT_MODE = "light_mode"

    private fun prefs(context: Context) =
        context.applicationContext.getSharedPreferences(PREFS, Context.MODE_PRIVATE)

    fun loadUserAgentMode(context: Context): UserAgentMode =
        UserAgentMode.fromName(prefs(context).getString(KEY_UA_MODE, null)) ?: UserAgentMode.DESKTOP

    fun saveUserAgentMode(context: Context, mode: UserAgentMode) {
        prefs(context).edit().putString(KEY_UA_MODE, mode.name.lowercase()).apply()
    }

    fun loadLastUrl(context: Context): String = prefs(context).getString(KEY_LAST_URL, "").orEmpty()

    fun saveLastUrl(context: Context, url: String) {
        prefs(context).edit().putString(KEY_LAST_URL, url).apply()
    }

    /** 경량 모드(이미지 로딩 차단) 기본은 OFF — 캡차·이미지가 필요한 페이지를 막지 않기 위해서다. */
    fun loadLightMode(context: Context): Boolean = prefs(context).getBoolean(KEY_LIGHT_MODE, false)

    fun saveLightMode(context: Context, enabled: Boolean) {
        prefs(context).edit().putBoolean(KEY_LIGHT_MODE, enabled).apply()
    }
}

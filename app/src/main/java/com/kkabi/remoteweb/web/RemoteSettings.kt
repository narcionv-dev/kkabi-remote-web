package com.kkabi.remoteweb.web

import android.content.Context
import com.kkabi.remoteweb.state.UserAgentMode

/** 사용자가 고른 값(UA 모드, 마지막 주소)만 남긴다. 토큰은 여기 두지 않는다(② 단계에서 EncryptedSharedPreferences). */
object RemoteSettings {

    private const val PREFS = "remote_web_settings"
    private const val KEY_UA_MODE = "ua_mode"
    private const val KEY_LAST_URL = "last_url"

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
}

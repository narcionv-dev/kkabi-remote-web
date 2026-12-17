package com.kkabi.remoteweb.web

import android.content.Context
import com.kkabi.remoteweb.torrent.TorrentLimits

/**
 * 원격 토렌트 설정 저장소 — 지금은 "Wi‑Fi에서만 받기"(기본 ON) 하나.
 * `SharedPreferences`에만 두고 토큰·마그넷·경로는 저장하지 않는다.
 */
object TorrentSettingsStore {

    private const val PREFS_NAME = "torrent_settings"
    private const val KEY_WIFI_ONLY = "wifi_only"

    private fun prefs(context: Context) =
        context.applicationContext.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)

    fun loadWifiOnly(context: Context): Boolean =
        prefs(context).getBoolean(KEY_WIFI_ONLY, TorrentLimits.WIFI_ONLY_DEFAULT)

    fun saveWifiOnly(context: Context, wifiOnly: Boolean) {
        prefs(context).edit().putBoolean(KEY_WIFI_ONLY, wifiOnly).apply()
    }
}

package com.kkabi.remoteweb.relay

import android.content.Context
import com.kkabi.remoteweb.state.RemoteWebState

/**
 * 릴레이 설정 저장소.
 *
 * - URL은 비밀이 아니라 일반 SharedPreferences(`relay_settings`)에 둔다.
 * - 토큰은 [SecretStore](= Keystore 암호화)에만 둔다.
 * - 저장 후 [publish]로 화면 상태(설정됨/미설정)만 갱신한다. 토큰은 상태에 넣지 않는다.
 */
object RelaySettings {

    private const val PREFS = "relay_settings"
    private const val KEY_URL = "relay_url"

    private fun prefs(context: Context) =
        context.applicationContext.getSharedPreferences(PREFS, Context.MODE_PRIVATE)

    fun load(context: Context): RelayConfig = RelayConfig(
        relayUrl = prefs(context).getString(KEY_URL, "").orEmpty(),
        tokenConfigured = !SecretStoreFactory.get(context).getToken().isNullOrBlank(),
    )

    /** [token]이 null이면 저장된 토큰을 그대로 둔다. 반환값은 저장 후 설정 상태. */
    fun save(context: Context, relayUrl: String, token: String?): RelayConfig {
        prefs(context).edit().putString(KEY_URL, relayUrl.trim()).apply()
        if (token != null) SecretStoreFactory.get(context).setToken(token)
        return publish(context)
    }

    fun clear(context: Context): RelayConfig {
        prefs(context).edit().remove(KEY_URL).apply()
        SecretStoreFactory.get(context).setToken(null)
        return publish(context)
    }

    /** 현재 설정을 앱 상태(화면·알림)에 반영한다. 토큰 원문은 넘기지 않는다. */
    fun publish(context: Context): RelayConfig {
        val config = load(context)
        RemoteWebState.store.update {
            it.copy(relayUrl = config.relayUrl, relayConfigured = config.isConfigured)
        }
        return config
    }
}

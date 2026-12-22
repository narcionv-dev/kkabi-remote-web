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
    private const val KEY_BLOCK_CAPTURE = "block_capture"

    private fun prefs(context: Context) =
        context.applicationContext.getSharedPreferences(PREFS, Context.MODE_PRIVATE)

    fun load(context: Context): RelayConfig = RelayConfig(
        relayUrl = prefs(context).getString(KEY_URL, "").orEmpty(),
        tokenConfigured = !SecretStoreFactory.get(context).getToken().isNullOrBlank(),
    )

    /**
     * 화면 캡처 차단 토글(`screenshot` 명령 거부). 기본은 허용하지만, 비밀번호 입력 같은
     * 민감 화면이 걱정되면 설정에서 켜 둔다. 켜면 명령은 이유와 함께 거부된다.
     */
    fun isCaptureBlocked(context: Context): Boolean = prefs(context).getBoolean(KEY_BLOCK_CAPTURE, false)

    fun setCaptureBlocked(context: Context, blocked: Boolean) {
        prefs(context).edit().putBoolean(KEY_BLOCK_CAPTURE, blocked).apply()
    }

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

    /**
     * 현재 설정을 앱 상태(화면·알림)에 반영한다. 토큰 원문은 넘기지 않는다.
     * v0.7.0 — 토큰 저장소 백엔드(`encrypted`/`memory`/`unknown`)만 함께 알린다. `memory`면 앱을 끄면
     * 토큰이 사라지므로 화면·`state`에 경고를 띄운다(`secretBackend="memory"`).
     */
    fun publish(context: Context): RelayConfig {
        val config = load(context)
        val backend = runCatching { SecretStoreFactory.get(context).backend }.getOrDefault("unknown")
        RemoteWebState.store.update {
            it.copy(relayUrl = config.relayUrl, relayConfigured = config.isConfigured, secretBackend = backend)
        }
        return config
    }
}

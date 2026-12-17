package com.kkabi.remoteweb.web

import android.content.Context
import com.kkabi.remoteweb.state.RemoteMode

/**
 * 동작 모드(활성/저전력 대기) 저장소.
 *
 * `sleep`·`standby`로 내려간 모드가 화면 회전·프로세스 재시작 뒤에도 유지되게 한다.
 * 비밀이 아니라 일반 SharedPreferences에 둔다. 저장값이 없으면 [RemoteMode.DEFAULT](활성)다.
 */
object RemoteModeStore {

    private const val PREFS = "remote_mode_settings"
    private const val KEY_MODE = "mode"

    private fun prefs(context: Context) =
        context.applicationContext.getSharedPreferences(PREFS, Context.MODE_PRIVATE)

    fun load(context: Context): RemoteMode =
        RemoteMode.fromName(prefs(context).getString(KEY_MODE, null)) ?: RemoteMode.DEFAULT

    fun save(context: Context, mode: RemoteMode) {
        prefs(context).edit().putString(KEY_MODE, mode.name).apply()
    }
}

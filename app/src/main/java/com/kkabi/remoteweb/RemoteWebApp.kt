package com.kkabi.remoteweb

import android.app.Application
import com.kkabi.remoteweb.relay.RelaySettings
import com.kkabi.remoteweb.state.RemoteWebState
import com.kkabi.remoteweb.web.RemoteSettings
import com.kkabi.remoteweb.web.RemoteWebContainer

class RemoteWebApp : Application() {

    override fun onCreate() {
        super.onCreate()
        RemoteWebContainer.install(this)
        val savedMode = RemoteSettings.loadUserAgentMode(this)
        val lastUrl = RemoteSettings.loadLastUrl(this)
        RemoteWebContainer.setUserAgentMode(savedMode, reload = false)
        val lightMode = RemoteSettings.loadLightMode(this)
        RemoteWebContainer.applyLightMode(lightMode, persist = false)
        RemoteWebState.store.update { it.copy(uaMode = savedMode, url = lastUrl, lightMode = lightMode) }
        // 중계 설정은 "설정됨/미설정"만 상태로 올린다(토큰 원문은 SecretStore에만).
        RelaySettings.publish(this)
    }
}

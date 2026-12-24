package com.kkabi.remoteweb.state

import java.lang.ref.WeakReference

/**
 * v0.8.5 — 서비스의 안전한 깨우기 요청을 살아 있는 Activity 창으로 넘기는 다리.
 *
 * 서비스는 Activity·Window 참조를 갖지 않는다는 규칙(v0.4.0)을 지키려고 여기에는
 * [WeakReference] 만 둔다. Activity 는 `onCreate` 에서 등록하고 `onDestroy` 에서 해제하며,
 * 등록된 창에 `setShowWhenLocked(true)` + `setTurnScreenOn(true)`(API 26 은 같은 뜻의 창 플래그)을
 * 적용하는 일과 메인 스레드로 넘기는 일은 Activity 쪽 [Host] 콜백이 맡는다.
 *
 * Activity 가 이미 사라졌으면 [request] 는 false 를 돌려주고 아무 일도 하지 않는다(깨우기 WakeLock 은
 * 서비스가 따로 잡는다).
 */
object ScreenWakeWindow {

    fun interface Host {
        fun onSafeWakeupRequested()
    }

    @Volatile
    private var hostRef: WeakReference<Host>? = null

    fun register(host: Host) {
        hostRef = WeakReference(host)
    }

    fun unregister(host: Host) {
        if (hostRef?.get() === host) hostRef = null
    }

    /** 등록된 창에 안전한 깨우기 표시를 요청한다. 살아 있는 Activity 창이 없으면 false. */
    fun request(): Boolean {
        val host = hostRef?.get() ?: return false
        return runCatching {
            host.onSafeWakeupRequested()
            true
        }.getOrDefault(false)
    }

    /** 테스트·정리용 — 등록을 비운다. */
    fun clear() {
        hostRef = null
    }
}

package com.kkabi.remoteweb.relay

/**
 * 서비스 시작 인텐트 해석.
 *
 * `START_STICKY`로 시스템이 서비스를 되살릴 때는 **인텐트가 null**로 온다. 그때 아무 것도 하지 않으면
 * 서비스는 떠 있지만 아무 페이지도 열려 있지 않고 폴링만 도는 반쪽 상태가 된다.
 * 마지막 주소를 복구해 다시 열어 주는 판단을 여기(순수 함수)에서 한다.
 *
 * `ACTION_STOP`은 WebView를 만들기 전에 먼저 걸러야 한다 — 중지 요청이 WebView 생성·재생을
 * 일으키면 안 되기 때문이다.
 */
sealed class ServiceStartAction {
    data object Stop : ServiceStartAction()

    /** 주소를 열고 서비스를 시작한다. [url]은 검증 전 원문(서비스가 `UrlValidator`로 확인). */
    data class Open(val url: String?) : ServiceStartAction()

    /** 인텐트 없이 되살아난 경우: 마지막 주소(있으면)를 다시 열고 폴링을 재개한다. */
    data class Resume(val lastUrl: String?) : ServiceStartAction()
}

object ServiceStartPlan {

    const val ACTION_START = "com.kkabi.remoteweb.action.START"
    const val ACTION_STOP = "com.kkabi.remoteweb.action.STOP"
    const val ACTION_OPEN = "com.kkabi.remoteweb.action.OPEN"

    fun decide(action: String?, extraUrl: String?, lastUrl: String?): ServiceStartAction {
        val saved = lastUrl?.trim()?.takeIf { it.isNotEmpty() }
        return when (action) {
            ACTION_STOP -> ServiceStartAction.Stop
            ACTION_OPEN -> ServiceStartAction.Open(extraUrl)
            null, "" -> ServiceStartAction.Resume(saved)
            else -> ServiceStartAction.Resume(saved)
        }
    }
}

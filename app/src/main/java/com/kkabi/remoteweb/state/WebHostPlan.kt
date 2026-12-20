package com.kkabi.remoteweb.state

/**
 * WebView를 **어디에 둘지** 정하는 순수 판단.
 *
 * v0.4.0에서 화면 표시 회귀가 났던 지점을 한 곳에 모았다. 서비스가 WebView를 만들 시점과
 * 화면이 상태를 그릴 시점이 서로 다르기 때문에, 두 쪽이 같은 WebView를 서로 다른 호스트로
 * 옮기려 들면 `removeView`/`addView`가 반복되어 **깜빡임·포커스 손실**이 나고, 반대로
 * 아무도 붙이지 않으면 화면이 **빈 검정 영역**으로 남는다.
 *
 * 그래서 판단을 boolean 입력만 받는 순수 함수로 두고(Activity·Window 참조 없음 — 누수 0),
 * 이미 원하는 자리에 있으면 [WebHostAction.LEAVE]를 돌려 **아무 것도 하지 않게** 한다.
 */
enum class WebHostAction {
    /** 화면(Activity) 자리에 붙인다. */
    ATTACH_SCREEN,

    /** 서비스가 소유한 오프스크린 호스트로 옮긴다. */
    PARK_OFFSCREEN,

    /** 지금 자리가 맞다 — `removeView`/`addView`를 하지 않는다(깜빡임·포커스 손실 방지). */
    LEAVE,
}

object WebHostPlan {

    /**
     * 화면이 상태를 그릴 때([com.kkabi.remoteweb.ui.MainActivity] `render`).
     *
     * 서비스가 실행 중(`phase` STARTING·RUNNING)이고 WebView가 살아 있고 화면이 앞에 있을 때만
     * 화면 자리에 붙인다. 이미 붙어 있으면 [WebHostAction.LEAVE] — 상태 갱신은 폴링 주기(0.75~7초)와
     * 명령마다 여러 번 오므로 여기서 매번 옮기면 화면이 흔들린다.
     *
     * `screenActive == false`(뒤로 간 화면에 늦게 도착한 상태 갱신)이면 붙이지 않는다 —
     * `onStop`이 이미 [WebHostAction.PARK_OFFSCREEN]으로 옮겨 둔 WebView를 화면으로 되돌리면
     * 백그라운드 유지가 깨진다.
     */
    fun onRender(
        running: Boolean,
        alive: Boolean,
        screenActive: Boolean,
        onScreen: Boolean,
    ): WebHostAction = when {
        !alive -> WebHostAction.LEAVE
        !screenActive -> WebHostAction.LEAVE
        !running -> WebHostAction.LEAVE
        onScreen -> WebHostAction.LEAVE
        else -> WebHostAction.ATTACH_SCREEN
    }

    /**
     * 서비스가 WebView를 얻은 직후(`ensureWebView`).
     *
     * 새로 만든 WebView(부모 없음)는 서비스 오프스크린 호스트에 먼저 붙여 크기를 갖게 한다
     * (화면이 없어도 렌더링·캡처 가능). **화면에 이미 붙어 있으면 떼어내지 않는다** — 앱을 보는
     * 중에 서비스를 다시 시작하거나 주소를 열어도(ACTION_START·ACTION_OPEN) 화면에서 WebView가
     * 잠깐 사라졌다 돌아오는 일이 없다. 이미 오프스크린 호스트에 있으면 역시 그대로 둔다.
     */
    fun onServiceObtain(
        alive: Boolean,
        onScreen: Boolean,
        onParkHost: Boolean,
    ): WebHostAction = when {
        !alive -> WebHostAction.LEAVE
        onScreen -> WebHostAction.LEAVE
        onParkHost -> WebHostAction.LEAVE
        else -> WebHostAction.PARK_OFFSCREEN
    }
}

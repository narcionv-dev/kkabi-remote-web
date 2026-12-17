package com.kkabi.remoteweb.state

/**
 * 지금 앱 화면(Activity)이 앞에 보이는지에 대한 프로세스 공용 값.
 *
 * `state` 명령의 `activityVisible`과 화면 꺼짐 방지 판단에 쓴다. **Activity·Window 객체는
 * 절대 담지 않고 boolean 하나만** 둔다 — 서비스·폴러·명령 실행기가 화면을 붙잡아
 * RAM 누수를 만들지 않게 하기 위해서다.
 */
object ActivityVisibility {

    @Volatile
    private var visibleNow: Boolean = false

    val visible: Boolean get() = visibleNow

    fun onActivityStarted() {
        visibleNow = true
    }

    fun onActivityStopped() {
        visibleNow = false
    }

    /** 테스트·프로세스 정리용. 실제 앱 흐름에서는 start/stop만 쓴다. */
    fun reset() {
        visibleNow = false
    }
}

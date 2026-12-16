package com.kkabi.remoteweb.state

/**
 * 알림 갱신 주기 제한. 재생 시간은 1초마다 바뀌므로 그대로 알림에 밀어 넣으면
 * 시스템 알림 큐를 계속 두드린다. 내용이 같으면 보내지 않고, 달라도 [minIntervalMillis] 안에는
 * 한 번만 보낸다. 강제 갱신([force])은 URL 변경처럼 즉시 보여야 하는 경우에 쓴다.
 */
class NotificationThrottle(private val minIntervalMillis: Long = 2_000L) {

    private var lastText: String? = null
    private var lastAt: Long = 0L

    fun shouldPublish(text: String, nowMillis: Long, force: Boolean = false): Boolean {
        if (force) {
            lastText = text
            lastAt = nowMillis
            return true
        }
        if (text == lastText) return false
        if (lastText != null && nowMillis - lastAt < minIntervalMillis) return false
        lastText = text
        lastAt = nowMillis
        return true
    }

    fun reset() {
        lastText = null
        lastAt = 0L
    }
}

package com.kkabi.remoteweb.state

import java.util.concurrent.atomic.AtomicBoolean

/**
 * 서비스 생명주기 상태 기계.
 *
 * 정리(`WebView.destroy()`, WakeLock 해제, `stopSelf()`)는 **한 번만** 돌아야 한다.
 * 알림의 중지 버튼, `onDestroy`, 시스템 강제 종료가 겹쳐 들어오는 경우가 흔하기 때문에
 * "지금 정리를 수행해야 하는가"를 이 클래스가 판단하고, 실제 정리는 호출한 쪽이 한다.
 */
class ServiceLifecycle {

    @Volatile
    var phase: ServicePhase = ServicePhase.IDLE
        private set

    private val cleaned = AtomicBoolean(false)

    /** 서비스 시작 요청. 이미 실행 중이면 단계를 유지한다. */
    fun startRequested(): ServicePhase {
        if (phase == ServicePhase.IDLE || phase == ServicePhase.STOPPING) {
            phase = ServicePhase.STARTING
            cleaned.set(false)
        }
        return phase
    }

    /** `startForeground()`가 끝난 뒤 호출. STARTING에서만 RUNNING으로 올린다. */
    fun foregroundStarted(): ServicePhase {
        if (phase == ServicePhase.STARTING) phase = ServicePhase.RUNNING
        return phase
    }

    /** 중지 요청. `true`면 호출한 쪽이 지금 정리를 수행한다(두 번째부터는 `false`). */
    fun stopRequested(): Boolean {
        if (phase == ServicePhase.IDLE) return false
        phase = ServicePhase.STOPPING
        return cleaned.compareAndSet(false, true)
    }

    /** `onDestroy`. 아직 정리하지 않았다면 `true`(시작한 적이 없으면 `false`). */
    fun destroyed(): Boolean {
        val wasActive = phase != ServicePhase.IDLE
        phase = ServicePhase.IDLE
        if (!wasActive) return false
        return cleaned.compareAndSet(false, true)
    }
}

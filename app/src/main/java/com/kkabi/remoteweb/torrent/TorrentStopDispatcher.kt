package com.kkabi.remoteweb.torrent

import java.util.concurrent.atomic.AtomicBoolean

/**
 * 서비스 정리 경로(`cleanup`·`onDestroy`·`onTimeout`)에서 부르는 [TorrentManager.stop]을
 * 메인 스레드 밖에서 **한 번만** 실행한다.
 *
 * `TorrentManager.stop()`은 엔진의 fastresume 플러시 대기와 엔진 스레드 join으로 수 초 걸릴 수 있어
 * 메인 스레드에서 부르면 블로킹·ANR 위험이 있다. WakeLock 해제 등 즉시 해야 할 정리는 호출한 쪽이
 * 먼저 하고, 실제 정지(엔진 정리·최종 저장)만 여기로 넘긴다.
 */
class TorrentStopDispatcher(
    private val launcher: (Runnable) -> Unit = { task -> Thread(task, STOP_THREAD_NAME).start() },
) {
    private val dispatched = AtomicBoolean(false)

    /** [manager]가 있으면 백그라운드에서 [TorrentManager.stop]을 실행한다. 두 번째부터는 아무것도 하지 않는다. */
    fun dispatch(manager: TorrentManager?) {
        if (manager == null) return
        if (!dispatched.compareAndSet(false, true)) return
        launcher(Runnable { runCatching { manager.stop() } })
    }

    companion object {
        const val STOP_THREAD_NAME = "torrent-stop"
    }
}

package com.kkabi.remoteweb.torrent

/** 토렌트 전용 `PARTIAL_WAKE_LOCK`에 대해 지금 해야 할 일. */
enum class TorrentWakeLockAction {
    ACQUIRE,
    RELEASE,
    NONE,
}

/**
 * 토렌트 WakeLock 정책(순수 Kotlin, 설계 `AI/DESIGN-torrent.md` §6.3).
 *
 * - 활성 작업(`metadata`·`downloading`)이 **있을 때만** 락을 잡는다.
 * - 완료·일시정지·제거로 활성 수가 0이 되는 순간 즉시 해제한다.
 * - `sleep`은 화면만 끄고 토렌트 상태를 바꾸지 않는다(다운로드 계속).
 * 실제 `PowerManager.WakeLock`은 `RemoteService`가 소유하고, 판단만 이 객체가 맡는다.
 */
object TorrentWakeLockPlan {

    fun shouldHold(activeCount: Int): Boolean = activeCount > 0

    /** 현재 활성 수와 락 유지 여부로 다음 동작을 정한다. */
    fun action(activeCount: Int, held: Boolean): TorrentWakeLockAction = when {
        activeCount > 0 && !held -> TorrentWakeLockAction.ACQUIRE
        activeCount <= 0 && held -> TorrentWakeLockAction.RELEASE
        else -> TorrentWakeLockAction.NONE
    }

    /** 1초 tick에서 타임아웃으로 락이 풀렸을 때 다시 잡아야 하는가. */
    fun shouldRenew(activeCount: Int, held: Boolean): Boolean = activeCount > 0 && !held

    /** `sleep`·`standby` 명령은 토렌트 다운로드를 멈추지 않는다(화면만 끈다). */
    fun sleepPausesTorrents(): Boolean = false

    /** 활성 작업 수 — `metadata`·`downloading`만 센다. */
    fun activeCountOf(tasks: List<TorrentTask>): Int = tasks.count { it.state.isActive }
}

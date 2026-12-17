package com.kkabi.remoteweb.torrent

import java.io.File
import java.util.concurrent.ConcurrentHashMap
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit

/**
 * [LibtorrentEngine]의 정지 경합 방지 상태 기계(순수 Kotlin).
 *
 * - `stop()`이 시작되면([beginStop]) `ACTIVE` → `STOPPING`이 되어 새 명령(`add`·`resume`·`remove` 등)은
 *   받지 않는다([acceptsCommands] = false).
 * - 그러나 정리([LibtorrentEngine.stopInternal])의 fastresume 플러시 구간에는 `SAVE_RESUME_DATA` 알림을
 *   계속 받아 파일로 저장하고([onSaveResumeData]), 요청한 저장 알림이 모두 도착할 때까지
 *   [awaitPendingSaves]로 기다린다(타임아웃 가드 포함).
 * - 세션 리스너를 뗀 뒤 [finishStop]으로 `STOPPED`가 되어 알림 수신도 닫는다([acceptsAlerts] = false).
 *
 * 이 분리가 없으면 `stop()` 첫 줄에서 상태를 세우는 순간 `alertListener`가 `SAVE_RESUME_DATA` 알림을
 * 버리거나 큐에 남은 `pause` 요청이 건너뛰어져, 서비스 종료 뒤 재시작 시 `torrent_resume`이
 * `no_resume_data`로 실패한다(PR #9 검수 차단 결함).
 */
class TorrentEngineLifecycle {

    enum class Phase { ACTIVE, STOPPING, STOPPED }

    @Volatile
    var phase: Phase = Phase.ACTIVE
        private set

    private val pendingSaves = ConcurrentHashMap<String, CountDownLatch>()

    /** 새 명령을 받아도 되는가 — `stop()`이 시작되면 false. */
    val acceptsCommands: Boolean get() = phase == Phase.ACTIVE

    /** 알림을 받아도 되는가 — 정지 정리(플러시) 중에도 true, [finishStop] 뒤 false. */
    val acceptsAlerts: Boolean get() = phase != Phase.STOPPED

    /** `stop()` 진입. 이미 정지 중이거나 끝났으면 false(여러 번 불러도 안전). */
    fun beginStop(): Boolean = synchronized(this) {
        if (phase != Phase.ACTIVE) return false
        phase = Phase.STOPPING
        true
    }

    /** 세션 리스너를 뗀 뒤: 알림 수신을 닫고 남은 대기가 있으면 깨운다. */
    fun finishStop() {
        synchronized(this) {
            if (phase != Phase.STOPPED) phase = Phase.STOPPED
        }
        for (id in pendingSaves.keys.toList()) {
            pendingSaves.remove(id)?.countDown()
        }
    }

    /** `saveResumeData()`를 요청하기 전에 등록한다 — 알림이 먼저 도착해 놓치는 경합을 막는다. */
    fun expectSave(id: String) {
        pendingSaves[id] = CountDownLatch(1)
    }

    /**
     * `SAVE_RESUME_DATA` 알림 처리: 유효한 데이터면 `session/<id>.fastresume`에 원자적으로 쓰고,
     * 대기 중인 저장 요청이 있으면 완료로 표시한다. 알림이 실패·빈 값이어도 대기는 풀어 준다.
     */
    fun onSaveResumeData(sessionDir: File, id: String, bytes: ByteArray?) {
        if (bytes != null && TorrentPolicy.isValidId(id) && bytes.isNotEmpty()) {
            writeFastResume(sessionDir, id, bytes)
        }
        pendingSaves.remove(id)?.countDown()
    }

    /**
     * 등록된 모든 저장 알림이 처리될 때까지 최대 [timeoutMillis] 기다린다.
     * 모두 끝나면 true, 시간이 다 되거나 인터럽트되면 false. 대기 목록은 비운다.
     */
    fun awaitPendingSaves(timeoutMillis: Long): Boolean {
        val deadline = System.nanoTime() + TimeUnit.MILLISECONDS.toNanos(timeoutMillis.coerceAtLeast(0L))
        var allDone = true
        for ((_, latch) in pendingSaves) {
            val remaining = deadline - System.nanoTime()
            if (remaining <= 0L) {
                allDone = false
                break
            }
            val done = try {
                latch.await(remaining, TimeUnit.NANOSECONDS)
            } catch (e: InterruptedException) {
                // 정지 정리는 남은 단계(리스너 해제·세션 정지)를 계속해야 하므로 인터럽트로 중단하지 않는다.
                allDone = false
                break
            }
            if (!done) {
                allDone = false
                break
            }
        }
        pendingSaves.clear()
        return allDone
    }

    /** `session/<id>.fastresume`에 임시 파일 쓰기 → rename(원자적 교체). */
    private fun writeFastResume(sessionDir: File, id: String, bytes: ByteArray): Boolean {
        return try {
            if (!sessionDir.exists() && !sessionDir.mkdirs()) return false
            val file = File(sessionDir, "$id.fastresume")
            val tmp = File(sessionDir, "$id.fastresume.tmp")
            tmp.writeBytes(bytes)
            if (!tmp.renameTo(file)) {
                file.delete()
                if (!tmp.renameTo(file)) return false
            }
            true
        } catch (e: Exception) {
            false
        }
    }
}

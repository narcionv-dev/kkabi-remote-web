package com.kkabi.remoteweb.torrent

import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit

/**
 * 단위 테스트용 대역 — `TorrentManagerTest`가 엔진·스케줄러·환경을 갈아 끼워
 * 수명주기(`stop()` 누수 0)·정책·복구·자동 일시정지를 검증한다.
 */

class FakeTorrentEngine : TorrentEngine {

    data class AddCall(val source: TorrentSource, val displayName: String?, val saveDir: String)
    data class RemoveCall(val id: String, val deleteFiles: Boolean)

    var startCount = 0
    var stopCount = 0
    var snapshotCount = 0
    var startThrows: Throwable? = null

    val addCalls = mutableListOf<AddCall>()
    val pauseCalls = mutableListOf<String>()
    val resumeCalls = mutableListOf<String>()
    val removeCalls = mutableListOf<RemoveCall>()

    /** 호출 순서 기록 — stop 전에 접수된 pause가 stop보다 먼저 실행되는지 확인한다. */
    val callLog = mutableListOf<String>()

    /** 테스트에서 stop을 붙잡아 둘 때 쓴다(백그라운드 정지 확인용). */
    var stopEntered: CountDownLatch? = null
    var stopBlockLatch: CountDownLatch? = null
    var stopReturned: CountDownLatch? = null

    var addResponder: (TorrentSource, String?, String) -> TorrentResult<TorrentAddResult> =
        { source, name, _ ->
            val id = TorrentPolicy.taskIdForMagnet(source.rawUri)
                ?: if (source is TorrentSource.HttpsTorrent) "a1b2c3d4e5f6" else null
            if (id == null) {
                TorrentResult.Failure(TorrentFailure("마그넷 정보 해시를 읽지 못했습니다"))
            } else {
                TorrentResult.Success(TorrentAddResult(id, duplicate = false, state = TorrentState.METADATA, name = name))
            }
        }

    var snapshotProvider: () -> TorrentSnapshot = { TorrentSnapshot() }

    /** true면 콜백을 바로 부르지 않고 [pendingAddCallbacks]에 쌓아 둔다. */
    var deferAddCallback = false
    val pendingAddCallbacks = mutableListOf<(TorrentResult<TorrentAddResult>) -> Unit>()

    /** true면 스냅샷 콜백을 [pendingSnapshotCallbacks]에 쌓아 둔다(늦은 콜백 모의). */
    var deferSnapshotCallback = false
    val pendingSnapshotCallbacks = mutableListOf<(TorrentSnapshot) -> Unit>()

    val pauseFailures = ArrayDeque<String>()
    val resumeFailures = ArrayDeque<String>()
    var removeFailure: String? = null

    override fun start() {
        startCount += 1
        callLog += "start"
        startThrows?.let { throw it }
    }

    override fun add(
        source: TorrentSource,
        displayName: String?,
        saveDir: String,
        callback: (TorrentResult<TorrentAddResult>) -> Unit,
    ) {
        addCalls += AddCall(source, displayName, saveDir)
        val result = addResponder(source, displayName, saveDir)
        if (deferAddCallback) pendingAddCallbacks += callback else callback(result)
    }

    override fun snapshot(callback: (TorrentSnapshot) -> Unit) {
        snapshotCount += 1
        val snapshot = snapshotProvider()
        if (deferSnapshotCallback) pendingSnapshotCallbacks += callback else callback(snapshot)
    }

    override fun pause(id: String, callback: (TorrentResult<Unit>) -> Unit) {
        pauseCalls += id
        callLog += "pause:$id"
        val failure = pauseFailures.removeFirstOrNull()
        if (failure != null) callback(TorrentResult.Failure(TorrentFailure(failure))) else callback(TorrentResult.Success(Unit))
    }

    override fun resume(id: String, callback: (TorrentResult<Unit>) -> Unit) {
        resumeCalls += id
        callLog += "resume:$id"
        val failure = resumeFailures.removeFirstOrNull()
        if (failure != null) callback(TorrentResult.Failure(TorrentFailure(failure))) else callback(TorrentResult.Success(Unit))
    }

    override fun remove(id: String, deleteFiles: Boolean, callback: (TorrentResult<Boolean>) -> Unit) {
        removeCalls += RemoveCall(id, deleteFiles)
        callLog += "remove:$id"
        val failure = removeFailure
        if (failure != null) callback(TorrentResult.Failure(TorrentFailure(failure))) else callback(TorrentResult.Success(deleteFiles))
    }

    override fun stop() {
        stopCount += 1
        callLog += "stop"
        stopEntered?.countDown()
        stopBlockLatch?.await(2, TimeUnit.SECONDS)
        stopReturned?.countDown()
    }
}

/**
 * 결정적 스케줄러 — `post`는 기본 즉시 실행(재진입 없음), `postDelayed`는 가상 시계에 쌓아
 * [advance]로만 돌린다. [deferPosts]를 켜면 `post`도 [drainPosts] 전까지 쌓아 둔다.
 */
class TestScheduler : TorrentScheduler {

    private data class Timer(val due: Long, val seq: Long, val task: Runnable)

    var now: Long = 0L
    private var sequence: Long = 0L
    private val timers = mutableListOf<Timer>()
    private val queuedPosts = ArrayDeque<Runnable>()

    var deferPosts: Boolean = false

    override fun post(task: Runnable) {
        if (deferPosts) queuedPosts.addLast(task) else task.run()
    }

    override fun postDelayed(task: Runnable, delayMillis: Long) {
        timers += Timer(now + delayMillis, sequence++, task)
    }

    override fun removeCallbacks(task: Runnable) {
        timers.removeAll { it.task === task }
        queuedPosts.removeAll { it === task }
    }

    fun drainPosts(max: Int = 1_000) {
        var guard = 0
        while (queuedPosts.isNotEmpty() && guard++ < max) {
            queuedPosts.removeFirst().run()
        }
    }

    /** 가상 시계를 [millis]만큼 진행하면서 그동안 만기가 된 타이머를 순서대로 실행한다. */
    fun advance(millis: Long, maxSteps: Int = 1_000) {
        val target = now + millis
        var steps = 0
        while (steps++ < maxSteps) {
            drainPosts()
            val next = timers.filter { it.due <= target }
                .minWithOrNull(compareBy<Timer>({ it.due }, { it.seq }))
                ?: break
            timers.remove(next)
            now = next.due
            next.task.run()
        }
        drainPosts()
        now = target
    }

    fun pendingTimers(): Int = timers.size

    fun pendingPosts(): Int = queuedPosts.size
}

class FakeTorrentEnvironment : TorrentEnvironment {

    var wifiConnected: Boolean = true
    var wifiOnly: Boolean = true
    var freeSpaceBytes: Long = 20L * 1024 * 1024 * 1024
    var now: Long = 1_730_000_000_000L

    val summaries = mutableListOf<TorrentSummary?>()
    val activeEvents = mutableListOf<Boolean>()

    override fun wifiConnected(): Boolean = wifiConnected

    override fun wifiOnly(): Boolean = wifiOnly

    override fun freeSpaceBytes(): Long = freeSpaceBytes

    override fun onSummaryChanged(summary: TorrentSummary?) {
        summaries += summary
    }

    override fun onActiveChanged(active: Boolean) {
        activeEvents += active
    }

    override fun nowMillis(): Long = now
}

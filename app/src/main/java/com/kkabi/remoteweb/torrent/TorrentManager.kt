package com.kkabi.remoteweb.torrent

import com.kkabi.remoteweb.relay.CommandOutcome
import com.kkabi.remoteweb.relay.TorrentControl
import java.util.concurrent.atomic.AtomicBoolean

/**
 * 메인 스레드로 결과를 되돌리고 1초 타이머를 다는 창구(순수 Kotlin).
 * 운영 구현은 `RemoteService`의 메인 `Handler`를 감싸고, 단위 테스트는 가짜 구현을 쓴다.
 */
interface TorrentScheduler {
    fun post(task: Runnable)
    fun postDelayed(task: Runnable, delayMillis: Long)
    fun removeCallbacks(task: Runnable)
}

/**
 * `TorrentManager`가 바깥 세계(Android 서비스)에 묻는 값과 알리는 사건.
 * - Wi‑Fi 연결 여부(`ACCESS_NETWORK_STATE`만 사용, 위치 권한 없음)
 * - Wi‑Fi 전용 설정(기본 ON, `TorrentSettingsStore`)
 * - 저장소 여유 공간(`StatFs`)
 * - 요약 변화(화면·알림·`state` 응답용, 파일 이름·URI 없음)
 * - 활성 작업 유무 변화(토렌트 전용 WakeLock 획득/해제)
 */
interface TorrentEnvironment {
    fun wifiConnected(): Boolean
    fun wifiOnly(): Boolean
    fun freeSpaceBytes(): Long
    fun onSummaryChanged(summary: TorrentSummary?)
    fun onActiveChanged(active: Boolean)
    fun nowMillis(): Long = System.currentTimeMillis()
}

/**
 * 원격 토렌트 작업 관리자 — `RemoteService` 수명주기에 귀속되는 객체(설계 §6·§9).
 *
 * - Activity·Context를 저장하지 않는다. 저장 경로·스케줄러·환경 값은 생성자로만 받는다.
 * - 모든 상태 변경은 [scheduler]의 스레드(운영: 메인)에서만 한다. 엔진 콜백은 [scheduler]로 옮긴 뒤
 *   `stopped` 검사를 거쳐 응답하므로 **[stop] 뒤에는 늦게 온 콜백·타이머가 하나도 실행되지 않는다**.
 * - 엔진은 첫 `torrent_add`·`torrent_resume` 때 지연 시작한다(서비스 재시작 직후 자동으로 네트워크를
 *   쓰지 않는다). 복구된 작업은 `interrupted`(또는 사용자가 멈춘 `paused`, `completed`, `error`)로 남는다.
 * - 저장(`tasks.json`)은 [TorrentStore]가 원자적으로 쓰고, 원본 마그넷·URL은 저장하지 않는다.
 *
 * 결과 맵은 전부 [TorrentSnapshot.toStatusMap]/[TorrentAddResult.toSafeMap] 또는 정해진 요약 키만
 * 담는다 — URI·트래커·passkey·토큰은 어느 응답에도 들어가지 않는다.
 */
class TorrentManager(
    private val engine: TorrentEngine,
    private val store: TorrentStore,
    private val scheduler: TorrentScheduler,
    private val env: TorrentEnvironment,
) : TorrentControl {

    private val records = LinkedHashMap<String, TorrentRecord>()
    private val liveTasks = LinkedHashMap<String, TorrentTask>()
    private val sizeChecked = HashSet<String>()
    private val managerErrors = HashMap<String, String>()

    private var started = false
    private val stoppedFlag = AtomicBoolean(false)
    private val stopped: Boolean get() = stoppedFlag.get()

    private var engineStarted = false
    private var engineStartAttempted = false
    private var snapshotInFlight = false
    private var tickerScheduled = false

    private var lastSnapshot: TorrentSnapshot = TorrentSnapshot.EMPTY
    private var lastSummary: TorrentSummary? = null
    private var lastActive: Boolean = false

    private val ticker = Runnable { onTick() }

    // ---- 수명주기 ------------------------------------------------------------

    /** 작업 목록 복원(자동 재개 없음). 여러 번 불러도 한 번만 처리한다. */
    fun start() {
        if (started || stopped) return
        started = true
        val loaded = store.load()
        records.clear()
        for (record in loaded) {
            val recovered = record.copy(state = TorrentPolicy.recoveredState(record.state))
            records[recovered.id] = recovered
        }
        if (loaded.isNotEmpty()) saveRecords()
        publishSnapshot()
    }

    /**
     * 사용자가 고른 설정·상태를 응답하기 전에 매번 확인한다.
     * 서비스 `onTimeout`(Android 15 dataSync 6시간)에서 부른다 — 진행 중 작업을 안전하게 일시정지하고
     * 메타데이터를 저장한다. 리줌 데이터는 이어지는 [stop]에서 엔진이 저장한다.
     */
    fun pauseAllForTimeout() {
        if (stopped || !started) return
        var changed = false
        for ((id, record) in records.toList()) {
            if (!record.state.isActive) continue
            if (engineStarted) runCatching { engine.pause(id) {} }
            records[id] = record.copy(state = TorrentState.PAUSED, error = null)
            changed = true
        }
        if (changed) {
            saveRecords()
            publishSnapshot()
        }
    }

    /**
     * 서비스 정리 경로(`cleanup`·`onDestroy`·`onTimeout`)에서 **한 번만** 부른다(여러 번 불러도 안전).
     *
     * 순서: 타이머 취소 → 활성 작업 pause 요청 + `interrupted`로 저장 → 토렌트 락 해제 콜백 →
     * 엔진 정지(엔진이 리스너 해제·세션 정지·스레드 종료를 전담) → 최종 저장. 이 뒤로는 어떤
     * 콜백·타이머도 실행되지 않는다.
     *
     * 엔진 `pause`는 stop 전에 **먼저** 큐에 들어가 엔진 `stopInternal`의 fastresume 플러시보다 앞서
     * 실행된다(FIFO). 엔진의 플러시 대기·스레드 join으로 수 초 걸릴 수 있으므로 서비스는 이 함수를
     * 메인 스레드 밖(`TorrentStopDispatcher`)에서 부른다.
     */
    fun stop() {
        if (!stoppedFlag.compareAndSet(false, true)) return
        started = false
        scheduler.removeCallbacks(ticker)
        tickerScheduled = false
        var changed = false
        for ((id, record) in records.toList()) {
            if (record.state.isActive) {
                // 엔진이 살아 있으면 먼저 pause를 요청한다. 바로 뒤 engine.stop()이 와도 stop 전에
                // 접수된 pause는 엔진 큐에서 stopInternal보다 먼저 실행돼 건너뛰어지지 않는다.
                if (engineStarted) runCatching { engine.pause(id) {} }
                records[id] = record.copy(state = TorrentState.INTERRUPTED)
                changed = true
            }
        }
        saveRecords()
        if (lastActive) {
            lastActive = false
            runCatching { env.onActiveChanged(false) }
        }
        if (lastSummary != null) {
            lastSummary = null
            runCatching { env.onSummaryChanged(null) }
        }
        runCatching { engine.stop() }
        saveRecords()
        liveTasks.clear()
        snapshotInFlight = false
        lastSnapshot = TorrentSnapshot.EMPTY
        if (changed) managerErrors.clear()
    }

    // ---- 조회용(서비스·테스트) --------------------------------------------------

    /** 화면·알림·`state` 응답에 쓰는 요약. 작업이 없으면 null. */
    fun summary(): TorrentSummary? = lastSummary

    /** 지금 활성(`metadata`·`downloading`) 작업 수 — 토렌트 WakeLock 판단용. */
    fun activeCount(): Int = lastSnapshot.active

    /** 마지막으로 계산한 스냅샷(요약·작업 목록). */
    fun currentSnapshot(): TorrentSnapshot = lastSnapshot

    /** 저장된 작업 메타데이터 목록(사본). */
    fun records(): List<TorrentRecord> = records.values.toList()

    fun isEngineStarted(): Boolean = engineStarted

    // ---- TorrentControl 구현 --------------------------------------------------

    override fun add(uri: String, name: String?, callback: (CommandOutcome) -> Unit) {
        if (stopped) return
        val source = when (val checked = TorrentPolicy.checkSource(uri)) {
            is TorrentPolicy.SourceCheck.Invalid -> {
                callback(CommandOutcome.Failure(checked.reason))
                return
            }

            is TorrentPolicy.SourceCheck.Valid -> checked.source
        }
        val displayName = TorrentPolicy.sanitizeDisplayName(name)

        // 마그넷은 정보 해시를 미리 알 수 있으니 중복·상한보다 먼저 기존 작업을 돌려준다.
        if (source is TorrentSource.Magnet) {
            val knownId = TorrentPolicy.taskIdForMagnet(source.uri)
            val existing = knownId?.let { records[it] }
            if (existing != null) {
                callback(CommandOutcome.Success(duplicateAddResult(existing).toSafeMap()))
                return
            }
        }

        val decision = TorrentPolicy.evaluateAdd(
            tasks = currentTasks(),
            wifiOnly = env.wifiOnly(),
            wifiConnected = env.wifiConnected(),
            freeSpaceBytes = env.freeSpaceBytes(),
        )
        if (decision is TorrentPolicy.CapacityDecision.Reject) {
            callback(CommandOutcome.Failure(decision.reason))
            return
        }
        if (!ensureEngine()) {
            callback(CommandOutcome.Failure(ENGINE_START_FAILED))
            return
        }

        val saveRoot = store.downloadRoot.absolutePath
        engine.add(source, displayName, saveRoot) { result ->
            if (stopped) return@add
            scheduler.post(Runnable {
                if (stopped) return@Runnable
                when (result) {
                    is TorrentResult.Failure -> callback(CommandOutcome.Failure(result.failure.message))
                    is TorrentResult.Success -> {
                        val added = result.value
                        val existing = records[added.id]
                        if (added.duplicate || existing != null) {
                            val dup = TorrentAddResult(
                                id = added.id,
                                duplicate = true,
                                state = existing?.state ?: added.state,
                                name = existing?.name ?: added.name,
                                queued = added.queued,
                            )
                            callback(CommandOutcome.Success(dup.toSafeMap()))
                            return@Runnable
                        }
                        val record = TorrentPolicy.newRecord(
                            id = added.id,
                            displayName = added.name ?: displayName,
                            state = added.state,
                            addedAt = env.nowMillis(),
                        ) ?: run {
                            callback(CommandOutcome.Failure("작업 id가 올바르지 않습니다"))
                            return@Runnable
                        }
                        records[record.id] = record
                        liveTasks[record.id] = TorrentTask(
                            id = record.id,
                            name = record.name,
                            state = record.state,
                        )
                        managerErrors.remove(record.id)
                        sizeChecked.remove(record.id)
                        saveRecords()
                        publishSnapshot()
                        ensureTicker()
                        callback(CommandOutcome.Success(added.copy(name = record.name).toSafeMap()))
                        if (engineStarted) refreshSnapshot()
                    }
                }
            })
        }
    }

    override fun status(id: String?, callback: (CommandOutcome) -> Unit) {
        if (stopped) return
        if (id != null && !records.containsKey(id)) {
            callback(CommandOutcome.Failure("작업을 찾을 수 없습니다: $id"))
            return
        }
        if (!engineStarted) {
            callback(CommandOutcome.Success(statusMap(id)))
            return
        }
        refreshSnapshot { if (!stopped) callback(CommandOutcome.Success(statusMap(id))) }
    }

    override fun pause(id: String, callback: (CommandOutcome) -> Unit) {
        if (stopped) return
        val record = records[id]
        if (record == null) {
            callback(CommandOutcome.Failure("작업을 찾을 수 없습니다: $id"))
            return
        }
        if (record.state == TorrentState.COMPLETED || record.state == TorrentState.ERROR) {
            // 완료·오류 작업은 paused로 덮어쓰지 않는다 — 엔진 호출·상태 변경 없이 지금 상태를 돌려준다.
            callback(CommandOutcome.Success(stateResultMap(id, record.state)))
            return
        }
        if (!record.state.isActive) {
            // 이미 사용자가 멈췄거나 재시작으로 복구된 작업 — 엔진 호출 없이 사용자가 멈춘 상태로 남긴다.
            records[id] = record.copy(state = TorrentState.PAUSED, pausedByUser = true)
            saveRecords()
            publishSnapshot()
            callback(CommandOutcome.Success(stateResultMap(id, TorrentState.PAUSED)))
            return
        }
        if (!engineStarted) {
            records[id] = record.copy(state = TorrentState.PAUSED, pausedByUser = true, error = null)
            saveRecords()
            publishSnapshot()
            callback(CommandOutcome.Success(stateResultMap(id, TorrentState.PAUSED)))
            return
        }
        engine.pause(id) { result ->
            if (stopped) return@pause
            scheduler.post(Runnable {
                if (stopped) return@Runnable
                when (result) {
                    is TorrentResult.Failure -> callback(CommandOutcome.Failure(result.failure.message))
                    is TorrentResult.Success -> {
                        val current = records[id] ?: record
                        records[id] = current.copy(state = TorrentState.PAUSED, pausedByUser = true, error = null)
                        managerErrors.remove(id)
                        saveRecords()
                        publishSnapshot()
                        callback(CommandOutcome.Success(stateResultMap(id, TorrentState.PAUSED)))
                    }
                }
            })
        }
    }

    override fun resume(id: String, callback: (CommandOutcome) -> Unit) {
        if (stopped) return
        val record = records[id]
        if (record == null) {
            callback(CommandOutcome.Failure("작업을 찾을 수 없습니다: $id"))
            return
        }
        if (record.state.isActive) {
            callback(CommandOutcome.Success(stateResultMap(id, record.state)))
            return
        }
        TorrentPolicy.networkRejection(env.wifiOnly(), env.wifiConnected())?.let { reason ->
            callback(CommandOutcome.Failure(reason))
            return
        }
        if (TorrentPolicy.isLowSpace(env.freeSpaceBytes())) {
            callback(CommandOutcome.Failure("저장소 여유 공간이 부족합니다(최소 1GB 필요)"))
            return
        }
        val active = records.values.count { it.state.isActive }
        if (active >= TorrentLimits.MAX_ACTIVE_TASKS) {
            callback(
                CommandOutcome.Failure(
                    "동시 다운로드 ${TorrentLimits.MAX_ACTIVE_TASKS}개까지 — 하나를 일시정지·제거 후 추가하세요",
                ),
            )
            return
        }
        if (!ensureEngine()) {
            callback(CommandOutcome.Failure(ENGINE_START_FAILED))
            return
        }
        val previousLiveState = liveTasks[id]?.state
        val nextState = when (previousLiveState) {
            TorrentState.METADATA, TorrentState.DOWNLOADING -> previousLiveState
            else -> TorrentState.DOWNLOADING
        }
        engine.resume(id) { result ->
            if (stopped) return@resume
            scheduler.post(Runnable {
                if (stopped) return@Runnable
                when (result) {
                    is TorrentResult.Failure -> callback(CommandOutcome.Failure(result.failure.message))
                    is TorrentResult.Success -> {
                        val current = records[id] ?: record
                        records[id] = current.copy(state = nextState, pausedByUser = false, error = null)
                        managerErrors.remove(id)
                        // 크기 상한은 여유 공간이 바뀔 수 있으니 재개할 때 다시 확인한다.
                        sizeChecked.remove(id)
                        saveRecords()
                        publishSnapshot()
                        ensureTicker()
                        callback(CommandOutcome.Success(stateResultMap(id, nextState)))
                        refreshSnapshot()
                    }
                }
            })
        }
    }

    override fun remove(id: String, deleteFiles: Boolean, callback: (CommandOutcome) -> Unit) {
        if (stopped) return
        val record = records[id]
        if (record == null) {
            callback(CommandOutcome.Failure("작업을 찾을 수 없습니다: $id"))
            return
        }
        if (engineStarted) {
            engine.remove(id, deleteFiles) { result ->
                if (stopped) return@remove
                scheduler.post(Runnable {
                    if (stopped) return@Runnable
                    finishRemove(id, deleteFiles, result, callback)
                })
            }
        } else {
            val deleted = deleteFiles && store.deleteTaskFiles(id)
            store.deleteFastResume(id)
            finishRemove(id, deleteFiles, TorrentResult.Success(deleted), callback)
        }
    }

    private fun finishRemove(
        id: String,
        deleteFiles: Boolean,
        result: TorrentResult<Boolean>,
        callback: (CommandOutcome) -> Unit,
    ) {
        when (result) {
            is TorrentResult.Failure -> callback(CommandOutcome.Failure(result.failure.message))
            is TorrentResult.Success -> {
                records.remove(id)
                liveTasks.remove(id)
                sizeChecked.remove(id)
                managerErrors.remove(id)
                store.deleteFastResume(id)
                saveRecords()
                if (records.isEmpty()) {
                    scheduler.removeCallbacks(ticker)
                    tickerScheduled = false
                }
                publishSnapshot()
                val data = linkedMapOf<String, Any?>(
                    "id" to id,
                    "removed" to true,
                    "deletedFiles" to (deleteFiles && result.value),
                )
                data.putAll(summaryFields(lastSnapshot))
                callback(CommandOutcome.Success(data))
            }
        }
    }

    // ---- 엔진 시작·스냅샷 ---------------------------------------------------------

    private fun ensureEngine(): Boolean {
        if (engineStarted) return true
        if (engineStartAttempted && !engineStarted) return false
        engineStartAttempted = true
        return try {
            engine.start()
            engineStarted = true
            ensureTicker()
            true
        } catch (t: Throwable) {
            false
        }
    }

    private fun refreshSnapshot(onApplied: (() -> Unit)? = null) {
        if (stopped || !engineStarted) return
        snapshotInFlight = true
        engine.snapshot { snapshot ->
            if (stopped) return@snapshot
            scheduler.post(Runnable {
                snapshotInFlight = false
                if (stopped) return@Runnable
                applySnapshot(snapshot)
                onApplied?.invoke()
            })
        }
    }

    private fun ensureTicker() {
        if (stopped || !started || !engineStarted || records.isEmpty()) return
        if (tickerScheduled) return
        tickerScheduled = true
        scheduler.postDelayed(ticker, TICK_MILLIS)
    }

    private fun onTick() {
        tickerScheduled = false
        if (stopped || !started || !engineStarted) return
        runAutoPolicy()
        if (!snapshotInFlight) refreshSnapshot()
        ensureTicker()
    }

    /**
     * Wi‑Fi 끊김·여유 공간 부족을 1초마다 확인한다(설계 §6.5).
     * - Wi‑Fi 전용인데 연결이 없으면 활성 작업을 자동 일시정지(`error: Wi‑Fi 끊김으로 일시정지`).
     * - Wi‑Fi가 돌아오면 **자동 일시정지된 작업만** 자동 재개한다(사용자가 멈춘 작업은 그대로).
     * - 여유 공간이 1GiB 미만이면 활성 작업을 일시정지(`error: 저장소 여유 공간 부족`)하고 자동 재개하지 않는다.
     */
    private fun runAutoPolicy() {
        val wifiOnly = env.wifiOnly()
        val wifiConnected = env.wifiConnected()
        val freeSpace = env.freeSpaceBytes()
        var changed = false

        if (TorrentPolicy.shouldAutoPauseOnWifiLoss(wifiOnly, wifiConnected)) {
            for ((id, record) in records.toList()) {
                if (!record.state.isActive) continue
                if (engineStarted) runCatching { engine.pause(id) {} }
                records[id] = record.copy(state = TorrentState.PAUSED, pausedByUser = false, error = TorrentPolicy.ERROR_WIFI_LOST)
                changed = true
            }
        } else {
            for ((id, record) in records.toList()) {
                if (record.state != TorrentState.PAUSED || record.pausedByUser) continue
                if (record.error != TorrentPolicy.ERROR_WIFI_LOST) continue
                if (records.values.count { it.state.isActive } >= TorrentLimits.MAX_ACTIVE_TASKS) break
                if (engineStarted) runCatching { engine.resume(id) {} }
                records[id] = record.copy(state = TorrentState.DOWNLOADING, error = null)
                changed = true
            }
        }

        if (TorrentPolicy.isLowSpace(freeSpace)) {
            for ((id, record) in records.toList()) {
                if (!record.state.isActive) continue
                if (engineStarted) runCatching { engine.pause(id) {} }
                records[id] = record.copy(state = TorrentState.PAUSED, pausedByUser = false, error = TorrentPolicy.ERROR_LOW_SPACE)
                changed = true
            }
        }

        if (changed) {
            saveRecords()
            publishSnapshot()
        }
    }

    /**
     * 엔진 스냅샷을 작업 메타데이터에 반영한다.
     * - 엔진이 보고한 상태(완료·오류·진행)를 기록에 옮기고 메타데이터 도착 시 크기 상한(총 8GiB·여유 1.10배)을
     *   한 번 확인한다. 넘으면 엔진 작업을 일시정지하고 기록을 `error`로 남긴다.
     */
    private fun applySnapshot(engineSnapshot: TorrentSnapshot) {
        val byId = engineSnapshot.tasks.associateBy { it.id }
        for (record in records.values.toList()) {
            val live = byId[record.id] ?: continue
            liveTasks[record.id] = live
        }
        var changed = false
        for (record in records.values.toList()) {
            val live = byId[record.id] ?: continue
            var state = live.state
            var error = live.error
            var name = record.name

            val managerError = managerErrors[record.id]
            if (record.state == TorrentState.ERROR && managerError != null && record.error == managerError) {
                state = TorrentState.ERROR
                error = managerError
            }

            if (name == record.id && live.name.isNotBlank() && live.name != record.id) {
                name = TorrentPolicy.sanitizeDisplayName(live.name) ?: name
            }

            if (state.isActive && live.totalBytes > 0L && sizeChecked.add(record.id)) {
                val otherReserved = records.values
                    .filter { it.id != record.id }
                    .sumOf { other -> liveTasks[other.id]?.totalBytes ?: 0L }
                val decision = TorrentPolicy.evaluateSize(otherReserved, live.totalBytes, env.freeSpaceBytes())
                if (decision is TorrentPolicy.CapacityDecision.Reject) {
                    managerErrors[record.id] = decision.reason
                    runCatching { engine.pause(record.id) {} }
                    state = TorrentState.ERROR
                    error = decision.reason
                    liveTasks[record.id] = live.copy(state = TorrentState.ERROR, error = decision.reason)
                }
            }

            val sanitizedError = when (state) {
                TorrentState.ERROR -> TorrentPolicy.sanitizeError(error ?: record.error ?: "알 수 없는 오류")
                TorrentState.PAUSED, TorrentState.INTERRUPTED -> record.error?.let { TorrentPolicy.sanitizeError(it) }
                else -> null
            }?.takeIf { it.isNotBlank() }

            val next = record.copy(
                state = state,
                name = name,
                error = sanitizedError,
                pausedByUser = if (state == TorrentState.COMPLETED) false else record.pausedByUser,
            )
            if (next != record) {
                records[record.id] = next
                changed = true
            }
            liveTasks[record.id]?.let { currentLive ->
                val merged = currentLive.copy(
                    state = state,
                    name = next.name,
                    error = sanitizedError,
                    paused = state == TorrentState.PAUSED || state == TorrentState.INTERRUPTED || state == TorrentState.COMPLETED,
                )
                if (merged != currentLive) liveTasks[record.id] = merged
            }
        }
        if (changed) saveRecords()
        publishSnapshot()
    }

    // ---- 요약·응답 -------------------------------------------------------------

    private fun currentTasks(): List<TorrentTask> {
        val out = ArrayList<TorrentTask>(records.size)
        for (record in records.values) {
            val live = liveTasks[record.id]
            val completed = record.state == TorrentState.COMPLETED
            val active = record.state.isActive
            out += TorrentTask(
                id = record.id,
                name = record.name,
                state = record.state,
                progress = when {
                    completed -> 1.0
                    active -> (live?.progress ?: 0.0).coerceIn(0.0, 1.0)
                    else -> (live?.progress ?: 0.0).coerceIn(0.0, 1.0)
                },
                downloadRateBps = if (active) (live?.downloadRateBps ?: 0L).coerceAtLeast(0L) else 0L,
                uploadRateBps = if (active) (live?.uploadRateBps ?: 0L).coerceAtLeast(0L) else 0L,
                totalBytes = (live?.totalBytes ?: 0L).coerceAtLeast(0L),
                downloadedBytes = (live?.downloadedBytes ?: 0L).coerceAtLeast(0L),
                paused = record.state == TorrentState.PAUSED || record.state == TorrentState.INTERRUPTED,
                error = record.error,
            )
        }
        return out
    }

    private fun publishSnapshot() {
        if (stopped) return
        val tasks = currentTasks()
        val activeCount = tasks.count { it.state.isActive }
        val pausedCount = tasks.count { it.state == TorrentState.PAUSED || it.state == TorrentState.INTERRUPTED }
        val completedCount = tasks.count { it.state == TorrentState.COMPLETED }
        val errorCount = tasks.count { it.state == TorrentState.ERROR }
        val progress = if (activeCount > 0) {
            tasks.filter { it.state.isActive }.sumOf { it.progress } / activeCount
        } else if (tasks.isNotEmpty()) {
            tasks.sumOf { it.progress } / tasks.size
        } else {
            0.0
        }
        val snapshot = TorrentSnapshot(
            active = activeCount,
            paused = pausedCount,
            completed = completedCount,
            error = errorCount,
            total = tasks.size,
            progress = progress,
            downloadRateBps = tasks.filter { it.state.isActive }.sumOf { it.downloadRateBps },
            uploadRateBps = tasks.filter { it.state.isActive }.sumOf { it.uploadRateBps },
            wifiOnly = env.wifiOnly(),
            wifiConnected = env.wifiConnected(),
            freeSpaceBytes = env.freeSpaceBytes(),
            storageLimitBytes = TorrentLimits.TOTAL_LIMIT_BYTES,
            tasks = tasks,
            storage = store.storage,
        )
        lastSnapshot = snapshot

        val summary = if (snapshot.total > 0) snapshot.toSummary() else null
        if (summary != lastSummary) {
            lastSummary = summary
            runCatching { env.onSummaryChanged(summary) }
        }
        val active = activeCount > 0
        if (active != lastActive) {
            lastActive = active
            runCatching { env.onActiveChanged(active) }
        }
    }

    private fun statusMap(id: String?): Map<String, Any?> {
        val map = LinkedHashMap<String, Any?>(lastSnapshot.toStatusMap())
        if (id != null) {
            map["tasks"] = lastSnapshot.tasks.filter { it.id == id }.map { it.toSafeMap() }
        }
        return map
    }

    /** pause·resume·remove 결과 — `{ id, state, ...요약 }`(요약의 `paused`는 개수다). */
    private fun stateResultMap(id: String, state: TorrentState): Map<String, Any?> {
        val map = linkedMapOf<String, Any?>(
            "id" to id,
            "state" to state.wire,
        )
        map.putAll(summaryFields(lastSnapshot))
        return map
    }

    private fun summaryFields(snapshot: TorrentSnapshot): Map<String, Any?> = linkedMapOf(
        "active" to snapshot.active,
        "paused" to snapshot.paused,
        "completed" to snapshot.completed,
        "error" to snapshot.error,
        "total" to snapshot.total,
        "progress" to TorrentPolicy.roundProgress(snapshot.progress),
        "downloadRateBps" to snapshot.downloadRateBps.coerceAtLeast(0L),
        "uploadRateBps" to snapshot.uploadRateBps.coerceAtLeast(0L),
    )

    private fun duplicateAddResult(record: TorrentRecord): TorrentAddResult = TorrentAddResult(
        id = record.id,
        duplicate = true,
        state = record.state,
        name = record.name,
        queued = false,
    )

    private fun saveRecords() {
        if (!store.save(records.values.toList())) {
            // 저장 실패는 치명적이지 않다 — 메모리 목록으로 계속 동작하고 다음 기회에 다시 저장한다.
        }
    }

    companion object {
        const val TICK_MILLIS = 1_000L
        const val ENGINE_START_FAILED = "토렌트 엔진을 시작하지 못했습니다"
    }
}

package com.kkabi.remoteweb.torrent

import android.os.Handler
import android.os.HandlerThread
import org.libtorrent4j.AddTorrentParams
import org.libtorrent4j.AlertListener
import org.libtorrent4j.SessionManager
import org.libtorrent4j.SessionParams
import org.libtorrent4j.SettingsPack
import org.libtorrent4j.TorrentFlags
import org.libtorrent4j.TorrentHandle
import org.libtorrent4j.TorrentInfo
import org.libtorrent4j.TorrentStatus
import org.libtorrent4j.Vectors
import org.libtorrent4j.alerts.AddTorrentAlert
import org.libtorrent4j.alerts.Alert
import org.libtorrent4j.alerts.AlertType
import org.libtorrent4j.alerts.FileErrorAlert
import org.libtorrent4j.alerts.MetadataFailedAlert
import org.libtorrent4j.alerts.MetadataReceivedAlert
import org.libtorrent4j.alerts.SaveResumeDataAlert
import org.libtorrent4j.alerts.TorrentErrorAlert
import org.libtorrent4j.alerts.TorrentFinishedAlert
import org.libtorrent4j.swig.libtorrent
import org.libtorrent4j.swig.settings_pack
import java.io.ByteArrayOutputStream
import java.io.File
import java.net.HttpURLConnection
import java.net.URI
import java.net.URL
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean
import javax.net.ssl.HttpsURLConnection

/**
 * `libtorrent4j 2.1.0-38` 기반 [TorrentEngine] 구현(설계 `AI/DESIGN-torrent.md` §3.1·§4·§6·§9).
 *
 * - **전용 스레드 하나**: `HandlerThread("torrent-engine")`에서 libtorrent 호출을 모두 순차 실행한다.
 *   콜백은 이 스레드에서 정확히 한 번 불린다([TorrentManager]가 메인으로 옮긴다).
 * - **세션 설정**([TorrentSessionPolicy]): 업로드(시딩) 상한 16 KiB/s · 완료 시 자동 일시정지(시딩 안 함) ·
 *   UPnP/NAT‑PMP/LSD 비활성 · 리슨 포트 임시(0). 받은 파일은 열거나 실행하지 않는다.
 * - **민감 정보**: 마그넷·`.torrent` URL은 libtorrent에 넘기는 입력에만 쓰고, 오류 문구는
 *   [TorrentPolicy.sanitizeError]로 마스킹해 돌려준다. 로그에 URI·트래커·피어 IP를 남기지 않는다.
 * - **리줌 데이터**: `sessionDir/<id>.fastresume`(앱 내부)에만 저장하고, 재개 시 없으면 실패로 돌려준다.
 * - **[stop]**: 정지 요청(새 명령 거부) → 진행 중 핸들 `pause()`+`saveResumeData()` → `SAVE_RESUME_DATA`
 *   알림 수신·파일 저장 완료 대기(타임아웃 가드) → 알림 리스너 해제 → `SessionManager.stop()` →
 *   핸들러 스레드 종료·join(2초 뒤 interrupt) → 참조 해제. 플러시 대기·join으로 수 초 걸릴 수 있어
 *   서비스는 이 호출을 메인 스레드 밖(`TorrentStopDispatcher`)에서 한다. 여러 번 불러도 안전하며,
 *   정지 뒤에는 콜백·타이머가 하나도 남지 않는다.
 */
class LibtorrentEngine(
    rootDir: File,
    private val sessionDir: File,
) : TorrentEngine {

    private class EngineMeta(
        val id: String,
        val displayName: String?,
        var state: TorrentState = TorrentState.METADATA,
        var completed: Boolean = false,
        var error: String? = null,
        var errorState: Boolean = false,
        var pendingResume: ((TorrentResult<Unit>) -> Unit)? = null,
    )

    private val rootDir: File = rootDir

    /** 명령 수락 vs 알림 수신을 분리한 수명주기 게이트(정지 중에도 fastresume 알림은 받는다). */
    private val lifecycle = TorrentEngineLifecycle()

    /** 명령 접수와 `stop()`의 전이를 직렬화해, stop 전 접수분이 stopInternal보다 먼저 실행되게 한다. */
    private val commandLock = Any()

    @Volatile
    private var handlerThread: HandlerThread? = null

    @Volatile
    private var handler: Handler? = null

    @Volatile
    private var sessionManager: SessionManager? = null

    @Volatile
    private var listener: AlertListener? = null

    private var initialized = false
    private var initFailure: TorrentFailure? = null

    /** 엔진 스레드에서만 접근한다. */
    private val handles = LinkedHashMap<String, TorrentHandle>()
    private val metas = LinkedHashMap<String, EngineMeta>()

    private val alertListener = object : AlertListener {
        override fun types(): IntArray = HANDLED_ALERT_TYPES

        override fun alert(a: Alert<*>) {
            // 정지 정리(플러시) 중에도 SAVE_RESUME_DATA 알림은 받아 저장해야 한다.
            // lifecycle이 STOPPED가 된 뒤(리스너 해제 뒤)에만 알림을 거부한다.
            if (!lifecycle.acceptsAlerts) return
            runCatching { onAlert(a) }
        }
    }

    // ---- 공개 API -------------------------------------------------------------

    override fun start() {
        postCommand {
            if (!lifecycle.acceptsCommands) return@postCommand
            startInternal()
        }
    }

    override fun add(
        source: TorrentSource,
        displayName: String?,
        saveDir: String,
        callback: (TorrentResult<TorrentAddResult>) -> Unit,
    ) {
        val posted = postCommand {
            if (!lifecycle.acceptsCommands) return@postCommand
            addInternal(source, displayName, saveDir, callback)
        }
        if (!posted) {
            callback(TorrentResult.Failure(TorrentFailure("토렌트 엔진이 정지되었습니다", "stopped")))
        }
    }

    override fun snapshot(callback: (TorrentSnapshot) -> Unit) {
        postCommand {
            if (!lifecycle.acceptsCommands) return@postCommand
            snapshotInternal(callback)
        }
    }

    override fun pause(id: String, callback: (TorrentResult<Unit>) -> Unit) {
        // stop 전에 접수된 pause는 stopInternal보다 먼저(FIFO) 실행된다 — pauseAllForTimeout의
        // pause + fastresume 저장이 stop() 직후에도 건너뛰어지지 않는다. stop 뒤의 새 pause는 거절한다.
        val posted = postCommand {
            pauseInternal(id, callback)
        }
        if (!posted) {
            callback(TorrentResult.Failure(TorrentFailure("토렌트 엔진이 정지되었습니다", "stopped")))
        }
    }

    override fun resume(id: String, callback: (TorrentResult<Unit>) -> Unit) {
        val posted = postCommand {
            if (!lifecycle.acceptsCommands) return@postCommand
            resumeInternal(id, callback)
        }
        if (!posted) {
            callback(TorrentResult.Failure(TorrentFailure("토렌트 엔진이 정지되었습니다", "stopped")))
        }
    }

    override fun remove(id: String, deleteFiles: Boolean, callback: (TorrentResult<Boolean>) -> Unit) {
        val posted = postCommand {
            if (!lifecycle.acceptsCommands) return@postCommand
            removeInternal(id, deleteFiles, callback)
        }
        if (!posted) {
            callback(TorrentResult.Failure(TorrentFailure("토렌트 엔진이 정지되었습니다", "stopped")))
        }
    }

    private class StopTarget(val handler: Handler?, val thread: HandlerThread?, val latch: CountDownLatch?)

    override fun stop() {
        val target = synchronized(commandLock) {
            // 첫 호출만 진행한다(여러 번 불러도 안전). STOPPING이 되어도 알림 수신은 열어 둔다.
            if (!lifecycle.beginStop()) return
            val h = handler
            val t = handlerThread
            var latch: CountDownLatch? = null
            if (h != null) {
                val l = CountDownLatch(1)
                val posted = h.post {
                    runCatching { stopInternal() }
                    l.countDown()
                }
                if (posted) latch = l
            }
            StopTarget(h, t, latch)
        }
        val h = target.handler
        val t = target.thread
        if (h != null) {
            val finished = target.latch?.let { latch ->
                runCatching { latch.await(STOP_WAIT_MILLIS, TimeUnit.MILLISECONDS) }.getOrDefault(false)
            } ?: false
            // stopInternal이 끝난 게 확인됐을 때만 남은 큐를 버린다.
            // 타임아웃이면 stopInternal이 아직 큐에 있으므로 지우지 않고 quitSafely가 처리하게 둔다.
            if (finished) {
                runCatching { h.removeCallbacksAndMessages(null) }
            }
        }
        if (t != null) {
            runCatching { t.quitSafely() }
            runCatching { t.join(THREAD_JOIN_MILLIS) }
            if (t.isAlive) runCatching { t.interrupt() }
        }
        handler = null
        handlerThread = null
        sessionManager = null
        listener = null
        lifecycle.finishStop()
    }

    // ---- 내부: 시작·정지 ---------------------------------------------------------

    /**
     * 명령을 엔진 스레드 큐에 넣는다. [commandLock]으로 [stop]과 직렬화해, stop 전에 접수된 명령은
     * stop이 넣은 stopInternal보다 먼저(FIFO) 실행되고 stop이 시작된 뒤의 새 명령은 받지 않는다.
     */
    private fun postCommand(block: () -> Unit): Boolean {
        synchronized(commandLock) {
            if (!lifecycle.acceptsCommands) return false
            val h = ensureThreadLocked() ?: return false
            return h.post { runCatching { block() } }
        }
    }

    /** [commandLock] 안에서만 부른다. */
    private fun ensureThreadLocked(): Handler? {
        if (!lifecycle.acceptsCommands) return null
        handler?.let { return it }
        val thread = HandlerThread(THREAD_NAME).also { it.start() }
        handlerThread = thread
        val created = Handler(thread.looper)
        handler = created
        return created
    }

    private fun startInternal() {
        if (initialized) return
        initialized = true
        try {
            val policy = TorrentSessionPolicy.DEFAULT
            val settings = SettingsPack()
            settings.uploadRateLimit(policy.uploadLimitBps)
            settings.activeDownloads(policy.activeDownloads)
            settings.setBoolean(settings_pack.bool_types.enable_upnp.swigValue(), policy.upnpEnabled)
            settings.setBoolean(settings_pack.bool_types.enable_natpmp.swigValue(), policy.natpmpEnabled)
            settings.setBoolean(settings_pack.bool_types.enable_lsd.swigValue(), policy.lsdEnabled)
            settings.setEnableDht(policy.dhtEnabled)
            settings.listenInterfaces(policy.listenInterfaces)
            val createdListener = alertListener
            val created = SessionManager(false)
            created.addListener(createdListener)
            created.start(SessionParams(settings))
            listener = createdListener
            sessionManager = created
            initFailure = null
        } catch (e: UnsatisfiedLinkError) {
            initFailure = TorrentFailure("이 기기의 ABI에서 토렌트 엔진을 불러올 수 없습니다", "engine_unavailable")
        } catch (t: Throwable) {
            initFailure = TorrentFailure("토렌트 엔진을 시작하지 못했습니다", "engine_unavailable")
        }
    }

    private fun stopInternal() {
        // 1) 저장 요청 전에 대기를 등록한다 — 알림이 먼저 도착해 놓치는 경합을 막는다.
        val ids = handles.keys.toList()
        for (id in ids) lifecycle.expectSave(id)
        // 진행 중 작업을 멈추고 리줌 데이터를 요청한다 — SAVE_RESUME_DATA 알림이 fastresume 파일로 저장된다.
        // (stop()이 이미 시작됐어도 alertListener가 이 구간의 알림을 계속 받는다.)
        for (handle in handles.values) {
            runCatching { handle.pause() }
            runCatching { handle.saveResumeData() }
        }
        if (ids.isNotEmpty()) {
            // 알림이 파일을 다 쓸 때까지 기다린다(타임아웃 가드 — 못 받아도 아래 세션 정리는 계속한다).
            lifecycle.awaitPendingSaves(RESUME_FLUSH_TIMEOUT_MILLIS)
        }
        // 2) 리스너를 뗀 뒤 알림 수신을 닫고 세션을 멈춘다.
        val manager = sessionManager
        val currentListener = listener
        if (manager != null && currentListener != null) {
            runCatching { manager.removeListener(currentListener) }
        }
        lifecycle.finishStop()
        if (manager != null) {
            runCatching { manager.stop() }
        }
        handles.clear()
        metas.clear()
        sessionManager = null
        listener = null
        initialized = false
    }

    // ---- 내부: 추가 -----------------------------------------------------------

    private fun addInternal(
        source: TorrentSource,
        displayName: String?,
        saveDir: String,
        callback: (TorrentResult<TorrentAddResult>) -> Unit,
    ) {
        initFailure?.let {
            callback(TorrentResult.Failure(it))
            return
        }
        val manager = sessionManager
        if (manager == null) {
            callback(TorrentResult.Failure(TorrentFailure("토렌트 엔진이 준비되지 않았습니다", "engine_unavailable")))
            return
        }
        // 저장 폴더는 항상 생성자로 받은 rootDir/<id> 하나만 쓴다(명령 인자·사용자 입력 경로 없음).
        // [saveDir]는 계약상의 힌트이며 rootDir 밖 경로는 쓰지 않는다.
        if (saveDir.isNotBlank() && File(saveDir).absolutePath != rootDir.absolutePath) {
            callback(TorrentResult.Failure(TorrentFailure("저장 폴더가 올바르지 않습니다")))
            return
        }
        when (source) {
            is TorrentSource.Magnet -> addMagnet(manager, source.uri, displayName, callback)
            is TorrentSource.HttpsTorrent -> addHttpsTorrent(manager, source.url, displayName, callback)
        }
    }

    private fun addMagnet(
        manager: SessionManager,
        uri: String,
        displayName: String?,
        callback: (TorrentResult<TorrentAddResult>) -> Unit,
    ) {
        val params = try {
            AddTorrentParams.parseMagnetUri(uri)
        } catch (e: Throwable) {
            callback(TorrentResult.Failure(TorrentFailure("마그넷 주소를 해석하지 못했습니다")))
            return
        }
        val id = TorrentPolicy.taskIdFromHashHex(params.getInfoHashes().getBest().toHex())
        if (id == null) {
            callback(TorrentResult.Failure(TorrentFailure("마그넷 정보 해시를 읽지 못했습니다")))
            return
        }
        val existing = metas[id]
        if (existing != null || handles.containsKey(id)) {
            val state = existing?.errorState?.let { TorrentState.ERROR } ?: existing?.state ?: TorrentState.METADATA
            callback(
                TorrentResult.Success(
                    TorrentAddResult(
                        id = id,
                        duplicate = true,
                        state = if (existing?.completed == true) TorrentState.COMPLETED else state,
                        name = existing?.displayName ?: id,
                        queued = false,
                    ),
                ),
            )
            return
        }
        val dir = TorrentPolicy.taskDir(rootDir, id) ?: run {
            callback(TorrentResult.Failure(TorrentFailure("저장 폴더를 확인하지 못했습니다")))
            return
        }
        if (!dir.exists() && !dir.mkdirs()) {
            callback(TorrentResult.Failure(TorrentFailure("저장 폴더를 만들지 못했습니다")))
            return
        }
        try {
            params.setSavePath(dir.absolutePath)
            if (params.getName().isNullOrEmpty()) {
                params.setName(params.getInfoHashes().getBest().toHex())
            }
            metas[id] = EngineMeta(id = id, displayName = displayName)
            manager.swig().async_add_torrent(params.swig())
        } catch (t: Throwable) {
            metas.remove(id)
            callback(TorrentResult.Failure(TorrentFailure("마그넷을 추가하지 못했습니다")))
            return
        }
        callback(
            TorrentResult.Success(
                TorrentAddResult(
                    id = id,
                    duplicate = false,
                    state = TorrentState.METADATA,
                    name = displayName,
                    queued = false,
                ),
            ),
        )
    }

    private fun addHttpsTorrent(
        manager: SessionManager,
        url: String,
        displayName: String?,
        callback: (TorrentResult<TorrentAddResult>) -> Unit,
    ) {
        val bytes = try {
            fetchHttpsTorrent(url)
        } catch (e: FetchFailure) {
            callback(TorrentResult.Failure(TorrentFailure(e.reason)))
            return
        } catch (t: Throwable) {
            callback(TorrentResult.Failure(TorrentFailure("torrent 파일을 내려받지 못했습니다")))
            return
        }
        val info = try {
            TorrentInfo(bytes)
        } catch (t: Throwable) {
            callback(TorrentResult.Failure(TorrentFailure("토렌트 파일을 해석하지 못했습니다")))
            return
        }
        if (!info.isValid) {
            callback(TorrentResult.Failure(TorrentFailure("토렌트 파일이 올바르지 않습니다")))
            return
        }
        val id = TorrentPolicy.taskIdFromHashHex(info.infoHashes().getBest().toHex())
        if (id == null) {
            callback(TorrentResult.Failure(TorrentFailure("토렌트 정보 해시를 읽지 못했습니다")))
            return
        }
        val existing = metas[id]
        if (existing != null || handles.containsKey(id)) {
            val state = existing?.state ?: TorrentState.DOWNLOADING
            callback(
                TorrentResult.Success(
                    TorrentAddResult(
                        id = id,
                        duplicate = true,
                        state = if (existing?.completed == true) TorrentState.COMPLETED else state,
                        name = existing?.displayName ?: id,
                        queued = false,
                    ),
                ),
            )
            return
        }
        // 메타데이터 경로 탈출 차단(§5.3) — 앱에서 한 번 더 검사한다.
        val files = info.files()
        val paths = (0 until files.numFiles()).map { files.filePath(it) }
        when (val check = TorrentPolicy.validateMetadataPaths(paths)) {
            is TorrentPolicy.PathCheck.Invalid -> {
                callback(TorrentResult.Failure(TorrentFailure(check.reason, "unsafe_path")))
                return
            }

            TorrentPolicy.PathCheck.Valid -> Unit
        }
        val totalBytes = info.totalSize()
        if (totalBytes > TorrentLimits.PER_TASK_MAX_BYTES) {
            callback(TorrentResult.Failure(TorrentFailure("작업 하나의 최대 크기(4GB)를 넘습니다")))
            return
        }
        val dir = TorrentPolicy.taskDir(rootDir, id) ?: run {
            callback(TorrentResult.Failure(TorrentFailure("저장 폴더를 확인하지 못했습니다")))
            return
        }
        if (!dir.exists() && !dir.mkdirs()) {
            callback(TorrentResult.Failure(TorrentFailure("저장 폴더를 만들지 못했습니다")))
            return
        }
        val torrentName = TorrentPolicy.sanitizeDisplayName(info.name())
        val name = displayName ?: torrentName
        try {
            metas[id] = EngineMeta(id = id, displayName = name, state = TorrentState.DOWNLOADING)
            manager.download(info, dir)
        } catch (t: Throwable) {
            metas.remove(id)
            callback(TorrentResult.Failure(TorrentFailure("토렌트를 추가하지 못했습니다")))
            return
        }
        callback(
            TorrentResult.Success(
                TorrentAddResult(
                    id = id,
                    duplicate = false,
                    state = TorrentState.DOWNLOADING,
                    name = name,
                    queued = false,
                ),
            ),
        )
    }

    /** HTTPS만, 리다이렉트 최대 3회(https만), 본문 2MiB 상한. 받은 `.torrent` 바이트는 디스크에 남기지 않는다. */
    private fun fetchHttpsTorrent(url: String): ByteArray {
        var current = url
        for (hop in 0..TorrentLimits.MAX_REDIRECTS) {
            val uri = try {
                URI(current)
            } catch (e: Exception) {
                throw FetchFailure("torrent URL 형식이 올바르지 않습니다")
            }
            if (!uri.scheme.equals("https", ignoreCase = true) || uri.host.isNullOrEmpty() || !uri.userInfo.isNullOrEmpty()) {
                throw FetchFailure("torrent URL은 https:// 만 허용합니다")
            }
            if (current.length > TorrentLimits.MAX_TORRENT_URL_LENGTH) {
                throw FetchFailure("torrent URL이 너무 깁니다(최대 ${TorrentLimits.MAX_TORRENT_URL_LENGTH}자)")
            }
            val connection = try {
                (URL(current).openConnection() as? HttpsURLConnection)
                    ?: throw FetchFailure("torrent URL은 https:// 만 허용합니다")
            } catch (e: FetchFailure) {
                throw e
            } catch (e: Exception) {
                throw FetchFailure("torrent 파일을 내려받지 못했습니다")
            }
            connection.instanceFollowRedirects = false
            connection.connectTimeout = CONNECT_TIMEOUT_MILLIS
            connection.readTimeout = READ_TIMEOUT_MILLIS
            connection.setRequestProperty("Accept", "application/x-bittorrent, application/octet-stream")
            connection.setRequestProperty("User-Agent", "kkabi-remote-web")
            try {
                val code = connection.responseCode
                if (code in 300..399) {
                    val location = connection.getHeaderField("Location")
                        ?: throw FetchFailure("리다이렉트 주소가 없습니다")
                    if (hop >= TorrentLimits.MAX_REDIRECTS) throw FetchFailure("리다이렉트가 너무 많습니다")
                    current = try {
                        uri.resolve(location.trim()).toString()
                    } catch (e: Exception) {
                        throw FetchFailure("리다이렉트 주소가 올바르지 않습니다")
                    }
                    continue
                }
                if (code != HttpURLConnection.HTTP_OK) {
                    throw FetchFailure("torrent 파일을 내려받지 못했습니다(HTTP $code)")
                }
                val bytes = connection.inputStream.use { input ->
                    val out = ByteArrayOutputStream()
                    val buffer = ByteArray(16 * 1024)
                    while (true) {
                        val read = input.read(buffer)
                        if (read < 0) break
                        out.write(buffer, 0, read)
                        if (out.size() > TorrentLimits.MAX_TORRENT_FILE_BYTES) {
                            throw FetchFailure("torrent 파일이 너무 큽니다(최대 2MB)")
                        }
                    }
                    out.toByteArray()
                }
                if (bytes.isEmpty()) throw FetchFailure("torrent 파일이 비어 있습니다")
                return bytes
            } catch (e: FetchFailure) {
                throw e
            } catch (e: Exception) {
                throw FetchFailure("torrent 파일을 내려받지 못했습니다")
            } finally {
                runCatching { connection.disconnect() }
            }
        }
        throw FetchFailure("리다이렉트가 너무 많습니다")
    }

    // ---- 내부: 상태·제어 ---------------------------------------------------------

    private fun snapshotInternal(callback: (TorrentSnapshot) -> Unit) {
        val tasks = ArrayList<TorrentTask>(metas.size)
        for (meta in metas.values) {
            tasks += taskFor(meta)
        }
        val active = tasks.count { it.state.isActive }
        val paused = tasks.count { it.state == TorrentState.PAUSED || it.state == TorrentState.INTERRUPTED }
        val completed = tasks.count { it.state == TorrentState.COMPLETED }
        val error = tasks.count { it.state == TorrentState.ERROR }
        val progress = if (active > 0) {
            tasks.filter { it.state.isActive }.sumOf { it.progress } / active
        } else if (tasks.isNotEmpty()) {
            tasks.sumOf { it.progress } / tasks.size
        } else {
            0.0
        }
        val snapshot = TorrentSnapshot(
            active = active,
            paused = paused,
            completed = completed,
            error = error,
            total = tasks.size,
            progress = progress,
            downloadRateBps = tasks.filter { it.state.isActive }.sumOf { it.downloadRateBps },
            uploadRateBps = tasks.filter { it.state.isActive }.sumOf { it.uploadRateBps },
            tasks = tasks,
        )
        callback(snapshot)
    }

    private fun taskFor(meta: EngineMeta): TorrentTask {
        val handle = handles[meta.id]
        if (handle == null) {
            val state = when {
                meta.errorState -> TorrentState.ERROR
                meta.completed -> TorrentState.COMPLETED
                else -> meta.state
            }
            return TorrentTask(
                id = meta.id,
                name = meta.displayName ?: meta.id,
                state = state,
                paused = state == TorrentState.PAUSED || state == TorrentState.INTERRUPTED,
                error = meta.error,
            )
        }
        val status: TorrentStatus = runCatching { handle.status() }.getOrNull() ?: return TorrentTask(
            id = meta.id,
            name = meta.displayName ?: meta.id,
            state = meta.state,
            error = meta.error,
        )
        val pausedFlag = runCatching { status.flags().and_(TorrentFlags.PAUSED).non_zero() }.getOrDefault(false)
        val statusState = runCatching { status.state() }.getOrNull()
        val finished = meta.completed || runCatching { status.isFinished() || status.isSeeding() }.getOrDefault(false) ||
            statusState == TorrentStatus.State.FINISHED || statusState == TorrentStatus.State.SEEDING
        val hasError = runCatching { status.errorCode()?.isError() ?: false }.getOrDefault(false)
        if (hasError && meta.error == null) {
            val message = runCatching { status.errorCode()?.getMessage() }.getOrNull()
            meta.error = TorrentPolicy.sanitizeError(message).ifBlank { "토렌트 오류" }
            meta.errorState = true
        }
        if (meta.errorState) {
            runCatching { handle.pause() }
        }
        if (finished && !meta.completed) {
            // 시딩 기본 끔 — 완료되면 즉시 일시정지하고 리줌 데이터를 남긴다(자동 시딩 안 함).
            meta.completed = true
            meta.error = null
            meta.errorState = false
            runCatching { handle.pause() }
            runCatching { handle.saveResumeData() }
        }
        val hasMetadata = runCatching { status.hasMetadata() }.getOrDefault(false)
        val state = when {
            meta.errorState -> TorrentState.ERROR
            meta.completed || finished -> TorrentState.COMPLETED
            pausedFlag -> TorrentState.PAUSED
            !hasMetadata || statusState == TorrentStatus.State.DOWNLOADING_METADATA -> TorrentState.METADATA
            else -> TorrentState.DOWNLOADING
        }
        val rawName = runCatching { status.name() }.getOrNull().orEmpty()
        val name = meta.displayName
            ?: TorrentPolicy.sanitizeDisplayName(rawName)?.takeIf { it.isNotBlank() && !HEX_HASH.matches(it) }
            ?: meta.id
        val progress = if (state == TorrentState.COMPLETED) 1.0 else runCatching { status.progress().toDouble() }.getOrDefault(0.0).coerceIn(0.0, 1.0)
        val downloadRate = if (state.isActive) runCatching { status.downloadRate().toLong() }.getOrDefault(0L).coerceAtLeast(0L) else 0L
        val uploadRate = if (state.isActive) runCatching { status.uploadRate().toLong() }.getOrDefault(0L).coerceAtLeast(0L) else 0L
        val totalBytes = if (hasMetadata) runCatching { status.total().coerceAtLeast(0L) }.getOrDefault(0L) else 0L
        val downloadedBytes = runCatching { status.totalDone().coerceAtLeast(0L) }.getOrDefault(0L)
        return TorrentTask(
            id = meta.id,
            name = name,
            state = state,
            progress = progress,
            downloadRateBps = downloadRate,
            uploadRateBps = uploadRate,
            totalBytes = totalBytes,
            downloadedBytes = downloadedBytes,
            paused = state == TorrentState.PAUSED || state == TorrentState.INTERRUPTED || state == TorrentState.COMPLETED,
            error = meta.error,
        )
    }

    private fun pauseInternal(id: String, callback: (TorrentResult<Unit>) -> Unit) {
        val handle = handles[id]
        val meta = metas[id]
        if (handle == null && meta == null) {
            callback(TorrentResult.Failure(TorrentFailure("작업을 찾을 수 없습니다: $id", "not_found")))
            return
        }
        if (handle != null) {
            try {
                handle.pause()
                runCatching { handle.saveResumeData() }
            } catch (t: Throwable) {
                callback(TorrentResult.Failure(TorrentFailure("일시정지하지 못했습니다")))
                return
            }
        }
        meta?.let {
            // 완료·오류 상태는 pause로 paused에 덮어쓰지 않는다.
            if (it.completed || it.errorState) return@let
            it.error = null
            it.errorState = false
            it.state = TorrentState.PAUSED
        }
        callback(TorrentResult.Success(Unit))
    }

    private fun resumeInternal(id: String, callback: (TorrentResult<Unit>) -> Unit) {
        val once = AtomicBoolean(false)
        val reply: (TorrentResult<Unit>) -> Unit = { result ->
            if (once.compareAndSet(false, true)) callback(result)
        }
        val handle = handles[id]
        val meta = metas[id]
        if (handle != null) {
            try {
                meta?.let {
                    it.error = null
                    it.errorState = false
                    it.completed = false
                }
                handle.resume()
                reply(TorrentResult.Success(Unit))
            } catch (t: Throwable) {
                reply(TorrentResult.Failure(TorrentFailure("재개하지 못했습니다")))
            }
            return
        }
        // 재시작 뒤에는 핸들이 없다 — 내부 저장소의 리줌 데이터(fastresume)로만 이어 받는다.
        val resumeFile = File(sessionDir, "$id.fastresume")
        val bytes = runCatching { if (resumeFile.isFile) resumeFile.readBytes() else null }.getOrNull()
        if (bytes == null || bytes.isEmpty()) {
            reply(TorrentResult.Failure(TorrentFailure("다시 받을 정보가 없습니다 — torrent_add로 다시 추가해 주세요", "no_resume_data")))
            return
        }
        val params = try {
            val error = org.libtorrent4j.swig.error_code()
            val swigParams = libtorrent.read_resume_data_ex(Vectors.bytes2byte_vector(bytes), error)
            if (error.value() != 0 || swigParams == null) {
                reply(TorrentResult.Failure(TorrentFailure("리줌 데이터를 읽지 못했습니다", "bad_resume_data")))
                return
            }
            AddTorrentParams(swigParams)
        } catch (t: Throwable) {
            reply(TorrentResult.Failure(TorrentFailure("리줌 데이터를 읽지 못했습니다", "bad_resume_data")))
            return
        }
        val manager = sessionManager
        if (manager == null) {
            reply(TorrentResult.Failure(TorrentFailure("토렌트 엔진이 준비되지 않았습니다", "engine_unavailable")))
            return
        }
        val resumeId = TorrentPolicy.taskIdFromHashHex(params.getInfoHashes().getBest().toHex())
        if (resumeId != id) {
            reply(TorrentResult.Failure(TorrentFailure("리줌 데이터가 이 작업과 맞지 않습니다", "bad_resume_data")))
            return
        }
        val dir = TorrentPolicy.taskDir(rootDir, id)
        if (dir == null) {
            reply(TorrentResult.Failure(TorrentFailure("저장 폴더를 확인하지 못했습니다")))
            return
        }
        if (!dir.exists()) dir.mkdirs()
        val target = meta ?: EngineMeta(id = id, displayName = null).also { metas[id] = it }
        target.error = null
        target.errorState = false
        target.completed = false
        target.state = TorrentState.DOWNLOADING
        target.pendingResume = reply
        val handlerRef = handler
        val timeout = Runnable {
            if (target.pendingResume === reply) {
                target.pendingResume = null
                reply(TorrentResult.Failure(TorrentFailure("재개하지 못했습니다")))
            }
        }
        try {
            params.setSavePath(dir.absolutePath)
            params.setFlags(params.getFlags().and_(TorrentFlags.PAUSED.inv()))
            manager.swig().async_add_torrent(params.swig())
            handlerRef?.postDelayed(timeout, RESUME_ACK_TIMEOUT_MILLIS)
        } catch (t: Throwable) {
            target.pendingResume = null
            reply(TorrentResult.Failure(TorrentFailure("재개하지 못했습니다")))
        }
    }

    private fun removeInternal(id: String, deleteFiles: Boolean, callback: (TorrentResult<Boolean>) -> Unit) {
        val handle = handles.remove(id)
        metas.remove(id)
        val manager = sessionManager
        if (handle != null && manager != null) {
            runCatching { manager.remove(handle) }
        }
        runCatching { File(sessionDir, "$id.fastresume").delete() }
        val deleted = if (deleteFiles) {
            TorrentPolicy.deleteTaskDir(rootDir, id)
        } else {
            false
        }
        callback(TorrentResult.Success(deleted))
    }

    // ---- 내부: 알림 처리 ---------------------------------------------------------

    private fun onAlert(alert: Alert<*>) {
        when (alert.type()) {
            AlertType.ADD_TORRENT -> {
                val addAlert = alert as? AddTorrentAlert ?: return
                val handle = addAlert.handle()
                val errorMessage = runCatching {
                    val error = addAlert.error()
                    if (error != null && error.isError()) error.getMessage() else null
                }.getOrNull()
                postToEngine { onAdded(handle, errorMessage) }
            }

            AlertType.METADATA_RECEIVED -> {
                val metadataAlert = alert as? MetadataReceivedAlert ?: return
                val handle = metadataAlert.handle()
                postToEngine { onMetadataReceived(handle) }
            }

            AlertType.METADATA_FAILED -> {
                val failed = alert as? MetadataFailedAlert ?: return
                val handle = failed.handle()
                postToEngine { markError(handle, "메타데이터를 받지 못했습니다") }
            }

            AlertType.TORRENT_FINISHED -> {
                val finished = alert as? TorrentFinishedAlert ?: return
                val handle = finished.handle()
                postToEngine { onFinished(handle) }
            }

            AlertType.TORRENT_ERROR -> {
                val error = alert as? TorrentErrorAlert ?: return
                val handle = error.handle()
                val message = runCatching { error.error()?.getMessage() }.getOrNull()
                postToEngine { markError(handle, TorrentPolicy.sanitizeError(message).ifBlank { "토렌트 오류" }) }
            }

            AlertType.FILE_ERROR -> {
                val fileError = alert as? FileErrorAlert ?: return
                val handle = fileError.handle()
                val message = runCatching { fileError.error()?.getMessage() }.getOrNull()
                postToEngine { markError(handle, TorrentPolicy.sanitizeError(message).ifBlank { "파일 오류" }) }
            }

            AlertType.SAVE_RESUME_DATA -> {
                val saved = alert as? SaveResumeDataAlert ?: return
                val handle = saved.handle()
                val id = idOf(handle) ?: return
                val bytes = runCatching { AddTorrentParams.writeResumeDataBuf(saved.params()) }.getOrNull()
                // 파일 저장 + 정지 정리 중이면 대기 중인 저장 완료 표시.
                lifecycle.onSaveResumeData(sessionDir, id, bytes)
            }

            else -> Unit
        }
    }

    private fun postToEngine(block: () -> Unit) {
        if (!lifecycle.acceptsCommands) return
        handler?.post { if (lifecycle.acceptsCommands) runCatching { block() } }
    }

    private fun onAdded(handle: TorrentHandle, errorMessage: String?) {
        val id = idOf(handle) ?: return
        if (!TorrentPolicy.isValidId(id)) return
        val meta = metas.getOrPut(id) { EngineMeta(id = id, displayName = null) }
        if (errorMessage != null) {
            meta.error = TorrentPolicy.sanitizeError(errorMessage).ifBlank { null }
            meta.errorState = true
            return
        }
        handles[id] = handle
        val pending = meta.pendingResume
        if (pending != null) {
            meta.pendingResume = null
            runCatching { handle.resume() }
            pending(TorrentResult.Success(Unit))
        }
    }

    private fun onMetadataReceived(handle: TorrentHandle) {
        val id = idOf(handle) ?: return
        val meta = metas[id] ?: return
        val info = runCatching { handle.torrentFile() }.getOrNull()
        if (info == null || !info.isValid) return
        val files = info.files()
        val paths = (0 until files.numFiles()).map { files.filePath(it) }
        when (val check = TorrentPolicy.validateMetadataPaths(paths)) {
            is TorrentPolicy.PathCheck.Invalid -> {
                meta.error = check.reason
                meta.errorState = true
                runCatching { handle.pause() }
                return
            }

            TorrentPolicy.PathCheck.Valid -> Unit
        }
        if (info.totalSize() > TorrentLimits.PER_TASK_MAX_BYTES) {
            meta.error = "작업 하나의 최대 크기(4GB)를 넘습니다"
            meta.errorState = true
            runCatching { handle.pause() }
            return
        }
    }

    private fun onFinished(handle: TorrentHandle) {
        val id = idOf(handle) ?: return
        val meta = metas[id] ?: return
        if (meta.completed) return
        meta.completed = true
        meta.error = null
        meta.errorState = false
        runCatching { handle.pause() }
        runCatching { handle.saveResumeData() }
    }

    private fun markError(handle: TorrentHandle, message: String) {
        val id = idOf(handle) ?: return
        val meta = metas[id] ?: return
        meta.error = TorrentPolicy.sanitizeError(message).ifBlank { "토렌트 오류" }
        meta.errorState = true
        runCatching { handle.pause() }
    }

    private fun idOf(handle: TorrentHandle): String? {
        return runCatching {
            val infoHashes = handle.status().getInfoHashes()
            TorrentPolicy.taskIdFromHashHex(infoHashes.getBest().toHex())
        }.getOrNull()
    }

    private class FetchFailure(val reason: String) : Exception(reason)

    companion object {
        private const val THREAD_NAME = "torrent-engine"
        private const val STOP_WAIT_MILLIS = 4_000L
        private const val THREAD_JOIN_MILLIS = 2_000L
        private const val RESUME_FLUSH_TIMEOUT_MILLIS = 1_500L
        private const val RESUME_ACK_TIMEOUT_MILLIS = 10_000L
        private const val CONNECT_TIMEOUT_MILLIS = 8_000
        private const val READ_TIMEOUT_MILLIS = 8_000
        private val HEX_HASH = Regex("^[0-9a-fA-F]{40,64}$")

        /** 알림 리스너에 등록하는 종류. `METADATA_*`·`SAVE_RESUME_DATA*`는 SessionManager가 특수 처리하므로 직접 지정해야 받는다. */
        private val HANDLED_ALERT_TYPES = intArrayOf(
            AlertType.ADD_TORRENT.swig(),
            AlertType.METADATA_RECEIVED.swig(),
            AlertType.METADATA_FAILED.swig(),
            AlertType.TORRENT_FINISHED.swig(),
            AlertType.TORRENT_ERROR.swig(),
            AlertType.FILE_ERROR.swig(),
            AlertType.SAVE_RESUME_DATA.swig(),
        )
    }
}

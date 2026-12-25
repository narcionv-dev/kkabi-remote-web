package com.kkabi.remoteweb.relay

import android.content.Context
import android.os.Build
import android.os.Handler
import android.os.Looper
import android.os.SystemClock
import android.view.InputDevice
import android.view.MotionEvent
import android.view.WindowInsets
import android.webkit.WebView
import com.kkabi.remoteweb.geometry.CoordinateMapper
import com.kkabi.remoteweb.geometry.CoordinateSpace
import com.kkabi.remoteweb.geometry.Point2
import com.kkabi.remoteweb.geometry.ViewportCache
import com.kkabi.remoteweb.state.LightModePolicy
import com.kkabi.remoteweb.state.PlaybackProbe
import com.kkabi.remoteweb.state.RemoteRingLog
import com.kkabi.remoteweb.state.RingLogKind
import com.kkabi.remoteweb.state.UrlCheck
import com.kkabi.remoteweb.torrent.TorrentLimits
import com.kkabi.remoteweb.web.FileUploadController
import com.kkabi.remoteweb.web.RemoteSettings
import com.kkabi.remoteweb.web.RemoteWebContainer
import com.kkabi.remoteweb.web.ScreenCapture
import java.io.File
import java.util.concurrent.Executors
import java.util.concurrent.ScheduledExecutorService
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicReference
import kotlin.math.roundToInt

/** 명령 실행기. [RelayPoller]가 폴링 스레드에서 부르고, 구현이 메인 스레드로 옮겨 실행한다. */
interface CommandRunner {
    fun run(command: RelayCommand, callback: (CommandOutcome) -> Unit)

    /**
     * 실행 중인 명령을 취소한다(v0.8.1 — poller 안전 타임아웃·서비스 중지 때 부른다).
     * 반환값은 취소할 실행을 찾았는지. 기본 구현은 할 일 없음(false).
     */
    fun cancel(commandId: String): Boolean = false
}

/**
 * 명령 실행기(v0.7.0 P0-4 좌표 탭 통일 · P0-2 state 타임아웃 fallback).
 *
 * WebView API는 전부 메인 스레드에서만 만질 수 있으므로 [run]은 곧바로 메인 핸들러로 넘긴다.
 * 결과 콜백은 한 번만 불린다(중복·늦은 콜백은 [OnceCallback]이 막는다).
 *
 * - **실제 좌표 탭**: `click`(selector·x/y)과 `tap_selector`는 모두 [WebScripts.tapSelectorScript]로
 *   요소를 뷰포트 가운데로 스크롤(`behavior:'instant'`)하고 `elementFromPoint`로 가림을 검증한 뒤,
 *   [CoordinateMapper] 한 곳에서 CSS→WEBVIEW→SCREEN 좌표를 바꿔 **네이티브 `MotionEvent`**
 *   (`InputDevice.SOURCE_TOUCHSCREEN`, `ACTION_DOWN` → 40~100ms 뒤 `ACTION_UP`)를
 *   `webView.dispatchTouchEvent()`로 보낸다. `MotionEvent`는 `finally`에서 반드시 `recycle()`한다.
 *   BLACK_OVERLAY(검정 덮개)가 표시 중이어도 WebView는 `VISIBLE`이고 이 직접 dispatch는 덮개를
 *   거치지 않으므로 그대로 전달된다.
 * - **명령 타임아웃**: 메인 핸들러가 아니라 전용 데몬 스레드(`cmd-timeout`)가 잰다 — WebView/메인이
 *   멈춰도 타임아웃이 확정되어 폴링이 이어진다. `batch` 스텝은 메인 스레드로 결과를 되돌린다.
 * - 전원·폴링 제어(`sleep`·`wake`·`standby`·`resume`·`oled`)는 WebView가 아니라 [DeviceControl]로 넘긴다.
 * 원격 토렌트 명령 5종은 [TorrentControl]로 넘긴다. 쿠키는 `CookieManager.flush()`로 디스크에만 쓰고,
 * 값은 응답·로그에 담지 않는다.
 */
class WebCommandRunner(
    private val context: Context,
    private val control: DeviceControl? = null,
    private val mainHandler: Handler = Handler(Looper.getMainLooper()),
    private val torrentControl: TorrentControl? = null,
    /** v0.8.0 — `upload_file` 파일 내려받기 창구(테스트에서는 가짜를 넣는다). */
    private val fileDownloader: RemoteFileDownloader = RelayFileDownloader(context),
) : CommandRunner {

    /** 실행 중인 명령 id별 취소 창구(v0.8.1, v0.8.4 경합 보강) — 결과가 한 번 닫히면 지운다. */
    private val cancelSlots = CancelSlotRegistry()

    override fun run(command: RelayCommand, callback: (CommandOutcome) -> Unit) {
        cancelSlots.register(command.id)
        val once = OnceCallback(delegate = { outcome ->
            cancelSlots.remove(command.id)
            callback(outcome)
        })
        mainHandler.post {
            try {
                execute(command, once)
            } catch (t: Throwable) {
                once.fail("실행 오류(${t.javaClass.simpleName})")
            }
        }
    }

    override fun cancel(commandId: String): Boolean = cancelSlots.cancel(commandId)

    private fun execute(command: RelayCommand, once: OnceCallback, allowLightRetry: Boolean = true) {
        val invalid = CommandParser.validate(command)
        if (invalid != null) {
            once.fail(invalid)
            return
        }
        when (command.cmd) {
            CommandName.OPEN -> open(command, once)
            CommandName.CLICK -> click(command, once, allowLightRetry)
            CommandName.TAP_SELECTOR -> tapSelector(command, once, allowLightRetry)
            CommandName.TYPE -> type(command, once, allowLightRetry)
            CommandName.SCROLL -> scroll(command, once, allowLightRetry)
            CommandName.EVAL -> eval(command, once)
            CommandName.STATE -> state(once)
            CommandName.SCREENSHOT -> screenshot(once)
            CommandName.SLEEP,
            CommandName.WAKE,
            CommandName.STANDBY,
            CommandName.RESUME,
            CommandName.OLED,
            -> power(command, once)
            CommandName.BATCH -> batch(command, once)
            CommandName.LIGHT_MODE -> lightMode(command, once)
            CommandName.TORRENT_ADD,
            CommandName.TORRENT_STATUS,
            CommandName.TORRENT_PAUSE,
            CommandName.TORRENT_RESUME,
            CommandName.TORRENT_REMOVE,
            -> torrent(command, once)
            CommandName.UPLOAD_FILE,
            CommandName.SET_FILE_INPUT,
            -> uploadFile(command, once)
        }
    }

    // ---- 원격 파일 업로드(v0.8.0 · v0.8.3 실제 터치 트리거) -------------------------

    /**
     * `upload_file`(별칭 `set_file_input`) — Worker에 올라간 파일을 받아 WebView 파일 선택기에 건넨다.
     *
     * 1. Worker `GET /file/:id`(Bearer)로 파일을 한 번 받아(IO 스레드) MIME·용량·base64·file_id를 다시 검증.
     *    KV 최종일관성 404는 `UploadFilePolicy.FILE_FETCH_RETRY_DELAYS_MS`(1·2·4·8·10·10·10초, 총 45초)로
     *    최대 8회 시도하며, 다운로드 상한([DOWNLOAD_TIMEOUT_MILLIS] 60초)이 그 창을 덮는다.
     *    타임아웃이 나면 작업 스레드를 인터럽트해 `Thread.sleep` 백오프도 즉시 중단한다.
     * 2. `cacheDir/remote_upload/<file_id>/<정제된 이름>`에 저장(앱 전용 캐시 — 저장소 권한 0).
     * 3. [RemoteWebContainer.fileUploads]에 장전(arm)하고 타임아웃(`timeout_ms`)을 건다.
     * 4. v0.8.3 — 파일 선택기를 **실제 터치**로 연다: `tap_selector`와 같은 경로로
     *    [WebScripts.fileChooserTapScript]가 요소(숨겨진 `input[type=file]`이면 연결된 `<label>`)를 뷰포트
     *    가운데로 스크롤해 CSS 좌표를 돌려주면 [CoordinateMapper]로 바꿔 [dispatchPointTap]
     *    (`MotionEvent` DOWN/UP)으로 누른다. Chromium WebView는 user activation 없는 JS `el.click()`으로는
     *    파일 선택기를 열지 않는다(실기기 2회 `15,000ms` 타임아웃 — v0.8.0~0.8.2의 `fileChooserTriggerScript`).
     *    화면에 보이는 파일 입력도 label도 없을 때만 JS `el.click()`을 마지막 수단으로 시도한다.
     *    → `onShowFileChooser`가 파일 Uri로 콜백을 채우고 성공 결과를 돌려준다.
     * 5. 실패·취소·시간 초과·예외 경로는 임시 파일을 즉시 지운다. 성공 시에는 WebView가 파일을 읽어 갈 시간을
     *    남기고 60초 뒤 `FileUploadController.purgeDueCleanups`가 지운다.
     *
     * 트리거 순서는 [FileChooserTriggerPlan.Sequence]로 강제한다 — **장전(ARMED) → 대상·좌표 확인(RESOLVED)
     * → 실제 터치(DISPATCHED) → 전달(DELIVERED)**. 장전 전에 터치하면 `onShowFileChooser`가 빈손으로 불려
     * `onReceiveValue(null)`로 닫히고, 좌표 확인 전에 터치하면 엉뚱한 곳을 누르게 된다.
     *
     * 결과 `data`: `{ file_id, filename, mime, size, attached:true }` — 파일 본문은 돌려주지 않는다.
     */
    private fun uploadFile(command: RelayCommand, once: OnceCallback) {
        val fileId = command.uploadFileId
        if (fileId == null || !UploadFilePolicy.isValidFileId(fileId)) {
            once.fail("upload_file에는 32자리 소문자 16진수 file_id가 필요합니다")
            return
        }
        val requestedMime = command.uploadMime ?: run {
            once.fail("upload_file의 mime이 허용 목록에 없습니다")
            return
        }
        val requestedName = command.uploadFilename ?: run {
            once.fail("upload_file에는 filename이 필요합니다")
            return
        }
        val timeoutMs = command.uploadTimeoutMs
        val selector = command.selector
        val uploads = RemoteWebContainer.fileUploads
        val cancelled = AtomicBoolean(false)
        val stagedFile = AtomicReference<File?>(null)
        val cacheDir = context.cacheDir
        val cacheRoot = File(cacheDir, UploadFilePolicy.TEMP_DIR_NAME)

        // 다운로드 타임아웃 시 작업 스레드를 인터럽트해 404 재시도 백오프(Thread.sleep)를 즉시 끊는다.
        val downloadThread = AtomicReference<Thread?>(null)
        val downloadCancel = withTimeout(
            DOWNLOAD_TIMEOUT_MILLIS,
            once,
            onTimeout = { downloadThread.get()?.interrupt() },
            reason = { "파일 내려받기 시간 초과" },
        )

        // v0.8.1 — poller 가드 타임아웃·서비스 중지로 취소되면 내려받기 스레드를 끊고,
        // 장전된 업로드는 메인 스레드에서 취소한다(임시 파일 즉시 삭제 + 늦은 파일 선택기는 null 해제).
        // v0.8.4 — 슬롯은 맵에 남아 있으므로 이 등록 전에 취소가 먼저 와도 set{}이 즉시 실행된다.
        // 취소는 결과를 한 번 닫아(once.fail) 취소 슬롯을 정리한다 — 실행기가 이미 닫았으면 무시된다.
        cancelSlots.slot(command.id)?.set {
            cancelled.set(true)
            downloadThread.get()?.interrupt()
            downloadCancel()
            once.fail("명령 실행이 취소되었습니다")
            mainHandler.post {
                stagedFile.get()?.let { UploadFilePolicy.deleteStagedFile(cacheRoot, it) }
                uploads.cancelActive(fileId, "명령 실행이 취소되었습니다")
            }
        }
        if (cancelled.get()) {
            once.fail("명령 실행이 취소되었습니다")
            return
        }

        uploadExecutor.execute {
            downloadThread.set(Thread.currentThread())
            val result = runCatching { fileDownloader.download(fileId) }.getOrElse { error ->
                UploadFilePolicy.DownloadResult.Failed("파일 내려받기 오류(${error.javaClass.simpleName})")
            }
            downloadThread.set(null)
            mainHandler.post {
                if (cancelled.get() || once.isDelivered()) {
                    downloadCancel()
                    return@post
                }
                when (result) {
                    is UploadFilePolicy.DownloadResult.Failed -> {
                        downloadCancel()
                        once.fail(result.reason)
                    }
                    is UploadFilePolicy.DownloadResult.Ok -> {
                        downloadCancel()
                        if (cancelled.get() || once.isDelivered()) return@post
                        if (result.mime != requestedMime) {
                            once.fail("내려받은 파일 형식(${result.mime})이 명령의 mime($requestedMime)과 다릅니다")
                            return@post
                        }
                        val sanitized = UploadFilePolicy.sanitizeFileName(result.filename.ifBlank { requestedName })
                        val staged = UploadFilePolicy.stageFile(cacheDir, fileId, sanitized, result.bytes)
                        if (staged == null) {
                            once.fail("임시 파일을 저장하지 못했습니다")
                            return@post
                        }
                        stagedFile.set(staged)
                        if (cancelled.get() || once.isDelivered()) {
                            UploadFilePolicy.deleteStagedFile(cacheRoot, staged)
                            return@post
                        }
                        val sequence = FileChooserTriggerPlan.Sequence()
                        val finishCallback: (FileUploadController.Finish) -> Unit = { finish ->
                            mainHandler.post {
                                when (finish) {
                                    is FileUploadController.Finish.Delivered -> {
                                        // 장전·트리거를 거쳐 파일이 전달됐을 때만 성공으로 닫는다.
                                        if (!sequence.advanceTo(FileChooserTriggerPlan.Stage.DELIVERED)) {
                                            once.fail("업로드 트리거 순서 오류")
                                            return@post
                                        }
                                        once.succeed(
                                            mapOf(
                                                "file_id" to finish.pending.fileId,
                                                "filename" to finish.pending.filename,
                                                "mime" to requestedMime,
                                                "size" to result.bytes.size,
                                                "attached" to true,
                                            ),
                                        )
                                    }
                                    is FileUploadController.Finish.Failed -> once.fail(finish.reason)
                                }
                            }
                        }
                        val arm = uploads.arm(
                            fileId = fileId,
                            filename = sanitized,
                            path = staged.absolutePath,
                            timeoutMs = timeoutMs,
                            onFinish = finishCallback,
                        )
                        when (arm) {
                            is FileUploadController.ArmResult.Busy -> {
                                UploadFilePolicy.deleteStagedFile(cacheRoot, staged)
                                once.fail("다른 파일 업로드가 진행 중입니다")
                            }
                            is FileUploadController.ArmResult.Armed -> {
                                val armed = arm.pending
                                if (!sequence.advanceTo(FileChooserTriggerPlan.Stage.ARMED)) {
                                    uploads.cancelActive(armed.fileId, "업로드 트리거 순서 오류")
                                    return@post
                                }
                                // 파일 선택기가 열리지 않으면 장전을 취소하고 실패로 닫는다(임시 파일도 지운다).
                                mainHandler.postDelayed({ uploads.expire(armed.fileId) }, armed.timeoutMs)
                                triggerFileChooserByTap(armed, selector, uploads, sequence, once)
                            }
                        }
                    }
                }
            }
        }
    }

    /**
     * v0.8.3 — 장전된 `upload_file`의 파일 선택기를 **실제 터치**로 연다.
     *
     * 1. [WebScripts.fileChooserTapScript]로 요소(숨겨진 file input이면 연결된 label)의 스크롤 후 CSS 좌표를 받는다.
     * 2. [FileChooserTriggerPlan.resolveTarget]으로 CSS → WEBVIEW → SCREEN 좌표를 계산한다.
     * 3. 성공하면 `RESOLVED`·`DISPATCHED` 단계를 기록하고 [dispatchPointTap](`MotionEvent` DOWN → 50ms → UP)을 보낸다.
     *    `ACTION_UP` 때 Chromium이 click을 합성하며 `onShowFileChooser`가 장전된 파일을 콜백에 채운다.
     * 4. 실패(요소 없음·숨김·비활성·가림·화면 밖·좌표 변환 실패)는 `cancelActive`로 장전을 취소하고 즉시 실패로 닫는다.
     *    `NOT_VISIBLE`(보이는 파일 입력도 label도 없음)일 때만 v0.8.0~0.8.2의 JS `el.click()`을 마지막 수단으로 시도한다.
     */
    private fun triggerFileChooserByTap(
        armed: FileUploadController.Pending,
        selector: String?,
        uploads: FileUploadController,
        sequence: FileChooserTriggerPlan.Sequence,
        once: OnceCallback,
    ) {
        runCatching {
            val view = RemoteWebContainer.obtain()
            ScreenCapture.ensureMeasured(view)
            updateViewportMetrics(view)
            val script = WebScripts.fileChooserTapScript(selector)
            view.evaluateJavascript(script) { raw ->
                if (once.isDelivered()) return@evaluateJavascript
                val parsed = StateProbe.parse(raw)
                if (parsed == null) {
                    uploads.cancelActive(armed.fileId, "업로드 요소 좌표를 읽지 못했습니다")
                    return@evaluateJavascript
                }
                if (parsed["ok"] != true) {
                    val failed = FileChooserTriggerPlan.resolveTarget(parsed, ViewportCache.snapshot())
                        as FileChooserTriggerPlan.Target.Failed
                    if (failed.code == FileChooserTriggerPlan.CODE_NOT_VISIBLE) {
                        fallbackFileChooserClick(view, selector, uploads, armed, sequence, once)
                    } else {
                        uploads.cancelActive(armed.fileId, failed.reason)
                    }
                    return@evaluateJavascript
                }
                // tap_selector와 같은 순서: 페이지 메타데이터를 캐시에 반영한 뒤 좌표를 변환한다.
                ViewportCache.updateFromPage(parsed)
                updateViewportMetrics(view)
                val origin = viewLocationOnScreen(view)
                val info = ViewportCache.snapshot()
                when (val target = FileChooserTriggerPlan.resolveTarget(parsed, info, origin[0], origin[1])) {
                    is FileChooserTriggerPlan.Target.Failed -> uploads.cancelActive(armed.fileId, target.reason)
                    is FileChooserTriggerPlan.Target.Ready -> {
                        if (!sequence.advanceTo(FileChooserTriggerPlan.Stage.RESOLVED) ||
                            !sequence.advanceTo(FileChooserTriggerPlan.Stage.DISPATCHED)
                        ) {
                            uploads.cancelActive(armed.fileId, "업로드 트리거 순서 오류")
                            return@evaluateJavascript
                        }
                        dispatchPointTap(view, target.point.web.x, target.point.web.y) { accepted ->
                            if (!accepted) {
                                uploads.cancelActive(armed.fileId, "탭 이벤트를 WebView에 전달하지 못했습니다")
                            }
                            // accepted면 onShowFileChooser가 파일을 전달할 때까지(또는 expire까지) 기다린다.
                        }
                    }
                }
            }
        }.onFailure { error ->
            uploads.cancelActive(armed.fileId, "업로드 요소 클릭 오류(${error.javaClass.simpleName})")
        }
    }

    /**
     * v0.8.3 마지막 수단 — 화면에 보이는 파일 입력도 연결된 label도 없을 때만 v0.8.0~0.8.2의
     * JS `el.click()`을 시도한다. Chromium WebView는 user activation 없는 스크립트 클릭으로 선택기를 열지
     * 않으므로(실기기 15초 타임아웃) 대개는 `timeout_ms` 뒤 실패한다 — 업로드 버튼을 `selector`로 지정해야 한다.
     * 장전(arm)은 이미 끝나 있어 스크립트가 선택기를 열면 `onShowFileChooser`가 바로 파일을 전달한다.
     */
    private fun fallbackFileChooserClick(
        view: WebView,
        selector: String?,
        uploads: FileUploadController,
        armed: FileUploadController.Pending,
        sequence: FileChooserTriggerPlan.Sequence,
        once: OnceCallback,
    ) {
        val script = WebScripts.fileChooserTriggerScript(selector)
        runCatching {
            view.evaluateJavascript(script) { raw ->
                if (once.isDelivered()) return@evaluateJavascript
                val parsed = StateProbe.parse(raw)
                if (parsed == null || parsed["ok"] != true) {
                    val reason = parsed?.get("reason")?.toString()?.takeIf { it.isNotBlank() }
                        ?: "업로드 요소를 클릭하지 못했습니다"
                    uploads.cancelActive(armed.fileId, reason)
                    return@evaluateJavascript
                }
                // JS 클릭 폴백은 터치가 없으므로 RESOLVED 다음 곧바로 DELIVERED가 될 수 있다(Sequence 허용 전이).
                if (!sequence.advanceTo(FileChooserTriggerPlan.Stage.RESOLVED)) {
                    uploads.cancelActive(armed.fileId, "업로드 트리거 순서 오류")
                }
            }
        }.onFailure { error ->
            uploads.cancelActive(armed.fileId, "업로드 요소 클릭 오류(${error.javaClass.simpleName})")
        }
    }

    // ---- 경량 모드 ------------------------------------------------------------

    private fun lightMode(command: RelayCommand, once: OnceCallback) {
        val enabled = command.lightModeEnabled
        RemoteWebContainer.applyLightMode(enabled)
        once.succeed(mapOf("lightMode" to enabled, "blockNetworkImage" to enabled))
    }

    // ---- batch — 여러 스텝을 폰 안에서 순차 실행 ---------------------------------

    /**
     * `batch` 실행기(v0.7.1 — 완료 상태머신).
     *
     * 스텝 결과를 모아 **한 번의 콜백**(→ `POST /result` 1회)으로 돌려준다. 전체 타임아웃은
     * 최대 30초로 클램프되며, 시간이 다 되면 그 시점의 스텝을 실패로 기록하고 끝낸다.
     * `stopOnError`(기본 true)면 첫 실패 스텝에서 멈추고, false면 남은 스텝을 계속 실행한다.
     *
     * v0.7.1 추가:
     * - [BatchStateMachine] — `IDLE → RUNNING → VERIFYING → COMPLETED / COMPLETED_WITH_ERRORS`(→ 자동 OLED `OLED_ON`),
     *   일시 실패 재시도는 `PAUSED → RESUMING → RUNNING`, 중단·검증 실패는 `FAILED`.
     * - 스텝 `skipIf` — 이미 완료된 표시 요소가 있으면 실행하지 않고 `skippedCount`로 센다.
     * - 스텝 `retries`/`retryDelayMs` — 일시 실패를 제한적으로 다시 시도한다(PAUSED 동안 대기).
     * - **자동 `oled:true`** — 모든 예정 스텝이 처리되고(`expected == completed+failed+skipped`), 대기 재시도 0,
     *   결과 검증 완료, 상태가 `COMPLETED`(또는 `autoOledOnErrors`가 켜진 `COMPLETED_WITH_ERRORS`)일 때만
     *   `DeviceControl.oled(true)`를 호출한다. `FAILED`·`PAUSED`에서는 절대 켜지 않는다(`autoOled:false`로 끔).
     * - 결과 요약은 `CommandOutcome.Batch.summary` → `POST /result` 최상위 `batch` 필드로 실린다(기존 `data` 배열 유지).
     *
     * PR-T2 토큰 절약 옵트인(기본 false — 옵션 미지정 시 기존 동작·결과 구조 그대로):
     * - `screenshotOnErrorOnly: true` — [BatchScreenshotGate] 가 앞선 스텝 실패를 기록하기 전에는 `screenshot` 스텝을
     *   촬영·인코딩 없이 `{ skipped: true, reason: "screenshotOnErrorOnly" }` 메타만 남기고 건너뛴다.
     * - `summary: true` / `compact: true` — 각 스텝 `value` 원본 대신 [BatchPolicy.compactSummary] 요약을 `data` 에 싣는다.
     */
    private fun batch(command: RelayCommand, once: OnceCallback) {
        val request = when (val parsed = BatchPolicy.parse(command)) {
            is BatchParse.Invalid -> {
                once.fail(parsed.reason)
                return
            }
            is BatchParse.Ok -> parsed.request
        }
        val budget = request.timeoutMs.coerceIn(1L, BatchPolicy.MAX_TIMEOUT_MS)
        // PR-T2 — `screenshotOnErrorOnly: true` 면 앞선 스텝 실패 전에는 `screenshot` 스텝의 촬영·인코딩을 건너뛴다.
        val screenshotGate = BatchScreenshotGate(request.screenshotOnErrorOnly)
        val startedAtWall = System.currentTimeMillis()
        val startedAt = SystemClock.uptimeMillis()
        val machine = BatchStateMachine(
            batchId = command.id,
            expectedCount = request.steps.size,
            startedAt = startedAtWall,
            autoOled = request.autoOled,
            autoOledOnErrors = request.autoOledOnErrors,
        )
        machine.start()
        RemoteRingLog.ring.add(RingLogKind.BATCH_STATE, "${command.id}: RUNNING steps=${request.steps.size}")
        val results = ArrayList<Map<String, Any?>>()
        val pendingTimers = ArrayList<Runnable>()
        val remainingRetries = HashMap<Int, Int>()
        var finished = false
        var currentIndex = -1
        var currentType = ""
        var currentStartedAt = 0L
        var runStepRef: (Int) -> Unit = {}
        var overallTimeout: Runnable? = null

        fun clearTimers() {
            overallTimeout?.let { mainHandler.removeCallbacks(it) }
            for (timer in pendingTimers) mainHandler.removeCallbacks(timer)
            pendingTimers.clear()
        }

        fun deliverFinished() {
            if (finished) return
            finished = true
            clearTimers()
            val nowWall = System.currentTimeMillis()
            if (machine.current == BatchState.RUNNING) {
                machine.beginVerify()
                val verification = BatchPolicy.verifyResults(results, request.steps.size)
                val last = results.lastOrNull()
                val lastConfirmed = verification.ok && last != null && last["ok"] is Boolean
                var state = machine.verify(pendingCommands = 0, lastResultConfirmed = lastConfirmed, now = nowWall)
                if (state == BatchState.COMPLETED || state == BatchState.COMPLETED_WITH_ERRORS) {
                    // 완료 검증을 통과했을 때만 자동 oled:true — 실패·일시정지에서는 절대 켜지 않는다.
                    val p = machine.progress()
                    val allowed = BatchPolicy.shouldAutoOled(
                        status = p.status,
                        expectedCount = p.expectedCount,
                        completedCount = p.completedCount,
                        failedCount = p.failedCount,
                        skippedCount = p.skippedCount,
                        pendingCommands = 0,
                        pendingRetries = machine.pendingRetryCount,
                        verified = p.verified,
                        autoOled = request.autoOled,
                        autoOledOnErrors = request.autoOledOnErrors,
                    )
                    if (allowed) {
                        val applied = runCatching { control?.oled(true) }.getOrNull()
                        if (applied == null) {
                            // 서비스 제어 창구가 없으면 실제로 덮지 못했으므로 성공을 주장하지 않는다.
                            machine.fail(nowWall)
                            state = machine.current
                        } else if (machine.requestOled(nowWall)) {
                            RemoteRingLog.ring.add(RingLogKind.OLED_ON, "batch ${command.id} 완료 검증 후 자동 BLACK_OVERLAY")
                        }
                    }
                } else if (state == BatchState.PAUSED) {
                    // 검증 시점에 대기 중 작업이 남아 있으면 완료로 보지 않는다.
                    machine.fail(nowWall)
                    state = machine.current
                }
            } else if (!machine.current.terminal) {
                machine.fail(nowWall)
            }
            val outcome = BatchPolicy.outcome(results).let { base ->
                // PR-T2 — opt-in `summary`/`compact` 일 때만 스텝 `value` 원본 대신 요약을 `data` 에 싣는다.
                val compact = if (request.wantsSummary) {
                    BatchPolicy.compactSummary(results, base.ok, base.error)
                } else {
                    null
                }
                base.copy(summary = machine.toResultMap(), compactData = compact)
            }
            RemoteRingLog.ring.add(
                RingLogKind.BATCH_STATE,
                "${command.id}: ${machine.current.wire} ok=${outcome.ok} " +
                    "${machine.progress().completedCount}/${machine.progress().failedCount}/${machine.progress().skippedCount} of ${request.steps.size}",
            )
            once.deliver(outcome)
        }

        fun recordStepResult(step: BatchStep, ok: Boolean, skipped: Boolean, value: Any?, error: String?) {
            if (finished) return
            val duration = (SystemClock.uptimeMillis() - currentStartedAt).coerceAtLeast(0L)
            results.add(BatchPolicy.stepResult(step.index, step.type, ok, duration, value, error))
            screenshotGate.onStepResult(ok)
            currentIndex = -1
            remainingRetries.remove(step.index)
            if (skipped) {
                machine.onStepSkipped()
            } else if (ok) {
                machine.onStepCompleted()
            } else {
                machine.onStepFailed()
            }
        }

        fun completeStep(step: BatchStep, ok: Boolean, value: Any?, error: String?) {
            if (finished) return
            recordStepResult(step, ok, skipped = false, value = value, error = error)
            if (!ok && request.stopOnError) {
                deliverFinished()
                return
            }
            mainHandler.post { runStepRef(step.index + 1) }
        }

        val timeoutRunnable = Runnable {
            if (finished) return@Runnable
            val index = currentIndex
            if (index >= 0) {
                val duration = (SystemClock.uptimeMillis() - currentStartedAt).coerceAtLeast(0L)
                results.add(
                    BatchPolicy.stepResult(
                        index = index,
                        type = currentType,
                        ok = false,
                        durationMs = duration,
                        value = null,
                        error = BatchPolicy.timeoutError(budget),
                    ),
                )
                screenshotGate.onStepResult(false)
                machine.onStepFailed()
                currentIndex = -1
            }
            machine.fail(System.currentTimeMillis())
            deliverFinished()
        }
        overallTimeout = timeoutRunnable
        mainHandler.postDelayed(timeoutRunnable, budget)

        /** `skipIf` selector가 이미 있으면 true(이미 완료 표시) — 없거나 오류면 false. */
        fun shouldSkip(step: BatchStep, onDecision: (Boolean) -> Unit) {
            val skipIf = step.skipIf ?: run {
                onDecision(false)
                return
            }
            val view = RemoteWebContainer.obtain()
            val js = "(function(){try{return document.querySelector(" + WebScripts.quote(skipIf) + ")!=null;}" +
                "catch(e){return false;}})()"
            val decided = AtomicBoolean(false)
            val guard = Runnable {
                if (decided.compareAndSet(false, true)) onDecision(false)
            }
            mainHandler.postDelayed(guard, SKIP_CHECK_TIMEOUT_MILLIS)
            runCatching {
                view.evaluateJavascript(js) { raw ->
                    mainHandler.removeCallbacks(guard)
                    if (decided.compareAndSet(false, true)) onDecision(raw != null && raw.trim() == "true")
                }
            }.onFailure {
                mainHandler.removeCallbacks(guard)
                if (decided.compareAndSet(false, true)) onDecision(false)
            }
        }

        runStepRef = fun(position: Int) {
            if (finished) return
            if (position >= request.steps.size) {
                deliverFinished()
                return
            }
            val elapsed = SystemClock.uptimeMillis() - startedAt
            if (elapsed >= budget) {
                val next = request.steps[position]
                results.add(
                    BatchPolicy.stepResult(
                        index = next.index,
                        type = next.type,
                        ok = false,
                        durationMs = 0L,
                        value = null,
                        error = BatchPolicy.timeoutError(budget),
                    ),
                )
                screenshotGate.onStepResult(false)
                machine.onStepFailed()
                deliverFinished()
                return
            }

            val step = request.steps[position]
            currentIndex = step.index
            currentType = step.type
            currentStartedAt = SystemClock.uptimeMillis()

            if (step.isWait) {
                val remaining = (budget - elapsed).coerceAtLeast(0L)
                // ms 0은 Worker 계약상 정상 값(0~30,000)이다 — 0이면 곧바로 성공으로 다음 스텝으로 간다.
                val waitMs = step.waitMs.coerceAtMost(remaining)
                val waiter = Runnable {
                    if (!finished) completeStep(step, true, mapOf("waitedMs" to waitMs), null)
                }
                pendingTimers.add(waiter)
                mainHandler.postDelayed(waiter, waitMs)
                return
            }

            shouldSkip(step) { skip ->
                if (finished) return@shouldSkip
                if (skip) {
                    // 이미 완료 표시가 있어 이 스텝은 실행하지 않는다 — 결과는 ok=true, 카운트는 skipped.
                    recordStepResult(
                        step,
                        ok = true,
                        skipped = true,
                        value = mapOf("skipped" to true, "skipIf" to step.skipIf),
                        error = null,
                    )
                    mainHandler.post { runStepRef(step.index + 1) }
                    return@shouldSkip
                }
                val stepCmd = step.cmd
                if (stepCmd == null) {
                    completeStep(step, false, null, "스텝 명령이 없습니다")
                    return@shouldSkip
                }
                if (stepCmd == CommandName.SCREENSHOT && screenshotGate.shouldSkipScreenshotStep()) {
                    // PR-T2 — screenshotOnErrorOnly: 아직 실패한 스텝이 없으면 실제 캡처·인코딩 없이 스킵 메타만 남긴다.
                    recordStepResult(
                        step,
                        ok = true,
                        skipped = true,
                        value = screenshotGate.skippedValue(),
                        error = null,
                    )
                    mainHandler.post { runStepRef(step.index + 1) }
                    return@shouldSkip
                }
                val synthetic = RelayCommand(id = command.id, cmd = stepCmd, args = step.args, at = command.at)
                // 스텝 콜백은 결과 배열을 메인 스레드에서만 만진다(타임아웃 스레드가 부르면 메인으로 옮긴다).
                val stepOnce = OnceCallback({ outcome ->
                    if (!finished) {
                        when (outcome) {
                            is CommandOutcome.Success -> completeStep(step, true, outcome.data, null)
                            is CommandOutcome.Failure -> {
                                // 일시 실패 — 남은 재시도가 있고 전체 예산이 남아 있으면 PAUSED로 잠깐 쉰다.
                                val remaining = remainingRetries[step.index] ?: step.retries
                                val elapsedNow = SystemClock.uptimeMillis() - startedAt
                                if (remaining > 0 && elapsedNow < budget) {
                                    remainingRetries[step.index] = remaining - 1
                                    machine.onStepRetryScheduled("step ${step.index} retry")
                                    val delay = step.retryDelayMs.coerceAtMost((budget - elapsedNow).coerceAtLeast(0L))
                                    RemoteRingLog.ring.add(
                                        RingLogKind.BATCH_STATE,
                                        "${command.id}: PAUSED retry step=${step.index} left=${remaining - 1} delay=${delay}ms",
                                    )
                                    val retry = Runnable {
                                        if (finished) return@Runnable
                                        if (machine.onRetryStarting()) {
                                            machine.onRetryStarted()
                                            RemoteRingLog.ring.add(RingLogKind.BATCH_STATE, "${command.id}: RESUMING step=${step.index}")
                                            runStepRef(step.index)
                                        }
                                    }
                                    pendingTimers.add(retry)
                                    mainHandler.postDelayed(retry, delay)
                                } else {
                                    completeStep(step, false, null, outcome.error)
                                }
                            }
                            is CommandOutcome.Batch -> completeStep(step, outcome.ok, outcome.steps, outcome.error)
                        }
                    }
                }, onMain = true, mainHandler = mainHandler)
                try {
                    execute(synthetic, stepOnce, allowLightRetry = true)
                } catch (t: Throwable) {
                    completeStep(step, false, null, "실행 오류(${t.javaClass.simpleName})")
                }
            }
        }
        runStepRef(0)
    }

    // ---- 원격 토렌트(PR A: 창구 디스패치만, 구현은 PR B) -----------------------------

    private fun torrent(command: RelayCommand, once: OnceCallback) {
        val torrent = torrentControl ?: run {
            once.fail("토렌트 엔진이 준비되지 않았습니다")
            return
        }
        val cancel = withTimeout(TORRENT_TIMEOUT_MILLIS, once) { "토렌트 명령 시간 초과" }
        val reply: (CommandOutcome) -> Unit = { outcome ->
            cancel()
            once.deliver(outcome)
        }
        try {
            when (command.cmd) {
                CommandName.TORRENT_ADD -> torrent.add(command.torrentUri.orEmpty(), command.torrentName, reply)
                CommandName.TORRENT_STATUS -> torrent.status(command.torrentId, reply)
                CommandName.TORRENT_PAUSE -> torrent.pause(command.torrentId.orEmpty(), reply)
                CommandName.TORRENT_RESUME -> torrent.resume(command.torrentId.orEmpty(), reply)
                CommandName.TORRENT_REMOVE ->
                    torrent.remove(command.torrentId.orEmpty(), command.torrentDeleteFiles, reply)
                else -> {
                    cancel()
                    once.fail("토렌트 명령이 아닙니다")
                }
            }
        } catch (t: Throwable) {
            cancel()
            once.fail("토렌트 명령 오류(${t.javaClass.simpleName})")
        }
    }

    // ---- 전원·폴링 제어 -------------------------------------------------------

    private fun power(command: RelayCommand, once: OnceCallback) {
        val device = control ?: run {
            once.fail("서비스가 실행 중이 아닙니다")
            return
        }
        val data = when (command.cmd) {
            CommandName.SLEEP -> device.sleep(command.standby)
            CommandName.WAKE -> device.wake()
            CommandName.STANDBY -> device.standby()
            CommandName.RESUME -> device.resume()
            CommandName.OLED -> device.oled(command.oledEnabled)
            else -> null
        }
        if (data == null) once.fail("전원 명령을 처리하지 못했습니다") else once.succeed(data)
    }

    // ---- open --------------------------------------------------------------

    private fun open(command: RelayCommand, once: OnceCallback) {
        val url = command.url
        if (url == null) {
            once.fail("open에는 url이 필요합니다")
            return
        }
        when (val checked = RemoteWebContainer.loadUrl(url)) {
            is UrlCheck.Invalid -> once.fail(checked.reason)

            is UrlCheck.Valid -> {
                RemoteSettings.saveLastUrl(context, checked.url)
                // 로딩을 시작하기 전에 대기열에 먼저 넣는다(빠른 페이지에서 완료 신호를 놓치지 않게).
                RemoteWebContainer.awaitPageFinished(PAGE_TIMEOUT_MILLIS) { event ->
                    if (event.ok) {
                        once.succeed(mapOf("url" to event.url, "title" to event.title))
                    } else {
                        once.fail(event.error ?: "페이지 로딩 실패")
                    }
                }
                RemoteWebContainer.loadUrl(checked.url)
            }
        }
    }

    // ---- click (selector는 실제 좌표 탭으로 통일) · tap_selector ----------------

    private fun click(command: RelayCommand, once: OnceCallback, allowLightRetry: Boolean = true) {
        val selector = command.selector
        if (selector != null) {
            val expectation = TapExpectation.parse(command.args)
            if (expectation == null) {
                once.fail("verify 인자가 올바르지 않습니다 (불리언 또는 {urlChanged,domChanged,appeared,disappeared,stateChanged,timeoutMs})")
                return
            }
            tapSelector(selector, expectation, once, allowLightRetry)
            return
        }
        val x = command.x
        val y = command.y
        if (x == null || y == null) {
            once.fail("click에는 selector 또는 x·y가 필요합니다")
            return
        }
        clickByPoint(x, y, command.coordinateSpace, once)
    }

    /** `tap_selector` 명령 — `click`(selector)과 같은 실제 좌표 탭 경로를 쓴다(alias). */
    private fun tapSelector(command: RelayCommand, once: OnceCallback, allowLightRetry: Boolean = true) {
        val selector = command.selector
        if (selector == null) {
            once.fail("tap_selector에는 selector가 필요합니다")
            return
        }
        val expectation = TapExpectation.parse(command.args)
        if (expectation == null) {
            once.fail("verify 인자가 올바르지 않습니다 (불리언 또는 {urlChanged,domChanged,appeared,disappeared,stateChanged,timeoutMs})")
            return
        }
        tapSelector(selector, expectation, once, allowLightRetry)
    }

    /**
     * CSS selector → 뷰포트 가운데로 스크롤 → `elementFromPoint` 가림 검증 → 중앙 좌표 →
     * [CoordinateMapper]로 WebView px 변환 → 네이티브 `MotionEvent` 탭 → **탭 후 변화 검증**(v0.7.1).
     *
     * 실행 단계는 `stages`로 남긴다: `resolved` → `visible` → `enabled` → `in_viewport` → `coordinates`
     * → `dispatched` → `verified`. 실패는 표준 reason(`not_found`/`in_iframe`/`not_visible`/`offscreen`/
     * `obscured_by`/`disabled`/`timeout`)을 붙여 돌려준다.
     *
     * v0.7.1 — MotionEvent를 보냈다는 이유만으로 성공 처리하지 않는다: 탭 전 스냅샷([TapSnapshot])과
     * 탭 뒤 스냅샷을 비교해(`TapVerifier`) `url_changed`/`dom_changed`/`appeared`/`disappeared`/
     * `state_changed` 중 하나(또는 명시 `verify` 기대)가 확인돼야 성공이다. 확인 못 하면 실패
     * (`unverified`)다 — 끄려면 `verify:false`.
     */
    private fun tapSelector(
        selector: String,
        expectation: TapExpectation,
        once: OnceCallback,
        allowLightRetry: Boolean,
    ) {
        val view = RemoteWebContainer.obtain()
        ScreenCapture.ensureMeasured(view)
        updateViewportMetrics(view)
        val script = WebScripts.tapSelectorScript(
            selector = selector,
            appeared = expectation.appeared,
            disappeared = expectation.disappeared,
            stateSelector = expectation.stateChanged,
        )
        val cancel = withTimeout(EVAL_TIMEOUT_MILLIS, once) { "요소 탭 시간 초과 (timeout)" }
        view.evaluateJavascript(script) { raw ->
            cancel()
            val parsed = StateProbe.parse(raw)
            if (parsed == null) {
                once.fail("요소 탭 결과를 읽지 못했습니다")
                return@evaluateJavascript
            }
            if (parsed["ok"] != true) {
                val reason = parsed["reason"]?.toString()?.takeIf { it.isNotBlank() } ?: "요소를 탭하지 못했습니다"
                val labeled = labelTapFailure(parsed, reason)
                failOrRetryLight(selector, labeled, allowLightRetry, once) {
                    tapSelector(selector, expectation, once, allowLightRetry = false)
                }
                return@evaluateJavascript
            }
            // 좌표 메타데이터를 캐시에 반영(state 응답과 같은 모듈 공유)한 뒤 변환한다.
            ViewportCache.updateFromPage(parsed)
            updateViewportMetrics(view)
            val info = ViewportCache.snapshot()
            val cssX = (parsed["x"] as? Number)?.toFloat() ?: run {
                once.fail("요소 좌표를 읽지 못했습니다")
                return@evaluateJavascript
            }
            val cssY = (parsed["y"] as? Number)?.toFloat() ?: run {
                once.fail("요소 좌표를 읽지 못했습니다")
                return@evaluateJavascript
            }
            val web = CoordinateMapper.cssToWebView(cssX, cssY, info)
            if (web == null) {
                once.fail("요소 좌표를 변환하지 못했습니다 (CSS $cssX,$cssY)")
                return@evaluateJavascript
            }
            if (!CoordinateMapper.isInsideWebView(web.x, web.y, info)) {
                once.fail("요소 좌표가 WebView 범위를 벗어났습니다 (offscreen)")
                return@evaluateJavascript
            }
            val origin = viewLocationOnScreen(view)
            val screen = CoordinateMapper.webViewToScreen(web.x, web.y, origin[0], origin[1])
            val stages = arrayListOf("resolved", "visible", "enabled", "in_viewport", "coordinates")
            val before = TapSnapshot.fromMap(
                (parsed["before"] as? Map<*, *>)?.entries?.associate { it.key.toString() to it.value },
            )
            dispatchPointTap(view, web.x, web.y) { accepted ->
                RemoteWebContainer.flushCookies()
                if (!accepted) {
                    once.fail("탭 이벤트를 WebView에 전달하지 못했습니다")
                    return@dispatchPointTap
                }
                stages += "dispatched"
                RemoteRingLog.ring.add(RingLogKind.TAP_SELECTOR, "dispatched tag=${parsed["tag"]}")
                if (!expectation.enabled) {
                    once.succeed(
                        tapResultMap(
                            parsed, selector, cssX, cssY, web, info, screen, stages + "verified",
                            verified = false, signals = listOf("skipped"),
                        ),
                    )
                    return@dispatchPointTap
                }
                if (before == null) {
                    once.fail("탭 전 스냅샷을 읽지 못했습니다 (unverified)")
                    return@dispatchPointTap
                }
                verifyAfterTap(view, selector, before, expectation, once, stages) { signals ->
                    tapResultMap(parsed, selector, cssX, cssY, web, info, screen, stages + "verified", verified = true, signals = signals)
                }
            }
        }
    }

    /** 탭 뒤 페이지 스냅샷을 [TapExpectation.timeoutMs] 동안 폴링해 변화 신호를 확인한다. */
    private fun verifyAfterTap(
        view: WebView,
        selector: String,
        before: TapSnapshot,
        expectation: TapExpectation,
        once: OnceCallback,
        stages: List<String>,
        onVerified: (List<String>) -> Map<String, Any?>,
    ) {
        val afterScript = TapVerifier.snapshotScript(expectation.appeared, expectation.disappeared, expectation.stateChanged)
        val deadline = SystemClock.uptimeMillis() + expectation.timeoutMs
        val settled = AtomicBoolean(false)
        val cancelVerify = withTimeout(EVAL_TIMEOUT_MILLIS, once) { "요소 탭 검증 시간 초과 (timeout)" }
        var lastSignals: List<String> = emptyList()

        fun finishUnverified() {
            if (!settled.compareAndSet(false, true)) return
            cancelVerify()
            RemoteRingLog.ring.add(RingLogKind.DOM_VERIFY, "unverified signals=${lastSignals.joinToString(",")}")
            once.fail("탭 후 변화가 확인되지 않았습니다 (unverified: ${stages.joinToString(">")} → ${selector})")
        }

        fun attempt() {
            if (settled.get()) return
            runCatching {
                view.evaluateJavascript(afterScript) { raw ->
                    if (settled.get()) return@evaluateJavascript
                    val after = TapSnapshot.fromMap(StateProbe.parse(raw))
                    if (after != null) {
                        val result = TapVerifier.evaluate(before, after, expectation)
                        lastSignals = result.signals
                        if (result.verified) {
                            if (settled.compareAndSet(false, true)) {
                                cancelVerify()
                                RemoteRingLog.ring.add(RingLogKind.DOM_VERIFY, "verified signals=${result.signals.joinToString(",")}")
                                once.succeed(onVerified(result.signals))
                            }
                            return@evaluateJavascript
                        }
                    }
                    if (SystemClock.uptimeMillis() >= deadline) {
                        finishUnverified()
                    } else {
                        mainHandler.postDelayed({ attempt() }, VERIFY_POLL_INTERVAL_MILLIS)
                    }
                }
            }.onFailure {
                if (SystemClock.uptimeMillis() >= deadline) finishUnverified()
                else mainHandler.postDelayed({ attempt() }, VERIFY_POLL_INTERVAL_MILLIS)
            }
        }
        attempt()
    }

    private fun tapResultMap(
        parsed: Map<String, Any?>,
        selector: String,
        cssX: Float,
        cssY: Float,
        web: Point2,
        info: com.kkabi.remoteweb.geometry.ViewportInfo,
        screen: Point2,
        stages: List<String>,
        verified: Boolean,
        signals: List<String>,
    ): Map<String, Any?> = mapOf(
        "coordinateSpace" to CoordinateSpace.WEBVIEW.wire,
        "x" to web.x.roundToInt(),
        "y" to web.y.roundToInt(),
        "css" to linkedMapOf<String, Any?>(
            "x" to round2(cssX),
            "y" to round2(cssY),
        ),
        "screen" to linkedMapOf<String, Any?>(
            "x" to screen.x.roundToInt(),
            "y" to screen.y.roundToInt(),
        ),
        "viewport" to linkedMapOf<String, Any?>(
            "width" to info.viewportWidthCss.roundToInt(),
            "height" to info.viewportHeightCss.roundToInt(),
        ),
        "dpr" to info.dpr,
        "scrollX" to info.scrollX,
        "scrollY" to info.scrollY,
        "tag" to parsed["tag"],
        "text" to parsed["text"],
        "scrolled" to (parsed["scrolled"] == true),
        "clicked" to true,
        "verified" to verified,
        "verifySignals" to signals,
        "stages" to stages,
        "selector" to selector,
    )

    private fun labelTapFailure(parsed: Map<String, Any?>, reason: String): String {
        val code = parsed["code"]?.toString()?.takeIf { it.isNotBlank() }
        val coveredBy = parsed["coveredBy"]?.toString()?.takeIf { it.isNotBlank() }
        val detail = when {
            code == "obscured_by" && coveredBy != null -> "$reason (obscured_by: $coveredBy)"
            code != null -> "$reason ($code)"
            else -> reason
        }
        return detail
    }

    /**
     * 좌표 지정 탭. [space]는 `CSS`/`WEBVIEW`(기본)/`SCREEN` 중 하나 —
     * 어느 좌표계로 와도 [CoordinateMapper]에서 WebView px로 통일한다.
     */
    private fun clickByPoint(x: Int, y: Int, spaceRaw: String?, once: OnceCallback) {
        val view: WebView = RemoteWebContainer.obtain()
        ScreenCapture.ensureMeasured(view)
        updateViewportMetrics(view)
        val space = CoordinateSpace.fromWire(spaceRaw) ?: CoordinateSpace.WEBVIEW
        val info = ViewportCache.snapshot()
        val origin = viewLocationOnScreen(view)
        val web: Point2 = when (space) {
            CoordinateSpace.CSS -> CoordinateMapper.cssToWebView(x.toFloat(), y.toFloat(), info) ?: run {
                once.fail("CSS 좌표를 변환하지 못했습니다 (뷰포트 정보 없음)")
                return
            }
            CoordinateSpace.SCREEN -> CoordinateMapper.screenToWebView(x.toFloat(), y.toFloat(), origin[0], origin[1])
            CoordinateSpace.WEBVIEW -> Point2(x.toFloat(), y.toFloat())
        }
        if (!CoordinateMapper.isInsideWebView(web.x, web.y, info)) {
            once.fail("좌표가 WebView 범위를 벗어났습니다 (${web.x.roundToInt()},${web.y.roundToInt()})")
            return
        }
        val screen = CoordinateMapper.webViewToScreen(web.x, web.y, origin[0], origin[1])
        dispatchPointTap(view, web.x, web.y) { accepted ->
            RemoteWebContainer.flushCookies()
            if (!accepted) {
                once.fail("탭 이벤트를 WebView에 전달하지 못했습니다")
                return@dispatchPointTap
            }
            once.succeed(
                mapOf(
                    "coordinateSpace" to CoordinateSpace.WEBVIEW.wire,
                    "inputSpace" to space.wire,
                    "x" to web.x.roundToInt(),
                    "y" to web.y.roundToInt(),
                    "screen" to linkedMapOf<String, Any?>(
                        "x" to screen.x.roundToInt(),
                        "y" to screen.y.roundToInt(),
                    ),
                    "clicked" to true,
                ),
            )
        }
    }

    /**
     * 네이티브 좌표 탭(P0-4): `ACTION_DOWN` → [TAP_HOLD_MILLIS] 뒤 `ACTION_UP`.
     * `InputDevice.SOURCE_TOUCHSCREEN`으로 실제 손가락 탭과 같은 이벤트를 `webView.dispatchTouchEvent()`로
     * 직접 보낸다(BLACK_OVERLAY 덮개가 떠 있어도 WebView는 VISIBLE이라 그대로 전달된다).
     * 도중에 WebView가 교체·파괴되면 `ACTION_UP` 대신 가능한 경우 `ACTION_CANCEL`로 터치 시퀀스를 닫고,
     * `MotionEvent`는 `finally`에서 반드시 recycle한다.
     */
    private fun dispatchPointTap(view: WebView, x: Float, y: Float, onDone: (Boolean) -> Unit) {
        val downTime = SystemClock.uptimeMillis()
        val down = MotionEvent.obtain(downTime, downTime, MotionEvent.ACTION_DOWN, x, y, 0).apply {
            source = InputDevice.SOURCE_TOUCHSCREEN
        }
        val accepted = runCatching {
            view.requestFocus()
            view.dispatchTouchEvent(down)
        }.getOrDefault(false)

        val finish = Runnable {
            var up: MotionEvent? = null
            var cancelEvent: MotionEvent? = null
            try {
                if (RemoteWebContainer.peek() === view) {
                    up = MotionEvent.obtain(downTime, SystemClock.uptimeMillis(), MotionEvent.ACTION_UP, x, y, 0).apply {
                        source = InputDevice.SOURCE_TOUCHSCREEN
                    }
                    runCatching { view.dispatchTouchEvent(up) }
                } else {
                    // WebView가 교체·파괴됨 — 눌린 상태로 남지 않게 ACTION_CANCEL을 시도한다.
                    cancelEvent = MotionEvent.obtain(downTime, SystemClock.uptimeMillis(), MotionEvent.ACTION_CANCEL, x, y, 0).apply {
                        source = InputDevice.SOURCE_TOUCHSCREEN
                    }
                    runCatching { view.dispatchTouchEvent(cancelEvent) }
                }
            } finally {
                runCatching { up?.recycle() }
                runCatching { cancelEvent?.recycle() }
                runCatching { down.recycle() }
                onDone(accepted)
            }
        }
        mainHandler.postDelayed(finish, TAP_HOLD_MILLIS)
    }

    // ---- type --------------------------------------------------------------

    private fun type(command: RelayCommand, once: OnceCallback, allowLightRetry: Boolean = true) {
        val selector = command.selector
        val text = command.text
        if (selector == null || text == null) {
            once.fail("type에는 selector와 text가 필요합니다")
            return
        }
        val view = RemoteWebContainer.obtain()
        ScreenCapture.ensureMeasured(view)
        val script = WebScripts.typeScript(selector, text, command.clearFirst, command.submit)
        val cancel = withTimeout(EVAL_TIMEOUT_MILLIS, once) { "글자 입력 시간 초과" }
        view.evaluateJavascript(script) { raw ->
            cancel()
            RemoteWebContainer.flushCookies()
            val parsed = StateProbe.parse(raw)
            if (parsed == null) {
                once.fail("입력 결과를 읽지 못했습니다")
                return@evaluateJavascript
            }
            if (parsed["ok"] == true) {
                once.succeed(
                    mapOf(
                        "tag" to parsed["tag"],
                        // 넣은 글자 자체는 돌려주지 않는다(비밀번호 칸 보호). 길이만.
                        "length" to parsed["length"],
                        "submitted" to (parsed["submitted"] == true),
                    ),
                )
            } else {
                val reason = parsed["reason"]?.toString()?.takeIf { it.isNotBlank() } ?: "글자를 넣지 못했습니다"
                failOrRetryLight(selector, reason, allowLightRetry, once) {
                    type(command, once, allowLightRetry = false)
                }
            }
        }
    }

    // ---- scroll -------------------------------------------------------------

    private fun scroll(command: RelayCommand, once: OnceCallback, allowLightRetry: Boolean = true) {
        val selector = command.selector
        if (selector == null && !command.hasPoint) {
            once.fail("scroll에는 selector 또는 x·y가 필요합니다")
            return
        }
        val view = RemoteWebContainer.obtain()
        ScreenCapture.ensureMeasured(view)
        val script = WebScripts.scrollScript(selector, command.x, command.y, command.scrollBehavior)
        val cancel = withTimeout(EVAL_TIMEOUT_MILLIS, once) { "스크롤 시간 초과" }
        view.evaluateJavascript(script) { raw ->
            cancel()
            val parsed = StateProbe.parse(raw)
            if (parsed == null) {
                once.fail("스크롤 결과를 읽지 못했습니다")
                return@evaluateJavascript
            }
            if (parsed["ok"] == true) {
                once.succeed(
                    mapOf(
                        "x" to parsed["x"],
                        "y" to parsed["y"],
                        "height" to parsed["height"],
                    ),
                )
            } else {
                val reason = parsed["reason"]?.toString()?.takeIf { it.isNotBlank() } ?: "스크롤하지 못했습니다"
                failOrRetryLight(selector, reason, allowLightRetry, once) {
                    scroll(command, once, allowLightRetry = false)
                }
            }
        }
    }

    // ---- eval --------------------------------------------------------------

    private fun eval(command: RelayCommand, once: OnceCallback) {
        val js = command.js
        if (js.isNullOrBlank()) {
            once.fail("eval에는 js가 필요합니다")
            return
        }
        val view = RemoteWebContainer.obtain()
        val cancel = withTimeout(EVAL_TIMEOUT_MILLIS, once) { "스크립트 실행 시간 초과" }
        view.evaluateJavascript(js) { raw ->
            cancel()
            once.succeed(mapOf("result" to decodeJsValue(raw)))
        }
    }

    // ---- state -------------------------------------------------------------

    /**
     * `state` — 페이지 프로브가 제때 오면 그 값을, **타임아웃이면 실패 대신 fallback**을 돌려준다(P0-2).
     * fallback은 WebView가 아는 `url`·`title` + 기기 상태 + `webview="HUNG"`·`timedOut=true` +
     * `viewport`/`screen`/`dpr`/`scrollX,Y`(캐시)다. 타임아웃은 전용 스레드가 재므로 메인이 멈춰도
     * 결과가 확정되고 폴링이 이어진다.
     */
    private fun state(once: OnceCallback) {
        val view = RemoteWebContainer.obtain()
        ScreenCapture.ensureMeasured(view)
        updateViewportMetrics(view)
        val device = control?.status() ?: DeviceControl.idleStatus()
        val fallbackUrl = view.url ?: ""
        val fallbackTitle = view.title ?: ""
        val future = timeoutScheduler.schedule({
            once.succeed(
                StateProbe.merge(
                    page = null,
                    fallbackUrl = fallbackUrl,
                    fallbackTitle = fallbackTitle,
                    device = device,
                    viewport = ViewportCache.snapshot(),
                    webview = "HUNG",
                    timedOut = true,
                ),
            )
        }, EVAL_TIMEOUT_MILLIS, TimeUnit.MILLISECONDS)
        view.evaluateJavascript(StateProbe.SCRIPT) { raw ->
            future.cancel(false)
            val data = StateProbe.parse(raw)
            if (data != null) ViewportCache.updateFromPage(data)
            val merged = StateProbe.merge(data, view.url ?: "", view.title ?: "", device)
            once.succeed(merged)
        }
    }

    // ---- screenshot --------------------------------------------------------

    private fun screenshot(once: OnceCallback) {
        val blocked = RelaySettings.isCaptureBlocked(context)
        if (blocked) {
            once.fail("설정에서 화면 캡처를 막아 두었습니다")
            return
        }

        val view = RemoteWebContainer.obtain()
        ScreenCapture.ensureMeasured(view)
        val cancel = withTimeout(CAPTURE_TIMEOUT_MILLIS, once) { "화면 캡처 시간 초과" }
        view.evaluateJavascript(ScreenshotPolicy.PASSWORD_FOCUS_SCRIPT) { raw ->
            val decision = ScreenshotPolicy.decide(
                blockedBySetting = blocked,
                passwordFieldFocused = ScreenshotPolicy.passwordFocused(raw),
            )
            if (decision is CaptureDecision.Deny) {
                cancel()
                once.fail(decision.reason)
                return@evaluateJavascript
            }
            ScreenCapture.capture(view, RemoteWebContainer.peekWindow(), mainHandler) { bitmap ->
                cancel()
                if (bitmap == null) {
                    once.fail("화면을 캡처하지 못했습니다")
                    return@capture
                }
                if (ScreenCapture.isBlank(bitmap)) {
                    bitmap.recycle()
                    once.fail("화면이 비어 있어 캡처를 보내지 않았습니다(앱을 화면에 띄운 뒤 다시 시도)")
                    return@capture
                }
                val image = ScreenCapture.encodeJpeg(bitmap)
                bitmap.recycle()
                if (image == null) {
                    once.fail("JPEG 변환에 실패했습니다")
                    return@capture
                }
                once.succeed(
                    mapOf(
                        "format" to "jpeg",
                        "width" to image.width,
                        "height" to image.height,
                        "quality" to image.quality,
                        "base64" to image.base64,
                    ),
                )
            }
        }
    }

    // ---- 도우미 -------------------------------------------------------------

    /**
     * 좌표 변환·`state` 메타데이터가 함께 쓰는 viewport 캐시를 최신 WebView 상태로 갱신한다.
     * - 화면: `DisplayMetrics.widthPixels/heightPixels`(물리 px)
     * - WebView: 뷰 크기(px)·`getScale()`(개요 배율)·`density`·시스템 바 인셋
     */
    private fun updateViewportMetrics(view: WebView) {
        runCatching {
            val dm = context.resources.displayMetrics
            ViewportCache.updateScreen(dm.widthPixels, dm.heightPixels)
            val insets = webViewInsets(view)
            @Suppress("DEPRECATION")
            val pageScale = runCatching { view.scale }.getOrDefault(0f)
            ViewportCache.updateWebView(
                widthPx = view.width,
                heightPx = view.height,
                pageScale = pageScale,
                density = dm.density,
                insetLeft = insets[0],
                insetTop = insets[1],
                insetRight = insets[2],
                insetBottom = insets[3],
            )
        }
    }

    private fun webViewInsets(view: WebView): IntArray = runCatching {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.R) {
            val insets = view.rootWindowInsets?.getInsets(WindowInsets.Type.systemBars())
            intArrayOf(insets?.left ?: 0, insets?.top ?: 0, insets?.right ?: 0, insets?.bottom ?: 0)
        } else {
            @Suppress("DEPRECATION")
            val insets = view.rootWindowInsets
            intArrayOf(
                insets?.systemWindowInsetLeft ?: 0,
                insets?.systemWindowInsetTop ?: 0,
                insets?.systemWindowInsetRight ?: 0,
                insets?.systemWindowInsetBottom ?: 0,
            )
        }
    }.getOrDefault(intArrayOf(0, 0, 0, 0))

    private fun viewLocationOnScreen(view: WebView): IntArray {
        val location = IntArray(2)
        runCatching { view.getLocationOnScreen(location) }
        return location
    }

    private fun round2(value: Float): Double = (value * 100.0).roundToInt() / 100.0

    /**
     * 경량 모드 폴백(`[Muse]` 제안): 이미지 차단 때문에 요소 탐지가 실패한 것으로 보이면
     * 이미지 로딩을 되살리고 페이지를 다시 읽은 뒤 **그 스텝을 한 번만** 다시 시도한다.
     * 폴백하지 않으면 원래 실패 사유로 끝낸다.
     */
    private fun failOrRetryLight(
        selector: String?,
        reason: String,
        allowRetry: Boolean,
        once: OnceCallback,
        retry: () -> Unit,
    ) {
        if (allowRetry &&
            LightModePolicy.shouldFallbackOnFailure(RemoteWebContainer.isLightModeEffective, selector, reason)
        ) {
            if (RemoteWebContainer.fallbackFromLightMode(reason)) {
                if (RemoteWebContainer.reloadCurrent()) {
                    val cancel = withTimeout(LIGHT_FALLBACK_RETRY_TIMEOUT_MILLIS, once) {
                        "경량 모드 해제 후 페이지 재시도 시간 초과"
                    }
                    RemoteWebContainer.awaitPageFinished(LIGHT_FALLBACK_RETRY_TIMEOUT_MILLIS) { event ->
                        cancel()
                        if (event.ok) retry() else once.fail(reason)
                    }
                    return
                }
                retry()
                return
            }
        }
        once.fail(reason)
    }

    /**
     * 제한 시간이 지나면 실패로 확정한다. 반환값은 콜백에서 불러 타이머를 끄는 함수.
     * 메인 핸들러가 아니라 전용 데몬 스레드([timeoutScheduler])에서 재므로 WebView·메인이 멈춰도
     * 타임아웃이 확정되어 `RelayPoller`가 다음 폴링을 이어 갈 수 있다.
     */
    private fun withTimeout(
        timeoutMillis: Long,
        once: OnceCallback,
        onTimeout: () -> Unit = {},
        reason: () -> String,
    ): () -> Unit {
        val future = timeoutScheduler.schedule(
            {
                onTimeout()
                once.timeout(reason())
            },
            timeoutMillis,
            TimeUnit.MILLISECONDS,
        )
        return { future.cancel(false) }
    }

    /**
     * 결과를 딱 한 번만 전달한다.
     * [onMain]이 true면(batch 스텝) 어느 스레드에서 오든 메인 핸들러로 옮겨 전달한다.
     */
    private class OnceCallback(
        private val delegate: (CommandOutcome) -> Unit,
        private val onMain: Boolean = false,
        private val mainHandler: Handler? = null,
    ) {
        private val delivered = AtomicBoolean(false)

        fun isDelivered(): Boolean = delivered.get()

        fun deliver(outcome: CommandOutcome) {
            if (!delivered.compareAndSet(false, true)) return
            if (onMain && mainHandler != null && Looper.myLooper() != Looper.getMainLooper()) {
                mainHandler.post { delegate(outcome) }
            } else {
                delegate(outcome)
            }
        }

        fun succeed(data: Map<String, Any?>) = deliver(CommandOutcome.Success(data))

        fun fail(reason: String) = deliver(CommandOutcome.Failure(reason))

        fun timeout(reason: String) = deliver(CommandOutcome.Failure(reason, timedOut = true))
    }

    companion object {
        const val PAGE_TIMEOUT_MILLIS = 15_000L
        const val EVAL_TIMEOUT_MILLIS = 10_000L
        const val CAPTURE_TIMEOUT_MILLIS = 15_000L
        const val LIGHT_FALLBACK_RETRY_TIMEOUT_MILLIS = 10_000L

        /**
         * v0.8.0 — `upload_file` 파일 내려받기 상한.
         * 404 재시도 백오프 합 45초(1+2+4+8+10+10+10초) + 마지막 요청·전송 여유 15초 = 60초.
         * 이어서 파일 선택기 대기(`timeout_ms`, 최대 30초)까지 더해도 90초로 Worker 명령 TTL(120초) 안이다.
         */
        const val DOWNLOAD_TIMEOUT_MILLIS = 60_000L

        /** v0.8.0 — 파일 내려받기 전용 데몬 스레드(네트워크는 메인에서 하지 않는다). */
        private val uploadExecutor: java.util.concurrent.ExecutorService by lazy {
            Executors.newSingleThreadExecutor { runnable ->
                Thread(runnable, "upload-file").apply { isDaemon = true }
            }
        }
        const val TORRENT_TIMEOUT_MILLIS = TorrentLimits.COMMAND_TIMEOUT_MILLIS

        /** `ACTION_DOWN` → `ACTION_UP` 간격(ms). 40~100ms 범위(P0-4). */
        const val TAP_HOLD_MILLIS = 50L

        /** v0.7.1 — 탭 뒤 변화(DOM/URL/요소) 폴링 간격(ms). */
        const val VERIFY_POLL_INTERVAL_MILLIS = 150L

        /** v0.7.1 — batch 스텝 `skipIf` 확인의 대기 상한(ms). 넘기면 건너뛰지 않고 실행한다. */
        const val SKIP_CHECK_TIMEOUT_MILLIS = 2_000L

        /**
         * 명령 타임아웃 전용 스레드 — 메인 핸들러·WebView 수명과 분리한다.
         * 데몬 스레드 하나뿐이고 Context·View를 참조하지 않아 서비스 종료 뒤에도 누수가 없다.
         */
        private val timeoutScheduler: ScheduledExecutorService by lazy {
            Executors.newSingleThreadScheduledExecutor { runnable ->
                Thread(runnable, "cmd-timeout").apply { isDaemon = true }
            }
        }

        /** `evaluateJavascript` 결과를 값으로 푼다. 문자열은 한 번 더 감싸여 오므로 벗겨 낸다. */
        fun decodeJsValue(raw: String?): Any? {
            val text = raw?.trim() ?: return null
            if (text.isEmpty() || text == "null") return null
            val unwrapped = PlaybackProbe.unwrap(text) ?: return text
            return Json.parseOrNull(unwrapped) ?: unwrapped
        }
    }
}

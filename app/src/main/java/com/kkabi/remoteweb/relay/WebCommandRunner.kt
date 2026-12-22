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
import com.kkabi.remoteweb.state.UrlCheck
import com.kkabi.remoteweb.torrent.TorrentLimits
import com.kkabi.remoteweb.web.RemoteSettings
import com.kkabi.remoteweb.web.RemoteWebContainer
import com.kkabi.remoteweb.web.ScreenCapture
import java.util.concurrent.Executors
import java.util.concurrent.ScheduledExecutorService
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean
import kotlin.math.roundToInt

/** 명령 실행기. [RelayPoller]가 폴링 스레드에서 부르고, 구현이 메인 스레드로 옮겨 실행한다. */
interface CommandRunner {
    fun run(command: RelayCommand, callback: (CommandOutcome) -> Unit)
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
) : CommandRunner {

    override fun run(command: RelayCommand, callback: (CommandOutcome) -> Unit) {
        val once = OnceCallback(callback)
        mainHandler.post {
            try {
                execute(command, once)
            } catch (t: Throwable) {
                once.fail("실행 오류(${t.javaClass.simpleName})")
            }
        }
    }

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
     * `batch` 실행기.
     *
     * 스텝 결과를 모아 **한 번의 콜백**(→ `POST /result` 1회)으로 돌려준다. 전체 타임아웃은
     * 최대 30초로 클램프되며, 시간이 다 되면 그 시점의 스텝을 실패로 기록하고 끝낸다.
     * `stopOnError`(기본 true)면 첫 실패 스텝에서 멈추고, false면 남은 스텝을 계속 실행한다.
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
        val startedAt = SystemClock.uptimeMillis()
        val results = ArrayList<Map<String, Any?>>()
        val pendingTimers = ArrayList<Runnable>()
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
            once.deliver(BatchPolicy.outcome(results))
        }

        fun completeStep(step: BatchStep, ok: Boolean, value: Any?, error: String?) {
            if (finished) return
            val duration = (SystemClock.uptimeMillis() - currentStartedAt).coerceAtLeast(0L)
            results.add(BatchPolicy.stepResult(step.index, step.type, ok, duration, value, error))
            currentIndex = -1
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
                currentIndex = -1
            }
            finished = true
            clearTimers()
            once.deliver(BatchPolicy.outcome(results))
        }
        overallTimeout = timeoutRunnable
        mainHandler.postDelayed(timeoutRunnable, budget)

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

            val stepCmd = step.cmd
            if (stepCmd == null) {
                completeStep(step, false, null, "스텝 명령이 없습니다")
                return
            }
            val synthetic = RelayCommand(id = command.id, cmd = stepCmd, args = step.args, at = command.at)
            // 스텝 콜백은 결과 배열을 메인 스레드에서만 만진다(타임아웃 스레드가 부르면 메인으로 옮긴다).
            val stepOnce = OnceCallback({ outcome ->
                if (!finished) {
                    when (outcome) {
                        is CommandOutcome.Success -> completeStep(step, true, outcome.data, null)
                        is CommandOutcome.Failure -> completeStep(step, false, null, outcome.error)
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
            tapSelector(selector, once, allowLightRetry)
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
        tapSelector(selector, once, allowLightRetry)
    }

    /**
     * CSS selector → 뷰포트 가운데로 스크롤 → `elementFromPoint` 가림 검증 → 중앙 좌표 →
     * [CoordinateMapper]로 WebView px 변환 → 네이티브 `MotionEvent` 탭.
     * 실패는 표준 reason(`not_found`/`in_iframe`/`not_visible`/`offscreen`/`obscured_by`)을 붙여 돌려준다.
     */
    private fun tapSelector(selector: String, once: OnceCallback, allowLightRetry: Boolean) {
        val view = RemoteWebContainer.obtain()
        ScreenCapture.ensureMeasured(view)
        updateViewportMetrics(view)
        val script = WebScripts.tapSelectorScript(selector)
        val cancel = withTimeout(EVAL_TIMEOUT_MILLIS, once) { "요소 탭 시간 초과" }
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
                    tapSelector(selector, once, allowLightRetry = false)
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
            dispatchPointTap(view, web.x, web.y) { accepted ->
                RemoteWebContainer.flushCookies()
                if (!accepted) {
                    once.fail("탭 이벤트를 WebView에 전달하지 못했습니다")
                    return@dispatchPointTap
                }
                once.succeed(
                    mapOf(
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
                    ),
                )
            }
        }
    }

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
    private fun withTimeout(timeoutMillis: Long, once: OnceCallback, reason: () -> String): () -> Unit {
        val future = timeoutScheduler.schedule({ once.timeout(reason()) }, timeoutMillis, TimeUnit.MILLISECONDS)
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
        const val TORRENT_TIMEOUT_MILLIS = TorrentLimits.COMMAND_TIMEOUT_MILLIS

        /** `ACTION_DOWN` → `ACTION_UP` 간격(ms). 40~100ms 범위(P0-4). */
        const val TAP_HOLD_MILLIS = 50L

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

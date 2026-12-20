package com.kkabi.remoteweb.relay

import android.content.Context
import android.os.Handler
import android.os.Looper
import android.os.SystemClock
import android.view.MotionEvent
import android.webkit.WebView
import com.kkabi.remoteweb.state.LightModePolicy
import com.kkabi.remoteweb.state.PlaybackProbe
import com.kkabi.remoteweb.state.UrlCheck
import com.kkabi.remoteweb.torrent.TorrentLimits
import com.kkabi.remoteweb.web.RemoteSettings
import com.kkabi.remoteweb.web.RemoteWebContainer
import com.kkabi.remoteweb.web.ScreenCapture
import java.util.concurrent.atomic.AtomicBoolean

/** 명령 실행기. [RelayPoller]가 폴링 스레드에서 부르고, 구현이 메인 스레드로 옮겨 실행한다. */
interface CommandRunner {
    fun run(command: RelayCommand, callback: (CommandOutcome) -> Unit)
}

/**
 * 명령 실행기.
 *
 * WebView API는 전부 메인 스레드에서만 만질 수 있으므로 [run]은 곧바로 메인 핸들러로 넘긴다.
 * 결과 콜백은 메인 스레드에서 한 번만 불린다(중복·늦은 콜백은 [OnceCallback]이 막는다).
 *
 * 전원·폴링 제어(`sleep`·`wake`·`standby`·`resume`)는 WebView가 아니라 [DeviceControl]로 넘긴다.
 * 원격 토렌트 명령 5종은 [TorrentControl]로 넘긴다(PR A에서는 엔진이 없어 `null`이면
 * "토렌트 엔진이 준비되지 않았습니다"로 실패한다). 각 토렌트 명령은 15초 제한을 건다.
 * 쿠키는 `CookieManager.flush()`로 디스크에만 쓰고, 값은 응답·로그에 담지 않는다.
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
            CommandName.TYPE -> type(command, once, allowLightRetry)
            CommandName.SCROLL -> scroll(command, once, allowLightRetry)
            CommandName.EVAL -> eval(command, once)
            CommandName.STATE -> state(once)
            CommandName.SCREENSHOT -> screenshot(once)
            CommandName.SLEEP,
            CommandName.WAKE,
            CommandName.STANDBY,
            CommandName.RESUME,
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
                val waitMs = step.waitMs.coerceAtMost(remaining)
                if (waitMs <= 0L) {
                    completeStep(step, false, null, BatchPolicy.timeoutError(budget))
                    return
                }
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
            val stepOnce = OnceCallback { outcome ->
                if (!finished) {
                    when (outcome) {
                        is CommandOutcome.Success -> completeStep(step, true, outcome.data, null)
                        is CommandOutcome.Failure -> completeStep(step, false, null, outcome.error)
                        is CommandOutcome.Batch -> completeStep(step, outcome.ok, outcome.steps, outcome.error)
                    }
                }
            }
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

    // ---- click -------------------------------------------------------------

    private fun click(command: RelayCommand, once: OnceCallback, allowLightRetry: Boolean = true) {
        val selector = command.selector
        if (selector != null) {
            clickBySelector(selector, once, allowLightRetry)
            return
        }
        val x = command.x
        val y = command.y
        if (x == null || y == null) {
            once.fail("click에는 selector 또는 x·y가 필요합니다")
            return
        }
        clickByPoint(x, y, once)
    }

    private fun clickBySelector(selector: String, once: OnceCallback, allowLightRetry: Boolean = true) {
        val view = RemoteWebContainer.obtain()
        val script = "(function(){" +
            "var sel=" + Json.stringify(selector) + ";" +
            "var el=null;try{el=document.querySelector(sel);}catch(e){return JSON.stringify({ok:false,reason:'selector 형식 오류'});}" +
            "if(!el){return JSON.stringify({ok:false,reason:'요소를 찾지 못했습니다'});}" +
            "try{el.scrollIntoView({block:'center',inline:'center'});}catch(e){}" +
            "var r=el.getBoundingClientRect();var cx=r.left+r.width/2;var cy=r.top+r.height/2;" +
            "var opts={bubbles:true,cancelable:true,view:window,clientX:cx,clientY:cy};" +
            "['pointerover','mouseover','mousedown','mouseup','click'].forEach(function(t){" +
            "try{el.dispatchEvent(new MouseEvent(t,opts));}catch(e){}});" +
            "return JSON.stringify({ok:true,tag:String(el.tagName||'')," +
            "text:String((el.innerText||el.value||'')).slice(0,120)," +
            "x:Math.round(cx),y:Math.round(cy)});})()"

        val cancel = withTimeout(EVAL_TIMEOUT_MILLIS, once) { "요소 클릭 시간 초과" }
        view.evaluateJavascript(script) { raw ->
            cancel()
            val parsed = StateProbe.parse(raw)
            if (parsed == null) {
                once.fail("요소 클릭 결과를 읽지 못했습니다")
                return@evaluateJavascript
            }
            if (parsed["ok"] == true) {
                // 로그인·출석체크 뒤 세션이 유지되도록 쿠키를 디스크에 기록한다(값은 어디에도 남기지 않는다).
                RemoteWebContainer.flushCookies()
                once.succeed(
                    mapOf(
                        "tag" to parsed["tag"],
                        "text" to parsed["text"],
                        "x" to parsed["x"],
                        "y" to parsed["y"],
                    ),
                )
            } else {
                val reason = parsed["reason"]?.toString()?.takeIf { it.isNotBlank() } ?: "요소를 클릭하지 못했습니다"
                failOrRetryLight(selector, reason, allowLightRetry, once) {
                    clickBySelector(selector, once, allowLightRetry = false)
                }
            }
        }
    }

    private fun clickByPoint(x: Int, y: Int, once: OnceCallback) {
        val view: WebView = RemoteWebContainer.obtain()
        ScreenCapture.ensureMeasured(view)
        val downTime = SystemClock.uptimeMillis()
        val down = MotionEvent.obtain(downTime, downTime, MotionEvent.ACTION_DOWN, x.toFloat(), y.toFloat(), 0)
        val up = MotionEvent.obtain(downTime, downTime + TAP_HOLD_MILLIS, MotionEvent.ACTION_UP, x.toFloat(), y.toFloat(), 0)
        try {
            view.requestFocus()
            view.dispatchTouchEvent(down)
            view.dispatchTouchEvent(up)
        } finally {
            down.recycle()
            up.recycle()
        }
        once.succeed(mapOf("x" to x, "y" to y, "clicked" to true))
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

    private fun state(once: OnceCallback) {
        val view = RemoteWebContainer.obtain()
        val device = control?.status() ?: DeviceControl.idleStatus()
        val cancel = withTimeout(EVAL_TIMEOUT_MILLIS, once) { "상태 확인 시간 초과" }
        view.evaluateJavascript(StateProbe.SCRIPT) { raw ->
            cancel()
            val data = StateProbe.parse(raw)
            once.succeed(StateProbe.merge(data, view.url ?: "", view.title ?: "", device))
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

    /** 제한 시간이 지나면 실패로 확정한다. 반환값은 콜백에서 불러 타이머를 끄는 함수. */
    private fun withTimeout(timeoutMillis: Long, once: OnceCallback, reason: () -> String): () -> Unit {
        val runnable = Runnable { once.fail(reason()) }
        mainHandler.postDelayed(runnable, timeoutMillis)
        return { mainHandler.removeCallbacks(runnable) }
    }

    private class OnceCallback(private val delegate: (CommandOutcome) -> Unit) {
        private val delivered = AtomicBoolean(false)

        fun deliver(outcome: CommandOutcome) {
            if (delivered.compareAndSet(false, true)) delegate(outcome)
        }

        fun succeed(data: Map<String, Any?>) = deliver(CommandOutcome.Success(data))

        fun fail(reason: String) = deliver(CommandOutcome.Failure(reason))
    }

    companion object {
        const val PAGE_TIMEOUT_MILLIS = 15_000L
        const val EVAL_TIMEOUT_MILLIS = 10_000L
        const val CAPTURE_TIMEOUT_MILLIS = 15_000L
        const val LIGHT_FALLBACK_RETRY_TIMEOUT_MILLIS = 10_000L
        const val TORRENT_TIMEOUT_MILLIS = TorrentLimits.COMMAND_TIMEOUT_MILLIS
        const val TAP_HOLD_MILLIS = 50L

        /** `evaluateJavascript` 결과를 값으로 푼다. 문자열은 한 번 더 감싸여 오므로 벗겨 낸다. */
        fun decodeJsValue(raw: String?): Any? {
            val text = raw?.trim() ?: return null
            if (text.isEmpty() || text == "null") return null
            val unwrapped = PlaybackProbe.unwrap(text) ?: return text
            return Json.parseOrNull(unwrapped) ?: unwrapped
        }
    }
}

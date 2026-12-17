package com.kkabi.remoteweb.relay

import android.content.Context
import android.os.Handler
import android.os.Looper
import android.os.SystemClock
import android.view.MotionEvent
import android.webkit.WebView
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

    private fun execute(command: RelayCommand, once: OnceCallback) {
        val invalid = CommandParser.validate(command)
        if (invalid != null) {
            once.fail(invalid)
            return
        }
        when (command.cmd) {
            CommandName.OPEN -> open(command, once)
            CommandName.CLICK -> click(command, once)
            CommandName.TYPE -> type(command, once)
            CommandName.SCROLL -> scroll(command, once)
            CommandName.EVAL -> eval(command, once)
            CommandName.STATE -> state(once)
            CommandName.SCREENSHOT -> screenshot(once)
            CommandName.SLEEP,
            CommandName.WAKE,
            CommandName.STANDBY,
            CommandName.RESUME,
            -> power(command, once)
            CommandName.TORRENT_ADD,
            CommandName.TORRENT_STATUS,
            CommandName.TORRENT_PAUSE,
            CommandName.TORRENT_RESUME,
            CommandName.TORRENT_REMOVE,
            -> torrent(command, once)
        }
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

    private fun click(command: RelayCommand, once: OnceCallback) {
        val selector = command.selector
        if (selector != null) {
            clickBySelector(selector, once)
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

    private fun clickBySelector(selector: String, once: OnceCallback) {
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
                once.fail(parsed["reason"]?.toString()?.takeIf { it.isNotBlank() } ?: "요소를 클릭하지 못했습니다")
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

    private fun type(command: RelayCommand, once: OnceCallback) {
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
                once.fail(parsed["reason"]?.toString()?.takeIf { it.isNotBlank() } ?: "글자를 넣지 못했습니다")
            }
        }
    }

    // ---- scroll -------------------------------------------------------------

    private fun scroll(command: RelayCommand, once: OnceCallback) {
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
                once.fail(parsed["reason"]?.toString()?.takeIf { it.isNotBlank() } ?: "스크롤하지 못했습니다")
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

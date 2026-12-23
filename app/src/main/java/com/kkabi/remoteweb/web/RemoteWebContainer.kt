package com.kkabi.remoteweb.web

import android.annotation.SuppressLint
import android.content.Context
import android.graphics.Bitmap
import android.graphics.Color
import android.net.Uri
import android.os.Handler
import android.os.Looper
import android.os.Message
import android.util.Log
import android.view.View
import android.view.ViewGroup
import android.view.Window
import android.webkit.CookieManager
import android.webkit.JsPromptResult
import android.webkit.JsResult
import android.webkit.RenderProcessGoneDetail
import android.webkit.ValueCallback
import android.webkit.WebChromeClient
import android.webkit.WebResourceError
import android.webkit.WebResourceRequest
import android.webkit.WebSettings
import android.webkit.WebView
import android.webkit.WebViewClient
import android.widget.FrameLayout
import androidx.annotation.MainThread
import com.kkabi.remoteweb.relay.UploadFilePolicy
import com.kkabi.remoteweb.state.LightModePolicy
import com.kkabi.remoteweb.state.RemoteWebState
import com.kkabi.remoteweb.state.UrlCheck
import com.kkabi.remoteweb.state.UrlDisplay
import com.kkabi.remoteweb.state.UrlValidator
import com.kkabi.remoteweb.state.UserAgentMode
import com.kkabi.remoteweb.state.UserAgents
import com.kkabi.remoteweb.state.WebHostAction
import com.kkabi.remoteweb.state.WebHostPlan
import java.io.File
import java.lang.ref.WeakReference
import java.util.concurrent.atomic.AtomicBoolean

/** 페이지 로딩 결과. 명령 실행기가 `open` 결과로 그대로 돌려준다. */
data class PageLoadEvent(
    val url: String,
    val title: String,
    val ok: Boolean,
    val error: String? = null,
)

/**
 * 앱 범위 WebView 컨테이너.
 *
 * WebView를 Activity가 아니라 Application 컨텍스트로 만들어 이 객체가 소유한다.
 * 그래서 화면 회전으로 Activity가 다시 만들어지거나 앱이 뒤로 가도 재생 중인 WebView가
 * 파괴되지 않는다. 화면이 필요하면 [attachTo]로 잠깐 붙이고, 화면이 사라질 때 [detach]만
 * 하면 된다([destroy]는 서비스가 끝날 때 한 번).
 *
 * 보안 기본값: 파일·콘텐츠 접근 차단, 혼합 콘텐츠 차단, `addJavascriptInterface` 미사용.
 * 페이지 조작은 중계 명령 실행기가 `evaluateJavascript`로만 수행한다.
 *
 * ## 백그라운드 유지(v0.4.0)
 * 화면이 사라지면 [park]로 **서비스가 소유한 오프스크린 호스트**에 잠시 옮겨 둔다. WebView를
 * `onPause()`·`pauseTimers()`로 멈추지 않고 `onResume()`·`resumeTimers()`만 부르므로, 앱이 뒤로
 * 가거나 화면이 꺼져도 JS 타이머·네트워크·영상 재생이 이어진다. **`destroy()`는 서비스가 끝날 때
 * 한 번**뿐이다(Activity 생명주기와 무관).
 *
 * ## 팝업·새 창
 * 사람이 없어 팝업을 닫아 줄 수 없으므로 `onCreateWindow`를 가로채 [PopupPolicy]가 https로
 * 확인한 주소를 **현재 창에서** 연다(보이지 않는 sink WebView 하나만 재사용하고, 서비스 종료 시
 * 함께 파기한다).
 *
 * 주소는 **[loadUrl] 안에서 다시 검증**한다. 서비스·명령 실행기·화면 어디서 들어오든
 * http·file·javascript 같은 스킴이 WebView까지 닿지 않게 한 곳에서 막는다.
 */
@SuppressLint("StaticFieldLeak")
object RemoteWebContainer {

    private var appContext: Context? = null
    private var webView: WebView? = null
    private var hostRef: WeakReference<ViewGroup>? = null
    private var windowRef: WeakReference<Window>? = null

    /** 화면이 없을 때 WebView를 담아 두는 서비스 소유 호스트(Activity 참조 없음). */
    private var parkHost: FrameLayout? = null

    /** 팝업 요청을 받아 현재 창으로 옮기는 보이지 않는 WebView(필요할 때 1개만). */
    private var popupSink: WebView? = null

    private val mainHandler = Handler(Looper.getMainLooper())

    @Volatile
    private var mode: UserAgentMode = UserAgentMode.DESKTOP

    /** 경량 모드(이미지 로딩 차단) — [applyLightMode]로 켜고 [fallbackFromLightMode]로 자동 해제한다. */
    @Volatile
    private var lightMode: Boolean = false

    /** `open` 명령이 페이지 로딩 끝을 기다릴 때 쓰는 대기열. */
    private val pageWaiters = mutableListOf<PageWaiter>()

    /** 메인 프레임 로딩이 끝날 때 알림을 받는 곳(서비스 watchdog이 `onPingOk`로 사용). Activity 참조 없음. */
    @Volatile
    private var pageFinishedObserver: (() -> Unit)? = null

    /** 렌더러 프로세스가 죽었을 때(`onRenderProcessGone`) 알림(서비스 watchdog이 HUNG 기록). */
    @Volatile
    private var renderProcessGoneObserver: (() -> Unit)? = null

    /** 재생성 복구가 겹치지 않게 막는 기. */
    private val recreating = AtomicBoolean(false)

    /**
     * v0.8.0 — `upload_file` 명령과 `onShowFileChooser` 사이의 대기 상태·임시 파일 정리.
     * 장전(armed)한 파일을 파일 선택기 콜백에 넘기고, 콜백이 없거나 실패하면 반드시 `null`로 해제한다.
     */
    val fileUploads = FileUploadController()

    private class PageWaiter(
        val callback: (PageLoadEvent) -> Unit,
        val timeout: Runnable,
    )

    val userAgentMode: UserAgentMode get() = mode

    /** 지금 경량 모드(이미지 차단)가 켜져 있는가. */
    val isLightModeEffective: Boolean get() = lightMode

    /**
     * 경량 모드 토글 — `WebSettings.blockNetworkImage`를 바꾸고(새로 불러오는 리소스부터 적용)
     * 설정과 상태 스냅샷에 반영한다. [persist]가 false면 저장소는 건드리지 않는다(앱 시작 시 복원).
     */
    @MainThread
    fun applyLightMode(enabled: Boolean, persist: Boolean = true): Boolean {
        lightMode = enabled
        webView?.settings?.blockNetworkImage = enabled
        if (persist) appContext?.let { RemoteSettings.saveLightMode(it, enabled) }
        RemoteWebState.store.update { it.copy(lightMode = enabled) }
        return enabled
    }

    /**
     * 경량 모드 자동 해제 폴백(`[Muse]` 제안) — 캡차·이미지 요소가 필요해 보이면 이미지 로딩을
     * 되살리고 저장값도 OFF로 바꾼다. 이미 꺼져 있으면 아무 것도 안 하고 false.
     */
    @MainThread
    fun fallbackFromLightMode(reason: String): Boolean {
        if (!lightMode) return false
        lightMode = false
        webView?.settings?.blockNetworkImage = false
        appContext?.let { RemoteSettings.saveLightMode(it, false) }
        RemoteWebState.store.update {
            it.copy(lightMode = false, lastCommand = "경량 모드 자동 해제(이미지 로딩 재개): $reason")
        }
        return true
    }

    /** 화면을 켜 둘 때 WebView에도 `keepScreenOn`을 같이 걸어 둔다(창 플래그 보강). */
    @MainThread
    fun setKeepScreenOn(keep: Boolean) {
        webView?.keepScreenOn = keep
    }

    fun install(context: Context) {
        appContext = context.applicationContext
        // v0.8.0 — 지난 실행에서 남은 업로드 임시 파일(24시간 초과)을 앱 시작 시 정리한다.
        runCatching {
            val root = File(context.applicationContext.cacheDir, UploadFilePolicy.TEMP_DIR_NAME)
            UploadFilePolicy.pruneOrphans(root, System.currentTimeMillis())
        }
    }

    fun isInstalled(): Boolean = appContext != null

    fun isAlive(): Boolean = webView != null

    fun peek(): WebView? = webView

    /** 지금 웹 화면에 열려 있는 주소(없으면 `null`). 화면이 상태를 그릴 때 실제 주소로 쓴다. */
    fun currentUrl(): String? = webView?.url

    /**
     * 지금 열려 있는 페이지를 다시 읽는다. 아직 아무 페이지도 없으면(WebView 없음·`about:blank`)
     * `false`를 돌려주고 아무 것도 하지 않는다 — 검은 화면을 다시 그려 봐야 달라지지 않는다.
     */
    @MainThread
    fun reloadCurrent(): Boolean {
        val view = webView ?: return false
        val current = view.url
        if (UrlDisplay.isBlankUrl(current)) return false
        return runCatching {
            view.reload()
            true
        }.getOrDefault(false)
    }

    /** 지금 화면(Activity) 자리에 붙어 있는가. 화면이 상태를 그릴 때 불필요한 재부착을 피하는 데 쓴다. */
    @MainThread
    fun isOnScreen(): Boolean {
        val view = webView ?: return false
        val screen = hostRef?.get() ?: return false
        return view.parent === screen
    }

    /** 서비스 소유 오프스크린 호스트에 붙어 있는가. */
    @MainThread
    fun isParked(): Boolean {
        val view = webView ?: return false
        val host = parkHost ?: return false
        return view.parent === host
    }

    /** 화면에 붙어 있을 때의 Window. `screenshot`이 PixelCopy를 쓸 수 있는지 판단하는 데 쓴다. */
    fun peekWindow(): Window? = windowRef?.get()

    /** WebView를 (없으면 만들어서) 돌려준다. 반드시 메인 스레드에서 호출. */
    @MainThread
    fun obtain(): WebView {
        webView?.let { return it }
        val context = appContext ?: error("RemoteWebContainer.install()을 먼저 호출해야 합니다")
        val created = WebView(context)
        created.setBackgroundColor(Color.BLACK)

        created.settings.apply {
            javaScriptEnabled = true
            domStorageEnabled = true
            // VOD 자동재생: 사용자 제스처 없이도 재생되게 한다.
            mediaPlaybackRequiresUserGesture = false
            // 새 창·팝업은 onCreateWindow에서 받아 현재 창으로 옮긴다(아래 WebChromeClient).
            javaScriptCanOpenWindowsAutomatically = true
            setSupportMultipleWindows(true)
            allowFileAccess = false
            allowContentAccess = false
            setSupportZoom(true)
            builtInZoomControls = false
            displayZoomControls = false
            loadWithOverviewMode = true
            useWideViewPort = true
            mixedContentMode = WebSettings.MIXED_CONTENT_NEVER_ALLOW
            cacheMode = WebSettings.LOAD_DEFAULT
            userAgentString = UserAgents.of(mode)
            // 경량 모드면 이미지 네트워크 요청을 막는다(텍스트·버튼 위주 작업에서 빠르고 가볍다).
            blockNetworkImage = lightMode
        }

        created.webViewClient = object : WebViewClient() {
            /**
             * 렌더러 프로세스가 죽었을 때(v0.7.0 P0-1): `true`를 돌려 앱이 직접 안전하게 파괴·재생성한다.
             * (`false`/미처리면 시스템이 앱 프로세스까지 종료한다.) 새 WebView를 지금 주소로 다시 열고,
             * watchdog은 HUNG → RECOVERED로 기록한다. Activity·Window 참조는 그대로 쓰지 않는다.
             */
            override fun onRenderProcessGone(view: WebView?, detail: RenderProcessGoneDetail?): Boolean {
                Log.w(TAG, "WebView 렌더러 프로세스 종료 — 안전 재생성 복구")
                runCatching { renderProcessGoneObserver?.invoke() }
                RemoteWebState.store.update { it.copy(lastCommand = "WebView 렌더러 종료 — 새로 만들어 복구 중") }
                mainHandler.post { recreateForRecovery("renderProcessGone") }
                return true
            }

            override fun onPageFinished(view: WebView, url: String) {
                // 로그인 세션이 다음 실행에도 남도록 쿠키를 디스크에 기록한다(값은 읽지 않는다).
                flushCookies()
                if (!lightMode) {
                    publishPageFinished(view, url)
                    return
                }
                // 경량 모드: 캡차 요소가 있는 페이지면 이미지 로딩을 되살리고 페이지를 한 번 다시 읽는다.
                // fallbackFromLightMode가 lightMode를 false로 바꾸므로 다시 들어왔을 때는 그대로 완료된다.
                view.evaluateJavascript(LightModePolicy.PROBE_SCRIPT) { raw ->
                    val probe = LightModePolicy.parseProbe(raw)
                    if (LightModePolicy.shouldFallbackOnProbe(lightMode, probe) &&
                        fallbackFromLightMode("캡차 요소 감지")
                    ) {
                        runCatching { view.reload() }
                        return@evaluateJavascript
                    }
                    publishPageFinished(view, url)
                }
            }

            override fun onReceivedError(view: WebView, request: WebResourceRequest, error: WebResourceError) {
                if (!request.isForMainFrame) return
                val description = error.description?.toString().orEmpty().ifBlank { "페이지 오류" }
                RemoteWebState.store.update {
                    it.copy(lastCommand = "페이지 오류: $description", pageError = description)
                }
                deliverPageEvent(PageLoadEvent(url = request.url?.toString().orEmpty(), title = "", ok = false, error = description))
            }
        }
        created.webChromeClient = object : WebChromeClient() {
            /**
             * JS 알림/확인/입력 창은 사람이 없으므로 자동으로 닫는다(v0.7.0 P0-1).
             * 로그에는 **종류만** 남긴다(메시지·URL·입력값 등 민감정보 없음).
             */
            override fun onJsAlert(view: WebView?, url: String?, message: String?, result: JsResult?): Boolean {
                Log.i(TAG, "JS 알림창 자동 닫기(alert)")
                runCatching { result?.cancel() }
                return true
            }

            override fun onJsConfirm(view: WebView?, url: String?, message: String?, result: JsResult?): Boolean {
                Log.i(TAG, "JS 확인창 자동 취소(confirm)")
                runCatching { result?.cancel() }
                return true
            }

            override fun onJsPrompt(
                view: WebView?,
                url: String?,
                message: String?,
                defaultValue: String?,
                result: JsPromptResult?,
            ): Boolean {
                Log.i(TAG, "JS 입력창 자동 취소(prompt)")
                runCatching { result?.cancel() }
                return true
            }

            override fun onReceivedTitle(view: WebView?, title: String?) {
                RemoteWebState.store.update { it.copy(title = title.orEmpty()) }
            }

            /**
             * `window.open`·`target="_blank"` 등 새 창 요청. 팝업을 사람이 다룰 수 없으므로
             * https로 확인한 주소를 **현재 창에서** 연다. 확인되지 않는 주소는 버린다.
             */
            override fun onCreateWindow(
                view: WebView?,
                isDialog: Boolean,
                isUserGesture: Boolean,
                resultMsg: Message,
            ): Boolean {
                val transport = resultMsg.obj as? WebView.WebViewTransport ?: return false
                transport.webView = popupSink()
                resultMsg.sendToTarget()
                return true
            }

            override fun onCloseWindow(window: WebView?) {
                // 팝업은 현재 창으로 옮겼으므로 닫을 창이 없다(재사용할 sink는 그대로 둔다).
            }

            /**
             * 파일 선택기 요청(v0.8.0) — 사람이 없으므로 선택기를 띄우지 않고 콜백을 즉시 해제한다.
             *
             * - `upload_file` 명령이 미리 장전한 파일이 있으면 `Uri.fromFile`로 `ValueCallback`을 채우고
             *   [FileUploadController.onDeliveryResult]로 성공/실패를 알린다(성공 시 60초 뒤 임시 파일 삭제 예약).
             * - 장전된 파일이 없거나 이미 마감이 지났으면 `onReceiveValue(null)`로 **반드시 해제**하고 `true`를
             *   돌려준다 — 그렇지 않으면 WebView 파일 선택기가 먹통(다음 요청도 콜백을 못 받음)이 된다.
             */
            override fun onShowFileChooser(
                view: WebView?,
                filePathCallback: ValueCallback<Array<Uri>>?,
                fileChooserParams: WebChromeClient.FileChooserParams?,
            ): Boolean {
                val callback = filePathCallback ?: return false
                when (val decision = fileUploads.onShowFileChooser()) {
                    is FileUploadController.ChooserDecision.Deliver -> {
                        val pending = decision.pending
                        val uri = Uri.fromFile(File(pending.path))
                        val delivered = runCatching { callback.onReceiveValue(arrayOf(uri)) }.isSuccess
                        fileUploads.onDeliveryResult(pending.fileId, delivered)
                        if (delivered) {
                            mainHandler.postDelayed(
                                { fileUploads.purgeDueCleanups() },
                                UploadFilePolicy.TEMP_DELETE_DELAY_MS,
                            )
                            Log.i(TAG, "파일 선택기에 업로드 파일 전달(file_id=${pending.fileId.take(8)}…)")
                        } else {
                            Log.w(TAG, "파일 선택기 콜백에 업로드 파일을 전달하지 못했습니다")
                        }
                    }
                    FileUploadController.ChooserDecision.ReleaseNull -> {
                        runCatching { callback.onReceiveValue(null) }
                        Log.i(TAG, "파일 선택기 요청 자동 취소(대기 중인 업로드 없음)")
                    }
                }
                return true
            }
        }

        // 로그인 1회 유지: 쿠키 허용 + 서드파티 쿠키 허용.
        CookieManager.getInstance().apply {
            setAcceptCookie(true)
            setAcceptThirdPartyCookies(created, true)
        }

        webView = created
        resumeWebView(created)
        return created
    }

    /**
     * 새 창 요청을 받아 두는 보이지 않는 WebView. 실제로는 `onPageStarted`에서 주소만 꺼내
     * [loadUrl]로 현재 창에 싣고 자기 자신은 `about:blank`로 되돌린다(JS·저장소는 끔).
     * 서비스 종료 시 [destroy]에서 함께 파기한다.
     */
    @MainThread
    private fun popupSink(): WebView {
        popupSink?.let { return it }
        val context = appContext ?: error("RemoteWebContainer.install()을 먼저 호출해야 합니다")
        val sink = WebView(context)
        sink.settings.apply {
            javaScriptEnabled = false
            domStorageEnabled = false
            allowFileAccess = false
            allowContentAccess = false
            blockNetworkImage = true
            cacheMode = WebSettings.LOAD_NO_CACHE
        }
        sink.webViewClient = object : WebViewClient() {
            override fun onPageStarted(view: WebView, url: String, favicon: Bitmap?) {
                openPopupInCurrentView(url)
                runCatching {
                    view.stopLoading()
                    view.loadUrl("about:blank")
                }
            }

            override fun shouldOverrideUrlLoading(view: WebView, request: WebResourceRequest): Boolean {
                openPopupInCurrentView(request.url?.toString())
                return true
            }
        }
        popupSink = sink
        return sink
    }

    /** 페이지 로딩 완료를 상태·대기열에 알린다. 경량 모드 폴백 재로딩이 끝난 뒤에만 불린다. */
    private fun publishPageFinished(view: WebView, url: String) {
        RemoteWebState.store.update {
            it.copy(
                url = url,
                title = view.title.orEmpty(),
                lastCommand = "페이지 열림",
                // 빈 화면으로 끝났으면(오류 페이지 포함) 앞서 기록한 오류 사유를 남겨 둔다.
                pageError = if (UrlDisplay.isBlankUrl(url)) it.pageError else "",
            )
        }
        runCatching { pageFinishedObserver?.invoke() }
        deliverPageEvent(PageLoadEvent(url = url, title = view.title.orEmpty(), ok = true))
    }

    private fun openPopupInCurrentView(raw: String?) {
        val target = PopupPolicy.target(raw) ?: return
        mainHandler.post { loadUrl(target) }
    }

    /**
     * 화면 프리뷰 자리에 붙인다. 이미 붙어 있으면 아무 것도 하지 않는다(파괴 금지).
     * **WebView를 새로 만들지 않는다** — 서비스가 시작할 때만 생기고, 화면은 있는 것을 붙일 뿐이다
     * (서비스가 멈춘 뒤 화면이 빈 WebView를 새로 만들어 메모리에 남기는 일을 막는다).
     */
    @MainThread
    fun attachTo(host: ViewGroup) {
        val view = webView ?: return
        val currentParent = view.parent as? ViewGroup
        if (currentParent === host) return
        currentParent?.removeView(view)
        host.removeAllViews()
        host.addView(
            view,
            ViewGroup.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.MATCH_PARENT,
            ),
        )
        hostRef = WeakReference(host)
        windowRef = runCatching {
            (host.context as? android.app.Activity)?.window?.let { WeakReference(it) }
        }.getOrNull()
        resumeWebView(view)
    }

    /**
     * 서비스가 WebView를 얻은 직후 불러 **먼저 서비스 오프스크린 호스트에 자리를 잡게** 한다.
     *
     * [WebHostPlan.onServiceObtain] 판단을 따르므로 **화면에 이미 붙어 있는 WebView는 떼어내지 않고**,
     * 이미 오프스크린 호스트에 있으면 아무 것도 하지 않는다(idempotent). 그래서 앱을 보는 중에
     * 서비스를 다시 시작하거나 주소를 열어도 화면이 깜빡이거나 입력 포커스를 잃지 않는다.
     */
    @MainThread
    fun parkUnlessOnScreen() {
        val view = webView ?: return
        when (
            WebHostPlan.onServiceObtain(
                alive = true,
                onScreen = isOnScreen(),
                onParkHost = isParked(),
            )
        ) {
            WebHostAction.PARK_OFFSCREEN -> park()
            // 이미 자리가 맞다 — 옮기지 않고 타이머만 깨워 둔다.
            WebHostAction.LEAVE, WebHostAction.ATTACH_SCREEN -> resumeWebView(view)
        }
    }

    /**
     * 화면에서 떼어 내 **서비스가 소유한 오프스크린 호스트**에 옮긴다. WebView는 파기하지 않고
     * `onResume()`·`resumeTimers()`로 JS 타이머·네트워크·재생을 계속 돌린다.
     * 호스트는 applicationContext로 만들어 Activity를 붙잡지 않는다.
     * 이미 그 호스트에 있으면 아무 것도 하지 않는다(idempotent).
     */
    @MainThread
    fun park() {
        val view = webView ?: return
        val context = appContext ?: return
        val host = parkHost ?: FrameLayout(context).also { parkHost = it }
        if (view.parent === host) {
            resumeWebView(view)
            return
        }
        (view.parent as? ViewGroup)?.removeView(view)
        host.removeAllViews()
        host.addView(
            view,
            ViewGroup.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.MATCH_PARENT,
            ),
        )
        view.visibility = View.VISIBLE
        hostRef?.clear()
        hostRef = null
        windowRef?.clear()
        windowRef = null
        resumeWebView(view)
    }

    /** WebView 타이머를 깨운다. `onPause()`·`pauseTimers()`는 어디에서도 부르지 않는다. */
    private fun resumeWebView(view: WebView) {
        runCatching {
            view.onResume()
            view.resumeTimers()
        }
    }

    /** 쿠키를 디스크에 기록한다(로그인 유지). 쿠키 값은 읽지도, 남기지도 않는다. */
    fun flushCookies() {
        runCatching { CookieManager.getInstance().flush() }
    }

    /** 화면에서만 떼어 낸다. WebView와 재생 상태는 그대로 둔다. */
    @MainThread
    fun detach() {
        val view = webView ?: return
        (view.parent as? ViewGroup)?.removeView(view)
        hostRef?.clear()
        hostRef = null
        windowRef?.clear()
        windowRef = null
    }

    /** UA 모드 전환. [reload]가 true면 현재 페이지를 다시 연다. */
    @MainThread
    fun setUserAgentMode(newMode: UserAgentMode, reload: Boolean = true) {
        mode = newMode
        RemoteWebState.store.update { it.copy(uaMode = newMode) }
        val view = webView ?: return
        val currentUrl = view.url
        view.settings.userAgentString = UserAgents.of(newMode)
        if (reload && !currentUrl.isNullOrBlank()) view.reload()
    }

    /**
     * 주소를 열기 전 **HTTPS 재검증**. 거부하면 WebView는 건드리지 않고 이유만 돌려준다.
     * 반환값이 [UrlCheck.Valid]일 때만 실제 로딩이 시작된다.
     */
    @MainThread
    fun loadUrl(url: String): UrlCheck {
        when (val checked = UrlValidator.check(url)) {
            is UrlCheck.Invalid -> {
                RemoteWebState.store.update { it.copy(lastCommand = "열기 거부: ${checked.reason}") }
                return checked
            }

            is UrlCheck.Valid -> {
                RemoteWebState.store.update {
                    it.copy(url = checked.url, lastCommand = "열기 요청", pageError = "")
                }
                obtain().loadUrl(checked.url)
                return checked
            }
        }
    }

    /**
     * 메인 프레임 로딩 완료를 기다린다. [timeoutMillis] 안에 끝나지 않으면 실패 이벤트를 준다.
     * 콜백은 항상 메인 스레드에서 한 번만 불린다.
     */
    @MainThread
    fun awaitPageFinished(timeoutMillis: Long, callback: (PageLoadEvent) -> Unit) {
        var delivered = false
        val deliver: (PageLoadEvent) -> Unit = { event ->
            if (!delivered) {
                delivered = true
                callback(event)
            }
        }
        val timeout = Runnable {
            pageWaiters.removeAll { it.callback === deliver }
            deliver(PageLoadEvent(url = webView?.url.orEmpty(), title = "", ok = false, error = "페이지 로딩 시간 초과"))
        }
        pageWaiters.add(PageWaiter(deliver, timeout))
        mainHandler.postDelayed(timeout, timeoutMillis.coerceAtLeast(1L))
    }

    private fun deliverPageEvent(event: PageLoadEvent) {
        if (pageWaiters.isEmpty()) return
        val waiters = pageWaiters.toList()
        pageWaiters.clear()
        for (waiter in waiters) {
            mainHandler.removeCallbacks(waiter.timeout)
            waiter.callback(event)
        }
    }

    /** 메인 프레임 로딩 완료 알림 받을 곳(서비스 watchdog). `null`로 해제한다. */
    fun setPageFinishedObserver(observer: (() -> Unit)?) {
        pageFinishedObserver = observer
    }

    /** 렌더러 프로세스 종료 알림 받을 곳(서비스 watchdog). `null`로 해제한다. */
    fun setRenderProcessGoneObserver(observer: (() -> Unit)?) {
        renderProcessGoneObserver = observer
    }

    /**
     * watchdog 복구 1단계: 지금 페이지를 다시 읽는다. 다시 읽을 주소가 없으면 `false`.
     */
    @MainThread
    fun reloadForRecovery(): Boolean = reloadCurrent()

    /**
     * watchdog 복구 2단계·렌더러 종료 복구: 기존 WebView를 **한 곳 경로([destroy])로 완전히 파괴**하고
     * 새 WebView를 만들어 마지막 주소를 다시 연다. 화면에 붙어 있었으면 같은 화면 자리에 다시 붙이고,
     * 아니면 서비스 오프스크린 호스트에 둔다. 파괴한 WebView·호스트·리스너 참조는 [destroy]·[detach]가
     * 모두 지우므로 누수 0이다. 재생성이 겹치면 두 번째는 `false`를 돌려 무한 재생성을 막는다.
     */
    @MainThread
    fun recreateForRecovery(reason: String = "watchdog"): Boolean {
        if (!recreating.compareAndSet(false, true)) return false
        return try {
            val context = appContext ?: return false
            val previous = webView ?: return false
            val previousUrl = runCatching { previous.url }.getOrNull()
            val lastUrl = previousUrl?.takeIf { it.isNotBlank() && !UrlDisplay.isBlankUrl(it) }
                ?: RemoteSettings.loadLastUrl(context).takeIf { it.isNotBlank() && !UrlDisplay.isBlankUrl(it) }
            val screenHost = hostRef?.get()
            Log.i(TAG, "WebView 재생성 복구($reason)")
            destroy()
            val created = obtain()
            if (screenHost != null) {
                attachTo(screenHost)
            } else {
                park()
            }
            if (!lastUrl.isNullOrBlank()) {
                loadUrl(lastUrl)
            }
            RemoteWebState.store.update { it.copy(lastCommand = "WebView 재생성 복구($reason)") }
            true
        } finally {
            recreating.set(false)
        }
    }

    /** 서비스 종료 시 한 번만. 쿠키를 저장한 뒤 WebView를 완전히 파괴한다(RAM 누수 방지). */
    @MainThread
    fun destroy() {
        // v0.8.0 — 장전 중이거나 삭제 예약된 업로드 임시 파일을 모두 정리한다(콜백에는 실패 통지).
        runCatching { fileUploads.cancelAll("WebView가 종료되었습니다") }
        val waiters = pageWaiters.toList()
        pageWaiters.clear()
        for (waiter in waiters) {
            mainHandler.removeCallbacks(waiter.timeout)
            waiter.callback(PageLoadEvent(url = "", title = "", ok = false, error = "WebView가 종료되었습니다"))
        }

        popupSink?.let { sink ->
            popupSink = null
            runCatching {
                sink.stopLoading()
                sink.loadUrl("about:blank")
                sink.clearHistory()
                sink.removeAllViews()
                sink.destroy()
            }
        }
        parkHost?.let { host ->
            parkHost = null
            runCatching { host.removeAllViews() }
        }

        val view = webView ?: return
        detach()
        webView = null
        flushCookies()
        runCatching {
            view.stopLoading()
            view.loadUrl("about:blank")
            view.clearHistory()
            view.removeAllViews()
            view.destroy()
        }
    }

    private const val TAG = "RemoteWebContainer"
}

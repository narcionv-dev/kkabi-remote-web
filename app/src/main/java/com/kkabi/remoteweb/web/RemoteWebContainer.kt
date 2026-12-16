package com.kkabi.remoteweb.web

import android.annotation.SuppressLint
import android.content.Context
import android.graphics.Color
import android.os.Handler
import android.os.Looper
import android.view.ViewGroup
import android.view.Window
import android.webkit.CookieManager
import android.webkit.WebChromeClient
import android.webkit.WebResourceError
import android.webkit.WebResourceRequest
import android.webkit.WebSettings
import android.webkit.WebView
import android.webkit.WebViewClient
import androidx.annotation.MainThread
import com.kkabi.remoteweb.state.RemoteWebState
import com.kkabi.remoteweb.state.UrlCheck
import com.kkabi.remoteweb.state.UrlValidator
import com.kkabi.remoteweb.state.UserAgentMode
import com.kkabi.remoteweb.state.UserAgents
import java.lang.ref.WeakReference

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
 * 주소는 **[loadUrl] 안에서 다시 검증**한다. 서비스·명령 실행기·화면 어디서 들어오든
 * http·file·javascript 같은 스킴이 WebView까지 닿지 않게 한 곳에서 막는다.
 */
@SuppressLint("StaticFieldLeak")
object RemoteWebContainer {

    private var appContext: Context? = null
    private var webView: WebView? = null
    private var hostRef: WeakReference<ViewGroup>? = null
    private var windowRef: WeakReference<Window>? = null
    private val mainHandler = Handler(Looper.getMainLooper())

    @Volatile
    private var mode: UserAgentMode = UserAgentMode.DESKTOP

    /** `open` 명령이 페이지 로딩 끝을 기다릴 때 쓰는 대기열. */
    private val pageWaiters = mutableListOf<PageWaiter>()

    private class PageWaiter(
        val callback: (PageLoadEvent) -> Unit,
        val timeout: Runnable,
    )

    val userAgentMode: UserAgentMode get() = mode

    fun install(context: Context) {
        appContext = context.applicationContext
    }

    fun isInstalled(): Boolean = appContext != null

    fun isAlive(): Boolean = webView != null

    fun peek(): WebView? = webView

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
            javaScriptCanOpenWindowsAutomatically = false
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
        }

        created.webViewClient = object : WebViewClient() {
            override fun onPageFinished(view: WebView, url: String) {
                RemoteWebState.store.update {
                    it.copy(url = url, title = view.title.orEmpty(), lastCommand = "페이지 열림")
                }
                deliverPageEvent(PageLoadEvent(url = url, title = view.title.orEmpty(), ok = true))
            }

            override fun onReceivedError(view: WebView, request: WebResourceRequest, error: WebResourceError) {
                if (!request.isForMainFrame) return
                val description = error.description?.toString().orEmpty().ifBlank { "페이지 오류" }
                RemoteWebState.store.update { it.copy(lastCommand = "페이지 오류: $description") }
                deliverPageEvent(PageLoadEvent(url = request.url?.toString().orEmpty(), title = "", ok = false, error = description))
            }
        }
        created.webChromeClient = object : WebChromeClient() {
            override fun onReceivedTitle(view: WebView?, title: String?) {
                RemoteWebState.store.update { it.copy(title = title.orEmpty()) }
            }
        }

        // 로그인 1회 유지: 쿠키 허용 + 서드파티 쿠키 허용.
        CookieManager.getInstance().apply {
            setAcceptCookie(true)
            setAcceptThirdPartyCookies(created, true)
        }

        webView = created
        return created
    }

    /** 화면 프리뷰 자리에 붙인다. 이미 붙어 있으면 아무 것도 하지 않는다(파괴 금지). */
    @MainThread
    fun attachTo(host: ViewGroup) {
        val view = obtain()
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
                RemoteWebState.store.update { it.copy(url = checked.url, lastCommand = "열기 요청") }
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

    /** 서비스 종료 시 한 번만. 쿠키를 저장한 뒤 WebView를 완전히 파괴한다(RAM 누수 방지). */
    @MainThread
    fun destroy() {
        val waiters = pageWaiters.toList()
        pageWaiters.clear()
        for (waiter in waiters) {
            mainHandler.removeCallbacks(waiter.timeout)
            waiter.callback(PageLoadEvent(url = "", title = "", ok = false, error = "WebView가 종료되었습니다"))
        }

        val view = webView ?: return
        detach()
        webView = null
        runCatching { CookieManager.getInstance().flush() }
        runCatching {
            view.stopLoading()
            view.loadUrl("about:blank")
            view.clearHistory()
            view.removeAllViews()
            view.destroy()
        }
    }
}

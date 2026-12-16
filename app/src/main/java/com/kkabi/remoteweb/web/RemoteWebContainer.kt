package com.kkabi.remoteweb.web

import android.annotation.SuppressLint
import android.content.Context
import android.graphics.Color
import android.view.ViewGroup
import android.webkit.CookieManager
import android.webkit.WebChromeClient
import android.webkit.WebSettings
import android.webkit.WebView
import android.webkit.WebViewClient
import androidx.annotation.MainThread
import com.kkabi.remoteweb.state.RemoteWebState
import com.kkabi.remoteweb.state.UserAgentMode
import com.kkabi.remoteweb.state.UserAgents
import java.lang.ref.WeakReference

/**
 * 앱 범위 WebView 컨테이너.
 *
 * WebView를 Activity가 아니라 Application 컨텍스트로 만들어 이 객체가 소유한다.
 * 그래서 화면 회전으로 Activity가 다시 만들어지거나 앱이 뒤로 가도 재생 중인 WebView가
 * 파괴되지 않는다. 화면이 필요하면 [attachTo]로 잠깐 붙이고, 화면이 사라질 때 [detach]만
 * 하면 된다([destroy]는 서비스가 끝날 때 한 번).
 *
 * 보안 기본값: 파일·콘텐츠 접근 차단, 혼합 콘텐츠 차단, `addJavascriptInterface` 미사용.
 * 페이지 조작은 (② 단계에서) 앱 내부 명령 큐가 `evaluateJavascript`로만 수행한다.
 */
@SuppressLint("StaticFieldLeak")
object RemoteWebContainer {

    private var appContext: Context? = null
    private var webView: WebView? = null
    private var hostRef: WeakReference<ViewGroup>? = null

    @Volatile
    private var mode: UserAgentMode = UserAgentMode.DESKTOP

    val userAgentMode: UserAgentMode get() = mode

    fun install(context: Context) {
        appContext = context.applicationContext
    }

    fun isInstalled(): Boolean = appContext != null

    fun isAlive(): Boolean = webView != null

    fun peek(): WebView? = webView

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
    }

    /** 화면에서만 떼어 낸다. WebView와 재생 상태는 그대로 둔다. */
    @MainThread
    fun detach() {
        val view = webView ?: return
        (view.parent as? ViewGroup)?.removeView(view)
        hostRef?.clear()
        hostRef = null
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

    @MainThread
    fun loadUrl(url: String) {
        RemoteWebState.store.update { it.copy(url = url, lastCommand = "열기 요청") }
        obtain().loadUrl(url)
    }

    /** 서비스 종료 시 한 번만. 쿠키를 저장한 뒤 WebView를 완전히 파괴한다(RAM 누수 방지). */
    @MainThread
    fun destroy() {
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

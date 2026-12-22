package com.kkabi.remoteweb.relay

import com.kkabi.remoteweb.geometry.ViewportCache
import com.kkabi.remoteweb.geometry.ViewportInfo
import com.kkabi.remoteweb.state.PlaybackProbe
import com.kkabi.remoteweb.torrent.TorrentPolicy
import com.kkabi.remoteweb.torrent.TorrentSummary

/**
 * 페이지 전체 상태(`state` 명령) 읽기·파싱.
 * `<video>` 상태는 기존 [PlaybackProbe]와 같은 값을 쓰고, URL·title·문서 준비 상태를 함께 담는다.
 *
 * v0.7.0부터는 **좌표 메타데이터**도 기본으로 돌려준다 — `viewport`(CSS px)·`screen`(물리 px)·
 * `dpr`·`scrollX`·`scrollY`. 값은 [ViewportCache] 한 곳에 모여 `tap_selector` 좌표 변환과 공유된다.
 */
object StateProbe {

    const val SCRIPT: String =
        "(function(){var v=document.querySelector('video');var video=null;" +
            "if(v){video={currentTime:(v.currentTime||0),duration:(v.duration||0),paused:!!v.paused," +
            "readyState:(v.readyState||0),muted:!!v.muted};}" +
            "var vv=window.visualViewport||null;" +
            "return JSON.stringify({url:String(location.href||''),title:String(document.title||'')," +
            "readyState:String(document.readyState||''),video:video," +
            "viewport:{width:(Number(window.innerWidth)||0),height:(Number(window.innerHeight)||0)}," +
            "screen:{width:(Number(window.screen&&window.screen.width)||0),height:(Number(window.screen&&window.screen.height)||0)}," +
            "dpr:(Number(window.devicePixelRatio)||0)," +
            "scrollX:(Number(window.scrollX)||0),scrollY:(Number(window.scrollY)||0)," +
            "visualViewport:vv?{width:(Number(vv.width)||0),height:(Number(vv.height)||0)," +
            "offsetLeft:(Number(vv.offsetLeft)||0),offsetTop:(Number(vv.offsetTop)||0)," +
            "scale:(Number(vv.scale)||0)}:null});})()"

    /** `evaluateJavascript` 결과(JSON으로 한 번 더 감싸인 문자열)를 객체로 푼다. */
    fun parse(raw: String?): Map<String, Any?>? {
        val unwrapped = PlaybackProbe.unwrap(raw) ?: return null
        if (unwrapped.isBlank() || unwrapped == "null") return null
        val value = Json.parseOrNull(unwrapped)
        if (value !is Map<*, *>) return null
        return value.entries.associate { it.key.toString() to it.value }
    }

    /**
     * `state` 응답 조립 — 페이지 정보(URL·title·readyState·video)와 기기 상태
     * (`serviceRunning`·`screenAwake`·`standby`·`activityVisible`…)를 한 객체로 묶는다.
     *
     * [page]가 `null`이면(JS를 못 읽은 경우) WebView가 아는 URL·title로 대신하고 `video`는 `null`이다.
     * `torrent`에는 토렌트 요약 6개 키(`active`·`total`·`progress`·`downloadRateBps`·
     * `uploadRateBps`·`error`)만 들어간다(파일 이름·마그넷·트래커·토큰 없음).
     * [torrent] 인자가 없으면 `device` 안의 `torrent` 맵을 쓰고, 그것도 없으면 0 요약을 넣는다.
     * 페이지 내용·쿠키·토큰은 여기에 넣지 않는다.
     *
     * **v0.7.0 좌표 메타데이터**: `viewport`·`screen`·`dpr`·`scrollX`·`scrollY`를 항상 함께 싣는다.
     * [viewport]를 넘기지 않으면 [ViewportCache] 스냅샷을 쓰고, [page]에 JS 프로브 값이 있으면 그것을
     * 뷰포트·DPR·스크롤에만 얹는다(`screen`은 물리 px이라 Kotlin 값을 유지).
     * [webview]·[timedOut]은 `state()` 타임아웃 fallback(P0-2)에서만 넣는다 — 페이지 응답이 아니라
     * "WebView가 응답하지 않아 캐시로 답했다"는 사실을 알리기 위한 표시다.
     */
    fun merge(
        page: Map<String, Any?>?,
        fallbackUrl: String,
        fallbackTitle: String,
        device: Map<String, Any?>,
        torrent: Map<String, Any?>? = null,
        viewport: ViewportInfo = ViewportCache.snapshot(),
        webview: String? = null,
        timedOut: Boolean? = null,
    ): Map<String, Any?> {
        val result = linkedMapOf<String, Any?>(
            "url" to ((page?.get("url") as? String)?.takeIf { it.isNotBlank() } ?: fallbackUrl),
            "title" to ((page?.get("title") as? String) ?: fallbackTitle),
            "video" to page?.get("video"),
        )
        if (page != null && page.containsKey("readyState")) result["readyState"] = page["readyState"]
        result.putAll(viewport.mergedWithPage(page).toStateMetadata())
        result.putAll(device)
        if (webview != null) result["webview"] = webview
        if (timedOut != null) result["timedOut"] = timedOut
        val source = torrent ?: (device["torrent"] as? Map<*, *>)
        result["torrent"] = if (source != null) {
            TorrentPolicy.sanitizeSummaryMap(source)
        } else {
            TorrentSummary.EMPTY.toStateMap()
        }
        return result
    }

    /** 화면에 보여 줄 한 줄 요약(마지막 명령 표시에 쓴다). */
    fun summary(data: Map<String, Any?>?): String {
        if (data == null) return "상태 없음"
        val video = data["video"] as? Map<*, *>
        if (video == null) return "영상 없음"
        val paused = video["paused"] as? Boolean ?: true
        val current = (video["currentTime"] as? Number)?.toDouble() ?: 0.0
        val duration = (video["duration"] as? Number)?.toDouble() ?: 0.0
        return (if (paused) "일시정지" else "재생 중") +
            " · ${formatClock(current)} / ${formatClock(duration)}"
    }

    private fun formatClock(sec: Double): String {
        if (sec.isNaN() || sec < 0.0) return "00:00"
        val total = sec.toLong()
        val hours = total / 3600
        val minutes = (total % 3600) / 60
        val seconds = total % 60
        return if (hours > 0) {
            "%d:%02d:%02d".format(hours, minutes, seconds)
        } else {
            "%02d:%02d".format(minutes, seconds)
        }
    }
}

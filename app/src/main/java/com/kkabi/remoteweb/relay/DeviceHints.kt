package com.kkabi.remoteweb.relay

import java.net.URLEncoder

/**
 * `GET /next`·`POST /result`에 함께 보내는 **선택 기기 상태 힌트**(v0.7.0 — Worker PR B #11 계약).
 *
 * Worker는 이 값들을 KV에 쓰지 않고 아이솔레이트 메모리에만 두어 `GET /status`로 돌려준다.
 * 값은 Worker가 정한 열거형만 쓴다(모르는 값은 Worker가 버린다 — 하위호환):
 * - `process`: `RUNNING` / `STOPPED` / `UNKNOWN`
 * - `poll`   : `ACTIVE` / `IDLE` / `STALLED` / `UNKNOWN`
 * - `webview`: `READY` / `LOADING` / `HUNG` / `UNKNOWN`
 * - `screen` : `VISIBLE` / `BLACK_OVERLAY` / `OFF` / `UNKNOWN`
 * - `mode`   : `active` / `standby` (`/status`의 mode 추정 힌트)
 *
 * `UNKNOWN`은 요청에서 생략한다.
 */
data class DeviceHints(
    val process: String = UNKNOWN_VALUE,
    val poll: String = UNKNOWN_VALUE,
    val webview: String = UNKNOWN_VALUE,
    val screen: String = UNKNOWN_VALUE,
    val mode: String = "",
) {

    /** `/next` 쿼리 문자열(값은 enum만 허용 — 임의 문자열을 보내지 않는다). */
    fun toQueryString(): String {
        val parts = ArrayList<String>()
        if (process in PROCESS_VALUES && process != UNKNOWN_VALUE) parts += "process=$process"
        if (poll in POLL_VALUES && poll != UNKNOWN_VALUE) parts += "poll=$poll"
        if (webview in WEBVIEW_VALUES && webview != UNKNOWN_VALUE) parts += "webview=$webview"
        if (screen in SCREEN_VALUES && screen != UNKNOWN_VALUE) parts += "screen=$screen"
        if (mode in MODE_VALUES) parts += "mode=$mode"
        return parts.joinToString("&")
    }

    /** `POST /result` 본문 최상위에 싣는 기기 상태 필드(UNKNOWN 생략). */
    fun toResultFields(): Map<String, String> {
        val fields = LinkedHashMap<String, String>()
        if (process in PROCESS_VALUES && process != UNKNOWN_VALUE) fields["process"] = process
        if (poll in POLL_VALUES && poll != UNKNOWN_VALUE) fields["poll"] = poll
        if (webview in WEBVIEW_VALUES && webview != UNKNOWN_VALUE) fields["webview"] = webview
        if (screen in SCREEN_VALUES && screen != UNKNOWN_VALUE) fields["screen"] = screen
        return fields
    }

    /** 쿼리로 인코딩된 문자열(값이 enum이라 사실상 그대로지만 한 번 거친다). */
    fun toEncodedQuery(): String {
        val raw = toQueryString()
        if (raw.isEmpty()) return ""
        return raw.split("&").joinToString("&") { pair ->
            val idx = pair.indexOf('=')
            if (idx <= 0) pair else pair.substring(0, idx) + "=" + URLEncoder.encode(pair.substring(idx + 1), "UTF-8")
        }
    }

    companion object {
        const val UNKNOWN_VALUE = "UNKNOWN"

        val PROCESS_VALUES = setOf("RUNNING", "STOPPED", "UNKNOWN")
        val POLL_VALUES = setOf("ACTIVE", "IDLE", "STALLED", "UNKNOWN")
        val WEBVIEW_VALUES = setOf("READY", "LOADING", "HUNG", "UNKNOWN")
        val SCREEN_VALUES = setOf("VISIBLE", "BLACK_OVERLAY", "OFF", "UNKNOWN")
        val MODE_VALUES = setOf("active", "standby")

        val UNKNOWN = DeviceHints()
    }
}

package com.kkabi.remoteweb.web

import com.kkabi.remoteweb.state.UrlCheck
import com.kkabi.remoteweb.state.UrlValidator

/**
 * 팝업·새 창(`window.open`, `target="_blank"`) 요청을 **현재 WebView의 이동**으로 바꾼다.
 *
 * 공기계에는 사람이 팝업을 닫아 줄 수 없으므로, 새 창을 따로 띄우는 대신 같은 화면에서 연다.
 * 주소는 [UrlValidator]로 한 번 더 확인해 **https만** 통과시킨다(`javascript:`·`data:`·`intent:` 차단).
 */
object PopupPolicy {

    /** 팝업이 열려고 한 주소를 현재 창에서 열 주소로 바꾼다. 열 수 없는 주소면 `null`. */
    fun target(raw: String?): String? = when (val checked = UrlValidator.check(raw)) {
        is UrlCheck.Valid -> checked.url
        is UrlCheck.Invalid -> null
    }

    fun isOpenable(raw: String?): Boolean = target(raw) != null
}

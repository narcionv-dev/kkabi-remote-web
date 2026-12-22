package com.kkabi.remoteweb.relay

/**
 * `tap_selector` 실행 단계 세분화·실제 클릭 검증(v0.7.1 P1 — 순수 Kotlin).
 *
 * MotionEvent를 보냈다는 것만으로 성공 처리하지 않고, 탭 전후 페이지 스냅샷을 비교해
 * 다음 중 하나 이상이 실제로 일어났는지 확인한다(generic verifier):
 * - `url_changed` — URL이 바뀜
 * - `dom_changed` — 문서 서명(본문 텍스트 해시·제목·포커스·체크 상태·스크롤)이 바뀜
 * - `appeared` — 기대한 결과 요소(`appeared`)가 나타남
 * - `disappeared` — 기대한 요소(`disappeared`)가 사라짐
 * - `state_changed` — 지정 요소(`stateChanged`)의 disabled/checked/aria/클래스/텍스트가 바뀜
 *
 * 인자:
 * - `verify: false` → 검증 끄기(명시적으로 원할 때만)
 * - `verify: true` 또는 생략 → auto(위 신호 중 하나라도)
 * - `verify: { "urlChanged": true, "appeared": "#result", "disappeared": "#btn",
 *              "stateChanged": "#submit", "domChanged": true, "timeoutMs": 1500 }` → 명시 기대
 * - `verifyTimeoutMs`: 100~5000ms(기본 1500ms)
 */
data class TapExpectation(
    val enabled: Boolean,
    val urlChanged: Boolean,
    val domChanged: Boolean,
    val appeared: String?,
    val disappeared: String?,
    val stateChanged: String?,
    val timeoutMs: Long,
) {
    val explicit: Boolean
        get() = enabled && (urlChanged || domChanged || appeared != null || disappeared != null || stateChanged != null)

    companion object {
        const val MIN_TIMEOUT_MS = 100L
        const val MAX_TIMEOUT_MS = 5_000L
        const val DEFAULT_TIMEOUT_MS = 1_500L

        /** 명령/스텝 인자에서 기대를 읽는다. 형식이 틀리면 `null`. */
        fun parse(args: Map<String, Any?>): TapExpectation? {
            var timeoutMs = when (val rawTimeout = args["verifyTimeoutMs"]) {
                null -> DEFAULT_TIMEOUT_MS
                is Number -> parseTimeout(rawTimeout) ?: return null
                else -> return null
            }
            val rawVerify = args["verify"]
            when (rawVerify) {
                null, true -> return auto(timeoutMs)
                false -> return TapExpectation(false, false, false, null, null, null, timeoutMs)
                is Map<*, *> -> {
                    val map = rawVerify.entries.associate { it.key.toString() to it.value }
                    val urlChanged = when (val v = map["urlChanged"]) {
                        null -> false
                        is Boolean -> v
                        else -> return null
                    }
                    val domChanged = when (val v = map["domChanged"]) {
                        null -> false
                        is Boolean -> v
                        else -> return null
                    }
                    var invalidSelector = false
                    fun selectorOf(key: String): String? {
                        if (!map.containsKey(key)) return null
                        val value = map[key] as? String
                        if (value == null) {
                            invalidSelector = true
                            return null
                        }
                        val trimmed = value.trim()
                        if (trimmed.isEmpty() || trimmed.length > WebScripts.MAX_SELECTOR_LENGTH) {
                            invalidSelector = true
                            return null
                        }
                        return trimmed
                    }
                    val appeared = selectorOf("appeared")
                    val disappeared = selectorOf("disappeared")
                    val stateChanged = selectorOf("stateChanged")
                    if (invalidSelector) return null
                    map["timeoutMs"]?.let { raw ->
                        val value = (raw as? Number) ?: return null
                        timeoutMs = parseTimeout(value) ?: return null
                    }
                    val expectsSomething = urlChanged || domChanged || appeared != null || disappeared != null || stateChanged != null
                    return if (expectsSomething) {
                        TapExpectation(true, urlChanged, domChanged, appeared, disappeared, stateChanged, timeoutMs)
                    } else {
                        auto(timeoutMs)
                    }
                }
                else -> return null
            }
        }

        private fun auto(timeoutMs: Long) =
            TapExpectation(true, false, false, null, null, null, timeoutMs)

        private fun parseTimeout(value: Number): Long? {
            val d = value.toDouble()
            if (d.isNaN() || d.isInfinite() || d < MIN_TIMEOUT_MS || d > MAX_TIMEOUT_MS) return null
            return d.toLong()
        }

    }
}

/** 탭 전후 페이지 스냅샷(JS `TapVerifier.snapshotScript`가 돌려주는 값). */
data class TapSnapshot(
    val url: String,
    val title: String,
    val textLen: Int,
    val domHash: String,
    val active: String,
    val checked: Int,
    val scrollX: Int,
    val scrollY: Int,
    val appeared: Boolean,
    val disappeared: Boolean,
    val state: String,
) {
    companion object {
        fun fromMap(map: Map<String, Any?>?): TapSnapshot? {
            if (map == null) return null
            return TapSnapshot(
                url = map["url"]?.toString().orEmpty(),
                title = map["title"]?.toString().orEmpty(),
                textLen = (map["textLen"] as? Number)?.toInt() ?: 0,
                domHash = map["domHash"]?.toString().orEmpty(),
                active = map["active"]?.toString().orEmpty(),
                checked = (map["checked"] as? Number)?.toInt() ?: 0,
                scrollX = (map["scrollX"] as? Number)?.toInt() ?: 0,
                scrollY = (map["scrollY"] as? Number)?.toInt() ?: 0,
                appeared = map["appeared"] == true,
                disappeared = map["disappeared"] == true,
                state = map["state"]?.toString().orEmpty(),
            )
        }
    }
}

data class TapVerifyResult(val verified: Boolean, val signals: List<String>)

object TapVerifier {

    /** 탭 전후 스냅샷을 비교해 기대가 충족됐는지 판정한다. */
    fun evaluate(before: TapSnapshot, after: TapSnapshot, expectation: TapExpectation): TapVerifyResult {
        if (!expectation.enabled) return TapVerifyResult(verified = true, signals = listOf("skipped"))
        val signals = ArrayList<String>()
        val urlChanged = before.url != after.url
        if (urlChanged) signals += "url_changed"
        if (before.appeared != after.appeared && after.appeared) signals += "appeared"
        if (before.disappeared != after.disappeared && after.disappeared) signals += "disappeared"
        if (before.state != after.state) signals += "state_changed"
        val domChanged = before.domHash != after.domHash ||
            before.textLen != after.textLen ||
            before.title != after.title ||
            before.active != after.active ||
            before.checked != after.checked
        if (domChanged) signals += "dom_changed"

        if (!expectation.explicit) {
            // auto — 신호 하나라도 있으면 성공(스크롤 이동만으로는 dom_changed에 넣지 않는다).
            return TapVerifyResult(verified = signals.isNotEmpty(), signals = signals)
        }
        val required = ArrayList<String>()
        if (expectation.urlChanged) required += "url_changed"
        if (expectation.domChanged) required += "dom_changed"
        if (expectation.appeared != null) required += "appeared"
        if (expectation.disappeared != null) required += "disappeared"
        if (expectation.stateChanged != null) required += "state_changed"
        val verified = required.all { it in signals }
        return TapVerifyResult(verified = verified, signals = signals)
    }

    /**
     * 탭 뒤 변화를 확인하는 JS 스냅샷. selector 인자는 [WebScripts.quote]로 안전하게 감싼다.
     * 문서 전체를 직렬화하지 않고 본문 앞 4,000자 해시 + 제목·포커스·체크 수만 본다(가볍다).
     */
    fun snapshotScript(appeared: String?, disappeared: String?, stateSelector: String?): String {
        val appearedLit = appeared?.let { WebScripts.quote(it) } ?: "null"
        val disappearedLit = disappeared?.let { WebScripts.quote(it) } ?: "null"
        val stateLit = stateSelector?.let { WebScripts.quote(it) } ?: "null"
        return "(function(){" +
            "function q(s){if(!s)return null;try{return document.querySelector(s);}catch(e){return null;}}" +
            "function st(el){if(!el)return '';return [String(el.tagName||''),el.disabled?'1':'0',el.checked?'1':'0'," +
            "String(el.getAttribute&&el.getAttribute('aria-disabled')||'')," +
            "String(el.getAttribute&&el.getAttribute('aria-expanded')||'')," +
            "String(el.className||''),String(el.innerText||'').length].join('|');}" +
            "var body=document.body?String(document.body.innerText||''):'';" +
            "var sample=body.slice(0,4000);var h=2166136261;" +
            "for(var i=0;i<sample.length;i++){h^=sample.charCodeAt(i);h=Math.imul(h,16777619)>>>0;}" +
            "var ae=document.activeElement||null;var checked=0;" +
            "try{checked=document.querySelectorAll('input:checked').length;}catch(e){}" +
            "return JSON.stringify({url:String(location.href||''),title:String(document.title||'')," +
            "textLen:body.length,domHash:(h>>>0).toString(16)," +
            "active:ae?String(ae.tagName||'')+'#'+String(ae.id||''):'',checked:checked," +
            "scrollX:Math.round(window.scrollX||0),scrollY:Math.round(window.scrollY||0)," +
            "appeared:!!q($appearedLit),disappeared:!q($disappearedLit),state:st(q($stateLit))});})()"
    }
}

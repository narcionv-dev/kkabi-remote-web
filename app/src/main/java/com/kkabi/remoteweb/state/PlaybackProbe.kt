package com.kkabi.remoteweb.state

/**
 * WebView 안에서 `<video>` 상태를 읽는 스크립트와, 그 결과를 파싱하는 순수 로직.
 *
 * `evaluateJavascript` 결과는 JSON으로 한 번 더 감싸여 온다(예: `"{\"t\":1.2,...}"`).
 * 그래서 [unwrap]이 양끝 따옴표와 이스케이프를 먼저 풀고, [parse]가 값을 뽑는다.
 * 파싱은 우리 스크립트가 만드는 고정 형식만 다루므로 org.json 없이 처리한다(단위 테스트 가능).
 */
object PlaybackProbe {

    /** `<video>`가 없으면 `null` 문자열을 돌려준다. */
    const val SCRIPT: String =
        "(function(){var v=document.querySelector('video');" +
            "if(!v){return 'null';}" +
            "return JSON.stringify({t:v.currentTime||0,d:v.duration||0,p:!!v.paused,r:v.readyState||0});})()"

    private val T = Regex("\"t\"\\s*:\\s*(-?[0-9.eE+]+)")
    private val D = Regex("\"d\"\\s*:\\s*(-?[0-9.eE+]+)")
    private val P = Regex("\"p\"\\s*:\\s*(true|false)")
    private val R = Regex("\"r\"\\s*:\\s*(-?[0-9]+)")

    /** `"{\"t\":1}"` 처럼 이스케이프된 문자열을 벗긴다. */
    fun unwrap(raw: String?): String? {
        val trimmed = raw?.trim() ?: return null
        if (trimmed.length >= 2 && trimmed.startsWith("\"") && trimmed.endsWith("\"")) {
            return trimmed.substring(1, trimmed.length - 1)
                .replace("\\\"", "\"")
                .replace("\\\\", "\\")
        }
        return trimmed
    }

    fun parse(raw: String?): PlaybackStatus? {
        val body = unwrap(raw) ?: return null
        if (body.isEmpty() || body == "null") return null
        if (!body.contains("\"t\"")) return null

        val t = T.find(body)?.groupValues?.get(1)?.toDoubleOrNull() ?: 0.0
        val d = D.find(body)?.groupValues?.get(1)?.toDoubleOrNull() ?: 0.0
        val p = P.find(body)?.groupValues?.get(1)?.toBoolean() ?: true
        val r = R.find(body)?.groupValues?.get(1)?.toIntOrNull() ?: 0
        return PlaybackStatus(
            currentTimeSec = if (t.isNaN() || t < 0) 0.0 else t,
            durationSec = if (d.isNaN() || d < 0) 0.0 else d,
            paused = p,
            readyState = r.coerceIn(0, 4),
        )
    }
}

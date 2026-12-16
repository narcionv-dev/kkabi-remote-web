package com.kkabi.remoteweb.state

/**
 * 수동 입력 주소 검증기.
 *
 * 이 앱은 HTTPS만 연다(`usesCleartextTraffic=false`). 스킴이 없는 입력은 `https://`를 붙이고,
 * `http://`는 조용히 바꾸지 않고 거부한다 — 로그인·재생이 깨진 이유를 화면에서 바로 알 수 있게.
 * Android 프레임워크에 기대지 않는 순수 Kotlin이라 단위 테스트로 그대로 검증한다.
 */
sealed class UrlCheck {
    data class Valid(val url: String) : UrlCheck()
    data class Invalid(val reason: String) : UrlCheck()
}

object UrlValidator {

    private val HOST_PATTERN = Regex("^[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?(?::\\d{1,5})?$")

    fun check(input: String?): UrlCheck {
        val raw = input?.trim().orEmpty()
        if (raw.isEmpty()) return UrlCheck.Invalid("주소를 입력하세요")
        if (raw.any { it.isWhitespace() }) return UrlCheck.Invalid("주소에 공백이 있습니다")

        val withScheme = when {
            raw.startsWith("https://", ignoreCase = true) -> raw
            raw.startsWith("http://", ignoreCase = true) ->
                return UrlCheck.Invalid("HTTPS 주소만 열 수 있습니다 (http:// 는 차단)")
            raw.contains("://") -> return UrlCheck.Invalid("http/https 주소만 열 수 있습니다")
            else -> "https://$raw"
        }

        val rest = withScheme.substring(8) // "https://".length
        if (rest.isEmpty()) return UrlCheck.Invalid("주소 형식이 올바르지 않습니다")

        val authority = rest.substringBefore('/').substringBefore('?').substringBefore('#')
        if (authority.isEmpty()) return UrlCheck.Invalid("주소 형식이 올바르지 않습니다")
        if (authority.contains('@')) return UrlCheck.Invalid("주소에 사용자 정보(@)는 넣을 수 없습니다")

        val host = authority.substringBefore(':')
        if (host.isEmpty() || (!host.contains('.') && !host.equals("localhost", ignoreCase = true))) {
            return UrlCheck.Invalid("도메인 형식이 올바르지 않습니다")
        }
        if (!HOST_PATTERN.matches(authority)) return UrlCheck.Invalid("도메인 형식이 올바르지 않습니다")

        return UrlCheck.Valid("https://$rest")
    }

    /** 화면·테스트에서 쓰는 편의 함수. 실패하면 null. */
    fun normalizeOrNull(input: String?): String? = (check(input) as? UrlCheck.Valid)?.url
}

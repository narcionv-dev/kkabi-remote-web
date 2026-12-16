package com.kkabi.remoteweb.state

/**
 * WebView가 사이트에 알리는 User-Agent 모드.
 * VOD 사이트는 데스크톱 UA에서만 재생기를 내려 주는 경우가 있어 화면에서 바로 전환할 수 있게 둔다.
 */
enum class UserAgentMode {
    MOBILE,
    DESKTOP;

    fun toggled(): UserAgentMode = if (this == MOBILE) DESKTOP else MOBILE

    val label: String
        get() = if (this == MOBILE) "모바일" else "데스크톱"

    companion object {
        fun fromName(raw: String?): UserAgentMode? = when (raw?.trim()?.lowercase()) {
            "mobile", "모바일" -> MOBILE
            "desktop", "데스크톱" -> DESKTOP
            else -> null
        }
    }
}

/** UA 문자열 모음. 값이 바뀌면 여기만 고친다. */
object UserAgents {
    const val DESKTOP: String =
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) " +
            "Chrome/131.0.0.0 Safari/537.36"

    const val MOBILE: String =
        "Mozilla/5.0 (Linux; Android 14; SM-G991N) AppleWebKit/537.36 (KHTML, like Gecko) " +
            "Chrome/131.0.0.0 Mobile Safari/537.36"

    fun of(mode: UserAgentMode): String = when (mode) {
        UserAgentMode.DESKTOP -> DESKTOP
        UserAgentMode.MOBILE -> MOBILE
    }
}

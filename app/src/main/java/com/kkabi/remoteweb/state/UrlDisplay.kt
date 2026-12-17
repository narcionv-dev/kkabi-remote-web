package com.kkabi.remoteweb.state

/**
 * 주소를 **사람에게 어떻게 보여 줄지** 정하는 순수 판단.
 *
 * 2026-12-17 실사용에서 중계 서버 주소(`https://…workers.dev`)가 앱의 주소 입력칸과 웹 화면에
 * 그대로 열려, 웹 화면이 검은 화면처럼 보이고 사용자가 "화면이 안 뜬다"고 느꼈다. 중계 주소는
 * 웹 페이지가 아니라 명령을 주고받는 통로이므로, 화면·입력칸에서는 그 사실을 사람이 읽을 수 있는
 * 말로 바꾸고 입력칸에서는 비워 둔다.
 *
 * Android 클래스에 기대지 않아 JVM 단위 테스트로 검증한다.
 */
object UrlDisplay {

    /** 웹 화면에 아직 아무 페이지도 없는 상태(`about:blank` 포함). */
    fun isBlankUrl(raw: String?): Boolean {
        val value = raw?.trim().orEmpty()
        return value.isEmpty() || value.equals("about:blank", ignoreCase = true)
    }

    /** 주소의 호스트만 소문자로. 스킴·경로·포트·사용자 정보는 버린다. 빈 주소면 `null`. */
    fun hostOf(raw: String?): String? {
        val value = raw?.trim().orEmpty()
        if (isBlankUrl(value)) return null
        val withoutScheme = value.substringAfter("://", value)
        val authority = withoutScheme
            .substringBefore('/')
            .substringBefore('?')
            .substringBefore('#')
        val host = authority.substringBefore('@').substringBefore(':').lowercase()
        return host.ifEmpty { null }
    }

    /**
     * 중계(릴레이) 서버 주소인가.
     *
     * 설정된 릴레이 URL과 호스트가 같거나, Cloudflare Worker 도메인(`*.workers.dev`)이면 참이다.
     * 후자는 설정을 아직 저장하지 않은 상태(토큰 미설정)에서도 같은 혼동이 생기기 때문에 함께 본다.
     */
    fun isRelayAddress(raw: String?, relayUrl: String?): Boolean {
        val host = hostOf(raw) ?: return false
        val relayHost = hostOf(relayUrl)
        if (relayHost != null && host == relayHost) return true
        return host == "workers.dev" || host.endsWith(".workers.dev")
    }

    /** 주소 입력칸에 넣을 값. 빈 화면·중계 주소는 비워 둔다(중계 주소가 주소창에 섞이지 않게). */
    fun forAddressField(raw: String?, relayUrl: String?): String {
        if (isBlankUrl(raw) || isRelayAddress(raw, relayUrl)) return ""
        return raw?.trim().orEmpty()
    }

    /** 상세 줄에 보여 줄 주소. 빈 화면·중계 주소는 그대로 찍지 않고 사람이 읽을 말로 바꾼다. */
    fun forScreen(raw: String?, relayUrl: String?): String = when {
        isBlankUrl(raw) -> "아직 열린 페이지 없음"
        isRelayAddress(raw, relayUrl) -> "중계 서버 주소(웹 화면 아님)"
        else -> raw?.trim().orEmpty()
    }
}

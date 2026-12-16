package com.kkabi.remoteweb.relay

import com.kkabi.remoteweb.state.UrlCheck
import com.kkabi.remoteweb.state.UrlValidator

/**
 * 중계(Cloudflare Worker) 접속 설정. **토큰 원문은 이 객체에 담지 않는다** — 화면·상태·알림으로
 * 토큰이 새지 않도록 [tokenConfigured]만 들고 다니고, 실제 값은 [SecretStore]에만 있다.
 */
data class RelayConfig(
    val relayUrl: String = "",
    val tokenConfigured: Boolean = false,
) {
    val isConfigured: Boolean get() = relayUrl.isNotBlank() && tokenConfigured
}

sealed class RelayCheck {
    data object Ok : RelayCheck()
    data class No(val reason: String) : RelayCheck()
}

/**
 * 릴레이 URL·토큰 검증. 누구의 Worker든 자기 URL을 넣어 쓸 수 있게 특정 도메인을 강제하지 않고,
 * HTTPS 여부와 형식만 본다.
 */
object RelayConfigValidator {

    const val MIN_TOKEN_LENGTH = 16

    fun checkUrl(input: String?): UrlCheck = UrlValidator.check(input)

    fun checkToken(token: String?): RelayCheck {
        val value = token?.trim().orEmpty()
        return when {
            value.isEmpty() -> RelayCheck.No("Bearer 토큰을 입력하세요")
            value.any { it.isWhitespace() } -> RelayCheck.No("토큰에 공백이 있습니다")
            value.length < MIN_TOKEN_LENGTH -> RelayCheck.No("토큰이 너무 짧습니다(${MIN_TOKEN_LENGTH}자 이상)")
            else -> RelayCheck.Ok
        }
    }

    /**
     * URL과 토큰을 함께 검사한다. [token]이 null/빈 값이고 이미 저장된 토큰이 있으면
     * "토큰은 그대로 두고 URL만 변경"으로 본다.
     */
    fun check(relayUrl: String?, token: String?, hasStoredToken: Boolean): RelayCheck {
        when (val url = checkUrl(relayUrl)) {
            is UrlCheck.Invalid -> return RelayCheck.No(url.reason)
            is UrlCheck.Valid -> Unit
        }
        val tokenText = token?.trim().orEmpty()
        if (tokenText.isEmpty() && hasStoredToken) return RelayCheck.Ok
        return checkToken(tokenText)
    }
}

/** 토큰을 화면에 보여야 할 때 쓰는 마스킹. 원문의 어떤 문자도 남기지 않는다. */
object SecretMasking {

    private const val DOTS = "••••••••"

    fun mask(secret: String?): String {
        val value = secret?.trim().orEmpty()
        return if (value.isEmpty()) "미설정" else "$DOTS (${value.length}자)"
    }

    fun stateLabel(configured: Boolean): String = if (configured) "설정됨" else "미설정"
}

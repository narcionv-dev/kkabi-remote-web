package com.kkabi.remoteweb.relay

import com.kkabi.remoteweb.state.UrlCheck

/**
 * v0.8.2 — 릴레이 설정 창의 **연결 테스트**(순수 Kotlin).
 *
 * 저장하기 전에 입력한 URL·토큰(토큰을 비웠으면 저장된 토큰)으로 `GET /status`를 한 번 호출하고,
 * 결과를 한 줄 문구로 바꾼다. **토큰·URL 원문은 결과 문구에 넣지 않는다** — 응답 분류만 남긴다.
 *
 * 네트워크 호출 자체는 [RelayClient.status]가 하고, 여기는 입력 확인([precheck])과
 * 응답 분류([describe])만 담당한다.
 */
enum class RelayTestTone { OK, ERROR }

data class RelayTestResult(
    val ok: Boolean,
    val message: String,
    val tone: RelayTestTone = if (ok) RelayTestTone.OK else RelayTestTone.ERROR,
)

sealed class RelayTestPrecheck {
    data class Ready(val url: String, val token: String) : RelayTestPrecheck()
    data class Invalid(val message: String) : RelayTestPrecheck()
}

object RelayConnectionCheck {

    /** 연결 테스트는 사용자를 기다리게 하지 않도록 짧게 끊는다. */
    const val CONNECT_TIMEOUT_MILLIS = 5_000
    const val READ_TIMEOUT_MILLIS = 8_000

    const val RESULT_OK_PREFIX = "정상 연결"
    const val RESULT_AUTH = "인증 오류 — 토큰을 확인하세요"
    const val RESULT_NETWORK = "주소·네트워크 오류 — 주소를 확인하세요"
    const val RESULT_TIMEOUT = "시간 초과 — 주소·네트워크를 확인하세요"

    /**
     * 테스트에 쓸 URL·토큰을 고른다.
     * - 입력한 토큰이 있으면 그것을(형식 검사 포함), 비었으면 저장된 토큰을 쓴다.
     * - URL은 `RelayConfigValidator.checkUrl`(https만) 그대로 검사한다.
     */
    fun precheck(urlInput: String?, typedToken: String?, storedToken: String?): RelayTestPrecheck {
        val urlCheck = RelayConfigValidator.checkUrl(urlInput)
        if (urlCheck is UrlCheck.Invalid) return RelayTestPrecheck.Invalid(urlCheck.reason)
        val url = (urlCheck as UrlCheck.Valid).url

        val typed = typedToken?.trim().orEmpty()
        if (typed.isNotEmpty()) {
            val tokenCheck = RelayConfigValidator.checkToken(typed)
            if (tokenCheck is RelayCheck.No) return RelayTestPrecheck.Invalid(tokenCheck.reason)
            return RelayTestPrecheck.Ready(url, typed)
        }
        val stored = storedToken?.trim().orEmpty()
        if (stored.isEmpty()) return RelayTestPrecheck.Invalid("Bearer 토큰을 입력하세요")
        return RelayTestPrecheck.Ready(url, stored)
    }

    /** `GET /status` 응답 → 한 줄 결과. */
    fun describe(response: RelayResponse): RelayTestResult = when (response) {
        is RelayResponse.Ok -> RelayTestResult(true, "$RESULT_OK_PREFIX (HTTP ${response.status})")

        is RelayResponse.Failed -> when {
            response.status == 401 || response.status == 403 ->
                RelayTestResult(false, "$RESULT_AUTH (HTTP ${response.status})")

            response.reason.contains("시간 초과") ->
                RelayTestResult(false, RESULT_TIMEOUT)

            response.reason.startsWith("연결 실패") || response.reason.startsWith("요청 처리 실패") ->
                RelayTestResult(false, RESULT_NETWORK)

            else -> RelayTestResult(
                false,
                if (response.status > 0) "${response.reason} (HTTP ${response.status})" else response.reason,
            )
        }
    }
}

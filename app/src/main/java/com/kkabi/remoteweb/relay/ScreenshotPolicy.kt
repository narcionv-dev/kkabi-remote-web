package com.kkabi.remoteweb.relay

/**
 * 화면 캡처 허용 여부와 크기 규칙.
 *
 * 민감 화면(비밀번호 입력 중)이나 사용자가 설정에서 캡처를 막아 둔 경우에는 **찍지 않고 거부**한다.
 * 판단만 순수 함수로 두어 테스트하고, 실제 캡처는 `web/ScreenCapture`가 한다.
 */
sealed class CaptureDecision {
    data object Allow : CaptureDecision()
    data class Deny(val reason: String) : CaptureDecision()
}

object ScreenshotPolicy {

    /** 긴 변 기준 최대 픽셀. 폰 화면(1080×2400)을 그대로 보내면 결과가 너무 커진다. */
    const val MAX_EDGE_PX = 1080

    const val JPEG_QUALITY = 60

    /** 비밀번호 입력에 포커스가 있는지 묻는 스크립트. 결과는 `"yes"` / `"no"` 문자열. */
    const val PASSWORD_FOCUS_SCRIPT: String =
        "(function(){var a=document.activeElement;" +
            "if(!a){return 'no';}var tag=(a.tagName||'').toUpperCase();" +
            "var type=(a.type||'').toLowerCase();" +
            "if(tag==='INPUT'&&type==='password'){return 'yes';}" +
            "if(a.isContentEditable===true){return 'no';}return 'no';})()"

    fun decide(blockedBySetting: Boolean, passwordFieldFocused: Boolean): CaptureDecision = when {
        blockedBySetting -> CaptureDecision.Deny("설정에서 화면 캡처를 막아 두었습니다")
        passwordFieldFocused -> CaptureDecision.Deny("비밀번호 입력 중에는 캡처하지 않습니다")
        else -> CaptureDecision.Allow
    }

    /** `evaluateJavascript` 결과(`"yes"`, `yes`, `""`)에서 참/거짓을 뽑는다. */
    fun passwordFocused(raw: String?): Boolean {
        val value = raw?.trim()?.trim('"')?.lowercase()
        return value == "yes"
    }

    /**
     * 긴 변이 [maxEdge]를 넘지 않게 줄인 크기. 원본이 작거나 값이 이상하면 그대로 둔다.
     * 반환은 `(width, height)`.
     */
    fun scaledSize(width: Int, height: Int, maxEdge: Int = MAX_EDGE_PX): Pair<Int, Int> {
        if (width <= 0 || height <= 0) return 0 to 0
        val longest = maxOf(width, height)
        if (longest <= maxEdge) return width to height
        val ratio = maxEdge.toDouble() / longest.toDouble()
        val scaledWidth = (width * ratio).toInt().coerceAtLeast(1)
        val scaledHeight = (height * ratio).toInt().coerceAtLeast(1)
        return scaledWidth to scaledHeight
    }
}

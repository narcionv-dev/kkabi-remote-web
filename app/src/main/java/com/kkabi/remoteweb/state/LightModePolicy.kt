package com.kkabi.remoteweb.state

import com.kkabi.remoteweb.relay.Json

/** 페이지에서 캡차·이미지 요소를 살펴본 결과. */
data class PageImageProbe(
    val captcha: Boolean,
    val brokenImages: Int,
    val needsImages: Boolean,
)

/**
 * 경량 모드(이미지 로딩 차단, `WebSettings.blockNetworkImage`) 판단(순수 Kotlin).
 *
 * 텍스트·버튼 위주 작업에서는 이미지를 받지 않아 페이지가 가볍고 빠르다. 하지만 캡차·이미지가
 * 꼭 필요한 페이지에서는 차단 때문에 요소 탐지·클릭이 실패할 수 있다. 그럴 때는 **자동으로
 * 경량 모드를 풀고(blockNetworkImage=false) 페이지를 다시 읽거나 같은 스텝을 한 번 다시 시도**한다
 * (`[Muse]` 제안 폴백).
 *
 * - 페이지 로드 뒤 [PROBE_SCRIPT]로 캡차 요소가 있는지 본다 → 있으면 폴백.
 * - `click`·`type`·`scroll`이 실패했는데 selector가 이미지/캡차를 가리키거나 사유에 캡차·이미지가
 *   언급되면 → 폴백 + 페이지를 다시 읽은 뒤 그 스텝을 한 번 재시도.
 * - 폴백은 한 번만: 재시도 중에는 `allowRetry=false`로 다시 들어오지 않는다.
 */
object LightModePolicy {

    /** 캡차·이미지 관련 selector/사유 탐지에 쓰는 낱말(소문자 비교). */
    private val IMAGE_OR_CAPTCHA_TOKENS = listOf(
        "captcha", "kaptcha", "recaptcha", "hcaptcha", "turnstile",
        "g-recaptcha", "cf-turnstile",
        "보안문자", "캡차", "이미지",
        "img", "image", "canvas", "picture", "photo", "thumbnail", "sprite",
    )

    /**
     * 페이지에 캡차 요소가 있는지, 로딩에 실패한 이미지가 있는지 보는 스크립트.
     *
     * `brokenImages`는 참고값이다 — 경량 모드에서는 정상 이미지도 naturalWidth=0으로 보이므로
     * 폴백 판단에는 쓰지 않고 `captcha`(또는 `needsImages`)만 본다. 캡차 요소 자체가 있으면
     * 이미지 로딩을 되살릴 이유가 충분하다.
     */
    const val PROBE_SCRIPT: String =
        "(function(){" +
            "var sel='[class*=\"captcha\" i],[id*=\"captcha\" i],[class*=\"kaptcha\" i],[id*=\"kaptcha\" i]," +
            "[name*=\"captcha\" i],img[src*=\"captcha\" i],iframe[src*=\"captcha\" i],.g-recaptcha,.h-captcha,.cf-turnstile';" +
            "var caps=[];try{caps=document.querySelectorAll(sel);}catch(e){caps=[];}" +
            "var imgs=document.images||[];var broken=0;" +
            "for(var i=0;i<imgs.length;i++){var im=imgs[i];var src=im.getAttribute('src');" +
            "if(src&&im.complete&&im.naturalWidth===0){broken++;}}" +
            "var captcha=caps.length>0;" +
            "return JSON.stringify({captcha:captcha,brokenImages:broken,needsImages:captcha});})()"

    fun isImageOrCaptchaSelector(selector: String?): Boolean {
        val text = selector?.trim()?.lowercase() ?: return false
        if (text.isEmpty()) return false
        return IMAGE_OR_CAPTCHA_TOKENS.any { text.contains(it) }
    }

    /** `evaluateJavascript`가 감싼 문자열을 풀어 프로브 결과로 바꾼다. 읽지 못하면 `null`. */
    fun parseProbe(raw: String?): PageImageProbe? {
        val body = PlaybackProbe.unwrap(raw) ?: return null
        if (body.isBlank() || body == "null") return null
        val value = Json.parseOrNull(body)
        val map = when (value) {
            is Map<*, *> -> value.entries.associate { it.key.toString() to it.value }
            else -> return null
        }
        return PageImageProbe(
            captcha = map["captcha"] == true,
            brokenImages = (map["brokenImages"] as? Number)?.toInt() ?: 0,
            needsImages = map["needsImages"] == true,
        )
    }

    fun shouldFallbackOnProbe(lightMode: Boolean, probe: PageImageProbe?): Boolean {
        if (!lightMode || probe == null) return false
        return probe.captcha || probe.needsImages
    }

    /**
     * 스텝 실패 사유가 이미지 차단 때문일 수 있는지 본다.
     * 경량 모드가 꺼져 있으면 항상 `false`다.
     */
    fun shouldFallbackOnFailure(lightMode: Boolean, selector: String?, reason: String?): Boolean {
        if (!lightMode) return false
        val message = reason?.trim().orEmpty()
        if (message.isEmpty() && selector.isNullOrBlank()) return false
        if (isImageOrCaptchaSelector(selector)) return true
        if (message.isEmpty()) return false
        return IMAGE_OR_CAPTCHA_TOKENS.any { token ->
            token.length >= 3 && message.contains(token, ignoreCase = true)
        }
    }
}

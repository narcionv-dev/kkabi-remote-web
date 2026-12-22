package com.kkabi.remoteweb.relay

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class TapVerifyTest {

    private fun snap(
        url: String = "https://a.example/step1",
        title: String = "t",
        textLen: Int = 100,
        domHash: String = "h1",
        active: String = "BODY#",
        checked: Int = 0,
        appeared: Boolean = false,
        disappeared: Boolean = false,
        state: String = "BUTTON|0|0|||btn|5",
    ) = TapSnapshot(url, title, textLen, domHash, active, checked, 0, 0, appeared, disappeared, state)

    private fun auto() = TapExpectation(true, false, false, null, null, null, 1_500L)

    @Test
    fun `auto 검증 — URL·DOM·요소 출현·소멸·상태 변화 중 하나라도 있으면 성공`() {
        val before = snap()
        assertFalse("아무 변화 없으면 실패", TapVerifier.evaluate(before, before, auto()).verified)

        val urlChanged = TapVerifier.evaluate(before, before.copy(url = "https://a.example/step2"), auto())
        assertTrue(urlChanged.verified)
        assertEquals(listOf("url_changed"), urlChanged.signals)

        val domChanged = TapVerifier.evaluate(before, before.copy(domHash = "h2"), auto())
        assertTrue(domChanged.verified)
        assertEquals(listOf("dom_changed"), domChanged.signals)

        val appeared = TapVerifier.evaluate(before, before.copy(appeared = true), auto())
        assertTrue(appeared.verified)
        assertTrue(appeared.signals.contains("appeared"))

        val gone = TapVerifier.evaluate(before, before.copy(disappeared = true), auto())
        assertTrue(gone.verified)
        assertTrue(gone.signals.contains("disappeared"))

        val stateChanged = TapVerifier.evaluate(before, before.copy(state = "BUTTON|1|0|||btn|5"), auto())
        assertTrue(stateChanged.verified)
        assertTrue(stateChanged.signals.contains("state_changed"))
    }

    @Test
    fun `명시 기대 — 요구한 신호를 모두 만족해야 성공한다`() {
        val expectation = TapExpectation(
            enabled = true, urlChanged = true, domChanged = false,
            appeared = "#result", disappeared = null, stateChanged = null, timeoutMs = 800L,
        )
        val before = snap()
        // URL만 바뀌고 기대 요소가 안 나타나면 실패.
        val partial = TapVerifier.evaluate(before, before.copy(url = "https://a.example/done"), expectation)
        assertFalse(partial.verified)
        // 둘 다 만족하면 성공.
        val full = TapVerifier.evaluate(
            before,
            before.copy(url = "https://a.example/done", appeared = true, domHash = "h2"),
            expectation,
        )
        assertTrue(full.verified)
        assertTrue(full.signals.containsAll(listOf("url_changed", "appeared")))
    }

    @Test
    fun `verify false 는 검증을 건너뛰고 성공으로 표시한다`() {
        val disabled = TapExpectation(false, false, false, null, null, null, 1_500L)
        val result = TapVerifier.evaluate(snap(), snap(), disabled)
        assertTrue(result.verified)
        assertEquals(listOf("skipped"), result.signals)
        assertFalse(disabled.explicit)
    }

    @Test
    fun `기대 인자 파싱 — 생략·불리언·객체를 읽고 잘못된 값은 null`() {
        assertTrue(TapExpectation.parse(emptyMap())!!.let { it.enabled && !it.explicit && it.timeoutMs == 1_500L })
        assertTrue(TapExpectation.parse(mapOf("verify" to true))!!.enabled)
        assertFalse(TapExpectation.parse(mapOf("verify" to false))!!.enabled)
        val explicit = TapExpectation.parse(
            mapOf(
                "verify" to mapOf(
                    "urlChanged" to true,
                    "appeared" to "#result",
                    "disappeared" to "#loading",
                    "stateChanged" to "#btn",
                    "timeoutMs" to 900,
                ),
            ),
        )!!
        assertTrue(explicit.explicit)
        assertTrue(explicit.urlChanged)
        assertEquals("#result", explicit.appeared)
        assertEquals("#loading", explicit.disappeared)
        assertEquals("#btn", explicit.stateChanged)
        assertEquals(900L, explicit.timeoutMs)
        assertEquals(700L, TapExpectation.parse(mapOf("verifyTimeoutMs" to 700))!!.timeoutMs)
        // 빈 객체는 auto로 본다.
        val emptyObj = TapExpectation.parse(mapOf("verify" to emptyMap<String, Any?>()))!!
        assertTrue(emptyObj.enabled)
        assertFalse(emptyObj.explicit)

        assertNull(TapExpectation.parse(mapOf("verify" to "yes")))
        assertNull(TapExpectation.parse(mapOf("verify" to mapOf("urlChanged" to "true"))))
        assertNull(TapExpectation.parse(mapOf("verify" to mapOf("appeared" to ""))))
        assertNull(TapExpectation.parse(mapOf("verify" to mapOf("stateChanged" to 5))))
        assertNull(TapExpectation.parse(mapOf("verify" to mapOf("timeoutMs" to 50))))
        assertNull(TapExpectation.parse(mapOf("verifyTimeoutMs" to 9_000)))
        assertNull(TapExpectation.parse(mapOf("verifyTimeoutMs" to "fast")))
    }

    @Test
    fun `스냅샷 파싱과 스크립트 — selector는 안전한 리터럴로만 들어가고 disabled·before를 포함한다`() {
        val map = Json.parse(
            """{"url":"https://a.example","title":"t","textLen":12,"domHash":"ab","active":"BODY#","checked":1,"scrollX":0,"scrollY":3,"appeared":true,"disappeared":false,"state":"BUTTON|0"}""",
        ) as Map<String, Any?>
        val parsed = TapSnapshot.fromMap(map)!!
        assertEquals("https://a.example", parsed.url)
        assertEquals(12, parsed.textLen)
        assertTrue(parsed.appeared)
        assertFalse(parsed.disappeared)
        val script = TapVerifier.snapshotScript("#result", "#loading", "#btn")
        assertTrue(script.contains("\"#result\""))
        assertTrue(script.contains("document.querySelector"))
        assertFalse(script.contains("\n"))
        val attack = "\");alert(1);//"
        val injected = TapVerifier.snapshotScript(attack, null, null)
        assertTrue(injected.contains(WebScripts.quote(attack)))
        assertTrue(injected.contains("disappeared:!q(null)"))

        val tapScript = WebScripts.tapSelectorScript("#pay", "#result", "#loading", "#btn")
        assertTrue("disabled 표준 code", tapScript.contains("'disabled'"))
        assertTrue("탭 전 스냅샷", tapScript.contains("var before={"))
        assertTrue(tapScript.contains("before:before"))
        assertFalse(tapScript.contains("\n"))
        for (code in listOf("not_found", "obscured_by", "in_iframe", "offscreen", "not_visible", "disabled")) {
            assertTrue("표준 reason $code", tapScript.contains("'$code'"))
        }
    }
}

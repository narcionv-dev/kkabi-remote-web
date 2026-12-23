package com.kkabi.remoteweb.relay

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class WebScriptsTest {

    /** 따옴표로 감싼 JS 문자열 리터럴을 JSON으로 풀어 원문과 같은지 확인한다. */
    private fun roundTrip(text: String): String {
        val quoted = WebScripts.quote(text)
        assertTrue("따옴표로 감싸야 한다: $quoted", quoted.startsWith("\"") && quoted.endsWith("\""))
        return Json.parse(quoted) as String
    }

    @Test
    fun `따옴표·역슬래시·줄바꿈이 원문 그대로 복원된다`() {
        val cases = listOf(
            "hello",
            "따옴표 \" 안쪽",
            "역슬래시 \\ 하나",
            "줄바꿈\n두 줄",
            "탭\t문자",
            "제어\u0001문자",
            "한글 이메일 me@example.com",
        )
        for (text in cases) {
            assertEquals(text, roundTrip(text))
        }
    }

    @Test
    fun `스크립트 주입을 노리는 글자도 문자열로만 들어간다`() {
        val attack = "\");alert(document.cookie);//"
        val quoted = WebScripts.quote(attack)
        // 이스케이프된 리터럴이 스크립트에 그대로 들어가고, 그 리터럴은 원문으로 돌아온다.
        val script = WebScripts.typeScript("#email", attack, clear = true, submit = false)
        assertTrue(script.contains(quoted))
        assertEquals(attack, Json.parse(quoted) as String)
        // 따옴표가 이스케이프되어 있으므로 JS 문자열이 거기서 끝나지 않는다.
        assertTrue(quoted.startsWith("\"\\\""))
    }

    @Test
    fun `type 스크립트는 input과 change 이벤트를 보낸다`() {
        val script = WebScripts.typeScript("#email", "me@example.com", clear = true, submit = false)
        assertTrue(script.contains("'input'"))
        assertTrue(script.contains("'change'"))
        assertTrue(script.contains("document.querySelector"))
        assertTrue(script.contains("HTMLInputElement.prototype"))
        // 값 자체를 결과로 돌려주지 않는다(비밀번호 보호) — 길이만.
        assertTrue(script.contains("length:value.length"))
        assertFalse(script.contains("value:value"))
    }

    @Test
    fun `submit은 요청할 때만 들어간다`() {
        val without = WebScripts.typeScript("#q", "검색", clear = false, submit = false)
        assertTrue(without.contains("var submit=false"))
        assertTrue(without.contains("if(submit){"))

        val with = WebScripts.typeScript("#q", "검색", clear = false, submit = true)
        assertTrue(with.contains("var submit=true"))
        assertTrue(with.contains("requestSubmit"))
        assertTrue(with.contains("Enter"))
    }

    @Test
    fun `textarea는 textarea 프로토타입 setter를 쓴다`() {
        val script = WebScripts.typeScript("textarea#memo", "내용", clear = true, submit = false)
        assertTrue(script.contains("HTMLTextAreaElement.prototype"))
    }

    @Test
    fun `contenteditable도 대상으로 둔다`() {
        val script = WebScripts.typeScript("div.editor", "내용", clear = true, submit = false)
        assertTrue(script.contains("isContentEditable"))
        assertTrue(script.contains("textContent"))
    }

    @Test
    fun `type 스크립트는 한 줄이다`() {
        val script = WebScripts.typeScript("#a", "줄\n바꿈", clear = true, submit = false)
        assertFalse(script.contains("\n"))
    }

    @Test
    fun `selector 스크롤은 scrollIntoView를 쓴다`() {
        val script = WebScripts.scrollScript("#agree", x = null, y = null, behavior = "smooth")
        assertTrue(script.contains("document.querySelector"))
        assertTrue(script.contains("scrollIntoView"))
        assertTrue(script.contains("\"smooth\""))
    }

    @Test
    fun `좌표 스크롤은 scrollTo에 값을 넣고 음수는 0으로 보정한다`() {
        val script = WebScripts.scrollScript(selector = null, x = -10, y = 2_400, behavior = null)
        assertTrue(script.contains("window.scrollTo"))
        assertTrue(script.contains("left:0,top:2400"))
        assertTrue(script.contains("scrollHeight"))
    }

    @Test
    fun `모르는 behavior는 기본값 instant로 내린다`() {
        val script = WebScripts.scrollScript("#a", null, null, behavior = "bounce")
        assertTrue(script.contains("\"instant\""))
        assertFalse(script.contains("bounce"))
    }

    @Test
    fun `selector에 특수문자가 있어도 리터럴로 안전하다`() {
        val selector = "input[name=\"email\"]"
        val script = WebScripts.scrollScript(selector, null, null, behavior = "instant")
        assertTrue(script.contains(WebScripts.quote(selector)))
        assertFalse(script.contains("input[name=\"email\"]" + ";"))
    }

    @Test
    fun `tap_selector 스크립트는 즉시 스크롤·가림 검증·표준 reason 코드를 쓴다`() {
        val selector = "a#pay"
        val script = WebScripts.tapSelectorScript(selector)
        assertTrue(script.contains(WebScripts.quote(selector)))
        assertTrue(script.contains("scrollIntoView"))
        assertTrue(script.contains("behavior:'instant'"))
        assertTrue(script.contains("elementFromPoint"))
        assertTrue(script.contains("getBoundingClientRect"))
        for (code in listOf("not_found", "obscured_by", "in_iframe", "offscreen", "not_visible")) {
            assertTrue("표준 reason $code", script.contains("'$code'"))
        }
        assertTrue(script.contains("visualViewport"))
        assertTrue(script.contains("devicePixelRatio"))
        // 한 줄 JS여야 한다.
        assertFalse(script.contains("\n"))
        // selector 주입 방어 — 악의적 문자열도 따옴표로 감싸진 리터럴로만 들어간다.
        val attack = "\");alert(document.cookie);//"
        val attacked = WebScripts.tapSelectorScript(attack)
        assertTrue(attacked.contains(WebScripts.quote(attack)))
    }

    @Test
    fun `fileChooserTapScript는 실제 터치 좌표와 viewport 메타데이터를 구하고 el_click을 쓰지 않는다`() {
        val withSelector = WebScripts.fileChooserTapScript("#upload-btn")
        assertTrue(withSelector.contains(WebScripts.quote("#upload-btn")))
        assertTrue(withSelector.contains("document.querySelector"))
        assertTrue(withSelector.contains("scrollIntoView"))
        assertTrue(withSelector.contains("elementFromPoint"))
        assertTrue(withSelector.contains("getBoundingClientRect"))
        assertTrue(withSelector.contains("visualViewport"))
        assertTrue(withSelector.contains("devicePixelRatio"))
        // 숨겨진 input[type=file]이면 연결된 label(el.labels / label[for])을 누른다.
        assertTrue(withSelector.contains(".labels"))
        assertTrue(withSelector.contains("label[for]"))
        assertTrue(withSelector.contains("'label'"))
        for (code in listOf("not_found", "in_iframe", "not_visible", "disabled", "offscreen", "obscured_by")) {
            assertTrue("표준 reason $code", withSelector.contains("'$code'"))
        }
        assertFalse("JS el.click()로 열지 않는다", withSelector.contains("el.click()"))
        assertTrue(withSelector.contains("\"selector\""))
        assertFalse(withSelector.contains("\n"))

        val without = WebScripts.fileChooserTapScript(null)
        assertTrue(without.contains("input[type=file]"))
        assertTrue(without.contains("\"first_file_input\""))
        assertFalse(without.contains("el.click()"))
        assertFalse(without.contains("\n"))

        // selector 주입 방어 — 악의적 문자열도 따옴표로 감싸진 리터럴로만 들어간다.
        val attack = "\");alert(document.cookie);//"
        val attacked = WebScripts.fileChooserTapScript(attack)
        assertTrue(attacked.contains(WebScripts.quote(attack)))
        assertFalse(attacked.contains("\n"))
    }

    @Test
    fun `fileChooserTriggerScript는 selector를 클릭하거나 없으면 첫 file input을 클릭한다`() {
        val withSelector = WebScripts.fileChooserTriggerScript("#upload-btn")
        assertTrue(withSelector.contains(WebScripts.quote("#upload-btn")))
        assertTrue(withSelector.contains("document.querySelector"))
        assertTrue(withSelector.contains("el.click()"))
        assertTrue(withSelector.contains("'disabled'"))
        assertTrue(withSelector.contains("'not_found'"))
        assertTrue(withSelector.contains("\"selector\""))
        assertFalse(withSelector.contains("\n"))

        val without = WebScripts.fileChooserTriggerScript(null)
        assertTrue(without.contains("input[type=file]"))
        assertTrue(without.contains("\"first_file_input\""))
        assertTrue(without.contains("el.click()"))
        assertFalse(without.contains("\n"))

        // selector 주입 방어 — 악의적 문자열도 따옴표로 감싼 리터럴로만 들어간다.
        val attack = "\");alert(document.cookie);//"
        val attacked = WebScripts.fileChooserTriggerScript(attack)
        assertTrue(attacked.contains(WebScripts.quote(attack)))
    }
}

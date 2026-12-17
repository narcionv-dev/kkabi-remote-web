package com.kkabi.remoteweb.web

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class PopupPolicyTest {

    @Test
    fun `https 주소는 현재 창에서 연다`() {
        assertEquals("https://main.optic.or.kr/edu/", PopupPolicy.target("https://main.optic.or.kr/edu/"))
        assertTrue(PopupPolicy.isOpenable("https://a.example/popup"))
    }

    @Test
    fun `스킴이 없으면 https로 보정한다`() {
        assertEquals("https://a.example/x", PopupPolicy.target("a.example/x"))
    }

    @Test
    fun `http는 열지 않는다`() {
        assertNull(PopupPolicy.target("http://a.example/"))
        assertFalse(PopupPolicy.isOpenable("http://a.example/"))
    }

    @Test
    fun `스크립트·데이터·파일 스킴은 버린다`() {
        assertNull(PopupPolicy.target("javascript:alert(1)"))
        assertNull(PopupPolicy.target("data:text/html,<h1>x</h1>"))
        assertNull(PopupPolicy.target("file:///etc/passwd"))
        assertNull(PopupPolicy.target("intent://scan/#Intent;scheme=zxing;end"))
    }

    @Test
    fun `빈 값은 버린다`() {
        assertNull(PopupPolicy.target(null))
        assertNull(PopupPolicy.target(""))
        assertNull(PopupPolicy.target("   "))
    }
}

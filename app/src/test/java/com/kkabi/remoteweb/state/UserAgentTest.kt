package com.kkabi.remoteweb.state

import org.junit.Assert.assertEquals
import org.junit.Assert.assertNotEquals
import org.junit.Assert.assertTrue
import org.junit.Test

class UserAgentTest {

    @Test
    fun `토글은 두 모드를 오간다`() {
        assertEquals(UserAgentMode.DESKTOP, UserAgentMode.MOBILE.toggled())
        assertEquals(UserAgentMode.MOBILE, UserAgentMode.DESKTOP.toggled())
    }

    @Test
    fun `모드별 UA 문자열이 서로 다르고 데스크톱은 Mobile을 달지 않는다`() {
        assertNotEquals(UserAgents.DESKTOP, UserAgents.MOBILE)
        assertTrue(UserAgents.DESKTOP.contains("Windows NT"))
        assertTrue(!UserAgents.DESKTOP.contains("Mobile"))
        assertTrue(UserAgents.MOBILE.contains("Android"))
        assertTrue(UserAgents.MOBILE.contains("Mobile"))
    }

    @Test
    fun `저장된 이름을 다시 읽는다`() {
        assertEquals(UserAgentMode.DESKTOP, UserAgentMode.fromName("desktop"))
        assertEquals(UserAgentMode.MOBILE, UserAgentMode.fromName(" MOBILE "))
        assertEquals(UserAgentMode.DESKTOP, UserAgentMode.fromName("데스크톱"))
        assertEquals(null, UserAgentMode.fromName("safari"))
        assertEquals(null, UserAgentMode.fromName(null))
    }
}

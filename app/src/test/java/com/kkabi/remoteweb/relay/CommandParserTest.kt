package com.kkabi.remoteweb.relay

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class CommandParserTest {

    @Test
    fun `Worker 응답에서 open 명령을 읽는다`() {
        val body = """{"command":{"id":"c1","cmd":"open","args":{"url":"https://vod.optic.or.kr/play"},"at":1730000000000}}"""
        val parsed = CommandParser.parseEnvelope(body)
        assertTrue(parsed is CommandParse.Ok)
        val command = (parsed as CommandParse.Ok).command
        assertEquals("c1", command.id)
        assertEquals(CommandName.OPEN, command.cmd)
        assertEquals("https://vod.optic.or.kr/play", command.url)
        assertEquals(1730000000000L, command.at)
    }

    @Test
    fun `명령 5종을 모두 읽는다`() {
        val cases = mapOf(
            """{"command":{"id":"a","cmd":"click","args":{"selector":"#play"}}}""" to CommandName.CLICK,
            """{"command":{"id":"b","cmd":"click","args":{"x":10,"y":20}}}""" to CommandName.CLICK,
            """{"command":{"id":"c","cmd":"eval","args":{"js":"1+1"}}}""" to CommandName.EVAL,
            """{"command":{"id":"d","cmd":"state"}}""" to CommandName.STATE,
            """{"command":{"id":"e","cmd":"screenshot","args":{}}}""" to CommandName.SCREENSHOT,
        )
        for ((body, expected) in cases) {
            val parsed = CommandParser.parseEnvelope(body)
            assertTrue("$body → $parsed", parsed is CommandParse.Ok)
            assertEquals(expected, (parsed as CommandParse.Ok).command.cmd)
        }
    }

    @Test
    fun `대기 명령이 없는 응답은 Empty`() {
        assertEquals(CommandParse.Empty, CommandParser.parseEnvelope(null))
        assertEquals(CommandParse.Empty, CommandParser.parseEnvelope(""))
        assertEquals(CommandParse.Empty, CommandParser.parseEnvelope("   "))
        assertEquals(CommandParse.Empty, CommandParser.parseEnvelope("""{"command":null}"""))
        assertEquals(CommandParse.Empty, CommandParser.parseEnvelope("""{}"""))
    }

    @Test
    fun `명령 객체를 그대로 준 경우도 받는다`() {
        val parsed = CommandParser.parseEnvelope("""{"id":"z","cmd":"state","args":{}}""")
        assertTrue(parsed is CommandParse.Ok)
    }

    @Test
    fun `허용되지 않은 명령과 잘못된 id는 거부한다`() {
        val unknown = CommandParser.parseEnvelope("""{"command":{"id":"x","cmd":"reboot"}}""")
        assertTrue(unknown is CommandParse.Bad)
        assertEquals("x", (unknown as CommandParse.Bad).id)
        assertTrue(unknown.reason.contains("허용되지 않은"))

        val badId = CommandParser.parseEnvelope("""{"command":{"id":"id with space","cmd":"state"}}""")
        assertTrue(badId is CommandParse.Bad)

        val noId = CommandParser.parseEnvelope("""{"command":{"cmd":"state"}}""")
        assertTrue(noId is CommandParse.Bad)
    }

    @Test
    fun `JSON이 아니면 거부한다`() {
        val parsed = CommandParser.parseEnvelope("not json")
        assertTrue(parsed is CommandParse.Bad)
        assertTrue((parsed as CommandParse.Bad).reason.contains("JSON"))
    }

    @Test
    fun `open은 https 주소만 통과시킨다`() {
        val http = CommandParser.parseEnvelope("""{"command":{"id":"x","cmd":"open","args":{"url":"http://a.example"}}}""")
        assertTrue(http is CommandParse.Bad)
        assertTrue((http as CommandParse.Bad).reason.contains("HTTPS"))

        val noScheme = CommandParser.parseEnvelope("""{"command":{"id":"x","cmd":"open","args":{"url":"a.example/path"}}}""")
        assertTrue(noScheme is CommandParse.Ok)

        // file: 같은 다른 스킴은 통과하지 않는다.
        val file = CommandParser.parseEnvelope("""{"command":{"id":"x","cmd":"open","args":{"url":"file:///etc/passwd"}}}""")
        assertTrue(file is CommandParse.Bad)
    }

    @Test
    fun `click과 eval의 필수 인자를 확인한다`() {
        assertTrue(
            CommandParser.parseEnvelope("""{"command":{"id":"x","cmd":"click","args":{}}}""") is CommandParse.Bad,
        )
        assertTrue(
            CommandParser.parseEnvelope("""{"command":{"id":"x","cmd":"eval","args":{}}}""") is CommandParse.Bad,
        )
        val negative = CommandParser.parseEnvelope("""{"command":{"id":"x","cmd":"click","args":{"x":-1,"y":5}}}""")
        assertTrue(negative is CommandParse.Bad)
    }

    @Test
    fun `id 규칙을 검사한다`() {
        assertTrue(CommandParser.isValidId("abc-123_x"))
        assertFalse(CommandParser.isValidId(""))
        assertFalse(CommandParser.isValidId("한글"))
        assertFalse(CommandParser.isValidId("a".repeat(65)))
        assertTrue(CommandParser.isValidId("a".repeat(64)))
    }
}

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

    @Test
    fun `v0_4_0 명령 type·scroll·전원 제어를 읽는다`() {
        val cases = mapOf(
            "type" to """{"command":{"id":"t","cmd":"type","args":{"selector":"#email","text":"a@b.c","submit":true}}}""",
            "scroll-selector" to """{"command":{"id":"s1","cmd":"scroll","args":{"selector":"#agree"}}}""",
            "scroll-point" to """{"command":{"id":"s2","cmd":"scroll","args":{"x":0,"y":2400}}}""",
            "sleep" to """{"command":{"id":"p1","cmd":"sleep","args":{"standby":true}}}""",
            "wake" to """{"command":{"id":"p2","cmd":"wake","args":{}}}""",
            "standby" to """{"command":{"id":"p3","cmd":"standby"}}""",
            "resume" to """{"command":{"id":"p4","cmd":"resume"}}""",
        )
        for ((name, body) in cases) {
            assertTrue("$name → $body", CommandParser.parseEnvelope(body) is CommandParse.Ok)
        }

        val type = CommandParser.parseEnvelope(cases.getValue("type")) as CommandParse.Ok
        assertEquals(CommandName.TYPE, type.command.cmd)
        assertEquals("#email", type.command.selector)
        assertEquals("a@b.c", type.command.text)
        assertTrue(type.command.submit)
        assertTrue(type.command.clearFirst)

        val scroll = CommandParser.parseEnvelope(cases.getValue("scroll-point")) as CommandParse.Ok
        assertEquals(0, scroll.command.x)
        assertEquals(2400, scroll.command.y)

        val sleep = CommandParser.parseEnvelope(cases.getValue("sleep")) as CommandParse.Ok
        assertTrue(sleep.command.standby)
        assertTrue(sleep.command.cmd.isDeviceCommand)
    }

    @Test
    fun `sleep의 standby는 기본 true이고 false도 받는다`() {
        val default = CommandParser.parseEnvelope("""{"command":{"id":"x","cmd":"sleep"}}""") as CommandParse.Ok
        assertTrue(default.command.standby)

        val off = CommandParser.parseEnvelope(
            """{"command":{"id":"x","cmd":"sleep","args":{"standby":false}}}""",
        ) as CommandParse.Ok
        assertFalse(off.command.standby)
    }

    @Test
    fun `type은 selector와 text가 모두 필요하다`() {
        fun reasonOf(body: String): String = (CommandParser.parseEnvelope(body) as CommandParse.Bad).reason

        assertTrue(
            reasonOf("""{"command":{"id":"x","cmd":"type","args":{"text":"a"}}}""").contains("selector"),
        )
        assertTrue(
            reasonOf("""{"command":{"id":"x","cmd":"type","args":{"selector":"#a"}}}""").contains("text"),
        )
        val tooLongBody = "{\"command\":{\"id\":\"x\",\"cmd\":\"type\",\"args\":{\"selector\":\"#a\",\"text\":\"" +
            "x".repeat(10_001) + "\"}}}"
        val tooLong = reasonOf(tooLongBody)
        assertTrue(tooLong.contains("10000") || tooLong.contains("10,000"))

        // 빈 문자열은 칸을 비우는 유효한 요청이다.
        val empty = CommandParser.parseEnvelope(
            """{"command":{"id":"x","cmd":"type","args":{"selector":"#a","text":""}}}""",
        )
        assertTrue(empty is CommandParse.Ok)
        assertEquals("", (empty as CommandParse.Ok).command.text)
    }

    @Test
    fun `scroll은 selector나 좌표가 필요하고 음수는 거부한다`() {
        assertTrue(
            CommandParser.parseEnvelope("""{"command":{"id":"x","cmd":"scroll","args":{}}}""") is CommandParse.Bad,
        )
        assertTrue(
            CommandParser.parseEnvelope(
                """{"command":{"id":"x","cmd":"scroll","args":{"y":-5}}}""",
            ) is CommandParse.Bad,
        )
    }

    @Test
    fun `새 명령에도 한글 이름표가 있다`() {
        for (name in CommandName.entries) {
            assertTrue("${name.wire} 이름표", name.label.isNotBlank())
        }
        assertTrue(CommandName.SLEEP.isDeviceCommand)
        assertTrue(CommandName.OLED.isDeviceCommand)
        assertFalse(CommandName.TAP_SELECTOR.isDeviceCommand)
        assertFalse(CommandName.TYPE.isDeviceCommand)
    }

    @Test
    fun `v0_7_0 tap_selector는 selector가 필요하고 빈 selector·형식 오류를 거부한다`() {
        val ok = CommandParser.parseEnvelope(
            """{"command":{"id":"t1","cmd":"tap_selector","args":{"selector":"#pay"}}}""",
        )
        assertTrue(ok is CommandParse.Ok)
        assertEquals(CommandName.TAP_SELECTOR, (ok as CommandParse.Ok).command.cmd)
        assertEquals("#pay", ok.command.selector)

        val missing = CommandParser.parseEnvelope("""{"command":{"id":"t2","cmd":"tap_selector","args":{}}}""")
        assertTrue(missing is CommandParse.Bad)
        assertTrue((missing as CommandParse.Bad).reason.contains("selector"))

        val blank = CommandParser.parseEnvelope(
            """{"command":{"id":"t3","cmd":"tap_selector","args":{"selector":"   "}}}""",
        )
        assertTrue(blank is CommandParse.Bad)
        assertTrue((blank as CommandParse.Bad).reason.contains("selector"))

        val tooLong = "{\"command\":{\"id\":\"t4\",\"cmd\":\"tap_selector\",\"args\":{\"selector\":\"" +
            "a".repeat(2_001) + "\"}}}"
        assertTrue(CommandParser.parseEnvelope(tooLong) is CommandParse.Bad)
    }

    @Test
    fun `v0_7_0 oled는 enabled가 없으면 켜고 boolean이 아니면 거부한다`() {
        val default = CommandParser.parseEnvelope("""{"command":{"id":"o1","cmd":"oled"}}""")
        assertTrue(default is CommandParse.Ok)
        assertTrue((default as CommandParse.Ok).command.oledEnabled)

        val off = CommandParser.parseEnvelope(
            """{"command":{"id":"o2","cmd":"oled","args":{"enabled":false}}}""",
        ) as CommandParse.Ok
        assertFalse(off.command.oledEnabled)

        val invalid = CommandParser.parseEnvelope(
            """{"command":{"id":"o3","cmd":"oled","args":{"enabled":"yes"}}}""",
        )
        assertTrue(invalid is CommandParse.Bad)
        assertTrue((invalid as CommandParse.Bad).reason.contains("enabled"))
    }

    @Test
    fun `click은 coordinateSpace CSS·WEBVIEW·SCREEN을 받고 모르는 값은 거부한다`() {
        for (space in listOf("CSS", "WEBVIEW", "SCREEN", "css")) {
            val ok = CommandParser.parseEnvelope(
                """{"command":{"id":"c1","cmd":"click","args":{"x":10,"y":20,"coordinateSpace":"$space"}}}""",
            )
            assertTrue("$space", ok is CommandParse.Ok)
        }
        val bad = CommandParser.parseEnvelope(
            """{"command":{"id":"c2","cmd":"click","args":{"x":10,"y":20,"coordinateSpace":"DP"}}}""",
        )
        assertTrue(bad is CommandParse.Bad)
        assertTrue((bad as CommandParse.Bad).reason.contains("coordinateSpace"))
    }

    @Test
    fun `Worker v0_7_0 next 응답의 issuedAt·pickedUpAt·expiresAt·attempt를 읽는다`() {
        val body = """{"command":{"id":"n1","cmd":"click","args":{"selector":"#a"},"at":1700,"issuedAt":1650,"pickedUpAt":1710,"expiresAt":9000,"attempt":2}}"""
        val parsed = CommandParser.parseEnvelope(body)
        assertTrue(parsed is CommandParse.Ok)
        val command = (parsed as CommandParse.Ok).command
        assertEquals(1650L, command.issuedAt)
        assertEquals(1710L, command.pickedUpAt)
        assertEquals(9000L, command.expiresAt)
        assertEquals(2, command.attempt)

        // 기존 응답(at·args만)은 그대로 0/null이다.
        val old = (CommandParser.parseEnvelope("""{"command":{"id":"n2","cmd":"state","at":100}}""") as CommandParse.Ok).command
        assertEquals(0L, old.issuedAt)
        assertEquals(0L, old.pickedUpAt)
        assertEquals(null, old.expiresAt)
        assertEquals(0, old.attempt)

        val badExpires = CommandParser.parseEnvelope(
            """{"command":{"id":"n3","cmd":"state","expiresAt":-5}}""",
        )
        assertTrue(badExpires is CommandParse.Bad)
        assertTrue((badExpires as CommandParse.Bad).reason.contains("expiresAt"))

        val badAttempt = CommandParser.parseEnvelope(
            """{"command":{"id":"n4","cmd":"state","attempt":0}}""",
        )
        assertTrue(badAttempt is CommandParse.Bad)
        assertTrue((badAttempt as CommandParse.Bad).reason.contains("attempt"))
    }
}

package com.kkabi.remoteweb.relay

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class TorrentCommandParserTest {

    private val magnet = "magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567&dn=ubuntu-24.04.2-desktop-amd64.iso"
    private val torrentUrl = "https://releases.ubuntu.com/24.04/ubuntu-24.04.2-desktop-amd64.iso.torrent"
    private val id = "a1b2c3d4e5f6"

    private fun parse(body: String): CommandParse = CommandParser.parseEnvelope(body)

    private fun ok(body: String): RelayCommand {
        val parsed = parse(body)
        assertTrue("$body → $parsed", parsed is CommandParse.Ok)
        return (parsed as CommandParse.Ok).command
    }

    private fun badReason(body: String): String {
        val parsed = parse(body)
        assertTrue("$body → $parsed", parsed is CommandParse.Bad)
        return (parsed as CommandParse.Bad).reason
    }

    @Test
    fun `torrent_add 마그넷을 읽고 uri와 표시 이름을 꺼낸다`() {
        val command = ok(
            """{"command":{"id":"t1","cmd":"torrent_add","args":{"uri":"$magnet","name":"우분투 24.04"}}}""",
        )
        assertEquals(CommandName.TORRENT_ADD, command.cmd)
        assertEquals(magnet, command.torrentUri)
        assertEquals("우분투 24.04", command.torrentName)
        assertTrue(command.cmd.isTorrentCommand)
        assertFalse(command.cmd.isDeviceCommand)
        assertEquals("토렌트 추가", command.cmd.label)
    }

    @Test
    fun `torrent_add HTTPS torrent URL과 name 없는 경우를 받는다`() {
        val command = ok(
            """{"command":{"id":"t2","cmd":"torrent_add","args":{"uri":"$torrentUrl"}}}""",
        )
        assertEquals(torrentUrl, command.torrentUri)
        assertNull(command.torrentName)
    }

    @Test
    fun `torrent_add name은 제어문자를 지우고 정제해 넘긴다`() {
        val command = ok(
            """{"command":{"id":"t3","cmd":"torrent_add","args":{"uri":"$magnet","name":"  우분투\u0000\n 24.04  "}}}""",
        )
        assertEquals("우분투 24.04", command.torrentName)
    }

    @Test
    fun `torrent_add 잘못된 uri와 name을 거부한다`() {
        assertTrue(badReason("""{"command":{"id":"t","cmd":"torrent_add","args":{}}}""").contains("uri"))
        assertTrue(badReason("""{"command":{"id":"t","cmd":"torrent_add","args":{"uri":"http://a.example/x.torrent"}}}""").contains("https"))
        assertTrue(badReason("""{"command":{"id":"t","cmd":"torrent_add","args":{"uri":"magnet:?dn=no-hash"}}}""").contains("xt"))
        assertTrue(badReason("""{"command":{"id":"t","cmd":"torrent_add","args":{"uri":"$magnet","name":""}}}""").contains("name"))
        assertTrue(badReason("""{"command":{"id":"t","cmd":"torrent_add","args":{"uri":"$magnet","name":"   "}}}""").contains("name"))
        assertTrue(badReason("""{"command":{"id":"t","cmd":"torrent_add","args":{"uri":"$magnet","name":5}}}""").contains("name"))
        assertTrue(badReason("""{"command":{"id":"t","cmd":"torrent_add","args":{"uri":"$magnet","name":null}}}""").contains("name"))
        val tooLong = "가".repeat(121)
        assertTrue(
            badReason("""{"command":{"id":"t","cmd":"torrent_add","args":{"uri":"$magnet","name":"$tooLong"}}}""")
                .contains("120"),
        )
    }

    @Test
    fun `torrent_status는 인자 없이 또는 id와 함께 읽는다`() {
        val none = ok("""{"command":{"id":"s1","cmd":"torrent_status","args":{}}}""")
        assertEquals(CommandName.TORRENT_STATUS, none.cmd)
        assertNull(none.torrentId)

        val one = ok("""{"command":{"id":"s2","cmd":"torrent_status","args":{"id":"$id"}}}""")
        assertEquals(id, one.torrentId)

        // command 래퍼 없이 명령 객체만 와도 된다.
        val bare = ok("""{"id":"s3","cmd":"torrent_status","args":{"id":"$id"}}""")
        assertEquals(CommandName.TORRENT_STATUS, bare.cmd)
    }

    @Test
    fun `torrent_status 잘못된 id는 거부한다`() {
        assertTrue(badReason("""{"command":{"id":"t","cmd":"torrent_status","args":{"id":"A1B2C3D4E5F6"}}}""").contains("id"))
        assertTrue(badReason("""{"command":{"id":"t","cmd":"torrent_status","args":{"id":"short"}}}""").contains("id"))
        assertTrue(badReason("""{"command":{"id":"t","cmd":"torrent_status","args":{"id":123}}}""").contains("id"))
        assertTrue(badReason("""{"command":{"id":"t","cmd":"torrent_status","args":{"id":null}}}""").contains("id"))
    }

    @Test
    fun `torrent_pause와 torrent_resume은 필수 id를 확인한다`() {
        val pause = ok("""{"command":{"id":"p1","cmd":"torrent_pause","args":{"id":"$id"}}}""")
        assertEquals(CommandName.TORRENT_PAUSE, pause.cmd)
        assertEquals(id, pause.torrentId)
        val resume = ok("""{"command":{"id":"p2","cmd":"torrent_resume","args":{"id":"$id"}}}""")
        assertEquals(CommandName.TORRENT_RESUME, resume.cmd)

        for (cmd in listOf("torrent_pause", "torrent_resume")) {
            assertTrue(badReason("""{"command":{"id":"x","cmd":"$cmd","args":{}}}""").contains("id"))
            assertTrue(badReason("""{"command":{"id":"x","cmd":"$cmd","args":{"id":"${id.uppercase()}"}}}""").contains("id"))
        }
    }

    @Test
    fun `torrent_remove는 deleteFiles 기본 false이고 불리언만 받는다`() {
        val default = ok("""{"command":{"id":"r1","cmd":"torrent_remove","args":{"id":"$id"}}}""")
        assertEquals(CommandName.TORRENT_REMOVE, default.cmd)
        assertFalse(default.torrentDeleteFiles)

        val delete = ok("""{"command":{"id":"r2","cmd":"torrent_remove","args":{"id":"$id","deleteFiles":true}}}""")
        assertTrue(delete.torrentDeleteFiles)

        val keep = ok("""{"command":{"id":"r3","cmd":"torrent_remove","args":{"id":"$id","deleteFiles":false}}}""")
        assertFalse(keep.torrentDeleteFiles)

        assertTrue(badReason("""{"command":{"id":"r","cmd":"torrent_remove","args":{"id":"$id","deleteFiles":"yes"}}}""").contains("deleteFiles"))
        assertTrue(badReason("""{"command":{"id":"r","cmd":"torrent_remove","args":{"id":"$id","deleteFiles":1}}}""").contains("deleteFiles"))
        assertTrue(badReason("""{"command":{"id":"r","cmd":"torrent_remove","args":{"id":"$id","deleteFiles":null}}}""").contains("deleteFiles"))
        assertTrue(badReason("""{"command":{"id":"r","cmd":"torrent_remove","args":{}}}""").contains("id"))
    }

    @Test
    fun `허용 명령은 22종(tap_selector·oled·upload_file 포함)이고 토렌트 5종만 isTorrentCommand다`() {
        assertEquals(22, CommandName.entries.size)
        assertTrue(CommandName.entries.any { it.wire == "tap_selector" })
        assertTrue(CommandName.entries.any { it.wire == "oled" })
        assertTrue(CommandName.entries.any { it.wire == "upload_file" })
        assertTrue(CommandName.entries.any { it.wire == "set_file_input" })
        assertTrue(CommandName.entries.filter { it.isUploadFileCommand }.map { it.wire }.toSet() == setOf("upload_file", "set_file_input"))
        val torrents = CommandName.entries.filter { it.isTorrentCommand }.map { it.wire }.toSet()
        assertEquals(
            setOf("torrent_add", "torrent_status", "torrent_pause", "torrent_resume", "torrent_remove"),
            torrents,
        )
        for (name in CommandName.entries) {
            assertTrue("${name.wire} 이름표", name.label.isNotBlank())
        }
    }

    @Test
    fun `기존 11종 명령 파싱은 그대로다`() {
        val bodies = listOf(
            """{"command":{"id":"c1","cmd":"open","args":{"url":"https://a.example"}}}""",
            """{"command":{"id":"c2","cmd":"click","args":{"selector":"#a"}}}""",
            """{"command":{"id":"c3","cmd":"type","args":{"selector":"#a","text":"hi"}}}""",
            """{"command":{"id":"c4","cmd":"scroll","args":{"x":0,"y":100}}}""",
            """{"command":{"id":"c5","cmd":"eval","args":{"js":"1+1"}}}""",
            """{"command":{"id":"c6","cmd":"state"}}""",
            """{"command":{"id":"c7","cmd":"screenshot"}}""",
            """{"command":{"id":"c8","cmd":"sleep","args":{"standby":true}}}""",
            """{"command":{"id":"c9","cmd":"wake"}}""",
            """{"command":{"id":"c10","cmd":"standby"}}""",
            """{"command":{"id":"c11","cmd":"resume"}}""",
        )
        for (body in bodies) {
            assertTrue("$body", parse(body) is CommandParse.Ok)
        }
        assertEquals(11, bodies.size)
    }
}

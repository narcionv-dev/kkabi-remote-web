package com.kkabi.remoteweb.relay

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * v0.8.0 `upload_file` 명령 파싱·검증 테스트. 별칭 `set_file_input`도 같은 규칙으로 읽는다.
 */
class UploadFileCommandTest {

    private val fileId = "0123456789abcdef0123456789abcdef"

    private fun envelope(cmd: String, args: String, id: String = "u1"): String =
        """{"command":{"id":"$id","cmd":"$cmd","args":$args,"at":1730000000000}}"""

    @Test
    fun `upload_file 명령을 읽고 인자를 꺼낸다`() {
        val body = envelope(
            "upload_file",
            """{"file_id":"$fileId","filename":"../../사진.png","mime":"IMAGE/PNG; charset=utf-8","selector":"#file","timeout_ms":20000}""",
        )
        val parsed = CommandParser.parseEnvelope(body)
        assertTrue("$parsed", parsed is CommandParse.Ok)
        val command = (parsed as CommandParse.Ok).command
        assertEquals(CommandName.UPLOAD_FILE, command.cmd)
        assertEquals("upload_file", command.cmd.wire)
        assertTrue(command.cmd.isUploadFileCommand)
        assertFalse(command.cmd.isDeviceCommand)
        assertFalse(command.cmd.isTorrentCommand)
        assertEquals(fileId, command.uploadFileId)
        assertEquals("../../사진.png", command.uploadFilename)
        assertEquals("image/png", command.uploadMime)
        assertEquals("#file", command.selector)
        assertEquals(20_000L, command.uploadTimeoutMs)
        assertEquals("원격 파일 업로드", command.cmd.label)
    }

    @Test
    fun `set_file_input 별칭과 timeoutMs 별칭을 허용한다`() {
        val body = envelope(
            "set_file_input",
            """{"file_id":"$fileId","filename":"report.pdf","mime":"application/pdf","timeoutMs":12000}""",
        )
        val parsed = CommandParser.parseEnvelope(body)
        assertTrue("$parsed", parsed is CommandParse.Ok)
        val command = (parsed as CommandParse.Ok).command
        assertEquals(CommandName.SET_FILE_INPUT, command.cmd)
        assertEquals("set_file_input", command.cmd.wire)
        assertTrue(command.cmd.isUploadFileCommand)
        assertEquals("application/pdf", command.uploadMime)
        assertEquals(12_000L, command.uploadTimeoutMs)
        assertNull(command.selector)
        assertEquals("원격 파일 업로드", command.cmd.label)
    }

    @Test
    fun `selector와 timeout_ms를 생략하면 기본값을 쓴다`() {
        val body = envelope(
            "upload_file",
            """{"file_id":"$fileId","filename":"a.txt","mime":"text/plain"}""",
        )
        val parsed = CommandParser.parseEnvelope(body) as CommandParse.Ok
        assertNull(parsed.command.selector)
        assertEquals(UploadFilePolicy.DEFAULT_TIMEOUT_MS, parsed.command.uploadTimeoutMs)
    }

    @Test
    fun `잘못된 upload_file 인자는 Bad로 거부한다`() {
        val badArgs = listOf(
            """{"file_id":"$fileId","filename":"a.txt"}""", // mime 없음
            """{"filename":"a.txt","mime":"text/plain"}""", // file_id 없음
            """{"file_id":"ABCDEF0123456789abcdef0123456789","filename":"a.txt","mime":"text/plain"}""",
            """{"file_id":"abc","filename":"a.txt","mime":"text/plain"}""",
            """{"file_id":"$fileId","mime":"text/plain"}""", // filename 없음
            """{"file_id":"$fileId","filename":"","mime":"text/plain"}""",
            """{"file_id":"$fileId","filename":"a.txt","mime":"image/gif"}""",
            """{"file_id":"$fileId","filename":"a.txt","mime":"text/html"}""",
            """{"file_id":"$fileId","filename":"a.txt","mime":"text/plain","selector":""}""",
            """{"file_id":"$fileId","filename":"a.txt","mime":"text/plain","selector":42}""",
            """{"file_id":"$fileId","filename":"a.txt","mime":"text/plain","timeout_ms":999}""",
            """{"file_id":"$fileId","filename":"a.txt","mime":"text/plain","timeout_ms":30001}""",
            """{"file_id":"$fileId","filename":"a.txt","mime":"text/plain","timeout_ms":15000.5}""",
            """{"file_id":"$fileId","filename":"a.txt","mime":"text/plain","timeout_ms":"15000"}""",
        )
        for ((index, args) in badArgs.withIndex()) {
            val parsed = CommandParser.parseEnvelope(envelope("upload_file", args, "bad-$index"))
            assertTrue("#$index 거부돼야 한다: $args → $parsed", parsed is CommandParse.Bad)
            assertEquals("bad-$index", (parsed as CommandParse.Bad).id)
        }
        for (cmd in listOf("upload_file", "set_file_input")) {
            val parsed = CommandParser.parseEnvelope(envelope(cmd, """{"file_id":"$fileId","filename":"a.txt","mime":"image/gif"}"""))
            assertTrue(parsed is CommandParse.Bad)
        }
    }

    @Test
    fun `upload_file은 batch 스텝으로 넣을 수 없다`() {
        val body = """{"command":{"id":"b1","cmd":"batch","args":{"steps":[{"type":"upload_file","file_id":"$fileId","filename":"a.txt","mime":"text/plain"}]}}}"""
        val parsed = CommandParser.parseEnvelope(body)
        assertTrue("$parsed", parsed is CommandParse.Bad)
    }
}

package com.kkabi.remoteweb.torrent

import com.kkabi.remoteweb.torrent.TorrentPolicy.CapacityDecision
import com.kkabi.remoteweb.torrent.TorrentPolicy.PathCheck
import com.kkabi.remoteweb.torrent.TorrentPolicy.SourceCheck
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import java.io.File

class TorrentPolicyTest {

    @get:Rule
    val temp = TemporaryFolder()

    private val v1Hex = "0123456789abcdef0123456789abcdef01234567"
    private val magnetV1Hex = "magnet:?xt=urn:btih:$v1Hex&dn=ubuntu-24.04.2-desktop-amd64.iso"
    private val magnetV1Base32 = "magnet:?xt=urn:btih:" + "A".repeat(32)
    private val magnetV2 = "magnet:?xt=urn:btmh:1220" + "ab".repeat(32) + "&dn=debian.iso"
    private val torrentUrl = "https://releases.ubuntu.com/24.04/ubuntu-24.04.2-desktop-amd64.iso.torrent"

    private fun validSource(raw: String?): TorrentSource {
        val check = TorrentPolicy.checkSource(raw)
        assertTrue("$raw → $check", check is SourceCheck.Valid)
        return (check as SourceCheck.Valid).source
    }

    private fun reasonOf(raw: String?): String {
        val check = TorrentPolicy.checkSource(raw)
        assertTrue("$raw → $check", check is SourceCheck.Invalid)
        return (check as SourceCheck.Invalid).reason
    }

    // ---- 소스 검증 ------------------------------------------------------------

    @Test
    fun `마그넷 v1 hex·v1 base32·v2 hex를 모두 받는다`() {
        assertTrue(validSource(magnetV1Hex) is TorrentSource.Magnet)
        assertTrue(validSource(magnetV1Base32) is TorrentSource.Magnet)
        assertTrue(validSource(magnetV2) is TorrentSource.Magnet)
        // xt.1 같은 복수 xt도 받는다.
        validSource("magnet:?xt.1=urn:btih:$v1Hex&xt.2=urn:btmh:1220" + "cd".repeat(32))
        // 대문자 스킴·해시도 허용한다.
        validSource("MAGNET:?XT=urn:BTIH:" + v1Hex.uppercase())
    }

    @Test
    fun `잘못된 마그넷은 이유와 함께 거부한다`() {
        assertTrue(reasonOf("magnet:?xt=urn:btih:0123").contains("xt"))
        assertTrue(reasonOf("magnet:?dn=only-name").contains("xt"))
        assertTrue(reasonOf("magnet:?xt=urn:sha1:$v1Hex").contains("xt"))
        assertTrue(reasonOf("magnet:xt=urn:btih:$v1Hex").contains("magnet:?"))
        assertTrue(reasonOf("magnet:?xt=urn:btih:$v1Hex extra").contains("공백"))
        assertTrue(reasonOf("magnet:?xt=urn:btih:$v1Hex\u0000").contains("공백"))
        assertTrue(reasonOf("").contains("uri"))
        assertTrue(reasonOf(null).contains("uri"))
        // 길이 경계: 4096 통과, 4097 거부
        val base = "magnet:?xt=urn:btih:$v1Hex&dn="
        validSource(base + "a".repeat(TorrentLimits.MAX_MAGNET_URI_LENGTH - base.length))
        val tooLong = base + "a".repeat(TorrentLimits.MAX_MAGNET_URI_LENGTH - base.length + 1)
        assertEquals(TorrentLimits.MAX_MAGNET_URI_LENGTH + 1, tooLong.length)
        assertTrue(reasonOf(tooLong).contains("4096"))
    }

    @Test
    fun `HTTPS torrent URL을 받고 길이 경계를 지킨다`() {
        assertTrue(validSource(torrentUrl) is TorrentSource.HttpsTorrent)
        validSource("https://EXAMPLE.com/path/FILE.TORRENT?token=abc")
        validSource("HTTPS://example.com/a.torrent")

        val head = "https://example.com/"
        val tail = ".torrent"
        val exact = head + "a".repeat(TorrentLimits.MAX_TORRENT_URL_LENGTH - head.length - tail.length) + tail
        assertEquals(TorrentLimits.MAX_TORRENT_URL_LENGTH, exact.length)
        validSource(exact)
        assertTrue(reasonOf(head + "a".repeat(TorrentLimits.MAX_TORRENT_URL_LENGTH - head.length - tail.length + 1) + tail).contains("2048"))
    }

    @Test
    fun `잘못된 torrent URL은 이유와 함께 거부한다`() {
        assertTrue(reasonOf("http://example.com/a.torrent").contains("https"))
        assertTrue(reasonOf("ftp://example.com/a.torrent").contains("https"))
        assertTrue(reasonOf("https://example.com/a.iso").contains(".torrent"))
        assertTrue(reasonOf("https://user:pass@example.com/a.torrent").contains("사용자 정보"))
        assertTrue(reasonOf("https://example.com/a.torrent with space").contains("공백"))
        assertTrue(reasonOf("https://example.com/a.torrent\u0007").contains("공백"))
        assertTrue(reasonOf("https://").contains("호스트") || reasonOf("https://").contains("형식"))
    }

    @Test
    fun `중복 판정용 정보 해시를 정규화한다`() {
        assertEquals("btih:$v1Hex", TorrentPolicy.magnetInfoHash(magnetV1Hex))
        // base32 32자리 전부 A = 20바이트 0
        assertEquals("btih:" + "0".repeat(40), TorrentPolicy.magnetInfoHash(magnetV1Base32))
        assertEquals("btmh:1220" + "ab".repeat(32), TorrentPolicy.magnetInfoHash(magnetV2))
        assertNull(TorrentPolicy.magnetInfoHash(torrentUrl))
        assertNull(TorrentPolicy.magnetInfoHash("magnet:?dn=no-hash"))
        assertNull(TorrentPolicy.magnetInfoHash(null))
    }

    // ---- id·이름 ---------------------------------------------------------------

    @Test
    fun `id는 12자리 소문자 16진수만 허용한다`() {
        assertTrue(TorrentPolicy.isValidId("a1b2c3d4e5f6"))
        assertTrue(TorrentPolicy.isValidId("0123456789ab"))
        assertFalse(TorrentPolicy.isValidId("A1B2C3D4E5F6"))
        assertFalse(TorrentPolicy.isValidId("a1b2c3d4e5f"))
        assertFalse(TorrentPolicy.isValidId("a1b2c3d4e5f60"))
        assertFalse(TorrentPolicy.isValidId("g1b2c3d4e5f6"))
        assertFalse(TorrentPolicy.isValidId(""))
        assertFalse(TorrentPolicy.isValidId(null))
    }

    @Test
    fun `표시 이름은 제어문자를 지우고 흰 공백을 정리하고 120자에서 자른다`() {
        assertEquals("우분투 24.04", TorrentPolicy.sanitizeDisplayName("  우분투\u0000\n 24.04  "))
        assertEquals("ab", TorrentPolicy.sanitizeDisplayName("a\t\u0001b"))
        assertNull(TorrentPolicy.sanitizeDisplayName("   "))
        assertNull(TorrentPolicy.sanitizeDisplayName("\u0000\u0001"))
        assertNull(TorrentPolicy.sanitizeDisplayName(null))

        val long = "가".repeat(130)
        val cut = TorrentPolicy.sanitizeDisplayName(long)!!
        assertEquals(120, cut.length)
        assertEquals("가".repeat(120), cut)
    }

    @Test
    fun `표시 이름에 섞인 마그넷은 마스킹되어 passkey가 남지 않는다`() {
        val name = "파일 $magnetV1Hex&tr=https://tracker.example/announce?passkey=SECRET123"
        val cleaned = TorrentPolicy.sanitizeDisplayName(name)!!
        assertFalse(cleaned.contains("SECRET123"))
        assertFalse(cleaned.contains("tracker.example"))
        assertFalse(cleaned.contains("passkey"))
        assertFalse(cleaned.contains(v1Hex))
        assertTrue(cleaned.contains("magnet:?xt=urn:btih:01234567…"))
    }

    @Test
    fun `이름 검증은 제어문자 제거 후 1~120자다`() {
        assertTrue(TorrentPolicy.isValidDisplayName("우분투"))
        assertTrue(TorrentPolicy.isValidDisplayName("  우분투  "))
        assertTrue(TorrentPolicy.isValidDisplayName("a\u0001b"))
        assertTrue(TorrentPolicy.isValidDisplayName("가".repeat(120)))
        assertFalse(TorrentPolicy.isValidDisplayName("가".repeat(121)))
        assertFalse(TorrentPolicy.isValidDisplayName("   "))
        assertFalse(TorrentPolicy.isValidDisplayName("\u0000"))
        assertFalse(TorrentPolicy.isValidDisplayName(null))
    }

    // ---- 민감 정보 마스킹 ------------------------------------------------------

    @Test
    fun `redactUri는 마그넷의 트래커와 passkey를 지운다`() {
        val raw = "magnet:?xt=urn:btih:$v1Hex&dn=ubuntu.iso&tr=https://tracker.example/announce?passkey=SECRET123"
        val redacted = TorrentPolicy.redactUri(raw)
        assertEquals("magnet:?xt=urn:btih:01234567…", redacted)
        for (forbidden in listOf("SECRET123", "passkey", "tr=", "tracker.example", "ubuntu.iso", v1Hex)) {
            assertFalse("$forbidden 가 남았다: $redacted", redacted.contains(forbidden))
        }
        assertEquals("magnet:?xt=urn:btmh:1220abab…", TorrentPolicy.redactUri(magnetV2))
        assertEquals("magnet:?…", TorrentPolicy.redactUri("magnet:?dn=no-hash"))
        assertEquals("", TorrentPolicy.redactUri(null))
        assertEquals("", TorrentPolicy.redactUri("  "))
    }

    @Test
    fun `redactUri는 HTTPS URL의 사용자 정보와 쿼리를 지운다`() {
        val redacted = TorrentPolicy.redactUri("https://user:pass@example.com/dir/a.torrent?passkey=SECRET#frag")
        assertEquals("https://example.com/dir/a.torrent", redacted)
        assertFalse(redacted.contains("user"))
        assertFalse(redacted.contains("SECRET"))
        assertFalse(redacted.contains("passkey"))
    }

    @Test
    fun `maskSensitive는 문자열 안의 마그넷·URL·비밀 쿼리를 모두 가린다`() {
        val text = "실패: $magnetV1Hex&tr=https://tracker.example/ann?passkey=SECRET123 " +
            "참고 https://cdn.example/file?token=TOPSECRET&x=1 그리고 tr=KEY123"
        val masked = TorrentPolicy.maskSensitive(text)
        for (forbidden in listOf("SECRET123", "TOPSECRET", "KEY123", "tracker.example", "passkey=", "token=")) {
            assertFalse("$forbidden 가 남았다: $masked", masked.contains(forbidden))
        }
        assertTrue(masked.contains("magnet:?xt=urn:btih:01234567…"))
        assertTrue(masked.contains("https://cdn.example/file"))
    }

    @Test
    fun `logLine에는 URI와 passkey가 남지 않고 잘못된 id는 가려진다`() {
        val line = TorrentPolicy.logLine(
            event = "add",
            id = "a1b2c3d4e5f6",
            state = TorrentState.DOWNLOADING,
            detail = "tracker=https://t.example/ann?passkey=SECRET $magnetV1Hex&tr=passkey=PW",
        )
        assertTrue(line.contains("event=add"))
        assertTrue(line.contains("id=a1b2c3d4e5f6"))
        assertTrue(line.contains("state=downloading"))
        for (forbidden in listOf("SECRET", "passkey=PW", "t.example", v1Hex)) {
            assertFalse("$forbidden 가 남았다: $line", line.contains(forbidden))
        }
        val badId = TorrentPolicy.logLine("x", id = "not-an-id-and-magnet", detail = null)
        assertTrue(badId.contains("id=-"))
        assertFalse(badId.contains("not-an-id"))
    }

    // ---- 경로 탈출 -------------------------------------------------------------

    @Test
    fun `안전한 상대 경로만 통과한다`() {
        assertTrue(TorrentPolicy.isSafeTorrentPath("ubuntu-24.04.2-desktop-amd64.iso"))
        assertTrue(TorrentPolicy.isSafeTorrentPath("dir/sub/file.txt"))
        assertTrue(TorrentPolicy.isSafeTorrentPath("한글 파일.iso"))
    }

    @Test
    fun `경로 탈출과 위험한 파일 이름을 거부한다`() {
        val bad = listOf(
            "../evil",
            "dir/../../evil",
            "/etc/passwd",
            "\\windows\\system32",
            "dir\\..\\evil",
            "a..b",
            "file\u0000name",
            "file\u001fname",
            "C:evil",
            "dir//file",
            "dir/.",
            "",
            "CON",
            "con.txt",
            "aux",
            "COM1",
            "lpt9.log",
            "trailing.",
            "trailing ",
            "dir/",
        )
        for (path in bad) {
            assertFalse("`$path`는 거부되어야 한다", TorrentPolicy.isSafeTorrentPath(path))
        }
        assertFalse(TorrentPolicy.isSafeTorrentPath(null))
    }

    @Test
    fun `메타데이터 경로 목록을 검사하고 이유에 원본을 길게 남기지 않는다`() {
        assertEquals(PathCheck.Valid, TorrentPolicy.validateMetadataPaths(listOf("a.iso", "dir/b.txt")))
        assertTrue(TorrentPolicy.validateMetadataPaths(emptyList()) is PathCheck.Invalid)
        val check = TorrentPolicy.validateMetadataPaths(listOf("ok.txt", "../secret/passkey=SECRET"))
        assertTrue(check is PathCheck.Invalid)
        val reason = (check as PathCheck.Invalid).reason
        assertFalse(reason.contains("SECRET"))
    }

    @Test
    fun `canonical 경로가 저장 루트 안일 때만 허용한다`() {
        val root = temp.newFolder("torrents")
        val inside = File(root, "a1b2c3d4e5f6/file.iso")
        inside.parentFile!!.mkdirs()
        assertTrue(inside.createNewFile())
        val outside = File(root.parentFile, "outside.txt")
        assertTrue(outside.createNewFile())

        assertTrue(TorrentPolicy.isInsideRoot(root, inside))
        assertFalse(TorrentPolicy.isInsideRoot(root, File(root, "../outside.txt")))
        assertFalse(TorrentPolicy.isInsideRoot(root, outside))
        assertFalse(TorrentPolicy.isInsideRoot(root, root))

        assertEquals(File(root, "a1b2c3d4e5f6"), TorrentPolicy.taskDir(root, "a1b2c3d4e5f6"))
        assertNull(TorrentPolicy.taskDir(root, "../etc"))
        assertNull(TorrentPolicy.taskDir(root, "A1B2C3D4E5F6"))
    }

    // ---- 요약·표기 -------------------------------------------------------------

    @Test
    fun `요약 문구는 없음·활성·완료·오류를 구분한다`() {
        assertEquals("토렌트: 없음", TorrentPolicy.summaryLine(null))
        assertEquals("토렌트: 없음", TorrentPolicy.summaryLine(TorrentSummary.EMPTY))
        assertEquals(
            "토렌트: 1개 받는 중 · 42% · 1.2 MB/s",
            TorrentPolicy.summaryLine(
                TorrentSummary(active = 1, total = 1, progress = 0.42, downloadRateBps = 1_240_000),
            ),
        )
        assertEquals(
            "토렌트: 1개 받는 중 · 42% · 1.2 MB/s · 총 2개",
            TorrentPolicy.summaryLine(
                TorrentSummary(active = 1, total = 2, progress = 0.42, downloadRateBps = 1_240_000),
            ),
        )
        assertEquals(
            "토렌트: 완료 1개",
            TorrentPolicy.summaryLine(TorrentSummary(active = 0, total = 1, progress = 1.0)),
        )
        assertEquals(
            "토렌트: 1개 오류 · 저장소 여유 공간 부족",
            TorrentPolicy.summaryLine(
                TorrentSummary(active = 0, total = 1, progress = 0.1, error = "저장소 여유 공간 부족", errorCount = 1),
            ),
        )
    }

    @Test
    fun `알림 줄은 활성 작업이 있을 때만 만들어진다`() {
        assertNull(TorrentPolicy.notificationLine(null))
        assertNull(TorrentPolicy.notificationLine(TorrentSummary.EMPTY))
        assertNull(TorrentPolicy.notificationLine(TorrentSummary(active = 0, total = 1, progress = 1.0)))
        assertEquals(
            "토렌트 1개 · 42% · 1.2 MB/s",
            TorrentPolicy.notificationLine(
                TorrentSummary(active = 1, total = 2, progress = 0.42, downloadRateBps = 1_240_000),
            ),
        )
    }

    @Test
    fun `속도와 용량 표기`() {
        assertEquals("0 B/s", TorrentPolicy.formatRate(0))
        assertEquals("512 B/s", TorrentPolicy.formatRate(512))
        assertEquals("2.0 KB/s", TorrentPolicy.formatRate(2_048))
        assertEquals("1.2 MB/s", TorrentPolicy.formatRate(1_240_000))
        assertEquals("8.0 GB", TorrentPolicy.formatBytes(8L * 1024 * 1024 * 1024))
        assertEquals("1.5 MB", TorrentPolicy.formatBytes(1024L * 1024 + 512 * 1024))
        assertEquals("1.0 KB", TorrentPolicy.formatBytes(1024))
        assertEquals("10 B", TorrentPolicy.formatBytes(10))
        assertEquals(42, TorrentPolicy.percentOf(0.424))
        assertEquals(0, TorrentPolicy.percentOf(Double.NaN))
    }

    // ---- tasks.json 안전 직렬화 --------------------------------------------------

    @Test
    fun `기록 직렬화는 허용 필드만 담고 원본 URI·passkey를 남기지 않는다`() {
        val record = TorrentPolicy.newRecord(
            id = "a1b2c3d4e5f6",
            displayName = "우분투 $magnetV1Hex&tr=https://t.example/ann?passkey=SECRET123",
            state = TorrentState.PAUSED,
            addedAt = 1_730_000_000_000L,
            pausedByUser = true,
            error = "실패 tr=KEY1 passkey=SECRET2 https://x.example/a?token=T3",
        )!!
        val json = TorrentPolicy.encodeRecords(listOf(record))
        for (forbidden in listOf(v1Hex, "SECRET123", "SECRET2", "KEY1", "T3", "t.example", "magnet:?xt=urn:btih:$v1Hex")) {
            assertFalse("$forbidden 가 tasks.json에 남았다: $json", json.contains(forbidden))
        }
        val parsed = com.kkabi.remoteweb.relay.Json.parse(json) as List<*>
        val row = parsed[0] as Map<*, *>
        assertEquals(
            "허용 필드 외에는 저장하지 않는다",
            setOf("id", "name", "state", "addedAt", "pausedByUser", "error"),
            row.keys,
        )
        assertEquals("a1b2c3d4e5f6", row["id"])
        assertEquals("paused", row["state"])
    }

    @Test
    fun `기록 왕복 읽기에서 깨진 항목은 버리고 민감 정보는 다시 마스킹한다`() {
        val raw = """
            [
              {"id":"a1b2c3d4e5f6","name":"우분투","state":"paused","addedAt":100,"pausedByUser":true,"error":null},
              {"id":"../bad","name":"evil","state":"error","addedAt":1},
              {"id":"0f1e2d3c4b5a","name":"debian","state":"interrupted","addedAt":200,"error":"tr=passkey=SECRET9"},
              "junk"
            ]
        """.trimIndent()
        val records = TorrentPolicy.decodeRecords(raw)
        assertEquals(2, records.size)
        assertEquals("우분투", records[0].name)
        assertEquals(TorrentState.PAUSED, records[0].state)
        assertTrue(records[0].pausedByUser)
        assertEquals(TorrentState.INTERRUPTED, records[1].state)
        assertFalse(records[1].error!!.contains("SECRET9"))
        assertTrue(TorrentPolicy.decodeRecords("not json").isEmpty())
        assertTrue(TorrentPolicy.decodeRecords(null).isEmpty())
    }

    @Test
    fun `newRecord는 잘못된 id를 거부하고 이름이 없으면 id를 쓴다`() {
        assertNull(TorrentPolicy.newRecord("bad", "name", TorrentState.METADATA, 1L))
        val record = TorrentPolicy.newRecord("a1b2c3d4e5f6", "  ", TorrentState.METADATA, 1L)!!
        assertEquals("a1b2c3d4e5f6", record.name)
    }
}

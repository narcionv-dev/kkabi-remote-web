package com.kkabi.remoteweb.torrent

import com.kkabi.remoteweb.relay.CommandName
import com.kkabi.remoteweb.relay.CommandOutcome
import com.kkabi.remoteweb.relay.CommandParser
import com.kkabi.remoteweb.relay.CommandParse
import com.kkabi.remoteweb.relay.Json
import com.kkabi.remoteweb.relay.RelayCommand
import com.kkabi.remoteweb.relay.ResultPayload
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * 중점 검수 항목 검증 — `tasks.json`·로그·알림·결과 JSON에 **원본 마그넷과 트래커 passkey가
 * 절대 노출되지 않는다**.
 */
class TorrentPrivacyTest {

    private val infoHash = "0123456789abcdef0123456789abcdef01234567"
    private val passkey = "SUPERSECRETPASSKEY42"
    private val magnet = "magnet:?xt=urn:btih:$infoHash&dn=ubuntu-24.04.2-desktop-amd64.iso" +
        "&tr=https://private-tracker.example/announce?passkey=$passkey"
    private val torrentUrl = "https://example.com/ubuntu.torrent?passkey=$passkey&token=TOKEN99"

    private val secrets = listOf(infoHash, passkey, "TOKEN99", "private-tracker.example", passkey) + infoHash

    private fun assertNoSecrets(label: String, text: String) {
        for (secret in secrets) {
            assertFalse("$label 에 '$secret'가 남았다: $text", text.contains(secret))
        }
        assertFalse("$label 에 원본 마그넷이 남았다: $text", text.contains(magnet))
        assertFalse("$label 에 원본 URL 쿼리가 남았다: $text", text.contains("?passkey="))
    }

    @Test
    fun `torrent_add 명령의 결과 JSON에 마그넷 원본과 passkey가 없다`() {
        val body = """{"command":{"id":"t1","cmd":"torrent_add","args":{"uri":"$magnet","name":"우분투 24.04"}}}"""
        val parsed = CommandParser.parseEnvelope(body)
        assertTrue(parsed is CommandParse.Ok)
        val command = (parsed as CommandParse.Ok).command
        assertEquals(CommandName.TORRENT_ADD, command.cmd)

        val result = TorrentAddResult(
            id = "a1b2c3d4e5f6",
            duplicate = false,
            state = TorrentState.METADATA,
            name = command.torrentName,
            queued = false,
        )
        val json = ResultPayload.encode(command, CommandOutcome.Success(result.toSafeMap()), at = 1L)
        assertNoSecrets("torrent_add 결과", json)
        assertTrue(json.contains("우분투 24.04"))
        assertTrue(json.contains("\"queued\":false"))
        assertFalse(json.contains("\"uri\""))
    }

    @Test
    fun `torrent_add 결과 이름에 명령 uri를 넣어도 마스킹된다`() {
        val result = TorrentAddResult(
            id = "a1b2c3d4e5f6",
            duplicate = false,
            state = TorrentState.METADATA,
            name = "이름 $magnet",
        )
        val json = Json.stringify(result.toSafeMap())
        assertNoSecrets("이름 마스킹", json)
        assertTrue(json.contains("magnet:?xt=urn:btih:01234567…"))
    }

    @Test
    fun `torrent_status 결과 JSON에 파일 이름·URI·passkey가 없다`() {
        val snapshot = TorrentSnapshot(
            active = 1,
            paused = 0,
            completed = 0,
            error = 0,
            total = 1,
            progress = 0.42,
            downloadRateBps = 1_240_000,
            uploadRateBps = 0,
            wifiOnly = true,
            wifiConnected = true,
            freeSpaceBytes = 18L * 1024 * 1024 * 1024,
            storageLimitBytes = TorrentLimits.TOTAL_LIMIT_BYTES,
            tasks = listOf(
                TorrentTask(
                    id = "a1b2c3d4e5f6",
                    name = "report $magnet",
                    state = TorrentState.DOWNLOADING,
                    progress = 0.42,
                    downloadRateBps = 1_240_000,
                    totalBytes = 100,
                    downloadedBytes = 42,
                    error = "트래커 오류 $torrentUrl tr=https://private-tracker.example/ann?passkey=$passkey",
                ),
            ),
        )
        val json = Json.stringify(snapshot.toStatusMap())
        assertNoSecrets("torrent_status 결과", json)
        // 파일 이름 자체는 결과에 들어가되(정제 후) 마그넷 부분은 마스킹된다.
        @Suppress("UNCHECKED_CAST")
        val tasks = (Json.parse(json) as Map<String, Any?>)["tasks"] as List<Map<String, Any?>>
        val name = tasks[0]["name"] as String
        assertTrue(name.startsWith("report "))
        assertTrue(name.contains("magnet:?xt=urn:btih:01234567…"))
        val error = tasks[0]["error"] as String
        assertFalse(error.contains(passkey))
        // 결과 키는 설계 §7.3 허용 필드뿐이다.
        assertEquals(
            setOf(
                "id", "name", "state", "progress", "downloadRateBps", "uploadRateBps",
                "totalBytes", "downloadedBytes", "paused", "error",
            ),
            tasks[0].keys,
        )
    }

    @Test
    fun `state 요약 맵에는 이름·URI가 없고 오류의 passkey가 마스킹된다`() {
        val summary = TorrentSummary(
            active = 1,
            total = 2,
            progress = 0.42,
            downloadRateBps = 1_240_000,
            uploadRateBps = 0,
            error = "실패 $torrentUrl",
            errorCount = 1,
        )
        val map = summary.toStateMap()
        assertEquals(
            setOf("active", "total", "progress", "downloadRateBps", "uploadRateBps", "error"),
            map.keys,
        )
        val json = Json.stringify(map)
        assertNoSecrets("state torrent 요약", json)
        @Suppress("UNCHECKED_CAST")
        val snapshot = TorrentSnapshot(
            active = 1,
            total = 1,
            error = 1,
            tasks = listOf(
                TorrentTask(
                    id = "a1b2c3d4e5f6",
                    name = "name",
                    state = TorrentState.ERROR,
                    error = "실패 $torrentUrl",
                ),
            ),
        )
        val fromSnapshot = Json.stringify(snapshot.toSummary().toStateMap())
        assertNoSecrets("snapshot summary", fromSnapshot)
    }

    @Test
    fun `tasks_json 직렬화에는 원본 마그넷과 passkey가 없고 허용 키만 있다`() {
        val record = TorrentPolicy.newRecord(
            id = "a1b2c3d4e5f6",
            displayName = "우분투",
            state = TorrentState.PAUSED,
            addedAt = 1_730_000_000_000L,
            pausedByUser = true,
            error = "tracker 실패 https://private-tracker.example/announce?passkey=$passkey",
        )!!
        val json = TorrentPolicy.encodeRecords(listOf(record))
        assertNoSecrets("tasks.json", json)
        @Suppress("UNCHECKED_CAST")
        val rows = Json.parse(json) as List<Map<String, Any?>>
        assertEquals(
            setOf("id", "name", "state", "addedAt", "pausedByUser", "error"),
            rows[0].keys,
        )
        assertEquals("a1b2c3d4e5f6", rows[0]["id"])
        assertEquals("우분투", rows[0]["name"])
        assertFalse((rows[0]["error"] as String).contains(passkey))
        assertFalse((rows[0]["error"] as String).contains("private-tracker.example"))
    }

    @Test
    fun `로그 줄에는 원본 마그넷·트래커 주소·passkey가 없다`() {
        val line = TorrentPolicy.logLine(
            event = "add",
            id = "a1b2c3d4e5f6",
            state = TorrentState.METADATA,
            detail = "uri=$magnet e=$torrentUrl",
        )
        assertNoSecrets("log line", line)
        assertFalse(line.contains("magnet:"))
        assertFalse(line.contains("https://"))
        assertTrue(line.contains("id=a1b2c3d4e5f6"))
    }

    @Test
    fun `알림 요약은 숫자만 담고 원본 URI·파일 이름·passkey를 넣지 않는다`() {
        val line = TorrentPolicy.notificationLine(
            TorrentSummary(active = 1, total = 1, progress = 0.42, downloadRateBps = 1_240_000),
        )!!
        assertFalse(line.contains("passkey"))
        assertFalse(line.contains("magnet"))
        assertFalse(line.contains("ubuntu"))
        assertFalse(line.contains("http"))
        assertEquals("토렌트 1개 · 42% · 1.2 MB/s", line)
    }

    @Test
    fun `결과 본문 어디에도 토큰·Authorization이 없다`() {
        val command = RelayCommand(id = "q1", cmd = CommandName.TORRENT_STATUS)
        val data = TorrentSnapshot(active = 0, total = 0).toStatusMap()
        val json = ResultPayload.encode(command, CommandOutcome.Success(data), at = 1L)
        for (forbidden in listOf("token", "authorization", "bearer", "secret")) {
            assertFalse("$forbidden 가 결과에 남았다: $json", json.lowercase().contains(forbidden))
        }
    }
}

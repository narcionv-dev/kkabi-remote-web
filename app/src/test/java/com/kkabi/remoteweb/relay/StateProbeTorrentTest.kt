package com.kkabi.remoteweb.relay

import com.kkabi.remoteweb.state.RemoteMode
import com.kkabi.remoteweb.state.RemotePowerPlan
import com.kkabi.remoteweb.torrent.TorrentSummary
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class StateProbeTorrentTest {

    private val device = RemotePowerPlan.statusData(
        serviceRunning = true,
        screenAwake = false,
        mode = RemoteMode.STANDBY,
        activityVisible = false,
    )

    private val summary = TorrentSummary(
        active = 1,
        total = 2,
        progress = 0.42,
        downloadRateBps = 1_240_000,
        uploadRateBps = 0,
        error = null,
    )

    @Test
    fun `state 병합에 torrent 요약 6개 키가 들어간다`() {
        val merged = StateProbe.merge(
            page = mapOf("url" to "https://a.example/", "title" to "t"),
            fallbackUrl = "",
            fallbackTitle = "",
            device = device,
            torrent = summary.toStateMap(),
        )
        @Suppress("UNCHECKED_CAST")
        val torrent = merged["torrent"] as Map<String, Any?>
        assertEquals(
            setOf("active", "total", "progress", "downloadRateBps", "uploadRateBps", "error"),
            torrent.keys,
        )
        assertEquals(1, torrent["active"])
        assertEquals(2, torrent["total"])
        assertEquals(0.42, (torrent["progress"] as Number).toDouble(), 0.0)
        assertEquals(1_240_000L, torrent["downloadRateBps"])
        assertEquals(0L, torrent["uploadRateBps"])
        assertNull(torrent["error"])
        // 기존 필드는 그대로 남는다.
        assertEquals("https://a.example/", merged["url"])
        assertEquals(true, merged["serviceRunning"])
    }

    @Test
    fun `기기 상태에 torrent가 있으면 그것을 쓰고 없으면 0 요약을 넣는다`() {
        val withDeviceTorrent = RemotePowerPlan.statusData(
            serviceRunning = true,
            screenAwake = true,
            mode = RemoteMode.ACTIVE,
            activityVisible = true,
            torrent = summary,
        )
        val merged = StateProbe.merge(null, "https://b.example/", "제목", withDeviceTorrent)
        @Suppress("UNCHECKED_CAST")
        val torrent = merged["torrent"] as Map<String, Any?>
        assertEquals(1, torrent["active"])
        assertEquals(2, torrent["total"])

        val empty = StateProbe.merge(null, "", "", device)
        @Suppress("UNCHECKED_CAST")
        val zero = empty["torrent"] as Map<String, Any?>
        assertEquals(0, zero["active"])
        assertEquals(0, zero["total"])
        assertEquals(0.0, (zero["progress"] as Number).toDouble(), 0.0)
        assertEquals(0L, zero["downloadRateBps"])
        assertEquals(0L, zero["uploadRateBps"])
        assertNull(zero["error"])
        assertEquals(
            setOf("active", "total", "progress", "downloadRateBps", "uploadRateBps", "error"),
            zero.keys,
        )
    }

    @Test
    fun `torrent 맵에 섞인 파일 이름·URI·토큰·passkey는 걸러진다`() {
        val dirty = mapOf(
            "active" to 1,
            "total" to 1,
            "progress" to 0.5,
            "downloadRateBps" to 100,
            "uploadRateBps" to 0,
            "error" to "실패 tr=passkey=SECRET123 magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567&tr=passkey=PW",
            "name" to "ubuntu.iso",
            "uri" to "magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567&tr=passkey=PW",
            "token" to "Bearer abc",
        )
        val merged = StateProbe.merge(null, "", "", device, torrent = dirty)
        @Suppress("UNCHECKED_CAST")
        val torrent = merged["torrent"] as Map<String, Any?>
        assertEquals(
            setOf("active", "total", "progress", "downloadRateBps", "uploadRateBps", "error"),
            torrent.keys,
        )
        val json = Json.stringify(merged)
        for (forbidden in listOf("SECRET123", "passkey=PW", "ubuntu.iso", "0123456789abcdef0123456789abcdef01234567", "Bearer abc")) {
            assertFalse("$forbidden 가 state 응답에 남았다: $json", json.contains(forbidden))
        }
        assertTrue((torrent["error"] as String).isNotBlank())
    }

    @Test
    fun `statusData는 토렌트 요약을 넘겼을 때만 키를 더한다`() {
        assertFalse(device.containsKey("torrent"))
        val withTorrent = RemotePowerPlan.statusData(
            serviceRunning = false,
            screenAwake = false,
            mode = RemoteMode.ACTIVE,
            activityVisible = false,
            torrent = summary,
        )
        assertTrue(withTorrent.containsKey("torrent"))
        @Suppress("UNCHECKED_CAST")
        val torrent = withTorrent["torrent"] as Map<String, Any?>
        assertEquals(1, torrent["active"])
    }
}

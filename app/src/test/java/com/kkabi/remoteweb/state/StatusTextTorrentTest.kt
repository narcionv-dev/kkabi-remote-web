package com.kkabi.remoteweb.state

import com.kkabi.remoteweb.torrent.TorrentSummary
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class StatusTextTorrentTest {

    @Test
    fun `토렌트가 없으면 알림 본문은 기존과 똑같다`() {
        val snapshot = RemoteSnapshot(phase = ServicePhase.RUNNING)
        assertEquals("재생 정보 없음 · 활성", StatusText.notificationBody(snapshot))
        assertEquals("토렌트: 없음", StatusText.torrentLine(snapshot))
    }

    @Test
    fun `활성 토렌트가 있으면 알림에 요약 한 줄을 덧붙인다`() {
        val snapshot = RemoteSnapshot(
            phase = ServicePhase.RUNNING,
            playback = PlaybackStatus(65.0, 600.0, false, 4),
            torrentSummary = TorrentSummary(active = 1, total = 1, progress = 0.42, downloadRateBps = 1_240_000),
        )
        val body = StatusText.notificationBody(snapshot)
        assertEquals("재생 중 · 01:05 / 10:00 · 활성\n토렌트 1개 · 42% · 1.2 MB/s", body)
    }

    @Test
    fun `일시정지·완료만 있으면 알림에는 토렌트 줄을 넣지 않는다`() {
        val snapshot = RemoteSnapshot(
            phase = ServicePhase.RUNNING,
            torrentSummary = TorrentSummary(active = 0, total = 2, progress = 1.0),
        )
        assertEquals("재생 정보 없음 · 활성", StatusText.notificationBody(snapshot))
    }

    @Test
    fun `알림과 상세 줄에는 파일 이름·URI·토큰·passkey가 없다`() {
        val snapshot = RemoteSnapshot(
            phase = ServicePhase.RUNNING,
            url = "https://vod.optic.or.kr/play?token=TOPSECRET",
            title = "ubuntu-24.04.2-desktop-amd64.iso",
            relayUrl = "https://relay.example.workers.dev",
            relayConfigured = true,
            torrentSummary = TorrentSummary(
                active = 1,
                total = 2,
                progress = 0.42,
                downloadRateBps = 1_240_000,
                error = "실패 magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567&tr=passkey=SECRET123",
                errorCount = 0,
            ),
        )
        val body = StatusText.notificationBody(snapshot)
        val line = StatusText.torrentLine(snapshot)
        for (text in listOf(body, line)) {
            for (forbidden in listOf(
                "TOPSECRET",
                "SECRET123",
                "passkey",
                "magnet:",
                "ubuntu-24.04",
                "vod.optic.or.kr",
                "workers.dev",
                "token",
            )) {
                assertFalse("$forbidden 가 남았다: $text", text.contains(forbidden))
            }
        }
        assertEquals("토렌트: 1개 받는 중 · 42% · 1.2 MB/s · 오류 1개", line)
    }

    @Test
    fun `상세 줄은 활성·완료·오류를 구분한다`() {
        assertEquals(
            "토렌트: 1개 받는 중 · 42% · 1.2 MB/s",
            StatusText.torrentLine(
                RemoteSnapshot(torrentSummary = TorrentSummary(active = 1, total = 1, progress = 0.42, downloadRateBps = 1_240_000)),
            ),
        )
        assertEquals(
            "토렌트: 완료 1개",
            StatusText.torrentLine(
                RemoteSnapshot(torrentSummary = TorrentSummary(active = 0, total = 1, progress = 1.0)),
            ),
        )
        assertEquals(
            "토렌트: 1개 오류 · 저장소 여유 공간 부족",
            StatusText.torrentLine(
                RemoteSnapshot(
                    torrentSummary = TorrentSummary(
                        active = 0,
                        total = 1,
                        progress = 0.1,
                        error = "저장소 여유 공간 부족",
                        errorCount = 1,
                    ),
                ),
            ),
        )
    }

    @Test
    fun `알림 본문은 폴링 줄 다음에 토렌트 줄을 붙인다`() {
        val snapshot = RemoteSnapshot(
            phase = ServicePhase.RUNNING,
            poll = PollReport(phase = PollPhase.IDLE, lastPollAtMillis = 1_700_000_000_000L, nextDelayMillis = 3_000L),
            torrentSummary = TorrentSummary(active = 1, total = 1, progress = 0.42, downloadRateBps = 1_240_000),
        )
        val lines = StatusText.notificationBody(snapshot).split("\n")
        assertEquals(3, lines.size)
        assertTrue(lines[0].startsWith("재생 정보 없음 · 활성"))
        assertTrue(lines[1].startsWith("폴링 정상 · 최근 "))
        assertEquals("토렌트 1개 · 42% · 1.2 MB/s", lines[2])
    }
}

package com.kkabi.remoteweb.torrent

import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Test

/**
 * PR B에서 더한 순수 정책 — 마그넷 작업 id 계산(v1 우선), 재시작 복구 상태, 작업 폴더 삭제.
 */
class TorrentRecoveryPolicyTest {

    private val v1Hex = "0123456789abcdef0123456789abcdef01234567"
    private val v2Hex = "ab".repeat(32)

    @Test
    fun `마그넷 작업 id는 정보 해시 앞 12자리다`() {
        assertEquals("0123456789ab", TorrentPolicy.taskIdForMagnet("magnet:?xt=urn:btih:$v1Hex"))
        assertEquals("abababababab", TorrentPolicy.taskIdForMagnet("magnet:?xt=urn:btmh:1220$v2Hex"))
        assertNull(TorrentPolicy.taskIdForMagnet("https://example.com/a.torrent"))
        assertNull(TorrentPolicy.taskIdForMagnet("magnet:?dn=no-hash"))
        assertNull(TorrentPolicy.taskIdFromHashHex("xyz"))
        assertNull(TorrentPolicy.taskIdFromHashHex("abc"))
    }

    @Test
    fun `마그넷에 v1과 v2가 함께 있으면 v1을 우선한다`() {
        val hybrid = "magnet:?xt=urn:btmh:1220$v2Hex&xt=urn:btih:$v1Hex"
        assertEquals("0123456789ab", TorrentPolicy.taskIdForMagnet(hybrid))
        val hybridBase32 = "magnet:?xt=urn:btih:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA&xt=urn:btmh:1220$v2Hex"
        assertEquals("000000000000", TorrentPolicy.taskIdForMagnet(hybridBase32))
    }

    @Test
    fun `재시작 복구는 진행 중 작업만 interrupted로 바꾼다`() {
        assertEquals(TorrentState.INTERRUPTED, TorrentPolicy.recoveredState(TorrentState.METADATA))
        assertEquals(TorrentState.INTERRUPTED, TorrentPolicy.recoveredState(TorrentState.DOWNLOADING))
        assertEquals(TorrentState.INTERRUPTED, TorrentPolicy.recoveredState(TorrentState.QUEUED))
        assertEquals(TorrentState.INTERRUPTED, TorrentPolicy.recoveredState(TorrentState.INTERRUPTED))
        assertEquals(TorrentState.COMPLETED, TorrentPolicy.recoveredState(TorrentState.COMPLETED))
        assertEquals(TorrentState.PAUSED, TorrentPolicy.recoveredState(TorrentState.PAUSED))
        assertEquals(TorrentState.ERROR, TorrentPolicy.recoveredState(TorrentState.ERROR))
    }

    @Test
    fun `자동 일시정지 오류 문구는 설계와 같다`() {
        assertEquals("Wi‑Fi 끊김으로 일시정지", TorrentPolicy.ERROR_WIFI_LOST)
        assertEquals("저장소 여유 공간 부족", TorrentPolicy.ERROR_LOW_SPACE)
    }
}

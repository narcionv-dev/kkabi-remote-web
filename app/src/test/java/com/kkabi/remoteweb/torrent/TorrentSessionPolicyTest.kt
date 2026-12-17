package com.kkabi.remoteweb.torrent

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

/** 세션 설정(설계 §6.5·§8)이 확정 기본값 그대로인지 확인한다. */
class TorrentSessionPolicyTest {

    private val policy = TorrentSessionPolicy.DEFAULT

    @Test
    fun `시딩 기본 끔과 업로드 상한 16KiB를 지킨다`() {
        assertFalse(policy.seedingOnFinish)
        assertEquals(16 * 1024, policy.uploadLimitBps)
        assertEquals(TorrentLimits.UPLOAD_LIMIT_BPS, policy.uploadLimitBps)
        assertEquals(TorrentLimits.SEEDING_ENABLED_DEFAULT, policy.seedingOnFinish)
    }

    @Test
    fun `UPnP NAT-PMP LSD는 끄고 DHT는 켠다`() {
        assertFalse(policy.upnpEnabled)
        assertFalse(policy.natpmpEnabled)
        assertFalse(policy.lsdEnabled)
        assertTrue(policy.dhtEnabled)
    }

    @Test
    fun `리슨 포트는 임시 포트로 두고 활성 다운로드는 최대 3개다`() {
        assertEquals("0.0.0.0:0", policy.listenInterfaces)
        assertEquals(3, policy.activeDownloads)
        assertEquals(TorrentLimits.MAX_ACTIVE_TASKS, policy.activeDownloads)
    }

    @Test
    fun `받은 파일을 열거나 실행하지 않는다`() {
        assertFalse(policy.opensDownloadedFiles)
    }
}

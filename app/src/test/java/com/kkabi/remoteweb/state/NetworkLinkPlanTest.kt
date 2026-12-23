package com.kkabi.remoteweb.state

import org.junit.Assert.assertEquals
import org.junit.Test

class NetworkLinkPlanTest {

    @Test
    fun `Wi-Fi와 모바일과 오프라인을 구분한다`() {
        assertEquals(NetworkLink.WIFI, NetworkLinkPlan.classify(connected = true, wifi = true, cellular = false))
        assertEquals(NetworkLink.CELLULAR, NetworkLinkPlan.classify(connected = true, wifi = false, cellular = true))
        assertEquals(NetworkLink.OFFLINE, NetworkLinkPlan.classify(connected = false, wifi = false, cellular = false))
    }

    @Test
    fun `Wi-Fi와 모바일이 함께 보이면 Wi-Fi를 고른다`() {
        assertEquals(NetworkLink.WIFI, NetworkLinkPlan.classify(connected = true, wifi = true, cellular = true))
    }

    @Test
    fun `둘 다 아니어도 연결돼 있으면 유선 연결`() {
        assertEquals(NetworkLink.OTHER, NetworkLinkPlan.classify(connected = true, wifi = false, cellular = false))
    }

    @Test
    fun `칩 문구와 색조`() {
        assertEquals("Wi-Fi", NetworkLink.WIFI.label)
        assertEquals("모바일", NetworkLink.CELLULAR.label)
        assertEquals("오프라인", NetworkLink.OFFLINE.label)
        assertEquals(ChipTone.OK, NetworkLink.WIFI.tone)
        assertEquals(ChipTone.WARN, NetworkLink.OFFLINE.tone)
        assertEquals(ChipTone.INFO, NetworkLink.CELLULAR.tone)
    }
}

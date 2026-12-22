package com.kkabi.remoteweb.state

import org.junit.Assert.assertEquals
import org.junit.Test

class DeviceTelemetryTest {

    @Test
    fun `Traffic — 세션·오늘 RX TX 를 기준선 차이로 계산하고 음수는 0`() {
        val snap = TrafficPolicy.snapshot(
            totalRx = 5_000L, totalTx = 2_000L,
            sessionBaseRx = 1_000L, sessionBaseTx = 500L,
            todayBaseRx = 4_000L, todayBaseTx = 1_800L,
        )
        assertEquals(4_000L, snap.sessionRxBytes)
        assertEquals(1_500L, snap.sessionTxBytes)
        assertEquals(1_000L, snap.todayRxBytes)
        assertEquals(200L, snap.todayTxBytes)
        assertEquals(
            setOf("sessionRx", "sessionTx", "todayRx", "todayTx"),
            snap.toStateMap().keys,
        )
        // 재부팅 등으로 누적값이 기준선보다 작으면 0(음수 금지)
        assertEquals(0L, TrafficPolicy.delta(100L, 5_000L))
        assertEquals(0L, TrafficPolicy.delta(-1L, 100L))
        // 날짜가 바뀌면 기준선 재설정
        assertEquals(Pair(5_000L, 2_000L), TrafficPolicy.todayBaseline("2026-12-22", "2026-12-21", 5_000L, 2_000L))
        assertEquals(null, TrafficPolicy.todayBaseline("2026-12-22", "2026-12-22", 5_000L, 2_000L))
    }

    @Test
    fun `PowerGuard — 배터리·충전·발열 참고 등급만 계산한다`() {
        val ok = PowerGuardPolicy.evaluate(PowerSample(80, charging = false, thermalStatus = PowerGuardPolicy.THERMAL_NONE))
        assertEquals("OK", ok["level"])
        assertEquals("NONE", ok["thermal"])
        assertEquals(80, ok["batteryPercent"])
        assertEquals(false, ok["charging"])

        val lowBattery = PowerGuardPolicy.evaluate(PowerSample(15, charging = false, thermalStatus = 0))
        assertEquals("WARN", lowBattery["level"])
        val chargingLow = PowerGuardPolicy.evaluate(PowerSample(5, charging = true, thermalStatus = 0))
        assertEquals("OK", chargingLow["level"])
        val hot = PowerGuardPolicy.evaluate(PowerSample(80, charging = true, thermalStatus = PowerGuardPolicy.THERMAL_SEVERE))
        assertEquals("CRITICAL", hot["level"])
        assertEquals("SEVERE", hot["thermal"])
        val warm = PowerGuardPolicy.evaluate(PowerSample(80, charging = true, thermalStatus = PowerGuardPolicy.THERMAL_MODERATE))
        assertEquals("WARN", warm["level"])
    }
}

package com.kkabi.remoteweb.state

import org.junit.Assert.assertEquals
import org.junit.Assert.assertNotEquals
import org.junit.Test

class StatusBadgePlanTest {

    @Test
    fun `멈춘 서비스는 중지 배지`() {
        assertEquals(
            StatusBadge.STOPPED,
            StatusBadgePlan.badge(ServicePhase.IDLE, relayConfigured = true, standby = false, pollPhase = PollPhase.IDLE),
        )
        assertEquals(
            StatusBadge.STOPPED,
            StatusBadgePlan.badge(ServicePhase.STOPPING, relayConfigured = true, standby = false, pollPhase = PollPhase.IDLE),
        )
    }

    @Test
    fun `시작 중에는 시작 중 배지`() {
        assertEquals(
            StatusBadge.STARTING,
            StatusBadgePlan.badge(ServicePhase.STARTING, relayConfigured = true, standby = false, pollPhase = null),
        )
    }

    @Test
    fun `실행 중이라도 릴레이가 없으면 연결 대기`() {
        val badge = StatusBadgePlan.badge(
            ServicePhase.RUNNING,
            relayConfigured = false,
            standby = false,
            pollPhase = PollPhase.NOT_CONFIGURED,
        )
        assertEquals(StatusBadge.WAITING, badge)
        assertEquals("연결 대기", badge.label)
    }

    @Test
    fun `저전력 대기는 절전 배지`() {
        assertEquals(
            StatusBadge.STANDBY,
            StatusBadgePlan.badge(ServicePhase.RUNNING, relayConfigured = true, standby = true, pollPhase = PollPhase.IDLE),
        )
    }

    @Test
    fun `폴링 오류는 연결 오류 배지`() {
        assertEquals(
            StatusBadge.ERROR,
            StatusBadgePlan.badge(ServicePhase.RUNNING, relayConfigured = true, standby = false, pollPhase = PollPhase.ERROR),
        )
    }

    @Test
    fun `앱 화면에서 일시정지하면 일시정지 배지`() {
        val badge = StatusBadgePlan.badge(
            ServicePhase.RUNNING,
            relayConfigured = true,
            standby = false,
            pollPhase = PollPhase.ERROR,
            paused = true,
        )
        assertEquals(StatusBadge.PAUSED, badge)
        assertEquals("일시정지", badge.label)
        assertEquals(BadgeTone.PAUSED, badge.tone)
    }

    @Test
    fun `멈춘 서비스는 일시정지보다 중지 배지가 먼저다`() {
        assertEquals(
            StatusBadge.STOPPED,
            StatusBadgePlan.badge(ServicePhase.IDLE, relayConfigured = true, standby = false, pollPhase = null, paused = true),
        )
    }

    @Test
    fun `스냅샷의 paused 값을 그대로 쓴다`() {
        val snapshot = RemoteSnapshot(
            phase = ServicePhase.RUNNING,
            relayConfigured = true,
            paused = true,
        )
        assertEquals(StatusBadge.PAUSED, StatusBadgePlan.badge(snapshot))
    }

    @Test
    fun `정상 폴링은 실행 중 배지`() {
        assertEquals(
            StatusBadge.RUNNING,
            StatusBadgePlan.badge(ServicePhase.RUNNING, relayConfigured = true, standby = false, pollPhase = PollPhase.IDLE),
        )
        // 폴링 기록이 아직 없어도(막 시작) 실행 중으로 본다.
        assertEquals(
            StatusBadge.RUNNING,
            StatusBadgePlan.badge(ServicePhase.RUNNING, relayConfigured = true, standby = false, pollPhase = null),
        )
    }

    @Test
    fun `절전 중 오류보다 모드를 먼저 알린다`() {
        assertEquals(
            StatusBadge.STANDBY,
            StatusBadgePlan.badge(ServicePhase.RUNNING, relayConfigured = true, standby = true, pollPhase = PollPhase.ERROR),
        )
    }

    @Test
    fun `스냅샷에서 그대로 배지를 고른다`() {
        val running = RemoteSnapshot(
            phase = ServicePhase.RUNNING,
            relayConfigured = true,
            poll = PollReport(phase = PollPhase.IDLE),
        )
        assertEquals(StatusBadge.RUNNING, StatusBadgePlan.badge(running))
        assertEquals(StatusBadge.STOPPED, StatusBadgePlan.badge(RemoteSnapshot()))
        assertEquals(
            StatusBadge.STANDBY,
            StatusBadgePlan.badge(running.copy(mode = RemoteMode.STANDBY)),
        )
    }

    @Test
    fun `배지마다 색조가 정해져 있다`() {
        assertNotEquals(StatusBadge.RUNNING.tone, StatusBadge.ERROR.tone)
        assertEquals(BadgeTone.IDLE, StatusBadge.STOPPED.tone)
        assertEquals(BadgeTone.WAITING, StatusBadge.WAITING.tone)
        assertEquals(BadgeTone.RUNNING, StatusBadge.RUNNING.tone)
        assertEquals(BadgeTone.STANDBY, StatusBadge.STANDBY.tone)
        assertEquals(BadgeTone.ERROR, StatusBadge.ERROR.tone)
    }
}

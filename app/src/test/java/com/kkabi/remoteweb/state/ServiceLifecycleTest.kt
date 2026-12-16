package com.kkabi.remoteweb.state

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class ServiceLifecycleTest {

    @Test
    fun `시작에서 실행까지 단계가 올라간다`() {
        val lifecycle = ServiceLifecycle()
        assertEquals(ServicePhase.STARTING, lifecycle.startRequested())
        assertEquals(ServicePhase.RUNNING, lifecycle.foregroundStarted())
    }

    @Test
    fun `이미 실행 중이면 startRequested가 단계를 되돌리지 않는다`() {
        val lifecycle = ServiceLifecycle()
        lifecycle.startRequested()
        lifecycle.foregroundStarted()
        assertEquals(ServicePhase.RUNNING, lifecycle.startRequested())
    }

    @Test
    fun `정리는 한 번만 수행한다`() {
        val lifecycle = ServiceLifecycle()
        lifecycle.startRequested()
        lifecycle.foregroundStarted()

        assertTrue(lifecycle.stopRequested())
        assertFalse(lifecycle.stopRequested())
        assertFalse(lifecycle.destroyed())
    }

    @Test
    fun `중지 요청 없이 onDestroy만 와도 정리한다`() {
        val lifecycle = ServiceLifecycle()
        lifecycle.startRequested()
        lifecycle.foregroundStarted()
        assertTrue(lifecycle.destroyed())
        assertFalse(lifecycle.destroyed())
        assertEquals(ServicePhase.IDLE, lifecycle.phase)
    }

    @Test
    fun `아무 것도 시작하지 않았으면 정리하지 않는다`() {
        val lifecycle = ServiceLifecycle()
        assertFalse(lifecycle.stopRequested())
        assertFalse(lifecycle.destroyed())
    }

    @Test
    fun `정리 뒤 다시 시작하면 새 세션으로 정리할 수 있다`() {
        val lifecycle = ServiceLifecycle()
        lifecycle.startRequested()
        lifecycle.foregroundStarted()
        assertTrue(lifecycle.stopRequested())
        assertEquals(ServicePhase.STARTING, lifecycle.startRequested())
        lifecycle.foregroundStarted()
        assertTrue(lifecycle.stopRequested())
    }
}

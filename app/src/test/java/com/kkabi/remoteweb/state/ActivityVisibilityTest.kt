package com.kkabi.remoteweb.state

import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class ActivityVisibilityTest {

    @Test
    fun `처음에는 보이지 않는 상태다`() {
        ActivityVisibility.reset()
        assertFalse(ActivityVisibility.visible)
    }

    @Test
    fun `onStart와 onStop이 상태를 바꾼다`() {
        ActivityVisibility.reset()
        ActivityVisibility.onActivityStarted()
        assertTrue(ActivityVisibility.visible)
        ActivityVisibility.onActivityStopped()
        assertFalse(ActivityVisibility.visible)
    }

    @Test
    fun `reset은 다시 숨김으로 되돌린다`() {
        ActivityVisibility.onActivityStarted()
        ActivityVisibility.reset()
        assertFalse(ActivityVisibility.visible)
    }
}

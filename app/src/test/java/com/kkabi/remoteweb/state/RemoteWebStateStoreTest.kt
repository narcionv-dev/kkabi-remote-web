package com.kkabi.remoteweb.state

import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test

class RemoteWebStateStoreTest {

    @Test
    fun `갱신하면 리스너가 새 스냅샷을 받는다`() {
        val store = RemoteWebStateStore()
        val seen = mutableListOf<RemoteSnapshot>()
        store.addListener { seen.add(it) }

        store.update(nowMillis = 100L) { it.copy(url = "https://a.test/") }

        assertEquals(2, seen.size) // 등록 직후 현재 값 1회 + 갱신 1회
        assertEquals("https://a.test/", seen.last().url)
        assertEquals(100L, seen.last().updatedAtMillis)
    }

    @Test
    fun `리스너를 풀면 더 이상 받지 않는다`() {
        val store = RemoteWebStateStore()
        var count = 0
        val listener: (RemoteSnapshot) -> Unit = { count++ }
        store.addListener(listener)
        store.removeListener(listener)
        store.update { it.copy(url = "https://b.test/") }
        assertEquals(1, count)
    }

    @Test
    fun `running은 STARTING과 RUNNING에서만 참이다`() {
        assertTrue(RemoteSnapshot(phase = ServicePhase.STARTING).running)
        assertTrue(RemoteSnapshot(phase = ServicePhase.RUNNING).running)
        assertEquals(false, RemoteSnapshot(phase = ServicePhase.STOPPING).running)
        assertEquals(false, RemoteSnapshot().running)
    }

    @Test
    fun `콜백 안에서 리스너를 풀어도 안전하다`() {
        val store = RemoteWebStateStore()
        lateinit var listener: (RemoteSnapshot) -> Unit
        var count = 0
        listener = {
            count++
            if (count == 2) store.removeListener(listener) // 첫 갱신에서 스스로 해제
        }
        store.addListener(listener)
        store.update { it.copy(url = "https://c.test/") }
        store.update { it.copy(url = "https://d.test/") }
        assertEquals(2, count) // 등록 직후 1회 + 첫 갱신 1회, 두 번째 갱신은 받지 않는다
    }

    @Test
    fun `lastCommand가 바뀌면 그 시각을 남긴다`() {
        val store = RemoteWebStateStore()
        store.update(nowMillis = 100L) { it.copy(lastCommand = "페이지 열림") }
        assertEquals(100L, store.snapshot().lastCommandAtMillis)

        // 문구가 그대로면 시각도 그대로다(폴링 주기마다 도는 갱신에서 시각이 밀리지 않게).
        store.update(nowMillis = 5_000L) { it.copy(url = "https://a.test/") }
        assertEquals(100L, store.snapshot().lastCommandAtMillis)

        store.update(nowMillis = 9_000L) { it.copy(lastCommand = "원격 깨우기") }
        assertEquals(9_000L, store.snapshot().lastCommandAtMillis)
    }

    @Test
    fun `reset은 마지막 명령 시각을 남긴다`() {
        val store = RemoteWebStateStore()
        store.update(nowMillis = 700L) { it.copy(phase = ServicePhase.RUNNING, lastCommand = "페이지 열림") }
        store.reset()
        assertEquals(700L, store.snapshot().lastCommandAtMillis)
    }

    @Test
    fun `reset은 표시 상태를 지우고 UA 설정은 남긴다`() {
        val store = RemoteWebStateStore()
        store.update {
            it.copy(
                phase = ServicePhase.RUNNING,
                url = "https://a.test/",
                uaMode = UserAgentMode.MOBILE,
                lightMode = true,
            )
        }
        store.reset()
        val snapshot = store.snapshot()
        assertEquals(ServicePhase.IDLE, snapshot.phase)
        assertEquals("", snapshot.url)
        assertEquals(UserAgentMode.MOBILE, snapshot.uaMode)
        assertEquals(true, snapshot.lightMode)
    }
}

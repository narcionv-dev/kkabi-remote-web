package com.kkabi.remoteweb.torrent

import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Test
import java.io.File
import java.nio.file.Files
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicInteger

/**
 * 서비스 cleanup이 메인 스레드에서 TorrentManager.stop()을 동기 대기하지 않도록
 * [TorrentStopDispatcher]가 백그라운드에서 한 번만 정지를 실행하는지 확인한다.
 */
class TorrentStopDispatcherTest {

    private lateinit var tempRoot: File
    private lateinit var engine: FakeTorrentEngine
    private lateinit var manager: TorrentManager

    @Before
    fun setUp() {
        tempRoot = Files.createTempDirectory("torrent-stop-dispatcher-test").toFile()
        val meta = File(tempRoot, "files/torrents")
        val downloads = File(tempRoot, "external/torrents").also { it.mkdirs() }
        val store = TorrentStore(metaDir = meta, downloadRoot = downloads)
        engine = FakeTorrentEngine()
        manager = TorrentManager(engine, store, TestScheduler(), FakeTorrentEnvironment())
    }

    @After
    fun tearDown() {
        tempRoot.deleteRecursively()
    }

    @Test
    fun `dispatch는 호출 스레드를 막지 않고 백그라운드에서 stop을 한 번만 실행한다`() {
        engine.stopEntered = CountDownLatch(1)
        engine.stopBlockLatch = CountDownLatch(1)
        engine.stopReturned = CountDownLatch(1)
        val dispatcher = TorrentStopDispatcher()

        val start = System.nanoTime()
        dispatcher.dispatch(manager)
        val elapsedMs = (System.nanoTime() - start) / 1_000_000
        assertTrue("dispatch가 호출 스레드를 막았다: ${elapsedMs}ms", elapsedMs < 500)

        assertTrue("백그라운드에서 엔진 stop이 시작돼야 한다", engine.stopEntered!!.await(2, TimeUnit.SECONDS))
        // 두 번째 요청은 무시된다.
        dispatcher.dispatch(manager)
        engine.stopBlockLatch!!.countDown()
        assertTrue(engine.stopReturned!!.await(2, TimeUnit.SECONDS))
        Thread.sleep(50)
        assertEquals(1, engine.stopCount)
        assertEquals(1, engine.callLog.count { it == "stop" })
    }

    @Test
    fun `관리자가 null이면 아무것도 실행하지 않는다`() {
        val launches = AtomicInteger(0)
        val dispatcher = TorrentStopDispatcher { launches.incrementAndGet() }
        dispatcher.dispatch(null)
        assertEquals(0, launches.get())
    }
}

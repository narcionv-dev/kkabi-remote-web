package com.kkabi.remoteweb.torrent

import org.junit.After
import org.junit.Assert.assertArrayEquals
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Test
import java.io.File
import java.nio.file.Files
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean

/**
 * PR #9 검수 차단 결함(fastresume 미저장) 회귀 검증 —
 * stop 중에도 SAVE_RESUME_DATA 알림을 받아 파일로 저장하고, 저장 완료까지 기다린 뒤에만
 * 알림 수신을 닫는지 확인한다.
 */
class TorrentEngineLifecycleTest {

    private val id = "0123456789ab"
    private val id2 = "abcdef123456"

    private lateinit var tempRoot: File
    private lateinit var sessionDir: File

    @Before
    fun setUp() {
        tempRoot = Files.createTempDirectory("torrent-lifecycle-test").toFile()
        sessionDir = File(tempRoot, "session")
    }

    @After
    fun tearDown() {
        tempRoot.deleteRecursively()
    }

    @Test
    fun `stop이 시작되면 새 명령은 거부하지만 SAVE_RESUME_DATA 알림은 계속 받는다`() {
        val lifecycle = TorrentEngineLifecycle()
        assertEquals(TorrentEngineLifecycle.Phase.ACTIVE, lifecycle.phase)
        assertTrue(lifecycle.acceptsCommands)
        assertTrue(lifecycle.acceptsAlerts)

        assertTrue(lifecycle.beginStop())
        assertEquals(TorrentEngineLifecycle.Phase.STOPPING, lifecycle.phase)
        assertFalse("정지 시작 뒤 새 명령은 받지 않는다", lifecycle.acceptsCommands)
        assertTrue("정지 플러시 구간에는 알림을 받는다", lifecycle.acceptsAlerts)

        // 두 번째 stop은 무동작(idempotent).
        assertFalse(lifecycle.beginStop())

        lifecycle.finishStop()
        assertEquals(TorrentEngineLifecycle.Phase.STOPPED, lifecycle.phase)
        assertFalse(lifecycle.acceptsCommands)
        assertFalse(lifecycle.acceptsAlerts)
    }

    @Test
    fun `정지 중 도착한 SAVE_RESUME_DATA 알림은 fastresume 파일로 저장되고 완료를 깨운다`() {
        val lifecycle = TorrentEngineLifecycle()
        // 이전 리줌 파일이 있어도 새 내용으로 교체돼야 한다.
        sessionDir.mkdirs()
        File(sessionDir, "$id.fastresume").writeBytes(byteArrayOf(9, 9))

        lifecycle.expectSave(id)
        assertTrue(lifecycle.beginStop())
        assertTrue(lifecycle.acceptsAlerts)

        val done = CountDownLatch(1)
        val allSaved = AtomicBoolean(false)
        val waiter = Thread {
            allSaved.set(lifecycle.awaitPendingSaves(2_000))
            done.countDown()
        }
        waiter.start()
        assertFalse("알림이 오기 전에는 기다려야 한다", done.await(100, TimeUnit.MILLISECONDS))

        val payload = byteArrayOf(1, 2, 3, 4, 5, 6)
        lifecycle.onSaveResumeData(sessionDir, id, payload)

        assertTrue("저장 완료 알림 뒤 대기가 풀려야 한다", done.await(1_000, TimeUnit.MILLISECONDS))
        assertTrue(allSaved.get())
        val file = File(sessionDir, "$id.fastresume")
        assertTrue(file.isFile)
        assertArrayEquals(payload, file.readBytes())
        assertFalse("임시 파일이 남지 않는다", File(sessionDir, "$id.fastresume.tmp").exists())
    }

    @Test
    fun `여러 작업의 저장 알림을 모두 기다렸다가 세션을 닫는다`() {
        val lifecycle = TorrentEngineLifecycle()
        lifecycle.expectSave(id)
        lifecycle.expectSave(id2)
        assertTrue(lifecycle.beginStop())

        lifecycle.onSaveResumeData(sessionDir, id, byteArrayOf(1))

        val done = CountDownLatch(1)
        val allSaved = AtomicBoolean(false)
        val waiter = Thread {
            allSaved.set(lifecycle.awaitPendingSaves(2_000))
            done.countDown()
        }
        waiter.start()
        assertFalse("한 작업만 끝났으면 아직 기다린다", done.await(100, TimeUnit.MILLISECONDS))

        lifecycle.onSaveResumeData(sessionDir, id2, byteArrayOf(2))
        assertTrue(done.await(1_000, TimeUnit.MILLISECONDS))
        assertTrue(allSaved.get())
        assertArrayEquals(byteArrayOf(1), File(sessionDir, "$id.fastresume").readBytes())
        assertArrayEquals(byteArrayOf(2), File(sessionDir, "$id2.fastresume").readBytes())
    }

    @Test
    fun `저장 알림이 끝내 오지 않으면 타임아웃 가드로 정리를 계속한다`() {
        val lifecycle = TorrentEngineLifecycle()
        lifecycle.expectSave(id)
        lifecycle.beginStop()
        val started = System.nanoTime()
        val saved = lifecycle.awaitPendingSaves(150)
        val elapsedMs = (System.nanoTime() - started) / 1_000_000
        assertFalse(saved)
        assertTrue("타임아웃만큼만 기다린다: ${elapsedMs}ms", elapsedMs >= 100)
        assertTrue("타임아웃 뒤 오래 붙잡지 않는다: ${elapsedMs}ms", elapsedMs < 2_000)
    }

    @Test
    fun `빈 데이터나 잘못된 id는 fastresume 파일로 쓰지 않는다`() {
        val lifecycle = TorrentEngineLifecycle()
        lifecycle.expectSave(id)
        lifecycle.onSaveResumeData(sessionDir, id, ByteArray(0))
        assertTrue(lifecycle.awaitPendingSaves(200))
        assertFalse(File(sessionDir, "$id.fastresume").exists())

        lifecycle.expectSave(id2)
        lifecycle.onSaveResumeData(sessionDir, id2, null)
        assertTrue(lifecycle.awaitPendingSaves(200))
        assertFalse(File(sessionDir, "$id2.fastresume").exists())

        // 경로 탈출 시도 id는 거부한다.
        lifecycle.onSaveResumeData(sessionDir, "../escape", byteArrayOf(1, 2, 3))
        assertFalse(File(tempRoot, "escape.fastresume").exists())
        assertFalse(File(sessionDir, "../escape.fastresume").exists())
    }
}

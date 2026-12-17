package com.kkabi.remoteweb.torrent

import org.junit.After
import org.junit.Assert.assertArrayEquals
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Test
import java.io.File
import java.nio.file.Files

/**
 * `TorrentStore` 검증 — `tasks.json` 원자적 저장/복원, 깨진 파일 처리, 리줌 파일, 작업 폴더 삭제의
 * 경로 탈출 차단(canonical·심볼릭 링크)을 확인한다.
 */
class TorrentStoreTest {

    private lateinit var root: File
    private lateinit var store: TorrentStore

    @Before
    fun setUp() {
        root = Files.createTempDirectory("torrent-store-test").toFile()
        store = TorrentStore(
            metaDir = File(root, "files/torrents"),
            downloadRoot = File(root, "external/torrents").also { it.mkdirs() },
        )
    }

    @After
    fun tearDown() {
        root.deleteRecursively()
    }

    private fun record(id: String, state: TorrentState = TorrentState.PAUSED) =
        TorrentPolicy.newRecord(id, "우분투 $id", state, 1_730_000_000_000L, pausedByUser = true)!!

    @Test
    fun `tasks_json을 저장하고 그대로 복원한다`() {
        val records = listOf(record("a1b2c3d4e5f6"), record("0f1e2d3c4b5a", TorrentState.COMPLETED))
        assertTrue(store.save(records))
        assertTrue(store.tasksFile.isFile)
        assertFalse(File(store.tasksFile.parentFile, "tasks.json.tmp").exists())

        val loaded = store.load()
        assertEquals(records, loaded)
        assertEquals("external", store.storage)
    }

    @Test
    fun `파일이 없거나 깨졌으면 빈 목록을 돌려준다`() {
        assertTrue(store.load().isEmpty())
        store.metaDir.mkdirs()
        store.tasksFile.writeText("{not json")
        assertTrue(store.load().isEmpty())
        store.tasksFile.writeText("{\"id\":\"a1b2c3d4e5f6\"}")
        assertTrue(store.load().isEmpty())
    }

    @Test
    fun `리줌 데이터를 원자적으로 쓰고 읽고 지운다`() {
        val bytes = byteArrayOf(1, 2, 3, 4, 5)
        assertTrue(store.writeFastResume("a1b2c3d4e5f6", bytes))
        assertArrayEquals(bytes, store.readFastResume("a1b2c3d4e5f6"))
        assertTrue(store.deleteFastResume("a1b2c3d4e5f6"))
        assertNull(store.readFastResume("a1b2c3d4e5f6"))
        assertFalse(store.writeFastResume("../escape", bytes))
    }

    @Test
    fun `작업 폴더는 id 형식만 허용하고 없으면 만든다`() {
        val dir = store.ensureTaskDir("a1b2c3d4e5f6")
        assertTrue(dir!!.isDirectory)
        assertEquals(File(store.downloadRoot, "a1b2c3d4e5f6").canonicalFile, dir.canonicalFile)
        assertNull(store.ensureTaskDir("../escape"))
        assertNull(store.ensureTaskDir("ABCDEF012345"))
        assertNull(store.taskDir("../../etc"))
    }

    @Test
    fun `deleteTaskFiles는 작업 폴더만 지우고 root 밖은 건드리지 않는다`() {
        val outside = File(root, "outside.txt").apply { writeText("keep") }
        val id = "a1b2c3d4e5f6"
        val dir = store.ensureTaskDir(id)!!
        File(dir, "ubuntu.iso").writeText("iso")
        File(dir, "sub").mkdirs()
        File(dir, "sub/readme.txt").writeText("hi")

        assertTrue(store.deleteTaskFiles(id))
        assertFalse(dir.exists())
        assertTrue(outside.exists())

        // 없는 폴더도 true(지울 것이 없음).
        assertTrue(store.deleteTaskFiles(id))
        // 형식이 틀린 id는 거부.
        assertFalse(store.deleteTaskFiles("../escape"))
    }

    @Test
    fun `심볼릭 링크 작업 폴더는 삭제하지 않는다`() {
        val id = "a1b2c3d4e5f6"
        val outsideDir = File(root, "outside-dir").apply { mkdirs() }
        val secret = File(outsideDir, "keep.txt").apply { writeText("keep") }
        try {
            Files.createSymbolicLink(File(store.downloadRoot, id).toPath(), outsideDir.toPath())
        } catch (e: Exception) {
            // 파일 시스템이 심볼릭 링크를 지원하지 않으면 건너뛴다.
            return
        }
        assertFalse(store.deleteTaskFiles(id))
        assertTrue(secret.exists())
    }
}

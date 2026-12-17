package com.kkabi.remoteweb.torrent

import com.kkabi.remoteweb.relay.CommandOutcome
import com.kkabi.remoteweb.relay.Json
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Test
import java.io.File
import java.nio.file.Files

/**
 * `TorrentManager` 검증 — add/status/pause/resume/remove 흐름, 상한·Wi‑Fi 정책, 복구(interrupted),
 * 그리고 중점 검수 항목인 **`stop()` 뒤 엔진 `stop()` 1회·타이머 0·늦은 콜백 0·락 해제 콜백**을 확인한다.
 */
class TorrentManagerTest {

    private val gib = 1024L * 1024 * 1024

    private val magnetHex = "0123456789abcdef0123456789abcdef01234567"
    private val magnetV1 = "magnet:?xt=urn:btih:$magnetHex&dn=ubuntu-24.04.iso"
    private val id1 = magnetHex.take(12) // 0123456789ab

    private val magnetHex2 = "2222222222222222222222222222222222222222"
    private val id2 = magnetHex2.take(12)
    private val magnetHex3 = "3333333333333333333333333333333333333333"
    private val id3 = magnetHex3.take(12)
    private val magnetHex4 = "4444444444444444444444444444444444444444"
    private val id4 = magnetHex4.take(12)
    private val preloadedPausedId = "cccccccccccc"

    private lateinit var tempRoot: File
    private lateinit var store: TorrentStore
    private lateinit var engine: FakeTorrentEngine
    private lateinit var env: FakeTorrentEnvironment
    private lateinit var scheduler: TestScheduler
    private lateinit var manager: TorrentManager

    @Before
    fun setUp() {
        tempRoot = Files.createTempDirectory("torrent-manager-test").toFile()
        store = newStore()
        engine = FakeTorrentEngine()
        env = FakeTorrentEnvironment()
        scheduler = TestScheduler()
        manager = TorrentManager(engine, store, scheduler, env)
    }

    @After
    fun tearDown() {
        tempRoot.deleteRecursively()
    }

    private fun newStore(): TorrentStore {
        val meta = File(tempRoot, "files/torrents")
        val downloads = File(tempRoot, "external/torrents")
        downloads.mkdirs()
        return TorrentStore(metaDir = meta, downloadRoot = downloads)
    }

    private fun magnet(hex: String) = "magnet:?xt=urn:btih:$hex"

    private fun CommandOutcome.data(): Map<String, Any?> {
        assertTrue("성공이어야 한다: $this", this is CommandOutcome.Success)
        return (this as CommandOutcome.Success).data
    }

    private fun CommandOutcome.error(): String {
        assertTrue("실패여야 한다: $this", this is CommandOutcome.Failure)
        return (this as CommandOutcome.Failure).error
    }

    private fun add(uri: String, name: String? = null): CommandOutcome {
        var outcome: CommandOutcome? = null
        manager.add(uri, name) { outcome = it }
        return outcome ?: error("add 콜백이 오지 않았습니다")
    }

    private fun status(id: String? = null): CommandOutcome {
        var outcome: CommandOutcome? = null
        manager.status(id) { outcome = it }
        return outcome ?: error("status 콜백이 오지 않았습니다")
    }

    private fun pause(id: String): CommandOutcome {
        var outcome: CommandOutcome? = null
        manager.pause(id) { outcome = it }
        return outcome ?: error("pause 콜백이 오지 않았습니다")
    }

    private fun resume(id: String): CommandOutcome {
        var outcome: CommandOutcome? = null
        manager.resume(id) { outcome = it }
        return outcome ?: error("resume 콜백이 오지 않았습니다")
    }

    private fun remove(id: String, deleteFiles: Boolean = false): CommandOutcome {
        var outcome: CommandOutcome? = null
        manager.remove(id, deleteFiles) { outcome = it }
        return outcome ?: error("remove 콜백이 오지 않았습니다")
    }

    // ---- add ------------------------------------------------------------------

    @Test
    fun `마그넷 추가는 작업을 저장하고 활성 락 콜백을 부른다`() {
        manager.start()
        val outcome = add(magnetV1, "우분투 24.04")
        val data = outcome.data()
        assertEquals(id1, data["id"])
        assertEquals(false, data["duplicate"])
        assertEquals("metadata", data["state"])
        assertEquals("우분투 24.04", data["name"])
        assertEquals(false, data["queued"])
        assertFalse("결과에 uri 키가 없어야 한다", data.containsKey("uri"))

        assertEquals(1, engine.startCount)
        assertEquals(1, engine.addCalls.size)
        assertEquals(store.downloadRoot.absolutePath, engine.addCalls[0].saveDir)
        assertEquals("우분투 24.04", engine.addCalls[0].displayName)

        val records = manager.records()
        assertEquals(1, records.size)
        assertEquals(id1, records[0].id)
        assertEquals(TorrentState.METADATA, records[0].state)
        assertEquals(1, store.load().size)
        assertEquals(listOf(true), env.activeEvents)
        assertEquals(1, manager.activeCount())
        assertNotNull(manager.summary())
        assertEquals(1, manager.summary()!!.active)
        assertEquals(1, manager.summary()!!.total)

        // 저장 파일(tasks.json)에는 원본 마그넷·해시 전체가 없다.
        val saved = store.tasksFile.readText()
        assertFalse(saved.contains(magnetV1))
        assertFalse(saved.contains(magnetHex))
        assertTrue(saved.contains(id1))
    }

    @Test
    fun `같은 마그넷을 다시 추가하면 duplicate true이고 엔진을 다시 부르지 않는다`() {
        manager.start()
        add(magnetV1, "우분투")
        val second = add(magnetV1, "우분투").data()
        assertEquals(true, second["duplicate"])
        assertEquals(id1, second["id"])
        assertEquals(1, engine.addCalls.size)
        assertEquals(1, manager.records().size)
    }

    @Test
    fun `잘못된 URI는 엔진을 부르지 않고 실패한다`() {
        manager.start()
        assertTrue(add("http://example.com/ubuntu.torrent").error().contains("https"))
        assertTrue(add("magnet:?dn=no-hash").error().contains("xt="))
        assertTrue(add("").error().contains("uri"))
        assertEquals(0, engine.addCalls.size)
        assertEquals(0, engine.startCount)
        assertTrue(manager.records().isEmpty())
    }

    @Test
    fun `Wi-Fi 전용에서 연결이 없으면 추가를 거부한다`() {
        manager.start()
        env.wifiConnected = false
        val error = add(magnetV1).error()
        assertTrue(error.contains("Wi‑Fi"))
        assertEquals(0, engine.addCalls.size)
        assertTrue(manager.records().isEmpty())
    }

    @Test
    fun `동시 활성 3개를 넘으면 추가를 거부한다`() {
        manager.start()
        add(magnet(magnetHex))
        add(magnet(magnetHex2))
        add(magnet(magnetHex3))
        assertEquals(3, manager.activeCount())
        val error = add(magnet(magnetHex4)).error()
        assertTrue(error.contains("동시 다운로드 3개"))
        assertEquals(3, engine.addCalls.size)
        assertFalse(manager.records().any { it.id == id4 })
    }

    @Test
    fun `전체 작업 10개를 넘으면 추가를 거부한다`() {
        val records = (1..10).map { index ->
            val hex = index.toString(16).padStart(2, '0').repeat(20)
            TorrentPolicy.newRecord(
                id = hex.take(12),
                displayName = "완료 $index",
                state = TorrentState.COMPLETED,
                addedAt = 1L,
            )!!
        }
        store.save(records)
        manager.start()
        val error = add(magnetV1).error()
        assertTrue(error.contains("최대 10개"))
        assertEquals(0, engine.addCalls.size)
    }

    @Test
    fun `여유 공간이 1GiB보다 적으면 추가를 거부한다`() {
        manager.start()
        env.freeSpaceBytes = TorrentLimits.MIN_FREE_BYTES - 1
        val error = add(magnetV1).error()
        assertTrue(error.contains("여유 공간"))
        assertEquals(0, engine.addCalls.size)
    }

    @Test
    fun `엔진 시작이 실패하면 추가는 실패하고 웹 기능은 영향받지 않는다`() {
        engine.startThrows = RuntimeException("boom")
        manager.start()
        val error = add(magnetV1).error()
        assertEquals(TorrentManager.ENGINE_START_FAILED, error)
        assertEquals(0, engine.addCalls.size)
        assertTrue(manager.records().isEmpty())
    }

    // ---- status ---------------------------------------------------------------

    @Test
    fun `status는 요약과 작업 목록을 돌려주고 id를 주면 한 작업만 담는다`() {
        manager.start()
        add(magnetV1, "우분투")
        engine.snapshotProvider = {
            TorrentSnapshot(
                tasks = listOf(
                    TorrentTask(
                        id = id1,
                        name = "우분투",
                        state = TorrentState.DOWNLOADING,
                        progress = 0.42,
                        downloadRateBps = 1_240_000,
                        totalBytes = 2_000_000_000,
                        downloadedBytes = 840_000_000,
                    ),
                ),
            )
        }
        val all = status().data()
        assertEquals(1, all["active"])
        assertEquals(1, all["total"])
        assertEquals(0.42, (all["progress"] as Number).toDouble(), 0.0)
        assertEquals(1_240_000L, all["downloadRateBps"])
        assertEquals(true, all["wifiOnly"])
        assertEquals(true, all["wifiConnected"])
        assertEquals("external", all["storage"])
        @Suppress("UNCHECKED_CAST")
        val tasks = all["tasks"] as List<Map<String, Any?>>
        assertEquals(1, tasks.size)
        assertEquals(id1, tasks[0]["id"])
        assertEquals("downloading", tasks[0]["state"])
        assertEquals("우분투", tasks[0]["name"])

        val one = status(id1).data()
        @Suppress("UNCHECKED_CAST")
        assertEquals(1, (one["tasks"] as List<*>).size)

        val missing = status("ffffffffffff")
        assertTrue(missing.error().contains("찾을 수 없습니다"))
    }

    @Test
    fun `status 결과에는 원본 마그넷·트래커·passkey가 없다`() {
        manager.start()
        val passkey = "SUPERSECRETPASSKEY42"
        val uri = "magnet:?xt=urn:btih:$magnetHex&dn=ubuntu.iso&tr=https://private-tracker.example/announce?passkey=$passkey"
        val addJson = Json.stringify(add(uri, "우분투").data())
        engine.snapshotProvider = {
            TorrentSnapshot(
                tasks = listOf(
                    TorrentTask(
                        id = id1,
                        name = "우분투",
                        state = TorrentState.ERROR,
                        error = "트래커 오류 https://private-tracker.example/announce?passkey=$passkey",
                    ),
                ),
            )
        }
        val statusJson = Json.stringify(status().data())
        val saved = store.tasksFile.readText()
        for (text in listOf(addJson, statusJson, saved)) {
            assertFalse("passkey가 남았다: $text", text.contains(passkey))
            assertFalse("트래커 주소가 남았다: $text", text.contains("private-tracker.example"))
            assertFalse("원본 마그넷이 남았다: $text", text.contains(magnetHex))
            assertFalse("tr= 쿼리가 남았다: $text", text.contains("tr="))
        }
    }

    // ---- pause / resume ---------------------------------------------------------

    @Test
    fun `pause는 활성 작업을 멈추고 마지막 활성이면 락 해제 콜백을 부른다`() {
        manager.start()
        add(magnetV1)
        val data = pause(id1).data()
        assertEquals(id1, data["id"])
        assertEquals("paused", data["state"])
        assertEquals(1, data["paused"])
        assertEquals(0, data["active"])
        assertEquals(listOf(id1), engine.pauseCalls)
        val record = manager.records()[0]
        assertEquals(TorrentState.PAUSED, record.state)
        assertTrue(record.pausedByUser)
        assertEquals(listOf(true, false), env.activeEvents)
        assertEquals(0, manager.activeCount())
        assertEquals(TorrentState.PAUSED, store.load()[0].state)
    }

    @Test
    fun `resume은 Wi-Fi·여유 공간·활성 수를 다시 보고 엔진을 부른다`() {
        manager.start()
        add(magnetV1)
        pause(id1)

        env.wifiConnected = false
        assertTrue(resume(id1).error().contains("Wi‑Fi"))
        assertTrue(engine.resumeCalls.isEmpty())

        env.wifiConnected = true
        env.freeSpaceBytes = TorrentLimits.MIN_FREE_BYTES - 1
        assertTrue(resume(id1).error().contains("여유 공간"))
        assertTrue(engine.resumeCalls.isEmpty())

        env.freeSpaceBytes = 20 * gib
        val data = resume(id1).data()
        assertEquals(id1, data["id"])
        assertEquals("metadata", data["state"])
        assertEquals(listOf(id1), engine.resumeCalls)
        val record = manager.records()[0]
        assertEquals(TorrentState.METADATA, record.state)
        assertFalse(record.pausedByUser)
        assertEquals(true, env.activeEvents.last())
    }

    @Test
    fun `resume은 이미 활성 3개면 거부한다`() {
        store.save(
            listOf(
                TorrentPolicy.newRecord(preloadedPausedId, "멈춘 작업", TorrentState.PAUSED, 1L, pausedByUser = true)!!,
            ),
        )
        manager.start()
        add(magnet(magnetHex))
        add(magnet(magnetHex2))
        add(magnet(magnetHex3))
        assertEquals(3, manager.activeCount())
        val error = resume(preloadedPausedId).error()
        assertTrue(error.contains("동시 다운로드 3개"))
        assertTrue(engine.resumeCalls.isEmpty())
    }

    @Test
    fun `pause·resume는 엔진 실패를 그대로 돌려준다`() {
        manager.start()
        add(magnetV1)
        engine.pauseFailures += "일시정지 실패 테스트"
        assertEquals("일시정지 실패 테스트", pause(id1).error())
        assertEquals(TorrentState.METADATA, manager.records()[0].state)
        assertEquals("paused", pause(id1).data()["state"])
        engine.resumeFailures += "재개 실패 테스트"
        assertEquals("재개 실패 테스트", resume(id1).error())
        assertEquals(TorrentState.PAUSED, manager.records()[0].state)
    }

    @Test
    fun `완료된 작업에 pause를 보내면 completed 상태를 유지한다`() {
        manager.start()
        add(magnetV1, "우분투")
        engine.snapshotProvider = {
            TorrentSnapshot(
                tasks = listOf(
                    TorrentTask(
                        id = id1,
                        name = "우분투",
                        state = TorrentState.COMPLETED,
                        progress = 1.0,
                        totalBytes = 100,
                        downloadedBytes = 100,
                    ),
                ),
            )
        }
        status()
        assertEquals(TorrentState.COMPLETED, manager.records()[0].state)

        val data = pause(id1).data()
        assertEquals(id1, data["id"])
        assertEquals("completed", data["state"])
        val record = manager.records()[0]
        assertEquals(TorrentState.COMPLETED, record.state)
        assertFalse(record.pausedByUser)
        assertTrue("완료 작업에는 엔진 pause를 부르지 않는다", engine.pauseCalls.isEmpty())
        assertEquals(TorrentState.COMPLETED, store.load()[0].state)
    }

    @Test
    fun `오류 상태 작업에 pause를 보내면 error 상태와 이유를 유지한다`() {
        manager.start()
        add(magnetV1, "우분투")
        engine.snapshotProvider = {
            TorrentSnapshot(
                tasks = listOf(
                    TorrentTask(
                        id = id1,
                        name = "우분투",
                        state = TorrentState.ERROR,
                        error = "트래커 오류",
                    ),
                ),
            )
        }
        status()
        assertEquals(TorrentState.ERROR, manager.records()[0].state)
        assertEquals("트래커 오류", manager.records()[0].error)

        val data = pause(id1).data()
        assertEquals("error", data["state"])
        val record = manager.records()[0]
        assertEquals(TorrentState.ERROR, record.state)
        assertEquals("트래커 오류", record.error)
        assertFalse(record.pausedByUser)
        assertTrue("오류 작업에는 엔진 pause를 부르지 않는다", engine.pauseCalls.isEmpty())
        assertEquals(TorrentState.ERROR, store.load()[0].state)
    }

    // ---- remove -----------------------------------------------------------------

    @Test
    fun `remove는 엔진에 deleteFiles를 넘기고 기록을 지운다`() {
        manager.start()
        add(magnetV1)
        val data = remove(id1, deleteFiles = false).data()
        assertEquals(id1, data["id"])
        assertEquals(true, data["removed"])
        assertEquals(false, data["deletedFiles"])
        assertEquals(listOf(FakeTorrentEngine.RemoveCall(id1, false)), engine.removeCalls)
        assertTrue(manager.records().isEmpty())
        assertTrue(store.load().isEmpty())
        assertEquals(listOf(true, false), env.activeEvents)
        assertEquals(null, manager.summary())
    }

    @Test
    fun `재시작 뒤 엔진이 없을 때 remove(deleteFiles=true)는 검증 후 작업 폴더를 지운다`() {
        store.save(
            listOf(
                TorrentPolicy.newRecord(id1, "우분투", TorrentState.DOWNLOADING, 1L)!!,
            ),
        )
        val dir = store.ensureTaskDir(id1)!!
        val file = File(dir, "ubuntu.iso")
        file.writeText("data")
        manager.start()
        // 복구 상태: interrupted, 엔진은 아직 시작하지 않았다.
        assertEquals(TorrentState.INTERRUPTED, manager.records()[0].state)
        assertEquals(0, engine.startCount)

        val data = remove(id1, deleteFiles = true).data()
        assertEquals(true, data["removed"])
        assertEquals(true, data["deletedFiles"])
        assertTrue(engine.removeCalls.isEmpty())
        assertFalse(dir.exists())
        assertTrue(manager.records().isEmpty())
    }

    @Test
    fun `remove(deleteFiles=false)는 작업 폴더를 남긴다`() {
        store.save(listOf(TorrentPolicy.newRecord(id1, "우분투", TorrentState.DOWNLOADING, 1L)!!))
        val dir = store.ensureTaskDir(id1)!!
        File(dir, "ubuntu.iso").writeText("data")
        manager.start()
        val data = remove(id1, deleteFiles = false).data()
        assertEquals(false, data["deletedFiles"])
        assertTrue(dir.exists())
        assertTrue(File(dir, "ubuntu.iso").exists())
    }

    // ---- 수명주기: stop() 누수 0 ------------------------------------------------

    @Test
    fun `stop은 엔진 stop을 한 번만 부르고 타이머와 늦은 콜백을 남기지 않는다`() {
        manager.start()
        add(magnetV1)

        // status가 엔진 스냅샷 콜백을 기다리는 중에 stop이 온다.
        engine.deferSnapshotCallback = true
        var lateStatusCalls = 0
        manager.status(id1) { lateStatusCalls += 1 }
        assertEquals(1, engine.pendingSnapshotCallbacks.size)

        manager.stop()

        assertEquals(1, engine.stopCount)
        assertEquals(0, scheduler.pendingTimers())
        assertEquals(0, scheduler.pendingPosts())
        // stop 뒤에는 활성 작업이 interrupted로 저장되고 락 해제 콜백이 한 번 온다.
        assertEquals(TorrentState.INTERRUPTED, store.load()[0].state)
        assertEquals(TorrentState.INTERRUPTED, manager.records()[0].state)
        assertEquals(listOf(true, false), env.activeEvents)
        assertEquals(null, manager.summary())

        // 늦게 도착한 엔진 콜백은 아무 것도 하지 않는다.
        engine.pendingSnapshotCallbacks.removeAt(0).invoke(TorrentSnapshot(tasks = emptyList()))
        scheduler.drainPosts()
        scheduler.advance(5_000)
        assertEquals(0, lateStatusCalls)
        assertEquals(1, engine.stopCount)

        // 두 번째 stop은 아무 것도 하지 않는다(idempotent).
        manager.stop()
        assertEquals(1, engine.stopCount)
        // stop 뒤 들어온 명령은 콜백조차 부르지 않는다.
        var addCalls = 0
        manager.add(magnetV1, null) { addCalls += 1 }
        assertEquals(0, addCalls)
        assertEquals(1, engine.addCalls.size)
    }

    @Test
    fun `stop은 엔진이 시작되지 않았어도 stop을 한 번 호출하고 타이머를 남기지 않는다`() {
        manager.start()
        manager.stop()
        assertEquals(1, engine.stopCount)
        assertEquals(0, scheduler.pendingTimers())
        assertEquals(0, env.activeEvents.size)
    }

    @Test
    fun `stop은 활성 작업에 pause를 먼저 요청한 뒤 엔진을 정지한다`() {
        manager.start()
        add(magnetV1, "우분투")
        manager.stop()

        val pauseIndex = engine.callLog.indexOf("pause:$id1")
        val stopIndex = engine.callLog.indexOf("stop")
        assertTrue("pause가 stop보다 먼저 불려야 한다: ${engine.callLog}", pauseIndex in 0 until stopIndex)
        assertEquals(1, engine.stopCount)
        assertEquals(TorrentState.INTERRUPTED, store.load()[0].state)
    }

    @Test
    fun `pauseAllForTimeout 직후 stop을 불러도 활성 작업 pause가 건너뛰어지지 않는다`() {
        manager.start()
        add(magnetV1, "우분투")
        manager.pauseAllForTimeout()
        manager.stop()

        assertEquals(1, engine.pauseCalls.count { it == id1 })
        val pauseIndex = engine.callLog.indexOf("pause:$id1")
        val stopIndex = engine.callLog.indexOf("stop")
        assertTrue("pause가 stop보다 먼저 불려야 한다: ${engine.callLog}", pauseIndex in 0 until stopIndex)
        val saved = store.load()[0]
        assertEquals(TorrentState.PAUSED, saved.state)
        assertFalse(saved.pausedByUser)
    }

    @Test
    fun `복구 시 진행 중 작업은 interrupted로 남고 완료·일시정지·오류는 유지된다`() {
        store.save(
            listOf(
                TorrentPolicy.newRecord("aaaaaaaaaaaa", "받던 것", TorrentState.DOWNLOADING, 1L)!!,
                TorrentPolicy.newRecord("bbbbbbbbbbbb", "완료", TorrentState.COMPLETED, 2L)!!,
                TorrentPolicy.newRecord("cccccccccccc", "사용자 멈춤", TorrentState.PAUSED, 3L, pausedByUser = true)!!,
                TorrentPolicy.newRecord("dddddddddddd", "오류", TorrentState.ERROR, 4L, error = "실패")!!,
            ),
        )
        manager.start()

        val byId = manager.records().associateBy { it.id }
        assertEquals(TorrentState.INTERRUPTED, byId["aaaaaaaaaaaa"]!!.state)
        assertEquals(TorrentState.COMPLETED, byId["bbbbbbbbbbbb"]!!.state)
        assertEquals(TorrentState.PAUSED, byId["cccccccccccc"]!!.state)
        assertTrue(byId["cccccccccccc"]!!.pausedByUser)
        assertEquals(TorrentState.ERROR, byId["dddddddddddd"]!!.state)

        // 서비스 재시작 직후에는 엔진을 시작하지 않고 네트워크도 쓰지 않는다.
        assertEquals(0, engine.startCount)
        assertEquals(0, engine.snapshotCount)
        assertTrue(env.activeEvents.isEmpty())

        // 엔진 없이도 status가 복구 상태를 보여 준다.
        val data = status("aaaaaaaaaaaa").data()
        assertEquals(4, data["total"])
        assertEquals(2, data["paused"])
        assertEquals(1, data["completed"])
        assertEquals(1, data["error"])
        @Suppress("UNCHECKED_CAST")
        val tasks = data["tasks"] as List<Map<String, Any?>>
        assertEquals("interrupted", tasks[0]["state"])
        assertEquals("받던 것", tasks[0]["name"])
        assertEquals(0, engine.startCount)
    }

    // ---- 자동 정책(1초 ticker) ----------------------------------------------------

    @Test
    fun `Wi-Fi가 끊기면 활성 작업을 자동 일시정지하고 돌아오면 자동으로 재개한다`() {
        manager.start()
        add(magnetV1)

        env.wifiConnected = false
        scheduler.advance(1_000)
        assertTrue(engine.pauseCalls.contains(id1))
        var record = manager.records()[0]
        assertEquals(TorrentState.PAUSED, record.state)
        assertFalse(record.pausedByUser)
        assertEquals(TorrentPolicy.ERROR_WIFI_LOST, record.error)
        assertEquals(false, env.activeEvents.last())

        env.wifiConnected = true
        scheduler.advance(1_000)
        assertEquals(listOf(id1), engine.resumeCalls)
        record = manager.records()[0]
        assertEquals(TorrentState.DOWNLOADING, record.state)
        assertEquals(null, record.error)
        assertEquals(true, env.activeEvents.last())

        // 다시 끊겼다가 사용자가 직접 pause하면 돌아와도 자동 재개하지 않는다.
        env.wifiConnected = false
        scheduler.advance(1_000)
        pause(id1)
        assertTrue(manager.records()[0].pausedByUser)
        env.wifiConnected = true
        scheduler.advance(1_000)
        assertEquals(1, engine.resumeCalls.size)
    }

    @Test
    fun `여유 공간이 1GiB 미만이면 활성 작업을 자동 일시정지하고 자동 재개하지 않는다`() {
        manager.start()
        add(magnetV1)

        env.freeSpaceBytes = TorrentLimits.MIN_FREE_BYTES - 1
        scheduler.advance(1_000)
        assertTrue(engine.pauseCalls.contains(id1))
        val record = manager.records()[0]
        assertEquals(TorrentState.PAUSED, record.state)
        assertEquals(TorrentPolicy.ERROR_LOW_SPACE, record.error)
        assertEquals(false, env.activeEvents.last())

        env.freeSpaceBytes = 20 * gib
        scheduler.advance(1_000)
        assertTrue("여유 공간 오류는 자동 재개하지 않는다", engine.resumeCalls.isEmpty())
        assertEquals(TorrentState.PAUSED, manager.records()[0].state)
    }

    @Test
    fun `엔진 스냅샷의 완료 상태가 기록·요약·락 해제에 반영된다`() {
        manager.start()
        add(magnetV1)
        engine.snapshotProvider = {
            TorrentSnapshot(
                tasks = listOf(
                    TorrentTask(
                        id = id1,
                        name = "우분투",
                        state = TorrentState.COMPLETED,
                        progress = 1.0,
                        totalBytes = 100,
                        downloadedBytes = 100,
                    ),
                ),
            )
        }
        val data = status().data()
        assertEquals(0, data["active"])
        assertEquals(1, data["completed"])
        assertEquals(TorrentState.COMPLETED, manager.records()[0].state)
        assertEquals(listOf(true, false), env.activeEvents)
        assertEquals(0, manager.activeCount())
    }

    @Test
    fun `메타데이터 크기가 전체 상한을 넘으면 오류로 멈춘다`() {
        store.save(
            listOf(
                TorrentPolicy.newRecord("bbbbbbbbbbbb", "기존 완료", TorrentState.COMPLETED, 1L)!!,
            ),
        )
        manager.start()
        val newHex = "1111111111111111111111111111111111111111"
        val newId = newHex.take(12)
        engine.snapshotProvider = {
            TorrentSnapshot(
                tasks = listOf(
                    TorrentTask(id = "bbbbbbbbbbbb", name = "기존 완료", state = TorrentState.COMPLETED, progress = 1.0, totalBytes = 6 * gib, downloadedBytes = 6 * gib),
                    TorrentTask(id = newId, name = "새것", state = TorrentState.DOWNLOADING, totalBytes = 3 * gib),
                ),
            )
        }
        add(magnet(newHex), "새것")
        assertTrue(engine.pauseCalls.contains(newId))
        val record = manager.records().first { it.id == newId }
        assertEquals(TorrentState.ERROR, record.state)
        assertTrue(record.error.orEmpty().contains("전체 저장 상한"))
        assertEquals(1, manager.currentSnapshot().error)
    }

    @Test
    fun `pauseAllForTimeout은 활성 작업을 안전하게 일시정지하고 저장한다`() {
        manager.start()
        add(magnetV1)
        manager.pauseAllForTimeout()
        assertEquals(listOf(id1), engine.pauseCalls)
        val record = manager.records()[0]
        assertEquals(TorrentState.PAUSED, record.state)
        assertEquals(false, record.pausedByUser)
        assertEquals(TorrentState.PAUSED, store.load()[0].state)
        assertEquals(listOf(true, false), env.activeEvents)
    }
}

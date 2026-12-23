package com.kkabi.remoteweb.web

import com.kkabi.remoteweb.relay.UploadFilePolicy
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Test
import java.io.File
import java.nio.file.Files

/**
 * v0.8.0 `upload_file` ↔ `onShowFileChooser` 상태 테스트 —
 * 콜백 전달·`null` 해제(대기 없음/시간 초과/전달 실패)·Busy·시간 초과·임시 파일 삭제(즉시/60초 뒤/24시간 시작 정리).
 */
class FileUploadControllerTest {

    private val id = "0123456789abcdef0123456789abcdef"
    private val id2 = "ffffffffffffffffffffffffffffffff"
    private var now = 1_000_000L
    private lateinit var cacheDir: File
    private lateinit var root: File
    private lateinit var staged: File

    @Before
    fun setUp() {
        cacheDir = Files.createTempDirectory("kkabi-upload-controller").toFile()
        root = File(cacheDir, UploadFilePolicy.TEMP_DIR_NAME)
        staged = UploadFilePolicy.stageFile(cacheDir, id, "photo.png", "PNGDATA".toByteArray())!!
        now = 1_000_000L
    }

    @After
    fun tearDown() {
        cacheDir.deleteRecursively()
    }

    private fun controller(): FileUploadController = FileUploadController(clock = { now })

    @Test
    fun `장전하면 onShowFileChooser가 Deliver를 돌려주고 전달 성공 뒤 60초 후 파일을 지운다`() {
        val controller = controller()
        val finishes = ArrayList<FileUploadController.Finish>()
        val arm = controller.arm(id, "photo.png", staged.absolutePath, 15_000L) { finishes += it }
        assertTrue(arm is FileUploadController.ArmResult.Armed)
        val pending = (arm as FileUploadController.ArmResult.Armed).pending
        assertEquals(id, pending.fileId)
        assertEquals("photo.png", pending.filename)
        assertEquals(staged.absolutePath, pending.path)
        assertEquals(now + 15_000L, pending.deadlineAtMs)
        assertEquals(pending, controller.pending)

        val decision = controller.onShowFileChooser()
        assertTrue(decision is FileUploadController.ChooserDecision.Deliver)
        assertEquals(pending, (decision as FileUploadController.ChooserDecision.Deliver).pending)
        assertNull("장전은 한 번만 소비된다", controller.pending)

        controller.onDeliveryResult(id, succeeded = true)
        assertEquals(1, finishes.size)
        assertTrue(finishes[0] is FileUploadController.Finish.Delivered)
        assertEquals(pending, (finishes[0] as FileUploadController.Finish.Delivered).pending)

        // 성공 직후에는 WebView가 파일을 읽어 갈 시간을 남기느라 아직 지우지 않는다.
        assertTrue(staged.exists())
        assertEquals(1, controller.pendingCleanupCount)

        now += UploadFilePolicy.TEMP_DELETE_DELAY_MS - 1
        assertEquals(0, controller.purgeDueCleanups())
        assertTrue(staged.exists())

        now += 1
        assertEquals(1, controller.purgeDueCleanups())
        assertFalse(staged.exists())
        assertFalse("빈 file_id 폴더도 정리", staged.parentFile!!.exists())
        assertEquals(0, controller.pendingCleanupCount)
    }

    @Test
    fun `대기 중인 업로드가 없으면 onShowFileChooser는 반드시 ReleaseNull로 콜백을 해제한다`() {
        val controller = controller()
        assertEquals(FileUploadController.ChooserDecision.ReleaseNull, controller.onShowFileChooser())
        assertEquals(FileUploadController.ChooserDecision.ReleaseNull, controller.onShowFileChooser())

        // 한 번 전달을 마친 뒤 다음 파일 선택기 요청도 null로 해제한다(같은 파일을 두 번 주지 않는다).
        controller.arm(id, "photo.png", staged.absolutePath, 15_000L) {}
        assertTrue(controller.onShowFileChooser() is FileUploadController.ChooserDecision.Deliver)
        controller.onDeliveryResult(id, true)
        assertEquals(FileUploadController.ChooserDecision.ReleaseNull, controller.onShowFileChooser())
    }

    @Test
    fun `이미 장전된 업로드가 있으면 두 번째 장전은 Busy로 거부한다`() {
        val controller = controller()
        val first = controller.arm(id, "photo.png", staged.absolutePath, 15_000L) {}
        assertTrue(first is FileUploadController.ArmResult.Armed)

        val second = controller.arm(id2, "other.png", "/tmp/other.png", 15_000L) {}
        assertTrue(second is FileUploadController.ArmResult.Busy)
        assertEquals(id, (second as FileUploadController.ArmResult.Busy).fileId)
        assertEquals("기존 장전은 유지된다", id, controller.pending?.fileId)
    }

    @Test
    fun `시간 초과로 장전을 만료하면 실패를 보고하고 파일을 즉시 지운다`() {
        val controller = controller()
        val finishes = ArrayList<FileUploadController.Finish>()
        controller.arm(id, "photo.png", staged.absolutePath, 5_000L) { finishes += it }

        // 실행기 타임아웃 러너블은 timeoutMs에 맞춰 부르므로 expire는 시간을 다시 묻지 않고 바로 취소한다.
        now += 5_000L
        assertTrue(controller.expire(id))
        assertNull(controller.pending)
        assertEquals(1, finishes.size)
        val failed = finishes[0] as FileUploadController.Finish.Failed
        assertEquals(id, failed.fileId)
        assertTrue(failed.reason.contains("시간 초과"))
        assertFalse(staged.exists())
        assertEquals(0, controller.pendingCleanupCount)

        // 실패한 뒤 늦게 파일 선택기 요청이 와도 null로 해제한다.
        assertEquals(FileUploadController.ChooserDecision.ReleaseNull, controller.onShowFileChooser())
        // 다른 id로는 취소되지 않는다.
        assertFalse(controller.expire("other"))
    }

    @Test
    fun `마감이 지난 뒤 onShowFileChooser가 불리면 ReleaseNull로 해제하고 시간 초과로 정리한다`() {
        val controller = controller()
        val finishes = ArrayList<FileUploadController.Finish>()
        controller.arm(id, "photo.png", staged.absolutePath, 1_000L) { finishes += it }
        now += 2_000L

        assertEquals(FileUploadController.ChooserDecision.ReleaseNull, controller.onShowFileChooser())
        assertNull(controller.pending)
        assertEquals(1, finishes.size)
        assertTrue(finishes[0] is FileUploadController.Finish.Failed)
        assertTrue((finishes[0] as FileUploadController.Finish.Failed).reason.contains("시간 초과"))
        assertFalse(staged.exists())
    }

    @Test
    fun `콜백 전달이 실패하면 즉시 파일을 지우고 실패를 보고한다`() {
        val controller = controller()
        val finishes = ArrayList<FileUploadController.Finish>()
        controller.arm(id, "photo.png", staged.absolutePath, 15_000L) { finishes += it }
        assertTrue(controller.onShowFileChooser() is FileUploadController.ChooserDecision.Deliver)

        controller.onDeliveryResult(id, succeeded = false)
        assertEquals(1, finishes.size)
        val failed = finishes[0] as FileUploadController.Finish.Failed
        assertTrue(failed.reason.contains("전달하지 못했"))
        assertFalse(staged.exists())
        assertEquals(0, controller.pendingCleanupCount)
        // 모르는 id의 결과 통지는 무시한다
        controller.onDeliveryResult("unknown", true)
        assertEquals(1, finishes.size)
    }

    @Test
    fun `JS 트리거 실패로 취소하면 즉시 파일을 지우고 실패를 보고한다`() {
        val controller = controller()
        val finishes = ArrayList<FileUploadController.Finish>()
        controller.arm(id, "photo.png", staged.absolutePath, 15_000L) { finishes += it }

        assertFalse(controller.cancelActive("unrelated", "취소"))
        assertNotNull(controller.pending)
        assertTrue(controller.cancelActive(id, "업로드 요소를 찾지 못했습니다"))
        assertNull(controller.pending)
        assertEquals(1, finishes.size)
        val failed = finishes[0] as FileUploadController.Finish.Failed
        assertEquals("업로드 요소를 찾지 못했습니다", failed.reason)
        assertFalse(staged.exists())
    }

    @Test
    fun `cancelAll은 장전된 파일과 예약 삭제 파일을 모두 정리한다`() {
        val controller = controller()
        val finishes = ArrayList<FileUploadController.Finish>()
        val second = UploadFilePolicy.stageFile(cacheDir, id2, "second.txt", "two".toByteArray())!!

        // 첫 파일 전달 성공 → 삭제 예약
        controller.arm(id, "photo.png", staged.absolutePath, 15_000L) { finishes += it }
        controller.onShowFileChooser()
        controller.onDeliveryResult(id, true)
        assertTrue(staged.exists())
        assertEquals(1, controller.pendingCleanupCount)

        // 두 번째 파일 장전 중 WebView 종료
        controller.arm(id2, "second.txt", second.absolutePath, 15_000L) { finishes += it }
        controller.cancelAll("WebView가 종료되었습니다")
        assertNull(controller.pending)
        assertEquals(0, controller.pendingCleanupCount)
        assertFalse(staged.exists())
        assertFalse(second.exists())
        assertEquals(2, finishes.size)
        assertTrue(finishes[1] is FileUploadController.Finish.Failed)
        assertEquals("WebView가 종료되었습니다", (finishes[1] as FileUploadController.Finish.Failed).reason)
    }

    @Test
    fun `v0_8_1 — poller 가드 타임아웃 취소 뒤 늦게 온 파일 선택기 요청도 null로 해제하고 임시 파일을 지운다`() {
        val controller = controller()
        val finishes = ArrayList<FileUploadController.Finish>()
        val arm = controller.arm(id, "photo.png", staged.absolutePath, 30_000L) { finishes += it }
        assertTrue(arm is FileUploadController.ArmResult.Armed)

        // poller 안전 타임아웃이 CommandRunner.cancel을 부르면 실행기가 cancelActive로 정리한다.
        assertTrue(controller.cancelActive(id, "명령 실행이 취소되었습니다"))
        assertNull(controller.pending)
        assertEquals(1, finishes.size)
        val failed = finishes[0] as FileUploadController.Finish.Failed
        assertEquals(id, failed.fileId)
        assertEquals("명령 실행이 취소되었습니다", failed.reason)
        assertFalse("장전 파일을 즉시 지운다", staged.exists())
        assertEquals(0, controller.pendingCleanupCount)

        // 취소 뒤 WebView가 파일 선택기를 열면 반드시 ReleaseNull → 컨테이너가 onReceiveValue(null)을 부른다.
        assertEquals(FileUploadController.ChooserDecision.ReleaseNull, controller.onShowFileChooser())
        // 같은 파일을 다시 장전할 수 있다(선택기 먹통 없음).
        val again = UploadFilePolicy.stageFile(cacheDir, id2, "again.png", "x".toByteArray())!!
        assertTrue(controller.arm(id2, "again.png", again.absolutePath, 15_000L) {} is FileUploadController.ArmResult.Armed)
        assertTrue(controller.onShowFileChooser() is FileUploadController.ChooserDecision.Deliver)
        controller.onDeliveryResult(id2, true)
        assertTrue(controller.purgeDueCleanups() == 0)
        now += UploadFilePolicy.TEMP_DELETE_DELAY_MS
        assertEquals(1, controller.purgeDueCleanups())
        assertFalse(again.exists())
    }

    @Test
    fun `arm 타이밍 — 장전한 뒤 정확히 timeoutMs가 되는 순간까지는 선택기를 열 수 있고 1ms 지나면 만료된다`() {
        val controller = controller()
        val finishes = ArrayList<FileUploadController.Finish>()
        val arm = controller.arm(id, "photo.png", staged.absolutePath, 15_000L) { finishes += it }
        val pending = (arm as FileUploadController.ArmResult.Armed).pending

        // 실제 터치 직전에 장전하므로 마감 시각(arm + timeoutMs)까지는 onShowFileChooser가 파일을 받는다.
        now += 15_000L
        val decision = controller.onShowFileChooser()
        assertEquals(pending, (decision as FileUploadController.ChooserDecision.Deliver).pending)
        controller.onDeliveryResult(id, succeeded = true)
        assertTrue(finishes[0] is FileUploadController.Finish.Delivered)

        // 마감 시각을 1ms 넘기면 ReleaseNull로 해제하고 시간 초과로 정리한다.
        val staged2 = UploadFilePolicy.stageFile(cacheDir, id2, "second.png", "x".toByteArray())!!
        val finishes2 = ArrayList<FileUploadController.Finish>()
        val arm2 = controller.arm(id2, "second.png", staged2.absolutePath, 15_000L) { finishes2 += it }
        assertEquals(now + 15_000L, (arm2 as FileUploadController.ArmResult.Armed).pending.deadlineAtMs)
        now += 15_000L + 1
        assertEquals(FileUploadController.ChooserDecision.ReleaseNull, controller.onShowFileChooser())
        assertEquals(1, finishes2.size)
        assertTrue(finishes2[0] is FileUploadController.Finish.Failed)
        assertTrue((finishes2[0] as FileUploadController.Finish.Failed).reason.contains("시간 초과"))
        assertFalse(staged2.exists())
    }

    @Test
    fun `실제 터치 트리거 — 장전 전 선택기 요청은 null로 해제하고 장전 뒤 터치가 만든 요청만 전달한다`() {
        val controller = controller()
        // 장전 전에 터치가 먼저 나가면 onShowFileChooser가 빈손으로 불려 선택기가 닫힌다 — 반드시 ReleaseNull.
        assertEquals(FileUploadController.ChooserDecision.ReleaseNull, controller.onShowFileChooser())

        val arm = controller.arm(id, "photo.png", staged.absolutePath, 15_000L) {}
        assertTrue(arm is FileUploadController.ArmResult.Armed)
        // 장전 뒤 실제 터치(ACTION_DOWN → ACTION_UP)가 요청하면 장전된 파일을 Deliver.
        assertTrue(controller.onShowFileChooser() is FileUploadController.ChooserDecision.Deliver)
        controller.onDeliveryResult(id, succeeded = true)
        assertEquals("한 번 전달한 뒤에는 다시 ReleaseNull", FileUploadController.ChooserDecision.ReleaseNull, controller.onShowFileChooser())
    }

    @Test
    fun `timeoutMs는 허용 범위 1초에서 30초로 맞춘다`() {
        val controller = controller()
        val low = controller.arm(id, "photo.png", staged.absolutePath, 50L) {} as FileUploadController.ArmResult.Armed
        assertEquals(UploadFilePolicy.MIN_TIMEOUT_MS, low.pending.timeoutMs)
        assertEquals(now + UploadFilePolicy.MIN_TIMEOUT_MS, low.pending.deadlineAtMs)
        controller.cancelActive(id, "정리")

        val high = controller.arm(id, "photo.png", staged.absolutePath, 999_999L) {} as FileUploadController.ArmResult.Armed
        assertEquals(UploadFilePolicy.MAX_TIMEOUT_MS, high.pending.timeoutMs)
        assertFalse("이전 취소로 이미 지워졌다", staged.exists())
    }
}

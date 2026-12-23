package com.kkabi.remoteweb.relay

import com.kkabi.remoteweb.geometry.ViewportInfo
import com.kkabi.remoteweb.relay.FileChooserTriggerPlan.Stage
import com.kkabi.remoteweb.relay.FileChooserTriggerPlan.Target
import com.kkabi.remoteweb.web.FileUploadController
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test
import java.io.File
import java.nio.file.Files

/**
 * v0.8.3 — `upload_file` 파일 선택기 **실제 터치** 트리거 회귀 테스트.
 *
 * - `fileChooserTapScript`가 돌려준 CSS 좌표를 WebView px·화면 px로 바꾸는 계산(원점·visualViewport·dpr·offscreen).
 * - 트리거 순서(`장전 → 좌표 확인 → 실제 터치 → 전달`)를 [FileChooserTriggerPlan.Sequence]가 강제한다.
 * - 실제 터치 성공·시간 초과·취소 흐름을 [FileUploadController]와 함께 시뮬레이션해 arm 타이밍과 정리(파일 즉시/60초 삭제,
 *   늦은 선택기 `ReleaseNull`)를 확인한다.
 */
class FileChooserTriggerPlanTest {

    private val id = "0123456789abcdef0123456789abcdef"
    private val id2 = "ffffffffffffffffffffffffffffffff"
    private val id3 = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"

    private fun page(extra: Map<String, Any?> = emptyMap()): Map<String, Any?> = mapOf(
        "ok" to true,
        "tag" to "INPUT",
        "type" to "file",
        "mode" to "selector",
        "scrolled" to true,
        "x" to 200,
        "y" to 400,
    ) + extra

    private val info = ViewportInfo(
        viewportWidthCss = 400f,
        viewportHeightCss = 800f,
        webViewWidthPx = 1080,
        webViewHeightPx = 2160,
    )

    @Test
    fun `CSS 좌표를 WebView px와 화면 px로 바꾸고 화면 원점을 더한다`() {
        val target = FileChooserTriggerPlan.resolveTarget(page(), info, originX = 0, originY = 120)
        assertTrue("$target", target is Target.Ready)
        val point = (target as Target.Ready).point
        assertEquals(200f, point.cssX)
        assertEquals(400f, point.cssY)
        assertEquals(540f, point.web.x)
        assertEquals(1080f, point.web.y)
        assertEquals(540f, point.screen.x)
        assertEquals(1200f, point.screen.y)
        assertEquals("INPUT", point.tag)
        assertEquals("selector", point.mode)
        assertTrue(point.scrolled)
    }

    @Test
    fun `visualViewport 핀치 줌이 있으면 보이는 영역 기준으로 변환한다`() {
        val zoomed = info.copy(
            visualViewportWidthCss = 200f,
            visualViewportHeightCss = 400f,
            visualViewportOffsetX = 100f,
            visualViewportOffsetY = 200f,
        )
        val target = FileChooserTriggerPlan.resolveTarget(page(mapOf("x" to 150, "y" to 300)), zoomed)
        val point = (target as Target.Ready).point
        assertEquals(270f, point.web.x) // (150-100)/200 * 1080
        assertEquals(540f, point.web.y) // (300-200)/400 * 2160
    }

    @Test
    fun `뷰포트가 없으면 dpr 배율로 대신한다`() {
        val dprOnly = ViewportInfo(dpr = 2f, webViewWidthPx = 1080, webViewHeightPx = 2160)
        val target = FileChooserTriggerPlan.resolveTarget(page(mapOf("x" to 100, "y" to 200)), dprOnly)
        val point = (target as Target.Ready).point
        assertEquals(200f, point.web.x)
        assertEquals(400f, point.web.y)
    }

    @Test
    fun `JS 실패 결과는 표준 코드와 사유를 Failed로 돌려준다`() {
        val notFound = FileChooserTriggerPlan.resolveTarget(
            mapOf("ok" to false, "code" to "not_found", "reason" to "업로드 요소를 찾지 못했습니다"),
            info,
        ) as Target.Failed
        assertEquals("not_found", notFound.code)
        assertEquals("업로드 요소를 찾지 못했습니다 (not_found)", notFound.reason)

        val obscured = FileChooserTriggerPlan.resolveTarget(
            mapOf("ok" to false, "code" to "obscured_by", "reason" to "요소가 다른 요소에 가려져 있습니다", "coveredBy" to "DIV"),
            info,
        ) as Target.Failed
        assertEquals("obscured_by", obscured.code)
        assertEquals("요소가 다른 요소에 가려져 있습니다 (obscured_by: DIV)", obscured.reason)

        val notVisible = FileChooserTriggerPlan.resolveTarget(
            mapOf("ok" to false, "code" to "not_visible", "reason" to "요소가 보이지 않습니다"),
            info,
        ) as Target.Failed
        assertEquals(FileChooserTriggerPlan.CODE_NOT_VISIBLE, notVisible.code)

        val noCode = FileChooserTriggerPlan.resolveTarget(mapOf("ok" to false, "reason" to "실패"), info) as Target.Failed
        assertNull(noCode.code)
        assertEquals("실패", noCode.reason)
    }

    @Test
    fun `좌표 없음·변환 불가·WebView 밖은 실패로 닫는다`() {
        assertTrue(FileChooserTriggerPlan.resolveTarget(null, info) is Target.Failed)
        assertTrue(FileChooserTriggerPlan.resolveTarget(mapOf("ok" to true, "x" to 10), info) is Target.Failed)
        assertTrue(FileChooserTriggerPlan.resolveTarget(mapOf("ok" to true, "x" to "10", "y" to 20), info) is Target.Failed)

        // 뷰포트·dpr·배율이 모두 없으면 좌표를 바꿀 수 없다.
        val noScale = FileChooserTriggerPlan.resolveTarget(page(), ViewportInfo()) as Target.Failed
        assertTrue(noScale.reason, noScale.reason.contains("변환하지 못했습니다"))

        // 뷰포트가 없어 dpr 배율로 바꿀 때 CSS (200,400)×2 = WebView (400,800)이 100×100 밖이면 offscreen이다.
        val smallWebView = ViewportInfo(dpr = 2f, webViewWidthPx = 100, webViewHeightPx = 100)
        val offscreen = FileChooserTriggerPlan.resolveTarget(page(), smallWebView) as Target.Failed
        assertEquals("offscreen", offscreen.code)
        assertTrue(offscreen.reason.contains("offscreen"))
    }

    @Test
    fun `트리거 순서는 장전 → 좌표 확인 → 실제 터치 → 전달만 허용한다`() {
        val seq = FileChooserTriggerPlan.Sequence()
        assertFalse("장전 전 좌표 확인 금지", seq.advanceTo(Stage.RESOLVED))
        assertFalse("장전 전 터치 금지", seq.advanceTo(Stage.DISPATCHED))
        assertFalse("장전 전 전달 금지", seq.advanceTo(Stage.DELIVERED))

        assertTrue(seq.advanceTo(Stage.ARMED))
        assertFalse("중복 장전 금지", seq.advanceTo(Stage.ARMED))
        assertFalse("좌표 확인 전 터치 금지 — 엉뚱한 곳을 누른다", seq.advanceTo(Stage.DISPATCHED))
        assertTrue(seq.advanceTo(Stage.RESOLVED))
        assertFalse("좌표 확인 뒤 장전으로 되돌리기 금지", seq.advanceTo(Stage.ARMED))
        assertTrue(seq.advanceTo(Stage.DISPATCHED))
        assertTrue(seq.advanceTo(Stage.DELIVERED))
        assertEquals(listOf("armed", "resolved", "dispatched", "delivered"), seq.wires)
        assertTrue(seq.hasReached(Stage.DELIVERED))
        assertFalse("전달 뒤 더 갈 단계 없음", seq.advanceTo(Stage.DELIVERED))
    }

    @Test
    fun `JS 클릭 폴백은 터치 없이 좌표 확인 다음 곧바로 전달된다`() {
        val seq = FileChooserTriggerPlan.Sequence()
        assertTrue(seq.advanceTo(Stage.ARMED))
        assertTrue(seq.advanceTo(Stage.RESOLVED))
        assertFalse("폴백에서도 장전 없는 터치 기록은 금지", FileChooserTriggerPlan.Sequence().advanceTo(Stage.DISPATCHED))
        assertTrue(seq.advanceTo(Stage.DELIVERED))
        assertEquals(listOf("armed", "resolved", "delivered"), seq.wires)
    }

    @Test
    fun `실제 터치 성공 흐름 — 장전 뒤 좌표 확인·터치·전달 순서로 통과하고 60초 뒤 파일을 지운다`() {
        val cacheDir = Files.createTempDirectory("kkabi-chooser-plan-ok").toFile()
        try {
            var now = 1_000_000L
            val controller = FileUploadController(clock = { now })
            val staged = UploadFilePolicy.stageFile(cacheDir, id, "photo.png", "PNGDATA".toByteArray())!!
            val finishes = ArrayList<FileUploadController.Finish>()
            val seq = FileChooserTriggerPlan.Sequence()

            val arm = controller.arm(id, "photo.png", staged.absolutePath, 15_000L) { finishes += it }
            val pending = (arm as FileUploadController.ArmResult.Armed).pending
            assertTrue(seq.advanceTo(Stage.ARMED))

            // JS 좌표 확인(같은 시각) → 실제 터치 dispatch 전에 DISPATCHED 기록.
            val target = FileChooserTriggerPlan.resolveTarget(page(), info, 0, 0) as Target.Ready
            assertEquals(540f, target.point.web.x)
            assertTrue(seq.advanceTo(Stage.RESOLVED))
            assertTrue(seq.advanceTo(Stage.DISPATCHED))

            // ACTION_UP 때 onShowFileChooser가 장전된 파일을 받아 전달한다.
            now += 50L
            val decision = controller.onShowFileChooser()
            assertTrue(decision is FileUploadController.ChooserDecision.Deliver)
            assertEquals(pending, (decision as FileUploadController.ChooserDecision.Deliver).pending)
            controller.onDeliveryResult(id, succeeded = true)
            assertTrue(seq.advanceTo(Stage.DELIVERED))
            assertEquals(listOf("armed", "resolved", "dispatched", "delivered"), seq.wires)
            assertEquals(1, finishes.size)
            assertTrue(finishes[0] is FileUploadController.Finish.Delivered)
            assertTrue("WebView가 읽어 갈 시간을 남긴다", staged.exists())

            now += UploadFilePolicy.TEMP_DELETE_DELAY_MS
            assertEquals(1, controller.purgeDueCleanups())
            assertFalse(staged.exists())
        } finally {
            cacheDir.deleteRecursively()
        }
    }

    @Test
    fun `실제 터치 뒤 선택기가 열리지 않으면 타임아웃으로 정리하고 늦은 선택기는 null로 해제한다`() {
        val cacheDir = Files.createTempDirectory("kkabi-chooser-plan-timeout").toFile()
        try {
            var now = 1_000_000L
            val controller = FileUploadController(clock = { now })
            val staged = UploadFilePolicy.stageFile(cacheDir, id2, "late.png", "PNGDATA".toByteArray())!!
            val finishes = ArrayList<FileUploadController.Finish>()
            val seq = FileChooserTriggerPlan.Sequence()
            val arm = controller.arm(id2, "late.png", staged.absolutePath, 15_000L) { finishes += it }
            val pending = (arm as FileUploadController.ArmResult.Armed).pending
            seq.advanceTo(Stage.ARMED)
            seq.advanceTo(Stage.RESOLVED)
            seq.advanceTo(Stage.DISPATCHED)

            // arm 시각부터 timeoutMs 뒤 실행기 타임아웃 러너블이 expire를 부른다.
            now += pending.timeoutMs
            assertTrue(controller.expire(id2))
            assertNull(controller.pending)
            assertEquals(1, finishes.size)
            val failed = finishes[0] as FileUploadController.Finish.Failed
            assertTrue(failed.reason.contains("시간 초과"))
            assertFalse("실패 경로는 임시 파일을 즉시 지운다", staged.exists())
            assertEquals(FileUploadController.ChooserDecision.ReleaseNull, controller.onShowFileChooser())
        } finally {
            cacheDir.deleteRecursively()
        }
    }

    @Test
    fun `터치 직후 취소되면 장전을 풀고 임시 파일을 지우며 늦은 선택기는 null로 해제한다`() {
        val cacheDir = Files.createTempDirectory("kkabi-chooser-plan-cancel").toFile()
        try {
            val now = 1_000_000L
            val controller = FileUploadController(clock = { now })
            val staged = UploadFilePolicy.stageFile(cacheDir, id3, "cancel.png", "PNGDATA".toByteArray())!!
            val finishes = ArrayList<FileUploadController.Finish>()
            val seq = FileChooserTriggerPlan.Sequence()
            controller.arm(id3, "cancel.png", staged.absolutePath, 15_000L) { finishes += it }
            seq.advanceTo(Stage.ARMED)
            seq.advanceTo(Stage.RESOLVED)
            seq.advanceTo(Stage.DISPATCHED)

            // poller 가드 타임아웃·서비스 중지가 실행기를 취소하면 cancelActive로 정리한다.
            assertTrue(controller.cancelActive(id3, "명령 실행이 취소되었습니다"))
            assertNull(controller.pending)
            assertEquals(1, finishes.size)
            assertTrue(finishes[0] is FileUploadController.Finish.Failed)
            assertFalse(staged.exists())
            // 터치가 만든 늦은 파일 선택기 요청은 반드시 ReleaseNull로 해제된다.
            assertEquals(FileUploadController.ChooserDecision.ReleaseNull, controller.onShowFileChooser())
        } finally {
            cacheDir.deleteRecursively()
        }
    }
}

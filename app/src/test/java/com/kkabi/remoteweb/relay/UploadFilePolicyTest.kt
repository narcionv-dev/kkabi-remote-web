package com.kkabi.remoteweb.relay

import org.junit.Assert.assertArrayEquals
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test
import java.io.File
import java.nio.file.Files
import java.util.Base64

/**
 * v0.8.0 원격 파일 업로드 정책 단위 테스트 —
 * 파일명 정제(경로 탈출 차단)·MIME/용량 거부·base64·`upload_file` 인자 검증·임시 파일 저장/정리.
 */
class UploadFilePolicyTest {

    private val sampleId = "0123456789abcdef0123456789abcdef"

    // ---- 파일명 정제 -------------------------------------------------------

    @Test
    fun `경로 탈출 파일명은 마지막 조각만 남긴다`() {
        assertEquals("passwd", UploadFilePolicy.sanitizeFileName("../../etc/passwd"))
        assertEquals("evil.txt", UploadFilePolicy.sanitizeFileName("..\\..\\evil.txt"))
        assertEquals("passwd", UploadFilePolicy.sanitizeFileName("/etc/passwd"))
        assertEquals("file", UploadFilePolicy.sanitizeFileName("../../"))
        assertEquals("file", UploadFilePolicy.sanitizeFileName(".."))
        assertEquals("file", UploadFilePolicy.sanitizeFileName("."))
        assertEquals("file", UploadFilePolicy.sanitizeFileName(null))
        assertEquals("file", UploadFilePolicy.sanitizeFileName(""))
        assertEquals("file", UploadFilePolicy.sanitizeFileName("   "))
        assertEquals("file", UploadFilePolicy.sanitizeFileName("   ...   "))
    }

    @Test
    fun `제어문자와 예약 문자를 지우고 바꾼다`() {
        assertEquals("b_c_d_.png", UploadFilePolicy.sanitizeFileName("\u0000a/b:c*d?.png"))
        assertEquals("a_b_c_d_e.txt", UploadFilePolicy.sanitizeFileName("a<b>c|d\"e.txt"))
        assertEquals("tabname.txt", UploadFilePolicy.sanitizeFileName("tab\u0009name.txt"))
        assertEquals("hidden", UploadFilePolicy.sanitizeFileName("  .hidden  "))
        assertEquals("photo.JPG", UploadFilePolicy.sanitizeFileName("  photo.JPG  "))
        assertEquals("안경 견적서.pdf", UploadFilePolicy.sanitizeFileName("안경 견적서.pdf"))
    }

    @Test
    fun `긴 파일명은 확장자를 지키며 120자로 줄인다`() {
        val long = UploadFilePolicy.sanitizeFileName("a".repeat(200) + ".jpeg")
        assertEquals(UploadFilePolicy.MAX_SANITIZED_FILENAME_LENGTH, long.length)
        assertTrue(long.endsWith(".jpeg"))
        val longNoExt = UploadFilePolicy.sanitizeFileName("b".repeat(300))
        assertEquals(UploadFilePolicy.MAX_SANITIZED_FILENAME_LENGTH, longNoExt.length)
    }

    // ---- MIME 화이트리스트 ---------------------------------------------------

    @Test
    fun `MIME은 소문자로 맞추고 파라미터를 떼어 허용 목록과 비교한다`() {
        assertEquals("image/jpeg", UploadFilePolicy.normalizeMime("IMAGE/JPEG; charset=utf-8"))
        assertEquals("image/png", UploadFilePolicy.normalizeMime(" image/png "))
        assertEquals("image/webp", UploadFilePolicy.normalizeMime("image/webp"))
        assertEquals("application/pdf", UploadFilePolicy.normalizeMime("application/pdf"))
        assertEquals("text/plain", UploadFilePolicy.normalizeMime("text/plain"))

        assertNull(UploadFilePolicy.normalizeMime("image/gif"))
        assertNull(UploadFilePolicy.normalizeMime("text/html"))
        assertNull(UploadFilePolicy.normalizeMime("application/x-msdownload"))
        assertNull(UploadFilePolicy.normalizeMime(""))
        assertNull(UploadFilePolicy.normalizeMime(null))
        assertEquals(
            listOf("image/jpeg", "image/png", "image/webp", "application/pdf", "text/plain"),
            UploadFilePolicy.ALLOWED_MIME_TYPES,
        )
    }

    // ---- upload_file 인자 검증 -----------------------------------------------

    private fun validArgs(): Map<String, Any?> = mapOf(
        "file_id" to sampleId,
        "filename" to "../../사진.png",
        "mime" to "IMAGE/PNG; charset=utf-8",
        "selector" to "#file-input",
        "timeout_ms" to 20_000,
    )

    @Test
    fun `upload_file 인자 검증은 정상 인자를 통과시킨다`() {
        assertNull(UploadFilePolicy.validateCommandArgs(validArgs()))
        assertNull(UploadFilePolicy.validateCommandArgs(validArgs() - "selector" - "timeout_ms"))
        assertNull(UploadFilePolicy.validateCommandArgs(validArgs() - "timeout_ms" + ("timeoutMs" to 15_000)))
        assertTrue(UploadFilePolicy.isValidFileId(sampleId))
    }

    @Test
    fun `file_id는 32자리 소문자 16진수만 허용한다`() {
        for (bad in listOf(
            "ABCDEF0123456789abcdef0123456789",
            "0123456789abcdef0123456789abcde",
            "0123456789abcdef0123456789abcdef0",
            "zzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzz",
            "not-a-file-id",
            "",
        )) {
            assertFalse("거부돼야 한다: $bad", UploadFilePolicy.isValidFileId(bad))
            assertNotNull(UploadFilePolicy.validateCommandArgs(validArgs() + ("file_id" to bad)))
        }
        assertNotNull(UploadFilePolicy.validateCommandArgs(validArgs() - "file_id"))
        assertNotNull(UploadFilePolicy.validateCommandArgs(validArgs() + ("file_id" to 123)))
    }

    @Test
    fun `filename과 mime이 없거나 허용 밖이면 거부한다`() {
        for (bad in listOf("", "   ", "a".repeat(UploadFilePolicy.MAX_FILENAME_LENGTH + 1))) {
            assertNotNull("filename=$bad", UploadFilePolicy.validateCommandArgs(validArgs() + ("filename" to bad)))
        }
        assertNotNull(UploadFilePolicy.validateCommandArgs(validArgs() - "filename"))
        assertNotNull(UploadFilePolicy.validateCommandArgs(validArgs() + ("filename" to 42)))

        for (bad in listOf("image/gif", "text/html", "application/octet-stream", "", null)) {
            assertNotNull("mime=$bad", UploadFilePolicy.validateCommandArgs(validArgs() + ("mime" to bad)))
        }
        assertNotNull(UploadFilePolicy.validateCommandArgs(validArgs() - "mime"))
    }

    @Test
    fun `selector와 timeout_ms 범위를 검사한다`() {
        assertNotNull(UploadFilePolicy.validateCommandArgs(validArgs() + ("selector" to "")))
        assertNotNull(UploadFilePolicy.validateCommandArgs(validArgs() + ("selector" to "   ")))
        assertNotNull(UploadFilePolicy.validateCommandArgs(validArgs() + ("selector" to 42)))
        assertNotNull(UploadFilePolicy.validateCommandArgs(validArgs() + ("selector" to "a".repeat(UploadFilePolicy.MAX_SELECTOR_LENGTH + 1))))

        assertNotNull(UploadFilePolicy.validateCommandArgs(validArgs() + ("timeout_ms" to 999)))
        assertNotNull(UploadFilePolicy.validateCommandArgs(validArgs() + ("timeout_ms" to 30_001)))
        assertNotNull(UploadFilePolicy.validateCommandArgs(validArgs() + ("timeout_ms" to 15_000.5)))
        assertNotNull(UploadFilePolicy.validateCommandArgs(validArgs() + ("timeout_ms" to "15000")))
        assertNotNull(UploadFilePolicy.validateCommandArgs(validArgs() + ("timeoutMs" to 0)))
        assertNull(UploadFilePolicy.validateCommandArgs(validArgs() + ("timeout_ms" to 30_000)))
        assertNull(UploadFilePolicy.validateCommandArgs(validArgs() + ("timeout_ms" to 1_000)))
    }

    @Test
    fun `v0_8_1 — 제어문자·짝 없는 서로게이트·혼합 MIME·허용 밖 키·본문을 거부한다`() {
        // 정상 경계값은 통과한다.
        assertNull(UploadFilePolicy.validateCommandArgs(validArgs() + ("filename" to "a".repeat(UploadFilePolicy.MAX_FILENAME_LENGTH))))
        assertNull(UploadFilePolicy.validateCommandArgs(validArgs() + ("selector" to "a".repeat(UploadFilePolicy.MAX_SELECTOR_LENGTH))))
        assertNull(UploadFilePolicy.validateCommandArgs(validArgs() + ("size" to 1)))
        assertNull(UploadFilePolicy.validateCommandArgs(validArgs() + ("size" to UploadFilePolicy.MAX_FILE_BYTES)))
        assertNull(UploadFilePolicy.validateCommandArgs(validArgs() + ("timeout_ms" to 15_000) + ("timeoutMs" to 15_000)))
        assertNull(UploadFilePolicy.validateCommandArgs(validArgs() + ("mime" to "Application/PDF; x=1")))
        assertNull(UploadFilePolicy.validateCommandArgs(validArgs() + ("mime" to "text/plain; charset=\"utf-8\"")))

        val bad: List<Pair<String, Map<String, Any?>>> = listOf(
            "filename 개행" to (validArgs() + ("filename" to "a\nb.txt")),
            "filename NUL" to (validArgs() + ("filename" to "a\u0000b.txt")),
            "filename DEL" to (validArgs() + ("filename" to "a\u007fb.txt")),
            "filename 짝 없는 서로게이트" to (validArgs() + ("filename" to "a\ud800.txt")),
            "selector NUL" to (validArgs() + ("selector" to "#a\u0000b")),
            "selector 개행" to (validArgs() + ("selector" to "#a\nb")),
            "selector 짝 없는 서로게이트" to (validArgs() + ("selector" to "#a\udc00b")),
            "mime 혼합" to (validArgs() + ("mime" to "image/png, image/jpeg")),
            "mime 공백 혼합" to (validArgs() + ("mime" to "image/png text/plain")),
            "mime 빈 파라미터" to (validArgs() + ("mime" to "image/png;")),
            "mime 오류 파라미터" to (validArgs() + ("mime" to "image/png; charset")),
            "mime 제어문자" to (validArgs() + ("mime" to "image/png; charset=ut\u0000f-8")),
            "mime 과다 길이" to (validArgs() + ("mime" to ("image/png; x=" + "a".repeat(UploadFilePolicy.MAX_MIME_LENGTH)))),
            "size 0" to (validArgs() + ("size" to 0)),
            "size 음수" to (validArgs() + ("size" to -1)),
            "size 상한 초과" to (validArgs() + ("size" to UploadFilePolicy.MAX_FILE_BYTES + 1)),
            "size 소수" to (validArgs() + ("size" to 1.5)),
            "size 문자열" to (validArgs() + ("size" to "1024")),
            "timeout_ms·timeoutMs 불일치" to (validArgs() + ("timeout_ms" to 15_000) + ("timeoutMs" to 20_000)),
            "파일 본문 data" to (validArgs() + ("data" to "QUJD")),
            "허용 밖 키" to (validArgs() + ("extra" to "nope")),
        )
        for ((label, args) in bad) {
            assertNotNull("거부돼야 한다: $label", UploadFilePolicy.validateCommandArgs(args))
        }
        assertEquals("text/plain", UploadFilePolicy.normalizeMime("text/plain; charset=\"utf-8\""))
        assertNull(UploadFilePolicy.validateCommandArgs(validArgs() + ("mime" to "text/plain; charset=\"utf-8\"")))
    }

    @Test
    fun `timeout_ms는 기본 15초이고 허용 범위로 맞춘다`() {
        assertEquals(15_000L, UploadFilePolicy.resolveTimeoutMs(emptyMap()))
        assertEquals(20_000L, UploadFilePolicy.resolveTimeoutMs(mapOf("timeout_ms" to 20_000)))
        assertEquals(18_000L, UploadFilePolicy.resolveTimeoutMs(mapOf("timeoutMs" to 18_000)))
        assertEquals(1_000L, UploadFilePolicy.resolveTimeoutMs(mapOf("timeout_ms" to 5)))
        assertEquals(30_000L, UploadFilePolicy.resolveTimeoutMs(mapOf("timeout_ms" to 999_999)))
        assertEquals(15_000L, UploadFilePolicy.resolveTimeoutMs(mapOf("timeout_ms" to "nope")))
    }

    // ---- base64 -------------------------------------------------------------

    @Test
    fun `표준 base64를 엄격하게 디코드한다`() {
        val text = "안녕하세요, 원격 파일 업로드 hello world 0123456789"
        val bytes = text.toByteArray(Charsets.UTF_8)
        val encoded = Base64.getEncoder().encodeToString(bytes)
        assertArrayEquals(bytes, UploadFilePolicy.decodeBase64(encoded))
        assertEquals(bytes.size, UploadFilePolicy.decodedSize(encoded))

        assertArrayEquals(byteArrayOf(0x4D), UploadFilePolicy.decodeBase64("TQ=="))
        assertArrayEquals("Ma".toByteArray(), UploadFilePolicy.decodeBase64("TWE="))
        assertArrayEquals(byteArrayOf(1, 2, 3), UploadFilePolicy.decodeBase64("AQID"))
    }

    @Test
    fun `잘못된 base64와 4MB 초과는 거부한다`() {
        assertNull(UploadFilePolicy.decodeBase64(""))
        assertNull(UploadFilePolicy.decodeBase64("abc"))
        assertNull(UploadFilePolicy.decodeBase64("not base64!"))
        assertNull(UploadFilePolicy.decodeBase64("===="))
        assertNull(UploadFilePolicy.decodeBase64("TQ=A"))
        assertNull(UploadFilePolicy.decodedSize("A".repeat(UploadFilePolicy.MAX_BASE64_CHARS + 4)))

        // 정확히 4MiB(패딩 포함 최대 길이)는 통과, 한 글자라도 크면 거부
        val exact = "A".repeat(UploadFilePolicy.MAX_BASE64_CHARS - 2) + "=="
        assertEquals(UploadFilePolicy.MAX_FILE_BYTES, UploadFilePolicy.decodedSize(exact))
        assertNotNull(UploadFilePolicy.decodeBase64(exact))
        assertNull(UploadFilePolicy.decodedSize(exact + "AAAA"))
    }

    // ---- GET file 응답 검증 ---------------------------------------------------

    private fun downloadBody(
        fileId: String = sampleId,
        filename: String = "../../사진.png",
        mime: String = "image/png",
        bytes: ByteArray = "PNGDATA".toByteArray(),
        size: Int = bytes.size,
        data: String = Base64.getEncoder().encodeToString(bytes),
        ok: Boolean = true,
    ): String = Json.stringify(
        linkedMapOf(
            "ok" to ok,
            "file_id" to fileId,
            "filename" to filename,
            "mime" to mime,
            "size" to size,
            "data" to data,
        ),
    )

    @Test
    fun `내려받기 응답을 검증하고 파일명을 정제한다`() {
        val bytes = "PNGDATA".toByteArray()
        val parsed = UploadFilePolicy.parseDownloadResponse(downloadBody(bytes = bytes), sampleId)
        assertTrue(parsed is UploadFilePolicy.DownloadResult.Ok)
        val ok = parsed as UploadFilePolicy.DownloadResult.Ok
        assertEquals(sampleId, ok.fileId)
        assertEquals("사진.png", ok.filename)
        assertEquals("image/png", ok.mime)
        assertEquals(bytes.size, ok.size)
        assertArrayEquals(bytes, ok.bytes)

        // 한글 파일명·허용 MIME 파라미터
        val pdf = UploadFilePolicy.parseDownloadResponse(
            downloadBody(filename = "안경 견적서.pdf", mime = "Application/PDF; x=1", bytes = "%PDF".toByteArray()),
            sampleId,
        )
        assertTrue(pdf is UploadFilePolicy.DownloadResult.Ok)
        assertEquals("안경 견적서.pdf", (pdf as UploadFilePolicy.DownloadResult.Ok).filename)
        assertEquals("application/pdf", pdf.mime)
    }

    @Test
    fun `내려받기 응답이 잘못되면 거부한다`() {
        val failed = listOf(
            UploadFilePolicy.parseDownloadResponse(null, sampleId),
            UploadFilePolicy.parseDownloadResponse("", sampleId),
            UploadFilePolicy.parseDownloadResponse("not json", sampleId),
            UploadFilePolicy.parseDownloadResponse("[]", sampleId),
            UploadFilePolicy.parseDownloadResponse(downloadBody(ok = false), sampleId),
            // file_id 불일치·형식 오류
            UploadFilePolicy.parseDownloadResponse(downloadBody(fileId = "ffffffffffffffffffffffffffffffff"), sampleId),
            UploadFilePolicy.parseDownloadResponse(downloadBody(fileId = "BAD"), sampleId),
            // MIME 화이트리스트 밖
            UploadFilePolicy.parseDownloadResponse(downloadBody(mime = "image/gif"), sampleId),
            UploadFilePolicy.parseDownloadResponse(downloadBody(mime = "text/html"), sampleId),
            // 본문 없음·형식 오류·크기 불일치
            UploadFilePolicy.parseDownloadResponse(downloadBody(data = ""), sampleId),
            UploadFilePolicy.parseDownloadResponse(downloadBody(data = "%%%"), sampleId),
            UploadFilePolicy.parseDownloadResponse(downloadBody(size = 999), sampleId),
            // 응답 상한 초과
            UploadFilePolicy.parseDownloadResponse("x".repeat(UploadFilePolicy.MAX_DOWNLOAD_BODY_CHARS + 1), sampleId),
        )
        for ((index, result) in failed.withIndex()) {
            assertTrue("#$index 실패여야 한다: $result", result is UploadFilePolicy.DownloadResult.Failed)
        }
    }

    // ---- 임시 파일 저장·정리 ----------------------------------------------------

    private fun tempCacheDir(): File = Files.createTempDirectory("kkabi-upload-test").toFile()

    @Test
    fun `임시 파일은 앱 캐시 remote_upload 아래에만 저장하고 경로 탈출을 막는다`() {
        val cacheDir = tempCacheDir()
        val bytes = "hello".toByteArray()
        val staged = UploadFilePolicy.stageFile(cacheDir, sampleId, "../../evil.txt", bytes)
        assertNotNull(staged)
        val root = File(cacheDir, UploadFilePolicy.TEMP_DIR_NAME)
        val expected = File(File(root, sampleId), "evil.txt")
        assertEquals(expected.canonicalPath, staged!!.canonicalPath)
        assertArrayEquals(bytes, staged.readBytes())
        assertTrue(UploadFilePolicy.isInside(root, staged))

        // 저장 위치는 항상 cacheDir/remote_upload/<file_id>/<name>
        assertEquals(root.canonicalPath, staged.parentFile!!.parentFile!!.canonicalPath)
        assertEquals(sampleId, staged.parentFile!!.name)

        // 잘못된 id·빈 파일·초과 파일은 저장하지 않는다
        assertNull(UploadFilePolicy.stageFile(cacheDir, "BAD-ID", "a.txt", bytes))
        assertNull(UploadFilePolicy.stageFile(cacheDir, sampleId, "a.txt", ByteArray(0)))
        assertNull(UploadFilePolicy.stageFile(cacheDir, sampleId, "a.txt", ByteArray(UploadFilePolicy.MAX_FILE_BYTES + 1)))

        // 임시 폴더 밖의 파일은 isInside가 거부한다
        val outside = File(cacheDir, "outside.txt")
        outside.writeText("keep")
        assertFalse(UploadFilePolicy.isInside(root, outside))
        assertFalse(UploadFilePolicy.deleteStagedFile(root, outside))
        assertTrue(outside.exists())
        assertFalse(UploadFilePolicy.deleteStagedFile(root, File(root, "../outside.txt")))
        assertTrue(outside.exists())

        cacheDir.deleteRecursively()
    }

    @Test
    fun `임시 파일을 지우면 빈 file_id 폴더도 함께 정리한다`() {
        val cacheDir = tempCacheDir()
        val root = File(cacheDir, UploadFilePolicy.TEMP_DIR_NAME)
        val staged = UploadFilePolicy.stageFile(cacheDir, sampleId, "photo.png", "x".toByteArray())!!
        val fileIdDir = staged.parentFile!!
        assertTrue(staged.exists())

        assertTrue(UploadFilePolicy.deleteStagedFile(root, staged))
        assertFalse(staged.exists())
        assertFalse("빈 file_id 폴더도 지운다", fileIdDir.exists())
        assertTrue(root.exists())
        // 없는 파일을 다시 지워도 성공(멱등)
        assertTrue(UploadFilePolicy.deleteStagedFile(root, staged))

        cacheDir.deleteRecursively()
    }

    @Test
    fun `앱 시작 시 24시간 넘은 고아 임시 파일만 정리한다`() {
        val cacheDir = tempCacheDir()
        val root = File(cacheDir, UploadFilePolicy.TEMP_DIR_NAME)
        val now = System.currentTimeMillis()
        val old = UploadFilePolicy.stageFile(cacheDir, "11111111111111111111111111111111", "old.txt", "old".toByteArray())!!
        // 고아 파일(디렉터리)의 수정 시각을 25시간 전으로 되돌린다
        old.setLastModified(now - 25 * 60 * 60 * 1000L)
        old.parentFile!!.setLastModified(now - 25 * 60 * 60 * 1000L)
        val fresh = UploadFilePolicy.stageFile(cacheDir, "22222222222222222222222222222222", "fresh.txt", "new".toByteArray())!!

        val removed = UploadFilePolicy.pruneOrphans(root, now)
        assertEquals(1, removed)
        assertFalse(old.exists())
        assertFalse(old.parentFile!!.exists())
        assertTrue(fresh.exists())

        // 임시 폴더가 없으면 아무 것도 하지 않는다
        assertEquals(0, UploadFilePolicy.pruneOrphans(File(cacheDir, "missing"), now))
        cacheDir.deleteRecursively()
    }
}

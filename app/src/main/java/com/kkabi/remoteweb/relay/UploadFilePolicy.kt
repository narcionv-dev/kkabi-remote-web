package com.kkabi.remoteweb.relay

import java.io.File

/**
 * 원격 파일 업로드(v0.8.0) 정책 — 순수 Kotlin(Android API 없음).
 *
 * 흐름: 원격이 `POST /upload`로 파일을 올려 받은 `file_id`로 `upload_file` 명령을 보내면,
 * 앱은 Worker `GET /file/:id`(Bearer)로 파일을 한 번 받아 앱 전용 캐시
 * (`cacheDir/remote_upload/<file_id>/<정제된 이름>`)에 내려놓고 `WebChromeClient.onShowFileChooser`의
 * `ValueCallback<Array<Uri>>`로 WebView에 건넨다. 그 밖의 저장소 권한은 쓰지 않는다(앱 캐시만).
 *
 * 여기서는 Worker·Android가 같은 규칙으로 **두 번** 검증하는 값들(파일명 정제·MIME 화이트리스트·
 * 용량 상한·base64·file_id)을 한 곳에 모아 단위 테스트한다. 토큰·URL은 이 파일에 없다.
 */
object UploadFilePolicy {

    /** 내려받는 파일 원본 바이트 상한(4 MiB) — Worker의 `MAX_UPLOAD_FILE_BYTES`와 같은 값. */
    const val MAX_FILE_BYTES = 4 * 1024 * 1024

    /** 표준 base64 문자열 최대 길이(4 MiB 원본 기준, 패딩 포함). */
    const val MAX_BASE64_CHARS = ((MAX_FILE_BYTES + 2) / 3) * 4

    /** `GET /file/:id` 응답 JSON 본문 상한 — base64 + 메타데이터 여유. */
    const val MAX_DOWNLOAD_BODY_CHARS = MAX_BASE64_CHARS + 16 * 1024

    val ALLOWED_MIME_TYPES: List<String> = listOf(
        "image/jpeg",
        "image/png",
        "image/webp",
        "application/pdf",
        "text/plain",
    )

    /** `upload_file.timeout_ms`(파일 선택기 대기 상한) 기본·허용 범위 — Worker와 같은 값. */
    const val DEFAULT_TIMEOUT_MS = 15_000L
    const val MIN_TIMEOUT_MS = 1_000L
    const val MAX_TIMEOUT_MS = 30_000L

    /** 업로드 명령의 원본 `filename` 상한(정제 전). */
    const val MAX_FILENAME_LENGTH = 255
    /** 정제 뒤 저장·결과에 쓰는 파일 이름 상한. */
    const val MAX_SANITIZED_FILENAME_LENGTH = 120
    const val MAX_SELECTOR_LENGTH = 2_000
    /** MIME 원문(파라미터 포함) 상한 — Worker `MAX_UPLOAD_MIME_LENGTH`와 같은 값. */
    const val MAX_MIME_LENGTH = 128

    /** `upload_file` 명령 args가 가질 수 있는 키 — 파일 본문(data)은 Worker `POST /upload`로만 보낸다. */
    private val COMMAND_ARG_KEYS = setOf(
        "file_id", "filename", "mime", "selector", "timeout_ms", "timeoutMs", "size",
    )

    /** MIME 파라미터 한 개 — `token=token` 또는 `token="quoted-safe"`만 허용한다. */
    private val MIME_PARAM_PATTERN = Regex(
        "^[A-Za-z0-9!#$&^_.+-]+=(?:[A-Za-z0-9!#$&^_.+-]+|\"[A-Za-z0-9 !#$&^_.+*/=?@\\[\\]-]*\")$",
    )

    /** `file_id`는 16바이트 랜덤의 소문자 16진수 32자리. */
    val FILE_ID_PATTERN = Regex("^[a-f0-9]{32}$")

    /** 앱 전용 캐시 안의 임시 폴더 이름. */
    const val TEMP_DIR_NAME = "remote_upload"

    /** WebView가 넘겨받은 파일을 읽어 갈 시간을 남기고 지우는 지연(ms). */
    const val TEMP_DELETE_DELAY_MS = 60_000L

    /**
     * `GET /file/:id` 404 재시도 백오프(ms) — v0.8.0 검수 보완으로 1초+2초(총 3초)에서 확장.
     * Cloudflare KV 최종일관성으로 방금 `POST /upload`한 파일이 잠시 404로 보일 수 있어(실측 45~105초),
     * 1·2·4·8·10·10·10초(총 45초) 동안 최대 7회 더 확인한다.
     */
    val FILE_FETCH_RETRY_DELAYS_MS: LongArray = longArrayOf(1_000L, 2_000L, 4_000L, 8_000L, 10_000L, 10_000L, 10_000L)

    /** 첫 조회를 포함한 최대 시도 횟수 — 백오프 개수 + 1 = 8회. */
    val FILE_FETCH_ATTEMPTS: Int = FILE_FETCH_RETRY_DELAYS_MS.size + 1

    /** 404 재시도 백오프 합(ms) = 45초. `WebCommandRunner.DOWNLOAD_TIMEOUT_MILLIS`(60초) 안에 들어온다. */
    const val FILE_FETCH_RETRY_WINDOW_MS = 45_000L

    /** 앱 시작 시 정리하는 고아 임시 파일 기준(ms) — 24시간. */
    const val ORPHAN_TTL_MS = 24 * 60 * 60 * 1000L

    fun isValidFileId(raw: String?): Boolean = raw != null && FILE_ID_PATTERN.matches(raw)

    /** 제어문자(`\u0000-\u001F`, `\u007F`)나 짝이 맞지 않는 UTF-16 서로게이트가 있는지. (Worker와 같은 규칙) */
    private fun hasControlOrUnpaired(text: String): Boolean {
        var i = 0
        while (i < text.length) {
            val code = text[i].code
            if (code < 0x20 || code == 0x7F) return true
            if (code in 0xD800..0xDBFF) {
                val next = if (i + 1 < text.length) text[i + 1].code else 0
                if (next !in 0xDC00..0xDFFF) return true
                i += 1
            } else if (code in 0xDC00..0xDFFF) {
                return true
            }
            i += 1
        }
        return false
    }

    /**
     * MIME 정규화 — 소문자·파라미터 제거 후 화이트리스트와 비교한다.
     * 허용 목록에 없거나 형식이 비정상이면 `null`.
     *
     * v0.8.1 강화: 혼합 MIME(`image/png, text/html`)·제어문자(CR/LF 등)·짝 없는 서로게이트·
     * 빈/형식 오류 파라미터(`image/png;`, `image/png; charset`)·128자 초과를 거부한다(Worker와 같은 규칙).
     */
    fun normalizeMime(raw: String?): String? {
        if (raw == null) return null
        if (raw.isEmpty() || raw.length > MAX_MIME_LENGTH) return null
        if (hasControlOrUnpaired(raw)) return null
        val parts = raw.split(';')
        val base = parts[0].trim().lowercase()
        if (base !in ALLOWED_MIME_TYPES) return null
        for (part in parts.drop(1)) {
            if (!MIME_PARAM_PATTERN.matches(part.trim())) return null
        }
        return base
    }

    /**
     * 파일명 정제 — 경로 탈출·제어문자·예약 문자를 없애 안전한 파일 이름 하나로 만든다.
     *
     * - 마지막 경로 조각만 쓴다(`../../etc/passwd` → `passwd`, `..\..\evil.txt` → `evil.txt`).
     * - 제어문자(`\u0000-\u001F`, `\u007F`)는 지우고 `< > : " | ? *`는 `_`로 바꾼다.
     * - 앞뒤 공백·점을 지워 `.`·`..`·숨김 파일 꼴을 없앤다. 남는 게 없으면 `file`.
     * - 확장자를 지키며 120자로 줄인다.
     */
    fun sanitizeFileName(raw: String?): String {
        val input = raw ?: return "file"
        val base = input.substringAfterLast('/').substringAfterLast('\\')
        val builder = StringBuilder(base.length)
        for (ch in base) {
            val code = ch.code
            if (code < 0x20 || code == 0x7F) continue
            builder.append(if (ch in RESERVED_CHARS) '_' else ch)
        }
        var cleaned = builder.toString().trim().trim('.').trim()
        if (cleaned.isEmpty() || cleaned == "." || cleaned == "..") cleaned = "file"
        return truncateKeepingExtension(cleaned, MAX_SANITIZED_FILENAME_LENGTH)
    }

    private const val RESERVED_CHARS = "<>:\"|?*"

    private fun truncateKeepingExtension(name: String, maxLength: Int): String {
        if (name.length <= maxLength) return name
        val dot = name.lastIndexOf('.')
        val hasShortExtension = dot > 0 && name.length - dot <= 16
        if (hasShortExtension) {
            val ext = name.substring(dot)
            val keep = (maxLength - ext.length).coerceAtLeast(1)
            return trimLoneHighSurrogate(name.substring(0, keep)) + ext
        }
        return trimLoneHighSurrogate(name.substring(0, maxLength))
    }

    /** UTF-16 서로게이트 쌍을 반으로 자르지 않는다. */
    private fun trimLoneHighSurrogate(text: String): String {
        if (text.isEmpty()) return text
        val last = text[text.length - 1]
        return if (last.isHighSurrogate()) text.substring(0, text.length - 1) else text
    }

    /**
     * `upload_file` 명령 인자 검증 — 문제가 있으면 이유, 없으면 null. (Worker `validateUploadCommandArgs`와 같은 규칙)
     *
     * v0.8.1 강화: 허용되지 않은 키(특히 파일 본문 `data`)·제어문자·짝 없는 서로게이트·혼합 MIME·
     * 크기 상한(`size`)·서로 다른 `timeout_ms`/`timeoutMs` 를 거부한다.
     */
    fun validateCommandArgs(args: Map<String, Any?>): String? {
        if (args["data"] != null) {
            return "upload_file 인자에는 파일 본문(data)을 넣을 수 없습니다 — POST /upload로 먼저 올리세요"
        }
        for (key in args.keys) {
            if (key !in COMMAND_ARG_KEYS) return "upload_file에는 허용되지 않은 인자가 있습니다: $key"
        }

        val fileId = args["file_id"] as? String
        if (!isValidFileId(fileId)) return "upload_file의 file_id는 32자리 소문자 16진수여야 합니다"

        val filename = args["filename"] as? String
        if (filename == null || filename.trim().isEmpty() || filename.length > MAX_FILENAME_LENGTH) {
            return "upload_file의 filename은 1~$MAX_FILENAME_LENGTH 자 문자열이어야 합니다"
        }
        if (hasControlOrUnpaired(filename)) {
            return "upload_file의 filename에는 제어문자나 잘못된 유니코드를 넣을 수 없습니다"
        }

        if (normalizeMime(args["mime"] as? String) == null) {
            return "upload_file의 mime은 ${ALLOWED_MIME_TYPES.joinToString(", ")} 중 하나여야 합니다"
        }

        if (args.containsKey("selector")) {
            val selector = args["selector"] as? String
                ?: return "upload_file의 selector는 비어 있지 않은 문자열이어야 합니다"
            if (selector.trim().isEmpty()) return "upload_file의 selector는 비어 있지 않은 문자열이어야 합니다"
            if (selector.length > MAX_SELECTOR_LENGTH) return "selector가 너무 깁니다"
            if (hasControlOrUnpaired(selector)) {
                return "upload_file의 selector에는 제어문자나 잘못된 유니코드를 넣을 수 없습니다"
            }
        }

        if (args.containsKey("size")) {
            val size = args["size"]
            val value = (size as? Number)?.toDouble()
            val whole = value?.takeIf { it.isFinite() }?.toLong()
            if (value == null || whole == null || value != whole.toDouble() || whole <= 0L || whole > MAX_FILE_BYTES) {
                return "upload_file의 size는 1~$MAX_FILE_BYTES 사이의 정수(bytes)여야 합니다"
            }
        }

        for (key in listOf("timeout_ms", "timeoutMs")) {
            if (!args.containsKey(key) || args[key] == null) continue
            val raw = (args[key] as? Number)?.toDouble()
            val timeout = raw?.takeIf { it.isFinite() }?.toLong()
            if (raw == null || timeout == null || raw != timeout.toDouble() || timeout < MIN_TIMEOUT_MS || timeout > MAX_TIMEOUT_MS) {
                return "upload_file의 $key 는 ${MIN_TIMEOUT_MS}~${MAX_TIMEOUT_MS} 사이의 정수(ms)여야 합니다"
            }
        }
        val low = (args["timeout_ms"] as? Number)?.toLong()
        val alias = (args["timeoutMs"] as? Number)?.toLong()
        if (low != null && alias != null && low != alias) {
            return "upload_file의 timeout_ms와 timeoutMs가 서로 다릅니다 — 하나만 보내세요"
        }
        return null
    }

    /** `upload_file.timeout_ms`(또는 `timeoutMs` 별칭)을 읽어 허용 범위로 맞춘다. 없으면 기본값. */
    fun resolveTimeoutMs(args: Map<String, Any?>): Long {
        val raw = (args["timeout_ms"] as? Number) ?: (args["timeoutMs"] as? Number) ?: return DEFAULT_TIMEOUT_MS
        val value = raw.toDouble()
        if (!value.isFinite()) return DEFAULT_TIMEOUT_MS
        return value.toLong().coerceIn(MIN_TIMEOUT_MS, MAX_TIMEOUT_MS)
    }

    private val BASE64_TABLE = IntArray(128) { -1 }.also { table ->
        val alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/"
        for (i in alphabet.indices) table[alphabet[i].code] = i
    }

    /**
     * 표준 base64 문자열의 디코드 크기(바이트). 형식이 틀리거나 0바이트이거나 4 MiB를 넘으면 `null`.
     * 전체 디코드를 하지 않고 길이·패딩·문자 집합만으로 먼저 계산한다.
     */
    fun decodedSize(base64: String): Int? {
        if (base64.isEmpty() || base64.length % 4 != 0) return null
        if (base64.length > MAX_BASE64_CHARS) return null
        var padding = 0
        if (base64.endsWith("==")) padding = 2 else if (base64.endsWith("=")) padding = 1
        val end = base64.length - padding
        for (i in 0 until end) {
            val code = base64[i].code
            if (code >= 128 || BASE64_TABLE[code] < 0) return null
        }
        for (i in end until base64.length) {
            if (base64[i] != '=') return null
        }
        val size = (base64.length / 4) * 3 - padding
        return if (size in 1..MAX_FILE_BYTES) size else null
    }

    /** 엄격한 표준 base64 디코드. 형식이 틀리거나 [maxBytes]를 넘으면 `null`. */
    fun decodeBase64(base64: String, maxBytes: Int = MAX_FILE_BYTES): ByteArray? {
        val size = decodedSize(base64) ?: return null
        if (size > maxBytes) return null
        val out = ByteArray(size)
        var outIndex = 0
        var i = 0
        while (i < base64.length) {
            val c0 = base64Value(base64[i])
            val c1 = base64Value(base64[i + 1])
            val ch2 = base64[i + 2]
            val ch3 = base64[i + 3]
            val c2 = if (ch2 == '=') 0 else base64Value(ch2)
            val c3 = if (ch3 == '=') 0 else base64Value(ch3)
            if (c0 < 0 || c1 < 0 || c2 < 0 || c3 < 0) return null
            val n = (c0 shl 18) or (c1 shl 12) or (c2 shl 6) or c3
            if (outIndex < size) out[outIndex++] = ((n shr 16) and 0xFF).toByte()
            if (outIndex < size) out[outIndex++] = ((n shr 8) and 0xFF).toByte()
            if (outIndex < size) out[outIndex++] = (n and 0xFF).toByte()
            i += 4
        }
        return if (outIndex == size) out else null
    }

    private fun base64Value(ch: Char): Int {
        val code = ch.code
        return if (code < 128) BASE64_TABLE[code] else -1
    }

    sealed class DownloadResult {
        data class Ok(
            val fileId: String,
            val filename: String,
            val mime: String,
            val size: Int,
            val bytes: ByteArray,
        ) : DownloadResult()

        data class Failed(val reason: String) : DownloadResult()
    }

    /**
     * Worker `GET /file/:id` 응답(JSON `{ ok, file_id, filename, mime, size, data(base64) }`)을 검증한다.
     * MIME 화이트리스트·크기 상한·base64·file_id 일치를 앱에서 한 번 더 확인한다(Worker를 믿지 않는다).
     */
    fun parseDownloadResponse(body: String?, expectedFileId: String): DownloadResult {
        val text = body?.trim().orEmpty()
        if (text.isEmpty()) return DownloadResult.Failed("파일 응답이 비어 있습니다")
        if (text.length > MAX_DOWNLOAD_BODY_CHARS) return DownloadResult.Failed("파일 응답이 너무 큽니다")

        val root = try {
            Json.parse(text)
        } catch (e: JsonParseException) {
            return DownloadResult.Failed("파일 응답이 JSON이 아닙니다")
        }
        val map = root as? Map<*, *> ?: return DownloadResult.Failed("파일 응답이 객체가 아닙니다")
        val fields = map.entries.associate { it.key.toString() to it.value }
        if (fields["ok"] != true) return DownloadResult.Failed("파일 응답이 성공이 아닙니다")

        val fileId = fields.str("file_id")
        if (!isValidFileId(fileId) || fileId != expectedFileId) {
            return DownloadResult.Failed("파일 id가 요청과 다릅니다")
        }

        val mime = normalizeMime(fields.str("mime"))
            ?: return DownloadResult.Failed("허용되지 않는 파일 형식입니다")

        val data = fields.str("data")
            ?: return DownloadResult.Failed("파일 본문(data)이 없습니다")
        if (data.length > MAX_BASE64_CHARS) return DownloadResult.Failed("파일이 너무 큽니다")

        val declaredSize = (fields["size"] as? Number)?.toDouble()?.takeIf { it.isFinite() && it == it.toLong().toDouble() }?.toLong()
        val bytes = decodeBase64(data) ?: return DownloadResult.Failed("파일 데이터가 올바른 base64가 아니거나 4MB를 넘습니다")
        if (bytes.isEmpty() || bytes.size > MAX_FILE_BYTES) return DownloadResult.Failed("파일 크기가 허용 범위를 벗어났습니다")
        if (declaredSize != null && declaredSize != bytes.size.toLong()) {
            return DownloadResult.Failed("파일 크기가 응답 메타와 다릅니다")
        }

        return DownloadResult.Ok(
            fileId = fileId,
            filename = sanitizeFileName(fields.str("filename")),
            mime = mime,
            size = bytes.size,
            bytes = bytes,
        )
    }

    /**
     * 내려받은 바이트를 앱 전용 캐시 `cacheDir/remote_upload/<file_id>/<정제된 이름>`에 저장한다.
     * 경로 탈출(정규화 경로가 임시 폴더 밖)이나 쓰기 실패면 정리하고 `null`.
     */
    fun stageFile(cacheDir: File, fileId: String, rawFilename: String?, bytes: ByteArray): File? {
        if (!isValidFileId(fileId)) return null
        if (bytes.isEmpty() || bytes.size > MAX_FILE_BYTES) return null
        val root = File(cacheDir, TEMP_DIR_NAME)
        val dir = File(root, fileId)
        val target = File(dir, sanitizeFileName(rawFilename))
        if (!isInside(root, target)) return null
        return try {
            if (!dir.isDirectory && !dir.mkdirs()) return null
            target.writeBytes(bytes)
            target
        } catch (e: Exception) {
            runCatching { target.delete() }
            null
        }
    }

    /** [candidate]의 정규화 경로가 [root] 폴더 **안**인가(경로 탈출·심볼릭 링크 방어). */
    fun isInside(root: File, candidate: File): Boolean = try {
        val rootPath = root.canonicalPath.trimEnd(File.separatorChar) + File.separatorChar
        val candidatePath = candidate.canonicalPath
        candidatePath.startsWith(rootPath) && candidatePath.length > rootPath.length
    } catch (e: Exception) {
        false
    }

    /** 임시 파일 하나를 지우고, 비어 있는 `<file_id>` 폴더도 함께 정리한다. 임시 폴더 밖은 건드리지 않는다. */
    fun deleteStagedFile(root: File, file: File): Boolean {
        if (!isInside(root, file)) return false
        val deleted = runCatching { !file.exists() || file.delete() }.getOrDefault(false)
        val parent = file.parentFile
        if (parent != null && isInside(root, parent)) {
            runCatching { if (parent.list()?.isEmpty() == true) parent.delete() }
        }
        return deleted
    }

    /**
     * 앱 시작 시 고아 임시 파일 정리 — `cacheDir/remote_upload/` 아래에서 마지막 수정이
     * [ttlMs](기본 24시간)보다 오래된 항목을 재귀적으로 지운다. 지운 항목 수를 돌려준다.
     */
    fun pruneOrphans(root: File, now: Long, ttlMs: Long = ORPHAN_TTL_MS): Int {
        if (!root.isDirectory) return 0
        val children = root.listFiles() ?: return 0
        var removed = 0
        for (child in children) {
            if (!isInside(root, child)) continue
            val newest = newestModified(child)
            if (now - newest <= ttlMs) continue
            if (deleteRecursivelyInside(root, child)) removed += 1
        }
        return removed
    }

    private fun newestModified(target: File): Long {
        var newest = runCatching { target.lastModified() }.getOrDefault(0L)
        val children = target.listFiles()
        if (children != null) {
            for (child in children) newest = maxOf(newest, newestModified(child))
        }
        return newest
    }

    private fun deleteRecursivelyInside(root: File, target: File): Boolean {
        if (!isInside(root, target)) return false
        val children = target.listFiles()
        if (children != null) {
            for (child in children) deleteRecursivelyInside(root, child)
        }
        return runCatching { target.delete() }.getOrDefault(false)
    }
}

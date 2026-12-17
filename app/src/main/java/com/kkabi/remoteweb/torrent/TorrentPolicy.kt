package com.kkabi.remoteweb.torrent

import com.kkabi.remoteweb.relay.Json
import java.io.File
import java.net.URI
import java.net.URLDecoder
import java.nio.file.Files
import java.util.Locale
import kotlin.math.ceil
import kotlin.math.roundToInt

/**
 * 원격 토렌트의 순수 정책 — Android 클래스에 기대지 않아 JVM 단위 테스트로 그대로 검증한다.
 *
 * 담당(설계 `AI/DESIGN-torrent.md` §3.1·§5·§7·§8):
 * - 소스 URI(마그넷 v1/v2·HTTPS `.torrent` URL) 검증 — Worker `validateArgs`와 같은 규칙
 * - 작업 id·표시 이름 정규화, 경로 탈출 차단
 * - 동시 작업·용량·여유 공간 상한, Wi‑Fi 전용 판단
 * - 요약 문구·속도/용량 표기
 * - 민감 정보 마스킹(`redactUri`·`maskSensitive`·`logLine`)과 `tasks.json` 안전 직렬화
 *
 * **민감 정보 규칙**: 마그넷의 `tr=`에는 트래커 passkey가 들어갈 수 있다. 원본 URI는
 * 엔진 입력에만 쓰고, 저장·로그·결과·알림으로 나가는 문자열은 반드시 이 객체의 마스킹을 거친다.
 */
object TorrentPolicy {

    private val ID_PATTERN = Regex("^[a-f0-9]{12}$")
    private val MAGNET_XT_BTIH = Regex("^urn:btih:(?:[0-9a-fA-F]{40}|[A-Za-z2-7]{32})$", RegexOption.IGNORE_CASE)
    private val MAGNET_XT_BTMH = Regex("^urn:btmh:1220[0-9a-fA-F]{64}$", RegexOption.IGNORE_CASE)
    private val MAGNET_URI_START = Regex("^magnet:\\?", RegexOption.IGNORE_CASE)
    private val MAGNET_SCHEME = Regex("^magnet:", RegexOption.IGNORE_CASE)
    private val HTTPS_START = Regex("^https://", RegexOption.IGNORE_CASE)
    private val BAD_CHARS = Regex("[\\s\\u0000-\\u001F\\u007F]")
    private val CONTROL_CHARS = Regex("[\\u0000-\\u001F\\u007F]")
    private val SPACES = Regex("\\s+")
    private val WINDOWS_RESERVED = Regex("^(con|prn|aux|nul|com[1-9]|lpt[1-9])(\\..*)?$", RegexOption.IGNORE_CASE)
    private val MAGNET_IN_TEXT = Regex("magnet:\\?[^\\s\"'<>]+", RegexOption.IGNORE_CASE)
    private val URL_IN_TEXT = Regex("https?://[^\\s\"'<>]+", RegexOption.IGNORE_CASE)
    private val SECRET_QUERY = Regex(
        "((?:^|[?&;\\s/])(?:tr(?:\\.\\d+)?|passkey|key|auth|token|password|user|username)=)[^&\\s\"'<>]*",
        RegexOption.IGNORE_CASE,
    )
    private const val BASE32_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567"

    /** 자동 일시정지 이유 — Wi‑Fi 끊김(복귀 시 자동 재개 대상). */
    const val ERROR_WIFI_LOST = "Wi‑Fi 끊김으로 일시정지"

    /** 자동 일시정지 이유 — 저장소 여유 공간 부족(자동 재개하지 않는다). */
    const val ERROR_LOW_SPACE = "저장소 여유 공간 부족"

    /** 서비스 재시작 뒤 복구된 작업의 상태. 완료·오류·사용자가 멈춘 작업은 그대로 둔다. */
    fun recoveredState(state: TorrentState): TorrentState = when (state) {
        TorrentState.COMPLETED, TorrentState.ERROR, TorrentState.PAUSED, TorrentState.INTERRUPTED -> state
        TorrentState.METADATA, TorrentState.DOWNLOADING, TorrentState.QUEUED -> TorrentState.INTERRUPTED
    }

    // ---- 검증 -----------------------------------------------------------------

    sealed class SourceCheck {
        data class Valid(val source: TorrentSource) : SourceCheck()
        data class Invalid(val reason: String) : SourceCheck()
    }

    /** 마그넷(`magnet:?…`) 또는 HTTPS `.torrent` URL을 검증하고 분류한다. */
    fun checkSource(raw: String?): SourceCheck {
        if (raw.isNullOrEmpty()) return SourceCheck.Invalid("torrent_add에는 uri가 필요합니다")

        if (MAGNET_SCHEME.containsMatchIn(raw)) {
            if (raw.length > TorrentLimits.MAX_MAGNET_URI_LENGTH) {
                return SourceCheck.Invalid("마그넷 주소가 너무 깁니다(최대 ${TorrentLimits.MAX_MAGNET_URI_LENGTH}자)")
            }
            if (BAD_CHARS.containsMatchIn(raw)) {
                return SourceCheck.Invalid("마그넷 주소에는 공백·제어문자를 넣을 수 없습니다")
            }
            if (!MAGNET_URI_START.containsMatchIn(raw)) {
                return SourceCheck.Invalid("마그넷 주소는 magnet:? 로 시작해야 합니다")
            }
            if (magnetXt(raw) == null) {
                return SourceCheck.Invalid(
                    "마그넷 주소에는 xt=urn:btih(40 hex 또는 32 base32) 또는 xt=urn:btmh:1220(64 hex) 정보 해시가 필요합니다",
                )
            }
            return SourceCheck.Valid(TorrentSource.Magnet(raw))
        }

        if (raw.length > TorrentLimits.MAX_TORRENT_URL_LENGTH) {
            return SourceCheck.Invalid("torrent URL이 너무 깁니다(최대 ${TorrentLimits.MAX_TORRENT_URL_LENGTH}자)")
        }
        if (BAD_CHARS.containsMatchIn(raw)) {
            return SourceCheck.Invalid("torrent URL에는 공백·제어문자를 넣을 수 없습니다")
        }
        if (!HTTPS_START.containsMatchIn(raw)) {
            return SourceCheck.Invalid("torrent URL은 https:// 로 시작해야 합니다")
        }
        val parsed = try {
            URI(raw)
        } catch (e: Exception) {
            return SourceCheck.Invalid("torrent URL 형식이 올바르지 않습니다")
        }
        if (!parsed.scheme.equals("https", ignoreCase = true)) {
            return SourceCheck.Invalid("torrent URL은 https:// 로 시작해야 합니다")
        }
        if (!parsed.userInfo.isNullOrEmpty()) {
            return SourceCheck.Invalid("torrent URL에 사용자 정보(username/password)를 넣을 수 없습니다")
        }
        if (parsed.host.isNullOrEmpty()) {
            return SourceCheck.Invalid("torrent URL에 호스트가 필요합니다")
        }
        val path = parsed.rawPath ?: parsed.path
        if (path.isNullOrEmpty() || !path.lowercase(Locale.US).endsWith(".torrent")) {
            return SourceCheck.Invalid("torrent URL의 경로는 .torrent로 끝나야 합니다")
        }
        return SourceCheck.Valid(TorrentSource.HttpsTorrent(raw))
    }

    /** 마그넷 query에서 `xt`(또는 `xt.N`)가 유효한 v1/v2 정보 해시인지. 유효하면 소문자 정규화 값. */
    private fun magnetXt(uri: String): String? {
        val queryStart = uri.indexOf('?')
        if (queryStart < 0) return null
        for (part in uri.substring(queryStart + 1).split('&')) {
            val eq = part.indexOf('=')
            if (eq <= 0) continue
            val key = part.substring(0, eq).lowercase(Locale.US)
            if (key != "xt" && !key.startsWith("xt.")) continue
            val rawValue = part.substring(eq + 1)
            val value = try {
                URLDecoder.decode(rawValue, "UTF-8")
            } catch (e: Exception) {
                rawValue
            }
            if (MAGNET_XT_BTIH.matches(value)) {
                val rest = value.substring("urn:btih:".length)
                if (rest.length == 40) return "btih:" + rest.lowercase(Locale.US)
                // base32 32자리 → 20바이트 hex
                val decoded = decodeBase32(rest)
                if (decoded != null) return "btih:$decoded"
            }
            if (MAGNET_XT_BTMH.matches(value)) {
                return "btmh:" + value.substring("urn:btmh:".length).lowercase(Locale.US)
            }
        }
        return null
    }

    /** 중복 추가 판정용 정보 해시 키. 마그넷이 아니거나 해시가 없으면 null. */
    fun magnetInfoHash(uri: String?): String? {
        if (uri.isNullOrEmpty()) return null
        if (!MAGNET_URI_START.containsMatchIn(uri)) return null
        return magnetXt(uri)
    }

    /**
     * 작업 id — 정보 해시 앞 12자리 소문자 16진수(`^[a-f0-9]{12}$`).
     * 정보 해시 hex가 짧거나 16진수가 아니면 null.
     */
    fun taskIdFromHashHex(hex: String?): String? {
        val value = hex?.trim()?.lowercase(Locale.US) ?: return null
        if (value.length < 12) return null
        if (!value.take(12).matches(Regex("^[a-f0-9]{12}$"))) return null
        return value.take(12)
    }

    /**
     * 마그넷 URI에서 작업 id를 미리 계산한다(중복 추가 판정·저장 폴더 이름).
     * xt가 여러 개면 **btih(v1)를 우선**한다 — libtorrent `info_hash_t::get_best()`가
     * v1이 있으면 v1을 고르는 규칙과 같아 엔진이 계산한 id와 어긋나지 않는다.
     */
    fun taskIdForMagnet(uri: String?): String? {
        if (uri.isNullOrEmpty()) return null
        if (!MAGNET_URI_START.containsMatchIn(uri)) return null
        val queryStart = uri.indexOf('?')
        if (queryStart < 0) return null
        var fallback: String? = null
        for (part in uri.substring(queryStart + 1).split('&')) {
            val eq = part.indexOf('=')
            if (eq <= 0) continue
            val key = part.substring(0, eq).lowercase(Locale.US)
            if (key != "xt" && !key.startsWith("xt.")) continue
            val rawValue = part.substring(eq + 1)
            val value = try {
                URLDecoder.decode(rawValue, "UTF-8")
            } catch (e: Exception) {
                rawValue
            }
            if (MAGNET_XT_BTIH.matches(value)) {
                val rest = value.substring("urn:btih:".length)
                val hex = if (rest.length == 40) {
                    rest.lowercase(Locale.US)
                } else {
                    decodeBase32(rest)
                }
                taskIdFromHashHex(hex)?.let { return it }
            }
            if (MAGNET_XT_BTMH.matches(value) && fallback == null) {
                // xt=urn:btmh:1220<64 hex>에서 멀티해시 접두(1220)를 뺀 sha256 hex.
                // libtorrent info_hash_t::get_best()는 v2 해시의 앞 20바이트(40 hex)를 돌려준다.
                val hex = value.substring("urn:btmh:1220".length).lowercase(Locale.US)
                fallback = taskIdFromHashHex(hex)
            }
        }
        return fallback
    }

    private fun decodeBase32(input: String): String? {
        if (input.length != 32) return null
        var buffer = 0L
        var bits = 0
        val out = ArrayList<Int>()
        for (ch in input.uppercase(Locale.US)) {
            val index = BASE32_ALPHABET.indexOf(ch)
            if (index < 0) return null
            buffer = (buffer shl 5) or index.toLong()
            bits += 5
            if (bits >= 8) {
                bits -= 8
                out.add(((buffer shr bits) and 0xFF).toInt())
            }
        }
        if (out.size < 20) return null
        return out.take(20).joinToString("") { "%02x".format(it and 0xFF) }
    }

    /** 작업 id — 정보 해시 앞 12자리 소문자 16진수. */
    fun isValidId(id: String?): Boolean = id != null && ID_PATTERN.matches(id)

    // ---- 표시 이름 -------------------------------------------------------------

    private fun cleanName(raw: String): String = CONTROL_CHARS.replace(raw, "").trim()

    /** Worker 검증과 같은 기준(제어문자 제거·trim 뒤 1~120자). */
    fun isValidDisplayName(raw: String?): Boolean {
        if (raw == null) return false
        val cleaned = cleanName(raw)
        return cleaned.isNotEmpty() && cleaned.length <= TorrentLimits.MAX_NAME_LENGTH
    }

    /**
     * 표시용 이름 정제 — 마스킹 → 제어문자 제거 → 공백 정리 → 120자 절단.
     * 빈 값이면 null. 마그넷/URL/비밀 쿼리가 섞여 있어도 마스킹되어 남지 않는다.
     */
    fun sanitizeDisplayName(raw: String?): String? {
        if (raw == null) return null
        val masked = maskSensitive(raw)
        val cleaned = CONTROL_CHARS.replace(masked, "").let { SPACES.replace(it, " ") }.trim()
        if (cleaned.isEmpty()) return null
        return cleaned.take(TorrentLimits.MAX_NAME_LENGTH).trimEnd().ifEmpty { null }
    }

    // ---- 경로 탈출 차단 ---------------------------------------------------------

    sealed class PathCheck {
        data object Valid : PathCheck()
        data class Invalid(val reason: String) : PathCheck()
    }

    /**
     * 토렌트 메타데이터의 상대 파일 경로 1개가 안전한지.
     * `..` 포함·절대 경로(`/`·`\` 시작)·역슬래시·NUL/제어문자·`:`·빈 조각·Windows 예약어·
     * 끝 공백/점을 거부한다.
     */
    fun isSafeTorrentPath(path: String?): Boolean {
        if (path.isNullOrEmpty()) return false
        if (path.length > 1_024) return false
        if (CONTROL_CHARS.containsMatchIn(path)) return false
        if (path.startsWith("/") || path.startsWith("\\")) return false
        if (path.contains('\\')) return false
        if (path.contains("..")) return false
        if (path.contains(':')) return false
        val segments = path.split('/')
        if (segments.isEmpty()) return false
        for (segment in segments) {
            if (segment.isEmpty() || segment == ".") return false
            if (WINDOWS_RESERVED.matches(segment)) return false
            if (segment.endsWith(" ") || segment.endsWith(".")) return false
        }
        return true
    }

    /** 메타데이터 파일 경로 목록 전체를 검사한다. 이유에는 마스킹한 경로만 남긴다. */
    fun validateMetadataPaths(paths: List<String>): PathCheck {
        if (paths.isEmpty()) return PathCheck.Invalid("토렌트에 받을 파일이 없습니다")
        for (path in paths) {
            if (!isSafeTorrentPath(path)) {
                return PathCheck.Invalid("안전하지 않은 파일 경로가 있어 다운로드를 막았습니다: ${maskSensitive(path).take(80)}")
            }
        }
        return PathCheck.Valid
    }

    /**
     * [target]이 [root] 안에 있는지 canonical 경로로 확인한다(심볼릭 링크는 따라가지 않는다).
     * `torrent_remove(deleteFiles:true)`에서 삭제 전에 반드시 통과시킨다.
     */
    fun isInsideRoot(root: File, target: File): Boolean {
        return try {
            val rootCanonical = root.canonicalFile
            val targetCanonical = target.canonicalFile
            if (targetCanonical == rootCanonical) return false
            if (!targetCanonical.path.startsWith(rootCanonical.path + File.separator)) return false
            if (Files.isSymbolicLink(target.toPath())) return false
            true
        } catch (e: Exception) {
            false
        }
    }

    /** 작업별 저장 폴더 `<root>/<id>`. id 형식이 틀리거나 root 밖이면 null. */
    fun taskDir(root: File, taskId: String): File? {
        if (!isValidId(taskId)) return null
        val dir = File(root, taskId)
        return if (isInsideRoot(root, dir)) dir else null
    }

    /**
     * 작업 폴더(`<root>/<id>`)를 통째로 지운다(`torrent_remove(deleteFiles:true)` 전용).
     * canonical 검증으로 root 밖은 거부하고, 심볼릭 링크는 따라가지 않고 링크 자체만 지운다.
     * 폴더가 없으면 true(지울 것이 없음), 검증 실패·삭제 실패면 false.
     */
    fun deleteTaskDir(root: File, taskId: String): Boolean {
        val dir = taskDir(root, taskId) ?: return false
        return try {
            if (!dir.exists()) return true
            if (Files.isSymbolicLink(dir.toPath())) return false
            deleteTree(dir)
        } catch (e: Exception) {
            false
        }
    }

    /** 심볼릭 링크는 따라가지 않고 링크 자체만 지운다(Android API 26 호환을 위해 java.io.File만 사용). */
    private fun deleteTree(target: File): Boolean {
        return try {
            if (Files.isSymbolicLink(target.toPath())) {
                return target.delete() || !target.exists()
            }
            if (target.isDirectory) {
                val children = target.listFiles() ?: return false
                var ok = true
                for (child in children) {
                    if (!deleteTree(child)) ok = false
                }
                ok && (target.delete() || !target.exists())
            } else {
                target.delete() || !target.exists()
            }
        } catch (e: Exception) {
            false
        }
    }

    // ---- 용량·네트워크 상한 ------------------------------------------------------

    sealed class CapacityDecision {
        data object Allow : CapacityDecision()
        data class Reject(val reason: String) : CapacityDecision()
    }

    /** Wi‑Fi 전용인데 연결이 없을 때 거부 이유. 허용이면 null. */
    fun networkRejection(wifiOnly: Boolean, wifiConnected: Boolean): String? =
        if (wifiOnly && !wifiConnected) "Wi‑Fi 연결에서만 받도록 설정돼 있습니다" else null

    /** 다운로드 중 Wi‑Fi가 끊기면 자동 일시정지해야 하는가. */
    fun shouldAutoPauseOnWifiLoss(wifiOnly: Boolean, wifiConnected: Boolean): Boolean =
        wifiOnly && !wifiConnected

    /** 여유 공간이 최소치보다 적어 새 작업을 거부·활성 작업을 멈춰야 하는가. */
    fun isLowSpace(freeSpaceBytes: Long): Boolean = freeSpaceBytes < TorrentLimits.MIN_FREE_BYTES

    /** `torrent_add`의 개수·동시 활성·Wi‑Fi·여유 공간 상한을 한 번에 본다. */
    fun evaluateAdd(
        tasks: List<TorrentTask>,
        wifiOnly: Boolean,
        wifiConnected: Boolean,
        freeSpaceBytes: Long,
    ): CapacityDecision {
        networkRejection(wifiOnly, wifiConnected)?.let { return CapacityDecision.Reject(it) }
        if (tasks.size >= TorrentLimits.MAX_TASKS) {
            return CapacityDecision.Reject(
                "작업은 최대 ${TorrentLimits.MAX_TASKS}개까지 저장할 수 있습니다 — 하나를 제거한 뒤 추가하세요",
            )
        }
        val active = tasks.count { it.state.isActive }
        if (active >= TorrentLimits.MAX_ACTIVE_TASKS) {
            return CapacityDecision.Reject(
                "동시 다운로드 ${TorrentLimits.MAX_ACTIVE_TASKS}개까지 — 하나를 일시정지·제거 후 추가하세요",
            )
        }
        if (isLowSpace(freeSpaceBytes)) {
            return CapacityDecision.Reject("저장소 여유 공간이 부족합니다(최소 1GB 필요)")
        }
        return CapacityDecision.Allow
    }

    /**
     * 메타데이터 도착 시 크기 확인: 작업당 4GiB·전체 8GiB·여유 공간(×1.10 여유 배수) 상한.
     * [existingReservedBytes]는 이미 진행·완료된 작업 크기의 합.
     */
    fun evaluateSize(
        existingReservedBytes: Long,
        newBytes: Long,
        freeSpaceBytes: Long,
    ): CapacityDecision {
        if (newBytes <= 0L) return CapacityDecision.Reject("토렌트 크기를 확인하지 못했습니다")
        if (newBytes > TorrentLimits.PER_TASK_MAX_BYTES) {
            return CapacityDecision.Reject("작업 하나의 최대 크기(4GB)를 넘습니다")
        }
        if (existingReservedBytes.coerceAtLeast(0L) + newBytes > TorrentLimits.TOTAL_LIMIT_BYTES) {
            return CapacityDecision.Reject("토렌트 전체 저장 상한(8GB)을 넘습니다")
        }
        val required = existingReservedBytes.coerceAtLeast(0L) +
            ceil(newBytes * TorrentLimits.FREE_SPACE_MARGIN).toLong()
        if (required > freeSpaceBytes) {
            return CapacityDecision.Reject("저장소 여유 공간이 부족합니다(여유 공간의 90%까지)")
        }
        return CapacityDecision.Allow
    }

    // ---- 요약·표기 -------------------------------------------------------------

    fun roundProgress(progress: Double): Double {
        if (progress.isNaN() || progress.isInfinite()) return 0.0
        val clamped = progress.coerceIn(0.0, 1.0)
        return (clamped * 1000.0).roundToInt() / 1000.0
    }

    fun percentOf(progress: Double): Int {
        if (progress.isNaN() || progress.isInfinite()) return 0
        return (progress.coerceIn(0.0, 1.0) * 100.0).roundToInt()
    }

    fun formatRate(bytesPerSecond: Long): String {
        val rate = bytesPerSecond.coerceAtLeast(0L)
        return when {
            rate >= 1024L * 1024L -> String.format(Locale.US, "%.1f MB/s", rate / (1024.0 * 1024.0))
            rate >= 1024L -> String.format(Locale.US, "%.1f KB/s", rate / 1024.0)
            else -> "$rate B/s"
        }
    }

    fun formatBytes(bytes: Long): String {
        val value = bytes.coerceAtLeast(0L)
        return when {
            value >= 1024L * 1024L * 1024L -> String.format(Locale.US, "%.1f GB", value / (1024.0 * 1024.0 * 1024.0))
            value >= 1024L * 1024L -> String.format(Locale.US, "%.1f MB", value / (1024.0 * 1024.0))
            value >= 1024L -> String.format(Locale.US, "%.1f KB", value / 1024.0)
            else -> "$value B"
        }
    }

    /** 화면 상세 줄 — `토렌트: 없음` / `토렌트: 1개 받는 중 · 42% · 1.2 MB/s`. 이름·URI 없음. */
    fun summaryLine(summary: TorrentSummary?): String {
        if (summary == null || summary.total <= 0) return "토렌트: 없음"
        val errors = when {
            summary.errorCount > 0 -> summary.errorCount
            summary.error != null -> 1
            else -> 0
        }
        if (summary.active <= 0) {
            if (errors > 0) {
                val reason = sanitizeError(summary.error).ifBlank { "알 수 없는 오류" }
                return "토렌트: ${errors}개 오류 · $reason"
            }
            return if (summary.progress >= 1.0) {
                "토렌트: 완료 ${summary.total}개"
            } else {
                "토렌트: ${summary.total}개 · 받는 중 0개"
            }
        }
        val base = "토렌트: ${summary.active}개 받는 중 · ${percentOf(summary.progress)}% · " +
            formatRate(summary.downloadRateBps)
        val suffix = when {
            errors > 0 -> " · 오류 ${errors}개"
            summary.total > summary.active -> " · 총 ${summary.total}개"
            else -> ""
        }
        return base + suffix
    }

    /**
     * 상주 알림에 덧붙일 한 줄(활성 작업이 있을 때만). 파일 이름·URI·트래커·토큰은 없다.
     * 예: `토렌트 1개 · 42% · 1.2 MB/s`
     */
    fun notificationLine(summary: TorrentSummary?): String? {
        if (summary == null || summary.active <= 0) return null
        return "토렌트 ${summary.active}개 · ${percentOf(summary.progress)}% · ${formatRate(summary.downloadRateBps)}"
    }

    // ---- 민감 정보 마스킹 --------------------------------------------------------

    /**
     * URI에서 표시에 필요한 최소만 남긴다.
     * - 마그넷 → `magnet:?xt=urn:btih:<앞 8자>…` (트래커 `tr=`·`dn=`·passkey 없음)
     * - HTTPS → 스킴·호스트·경로만 (userinfo·쿼리·fragment 제거)
     */
    fun redactUri(raw: String?): String {
        val text = raw?.trim().orEmpty()
        if (text.isEmpty()) return ""
        if (MAGNET_SCHEME.containsMatchIn(text)) {
            val hash = magnetInfoHash(text) ?: return "magnet:?…"
            return when {
                hash.startsWith("btih:") -> "magnet:?xt=urn:btih:${hash.removePrefix("btih:").take(8)}…"
                hash.startsWith("btmh:") -> "magnet:?xt=urn:btmh:${hash.removePrefix("btmh:").take(8)}…"
                else -> "magnet:?…"
            }
        }
        return try {
            val parsed = URI(text)
            val host = parsed.host
            if (host.isNullOrEmpty()) {
                "https://…"
            } else {
                val scheme = parsed.scheme?.lowercase(Locale.US) ?: "https"
                val port = if (parsed.port > 0) ":${parsed.port}" else ""
                val path = parsed.rawPath?.takeIf { it.isNotEmpty() } ?: "/"
                "$scheme://$host$port$path"
            }
        } catch (e: Exception) {
            "…"
        }
    }

    /** 자유 문자열 안에 섞인 마그넷·URL·비밀 쿼리(`tr=`·`passkey=` 등)를 지운다. */
    fun maskSensitive(text: String?): String {
        val value = text ?: return ""
        val withoutMagnets = MAGNET_IN_TEXT.replace(value) { match -> redactUri(match.value) }
        val withoutUrls = URL_IN_TEXT.replace(withoutMagnets) { match -> redactUri(match.value) }
        return SECRET_QUERY.replace(withoutUrls) { match -> match.groupValues[1] + "***" }
    }

    /** 오류·요약 문구 전용 — 링크·마그넷을 통째로 지우고 비밀 쿼리 값만 `***`로 바꾼다. */
    fun sanitizeError(text: String?): String {
        val value = text ?: return ""
        val noMagnets = MAGNET_IN_TEXT.replace(value, "[마그넷]")
        val noUrls = URL_IN_TEXT.replace(noMagnets, "[링크]")
        return SECRET_QUERY.replace(noUrls) { match -> match.groupValues[1] + "***" }.replace('\n', ' ').trim()
    }

    /** 로그 전용 — 링크·마그넷은 통째로 지우고 비밀 쿼리 값만 `***`로 바꾼다. */
    private fun scrubForLog(raw: String?): String = sanitizeError(raw)

    /** 디버그 로그 한 줄 — 상태 전이·id·오류 코드만. URI·트래커·피어 IP를 남기지 않는다. */
    fun logLine(
        event: String,
        id: String? = null,
        state: TorrentState? = null,
        detail: String? = null,
    ): String {
        val safeEvent = scrubForLog(event).replace('\n', ' ').take(80)
        val safeId = id?.takeIf { isValidId(it) } ?: "-"
        val safeState = state?.wire ?: "-"
        val safeDetail = detail?.takeIf { it.isNotBlank() }
            ?.let { " " + scrubForLog(it).replace('\n', ' ') }
            .orEmpty()
        return "torrent event=$safeEvent id=$safeId state=$safeState$safeDetail"
    }

    /**
     * `state` 응답의 `torrent` 맵을 허용 키 6개로만 정규화한다.
     * 바깥에서 온 맵에 이름·URI·트래커 같은 키가 섞여 있어도 버린다.
     */
    fun sanitizeSummaryMap(raw: Map<*, *>?): Map<String, Any?> {
        if (raw == null) return TorrentSummary.EMPTY.toStateMap()
        return linkedMapOf(
            "active" to ((raw["active"] as? Number)?.toInt() ?: 0),
            "total" to ((raw["total"] as? Number)?.toInt() ?: 0),
            "progress" to roundProgress((raw["progress"] as? Number)?.toDouble() ?: 0.0),
            "downloadRateBps" to ((raw["downloadRateBps"] as? Number)?.toLong() ?: 0L),
            "uploadRateBps" to ((raw["uploadRateBps"] as? Number)?.toLong() ?: 0L),
            "error" to (raw["error"] as? String)?.let { sanitizeError(it) },
        )
    }

    // ---- tasks.json 안전 직렬화 --------------------------------------------------

    /** [TorrentRecord] 목록을 허용 필드만 담은 JSON으로 만든다. 원본 URI는 들어가지 않는다. */
    fun encodeRecords(records: List<TorrentRecord>): String =
        Json.stringify(records.map { it.toSafeMap() })

    /** tasks.json을 읽는다. 깨진 항목·형식이 틀린 id는 버리고, 읽은 값도 다시 정제·마스킹한다. */
    fun decodeRecords(raw: String?): List<TorrentRecord> {
        val text = raw?.trim().orEmpty()
        if (text.isEmpty()) return emptyList()
        val parsed = Json.parseOrNull(text) as? List<*> ?: return emptyList()
        val records = ArrayList<TorrentRecord>()
        for (item in parsed) {
            val map = (item as? Map<*, *>)?.entries?.associate { it.key.toString() to it.value } ?: continue
            val id = map["id"] as? String ?: continue
            if (!isValidId(id)) continue
            val state = TorrentState.fromWire(map["state"] as? String) ?: TorrentState.INTERRUPTED
            val name = sanitizeDisplayName(map["name"] as? String) ?: id
            val addedAt = (map["addedAt"] as? Number)?.toLong() ?: 0L
            val pausedByUser = map["pausedByUser"] as? Boolean ?: false
            val error = (map["error"] as? String)?.let { sanitizeError(it) }?.takeIf { it.isNotBlank() }
            records.add(
                TorrentRecord(
                    id = id,
                    name = name.take(TorrentLimits.MAX_NAME_LENGTH),
                    state = state,
                    addedAt = addedAt,
                    pausedByUser = pausedByUser,
                    error = error,
                ),
            )
        }
        return records
    }

    /** 새 작업 메타데이터 1건. 이름은 정제, 오류는 마스킹한다. id 형식이 틀리면 null. */
    fun newRecord(
        id: String,
        displayName: String?,
        state: TorrentState,
        addedAt: Long,
        pausedByUser: Boolean = false,
        error: String? = null,
    ): TorrentRecord? {
        if (!isValidId(id)) return null
        return TorrentRecord(
            id = id,
            name = sanitizeDisplayName(displayName) ?: id,
            state = state,
            addedAt = addedAt,
            pausedByUser = pausedByUser,
            error = error?.let { sanitizeError(it) }?.takeIf { it.isNotBlank() },
        )
    }
}

package com.kkabi.remoteweb.torrent

/**
 * 토렌트 엔진 추상화 — Android·libtorrent4j·FrostWire 타입을 노출하지 않는 순수 Kotlin 계약.
 *
 * PR A(이 계층)는 인터페이스·데이터 클래스·정책·검증만 둔다. 실제 구현([TorrentEngine]의
 * `libtorrent4j` 구현체)과 `TorrentManager`는 PR B(`v0.5.0`)에서 붙인다.
 *
 * **민감 정보 규칙**: `TorrentSource`(원본 마그넷·트래커 passkey 포함 가능)는 엔진에 넘기는
 * 입력에만 쓰고, 결과·상태·알림·저장(`tasks.json`)·로그를 만드는 모든 경로([toSafeMap],
 * [TorrentSummary.toStateMap], [TorrentRecord.toSafeMap])는 원본 URI·트래커 주소·passkey를
 * 절대 담지 않는다.
 */

/** 작업 상태. `active`는 지금 실제로 피어와 조각을 주고받는 [METADATA]·[DOWNLOADING]뿐이다. */
enum class TorrentState(val wire: String) {
    METADATA("metadata"),
    DOWNLOADING("downloading"),
    PAUSED("paused"),
    COMPLETED("completed"),
    ERROR("error"),
    INTERRUPTED("interrupted"),
    QUEUED("queued"),
    ;

    val isActive: Boolean
        get() = this == METADATA || this == DOWNLOADING

    companion object {
        fun fromWire(raw: String?): TorrentState? {
            val value = raw?.trim()?.lowercase() ?: return null
            return entries.firstOrNull { it.wire == value }
        }
    }
}

/** `torrent_add`로 들어온 소스. 원본 URI는 [redacted]로만 밖에 내보낸다. */
sealed class TorrentSource {
    data class Magnet(val uri: String) : TorrentSource()
    data class HttpsTorrent(val url: String) : TorrentSource()

    val rawUri: String
        get() = when (this) {
            is Magnet -> uri
            is HttpsTorrent -> url
        }

    /** 로그·표시용 마스킹 문자열 — 트래커·passkey·쿼리가 들어가지 않는다. */
    fun redacted(): String = TorrentPolicy.redactUri(rawUri)
}

/** 엔진이 보고하는 작업 1건. */
data class TorrentTask(
    val id: String,
    val name: String,
    val state: TorrentState,
    val progress: Double = 0.0,
    val downloadRateBps: Long = 0L,
    val uploadRateBps: Long = 0L,
    val totalBytes: Long = 0L,
    val downloadedBytes: Long = 0L,
    val paused: Boolean = state == TorrentState.PAUSED || state == TorrentState.INTERRUPTED,
    val error: String? = null,
) {
    /** 결과 JSON(`torrent_status.tasks[]`)에 넣는 허용 필드만. 이름·오류는 정제/마스킹한다. */
    fun toSafeMap(): Map<String, Any?> = linkedMapOf(
        "id" to id,
        "name" to TorrentPolicy.sanitizeDisplayName(name).orEmpty(),
        "state" to state.wire,
        "progress" to TorrentPolicy.roundProgress(progress),
        "downloadRateBps" to downloadRateBps.coerceAtLeast(0L),
        "uploadRateBps" to uploadRateBps.coerceAtLeast(0L),
        "totalBytes" to totalBytes.coerceAtLeast(0L),
        "downloadedBytes" to downloadedBytes.coerceAtLeast(0L),
        "paused" to paused,
        "error" to error?.let { TorrentPolicy.sanitizeError(it) },
    )
}

/**
 * `state` 명령·상세 줄·알림에 쓰는 최소 요약(설계 §7.4·§10).
 * 파일 이름·마그넷·트래커·경로를 담지 않는다.
 */
data class TorrentSummary(
    val active: Int = 0,
    val total: Int = 0,
    val progress: Double = 0.0,
    val downloadRateBps: Long = 0L,
    val uploadRateBps: Long = 0L,
    val error: String? = null,
    /** 상세 줄의 "N개 오류" 표시용. `state` 응답 맵에는 넣지 않는다. */
    val errorCount: Int = if (error != null) 1 else 0,
) {
    /** `state` 응답의 `torrent` 객체 — brief 최소 집합 6개 키만. */
    fun toStateMap(): Map<String, Any?> = linkedMapOf(
        "active" to active,
        "total" to total,
        "progress" to TorrentPolicy.roundProgress(progress),
        "downloadRateBps" to downloadRateBps.coerceAtLeast(0L),
        "uploadRateBps" to uploadRateBps.coerceAtLeast(0L),
        "error" to error?.let { TorrentPolicy.sanitizeError(it) },
    )

    companion object {
        val EMPTY = TorrentSummary()
    }
}

/** `torrent_status` 결과 데이터(설계 §7.3). */
data class TorrentSnapshot(
    val active: Int = 0,
    val paused: Int = 0,
    val completed: Int = 0,
    val error: Int = 0,
    val total: Int = 0,
    val progress: Double = 0.0,
    val downloadRateBps: Long = 0L,
    val uploadRateBps: Long = 0L,
    val wifiOnly: Boolean = TorrentLimits.WIFI_ONLY_DEFAULT,
    val wifiConnected: Boolean = true,
    val freeSpaceBytes: Long = 0L,
    val storageLimitBytes: Long = TorrentLimits.TOTAL_LIMIT_BYTES,
    val tasks: List<TorrentTask> = emptyList(),
    /** 저장 위치 종류 — `external`(앱 전용 외부 저장소) 또는 `internal`(외부 저장소 없음 폴백). */
    val storage: String = "external",
) {
    /** `torrent_status` 결과 JSON. 목록은 최대 [TorrentLimits.MAX_TASKS]개, 민감 정보 없음. */
    fun toStatusMap(): Map<String, Any?> = linkedMapOf(
        "active" to active,
        "paused" to paused,
        "completed" to completed,
        "error" to error,
        "total" to total,
        "progress" to TorrentPolicy.roundProgress(progress),
        "downloadRateBps" to downloadRateBps.coerceAtLeast(0L),
        "uploadRateBps" to uploadRateBps.coerceAtLeast(0L),
        "wifiOnly" to wifiOnly,
        "wifiConnected" to wifiConnected,
        "freeSpaceBytes" to freeSpaceBytes.coerceAtLeast(0L),
        "storageLimitBytes" to storageLimitBytes.coerceAtLeast(0L),
        "storage" to storage,
        "tasks" to tasks.take(TorrentLimits.MAX_TASKS).map { it.toSafeMap() },
    )

    fun toSummary(): TorrentSummary {
        val firstError = tasks.firstOrNull { !it.error.isNullOrBlank() }?.error?.let { TorrentPolicy.sanitizeError(it) }
        return TorrentSummary(
            active = active,
            total = total,
            progress = progress,
            downloadRateBps = downloadRateBps,
            uploadRateBps = uploadRateBps,
            error = firstError,
            errorCount = error,
        )
    }

    companion object {
        val EMPTY = TorrentSnapshot()
    }
}

/** `torrent_add` 결과 데이터 — `{ id, duplicate, state, name?, queued }`. */
data class TorrentAddResult(
    val id: String,
    val duplicate: Boolean,
    val state: TorrentState,
    val name: String? = null,
    val queued: Boolean = false,
) {
    fun toSafeMap(): Map<String, Any?> {
        val map = linkedMapOf<String, Any?>(
            "id" to id,
            "duplicate" to duplicate,
            "state" to state.wire,
        )
        TorrentPolicy.sanitizeDisplayName(name)?.let { map["name"] = it }
        map["queued"] = queued
        return map
    }
}

/** 엔진·정책 실패 이유. 원본 URI·passkey가 들어가지 않게 만든다. */
data class TorrentFailure(val message: String, val code: String? = null)

sealed class TorrentResult<out T> {
    data class Success<T>(val value: T) : TorrentResult<T>()
    data class Failure(val failure: TorrentFailure) : TorrentResult<Nothing>()
}

/**
 * `filesDir/torrents/tasks.json`에 저장하는 작업 메타데이터 1건(설계 §8.6).
 *
 * **원본 마그넷·URL·트래커·passkey·절대 경로를 담지 않는다.** 허용 필드는
 * `id`·정제한 `name`·`state`·`addedAt`·`pausedByUser`·마스킹한 `error`뿐이며
 * [toSafeMap]이 그 목록을 명시적으로 고정한다.
 */
data class TorrentRecord(
    val id: String,
    val name: String,
    val state: TorrentState,
    val addedAt: Long,
    val pausedByUser: Boolean = false,
    val error: String? = null,
) {
    fun toSafeMap(): Map<String, Any?> = linkedMapOf(
        "id" to id,
        "name" to TorrentPolicy.sanitizeDisplayName(name).orEmpty(),
        "state" to state.wire,
        "addedAt" to addedAt,
        "pausedByUser" to pausedByUser,
        "error" to error?.let { TorrentPolicy.sanitizeError(it) }?.takeIf { it.isNotBlank() },
    )
}

/**
 * 네이티브 세션(`libtorrent4j` 등)을 감싸는 순수 인터페이스.
 * 구현은 PR B에서 `LibtorrentEngine`으로 붙이고, 단위 테스트는 `FakeTorrentEngine`을 쓴다.
 * 콜백은 정확히 한 번, 전용 엔진 스레드에서 호출한다(PR B 구현 규칙).
 */
interface TorrentEngine {
    /** 세션 준비. 여러 번 불러도 안전(idempotent)하다. */
    fun start()

    fun add(
        source: TorrentSource,
        displayName: String?,
        saveDir: String,
        callback: (TorrentResult<TorrentAddResult>) -> Unit,
    )

    fun snapshot(callback: (TorrentSnapshot) -> Unit)

    fun pause(id: String, callback: (TorrentResult<Unit>) -> Unit)

    fun resume(id: String, callback: (TorrentResult<Unit>) -> Unit)

    /** 작업 제거. [deleteFiles]가 true일 때만 경로 검증 후 작업 폴더를 지운다. */
    fun remove(id: String, deleteFiles: Boolean, callback: (TorrentResult<Boolean>) -> Unit)

    /** 세션·리스너·엔진 스레드 정리. 여러 번 불러도 안전하다. */
    fun stop()
}

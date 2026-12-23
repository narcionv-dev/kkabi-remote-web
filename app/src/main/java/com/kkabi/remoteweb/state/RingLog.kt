package com.kkabi.remoteweb.state

/**
 * 최근 상태 링버퍼(v0.7.1 P1 — 순수 Kotlin).
 *
 * 디스크에 쌓지 않고 메모리에 마지막 [capacity](기본 200)개만 둔다. 관리자 확인용으로
 * `state` 응답의 `ringLog`에 그대로 실린다(최신 200개).
 *
 * **민감정보 금지**: 상세 문구는 [sanitize]를 거쳐 Bearer/토큰/Authorization/Cookie/세션/비밀번호
 * 꼴의 값을 지우고 160자로 자른다. 토큰·쿠키 값 자체는 애초에 여기 넘기지 않는다.
 */
enum class RingLogKind(val wire: String) {
    POLL("POLL"),
    COMMAND_PICKUP("COMMAND_PICKUP"),
    COMMAND_DUPLICATE("COMMAND_DUPLICATE"),
    TAP_SELECTOR("TAP_SELECTOR"),
    DOM_VERIFY("DOM_VERIFY"),
    RESULT_SUCCESS("RESULT_SUCCESS"),
    RESULT_FAILED("RESULT_FAILED"),
    RESULT_QUEUED("RESULT_QUEUED"),
    BATCH_STATE("BATCH_STATE"),
    WATCHDOG_HUNG("WATCHDOG_HUNG"),
    WATCHDOG_RECOVERED("WATCHDOG_RECOVERED"),
    WATCHDOG_PAUSED("WATCHDOG_PAUSED"),
    OLED_ON("OLED_ON"),
    OLED_OFF("OLED_OFF"),
    NETWORK_OFFLINE("NETWORK_OFFLINE"),
    NETWORK_ONLINE("NETWORK_ONLINE"),
    SERVICE_START("SERVICE_START"),
    SERVICE_STOP("SERVICE_STOP"),
    SERVICE_PAUSE("SERVICE_PAUSE"),
    SERVICE_RESUME("SERVICE_RESUME"),
}

data class RingLogEntry(val at: Long, val kind: RingLogKind, val detail: String) {
    fun toStateMap(): Map<String, Any?> = linkedMapOf(
        "at" to at,
        "kind" to kind.wire,
        "detail" to detail,
    )
}

class RingLog(
    private val capacity: Int = DEFAULT_CAPACITY,
    private val clock: () -> Long = System::currentTimeMillis,
) {

    private val entries = ArrayDeque<RingLogEntry>()

    /** 한 줄 기록. [detail]은 민감값 제거·길이 제한을 거친다. */
    @Synchronized
    fun add(kind: RingLogKind, detail: String = "", now: Long = clock()): RingLogEntry {
        val entry = RingLogEntry(at = now, kind = kind, detail = sanitize(detail))
        entries.addLast(entry)
        while (entries.size > capacity.coerceAtLeast(1)) entries.removeFirst()
        return entry
    }

    /** 오래된 것 → 최신 순. */
    @Synchronized
    fun snapshot(): List<RingLogEntry> = entries.toList()

    /** 최신 → 오래된 순(화면 표시용). */
    @Synchronized
    fun recent(limit: Int = capacity): List<RingLogEntry> = entries.toList().asReversed().take(limit.coerceAtLeast(0))

    @Synchronized
    fun toStateList(): List<Map<String, Any?>> = entries.toList().map { it.toStateMap() }

    @Synchronized
    fun size(): Int = entries.size

    @Synchronized
    fun clear() {
        entries.clear()
    }

    companion object {
        const val DEFAULT_CAPACITY = 200
        const val MAX_DETAIL_LENGTH = 160

        private val SENSITIVE_PATTERNS = listOf(
            Regex("(?i)(bearer|basic)\\s+[^\\s,;]+"),
            Regex("(?i)(cookie|set-cookie|token|access_token|refresh_token|api[_-]?key|secret|password|passwd|session(?:id)?)\\s*[:=]\\s*\"?[^\\s,;\"&]+"),
        )

        /** 상세 문구에서 비밀값 꼴을 지우고 한 줄·길이 제한으로 정리한다. */
        fun sanitize(detail: String): String {
            var text = detail.replace('\n', ' ').replace('\r', ' ').trim()
            // Authorization 헤더의 Bearer/Basic 값과 key=value 꼴 비밀값을 순서대로 지운다.
            text = SENSITIVE_PATTERNS[0].replace(text, "$1 ***")
            text = SENSITIVE_PATTERNS[1].replace(text) { match ->
                val key = match.groupValues[1]
                "$key=***"
            }
            if (text.length > MAX_DETAIL_LENGTH) text = text.take(MAX_DETAIL_LENGTH - 1) + "…"
            return text
        }
    }
}

/** 프로세스 공용 링버퍼. 서비스·폴러·명령 실행기가 함께 기록한다. */
object RemoteRingLog {
    val ring = RingLog()
}

package com.kkabi.remoteweb.relay

/**
 * `commandId` ACK 상태머신(v0.7.0 P0-3 — 순수 Kotlin).
 *
 * 상태는 Worker 큐와 앱 처리 단계를 한 줄로 잇는다:
 * ```
 * QUEUED → RECEIVED → RUNNING → SUCCEEDED / FAILED / TIMEOUT / CANCELLED / EXPIRED
 * ```
 *
 * - 전이는 [CommandAckTracker] 한 곳에서만 일어나고, **전이마다 서버로 쓰지 않는다**(KV write 최소화).
 *   최종 결과는 `POST /result` **1회**로만 보고하며, 그 본문의 `state`·`timestamps`에 최종 상태와
 *   `issuedAt`/`pickedUpAt`/`executedAt`/`reportedAt`를 담는다.
 * - 같은 `commandId`가 다시 내려와도 [CommandAckTracker.onReceived]가 `false`를 돌려 **중복 실행을 막는다**
 *   (idempotency set — [RecentCommandIds]와 같은 역할을 상태까지 확장한 것).
 * - 레코드는 [capacity] 안에서만 유지(LRU)되어 메모리 누수가 없다.
 */
enum class AckState(val wire: String) {
    QUEUED("QUEUED"),
    RECEIVED("RECEIVED"),
    RUNNING("RUNNING"),
    SUCCEEDED("SUCCEEDED"),
    FAILED("FAILED"),
    TIMEOUT("TIMEOUT"),
    CANCELLED("CANCELLED"),
    EXPIRED("EXPIRED"),
    ;

    val terminal: Boolean
        get() = this == SUCCEEDED || this == FAILED || this == TIMEOUT || this == CANCELLED || this == EXPIRED

    /** 이 상태에서 [next]로 갈 수 있는가. 끝난 상태에서는 더 가지 않는다. */
    fun canTransitionTo(next: AckState): Boolean = when (this) {
        QUEUED -> next == RECEIVED || next == CANCELLED || next == EXPIRED
        RECEIVED -> next == RUNNING || next == CANCELLED || next == TIMEOUT || next == EXPIRED || next == FAILED
        RUNNING -> next == SUCCEEDED || next == FAILED || next == TIMEOUT || next == CANCELLED || next == EXPIRED
        else -> false
    }

    companion object {
        fun fromWire(raw: String?): AckState? = entries.firstOrNull { it.wire == raw }
    }
}

/** 명령 하나의 ACK 레코드. 타임스탬프는 epoch ms(0이면 아직 그 단계가 아니다). */
data class CommandAckRecord(
    val id: String,
    val cmd: CommandName?,
    val state: AckState,
    val issuedAtMillis: Long = 0L,
    val pickedUpAtMillis: Long = 0L,
    val executedAtMillis: Long = 0L,
    val reportedAtMillis: Long = 0L,
    val expiresAtMillis: Long = 0L,
    val error: String? = null,
    /** v0.7.1 — 끝난 결과의 ok(아직 결과 전이면 null). 중복 commandId 재전송에 쓴다. */
    val resultOk: Boolean? = null,
    /** v0.7.1 — 끝난 결과의 error(성공이면 null). */
    val resultError: String? = null,
    /**
     * v0.7.1 — 끝난 결과 본문(JSON). 크기가 [MAX_STORED_RESULT_CHARS] 이하일 때만 저장한다
     * (스크린샷 base64 같은 큰 결과로 메모리가 불어나지 않게). 초과하면 null이고 재전송은
     * [resultOk]·[resultError]만 담은 압축 본문으로 나간다.
     */
    val resultJson: String? = null,
) {
    /** `state` 응답의 `commandAck` 값. 토큰·페이지 내용 등 비밀은 담지 않는다. */
    fun toStateMap(): Map<String, Any?> = linkedMapOf(
        "commandId" to id,
        "cmd" to cmd?.wire,
        "state" to state.wire,
        "issuedAt" to issuedAtMillis,
        "pickedUpAt" to pickedUpAtMillis,
        "executedAt" to executedAtMillis,
        "reportedAt" to reportedAtMillis,
        "expiresAt" to expiresAtMillis.takeIf { it > 0L },
        "error" to error,
    )

    /** `POST /result` 본문에 싣는 타임스탬프(시간 순서). */
    fun timestamps(): Map<String, Any?> {
        val map = linkedMapOf<String, Any?>(
            "issuedAt" to issuedAtMillis,
            "pickedUpAt" to pickedUpAtMillis,
            "executedAt" to executedAtMillis,
            "reportedAt" to reportedAtMillis,
        )
        if (expiresAtMillis > 0L) map["expiresAt"] = expiresAtMillis
        return map
    }
}

/**
 * 최근 명령 ACK 기록(상한 [capacity]개, 스레드 안전).
 * 폴러 스레드와 메인 스레드(명령 실행기)가 함께 만지므로 모든 메서드가 `@Synchronized`다.
 */
class CommandAckTracker(
    private val capacity: Int = DEFAULT_CAPACITY,
    private val clock: () -> Long = System::currentTimeMillis,
) {

    private val records = LinkedHashMap<String, CommandAckRecord>()
    private var lastId: String? = null

    /** 큐에 있음(QUEUED)→앱이 받음(RECEIVED). 이미 처리한 id면 `false`(중복 실행 금지). */
    @Synchronized
    fun onReceived(
        id: String,
        cmd: CommandName?,
        issuedAtMillis: Long = 0L,
        expiresAtMillis: Long = 0L,
        now: Long = clock(),
    ): Boolean {
        val existing = records[id]
        if (existing != null) {
            // 이미 받았거나 끝난 명령 — 다시 실행하지 않는다.
            return false
        }
        records[id] = CommandAckRecord(
            id = id,
            cmd = cmd,
            state = AckState.RECEIVED,
            issuedAtMillis = issuedAtMillis,
            pickedUpAtMillis = now,
            expiresAtMillis = expiresAtMillis,
        )
        lastId = id
        trim()
        return true
    }

    /** RECEIVED → RUNNING. 전이가 유효하지 않으면 `false`. */
    @Synchronized
    fun onRunning(id: String, now: Long = clock()): Boolean {
        val current = records[id] ?: return false
        if (!current.state.canTransitionTo(AckState.RUNNING)) return false
        records[id] = current.copy(state = AckState.RUNNING, executedAtMillis = now)
        lastId = id
        return true
    }

    /** RUNNING(또는 RECEIVED) → 끝 상태. 이미 끝났으면 그대로 둔다. */
    @Synchronized
    fun onFinished(
        id: String,
        state: AckState,
        error: String? = null,
        now: Long = clock(),
        resultOk: Boolean? = null,
    ): CommandAckRecord? {
        val current = records[id] ?: return null
        if (current.state.terminal) return current
        if (!current.state.canTransitionTo(state)) return null
        val updated = current.copy(
            state = state,
            error = error,
            reportedAtMillis = now,
            resultOk = resultOk ?: when (state) {
                AckState.SUCCEEDED -> true
                AckState.FAILED, AckState.TIMEOUT -> false
                else -> current.resultOk
            },
            resultError = error,
            // 아직 실행 표시가 없는데 끝났다면 실행 시각을 지금으로 남긴다(타임라인 일관성).
            executedAtMillis = if (current.executedAtMillis > 0L) current.executedAtMillis else if (state == AckState.SUCCEEDED || state == AckState.FAILED || state == AckState.TIMEOUT) now else current.executedAtMillis,
        )
        records[id] = updated
        lastId = id
        return updated
    }

    /** 실행 결과로 끝 상태를 고른다 — 타임아웃이면 TIMEOUT, 성공이면 SUCCEEDED, 그 밖엔 FAILED. */
    @Synchronized
    fun finishFromOutcome(id: String, outcome: CommandOutcome, now: Long = clock()): CommandAckRecord? {
        val target = when (outcome) {
            is CommandOutcome.Success -> AckState.SUCCEEDED
            is CommandOutcome.Batch -> if (outcome.ok) AckState.SUCCEEDED else AckState.FAILED
            is CommandOutcome.Failure -> if (outcome.timedOut) AckState.TIMEOUT else AckState.FAILED
        }
        val error = when (outcome) {
            is CommandOutcome.Success -> null
            is CommandOutcome.Batch -> outcome.error
            is CommandOutcome.Failure -> outcome.error
        }
        val resultOk = when (outcome) {
            is CommandOutcome.Success -> true
            is CommandOutcome.Batch -> outcome.ok
            is CommandOutcome.Failure -> false
        }
        return onFinished(id, target, error, now, resultOk = resultOk)
    }

    /**
     * v0.7.1 — 끝난 명령의 결과 본문을 기억한다(중복 commandId 재전송용).
     * [MAX_STORED_RESULT_CHARS]보다 큰 본문은 저장하지 않는다(메모리 상한 유지).
     */
    @Synchronized
    fun recordResultBody(id: String, body: String, ok: Boolean?, error: String?): CommandAckRecord? {
        val current = records[id] ?: return null
        val stored = body.takeIf { it.length <= MAX_STORED_RESULT_CHARS }
        val updated = current.copy(
            resultOk = ok ?: current.resultOk,
            resultError = error ?: current.resultError,
            resultJson = stored,
        )
        records[id] = updated
        lastId = id
        return updated
    }

    /** 같은 id의 이미 끝난 기록이면 돌려준다(중복 재배달 → 재실행 대신 기존 결과 재전송). */
    @Synchronized
    fun terminalFor(id: String): CommandAckRecord? = records[id]?.takeIf { it.state.terminal }

    /** 실행 전에 취소(CANCELLED). */
    @Synchronized
    fun cancel(id: String, error: String? = "취소됨", now: Long = clock()): CommandAckRecord? =
        onFinished(id, AckState.CANCELLED, error, now)

    /**
     * 오래된 RECEIVED/RUNNING 레코드를 EXPIRED로 정리한다 — `expiresAt`이 지났거나
     * 마지막 갱신 뒤 [ttlMillis]가 지난 것. 서버로 쓰지 않고 로컬 타임라인만 닫는다.
     */
    @Synchronized
    fun expireStale(now: Long = clock(), ttlMillis: Long = DEFAULT_TTL_MILLIS): List<String> {
        val expired = ArrayList<String>()
        for ((id, record) in records.toList()) {
            if (record.state != AckState.RECEIVED && record.state != AckState.RUNNING) continue
            val byExpiresAt = record.expiresAtMillis > 0L && now > record.expiresAtMillis
            val reference = if (record.state == AckState.RUNNING) record.executedAtMillis else record.pickedUpAtMillis
            val byTtl = reference > 0L && now - reference > ttlMillis
            if (byExpiresAt || byTtl) {
                records[id] = record.copy(state = AckState.EXPIRED, reportedAtMillis = now, error = "만료됨")
                expired.add(id)
            }
        }
        return expired
    }

    @Synchronized
    fun contains(id: String): Boolean = records.containsKey(id)

    @Synchronized
    fun get(id: String): CommandAckRecord? = records[id]

    @Synchronized
    fun last(): CommandAckRecord? = lastId?.let { records[it] } ?: records.values.lastOrNull()

    @Synchronized
    fun snapshot(): List<CommandAckRecord> = records.values.toList()

    @Synchronized
    fun size(): Int = records.size

    @Synchronized
    fun clear() {
        records.clear()
        lastId = null
    }

    private fun trim() {
        while (records.size > capacity) {
            val oldest = records.keys.firstOrNull() ?: break
            records.remove(oldest)
            if (lastId == oldest) lastId = null
        }
    }

    companion object {
        const val DEFAULT_CAPACITY = 200

        /** 끝난 결과 본문을 기억하는 상한(문자). 200건 × 32K = 최대 약 6.4MB로 묶인다. */
        const val MAX_STORED_RESULT_CHARS = 32_768

        /** 앱이 받은 뒤 이 시간 안에 끝내지 못하면 EXPIRED로 닫는다(10분). */
        const val DEFAULT_TTL_MILLIS = 10 * 60 * 1000L
    }
}

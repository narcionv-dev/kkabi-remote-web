package com.kkabi.remoteweb.relay

/** 명령 실행 결과. 실패도 사람이 읽을 수 있는 한국어 이유를 담는다. */
sealed class CommandOutcome {
    data class Success(val data: Map<String, Any?>) : CommandOutcome()
    data class Failure(val error: String, /** 시간 초과로 실패했는가 — ACK 상태 TIMEOUT 판정에 쓴다. */ val timedOut: Boolean = false) : CommandOutcome()

    /**
     * `batch` 실행 결과 — 스텝별 결과 배열을 `data`로 그대로 싣는다(단일 JSON 배열).
     * [ok]는 모든 실행 스텝이 성공했는지, [error]는 첫 실패 스텝의 요약(성공이면 null)이다.
     */
    data class Batch(
        val steps: List<Map<String, Any?>>,
        val ok: Boolean,
        val error: String? = null,
        /**
         * v0.7.1 — 완료 상태머신 요약(`batchId`·`status`·카운트·`startedAt`/`completedAt`·`oledRequested`).
         * 있으면 `POST /result` 본문 최상위 선택 필드 `batch`로 실린다. 기존 `data`(스텝 배열)는 그대로다.
         */
        val summary: Map<String, Any?>? = null,
        /**
         * PR-T2 (opt-in `summary`/`compact`) — 원본 스텝 배열 대신 `data`로 실을 압축 요약
         * (`{ ok, stepCount, passedCount, failedCount, failedStepIndex, summary, steps }`).
         * null(기본)이면 기존처럼 [steps] 원본 배열을 `data`로 싣는다.
         */
        val compactData: Map<String, Any?>? = null,
    ) : CommandOutcome()
}

/**
 * `POST /result` 본문 만들기.
 *
 * 계약(v0.4.0~): `{ id, cmd, ok, data, error, at }`. 실패하면 `data`는 null, 성공하면 `error`는 null.
 * `batch`는 성공·실패와 무관하게 지금까지 실행한 스텝 결과 **배열**을 `data`에 싣는다.
 * 토큰·쿠키 같은 비밀 값은 절대 여기에 넣지 않는다(넣을 일이 생기면 호출부에서 걸러야 한다).
 *
 * **v0.7.0(P0-3 · Worker PR B #11)**: [ack]가 있으면 Worker가 보존하는 **타임라인 4필드**를 본문
 * 최상위에 플랫으로 싣는다 — `issuedAt`·`pickedUpAt`·`executedAt`·`reportedAt`(숫자, epoch ms).
 * [deviceStatus]가 있으면 `process`·`poll`·`webview`·`screen` 선택 기기 상태도 최상위에 싣는다.
 * 추가 필드는 Worker의 `parseResultInput`이 그대로 보존하거나(타임라인·기기 상태) 무시(`state`)하므로
 * 기존 응답 스키마와 100% 하위호환된다. 전이마다 쓰지 않고 **이 한 번의 `POST /result`만** 보낸다.
 */
object ResultPayload {

    /** 이보다 큰 본문은 만들지 않는다(Worker 상한 8MB보다 여유를 둔 값). */
    const val MAX_BODY_CHARS = 7_000_000

    fun encode(
        command: RelayCommand,
        outcome: CommandOutcome,
        at: Long,
        ack: CommandAckRecord? = null,
        deviceStatus: Map<String, String>? = null,
    ): String {
        val ok: Boolean
        val data: Any?
        val error: String?
        when (outcome) {
            is CommandOutcome.Success -> {
                ok = true
                data = outcome.data
                error = null
            }
            is CommandOutcome.Failure -> {
                ok = false
                data = null
                error = outcome.error
            }
            is CommandOutcome.Batch -> {
                ok = outcome.ok
                data = outcome.compactData ?: outcome.steps
                error = outcome.error
            }
        }
        val fields = linkedMapOf<String, Any?>(
            "id" to command.id,
            "cmd" to command.cmd.wire,
            "ok" to ok,
            "data" to data,
            "error" to error,
            "at" to at,
        )
        if (outcome is CommandOutcome.Batch && outcome.summary != null) {
            // v0.7.1 — batch 완료 상태 스냅샷(선택 필드, 하위호환).
            fields["batch"] = outcome.summary
        }
        if (ack != null) {
            // Worker PR B #11 — 타임라인 4필드를 본문 최상위에 플랫으로 보낸다(0 이상 숫자).
            val issuedAt = ack.issuedAtMillis.takeIf { it > 0L }
                ?: command.issuedAt.takeIf { it > 0L }
                ?: command.at
            fields["issuedAt"] = issuedAt.coerceAtLeast(0L)
            fields["pickedUpAt"] = ack.pickedUpAtMillis.coerceAtLeast(0L)
            fields["executedAt"] = ack.executedAtMillis.coerceAtLeast(0L)
            fields["reportedAt"] = (ack.reportedAtMillis.takeIf { it > 0L } ?: at).coerceAtLeast(0L)
            // Worker는 모르는 최상위 필드는 버린다 — 우리 쪽 `state` 응답과 로그 확인용.
            fields["state"] = ack.state.wire
        }
        if (deviceStatus != null) {
            for ((key, value) in deviceStatus) fields[key] = value
        }
        val body = Json.stringify(fields)
        if (body.length <= MAX_BODY_CHARS) return body
        return Json.stringify(
            Json.obj(
                "id" to command.id,
                "cmd" to command.cmd.wire,
                "ok" to false,
                "data" to null,
                "error" to "결과가 너무 큽니다(${body.length}자) — 전송하지 않았습니다",
                "at" to at,
                "state" to (ack?.state?.wire ?: AckState.FAILED.wire),
            ),
        )
    }

    /**
     * v0.7.1 — 같은 commandId가 다시 내려왔을 때 **다시 실행하지 않고** 기존 결과를 재전송할 본문.
     * 기억해 둔 결과 본문이 있으면 `duplicate:true`만 더해 그대로 쓰고, 크기 초과 등으로 없으면
     * `ok`·`error`·`state`만 담은 압축 본문을 만든다(결과 유실 방지, 비밀값 없음).
     */
    fun encodeDuplicate(record: CommandAckRecord, command: RelayCommand, at: Long): String {
        val stored = record.resultJson
        if (stored != null) {
            val parsed = Json.parseOrNull(stored)
            if (parsed is Map<*, *>) {
                val copy = LinkedHashMap<String, Any?>()
                for ((key, value) in parsed) copy[key.toString()] = value
                copy["duplicate"] = true
                val body = Json.stringify(copy)
                if (body.length <= MAX_BODY_CHARS) return body
            }
        }
        return Json.stringify(
            linkedMapOf<String, Any?>(
                "id" to command.id,
                "cmd" to command.cmd.wire,
                "ok" to (record.resultOk ?: (record.state == AckState.SUCCEEDED)),
                "data" to null,
                "error" to record.resultError,
                "at" to at,
                "state" to record.state.wire,
                "issuedAt" to (record.issuedAtMillis.takeIf { it > 0L } ?: command.at).coerceAtLeast(0L),
                "pickedUpAt" to record.pickedUpAtMillis.coerceAtLeast(0L),
                "executedAt" to record.executedAtMillis.coerceAtLeast(0L),
                "reportedAt" to record.reportedAtMillis.coerceAtLeast(0L),
                "duplicate" to true,
            ),
        )
    }
}

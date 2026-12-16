package com.kkabi.remoteweb.relay

/** 명령 실행 결과. 실패도 사람이 읽을 수 있는 한국어 이유를 담는다. */
sealed class CommandOutcome {
    data class Success(val data: Map<String, Any?>) : CommandOutcome()
    data class Failure(val error: String) : CommandOutcome()
}

/**
 * `POST /result` 본문 만들기.
 *
 * 계약: `{ id, cmd, ok, data, error, at }`. 실패하면 `data`는 null, 성공하면 `error`는 null.
 * 토큰·쿠키 같은 비밀 값은 절대 여기에 넣지 않는다(넣을 일이 생기면 호출부에서 걸러야 한다).
 */
object ResultPayload {

    /** 이보다 큰 본문은 만들지 않는다(Worker 상한 8MB보다 여유를 둔 값). */
    const val MAX_BODY_CHARS = 7_000_000

    fun encode(command: RelayCommand, outcome: CommandOutcome, at: Long): String {
        val body = Json.stringify(
            Json.obj(
                "id" to command.id,
                "cmd" to command.cmd.wire,
                "ok" to (outcome is CommandOutcome.Success),
                "data" to (outcome as? CommandOutcome.Success)?.data,
                "error" to (outcome as? CommandOutcome.Failure)?.error,
                "at" to at,
            ),
        )
        if (body.length <= MAX_BODY_CHARS) return body
        return Json.stringify(
            Json.obj(
                "id" to command.id,
                "cmd" to command.cmd.wire,
                "ok" to false,
                "data" to null,
                "error" to "결과가 너무 큽니다(${body.length}자) — 전송하지 않았습니다",
                "at" to at,
            ),
        )
    }
}

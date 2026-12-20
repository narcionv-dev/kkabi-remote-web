package com.kkabi.remoteweb.relay

/** 명령 실행 결과. 실패도 사람이 읽을 수 있는 한국어 이유를 담는다. */
sealed class CommandOutcome {
    data class Success(val data: Map<String, Any?>) : CommandOutcome()
    data class Failure(val error: String) : CommandOutcome()

    /**
     * `batch` 실행 결과 — 스텝별 결과 배열을 `data`로 그대로 싣는다(단일 JSON 배열).
     * [ok]는 모든 실행 스텝이 성공했는지, [error]는 첫 실패 스텝의 요약(성공이면 null)이다.
     */
    data class Batch(
        val steps: List<Map<String, Any?>>,
        val ok: Boolean,
        val error: String? = null,
    ) : CommandOutcome()
}

/**
 * `POST /result` 본문 만들기.
 *
 * 계약: `{ id, cmd, ok, data, error, at }`. 실패하면 `data`는 null, 성공하면 `error`는 null.
 * `batch`는 성공·실패와 무관하게 지금까지 실행한 스텝 결과 **배열**을 `data`에 싣는다.
 * 토큰·쿠키 같은 비밀 값은 절대 여기에 넣지 않는다(넣을 일이 생기면 호출부에서 걸러야 한다).
 */
object ResultPayload {

    /** 이보다 큰 본문은 만들지 않는다(Worker 상한 8MB보다 여유를 둔 값). */
    const val MAX_BODY_CHARS = 7_000_000

    fun encode(command: RelayCommand, outcome: CommandOutcome, at: Long): String {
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
                data = outcome.steps
                error = outcome.error
            }
        }
        val body = Json.stringify(
            Json.obj(
                "id" to command.id,
                "cmd" to command.cmd.wire,
                "ok" to ok,
                "data" to data,
                "error" to error,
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

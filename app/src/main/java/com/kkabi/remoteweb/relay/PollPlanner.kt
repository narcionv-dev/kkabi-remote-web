package com.kkabi.remoteweb.relay

/**
 * Worker 호출 결과. 상태 코드를 그대로 들고 다니며, 실패에는 재시도 여부를 붙인다.
 * 토큰·Authorization 헤더는 여기에 담지 않는다(로그·화면으로 새지 않게).
 */
sealed class RelayResponse {
    data class Ok(val status: Int, val body: String?) : RelayResponse()

    /** [retryable]이 false면 토큰·주소 같은 설정 문제라 재시도해도 그대로 실패한다. */
    data class Failed(val reason: String, val retryable: Boolean = true, val status: Int = 0) : RelayResponse()
}

/** 한 번의 폴링으로 정해진 다음 동작. 순수 함수라 JVM 테스트로 그대로 검증한다. */
sealed class PollStep {
    data class Run(val command: RelayCommand) : PollStep()
    /**
     * 이미 처리한 id. v0.7.1 — [command]가 있으면 폴러가 `CommandAckTracker`의 기존 결과를
     * **다시 실행하지 않고 재전송**(duplicate:true)한다.
     */
    data class Skip(val reason: String, val command: RelayCommand? = null) : PollStep()
    data object Idle : PollStep()
    data class Error(val reason: String, val retryable: Boolean) : PollStep()
}

object PollPlanner {

    /**
     * `GET /next` 응답을 다음 동작으로 바꾼다.
     * 이미 처리한 id는 [recent]에 기록하며 걸러 낸다(1회 실행 보장).
     */
    fun plan(response: RelayResponse, recent: RecentCommandIds): PollStep = when (response) {
        is RelayResponse.Failed -> PollStep.Error(response.reason, response.retryable)

        is RelayResponse.Ok -> {
            if (response.status == 204) {
                PollStep.Idle
            } else {
                when (val parsed = CommandParser.parseEnvelope(response.body)) {
                    CommandParse.Empty -> PollStep.Idle
                    is CommandParse.Bad -> PollStep.Error(parsed.reason, retryable = false)
                    is CommandParse.Ok -> {
                        if (recent.firstSight(parsed.command.id)) {
                            PollStep.Run(parsed.command)
                        } else {
                            PollStep.Skip("이미 처리한 명령: ${parsed.command.id}", parsed.command)
                        }
                    }
                }
            }
        }
    }
}

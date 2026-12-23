package com.kkabi.remoteweb.relay

/**
 * v0.8.1 — poller 안전 타임아웃(가드) 계산 정책(순수 Kotlin, Android API 없음).
 *
 * v0.7.0의 45초 가드([RelayPoller.MAX_COMMAND_EXECUTION_MILLIS])는 `batch`(최대 30초) + 여유를
 * 덮는 값이라 일반 명령에는 그대로 맞다. 그러나 v0.8.0 `upload_file`은
 *   ① `GET /file/:id` 다운로드 상한 60초([WebCommandRunner.DOWNLOAD_TIMEOUT_MILLIS]:
 *      404 재시도 백오프 합 45초 + 마지막 요청 여유 15초) 뒤
 *   ② 파일 선택기 대기 최대 30초([UploadFilePolicy.MAX_TIMEOUT_MS], `timeout_ms` 상한)까지
 * 이어져 최대 90초가 걸린다. 45초 가드를 그대로 두면 정상 업로드가 TIMEOUT으로 잘리고
 * 폴러가 먼저 다음 명령으로 넘어가 파일 선택기 Busy·결과 유실이 생긴다.
 *
 * - 일반 명령: 기본 가드(45초).
 * - `upload_file`·`set_file_input`: 60초 + 30초 + 준비·왕복 여유 5초 = **95초**
 *   (Worker 기본 명령 TTL 120초 안 — 가드가 TTL을 넘지 않는다).
 * - 명령에 `expiresAt`이 있으면 남은 시간(`expiresAt - now`)을 넘지 않도록 더 줄인다(이미 지났으면 1ms).
 * - 항상 1ms 이상.
 */
object CommandGuardPolicy {

    /** Worker 기본 명령 TTL(초) — `DEFAULT_COMMAND_TTL_SECONDS = 120`. */
    const val WORKER_DEFAULT_COMMAND_TTL_MILLIS = 120_000L

    /** 업로드 준비·스크립트 실행·메인 스레드 왕복 여유(ms). */
    const val UPLOAD_OVERHEAD_MARGIN_MILLIS = 5_000L

    /** 업로드 명령 가드 예산 — 다운로드 60초 + 선택기 대기 최대 30초 + 여유 5초 = 95초. */
    const val UPLOAD_EXECUTION_BUDGET_MILLIS: Long =
        WebCommandRunner.DOWNLOAD_TIMEOUT_MILLIS + UploadFilePolicy.MAX_TIMEOUT_MS + UPLOAD_OVERHEAD_MARGIN_MILLIS

    /**
     * 명령 종류에 따른 가드 예산(ms).
     * 업로드 명령은 기본 가드보다 짧아지지 않는다(예외적으로 큰 기본값을 주입한 테스트에서도 max).
     */
    fun budgetMillis(
        command: RelayCommand,
        defaultGuardMillis: Long = RelayPoller.MAX_COMMAND_EXECUTION_MILLIS,
    ): Long {
        val base = defaultGuardMillis.coerceAtLeast(1L)
        return if (command.cmd.isUploadFileCommand) maxOf(base, UPLOAD_EXECUTION_BUDGET_MILLIS) else base
    }

    /**
     * 지금부터 이 명령을 TIMEOUT으로 닫을 때까지 기다릴 시간(ms).
     * `expiresAt`이 있으면 남은 시간을 넘기지 않는다(이미 지났으면 1ms).
     */
    fun effectiveTimeoutMillis(
        command: RelayCommand,
        now: Long,
        defaultGuardMillis: Long = RelayPoller.MAX_COMMAND_EXECUTION_MILLIS,
    ): Long {
        val budget = budgetMillis(command, defaultGuardMillis)
        val expiresAt = command.expiresAt ?: return budget
        val remaining = expiresAt - now
        if (remaining <= 0L) return 1L
        return minOf(budget, remaining).coerceAtLeast(1L)
    }
}

package com.kkabi.remoteweb.relay

import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * v0.8.1 — poller 안전 타임아웃(가드) 계산 회귀 테스트.
 *
 * 45초 일반 가드가 `upload_file`(다운로드 60초 + 파일 선택기 최대 30초 = 90초)을 자르지 않도록
 * 업로드 예산 95초를 쓰고, Worker 명령 TTL 120초 안이며, `expiresAt`이 있으면 남은 시간을 넘지 않는다.
 */
class CommandGuardPolicyTest {

    private fun command(cmd: CommandName, expiresAt: Long? = null, args: Map<String, Any?> = emptyMap()): RelayCommand =
        RelayCommand(
            id = "guard-1",
            cmd = cmd,
            args = if (expiresAt != null) args + ("expiresAt" to expiresAt) else args,
            expiresAtMillis = 0L,
        )

    @Test
    fun `기본 가드는 45초이고 업로드 예산은 60초 더하기 30초 더하기 여유 5초로 95초다`() {
        assertEquals(45_000L, RelayPoller.MAX_COMMAND_EXECUTION_MILLIS)
        assertEquals(60_000L, WebCommandRunner.DOWNLOAD_TIMEOUT_MILLIS)
        assertEquals(30_000L, UploadFilePolicy.MAX_TIMEOUT_MS)
        assertEquals(5_000L, CommandGuardPolicy.UPLOAD_OVERHEAD_MARGIN_MILLIS)
        assertEquals(95_000L, CommandGuardPolicy.UPLOAD_EXECUTION_BUDGET_MILLIS)
        assertEquals(120_000L, CommandGuardPolicy.WORKER_DEFAULT_COMMAND_TTL_MILLIS)
    }

    @Test
    fun `업로드 예산은 최악의 다운로드 더하기 선택기 대기 90초를 덮고 Worker 기본 TTL 120초 안이다`() {
        val worstCase = WebCommandRunner.DOWNLOAD_TIMEOUT_MILLIS + UploadFilePolicy.MAX_TIMEOUT_MS
        assertEquals(90_000L, worstCase)
        assertTrue(
            "업로드 가드가 정상 최악 경로(90초)보다 커야 한다",
            CommandGuardPolicy.UPLOAD_EXECUTION_BUDGET_MILLIS > worstCase,
        )
        assertTrue(
            "업로드 가드가 Worker 기본 명령 TTL(120초)을 넘지 않아야 한다",
            CommandGuardPolicy.UPLOAD_EXECUTION_BUDGET_MILLIS < CommandGuardPolicy.WORKER_DEFAULT_COMMAND_TTL_MILLIS,
        )
        assertTrue(
            "재시도 백오프 합 45초가 다운로드 상한 60초 안이다",
            UploadFilePolicy.FILE_FETCH_RETRY_WINDOW_MS < WebCommandRunner.DOWNLOAD_TIMEOUT_MILLIS,
        )
    }

    @Test
    fun `일반 명령은 45초, upload_file 과 set_file_input 은 95초 가드를 받는다`() {
        val now = 1_000_000L
        for (cmd in listOf(CommandName.OPEN, CommandName.BATCH, CommandName.STATE, CommandName.SCREENSHOT, CommandName.EVAL)) {
            assertEquals("$cmd", 45_000L, CommandGuardPolicy.effectiveTimeoutMillis(command(cmd), now))
        }
        for (cmd in listOf(CommandName.UPLOAD_FILE, CommandName.SET_FILE_INPUT)) {
            assertEquals("$cmd", 95_000L, CommandGuardPolicy.effectiveTimeoutMillis(command(cmd), now))
        }
    }

    @Test
    fun `기본 가드를 주입해도 업로드 명령은 업로드 예산보다 짧게 내려가지 않는다`() {
        val now = 1_000_000L
        assertEquals(10_000L, CommandGuardPolicy.effectiveTimeoutMillis(command(CommandName.CLICK), now, defaultGuardMillis = 10_000L))
        assertEquals(95_000L, CommandGuardPolicy.effectiveTimeoutMillis(command(CommandName.UPLOAD_FILE), now, defaultGuardMillis = 10_000L))
        assertEquals(120_000L, CommandGuardPolicy.effectiveTimeoutMillis(command(CommandName.OPEN), now, defaultGuardMillis = 120_000L))
        assertEquals(120_000L, CommandGuardPolicy.effectiveTimeoutMillis(command(CommandName.UPLOAD_FILE), now, defaultGuardMillis = 120_000L))
        assertEquals("0 이하 주입도 최소 1ms", 1L, CommandGuardPolicy.effectiveTimeoutMillis(command(CommandName.OPEN), now, defaultGuardMillis = 0L))
    }

    @Test
    fun `expiresAt 이 있으면 남은 시간을 넘지 않고 이미 지났으면 1ms 로 닫는다`() {
        val now = 1_000_000L
        // 남은 시간이 예산보다 짧으면 남은 시간만 기다린다.
        assertEquals(20_000L, CommandGuardPolicy.effectiveTimeoutMillis(command(CommandName.UPLOAD_FILE, expiresAt = now + 20_000L), now))
        assertEquals(10_000L, CommandGuardPolicy.effectiveTimeoutMillis(command(CommandName.CLICK, expiresAt = now + 10_000L), now))
        // 남은 시간이 예산보다 길면 예산이 상한이다.
        assertEquals(95_000L, CommandGuardPolicy.effectiveTimeoutMillis(command(CommandName.UPLOAD_FILE, expiresAt = now + 200_000L), now))
        assertEquals(45_000L, CommandGuardPolicy.effectiveTimeoutMillis(command(CommandName.CLICK, expiresAt = now + 200_000L), now))
        // 경계값: 남은 시간 == 예산.
        assertEquals(95_000L, CommandGuardPolicy.effectiveTimeoutMillis(command(CommandName.UPLOAD_FILE, expiresAt = now + 95_000L), now))
        // 만료 시각이 지금이거나 이미 지났으면 1ms(0 이하 금지).
        assertEquals(1L, CommandGuardPolicy.effectiveTimeoutMillis(command(CommandName.UPLOAD_FILE, expiresAt = now), now))
        assertEquals(1L, CommandGuardPolicy.effectiveTimeoutMillis(command(CommandName.UPLOAD_FILE, expiresAt = now - 5_000L), now))
        // args.expiresAt 경로도 같은 규칙을 쓴다(expiresAtMillis=0).
        assertEquals(
            15_000L,
            CommandGuardPolicy.effectiveTimeoutMillis(command(CommandName.UPLOAD_FILE, expiresAt = now + 15_000L), now),
        )
    }
}

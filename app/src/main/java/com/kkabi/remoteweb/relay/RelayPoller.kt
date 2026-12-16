package com.kkabi.remoteweb.relay

import android.os.Handler
import android.os.HandlerThread
import java.util.concurrent.atomic.AtomicBoolean

/** 폴링 설정 한 벌. 토큰은 화면·로그로 나가지 않도록 여기서만 쓴다. */
data class RelayPollSettings(val relayUrl: String, val token: String)

/** 폴링 상태(화면 표시용). */
sealed class RelayStatus {
    data object NotConfigured : RelayStatus()
    data class Idle(val atMillis: Long) : RelayStatus()
    data class Executing(val command: CommandName) : RelayStatus()
    data class Error(val reason: String) : RelayStatus()
    data object Stopped : RelayStatus()

    val label: String
        get() = when (this) {
            NotConfigured -> "설정 필요"
            is Idle -> "대기 중"
            is Executing -> "${command.label} 실행"
            is Error -> "오류: $reason"
            Stopped -> "중지됨"
        }
}

/**
 * 3초 주기 폴링 루프.
 *
 * - 자기 스레드([HandlerThread])에서만 돌고, 명령 실행은 [CommandRunner]가 메인 스레드로 넘긴다.
 * - 성공하면 3초 뒤 다시, 대기 명령이 없으면(204) 3초 뒤 다시 확인한다.
 * - 실패는 [PollBackoff]로 3초 → 6초 → … 최대 60초까지 늘린다.
 * - [stop]에서 콜백·스레드를 모두 정리한다(서비스 종료 후 남는 스레드 없음).
 *
 * 네트워크·WebView에 의존하는 부분은 콜백으로 빼 두었고, 응답 해석은 [PollPlanner]가 맡는다.
 */
class RelayPoller(
    private val settings: () -> RelayPollSettings?,
    private val runner: CommandRunner,
    private val clientFactory: (String, String) -> RelayClient = { url, token -> RelayClient(url, token) },
    private val recentIds: RecentCommandIds = RecentCommandIds(),
    private val backoff: PollBackoff = PollBackoff(),
    private val pollIntervalMillis: Long = POLL_INTERVAL_MILLIS,
    private val onStatus: (RelayStatus) -> Unit = {},
) {

    private var thread: HandlerThread? = null
    private var handler: Handler? = null
    private val running = AtomicBoolean(false)
    private var client: RelayClient? = null
    private var clientKey: String = ""

    val isRunning: Boolean get() = running.get()

    fun start() {
        if (!running.compareAndSet(false, true)) return
        val worker = HandlerThread("relay-poll").also { it.start() }
        thread = worker
        val workerHandler = Handler(worker.looper)
        handler = workerHandler
        workerHandler.post(tick)
    }

    fun stop() {
        running.set(false)
        handler?.removeCallbacksAndMessages(null)
        handler = null
        thread?.quitSafely()
        thread = null
        client = null
        clientKey = ""
        onStatus(RelayStatus.Stopped)
    }

    private val tick = Runnable { pollOnce() }

    private fun pollOnce() {
        if (!running.get()) return

        val config = settings()
        if (config == null) {
            onStatus(RelayStatus.NotConfigured)
            schedule(pollIntervalMillis)
            return
        }

        val response = clientFor(config).fetchNext()
        when (val step = PollPlanner.plan(response, recentIds)) {
            PollStep.Idle -> {
                backoff.reset()
                onStatus(RelayStatus.Idle(System.currentTimeMillis()))
                schedule(pollIntervalMillis)
            }

            is PollStep.Skip -> {
                backoff.reset()
                onStatus(RelayStatus.Idle(System.currentTimeMillis()))
                schedule(SKIP_NEXT_MILLIS)
            }

            is PollStep.Error -> {
                onStatus(RelayStatus.Error(step.reason))
                schedule(if (step.retryable) backoff.nextDelayMillis() else pollIntervalMillis)
            }

            is PollStep.Run -> {
                backoff.reset()
                runCommand(clientFor(config), step.command)
            }
        }
    }

    private fun runCommand(client: RelayClient, command: RelayCommand) {
        onStatus(RelayStatus.Executing(command.cmd))
        runner.run(command) { outcome ->
            handler?.post {
                val body = ResultPayload.encode(command, outcome, System.currentTimeMillis())
                val response = client.postResult(body)
                if (response is RelayResponse.Failed) {
                    onStatus(RelayStatus.Error("결과 전송 실패: ${response.reason}"))
                    schedule(if (response.retryable) backoff.nextDelayMillis() else pollIntervalMillis)
                } else {
                    onStatus(RelayStatus.Idle(System.currentTimeMillis()))
                    schedule(AFTER_RESULT_MILLIS)
                }
            }
        }
    }

    private fun schedule(delayMillis: Long) {
        if (!running.get()) return
        val workerHandler = handler ?: return
        workerHandler.removeCallbacks(tick)
        workerHandler.postDelayed(tick, delayMillis.coerceAtLeast(0L))
    }

    private fun clientFor(config: RelayPollSettings): RelayClient {
        val key = config.relayUrl + "\u0000" + config.token
        val cached = client
        if (cached != null && clientKey == key) return cached
        val created = clientFactory(config.relayUrl, config.token)
        client = created
        clientKey = key
        return created
    }

    companion object {
        const val POLL_INTERVAL_MILLIS = 3_000L
        const val SKIP_NEXT_MILLIS = 300L
        const val AFTER_RESULT_MILLIS = 300L
    }
}

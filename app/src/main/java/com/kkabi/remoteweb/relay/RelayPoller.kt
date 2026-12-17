package com.kkabi.remoteweb.relay

import android.os.Handler
import android.os.HandlerThread
import com.kkabi.remoteweb.state.PollPhase
import com.kkabi.remoteweb.state.PollReport
import java.util.concurrent.atomic.AtomicBoolean

/**
 * 폴링 설정 한 벌. 토큰은 화면·로그로 나가지 않도록 여기서만 쓴다.
 *
 * [intervalMillis]는 지금 모드의 확인 간격(활성 3초 / 저전력 대기 30초)이다. 매 주기마다 설정을
 * 다시 읽으므로 `standby`·`resume` 명령이 들어오면 **폴러를 다시 만들지 않고** 다음 주기부터 바뀐다
 * ([poke]로 바로 앞당길 수 있다).
 */
data class RelayPollSettings(
    val relayUrl: String,
    val token: String,
    val intervalMillis: Long = RelayPoller.POLL_INTERVAL_MILLIS,
)

/**
 * 폴링 상태(화면 표시용).
 *
 * 한 줄 요약([label])과 함께, 화면·알림에 쓸 상세([report]: 최근 확인 시각·연속 실패·HTTP 코드·
 * 다음 재시도 간격)를 같이 들고 다닌다. 토큰·Authorization 헤더는 여기에 담지 않는다.
 */
sealed class RelayStatus {
    data object NotConfigured : RelayStatus()

    data class Idle(
        val atMillis: Long,
        val httpStatus: Int = 204,
        val nextDelayMillis: Long = RelayPoller.POLL_INTERVAL_MILLIS,
    ) : RelayStatus()

    data class Executing(
        val command: CommandName,
        val atMillis: Long = System.currentTimeMillis(),
        val httpStatus: Int = 200,
    ) : RelayStatus()

    data class Error(
        val reason: String,
        val atMillis: Long = System.currentTimeMillis(),
        val failures: Int = 1,
        val httpStatus: Int = 0,
        val nextDelayMillis: Long = RelayPoller.POLL_INTERVAL_MILLIS,
    ) : RelayStatus()

    data object Stopped : RelayStatus()

    val label: String
        get() = when (this) {
            NotConfigured -> "설정 필요"
            is Idle -> "대기 중"
            is Executing -> "${command.label} 실행"
            is Error -> "오류: $reason"
            Stopped -> "중지됨"
        }

    /** 화면·알림에 보여 줄 폴링 상세. 토큰은 들어가지 않는다. */
    val report: PollReport
        get() = when (this) {
            NotConfigured -> PollReport(PollPhase.NOT_CONFIGURED)
            Stopped -> PollReport(PollPhase.STOPPED)
            is Idle -> PollReport(
                phase = PollPhase.IDLE,
                lastPollAtMillis = atMillis,
                lastHttpStatus = httpStatus,
                nextDelayMillis = nextDelayMillis,
            )

            is Executing -> PollReport(
                phase = PollPhase.EXECUTING,
                lastPollAtMillis = atMillis,
                lastHttpStatus = httpStatus,
                commandLabel = command.label,
            )

            is Error -> PollReport(
                phase = PollPhase.ERROR,
                lastPollAtMillis = atMillis,
                consecutiveFailures = failures,
                lastHttpStatus = httpStatus,
                nextDelayMillis = nextDelayMillis,
                reason = reason,
            )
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

    /**
     * 다음 확인을 기다리지 않고 **바로 한 번** 확인한다(모드 변경·`resume` 직후).
     * 핸들러는 스레드 안전이고 같은 스레드에서 돌기 때문에 진행 중인 폴링과도 섞이지 않는다.
     */
    fun poke() {
        val workerHandler = handler ?: return
        workerHandler.removeCallbacks(tick)
        workerHandler.post(tick)
    }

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
        val httpStatus = httpStatusOf(response)
        val interval = config.intervalMillis.coerceAtLeast(MIN_INTERVAL_MILLIS)
        when (val step = PollPlanner.plan(response, recentIds)) {
            PollStep.Idle -> {
                backoff.reset()
                onStatus(
                    RelayStatus.Idle(
                        atMillis = System.currentTimeMillis(),
                        httpStatus = httpStatus,
                        nextDelayMillis = interval,
                    ),
                )
                schedule(interval)
            }

            is PollStep.Skip -> {
                backoff.reset()
                onStatus(
                    RelayStatus.Idle(
                        atMillis = System.currentTimeMillis(),
                        httpStatus = httpStatus,
                        nextDelayMillis = SKIP_NEXT_MILLIS,
                    ),
                )
                schedule(SKIP_NEXT_MILLIS)
            }

            is PollStep.Error -> {
                // 재시도할 실패면 백오프를 먼저 계산해 "몇 초 뒤 재시도"를 화면에 같이 남긴다.
                val delayMillis = if (step.retryable) backoff.nextDelayMillis() else interval
                onStatus(
                    RelayStatus.Error(
                        reason = step.reason,
                        atMillis = System.currentTimeMillis(),
                        failures = backoff.attempt.coerceAtLeast(1),
                        httpStatus = httpStatus,
                        nextDelayMillis = delayMillis,
                    ),
                )
                schedule(delayMillis)
            }

            is PollStep.Run -> {
                backoff.reset()
                runCommand(clientFor(config), step.command, httpStatus)
            }
        }
    }

    private fun runCommand(client: RelayClient, command: RelayCommand, httpStatus: Int) {
        onStatus(RelayStatus.Executing(command.cmd, System.currentTimeMillis(), httpStatus))
        runner.run(command) { outcome ->
            handler?.post {
                val body = ResultPayload.encode(command, outcome, System.currentTimeMillis())
                val response = client.postResult(body)
                if (response is RelayResponse.Failed) {
                    val delayMillis = if (response.retryable) backoff.nextDelayMillis() else pollIntervalMillis
                    onStatus(
                        RelayStatus.Error(
                            reason = "결과 전송 실패: ${response.reason}",
                            atMillis = System.currentTimeMillis(),
                            failures = backoff.attempt.coerceAtLeast(1),
                            httpStatus = response.status,
                            nextDelayMillis = delayMillis,
                        ),
                    )
                    schedule(delayMillis)
                } else {
                    onStatus(
                        RelayStatus.Idle(
                            atMillis = System.currentTimeMillis(),
                            httpStatus = httpStatusOf(response),
                            nextDelayMillis = AFTER_RESULT_MILLIS,
                        ),
                    )
                    schedule(AFTER_RESULT_MILLIS)
                }
            }
        }
    }

    /** 응답의 HTTP 상태 코드. 응답을 받지 못했으면 0. */
    private fun httpStatusOf(response: RelayResponse): Int = when (response) {
        is RelayResponse.Ok -> response.status
        is RelayResponse.Failed -> response.status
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
        /** 활성 모드 확인 간격. `RemoteMode.ACTIVE.pollIntervalMillis`와 같아야 한다(테스트로 확인). */
        const val POLL_INTERVAL_MILLIS = 3_000L
        /** 저전력 대기 확인 간격. `RemoteMode.STANDBY.pollIntervalMillis`와 같아야 한다. */
        const val STANDBY_INTERVAL_MILLIS = 30_000L
        /** 너무 짧은 간격으로 서버를 두드리지 않게 하는 하한. */
        const val MIN_INTERVAL_MILLIS = 1_000L
        const val SKIP_NEXT_MILLIS = 300L
        const val AFTER_RESULT_MILLIS = 300L
    }
}

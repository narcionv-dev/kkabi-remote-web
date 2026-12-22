package com.kkabi.remoteweb.relay

import android.os.Handler
import android.os.HandlerThread
import com.kkabi.remoteweb.state.DynamicPollPolicy
import com.kkabi.remoteweb.state.PollPhase
import com.kkabi.remoteweb.state.PollReport
import com.kkabi.remoteweb.state.RemoteMode
import java.util.concurrent.atomic.AtomicBoolean

/**
 * 폴링 설정 한 벌. 토큰은 화면·로그로 나가지 않도록 여기서만 쓴다.
 *
 * [mode]는 지금 동작 모드(활성/저전력 대기)다. 매 주기마다 설정을 다시 읽으므로 `standby`·`resume`
 * 명령이 들어오면 **폴러를 다시 만들지 않고** 다음 주기부터 바뀐다([poke]로 바로 앞당길 수 있다).
 * 활성 모드의 실제 간격은 [DynamicPollPolicy]가 정한다(작업 중·유예 창 0.75초 / 유휴 7초).
 */
data class RelayPollSettings(
    val relayUrl: String,
    val token: String,
    val mode: RemoteMode = RemoteMode.ACTIVE,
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
        val nextDelayMillis: Long = RelayPoller.IDLE_INTERVAL_MILLIS,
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
        val nextDelayMillis: Long = RelayPoller.IDLE_INTERVAL_MILLIS,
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
 * 동적 폴링 루프(v0.6.0 → v0.7.0).
 *
 * - **Android 폴링은 WebView·JS 타이머와 완전히 분리**된다: 자기 스레드([HandlerThread])의
 *   `HttpURLConnection`으로만 돌고, 명령 실행은 [CommandRunner]가 메인 스레드로 넘긴다.
 *   WebView가 멈추거나(=`state` 타임아웃 fallback·watchdog) 재생성 중이어도 `GET /next`와 결과 보고는
 *   계속된다. 명령이 아무리 오래도 **poller 스레드의 안전 타임아웃**([commandGuardTimeoutMillis])이
 *   걸려 있어 메인이 멈춰도 TIMEOUT 결과를 한 번 보내고 다음 폴링으로 넘어간다.
 * - 간격은 [DynamicPollPolicy]를 따른다: 명령 실행 중이거나 마지막 명령 완료 뒤 **30초 유예 창**
 *   (`activeUntil`) 안이면 0.75초, 유휴면 7초, 저전력 대기(`sleep`·`standby`)면 30초.
 * - **commandId ACK(v0.7.0 P0-3)**: `QUEUED → RECEIVED → RUNNING → SUCCEEDED/FAILED/TIMEOUT/CANCELLED/EXPIRED`를
 *   [CommandAckTracker]에 로컬로만 기록하고(전이마다 Worker에 쓰지 않는다), 최종 결과만 `POST /result` **1회**로
 *   보낸다. 같은 id는 다시 실행하지 않는다(idempotency). `expiresAt`이 지난 명령은 실행하지 않고 `EXPIRED`로
 *   실패 보고한다.
 * - `GET /next`와 `POST /result`에는 선택 기기 상태 힌트([DeviceHints])를 실어 Worker `/status`가 생존을
 *   판별하게 돕는다.
 * - 성공하면 다음 간격으로, 대기 명령이 없으면(204) 같은 규칙으로 다시 확인한다.
 * - 실패는 [PollBackoff]로 3초 → 6초 → … 최대 60초까지 늘린다.
 * - [stop]에서 콜백·스레드를 모두 정리한다(서비스 종료 후 남는 스레드 없음).
 */
class RelayPoller(
    private val settings: () -> RelayPollSettings?,
    private val runner: CommandRunner,
    private val clientFactory: (String, String) -> RelayClient = { url, token -> RelayClient(url, token) },
    private val recentIds: RecentCommandIds = RecentCommandIds(),
    private val backoff: PollBackoff = PollBackoff(),
    private val clock: () -> Long = System::currentTimeMillis,
    private val onStatus: (RelayStatus) -> Unit = {},
    private val ackTracker: CommandAckTracker = CommandAckTracker(),
    private val hints: () -> DeviceHints = { DeviceHints.UNKNOWN },
    private val commandGuardTimeoutMillis: Long = MAX_COMMAND_EXECUTION_MILLIS,
) {

    private var thread: HandlerThread? = null
    private var handler: Handler? = null
    private val running = AtomicBoolean(false)
    private var client: RelayClient? = null
    private var clientKey: String = ""

    /** 유예 창이 끝나는 시각(epoch ms). 0이면 창 없음. 폴링 스레드가 갱신하고 화면·state가 읽는다. */
    @Volatile
    private var activeUntilMillis: Long = 0L

    /** 지금 명령을 실행 중인가. */
    @Volatile
    private var executing: Boolean = false

    /** 마지막 설정의 대기 여부 — [currentIntervalMillis] 기본값 판단용. */
    @Volatile
    private var standby: Boolean = false

    val isRunning: Boolean get() = running.get()

    /** 유예 창 종료 시각(epoch ms). */
    fun activeUntilMillis(): Long = activeUntilMillis

    /** 마지막 명령 ACK(있으면). `state` 응답의 `commandAck`에 쓴다. */
    fun lastAck(): CommandAckRecord? = ackTracker.last()

    /** ACK 기록 스냅샷(테스트·진단용 — 비밀값 없음). */
    fun ackSnapshot(): List<CommandAckRecord> = ackTracker.snapshot()

    /**
     * 지금 모드에서 실제로 다음 확인까지 기다릴 간격(ms).
     * 화면·`state` 응답의 `pollIntervalMillis`가 이 값이다.
     */
    fun currentIntervalMillis(mode: RemoteMode = if (standby) RemoteMode.STANDBY else RemoteMode.ACTIVE): Long =
        DynamicPollPolicy.intervalMillis(clock(), activeUntilMillis, executing, mode.standby)
            .coerceAtLeast(MIN_INTERVAL_MILLIS)

    /**
     * 다음 확인을 기다리지 않고 **바로 한 번** 확인한다(모드 변경·`resume` 직후).
     * 핸들러는 스레드 안전하고 같은 스레드에서 돌기 때문에 진행 중인 폴링과도 섞이지 않는다.
     */
    fun poke() {
        val workerHandler = handler ?: return
        workerHandler.removeCallbacks(tick)
        workerHandler.post(tick)
    }

    fun start() {
        if (!running.compareAndSet(false, true)) return
        // 시작 직후 30초 동안은 빠른 확인(0.75초)으로 명령을 빨리 받는다.
        activeUntilMillis = DynamicPollPolicy.activeUntil(clock())
        executing = false
        val worker = HandlerThread("relay-poll").also { it.start() }
        thread = worker
        val workerHandler = Handler(worker.looper)
        handler = workerHandler
        workerHandler.post(tick)
    }

    fun stop() {
        running.set(false)
        // 아직 끝나지 않은 명령은 CANCELLED로 닫는다(다음 세션에서 새 tracker).
        for (record in ackTracker.snapshot()) {
            if (!record.state.terminal) ackTracker.cancel(record.id, "서비스 중지", clock())
        }
        handler?.removeCallbacksAndMessages(null)
        handler = null
        thread?.quitSafely()
        thread = null
        client = null
        clientKey = ""
        executing = false
        activeUntilMillis = 0L
        standby = false
        onStatus(RelayStatus.Stopped)
    }

    private val tick = Runnable { pollOnce() }

    private fun pollOnce() {
        if (!running.get()) return

        val config = settings()
        if (config == null) {
            standby = false
            onStatus(RelayStatus.NotConfigured)
            schedule(IDLE_INTERVAL_MILLIS)
            return
        }
        standby = config.mode.standby
        // 오래된 RECEIVED/RUNNING 레코드는 EXPIRED로 정리(로컬만).
        ackTracker.expireStale(clock())

        val response = clientFor(config).fetchNext(buildHints())
        val httpStatus = httpStatusOf(response)
        val interval = intervalFor(config)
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
                // 이미 처리한 명령이 다시 왔을 때 — 다음 간격 규칙을 그대로 따른다.
                onStatus(
                    RelayStatus.Idle(
                        atMillis = System.currentTimeMillis(),
                        httpStatus = httpStatus,
                        nextDelayMillis = interval,
                    ),
                )
                schedule(interval)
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
                val command = step.command
                val now = clock()
                val issuedAt = if (command.issuedAt > 0L) command.issuedAt else command.at
                val expiresAt = command.expiresAt ?: 0L
                // idempotency: 이미 받은/처리한 commandId면 다시 실행하지 않는다.
                if (!ackTracker.onReceived(command.id, command.cmd, issuedAt, expiresAt, now)) {
                    onStatus(
                        RelayStatus.Idle(
                            atMillis = System.currentTimeMillis(),
                            httpStatus = httpStatus,
                            nextDelayMillis = interval,
                        ),
                    )
                    schedule(interval)
                    return
                }
                if (expiresAt > 0L && now > expiresAt) {
                    // 만료 명령 — 실행하지 않고 EXPIRED로 한 번만 보고한다.
                    val outcome = CommandOutcome.Failure("명령이 만료되었습니다 (EXPIRED)")
                    val ack = ackTracker.onFinished(command.id, AckState.EXPIRED, outcome.error, clock())
                    reportOnly(clientFor(config), command, outcome, ack, httpStatus)
                    return
                }
                runCommand(clientFor(config), command, httpStatus)
            }
        }
    }

    /** `GET /next`·`POST /result`에 실을 기기 상태 힌트 — poll은 폴러가 직접 계산한다. */
    private fun buildHints(): DeviceHints {
        val base = hints()
        val now = clock()
        val pollState = when {
            executing || now < activeUntilMillis -> "ACTIVE"
            backoff.attempt > 0 -> "STALLED"
            else -> "IDLE"
        }
        return base.copy(
            poll = pollState,
            mode = if (standby) "standby" else "active",
        )
    }

    private fun runCommand(client: RelayClient, command: RelayCommand, httpStatus: Int) {
        executing = true
        ackTracker.onRunning(command.id, clock())
        onStatus(RelayStatus.Executing(command.cmd, System.currentTimeMillis(), httpStatus))
        val settled = AtomicBoolean(false)
        val workerHandler = handler

        // poller 스레드의 안전 타임아웃 — 메인/WebView가 멈춰도 TIMEOUT 결과를 한 번 보내고 다음 폴링으로 간다.
        val guard = object : Runnable {
            override fun run() {
                if (settled.compareAndSet(false, true)) {
                    val outcome = CommandOutcome.Failure(
                        "명령 실행 시간 초과(안전 타임아웃 ${commandGuardTimeoutMillis}ms)",
                        timedOut = true,
                    )
                    val ack = ackTracker.onFinished(command.id, AckState.TIMEOUT, outcome.error, clock())
                    onCommandSettled(client, command, outcome, ack, httpStatus)
                }
            }
        }
        workerHandler?.postDelayed(guard, commandGuardTimeoutMillis.coerceAtLeast(1L))

        runner.run(command) { outcome ->
            if (settled.compareAndSet(false, true)) {
                workerHandler?.removeCallbacks(guard)
                val ack = ackTracker.finishFromOutcome(command.id, outcome, clock())
                val dispatch = Runnable { onCommandSettled(client, command, outcome, ack, httpStatus) }
                if (workerHandler != null) workerHandler.post(dispatch) else dispatch.run()
            }
        }
    }

    /** 만료 명령 — 실행하지 않고 결과만 한 번 보고한 뒤 다음 폴링을 예약한다. */
    private fun reportOnly(
        client: RelayClient,
        command: RelayCommand,
        outcome: CommandOutcome,
        ack: CommandAckRecord?,
        httpStatus: Int,
    ) {
        onCommandSettled(client, command, outcome, ack, httpStatus)
    }

    /** 명령 완료 — 유예 창을 열고 결과를 `POST /result` 1회로 보낸 뒤 다음 확인을 예약한다. */
    private fun onCommandSettled(
        client: RelayClient,
        command: RelayCommand,
        outcome: CommandOutcome,
        ack: CommandAckRecord?,
        httpStatus: Int,
    ) {
        executing = false
        val now = System.currentTimeMillis()
        activeUntilMillis = DynamicPollPolicy.activeUntil(clock())
        val latest = settings()
        standby = latest?.mode?.standby ?: false
        val body = ResultPayload.encode(
            command = command,
            outcome = outcome,
            at = now,
            ack = ack,
            deviceStatus = buildHints().toResultFields(),
        )
        val response = client.postResult(body)
        if (response is RelayResponse.Failed) {
            val delayMillis = if (response.retryable) {
                backoff.nextDelayMillis()
            } else {
                latest?.let { intervalFor(it) } ?: IDLE_INTERVAL_MILLIS
            }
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
            val delayMillis = latest?.let { intervalFor(it) } ?: IDLE_INTERVAL_MILLIS
            onStatus(
                RelayStatus.Idle(
                    atMillis = System.currentTimeMillis(),
                    httpStatus = httpStatusOf(response),
                    nextDelayMillis = delayMillis,
                ),
            )
            schedule(delayMillis)
        }
    }

    /** 지금 설정(모드)과 유예 창·실행 여부로 정한 다음 확인 간격. */
    private fun intervalFor(config: RelayPollSettings): Long =
        DynamicPollPolicy.intervalMillis(clock(), activeUntilMillis, executing, config.mode.standby)
            .coerceAtLeast(MIN_INTERVAL_MILLIS)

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
        /** 작업 실행 중·유예 창 안의 확인 간격(0.75초). */
        const val ACTIVE_INTERVAL_MILLIS = DynamicPollPolicy.ACTIVE_INTERVAL_MILLIS
        /** 유휴(활성 모드) 확인 간격(7초). */
        const val IDLE_INTERVAL_MILLIS = DynamicPollPolicy.IDLE_INTERVAL_MILLIS
        /** 마지막 명령 완료 뒤 빠른 확인을 유지하는 유예 창(30초). */
        const val GRACE_WINDOW_MILLIS = DynamicPollPolicy.GRACE_WINDOW_MILLIS
        /** 저전력 대기 확인 간격(30초). */
        const val STANDBY_INTERVAL_MILLIS = DynamicPollPolicy.STANDBY_INTERVAL_MILLIS
        /** 너무 짧은 간격으로 서버를 두드리지 않게 하는 하한. */
        const val MIN_INTERVAL_MILLIS = DynamicPollPolicy.MIN_INTERVAL_MILLIS
        /** 호환 별칭 — 활성 모드의 유휴 간격(예전 `POLL_INTERVAL_MILLIS` 자리, 이제 7초). */
        const val POLL_INTERVAL_MILLIS = IDLE_INTERVAL_MILLIS
        /** 한 명령이 poller 안에서 붙잡힐 수 있는 최대 시간 — 넘기면 TIMEOUT으로 닫는다(batch 30초 상한 + 여유). */
        const val MAX_COMMAND_EXECUTION_MILLIS = 45_000L
    }
}

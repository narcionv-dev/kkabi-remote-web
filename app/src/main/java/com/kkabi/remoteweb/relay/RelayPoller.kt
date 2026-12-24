package com.kkabi.remoteweb.relay

import android.os.Handler
import android.os.HandlerThread
import com.kkabi.remoteweb.state.DynamicPollPolicy
import com.kkabi.remoteweb.state.PollCapGuard
import com.kkabi.remoteweb.state.PollPhase
import com.kkabi.remoteweb.state.PollReport
import com.kkabi.remoteweb.state.RemoteMode
import com.kkabi.remoteweb.state.RemoteRingLog
import com.kkabi.remoteweb.state.RingLogKind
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
 *   계속된다. 명령이 아무리 오래도 **poller 스레드의 안전 타임아웃**이 걸려 있어 메인이 멈춰도
 *   TIMEOUT 결과를 한 번 보내고 다음 폴링으로 넘어간다. 타임아웃 값은 [CommandGuardPolicy]가
 *   명령별로 정한다(v0.8.1: 일반 45초, `upload_file`은 다운로드 60초+선택기 30초를 덮는 95초,
 *   `expiresAt`이 있으면 남은 시간을 넘지 않음). 타임아웃으로 닫을 때는 [CommandRunner.cancel]로
 *   실행기 쪽 작업(업로드 다운로드·선택기 대기)도 취소해 선택기 콜백 `null` 해제·임시 파일 정리를
 *   맡긴다.
 * - 간격은 [DynamicPollPolicy]를 따른다: 명령 실행 중이거나 마지막 명령 완료 뒤 **30초 유예 창**
 *   (`activeUntil`) 안이면 0.75초, 유휴면 7초, 저전력 대기(`sleep`·`standby`)면 30초.
 *   **v0.8.4 폴링 상한** — [PollCapGuard]가 빠른(0.75초) 구간에 상한을 건다: 연속 빈 응답
 *   8회(약 6초) 또는 한 번 열린 빠른 폴링 구간 누적 60초를 넘기면 3초 이상으로 내리고,
 *   마지막 명령 뒤 60초 동안 조용하면 다시 0.75초 burst를 허용한다(정상 명령 응답 속도 유지).
 * - **commandId ACK(v0.7.0 P0-3)**: `QUEUED → RECEIVED → RUNNING → SUCCEEDED/FAILED/TIMEOUT/CANCELLED/EXPIRED`를
 *   [CommandAckTracker]에 로컬로만 기록하고(전이마다 Worker에 쓰지 않는다), 최종 결과만 `POST /result` **1회**로
 *   보낸다. 같은 id는 다시 실행하지 않는다(idempotency). `expiresAt`이 지난 명령은 실행하지 않고 `EXPIRED`로
 *   실패 보고한다.
 * - **v0.8.1 명령 처리 흐름(가드 정합)**: 명령 수신(`onReceived`) → **인자 검증**([CommandParser.validate] —
 *   `upload_file`은 [UploadFilePolicy.validateCommandArgs]까지, 실패하면 RUNNING·가드 없이 FAILED) →
 *   **실행 가능 확인**(중복 id는 재실행 없이 기존 결과 재전송, `expiresAt` 지남은 EXPIRED) → **타임아웃 설정**
 *   ([CommandGuardPolicy]: 일반 45초·업로드 95초, `expiresAt`이 있으면 남은 시간 이하) → **실행**([CommandRunner.run]) →
 *   성공/실패/타임아웃(가드가 먼저면 [CommandRunner.cancel]로 실행기 취소 후 TIMEOUT) → **상태 기록**
 *   ([CommandAckTracker] + 결과 `POST /result` 1회).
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
    /** v0.7.1 — 결과 전송 실패 대비 로컬 대기열(상한 200, 비밀값 없음). */
    private val resultQueue: ResultQueue = ResultQueue(),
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

    /** 지금 실행기로 넘긴 명령 id(없으면 null) — 타임아웃·중지 때 [CommandRunner.cancel]에 쓴다. */
    @Volatile
    private var activeCommandId: String? = null

    /** 마지막 설정의 대기 여부 — [currentIntervalMillis] 기본값 판단용. */
    @Volatile
    private var standby: Boolean = false

    /** v0.8.4 — 0.75초 초고빈도 폴링 상한 가드(연속 빈 응답·누적 burst 상한). */
    private val pollCap = PollCapGuard()

    /** v0.8.4 — 상한 상태 변화를 링버퍼에 한 번만 남기기 위한 마지막 사유. */
    private var lastCapReason: String? = null

    /** v0.7.1 — 마지막으로 Worker에 성공(2xx) 응답을 받은 시각(epoch ms, 0이면 없음). ANDROID 연결 축에 쓴다. */
    @Volatile
    private var lastHttpOkAtMillis: Long = 0L

    /** v0.7.1 — 링버퍼 폴링 기록을 상태 변화 때만 남기기 위한 마지막 폴링 결과. */
    private var lastPollOutcome: String = ""

    val isRunning: Boolean get() = running.get()

    /** 유예 창 종료 시각(epoch ms). */
    fun activeUntilMillis(): Long = activeUntilMillis

    /** 마지막 명령 ACK(있으면). `state` 응답의 `commandAck`에 쓴다. */
    fun lastAck(): CommandAckRecord? = ackTracker.last()

    /** ACK 기록 스냅샷(테스트·진단용 — 비밀값 없음). */
    fun ackSnapshot(): List<CommandAckRecord> = ackTracker.snapshot()

    /** v0.7.1 — 마지막 Worker 성공 응답 시각(ms, 0이면 아직 없음). */
    fun lastHttpOkAtMillis(): Long = lastHttpOkAtMillis

    /** v0.7.1 — 아직 못 보낸 결과 대기열 개수. */
    fun queuedResultCount(): Int = resultQueue.size()

    /**
     * 지금 모드에서 실제로 다음 확인까지 기다릴 간격(ms).
     * 화면·`state` 응답의 `pollIntervalMillis`가 이 값이다.
     */
    fun currentIntervalMillis(mode: RemoteMode = if (standby) RemoteMode.STANDBY else RemoteMode.ACTIVE): Long {
        val now = clock()
        val base = DynamicPollPolicy.intervalMillis(now, activeUntilMillis, executing, mode.standby)
            .coerceAtLeast(MIN_INTERVAL_MILLIS)
        return pollCap.previewInterval(now, base, mode.standby)
    }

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
        pollCap.reset()
        lastCapReason = null
        val worker = HandlerThread("relay-poll").also { it.start() }
        thread = worker
        val workerHandler = Handler(worker.looper)
        handler = workerHandler
        workerHandler.post(tick)
    }

    fun stop() {
        running.set(false)
        // 실행 중이던 명령은 실행기 쪽 작업도 취소한다(업로드 스레드 인터럽트·장전 파일 정리).
        activeCommandId?.let { runCatching { runner.cancel(it) } }
        activeCommandId = null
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
        pollCap.reset()
        lastCapReason = null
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

        val client = clientFor(config)
        // v0.7.1 — 못 보낸 결과가 있으면 먼저 재전송한다(성공한 것만 지우고, 실패하면 백오프 후 다시).
        if (!resultQueue.isEmpty()) {
            val flushed = flushResultQueue(client, config)
            if (!flushed) {
                val delayMillis = backoff.nextDelayMillis()
                onStatus(
                    RelayStatus.Error(
                        reason = "결과 대기열 재전송 실패(${resultQueue.size()}건 남음)",
                        atMillis = System.currentTimeMillis(),
                        failures = backoff.attempt.coerceAtLeast(1),
                        httpStatus = 0,
                        nextDelayMillis = delayMillis,
                    ),
                )
                schedule(delayMillis)
                return
            }
        }

        val response = client.fetchNext(buildHints())
        val httpStatus = httpStatusOf(response)
        if (response is RelayResponse.Ok) {
            markHttpOk()
        } else if (response is RelayResponse.Failed && response.retryable) {
            RemoteRingLog.ring.add(RingLogKind.NETWORK_OFFLINE, "poll failed: ${response.reason}")
        }
        when (val step = PollPlanner.plan(response, recentIds)) {
            PollStep.Idle -> {
                backoff.reset()
                val interval = intervalFor(config, emptyPoll = true)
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
                // v0.7.1 — 이미 끝낸 commandId가 다시 내려오면 **재실행하지 않고 기존 결과를 재전송**한다(duplicate:true).
                val duplicate = step.command
                val record = duplicate?.let { ackTracker.terminalFor(it.id) }
                if (duplicate != null && record != null) {
                    backoff.reset()
                    pollCap.noteCommand(clock())
                    val body = ResultPayload.encodeDuplicate(record, duplicate, clock())
                    RemoteRingLog.ring.add(RingLogKind.COMMAND_DUPLICATE, "resend result for ${duplicate.cmd.wire} id=${duplicate.id}")
                    deliverResult(client, body, httpStatus, config)
                    return
                }
                logPollOutcome("SKIP")
                val interval = intervalFor(config, emptyPoll = true)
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
                val interval = intervalFor(config, emptyPoll = true)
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
                    // 이미 끝난 명령이면 기존 결과를 재전송한다(재실행 X). 아직 실행 중이면 그냥 건너뛴다.
                    val record = ackTracker.terminalFor(command.id)
                    if (record != null) {
                        pollCap.noteCommand(clock())
                        val body = ResultPayload.encodeDuplicate(record, command, now)
                        RemoteRingLog.ring.add(RingLogKind.COMMAND_DUPLICATE, "resend result for ${command.cmd.wire} id=${command.id}")
                        deliverResult(client, body, httpStatus, config)
                        return
                    }
                    val interval = intervalFor(config, emptyPoll = true)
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
                pollCap.noteCommand(clock())
                logPollOutcome("CMD")
                RemoteRingLog.ring.add(RingLogKind.COMMAND_PICKUP, "${command.cmd.wire} id=${command.id}")
                if (expiresAt > 0L && now > expiresAt) {
                    // 만료 명령 — 실행하지 않고 EXPIRED로 한 번만 보고한다.
                    val outcome = CommandOutcome.Failure("명령이 만료되었습니다 (EXPIRED)")
                    val ack = ackTracker.onFinished(command.id, AckState.EXPIRED, outcome.error, clock())
                    reportOnly(clientFor(config), command, outcome, ack, httpStatus)
                    return
                }
                // 인자 검증을 타임아웃 설정·실행 전에 한다(잘못된 upload_file 인자 등은 RUNNING 없이 FAILED로 닫림).
                // 실행기([WebCommandRunner])도 같은 검증을 한 번 더 한다(Worker 응답을 믿지 않는 2차 검증).
                val invalid = CommandParser.validate(command)
                if (invalid != null) {
                    val outcome = CommandOutcome.Failure(invalid)
                    val ack = ackTracker.onFinished(command.id, AckState.FAILED, invalid, clock())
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
        activeCommandId = command.id
        ackTracker.onRunning(command.id, clock())
        onStatus(RelayStatus.Executing(command.cmd, System.currentTimeMillis(), httpStatus))
        val settled = AtomicBoolean(false)
        val workerHandler = handler
        val guardMillis = CommandGuardPolicy.effectiveTimeoutMillis(command, clock(), commandGuardTimeoutMillis)

        // poller 스레드의 안전 타임아웃 — 메인/WebView가 멈춰도 TIMEOUT 결과를 한 번 보내고 다음 폴링으로 간다.
        val guard = object : Runnable {
            override fun run() {
                if (settled.compareAndSet(false, true)) {
                    activeCommandId = null
                    // 업로드처럼 취소 가능한 명령은 실행기 쪽 작업도 중단한다(스레드 인터럽트·장전 파일 정리).
                    runCatching { runner.cancel(command.id) }
                    val outcome = CommandOutcome.Failure(
                        "명령 실행 시간 초과(안전 타임아웃 ${guardMillis}ms)",
                        timedOut = true,
                    )
                    val ack = ackTracker.onFinished(command.id, AckState.TIMEOUT, outcome.error, clock())
                    onCommandSettled(client, command, outcome, ack, httpStatus)
                }
            }
        }
        workerHandler?.postDelayed(guard, guardMillis.coerceAtLeast(1L))

        runner.run(command) { outcome ->
            if (settled.compareAndSet(false, true)) {
                activeCommandId = null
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
        // 서비스 중지 뒤 늦게 도착한 콜백은 결과를 보내지 않고 버린다(중지 시 ACK는 이미 CANCELLED).
        if (!running.get()) return
        activeCommandId = null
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
        // v0.7.1 — 같은 commandId 재배달 때 다시 실행 없이 재전송할 수 있게 결과 본문을 기억한다(상한 있음).
        val outcomeOk = when (outcome) {
            is CommandOutcome.Success -> true
            is CommandOutcome.Batch -> outcome.ok
            is CommandOutcome.Failure -> false
        }
        val outcomeError = when (outcome) {
            is CommandOutcome.Success -> null
            is CommandOutcome.Batch -> outcome.error
            is CommandOutcome.Failure -> outcome.error
        }
        ackTracker.recordResultBody(command.id, body, outcomeOk, outcomeError)
        deliverResult(client, body, httpStatus, latest, command.cmd, outcomeOk)
    }

    /**
     * 결과 본문을 보낸다. 성공하면 지금 규칙대로 다음 폴링을 예약하고, 일시 실패면 버리지 않고
     * [resultQueue]에 넣어 두었다가 다음 tick에서 먼저 재전송한다(v0.7.1).
     */
    private fun deliverResult(
        client: RelayClient,
        body: String,
        httpStatus: Int,
        config: RelayPollSettings? = settings(),
        cmd: CommandName? = null,
        ok: Boolean? = null,
    ) {
        val response = client.postResult(body)
        if (response is RelayResponse.Failed) {
            if (response.retryable) {
                val added = resultQueue.enqueue(body)
                RemoteRingLog.ring.add(
                    RingLogKind.RESULT_QUEUED,
                    "${cmd?.wire ?: "result"} queued=${resultQueue.size()} added=$added",
                )
                RemoteRingLog.ring.add(RingLogKind.NETWORK_OFFLINE, "result post failed: ${response.reason}")
                val delayMillis = backoff.nextDelayMillis()
                onStatus(
                    RelayStatus.Error(
                        reason = "결과 전송 실패(대기열 보관 ${resultQueue.size()}건): ${response.reason}",
                        atMillis = System.currentTimeMillis(),
                        failures = backoff.attempt.coerceAtLeast(1),
                        httpStatus = response.status,
                        nextDelayMillis = delayMillis,
                    ),
                )
                schedule(delayMillis)
            } else {
                RemoteRingLog.ring.add(RingLogKind.RESULT_FAILED, "${cmd?.wire ?: "result"}: ${response.reason}")
                val delayMillis = config?.let { intervalFor(it) } ?: IDLE_INTERVAL_MILLIS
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
            }
            return
        }
        val status = httpStatusOf(response)
        markHttpOk()
        RemoteRingLog.ring.add(
            RingLogKind.RESULT_SUCCESS,
            "${cmd?.wire ?: "result"} ok=${ok ?: "?"} http=$status",
        )
        val delayMillis = config?.let { intervalFor(it) } ?: IDLE_INTERVAL_MILLIS
        onStatus(
            RelayStatus.Idle(
                atMillis = System.currentTimeMillis(),
                httpStatus = status,
                nextDelayMillis = delayMillis,
            ),
        )
        schedule(delayMillis)
    }

    /**
     * 대기열의 못 보낸 결과를 FIFO로 재전송한다.
     * 성공·재시도 불가(4xx)면 지우고 계속, 일시 실패면 거기서 멈추고 `false`를 돌려준다.
     */
    private fun flushResultQueue(client: RelayClient, config: RelayPollSettings): Boolean {
        var sent = 0
        while (!resultQueue.isEmpty() && sent < MAX_FLUSH_PER_TICK) {
            val body = resultQueue.peek() ?: break
            val response = client.postResult(body)
            if (response is RelayResponse.Failed) {
                if (response.retryable) return false
                // 4xx(잘못된 본문·인증 오류)는 다시 보내도 같으므로 버린다.
                resultQueue.removeFirst()
                RemoteRingLog.ring.add(RingLogKind.RESULT_FAILED, "queued result dropped: ${response.reason}")
                continue
            }
            resultQueue.removeFirst()
            sent += 1
            markHttpOk()
            RemoteRingLog.ring.add(RingLogKind.RESULT_SUCCESS, "queued result resent (left=${resultQueue.size()})")
        }
        if (!resultQueue.isEmpty()) {
            // 이번 tick에서 다 못 보냈으면 다음 tick에 이어서 보낸다.
            return true
        }
        return true
    }

    private fun markHttpOk() {
        val wasOffline = lastHttpOkAtMillis == 0L || clock() - lastHttpOkAtMillis > 30_000L
        lastHttpOkAtMillis = clock()
        if (wasOffline) RemoteRingLog.ring.add(RingLogKind.NETWORK_ONLINE, "worker reachable")
    }

    private fun logPollOutcome(outcome: String) {
        if (outcome == lastPollOutcome) return
        lastPollOutcome = outcome
        RemoteRingLog.ring.add(RingLogKind.POLL, "poll $outcome")
    }

    /**
     * 지금 설정(모드)·유예 창·실행 여부로 정한 다음 확인 간격에 v0.8.4 폴링 상한([PollCapGuard])을 적용한다.
     * [emptyPoll]이 true면 방금 응답이 명령 없는 빈 응답이었음을 상한 가드에 알린다.
     */
    private fun intervalFor(config: RelayPollSettings, emptyPoll: Boolean = false): Long {
        val now = clock()
        val base = DynamicPollPolicy.intervalMillis(now, activeUntilMillis, executing, config.mode.standby)
            .coerceAtLeast(MIN_INTERVAL_MILLIS)
        val interval = pollCap.nextInterval(now, base, config.mode.standby, emptyPoll)
        val reason = pollCap.capReason()
        if (reason != lastCapReason) {
            lastCapReason = reason
            RemoteRingLog.ring.add(
                RingLogKind.POLL,
                if (reason == null) "poll cap cleared" else "poll cap: $reason",
            )
        }
        return interval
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
        /**
         * 일반 명령이 poller 안에서 붙잡힐 수 있는 최대 시간 — 넘기면 TIMEOUT으로 닫는다(batch 30초 상한 + 여유).
         * `upload_file`·`set_file_input`은 [CommandGuardPolicy.UPLOAD_EXECUTION_BUDGET_MILLIS](95초)를 쓴다.
         */
        const val MAX_COMMAND_EXECUTION_MILLIS = 45_000L
        /** v0.7.1 — 한 tick에서 대기열 결과를 재전송하는 최대 건수(긴 막힘 방지). */
        const val MAX_FLUSH_PER_TICK = 5
    }
}

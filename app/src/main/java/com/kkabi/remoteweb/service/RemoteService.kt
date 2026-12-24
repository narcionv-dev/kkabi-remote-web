package com.kkabi.remoteweb.service

import android.app.KeyguardManager
import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.Manifest
import android.net.ConnectivityManager
import android.net.NetworkCapabilities
import android.net.wifi.WifiManager
import android.os.Build
import android.os.Environment
import android.os.Handler
import android.os.HandlerThread
import android.os.IBinder
import android.os.Looper
import android.os.PowerManager
import android.os.StatFs
import androidx.core.app.NotificationCompat
import androidx.core.app.NotificationManagerCompat
import androidx.core.app.ServiceCompat
import androidx.core.content.ContextCompat
import com.kkabi.remoteweb.R
import com.kkabi.remoteweb.relay.CommandAckTracker
import com.kkabi.remoteweb.relay.DeviceControl
import com.kkabi.remoteweb.relay.DeviceHints
import com.kkabi.remoteweb.relay.RelayPollSettings
import com.kkabi.remoteweb.relay.RelayPoller
import com.kkabi.remoteweb.relay.RelaySettings
import com.kkabi.remoteweb.relay.RelayStatus
import com.kkabi.remoteweb.relay.RecentCommandIds
import com.kkabi.remoteweb.relay.ResultQueue
import com.kkabi.remoteweb.relay.SecretStoreFactory
import com.kkabi.remoteweb.relay.SharedPrefsResultQueueStore
import com.kkabi.remoteweb.relay.ServiceStartAction
import com.kkabi.remoteweb.relay.ServiceStartPlan
import com.kkabi.remoteweb.relay.WebCommandRunner
import com.kkabi.remoteweb.state.FgsMode
import com.kkabi.remoteweb.state.FgsTypePlan
import com.kkabi.remoteweb.state.ActivityVisibility
import com.kkabi.remoteweb.state.AndroidLink
import com.kkabi.remoteweb.state.HealthPolicy
import com.kkabi.remoteweb.state.PowerGuardPolicy
import com.kkabi.remoteweb.state.PowerSample
import com.kkabi.remoteweb.state.RemoteRingLog
import com.kkabi.remoteweb.state.RingLogKind
import com.kkabi.remoteweb.state.ScreenState
import com.kkabi.remoteweb.state.TrafficPolicy
import com.kkabi.remoteweb.state.WebViewHealth
import com.kkabi.remoteweb.state.WorkerHealth
import com.kkabi.remoteweb.state.DynamicPollPolicy
import com.kkabi.remoteweb.state.NotificationThrottle
import com.kkabi.remoteweb.state.PlaybackProbe
import com.kkabi.remoteweb.state.PlaybackStatus
import com.kkabi.remoteweb.state.RemoteMode
import com.kkabi.remoteweb.state.RemotePowerPlan
import com.kkabi.remoteweb.state.ScreenWakeDecision
import com.kkabi.remoteweb.state.ScreenWakePlan
import com.kkabi.remoteweb.state.ScreenWakeWindow
import com.kkabi.remoteweb.state.WakeResult
import com.kkabi.remoteweb.state.RemoteSnapshot
import com.kkabi.remoteweb.state.RemoteWebState
import com.kkabi.remoteweb.state.ServiceLifecycle
import com.kkabi.remoteweb.state.ServicePhase
import com.kkabi.remoteweb.state.StatusText
import com.kkabi.remoteweb.state.UrlCheck
import com.kkabi.remoteweb.state.UrlValidator
import com.kkabi.remoteweb.state.WatchdogAction
import com.kkabi.remoteweb.state.WatchdogPhase
import com.kkabi.remoteweb.state.WebViewWatchdog
import com.kkabi.remoteweb.torrent.LibtorrentEngine
import com.kkabi.remoteweb.torrent.TorrentEnvironment
import com.kkabi.remoteweb.torrent.TorrentLimits
import com.kkabi.remoteweb.torrent.TorrentManager
import com.kkabi.remoteweb.torrent.TorrentScheduler
import com.kkabi.remoteweb.torrent.TorrentStopDispatcher
import com.kkabi.remoteweb.torrent.TorrentStore
import com.kkabi.remoteweb.torrent.TorrentSummary
import com.kkabi.remoteweb.torrent.TorrentWakeLockAction
import com.kkabi.remoteweb.torrent.TorrentWakeLockPlan
import com.kkabi.remoteweb.ui.MainActivity
import com.kkabi.remoteweb.web.RemoteModeStore
import com.kkabi.remoteweb.web.RemoteSettings
import com.kkabi.remoteweb.web.RemoteWebContainer
import com.kkabi.remoteweb.web.ScreenAwakeStore
import com.kkabi.remoteweb.web.ScreenCapture
import com.kkabi.remoteweb.web.TorrentSettingsStore
import android.content.IntentFilter
import android.net.TrafficStats
import android.os.BatteryManager
import android.os.Process
import java.io.File
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale

/**
 * 앱 범위 WebView를 붙잡고 화면이 꺼져도 재생·폴링이 이어지게 하는 Foreground Service.
 *
 * - `foregroundServiceType="dataSync|mediaPlayback"` + `PARTIAL_WAKE_LOCK`(+ 가능하면 `WifiLock`)
 * - 알림에 현재 URL과 재생 상태/시간 표시, 알림의 "중지"로 정리
 * - 중계가 설정돼 있으면 [RelayPoller]가 동적으로 명령을 가져와 실행한다(작업 중·유예 창 30초 0.75초, 유휴 7초, 대기 30초)
 * - 정리는 [ServiceLifecycle]이 한 번만 허용하고, 실제 정리([cleanup])는 여기서 수행
 *
 * Android 15(API 35)부터 `dataSync` Foreground Service는 하루 6시간 제한이 있다.
 * 그래서 영상이 재생되는 동안에는 `mediaPlayback` 타입(제한 없음)으로 올리고, 재생이 멈추면
 * `dataSync`로 내린다([FgsTypePlan]). 시간이 다 되면 시스템이 [onTimeout]을 부르므로 그때
 * WebView·폴링·락을 스스로 정리해 강제 종료(크래시) 대신 "다시 시작하면 되는 상태"로 남긴다.
 *
 * ## 수명주기(v0.4.0 검수 기준)
 * - `Activity`·`Window` 참조를 절대 필드로 갖지 않는다(`applicationContext`만 사용). 화면 상태는
 *   [ActivityVisibility]의 boolean과 저장값으로만 판단한다.
 * - `WakeLock`은 **반드시 타임아웃을 걸어** 잡고([WAKE_LOCK_TIMEOUT_MILLIS]), tick에서 놓쳤으면
 *   다시 잡는다. `onDestroy`·`cleanup`에서 반드시 `release()`한다.
 * - `onDestroy`에서 핸들러 콜백·폴러 스레드·`WebView.destroy()`를 확실히 정리한다(누수 0).
 */
class RemoteService : Service() {

    companion object {
        const val ACTION_START = ServiceStartPlan.ACTION_START
        const val ACTION_STOP = ServiceStartPlan.ACTION_STOP
        const val ACTION_OPEN = ServiceStartPlan.ACTION_OPEN
        /** BLACK_OVERLAY를 화면 탭/롱프레스로 닫을 때 Activity가 보내는 로컬 깨우기(원격 `wake`와 같은 경로). */
        const val ACTION_WAKE = "com.kkabi.remoteweb.action.WAKE"

        /** v0.8.2 — 앱 화면 전용 일시정지/재개(로컬 인텐트). 서비스·WebView·재생은 그대로 두고 명령 폴링만 멈추거나 다시 켠다. */
        const val ACTION_PAUSE = "com.kkabi.remoteweb.action.PAUSE"
        const val ACTION_RESUME = "com.kkabi.remoteweb.action.RESUME"
        const val EXTRA_URL = "com.kkabi.remoteweb.extra.URL"

        private const val CHANNEL_ID = "remote_web_service"
        private const val NOTIFICATION_ID = 1001
        /** v0.8.4 — Android 15 `dataSync` 6시간 제한 `onTimeout` 뒤에도 남는 사용자 알림(상주 알림과 분리). */
        private const val TIMEOUT_CHANNEL_ID = "remote_web_timeout"
        private const val TIMEOUT_NOTIFICATION_ID = 1002

        /** v0.8.4 — `onTimeout` 일시 중지 안내(상태 줄·알림 공통, 민감값 없음). */
        const val TIMEOUT_PAUSE_MESSAGE = "백그라운드 6시간 제한으로 일시 중지됨 — 앱을 열어 재개하세요"
        private const val TICK_MILLIS = 1_000L
        private const val WATCHDOG_TICK_MILLIS = 1_000L
        private const val WAKE_LOCK_TAG = "kkabiRemoteWeb:playback"
        private const val TORRENT_WAKE_LOCK_TAG = "kkabiRemoteWeb:torrent"
        private const val WIFI_LOCK_TAG = "kkabiRemoteWeb:wifi"

        /** `PARTIAL_WAKE_LOCK` 타임아웃 — 잡은 채 잊고 남는 락이 없도록 매번 시간을 건다. */
        private const val WAKE_LOCK_TIMEOUT_MILLIS = 10 * 60 * 1000L

        fun start(context: Context) {
            val intent = Intent(context, RemoteService::class.java).setAction(ACTION_START)
            ContextCompat.startForegroundService(context, intent)
        }

        fun stop(context: Context) {
            val intent = Intent(context, RemoteService::class.java).setAction(ACTION_STOP)
            ContextCompat.startForegroundService(context, intent)
        }

        fun open(context: Context, url: String) {
            val intent = Intent(context, RemoteService::class.java)
                .setAction(ACTION_OPEN)
                .putExtra(EXTRA_URL, url)
            ContextCompat.startForegroundService(context, intent)
        }

        /** Activity에서 BLACK_OVERLAY을 탭/롱프레스로 닫았을 때 — 원격 `wake`와 같은 복귀 경로. */
        fun wake(context: Context) {
            val intent = Intent(context, RemoteService::class.java).setAction(ACTION_WAKE)
            ContextCompat.startForegroundService(context, intent)
        }

        /**
         * v0.8.2 — 앱 화면 전용 일시정지. 서비스·WebView·재생은 유지하고 명령 폴링만 멈춘다
         * (`RelayPoller.stop`/`start` 재사용, RelayPoller 코드 변경 없음).
         */
        fun pausePolling(context: Context) {
            val intent = Intent(context, RemoteService::class.java).setAction(ACTION_PAUSE)
            ContextCompat.startForegroundService(context, intent)
        }

        /** 앱 화면 전용 일시정지를 풀고 명령 폴링을 다시 시작한다. */
        fun resumePolling(context: Context) {
            val intent = Intent(context, RemoteService::class.java).setAction(ACTION_RESUME)
            ContextCompat.startForegroundService(context, intent)
        }
    }

    private val lifecycle = ServiceLifecycle()
    private val handler = Handler(Looper.getMainLooper())
    private val throttle = NotificationThrottle()

    private var wakeLock: PowerManager.WakeLock? = null

    /** v0.8.5 — 마지막 원격 깨우기 판단 결과(`already_interactive`/`keyguard_secure`/`wakeup_requested`). */
    private var lastWakeResult: String? = null

    /** v0.8.5 — 화면 깨우기용 짧은 WakeLock(최대 5초, 타임아웃·콜백·정리에서 즉시 해제). */
    private var wakeupLock: PowerManager.WakeLock? = null
    /** 토렌트 전용 `PARTIAL_WAKE_LOCK` — 활성 다운로드가 있을 때만 유지하고, 없으면 즉시 해제한다(§6.3). */
    private var torrentWakeLock: PowerManager.WakeLock? = null
    private var wifiLock: WifiManager.WifiLock? = null

    /** 원격 토렌트 관리자 — 서비스 수명주기에 귀속하고 [cleanup]/[onDestroy]에서 정리한다. */
    private var torrentManager: TorrentManager? = null

    /** 토렌트 정지(엔진 플러시·스레드 join으로 수 초 걸릴 수 있음)를 메인 스레드 밖에서 한 번만 실행한다. */
    private val torrentStopDispatcher = TorrentStopDispatcher()
    private var stateListener: ((RemoteSnapshot) -> Unit)? = null
    private var publishedUrl: String = ""

    /** v0.7.0 P0-1 — WebView watchdog(정책은 순수 Kotlin, tick은 전용 스레드). */
    private val watchdog = WebViewWatchdog()
    private var watchdogThread: HandlerThread? = null
    private var watchdogHandler: Handler? = null
    private var watchdogTick: Runnable? = null

    /** v0.7.0 P0-3 — commandId ACK 추적기(폴러보다 오래 살아 재시작 뒤에도 이력 유지). */
    private val commandAckTracker = CommandAckTracker()

    /** v0.7.1 — 결과 전송 실패 대비 로컬 대기열(SharedPreferences, 상한 200, 비밀값 없음). */
    private val resultQueue: ResultQueue by lazy { ResultQueue(SharedPrefsResultQueueStore(applicationContext)) }

    /** v0.7.1 — watchdog 단계 변화를 링버퍼에 한 번만 남기기 위한 마지막 단계. */
    private var lastWatchdogPhase: WatchdogPhase = WatchdogPhase.OK

    /** v0.7.1 — TrafficStats 기준선(서비스 세션 시작 시점). -1이면 아직 없음. */
    private var trafficSessionBaseRx: Long = -1L
    private var trafficSessionBaseTx: Long = -1L

    /** 지금 동작 모드(활성 동적 0.75~7초 / 저전력 대기 30초). 저장값은 [RemoteModeStore]에 있다. */
    private var mode: RemoteMode = RemoteMode.DEFAULT

    /** 지금 선언된 Foreground Service 타입. 아직 `startForeground` 전이면 `null`. */
    private var fgsMode: FgsMode? = null

    /**
     * 전원·폴링 제어 명령 실행 창구. `this`(Service)는 applicationContext 기반이라 Activity를
     * 붙잡지 않는다. 화면에 보이는 창의 밝기·플래그는 상태 저장값을 보고 MainActivity가 반영한다.
     */
    private val deviceControl: DeviceControl = object : DeviceControl {
        override fun sleep(standby: Boolean): Map<String, Any?> = applySleep(standby)

        override fun wake(): Map<String, Any?> = applyWake()

        override fun standby(): Map<String, Any?> = changeMode(RemoteMode.STANDBY, "원격 저전력 대기")

        override fun resume(): Map<String, Any?> = changeMode(RemoteMode.ACTIVE, "원격 활성 복귀")

        override fun oled(enabled: Boolean): Map<String, Any?> = applyOled(enabled)

        override fun status(): Map<String, Any?> = currentStatus()
    }

    private val commandRunner by lazy {
        WebCommandRunner(applicationContext, deviceControl, torrentControl = torrentManager)
    }
    private var poller: RelayPoller? = null

    /** v0.8.2 — 앱 화면에서 누른 일시정지 상태(명령 폴링만 멈춤, 서비스·재생은 유지). */
    private var pausedFromScreen = false

    /** 폴러를 다시 만들 때도(설정 변경·명령 재시작) 처리한 id를 기억하게 서비스가 들고 있는다. */
    private val recentCommandIds = RecentCommandIds()

    private val tick = object : Runnable {
        override fun run() {
            if (lifecycle.phase != ServicePhase.RUNNING) return
            // 타임아웃으로 락이 풀렸으면 다시 잡는다(잡은 채 방치하지 않는다).
            ensureWakeLock()
            probePlayback()
            applyTorrentWakeLockAction(
                TorrentWakeLockPlan.action(
                    activeCount = torrentManager?.activeCount() ?: 0,
                    held = torrentWakeLock?.isHeld == true,
                ),
            )
            handler.postDelayed(this, TICK_MILLIS)
        }
    }

    override fun onCreate() {
        super.onCreate()
        createChannel()
        mode = RemoteModeStore.load(this)
        // 토렌트 관리자 준비 — tasks.json 복원(자동 재개 없음). 엔진은 첫 torrent_* 명령에 지연 시작한다.
        torrentManager = createTorrentManager().also { it.start() }
        val listener: (RemoteSnapshot) -> Unit = { snapshot ->
            // 상태 저장소는 폴링 스레드에서도 갱신되므로 알림 발행은 메인 스레드로 모은다.
            handler.post { publishNotification(snapshot) }
        }
        stateListener = listener
        RemoteWebState.store.addListener(listener)
        publishPowerState()
        // v0.7.1 — 세션 데이터 사용량 기준선. TrafficStats는 권한 없이 자기 UID 사용량을 준다.
        runCatching {
            trafficSessionBaseRx = TrafficStats.getUidRxBytes(Process.myUid())
            trafficSessionBaseTx = TrafficStats.getUidTxBytes(Process.myUid())
        }
        RemoteRingLog.ring.add(RingLogKind.SERVICE_START, "service created")
        // watchdog 알림 배선 — Activity·Window 참조 없이 람다만 넘긴다(onDestroy에서 해제).
        RemoteWebContainer.setPageFinishedObserver {
            watchdogHandler?.post { watchdog.onPingOk(System.currentTimeMillis()) }
        }
        RemoteWebContainer.setRenderProcessGoneObserver {
            val now = System.currentTimeMillis()
            watchdogHandler?.post { watchdog.onRenderProcessGone(now) }
        }
        startWatchdog()
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        // v0.8.2 — 앱 화면 전용 일시정지/재개(로컬). 서비스가 이미 떠 있을 때만 동작하고,
        // WebView·재생·알림·전원 상태는 건드리지 않는다. startForegroundService 요건을 지키려고
        // 아래 공통 앞단(포그라운드 선언·락)을 거친 뒤에 처리한다.
        val pauseResumeAction = intent?.action == ACTION_PAUSE || intent?.action == ACTION_RESUME
        val wasActive = lifecycle.phase != ServicePhase.IDLE && lifecycle.phase != ServicePhase.STOPPING

        val plan = ServiceStartPlan.decide(
            action = intent?.action,
            extraUrl = intent?.getStringExtra(EXTRA_URL),
            lastUrl = RemoteSettings.loadLastUrl(this),
        )

        lifecycle.startRequested()
        // 시작은 항상 dataSync — 재생이 확인되면 [applyPlaybackMode]가 mediaPlayback으로 올린다.
        applyForegroundMode(FgsMode.DATA_SYNC)
        lifecycle.foregroundStarted()
        acquireLocks()

        // v0.8.2 — 일시정지/재개: 폴러만 멈추거나 다시 켜고 돌아간다. 서비스가 막 새로 뜬 경합이라면 정리한다.
        if (pauseResumeAction) {
            if (!wasActive) {
                stopAndCleanup("일시정지 요청 — 실행 중이 아님")
                return START_NOT_STICKY
            }
            if (intent?.action == ACTION_PAUSE) pausePollingFromScreen() else resumePollingFromScreen()
            return START_STICKY
        }

        // 사용자가 앱에서 직접 시작/열기한 경우에는 활성 모드로 돌아온다(원격 standby는 유지).
        if (intent?.action == ACTION_START || intent?.action == ACTION_OPEN) {
            if (mode != RemoteMode.ACTIVE) applyMode(RemoteMode.ACTIVE, "앱에서 시작 · 활성 복귀")
        }

        // 중지 요청은 WebView를 만들기 전에 먼저 걸러 낸다(불필요한 생성·재생 방지).
        if (plan is ServiceStartAction.Stop) {
            stopAndCleanup("알림 중지")
            return START_NOT_STICKY
        }

        // BLACK_OVERLAY 탭/롱프레스로 인한 로컬 깨우기 — 원격 wake와 같은 경로로 복귀한다.
        if (intent?.action == ACTION_WAKE && RemoteWebContainer.isAlive()) {
            applyWake()
            return START_STICKY
        }

        ensureWebView()

        when (plan) {
            is ServiceStartAction.Open -> openRequested(plan.url)
            is ServiceStartAction.Resume -> resumeRequested(plan.lastUrl)
            ServiceStartAction.Stop -> Unit
        }

        markRunning()
        handler.removeCallbacks(tick)
        handler.postDelayed(tick, TICK_MILLIS)
        // 일시정지 중에 들어온 다른 인텐트(열기 등)가 일시정지를 풀지 않게 한다 — 재개는 앱 화면 버튼으로만.
        if (!pausedFromScreen) startPolling()
        return START_STICKY
    }

    override fun onBind(intent: Intent?): IBinder? = null

    /**
     * Android 15+: `dataSync` Foreground Service의 하루 6시간 한도가 끝나면 시스템이 부른다.
     * 여기서 정리하지 않으면 프로세스가 강제 종료된다. 남은 상태를 알리고 스스로 멈춘다.
     *
     * v0.8.4 — 순서를 명시한다:
     * ① 토렌트를 먼저 안전 일시정지하고, [stopAndCleanup]으로 진행 중 폴링·실행 중 명령
     *    (`CancelSlot` 취소 포함)·watchdog·WakeLock·WebView를 정리한다.
     * ② 정리 뒤에도 남는 사용자 알림을 띄운다(상주 알림과 다른 ID·채널, URL·토큰 등 민감값 없음).
     * ③ Android 15는 `onTimeout` 뒤 몇 초 안에 `stopSelf()`를 부르지 않으면 예외를 내므로
     *    정리·알림을 마친 뒤 `startId`로 바로 닫는다.
     * 한도는 사용자가 앱을 앞으로 가져오면(foreground) 초기화되므로 "다시 시작"이 아니라
     * "앱을 열어 재개"를 안내한다. `mediaPlayback`으로 폴링을 재분류해 제한을 우회하지 않는다.
     */
    override fun onTimeout(startId: Int, fgsType: Int) {
        // ① 안전 일시정지 + 메타데이터·리줌 저장 — 다음 시작에서 torrent_resume으로 이어 받는다.
        runCatching { torrentManager?.pauseAllForTimeout() }
        stopAndCleanup(TIMEOUT_PAUSE_MESSAGE)
        // ② 사용자에게 보이는 알림 — cleanup의 상주 알림(1001) 취소 뒤에 띄워 남긴다.
        showTimeoutNotification()
        // ③ 정리·알림 뒤 시스템 제한 시간 안에 서비스를 닫는다(이미 정리했어도 startId로 닫는다).
        stopSelf(startId)
    }

    override fun onDestroy() {
        handler.removeCallbacksAndMessages(null)
        stopPolling()
        stopWatchdog()
        RemoteWebContainer.setPageFinishedObserver(null)
        RemoteWebContainer.setRenderProcessGoneObserver(null)
        stateListener?.let { RemoteWebState.store.removeListener(it) }
        stateListener = null
        lifecycle.destroyed()
        // lifecycle 판단과 무관하게 한 번 더 확실히 정리한다. WebView.destroy·release는 여러 번 불러도 안전하다.
        cleanup()
        super.onDestroy()
    }

    // ---- 동작 -------------------------------------------------------------

    private fun openRequested(rawUrl: String?) {
        when (val checked = UrlValidator.check(rawUrl)) {
            is UrlCheck.Valid -> {
                val url = checked.url
                RemoteSettings.saveLastUrl(this, url)
                RemoteWebState.store.update {
                    it.copy(url = url, lastCommand = "열기 요청", phase = ServicePhase.RUNNING)
                }
                // 컨테이너가 내부에서 한 번 더 HTTPS를 확인한다(중복 검증이지만 값이 싸다).
                RemoteWebContainer.loadUrl(url)
            }

            is UrlCheck.Invalid -> RemoteWebState.store.update {
                it.copy(lastCommand = "열기 실패: ${checked.reason}")
            }
        }
    }

    /**
     * `START_STICKY`로 인텐트 없이 되살아난 경우(프로세스 재시작) 마지막 주소를 다시 연다.
     * 이게 없으면 서비스만 떠 있고 아무 페이지도 없는 반쪽 상태가 된다.
     */
    private fun resumeRequested(lastUrl: String?) {
        RemoteWebContainer.setUserAgentMode(RemoteSettings.loadUserAgentMode(this), reload = false)
        val url = lastUrl?.trim()?.takeIf { it.isNotEmpty() } ?: run {
            RemoteWebState.store.update { it.copy(lastCommand = "재시작됨 · 열 주소 없음") }
            return
        }
        when (RemoteWebContainer.loadUrl(url)) {
            is UrlCheck.Valid -> RemoteWebState.store.update {
                it.copy(url = url, lastCommand = "재시작 · 마지막 주소 복구")
            }

            is UrlCheck.Invalid -> RemoteWebState.store.update {
                it.copy(lastCommand = "복구 실패: 주소를 다시 입력하세요")
            }
        }
    }

    private fun markRunning() {
        RemoteWebState.store.update { it.copy(phase = ServicePhase.RUNNING) }
    }

    private fun stopAndCleanup(reason: String) {
        if (!lifecycle.stopRequested()) return
        RemoteWebState.store.update { it.copy(lastCommand = reason) }
        cleanup()
        stopSelf()
    }

    /** 폴링 중지 → watchdog 정지 → 락·토렌트 WakeLock 해제 → 토렌트 정지(백그라운드) → WebView 파괴 → 상태 초기화. 여러 번 불려도 안전하다. */
    private fun cleanup() {
        handler.removeCallbacks(tick)
        stopPolling()
        pausedFromScreen = false
        stopWatchdog()
        RemoteWebContainer.setPageFinishedObserver(null)
        RemoteWebContainer.setRenderProcessGoneObserver(null)
        commandAckTracker.clear()
        // 토렌트: WakeLock은 메인에서 즉시 해제하고, 엔진 정리는 메인 스레드를 막지 않게 백그라운드로 넘긴다.
        // `TorrentManager.stop()`은 fastresume 플러시 대기·엔진 스레드 join으로 수 초 걸릴 수 있다(ANR 방지).
        releaseTorrentWakeLock()
        torrentStopDispatcher.dispatch(torrentManager)
        RemoteWebContainer.destroy()
        releaseLocks()
        releaseWakeupLock()
        lastWakeResult = null
        // v0.7.1 — 서비스 정지 시 BLACK_OVERLAY 저장값을 반드시 지운다(stale overlay 방지).
        // 이게 없으면 서비스를 멈춘 뒤 Activity를 열었을 때 저장된 blackOverlay=true 때문에 검은 화면이 남았다.
        val screenBefore = ScreenAwakeStore.load(this)
        val screen = RemotePowerPlan.onServiceStop(screenBefore)
        if (screen != screenBefore) ScreenAwakeStore.save(this, screen)
        lastWatchdogPhase = WatchdogPhase.OK
        RemoteRingLog.ring.add(RingLogKind.SERVICE_STOP, "service cleanup")
        RemoteWebState.store.update {
            it.copy(
                phase = ServicePhase.IDLE,
                playback = null,
                url = "",
                title = "",
                relayNote = "",
                poll = null,
                pageError = "",
                torrentSummary = null,
                paused = false,
                // 화면 꺼짐 방지·모드 저장값은 남기고 표시만 현재 값으로 맞춘다(밝기는 다음 render에서 -1f).
                // blackOverlay는 서비스 정지와 함께 내린다.
                screenAwake = screen.keepScreenOn,
                dimScreen = screen.dimScreen,
                blackOverlay = false,
                mode = mode,
            )
        }
        stopForegroundCompat()
        runCatching { NotificationManagerCompat.from(this).cancel(NOTIFICATION_ID) }
    }

    /**
     * 서비스가 쓸 WebView를 준비한다.
     *
     * `obtain()`으로 만들거나 이미 있는 WebView를 받은 뒤 **[RemoteWebContainer.parkUnlessOnScreen]**으로
     * 서비스 오프스크린 호스트에 먼저 자리를 잡게 한다. 화면이 없어도 크기(0이 아님)를 갖게 되어
     * 렌더링·`screenshot`이 되고, 화면이 보이는 중이면 컨테이너가 그대로 두므로 화면에서 떼어 내지 않는다
     * (불필요한 `removeView`/`addView` 반복으로 인한 깜빡임·입력 포커스 손실 방지).
     */
    private fun ensureWebView() {
        val view = RemoteWebContainer.obtain()
        // 화면이 붙어 있지 않아도 재생·캡처가 되도록 서비스 소유 호스트에 두고, 크기를 0이 아닌 값으로 유지한다.
        RemoteWebContainer.parkUnlessOnScreen()
        ScreenCapture.ensureMeasured(view)
    }

    private fun probePlayback() {
        val view = RemoteWebContainer.peek() ?: return
        view.evaluateJavascript(PlaybackProbe.SCRIPT) { raw ->
            val playback = PlaybackProbe.parse(raw)
            RemoteWebState.store.update {
                it.copy(playback = playback, url = view.url ?: it.url)
            }
            applyPlaybackMode(playback)
        }
    }

    /**
     * 재생 상태에 따라 Foreground Service 타입을 올리고/내린다.
     * 영상이 재생 중이 아니면(일시정지·종료·`<video>` 없음) `dataSync`로 돌아가고,
     * 이미 같은 타입이면 `startForeground`를 다시 부르지 않는다([FgsTypePlan.nextMode]).
     */
    private fun applyPlaybackMode(playback: PlaybackStatus?) {
        if (lifecycle.phase != ServicePhase.RUNNING) return
        val current = fgsMode ?: return
        val next = FgsTypePlan.nextMode(current, playback) ?: return
        applyForegroundMode(next)
    }

    /**
     * `startForeground`를 요청한 타입으로 다시 선언한다.
     * 실패해도(권한·시스템 정책) 서비스는 이전 타입으로 계속 돌고, 까닭을 상태 줄에 남긴다.
     */
    private fun applyForegroundMode(mode: FgsMode) {
        if (mode == fgsMode) return
        val notification = buildNotification(RemoteWebState.store.snapshot())
        runCatching {
            ServiceCompat.startForeground(this, NOTIFICATION_ID, notification, FgsTypePlan.typeOf(mode))
        }.onSuccess {
            fgsMode = mode
        }.onFailure { error ->
            RemoteWebState.store.update {
                it.copy(lastCommand = "Foreground 타입 전환 실패(${mode.name}): ${error.javaClass.simpleName}")
            }
        }
    }

    // ---- 중계 폴링 ----------------------------------------------------------

    private fun startPolling() {
        // 이미 돌고 있으면 그대로 둔다(설정은 매 주기 다시 읽으므로 재시작이 필요 없다).
        if (poller?.isRunning == true) return
        stopPolling()
        val created = RelayPoller(
            settings = { currentPollSettings() },
            runner = commandRunner,
            recentIds = recentCommandIds,
            onStatus = { status -> publishRelayStatus(status) },
            ackTracker = commandAckTracker,
            hints = { currentDeviceHints() },
            resultQueue = resultQueue,
        )
        poller = created
        created.start()
    }

    /** v0.8.2 — 앱 화면 전용 일시정지: 폴러만 멈춘다. 이미 일시정지면 아무 것도 하지 않는다. */
    private fun pausePollingFromScreen() {
        if (pausedFromScreen) return
        pausedFromScreen = true
        stopPolling()
        RemoteRingLog.ring.add(RingLogKind.SERVICE_PAUSE, "paused from screen")
        RemoteWebState.store.update {
            it.copy(
                paused = true,
                lastCommand = "일시정지 — 앱 화면에서 명령 수행을 멈췄습니다(페이지·재생은 유지)",
            )
        }
    }

    /** v0.8.2 — 앱 화면 전용 재개: 폴러를 다시 만든다(처리한 id 기억은 서비스가 그대로 들고 있다). */
    private fun resumePollingFromScreen() {
        if (!pausedFromScreen) return
        pausedFromScreen = false
        startPolling()
        RemoteRingLog.ring.add(RingLogKind.SERVICE_RESUME, "resumed from screen")
        RemoteWebState.store.update {
            it.copy(paused = false, lastCommand = "재개 — 앱 화면에서 명령 확인을 다시 시작했습니다")
        }
    }

    private fun stopPolling() {
        poller?.stop()
        poller = null
    }

    /** 매 폴링마다 현재 설정을 다시 읽는다 — 실행 중에 설정을 바꿔도 다음 주기에 반영된다. */
    private fun currentPollSettings(): RelayPollSettings? {
        val config = RelaySettings.load(this)
        if (!config.isConfigured) return null
        val token = SecretStoreFactory.get(this).getToken() ?: return null
        // 모드가 바뀌면(원격 standby·resume) 폴러를 다시 만들지 않고 다음 주기 간격만 바뀐다.
        return RelayPollSettings(relayUrl = config.relayUrl, token = token, mode = mode)
    }

    private fun publishRelayStatus(status: RelayStatus) {
        // 한 줄 요약(relayNote)과 상세(poll: 최근 확인 시각·연속 실패·HTTP 코드·다음 재시도)를 함께 올린다.
        // RelayStatus/PollReport 에는 토큰이 들어가지 않는다.
        RemoteWebState.store.update { it.copy(relayNote = status.label, poll = status.report) }
    }

    // ---- v0.8.5 안전한 화면 깨우기 (권한 추가 0) ----------------------------------

    /** 화면이 켜져 있는가(`PowerManager.isInteractive`) — 읽기 실패 시 깨우지 않는 쪽으로 본다. */
    private fun isScreenInteractive(): Boolean = runCatching {
        getSystemService(PowerManager::class.java)?.isInteractive ?: true
    }.getOrDefault(true)

    /** PIN·패턴·비밀번호 잠금이 있는가(`KeyguardManager.isKeyguardSecure`) — 권한 없이 읽는다. */
    private fun isKeyguardSecure(): Boolean = runCatching {
        getSystemService(KeyguardManager::class.java)?.isKeyguardSecure ?: true
    }.getOrDefault(true)

    /**
     * v0.8.5 — 지금 화면·잠금 상태로 깨우기 판단만 내리고 결과를 기억한다(부수효과 없음).
     * 저장값(BLACK_OVERLAY 등)을 먼저 반영한 뒤 [requestSafeWakeup]을 불러야 화면이 켜지자마자
     * Activity 가 새 설정대로 복구된다.
     */
    private fun decideScreenWake(): ScreenWakeDecision {
        val decision = ScreenWakePlan.decide(isScreenInteractive(), isKeyguardSecure())
        lastWakeResult = decision.wakeResult
        return decision
    }

    /**
     * v0.8.5 — 판단이 `wakeup_requested` 일 때만 부른다(보안 잠금 `keyguard_secure` 는 절대 깨우지 않는다).
     * Activity 창에 `setShowWhenLocked(true)` + `setTurnScreenOn(true)`(API 26 은 같은 창 플래그)을
     * 요청하고, 기존 `WAKE_LOCK` 권한으로 **최대 5초**짜리 wakeup WakeLock 을 잡는다.
     */
    private fun requestSafeWakeup() {
        // Activity 가 살아 있으면 그 창이 잠금화면 위 표시·화면 켜기를 건다(WeakReference — 누수 없음).
        ScreenWakeWindow.request()
        acquireWakeupLock()
    }

    /** v0.8.5 — 화면 깨우기용 짧은 WakeLock. 5초 타임아웃과 콜백, `cleanup` 에서 반드시 해제한다. */
    @Suppress("DEPRECATION")
    private fun acquireWakeupLock() {
        releaseWakeupLock()
        val power = getSystemService(PowerManager::class.java) ?: return
        val lock = runCatching {
            power.newWakeLock(
                PowerManager.SCREEN_BRIGHT_WAKE_LOCK or PowerManager.ACQUIRE_CAUSES_WAKEUP,
                ScreenWakePlan.WAKEUP_LOCK_TAG,
            ).apply { setReferenceCounted(false) }
        }.getOrNull() ?: return
        wakeupLock = lock
        runCatching { lock.acquire(ScreenWakePlan.WAKEUP_LOCK_TIMEOUT_MILLIS) }
        handler.postDelayed({ releaseWakeupLock() }, ScreenWakePlan.WAKEUP_LOCK_TIMEOUT_MILLIS)
    }

    /** v0.8.5 — wakeup WakeLock 을 즉시 해제한다(여러 번 불러도 안전). */
    private fun releaseWakeupLock() {
        val lock = wakeupLock ?: return
        wakeupLock = null
        runCatching { if (lock.isHeld) lock.release() }
    }

    /** 맨 끝 상태 문구에 붙일 깨우기 결과 안내(이미 켜져 있으면 빈 문자열). */
    private fun wakeNote(decision: ScreenWakeDecision): String = when (decision.result) {
        WakeResult.WAKEUP_REQUESTED -> " · 화면 켜기 요청"
        WakeResult.KEYGUARD_SECURE -> " · 잠금화면(PIN/패턴) 해제 필요"
        WakeResult.ALREADY_INTERACTIVE -> ""
    }

    // ---- 전원·폴링 제어 (원격 sleep·wake·standby·resume) ----------------------------

    /**
     * `sleep`: 화면을 켜 둔 채 **OLED BLACK_OVERLAY**(Activity 최상위 검정 뷰)를 켜고 `standby`면 저전력 대기로 내린다.
     * **서비스를 끄지 않는다** — 30초 폴링으로 `wake`를 계속 받는다. 완전 정지는 `ACTION_STOP`뿐이다.
     *
     * 12-22 실기기 피드백("슬립 안됨")의 원인은 예전 `sleep`이 `FLAG_KEEP_SCREEN_ON`만 놓아서, 충전 중
     * (Stay awake)이거나 화면 꺼짐 시간이 긴 기기에서 화면이 그대로 켜져 있었기 때문이다. 이제는 검정
     * 덮개로 즉시 어두워지고(=`visibilityState=visible` 유지), 탭/롱프레스나 `wake`로 즉시 해제된다.
     *
     * v0.8.5 — 화면이 꺼져 있고 보안 잠금이 없으면(`wakeup_requested`) 저장값을 먼저 쓴 뒤 화면을
     * 안전하게 깨워 **검정 덮개 아래로 바로 들어가게** 한다. 보안 잠금(`keyguard_secure`)이면
     * 잠금화면을 건드리지 않고 결과만 보고한다.
     */
    private fun applySleep(standby: Boolean): Map<String, Any?> {
        val decision = decideScreenWake()
        val next = RemotePowerPlan.onSleep(ScreenAwakeStore.load(this))
        ScreenAwakeStore.save(this, next)
        val nextMode = RemotePowerPlan.modeAfterSleep(standby, mode)
        mode = nextMode
        RemoteModeStore.save(this, nextMode)
        RemoteWebState.store.update {
            it.copy(
                screenAwake = next.keepScreenOn,
                dimScreen = next.dimScreen,
                blackOverlay = next.blackOverlay,
                mode = nextMode,
                lastCommand = (if (nextMode.standby) {
                    "원격 슬립: BLACK_OVERLAY ON · 저전력 대기(30초 폴링)"
                } else {
                    "원격 슬립: BLACK_OVERLAY ON"
                }) + wakeNote(decision),
            )
        }
        // 모드가 내려가도 폴러는 살아 있어 wake를 받을 수 있고, 바로 한 번 확인해 둔다.
        poller?.poke()
        if (decision.requestWakeup) requestSafeWakeup()
        return currentStatus()
    }

    /**
     * `wake`: BLACK_OVERLAY를 끄고 화면 꺼짐 방지를 다시 잡아 활성(동적 폴링)으로 돌아온다.
     *
     * v0.8.5 — 화면이 꺼져 있고 보안 잠금이 없으면(`wakeup_requested`) 저장값을 먼저 쓴 뒤
     * 안전하게 화면을 깨운다. PIN·패턴 잠금(`keyguard_secure`)이면 잠금화면을 우회하지 않고
     * `wakeResult="keyguard_secure"` 로 알려 준다(사람이 잠금 해제해야 함).
     */
    private fun applyWake(): Map<String, Any?> {
        val decision = decideScreenWake()
        val next = RemotePowerPlan.onWake(ScreenAwakeStore.load(this))
        ScreenAwakeStore.save(this, next)
        mode = RemoteMode.ACTIVE
        RemoteModeStore.save(this, mode)
        RemoteWebState.store.update {
            it.copy(
                screenAwake = next.keepScreenOn,
                dimScreen = next.dimScreen,
                blackOverlay = next.blackOverlay,
                mode = mode,
                lastCommand = "원격 깨우기: BLACK_OVERLAY OFF · 화면 꺼짐 방지 ON · 활성(0.75~7초 폴링)" +
                    wakeNote(decision),
            )
        }
        ensureWakeLock()
        poller?.poke()
        if (decision.requestWakeup) requestSafeWakeup()
        return currentStatus()
    }

    /**
     * `oled`: BLACK_OVERLAY만 켜고/끈다(폴링 모드·화면 꺼짐 방지 설정은 유지).
     *
     * v0.7.1 — **idempotent**: 목표 상태가 이미 BLACK_OVERLAY(또는 이미 꺼짐)면 설정을 다시 쓰거나
     * UI를 다시 건드리지 않고 성공으로 돌려준다(`idempotent:true`, `alreadyInState:true`).
     * `oled:true`가 여러 번·재연결 뒤에 다시 와도 안전하다.
     * v0.8.5 — `oled:true` 는 이미 덮개가 켜져 있어도 화면이 꺼져 있고 보안 잠금이 없으면
     * 검정 덮개 아래로 다시 안전하게 깨운다(보안 잠금은 건드리지 않는다).
     */
    private fun applyOled(enabled: Boolean): Map<String, Any?> {
        val decision = if (enabled) decideScreenWake() else null
        val current = ScreenAwakeStore.load(this)
        val transition = RemotePowerPlan.oledTransition(current, enabled)
        val targetState = HealthPolicy.screenState(
            active = ActivityVisibility.visible,
            running = lifecycle.phase != ServicePhase.IDLE && lifecycle.phase != ServicePhase.STOPPING,
            settings = transition.settings,
        )
        if (!transition.changed) {
            if (decision?.requestWakeup == true) requestSafeWakeup()
            return linkedMapOf<String, Any?>(
                "idempotent" to true,
                "alreadyInState" to true,
                "screenState" to targetState.wire,
            ).also { it.putAll(currentStatus()) }
        }
        ScreenAwakeStore.save(this, transition.settings)
        RemoteWebState.store.update {
            it.copy(
                dimScreen = transition.settings.dimScreen,
                blackOverlay = transition.settings.blackOverlay,
                lastCommand = if (enabled) {
                    "원격 BLACK_OVERLAY ON" + (decision?.let { wakeNote(it) } ?: "")
                } else {
                    "원격 BLACK_OVERLAY OFF"
                },
            )
        }
        RemoteRingLog.ring.add(if (enabled) RingLogKind.OLED_ON else RingLogKind.OLED_OFF, "oled enabled=$enabled")
        if (decision?.requestWakeup == true) requestSafeWakeup()
        return linkedMapOf<String, Any?>(
            "idempotent" to true,
            "alreadyInState" to false,
            "screenState" to targetState.wire,
        ).also { it.putAll(currentStatus()) }
    }

    /** `standby`·`resume`: 화면 설정은 그대로 두고 폴링 간격만 바꾼다. */
    private fun changeMode(next: RemoteMode, reason: String): Map<String, Any?> {
        if (mode != next) {
            mode = next
            RemoteModeStore.save(this, next)
            applyMode(next, reason)
        } else {
            RemoteWebState.store.update { it.copy(lastCommand = "$reason(이미 ${next.label})") }
        }
        return currentStatus()
    }

    private fun applyMode(next: RemoteMode, reason: String) {
        mode = next
        RemoteModeStore.save(this, next)
        RemoteWebState.store.update { it.copy(mode = next, lastCommand = "$reason · ${next.intervalLabel}") }
        poller?.poke()
    }

    /** 서비스·화면·모드의 지금 상태. `state` 응답의 `serviceRunning`·`screenAwake`·`standby`·`activityVisible`(+`torrent`·`pollIntervalMillis`·`activeUntil`·`lightMode`·`blackOverlay`·`dimScreen`·`brightnessApplied`·`commandAck`·`watchdog`·`secretBackend`·v0.8.5 `screenInteractive`·`keyguardSecure`·`wakeResult`). */
    private fun currentStatus(): Map<String, Any?> {
        val activePoller = poller
        val pollInterval = activePoller?.currentIntervalMillis(mode)
            ?: DynamicPollPolicy.intervalMillis(System.currentTimeMillis(), 0L, false, mode.standby)
        val screen = ScreenAwakeStore.load(this)
        val snapshot = RemoteWebState.store.snapshot()
        val running = lifecycle.phase != ServicePhase.IDLE && lifecycle.phase != ServicePhase.STOPPING
        val now = System.currentTimeMillis()
        val screenState = HealthPolicy.screenState(ActivityVisibility.visible, running, screen)
        val watchdogPhase = watchdog.status().phase
        val webviewHealth = HealthPolicy.webViewHealth(RemoteWebContainer.isAlive(), watchdogPhase)
        val lastOkAt = activePoller?.lastHttpOkAtMillis()?.takeIf { it > 0L }
        val health = HealthPolicy.healthMap(
            worker = HealthPolicy.workerHealth(lastOkAt, now),
            android = HealthPolicy.androidLink(lastOkAt, now),
            webview = webviewHealth,
            screen = screenState,
        )
        return RemotePowerPlan.statusData(
            serviceRunning = running,
            screenAwake = screen.keepScreenOn,
            mode = mode,
            activityVisible = ActivityVisibility.visible,
            torrent = torrentManager?.summary(),
            pollIntervalMillis = pollInterval,
            activeUntilMillis = activePoller?.activeUntilMillis() ?: 0L,
            lightMode = RemoteWebContainer.isLightModeEffective,
            blackOverlay = screen.blackOverlay,
            dimScreen = screen.dimScreen,
            brightnessApplied = snapshot.brightnessApplied,
            commandAck = commandAckTracker.last()?.toStateMap(),
            watchdog = watchdog.status().toStateMap(),
            secretBackend = runCatching { SecretStoreFactory.get(this).backend }.getOrNull(),
            screenState = screenState,
            health = health,
            ringLog = RemoteRingLog.ring.toStateList(),
            traffic = trafficStatus(),
            powerGuard = powerGuardStatus(),
            // v0.8.5 — 화면·잠금 상태와 마지막 깨우기 판단 결과(전달한 값만 state 응답에 실린다).
            screenInteractive = isScreenInteractive(),
            keyguardSecure = isKeyguardSecure(),
            wakeResult = lastWakeResult,
        )
    }

    /** v0.7.1 P2 최소 — UID 데이터 사용량(세션·오늘 RX/TX, 바이트). 권한 없음. */
    private fun trafficStatus(): Map<String, Any?>? = runCatching {
        val rx = TrafficStats.getUidRxBytes(Process.myUid())
        val tx = TrafficStats.getUidTxBytes(Process.myUid())
        if (rx < 0 || tx < 0) return null
        if (trafficSessionBaseRx < 0 || trafficSessionBaseTx < 0) {
            trafficSessionBaseRx = rx
            trafficSessionBaseTx = tx
        }
        val prefs = applicationContext.getSharedPreferences("device_telemetry", Context.MODE_PRIVATE)
        val todayKey = SimpleDateFormat("yyyy-MM-dd", Locale.US).format(Date())
        if (prefs.getString("traffic_day", null) != todayKey) {
            prefs.edit()
                .putString("traffic_day", todayKey)
                .putLong("today_base_rx", rx)
                .putLong("today_base_tx", tx)
                .apply()
        }
        val baseRx = prefs.getLong("today_base_rx", rx)
        val baseTx = prefs.getLong("today_base_tx", tx)
        TrafficPolicy.snapshot(
            totalRx = rx,
            totalTx = tx,
            sessionBaseRx = trafficSessionBaseRx,
            sessionBaseTx = trafficSessionBaseTx,
            todayBaseRx = baseRx,
            todayBaseTx = baseTx,
        ).toStateMap()
    }.getOrNull()

    /** v0.7.1 P2 최소 — 배터리·충전·발열 참고값(동작 개입 없음, 관찰만). */
    private fun powerGuardStatus(): Map<String, Any?>? = runCatching {
        val intent = registerReceiver(null, IntentFilter(Intent.ACTION_BATTERY_CHANGED))
        val level = intent?.getIntExtra(BatteryManager.EXTRA_LEVEL, -1) ?: -1
        val scale = intent?.getIntExtra(BatteryManager.EXTRA_SCALE, 100) ?: 100
        val status = intent?.getIntExtra(BatteryManager.EXTRA_STATUS, -1) ?: -1
        val charging = status == BatteryManager.BATTERY_STATUS_CHARGING || status == BatteryManager.BATTERY_STATUS_FULL
        val percent = if (level >= 0 && scale > 0) level * 100 / scale else 100
        val thermal = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
            runCatching { getSystemService(PowerManager::class.java)?.currentThermalStatus }.getOrNull() ?: 0
        } else {
            0
        }
        PowerGuardPolicy.evaluate(PowerSample(batteryPercent = percent, charging = charging, thermalStatus = thermal))
    }.getOrNull()

    /**
     * `GET /next`·`POST /result`에 싣는 선택 기기 상태 힌트(v0.7.0 Worker `/status`용 — KV 쓰기 0).
     * v0.7.1 — WEBVIEW·SCREEN 축을 [HealthPolicy]로 분리해 계산한다(서로를 대신하지 않는다).
     */
    private fun currentDeviceHints(): DeviceHints {
        val running = lifecycle.phase == ServicePhase.RUNNING || lifecycle.phase == ServicePhase.STARTING
        val webviewHealth = HealthPolicy.webViewHealth(RemoteWebContainer.isAlive(), watchdog.status().phase)
        val webview = if (!RemoteWebContainer.isAlive()) "UNKNOWN" else HealthPolicy.webViewHint(webviewHealth)
        val screenState = HealthPolicy.screenState(ActivityVisibility.visible, running, ScreenAwakeStore.load(this))
        return DeviceHints(
            process = if (running) "RUNNING" else "STOPPED",
            webview = webview,
            screen = HealthPolicy.screenHint(screenState),
        )
    }

    /** 저장값을 앱 상태(화면 표시)에 반영한다. 토큰·URL은 건드리지 않는다. */
    private fun publishPowerState() {
        val screen = ScreenAwakeStore.load(this)
        RemoteWebState.store.update {
            it.copy(
                screenAwake = screen.keepScreenOn,
                dimScreen = screen.dimScreen,
                blackOverlay = screen.blackOverlay,
                mode = mode,
                lightMode = RemoteWebContainer.isLightModeEffective,
                secretBackend = runCatching { SecretStoreFactory.get(this).backend }.getOrDefault(it.secretBackend),
            )
        }
    }

    // ---- WebView watchdog(v0.7.0 P0-1) --------------------------------------

    /** 전용 watchdog 스레드 — 메인/WebView가 멈춰도 계속 돌며 ping·reload·recreate를 판단한다. */
    private fun startWatchdog() {
        if (watchdogThread != null) return
        val thread = HandlerThread("webview-watchdog").also { it.start() }
        val watchdogLooper = Handler(thread.looper)
        watchdogThread = thread
        watchdogHandler = watchdogLooper
        val tick = object : Runnable {
            override fun run() {
                val running = lifecycle.phase == ServicePhase.RUNNING
                val now = System.currentTimeMillis()
                val action = watchdog.onTick(now, running = running, webViewAlive = RemoteWebContainer.isAlive())
                logWatchdogTransition(watchdog.status().phase)
                when (action) {
                    WatchdogAction.SEND_PING -> {
                        watchdog.onPingSent(now)
                        handler.post { sendWatchdogPing() }
                    }
                    WatchdogAction.RELOAD -> {
                        watchdog.onRecoveryStarted(now)
                        handler.post {
                            if (!RemoteWebContainer.reloadForRecovery()) RemoteWebContainer.recreateForRecovery("watchdog-reload")
                        }
                    }
                    WatchdogAction.RECREATE -> {
                        watchdog.onRecoveryStarted(now)
                        handler.post { RemoteWebContainer.recreateForRecovery("watchdog") }
                    }
                    WatchdogAction.NONE -> Unit
                }
                watchdogLooper.postDelayed(this, WATCHDOG_TICK_MILLIS)
            }
        }
        watchdogTick = tick
        watchdogLooper.postDelayed(tick, WATCHDOG_TICK_MILLIS)
    }

    private fun stopWatchdog() {
        watchdogHandler?.removeCallbacksAndMessages(null)
        watchdogHandler = null
        watchdogTick = null
        watchdogThread?.quitSafely()
        watchdogThread = null
        watchdog.reset()
        lastWatchdogPhase = WatchdogPhase.OK
    }

    /** v0.7.1 — watchdog 단계가 HUNG/PAUSED/RECOVERED로 바뀔 때만 링버퍼에 남긴다. */
    private fun logWatchdogTransition(phase: WatchdogPhase) {
        if (phase == lastWatchdogPhase) return
        when (phase) {
            WatchdogPhase.HUNG -> RemoteRingLog.ring.add(RingLogKind.WATCHDOG_HUNG, "watchdog HUNG (streak=${watchdog.status().recoveryStreak})")
            WatchdogPhase.PAUSED -> RemoteRingLog.ring.add(RingLogKind.WATCHDOG_PAUSED, "watchdog PAUSED — 수동 복귀 필요(서비스 재시작·resume)")
            WatchdogPhase.RECOVERED -> RemoteRingLog.ring.add(RingLogKind.WATCHDOG_RECOVERED, "watchdog RECOVERED")
            else -> Unit
        }
        lastWatchdogPhase = phase
    }

    /** JS ping 한 줄 — 응답(콜백)이 오면 watchdog 스레드에 onPingOk를 알린다. */
    private fun sendWatchdogPing() {
        val view = RemoteWebContainer.peek() ?: return
        runCatching {
            view.evaluateJavascript(WebViewWatchdog.PING_SCRIPT) { _ ->
                watchdogHandler?.post { watchdog.onPingOk(System.currentTimeMillis()) }
            }
        }
    }

    // ---- 원격 토렌트 ----------------------------------------------------------

    /**
     * `TorrentManager`를 만든다 — Activity·Context를 저장하지 않고 저장 경로·스케줄러·환경 값만 넘긴다.
     * - 저장: 메타데이터 `filesDir/torrents/`, 다운로드 `getExternalFilesDir(DOWNLOADS)/torrents/`
     *   (외부 저장소가 없으면 `filesDir/torrents/`로 폴백·`storage:"internal"`), 권한 0.
     * - 엔진: `LibtorrentEngine` — 첫 `torrent_add`·`torrent_resume` 때 지연 시작(재시작 직후 자동 통신 없음).
     */
    private fun createTorrentManager(): TorrentManager {
        val metaDir = File(filesDir, "torrents")
        val external = runCatching {
            applicationContext.getExternalFilesDir(Environment.DIRECTORY_DOWNLOADS)
        }.getOrNull()
        val downloadRoot = if (external != null) File(external, "torrents") else File(filesDir, "torrents")
        runCatching { downloadRoot.mkdirs() }
        val store = TorrentStore(
            metaDir = metaDir,
            downloadRoot = downloadRoot,
            storage = if (external != null) "external" else "internal",
        )
        val engine = LibtorrentEngine(
            rootDir = downloadRoot,
            sessionDir = File(metaDir, TorrentStore.SESSION_DIR_NAME),
        )
        val scheduler = object : TorrentScheduler {
            override fun post(task: Runnable) {
                handler.post(task)
            }

            override fun postDelayed(task: Runnable, delayMillis: Long) {
                handler.postDelayed(task, delayMillis)
            }

            override fun removeCallbacks(task: Runnable) {
                handler.removeCallbacks(task)
            }
        }
        val environment = object : TorrentEnvironment {
            override fun wifiConnected(): Boolean = isWifiConnected()

            override fun wifiOnly(): Boolean = TorrentSettingsStore.loadWifiOnly(applicationContext)

            override fun freeSpaceBytes(): Long = torrentFreeSpaceBytes(downloadRoot)

            override fun onSummaryChanged(summary: TorrentSummary?) {
                // 정지가 백그라운드 스레드에서 돌 수 있으므로 상태 저장은 메인 스레드로 모은다.
                val apply = Runnable { RemoteWebState.store.update { it.copy(torrentSummary = summary) } }
                if (handler.looper === Looper.getMainLooper()) {
                    apply.run()
                } else {
                    handler.post(apply)
                }
            }

            override fun onActiveChanged(active: Boolean) {
                val held = torrentWakeLock?.isHeld == true
                val action = TorrentWakeLockPlan.action(activeCount = if (active) 1 else 0, held = held)
                if (handler.looper === Looper.getMainLooper()) {
                    applyTorrentWakeLockAction(action)
                } else {
                    handler.post { applyTorrentWakeLockAction(action) }
                }
            }
        }
        return TorrentManager(engine, store, scheduler, environment)
    }

    /** Wi‑Fi 전용 판정 — `ACCESS_NETWORK_STATE`의 `NET_CAPABILITY_NOT_METERED`만 본다(위치 권한 없음). */
    private fun isWifiConnected(): Boolean {
        return try {
            val cm = applicationContext.getSystemService(ConnectivityManager::class.java) ?: return false
            val network = cm.activeNetwork ?: return false
            val caps = cm.getNetworkCapabilities(network) ?: return false
            caps.hasCapability(NetworkCapabilities.NET_CAPABILITY_NOT_METERED) &&
                caps.hasCapability(NetworkCapabilities.NET_CAPABILITY_INTERNET)
        } catch (t: Throwable) {
            false
        }
    }

    /** 저장소 여유 공간 — 다운로드 폴더(없으면 내부 저장소)의 `StatFs.availableBytes`. */
    private fun torrentFreeSpaceBytes(downloadRoot: File): Long {
        val path = if (downloadRoot.exists()) downloadRoot.absolutePath else filesDir.absolutePath
        return runCatching { StatFs(path).availableBytes }.getOrDefault(0L)
    }

    private fun applyTorrentWakeLockAction(action: TorrentWakeLockAction) {
        when (action) {
            TorrentWakeLockAction.ACQUIRE -> ensureTorrentWakeLock()
            TorrentWakeLockAction.RELEASE -> releaseTorrentWakeLock()
            TorrentWakeLockAction.NONE -> Unit
        }
    }

    /** 토렌트 전용 락 — 타임아웃(10분)을 걸고, 활성인 동안 1초 tick에서 풀렸으면 다시 잡는다. */
    @Suppress("DEPRECATION")
    private fun ensureTorrentWakeLock() {
        val existing = torrentWakeLock
        if (existing != null && existing.isHeld) return
        val lock = existing ?: getSystemService(PowerManager::class.java)
            ?.newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, TORRENT_WAKE_LOCK_TAG)
            ?.apply { setReferenceCounted(false) }
            ?: return
        torrentWakeLock = lock
        runCatching { lock.acquire(TorrentLimits.WAKE_LOCK_TIMEOUT_MILLIS) }
    }

    /** 완료·일시정지·제거·정리 시 즉시 해제하고 참조를 버린다. */
    private fun releaseTorrentWakeLock() {
        val lock = torrentWakeLock ?: return
        runCatching { if (lock.isHeld) lock.release() }
        torrentWakeLock = null
    }

    // ---- 락 ---------------------------------------------------------------

    @Suppress("DEPRECATION")
    private fun acquireLocks() {
        if (wakeLock == null) {
            val power = getSystemService(PowerManager::class.java)
            wakeLock = power?.newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, WAKE_LOCK_TAG)?.apply {
                setReferenceCounted(false)
                // 반드시 타임아웃을 건다 — 잡은 채 잊고 남는 락이 없도록(검수 기준).
                acquire(WAKE_LOCK_TIMEOUT_MILLIS)
            }
        }
        if (wifiLock == null) {
            val wifi = applicationContext.getSystemService(WifiManager::class.java)
            val mode = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
                WifiManager.WIFI_MODE_FULL_LOW_LATENCY
            } else {
                WifiManager.WIFI_MODE_FULL_HIGH_PERF
            }
            // 기기·정책에 따라 WifiLock 획득이 예외를 던질 수 있다 — 없어도 재생은 되므로 방어한다.
            wifiLock = runCatching {
                wifi?.createWifiLock(mode, WIFI_LOCK_TAG)?.apply {
                    setReferenceCounted(false)
                    acquire()
                }
            }.getOrNull()
        }
    }

    private fun releaseLocks() {
        wakeLock?.let { if (it.isHeld) it.release() }
        wakeLock = null
        wifiLock?.let { if (it.isHeld) it.release() }
        wifiLock = null
    }

    /** 타임아웃으로 풀렸으면 다시 잡는다. `onDestroy`에서 [releaseLocks]로 반드시 해제한다. */
    @Suppress("DEPRECATION")
    private fun ensureWakeLock() {
        val lock = wakeLock ?: return
        if (lock.isHeld) return
        runCatching { lock.acquire(WAKE_LOCK_TIMEOUT_MILLIS) }
    }

    // ---- 알림 -------------------------------------------------------------

    private fun createChannel() {
        val manager = getSystemService(NotificationManager::class.java) ?: return
        val channel = NotificationChannel(
            CHANNEL_ID,
            getString(R.string.notif_channel_name),
            NotificationManager.IMPORTANCE_LOW,
        ).apply {
            description = getString(R.string.notif_channel_desc)
            setShowBadge(false)
        }
        manager.createNotificationChannel(channel)
        // v0.8.4 — dataSync 6시간 제한으로 멈췄을 때만 뜨는 사용자 알림 채널(중요도 기본).
        val timeoutChannel = NotificationChannel(
            TIMEOUT_CHANNEL_ID,
            getString(R.string.notif_channel_timeout_name),
            NotificationManager.IMPORTANCE_DEFAULT,
        ).apply {
            description = getString(R.string.notif_channel_timeout_desc)
            setShowBadge(true)
        }
        manager.createNotificationChannel(timeoutChannel)
    }

    /**
     * v0.8.4 — `onTimeout` 뒤 상주 알림을 걷어내도 남는 사용자 알림. 알림을 누르면 앱 화면을 열어
     * dataSync 한도를 초기화하고 재개할 수 있게 한다. URL·토큰 등 민감값은 넣지 않는다.
     */
    private fun showTimeoutNotification() {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU &&
            ContextCompat.checkSelfPermission(this, Manifest.permission.POST_NOTIFICATIONS) !=
            PackageManager.PERMISSION_GRANTED
        ) {
            return
        }
        val openIntent = Intent(this, MainActivity::class.java)
            .addFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP or Intent.FLAG_ACTIVITY_CLEAR_TOP)
        val openPending = PendingIntent.getActivity(
            this,
            2,
            openIntent,
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
        )
        val text = getString(R.string.notif_timeout_text)
        val notification = NotificationCompat.Builder(this, TIMEOUT_CHANNEL_ID)
            .setSmallIcon(R.drawable.ic_notification)
            .setContentTitle(getString(R.string.notif_timeout_title))
            .setContentText(text)
            .setStyle(NotificationCompat.BigTextStyle().bigText(text))
            .setAutoCancel(true)
            .setContentIntent(openPending)
            .setPriority(NotificationCompat.PRIORITY_DEFAULT)
            .build()
        runCatching { NotificationManagerCompat.from(this).notify(TIMEOUT_NOTIFICATION_ID, notification) }
    }

    private fun buildNotification(snapshot: RemoteSnapshot): Notification {
        val openIntent = Intent(this, MainActivity::class.java)
            .addFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP or Intent.FLAG_ACTIVITY_CLEAR_TOP)
        val openPending = PendingIntent.getActivity(
            this,
            0,
            openIntent,
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
        )
        val stopPending = PendingIntent.getService(
            this,
            1,
            Intent(this, RemoteService::class.java).setAction(ACTION_STOP),
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
        )

        val body = StatusText.notificationBody(snapshot)
        return NotificationCompat.Builder(this, CHANNEL_ID)
            .setSmallIcon(R.drawable.ic_notification)
            .setContentTitle(StatusText.notificationTitle(snapshot.phase))
            .setContentText(body)
            .setStyle(NotificationCompat.BigTextStyle().bigText(body))
            .setOngoing(true)
            .setOnlyAlertOnce(true)
            .setSilent(true)
            .setShowWhen(false)
            .setContentIntent(openPending)
            .addAction(R.drawable.ic_notification, getString(R.string.notif_action_stop), stopPending)
            .setForegroundServiceBehavior(NotificationCompat.FOREGROUND_SERVICE_IMMEDIATE)
            .build()
    }

    private fun publishNotification(snapshot: RemoteSnapshot) {
        // 정지·정리 중에는 상주 알림을 다시 띄우지 않는다(중지 직후 앞든 알림을 남기지 않게).
        if (snapshot.phase == ServicePhase.IDLE || snapshot.phase == ServicePhase.STOPPING) return
        // Android 13+는 알림 권한이 없으면 notify가 SecurityException으로 죽을 수 있다(거부돼도 서비스는 계속).
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU &&
            ContextCompat.checkSelfPermission(this, Manifest.permission.POST_NOTIFICATIONS) !=
            PackageManager.PERMISSION_GRANTED
        ) {
            return
        }
        val force = snapshot.url != publishedUrl
        val text = StatusText.notificationTitle(snapshot.phase) + "|" + StatusText.notificationBody(snapshot)
        if (!throttle.shouldPublish(text, System.currentTimeMillis(), force)) return
        publishedUrl = snapshot.url
        runCatching {
            NotificationManagerCompat.from(this).notify(NOTIFICATION_ID, buildNotification(snapshot))
        }
    }

    private fun stopForegroundCompat() {
        // 다음 시작에서 타입을 다시 선언하도록 기억을 지운다(타입은 stopForeground와 함께 사라진다).
        runCatching { stopForeground(STOP_FOREGROUND_REMOVE) }
        fgsMode = null
        throttle.reset()
        publishedUrl = ""
    }
}

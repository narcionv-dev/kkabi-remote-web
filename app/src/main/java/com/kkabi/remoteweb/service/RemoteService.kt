package com.kkabi.remoteweb.service

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.Context
import android.content.Intent
import android.net.wifi.WifiManager
import android.os.Build
import android.os.Handler
import android.os.IBinder
import android.os.Looper
import android.os.PowerManager
import androidx.core.app.NotificationCompat
import androidx.core.app.NotificationManagerCompat
import androidx.core.app.ServiceCompat
import androidx.core.content.ContextCompat
import com.kkabi.remoteweb.R
import com.kkabi.remoteweb.relay.RelayPollSettings
import com.kkabi.remoteweb.relay.RelayPoller
import com.kkabi.remoteweb.relay.RelaySettings
import com.kkabi.remoteweb.relay.RelayStatus
import com.kkabi.remoteweb.relay.RecentCommandIds
import com.kkabi.remoteweb.relay.SecretStoreFactory
import com.kkabi.remoteweb.relay.ServiceStartAction
import com.kkabi.remoteweb.relay.ServiceStartPlan
import com.kkabi.remoteweb.relay.WebCommandRunner
import com.kkabi.remoteweb.state.FgsMode
import com.kkabi.remoteweb.state.FgsTypePlan
import com.kkabi.remoteweb.state.NotificationThrottle
import com.kkabi.remoteweb.state.PlaybackProbe
import com.kkabi.remoteweb.state.PlaybackStatus
import com.kkabi.remoteweb.state.RemoteSnapshot
import com.kkabi.remoteweb.state.RemoteWebState
import com.kkabi.remoteweb.state.ServiceLifecycle
import com.kkabi.remoteweb.state.ServicePhase
import com.kkabi.remoteweb.state.StatusText
import com.kkabi.remoteweb.state.UrlCheck
import com.kkabi.remoteweb.state.UrlValidator
import com.kkabi.remoteweb.ui.MainActivity
import com.kkabi.remoteweb.web.RemoteSettings
import com.kkabi.remoteweb.web.RemoteWebContainer
import com.kkabi.remoteweb.web.ScreenCapture

/**
 * 앱 범위 WebView를 붙잡고 화면이 꺼져도 재생·폴링이 이어지게 하는 Foreground Service.
 *
 * - `foregroundServiceType="dataSync|mediaPlayback"` + `PARTIAL_WAKE_LOCK`(+ 가능하면 `WifiLock`)
 * - 알림에 현재 URL과 재생 상태/시간 표시, 알림의 "중지"로 정리
 * - 중계가 설정돼 있으면 [RelayPoller]가 3초 주기로 명령을 가져와 실행한다
 * - 정리는 [ServiceLifecycle]이 한 번만 허용하고, 실제 정리([cleanup])는 여기서 수행
 *
 * Android 15(API 35)부터 `dataSync` Foreground Service는 하루 6시간 제한이 있다.
 * 그래서 영상이 재생되는 동안에는 `mediaPlayback` 타입(제한 없음)으로 올리고, 재생이 멈추면
 * `dataSync`로 내린다([FgsTypePlan]). 시간이 다 되면 시스템이 [onTimeout]을 부르므로 그때
 * WebView·폴링·락을 스스로 정리해 강제 종료(크래시) 대신 "다시 시작하면 되는 상태"로 남긴다.
 */
class RemoteService : Service() {

    companion object {
        const val ACTION_START = ServiceStartPlan.ACTION_START
        const val ACTION_STOP = ServiceStartPlan.ACTION_STOP
        const val ACTION_OPEN = ServiceStartPlan.ACTION_OPEN
        const val EXTRA_URL = "com.kkabi.remoteweb.extra.URL"

        private const val CHANNEL_ID = "remote_web_service"
        private const val NOTIFICATION_ID = 1001
        private const val TICK_MILLIS = 1_000L
        private const val WAKE_LOCK_TAG = "kkabiRemoteWeb:playback"
        private const val WIFI_LOCK_TAG = "kkabiRemoteWeb:wifi"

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
    }

    private val lifecycle = ServiceLifecycle()
    private val handler = Handler(Looper.getMainLooper())
    private val throttle = NotificationThrottle()

    private var wakeLock: PowerManager.WakeLock? = null
    private var wifiLock: WifiManager.WifiLock? = null
    private var stateListener: ((RemoteSnapshot) -> Unit)? = null
    private var publishedUrl: String = ""

    /** 지금 선언된 Foreground Service 타입. 아직 `startForeground` 전이면 `null`. */
    private var fgsMode: FgsMode? = null

    private val commandRunner by lazy { WebCommandRunner(applicationContext) }
    private var poller: RelayPoller? = null

    /** 폴러를 다시 만들 때도(설정 변경·명령 재시작) 처리한 id를 기억하게 서비스가 들고 있는다. */
    private val recentCommandIds = RecentCommandIds()

    private val tick = object : Runnable {
        override fun run() {
            if (lifecycle.phase != ServicePhase.RUNNING) return
            probePlayback()
            handler.postDelayed(this, TICK_MILLIS)
        }
    }

    override fun onCreate() {
        super.onCreate()
        createChannel()
        val listener: (RemoteSnapshot) -> Unit = { snapshot ->
            // 상태 저장소는 폴링 스레드에서도 갱신되므로 알림 발행은 메인 스레드로 모은다.
            handler.post { publishNotification(snapshot) }
        }
        stateListener = listener
        RemoteWebState.store.addListener(listener)
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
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

        // 중지 요청은 WebView를 만들기 전에 먼저 걸러 낸다(불필요한 생성·재생 방지).
        if (plan is ServiceStartAction.Stop) {
            stopAndCleanup("알림 중지")
            return START_NOT_STICKY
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
        startPolling()
        return START_STICKY
    }

    override fun onBind(intent: Intent?): IBinder? = null

    /**
     * Android 15+: `dataSync` Foreground Service의 하루 6시간 한도가 끝나면 시스템이 부른다.
     * 여기서 정리하지 않으면 프로세스가 강제 종료된다. 남은 상태를 알리고 스스로 멈춘다.
     */
    override fun onTimeout(startId: Int, fgsType: Int) {
        RemoteWebState.store.update {
            it.copy(lastCommand = "시스템 제한으로 중지됨(Android 15 dataSync 6시간) — 다시 시작해 주세요")
        }
        stopAndCleanup("시스템 제한 종료")
        stopSelf(startId)
    }

    override fun onDestroy() {
        handler.removeCallbacks(tick)
        stopPolling()
        stateListener?.let { RemoteWebState.store.removeListener(it) }
        stateListener = null
        if (lifecycle.destroyed()) cleanup()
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

    /** 폴링 중지 → WebView 파괴 → 락 해제 → 상태 초기화. 여러 번 불려도 안전하다. */
    private fun cleanup() {
        handler.removeCallbacks(tick)
        stopPolling()
        RemoteWebContainer.destroy()
        releaseLocks()
        RemoteWebState.store.update {
            it.copy(
                phase = ServicePhase.IDLE,
                playback = null,
                url = "",
                title = "",
                relayNote = "",
                poll = null,
            )
        }
        stopForegroundCompat()
    }

    private fun ensureWebView() {
        val view = RemoteWebContainer.obtain()
        // 화면이 붙어 있지 않아도 재생·캡처가 되도록 크기를 0이 아닌 값으로 유지한다.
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
        )
        poller = created
        created.start()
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
        return RelayPollSettings(relayUrl = config.relayUrl, token = token)
    }

    private fun publishRelayStatus(status: RelayStatus) {
        // 한 줄 요약(relayNote)과 상세(poll: 최근 확인 시각·연속 실패·HTTP 코드·다음 재시도)를 함께 올린다.
        // RelayStatus/PollReport 에는 토큰이 들어가지 않는다.
        RemoteWebState.store.update { it.copy(relayNote = status.label, poll = status.report) }
    }

    // ---- 락 ---------------------------------------------------------------

    @Suppress("DEPRECATION")
    private fun acquireLocks() {
        if (wakeLock == null) {
            val power = getSystemService(PowerManager::class.java)
            wakeLock = power?.newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, WAKE_LOCK_TAG)?.apply {
                setReferenceCounted(false)
                acquire()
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

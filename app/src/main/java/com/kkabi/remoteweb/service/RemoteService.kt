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
import androidx.core.content.ContextCompat
import com.kkabi.remoteweb.R
import com.kkabi.remoteweb.state.PlaybackProbe
import com.kkabi.remoteweb.state.RemoteSnapshot
import com.kkabi.remoteweb.state.RemoteWebState
import com.kkabi.remoteweb.state.ServiceLifecycle
import com.kkabi.remoteweb.state.ServicePhase
import com.kkabi.remoteweb.state.StatusText
import com.kkabi.remoteweb.state.NotificationThrottle
import com.kkabi.remoteweb.state.UrlCheck
import com.kkabi.remoteweb.state.UrlValidator
import com.kkabi.remoteweb.ui.MainActivity
import com.kkabi.remoteweb.web.RemoteSettings
import com.kkabi.remoteweb.web.RemoteWebContainer

/**
 * 앱 범위 WebView를 붙잡고 화면이 꺼져도 재생·폴링이 이어지게 하는 Foreground Service.
 *
 * - `foregroundServiceType="dataSync"` + `PARTIAL_WAKE_LOCK`(+ 가능하면 `WifiLock`)
 * - 알림에 현재 URL과 재생 상태/시간 표시, 알림의 "중지"로 정리
 * - 정리는 [ServiceLifecycle]이 한 번만 허용하고, 실제 정리([cleanup])는 여기서 수행
 */
class RemoteService : Service() {

    companion object {
        const val ACTION_START = "com.kkabi.remoteweb.action.START"
        const val ACTION_STOP = "com.kkabi.remoteweb.action.STOP"
        const val ACTION_OPEN = "com.kkabi.remoteweb.action.OPEN"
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
        val listener: (RemoteSnapshot) -> Unit = { snapshot -> publishNotification(snapshot) }
        stateListener = listener
        RemoteWebState.store.addListener(listener)
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        lifecycle.startRequested()
        startForeground(NOTIFICATION_ID, buildNotification(RemoteWebState.store.snapshot()))
        lifecycle.foregroundStarted()
        acquireLocks()
        ensureWebView()

        when (intent?.action) {
            ACTION_STOP -> {
                stopAndCleanup("알림 중지")
                return START_NOT_STICKY
            }

            ACTION_OPEN -> openRequested(intent.getStringExtra(EXTRA_URL))
            else -> Unit
        }

        markRunning()
        handler.removeCallbacks(tick)
        handler.postDelayed(tick, TICK_MILLIS)
        return START_STICKY
    }

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onDestroy() {
        handler.removeCallbacks(tick)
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
                RemoteWebContainer.loadUrl(url)
            }

            is UrlCheck.Invalid -> RemoteWebState.store.update {
                it.copy(lastCommand = "열기 실패: ${checked.reason}")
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

    /** WebView 파괴 + 락 해제 + 상태 초기화. 여러 번 불려도 안전하게 각 자원을 한 번만 정리한다. */
    private fun cleanup() {
        handler.removeCallbacks(tick)
        RemoteWebContainer.destroy()
        releaseLocks()
        RemoteWebState.store.update {
            it.copy(phase = ServicePhase.IDLE, playback = null, url = "", title = "")
        }
        stopForegroundCompat()
    }

    private fun ensureWebView() {
        RemoteWebContainer.obtain()
        // 화면이 붙어 있지 않아도 재생되도록 크기를 0이 아닌 값으로 유지한다(WebView 렌더링 요구사항).
        val view = RemoteWebContainer.peek() ?: return
        if (view.parent == null && (view.width == 0 || view.height == 0)) {
            view.measure(
                android.view.View.MeasureSpec.makeMeasureSpec(1080, android.view.View.MeasureSpec.EXACTLY),
                android.view.View.MeasureSpec.makeMeasureSpec(1920, android.view.View.MeasureSpec.EXACTLY),
            )
            view.layout(0, 0, view.measuredWidth, view.measuredHeight)
        }
    }

    private fun probePlayback() {
        val view = RemoteWebContainer.peek() ?: return
        view.evaluateJavascript(PlaybackProbe.SCRIPT) { raw ->
            val playback = PlaybackProbe.parse(raw)
            RemoteWebState.store.update {
                it.copy(playback = playback, url = view.url ?: it.url)
            }
        }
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
            wifiLock = wifi?.createWifiLock(mode, WIFI_LOCK_TAG)?.apply {
                setReferenceCounted(false)
                acquire()
            }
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
        stopForeground(STOP_FOREGROUND_REMOVE)
        throttle.reset()
        publishedUrl = ""
    }
}

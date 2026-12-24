package com.kkabi.remoteweb.ui

import android.Manifest
import android.app.KeyguardManager
import android.content.pm.PackageManager
import android.content.res.ColorStateList
import android.graphics.Color
import android.net.ConnectivityManager
import android.net.NetworkCapabilities
import android.os.Build
import android.os.Bundle
import android.os.PowerManager
import android.text.InputType
import android.util.Log
import android.view.View
import android.view.ViewGroup
import android.view.WindowManager
import android.view.inputmethod.EditorInfo
import android.widget.TextView
import android.widget.Toast
import androidx.activity.OnBackPressedCallback
import androidx.appcompat.app.AlertDialog
import androidx.appcompat.app.AppCompatActivity
import androidx.core.content.ContextCompat
import androidx.core.view.WindowCompat
import androidx.core.view.WindowInsetsCompat
import androidx.core.view.WindowInsetsControllerCompat
import com.kkabi.remoteweb.R
import com.kkabi.remoteweb.databinding.ActivityMainBinding
import com.kkabi.remoteweb.databinding.DialogRelaySettingsBinding
import com.kkabi.remoteweb.relay.RelayCheck
import com.kkabi.remoteweb.relay.RelayClient
import com.kkabi.remoteweb.relay.RelayConfigValidator
import com.kkabi.remoteweb.relay.RelayConnectionCheck
import com.kkabi.remoteweb.relay.RelayResponse
import com.kkabi.remoteweb.relay.RelaySettings
import com.kkabi.remoteweb.relay.RelayTestPrecheck
import com.kkabi.remoteweb.relay.RelayTestResult
import com.kkabi.remoteweb.relay.RelayTestTone
import com.kkabi.remoteweb.relay.SecretMasking
import com.kkabi.remoteweb.relay.SecretStoreFactory
import com.kkabi.remoteweb.service.RemoteService
import com.kkabi.remoteweb.state.ActivityVisibility
import com.kkabi.remoteweb.state.BadgeTone
import com.kkabi.remoteweb.state.ChipTone
import com.kkabi.remoteweb.state.NetworkLink
import com.kkabi.remoteweb.state.NetworkLinkPlan
import com.kkabi.remoteweb.state.PanelPlan
import com.kkabi.remoteweb.state.RecentCommandTimeline
import com.kkabi.remoteweb.state.RemotePowerPlan
import com.kkabi.remoteweb.state.RemoteRingLog
import com.kkabi.remoteweb.state.RemoteSnapshot
import com.kkabi.remoteweb.state.RemoteWebState
import com.kkabi.remoteweb.state.ScreenAwakePolicy
import com.kkabi.remoteweb.state.ScreenAwakeSettings
import com.kkabi.remoteweb.state.ScreenWakeWindow
import com.kkabi.remoteweb.state.ServicePhase
import com.kkabi.remoteweb.state.StatusBadgePlan
import com.kkabi.remoteweb.state.StatusChip
import com.kkabi.remoteweb.state.StatusChipPlan
import com.kkabi.remoteweb.state.StatusText
import com.kkabi.remoteweb.state.UrlCheck
import com.kkabi.remoteweb.state.UrlDisplay
import com.kkabi.remoteweb.state.UrlValidator
import com.kkabi.remoteweb.state.WebHostAction
import com.kkabi.remoteweb.state.WebHostPlan
import com.kkabi.remoteweb.state.WebPlaceholderPlan
import com.kkabi.remoteweb.web.RemoteSettings
import com.kkabi.remoteweb.web.RemoteWebContainer
import com.kkabi.remoteweb.web.ScreenAwakeStore
import com.kkabi.remoteweb.web.TorrentSettingsStore
import com.kkabi.remoteweb.web.UiPanelStore
import java.util.concurrent.ExecutorService
import java.util.concurrent.Executors

/**
 * 상태 표시 + 수동 조작 + 중계 설정 화면.
 *
 * WebView는 여기서 만들지 않고 [RemoteWebContainer]가 가진 것을 잠깐 붙였다 뗀다.
 * 그래서 화면을 돌리거나 앱을 뒤로 보내도 재생 중인 WebView가 파괴되지 않는다.
 * Bearer 토큰은 화면 상태에 넣지 않고 "설정됨/미설정"만 보여 준다.
 *
 * ## 화면 구성(v0.4.1 UX 다듬기)
 * - **배지 한 줄 + 요약 두 줄**: 상태·모드·마지막 폴링·마지막 명령만 위에 남겨, 좁은 공기계
 *   화면에서도 잘리지 않고 한눈에 들어오게 했다(기존 상세 줄은 ‘자세히’ 안에 그대로 있다).
 * - **안내 카드**: 웹 화면이 비어 있거나(`about:blank`) 중계 주소가 열려 검게 보일 때, 웹뷰 위에
 *   "원격 대기 중 — 명령이 오면 여기에 페이지가 열립니다"와 연결 상태·마지막 명령 시각을 겹쳐 보여 준다.
 * - **접는 설정**: 릴레이 URL·토큰(과 화면 토글)은 실행 중이면 기본으로 접혀 웹 화면을 넓힌다.
 *   사용자가 접거나 편 선택은 [UiPanelStore]에 남아 회전·재시작 뒤에도 유지된다.
 *
 * ## v0.8.2 UI/UX 다듬기(동작·계약 변경 없음)
 * - 상세 패널(`detailsPanel`)도 **기본 접힘**이라 첫 화면이 배지 + 상태 칩 + 요약 2줄만 남는다.
 * - 상태 칩은 릴레이 · 화면 · 모드 · 네트워크(Wi‑Fi/모바일/오프라인)로 색을 나눠 보여 준다.
 * - `일시정지`/`재개` 는 앱 화면 전용 버튼으로, 서비스·재생은 두고 명령 폴링만 멈추거나 다시 켠다.
 * - `전체화면` 은 상단 컨트롤 ①~④를 숨기고 웹 영역 우상단의 `컨트롤 보기` 칩으로 되돌아온다.
 * - 릴레이 설정 창에는 토큰 보기/숨기기와 저장 전 `연결 테스트`(GET /status)가 있다.
 */
class MainActivity : AppCompatActivity() {

    private lateinit var binding: ActivityMainBinding

    /** 릴레이 설정 시트. 화면이 사라질 때(회전·종료) 반드시 닫아 창 누수를 막는다. */
    private var relayDialog: AlertDialog? = null

    /**
     * 액티비티가 화면에 보이는 중인가(`onStart`~`onStop`).
     * Activity/Window 객체를 밖(Service·싱글톤)에 넘기지 않고, 이 boolean만으로 화면 정책을 계산한다.
     */
    private var screenActive = false

    /** 화면 설정(메모리 캐시). 1초마다 상태를 그리므로 매번 SharedPreferences를 읽지 않는다. */
    private var screenSettings: ScreenAwakeSettings = ScreenAwakeSettings.DEFAULT

    /** 원격 `sleep`·`wake`·`oled`와 상태 저장값이 체크박스를 바꿨 때 리스너 없이 맞추기 위한 것. */
    private var syncingToggles = false

    /**
     * 마지막으로 화면에 반영한 스냅샷의 화면 필드들. **스냅샷 값이 바뀔 때만** 체크박스를 맞춰,
     * 폴링 틱의 오래된 값(예: 사람이 방금 바꾼 설정)이 UI를 되돌리지 않게 한다(v0.7.0 버그 수정).
     */
    private var syncedScreenAwake: Boolean? = null
    private var syncedDimScreen: Boolean? = null
    private var syncedBlackOverlay: Boolean? = null

    /** OLED BLACK_OVERLAY를 덮는 Activity 내부 최상위 검정 뷰(SYSTEM_ALERT_WINDOW 없음). */
    private var blackOverlayView: View? = null
    private var blackOverlayShown = false

    /** 마지막으로 창에 적용한 screenBrightness — 상태·`state` 응답에 기록한다. */
    private var lastBrightnessApplied: Float? = null

    /**
     * v0.8.5 — 원격 안전 깨우기(`wakeup_requested`) 요청을 받으면 창에 `setShowWhenLocked(true)` +
     * `setTurnScreenOn(true)`(API 26 은 같은 뜻의 창 플래그)을 건다. 서비스는 Activity 참조 없이
     * [ScreenWakeWindow] 로만 요청한다(WeakReference — 누수 없음).
     */
    private val wakeWindowHost = object : ScreenWakeWindow.Host {
        override fun onSafeWakeupRequested() {
            runOnUiThread { applySafeWakeupWindow() }
        }
    }

    /** v0.8.5 — 안전 깨우기 창 플래그를 걸어 둔 상태인가(잠금이 풀리면 되돌린다). */
    private var wakeWindowFlagsApplied = false

    /** 경량 모드 체크박스를 리스너 없이 맞추기 위한 것(commands·자동 해제 폴백 포함). */
    private var syncingLightMode = false

    /** 사용자가 직접 접고 편 선택(`null`이면 아직 고르지 않음 — [PanelPlan]이 상황으로 정한다). */
    private var settingsCollapsedChoice: Boolean? = null
    private var detailsCollapsedChoice: Boolean? = null

    /** 지금 화면에 적용된 패널 상태(버튼 문구·가시성). */
    private var settingsCollapsed = false
    private var detailsCollapsed = true

    /** v0.8.2 — 전체화면(상단 컨트롤 ①~④ 숨김, 웹 영역 가득). 회전에는 번들로, 앱 재시작에는 일반으로 돌아온다. */
    private var fullscreen = false
    private var webAreaBaseTopMargin = 0

    /** v0.8.2 — 연결 테스트 한 번에 하나만 돌게 하는 단일 스레드와 세대 번호(닫힌 창 결과 무시). */
    private var relayTestExecutor: ExecutorService? = null
    private var relayTestGeneration = 0

    private val stateListener: (RemoteSnapshot) -> Unit = { snapshot ->
        // 상태는 폴링 스레드에서도 바뀌므로 화면 갱신은 항상 메인 스레드로 모은다.
        runOnUiThread { render(snapshot) }
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        binding = ActivityMainBinding.inflate(layoutInflater)
        setContentView(binding.root)

        fullscreen = savedInstanceState?.getBoolean(KEY_FULLSCREEN) ?: false
        webAreaBaseTopMargin = (binding.webArea.layoutParams as ViewGroup.MarginLayoutParams).topMargin

        settingsCollapsedChoice = UiPanelStore.settingsCollapsed(this)
        detailsCollapsedChoice = UiPanelStore.detailsCollapsed(this)

        // 마지막 주소가 중계 주소·빈 화면이면 입력칸에 넣지 않는다(주소창에 중계 주소가 섞이던 문제).
        val relayUrl = RelaySettings.load(this).relayUrl
        val lastUrl = RemoteSettings.loadLastUrl(this)
        if (lastUrl.isNotBlank() && UrlDisplay.isRelayAddress(lastUrl, relayUrl)) {
            RemoteSettings.saveLastUrl(this, "")
        }
        binding.urlInput.setText(UrlDisplay.forAddressField(lastUrl, relayUrl))

        binding.startButton.setOnClickListener {
            ensureNotificationPermission()
            RemoteService.start(this)
        }
        binding.stopButton.setOnClickListener { RemoteService.stop(this) }
        binding.openButton.setOnClickListener { openFromInput() }
        binding.refreshButton.setOnClickListener { refreshPage() }
        binding.uaButton.setOnClickListener { toggleUserAgent() }
        binding.settingsToggle.setOnClickListener { toggleSettingsPanel() }
        binding.detailsToggle.setOnClickListener { toggleDetailsPanel() }
        binding.relaySettingsButton.setOnClickListener { showRelaySettings() }
        binding.fullscreenButton.setOnClickListener { setFullscreen(true) }
        binding.controlsChip.setOnClickListener { setFullscreen(false) }
        binding.pauseButton.setOnClickListener { togglePauseFromScreen() }
        binding.urlInput.setOnEditorActionListener { _, actionId, _ ->
            if (actionId == EditorInfo.IME_ACTION_GO) {
                openFromInput()
                true
            } else {
                false
            }
        }

        // 스냅샷 동기화 기준값 — Activity가 먼저 떠 있을 때도 저장값을 덮어쓰지 않는다.
        screenSettings = ScreenAwakeStore.load(this)
        val initial = RemoteWebState.store.snapshot()
        syncedScreenAwake = initial.screenAwake
        syncedDimScreen = initial.dimScreen
        syncedBlackOverlay = initial.blackOverlay

        // BLACK_OVERLAY 뷰 — Activity 내부 최상위에 얹는다(위험 권한 0).
        val content = findViewById<ViewGroup>(android.R.id.content)
        val overlay = View(this).apply {
            setBackgroundColor(Color.BLACK)
            isClickable = true
            isFocusable = true
            visibility = View.GONE
            contentDescription = getString(R.string.black_overlay_desc)
        }
        overlay.setOnClickListener { dismissBlackOverlayLocally() }
        overlay.setOnLongClickListener {
            dismissBlackOverlayLocally()
            true
        }
        content.addView(
            overlay,
            ViewGroup.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT),
        )
        blackOverlayView = overlay

        // v0.8.5 — 원격 안전 깨우기 요청을 받을 창 등록(onDestroy 에서 해제).
        ScreenWakeWindow.register(wakeWindowHost)

        RelaySettings.publish(this)
        render(RemoteWebState.store.snapshot())
        setUpScreenAwakeToggles()
        ensureNotificationPermission()

        // v0.8.2 — 전체화면에서 뒤로가기를 누르면 앱을 닫지 않고 상단 컨트롤만 되살린다.
        onBackPressedDispatcher.addCallback(this, object : OnBackPressedCallback(true) {
            override fun handleOnBackPressed() {
                if (fullscreen) {
                    setFullscreen(false)
                } else {
                    isEnabled = false
                    onBackPressedDispatcher.onBackPressed()
                }
            }
        })
    }

    override fun onSaveInstanceState(outState: Bundle) {
        super.onSaveInstanceState(outState)
        outState.putBoolean(KEY_FULLSCREEN, fullscreen)
    }

    override fun onResume() {
        super.onResume()
        // v0.7.0 P0-5 — 화면 복귀 때마다 창 플래그·밝기 override를 다시 적용한다.
        // v0.8.5 — 저장값을 다시 읽어 BLACK_OVERLAY 수면 복구(강제 재적용)를 확실히 한다.
        recoverScreenAwakeOnForeground()
    }

    override fun onPause() {
        super.onPause()
        // v0.7.1 — 일시정지 시점에도 현재 상태를 다시 맞춘다(서비스가 멈췄으면 검정 덮개를 내린다).
        applyScreenAwake(RemoteWebState.store.snapshot())
    }

    override fun onWindowFocusChanged(hasFocus: Boolean) {
        super.onWindowFocusChanged(hasFocus)
        // 창 초점을 되찾으면 OEM이 초기화한 밝기 override를 다시 잡는다(P0-5).
        if (hasFocus) applyScreenAwake(RemoteWebState.store.snapshot())
    }

    override fun onStart() {
        super.onStart()
        screenActive = true
        ActivityVisibility.onActivityStarted()
        RelaySettings.publish(this)
        RemoteWebState.store.addListener(stateListener)
        RemoteWebContainer.attachTo(binding.webHost)
        // v0.8.5 — 포그라운드 복귀(onStart/onResume) 때 저장값 기준 BLACK_OVERLAY 수면 복구.
        recoverScreenAwakeOnForeground()
    }

    override fun onStop() {
        screenActive = false
        ActivityVisibility.onActivityStopped()
        // 앱을 벗어나면 화면 켜 둠 플래그와 밝기를 바로 놓아 기기 기본 절전·기본 밝기로 돌아간다.
        applyScreenAwake(RemoteWebState.store.snapshot())
        RemoteWebState.store.removeListener(stateListener)
        // WebView는 파기하지 않고 서비스 소유 호스트로 옮긴다(백그라운드 재생·폴링 유지).
        RemoteWebContainer.park()
        super.onStop()
    }

    override fun onDestroy() {
        dismissRelayDialog()
        relayTestExecutor?.shutdownNow()
        relayTestExecutor = null
        ScreenWakeWindow.unregister(wakeWindowHost)
        // 창이 사라지기 전에 화면 켜 둠·밝기 override를 기기 기본값(-1f)으로 정확히 돌린다.
        releaseScreenAwake()
        // 전역 싱글톤에 Activity 뷰 참조를 남기지 않는다.
        blackOverlayView = null
        // 여기서 destroy()하면 안 된다 — 서비스가 살아 있으면 재생이 끊긴다. 서비스 cleanup이 파기한다.
        RemoteWebContainer.park()
        super.onDestroy()
    }

    /** `onDestroy` 시 열린 AlertDialog를 그대로 두면 WindowLeaked가 나고 Activity가 붙잡힌다. */
    private fun dismissRelayDialog() {
        val dialog = relayDialog ?: return
        relayDialog = null
        relayTestGeneration += 1
        relayTestExecutor?.shutdown()
        relayTestExecutor = null
        runCatching { if (dialog.isShowing) dialog.dismiss() }
    }

    // ---- 화면 -------------------------------------------------------------

    private fun render(snapshot: RemoteSnapshot) {
        // 화면에 실제로 열려 있는 주소를 우선 쓴다(상태의 url은 늦게 올 수 있다).
        val liveUrl = RemoteWebContainer.currentUrl() ?: snapshot.url

        // ① 배지 + 상태 칩 + 요약: 상태·모드 / 마지막 폴링 / 마지막 명령
        val badge = StatusBadgePlan.badge(snapshot)
        binding.badgeStatus.text = badge.label
        binding.badgeStatus.backgroundTintList =
            ColorStateList.valueOf(ContextCompat.getColor(this, colorOf(badge.tone)))
        applyChip(binding.chipState, StatusChipPlan.relay(snapshot))
        applyChip(binding.chipScreen, StatusChipPlan.screen(snapshot))
        applyChip(binding.chipMode, StatusChipPlan.mode(snapshot))
        applyNetworkChip()
        binding.summaryPollLine.text = StatusText.pollSummary(snapshot)
        binding.summaryCommandLine.text = StatusText.commandSummary(snapshot, System.currentTimeMillis())

        // ② 기존 상세 줄 — 값·형식은 그대로 두고 ‘자세히’ 안에서 보여 준다.
        binding.urlLine.text = getString(R.string.label_url_prefix, UrlDisplay.forScreen(liveUrl, snapshot.relayUrl))
        binding.titleLine.text = getString(R.string.label_title_prefix, snapshot.title.ifBlank { "—" })
        binding.playbackLine.text =
            getString(R.string.label_playback_prefix, snapshot.playback?.label ?: "—")
        binding.lastCommandLine.text =
            getString(R.string.label_last_command_prefix, snapshot.lastCommand.ifBlank { "없음" })
        binding.relayLine.text = StatusText.relayLine(snapshot)
        binding.pollLine.text = StatusText.pollLine(snapshot)
        binding.modeLine.text = StatusText.modeLine(snapshot)
        binding.torrentLine.text = StatusText.torrentLine(snapshot)
        // 최근 명령 5줄(명령 이름 + 결과 상태만 — 토큰·인자 미표시)
        binding.recentCommandsText.text = RecentCommandTimeline.text(RemoteRingLog.ring.snapshot())

        binding.uaButton.text = getString(R.string.ua_button_format, snapshot.uaMode.label)
        binding.startButton.isEnabled = !snapshot.running
        binding.stopButton.isEnabled = snapshot.phase != ServicePhase.IDLE

        // v0.8.2 — 일시정지/재개 버튼: 실행 중일 때만 동작하고, 상태에 따라 문구가 바뀐다.
        binding.pauseButton.text = getString(
            if (snapshot.paused) R.string.action_pause_resume else R.string.action_pause,
        )
        binding.pauseButton.isEnabled = snapshot.running
        binding.pauseButton.alpha = if (snapshot.running) 1f else 0.4f

        // 토큰 저장소가 메모리 폴백이면 화면에 경고한다(v0.7.0 — secretBackend="memory").
        // 전체화면에서는 상단 컨트롤과 함께 경고도 숨긴다(컨트롤 보기로 돌아오면 다시 보인다).
        binding.secretWarning.visibility =
            if (!fullscreen && snapshot.secretBackend == "memory") View.VISIBLE else View.GONE

        syncPlaceholder(snapshot, liveUrl)
        syncPanels(snapshot)
        syncScreenToggles(snapshot)
        syncLightModeToggle(snapshot)
        syncWebHost(snapshot)
        applyScreenAwake(snapshot)
    }

    /** 배지 색조 → 색 리소스. 색은 리소스에만 두고 상태 로직(state/)은 Android에 기대지 않는다. */
    private fun colorOf(tone: BadgeTone): Int = when (tone) {
        BadgeTone.IDLE -> R.color.badge_idle
        BadgeTone.WAITING -> R.color.badge_waiting
        BadgeTone.RUNNING -> R.color.badge_running
        BadgeTone.STANDBY -> R.color.badge_standby
        BadgeTone.ERROR -> R.color.badge_error
        BadgeTone.PAUSED -> R.color.badge_paused
    }

    /** 상태 칩 색조 → 색 리소스. */
    private fun chipColorOf(tone: ChipTone): Int = when (tone) {
        ChipTone.OK -> R.color.chip_ok
        ChipTone.INFO -> R.color.chip_info
        ChipTone.WARN -> R.color.chip_warn
        ChipTone.MUTED -> R.color.chip_muted
    }

    private fun applyChip(view: TextView, chip: StatusChip) {
        view.text = chip.label
        view.backgroundTintList = ColorStateList.valueOf(ContextCompat.getColor(this, chipColorOf(chip.tone)))
    }

    /**
     * 지금 기기의 네트워크 유형 — 기존 `ACCESS_NETWORK_STATE`만 쓴다(새 권한·리스너 없음).
     * 화면 갱신(render) 때마다 짧게 읽어 칩에 반영한다.
     */
    private fun applyNetworkChip() {
        val link = runCatching {
            val cm = getSystemService(ConnectivityManager::class.java) ?: return@runCatching NetworkLink.UNKNOWN
            val network = cm.activeNetwork ?: return@runCatching NetworkLinkPlan.classify(false, false, false)
            val caps = cm.getNetworkCapabilities(network) ?: return@runCatching NetworkLinkPlan.classify(false, false, false)
            NetworkLinkPlan.classify(
                connected = caps.hasCapability(NetworkCapabilities.NET_CAPABILITY_INTERNET),
                wifi = caps.hasTransport(NetworkCapabilities.TRANSPORT_WIFI),
                cellular = caps.hasTransport(NetworkCapabilities.TRANSPORT_CELLULAR),
            )
        }.getOrDefault(NetworkLink.UNKNOWN)
        binding.chipNetwork.text = link.label
        binding.chipNetwork.backgroundTintList =
            ColorStateList.valueOf(ContextCompat.getColor(this, chipColorOf(link.tone)))
    }

    /**
     * 웹 화면 위의 안내 카드. 빈 화면·중계 주소·로딩 실패일 때만 겹쳐 보여 주고,
     * 실제 페이지가 떠 있으면 숨겨 재생·입력을 가리지 않는다([WebPlaceholderPlan]).
     */
    private fun syncPlaceholder(snapshot: RemoteSnapshot, liveUrl: String?) {
        val ui = WebPlaceholderPlan.plan(
            phase = snapshot.phase,
            pageUrl = liveUrl,
            relayUrl = snapshot.relayUrl,
            pageError = snapshot.pageError,
            relayConfigured = snapshot.relayConfigured,
            lastCommand = snapshot.lastCommand,
            lastCommandAtMillis = snapshot.lastCommandAtMillis,
            nowMillis = System.currentTimeMillis(),
        )
        if (!ui.visible) {
            binding.placeholderCard.visibility = View.GONE
            return
        }
        binding.placeholderCard.visibility = View.VISIBLE
        binding.placeholderTitle.text = ui.title
        binding.placeholderMessage.text = ui.message
        binding.placeholderDetail.text = ui.detail
        binding.placeholderDetail.visibility = if (ui.detail.isBlank()) View.GONE else View.VISIBLE
    }

    /** 패널 접힘·전체화면 적용. 사용자 선택이 없으면 실행 중일 때 설정만 접고, 상세는 접는다([PanelPlan]). */
    private fun syncPanels(snapshot: RemoteSnapshot) {
        settingsCollapsed = PanelPlan.settingsCollapsed(settingsCollapsedChoice, snapshot.running)
        detailsCollapsed = PanelPlan.detailsCollapsed(detailsCollapsedChoice)
        val chrome = PanelPlan.chrome(fullscreen, settingsCollapsed, detailsCollapsed)
        binding.statusCard.visibility = if (chrome.statusCardVisible) View.VISIBLE else View.GONE
        binding.urlRow.visibility = if (chrome.urlRowVisible) View.VISIBLE else View.GONE
        binding.actionRow.visibility = if (chrome.actionRowVisible) View.VISIBLE else View.GONE
        binding.settingsPanel.visibility = if (chrome.settingsPanelVisible) View.VISIBLE else View.GONE
        binding.detailsPanel.visibility = if (chrome.detailsPanelVisible) View.VISIBLE else View.GONE
        binding.controlsChip.visibility = if (chrome.controlsChipVisible) View.VISIBLE else View.GONE
        binding.detailsToggle.text = getString(
            if (detailsCollapsed) R.string.action_details_show else R.string.action_details_hide,
        )
        binding.settingsToggle.text = getString(
            if (settingsCollapsed) R.string.action_settings_show else R.string.action_settings_hide,
        )
        // 전체화면이면 웹 영역 위쪽 여백을 없애 화면을 더 넓게 쓴다(복귀 때 원래 값으로 되돌림).
        val topMargin = if (fullscreen) 0 else webAreaBaseTopMargin
        val lp = binding.webArea.layoutParams as? ViewGroup.MarginLayoutParams
        if (lp != null && lp.topMargin != topMargin) {
            lp.topMargin = topMargin
            binding.webArea.layoutParams = lp
        }
    }

    // ---- 전체화면 · 앱 화면 전용 일시정지/재개(v0.8.2) -------------------------------

    private fun setFullscreen(enabled: Boolean) {
        if (fullscreen == enabled) return
        fullscreen = enabled
        render(RemoteWebState.store.snapshot())
    }

    /**
     * 앱 화면 전용 일시정지/재개. 서비스·WebView·재생은 그대로 두고 명령 폴링만 멈추거나
     * 다시 켠다. 원격 명령으로는 풀리지 않는다 — 이 화면의 버튼이 안전 키다.
     */
    private fun togglePauseFromScreen() {
        val snapshot = RemoteWebState.store.snapshot()
        if (!snapshot.running) return
        if (snapshot.paused) RemoteService.resumePolling(this) else RemoteService.pausePolling(this)
    }

    /**
     * 서비스가 실행 중이고 WebView가 살아 있으면 화면 자리(`binding.webHost`)에 붙인다.
     *
     * 이게 없으면 **앱 화면을 보는 중에 서비스가 WebView를 만드는 경우**(시작·열기 첫 순간) 화면
     * 프리뷰가 빈 검정 영역으로 남는다(v0.4.0 검수 지적). 상태 갱신은 폴링 주기·명령마다 여러 번
     * 오므로, 판단은 [WebHostPlan.onRender]에 맡기고 **이미 붙어 있으면 아무 것도 하지 않는다** —
     * `attachTo`도 부모가 같은 호스트면 즉시 돌아오므로 `removeView`/`addView` 반복으로 인한
     * 깜빡임·입력 포커스 손실이 없다.
     */
    private fun syncWebHost(snapshot: RemoteSnapshot) {
        val action = WebHostPlan.onRender(
            running = snapshot.running,
            alive = RemoteWebContainer.isAlive(),
            screenActive = screenActive,
            onScreen = RemoteWebContainer.isOnScreen(),
        )
        if (action == WebHostAction.ATTACH_SCREEN) RemoteWebContainer.attachTo(binding.webHost)
    }

    /** 원격 `sleep`/`wake`/`oled`·저장값 변경을 체크박스에 반영한다(리스너 재진입 없이). */
    private fun syncScreenToggles(snapshot: RemoteSnapshot) {
        var changed = false
        if (syncedScreenAwake != snapshot.screenAwake) {
            syncedScreenAwake = snapshot.screenAwake
            if (screenSettings.keepScreenOn != snapshot.screenAwake) {
                screenSettings = screenSettings.copy(keepScreenOn = snapshot.screenAwake)
                changed = true
            }
        }
        if (syncedDimScreen != snapshot.dimScreen) {
            syncedDimScreen = snapshot.dimScreen
            if (screenSettings.dimScreen != snapshot.dimScreen) {
                screenSettings = screenSettings.copy(dimScreen = snapshot.dimScreen)
                changed = true
            }
        }
        if (syncedBlackOverlay != snapshot.blackOverlay) {
            syncedBlackOverlay = snapshot.blackOverlay
            if (screenSettings.blackOverlay != snapshot.blackOverlay) {
                screenSettings = screenSettings.copy(blackOverlay = snapshot.blackOverlay)
                changed = true
            }
        }
        if (!changed) return
        syncingToggles = true
        binding.keepScreenCheck.isChecked = screenSettings.keepScreenOn
        binding.dimScreenCheck.isChecked = screenSettings.dimScreen
        binding.blackOverlayCheck.isChecked = screenSettings.blackOverlay
        syncingToggles = false
    }

    /** `light_mode` 명령·자동 해제 폴백이 바꾼 경량 모드를 체크박스에 반영한다. */
    private fun syncLightModeToggle(snapshot: RemoteSnapshot) {
        if (binding.lightModeCheck.isChecked == snapshot.lightMode) return
        syncingLightMode = true
        binding.lightModeCheck.isChecked = snapshot.lightMode
        syncingLightMode = false
    }

    // ---- 패널 접기/펼치기 ----------------------------------------------------

    private fun toggleSettingsPanel() {
        // 지금 적용된 값을 뒤집어 사용자 선택으로 저장한다(이후로는 실행 상태와 무관하게 유지).
        settingsCollapsedChoice = !settingsCollapsed
        UiPanelStore.saveSettingsCollapsed(this, settingsCollapsedChoice)
        render(RemoteWebState.store.snapshot())
    }

    private fun toggleDetailsPanel() {
        detailsCollapsedChoice = !detailsCollapsed
        UiPanelStore.saveDetailsCollapsed(this, detailsCollapsedChoice)
        render(RemoteWebState.store.snapshot())
    }

    // ---- 화면 꺼짐 방지 · 최저 밝기 -----------------------------------------

    private fun setUpScreenAwakeToggles() {
        screenSettings = ScreenAwakeStore.load(this)
        syncingToggles = true
        binding.keepScreenCheck.isChecked = screenSettings.keepScreenOn
        binding.dimScreenCheck.isChecked = screenSettings.dimScreen
        binding.blackOverlayCheck.isChecked = screenSettings.blackOverlay
        syncingToggles = false
        binding.keepScreenCheck.setOnCheckedChangeListener { _, checked ->
            if (syncingToggles) return@setOnCheckedChangeListener
            saveScreenAwake(screenSettings.copy(keepScreenOn = checked))
        }
        binding.dimScreenCheck.setOnCheckedChangeListener { _, checked ->
            if (syncingToggles) return@setOnCheckedChangeListener
            saveScreenAwake(screenSettings.copy(dimScreen = checked))
        }
        binding.blackOverlayCheck.setOnCheckedChangeListener { _, checked ->
            if (syncingToggles) return@setOnCheckedChangeListener
            saveScreenAwake(screenSettings.copy(blackOverlay = checked))
        }
        // “Wi‑Fi에서만 토렌트 받기” — 기본 ON, 바꾸면 바로 다음 판정부터 적용된다.
        binding.torrentWifiOnlyCheck.isChecked = TorrentSettingsStore.loadWifiOnly(this)
        binding.torrentWifiOnlyCheck.setOnCheckedChangeListener { _, checked ->
            TorrentSettingsStore.saveWifiOnly(this, checked)
        }
        // 경량 모드(이미지 로딩 차단) — 기본 OFF. 캡차·이미지 실패가 감지되면 자동으로 해제된다.
        binding.lightModeCheck.isChecked = RemoteSettings.loadLightMode(this)
        binding.lightModeCheck.setOnCheckedChangeListener { _, checked ->
            if (syncingLightMode) return@setOnCheckedChangeListener
            RemoteWebContainer.applyLightMode(checked)
        }
    }

    /**
     * 토글을 저장소에 남겨 화면 회전·재생성·앱 재시작 뒤에도 유지되게 하고, 지금 창에 바로 반영한다.
     *
     * v0.7.0 버그 수정: 예전에는 저장소·로컬 값만 바꾸고 스냅샷(`screenAwake`)은 그대로 두어,
     * 다음 폴링 틱(1초)의 `syncScreenToggles`가 사람이 방금 바꾼 체크박스·최저 밝기를 저장값 쪽으로
     * 되돌렸다(원격 `sleep` 뒤엔 `screenAwake=false`가 고정되어 최저 밝기가 영영 안 켜졌다).
     * 이제 같은 순간 스냅샷도 맞춰 서비스·상태(`state`)·UI가 한 값을 본다.
     */
    private fun saveScreenAwake(settings: ScreenAwakeSettings) {
        screenSettings = settings
        ScreenAwakeStore.save(this, settings)
        RemoteWebState.store.update {
            it.copy(
                screenAwake = settings.keepScreenOn,
                dimScreen = settings.dimScreen,
                blackOverlay = settings.blackOverlay,
            )
        }
        applyScreenAwake(RemoteWebState.store.snapshot())
    }

    /** BLACK_OVERLAY 탭/롱프레스 — 원격 `wake`와 같은 복귀(오버레이 OFF·화면 꺼짐 방지 ON·활성 폴링). */
    private fun dismissBlackOverlayLocally() {
        val next = RemotePowerPlan.onWake(screenSettings)
        saveScreenAwake(next)
        if (RemoteWebState.store.snapshot().running) RemoteService.wake(this)
    }

    /**
     * v0.8.5 — 포그라운드 복귀(`onStart`/`onResume`) 때 저장값을 다시 읽어 BLACK_OVERLAY 수면 복구를
     * 확실히 한다. Activity 가 멈춰 있는 동안 원격 `sleep`·`oled:true`·자동 깨움으로 저장값
     * `blackOverlay` 가 켜졌을 수 있으므로, 캐시·체크박스를 저장값으로 맞춘 뒤 서비스가 실행 중이면
     * `keepScreenOn=true`·밝기 `0.004f`·검정 덮개를 강제로 다시 적용한다(`visibilityState=visible` 유지).
     * 서비스가 멈췄으면[v0.7.1 불변] 저장값과 무관하게 검정 덮개를 내린다.
     */
    private fun recoverScreenAwakeOnForeground() {
        val saved = ScreenAwakeStore.load(this)
        if (saved != screenSettings) {
            screenSettings = saved
            syncedScreenAwake = saved.keepScreenOn
            syncedDimScreen = saved.dimScreen
            syncedBlackOverlay = saved.blackOverlay
            syncingToggles = true
            binding.keepScreenCheck.isChecked = saved.keepScreenOn
            binding.dimScreenCheck.isChecked = saved.dimScreen
            binding.blackOverlayCheck.isChecked = saved.blackOverlay
            syncingToggles = false
        }
        applyScreenAwake(RemoteWebState.store.snapshot(), force = true)
    }

    /**
     * v0.8.5 — 안전한 깨우기(`wakeup_requested`)일 때만 서비스가 부른다. PIN·패턴·비밀번호
     * 잠금(`keyguard_secure`)은 서비스가 애초에 요청하지 않는다.
     * API 27+ 는 `setShowWhenLocked`/`setTurnScreenOn`, API 26 은 같은 뜻의 창 플래그를 쓴다
     * (둘 다 새 권한 없음 — `SYSTEM_ALERT_WINDOW`·`DISABLE_KEYGUARD` 없음).
     */
    @Suppress("DEPRECATION")
    private fun applySafeWakeupWindow() {
        if (isFinishing || isDestroyed) return
        runCatching {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O_MR1) {
                setShowWhenLocked(true)
                setTurnScreenOn(true)
            } else {
                window.addFlags(
                    WindowManager.LayoutParams.FLAG_SHOW_WHEN_LOCKED or
                        WindowManager.LayoutParams.FLAG_TURN_SCREEN_ON,
                )
            }
            wakeWindowFlagsApplied = true
        }
    }

    /** v0.8.5 — 화면이 켜져 있고 잠금이 풀렸으면 안전 깨우기 창 플래그를 되돌린다. */
    @Suppress("DEPRECATION")
    private fun clearWakeWindowFlagsIfUnlocked() {
        if (!wakeWindowFlagsApplied) return
        val interactive = runCatching {
            getSystemService(PowerManager::class.java)?.isInteractive ?: false
        }.getOrDefault(false)
        if (!interactive) return
        val keyguardLocked = runCatching {
            getSystemService(KeyguardManager::class.java)?.isKeyguardLocked ?: true
        }.getOrDefault(true)
        if (keyguardLocked) return
        runCatching {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O_MR1) {
                setShowWhenLocked(false)
                setTurnScreenOn(false)
            } else {
                window.clearFlags(
                    WindowManager.LayoutParams.FLAG_SHOW_WHEN_LOCKED or
                        WindowManager.LayoutParams.FLAG_TURN_SCREEN_ON,
                )
            }
        }
        wakeWindowFlagsApplied = false
    }

    /**
     * 창에 `FLAG_KEEP_SCREEN_ON`·`screenBrightness`·BLACK_OVERLAY를 적용한다(v0.7.0 P0-5).
     *
     * 실행 중이고 화면이 앞에 있을 때만 화면을 잡고, 그 밖에는 플래그를 지우고
     * `BRIGHTNESS_OVERRIDE_NONE`(-1f)으로 기기 기본 밝기를 되돌린다.
     * 밝기 값은 `0.004f~0.01f` 안전 최저값만 쓴다(`0f`는 기기·OS에 따라 꺼짐/무시로 처리될 수 있음).
     * Activity/Window 참조를 필드나 싱글톤에 보관하지 않고 그때그때 `window`만 쓴다.
     *
     * @param force v0.8.5 — 포그라운드 복귀 시 같은 값이어도 창 설정·BLACK_OVERLAY 덮개를 다시 적용한다.
     */
    private fun applyScreenAwake(snapshot: RemoteSnapshot, force: Boolean = false) {
        // 상태 갱신은 runOnUiThread로 늦게 도착할 수 있다 — 이미 끝나는 중인 화면이면 창을 건드리지 않는다.
        if (isFinishing || isDestroyed) return
        val plan = ScreenAwakePolicy.plan(screenSettings, active = screenActive, running = snapshot.running)
        if (plan.keepScreenOn) {
            window.addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
        } else {
            window.clearFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
        }
        val target = ScreenAwakePolicy.brightnessOverride(plan)
        val attrs = window.attributes
        if (force || attrs.screenBrightness != target) {
            attrs.screenBrightness = target
            window.attributes = attrs
        }
        // 창 플래그와 함께 WebView 자체에도 keepScreenOn을 걸어 둔다(보강).
        RemoteWebContainer.setKeepScreenOn(screenActive && plan.keepScreenOn)
        syncBlackOverlay(plan.blackOverlay, force = force)
        recordBrightnessApplied(target, plan)
        clearWakeWindowFlagsIfUnlocked()
    }

    /** 적용값·설정을 상태(`state` 응답)와 로그에 남긴다 — 값은 비밀이 아니라 이 줄만 남긴다. */
    private fun recordBrightnessApplied(target: Float, plan: com.kkabi.remoteweb.state.ScreenAwakePlan) {
        if (lastBrightnessApplied != target) {
            lastBrightnessApplied = target
            Log.d(
                TAG,
                "screenBrightness=$target keepScreenOn=${plan.keepScreenOn} dimScreen=${screenSettings.dimScreen} blackOverlay=${plan.blackOverlay}",
            )
        }
        val snapshot = RemoteWebState.store.snapshot()
        if (snapshot.brightnessApplied != target || snapshot.dimScreen != screenSettings.dimScreen) {
            RemoteWebState.store.update {
                it.copy(brightnessApplied = target, dimScreen = screenSettings.dimScreen)
            }
        }
    }

    /**
     * OLED BLACK_OVERLAY 뷰를 Activity 최상위에서 켜고/끈다. 켜면 상태·내비게이션 바를 숨기고
     * edge-to-edge로 바꿔 순수 검정이 화면 전체를 덮게 한다(Activity는 resumed 상태라 WebView의
     * `document.visibilityState`는 `visible` 그대로다). 끄면 시스템 바와 원래 레이아웃을 되돌린다.
     *
     * @param force v0.8.5 — 표시 중이어도 검정 덮개·숨긴 시스템 바를 다시 맞춘다(포그라운드 복귀 복구).
     */
    private fun syncBlackOverlay(show: Boolean, force: Boolean = false) {
        val overlay = blackOverlayView
        if (overlay == null) {
            blackOverlayShown = false
            return
        }
        if (!force && blackOverlayShown == show) return
        // 강제 모드라도 내릴 상태이고 이미 내려져 있으면 다시 건드리지 않는다.
        if (force && !show && !blackOverlayShown) return
        blackOverlayShown = show
        runCatching {
            val controller = WindowInsetsControllerCompat(window, window.decorView)
            if (show) {
                overlay.visibility = View.VISIBLE
                overlay.requestFocus()
                WindowCompat.setDecorFitsSystemWindows(window, false)
                controller.systemBarsBehavior =
                    WindowInsetsControllerCompat.BEHAVIOR_SHOW_TRANSIENT_BARS_BY_SWIPE
                controller.hide(WindowInsetsCompat.Type.systemBars())
            } else {
                overlay.visibility = View.GONE
                controller.show(WindowInsetsCompat.Type.systemBars())
                WindowCompat.setDecorFitsSystemWindows(window, true)
            }
        }
    }

    /** 화면이 사라질 때 플래그를 지우고 밝기를 기기 기본값(`BRIGHTNESS_OVERRIDE_NONE`=-1f)으로 원복한다. */
    private fun releaseScreenAwake() {
        runCatching {
            window.clearFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
            val attrs = window.attributes
            if (attrs.screenBrightness != ScreenAwakePolicy.BRIGHTNESS_OVERRIDE_NONE) {
                attrs.screenBrightness = ScreenAwakePolicy.BRIGHTNESS_OVERRIDE_NONE
                window.attributes = attrs
            }
        }
        RemoteWebContainer.setKeepScreenOn(false)
        syncBlackOverlay(false)
    }

    // ---- 동작 -------------------------------------------------------------

    private fun openFromInput() {
        when (val checked = UrlValidator.check(binding.urlInput.text?.toString())) {
            is UrlCheck.Valid -> {
                // 중계 서버 주소를 웹 화면에 열면 검은 화면이 된다 — 입력 단계에서 막고 이유를 알려 준다.
                if (UrlDisplay.isRelayAddress(checked.url, RelaySettings.load(this).relayUrl)) {
                    toast(getString(R.string.toast_relay_address))
                    return
                }
                binding.urlInput.setText(checked.url)
                ensureNotificationPermission()
                RemoteService.open(this, checked.url)
            }

            is UrlCheck.Invalid -> toast(checked.reason)
        }
    }

    /**
     * 지금 열려 있는 페이지를 다시 읽는다. 아직 페이지가 없으면 입력칸 주소를 대신 열어,
     * 두 버튼(이동·새로고침)이 같은 자리에서 헷갈리지 않게 한다.
     */
    private fun refreshPage() {
        if (RemoteWebContainer.reloadCurrent()) {
            toast(getString(R.string.toast_refreshed))
            return
        }
        if (!binding.urlInput.text.isNullOrBlank()) {
            openFromInput()
            return
        }
        toast(getString(R.string.toast_refresh_none))
    }

    private fun toggleUserAgent() {
        val next = RemoteWebContainer.userAgentMode.toggled()
        RemoteWebContainer.setUserAgentMode(next, reload = true)
        RemoteSettings.saveUserAgentMode(this, next)
        toast(getString(R.string.ua_changed, next.label))
    }

    /** 릴레이 URL과 Bearer 토큰을 입력·교체하는 시트. 누구의 Worker든 자기 값을 넣어 쓸 수 있다. */
    private fun showRelaySettings() {
        dismissRelayDialog()
        val view = DialogRelaySettingsBinding.inflate(layoutInflater)
        val storedTokenPresent = SecretStoreFactory.get(this).getToken().isNullOrBlank().not()
        val storedUrl = RelaySettings.load(this).relayUrl

        view.relayUrlInput.setText(storedUrl)
        view.blockCaptureCheck.isChecked = RelaySettings.isCaptureBlocked(this)
        view.relayTokenInput.hint =
            if (storedTokenPresent) getString(R.string.relay_token_keep_hint) else getString(R.string.relay_token_hint)
        view.relayTokenState.text = getString(
            R.string.relay_token_state,
            SecretMasking.mask(SecretStoreFactory.get(this).getToken()),
        )

        // v0.8.2 — 토큰 보기/숨기기 토글(붙여넣기 오타 확인용, 기본은 숨김)
        var tokenVisible = false
        view.tokenVisibilityToggle.setOnClickListener {
            tokenVisible = !tokenVisible
            view.relayTokenInput.inputType = InputType.TYPE_CLASS_TEXT or
                if (tokenVisible) InputType.TYPE_TEXT_VARIATION_VISIBLE_PASSWORD else InputType.TYPE_TEXT_VARIATION_PASSWORD
            view.relayTokenInput.setSelection(view.relayTokenInput.text?.length ?: 0)
            view.tokenVisibilityToggle.text = getString(
                if (tokenVisible) R.string.relay_token_hide else R.string.relay_token_show,
            )
            view.tokenVisibilityToggle.contentDescription = getString(
                if (tokenVisible) R.string.relay_token_hide else R.string.relay_token_show,
            )
        }

        val dialog = AlertDialog.Builder(this)
            .setTitle(R.string.relay_dialog_title)
            .setView(view.root)
            .setPositiveButton(R.string.relay_save, null)
            .setNeutralButton(R.string.relay_clear, null)
            .setNegativeButton(R.string.action_cancel, null)
            .create()

        val showTestResult = { result: RelayTestResult ->
            view.relayTestResult.visibility = View.VISIBLE
            view.relayTestResult.text = result.message
            view.relayTestResult.setTextColor(
                ContextCompat.getColor(
                    this,
                    if (result.tone == RelayTestTone.OK) R.color.test_ok else R.color.test_fail,
                ),
            )
        }

        dialog.setOnShowListener {
            // v0.8.2 — 저장 전 연결 테스트: 현재 입력(토큰을 비웠으면 저장된 토큰)으로 GET /status만 단발 확인.
            view.testConnectionButton.setOnClickListener {
                if (!view.testConnectionButton.isEnabled) return@setOnClickListener
                val precheck = RelayConnectionCheck.precheck(
                    urlInput = view.relayUrlInput.text?.toString(),
                    typedToken = view.relayTokenInput.text?.toString(),
                    storedToken = SecretStoreFactory.get(this).getToken(),
                )
                when (precheck) {
                    is RelayTestPrecheck.Invalid -> showTestResult(
                        RelayTestResult(ok = false, message = precheck.message, tone = RelayTestTone.ERROR),
                    )

                    is RelayTestPrecheck.Ready -> {
                        view.testConnectionButton.isEnabled = false
                        view.testConnectionButton.text = getString(R.string.relay_testing)
                        showTestResult(
                            RelayTestResult(ok = false, message = getString(R.string.relay_testing), tone = RelayTestTone.ERROR),
                        )
                        val generation = ++relayTestGeneration
                        val executor = relayTestExecutor
                            ?: Executors.newSingleThreadExecutor().also { relayTestExecutor = it }
                        executor.execute {
                            // 토큰은 RelayClient 필드에만 둔다 — 로그·결과 문구에 넣지 않는다.
                            val response = runCatching {
                                RelayClient(
                                    precheck.url,
                                    precheck.token,
                                    RelayConnectionCheck.CONNECT_TIMEOUT_MILLIS,
                                    RelayConnectionCheck.READ_TIMEOUT_MILLIS,
                                ).status()
                            }.getOrElse {
                                RelayResponse.Failed("연결 실패(${it.javaClass.simpleName})", retryable = true)
                            }
                            val result = RelayConnectionCheck.describe(response)
                            runOnUiThread {
                                if (generation != relayTestGeneration || relayDialog !== dialog ||
                                    isFinishing || isDestroyed
                                ) {
                                    return@runOnUiThread
                                }
                                view.testConnectionButton.isEnabled = true
                                view.testConnectionButton.text = getString(R.string.relay_test)
                                showTestResult(result)
                            }
                        }
                    }
                }
            }

            dialog.getButton(AlertDialog.BUTTON_POSITIVE).setOnClickListener {
                val urlCheck = RelayConfigValidator.checkUrl(view.relayUrlInput.text?.toString())
                if (urlCheck is UrlCheck.Invalid) {
                    toast(urlCheck.reason)
                    return@setOnClickListener
                }
                val typedUrl = (urlCheck as UrlCheck.Valid).url
                when (val tokenCheck = RelayConfigValidator.check(typedUrl, view.relayTokenInput.text?.toString(), storedTokenPresent)) {
                    is RelayCheck.No -> toast(tokenCheck.reason)
                    RelayCheck.Ok -> {
                        val newToken = view.relayTokenInput.text?.toString()?.trim()?.takeIf { it.isNotEmpty() }
                        RelaySettings.setCaptureBlocked(this, view.blockCaptureCheck.isChecked)
                        val saved = RelaySettings.save(this, typedUrl, newToken)
                        view.relayTokenInput.setText("")
                        // 저장한 중계 주소가 마지막 주소로 남아 있으면 지운다(다음 시작이 검은 화면으로 열리지 않게).
                        if (UrlDisplay.isRelayAddress(RemoteSettings.loadLastUrl(this), typedUrl)) {
                            RemoteSettings.saveLastUrl(this, "")
                            binding.urlInput.setText("")
                        }
                        toast(
                            getString(
                                if (saved.isConfigured) R.string.relay_saved else R.string.relay_saved_partial,
                            ),
                        )
                        dialog.dismiss()
                    }
                }
            }
            dialog.getButton(AlertDialog.BUTTON_NEUTRAL).setOnClickListener {
                relayTestGeneration += 1
                RelaySettings.clear(this)
                view.relayUrlInput.setText("")
                view.relayTokenInput.setText("")
                view.relayTestResult.visibility = View.GONE
                toast(getString(R.string.relay_cleared))
                dialog.dismiss()
            }
        }
        dialog.setOnDismissListener {
            if (relayDialog === dialog) relayDialog = null
        }
        relayDialog = dialog
        dialog.show()
    }

    private fun ensureNotificationPermission() {
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.TIRAMISU) return
        val granted = ContextCompat.checkSelfPermission(this, Manifest.permission.POST_NOTIFICATIONS) ==
            PackageManager.PERMISSION_GRANTED
        if (!granted) requestPermissions(arrayOf(Manifest.permission.POST_NOTIFICATIONS), REQUEST_NOTIFICATIONS)
    }

    private fun toast(message: String) {
        Toast.makeText(this, message, Toast.LENGTH_SHORT).show()
    }

    private companion object {
        const val REQUEST_NOTIFICATIONS = 1001
        const val TAG = "MainActivity"
        const val KEY_FULLSCREEN = "fullscreen"
    }
}

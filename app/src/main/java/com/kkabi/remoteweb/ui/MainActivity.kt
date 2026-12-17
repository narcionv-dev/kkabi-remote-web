package com.kkabi.remoteweb.ui

import android.Manifest
import android.content.pm.PackageManager
import android.os.Build
import android.os.Bundle
import android.view.WindowManager
import android.view.inputmethod.EditorInfo
import android.widget.Toast
import androidx.appcompat.app.AlertDialog
import androidx.appcompat.app.AppCompatActivity
import androidx.core.content.ContextCompat
import com.kkabi.remoteweb.R
import com.kkabi.remoteweb.databinding.ActivityMainBinding
import com.kkabi.remoteweb.databinding.DialogRelaySettingsBinding
import com.kkabi.remoteweb.relay.RelayCheck
import com.kkabi.remoteweb.relay.RelayConfigValidator
import com.kkabi.remoteweb.relay.RelaySettings
import com.kkabi.remoteweb.relay.SecretMasking
import com.kkabi.remoteweb.relay.SecretStoreFactory
import com.kkabi.remoteweb.service.RemoteService
import com.kkabi.remoteweb.state.ActivityVisibility
import com.kkabi.remoteweb.state.RemoteSnapshot
import com.kkabi.remoteweb.state.RemoteWebState
import com.kkabi.remoteweb.state.ScreenAwakePolicy
import com.kkabi.remoteweb.state.ScreenAwakeSettings
import com.kkabi.remoteweb.state.ServicePhase
import com.kkabi.remoteweb.state.StatusText
import com.kkabi.remoteweb.state.UrlCheck
import com.kkabi.remoteweb.state.UrlValidator
import com.kkabi.remoteweb.state.WebHostAction
import com.kkabi.remoteweb.state.WebHostPlan
import com.kkabi.remoteweb.web.RemoteSettings
import com.kkabi.remoteweb.web.RemoteWebContainer
import com.kkabi.remoteweb.web.ScreenAwakeStore

/**
 * 상태 표시 + 수동 조작 + 중계 설정 화면.
 *
 * WebView는 여기서 만들지 않고 [RemoteWebContainer]가 가진 것을 잠깐 붙였다 뗀다.
 * 그래서 화면을 돌리거나 앱을 뒤로 보내도 재생 중인 WebView가 파괴되지 않는다.
 * Bearer 토큰은 화면 상태에 넣지 않고 "설정됨/미설정"만 보여 준다.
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

    /** 원격 `sleep`·`wake`가 저장값을 바꿀 때 체크박스를 리스너 없이 맞추기 위한 것. */
    private var syncingToggles = false

    private val stateListener: (RemoteSnapshot) -> Unit = { snapshot ->
        // 상태는 폴링 스레드에서도 바뀌므로 화면 갱신은 항상 메인 스레드로 모은다.
        runOnUiThread { render(snapshot) }
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        binding = ActivityMainBinding.inflate(layoutInflater)
        setContentView(binding.root)

        binding.urlInput.setText(RemoteSettings.loadLastUrl(this))

        binding.startButton.setOnClickListener {
            ensureNotificationPermission()
            RemoteService.start(this)
        }
        binding.stopButton.setOnClickListener { RemoteService.stop(this) }
        binding.openButton.setOnClickListener { openFromInput() }
        binding.uaButton.setOnClickListener { toggleUserAgent() }
        binding.relaySettingsButton.setOnClickListener { showRelaySettings() }
        binding.urlInput.setOnEditorActionListener { _, actionId, _ ->
            if (actionId == EditorInfo.IME_ACTION_GO) {
                openFromInput()
                true
            } else {
                false
            }
        }

        RelaySettings.publish(this)
        render(RemoteWebState.store.snapshot())
        setUpScreenAwakeToggles()
        ensureNotificationPermission()
    }

    override fun onStart() {
        super.onStart()
        screenActive = true
        ActivityVisibility.onActivityStarted()
        RelaySettings.publish(this)
        RemoteWebState.store.addListener(stateListener)
        RemoteWebContainer.attachTo(binding.webHost)
        applyScreenAwake(RemoteWebState.store.snapshot())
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
        // 여기서 destroy()하면 안 된다 — 서비스가 살아 있으면 재생이 끊긴다. 서비스 cleanup이 파기한다.
        RemoteWebContainer.park()
        super.onDestroy()
    }

    /** `onDestroy` 시 열린 AlertDialog를 그대로 두면 WindowLeaked가 나고 Activity가 붙잡힌다. */
    private fun dismissRelayDialog() {
        val dialog = relayDialog ?: return
        relayDialog = null
        runCatching { if (dialog.isShowing) dialog.dismiss() }
    }

    // ---- 화면 -------------------------------------------------------------

    private fun render(snapshot: RemoteSnapshot) {
        binding.statusLine.text = StatusText.connectionLine(snapshot)
        binding.urlLine.text = getString(R.string.label_url_prefix, snapshot.url.ifBlank { "—" })
        binding.titleLine.text = getString(R.string.label_title_prefix, snapshot.title.ifBlank { "—" })
        binding.playbackLine.text =
            getString(R.string.label_playback_prefix, snapshot.playback?.label ?: "—")
        binding.lastCommandLine.text =
            getString(R.string.label_last_command_prefix, snapshot.lastCommand.ifBlank { "없음" })
        binding.relayLine.text = StatusText.relayLine(snapshot)
        binding.pollLine.text = StatusText.pollLine(snapshot)
        binding.modeLine.text = StatusText.modeLine(snapshot)
        binding.uaButton.text = getString(R.string.ua_button_format, snapshot.uaMode.label)
        binding.startButton.isEnabled = !snapshot.running
        binding.stopButton.isEnabled = snapshot.phase != ServicePhase.IDLE
        syncScreenToggles(snapshot)
        syncWebHost(snapshot)
        applyScreenAwake(snapshot)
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

    /** 원격 `sleep`/`wake`가 바꿔 둔 저장값을 체크박스에 반영한다(리스너 재진입 없이). */
    private fun syncScreenToggles(snapshot: RemoteSnapshot) {
        if (screenSettings.keepScreenOn == snapshot.screenAwake) return
        screenSettings = screenSettings.copy(keepScreenOn = snapshot.screenAwake)
        syncingToggles = true
        binding.keepScreenCheck.isChecked = snapshot.screenAwake
        syncingToggles = false
    }

    // ---- 화면 꺼짐 방지 · 최저 밝기 -----------------------------------------

    private fun setUpScreenAwakeToggles() {
        screenSettings = ScreenAwakeStore.load(this)
        binding.keepScreenCheck.isChecked = screenSettings.keepScreenOn
        binding.dimScreenCheck.isChecked = screenSettings.dimScreen
        binding.keepScreenCheck.setOnCheckedChangeListener { _, checked ->
            if (syncingToggles) return@setOnCheckedChangeListener
            saveScreenAwake(screenSettings.copy(keepScreenOn = checked))
        }
        binding.dimScreenCheck.setOnCheckedChangeListener { _, checked ->
            if (syncingToggles) return@setOnCheckedChangeListener
            saveScreenAwake(screenSettings.copy(dimScreen = checked))
        }
    }

    /** 토글을 저장소에 남겨 화면 회전·재생성·앱 재시작 뒤에도 유지되게 하고, 지금 창에 바로 반영한다. */
    private fun saveScreenAwake(settings: ScreenAwakeSettings) {
        screenSettings = settings
        ScreenAwakeStore.save(this, settings)
        applyScreenAwake(RemoteWebState.store.snapshot())
    }

    /**
     * 창에 `FLAG_KEEP_SCREEN_ON`과 `screenBrightness`를 적용한다.
     *
     * 실행 중이고 화면이 앞에 있을 때만 화면을 잡고, 그 밖에는 플래그를 지우고
     * `BRIGHTNESS_OVERRIDE_NONE`(-1f)으로 기기 기본 밝기를 되돌린다.
     * Activity/Window 참조를 필드나 싱글톤에 보관하지 않고 그때그때 `window`만 쓴다.
     */
    private fun applyScreenAwake(snapshot: RemoteSnapshot) {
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
        if (attrs.screenBrightness != target) {
            attrs.screenBrightness = target
            window.attributes = attrs
        }
    }

    // ---- 동작 -------------------------------------------------------------

    private fun openFromInput() {
        when (val checked = UrlValidator.check(binding.urlInput.text?.toString())) {
            is UrlCheck.Valid -> {
                binding.urlInput.setText(checked.url)
                ensureNotificationPermission()
                RemoteService.open(this, checked.url)
            }

            is UrlCheck.Invalid -> toast(checked.reason)
        }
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

        val dialog = AlertDialog.Builder(this)
            .setTitle(R.string.relay_dialog_title)
            .setView(view.root)
            .setPositiveButton(R.string.relay_save, null)
            .setNeutralButton(R.string.relay_clear, null)
            .setNegativeButton(R.string.action_cancel, null)
            .create()

        dialog.setOnShowListener {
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
                RelaySettings.clear(this)
                view.relayUrlInput.setText("")
                view.relayTokenInput.setText("")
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
    }
}

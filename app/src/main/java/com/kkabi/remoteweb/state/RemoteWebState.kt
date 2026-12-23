package com.kkabi.remoteweb.state

import com.kkabi.remoteweb.torrent.TorrentSummary
import java.util.concurrent.CopyOnWriteArrayList

/** 서비스 생명주기 단계. 알림·화면 표시 문구가 이 값을 따른다. */
enum class ServicePhase {
    IDLE,
    STARTING,
    RUNNING,
    STOPPING,
}

/** 앱 전체가 공유하는 상태 스냅샷. 불변이라 어느 스레드에서 읽어도 안전하다. */
data class RemoteSnapshot(
    val phase: ServicePhase = ServicePhase.IDLE,
    val url: String = "",
    val title: String = "",
    val uaMode: UserAgentMode = UserAgentMode.DESKTOP,
    val lastCommand: String = "없음",
    /**
     * 마지막 명령(또는 상태 안내) 문구가 바뀐 시각(epoch ms). 0이면 아직 기록 없음.
     * 화면이 "마지막 명령 · 3분 전"처럼 **언제였는지**를 보여 주는 데 쓴다.
     */
    val lastCommandAtMillis: Long = 0L,
    /** 메인 프레임 페이지 로딩 실패 사유. 성공하거나 새로 열면 빈 문자열로 돌아간다. */
    val pageError: String = "",
    val playback: PlaybackStatus? = null,
    /** 중계 URL. 비밀 정보가 아니므로 그대로 보여도 된다. */
    val relayUrl: String = "",
    /** Bearer 토큰은 값이 아니라 "설정됨" 여부만 갖는다(원문 노출 금지). */
    val relayConfigured: Boolean = false,
    /** 중계 폴링 상태 한 줄(대기 중·실행·오류). 토큰은 들어가지 않는다. */
    val relayNote: String = "",
    /** 폴링 상세(최근 확인 시각·연속 실패·HTTP 코드·다음 재시도). 아직 폴링 전이면 `null`. */
    val poll: PollReport? = null,
    /** 화면 꺼짐 방지가 켜져 있는가(저장값). `sleep` 명령이 끈다. */
    val screenAwake: Boolean = true,
    /** 최저 밝기 토글 설정값(저장값). */
    val dimScreen: Boolean = true,
    /** OLED BLACK_OVERLAY(검정 덮개)가 켜져 있는가 — `sleep`·`oled` 명령·화면 토글이 바꾼다. */
    val blackOverlay: Boolean = false,
    /** Activity 창에 마지막으로 적용한 `screenBrightness` 값 — 원복됐으면 `-1f`. */
    val brightnessApplied: Float = -1f,
    /** 토큰 저장소 백엔드(`encrypted`/`memory`). `memory`면 토큰이 앱 종료와 함께 사라진다. */
    val secretBackend: String = "",
    /**
     * 폴링 모드(활성 동적 0.75~7초 / 저전력 대기 30초).
     */
    val mode: RemoteMode = RemoteMode.DEFAULT,
    /** 경량 모드(이미지 로딩 차단, `blockNetworkImage`)가 켜져 있는가. 저장값을 따른다. */
    val lightMode: Boolean = false,
    val updatedAtMillis: Long = 0L,
    /**
     * 토렌트 요약(활성·전체·진행률·속도·오류). 파일 이름·마그넷·경로·토큰은 넣지 않는다.
     * 토렌트 엔진이 없거나 작업이 없으면 `null`(문구로는 "토렌트: 없음").
     */
    val torrentSummary: TorrentSummary? = null,
    /**
     * v0.8.2 — 앱 화면에서만 누르는 **일시정지**: 서비스·WebView·재생은 그대로 두고 명령 폴링만
     * 멈춘 상태. 이때는 원격 명령을 받지 않는다(앱 화면의 `재개` 또는 서비스 재시작으로 풀린다).
     */
    val paused: Boolean = false,
) {
    val running: Boolean get() = phase == ServicePhase.RUNNING || phase == ServicePhase.STARTING

    /** 저전력 대기 중인가(`sleep`·`standby`). 서비스는 살아 있으므로 `wake`를 받을 수 있다. */
    val standby: Boolean get() = mode.standby
}

/**
 * Activity·Service·(다음 단계의) 중계 루프가 같은 상태를 보게 하는 인메모리 저장소.
 *
 * 갱신은 [update]로만 하고, 바뀐 뒤에 리스너에게 알린다. 리스너 목록은 복사 후 순회하므로
 * 콜백 안에서 등록을 풀어도 안전하다. Android 클래스에 기대지 않아 JVM 테스트로 검증한다.
 */
class RemoteWebStateStore {

    private val listeners = CopyOnWriteArrayList<(RemoteSnapshot) -> Unit>()

    @Volatile
    private var current: RemoteSnapshot = RemoteSnapshot()

    fun snapshot(): RemoteSnapshot = current

    fun addListener(listener: (RemoteSnapshot) -> Unit) {
        listeners.add(listener)
        listener(current)
    }

    fun removeListener(listener: (RemoteSnapshot) -> Unit) {
        listeners.remove(listener)
    }

    fun update(nowMillis: Long = System.currentTimeMillis(), transform: (RemoteSnapshot) -> RemoteSnapshot) {
        val before = current
        val transformed = transform(before)
        // 안내 문구가 바뀐 순간을 시각으로 남긴다 — 화면이 "마지막 명령 · 3분 전"을 보여 줄 수 있게.
        val stamped = if (transformed.lastCommand != before.lastCommand) {
            transformed.copy(lastCommandAtMillis = nowMillis)
        } else {
            transformed
        }
        val next = stamped.copy(updatedAtMillis = nowMillis)
        current = next
        for (listener in listeners) listener(next)
    }

    /** 서비스가 끝난 뒤 남는 표시를 지운다. UA·릴레이·화면 설정은 사용자가 고른 값이라 유지한다. */
    fun reset() {
        update {
            RemoteSnapshot(
                uaMode = it.uaMode,
                relayUrl = it.relayUrl,
                relayConfigured = it.relayConfigured,
                lastCommand = it.lastCommand,
                lastCommandAtMillis = it.lastCommandAtMillis,
                screenAwake = it.screenAwake,
                dimScreen = it.dimScreen,
                blackOverlay = it.blackOverlay,
                brightnessApplied = it.brightnessApplied,
                secretBackend = it.secretBackend,
                mode = it.mode,
                lightMode = it.lightMode,
            )
        }
    }
}

/** 프로세스 단일 저장소. Application이 만들어 두고 모두가 쓴다. */
object RemoteWebState {
    val store = RemoteWebStateStore()
}

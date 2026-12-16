package com.kkabi.remoteweb.state

/**
 * Foreground Service 타입 선택(순수 로직).
 *
 * Android 15(API 35)부터 `dataSync` Foreground Service는 **하루 6시간**만 돌 수 있고, 다 쓰면
 * 시스템이 `onTimeout`을 부른다. 반면 `mediaPlayback` 타입은 그 제한이 없다. 이 앱은 VOD를
 * 오래 틀어 두는 것이 목적이므로 영상이 실제로 재생되는 동안은 `mediaPlayback`으로 올리고,
 * 재생이 멈추거나(일시정지·종료·페이지 이동으로 `<video>`가 사라짐) 폴링만 필요할 때는 다시
 * `dataSync`로 내린다.
 *
 * 상시 `mediaPlayback`으로 두지 않는 이유:
 * - 놀고 있는데 "미디어 재생 중"이라고 선언하는 것은 사실과 다르고, Android 14+ 에서는 재생하지
 *   않는 서비스의 `mediaPlayback` 타입을 문제 삼을 수 있다(스토어 심사·시스템 경고).
 * - 재생하지 않을 때까지 타입을 유지하면 `dataSync`가 필요한 시점(폴링·페이지 로드)이 6시간
 *   제한 밖에 있게 되어 오히려 예측이 어려워진다.
 *
 * 타입 값은 `android.content.pm.ServiceInfo.FOREGROUND_SERVICE_TYPE_DATA_SYNC`(1),
 * `..._TYPE_MEDIA_PLAYBACK`(2)와 같다. android.jar 없이 JVM 단위 테스트로 검증할 수 있도록
 * 같은 값을 상수로 두고, [typeOf]로만 밖에 내보낸다.
 */
enum class FgsMode {
    /** 폴링·페이지 로드용 기본 타입(Android 15에서 하루 6시간 제한). */
    DATA_SYNC,

    /** 영상 재생 중 타입(시간 제한 없음). */
    MEDIA_PLAYBACK,
}

object FgsTypePlan {

    /** `ServiceInfo.FOREGROUND_SERVICE_TYPE_DATA_SYNC` */
    const val TYPE_DATA_SYNC: Int = 1

    /** `ServiceInfo.FOREGROUND_SERVICE_TYPE_MEDIA_PLAYBACK` */
    const val TYPE_MEDIA_PLAYBACK: Int = 2

    /**
     * 지금 재생 상태에서 선언해야 하는 타입.
     *
     * `paused == false`면 재생 구간으로 본다 — 버퍼링으로 `readyState`가 잠깐 낮아도 재생을
     * 시작한 것이므로 `mediaPlayback`이 맞다. 재생 상태를 모르면([playback]이 `null`: `<video>`
     * 없음·페이지 이동·파싱 실패) 안전하게 [FgsMode.DATA_SYNC]로 둔다.
     */
    fun desiredMode(playback: PlaybackStatus?): FgsMode =
        if (playback != null && !playback.paused) FgsMode.MEDIA_PLAYBACK else FgsMode.DATA_SYNC

    /**
     * `startForeground`를 다시 불러야 하는 타입. 이미 같은 타입이면 `null`을 돌려준다
     * (1초마다 상태를 읽으므로, 이게 없으면 매 초 알림·타입을 다시 선언하게 된다).
     */
    fun nextMode(current: FgsMode, playback: PlaybackStatus?): FgsMode? =
        desiredMode(playback).takeIf { it != current }

    /** `ServiceCompat.startForeground`에 넘길 int 타입. */
    fun typeOf(mode: FgsMode): Int = when (mode) {
        FgsMode.DATA_SYNC -> TYPE_DATA_SYNC
        FgsMode.MEDIA_PLAYBACK -> TYPE_MEDIA_PLAYBACK
    }
}

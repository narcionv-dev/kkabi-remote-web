package com.kkabi.remoteweb.state

import kotlin.math.floor

/**
 * 페이지의 `<video>` 하나를 기준으로 본 재생 상태.
 * 값은 `PlaybackProbe`가 페이지에서 뽑아 오고, 표시 문자열은 여기서 만든다.
 */
data class PlaybackStatus(
    val currentTimeSec: Double = 0.0,
    val durationSec: Double = 0.0,
    val paused: Boolean = true,
    val readyState: Int = 0,
) {
    val isPlaying: Boolean get() = !paused && readyState >= 2

    /** 예: `재생 중 · 03:12 / 42:10`, `일시정지 · 00:07 / 42:10`, `준비 중` */
    val label: String
        get() {
            val state = when {
                readyState <= 0 -> "준비 중"
                isPlaying -> "재생 중"
                paused -> "일시정지"
                else -> "대기 중"
            }
            if (durationSec <= 0.0) {
                return if (currentTimeSec > 0.0) "$state · ${formatClock(currentTimeSec)}" else state
            }
            return "$state · ${formatClock(currentTimeSec)} / ${formatClock(durationSec)}"
        }

    companion object {
        /** 초를 `mm:ss`, 1시간이 넘으면 `h:mm:ss`로. 잘못된 값은 `00:00`. */
        fun formatClock(sec: Double): String {
            if (sec.isNaN() || sec.isInfinite() || sec < 0.0) return "00:00"
            val total = floor(sec).toLong()
            val hours = total / 3600
            val minutes = (total % 3600) / 60
            val seconds = total % 60
            return if (hours > 0) {
                "%d:%02d:%02d".format(hours, minutes, seconds)
            } else {
                "%02d:%02d".format(minutes, seconds)
            }
        }
    }
}

package com.kkabi.remoteweb.state

/**
 * 상단 상태 카드의 상태 칩(v0.8.2 — 순수 Kotlin).
 *
 * v0.4.1의 한 줄 칩(`릴레이 연결됨 · 화면 유지 · 활성(0.75~7초)`)을 **색으로 구분되는 낱개 칩**
 * 셋으로 나눈다. 문구는 [StatusText.stateChips]와 같은 글자를 쓰고(한 줄 결합은 그대로 유지),
 * 칩마다 [ChipTone]으로 배경색을 고른다 — 실제 색 값은 Activity가 리소스에서 읽는다.
 */
enum class ChipKey { RELAY, SCREEN, MODE }

enum class ChipTone {
    /** 정상 연결·작동(초록). */
    OK,

    /** 켜져 있음·활성(파랑). */
    INFO,

    /** 절전 대기처럼 주의 깊게 볼 모드(호박색). */
    WARN,

    /** 꺼짐·미설정(회색). */
    MUTED,
}

data class StatusChip(val key: ChipKey, val label: String, val tone: ChipTone)

object StatusChipPlan {

    fun chips(snapshot: RemoteSnapshot): List<StatusChip> = listOf(
        StatusChip(
            key = ChipKey.RELAY,
            label = if (snapshot.relayConfigured) "릴레이 연결됨" else "릴레이 미설정",
            tone = if (snapshot.relayConfigured) ChipTone.OK else ChipTone.MUTED,
        ),
        StatusChip(
            key = ChipKey.SCREEN,
            label = if (snapshot.screenAwake) "화면 유지" else "화면 꺼짐 방지 OFF",
            tone = if (snapshot.screenAwake) ChipTone.INFO else ChipTone.MUTED,
        ),
        StatusChip(
            key = ChipKey.MODE,
            label = snapshot.mode.chipLabel,
            tone = if (snapshot.standby) ChipTone.WARN else ChipTone.INFO,
        ),
    )

    fun relay(snapshot: RemoteSnapshot): StatusChip = chips(snapshot).first { it.key == ChipKey.RELAY }

    fun screen(snapshot: RemoteSnapshot): StatusChip = chips(snapshot).first { it.key == ChipKey.SCREEN }

    fun mode(snapshot: RemoteSnapshot): StatusChip = chips(snapshot).first { it.key == ChipKey.MODE }
}

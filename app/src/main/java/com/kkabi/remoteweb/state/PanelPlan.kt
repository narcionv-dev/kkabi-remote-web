package com.kkabi.remoteweb.state

/**
 * 접었다 펼 수 있는 패널과 전체화면 시 상단 컨트롤 표시 판단(v0.8.2).
 *
 * 공기계 화면은 좁아서 상태 줄·설정이 웹 화면을 밀어낸다. 그래서 설정(릴레이 URL·토큰, 화면 토글)은
 * **서비스가 돌기 시작하면 기본으로 접어** 웹 화면을 넓히고, 사용자가 직접 접거나 편 선택이 있으면
 * 그 선택을 따른다.
 *
 * v0.8.2 — 첫 화면에서 WebView를 넓게 쓰도록 상세 패널(`detailsPanel`)도 **기본은 접힘**이다.
 * 값은 지워지지 않고 ‘자세히 ▾’를 누르면 기존 상세 줄과 최근 명령 타임라인이 그대로 보인다.
 *
 * 전체화면(`fullscreen = true`)이면 ① 상태 카드 · ② 주소 줄 · ③ 동작 줄 · ④ 설정 패널을 모두 숨기고
 * 웹 영역 위의 반투명 복귀 칩(`controlsChip`)만 남긴다.
 *
 * `null`은 "사용자가 아직 고르지 않음"을 뜻한다.
 */
data class ChromePlan(
    val statusCardVisible: Boolean,
    val urlRowVisible: Boolean,
    val actionRowVisible: Boolean,
    val settingsPanelVisible: Boolean,
    val detailsPanelVisible: Boolean,
    val controlsChipVisible: Boolean,
)

object PanelPlan {

    fun settingsCollapsed(userChoice: Boolean?, running: Boolean): Boolean = userChoice ?: running

    fun detailsCollapsed(userChoice: Boolean?): Boolean = userChoice ?: true

    /** 지금 화면에 적용할 상단 컨트롤·패널 가시성. 순수 함수라 JVM 테스트로 검증한다. */
    fun chrome(fullscreen: Boolean, settingsCollapsed: Boolean, detailsCollapsed: Boolean): ChromePlan =
        if (fullscreen) {
            ChromePlan(
                statusCardVisible = false,
                urlRowVisible = false,
                actionRowVisible = false,
                settingsPanelVisible = false,
                detailsPanelVisible = false,
                controlsChipVisible = true,
            )
        } else {
            ChromePlan(
                statusCardVisible = true,
                urlRowVisible = true,
                actionRowVisible = true,
                settingsPanelVisible = !settingsCollapsed,
                detailsPanelVisible = !detailsCollapsed,
                controlsChipVisible = false,
            )
        }
}

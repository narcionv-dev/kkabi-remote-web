package com.kkabi.remoteweb.state

/**
 * 접었다 펼 수 있는 패널의 상태 판단.
 *
 * 공기계 화면은 좁아서 상태 줄·설정이 웹 화면을 밀어낸다. 그래서 설정(릴레이 URL·토큰, 화면 토글)은
 * **서비스가 돌기 시작하면 기본으로 접어** 웹 화면을 넓히고, 사용자가 직접 접거나 편 선택이 있으면
 * 그 선택을 따른다. 상세 정보는 기존 화면에서 늘 보이던 값이라 **기본은 펼침**이다(정보 삭제 없음).
 *
 * `null`은 "사용자가 아직 고르지 않음"을 뜻한다.
 */
object PanelPlan {

    fun settingsCollapsed(userChoice: Boolean?, running: Boolean): Boolean = userChoice ?: running

    fun detailsCollapsed(userChoice: Boolean?): Boolean = userChoice ?: false
}

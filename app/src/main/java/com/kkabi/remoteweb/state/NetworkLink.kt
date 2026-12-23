package com.kkabi.remoteweb.state

/**
 * v0.8.2 — 상태 카드의 **네트워크 칩**(Wi‑Fi / 모바일 / 오프라인).
 *
 * 기존 `ACCESS_NETWORK_STATE` 권한만 쓴다(새 권한 0). 값은 Activity가 `ConnectivityManager`의
 * 활성 네트워크 Capability에서 읽어 [NetworkLinkPlan.classify]에 넘긴다 — 순수 Kotlin이라
 * JVM 테스트로 검증한다. 백그라운드 리스너·폴링 스레드 변경은 없다.
 *
 * 모바일일 때 자동으로 일시정지하는 옵션은 후속 PR 후보로 남긴다(이번 PR은 표시만).
 */
enum class NetworkLink(val label: String, val tone: ChipTone) {
    WIFI("Wi-Fi", ChipTone.OK),
    CELLULAR("모바일", ChipTone.INFO),
    OTHER("유선 연결", ChipTone.INFO),
    OFFLINE("오프라인", ChipTone.WARN),
    UNKNOWN("연결 확인 중", ChipTone.MUTED),
}

object NetworkLinkPlan {

    /**
     * @param connected 활성 네트워크가 있는가
     * @param wifi 활성 네트워크에 Wi‑Fi 전송이 있는가
     * @param cellular 활성 네트워크에 셀룰러 전송이 있는가
     */
    fun classify(connected: Boolean, wifi: Boolean, cellular: Boolean): NetworkLink = when {
        !connected -> NetworkLink.OFFLINE
        wifi -> NetworkLink.WIFI
        cellular -> NetworkLink.CELLULAR
        else -> NetworkLink.OTHER
    }
}

package com.kkabi.remoteweb.state

/**
 * 서비스 동작 모드(v0.4.0).
 *
 * | 모드 | 폴링 주기 | 뜻 |
 * | --- | --- | --- |
 * | [ACTIVE] | 3초 | 화면 꺼짐 방지 기본 ON, 명령을 바로 확인 |
 * | [STANDBY] | 30초 | 저전력 대기. 폴링은 **계속** 하므로 외부에서 `wake`·`resume`을 받을 수 있다 |
 *
 * **중요: `standby`(그리고 `sleep`)는 "완전 정지"와 다르다.** 완전 정지는 알림의 `중지`
 * (`ACTION_STOP`)로 서비스를 내리고 WebView·락을 모두 해제하는 것이고, `standby`는 서비스를
 * 살려 둔 채 확인 주기만 늘린 상태다. 그래서 `sleep` 뒤에도 `wake` 명령이 도착한다.
 *
 * Android 클래스에 기대지 않아 JVM 단위 테스트로 그대로 검증한다.
 */
enum class RemoteMode(
    /** 중계 결과·`state` 응답에 쓰는 값. */
    val wire: String,
    /** 화면·알림에 쓰는 짧은 이름. */
    val label: String,
    /** `GET /next` 확인 간격(ms). */
    val pollIntervalMillis: Long,
) {
    ACTIVE("active", "활성", 3_000L),
    STANDBY("standby", "저전력 대기", 30_000L),
    ;

    val standby: Boolean get() = this == STANDBY

    /** 화면·알림용 한 줄. 예: `활성(3초 폴링)` */
    val intervalLabel: String get() = "${label}(${pollIntervalMillis / 1000}초 폴링)"

    companion object {
        val DEFAULT: RemoteMode = ACTIVE

        /** 중계 명령·저장값 해석. 모르는 값이면 `null`(기본값으로 되돌린다). */
        fun fromWire(raw: String?): RemoteMode? {
            val value = raw?.trim()?.lowercase() ?: return null
            return entries.firstOrNull { it.wire == value }
        }

        /** SharedPreferences에 저장한 enum 이름 해석. */
        fun fromName(raw: String?): RemoteMode? {
            val value = raw?.trim() ?: return null
            return entries.firstOrNull { it.name.equals(value, ignoreCase = true) }
        }
    }
}

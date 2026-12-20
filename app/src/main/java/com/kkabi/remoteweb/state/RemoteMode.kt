package com.kkabi.remoteweb.state

/**
 * 서비스 동작 모드(v0.4.0, v0.6.0에서 활성 모드가 동적 폴링으로 바뀜).
 *
 * | 모드 | 폴링 주기 | 뜻 |
 * | --- | --- | --- |
 * | [ACTIVE] | 작업 중·유예 창 30초 0.75초 / 유휴 7초 | 화면 꺼짐 방지 기본 ON, 명령을 빠르게 확인([DynamicPollPolicy]) |
 * | [STANDBY] | 30초 | 저전력 대기. 폴링은 **계속** 하므로 외부에서 `wake`·`resume`을 받을 수 있다 |
 *
 * [pollIntervalMillis]는 각 모드의 **기준(유휴) 간격**이다. 활성 모드의 실제 간격은 유예 창·실행 중
 * 여부에 따라 [DynamicPollPolicy]가 0.75초와 7초 사이에서 고른다.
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
    /** `GET /next` 확인 간격의 기준값(ms) — 활성은 유휴 간격, 대기는 30초. */
    val pollIntervalMillis: Long,
) {
    ACTIVE("active", "활성", DynamicPollPolicy.IDLE_INTERVAL_MILLIS),
    STANDBY("standby", "저전력 대기", DynamicPollPolicy.STANDBY_INTERVAL_MILLIS),
    ;

    val standby: Boolean get() = this == STANDBY

    /** 화면·알림용 한 줄. 예: `활성(0.75~7초 폴링)` */
    val intervalLabel: String
        get() = when (this) {
            ACTIVE -> "활성(0.75~7초 폴링)"
            STANDBY -> "저전력 대기(30초 폴링)"
        }

    /** 짧은 이름 — 상태 칩용. 예: `활성(0.75~7초)` / `절전(30초)` */
    val chipLabel: String
        get() = when (this) {
            ACTIVE -> "활성(0.75~7초)"
            STANDBY -> "절전(30초)"
        }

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

package com.kkabi.remoteweb.torrent

/**
 * 원격 토렌트 정책 상한값을 한 곳에 모은다(설계 `AI/DESIGN-torrent.md` §5.4·§6.5).
 *
 * 확정된 기본 정책(2026-12-18 까비 검수):
 * - 시딩(업로드) 기본 끔 + 업로드 속도 상한 16 KiB/s
 * - Wi‑Fi 전용 기본 ON
 * - 동시 활성 3개 · 전체 10개 · 총 8GiB · 작업당 4GiB · 최소 여유 1GiB
 * - 서비스 재시작 시 자동 재개 없음(`interrupted` → 사용자가 `torrent_resume`)
 */
object TorrentLimits {

    /** 동시에 실제로 데이터를 주고받는 작업(metadata·downloading) 상한. */
    const val MAX_ACTIVE_TASKS = 3

    /** 완료·일시정지를 포함한 전체 작업 수 상한. */
    const val MAX_TASKS = 10

    /** 앱 저장소 안 토렌트 총 크기(진행+완료) 상한. */
    const val TOTAL_LIMIT_BYTES = 8L * 1024 * 1024 * 1024

    /** 작업 하나의 최대 크기(메타데이터 도착 시 확인). */
    const val PER_TASK_MAX_BYTES = 4L * 1024 * 1024 * 1024

    /** 저장소 최소 여유 공간 — 이보다 적으면 추가 거부·활성 작업 자동 일시정지. */
    const val MIN_FREE_BYTES = 1L * 1024 * 1024 * 1024

    /** 메타데이터 크기 × 1.10 + 현재 예약분 ≤ 여유 공간. */
    const val FREE_SPACE_MARGIN = 1.10

    /** 세션 전역 업로드(시딩) 속도 상한 — 피어 교환 최소치. */
    const val UPLOAD_LIMIT_BPS = 16 * 1024

    /** HTTPS `.torrent` 파일 다운로드 크기 상한(2MiB). */
    const val MAX_TORRENT_FILE_BYTES = 2 * 1024 * 1024

    /** 마그넷 URI 길이 상한(문자). Worker `MAX_MAGNET_URI_LENGTH`와 같다. */
    const val MAX_MAGNET_URI_LENGTH = 4_096

    /** HTTPS `.torrent` URL 길이 상한(문자). Worker `MAX_TORRENT_URL_LENGTH`와 같다. */
    const val MAX_TORRENT_URL_LENGTH = 2_048

    /** 표시용 이름 상한(문자). Worker `MAX_TORRENT_NAME_LENGTH`와 같다. */
    const val MAX_NAME_LENGTH = 120

    /** `.torrent` URL 리다이렉트 최대 횟수(https만). */
    const val MAX_REDIRECTS = 3

    /** 토렌트 전용 `PARTIAL_WAKE_LOCK` 타임아웃(활성 중 1초 tick에서 갱신). */
    const val WAKE_LOCK_TIMEOUT_MILLIS = 10 * 60 * 1000L

    /** 토렌트 명령 1건의 실행 제한 시간. */
    const val COMMAND_TIMEOUT_MILLIS = 15_000L

    /** Wi‑Fi에서만 받기 기본값. */
    const val WIFI_ONLY_DEFAULT = true

    /** 시딩(업로드) 허용 기본값 — 기본 끔. */
    const val SEEDING_ENABLED_DEFAULT = false
}

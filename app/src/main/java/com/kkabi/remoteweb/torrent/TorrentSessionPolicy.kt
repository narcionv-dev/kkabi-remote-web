package com.kkabi.remoteweb.torrent

/**
 * libtorrent 세션 설정값(순수 Kotlin, 설계 §6.5·§8). `LibtorrentEngine`이 이 값을
 * `SettingsPack`에 그대로 적용한다. Android·libtorrent 타입 없이 단위 테스트로 확인한다.
 *
 * - 시딩(업로드) 기본 끔: 업로드 상한 16 KiB/s, 완료되면 자동 일시정지(시딩하지 않음)
 * - UPnP·NAT‑PMP·LSD 비활성: 공유기 포트 개방·근거리 노출 없음(아웃바운드 + DHT로 충분)
 * - 리슨 포트는 임시 포트(0)로 최소화
 * - 받은 파일은 앱이 열거나 실행하지 않는다([opensDownloadedFiles] = false)
 */
data class TorrentSessionPolicy(
    val uploadLimitBps: Int,
    val downloadLimitBps: Int,
    val upnpEnabled: Boolean,
    val natpmpEnabled: Boolean,
    val lsdEnabled: Boolean,
    val dhtEnabled: Boolean,
    val seedingOnFinish: Boolean,
    val listenInterfaces: String,
    val activeDownloads: Int,
    val opensDownloadedFiles: Boolean,
) {
    companion object {
        val DEFAULT = TorrentSessionPolicy(
            uploadLimitBps = TorrentLimits.UPLOAD_LIMIT_BPS,
            downloadLimitBps = 0,
            upnpEnabled = false,
            natpmpEnabled = false,
            lsdEnabled = false,
            dhtEnabled = true,
            seedingOnFinish = TorrentLimits.SEEDING_ENABLED_DEFAULT,
            listenInterfaces = "0.0.0.0:0",
            activeDownloads = TorrentLimits.MAX_ACTIVE_TASKS,
            opensDownloadedFiles = false,
        )
    }
}

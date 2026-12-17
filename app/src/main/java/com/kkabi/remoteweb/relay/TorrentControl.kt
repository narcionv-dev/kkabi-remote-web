package com.kkabi.remoteweb.relay

/**
 * 토렌트 명령 5종(`torrent_add`·`torrent_status`·`torrent_pause`·`torrent_resume`·`torrent_remove`)을
 * 실행하는 창구. [DeviceControl]과 같은 자리이며, [WebCommandRunner]가 libtorrent를 직접 모르게 한다.
 *
 * 구현은 PR B(`v0.5.0`)의 `TorrentManager`가 `RemoteService` 소유로 맡고,
 * 단위 테스트는 `FakeTorrentControl`이 대신한다.
 *
 * 콜백 규칙: 각 메서드는 **정확히 한 번** [callback]을 부른다(엔진 스레드 → 메인 핸들러로 되돌림).
 * 결과 데이터에는 원본 마그넷·트래커·passkey·파일 이름(알림 외)을 넣지 않는다 —
 * 넣어도 되는 값은 `TorrentPolicy`/`TorrentSnapshot.toStatusMap()`이 만든 안전한 맵뿐이다.
 */
interface TorrentControl {
    fun add(uri: String, name: String?, callback: (CommandOutcome) -> Unit)

    fun status(id: String?, callback: (CommandOutcome) -> Unit)

    fun pause(id: String, callback: (CommandOutcome) -> Unit)

    fun resume(id: String, callback: (CommandOutcome) -> Unit)

    fun remove(id: String, deleteFiles: Boolean, callback: (CommandOutcome) -> Unit)
}

package com.kkabi.remoteweb.relay

/**
 * 단위 테스트용 [TorrentControl] 대역.
 *
 * PR B의 `TorrentManagerTest`와 PR A의 디스패치 확인에서 [TorrentControl]에 넘어온 인자와
 * 응답 방식을 그대로 흉내 낸다. 기본은 즉시 성공 응답이고, [nextReply]로 실패·지연을 흉내 낼 수 있다.
 */
class FakeTorrentControl : TorrentControl {

    data class AddCall(val uri: String, val name: String?)
    data class IdCall(val id: String, val deleteFiles: Boolean? = null)

    val calls = mutableListOf<String>()
    val addCalls = mutableListOf<AddCall>()
    val statusCalls = mutableListOf<String?>()
    val pauseCalls = mutableListOf<String>()
    val resumeCalls = mutableListOf<String>()
    val removeCalls = mutableListOf<IdCall>()

    /** 비워 두면 즉시 `Success(emptyMap())`, 넣어 두면 하나씩 꺼내 응답한다. `null`이면 응답하지 않는다(타임아웃 모의). */
    val replies = ArrayDeque<CommandOutcome?>()

    private fun reply(): CommandOutcome? = if (replies.isEmpty()) CommandOutcome.Success(emptyMap()) else replies.removeFirst()

    override fun add(uri: String, name: String?, callback: (CommandOutcome) -> Unit) {
        calls += "add"
        addCalls += AddCall(uri, name)
        reply()?.let(callback)
    }

    override fun status(id: String?, callback: (CommandOutcome) -> Unit) {
        calls += "status"
        statusCalls += id
        reply()?.let(callback)
    }

    override fun pause(id: String, callback: (CommandOutcome) -> Unit) {
        calls += "pause"
        pauseCalls += id
        reply()?.let(callback)
    }

    override fun resume(id: String, callback: (CommandOutcome) -> Unit) {
        calls += "resume"
        resumeCalls += id
        reply()?.let(callback)
    }

    override fun remove(id: String, deleteFiles: Boolean, callback: (CommandOutcome) -> Unit) {
        calls += "remove"
        removeCalls += IdCall(id, deleteFiles)
        reply()?.let(callback)
    }
}

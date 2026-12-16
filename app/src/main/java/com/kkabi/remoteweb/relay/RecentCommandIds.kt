package com.kkabi.remoteweb.relay

/**
 * 최근 처리한 명령 id 기억(1회 실행 보장).
 *
 * Worker는 KV라 원자적 pop을 보장하지 못하고(README "중복 실행 방지" 참고), 같은 명령이
 * 두 번 내려올 수 있다. 그래서 앱이 마지막 [capacity]개의 id를 기억해 두 번째부터 실행하지 않는다.
 * 오래된 id는 자동으로 밀려나므로 메모리는 상한 안에서만 쓴다.
 */
class RecentCommandIds(private val capacity: Int = DEFAULT_CAPACITY) {

    private val seen = object : LinkedHashSet<String>() {}

    /** 처음 보는 id면 기억하고 `true`, 이미 본 id면 `false`. */
    @Synchronized
    fun firstSight(id: String): Boolean {
        if (!seen.add(id)) return false
        while (seen.size > capacity) {
            val oldest = seen.firstOrNull() ?: break
            seen.remove(oldest)
        }
        return true
    }

    @Synchronized
    fun contains(id: String): Boolean = seen.contains(id)

    @Synchronized
    fun size(): Int = seen.size

    @Synchronized
    fun clear() = seen.clear()

    companion object {
        const val DEFAULT_CAPACITY = 200
    }
}

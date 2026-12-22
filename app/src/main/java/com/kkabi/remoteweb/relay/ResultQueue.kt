package com.kkabi.remoteweb.relay

import android.content.Context

/**
 * 결과 전송 실패 대비 로컬 대기열(v0.7.1 P1 — 순수 Kotlin).
 *
 * `POST /result`가 일시적 네트워크 오류로 실패해도 결과를 버리지 않고 여기에 쌓아 두었다가,
 * 연결이 돌아오면 먼저 쓴 순서(FIFO)로 다시 보내고 성공한 것만 지운다.
 *
 * ## 상한과 보안
 * - 개수 상한 [MAX_ENTRIES]=200, 전체 크기 상한 [MAX_TOTAL_CHARS], 항목 크기 상한 [MAX_ENTRY_CHARS].
 *   넘치면 가장 오래된 항목부터 버려 **메모리·저장소가 무한히 늘지 않는다**.
 * - 항목이 너무 크면(예: 스크린샷 base64) `data`를 비우고 `ok`·`error`·식별자만 남긴 요약을 보관한다.
 * - 결과 본문에는 토큰·Authorization·Bearer·Cookie 를 넣지 않는다(앱의 결과 계약이 원래 담지 않는다).
 *   여기서는 로그도 남기지 않는다.
 * - 저장은 [ResultQueueStore]를 통한다. Android에서는 SharedPreferences(앱 전용), 테스트에서는 메모리.
 */
interface ResultQueueStore {
    fun load(): List<String>
    fun save(entries: List<String>)

    /** 저장하지 않는 기본 구현(메모리만). */
    object Memory : ResultQueueStore {
        override fun load(): List<String> = emptyList()
        override fun save(entries: List<String>) = Unit
    }
}

class ResultQueue(
    private val store: ResultQueueStore = ResultQueueStore.Memory,
    private val maxEntries: Int = MAX_ENTRIES,
    private val maxTotalChars: Int = MAX_TOTAL_CHARS,
    private val maxEntryChars: Int = MAX_ENTRY_CHARS,
) {

    private val entries = ArrayDeque<String>()
    private var totalChars = 0

    init {
        for (raw in store.load()) {
            if (raw.isBlank()) continue
            entries.addLast(raw)
            totalChars += raw.length
        }
        trim()
    }

    /** 실패한 결과 본문을 대기열 끝에 넣는다. 크면 요약으로 줄인다. */
    @Synchronized
    fun enqueue(body: String): Boolean {
        val stored = if (body.length > maxEntryChars) compact(body) else body
        if (stored.length > maxEntryChars) return false
        entries.addLast(stored)
        totalChars += stored.length
        trim()
        persist()
        return true
    }

    @Synchronized
    fun peek(): String? = entries.firstOrNull()

    /** 맨 앞 항목을 지운다(전송 성공·재시도 불가 폐기). */
    @Synchronized
    fun removeFirst(): Boolean {
        val removed = entries.removeFirstOrNull() ?: return false
        totalChars = (totalChars - removed.length).coerceAtLeast(0)
        persist()
        return true
    }

    @Synchronized
    fun size(): Int = entries.size

    @Synchronized
    fun isEmpty(): Boolean = entries.isEmpty()

    @Synchronized
    fun snapshot(): List<String> = entries.toList()

    @Synchronized
    fun totalChars(): Int = totalChars

    @Synchronized
    fun clear() {
        entries.clear()
        totalChars = 0
        persist()
    }

    private fun trim() {
        while (entries.size > maxEntries) {
            val removed = entries.removeFirst()
            totalChars = (totalChars - removed.length).coerceAtLeast(0)
        }
        while (totalChars > maxTotalChars && entries.isNotEmpty()) {
            val removed = entries.removeFirst()
            totalChars = (totalChars - removed.length).coerceAtLeast(0)
        }
    }

    private fun persist() {
        runCatching { store.save(entries.toList()) }
    }

    /** 너무 큰 본문 — `data`를 비우고 결과의 ok·error·id만 남긴다. */
    private fun compact(body: String): String {
        val parsed = Json.parseOrNull(body) as? Map<*, *>
        if (parsed != null) {
            val copy = LinkedHashMap<String, Any?>()
            for ((key, value) in parsed) copy[key.toString()] = value
            copy["data"] = null
            if (copy["error"] == null) copy["error"] = "결과 본문이 커서 대기열에는 요약만 보관했습니다"
            copy["truncated"] = true
            return Json.stringify(copy)
        }
        return Json.stringify(
            linkedMapOf(
                "ok" to false,
                "data" to null,
                "error" to "결과 본문이 커서 대기열에는 요약만 보관했습니다",
                "truncated" to true,
            ),
        )
    }

    companion object {
        const val MAX_ENTRIES = 200
        const val MAX_ENTRY_CHARS = 1_000_000
        const val MAX_TOTAL_CHARS = 2_000_000
    }
}

/** Android SharedPreferences 기반 저장소(앱 전용, `result_queue`). 비밀값을 따로 쓰지 않는다. */
class SharedPrefsResultQueueStore(context: Context) : ResultQueueStore {

    private val prefs = context.applicationContext.getSharedPreferences(PREFS, Context.MODE_PRIVATE)

    override fun load(): List<String> {
        val raw = prefs.getString(KEY, null) ?: return emptyList()
        val parsed = Json.parseOrNull(raw) as? List<*> ?: return emptyList()
        return parsed.filterIsInstance<String>()
    }

    override fun save(entries: List<String>) {
        prefs.edit().putString(KEY, Json.stringify(entries)).apply()
    }

    private companion object {
        const val PREFS = "result_queue"
        const val KEY = "entries"
    }
}

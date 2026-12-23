package com.kkabi.remoteweb.state

import com.kkabi.remoteweb.relay.CommandName
import java.time.Instant
import java.time.ZoneId
import java.time.format.DateTimeFormatter

/** 최근 명령 타임라인의 결과 상태 — 화면에는 이 고정 문구만 나간다. */
enum class RecentCommandStatus(val label: String) {
    RUNNING("실행 중"),
    SUCCESS("성공"),
    FAILED("실패"),
    REPORT_FAILED("보고 실패"),
    QUEUED("전송 대기"),
}

/** 최근 명령 한 줄. [commandLabel]은 [CommandName.label]에서만 나온다(원격 payload 미포함). */
data class RecentCommandItem(
    val atMillis: Long,
    val commandLabel: String,
    val status: RecentCommandStatus,
) {
    /** 예: `14:32:05 · 상태 확인 · 성공` */
    fun format(zone: ZoneId = ZoneId.systemDefault()): String {
        val time = Instant.ofEpochMilli(atMillis).atZone(zone).toLocalTime().format(TIME_FORMAT)
        return "$time · $commandLabel · ${status.label}"
    }

    private companion object {
        val TIME_FORMAT: DateTimeFormatter = DateTimeFormatter.ofPattern("HH:mm:ss")
    }
}

/**
 * v0.8.2 — `detailsPanel` 안의 **최근 명령 최대 5줄** 미니 타임라인(순수 Kotlin).
 *
 * [RingLog] 항목에서 **명령 이름과 결과 상태만** 골라 낸다. RingLog의 detail 문자열(원격 인자·오류
 * 사유·id 등이 섞일 수 있다)은 화면에 그대로 쓰지 않는다 — 명령 이름은 [CommandName] 허용 목록의
 * 라벨로만 바꾸고, 모르는 이름은 `명령`으로 뭉갠다. 그래서 토큰·URL 인자 같은 민감 payload는
 * 이 타임라인으로 나갈 길이 없다.
 *
 * 흐름: `COMMAND_PICKUP`(실행 중) → `RESULT_SUCCESS`(ok 값에 따라 성공/실패) ·
 * `RESULT_FAILED`(보고 실패) · `RESULT_QUEUED`(전송 대기).
 */
object RecentCommandTimeline {

    const val MAX_LINES = 5

    private const val UNKNOWN_COMMAND = "명령"

    /** 최신 → 오래된 순, 최대 [limit]줄. */
    fun build(
        entries: List<RingLogEntry>,
        limit: Int = MAX_LINES,
    ): List<RecentCommandItem> {
        val timeline = mutableListOf<RecentCommandItem>()
        // 같은 명령의 결과를 붙일 수 있게, 아직 끝나지 않은(실행 중·전송 대기) 항목의 위치를 FIFO로 기억한다.
        val pendingByWire = HashMap<String, ArrayDeque<Int>>()

        for (entry in entries) {
            when (entry.kind) {
                RingLogKind.COMMAND_PICKUP -> {
                    val wire = firstToken(entry.detail)
                    timeline += RecentCommandItem(
                        atMillis = entry.at,
                        commandLabel = labelOf(wire),
                        status = RecentCommandStatus.RUNNING,
                    )
                    pendingByWire.getOrPut(wire) { ArrayDeque() }.addLast(timeline.lastIndex)
                }

                RingLogKind.RESULT_SUCCESS -> {
                    val wire = firstToken(entry.detail)
                    val ok = parseOk(entry.detail)
                    val status = when (ok) {
                        true -> RecentCommandStatus.SUCCESS
                        false -> RecentCommandStatus.FAILED
                        else -> RecentCommandStatus.SUCCESS
                    }
                    finish(timeline, pendingByWire, wire, entry.at, status)
                }

                RingLogKind.RESULT_FAILED -> {
                    val wire = firstToken(entry.detail)
                    finish(timeline, pendingByWire, wire, entry.at, RecentCommandStatus.REPORT_FAILED)
                }

                RingLogKind.RESULT_QUEUED -> {
                    val wire = firstToken(entry.detail)
                    finish(timeline, pendingByWire, wire, entry.at, RecentCommandStatus.QUEUED)
                }

                else -> Unit
            }
        }
        return timeline.asReversed().take(limit.coerceAtLeast(0))
    }

    /** 여러 줄 문자열. 기록이 없으면 `최근 명령 없음`. */
    fun text(
        entries: List<RingLogEntry>,
        zone: ZoneId = ZoneId.systemDefault(),
        limit: Int = MAX_LINES,
    ): String {
        val items = build(entries, limit)
        if (items.isEmpty()) return EMPTY_TEXT
        return items.joinToString("\n") { it.format(zone) }
    }

    const val EMPTY_TEXT = "최근 명령 없음"

    private fun finish(
        timeline: MutableList<RecentCommandItem>,
        pendingByWire: MutableMap<String, ArrayDeque<Int>>,
        wire: String,
        atMillis: Long,
        status: RecentCommandStatus,
    ) {
        val index = pendingByWire[wire]?.removeFirstOrNull()
        if (index != null && index in timeline.indices) {
            timeline[index] = timeline[index].copy(status = status)
            return
        }
        // 실행 중 항목이 링버퍼에서 밀려났거나 결과만 남은 경우 — 결과 한 줄을 새로 남긴다.
        timeline += RecentCommandItem(
            atMillis = atMillis,
            commandLabel = labelOf(wire),
            status = status,
        )
    }

    /** detail의 첫 토큰(`state id=…` → `state`, `state: reason` → `state`). */
    private fun firstToken(detail: String): String =
        detail.trim().substringBefore(' ').substringBefore(':').trim().lowercase()

    private fun labelOf(wire: String): String = CommandName.fromWire(wire)?.label ?: UNKNOWN_COMMAND

    /** `state ok=true http=200` → true / `ok=?` → null. */
    private fun parseOk(detail: String): Boolean? {
        val token = detail.split(' ').firstOrNull { it.startsWith("ok=") } ?: return null
        return when (token.removePrefix("ok=").trim().lowercase()) {
            "true" -> true
            "false" -> false
            else -> null
        }
    }
}

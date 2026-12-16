package com.kkabi.remoteweb.relay

import com.kkabi.remoteweb.state.UrlCheck
import com.kkabi.remoteweb.state.UrlValidator
import kotlin.contracts.contract

/** 중계로 받는 명령 5종. Worker의 허용 목록(`worker/src/commands.ts`)과 같아야 한다. */
enum class CommandName(val wire: String) {
    OPEN("open"),
    CLICK("click"),
    EVAL("eval"),
    STATE("state"),
    SCREENSHOT("screenshot"),
    ;

    val label: String
        get() = when (this) {
            OPEN -> "페이지 열기"
            CLICK -> "클릭"
            EVAL -> "스크립트 실행"
            STATE -> "상태 확인"
            SCREENSHOT -> "화면 캡처"
        }

    companion object {
        fun fromWire(raw: String?): CommandName? {
            val value = raw?.trim()?.lowercase() ?: return null
            return entries.firstOrNull { it.wire == value }
        }
    }
}

/** 앱이 실행할 명령 1건. `args`는 명령별 인자(url·selector·x·y·js). */
data class RelayCommand(
    val id: String,
    val cmd: CommandName,
    val args: Map<String, Any?> = emptyMap(),
    val at: Long = 0L,
) {
    val url: String? get() = args.str("url")?.trim()?.takeIf { it.isNotEmpty() }
    val selector: String? get() = args.str("selector")?.trim()?.takeIf { it.isNotEmpty() }
    val js: String? get() = args.str("js")
    val x: Int? get() = args.num("x")?.toInt()
    val y: Int? get() = args.num("y")?.toInt()
    val hasPoint: Boolean get() = x != null && y != null
}

sealed class CommandParse {
    /** 실행할 명령이 있다. */
    data class Ok(val command: RelayCommand) : CommandParse()

    /** 대기 명령 없음(204·빈 본문·`{"command":null}`). */
    data object Empty : CommandParse()

    /** 형식이 틀렸다. [id]가 있으면 그 id로 실패 결과를 돌려보낼 수 있다. */
    data class Bad(val reason: String, val id: String? = null) : CommandParse()
}

/**
 * `GET /next` 응답 파싱과 앱 쪽 2차 검증.
 *
 * Worker가 이미 한 번 검증하지만, 앱은 Worker 응답을 신뢰하지 않고 한 번 더 본다
 * (중계 주소는 사용자가 바꿀 수 있고, 잘못된 명령은 WebView를 이상한 상태로 몰고 갈 수 있다).
 */
object CommandParser {

    const val MAX_ID_LENGTH = 64
    const val MAX_SELECTOR_LENGTH = 2_000
    private val ID_PATTERN = Regex("^[A-Za-z0-9_-]{1,$MAX_ID_LENGTH}$")

    @OptIn(kotlin.contracts.ExperimentalContracts::class)
    fun isValidId(id: String?): Boolean {
        contract { returns() implies (id != null) }
        return id != null && ID_PATTERN.matches(id)
    }

    /** `{"command": {...}}`(Worker 응답) 또는 명령 객체 자체를 받는다. */
    fun parseEnvelope(body: String?): CommandParse {
        val text = body?.trim().orEmpty()
        if (text.isEmpty()) return CommandParse.Empty

        val root = try {
            Json.parse(text)
        } catch (e: JsonParseException) {
            return CommandParse.Bad("응답이 JSON이 아닙니다")
        }
        if (root !is Map<*, *>) return CommandParse.Bad("응답이 객체가 아닙니다")

        val map = root.entries.associate { it.key.toString() to it.value }
        if (!map.containsKey("command")) {
            // 명령 객체를 그대로 준 경우도 받아 준다.
            return if (map.containsKey("cmd")) parseCommand(map) else CommandParse.Empty
        }
        val command = map["command"] ?: return CommandParse.Empty
        if (command !is Map<*, *>) return CommandParse.Bad("command가 객체가 아닙니다")
        return parseCommand(command.entries.associate { it.key.toString() to it.value })
    }

    fun parseCommand(map: Map<String, Any?>): CommandParse {
        val rawId = map.str("id")
        if (!isValidId(rawId)) return CommandParse.Bad("id가 올바르지 않습니다", rawId)

        val cmd = CommandName.fromWire(map.str("cmd"))
            ?: return CommandParse.Bad("허용되지 않은 명령입니다: ${map.str("cmd") ?: "없음"}", rawId)

        val rawArgs = map["args"]
        val args: Map<String, Any?> = when (rawArgs) {
            null -> emptyMap()
            is Map<*, *> -> rawArgs.entries.associate { it.key.toString() to it.value }
            else -> return CommandParse.Bad("args가 객체가 아닙니다", rawId)
        }
        val at = (map["at"] as? Number)?.toLong() ?: 0L

        val command = RelayCommand(id = rawId, cmd = cmd, args = args, at = at)
        val invalid = validate(command)
        if (invalid != null) return CommandParse.Bad(invalid, rawId)
        return CommandParse.Ok(command)
    }

    /** 실행 전 마지막 검사. 문제가 있으면 이유를, 없으면 null. */
    fun validate(command: RelayCommand): String? = when (command.cmd) {
        CommandName.OPEN -> {
            val url = command.url
            when {
                url == null -> "open에는 url이 필요합니다"
                else -> when (val checked = UrlValidator.check(url)) {
                    is UrlCheck.Invalid -> "open url 거부: ${checked.reason}"
                    is UrlCheck.Valid -> null
                }
            }
        }
        CommandName.CLICK -> {
            val selectorTooLong = (command.selector?.length ?: 0) > MAX_SELECTOR_LENGTH
            when {
                selectorTooLong -> "selector가 너무 깁니다"
                command.selector != null -> null
                command.hasPoint -> {
                    val x = command.x ?: 0
                    val y = command.y ?: 0
                    if (x < 0 || y < 0) "좌표가 음수입니다" else null
                }
                else -> "click에는 selector 또는 x·y가 필요합니다"
            }
        }
        CommandName.EVAL -> if (command.js.isNullOrBlank()) "eval에는 js가 필요합니다" else null
        CommandName.STATE, CommandName.SCREENSHOT -> null
    }
}

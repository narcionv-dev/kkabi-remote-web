package com.kkabi.remoteweb.relay

import com.kkabi.remoteweb.state.UrlCheck
import com.kkabi.remoteweb.state.UrlValidator
import com.kkabi.remoteweb.torrent.TorrentPolicy
import kotlin.contracts.contract

/**
 * 중계로 받는 명령. Worker의 허용 목록(`worker/src/commands.ts`)과 같아야 한다.
 *
 * 웹 조작: `open`·`click`·`tap_selector`·`type`·`scroll`·`eval`·`state`·`screenshot`
 * 기기 제어(v0.4.0): `sleep`·`wake`·`standby`·`resume`
 * 기기 제어(v0.7.0): `oled`(OLED BLACK_OVERLAY 토글)
 * 속도·KV 절약(v0.6.0): `batch`(여러 스텝 묶음 실행)·`light_mode`(이미지 로딩 차단)
 * 원격 토렌트(v0.5.0 PR A — 계약·검증, 실행은 PR B): `torrent_add`·`torrent_status`·
 * `torrent_pause`·`torrent_resume`·`torrent_remove`
 * 원격 파일 업로드(v0.8.0): `upload_file` — 같은 동작의 별칭 `set_file_input`
 */
enum class CommandName(val wire: String) {
    OPEN("open"),
    CLICK("click"),
    TAP_SELECTOR("tap_selector"),
    TYPE("type"),
    SCROLL("scroll"),
    EVAL("eval"),
    STATE("state"),
    SCREENSHOT("screenshot"),
    SLEEP("sleep"),
    WAKE("wake"),
    STANDBY("standby"),
    RESUME("resume"),
    OLED("oled"),
    BATCH("batch"),
    LIGHT_MODE("light_mode"),
    TORRENT_ADD("torrent_add"),
    TORRENT_STATUS("torrent_status"),
    TORRENT_PAUSE("torrent_pause"),
    TORRENT_RESUME("torrent_resume"),
    TORRENT_REMOVE("torrent_remove"),
    UPLOAD_FILE("upload_file"),
    SET_FILE_INPUT("set_file_input"),
    ;

    val label: String
        get() = when (this) {
            OPEN -> "페이지 열기"
            CLICK -> "클릭"
            TAP_SELECTOR -> "요소 탭"
            TYPE -> "글자 입력"
            SCROLL -> "스크롤"
            EVAL -> "스크립트 실행"
            STATE -> "상태 확인"
            SCREENSHOT -> "화면 캡처"
            SLEEP -> "화면 덮기(슬립)"
            WAKE -> "깨우기"
            STANDBY -> "저전력 대기"
            RESUME -> "활성 복귀"
            OLED -> "BLACK_OVERLAY"
            BATCH -> "배치 실행"
            LIGHT_MODE -> "경량 모드"
            TORRENT_ADD -> "토렌트 추가"
            TORRENT_STATUS -> "토렌트 상태"
            TORRENT_PAUSE -> "토렌트 일시정지"
            TORRENT_RESUME -> "토렌트 재개"
            TORRENT_REMOVE -> "토렌트 제거"
            UPLOAD_FILE, SET_FILE_INPUT -> "원격 파일 업로드"
        }

    /** 화면·WebView가 필요 없는 명령인가(서비스 상태만 바꾸는 전원 제어). */
    val isDeviceCommand: Boolean
        get() = this == SLEEP || this == WAKE || this == STANDBY || this == RESUME || this == OLED

    /** [TorrentControl]로 넘기는 원격 토렌트 명령인가. */
    val isTorrentCommand: Boolean
        get() = this == TORRENT_ADD || this == TORRENT_STATUS || this == TORRENT_PAUSE ||
            this == TORRENT_RESUME || this == TORRENT_REMOVE

    /** 원격 파일 업로드 명령인가(`upload_file`·별칭 `set_file_input`). */
    val isUploadFileCommand: Boolean
        get() = this == UPLOAD_FILE || this == SET_FILE_INPUT

    companion object {
        fun fromWire(raw: String?): CommandName? {
            val value = raw?.trim()?.lowercase() ?: return null
            return entries.firstOrNull { it.wire == value }
        }
    }
}

/** 앱이 실행할 명령 1건. `args`는 명령별 인자(url·selector·x·y·js·text 등). */
data class RelayCommand(
    val id: String,
    val cmd: CommandName,
    val args: Map<String, Any?> = emptyMap(),
    val at: Long = 0L,
    /** Worker가 `/next` 응답에 실어 보낸 선택 타임라인(v0.7.0 PR B #11). 없으면 0. */
    val issuedAt: Long = 0L,
    val pickedUpAt: Long = 0L,
    val expiresAtMillis: Long = 0L,
    /** 전달 시도 횟수(1~100, 정보용). 없으면 0. */
    val attempt: Int = 0,
) {
    val url: String? get() = args.str("url")?.trim()?.takeIf { it.isNotEmpty() }
    val selector: String? get() = args.str("selector")?.trim()?.takeIf { it.isNotEmpty() }
    val js: String? get() = args.str("js")

    /** `type`으로 넣을 글자. 없으면 `null`, 빈 문자열은 "칩 비우기"로 유효하다. */
    val text: String? get() = args["text"] as? String
    val clearFirst: Boolean get() = args.bool("clear") ?: true
    val submit: Boolean get() = args.bool("submit") ?: false
    val scrollBehavior: String? get() = args.str("behavior")

    /** `sleep`의 대기 전환 여부(기본 true — 저전력 폴링으로 내려가도 `wake`는 받는다). */
    val standby: Boolean get() = args.bool("standby") ?: true

    /** `oled`의 BLACK_OVERLAY 켜기 여부 — 인자가 없으면 켠다(`enabled` 기본 true). */
    val oledEnabled: Boolean get() = args.bool("enabled") ?: true

    /**
     * 명령 만료 시각(epoch ms). Worker가 `/next` 명령 객체 최상위에 `expiresAt`을 보내면 그 시각이 지난
     * 명령은 실행하지 않고 `EXPIRED`로 보고한다. `args.expiresAt`도 받아 준다. 없으면 `null`(만료 없음).
     */
    val expiresAt: Long? get() = expiresAtMillis.takeIf { it > 0L }
        ?: args.num("expiresAt")?.takeIf { it.isFinite() && it > 0.0 }?.toLong()

    /** `click`의 좌표계(`CSS`/`WEBVIEW`/`SCREEN`) — 없으면 `WEBVIEW`(기존 동작). */
    val coordinateSpace: String? get() = args.str("coordinateSpace")?.trim()?.uppercase()?.takeIf { it.isNotEmpty() }

    /** `light_mode`의 켤지 여부. 검증에서 불리언 필수로 확인한다. */
    val lightModeEnabled: Boolean get() = args.bool("enabled") ?: false

    /** `batch`의 오류 시 중단 여부(기본 true). */
    val batchStopOnError: Boolean get() = args.bool("stopOnError") ?: BatchPolicy.DEFAULT_STOP_ON_ERROR

    /** `torrent_add`의 원본 URI(마그넷 또는 HTTPS `.torrent` URL). 로그·저장에 절대 남기지 않는다. */
    val torrentUri: String? get() = args.str("uri")

    /** `torrent_add`의 표시용 이름(정제 후). */
    val torrentName: String? get() = args.str("name")?.let { TorrentPolicy.sanitizeDisplayName(it) }

    /** 토렌트 작업 id(12자리 소문자 16진수). */
    val torrentId: String? get() = args.str("id")

    /** `torrent_remove`의 파일 삭제 여부(기본 false — 파일 보존). */
    val torrentDeleteFiles: Boolean get() = args.bool("deleteFiles") ?: false

    /** `upload_file`의 Worker 임시 파일 id(32자리 소문자 16진수). */
    val uploadFileId: String? get() = args.str("file_id")?.trim()?.takeIf { it.isNotEmpty() }

    /** `upload_file`이 WebView에 건넬 파일 이름(정제 전 원본). */
    val uploadFilename: String? get() = args.str("filename")?.trim()?.takeIf { it.isNotEmpty() }

    /** `upload_file`의 정규화된 MIME(화이트리스트 통과 값). 허용 외면 null. */
    val uploadMime: String? get() = UploadFilePolicy.normalizeMime(args.str("mime"))

    /** `upload_file`의 파일 선택기 대기 상한(ms, `timeout_ms` 또는 `timeoutMs`, 기본 15초·최대 30초). */
    val uploadTimeoutMs: Long get() = UploadFilePolicy.resolveTimeoutMs(args)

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

        // v0.7.0 PR B #11 — /next 응답 명령 객체의 선택 필드(issuedAt·pickedUpAt·expiresAt·attempt).
        val issuedAt = (map["issuedAt"] as? Number)?.toLong() ?: 0L
        val pickedUpAt = (map["pickedUpAt"] as? Number)?.toLong() ?: 0L
        val rawExpiresAt = map["expiresAt"]
        if (rawExpiresAt != null) {
            val value = (rawExpiresAt as? Number)?.toDouble()
            if (value == null || value.isNaN() || value.isInfinite() || value <= 0.0) {
                return CommandParse.Bad("expiresAt은 양수(epoch ms)여야 합니다", rawId)
            }
        }
        val expiresAtMillis = (rawExpiresAt as? Number)?.toLong() ?: 0L
        val rawAttempt = map["attempt"]
        if (rawAttempt != null) {
            val value = (rawAttempt as? Number)?.toDouble()
            if (value == null || !value.isFinite() || value != value.toLong().toDouble() || value < 1.0 || value > 100.0) {
                return CommandParse.Bad("attempt는 1~100 사이의 정수여야 합니다", rawId)
            }
        }
        val attempt = (rawAttempt as? Number)?.toInt() ?: 0

        val command = RelayCommand(
            id = rawId,
            cmd = cmd,
            args = args,
            at = at,
            issuedAt = issuedAt,
            pickedUpAt = pickedUpAt,
            expiresAtMillis = expiresAtMillis,
            attempt = attempt,
        )
        val invalid = validate(command)
        if (invalid != null) return CommandParse.Bad(invalid, rawId)
        return CommandParse.Ok(command)
    }

    /** 실행 전 마지막 검사. 문제가 있으면 이유를, 없으면 null. */
    fun validate(command: RelayCommand): String? {
        val expires = command.args["expiresAt"]
        if (expires != null) {
            val value = (expires as? Number)?.toDouble()
            if (value == null || value.isNaN() || value.isInfinite() || value <= 0.0) {
                return "expiresAt은 양수(epoch ms)여야 합니다"
            }
        }
        return validateBody(command)
    }

    private fun validateBody(command: RelayCommand): String? = when (command.cmd) {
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
                command.selector != null -> validateCoordinateSpace(command)
                command.hasPoint -> {
                    val x = command.x ?: 0
                    val y = command.y ?: 0
                    when {
                        x < 0 || y < 0 -> "좌표가 음수입니다"
                        else -> validateCoordinateSpace(command)
                    }
                }
                else -> "click에는 selector 또는 x·y가 필요합니다"
            }
        }
        CommandName.TAP_SELECTOR -> {
            val selector = command.selector
            when {
                selector == null -> "tap_selector에는 selector가 필요합니다"
                selector.length > WebScripts.MAX_SELECTOR_LENGTH -> "selector가 너무 깁니다"
                else -> null
            }
        }
        CommandName.EVAL -> if (command.js.isNullOrBlank()) "eval에는 js가 필요합니다" else null
        CommandName.TYPE -> {
            val selector = command.selector
            when {
                selector == null -> "type에는 selector가 필요합니다"
                selector.length > WebScripts.MAX_SELECTOR_LENGTH -> "selector가 너무 깁니다"
                command.text == null -> "type에는 text가 필요합니다"
                (command.text ?: "").length > WebScripts.MAX_TEXT_LENGTH ->
                    "type의 text는 ${WebScripts.MAX_TEXT_LENGTH}자까지 넣을 수 있습니다"
                else -> null
            }
        }
        CommandName.SCROLL -> {
            val selector = command.selector
            when {
                (selector?.length ?: 0) > WebScripts.MAX_SELECTOR_LENGTH -> "selector가 너무 깁니다"
                selector != null -> null
                command.hasPoint -> {
                    val x = command.x ?: 0
                    val y = command.y ?: 0
                    if (x < 0 || y < 0) "좌표가 음수입니다" else null
                }
                else -> "scroll에는 selector 또는 x·y가 필요합니다"
            }
        }
        CommandName.STATE, CommandName.SCREENSHOT -> null
        CommandName.SLEEP, CommandName.WAKE, CommandName.STANDBY, CommandName.RESUME -> null
        CommandName.OLED ->
            if (command.args.containsKey("enabled") && command.args["enabled"] !is Boolean) {
                "oled의 enabled는 true/false여야 합니다"
            } else {
                null
            }
        CommandName.BATCH -> when (val parsed = BatchPolicy.parse(command)) {
            is BatchParse.Ok -> null
            is BatchParse.Invalid -> parsed.reason
        }
        CommandName.LIGHT_MODE ->
            if (command.args["enabled"] !is Boolean) {
                "light_mode의 enabled는 true/false여야 합니다"
            } else {
                null
            }
        CommandName.TORRENT_ADD -> validateTorrentAdd(command)
        CommandName.TORRENT_STATUS -> {
            if (command.args.containsKey("id") && !TorrentPolicy.isValidId(command.args["id"] as? String)) {
                "torrent_status의 id는 12자리 소문자 16진수여야 합니다"
            } else {
                null
            }
        }
        CommandName.TORRENT_PAUSE, CommandName.TORRENT_RESUME ->
            if (!TorrentPolicy.isValidId(command.torrentId)) {
                "${command.cmd.wire}에는 12자리 소문자 16진수 id가 필요합니다"
            } else {
                null
            }
        CommandName.TORRENT_REMOVE -> when {
            !TorrentPolicy.isValidId(command.torrentId) ->
                "torrent_remove에는 12자리 소문자 16진수 id가 필요합니다"
            command.args.containsKey("deleteFiles") && command.args["deleteFiles"] !is Boolean ->
                "torrent_remove의 deleteFiles는 true/false여야 합니다"
            else -> null
        }
        CommandName.UPLOAD_FILE, CommandName.SET_FILE_INPUT -> UploadFilePolicy.validateCommandArgs(command.args)
    }

    private fun validateCoordinateSpace(command: RelayCommand): String? {
        val raw = command.args["coordinateSpace"] ?: return null
        val text = raw as? String ?: return "coordinateSpace는 CSS/WEBVIEW/SCREEN 중 하나여야 합니다"
        return when (text.trim().uppercase()) {
            "CSS", "WEBVIEW", "SCREEN" -> null
            else -> "coordinateSpace는 CSS/WEBVIEW/SCREEN 중 하나여야 합니다"
        }
    }

    private fun validateTorrentAdd(command: RelayCommand): String? {
        val uri = command.torrentUri
        val check = TorrentPolicy.checkSource(uri)
        if (check is TorrentPolicy.SourceCheck.Invalid) return check.reason
        if (command.args.containsKey("name")) {
            val raw = command.args["name"]
            if (raw !is String) return "torrent_add의 name은 문자열이어야 합니다"
            if (!TorrentPolicy.isValidDisplayName(raw)) {
                return "torrent_add의 name은 1~${com.kkabi.remoteweb.torrent.TorrentLimits.MAX_NAME_LENGTH}자여야 합니다"
            }
        }
        return null
    }
}

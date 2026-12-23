package com.kkabi.remoteweb.relay

import com.kkabi.remoteweb.geometry.CoordinateMapper
import com.kkabi.remoteweb.geometry.Point2
import com.kkabi.remoteweb.geometry.ViewportInfo

/**
 * v0.8.3 — `upload_file` 파일 선택기 트리거를 **실제 터치**(`dispatchPointTap`)로 바꾸는 순수 로직(Android API 없음).
 *
 * v0.8.0~0.8.2는 JS `el.click()`으로 `<input type=file>`을 열었으나, Chromium WebView는 **user activation
 * 없는 스크립트 클릭**으로는 파일 선택기를 열지 않는다(실기기 2회 `시간 초과: 15000ms 안에 파일 선택기가
 * 열리지 않았습니다`). 그래서 `tap_selector`와 같은 경로 — 요소를 뷰포트 가운데로 스크롤한 CSS 좌표를
 * [CoordinateMapper]로 WebView px로 바꿔 `MotionEvent` DOWN/UP을 보낸다 — 를 쓴다.
 *
 * 이 파일은 두 가지를 담는다.
 *   1. [resolveTarget] — `WebScripts.fileChooserTapScript`가 돌려준 JS 결과(요소 좌표·뷰포트 메타데이터)를
 *      실제 터치 좌표(CSS → WEBVIEW → SCREEN)로 바꾸고, 실패(없음·숨김·비활성·가림·화면 밖)면 사유를 만든다.
 *   2. [Sequence] — 트리거 단계 순서를 강제한다: **장전(ARMED) → 대상·좌표 확인(RESOLVED) → 실제 터치
 *      (DISPATCHED) → 전달(DELIVERED)**. 장전 전에 터치하면 `onShowFileChooser`가 빈손으로 불려
 *      `onReceiveValue(null)`로 닫히고, 좌표 확인 전에 터치하면 엉뚱한 곳을 누르게 된다.
 */
object FileChooserTriggerPlan {

    /** `fileChooserTapScript`가 "화면에 보이는 파일 입력도 label도 없음"을 알리는 코드. 실행기는 이때만 JS 클릭 폴백을 쓴다. */
    const val CODE_NOT_VISIBLE = "not_visible"

    /** 실제로 누를 좌표 한 벌 — CSS·WebView·화면(SCREEN) px. */
    data class TapPoint(
        val cssX: Float,
        val cssY: Float,
        val web: Point2,
        val screen: Point2,
        val tag: String,
        val mode: String,
        val scrolled: Boolean,
    )

    sealed class Target {
        /** 터치로 누를 수 있는 좌표가 정해졌다. */
        data class Ready(val point: TapPoint) : Target()

        /** 트리거 불가 — [reason]은 그대로 명령 실패 사유로 쓴다. [code]는 JS 표준 reason(없으면 null). */
        data class Failed(val code: String?, val reason: String) : Target()
    }

    /**
     * `fileChooserTapScript` 결과를 실제 터치 좌표로 바꾼다.
     * `tap_selector`([WebScripts.tapSelectorScript])와 같은 규칙: 뷰포트 안인지(`isInsideWebView`) 확인하고
     * CSS → WEBVIEW([CoordinateMapper.cssToWebView]) → SCREEN([CoordinateMapper.webViewToScreen]) 순으로 바꾼다.
     */
    fun resolveTarget(
        parsed: Map<String, Any?>?,
        info: ViewportInfo,
        originX: Int = 0,
        originY: Int = 0,
    ): Target {
        if (parsed == null) return Target.Failed(null, "업로드 요소 좌표를 읽지 못했습니다")
        if (parsed["ok"] != true) {
            val code = parsed["code"]?.toString()?.takeIf { it.isNotBlank() }
            val reason = parsed["reason"]?.toString()?.takeIf { it.isNotBlank() } ?: "업로드 요소를 찾지 못했습니다"
            val coveredBy = parsed["coveredBy"]?.toString()?.takeIf { it.isNotBlank() }
            val detail = when {
                code == "obscured_by" && coveredBy != null -> "$reason (obscured_by: $coveredBy)"
                code != null -> "$reason ($code)"
                else -> reason
            }
            return Target.Failed(code, detail)
        }
        val cssXRaw = (parsed["x"] as? Number)?.toFloat()
        val cssYRaw = (parsed["y"] as? Number)?.toFloat()
        if (cssXRaw == null || cssYRaw == null || !cssXRaw.isFinite() || !cssYRaw.isFinite()) {
            return Target.Failed(null, "업로드 요소 좌표를 읽지 못했습니다")
        }
        val web = CoordinateMapper.cssToWebView(cssXRaw, cssYRaw, info)
            ?: return Target.Failed(null, "업로드 요소 좌표를 변환하지 못했습니다 (CSS $cssXRaw,$cssYRaw)")
        if (!CoordinateMapper.isInsideWebView(web.x, web.y, info)) {
            return Target.Failed(
                "offscreen",
                "업로드 요소 좌표가 WebView 범위를 벗어났습니다 (offscreen ${web.x.toInt()},${web.y.toInt()})",
            )
        }
        val screen = CoordinateMapper.webViewToScreen(web.x, web.y, originX, originY)
        return Target.Ready(
            TapPoint(
                cssX = cssXRaw,
                cssY = cssYRaw,
                web = web,
                screen = screen,
                tag = parsed["tag"]?.toString().orEmpty(),
                mode = parsed["mode"]?.toString().orEmpty(),
                scrolled = parsed["scrolled"] == true,
            ),
        )
    }

    /** 트리거 단계 — 장전 → 대상·좌표 확인 → 실제 터치 → 전달. */
    enum class Stage(val wire: String) {
        ARMED("armed"),
        RESOLVED("resolved"),
        DISPATCHED("dispatched"),
        DELIVERED("delivered"),
    }

    /**
     * 한 번의 `upload_file` 트리거가 지금까지 지난 단계를 기록하고, **다음 단계로만** 진행하게 한다.
     *
     * 허용 전이:
     * ```
     * (없음) → ARMED → RESOLVED → DISPATCHED → DELIVERED
     *                     └──────(JS 클릭 폴백)──────┘
     * ```
     * JS 클릭 폴백은 터치가 없으므로 RESOLVED 다음에 곧바로 DELIVERED가 될 수 있고, 스크립트가 선택기를
     * 바로 열면 `onShowFileChooser`가 스크립트 콜백보다 먼저 결과를 내므로 ARMED 다음에 DELIVERED도 허용한다.
     * 반대로 **ARMED 없이 RESOLVED·DELIVERED**, **RESOLVED 없이 DISPATCHED**는 거부한다.
     *
     * 단위 테스트·런타임 가드용이며, 실행기(메인 스레드)에서만 만진다.
     */
    class Sequence {
        private val stages = ArrayList<Stage>()

        val reached: List<Stage> get() = stages.toList()
        val wires: List<String> get() = stages.map { it.wire }

        /** 다음 단계면 [stage]를 기록하고 true. 건너뛰기·되돌리기·중복은 false(기록은 그대로). */
        fun advanceTo(stage: Stage): Boolean {
            if (!canAdvanceTo(stage)) return false
            stages += stage
            return true
        }

        fun canAdvanceTo(stage: Stage): Boolean {
            val last = stages.lastOrNull()
            return when (stage) {
                Stage.ARMED -> last == null
                Stage.RESOLVED -> last == Stage.ARMED
                Stage.DISPATCHED -> last == Stage.RESOLVED
                Stage.DELIVERED -> last == Stage.DISPATCHED || last == Stage.RESOLVED || last == Stage.ARMED
            }
        }

        /** [stage]까지(그 이상) 진행했는가. */
        fun hasReached(stage: Stage): Boolean = stages.lastOrNull()?.let { it.ordinal >= stage.ordinal } ?: false
    }
}

package com.kkabi.remoteweb.state

/** 웹 화면 위에 겹쳐 보여 줄 안내 카드의 종류. [HIDDEN]이면 카드를 숨기고 웹 화면만 보인다. */
enum class PlaceholderKind {
    HIDDEN,
    STOPPED,
    WAITING,
    RELAY_ADDRESS,
    PAGE_ERROR,
}

/** 안내 카드에 그대로 넣을 문구. */
data class PlaceholderUi(
    val kind: PlaceholderKind,
    val title: String,
    val message: String,
    val detail: String,
) {
    val visible: Boolean get() = kind != PlaceholderKind.HIDDEN

    companion object {
        val HIDDEN = PlaceholderUi(PlaceholderKind.HIDDEN, "", "", "")
    }
}

/**
 * 웹 화면 자리에 무엇을 보여 줄지 정하는 순수 판단.
 *
 * 검은 화면은 두 가지 뜻이 섞여 있었다: ① 서비스는 돌지만 아직 열린 페이지가 없다(`about:blank`)
 * ② 중계 서버 주소가 웹 화면에 열렸다. 둘 다 "고장"이 아니라 정상 대기인데 화면만 보면 구분할 수
 * 없었으므로, 웹뷰 위에 상태 카드를 겹쳐 **지금 무엇을 기다리는지**를 글로 보여 준다.
 *
 * 페이지가 실제로 떠 있으면([HIDDEN]) 아무것도 덮지 않는다 — 재생·입력을 가리지 않는다.
 */
object WebPlaceholderPlan {

    fun plan(
        phase: ServicePhase,
        /** 실제 WebView 주소(없으면 상태에 남은 마지막 주소). */
        pageUrl: String?,
        relayUrl: String?,
        /** 메인 프레임 로딩 실패 사유(성공하면 빈 문자열). */
        pageError: String,
        relayConfigured: Boolean,
        lastCommand: String,
        lastCommandAtMillis: Long,
        nowMillis: Long,
    ): PlaceholderUi {
        val running = phase == ServicePhase.RUNNING || phase == ServicePhase.STARTING
        if (!running) {
            return PlaceholderUi(
                kind = PlaceholderKind.STOPPED,
                title = "중지됨",
                message = "‘시작’을 누르면 명령이 올 때 이 자리에 페이지가 열립니다.",
                detail = "",
            )
        }

        val detail = waitingDetail(relayConfigured, lastCommand, lastCommandAtMillis, nowMillis)
        return when {
            UrlDisplay.isRelayAddress(pageUrl, relayUrl) -> PlaceholderUi(
                kind = PlaceholderKind.RELAY_ADDRESS,
                title = "릴레이 주소가 웹 화면에 열려 있어요",
                message = "중계 서버 주소는 웹 페이지가 아니라 명령을 주고받는 통로예요.\n명령이 오면 이 자리에 페이지가 열립니다.",
                detail = detail,
            )

            pageError.isNotBlank() -> PlaceholderUi(
                kind = PlaceholderKind.PAGE_ERROR,
                title = "페이지를 열지 못했어요",
                message = pageError.trim(),
                detail = "주소를 확인하고 ‘새로고침’을 눌러 보세요.",
            )

            UrlDisplay.isBlankUrl(pageUrl) -> PlaceholderUi(
                kind = PlaceholderKind.WAITING,
                title = if (relayConfigured) "원격 대기 중" else "연결 대기 중",
                message = if (relayConfigured) {
                    "명령이 오면 여기에 페이지가 열립니다."
                } else {
                    "릴레이가 아직 설정되지 않았어요 — ‘설정’에서 URL과 토큰을 넣어 주세요."
                },
                detail = detail,
            )

            else -> PlaceholderUi.HIDDEN
        }
    }

    /** 카드 아래 한 줄: 릴레이 상태와 마지막 명령(언제). */
    private fun waitingDetail(
        relayConfigured: Boolean,
        lastCommand: String,
        lastCommandAtMillis: Long,
        nowMillis: Long,
    ): String {
        val relay = if (relayConfigured) "릴레이 연결됨" else "릴레이 미설정"
        val command = lastCommand.trim().ifBlank { "없음" }
        val whenText = StatusText.relativeTime(lastCommandAtMillis, nowMillis)
        val commandText = if (whenText.isEmpty()) command else "$command · $whenText"
        return "$relay · 마지막 명령 · $commandText"
    }
}

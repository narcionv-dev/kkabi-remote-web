package com.kkabi.remoteweb.web

import com.kkabi.remoteweb.relay.UploadFilePolicy
import java.io.File

/**
 * `upload_file` 명령과 WebView 파일 선택기(`WebChromeClient.onShowFileChooser`) 사이의 대기 상태(v0.8.0).
 *
 * 한 번에 파일 하나만 "장전(armed)"한다. 흐름:
 *   1. 명령 실행기([com.kkabi.remoteweb.relay.WebCommandRunner])가 파일을 앱 캐시에 내려놓고 [arm]한다.
 *      이미 장전된 파일이 있으면 [ArmResult.Busy] — 실행기는 방금 받은 파일을 지우고 실패로 닫는다.
 *   2. 실행기가 JS로 `input[type=file]`(또는 업로드 버튼)을 클릭한다.
 *   3. `onShowFileChooser`가 [onShowFileChooser]로 결정을 묻는다.
 *      - 장전된 파일이 있고 시간 안이면 [ChooserDecision.Deliver] — 컨테이너가 `Uri.fromFile`로
 *        `ValueCallback<Array<Uri>>`을 채우고 [onDeliveryResult]로 결과를 알린다.
 *      - 없거나 이미 마감이 지났으면 [ChooserDecision.ReleaseNull] — 컨테이너가 `onReceiveValue(null)`로
 *        **반드시 해제**한다(사람이 없어 선택기를 띄워 둘 수 없고, 콜백을 놓치면 WebView 파일 선택기가 먹통이 된다).
 *   4. 전달 성공 시 임시 파일은 [UploadFilePolicy.TEMP_DELETE_DELAY_MS](60초) 뒤 [purgeDueCleanups]로 삭제한다
 *      (WebView가 파일을 비동기로 읽어 갈 시간을 남긴다). 실패·취소·시간 초과·예외 경로는 즉시 삭제한다.
 *
 * 모든 시간은 생성자 [clock]으로 주입해 JVM 단위 테스트로 검증한다(Android API 없음).
 */
class FileUploadController(
    private val clock: () -> Long = System::currentTimeMillis,
    private val deleteDelayMs: Long = UploadFilePolicy.TEMP_DELETE_DELAY_MS,
) {

    data class Pending(
        val fileId: String,
        val filename: String,
        val path: String,
        val timeoutMs: Long,
        val deadlineAtMs: Long,
    )

    sealed class ArmResult {
        data class Armed(val pending: Pending) : ArmResult()
        data class Busy(val fileId: String) : ArmResult()
    }

    sealed class ChooserDecision {
        data class Deliver(val pending: Pending) : ChooserDecision()
        data object ReleaseNull : ChooserDecision()
    }

    sealed class Finish {
        data class Delivered(val pending: Pending) : Finish()
        data class Failed(val fileId: String?, val reason: String) : Finish()
    }

    private var active: Pending? = null
    private var onFinish: ((Finish) -> Unit)? = null
    private var delivered: Pending? = null
    private val pendingCleanups = ArrayDeque<Pair<String, Long>>() // path → deleteAtMs

    /** 지금 장전된(파일 선택기를 기다리는) 업로드. 없으면 null. */
    val pending: Pending? get() = active

    /** 삭제 예약돼 아직 지우지 않은 임시 파일 수. */
    val pendingCleanupCount: Int get() = pendingCleanups.size

    /** 파일을 장전한다. 이미 장전된 업로드가 있으면 [ArmResult.Busy]. [timeoutMs]는 허용 범위로 맞춘다. */
    fun arm(
        fileId: String,
        filename: String,
        path: String,
        timeoutMs: Long,
        onFinish: (Finish) -> Unit,
    ): ArmResult {
        active?.let { return ArmResult.Busy(it.fileId) }
        val bounded = timeoutMs.coerceIn(UploadFilePolicy.MIN_TIMEOUT_MS, UploadFilePolicy.MAX_TIMEOUT_MS)
        val entry = Pending(
            fileId = fileId,
            filename = filename,
            path = path,
            timeoutMs = bounded,
            deadlineAtMs = clock() + bounded,
        )
        active = entry
        this.onFinish = onFinish
        return ArmResult.Armed(entry)
    }

    /**
     * `onShowFileChooser`가 불렸을 때의 결정.
     * 장전된 파일이 남아 있고 마감 전이면 [ChooserDecision.Deliver], 아니면 [ChooserDecision.ReleaseNull].
     * 마감이 지난 채 불리면 그 자리에서 시간 초과로 정리하고 실패를 보고한다.
     */
    fun onShowFileChooser(): ChooserDecision {
        val current = active ?: return ChooserDecision.ReleaseNull
        val now = clock()
        if (now > current.deadlineAtMs) {
            expireInternal(current)
            return ChooserDecision.ReleaseNull
        }
        active = null
        delivered = current
        return ChooserDecision.Deliver(current)
    }

    /**
     * 컨테이너가 `filePathCallback.onReceiveValue(...)`를 부른 뒤 결과를 알린다.
     * `true`면 [deleteDelayMs] 뒤 삭제 예약 + [Finish.Delivered], `false`면 즉시 삭제 + [Finish.Failed].
     */
    fun onDeliveryResult(fileId: String, succeeded: Boolean) {
        val current = delivered?.takeIf { it.fileId == fileId } ?: return
        delivered = null
        val callback = onFinish
        onFinish = null
        if (succeeded) {
            pendingCleanups.addLast(current.path to (clock() + deleteDelayMs))
            callback?.invoke(Finish.Delivered(current))
        } else {
            deletePathNow(current.path)
            callback?.invoke(Finish.Failed(current.fileId, "파일 선택기 콜백에 파일을 전달하지 못했습니다"))
        }
    }

    /**
     * 실행기의 타임아웃 러너블이 부를 때 — 장전을 취소하고 즉시 삭제·실패 보고한다.
     * [fileId]가 있으면 그 업로드일 때만 취소한다. 취소했으면 true.
     */
    fun expire(fileId: String? = null): Boolean {
        val current = active ?: return false
        if (fileId != null && current.fileId != fileId) return false
        expireInternal(current)
        return true
    }

    /** 실행기가 JS 트리거 실패 등으로 장전을 취소할 때(즉시 삭제 + 실패 보고). 취소했으면 true. */
    fun cancelActive(fileId: String? = null, reason: String = "업로드가 취소되었습니다"): Boolean {
        val current = active ?: return false
        if (fileId != null && current.fileId != fileId) return false
        active = null
        val callback = onFinish
        onFinish = null
        deletePathNow(current.path)
        callback?.invoke(Finish.Failed(current.fileId, reason))
        return true
    }

    /** WebView·서비스 종료 시 모든 대기 상태를 정리한다 — 장전·예약 삭제 파일 모두 지우고 실패를 알린다. */
    fun cancelAll(reason: String) {
        active?.let { current ->
            active = null
            val callback = onFinish
            onFinish = null
            deletePathNow(current.path)
            callback?.invoke(Finish.Failed(current.fileId, reason))
        }
        delivered?.let { current ->
            delivered = null
            onFinish = null
            deletePathNow(current.path)
        }
        val paths = pendingCleanups.map { it.first }
        pendingCleanups.clear()
        for (path in paths) deletePathNow(path)
    }

    /** 삭제 예정 시각이 지난 임시 파일을 지운다. 지운 파일 수를 돌려준다. */
    fun purgeDueCleanups(): Int {
        val now = clock()
        var removed = 0
        while (pendingCleanups.isNotEmpty() && pendingCleanups.first().second <= now) {
            val (path, _) = pendingCleanups.removeFirst()
            if (deletePathNow(path)) removed += 1
        }
        return removed
    }

    private fun expireInternal(current: Pending) {
        active = null
        val callback = onFinish
        onFinish = null
        deletePathNow(current.path)
        callback?.invoke(
            Finish.Failed(current.fileId, "시간 초과: ${current.timeoutMs}ms 안에 파일 선택기가 열리지 않았습니다"),
        )
    }

    /** `<cache>/remote_upload/<file_id>/<name>` 구조에서 임시 폴더를 찾아 그 안만 지운다. */
    private fun deletePathNow(path: String): Boolean {
        val file = File(path)
        val root = file.parentFile?.parentFile ?: return false
        return UploadFilePolicy.deleteStagedFile(root, file)
    }
}

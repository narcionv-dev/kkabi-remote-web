package com.kkabi.remoteweb.relay

import android.content.Context

/**
 * 원격 업로드 파일 내려받기 창구(v0.8.0) — 테스트에서는 가짜 구현을 넣는다.
 * 받은 바이트·토큰을 밖으로 내보내지 않고 검증 결과([UploadFilePolicy.DownloadResult])만 돌려준다.
 */
interface RemoteFileDownloader {
    /** Worker `GET /file/:id`로 파일을 한 번 받아 MIME·용량·base64·file_id 검증까지 마친 결과. */
    fun download(fileId: String): UploadFilePolicy.DownloadResult
}

/**
 * 실제 구현 — 앱 설정의 릴레이 주소와 Keystore 보관 Bearer 토큰([SecretStore])으로 Worker에 요청한다.
 *
 * Cloudflare KV는 최종일관성이라 방금 `POST /upload`한 파일이 다른 아이솔레이트에서 잠깐 안 보일 수 있다
 * (결과 반영 실측 45~105초). 그래서 404(없음)는 [UploadFilePolicy.FILE_FETCH_RETRY_DELAYS_MS] 간격
 * (1·2·4·8·10·10·10초 — 백오프 합 45초)으로 최대 7회 더 확인한 뒤 실패로 닫는다(총 8회 시도).
 * 404가 아닌 실패(인증·서버 오류 등)는 재시도하지 않는다.
 *
 * 취소·타임아웃으로 현재 스레드가 인터럽트되면 `Thread.sleep`이 즉시 `InterruptedException`을 던지고,
 * 그 자리에서 재시도를 멈추며 인터럽트 플래그를 복원한다. 토큰·URL은 로그·예외 메시지에 넣지 않는다.
 */
class RelayFileDownloader(
    private val context: Context,
    private val clientFactory: (String, String) -> RelayClient = { url, token -> RelayClient(url, token) },
    private val sleep: (Long) -> Unit = { millis -> Thread.sleep(millis) },
) : RemoteFileDownloader {

    override fun download(fileId: String): UploadFilePolicy.DownloadResult {
        if (!UploadFilePolicy.isValidFileId(fileId)) {
            return UploadFilePolicy.DownloadResult.Failed("file_id가 올바르지 않습니다")
        }
        val config = RelaySettings.load(context)
        if (!config.isConfigured) return UploadFilePolicy.DownloadResult.Failed("릴레이가 설정되지 않았습니다")
        val token = SecretStoreFactory.get(context).getToken()
        if (token.isNullOrBlank()) return UploadFilePolicy.DownloadResult.Failed("릴레이 토큰이 설정되지 않았습니다")
        val client = clientFactory(config.relayUrl, token)

        return when (val response = fetchFileWithRetry(fetch = { client.fetchFile(fileId) }, sleep = sleep)) {
            is RelayResponse.Ok -> UploadFilePolicy.parseDownloadResponse(response.body, fileId)
            is RelayResponse.Failed -> UploadFilePolicy.DownloadResult.Failed(response.reason)
        }
    }

    companion object {
        /** 첫 조회 포함 최대 시도 횟수(8회) — [UploadFilePolicy.FILE_FETCH_ATTEMPTS]와 같은 값. */
        const val FETCH_ATTEMPTS = 8
        /** 404일 때 다음 시도까지 기다리는 간격(ms) — 1·2·4·8·10·10·10초, 합 45초. */
        val RETRY_DELAYS_MS: LongArray = UploadFilePolicy.FILE_FETCH_RETRY_DELAYS_MS.copyOf()
    }
}

/**
 * `GET /file/:id` 404 재시도 루프(순수 로직 — JVM 단위 테스트 대상).
 *
 * - [RelayResponse.Ok]나 404가 아닌 실패는 그대로 돌려준다(재시도 없음).
 * - 404이면 [retryDelaysMs] 간격으로 기다렸다가 다시 호출한다(마지막 시도 뒤에는 기다리지 않는다).
 * - 기다리는 동안 인터럽트([InterruptedException])되면 즉시 멈추고 인터럽트 플래그를 복원한 뒤
 *   `Failed("파일 내려받기 취소됨")`을 돌려준다 — 타임아웃·취소가 백오프를 넘겨 계속 실행되지 않는다.
 */
internal fun fetchFileWithRetry(
    fetch: () -> RelayResponse,
    sleep: (Long) -> Unit,
    retryDelaysMs: LongArray = UploadFilePolicy.FILE_FETCH_RETRY_DELAYS_MS,
): RelayResponse {
    var lastFailure: RelayResponse.Failed? = null
    for (attempt in 0..retryDelaysMs.size) {
        when (val response = fetch()) {
            is RelayResponse.Ok -> return response
            is RelayResponse.Failed -> {
                lastFailure = response
                if (response.status != 404 || attempt >= retryDelaysMs.size) return response
                try {
                    sleep(retryDelaysMs[attempt])
                } catch (e: InterruptedException) {
                    Thread.currentThread().interrupt()
                    return RelayResponse.Failed("파일 내려받기 취소됨", retryable = false)
                }
            }
        }
    }
    return lastFailure ?: RelayResponse.Failed("파일을 내려받지 못했습니다")
}

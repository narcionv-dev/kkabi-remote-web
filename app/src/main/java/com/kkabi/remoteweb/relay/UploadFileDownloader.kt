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
 * 실제 구현 — 앱 설정의 릴레이 주소와 Keystore 보관 Bearer 토큰([SecretStore])으로 Worker에 한 번 요청한다.
 *
 * Cloudflare KV는 최종일관성이라 방금 `POST /upload`한 파일이 다른 아이솔레이트에서 잠깐 안 보일 수 있다.
 * 그래서 404(없음)는 최대 2회 더(1초·2초 간격) 확인한 뒤 실패로 닫는다(총 3회 시도, 최대 약 3초).
 * 토큰·URL은 로그·예외 메시지에 넣지 않는다.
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

        var lastFailure: RelayResponse.Failed? = null
        for (attempt in 0 until FETCH_ATTEMPTS) {
            when (val response = client.fetchFile(fileId)) {
                is RelayResponse.Ok -> return UploadFilePolicy.parseDownloadResponse(response.body, fileId)
                is RelayResponse.Failed -> {
                    lastFailure = response
                    if (response.status == 404 && attempt < FETCH_ATTEMPTS - 1) {
                        runCatching { sleep(RETRY_DELAYS_MS[attempt]) }
                        continue
                    }
                    return UploadFilePolicy.DownloadResult.Failed(response.reason)
                }
            }
        }
        return UploadFilePolicy.DownloadResult.Failed(lastFailure?.reason ?: "파일을 내려받지 못했습니다")
    }

    companion object {
        const val FETCH_ATTEMPTS = 3
        val RETRY_DELAYS_MS = longArrayOf(1_000L, 2_000L)
    }
}

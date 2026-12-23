package com.kkabi.remoteweb.relay

import java.io.ByteArrayOutputStream
import java.io.IOException
import java.net.HttpURLConnection
import java.net.URL

/**
 * Worker 중계 HTTP 클라이언트.
 *
 * - 모든 요청에 `Authorization: Bearer <token>`을 붙인다. 토큰은 필드에만 있고 로그·예외 메시지에 넣지 않는다.
 * - 응답 분류를 [RelayResponse]로 좁혀, 폴러가 백오프를 정할 수 있게 한다.
 * - HTTPS만 허용한다(릴레이 설정 단계에서 검증하지만 한 번 더 확인).
 *
 * 이 클래스는 소켓을 쓰므로 단위 테스트 대상이 아니라, 판단 로직은 [PollPlanner]에 있다.
 */
class RelayClient(
    baseUrl: String,
    private val token: String,
    private val connectTimeoutMillis: Int = CONNECT_TIMEOUT_MILLIS,
    private val readTimeoutMillis: Int = READ_TIMEOUT_MILLIS,
) {

    private val base: String = baseUrl.trim().trimEnd('/')

    fun fetchNext(hints: DeviceHints = DeviceHints.UNKNOWN): RelayResponse {
        val query = hints.toEncodedQuery()
        return request("GET", if (query.isEmpty()) "/next" else "/next?$query", null)
    }

    fun postResult(json: String): RelayResponse = request("POST", "/result", json)

    fun health(): RelayResponse = request("GET", "/health", null)

    /**
     * v0.8.2 — 릴레이 설정 창의 ‘연결 테스트’: 저장 전 URL·토큰으로 `GET /status`만 단발 확인한다.
     * 응답 분류(정상/401/네트워크/시간 초과)는 [RelayConnectionCheck]가 문구로 바꾼다.
     */
    fun status(): RelayResponse = request("GET", "/status", null)

    /**
     * v0.8.0 — 원격 파일 업로드 단발 조회(`GET /file/:id`, Bearer).
     * 파일은 한 번 받으면 Worker에서 삭제되므로 404는 만료·이미 소비로 안내한다.
     */
    fun fetchFile(fileId: String): RelayResponse {
        val response = request("GET", "/file/$fileId", null)
        if (response is RelayResponse.Failed && response.status == 404) {
            return RelayResponse.Failed("파일을 찾지 못했습니다(만료되었거나 이미 사용됨)", retryable = false, status = 404)
        }
        return response
    }

    private fun request(method: String, path: String, body: String?): RelayResponse {
        if (!base.startsWith("https://", ignoreCase = true)) {
            return RelayResponse.Failed("릴레이 주소는 https:// 여야 합니다", retryable = false)
        }
        if (token.isBlank()) return RelayResponse.Failed("토큰이 설정되지 않았습니다", retryable = false)

        var connection: HttpURLConnection? = null
        return try {
            connection = (URL(base + path).openConnection() as HttpURLConnection).apply {
                requestMethod = method
                connectTimeout = connectTimeoutMillis
                readTimeout = readTimeoutMillis
                useCaches = false
                setRequestProperty("Authorization", "Bearer $token")
                setRequestProperty("Accept", "application/json")
                if (body != null) {
                    doOutput = true
                    setRequestProperty("Content-Type", "application/json; charset=utf-8")
                }
            }

            if (body != null) {
                connection.outputStream.use { stream ->
                    stream.write(body.toByteArray(Charsets.UTF_8))
                }
            }

            val status = connection.responseCode
            val text = readBody(connection, status, MAX_RESPONSE_BYTES)
            if (status in 200..299 && text == null) {
                return RelayResponse.Failed("응답이 너무 큽니다", retryable = false, status = status)
            }
            classify(status, text)
        } catch (e: java.net.SocketTimeoutException) {
            // v0.8.2 — 연결·읽기 시간 초과는 따로 구분한다(연결 테스트 결과 문구).
            RelayResponse.Failed("시간 초과", retryable = true)
        } catch (e: IOException) {
            // 메시지에 URL·헤더를 넣지 않는다. 원인 종류만 남긴다.
            RelayResponse.Failed("연결 실패(${e.javaClass.simpleName})", retryable = true)
        } catch (e: RuntimeException) {
            RelayResponse.Failed("요청 처리 실패(${e.javaClass.simpleName})", retryable = false)
        } finally {
            runCatching { connection?.disconnect() }
        }
    }

    private fun readBody(connection: HttpURLConnection, status: Int, maxBytes: Int): String? {
        val stream = if (status in 200..299) connection.inputStream else connection.errorStream
        if (stream == null) return ""
        stream.use { input ->
            val out = ByteArrayOutputStream()
            val chunk = ByteArray(16 * 1024)
            while (true) {
                val read = input.read(chunk)
                if (read < 0) break
                if (out.size() + read > maxBytes) return null
                out.write(chunk, 0, read)
            }
            return out.toByteArray().toString(Charsets.UTF_8)
        }
    }

    private fun classify(status: Int, text: String?): RelayResponse = when {
        status in 200..299 -> RelayResponse.Ok(status, text)
        status == 401 || status == 403 -> RelayResponse.Failed("인증 실패 — 토큰을 확인하세요", retryable = false, status = status)
        status == 429 -> RelayResponse.Failed("요청이 너무 많습니다", retryable = true, status = status)
        status in 500..599 -> RelayResponse.Failed("릴레이 오류($status)", retryable = true, status = status)
        else -> RelayResponse.Failed("요청 거부($status)", retryable = false, status = status)
    }

    companion object {
        const val CONNECT_TIMEOUT_MILLIS = 10_000
        const val READ_TIMEOUT_MILLIS = 20_000

        /** 응답 본문 상한 — 결과(최대 8MB)·업로드 파일 base64(약 5.6MB)를 담을 여유.
         *  이상이면 통째로 읽지 않고 실패로 닫는다(메모리 보호). */
        const val MAX_RESPONSE_BYTES = 12 * 1024 * 1024
    }
}

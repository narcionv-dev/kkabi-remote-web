package com.kkabi.remoteweb.relay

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
            val text = readBody(connection, status)
            classify(status, text)
        } catch (e: IOException) {
            // 메시지에 URL·헤더를 넣지 않는다. 원인 종류만 남긴다.
            RelayResponse.Failed("연결 실패(${e.javaClass.simpleName})", retryable = true)
        } catch (e: RuntimeException) {
            RelayResponse.Failed("요청 처리 실패(${e.javaClass.simpleName})", retryable = false)
        } finally {
            runCatching { connection?.disconnect() }
        }
    }

    private fun readBody(connection: HttpURLConnection, status: Int): String? {
        val stream = if (status in 200..299) connection.inputStream else connection.errorStream
        return stream?.use { it.readBytes().toString(Charsets.UTF_8) }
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
    }
}

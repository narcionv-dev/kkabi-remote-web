package com.kkabi.remoteweb.relay

import org.junit.Assert.assertArrayEquals
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * v0.8.0 검수 보완 — 원격 파일 다운로드 404 재시도 백오프 확장(1·2·4·8·10·10·10초, 총 45초)과
 * 타임아웃/취소 인터럽트 즉시 중단 테스트.
 */
class UploadFileDownloaderTest {

    @Test
    fun `404 재시도 백오프 — 1·2·4·8·10·10·10초 총 45초, 최대 8회 시도`() {
        assertArrayEquals(
            longArrayOf(1_000L, 2_000L, 4_000L, 8_000L, 10_000L, 10_000L, 10_000L),
            UploadFilePolicy.FILE_FETCH_RETRY_DELAYS_MS,
        )
        assertEquals(8, UploadFilePolicy.FILE_FETCH_ATTEMPTS)
        assertEquals(UploadFilePolicy.FILE_FETCH_RETRY_DELAYS_MS.size + 1, UploadFilePolicy.FILE_FETCH_ATTEMPTS)
        assertEquals(45_000L, UploadFilePolicy.FILE_FETCH_RETRY_DELAYS_MS.sum())
        assertEquals(45_000L, UploadFilePolicy.FILE_FETCH_RETRY_WINDOW_MS)
        assertEquals(UploadFilePolicy.FILE_FETCH_ATTEMPTS, RelayFileDownloader.FETCH_ATTEMPTS)
        assertArrayEquals(UploadFilePolicy.FILE_FETCH_RETRY_DELAYS_MS, RelayFileDownloader.RETRY_DELAYS_MS)
    }

    @Test
    fun `다운로드 상한 60초는 재시도 창 45초를 덮고, 선택기 대기 최대 30초까지 90초로 명령 TTL 120초 안이다`() {
        val workerCommandTtlMs = 120_000L
        val retryWindow = UploadFilePolicy.FILE_FETCH_RETRY_WINDOW_MS
        assertEquals(60_000L, WebCommandRunner.DOWNLOAD_TIMEOUT_MILLIS)
        assertTrue("다운로드 상한이 재시도 창을 덮어야 한다", WebCommandRunner.DOWNLOAD_TIMEOUT_MILLIS > retryWindow)
        assertEquals(15_000L, WebCommandRunner.DOWNLOAD_TIMEOUT_MILLIS - retryWindow)
        assertTrue(
            "다운로드 + 선택기 대기는 Worker 명령 TTL(120초) 안이어야 한다",
            WebCommandRunner.DOWNLOAD_TIMEOUT_MILLIS + UploadFilePolicy.MAX_TIMEOUT_MS <= workerCommandTtlMs,
        )
    }

    @Test
    fun `404가 이어져도 마지막에 200이 오면 재시도를 멈추고 그 응답을 돌려준다`() {
        val sleeps = ArrayList<Long>()
        var calls = 0
        val response = fetchFileWithRetry(
            fetch = {
                calls += 1
                if (calls <= 2) {
                    RelayResponse.Failed("파일을 찾지 못했습니다", retryable = false, status = 404)
                } else {
                    RelayResponse.Ok(200, "{\"ok\":true}")
                }
            },
            sleep = { sleeps += it },
        )
        assertTrue(response is RelayResponse.Ok)
        assertEquals(3, calls)
        assertEquals(listOf(1_000L, 2_000L), sleeps)
    }

    @Test
    fun `404가 계속되면 총 8회 시도하고 백오프 7번(합 45초) 뒤 마지막 실패를 돌려준다`() {
        val sleeps = ArrayList<Long>()
        var calls = 0
        val response = fetchFileWithRetry(
            fetch = {
                calls += 1
                RelayResponse.Failed("파일을 찾지 못했습니다", retryable = false, status = 404)
            },
            sleep = { sleeps += it },
        )
        assertTrue(response is RelayResponse.Failed)
        assertEquals(404, (response as RelayResponse.Failed).status)
        assertEquals(8, calls)
        assertEquals(listOf(1_000L, 2_000L, 4_000L, 8_000L, 10_000L, 10_000L, 10_000L), sleeps)
        assertEquals(45_000L, sleeps.sum())
    }

    @Test
    fun `404가 아닌 실패는 재시도하지 않는다`() {
        val sleeps = ArrayList<Long>()
        var calls = 0
        val response = fetchFileWithRetry(
            fetch = {
                calls += 1
                RelayResponse.Failed("인증 실패 — 토큰을 확인하세요", retryable = false, status = 401)
            },
            sleep = { sleeps += it },
        )
        assertTrue(response is RelayResponse.Failed)
        assertEquals(401, (response as RelayResponse.Failed).status)
        assertEquals(1, calls)
        assertTrue(sleeps.isEmpty())
    }

    @Test
    fun `백오프 대기 중 인터럽트되면 즉시 중단하고 인터럽트 플래그를 복원한다`() {
        val sleeps = ArrayList<Long>()
        var calls = 0
        val response = fetchFileWithRetry(
            fetch = {
                calls += 1
                RelayResponse.Failed("파일을 찾지 못했습니다", retryable = false, status = 404)
            },
            sleep = {
                sleeps += it
                throw InterruptedException("timeout")
            },
        )
        try {
            assertTrue(response is RelayResponse.Failed)
            assertEquals("파일 내려받기 취소됨", (response as RelayResponse.Failed).reason)
            assertEquals(1, calls)
            assertEquals(listOf(1_000L), sleeps)
            assertTrue("인터럽트 플래그 복원", Thread.currentThread().isInterrupted)
        } finally {
            Thread.interrupted() // 테스트 스레드 플래그 정리
        }
    }

    @Test
    fun `백오프 구간이 비어 있으면 한 번만 시도하고 바로 실패를 돌려준다`() {
        var calls = 0
        val sleeps = ArrayList<Long>()
        val response = fetchFileWithRetry(
            fetch = {
                calls += 1
                RelayResponse.Failed("파일을 찾지 못했습니다", retryable = false, status = 404)
            },
            sleep = { sleeps += it },
            retryDelaysMs = longArrayOf(),
        )
        assertTrue(response is RelayResponse.Failed)
        assertEquals(1, calls)
        assertTrue(sleeps.isEmpty())
    }
}

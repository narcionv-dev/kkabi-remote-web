package com.kkabi.remoteweb.relay

import org.junit.Assert.assertEquals
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertTrue
import org.junit.Test
import java.io.File

class CommandContractTest {

    private fun contractFile(): File {
        var dir: File? = File(System.getProperty("user.dir") ?: ".").absoluteFile
        repeat(6) {
            val candidate = File(dir, "contracts/commands.json")
            if (candidate.isFile) return candidate
            dir = dir?.parentFile
        }
        error("contracts/commands.json을 찾지 못했습니다 (user.dir=${System.getProperty("user.dir")})")
    }

    @Test
    fun `Android 명령 목록과 BatchPolicy 스텝 목록이 contracts_commands_json 과 정확히 같다`() {
        val spec = CommandContractSpec.parse(contractFile().readText())
        assertNotNull("contract JSON을 읽지 못했습니다", spec)
        val problems = CommandContract.diff(spec!!, CommandContract.androidImpl())
        assertEquals("Android ↔ 계약 불일치: ${problems.joinToString(" / ")}", emptyList<String>(), problems)
        assertEquals(spec.allowed.size, CommandName.entries.size)
        assertEquals(spec.batchStepCommands, BatchPolicy.STEP_COMMANDS)
        assertEquals(spec.maxBatchSteps, BatchPolicy.MAX_STEPS)
        assertEquals(spec.maxBatchTimeoutMs, BatchPolicy.MAX_TIMEOUT_MS)
        assertTrue("계약 버전이 있어야 한다", !spec.contractVersion.isNullOrBlank())
    }

    @Test
    fun `한쪽에만 명령이 있으면 불일치를 검출한다`() {
        val spec = CommandContractSpec.parse(contractFile().readText())!!
        val impl = CommandContract.androidImpl()

        // Android에만 새 명령이 추가된 상황(Worker 누락) — 스펙 기준으로는 구현에만 있는 명령이 불일치.
        val extraInAndroid = CommandContract.diff(spec, impl.copy(allowed = impl.allowed + "new_cmd"))
        assertTrue(extraInAndroid.any { it.contains("new_cmd") })

        // 스펙에는 있으나 구현(Android)에 없는 상황 — 예: oled 를 지운 경우.
        val missingInAndroid = CommandContract.diff(spec, impl.copy(allowed = impl.allowed - "oled"))
        assertTrue(missingInAndroid.any { it.contains("oled") })

        // batch 스텝·상한 불일치.
        val stepMismatch = CommandContract.diff(
            spec,
            impl.copy(batchStepCommands = impl.batchStepCommands - "oled", maxBatchSteps = 31, maxBatchTimeoutMs = 1_000L),
        )
        assertTrue(stepMismatch.any { it.contains("oled") })
        assertTrue(stepMismatch.any { it.contains("maxBatchSteps") })
        assertTrue(stepMismatch.any { it.contains("maxBatchTimeoutMs") })
    }

    @Test
    fun `계약 파서는 잘못된 모양을 거부한다`() {
        assertEquals(null, CommandContractSpec.parse("not json"))
        assertEquals(null, CommandContractSpec.parse("""{"allowed":["open"]}"""))
        assertEquals(null, CommandContractSpec.parse("""{"allowed":[1,2],"batchStepCommands":[]}"""))
    }
}

package com.kkabi.remoteweb.relay

import java.util.concurrent.ConcurrentHashMap

/**
 * 실행 중인 명령 하나의 취소 창구 — 어느 스레드에서 불려도 안전하다.
 *
 * v0.8.4 — PR #15 검수 메모의 좁은 경합 수정. 예전에는 [cancel]이 슬롯을 맵에서 먼저 지워,
 * 메인 스레드가 [set]으로 취소 동작을 등록하기 전에 취소가 먼저 도착하면 취소 동작이
 * 등록되지 않은 채 사라졌다. 이제 슬롯은 맵에 남아 [set]이 늦게 와도 이미 취소됐으면
 * 즉시 실행한다. 등록·취소가 어떤 순서로 겹쳐도 취소 동작은 **정확히 한 번**만 실행한다.
 */
internal class CancelSlot {

    private val lock = Any()
    private var action: (() -> Unit)? = null
    private var cancelled = false
    private var fired = false

    /** 나중에 등록된 취소 동작. 이미 취소됐으면 즉시 한 번 실행한다. */
    fun set(newAction: () -> Unit) {
        val runNow: Boolean
        synchronized(lock) {
            action = newAction
            runNow = cancelled && !fired
            if (runNow) fired = true
        }
        if (runNow) runCatching { newAction() }
    }

    fun cancel() {
        val toRun: (() -> Unit)?
        synchronized(lock) {
            cancelled = true
            toRun = if (!fired) action else null
            if (toRun != null) fired = true
        }
        toRun?.let { runCatching { it() } }
    }

    val isCancelled: Boolean
        get() = synchronized(lock) { cancelled }
}

/**
 * 실행 중인 명령 id별 [CancelSlot] 표.
 *
 * v0.8.4 — [cancel]은 슬롯을 맵에서 지우지 않고 [CancelSlot.cancel]만 부른다. 슬롯은 명령 결과가
 * 한 번 닫히거나([remove]) 조기 반환 경로에서만 지운다 — 중간에 지우면 [CancelSlot.set] 등록이 끊긴다.
 */
internal class CancelSlotRegistry {

    private val slots = ConcurrentHashMap<String, CancelSlot>()

    fun register(commandId: String): CancelSlot = CancelSlot().also { slots[commandId] = it }

    fun slot(commandId: String): CancelSlot? = slots[commandId]

    /** 슬롯을 지우지 않고 취소만 한다. 취소할 슬롯이 없었으면 `false`. */
    fun cancel(commandId: String): Boolean {
        val slot = slots[commandId] ?: return false
        slot.cancel()
        return true
    }

    fun remove(commandId: String) {
        slots.remove(commandId)
    }

    fun size(): Int = slots.size
}

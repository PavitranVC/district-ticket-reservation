package com.ticketreservation.sunlightalarm

/**
 * Pure-Kotlin scheduling, state-transition, and retry decision helpers for
 * [ListenerWatchdogWorker] and [NtfyListenerService] network recovery.
 *
 * Kept free of Android framework types so every edge case runs directly in JVM unit tests.
 */
object ListenerWatchdogPolicy {
    const val PERIODIC_WORK_NAME = "ntfy_listener_watchdog_periodic"
    const val IMMEDIATE_WORK_NAME = "ntfy_listener_watchdog_immediate"
    const val WORK_TAG = "ntfy_listener_watchdog"

    const val PERIODIC_INTERVAL_MINUTES = 15L
    const val WATCHDOG_ALARM_INTERVAL_MS = PERIODIC_INTERVAL_MINUTES * 60_000L
    const val BACKOFF_DELAY_SECONDS = 30L
    const val MAX_RETRY_ATTEMPTS = 8
    const val TASK_REMOVED_ALARM_DELAY_MS = 2_000L
    const val FGS_BLOCKED_RETRY_DELAY_MS = 60_000L
    const val STALE_STREAM_TIMEOUT_MS = 120_000L
    const val STALE_CONNECT_TIMEOUT_MS = 45_000L
    const val FORCE_DISCONNECT_ESCALATION_MS = 20_000L
    const val IN_PROCESS_HEARTBEAT_INTERVAL_MS = 60_000L
    const val WAKE_LOCK_HANDOFF_TIMEOUT_MS = 10_000L

    enum class WakeAction {
        NONE,
        WAKE_BACKOFF,
        INTERRUPT_AND_RECONNECT,
        RESTART_LOOP
    }

    enum class ScheduleAction {
        ENSURE_PERIODIC_KEEP,
        CANCEL_ALL
    }

    enum class WatchdogWorkDecision {
        CANCEL_AND_SUCCEED,
        WAKE_RUNNING_SERVICE,
        START_SERVICE
    }

    enum class ServiceStartOutcome {
        STARTED,
        BLOCKED_FGS_NOT_ALLOWED,
        FAILED
    }

    enum class StartFailureDecision {
        RETRY,
        STOP_RETRIES_KEEP_PERIODIC
    }

    fun resolvePeriodicScheduleAction(listenerEnabled: Boolean): ScheduleAction =
        if (listenerEnabled) ScheduleAction.ENSURE_PERIODIC_KEEP else ScheduleAction.CANCEL_ALL

    fun shouldScheduleImmediateOnTaskRemoved(listenerEnabled: Boolean): Boolean = listenerEnabled

    fun shouldScheduleImmediateOnDestroy(
        listenerEnabled: Boolean,
        startForegroundFailed: Boolean
    ): Boolean = listenerEnabled && !startForegroundFailed

    fun shouldScheduleImmediateOnBoot(
        listenerEnabled: Boolean,
        startOutcome: ServiceStartOutcome
    ): Boolean = listenerEnabled && startOutcome != ServiceStartOutcome.STARTED

    fun evaluateWatchdogWork(
        listenerEnabled: Boolean,
        serviceRunning: Boolean
    ): WatchdogWorkDecision = when {
        !listenerEnabled -> WatchdogWorkDecision.CANCEL_AND_SUCCEED
        serviceRunning -> WatchdogWorkDecision.WAKE_RUNNING_SERVICE
        else -> WatchdogWorkDecision.START_SERVICE
    }

    fun evaluateStartFailure(
        outcome: ServiceStartOutcome,
        runAttemptCount: Int,
        maxRetryAttempts: Int = MAX_RETRY_ATTEMPTS
    ): StartFailureDecision {
        if (outcome == ServiceStartOutcome.STARTED) {
            return StartFailureDecision.STOP_RETRIES_KEEP_PERIODIC
        }
        return if (runAttemptCount < maxRetryAttempts) {
            StartFailureDecision.RETRY
        } else {
            StartFailureDecision.STOP_RETRIES_KEEP_PERIODIC
        }
    }

    fun formatBlockedStatusDetail(
        batteryUnrestricted: Boolean,
        errorName: String
    ): String = if (!batteryUnrestricted) {
        "Background auto-start blocked ($errorName) because Battery is not Unrestricted. Tap 'Set Battery Unrestricted' or open app to resume."
    } else {
        "Background auto-start blocked by OS ($errorName). Watchdog will retry automatically."
    }

    fun formatWatchdogFailureLog(
        outcome: ServiceStartOutcome,
        batteryUnrestricted: Boolean,
        runAttemptCount: Int,
        willRetry: Boolean
    ): String = buildString {
        append("Watchdog failed to start NtfyListenerService (outcome=")
        append(outcome)
        append(", batteryUnrestricted=").append(batteryUnrestricted)
        append(", attempt=").append(runAttemptCount)
        if (outcome == ServiceStartOutcome.BLOCKED_FGS_NOT_ALLOWED && !batteryUnrestricted) {
            append(", hint='Battery Optimization is NOT Unrestricted; OS blocks background FGS starts'")
        }
        append(", nextAction=").append(if (willRetry) "retry" else "wait_for_periodic_or_app_open")
        append(')')
    }

    fun shouldInterruptActiveSocketOnAvailable(
        hasActiveConnection: Boolean,
        activeConnectionNetworkHandle: Long?,
        availableNetworkHandle: Long
    ): Boolean = hasActiveConnection && activeConnectionNetworkHandle != availableNetworkHandle

    fun shouldWakeOnCapabilitiesChanged(
        wasValidated: Boolean,
        hasInternet: Boolean,
        isValidated: Boolean,
        hasActiveReader: Boolean,
        streamStale: Boolean = false
    ): Boolean = !wasValidated && hasInternet && isValidated && (!hasActiveReader || streamStale)

    fun isStreamStale(
        hasUsableNetwork: Boolean,
        hasActiveReader: Boolean,
        lastStreamActivityElapsedMs: Long,
        nowElapsedMs: Long,
        staleThresholdMs: Long = STALE_STREAM_TIMEOUT_MS
    ): Boolean {
        if (!hasUsableNetwork || !hasActiveReader || lastStreamActivityElapsedMs <= 0L) {
            return false
        }
        val silenceMs = (nowElapsedMs - lastStreamActivityElapsedMs).coerceAtLeast(0L)
        return silenceMs >= staleThresholdMs
    }

    fun evaluateWakeAction(
        hasUsableNetwork: Boolean,
        workerAlive: Boolean,
        hasActiveConnection: Boolean,
        hasActiveReader: Boolean,
        activeConnectionNetworkHandle: Long?,
        currentNetworkHandle: Long?,
        lastStreamActivityElapsedMs: Long,
        connectAttemptStartedElapsedMs: Long,
        nowElapsedMs: Long,
        lastForceDisconnectElapsedMs: Long = 0L,
        staleStreamThresholdMs: Long = STALE_STREAM_TIMEOUT_MS,
        staleConnectThresholdMs: Long = STALE_CONNECT_TIMEOUT_MS,
        forceDisconnectEscalationMs: Long = FORCE_DISCONNECT_ESCALATION_MS
    ): WakeAction {
        if (!workerAlive) {
            return WakeAction.RESTART_LOOP
        }
        if (!hasUsableNetwork) {
            return if (hasActiveConnection || hasActiveReader) {
                WakeAction.INTERRUPT_AND_RECONNECT
            } else {
                WakeAction.NONE
            }
        }
        if (!hasActiveConnection && !hasActiveReader) {
            return WakeAction.WAKE_BACKOFF
        }

        val networkChanged = currentNetworkHandle != null && activeConnectionNetworkHandle != currentNetworkHandle
        if (!hasActiveReader) {
            if (connectAttemptStartedElapsedMs > 0L &&
                (nowElapsedMs - connectAttemptStartedElapsedMs).coerceAtLeast(0L) >= staleConnectThresholdMs
            ) {
                return WakeAction.RESTART_LOOP
            }
            return if (networkChanged) WakeAction.INTERRUPT_AND_RECONNECT else WakeAction.NONE
        }

        if (networkChanged) {
            return WakeAction.INTERRUPT_AND_RECONNECT
        }

        val stale = isStreamStale(
            hasUsableNetwork = true,
            hasActiveReader = true,
            lastStreamActivityElapsedMs = lastStreamActivityElapsedMs,
            nowElapsedMs = nowElapsedMs,
            staleThresholdMs = staleStreamThresholdMs
        )
        if (!stale) {
            return WakeAction.NONE
        }

        if (lastForceDisconnectElapsedMs > 0L &&
            (nowElapsedMs - lastForceDisconnectElapsedMs).coerceAtLeast(0L) >= forceDisconnectEscalationMs &&
            lastStreamActivityElapsedMs <= lastForceDisconnectElapsedMs
        ) {
            return WakeAction.RESTART_LOOP
        }
        return WakeAction.INTERRUPT_AND_RECONNECT
    }

    fun shouldScheduleWatchdogAlarm(
        listenerEnabled: Boolean,
        existingPendingIntentPresent: Boolean,
        nextScheduledElapsedMs: Long,
        nowElapsedMs: Long,
        intervalMs: Long = WATCHDOG_ALARM_INTERVAL_MS
    ): Boolean {
        if (!listenerEnabled) return false
        if (!existingPendingIntentPresent) return true
        if (nextScheduledElapsedMs <= nowElapsedMs) return true
        return (nextScheduledElapsedMs - nowElapsedMs) > (intervalMs + 60_000L)
    }

    fun formatKeepaliveAge(ageMs: Long?): String {
        if (ageMs == null || ageMs < 0L) return "never"
        val totalSec = ageMs / 1000L
        return when {
            totalSec < 60L -> "${totalSec}s ago"
            totalSec < 3600L -> "${totalSec / 60L}m ${totalSec % 60L}s ago"
            else -> "${totalSec / 3600L}h ${(totalSec % 3600L) / 60L}m ago"
        }
    }

    fun formatHealthSummary(
        serviceAlive: Boolean,
        streamConnected: Boolean,
        streamStale: Boolean,
        keepaliveAgeMs: Long?,
        listenerEnabled: Boolean
    ): String {
        val alivePart = when {
            serviceAlive && streamStale -> "Service alive: Yes (stale — refreshing)"
            serviceAlive && streamConnected -> "Service alive: Yes (SSE active)"
            serviceAlive -> "Service alive: Yes (reconnecting)"
            listenerEnabled -> "Service alive: No (recovering)"
            else -> "Service alive: No"
        }
        return "$alivePart • Last keepalive: ${formatKeepaliveAge(keepaliveAgeMs)}"
    }
}

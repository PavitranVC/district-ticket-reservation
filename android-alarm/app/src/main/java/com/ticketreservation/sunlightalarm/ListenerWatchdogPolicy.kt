package com.ticketreservation.sunlightalarm

/**
 * Pure-Kotlin scheduling, state-transition, and retry decision helpers for
 * [ListenerWatchdogWorker], [ListenerRestartReceiver], and [NtfyListenerService] network recovery.
 *
 * Kept free of Android framework types so every edge case runs directly in JVM unit tests.
 */
object ListenerWatchdogPolicy {
    const val PERIODIC_WORK_NAME = "ntfy_listener_watchdog_periodic"
    const val IMMEDIATE_WORK_NAME = "ntfy_listener_watchdog_immediate"
    const val WORK_TAG = "ntfy_listener_watchdog"
    const val PERIODIC_WORK_TAG = "ntfy_listener_watchdog_periodic_tag"
    const val IMMEDIATE_WORK_TAG = "ntfy_listener_watchdog_immediate_tag"

    const val PERIODIC_INTERVAL_MINUTES = 15L
    const val WATCHDOG_ALARM_INTERVAL_MS = PERIODIC_INTERVAL_MINUTES * 60_000L
    const val BACKOFF_DELAY_SECONDS = 30L
    const val MAX_FAST_RETRY_ATTEMPTS = 5
    const val MAX_BACKOFF_DELAY_MS = WATCHDOG_ALARM_INTERVAL_MS
    const val SSE_READ_TIMEOUT_MS = 55_000
    const val SSE_CATCHUP_MAX_CLOCK_SKEW_MS = 12 * 60_000L
    const val RECONNECT_GAP_POLL_THRESHOLD_MS = 120_000L
    const val RECOVERY_POLL_COOLDOWN_MS = 30_000L
    const val POLL_LOOKBACK_WINDOW = "15m"
    const val POLL_MAX_CLOCK_SKEW_MS = 16 * 60_000L
    const val TASK_REMOVED_ALARM_DELAY_MS = 2_000L
    const val FGS_BLOCKED_RETRY_DELAY_MS = 60_000L
    const val STALE_STREAM_TIMEOUT_MS = 65_000L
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
        RETRY_BACKOFF,
        REARM_CAPPED_WATCHDOG,
        CANCEL_DISABLED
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

    fun computeCappedBackoffMs(runAttemptCount: Int): Long {
        val safeAttempt = runAttemptCount.coerceIn(0, 10)
        val baseMs = BACKOFF_DELAY_SECONDS * 1_000L
        return (baseMs shl safeAttempt).coerceAtMost(MAX_BACKOFF_DELAY_MS)
    }

    fun evaluateStartFailure(
        outcome: ServiceStartOutcome,
        runAttemptCount: Int,
        listenerEnabled: Boolean = true,
        isPeriodicWork: Boolean = false
    ): StartFailureDecision {
        if (!listenerEnabled) {
            return StartFailureDecision.CANCEL_DISABLED
        }
        if (outcome == ServiceStartOutcome.STARTED || isPeriodicWork) {
            return StartFailureDecision.REARM_CAPPED_WATCHDOG
        }
        return if (runAttemptCount < MAX_FAST_RETRY_ATTEMPTS) {
            StartFailureDecision.RETRY_BACKOFF
        } else {
            StartFailureDecision.REARM_CAPPED_WATCHDOG
        }
    }

    fun isWatchdogKeptAlive(decision: StartFailureDecision): Boolean =
        decision == StartFailureDecision.RETRY_BACKOFF || decision == StartFailureDecision.REARM_CAPPED_WATCHDOG

    fun shouldRunFallbackPoll(
        listenerEnabled: Boolean,
        serviceRunning: Boolean,
        streamConnected: Boolean,
        streamStale: Boolean,
        keepaliveAgeMs: Long?,
        stalePollThresholdMs: Long = SSE_READ_TIMEOUT_MS.toLong()
    ): Boolean {
        if (!listenerEnabled) return false
        if (!serviceRunning) return true
        if (!streamConnected || streamStale) return true
        if (keepaliveAgeMs != null && keepaliveAgeMs >= stalePollThresholdMs) return true
        return false
    }

    fun shouldRunRecoveryPollOnReconnect(
        startupRecoveryPollDone: Boolean,
        keepaliveAgeMs: Long?,
        startupPollThresholdMs: Long = 25_000L,
        reconnectGapThresholdMs: Long = RECONNECT_GAP_POLL_THRESHOLD_MS,
        lastRecoveryPollElapsedMs: Long = 0L,
        nowElapsedMs: Long = 0L,
        cooldownMs: Long = RECOVERY_POLL_COOLDOWN_MS
    ): Boolean {
        if (lastRecoveryPollElapsedMs > 0L && nowElapsedMs > 0L) {
            val elapsedSinceLastPoll = (nowElapsedMs - lastRecoveryPollElapsedMs).coerceAtLeast(0L)
            if (elapsedSinceLastPoll < cooldownMs) {
                return false
            }
        }
        if (!startupRecoveryPollDone) {
            return keepaliveAgeMs == null || keepaliveAgeMs >= startupPollThresholdMs
        }
        return keepaliveAgeMs != null && keepaliveAgeMs > reconnectGapThresholdMs
    }

    fun formatBlockedStatusDetail(
        batteryUnrestricted: Boolean,
        errorName: String
    ): String = if (!batteryUnrestricted) {
        "Background FGS blocked ($errorName) because Battery is not Unrestricted — 15m poll=1 fallback active. Set Battery Unrestricted or enable FCM Bridge."
    } else {
        "Background FGS deferred by OS ($errorName) — 15m poll=1 fallback & watchdog remain active."
    }

    fun formatWatchdogFailureLog(
        outcome: ServiceStartOutcome,
        batteryUnrestricted: Boolean,
        runAttemptCount: Int,
        decision: StartFailureDecision
    ): String = buildString {
        append("Watchdog failed to start NtfyListenerService (outcome=")
        append(outcome)
        append(", batteryUnrestricted=").append(batteryUnrestricted)
        append(", attempt=").append(runAttemptCount)
        append(", cappedBackoffSec=").append(computeCappedBackoffMs(runAttemptCount) / 1000L)
        if (outcome == ServiceStartOutcome.BLOCKED_FGS_NOT_ALLOWED && !batteryUnrestricted) {
            append(", hint='Battery Optimization is NOT Unrestricted; OS blocks background FGS starts'")
        }
        append(", nextAction=").append(
            when (decision) {
                StartFailureDecision.RETRY_BACKOFF -> "retry_backoff"
                StartFailureDecision.REARM_CAPPED_WATCHDOG -> "rearm_capped_watchdog_15m_with_poll"
                StartFailureDecision.CANCEL_DISABLED -> "cancel_disabled"
            }
        )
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

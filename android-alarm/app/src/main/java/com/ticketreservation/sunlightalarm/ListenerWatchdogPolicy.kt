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
    const val BACKOFF_DELAY_SECONDS = 30L
    const val MAX_RETRY_ATTEMPTS = 8
    const val TASK_REMOVED_ALARM_DELAY_MS = 2_000L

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
        hasActiveReader: Boolean
    ): Boolean = !wasValidated && hasInternet && isValidated && !hasActiveReader
}

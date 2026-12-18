package com.ticketreservation.sunlightalarm

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class ListenerWatchdogWorkerTest {

    @Test
    fun watchdogConstants_matchWorkManagerConstraintsAndIntervals() {
        assertEquals("ntfy_listener_watchdog_periodic", ListenerWatchdogPolicy.PERIODIC_WORK_NAME)
        assertEquals("ntfy_listener_watchdog_immediate", ListenerWatchdogPolicy.IMMEDIATE_WORK_NAME)
        assertEquals(15L, ListenerWatchdogPolicy.PERIODIC_INTERVAL_MINUTES)
        assertEquals(900_000L, ListenerWatchdogPolicy.WATCHDOG_ALARM_INTERVAL_MS)
        assertEquals(30L, ListenerWatchdogPolicy.BACKOFF_DELAY_SECONDS)
        assertEquals(2_000L, ListenerWatchdogPolicy.TASK_REMOVED_ALARM_DELAY_MS)
        assertEquals(60_000L, ListenerWatchdogPolicy.FGS_BLOCKED_RETRY_DELAY_MS)
        assertEquals(65_000L, ListenerWatchdogPolicy.STALE_STREAM_TIMEOUT_MS)
        assertEquals(55_000, ListenerWatchdogPolicy.SSE_READ_TIMEOUT_MS)
        assertEquals(45_000L, ListenerWatchdogPolicy.STALE_CONNECT_TIMEOUT_MS)
        assertEquals(60_000L, ListenerWatchdogPolicy.IN_PROCESS_HEARTBEAT_INTERVAL_MS)
        assertEquals(10_000L, ListenerWatchdogPolicy.WAKE_LOCK_HANDOFF_TIMEOUT_MS)
        assertEquals(5, ListenerWatchdogPolicy.MAX_FAST_RETRY_ATTEMPTS)
        assertEquals(900_000L, ListenerWatchdogPolicy.MAX_BACKOFF_DELAY_MS)
    }

    @Test
    fun periodicScheduleAction_enablesWhenListenerEnabledAndCancelsWhenStopped() {
        assertEquals(
            ListenerWatchdogPolicy.ScheduleAction.ENSURE_PERIODIC_KEEP,
            ListenerWatchdogPolicy.resolvePeriodicScheduleAction(listenerEnabled = true)
        )
        assertEquals(
            ListenerWatchdogPolicy.ScheduleAction.CANCEL_ALL,
            ListenerWatchdogPolicy.resolvePeriodicScheduleAction(listenerEnabled = false)
        )
    }

    @Test
    fun immediateReconnectTriggers_handleTaskRemovedDestroyAndBootCorrectly() {
        // onTaskRemoved must schedule even while service is still alive right before Recents kill
        assertTrue(ListenerWatchdogPolicy.shouldScheduleImmediateOnTaskRemoved(listenerEnabled = true))
        assertFalse(ListenerWatchdogPolicy.shouldScheduleImmediateOnTaskRemoved(listenerEnabled = false))

        // onDestroy schedules reconnect when listener is enabled unless promoteToForeground itself failed
        assertTrue(
            ListenerWatchdogPolicy.shouldScheduleImmediateOnDestroy(
                listenerEnabled = true,
                startForegroundFailed = false
            )
        )
        assertFalse(
            ListenerWatchdogPolicy.shouldScheduleImmediateOnDestroy(
                listenerEnabled = true,
                startForegroundFailed = true
            )
        )
        assertFalse(
            ListenerWatchdogPolicy.shouldScheduleImmediateOnDestroy(
                listenerEnabled = false,
                startForegroundFailed = false
            )
        )

        // BootCompletedReceiver schedules immediate WorkManager reconnect when direct FGS start is blocked/failed
        assertFalse(
            ListenerWatchdogPolicy.shouldScheduleImmediateOnBoot(
                listenerEnabled = true,
                startOutcome = ListenerWatchdogPolicy.ServiceStartOutcome.STARTED
            )
        )
        assertTrue(
            ListenerWatchdogPolicy.shouldScheduleImmediateOnBoot(
                listenerEnabled = true,
                startOutcome = ListenerWatchdogPolicy.ServiceStartOutcome.BLOCKED_FGS_NOT_ALLOWED
            )
        )
        assertTrue(
            ListenerWatchdogPolicy.shouldScheduleImmediateOnBoot(
                listenerEnabled = true,
                startOutcome = ListenerWatchdogPolicy.ServiceStartOutcome.FAILED
            )
        )
        assertFalse(
            ListenerWatchdogPolicy.shouldScheduleImmediateOnBoot(
                listenerEnabled = false,
                startOutcome = ListenerWatchdogPolicy.ServiceStartOutcome.BLOCKED_FGS_NOT_ALLOWED
            )
        )
    }

    @Test
    fun evaluateWatchdogWork_cancelsWakesOrStartsBasedOnState() {
        assertEquals(
            ListenerWatchdogPolicy.WatchdogWorkDecision.CANCEL_AND_SUCCEED,
            ListenerWatchdogPolicy.evaluateWatchdogWork(listenerEnabled = false, serviceRunning = false)
        )
        assertEquals(
            ListenerWatchdogPolicy.WatchdogWorkDecision.CANCEL_AND_SUCCEED,
            ListenerWatchdogPolicy.evaluateWatchdogWork(listenerEnabled = false, serviceRunning = true)
        )
        assertEquals(
            ListenerWatchdogPolicy.WatchdogWorkDecision.WAKE_RUNNING_SERVICE,
            ListenerWatchdogPolicy.evaluateWatchdogWork(listenerEnabled = true, serviceRunning = true)
        )
        assertEquals(
            ListenerWatchdogPolicy.WatchdogWorkDecision.START_SERVICE,
            ListenerWatchdogPolicy.evaluateWatchdogWork(listenerEnabled = true, serviceRunning = false)
        )
    }

    @Test
    fun evaluateStartFailure_usesCappedBackoffAndNeverAbandonsEnabledListener() {
        for (attempt in 0 until ListenerWatchdogPolicy.MAX_FAST_RETRY_ATTEMPTS) {
            val fgsDecision = ListenerWatchdogPolicy.evaluateStartFailure(
                outcome = ListenerWatchdogPolicy.ServiceStartOutcome.BLOCKED_FGS_NOT_ALLOWED,
                runAttemptCount = attempt
            )
            assertEquals(ListenerWatchdogPolicy.StartFailureDecision.RETRY_BACKOFF, fgsDecision)
            assertTrue(ListenerWatchdogPolicy.isWatchdogKeptAlive(fgsDecision))

            val failDecision = ListenerWatchdogPolicy.evaluateStartFailure(
                outcome = ListenerWatchdogPolicy.ServiceStartOutcome.FAILED,
                runAttemptCount = attempt
            )
            assertEquals(ListenerWatchdogPolicy.StartFailureDecision.RETRY_BACKOFF, failDecision)
            assertTrue(ListenerWatchdogPolicy.isWatchdogKeptAlive(failDecision))
        }

        // Attempts >= 8 (and beyond) re-arm capped periodic + AlarmManager watchdog, never failing permanently
        for (attempt in listOf(ListenerWatchdogPolicy.MAX_FAST_RETRY_ATTEMPTS, 8, 25, 288)) {
            val cappedDecision = ListenerWatchdogPolicy.evaluateStartFailure(
                outcome = ListenerWatchdogPolicy.ServiceStartOutcome.BLOCKED_FGS_NOT_ALLOWED,
                runAttemptCount = attempt
            )
            assertEquals(ListenerWatchdogPolicy.StartFailureDecision.REARM_CAPPED_WATCHDOG, cappedDecision)
            assertTrue(ListenerWatchdogPolicy.isWatchdogKeptAlive(cappedDecision))
            assertEquals(900_000L, ListenerWatchdogPolicy.computeCappedBackoffMs(attempt))
        }

        assertEquals(
            ListenerWatchdogPolicy.StartFailureDecision.CANCEL_DISABLED,
            ListenerWatchdogPolicy.evaluateStartFailure(
                outcome = ListenerWatchdogPolicy.ServiceStartOutcome.BLOCKED_FGS_NOT_ALLOWED,
                runAttemptCount = 0,
                listenerEnabled = false
            )
        )
    }

    @Test
    fun blockedDiagnosticMessages_highlightBatteryUnrestrictedRequirement() {
        val restrictedStatus = ListenerWatchdogPolicy.formatBlockedStatusDetail(
            batteryUnrestricted = false,
            errorName = "ForegroundServiceStartNotAllowedException"
        )
        assertTrue(restrictedStatus.contains("Battery is not Unrestricted"))
        assertTrue(restrictedStatus.contains("Set Battery Unrestricted"))

        val unrestrictedStatus = ListenerWatchdogPolicy.formatBlockedStatusDetail(
            batteryUnrestricted = true,
            errorName = "ForegroundServiceStartNotAllowedException"
        )
        assertTrue(unrestrictedStatus.contains("poll=1 fallback"))

        val failureLog = ListenerWatchdogPolicy.formatWatchdogFailureLog(
            outcome = ListenerWatchdogPolicy.ServiceStartOutcome.BLOCKED_FGS_NOT_ALLOWED,
            batteryUnrestricted = false,
            runAttemptCount = 1,
            decision = ListenerWatchdogPolicy.StartFailureDecision.RETRY_BACKOFF
        )
        assertTrue(failureLog.contains("batteryUnrestricted=false"))
        assertTrue(failureLog.contains("Battery Optimization is NOT Unrestricted"))
        assertTrue(failureLog.contains("nextAction=retry_backoff"))
    }

    @Test
    fun networkCallbackHelpers_interruptStaleSocketsAndWakeOnValidationTransition() {
        // No active connection -> do not interrupt
        assertFalse(
            ListenerWatchdogPolicy.shouldInterruptActiveSocketOnAvailable(
                hasActiveConnection = false,
                activeConnectionNetworkHandle = null,
                availableNetworkHandle = 42L
            )
        )
        // Active connection bound to null (started while offline) and network 42 arrives -> interrupt
        assertTrue(
            ListenerWatchdogPolicy.shouldInterruptActiveSocketOnAvailable(
                hasActiveConnection = true,
                activeConnectionNetworkHandle = null,
                availableNetworkHandle = 42L
            )
        )
        // Active connection switched from network 10 (Wi-Fi) to 42 (cellular) -> interrupt
        assertTrue(
            ListenerWatchdogPolicy.shouldInterruptActiveSocketOnAvailable(
                hasActiveConnection = true,
                activeConnectionNetworkHandle = 10L,
                availableNetworkHandle = 42L
            )
        )
        // Already bound to the exact same network 42 -> keep live SSE socket intact
        assertFalse(
            ListenerWatchdogPolicy.shouldInterruptActiveSocketOnAvailable(
                hasActiveConnection = true,
                activeConnectionNetworkHandle = 42L,
                availableNetworkHandle = 42L
            )
        )

        // Capabilities transition unvalidated -> validated with no active reader wakes reconnect
        assertTrue(
            ListenerWatchdogPolicy.shouldWakeOnCapabilitiesChanged(
                wasValidated = false,
                hasInternet = true,
                isValidated = true,
                hasActiveReader = false
            )
        )
        // Already validated or already streaming -> do not issue redundant wakeups
        assertFalse(
            ListenerWatchdogPolicy.shouldWakeOnCapabilitiesChanged(
                wasValidated = true,
                hasInternet = true,
                isValidated = true,
                hasActiveReader = false
            )
        )
        assertFalse(
            ListenerWatchdogPolicy.shouldWakeOnCapabilitiesChanged(
                wasValidated = false,
                hasInternet = true,
                isValidated = true,
                hasActiveReader = true
            )
        )
        assertTrue(
            ListenerWatchdogPolicy.shouldWakeOnCapabilitiesChanged(
                wasValidated = false,
                hasInternet = true,
                isValidated = true,
                hasActiveReader = true,
                streamStale = true
            )
        )
    }

    @Test
    fun isStreamStale_detectsDeadSocketOnlyWhenOnlineActiveAndPastThreshold() {
        val t0 = 1_000_000L
        assertFalse(
            ListenerWatchdogPolicy.isStreamStale(
                hasUsableNetwork = false,
                hasActiveReader = true,
                lastStreamActivityElapsedMs = t0,
                nowElapsedMs = t0 + 300_000L
            )
        )
        assertFalse(
            ListenerWatchdogPolicy.isStreamStale(
                hasUsableNetwork = true,
                hasActiveReader = false,
                lastStreamActivityElapsedMs = t0,
                nowElapsedMs = t0 + 300_000L
            )
        )
        assertFalse(
            ListenerWatchdogPolicy.isStreamStale(
                hasUsableNetwork = true,
                hasActiveReader = true,
                lastStreamActivityElapsedMs = 0L,
                nowElapsedMs = t0 + 300_000L
            )
        )
        assertFalse(
            ListenerWatchdogPolicy.isStreamStale(
                hasUsableNetwork = true,
                hasActiveReader = true,
                lastStreamActivityElapsedMs = t0,
                nowElapsedMs = t0 + 64_999L
            )
        )
        assertTrue(
            ListenerWatchdogPolicy.isStreamStale(
                hasUsableNetwork = true,
                hasActiveReader = true,
                lastStreamActivityElapsedMs = t0,
                nowElapsedMs = t0 + 65_000L
            )
        )
    }

    @Test
    fun evaluateWakeAction_handlesDeadWorkerBackoffStaleSocketAndEscalation() {
        val base = 500_000L

        assertEquals(
            ListenerWatchdogPolicy.WakeAction.RESTART_LOOP,
            ListenerWatchdogPolicy.evaluateWakeAction(
                hasUsableNetwork = true,
                workerAlive = false,
                hasActiveConnection = false,
                hasActiveReader = false,
                activeConnectionNetworkHandle = null,
                currentNetworkHandle = 10L,
                lastStreamActivityElapsedMs = base,
                connectAttemptStartedElapsedMs = 0L,
                nowElapsedMs = base + 5_000L
            )
        )

        // Offline with lingering socket closes socket cleanly; offline without socket stays idle
        assertEquals(
            ListenerWatchdogPolicy.WakeAction.INTERRUPT_AND_RECONNECT,
            ListenerWatchdogPolicy.evaluateWakeAction(
                hasUsableNetwork = false,
                workerAlive = true,
                hasActiveConnection = true,
                hasActiveReader = true,
                activeConnectionNetworkHandle = 10L,
                currentNetworkHandle = null,
                lastStreamActivityElapsedMs = base,
                connectAttemptStartedElapsedMs = 0L,
                nowElapsedMs = base + 5_000L
            )
        )
        assertEquals(
            ListenerWatchdogPolicy.WakeAction.NONE,
            ListenerWatchdogPolicy.evaluateWakeAction(
                hasUsableNetwork = false,
                workerAlive = true,
                hasActiveConnection = false,
                hasActiveReader = false,
                activeConnectionNetworkHandle = null,
                currentNetworkHandle = null,
                lastStreamActivityElapsedMs = base,
                connectAttemptStartedElapsedMs = 0L,
                nowElapsedMs = base + 300_000L
            )
        )

        // Online while sleeping in backoff wait -> wake backoff immediately
        assertEquals(
            ListenerWatchdogPolicy.WakeAction.WAKE_BACKOFF,
            ListenerWatchdogPolicy.evaluateWakeAction(
                hasUsableNetwork = true,
                workerAlive = true,
                hasActiveConnection = false,
                hasActiveReader = false,
                activeConnectionNetworkHandle = null,
                currentNetworkHandle = 10L,
                lastStreamActivityElapsedMs = base,
                connectAttemptStartedElapsedMs = 0L,
                nowElapsedMs = base + 10_000L
            )
        )

        // Online mid-connect: fresh connect waits, hung >= 45s restarts loop
        assertEquals(
            ListenerWatchdogPolicy.WakeAction.NONE,
            ListenerWatchdogPolicy.evaluateWakeAction(
                hasUsableNetwork = true,
                workerAlive = true,
                hasActiveConnection = true,
                hasActiveReader = false,
                activeConnectionNetworkHandle = 10L,
                currentNetworkHandle = 10L,
                lastStreamActivityElapsedMs = base,
                connectAttemptStartedElapsedMs = base,
                nowElapsedMs = base + 10_000L
            )
        )
        assertEquals(
            ListenerWatchdogPolicy.WakeAction.RESTART_LOOP,
            ListenerWatchdogPolicy.evaluateWakeAction(
                hasUsableNetwork = true,
                workerAlive = true,
                hasActiveConnection = true,
                hasActiveReader = false,
                activeConnectionNetworkHandle = 10L,
                currentNetworkHandle = 10L,
                lastStreamActivityElapsedMs = base,
                connectAttemptStartedElapsedMs = base,
                nowElapsedMs = base + 45_000L
            )
        )

        // Online streaming on same network: healthy (< 120s) stays NONE; stale (>= 120s) interrupts!
        assertEquals(
            ListenerWatchdogPolicy.WakeAction.NONE,
            ListenerWatchdogPolicy.evaluateWakeAction(
                hasUsableNetwork = true,
                workerAlive = true,
                hasActiveConnection = true,
                hasActiveReader = true,
                activeConnectionNetworkHandle = 10L,
                currentNetworkHandle = 10L,
                lastStreamActivityElapsedMs = base,
                connectAttemptStartedElapsedMs = 0L,
                nowElapsedMs = base + 45_000L
            )
        )
        assertEquals(
            ListenerWatchdogPolicy.WakeAction.INTERRUPT_AND_RECONNECT,
            ListenerWatchdogPolicy.evaluateWakeAction(
                hasUsableNetwork = true,
                workerAlive = true,
                hasActiveConnection = true,
                hasActiveReader = true,
                activeConnectionNetworkHandle = 10L,
                currentNetworkHandle = 10L,
                lastStreamActivityElapsedMs = base,
                connectAttemptStartedElapsedMs = 0L,
                nowElapsedMs = base + 120_000L
            )
        )

        // Escalate to full loop restart if force-disconnect failed to unblock within 20s
        assertEquals(
            ListenerWatchdogPolicy.WakeAction.RESTART_LOOP,
            ListenerWatchdogPolicy.evaluateWakeAction(
                hasUsableNetwork = true,
                workerAlive = true,
                hasActiveConnection = true,
                hasActiveReader = true,
                activeConnectionNetworkHandle = 10L,
                currentNetworkHandle = 10L,
                lastStreamActivityElapsedMs = base,
                connectAttemptStartedElapsedMs = 0L,
                nowElapsedMs = base + 150_000L,
                lastForceDisconnectElapsedMs = base + 125_000L
            )
        )

        // If stream did recover after prior force-disconnect and later went stale again, interrupt first
        assertEquals(
            ListenerWatchdogPolicy.WakeAction.INTERRUPT_AND_RECONNECT,
            ListenerWatchdogPolicy.evaluateWakeAction(
                hasUsableNetwork = true,
                workerAlive = true,
                hasActiveConnection = true,
                hasActiveReader = true,
                activeConnectionNetworkHandle = 10L,
                currentNetworkHandle = 10L,
                lastStreamActivityElapsedMs = base + 200_000L,
                connectAttemptStartedElapsedMs = 0L,
                nowElapsedMs = base + 330_000L,
                lastForceDisconnectElapsedMs = base + 125_000L
            )
        )
    }

    @Test
    fun shouldScheduleWatchdogAlarm_handlesDisabledRestartedAndValidSchedules() {
        val now = 1_000_000L
        assertFalse(
            ListenerWatchdogPolicy.shouldScheduleWatchdogAlarm(
                listenerEnabled = false,
                existingPendingIntentPresent = false,
                nextScheduledElapsedMs = 0L,
                nowElapsedMs = now
            )
        )
        assertTrue(
            ListenerWatchdogPolicy.shouldScheduleWatchdogAlarm(
                listenerEnabled = true,
                existingPendingIntentPresent = false,
                nextScheduledElapsedMs = now + 600_000L,
                nowElapsedMs = now
            )
        )
        // After process death, PendingIntent may exist in AMS while in-memory nextScheduledElapsedMs is 0 -> reschedule!
        assertTrue(
            ListenerWatchdogPolicy.shouldScheduleWatchdogAlarm(
                listenerEnabled = true,
                existingPendingIntentPresent = true,
                nextScheduledElapsedMs = 0L,
                nowElapsedMs = now
            )
        )
        // Expired -> reschedule
        assertTrue(
            ListenerWatchdogPolicy.shouldScheduleWatchdogAlarm(
                listenerEnabled = true,
                existingPendingIntentPresent = true,
                nextScheduledElapsedMs = now,
                nowElapsedMs = now
            )
        )
        // Already armed within interval -> keep existing deadline
        assertFalse(
            ListenerWatchdogPolicy.shouldScheduleWatchdogAlarm(
                listenerEnabled = true,
                existingPendingIntentPresent = true,
                nextScheduledElapsedMs = now + 600_000L,
                nowElapsedMs = now
            )
        )
        // Far-future anomaly -> reschedule
        assertTrue(
            ListenerWatchdogPolicy.shouldScheduleWatchdogAlarm(
                listenerEnabled = true,
                existingPendingIntentPresent = true,
                nextScheduledElapsedMs = now + 2_000_000L,
                nowElapsedMs = now
            )
        )
    }

    @Test
    fun keepaliveAgeAndHealthSummary_formatsDiagnosticStringsClearly() {
        assertEquals("never", ListenerWatchdogPolicy.formatKeepaliveAge(null))
        assertEquals("never", ListenerWatchdogPolicy.formatKeepaliveAge(-50L))
        assertEquals("0s ago", ListenerWatchdogPolicy.formatKeepaliveAge(0L))
        assertEquals("44s ago", ListenerWatchdogPolicy.formatKeepaliveAge(44_999L))
        assertEquals("2m 5s ago", ListenerWatchdogPolicy.formatKeepaliveAge(125_000L))
        assertEquals("2h 2m ago", ListenerWatchdogPolicy.formatKeepaliveAge(7_320_000L))

        assertEquals(
            "Service alive: Yes (SSE active) • Last keepalive: 12s ago",
            ListenerWatchdogPolicy.formatHealthSummary(
                serviceAlive = true,
                streamConnected = true,
                streamStale = false,
                keepaliveAgeMs = 12_000L,
                listenerEnabled = true
            )
        )
        assertEquals(
            "Service alive: Yes (stale — refreshing) • Last keepalive: 2m 15s ago",
            ListenerWatchdogPolicy.formatHealthSummary(
                serviceAlive = true,
                streamConnected = true,
                streamStale = true,
                keepaliveAgeMs = 135_000L,
                listenerEnabled = true
            )
        )
        assertEquals(
            "Service alive: Yes (reconnecting) • Last keepalive: 35s ago",
            ListenerWatchdogPolicy.formatHealthSummary(
                serviceAlive = true,
                streamConnected = false,
                streamStale = false,
                keepaliveAgeMs = 35_000L,
                listenerEnabled = true
            )
        )
        assertEquals(
            "Service alive: No (recovering) • Last keepalive: 15m 2s ago",
            ListenerWatchdogPolicy.formatHealthSummary(
                serviceAlive = false,
                streamConnected = false,
                streamStale = false,
                keepaliveAgeMs = 902_000L,
                listenerEnabled = true
            )
        )
        assertEquals(
            "Service alive: No • Last keepalive: never",
            ListenerWatchdogPolicy.formatHealthSummary(
                serviceAlive = false,
                streamConnected = false,
                streamStale = false,
                keepaliveAgeMs = null,
                listenerEnabled = false
            )
        )
    }
}

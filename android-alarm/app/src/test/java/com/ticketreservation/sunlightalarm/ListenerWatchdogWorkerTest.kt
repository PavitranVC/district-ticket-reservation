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
        assertEquals(30L, ListenerWatchdogPolicy.BACKOFF_DELAY_SECONDS)
        assertEquals(2_000L, ListenerWatchdogPolicy.TASK_REMOVED_ALARM_DELAY_MS)
        assertTrue(ListenerWatchdogPolicy.MAX_RETRY_ATTEMPTS >= 1)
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
    fun evaluateStartFailure_retriesUntilMaxAttemptsThenDefersToPeriodicWatchdog() {
        for (attempt in 0 until ListenerWatchdogPolicy.MAX_RETRY_ATTEMPTS) {
            assertEquals(
                ListenerWatchdogPolicy.StartFailureDecision.RETRY,
                ListenerWatchdogPolicy.evaluateStartFailure(
                    outcome = ListenerWatchdogPolicy.ServiceStartOutcome.BLOCKED_FGS_NOT_ALLOWED,
                    runAttemptCount = attempt
                )
            )
            assertEquals(
                ListenerWatchdogPolicy.StartFailureDecision.RETRY,
                ListenerWatchdogPolicy.evaluateStartFailure(
                    outcome = ListenerWatchdogPolicy.ServiceStartOutcome.FAILED,
                    runAttemptCount = attempt
                )
            )
        }

        assertEquals(
            ListenerWatchdogPolicy.StartFailureDecision.STOP_RETRIES_KEEP_PERIODIC,
            ListenerWatchdogPolicy.evaluateStartFailure(
                outcome = ListenerWatchdogPolicy.ServiceStartOutcome.BLOCKED_FGS_NOT_ALLOWED,
                runAttemptCount = ListenerWatchdogPolicy.MAX_RETRY_ATTEMPTS
            )
        )
        assertEquals(
            ListenerWatchdogPolicy.StartFailureDecision.STOP_RETRIES_KEEP_PERIODIC,
            ListenerWatchdogPolicy.evaluateStartFailure(
                outcome = ListenerWatchdogPolicy.ServiceStartOutcome.STARTED,
                runAttemptCount = 0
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
        assertTrue(unrestrictedStatus.contains("Watchdog will retry automatically"))

        val failureLog = ListenerWatchdogPolicy.formatWatchdogFailureLog(
            outcome = ListenerWatchdogPolicy.ServiceStartOutcome.BLOCKED_FGS_NOT_ALLOWED,
            batteryUnrestricted = false,
            runAttemptCount = 1,
            willRetry = true
        )
        assertTrue(failureLog.contains("batteryUnrestricted=false"))
        assertTrue(failureLog.contains("Battery Optimization is NOT Unrestricted"))
        assertTrue(failureLog.contains("nextAction=retry"))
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
    }
}

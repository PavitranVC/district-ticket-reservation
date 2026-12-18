package com.ticketreservation.sunlightalarm

import android.content.Context
import android.util.Log
import androidx.work.BackoffPolicy
import androidx.work.Constraints
import androidx.work.ExistingPeriodicWorkPolicy
import androidx.work.ExistingWorkPolicy
import androidx.work.NetworkType
import androidx.work.OneTimeWorkRequestBuilder
import androidx.work.PeriodicWorkRequestBuilder
import androidx.work.WorkManager
import androidx.work.Worker
import androidx.work.WorkerParameters
import androidx.work.workDataOf
import java.util.concurrent.TimeUnit

/**
 * OS-backed [WorkManager] watchdog (`JobScheduler` + [NetworkType.CONNECTED]) that wakes and
 * restarts [NtfyListenerService] the moment Wi-Fi or mobile data connects, after task removal,
 * or every 15 minutes while the listener is enabled.
 *
 * Never permanently gives up (`Result.failure()` is never returned for an enabled listener):
 * if Motorola/Android 15 blocks background FGS starts, it executes a fast one-shot HTTPS poll
 * (`poll=1&since=15m`) to catch missed alerts immediately and keeps periodic WorkManager +
 * Doze-capable [ListenerRestartReceiver] armed indefinitely at capped backoff.
 */
class ListenerWatchdogWorker(
    appContext: Context,
    params: WorkerParameters
) : Worker(appContext, params) {

    companion object {
        private const val TAG = "ListenerWatchdogWorker"
        private const val KEY_IS_IMMEDIATE = "is_immediate_watchdog"

        fun connectedConstraints(): Constraints = Constraints.Builder()
            .setRequiredNetworkType(NetworkType.CONNECTED)
            .build()

        fun ensureScheduled(context: Context) {
            val appContext = context.applicationContext
            when (ListenerWatchdogPolicy.resolvePeriodicScheduleAction(AlarmPreferences.isListenerEnabled(appContext))) {
                ListenerWatchdogPolicy.ScheduleAction.CANCEL_ALL -> {
                    cancel(appContext)
                    return
                }
                ListenerWatchdogPolicy.ScheduleAction.ENSURE_PERIODIC_KEEP -> Unit
            }

            try {
                val request = PeriodicWorkRequestBuilder<ListenerWatchdogWorker>(
                    ListenerWatchdogPolicy.PERIODIC_INTERVAL_MINUTES,
                    TimeUnit.MINUTES
                )
                    .setConstraints(connectedConstraints())
                    .setBackoffCriteria(
                        BackoffPolicy.EXPONENTIAL,
                        ListenerWatchdogPolicy.BACKOFF_DELAY_SECONDS,
                        TimeUnit.SECONDS
                    )
                    .addTag(ListenerWatchdogPolicy.WORK_TAG)
                    .addTag(ListenerWatchdogPolicy.PERIODIC_WORK_TAG)
                    .setInputData(workDataOf(KEY_IS_IMMEDIATE to false))
                    .build()

                WorkManager.getInstance(appContext).enqueueUniquePeriodicWork(
                    ListenerWatchdogPolicy.PERIODIC_WORK_NAME,
                    ExistingPeriodicWorkPolicy.UPDATE,
                    request
                )
            } catch (e: Exception) {
                Log.e(TAG, "Failed to schedule periodic listener watchdog", e)
            }
            ListenerRestartReceiver.ensureWatchdogAlarm(appContext)
        }

        fun scheduleImmediateReconnect(context: Context, initialDelayMs: Long = 0L) {
            val appContext = context.applicationContext
            if (!AlarmPreferences.isListenerEnabled(appContext)) {
                return
            }

            ensureScheduled(appContext)

            try {
                val builder = OneTimeWorkRequestBuilder<ListenerWatchdogWorker>()
                    .setConstraints(connectedConstraints())
                    .setBackoffCriteria(
                        BackoffPolicy.EXPONENTIAL,
                        ListenerWatchdogPolicy.BACKOFF_DELAY_SECONDS,
                        TimeUnit.SECONDS
                    )
                    .addTag(ListenerWatchdogPolicy.WORK_TAG)
                    .addTag(ListenerWatchdogPolicy.IMMEDIATE_WORK_TAG)
                    .setInputData(workDataOf(KEY_IS_IMMEDIATE to true))
                if (initialDelayMs > 0L) {
                    builder.setInitialDelay(initialDelayMs, TimeUnit.MILLISECONDS)
                }
                val request = builder.build()

                WorkManager.getInstance(appContext).enqueueUniqueWork(
                    ListenerWatchdogPolicy.IMMEDIATE_WORK_NAME,
                    ExistingWorkPolicy.REPLACE,
                    request
                )
            } catch (e: Exception) {
                Log.e(TAG, "Failed to enqueue immediate listener reconnect worker", e)
            }
        }

        fun cancel(context: Context) {
            val appContext = context.applicationContext
            ListenerRestartReceiver.cancelAll(appContext)
            try {
                val wm = WorkManager.getInstance(appContext)
                wm.cancelUniqueWork(ListenerWatchdogPolicy.PERIODIC_WORK_NAME)
                wm.cancelUniqueWork(ListenerWatchdogPolicy.IMMEDIATE_WORK_NAME)
                wm.cancelAllWorkByTag(ListenerWatchdogPolicy.WORK_TAG)
            } catch (e: Exception) {
                Log.w(TAG, "Failed to cancel listener watchdog work", e)
            }
        }
    }

    override fun doWork(): Result {
        val appContext = applicationContext
        val enabled = AlarmPreferences.isListenerEnabled(appContext)
        val running = NtfyListenerService.isRunning()
        val streamConnected = NtfyListenerService.isStreamConnected()
        val streamStale = NtfyListenerService.isStreamStaleNow()
        val keepaliveAgeMs = NtfyListenerService.getLastKeepaliveAgeMs(appContext)

        return when (ListenerWatchdogPolicy.evaluateWatchdogWork(enabled, running)) {
            ListenerWatchdogPolicy.WatchdogWorkDecision.CANCEL_AND_SUCCEED -> {
                Log.i(TAG, "Listener disabled; cancelling watchdog schedules")
                cancel(appContext)
                Result.success()
            }

            ListenerWatchdogPolicy.WatchdogWorkDecision.WAKE_RUNNING_SERVICE -> {
                ListenerRestartReceiver.ensureWatchdogAlarm(appContext)
                NtfyListenerService.acquireHandoffWakeLock(appContext)
                NtfyListenerService.wakeIfRunning()
                if (ListenerWatchdogPolicy.shouldRunFallbackPoll(
                        listenerEnabled = true,
                        serviceRunning = true,
                        streamConnected = streamConnected,
                        streamStale = streamStale,
                        keepaliveAgeMs = keepaliveAgeMs
                    )
                ) {
                    NtfyOneShotPoller.pollMissedAlerts(appContext)
                }
                Result.success()
            }

            ListenerWatchdogPolicy.WatchdogWorkDecision.START_SERVICE -> {
                Log.i(TAG, "Network connected & listener enabled; starting NtfyListenerService from watchdog")
                ListenerRestartReceiver.ensureWatchdogAlarm(appContext)
                NtfyListenerService.acquireHandoffWakeLock(appContext)
                val outcome = NtfyListenerService.startServiceWithOutcome(
                    context = appContext,
                    disableOnFailure = false
                )

                // Always perform a fast one-shot HTTPS poll (`poll=1&since=15m`) when recovering
                // from a stopped/blocked listener so missed alerts trigger immediately even if FGS is denied.
                NtfyOneShotPoller.pollMissedAlerts(appContext)

                if (outcome == ListenerWatchdogPolicy.ServiceStartOutcome.STARTED) {
                    return Result.success()
                }
                NtfyListenerService.releaseHandoffWakeLock()

                val batteryUnrestricted = NtfyListenerService.isIgnoringBatteryOptimizations(appContext)
                val isImmediateWork = inputData.getBoolean(KEY_IS_IMMEDIATE, false) ||
                    tags.contains(ListenerWatchdogPolicy.IMMEDIATE_WORK_TAG)
                val decision = ListenerWatchdogPolicy.evaluateStartFailure(
                    outcome = outcome,
                    runAttemptCount = runAttemptCount,
                    listenerEnabled = AlarmPreferences.isListenerEnabled(appContext),
                    isPeriodicWork = !isImmediateWork
                )
                Log.w(
                    TAG,
                    ListenerWatchdogPolicy.formatWatchdogFailureLog(
                        outcome = outcome,
                        batteryUnrestricted = batteryUnrestricted,
                        runAttemptCount = runAttemptCount,
                        decision = decision
                    )
                )

                when (decision) {
                    ListenerWatchdogPolicy.StartFailureDecision.CANCEL_DISABLED -> {
                        cancel(appContext)
                        Result.success()
                    }
                    ListenerWatchdogPolicy.StartFailureDecision.RETRY_BACKOFF -> {
                        ensureScheduled(appContext)
                        Result.retry()
                    }
                    ListenerWatchdogPolicy.StartFailureDecision.REARM_CAPPED_WATCHDOG -> {
                        ensureScheduled(appContext)
                        ListenerRestartReceiver.scheduleWatchdogAlarm(
                            appContext,
                            ListenerWatchdogPolicy.MAX_BACKOFF_DELAY_MS
                        )
                        Result.success()
                    }
                }
            }
        }
    }
}

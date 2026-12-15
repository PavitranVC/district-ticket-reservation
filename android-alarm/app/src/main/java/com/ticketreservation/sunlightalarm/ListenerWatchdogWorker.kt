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
import java.util.concurrent.TimeUnit

/**
 * OS-backed [WorkManager] watchdog (`JobScheduler` + [NetworkType.CONNECTED]) that wakes and
 * restarts [NtfyListenerService] the moment Wi-Fi or mobile data connects, after task removal,
 * or every 15 minutes while the listener is enabled.
 */
class ListenerWatchdogWorker(
    appContext: Context,
    params: WorkerParameters
) : Worker(appContext, params) {

    companion object {
        private const val TAG = "ListenerWatchdogWorker"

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
                    .build()

                WorkManager.getInstance(appContext).enqueueUniquePeriodicWork(
                    ListenerWatchdogPolicy.PERIODIC_WORK_NAME,
                    ExistingPeriodicWorkPolicy.KEEP,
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
                if (outcome == ListenerWatchdogPolicy.ServiceStartOutcome.STARTED) {
                    return Result.success()
                }
                NtfyListenerService.releaseHandoffWakeLock()

                val batteryUnrestricted = NtfyListenerService.isIgnoringBatteryOptimizations(appContext)
                val failureDecision = ListenerWatchdogPolicy.evaluateStartFailure(
                    outcome = outcome,
                    runAttemptCount = runAttemptCount
                )
                val willRetry = failureDecision == ListenerWatchdogPolicy.StartFailureDecision.RETRY
                Log.w(
                    TAG,
                    ListenerWatchdogPolicy.formatWatchdogFailureLog(
                        outcome = outcome,
                        batteryUnrestricted = batteryUnrestricted,
                        runAttemptCount = runAttemptCount,
                        willRetry = willRetry
                    )
                )
                if (willRetry) Result.retry() else Result.failure()
            }
        }
    }
}

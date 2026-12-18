package com.ticketreservation.sunlightalarm

import android.app.AlarmManager
import android.app.PendingIntent
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.os.PowerManager
import android.os.SystemClock
import android.util.Log
import java.util.concurrent.Executors
import java.util.concurrent.atomic.AtomicLong

/**
 * Non-exported Doze-capable [AlarmManager.setAndAllowWhileIdle] receiver serving three roles:
 * 1. Short backup restart after [NtfyListenerService.onTaskRemoved] / service destruction / OS timeout.
 * 2. Persistent 15-minute repeating Doze-immune heartbeat while the listener is enabled so
 *    Motorola App Standby / JobScheduler deferrals can never leave the SSE socket dead or unrecovered.
 * 3. Fast one-shot HTTPS fallback poll (`https://ntfy.sh/<topic>/json?poll=1&since=15m`) via
 *    [BroadcastReceiver.goAsync] whenever the foreground service cannot be started from background
 *    or the SSE stream was dead/stale on wakeup.
 */
class ListenerRestartReceiver : BroadcastReceiver() {

    companion object {
        private const val TAG = "ListenerRestartReceiver"
        private const val REQUEST_CODE_BACKUP = 3107
        private const val REQUEST_CODE_WATCHDOG = 3108
        private const val POLL_WAKE_LOCK_TIMEOUT_MS = 12_000L
        private const val POLL_CONNECT_TIMEOUT_MS = 4_500
        private const val POLL_READ_TIMEOUT_MS = 4_500

        const val ACTION_BACKUP_RESTART = "com.ticketreservation.sunlightalarm.BACKUP_RESTART"
        const val ACTION_WATCHDOG_HEARTBEAT = "com.ticketreservation.sunlightalarm.WATCHDOG_HEARTBEAT"

        private val nextWatchdogElapsedMs = AtomicLong(0L)
        private val pollExecutor = Executors.newSingleThreadExecutor { runnable ->
            Thread(runnable, "WatchdogPollReceiver").apply { isDaemon = true }
        }

        private fun createPendingIntent(
            context: Context,
            action: String,
            requestCode: Int,
            flags: Int
        ): PendingIntent? {
            val appContext = context.applicationContext
            val intent = Intent(appContext, ListenerRestartReceiver::class.java).apply {
                this.action = action
            }
            return PendingIntent.getBroadcast(
                appContext,
                requestCode,
                intent,
                flags or PendingIntent.FLAG_IMMUTABLE
            )
        }

        private fun scheduleAlarm(
            context: Context,
            action: String,
            requestCode: Int,
            delayMs: Long
        ): Long? {
            val appContext = context.applicationContext
            if (!AlarmPreferences.isListenerEnabled(appContext)) return null
            val am = appContext.getSystemService(Context.ALARM_SERVICE) as? AlarmManager ?: return null
            val pi = createPendingIntent(
                appContext,
                action,
                requestCode,
                PendingIntent.FLAG_UPDATE_CURRENT
            ) ?: return null
            val triggerAtMs = SystemClock.elapsedRealtime() + delayMs.coerceAtLeast(1_000L)
            return try {
                am.setAndAllowWhileIdle(AlarmManager.ELAPSED_REALTIME_WAKEUP, triggerAtMs, pi)
                triggerAtMs
            } catch (e: Exception) {
                Log.w(TAG, "Could not schedule AlarmManager $action", e)
                null
            }
        }

        private fun cancelAlarm(context: Context, action: String, requestCode: Int) {
            val appContext = context.applicationContext
            val am = appContext.getSystemService(Context.ALARM_SERVICE) as? AlarmManager
            val pi = createPendingIntent(
                appContext,
                action,
                requestCode,
                PendingIntent.FLAG_NO_CREATE
            ) ?: return
            try {
                am?.cancel(pi)
            } catch (e: Exception) {
                Log.d(TAG, "Ignoring $action cancel exception: ${e.message}")
            } finally {
                pi.cancel()
            }
        }

        fun scheduleBackupRestart(
            context: Context,
            delayMs: Long = ListenerWatchdogPolicy.TASK_REMOVED_ALARM_DELAY_MS
        ) {
            scheduleAlarm(context, ACTION_BACKUP_RESTART, REQUEST_CODE_BACKUP, delayMs)
        }

        fun cancelBackupRestart(context: Context) {
            cancelAlarm(context, ACTION_BACKUP_RESTART, REQUEST_CODE_BACKUP)
        }

        fun ensureWatchdogAlarm(context: Context) {
            val appContext = context.applicationContext
            val enabled = AlarmPreferences.isListenerEnabled(appContext)
            if (!enabled) {
                cancelWatchdogAlarm(appContext)
                return
            }
            val existingPi = createPendingIntent(
                appContext,
                ACTION_WATCHDOG_HEARTBEAT,
                REQUEST_CODE_WATCHDOG,
                PendingIntent.FLAG_NO_CREATE
            )
            val nowElapsed = SystemClock.elapsedRealtime()
            val shouldSchedule = ListenerWatchdogPolicy.shouldScheduleWatchdogAlarm(
                listenerEnabled = true,
                existingPendingIntentPresent = existingPi != null,
                nextScheduledElapsedMs = nextWatchdogElapsedMs.get(),
                nowElapsedMs = nowElapsed
            )
            if (shouldSchedule) {
                scheduleWatchdogAlarm(appContext)
            }
        }

        fun scheduleWatchdogAlarm(
            context: Context,
            delayMs: Long = ListenerWatchdogPolicy.WATCHDOG_ALARM_INTERVAL_MS
        ) {
            val triggerAt = scheduleAlarm(context, ACTION_WATCHDOG_HEARTBEAT, REQUEST_CODE_WATCHDOG, delayMs)
            if (triggerAt != null) {
                nextWatchdogElapsedMs.set(triggerAt)
            }
        }

        fun cancelWatchdogAlarm(context: Context) {
            nextWatchdogElapsedMs.set(0L)
            cancelAlarm(context, ACTION_WATCHDOG_HEARTBEAT, REQUEST_CODE_WATCHDOG)
        }

        fun cancelAll(context: Context) {
            cancelBackupRestart(context)
            cancelWatchdogAlarm(context)
        }
    }

    override fun onReceive(context: Context, intent: Intent?) {
        val action = intent?.action ?: return
        if (action != ACTION_BACKUP_RESTART && action != ACTION_WATCHDOG_HEARTBEAT) return

        val appContext = context.applicationContext
        if (!AlarmPreferences.isListenerEnabled(appContext)) {
            cancelAll(appContext)
            return
        }

        if (action == ACTION_WATCHDOG_HEARTBEAT) {
            scheduleWatchdogAlarm(appContext)
        } else {
            ensureWatchdogAlarm(appContext)
        }

        val wasServiceRunning = NtfyListenerService.isRunning()
        val wasStreamConnected = NtfyListenerService.isStreamConnected()
        val wasStreamStale = NtfyListenerService.isStreamStaleNow()
        val keepaliveAgeMs = NtfyListenerService.getLastKeepaliveAgeMs(appContext)

        NtfyListenerService.acquireHandoffWakeLock(appContext)
        ListenerWatchdogWorker.ensureScheduled(appContext)

        if (wasServiceRunning) {
            NtfyListenerService.wakeIfRunning()
            val needsPoll = ListenerWatchdogPolicy.shouldRunFallbackPoll(
                listenerEnabled = true,
                serviceRunning = true,
                streamConnected = wasStreamConnected,
                streamStale = wasStreamStale,
                keepaliveAgeMs = keepaliveAgeMs
            )
            if (needsPoll) {
                launchOneShotFallbackPoll(appContext)
            }
            return
        }

        val outcome = NtfyListenerService.startServiceWithOutcome(appContext, disableOnFailure = false)
        if (outcome != ListenerWatchdogPolicy.ServiceStartOutcome.STARTED) {
            NtfyListenerService.releaseHandoffWakeLock()
            Log.w(TAG, "Alarm watchdog ($action) could not start FGS immediately ($outcome); scheduling WorkManager & polling now")
            val retryDelayMs = if (outcome == ListenerWatchdogPolicy.ServiceStartOutcome.BLOCKED_FGS_NOT_ALLOWED) {
                ListenerWatchdogPolicy.FGS_BLOCKED_RETRY_DELAY_MS
            } else {
                0L
            }
            ListenerWatchdogWorker.scheduleImmediateReconnect(appContext, initialDelayMs = retryDelayMs)
        }
        launchOneShotFallbackPoll(appContext)
    }

    private fun launchOneShotFallbackPoll(appContext: Context) {
        val pendingResult: PendingResult? = try {
            goAsync()
        } catch (e: Exception) {
            Log.d(TAG, "goAsync unavailable: ${e.message}")
            null
        }
        val pm = appContext.getSystemService(Context.POWER_SERVICE) as? PowerManager
        val pollWakeLock = try {
            pm?.newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "SunlightAlarm:ReceiverPoll")?.apply {
                setReferenceCounted(false)
                acquire(POLL_WAKE_LOCK_TIMEOUT_MS)
            }
        } catch (e: Exception) {
            Log.w(TAG, "Failed to acquire ReceiverPoll wake lock", e)
            null
        }

        try {
            pollExecutor.execute {
                try {
                    NtfyOneShotPoller.pollMissedAlerts(
                        context = appContext,
                        connectTimeoutMs = POLL_CONNECT_TIMEOUT_MS,
                        readTimeoutMs = POLL_READ_TIMEOUT_MS
                    )
                } finally {
                    try {
                        if (pollWakeLock?.isHeld == true) {
                            pollWakeLock.release()
                        }
                    } catch (e: Exception) {
                        Log.d(TAG, "Ignoring ReceiverPoll wake lock release error: ${e.message}")
                    }
                    try {
                        pendingResult?.finish()
                    } catch (e: Exception) {
                        Log.d(TAG, "Ignoring PendingResult.finish error: ${e.message}")
                    }
                }
            }
        } catch (e: Exception) {
            Log.w(TAG, "Failed to enqueue one-shot poll executor task", e)
            try {
                if (pollWakeLock?.isHeld == true) {
                    pollWakeLock.release()
                }
            } catch (_: Exception) {}
            try {
                pendingResult?.finish()
            } catch (_: Exception) {}
        }
    }
}

package com.ticketreservation.sunlightalarm

import android.app.AlarmManager
import android.app.PendingIntent
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.os.SystemClock
import android.util.Log

/**
 * Non-exported backup restart receiver scheduled by [NtfyListenerService.onTaskRemoved]
 * so swiping the app out of Recents on aggressive OEM ROMs (such as Motorola) quickly
 * recovers the foreground listener even if process termination races WorkManager scheduling.
 */
class ListenerRestartReceiver : BroadcastReceiver() {

    companion object {
        private const val TAG = "ListenerRestartReceiver"
        private const val REQUEST_CODE = 3107
        const val ACTION_BACKUP_RESTART = "com.ticketreservation.sunlightalarm.BACKUP_RESTART"

        private fun createPendingIntent(context: Context, flags: Int): PendingIntent? {
            val appContext = context.applicationContext
            val intent = Intent(appContext, ListenerRestartReceiver::class.java).apply {
                action = ACTION_BACKUP_RESTART
            }
            return PendingIntent.getBroadcast(
                appContext,
                REQUEST_CODE,
                intent,
                flags or PendingIntent.FLAG_IMMUTABLE
            )
        }

        fun scheduleBackupRestart(
            context: Context,
            delayMs: Long = ListenerWatchdogPolicy.TASK_REMOVED_ALARM_DELAY_MS
        ) {
            val appContext = context.applicationContext
            if (!AlarmPreferences.isListenerEnabled(appContext)) return
            val am = appContext.getSystemService(Context.ALARM_SERVICE) as? AlarmManager ?: return
            val pi = createPendingIntent(appContext, PendingIntent.FLAG_UPDATE_CURRENT) ?: return
            val triggerAtMs = SystemClock.elapsedRealtime() + delayMs.coerceAtLeast(1_000L)
            try {
                am.setAndAllowWhileIdle(AlarmManager.ELAPSED_REALTIME_WAKEUP, triggerAtMs, pi)
            } catch (e: Exception) {
                Log.w(TAG, "Could not schedule AlarmManager backup restart", e)
            }
        }

        fun cancelBackupRestart(context: Context) {
            val appContext = context.applicationContext
            val am = appContext.getSystemService(Context.ALARM_SERVICE) as? AlarmManager ?: return
            val pi = createPendingIntent(appContext, PendingIntent.FLAG_NO_CREATE) ?: return
            try {
                am.cancel(pi)
            } catch (e: Exception) {
                Log.d(TAG, "Ignoring backup restart cancel exception: ${e.message}")
            } finally {
                pi.cancel()
            }
        }
    }

    override fun onReceive(context: Context, intent: Intent?) {
        if (intent?.action != ACTION_BACKUP_RESTART) return
        val appContext = context.applicationContext
        if (!AlarmPreferences.isListenerEnabled(appContext)) {
            return
        }

        ListenerWatchdogWorker.ensureScheduled(appContext)
        if (NtfyListenerService.isRunning()) {
            NtfyListenerService.wakeIfRunning()
            return
        }

        val outcome = NtfyListenerService.startServiceWithOutcome(appContext, disableOnFailure = false)
        if (outcome != ListenerWatchdogPolicy.ServiceStartOutcome.STARTED) {
            Log.w(TAG, "Backup restart could not start FGS immediately ($outcome); ensuring WorkManager reconnect")
            ListenerWatchdogWorker.scheduleImmediateReconnect(appContext)
        }
    }
}

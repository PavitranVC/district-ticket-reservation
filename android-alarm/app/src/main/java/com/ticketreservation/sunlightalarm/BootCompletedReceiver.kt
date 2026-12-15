package com.ticketreservation.sunlightalarm

import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.util.Log

class BootCompletedReceiver : BroadcastReceiver() {
    companion object {
        private const val TAG = "BootCompletedReceiver"
        private const val ACTION_QUICKBOOT_POWERON = "android.intent.action.QUICKBOOT_POWERON"
        private const val ACTION_HTC_QUICKBOOT_POWERON = "com.htc.intent.action.QUICKBOOT_POWERON"
    }

    override fun onReceive(context: Context, intent: Intent) {
        val action = intent.action ?: return
        if (action == Intent.ACTION_BOOT_COMPLETED ||
            action == Intent.ACTION_MY_PACKAGE_REPLACED ||
            action == ACTION_QUICKBOOT_POWERON ||
            action == ACTION_HTC_QUICKBOOT_POWERON
        ) {
            val appContext = context.applicationContext
            val enabled = AlarmPreferences.isListenerEnabled(appContext)
            if (enabled) {
                ListenerWatchdogWorker.ensureScheduled(appContext)
                ListenerRestartReceiver.ensureWatchdogAlarm(appContext)
                NtfyListenerService.acquireHandoffWakeLock(appContext)
                val outcome = NtfyListenerService.startServiceWithOutcome(
                    context = appContext,
                    disableOnFailure = false
                )
                if (ListenerWatchdogPolicy.shouldScheduleImmediateOnBoot(enabled, outcome)) {
                    NtfyListenerService.releaseHandoffWakeLock()
                    Log.w(
                        TAG,
                        "Auto-start on $action blocked/deferred ($outcome); scheduling WorkManager and backup alarm reconnect"
                    )
                    ListenerWatchdogWorker.scheduleImmediateReconnect(appContext)
                    ListenerRestartReceiver.scheduleBackupRestart(
                        appContext,
                        ListenerWatchdogPolicy.FGS_BLOCKED_RETRY_DELAY_MS
                    )
                }
            }
        }
    }
}

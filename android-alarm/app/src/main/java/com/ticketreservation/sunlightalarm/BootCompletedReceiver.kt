package com.ticketreservation.sunlightalarm

import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.util.Log

class BootCompletedReceiver : BroadcastReceiver() {
    companion object {
        private const val TAG = "BootCompletedReceiver"
    }

    override fun onReceive(context: Context, intent: Intent) {
        val action = intent.action ?: return
        if (action == Intent.ACTION_BOOT_COMPLETED || action == Intent.ACTION_MY_PACKAGE_REPLACED) {
            val appContext = context.applicationContext
            val enabled = AlarmPreferences.isListenerEnabled(appContext)
            if (enabled) {
                ListenerWatchdogWorker.ensureScheduled(appContext)
                val outcome = NtfyListenerService.startServiceWithOutcome(
                    context = appContext,
                    disableOnFailure = false
                )
                if (ListenerWatchdogPolicy.shouldScheduleImmediateOnBoot(enabled, outcome)) {
                    Log.w(
                        TAG,
                        "Auto-start on $action blocked/deferred ($outcome); scheduling WorkManager reconnect"
                    )
                    ListenerWatchdogWorker.scheduleImmediateReconnect(appContext)
                }
            }
        }
    }
}

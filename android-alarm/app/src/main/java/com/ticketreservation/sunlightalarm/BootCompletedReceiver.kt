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
            if (AlarmPreferences.isListenerEnabled(context)) {
                try {
                    NtfyListenerService.startService(context)
                } catch (e: Exception) {
                    Log.e(TAG, "Failed to auto-start NtfyListenerService on $action", e)
                    AlarmPreferences.setStatus(
                        context,
                        "START ERROR",
                        "Auto-start on $action blocked by OS (${e.javaClass.simpleName}). Open app to start listener."
                    )
                }
            }
        }
    }
}

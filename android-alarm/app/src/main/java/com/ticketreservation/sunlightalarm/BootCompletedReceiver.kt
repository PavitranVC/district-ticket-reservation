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
                val started = NtfyListenerService.startService(context, disableOnFailure = false)
                if (!started) {
                    Log.w(TAG, "Auto-start on $action could not launch foreground service immediately")
                }
            }
        }
    }
}

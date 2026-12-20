package com.ticketreservation.sunlightalarm

import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent

/**
 * Non-exported receiver triggered by the "Dismiss Alarm" action button on
 * [NtfyListenerService.NOTIFICATION_ID_ALARM] so heavy vibration can always be
 * silenced from the notification shade even if [AlarmActivity] is backgrounded.
 */
class AlarmDismissReceiver : BroadcastReceiver() {
    companion object {
        const val ACTION_DISMISS_ALARM = "com.ticketreservation.sunlightalarm.DISMISS_ALARM"
        const val EXTRA_ALERT_ID = "extra_alert_id"

        fun createIntent(context: Context, alertId: Long): Intent =
            Intent(context, AlarmDismissReceiver::class.java).apply {
                action = ACTION_DISMISS_ALARM
                putExtra(EXTRA_ALERT_ID, alertId)
            }
    }

    override fun onReceive(context: Context, intent: Intent?) {
        if (intent?.action != ACTION_DISMISS_ALARM) return
        val alertId = intent.getLongExtra(EXTRA_ALERT_ID, 0L)
        SunlightAlarmCoordinator.stopAlarm(context.applicationContext, alertId)
    }
}

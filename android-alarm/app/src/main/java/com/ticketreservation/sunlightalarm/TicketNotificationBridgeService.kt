package com.ticketreservation.sunlightalarm

import android.app.Notification
import android.app.NotificationManager
import android.content.ComponentName
import android.content.Context
import android.os.Build
import android.os.Bundle
import android.provider.Settings
import android.service.notification.NotificationListenerService
import android.service.notification.StatusBarNotification
import android.util.Log
import androidx.core.app.NotificationCompat
import java.util.concurrent.atomic.AtomicBoolean

/**
 * Optional Google FCM-backed fallback bridge via Android's [NotificationListenerService].
 *
 * Telegram, Discord, Pushover, and the official `ntfy` app receive high-priority FCM pushes
 * through Google Play Services (`com.google.android.gms`) even when Motorola / Android 15 Doze
 * kills or restricts background sockets. When enabled by the user, this service inspects incoming
 * notifications from those apps and triggers the full-screen silent Sunlight Alarm immediately.
 */
class TicketNotificationBridgeService : NotificationListenerService() {

    companion object {
        private const val TAG = "TicketNotifBridge"
        const val BRIDGE_MAX_NOTIFICATION_AGE_MS = BridgeDedupPolicy.MAX_NOTIFICATION_AGE_MS
        private val listenerConnected = AtomicBoolean(false)

        fun isListenerConnected(): Boolean = listenerConnected.get()

        fun componentName(context: Context): ComponentName =
            ComponentName(context.applicationContext, TicketNotificationBridgeService::class.java)

        fun isNotificationAccessGranted(context: Context): Boolean {
            val appContext = context.applicationContext
            val component = componentName(appContext)
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O_MR1) {
                val nm = appContext.getSystemService(Context.NOTIFICATION_SERVICE) as? NotificationManager
                if (nm != null) {
                    return try {
                        nm.isNotificationListenerAccessGranted(component)
                    } catch (e: Exception) {
                        Log.w(TAG, "isNotificationListenerAccessGranted failed; checking Settings.Secure", e)
                        hasEnabledListenerInSettings(appContext, component)
                    }
                }
            }
            return hasEnabledListenerInSettings(appContext, component)
        }

        private fun hasEnabledListenerInSettings(appContext: Context, component: ComponentName): Boolean {
            val enabled = try {
                Settings.Secure.getString(appContext.contentResolver, "enabled_notification_listeners")
            } catch (_: Exception) {
                null
            } ?: return false
            val full = component.flattenToString()
            val short = component.flattenToShortString()
            return enabled.split(':').any { entry ->
                val clean = entry.trim()
                clean.equals(full, ignoreCase = true) || clean.equals(short, ignoreCase = true)
            }
        }

        fun requestRebindIfGranted(context: Context) {
            val appContext = context.applicationContext
            if (!isNotificationAccessGranted(appContext) || isListenerConnected()) {
                return
            }
            try {
                requestRebind(componentName(appContext))
            } catch (e: Exception) {
                Log.w(TAG, "Failed to request NotificationListenerService rebind", e)
            }
        }
    }

    override fun onListenerConnected() {
        super.onListenerConnected()
        listenerConnected.set(true)
        Log.i(TAG, "TicketNotificationBridgeService connected to Android NotificationListener")
    }

    override fun onListenerDisconnected() {
        listenerConnected.set(false)
        Log.w(TAG, "TicketNotificationBridgeService disconnected")
        super.onListenerDisconnected()
    }

    override fun onNotificationPosted(sbn: StatusBarNotification?) {
        if (sbn == null) return
        val pkg = sbn.packageName ?: return
        if (!NotificationBridgeMatcher.isWatchedPackage(pkg)) return

        val notification = sbn.notification ?: return
        val flags = notification.flags
        val isOngoing = (flags and (Notification.FLAG_ONGOING_EVENT or Notification.FLAG_FOREGROUND_SERVICE)) != 0
        val isGroupSummary = (flags and Notification.FLAG_GROUP_SUMMARY) != 0
        if (isOngoing || isGroupSummary) return

        val extras = notification.extras
        val title = extractString(extras, Notification.EXTRA_TITLE_BIG)
            .ifBlank { extractString(extras, Notification.EXTRA_TITLE) }
        val text = extractString(extras, Notification.EXTRA_TEXT)
        val bigText = extractString(extras, Notification.EXTRA_BIG_TEXT)
        val subText = extractString(extras, Notification.EXTRA_SUB_TEXT)
        val conversationTitle = extractString(extras, Notification.EXTRA_CONVERSATION_TITLE)
        val textLines = extras?.getCharSequenceArray(Notification.EXTRA_TEXT_LINES)
            ?.mapNotNull { it?.toString()?.trim()?.takeIf { s -> s.isNotEmpty() } }
            ?.joinToString("\n")
            .orEmpty()
        val effectiveBigText = bigText.ifBlank { textLines }

        val messagingStyle = try {
            NotificationCompat.MessagingStyle.extractMessagingStyleFromNotification(notification)
        } catch (e: Exception) {
            Log.d(TAG, "Could not parse MessagingStyle extras: ${e.message}")
            null
        }
        val latestMessage = messagingStyle?.messages?.lastOrNull()
        val latestMessageText = latestMessage?.text?.toString()?.trim().orEmpty()
        val latestMessageSender = latestMessage?.person?.name?.toString()?.trim().orEmpty()
        val effectiveConversationTitle = conversationTitle.ifBlank {
            messagingStyle?.conversationTitle?.toString()?.trim().orEmpty()
        }
        val tickerText = notification.tickerText?.toString()?.trim().orEmpty()
        val effectiveMsgTimeMs = BridgeDedupPolicy.resolveEffectiveMessageTimeMs(
            latestMessageTimestampMs = latestMessage?.timestamp ?: 0L,
            notificationWhenMs = notification.`when`,
            postTimeMs = sbn.postTime
        )
        val nowMs = System.currentTimeMillis()
        if (BridgeDedupPolicy.isStaleNotification(effectiveMsgTimeMs, nowMs, BRIDGE_MAX_NOTIFICATION_AGE_MS)) {
            val ageSec = (nowMs - effectiveMsgTimeMs) / 1000L
            Log.i(TAG, "Ignoring stale notification refresh from $pkg (age=${ageSec}s, key=${sbn.key})")
            return
        }

        // If official ntfy app displays an encrypted v2 JSON envelope, decrypt & verify it directly
        if (pkg == "io.heckel.ntfy") {
            val rawCandidate = effectiveBigText.ifBlank { text }.trim()
            val hasStoredKey = AlarmPreferences.hasStoredAuthKey(this)
            val hasAuthKey = AlarmPreferences.getAuthKey(this).isNotEmpty()
            val requireSigned = AlarmPreferences.isRequireSignedAlerts(this)
            if (hasStoredKey && !hasAuthKey) {
                Log.w(TAG, "Dropped ntfy FCM bridge notification because stored auth key failed to unwrap")
                return
            }
            if (rawCandidate.startsWith("{") && hasAuthKey) {
                val decrypted = SunlightAlarmDispatcher.processNtfyEnvelopePayload(
                    context = this,
                    envelopeJson = rawCandidate,
                    maxClockSkewMs = ListenerWatchdogPolicy.POLL_MAX_CLOCK_SKEW_MS,
                    sourceLabel = "ntfy FCM Bridge"
                )
                if (decrypted != null) {
                    Log.i(TAG, "Triggered Sunlight Alarm via decrypted ntfy FCM bridge notification")
                } else if (requireSigned) {
                    Log.w(TAG, "Dropped unverified/replayed ntfy FCM bridge JSON envelope (requireSignedAlerts=true)")
                }
                if (decrypted != null || requireSigned) {
                    return
                }
            } else if (requireSigned && hasAuthKey) {
                Log.w(TAG, "Dropped unsigned plaintext ntfy FCM bridge notification (requireSignedAlerts=true)")
                return
            }
        }

        val input = NotificationBridgeInput(
            packageName = pkg,
            title = title,
            text = text,
            bigText = effectiveBigText,
            subText = subText,
            conversationTitle = effectiveConversationTitle,
            latestMessageText = latestMessageText,
            latestMessageSender = latestMessageSender,
            tickerText = tickerText,
            isOngoing = false,
            isGroupSummary = false,
            postTimeMs = sbn.postTime
        )

        val match = NotificationBridgeMatcher.match(input) ?: return
        val stableKey = BridgeDedupPolicy.buildStableEventKey(sbn.key, match.dedupSignature)
        val triggered = SunlightAlarmDispatcher.triggerBridgeAlarm(
            context = this,
            match = match,
            eventKey = stableKey,
            effectiveMsgTimeMs = effectiveMsgTimeMs,
            nowMs = nowMs
        )
        if (triggered) {
            Log.i(TAG, "Triggered Sunlight Alarm via ${match.sourceLabel} FCM bridge (marker=${match.matchedMarker})")
        }
    }

    private fun extractString(extras: Bundle?, key: String): String {
        if (extras == null) return ""
        return extras.getCharSequence(key)?.toString()?.trim().orEmpty()
    }
}

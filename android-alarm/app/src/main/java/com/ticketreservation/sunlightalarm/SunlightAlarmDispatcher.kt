package com.ticketreservation.sunlightalarm

import android.app.KeyguardManager
import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.Context
import android.content.Intent
import android.os.Build
import android.os.Handler
import android.os.Looper
import android.os.PowerManager
import android.util.Log
import androidx.core.app.NotificationCompat
import org.json.JSONObject
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale

/**
 * Process-wide alert verifier, deduplicator, and silent Sunlight Alarm launcher shared across:
 * - [NtfyListenerService] (live SSE stream)
 * - [NtfyOneShotPoller] (Doze / CGNAT recovery `?poll=1&since=15m` from WorkManager & AlarmManager)
 * - [TicketNotificationBridgeService] (FCM-backed Telegram/Pushover/Discord/ntfy NotificationListener)
 */
object SunlightAlarmDispatcher {

    private const val TAG = "SunlightAlarmDispatcher"
    private const val FSI_FALLBACK_DELAY_MS = 450L
    const val BRIDGE_DEDUP_WINDOW_MS = BridgeDedupPolicy.EVENT_KEY_DEDUP_WINDOW_MS
    const val BRIDGE_SIGNATURE_DEDUP_WINDOW_MS = BridgeDedupPolicy.SIGNATURE_DEDUP_WINDOW_MS
    private const val MAX_BRIDGE_CACHE_SIZE = BridgeDedupPolicy.MAX_CACHE_SIZE

    private val stateLock = Any()
    private val seenIds = LinkedHashSet<String>()
    private val nonceReplayCache = NonceReplayCache()
    private val seenBridgeEventKeys = LinkedHashMap<String, Long>()
    private val seenBridgeSignatures = LinkedHashMap<String, Long>()
    private val pendingFallbackRunnables = LinkedHashMap<Long, Runnable>()
    private var seededFromPrefs = false

    private val mainHandler by lazy { Handler(Looper.getMainLooper()) }
    private val checkoutUrlRegex = Regex("""(?:https|district)://[^\s<>"')\]]+""", RegexOption.IGNORE_CASE)

    fun ensureNotificationChannels(context: Context) {
        val appContext = context.applicationContext
        val nm = appContext.getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager

        val listenerChannel = NotificationChannel(
            NtfyListenerService.LISTENER_CHANNEL_ID,
            "ntfy Background Listener",
            NotificationManager.IMPORTANCE_LOW
        ).apply {
            description = "Keeps ntfy.sh ticket stream active in background"
            setSound(null, null)
            enableVibration(false)
            setShowBadge(false)
        }
        nm.createNotificationChannel(listenerChannel)

        val alarmChannel = NotificationChannel(
            NtfyListenerService.ALARM_CHANNEL_ID,
            "Silent Sunlight Alarm",
            NotificationManager.IMPORTANCE_HIGH
        ).apply {
            description = "Full-screen silent sunlight yellow/orange visual alarm"
            setSound(null, null)
            enableVibration(false)
            lockscreenVisibility = Notification.VISIBILITY_PUBLIC
            setBypassDnd(true)
        }
        nm.createNotificationChannel(alarmChannel)

        val trendsChannel = NotificationChannel(
            NtfyListenerService.SEAT_TRENDS_CHANNEL_ID,
            "Palazzo Seat Trends (Silent)",
            NotificationManager.IMPORTANCE_DEFAULT
        ).apply {
            description = "Silent default-priority Palazzo prime row reopen updates"
            setSound(null, null)
            enableVibration(false)
            setBypassDnd(false)
            setShowBadge(true)
        }
        nm.createNotificationChannel(trendsChannel)
    }

    private fun ensureSeededLocked(appContext: Context) {
        if (seededFromPrefs) return
        val persistedIds = AlarmPreferences.getRecentAlertIds(appContext)
        seenIds.clear()
        for (id in persistedIds) {
            seenIds.add(id)
        }
        trimSeenIdsLocked()
        nonceReplayCache.seed(AlarmPreferences.getSeenNonces(appContext))
        val persistedBridgeKeys = AlarmPreferences.getBridgeEventKeys(appContext)
        seenBridgeEventKeys.clear()
        seenBridgeEventKeys.putAll(persistedBridgeKeys)
        BridgeDedupPolicy.pruneAndTrim(
            seenBridgeEventKeys,
            nowMs = System.currentTimeMillis(),
            windowMs = BRIDGE_DEDUP_WINDOW_MS,
            maxSize = MAX_BRIDGE_CACHE_SIZE
        )
        seededFromPrefs = true
    }

    private fun trimSeenIdsLocked() {
        while (seenIds.size > AlertIdHistory.MAX_MEMORY_IDS) {
            val first = seenIds.first()
            seenIds.remove(first)
        }
    }

    fun processNtfyJsonLine(
        context: Context,
        jsonLine: String,
        maxClockSkewMs: Long = CryptoAuth.MAX_CLOCK_SKEW_MS,
        sourceLabel: String = "ntfy"
    ): NtfyAlarmPayload? {
        val appContext = context.applicationContext
        var timelineUpdate: JSONObject? = null
        var encryptedWhenUnpaired = false
        val payload = synchronized(stateLock) {
            ensureSeededLocked(appContext)
            val hasStoredAuthKey = AlarmPreferences.hasStoredAuthKey(appContext)
            val remotePin = AlarmPreferences.getRemotePin(appContext)
            val requireSigned = AlarmPreferences.isRequireSignedAlerts(appContext)
            val strictV2Only = AlarmPreferences.isStrictV2Only(appContext)
            val topic = AlarmPreferences.getTopic(appContext)
            val parsed = NtfyEventFilter.parseAndFilter(
                jsonLine = jsonLine,
                remotePin = remotePin,
                requireSignedAlerts = requireSigned,
                replayCache = nonceReplayCache,
                maxClockSkewMs = maxClockSkewMs,
                strictV2Only = strictV2Only,
                expectedTopic = topic,
                expectedChannel = "ntfy-alert",
                requireContextBinding = strictV2Only,
                hasStoredAuthKey = hasStoredAuthKey,
                onVerifiedNonce = { nonce -> AlarmPreferences.recordSeenNonce(appContext, nonce) },
                onTimelineUpdate = { msgId, obj ->
                    if (msgId.isBlank() || !seenIds.contains(msgId)) {
                        if (msgId.isNotBlank()) {
                            seenIds.add(msgId)
                            trimSeenIdsLocked()
                            AlarmPreferences.recordAlertId(appContext, msgId)
                        }
                        timelineUpdate = obj
                    }
                },
                onEncryptedWhenUnpaired = { encryptedWhenUnpaired = true }
            )
            if (parsed == null) {
                return@synchronized null
            }

            if (parsed.id.isNotBlank()) {
                if (seenIds.contains(parsed.id)) {
                    return@synchronized null
                }
                seenIds.add(parsed.id)
                trimSeenIdsLocked()
                AlarmPreferences.recordAlertId(appContext, parsed.id)
            }
            parsed
        }

        if (encryptedWhenUnpaired) {
            AlarmPreferences.setStatus(appContext, "UNPAIRED", "Encrypted alert received - pair this phone")
            AlarmPreferences.setLastEvent(appContext, "Encrypted alert received - pair this phone")
            appContext.sendBroadcast(
                Intent(NtfyListenerService.ACTION_STATUS_CHANGED).setPackage(appContext.packageName)
            )
            return null
        }

        val capturedTimeline = timelineUpdate
        if (capturedTimeline != null) {
            handleTimelineUpdate(appContext, capturedTimeline, sourceLabel)
            return null
        }
        if (payload == null) {
            return null
        }

        val ts = SimpleDateFormat("HH:mm:ss", Locale.getDefault()).format(Date())
        AlarmPreferences.setLastEvent(appContext, "Last alert ($ts via $sourceLabel): ${payload.title}")
        if (shouldRingAlarm(payload)) {
            triggerSilentSunlightAlarm(appContext, payload)
        } else {
            postSilentInfoNotification(appContext, payload)
        }
        return payload
    }

    fun processNtfyEnvelopePayload(
        context: Context,
        envelopeJson: String,
        maxClockSkewMs: Long = ListenerWatchdogPolicy.POLL_MAX_CLOCK_SKEW_MS,
        sourceLabel: String = "ntfy FCM Bridge"
    ): NtfyAlarmPayload? {
        val appContext = context.applicationContext
        var timelineUpdate: JSONObject? = null
        val payload = synchronized(stateLock) {
            ensureSeededLocked(appContext)
            val authKey = AlarmPreferences.getAuthKey(appContext)
            if (authKey.isEmpty()) return@synchronized null
            val strictV2Only = AlarmPreferences.isStrictV2Only(appContext)
            val topic = AlarmPreferences.getTopic(appContext)
            val verification = CryptoAuth.verifyEnvelope(
                envelopeJson = envelopeJson,
                secret = authKey,
                replayCache = nonceReplayCache,
                maxClockSkewMs = maxClockSkewMs,
                strictV2Only = strictV2Only,
                expectedTopic = topic,
                expectedChannel = "ntfy-alert",
                requireContextBinding = strictV2Only
            )
            if (!verification.valid || verification.payload == null) return@synchronized null
            AlarmPreferences.recordSeenNonce(appContext, verification.nonce)

            val payloadObj = verification.payload
            if (payloadObj.has("cmd")) return@synchronized null
            val payloadType = payloadObj.optString("type", "").trim()
            if (payloadType.equals("REMOTE_STATUS", ignoreCase = true)) {
                return@synchronized null
            }
            if (SeatTimelineStore.isTimelineUpdateType(payloadType)) {
                timelineUpdate = payloadObj
                return@synchronized null
            }

            val title = payloadObj.optString("title", "").trim().ifBlank { "Ticket Alert" }
            val message = payloadObj.optString("message", "").trim()
                .ifBlank { payloadObj.optString("body", "").trim() }
                .ifBlank { title }
            val priority = NtfyEventFilter.parsePriority(payloadObj.opt("priority"), 3)
            val clickUrl = payloadObj.optString("click", "").trim()
                .ifBlank { payloadObj.optString("clickUrl", "").trim() }
                .ifBlank { checkoutUrlRegex.find(message)?.value?.trimEnd('.', ',', ';', ':', '!', '?').orEmpty() }
                .let { DistrictDeepLinkHelper.sanitizeTargetUrl(it) }

            NtfyAlarmPayload(
                id = "",
                title = title,
                message = message,
                priority = priority,
                tags = listOf("ntfy-fcm"),
                clickUrl = clickUrl,
                authenticated = true
            )
        }

        val capturedTimeline = timelineUpdate
        if (capturedTimeline != null) {
            handleTimelineUpdate(appContext, capturedTimeline, sourceLabel)
            return null
        }
        if (payload == null) {
            return null
        }

        val ts = SimpleDateFormat("HH:mm:ss", Locale.getDefault()).format(Date())
        AlarmPreferences.setLastEvent(appContext, "Last alert ($ts via $sourceLabel): ${payload.title}")
        if (shouldRingAlarm(payload)) {
            triggerSilentSunlightAlarm(appContext, payload)
        } else {
            postSilentInfoNotification(appContext, payload)
        }
        return payload
    }

    private fun handleTimelineUpdate(
        appContext: Context,
        payloadObj: JSONObject,
        sourceLabel: String
    ) {
        val outcome = try {
            SeatTimelineStore.ingestUpdate(appContext, payloadObj)
        } catch (e: Exception) {
            Log.w(TAG, "Failed to persist SEAT_TIMELINE_UPDATE", e)
            return
        }
        if (!outcome.accepted) {
            if (outcome.throttled) {
                Log.d(TAG, "Throttled SEAT_TIMELINE_UPDATE for ${outcome.showKey} per sync window")
            }
            return
        }
        val ts = SimpleDateFormat("HH:mm:ss", Locale.getDefault()).format(Date())
        AlarmPreferences.setLastEvent(
            appContext,
            "Seat trend ($ts via $sourceLabel): ${outcome.showTitle}"
        )
        appContext.sendBroadcast(
            Intent(SeatTimelineStore.ACTION_TIMELINE_UPDATED)
                .setPackage(appContext.packageName)
                .putExtra(SeatTrendsActivity.EXTRA_SHOW_KEY, outcome.showKey)
        )
        appContext.sendBroadcast(
            Intent(NtfyListenerService.ACTION_STATUS_CHANGED).setPackage(appContext.packageName)
        )
        if (outcome.shouldPostSilentPrimeNotif) {
            postSilentPrimeRowNotification(appContext, outcome)
        }
    }

    private fun postSilentPrimeRowNotification(
        appContext: Context,
        outcome: SeatTimelineStore.TimelineIngestOutcome
    ) {
        ensureNotificationChannels(appContext)
        val openTrendsIntent = Intent(appContext, SeatTrendsActivity::class.java).apply {
            flags = Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_CLEAR_TOP or Intent.FLAG_ACTIVITY_SINGLE_TOP
            putExtra(SeatTrendsActivity.EXTRA_SHOW_KEY, outcome.showKey)
        }
        val pendingIntent = PendingIntent.getActivity(
            appContext,
            NtfyListenerService.NOTIFICATION_ID_TRENDS,
            openTrendsIntent,
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE
        )
        val seatsPreview = outcome.primeReopenedSeats.take(8).joinToString(", ") +
            if (outcome.primeReopenedSeats.size > 8) " (+${outcome.primeReopenedSeats.size - 8})" else ""
        val notification = NotificationCompat.Builder(appContext, NtfyListenerService.SEAT_TRENDS_CHANNEL_ID)
            .setSmallIcon(R.drawable.ic_sun_alarm)
            .setContentTitle("Prime Row Open: ${outcome.showTitle}")
            .setContentText("H/F/I seats available: $seatsPreview (tap for trends)")
            .setPriority(NotificationCompat.PRIORITY_DEFAULT)
            .setCategory(NotificationCompat.CATEGORY_STATUS)
            .setSilent(true)
            .setSound(null)
            .setOnlyAlertOnce(true)
            .setAutoCancel(true)
            .setContentIntent(pendingIntent)
            .build()
        try {
            val nm = appContext.getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager
            nm.notify(outcome.showKey, NtfyListenerService.NOTIFICATION_ID_TRENDS, notification)
        } catch (e: Exception) {
            Log.w(TAG, "Unable to post silent prime row notification", e)
        }
    }

    fun triggerBridgeAlarm(
        context: Context,
        match: NotificationBridgeMatch,
        eventKey: String,
        effectiveMsgTimeMs: Long = 0L,
        nowMs: Long = System.currentTimeMillis()
    ): Boolean {
        val appContext = context.applicationContext
        synchronized(stateLock) {
            ensureSeededLocked(appContext)
            val active = SunlightAlarmCoordinator.currentState()
            val shouldFire = BridgeDedupPolicy.shouldTrigger(
                seenEventKeys = seenBridgeEventKeys,
                seenSignatures = seenBridgeSignatures,
                eventKey = eventKey,
                dedupSignature = match.dedupSignature,
                matchedMarker = match.matchedMarker,
                effectiveMsgTimeMs = effectiveMsgTimeMs,
                nowMs = nowMs,
                activeTitle = active?.title,
                activeStartedAtMs = active?.startedAtMs ?: 0L,
                eventKeyWindowMs = BRIDGE_DEDUP_WINDOW_MS,
                signatureWindowMs = BRIDGE_SIGNATURE_DEDUP_WINDOW_MS,
                maxNotificationAgeMs = BridgeDedupPolicy.MAX_NOTIFICATION_AGE_MS,
                maxCacheSize = MAX_BRIDGE_CACHE_SIZE
            )
            if (!shouldFire) {
                return false
            }
            AlarmPreferences.setBridgeEventKeys(appContext, LinkedHashMap(seenBridgeEventKeys))
        }

        val ts = SimpleDateFormat("HH:mm:ss", Locale.getDefault()).format(Date())
        AlarmPreferences.setLastEvent(appContext, "Last bridge alert ($ts via ${match.sourceLabel}): ${match.title}")
        AlarmPreferences.setStatus(
            appContext,
            AlarmPreferences.getStatus(appContext),
            "FCM Bridge (${match.sourceLabel}) triggered on '${match.matchedMarker}' at $ts!"
        )
        appContext.sendBroadcast(
            Intent(NtfyListenerService.ACTION_STATUS_CHANGED).setPackage(appContext.packageName)
        )

        triggerSilentSunlightAlarm(
            appContext,
            NtfyAlarmPayload(
                id = "",
                title = match.title,
                message = match.message,
                priority = 5,
                tags = listOf(match.sourceLabel.lowercase(Locale.US), "fcm-bridge"),
                clickUrl = match.checkoutUrl,
                authenticated = false
            )
        )
        return true
    }

    fun triggerSilentSunlightAlarm(context: Context, payload: NtfyAlarmPayload) {
        val appContext = context.applicationContext
        ensureNotificationChannels(appContext)

        val session = SunlightAlarmCoordinator.beginAlarmSession(
            context = appContext,
            title = payload.title,
            message = payload.message,
            checkoutUrl = payload.clickUrl,
            wakeScreen = true
        )

        val alarmIntent = AlarmActivity.createIntent(
            context = appContext,
            title = session.title,
            message = session.message,
            checkoutUrl = session.checkoutUrl,
            alertId = session.alertId
        )

        val fullScreenPendingIntent = PendingIntent.getActivity(
            appContext,
            NtfyListenerService.NOTIFICATION_ID_ALARM,
            alarmIntent,
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE
        )

        val dismissPendingIntent = PendingIntent.getBroadcast(
            appContext,
            NtfyListenerService.NOTIFICATION_ID_ALARM + 1,
            AlarmDismissReceiver.createIntent(appContext, session.alertId),
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE
        )

        val km = appContext.getSystemService(Context.KEYGUARD_SERVICE) as KeyguardManager
        val pm = appContext.getSystemService(Context.POWER_SERVICE) as PowerManager
        val nm = appContext.getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager

        val isLockedOrScreenOff = km.isKeyguardLocked || !pm.isInteractive
        val canOverlay = SunlightOverlayManager.canShowOverlay(appContext)
        val canFullScreenIntent = Build.VERSION.SDK_INT < Build.VERSION_CODES.UPSIDE_DOWN_CAKE ||
            nm.canUseFullScreenIntent()

        val notifBuilder = NotificationCompat.Builder(appContext, NtfyListenerService.ALARM_CHANNEL_ID)
            .setSmallIcon(R.drawable.ic_sun_alarm)
            .setContentTitle(session.title)
            .setContentText(session.message)
            .setStyle(NotificationCompat.BigTextStyle().bigText(session.message))
            .setPriority(NotificationCompat.PRIORITY_MAX)
            .setCategory(NotificationCompat.CATEGORY_ALARM)
            .setVisibility(NotificationCompat.VISIBILITY_PUBLIC)
            .setSilent(true)
            .setSound(null)
            .setAutoCancel(true)
            .setContentIntent(fullScreenPendingIntent)
            .setDeleteIntent(dismissPendingIntent)
            .addAction(
                NotificationCompat.Action.Builder(
                    0,
                    "Dismiss Alarm",
                    dismissPendingIntent
                ).build()
            )

        if (isLockedOrScreenOff || !canOverlay) {
            notifBuilder.setFullScreenIntent(fullScreenPendingIntent, true)
        }

        try {
            nm.notify(NtfyListenerService.NOTIFICATION_ID_ALARM, notifBuilder.build())
        } catch (e: Exception) {
            Log.e(TAG, "Failed to post alarm notification", e)
            publishErrorStatus(appContext, "ALARM ERROR", "Notification failed: ${e.message ?: e.javaClass.simpleName}")
        }

        if (!isLockedOrScreenOff) {
            if (canOverlay) {
                SunlightOverlayManager.show(
                    context = appContext,
                    alertId = session.alertId,
                    title = session.title,
                    message = session.message,
                    checkoutUrl = session.checkoutUrl,
                    startedAtMs = session.startedAtMs,
                    onFailureFallback = { startAlarmActivitySafe(appContext, alarmIntent) }
                )
            } else {
                startAlarmActivitySafe(appContext, alarmIntent)
            }
            return
        }

        if (!canFullScreenIntent) {
            Log.w(TAG, "USE_FULL_SCREEN_INTENT denied on API 34+; launching fallback alarm presentation")
            if (shouldUseOverlayFallback(canOverlay, km.isKeyguardLocked)) {
                SunlightOverlayManager.show(
                    context = appContext,
                    alertId = session.alertId,
                    title = session.title,
                    message = session.message,
                    checkoutUrl = session.checkoutUrl,
                    startedAtMs = session.startedAtMs,
                    onFailureFallback = { startAlarmActivitySafe(appContext, alarmIntent) }
                )
            } else {
                startAlarmActivitySafe(appContext, alarmIntent)
            }
            return
        }

        val fallbackRunnable = Runnable {
            synchronized(stateLock) {
                pendingFallbackRunnables.remove(session.alertId)
            }
            if (SunlightAlarmCoordinator.isAlertActive(session.alertId) &&
                !SunlightAlarmCoordinator.isActivityShowing(session.alertId)
            ) {
                Log.w(TAG, "FullScreenIntent did not open AlarmActivity within ${FSI_FALLBACK_DELAY_MS}ms; triggering fallback")
                if (shouldUseOverlayFallback(canOverlay, km.isKeyguardLocked)) {
                    SunlightOverlayManager.show(
                        context = appContext,
                        alertId = session.alertId,
                        title = session.title,
                        message = session.message,
                        checkoutUrl = session.checkoutUrl,
                        startedAtMs = session.startedAtMs,
                        onFailureFallback = { startAlarmActivitySafe(appContext, alarmIntent) }
                    )
                } else {
                    startAlarmActivitySafe(appContext, alarmIntent)
                }
            }
        }
        synchronized(stateLock) {
            pendingFallbackRunnables[session.alertId] = fallbackRunnable
        }
        mainHandler.postDelayed(fallbackRunnable, FSI_FALLBACK_DELAY_MS)
    }

    internal fun shouldRingAlarm(payload: NtfyAlarmPayload): Boolean =
        if (payload.authenticated) payload.priority >= 4 else true

    private fun postSilentInfoNotification(appContext: Context, payload: NtfyAlarmPayload) {
        ensureNotificationChannels(appContext)
        val notification = NotificationCompat.Builder(appContext, NtfyListenerService.SEAT_TRENDS_CHANNEL_ID)
            .setSmallIcon(R.drawable.ic_sun_alarm)
            .setContentTitle(payload.title)
            .setContentText(payload.message)
            .setStyle(NotificationCompat.BigTextStyle().bigText(payload.message))
            .setPriority(NotificationCompat.PRIORITY_DEFAULT)
            .setCategory(NotificationCompat.CATEGORY_STATUS)
            .setSilent(true)
            .setSound(null)
            .setAutoCancel(true)
            .build()
        try {
            val nm = appContext.getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager
            nm.notify(NtfyListenerService.NOTIFICATION_ID_TRENDS + 1, notification)
        } catch (e: Exception) {
            Log.w(TAG, "Unable to post silent low-priority verified alert notification", e)
        }
    }

    internal fun shouldUseOverlayFallback(canOverlay: Boolean, isKeyguardLocked: Boolean): Boolean =
        canOverlay && !isKeyguardLocked

    fun cancelPendingFallback(alertId: Long) {
        val toRemove = synchronized(stateLock) {
            if (alertId > 0L) {
                listOfNotNull(pendingFallbackRunnables.remove(alertId))
            } else {
                val all = pendingFallbackRunnables.values.toList()
                pendingFallbackRunnables.clear()
                all
            }
        }
        for (runnable in toRemove) {
            mainHandler.removeCallbacks(runnable)
        }
    }

    private fun startAlarmActivitySafe(appContext: Context, alarmIntent: Intent) {
        try {
            appContext.startActivity(alarmIntent)
        } catch (e: Exception) {
            Log.e(TAG, "Failed to start AlarmActivity directly from background", e)
            publishErrorStatus(
                appContext,
                "ALARM ERROR",
                "Background activity launch blocked (${e.javaClass.simpleName}). Grant Display Over Apps for instant popups."
            )
        }
    }

    private fun publishErrorStatus(appContext: Context, status: String, detail: String) {
        AlarmPreferences.setStatus(appContext, status, detail)
        appContext.sendBroadcast(
            Intent(NtfyListenerService.ACTION_STATUS_CHANGED).setPackage(appContext.packageName)
        )
    }
}

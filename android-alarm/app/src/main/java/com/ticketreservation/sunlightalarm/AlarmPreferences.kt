package com.ticketreservation.sunlightalarm

import android.content.Context
import android.content.SharedPreferences

object AlarmPreferences {
    private const val PREFS_NAME = "sunlight_alarm_prefs"
    private const val KEY_TOPIC = "ntfy_topic"
    private const val KEY_ENABLED = "listener_enabled"
    private const val KEY_STATUS = "listener_status"
    private const val KEY_STATUS_DETAIL = "listener_status_detail"
    private const val KEY_LAST_EVENT = "last_event_summary"
    private const val KEY_AUTH_KEY = "auth_key"
    private const val KEY_REMOTE_PIN = "remote_pin"
    private const val KEY_LAST_ALERT_ID = "last_alert_id"
    private const val KEY_RECENT_ALERT_IDS = "recent_alert_ids"
    private const val KEY_TOPIC_LOCKED = "topic_locked"
    private const val KEY_REQUIRE_SIGNED_ALERTS = "require_signed_alerts"
    private const val KEY_SEEN_NONCES = "seen_nonces"
    private const val KEY_LAST_KEEPALIVE_EPOCH_MS = "last_keepalive_epoch_ms"
    private const val MAX_PERSISTED_NONCES = 200

    const val DEFAULT_TOPIC = TopicSanitizer.DEFAULT_TOPIC
    const val DEFAULT_SERVER = "https://ntfy.sh"

    private fun prefs(context: Context): SharedPreferences =
        context.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)

    fun sanitizeTopic(raw: String): String = TopicSanitizer.sanitize(raw, DEFAULT_TOPIC)

    fun getTopic(context: Context): String {
        val raw = prefs(context).getString(KEY_TOPIC, DEFAULT_TOPIC) ?: DEFAULT_TOPIC
        return sanitizeTopic(raw)
    }

    fun setTopic(context: Context, topic: String): String {
        val cleaned = sanitizeTopic(topic)
        prefs(context).edit().putString(KEY_TOPIC, cleaned).apply()
        return cleaned
    }

    fun isListenerEnabled(context: Context): Boolean =
        prefs(context).getBoolean(KEY_ENABLED, false)

    fun setListenerEnabled(context: Context, enabled: Boolean) {
        prefs(context).edit().putBoolean(KEY_ENABLED, enabled).apply()
    }

    fun getStatus(context: Context): String =
        prefs(context).getString(KEY_STATUS, "STOPPED") ?: "STOPPED"

    fun getStatusDetail(context: Context): String =
        prefs(context).getString(KEY_STATUS_DETAIL, "Configure your ntfy.sh topic and enable the listener.")
            ?: "Configure your ntfy.sh topic and enable the listener."

    fun setStatus(context: Context, status: String, detail: String) {
        prefs(context).edit()
            .putString(KEY_STATUS, status)
            .putString(KEY_STATUS_DETAIL, detail)
            .apply()
    }

    fun getLastEvent(context: Context): String =
        prefs(context).getString(KEY_LAST_EVENT, "Last alert: none") ?: "Last alert: none"

    fun setLastEvent(context: Context, summary: String) {
        prefs(context).edit().putString(KEY_LAST_EVENT, summary).apply()
    }

    fun getLastKeepaliveEpochMs(context: Context): Long =
        prefs(context).getLong(KEY_LAST_KEEPALIVE_EPOCH_MS, 0L)

    fun setLastKeepaliveEpochMs(context: Context, epochMs: Long) {
        prefs(context).edit().putLong(KEY_LAST_KEEPALIVE_EPOCH_MS, epochMs.coerceAtLeast(0L)).apply()
    }

    fun getAuthKey(context: Context): String {
        val sp = prefs(context)
        val primary = (sp.getString(KEY_AUTH_KEY, "") ?: "").trim()
        val legacy = (sp.getString(KEY_REMOTE_PIN, "") ?: "").trim()
        val chosen = primary.ifEmpty { legacy }
        return CryptoAuth.normalizeAuthKey(chosen)
    }

    fun setAuthKey(context: Context, key: String): String {
        val cleaned = CryptoAuth.normalizeAuthKey(key)
        prefs(context).edit()
            .putString(KEY_AUTH_KEY, cleaned)
            .putString(KEY_REMOTE_PIN, cleaned)
            .commit()
        return cleaned
    }

    fun clearAuthKey(context: Context) {
        prefs(context).edit()
            .remove(KEY_AUTH_KEY)
            .remove(KEY_REMOTE_PIN)
            .commit()
    }

    fun getRemotePin(context: Context): String = getAuthKey(context)

    fun setRemotePin(context: Context, pin: String): String = setAuthKey(context, pin)

    fun getCommandTopic(context: Context): String = "${getTopic(context)}-cmd"

    fun isTopicLocked(context: Context): Boolean =
        prefs(context).getBoolean(KEY_TOPIC_LOCKED, false)

    fun setTopicLocked(context: Context, locked: Boolean) {
        prefs(context).edit().putBoolean(KEY_TOPIC_LOCKED, locked).apply()
    }

    fun isRequireSignedAlerts(context: Context): Boolean =
        prefs(context).getBoolean(KEY_REQUIRE_SIGNED_ALERTS, true)

    fun setRequireSignedAlerts(context: Context, required: Boolean) {
        prefs(context).edit().putBoolean(KEY_REQUIRE_SIGNED_ALERTS, required).apply()
    }

    @Synchronized
    fun getSeenNonces(context: Context): List<String> {
        val raw = prefs(context).getString(KEY_SEEN_NONCES, "")
        return AlertIdHistory.parsePersistedIds(raw, null)
    }

    @Synchronized
    fun recordSeenNonce(context: Context, nonce: String) {
        val clean = nonce.trim()
        if (clean.isEmpty()) return
        val sp = prefs(context)
        val updated = AlertIdHistory.appendPersistedId(
            rawJson = sp.getString(KEY_SEEN_NONCES, ""),
            newId = clean,
            maxSize = MAX_PERSISTED_NONCES
        )
        sp.edit().putString(KEY_SEEN_NONCES, updated).commit()
    }

    @Synchronized
    fun getLastAlertId(context: Context): String =
        (prefs(context).getString(KEY_LAST_ALERT_ID, "") ?: "").trim()

    @Synchronized
    fun getRecentAlertIds(context: Context): List<String> {
        val sp = prefs(context)
        val raw = sp.getString(KEY_RECENT_ALERT_IDS, "")
        val lastId = sp.getString(KEY_LAST_ALERT_ID, "")
        return AlertIdHistory.parsePersistedIds(raw, lastId)
    }

    @Synchronized
    fun recordAlertId(context: Context, alertId: String) {
        val clean = alertId.trim()
        if (clean.isEmpty()) return
        val sp = prefs(context)
        val updatedHistory = AlertIdHistory.appendPersistedId(
            rawJson = sp.getString(KEY_RECENT_ALERT_IDS, ""),
            newId = clean
        )
        sp.edit()
            .putString(KEY_LAST_ALERT_ID, clean)
            .putString(KEY_RECENT_ALERT_IDS, updatedHistory)
            .commit()
    }
}

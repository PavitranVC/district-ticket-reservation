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

    const val DEFAULT_TOPIC = "district-palazzo-dune3-chennai-alert"
    const val DEFAULT_SERVER = "https://ntfy.sh"

    private fun prefs(context: Context): SharedPreferences =
        context.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)

    fun sanitizeTopic(raw: String): String {
        val cleaned = raw.trim()
            .trimStart('/')
            .replace(Regex("\\s+"), "-")
            .replace(Regex("[^A-Za-z0-9_-]"), "")
        return cleaned.ifEmpty { DEFAULT_TOPIC }
    }

    fun getTopic(context: Context): String {
        val raw = prefs(context).getString(KEY_TOPIC, DEFAULT_TOPIC) ?: DEFAULT_TOPIC
        return sanitizeTopic(raw)
    }

    fun setTopic(context: Context, topic: String) {
        val cleaned = sanitizeTopic(topic)
        prefs(context).edit().putString(KEY_TOPIC, cleaned).apply()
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
}

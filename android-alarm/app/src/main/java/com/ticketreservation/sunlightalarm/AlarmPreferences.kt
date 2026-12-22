package com.ticketreservation.sunlightalarm

import android.content.Context
import android.content.SharedPreferences
import android.os.Build
import java.security.GeneralSecurityException

object AlarmPreferences {
    private const val PREFS_NAME = "sunlight_alarm_prefs"
    private const val KEY_TOPIC = "ntfy_topic"
    private const val KEY_ENABLED = "listener_enabled"
    private const val KEY_STATUS = "listener_status"
    private const val KEY_STATUS_DETAIL = "listener_status_detail"
    private const val KEY_LAST_EVENT = "last_event_summary"
    internal const val KEY_AUTH_KEY = "auth_key"
    internal const val KEY_REMOTE_PIN = "remote_pin"
    internal const val KEY_NTFY_SERVER = "ntfy_server"
    internal const val KEY_NTFY_TOKEN = "ntfy_token"
    private const val KEY_LAST_ALERT_ID = "last_alert_id"
    private const val KEY_RECENT_ALERT_IDS = "recent_alert_ids"
    private const val KEY_TOPIC_LOCKED = "topic_locked"
    private const val KEY_REQUIRE_SIGNED_ALERTS = "require_signed_alerts"
    internal const val KEY_STRICT_V2_ONLY = "strict_v2_only"
    internal const val KEY_SCREEN_PRIVACY = "screen_privacy"
    private const val KEY_SEEN_NONCES = "seen_nonces"
    internal const val KEY_BRIDGE_EVENT_KEYS = "bridge_event_keys"
    private const val KEY_LAST_KEEPALIVE_EPOCH_MS = "last_keepalive_epoch_ms"
    internal const val KEY_RELAY_SYNC_WINDOW = "relay_sync_window"
    private const val MAX_PERSISTED_NONCES = 200

    enum class RelaySyncWindow(
        val prefValue: String,
        val label: String,
        val minIntervalMs: Long
    ) {
        AGGRESSIVE("aggressive", "Aggressive (Live)", 0L),
        BALANCED("balanced", "Balanced (5 min)", 5L * 60L * 1000L),
        BATTERY_SAVER("battery_saver", "Battery Saver (15 min)", 15L * 60L * 1000L);

        companion object {
            fun fromPrefValue(raw: String?): RelaySyncWindow {
                val clean = raw?.trim()?.lowercase().orEmpty()
                return values().firstOrNull { it.prefValue == clean } ?: AGGRESSIVE
            }
        }
    }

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

    fun getNtfyServer(context: Context): String = getNtfyServer(prefs(context))

    internal fun getNtfyServer(sp: SharedPreferences): String {
        val raw = (sp.getString(KEY_NTFY_SERVER, DEFAULT_SERVER) ?: DEFAULT_SERVER).trim().trimEnd('/')
        return if (CryptoAuth.isStrictHttpsUrl(raw)) raw else DEFAULT_SERVER
    }

    fun setNtfyServer(context: Context, server: String): String = setNtfyServer(prefs(context), server)

    internal fun setNtfyServer(sp: SharedPreferences, server: String): String {
        val trimmed = server.trim().trimEnd('/')
        val resolved = if (trimmed.isNotEmpty() && CryptoAuth.isStrictHttpsUrl(trimmed)) {
            trimmed
        } else {
            DEFAULT_SERVER
        }
        sp.edit().putString(KEY_NTFY_SERVER, resolved).commit()
        return resolved
    }

    fun clearNtfyServer(context: Context) {
        clearNtfyServer(prefs(context))
    }

    internal fun clearNtfyServer(sp: SharedPreferences) {
        sp.edit().remove(KEY_NTFY_SERVER).commit()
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

    private fun isAndroidRuntime(): Boolean {
        val vmName = System.getProperty("java.vm.name").orEmpty()
        if (vmName.equals("Dalvik", ignoreCase = true)) {
            return true
        }
        return try {
            Build.VERSION.SDK_INT > 0
        } catch (_: Throwable) {
            false
        }
    }

    fun hasStoredAuthKey(context: Context): Boolean = hasStoredAuthKey(prefs(context))

    internal fun hasStoredAuthKey(sp: SharedPreferences): Boolean {
        val primary = (sp.getString(KEY_AUTH_KEY, "") ?: "").trim()
        val legacy = (sp.getString(KEY_REMOTE_PIN, "") ?: "").trim()
        return primary.isNotEmpty() || legacy.isNotEmpty()
    }

    fun getAuthKey(context: Context): String =
        getAuthKey(prefs(context), KeystoreHelper.getWrapper())

    internal fun getAuthKey(
        sp: SharedPreferences,
        wrapper: SecretKeyWrapper = KeystoreHelper.getWrapper()
    ): String {
        val primary = (sp.getString(KEY_AUTH_KEY, "") ?: "").trim()
        val legacy = (sp.getString(KEY_REMOTE_PIN, "") ?: "").trim()
        val chosen = primary.ifEmpty { legacy }
        if (chosen.isEmpty()) return ""

        if (wrapper.isWrapped(chosen)) {
            return try {
                val decrypted = CryptoAuth.normalizeAuthKey(wrapper.decrypt(chosen))
                if (legacy.isNotEmpty()) {
                    sp.edit().remove(KEY_REMOTE_PIN).commit()
                }
                decrypted
            } catch (_: GeneralSecurityException) {
                ""
            } catch (_: IllegalArgumentException) {
                ""
            } catch (_: RuntimeException) {
                ""
            }
        }

        // Seamless migration from unencrypted auth_key / remote_pin into Keystore-wrapped storage.
        val plain = CryptoAuth.normalizeAuthKey(chosen)
        if (plain.isNotEmpty()) {
            try {
                val wrapped = wrapper.encrypt(plain)
                sp.edit()
                    .putString(KEY_AUTH_KEY, wrapped)
                    .remove(KEY_REMOTE_PIN)
                    .commit()
            } catch (_: GeneralSecurityException) {
                // Keep plaintext fallback readable if Keystore is unavailable on this runtime.
            } catch (_: RuntimeException) {
                // Fallback for environments without AndroidKeyStore (e.g., plain JVM tests).
            }
        }
        return plain
    }

    private fun wrapSecret(
        cleaned: String,
        wrapper: SecretKeyWrapper,
        allowPlaintextFallback: Boolean,
        label: String
    ): String = try {
        wrapper.encrypt(cleaned)
    } catch (e: GeneralSecurityException) {
        if (!allowPlaintextFallback) {
            throw IllegalStateException("Keystore failed to wrap $label; refusing plaintext storage.", e)
        }
        cleaned
    } catch (e: RuntimeException) {
        if (!allowPlaintextFallback) {
            throw IllegalStateException("Keystore failed to wrap $label; refusing plaintext storage.", e)
        }
        cleaned
    }

    fun hasStoredNtfyToken(context: Context): Boolean = hasStoredNtfyToken(prefs(context))

    internal fun hasStoredNtfyToken(sp: SharedPreferences): Boolean =
        (sp.getString(KEY_NTFY_TOKEN, "") ?: "").trim().isNotEmpty()

    fun getNtfyToken(context: Context): String =
        getNtfyToken(prefs(context), KeystoreHelper.getWrapper())

    internal fun getNtfyToken(
        sp: SharedPreferences,
        wrapper: SecretKeyWrapper = KeystoreHelper.getWrapper()
    ): String {
        val stored = (sp.getString(KEY_NTFY_TOKEN, "") ?: "").trim()
        if (stored.isEmpty()) return ""

        if (wrapper.isWrapped(stored)) {
            return try {
                NtfyHttpHelper.normalizeBearerToken(wrapper.decrypt(stored))
            } catch (_: GeneralSecurityException) {
                ""
            } catch (_: IllegalArgumentException) {
                ""
            } catch (_: RuntimeException) {
                ""
            }
        }

        val clean = try {
            NtfyHttpHelper.normalizeBearerToken(stored)
        } catch (_: IllegalArgumentException) {
            return ""
        }
        if (clean.isNotEmpty()) {
            try {
                val wrapped = wrapper.encrypt(clean)
                sp.edit().putString(KEY_NTFY_TOKEN, wrapped).commit()
            } catch (_: GeneralSecurityException) {
                // Keep plaintext fallback readable if Keystore is unavailable on this runtime.
            } catch (_: RuntimeException) {
                // Fallback for environments without AndroidKeyStore (e.g., plain JVM tests).
            }
        }
        return clean
    }

    fun setNtfyToken(context: Context, token: String): String =
        setNtfyToken(prefs(context), token, KeystoreHelper.getWrapper(), allowPlaintextFallback = false)

    internal fun setNtfyToken(
        sp: SharedPreferences,
        token: String,
        wrapper: SecretKeyWrapper = KeystoreHelper.getWrapper(),
        allowPlaintextFallback: Boolean = !isAndroidRuntime()
    ): String {
        val cleaned = NtfyHttpHelper.normalizeBearerToken(token)
        if (cleaned.isEmpty()) {
            clearNtfyToken(sp)
            return ""
        }
        val toStore = wrapSecret(cleaned, wrapper, allowPlaintextFallback, "ntfy token")
        sp.edit().putString(KEY_NTFY_TOKEN, toStore).commit()
        return cleaned
    }

    fun clearNtfyToken(context: Context) {
        clearNtfyToken(prefs(context))
    }

    internal fun clearNtfyToken(sp: SharedPreferences) {
        sp.edit().remove(KEY_NTFY_TOKEN).commit()
    }

    fun setAuthKey(context: Context, key: String): String =
        setAuthKey(prefs(context), key, KeystoreHelper.getWrapper(), allowPlaintextFallback = false)

    internal fun setAuthKey(
        sp: SharedPreferences,
        key: String,
        wrapper: SecretKeyWrapper = KeystoreHelper.getWrapper(),
        allowPlaintextFallback: Boolean = !isAndroidRuntime()
    ): String {
        val cleaned = CryptoAuth.normalizeAuthKey(key)
        if (cleaned.isEmpty()) {
            clearAuthKey(sp)
            return ""
        }
        val toStore = wrapSecret(cleaned, wrapper, allowPlaintextFallback, "auth key")
        sp.edit()
            .putString(KEY_AUTH_KEY, toStore)
            .remove(KEY_REMOTE_PIN)
            .commit()
        return cleaned
    }

    fun clearAuthKey(context: Context) {
        clearAuthKey(prefs(context))
    }

    internal fun clearAuthKey(sp: SharedPreferences) {
        sp.edit()
            .remove(KEY_AUTH_KEY)
            .remove(KEY_REMOTE_PIN)
            .commit()
    }

    fun applyPairingPayload(
        context: Context,
        key: String,
        server: String?,
        ntfyToken: String?,
        isJsonPayload: Boolean
    ) {
        applyPairingPayload(
            sp = prefs(context),
            key = key,
            server = server,
            ntfyToken = ntfyToken,
            isJsonPayload = isJsonPayload,
            wrapper = KeystoreHelper.getWrapper(),
            allowPlaintextFallback = false
        )
    }

    internal fun applyPairingPayload(
        sp: SharedPreferences,
        key: String,
        server: String?,
        ntfyToken: String?,
        isJsonPayload: Boolean,
        wrapper: SecretKeyWrapper = KeystoreHelper.getWrapper(),
        allowPlaintextFallback: Boolean = !isAndroidRuntime()
    ) {
        val cleanServer = server?.trim()?.trimEnd('/')?.takeIf { it.isNotEmpty() }
        val cleanToken = ntfyToken?.trim()?.takeIf { it.isNotEmpty() }
        val previousServer = getNtfyServer(sp)
        val targetServer = if (isJsonPayload) cleanServer ?: DEFAULT_SERVER else cleanServer
        val serverChanged = targetServer != null && !targetServer.equals(previousServer, ignoreCase = true)

        if (cleanServer != null) {
            require(CryptoAuth.isStrictHttpsUrl(cleanServer)) {
                "Pairing server URL must use strict https://: ${CryptoAuth.redactSecrets(cleanServer)}"
            }
        }
        val normalizedToken = cleanToken?.let { NtfyHttpHelper.normalizeBearerToken(it) }
        val cleanedKey = CryptoAuth.normalizeAuthKey(key)

        // Wrap all secrets before committing so invalid inputs or Keystore failures leave prior state intact.
        val wrappedKey = if (cleanedKey.isEmpty()) {
            null
        } else {
            wrapSecret(cleanedKey, wrapper, allowPlaintextFallback, "auth key")
        }
        val wrappedToken = if (normalizedToken.isNullOrEmpty()) {
            null
        } else {
            wrapSecret(normalizedToken, wrapper, allowPlaintextFallback, "ntfy token")
        }

        val editor = sp.edit()
        if (wrappedKey != null) {
            editor.putString(KEY_AUTH_KEY, wrappedKey).remove(KEY_REMOTE_PIN)
        } else {
            editor.remove(KEY_AUTH_KEY).remove(KEY_REMOTE_PIN)
        }
        when {
            wrappedToken != null -> editor.putString(KEY_NTFY_TOKEN, wrappedToken)
            normalizedToken != null || isJsonPayload || serverChanged -> editor.remove(KEY_NTFY_TOKEN)
        }
        if (targetServer != null) {
            editor.putString(KEY_NTFY_SERVER, targetServer)
        }
        editor.commit()
    }

    fun getRemotePin(context: Context): String = getAuthKey(context)

    fun setRemotePin(context: Context, pin: String): String = setAuthKey(context, pin)

    fun getCommandTopic(context: Context): String = formatCommandTopic(getTopic(context))

    internal fun formatCommandTopic(rawTopic: String): String {
        val clean = TopicSanitizer.sanitize(rawTopic, fallback = "")
        if (clean.isEmpty()) return ""
        return if (clean.endsWith("-cmd")) clean else "$clean-cmd"
    }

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

    fun isStrictV2Only(context: Context): Boolean =
        isStrictV2Only(prefs(context), KeystoreHelper.getWrapper())

    internal fun isStrictV2Only(
        sp: SharedPreferences,
        wrapper: SecretKeyWrapper = KeystoreHelper.getWrapper()
    ): Boolean {
        if (sp.contains(KEY_STRICT_V2_ONLY)) {
            return sp.getBoolean(KEY_STRICT_V2_ONLY, true)
        }
        return CryptoAuth.isMasterKeyFormat(getAuthKey(sp, wrapper))
    }

    fun setStrictV2Only(context: Context, strict: Boolean) {
        setStrictV2Only(prefs(context), strict)
    }

    internal fun setStrictV2Only(sp: SharedPreferences, strict: Boolean) {
        sp.edit().putBoolean(KEY_STRICT_V2_ONLY, strict).apply()
    }

    fun isScreenPrivacyEnabled(context: Context): Boolean =
        prefs(context).getBoolean(KEY_SCREEN_PRIVACY, false)

    fun setScreenPrivacyEnabled(context: Context, enabled: Boolean) {
        prefs(context).edit().putBoolean(KEY_SCREEN_PRIVACY, enabled).apply()
    }

    fun getRelaySyncWindow(context: Context): RelaySyncWindow =
        getRelaySyncWindow(prefs(context))

    internal fun getRelaySyncWindow(sp: SharedPreferences): RelaySyncWindow =
        RelaySyncWindow.fromPrefValue(sp.getString(KEY_RELAY_SYNC_WINDOW, RelaySyncWindow.AGGRESSIVE.prefValue))

    fun setRelaySyncWindow(context: Context, window: RelaySyncWindow) {
        setRelaySyncWindow(prefs(context), window)
    }

    internal fun setRelaySyncWindow(sp: SharedPreferences, window: RelaySyncWindow) {
        sp.edit().putString(KEY_RELAY_SYNC_WINDOW, window.prefValue).apply()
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
        sp.edit().putString(KEY_SEEN_NONCES, updated).apply()
    }

    @Synchronized
    fun getBridgeEventKeys(context: Context): LinkedHashMap<String, Long> =
        getBridgeEventKeys(prefs(context))

    internal fun getBridgeEventKeys(sp: SharedPreferences): LinkedHashMap<String, Long> =
        BridgeDedupPolicy.parsePersistedEntries(sp.getString(KEY_BRIDGE_EVENT_KEYS, ""))

    @Synchronized
    fun setBridgeEventKeys(context: Context, entries: Map<String, Long>) {
        setBridgeEventKeys(prefs(context), entries)
    }

    internal fun setBridgeEventKeys(sp: SharedPreferences, entries: Map<String, Long>) {
        sp.edit()
            .putString(KEY_BRIDGE_EVENT_KEYS, BridgeDedupPolicy.serializeEntries(entries))
            .commit()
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
            .apply()
    }
}

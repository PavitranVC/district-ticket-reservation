package com.ticketreservation.sunlightalarm

import android.app.Activity
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent

/**
 * Debug-only ADB pairing receiver so `pair_phone.py` can provision a 256-bit
 * `dtk_...` key and topic over USB ADB without exposing an IPC endpoint in release builds.
 */
class AdbPairingReceiver : BroadcastReceiver() {
    companion object {
        const val ACTION_ADB_PAIR = "com.ticketreservation.sunlightalarm.ACTION_ADB_PAIR"
    }

    override fun onReceive(context: Context, intent: Intent?) {
        if (intent?.action != ACTION_ADB_PAIR) return

        val rawPayload = intent.getStringExtra("payload")?.trim().orEmpty()
        val rawKey = intent.getStringExtra("key")?.trim().orEmpty()
        val rawTopic = intent.getStringExtra("topic")?.trim().orEmpty()

        val resolvedTopic: String?
        val resolvedKey: String

        try {
            if (rawPayload.isNotEmpty()) {
                val parsed = CryptoAuth.parsePairingPayload(rawPayload)
                resolvedKey = parsed.key
                resolvedTopic = parsed.topic ?: rawTopic.takeIf { it.isNotEmpty() }
            } else {
                val normalized = CryptoAuth.normalizeAuthKey(rawKey)
                require(CryptoAuth.isMasterKeyFormat(normalized)) {
                    "Expected valid dtk_<64-hex> key extra"
                }
                resolvedKey = normalized
                resolvedTopic = rawTopic.takeIf { it.isNotEmpty() }
            }
        } catch (e: Exception) {
            resultCode = Activity.RESULT_CANCELED
            resultData = "ERROR:${e.message ?: "Invalid pairing input"}"
            return
        }

        if (!resolvedTopic.isNullOrEmpty()) {
            AlarmPreferences.setTopic(context, resolvedTopic)
        }
        AlarmPreferences.setAuthKey(context, resolvedKey)
        AlarmPreferences.setRequireSignedAlerts(context, intent.getBooleanExtra("require_signed", true))
        AlarmPreferences.setStrictV2Only(
            context,
            intent.getBooleanExtra("strict_v2_only", CryptoAuth.isMasterKeyFormat(resolvedKey))
        )
        AlarmPreferences.setTopicLocked(context, intent.getBooleanExtra("lock_topic", true))

        if (AlarmPreferences.isListenerEnabled(context)) {
            NtfyListenerService.startService(context, disableOnFailure = false)
        }
        context.sendBroadcast(
            Intent(NtfyListenerService.ACTION_STATUS_CHANGED).setPackage(context.packageName)
        )

        val fp = CryptoAuth.keyFingerprint(resolvedKey)
        resultCode = Activity.RESULT_OK
        resultData = "PAIRED:${fp.last4}:${fp.sha256Prefix}"
    }
}

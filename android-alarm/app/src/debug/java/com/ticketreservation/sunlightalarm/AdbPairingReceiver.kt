package com.ticketreservation.sunlightalarm

import android.app.Activity
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.os.Build
import android.os.Process

/**
 * Debug-only ADB pairing receiver so `pair_phone.py` can provision a 256-bit
 * `dtk_...` key and topic over USB ADB without exposing an IPC endpoint in release builds.
 */
class AdbPairingReceiver : BroadcastReceiver() {
    companion object {
        const val ACTION_ADB_PAIR = "com.ticketreservation.sunlightalarm.ACTION_ADB_PAIR"

        internal fun isAuthorizedSenderUid(sdkInt: Int, senderUid: Int): Boolean =
            sdkInt < Build.VERSION_CODES.UPSIDE_DOWN_CAKE ||
                senderUid == Process.SHELL_UID ||
                senderUid == Process.ROOT_UID
    }

    override fun onReceive(context: Context, intent: Intent?) {
        if (intent?.action != ACTION_ADB_PAIR) return
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.UPSIDE_DOWN_CAKE) {
            val senderUid = sentFromUid
            if (!isAuthorizedSenderUid(Build.VERSION.SDK_INT, senderUid)) {
                resultCode = Activity.RESULT_CANCELED
                resultData = "ERROR:Unauthorized sender UID ($senderUid)"
                return
            }
        }

        val rawPayload = intent.getStringExtra("payload")?.trim().orEmpty()
        val rawKey = intent.getStringExtra("key")?.trim().orEmpty()
        val rawTopic = intent.getStringExtra("topic")?.trim().orEmpty()
        val rawServer = intent.getStringExtra("server")?.trim()?.trimEnd('/').orEmpty()
        val rawNtfyToken = intent.getStringExtra("ntfy_token")?.trim().orEmpty()
            .ifEmpty { intent.getStringExtra("ntfyToken")?.trim().orEmpty() }

        val resolvedTopic: String?
        val resolvedKey: String
        val resolvedServer: String?
        val resolvedToken: String?

        try {
            if (rawPayload.isNotEmpty()) {
                val parsed = CryptoAuth.parsePairingPayload(rawPayload)
                resolvedKey = parsed.key
                resolvedTopic = parsed.topic ?: rawTopic.takeIf { it.isNotEmpty() }
                resolvedServer = parsed.server ?: rawServer.takeIf { it.isNotEmpty() }
                resolvedToken = parsed.ntfyToken ?: rawNtfyToken.takeIf { it.isNotEmpty() }
            } else {
                val normalized = CryptoAuth.normalizeAuthKey(rawKey)
                require(CryptoAuth.isMasterKeyFormat(normalized)) {
                    "Expected valid dtk_<64-hex> key extra"
                }
                resolvedKey = normalized
                resolvedTopic = rawTopic.takeIf { it.isNotEmpty() }
                resolvedServer = rawServer.takeIf { it.isNotEmpty() }
                resolvedToken = rawNtfyToken.takeIf { it.isNotEmpty() }
            }
            if (resolvedServer != null) {
                require(CryptoAuth.isStrictHttpsUrl(resolvedServer)) {
                    "Pairing server URL must use strict https://: ${CryptoAuth.redactSecrets(resolvedServer)}"
                }
            }
            if (resolvedToken != null) {
                NtfyHttpHelper.normalizeBearerToken(resolvedToken)
            }

            val previousServer = AlarmPreferences.getNtfyServer(context)
            val serverChanged = resolvedServer != null && !resolvedServer.equals(previousServer, ignoreCase = true)
            AlarmPreferences.setAuthKey(context, resolvedKey)
            if (resolvedToken != null) {
                AlarmPreferences.setNtfyToken(context, resolvedToken)
            } else if (serverChanged) {
                AlarmPreferences.clearNtfyToken(context)
            }
            if (resolvedServer != null) {
                AlarmPreferences.setNtfyServer(context, resolvedServer)
            }
        } catch (e: Exception) {
            resultCode = Activity.RESULT_CANCELED
            resultData = "ERROR:${CryptoAuth.redactSecrets(e.message ?: "Invalid pairing input")}"
            return
        }

        if (!resolvedTopic.isNullOrEmpty()) {
            AlarmPreferences.setTopic(context, resolvedTopic)
        }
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

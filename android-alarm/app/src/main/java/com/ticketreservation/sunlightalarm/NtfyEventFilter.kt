package com.ticketreservation.sunlightalarm

import org.json.JSONArray
import org.json.JSONException
import org.json.JSONObject

data class NtfyAlarmPayload(
    val id: String,
    val title: String,
    val message: String,
    val priority: Int,
    val tags: List<String>,
    val clickUrl: String?,
    val authenticated: Boolean = false
)

object NtfyEventFilter {
    private val TRIGGER_KEYWORDS = listOf("dune", "locked", "test", "captcha")
    private val CHECKOUT_URL_REGEX = Regex("""(?:https|district)://[^\s<>"')\]]+""", RegexOption.IGNORE_CASE)

    private fun JSONObject.optNonNullString(key: String): String =
        if (isNull(key)) "" else optString(key, "")

    private fun parseTags(rawTags: Any?): List<String> {
        val out = mutableListOf<String>()
        when (rawTags) {
            is JSONArray -> {
                for (i in 0 until rawTags.length()) {
                    if (!rawTags.isNull(i)) {
                        val tag = rawTags.optString(i, "").trim()
                        if (tag.isNotEmpty()) out.add(tag)
                    }
                }
            }
            is String -> {
                for (part in rawTags.split(",")) {
                    val tag = part.trim()
                    if (tag.isNotEmpty()) out.add(tag)
                }
            }
        }
        return out
    }

    internal fun parsePriority(rawPriority: Any?, fallback: Int): Int {
        return when (rawPriority) {
            is Number -> rawPriority.toInt().coerceIn(1, 5)
            is String -> {
                when (rawPriority.trim().lowercase()) {
                    "max", "urgent", "5" -> 5
                    "high", "4" -> 4
                    "default", "3" -> 3
                    "low", "2" -> 2
                    "min", "1" -> 1
                    else -> rawPriority.trim().toIntOrNull()?.coerceIn(1, 5) ?: fallback
                }
            }
            else -> fallback
        }
    }

    private fun isSignedEnvelopeShape(obj: JSONObject): Boolean {
        return obj.has("v") && obj.has("alg") && obj.has("sig") && (obj.has("ct") || obj.has("payload"))
    }

    private fun findFirstValidClickUrl(text: String): String? =
        CHECKOUT_URL_REGEX.findAll(text)
            .mapNotNull { match ->
                DistrictDeepLinkHelper.sanitizeTargetUrl(
                    match.value.trimEnd('.', ',', ';', ':', '!', '?')
                )
            }
            .firstOrNull()

    fun parseAndFilter(
        jsonLine: String,
        remotePin: String = "",
        requireSignedAlerts: Boolean = true,
        replayCache: NonceReplayCache? = null,
        nowMs: Long = System.currentTimeMillis(),
        maxClockSkewMs: Long = CryptoAuth.MAX_CLOCK_SKEW_MS,
        strictV2Only: Boolean? = null,
        expectedTopic: String? = null,
        expectedChannel: String? = "ntfy-alert",
        requireContextBinding: Boolean? = null,
        hasStoredAuthKey: Boolean = false,
        onVerifiedNonce: ((String) -> Unit)? = null,
        onTimelineUpdate: ((String, JSONObject) -> Unit)? = null,
        onEncryptedWhenUnpaired: (() -> Unit)? = null
    ): NtfyAlarmPayload? {
        val trimmed = jsonLine.trim()
        if (!trimmed.startsWith("{")) return null

        val obj = try {
            JSONObject(trimmed)
        } catch (_: JSONException) {
            return null
        }

        val eventType = obj.optNonNullString("event")
        if (eventType != "message") return null

        val topic = obj.optNonNullString("topic").trim()
        if (topic.endsWith("-cmd", ignoreCase = true)) return null

        val rawMessage = obj.optNonNullString("message").trim()
        val innerJsonObj: JSONObject? = if (rawMessage.startsWith("{")) {
            try {
                JSONObject(rawMessage)
            } catch (_: JSONException) {
                null
            }
        } else {
            null
        }

        if (innerJsonObj != null && innerJsonObj.has("cmd") &&
            (innerJsonObj.has("pin") || innerJsonObj.has("pin_hash"))
        ) {
            return null
        }

        val outerTagsList = parseTags(obj.optJSONArray("tags"))
        if (outerTagsList.any { it.equals("remote-status", ignoreCase = true) }) {
            return null
        }

        val id = obj.optNonNullString("id")
        val outerPriority = if (obj.isNull("priority")) 3 else obj.optInt("priority", 3)
        val cleanPin = remotePin.trim()
        if (hasStoredAuthKey && cleanPin.isEmpty()) {
            // Fail closed when a stored key exists but failed to unwrap; never degrade to unsigned alerts.
            return null
        }
        val enforceSignature = cleanPin.isNotEmpty() && requireSignedAlerts

        val title: String
        val message: String
        val priority: Int
        val tagsList: List<String>
        val rawClickCandidate: String?
        val authenticated: Boolean

        if (enforceSignature) {
            if (innerJsonObj == null) {
                return null
            }
            val effectiveStrictV2 = strictV2Only ?: CryptoAuth.isMasterKeyFormat(cleanPin)
            val effectiveRequireCtx = requireContextBinding ?: effectiveStrictV2
            val verification = CryptoAuth.verifyEnvelope(
                envelopeJson = rawMessage,
                secret = cleanPin,
                replayCache = replayCache,
                nowMs = nowMs,
                maxClockSkewMs = maxClockSkewMs,
                strictV2Only = strictV2Only,
                expectedTopic = expectedTopic?.takeIf { it.isNotBlank() } ?: topic.takeIf { it.isNotEmpty() },
                expectedChannel = expectedChannel,
                requireContextBinding = effectiveRequireCtx
            )
            if (!verification.valid || verification.payload == null) {
                return null
            }
            onVerifiedNonce?.invoke(verification.nonce)

            val payloadObj = verification.payload
            if (payloadObj.has("cmd")) {
                return null
            }
            val payloadType = payloadObj.optNonNullString("type").trim()
            if (payloadType.equals("REMOTE_STATUS", ignoreCase = true)) {
                return null
            }
            if (SeatTimelineStore.isTimelineUpdateType(payloadType)) {
                onTimelineUpdate?.invoke(id, payloadObj)
                return null
            }

            tagsList = parseTags(payloadObj.opt("tags")).ifEmpty { outerTagsList }
            if (tagsList.any { it.equals("remote-status", ignoreCase = true) }) {
                return null
            }

            title = payloadObj.optNonNullString("title").trim().ifBlank { "Ticket Alert" }
            message = payloadObj.optNonNullString("message").trim()
                .ifBlank { payloadObj.optNonNullString("body").trim() }
                .ifBlank { title }
            priority = parsePriority(payloadObj.opt("priority"), outerPriority)
            rawClickCandidate = payloadObj.optNonNullString("click").trim()
                .ifBlank { payloadObj.optNonNullString("clickUrl").trim() }
                .ifBlank { findFirstValidClickUrl(message) }
            authenticated = true
        } else {
            val isEnvelope = innerJsonObj != null && isSignedEnvelopeShape(innerJsonObj)
            if (isEnvelope && !innerJsonObj!!.has("payload")) {
                onEncryptedWhenUnpaired?.invoke()
                // v2 encrypted envelope cannot be displayed without verifying & decrypting
                return null
            }
            val signedPayloadObj = if (isEnvelope) {
                innerJsonObj!!.optJSONObject("payload")
            } else {
                null
            }

            if (signedPayloadObj != null) {
                if (signedPayloadObj.has("cmd")) {
                    return null
                }
                if (SeatTimelineStore.isTimelineUpdateType(signedPayloadObj.optNonNullString("type"))) {
                    return null
                }
                tagsList = parseTags(signedPayloadObj.opt("tags")).ifEmpty { outerTagsList }
                if (tagsList.any { it.equals("remote-status", ignoreCase = true) }) {
                    return null
                }
                title = signedPayloadObj.optNonNullString("title").trim()
                    .ifBlank { obj.optNonNullString("title").trim() }
                    .ifBlank { "Ticket Alert" }
                message = signedPayloadObj.optNonNullString("message").trim()
                    .ifBlank { signedPayloadObj.optNonNullString("body").trim() }
                    .ifBlank { title }
                priority = parsePriority(signedPayloadObj.opt("priority"), outerPriority)
                rawClickCandidate = signedPayloadObj.optNonNullString("click").trim()
                    .ifBlank { obj.optNonNullString("click").trim() }
                    .ifBlank { findFirstValidClickUrl(message) }
            } else {
                if (innerJsonObj != null && SeatTimelineStore.isTimelineUpdateType(innerJsonObj.optNonNullString("type"))) {
                    return null
                }
                tagsList = outerTagsList
                title = obj.optNonNullString("title").trim().ifBlank { "Ticket Alert" }
                message = rawMessage.ifBlank { title }
                priority = outerPriority
                rawClickCandidate = obj.optNonNullString("click").trim().ifBlank {
                    findFirstValidClickUrl(message)
                }
            }
            authenticated = false
        }

        val combinedText = buildString {
            append(title)
            append(' ')
            append(tagsList.joinToString(" "))
            append(' ')
            append(message)
        }.lowercase()

        val keywordMatch = TRIGGER_KEYWORDS.any { kw -> combinedText.contains(kw) }
        if (!authenticated && priority < 4 && !keywordMatch) {
            return null
        }

        val validClick = rawClickCandidate?.let { DistrictDeepLinkHelper.sanitizeTargetUrl(it) }

        return NtfyAlarmPayload(
            id = id,
            title = title,
            message = message,
            priority = priority,
            tags = tagsList,
            clickUrl = validClick,
            authenticated = authenticated
        )
    }
}

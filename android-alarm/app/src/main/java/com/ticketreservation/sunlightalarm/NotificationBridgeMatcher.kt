package com.ticketreservation.sunlightalarm

import org.json.JSONObject

/**
 * Pure-Kotlin matcher for FCM-backed notifications from Telegram, Pushover, Discord, and ntfy.
 *
 * Designed for unit testing on the JVM with zero Android framework dependencies.
 */
data class NotificationBridgeInput(
    val packageName: String,
    val title: String = "",
    val text: String = "",
    val bigText: String = "",
    val subText: String = "",
    val conversationTitle: String = "",
    val latestMessageText: String = "",
    val latestMessageSender: String = "",
    val tickerText: String = "",
    val isOngoing: Boolean = false,
    val isGroupSummary: Boolean = false,
    val postTimeMs: Long = 0L
)

data class NotificationBridgeMatch(
    val sourcePackage: String,
    val sourceLabel: String,
    val matchedMarker: String,
    val title: String,
    val message: String,
    val checkoutUrl: String?,
    val dedupSignature: String
)

object NotificationBridgeMatcher {

    val WATCHED_PACKAGES: Set<String> = linkedSetOf(
        "org.telegram.messenger",
        "org.telegram.messenger.web",
        "net.superblock.pushover",
        "com.discord",
        "io.heckel.ntfy"
    )

    private val PACKAGE_LABELS: Map<String, String> = mapOf(
        "org.telegram.messenger" to "Telegram",
        "org.telegram.messenger.web" to "Telegram Web",
        "net.superblock.pushover" to "Pushover",
        "com.discord" to "Discord",
        "io.heckel.ntfy" to "ntfy"
    )

    private val HIGH_PRIORITY_MARKERS: List<Pair<String, Regex>> = listOf(
        "TEST: SEAT LOCKED" to Regex("""\btest\s*:\s*seat\s+locked\b""", RegexOption.IGNORE_CASE),
        "SEAT LOCKED" to Regex("""\bseat\s+locked\b""", RegexOption.IGNORE_CASE),
        "HOLD EXPIRED" to Regex("""\bhold\s+expired\b""", RegexOption.IGNORE_CASE),
        "CAPTCHA" to Regex(
            """\b(?:captcha\s*/\s*verification|verify\s+you\s+are\s+human|cloudflare.*challenge|solve\s+captcha)\b""",
            RegexOption.IGNORE_CASE
        ),
        "BOOK-FAST" to Regex("""\bbook[-_\s]?fast\b""", RegexOption.IGNORE_CASE)
    )

    private val BARE_CAPTCHA_REGEX = Regex("""\bcaptcha\b""", RegexOption.IGNORE_CASE)

    private val BOT_AND_MOVIE_MARKERS: List<Pair<String, Regex>> = listOf(
        "Dune3TicketBot" to Regex("""\bdune3ticketbot\b""", RegexOption.IGNORE_CASE)
    )

    private val CHECKOUT_URL_REGEX = Regex("""(?:https|district)://[^\s<>"')\]]+""", RegexOption.IGNORE_CASE)

    fun isWatchedPackage(packageName: String?): Boolean =
        !packageName.isNullOrBlank() && packageName in WATCHED_PACKAGES

    fun sourceLabelFor(packageName: String): String =
        PACKAGE_LABELS[packageName] ?: packageName

    fun match(input: NotificationBridgeInput): NotificationBridgeMatch? {
        if (!isWatchedPackage(input.packageName)) return null
        if (input.isOngoing || input.isGroupSummary) return null

        val rawTitle = input.title.trim()
            .ifBlank { input.conversationTitle.trim() }
            .ifBlank { input.latestMessageSender.trim() }

        val preferredBody = sequenceOf(
            input.bigText.trim(),
            input.latestMessageText.trim(),
            input.text.trim(),
            input.tickerText.trim()
        ).firstOrNull { it.isNotEmpty() }.orEmpty()

        val searchFields = listOf(
            rawTitle,
            preferredBody,
            input.text.trim(),
            input.bigText.trim(),
            input.latestMessageText.trim(),
            input.latestMessageSender.trim(),
            input.conversationTitle.trim(),
            input.subText.trim(),
            input.tickerText.trim()
        ).filter { it.isNotEmpty() }.distinct()

        if (searchFields.isEmpty()) return null
        val combinedText = searchFields.joinToString("\n")

        val highPriorityMatch = HIGH_PRIORITY_MARKERS.firstOrNull { (_, regex) ->
            regex.containsMatchIn(combinedText)
        }?.first

        // Ignore remote status summary pings (e.g. "Bot Status: WATCHING\nMovie: Dune...")
        // unless they carry an explicit urgent/action alert marker.
        if (highPriorityMatch == null && rawTitle.startsWith("Bot Status:", ignoreCase = true)) {
            return null
        }

        val senderText = listOf(
            rawTitle,
            input.conversationTitle.trim(),
            input.latestMessageSender.trim()
        ).filter { it.isNotEmpty() }.distinct().joinToString("\n")

        val allowlistedBotMarker = BOT_AND_MOVIE_MARKERS.firstOrNull { (_, regex) ->
            regex.containsMatchIn(senderText)
        }?.first

        val matchedMarker = highPriorityMatch
            ?: when {
                allowlistedBotMarker != null && BARE_CAPTCHA_REGEX.containsMatchIn(combinedText) -> "CAPTCHA"
                else -> allowlistedBotMarker
            }
            ?: return null

        val sourceLabel = sourceLabelFor(input.packageName)
        val firstBodyLine = preferredBody.lineSequence()
            .map { it.trim() }
            .firstOrNull { it.isNotEmpty() }
            .orEmpty()

        val titleHasMarker = HIGH_PRIORITY_MARKERS.any { (_, regex) -> regex.containsMatchIn(rawTitle) }
        val alarmTitle = when {
            titleHasMarker -> rawTitle
            firstBodyLine.isNotEmpty() && HIGH_PRIORITY_MARKERS.any { (_, regex) ->
                regex.containsMatchIn(firstBodyLine)
            } -> firstBodyLine
            rawTitle.isNotEmpty() && matchedMarker == "CAPTCHA" -> "CAPTCHA ($sourceLabel): $rawTitle"
            rawTitle.isNotEmpty() && matchedMarker == "TEST: SEAT LOCKED" -> "TEST: SEAT LOCKED ($sourceLabel): $rawTitle"
            rawTitle.isNotEmpty() -> "$rawTitle ($sourceLabel)"
            else -> "$matchedMarker ($sourceLabel Alert)"
        }

        val messageParts = linkedSetOf<String>()
        if (rawTitle.isNotEmpty() && !alarmTitle.contains(rawTitle, ignoreCase = true)) {
            messageParts.add("From: $rawTitle ($sourceLabel)")
        } else {
            messageParts.add("Via $sourceLabel FCM Bridge")
        }
        if (preferredBody.isNotEmpty()) {
            messageParts.add(preferredBody)
        } else if (input.subText.isNotBlank()) {
            messageParts.add(input.subText.trim())
        }
        val alarmMessage = messageParts.joinToString("\n")

        val checkoutUrl = CHECKOUT_URL_REGEX.findAll(combinedText)
            .mapNotNull { match ->
                DistrictDeepLinkHelper.sanitizeTargetUrl(
                    match.value.trimEnd('.', ',', ';', ':', '!', '?')
                )
            }
            .firstOrNull()

        val dedupSignature = buildString {
            append(input.packageName)
            append('|')
            append(rawTitle.lowercase())
            append('|')
            append(preferredBody.lowercase())
        }

        return NotificationBridgeMatch(
            sourcePackage = input.packageName,
            sourceLabel = sourceLabel,
            matchedMarker = matchedMarker,
            title = alarmTitle,
            message = alarmMessage,
            checkoutUrl = checkoutUrl,
            dedupSignature = dedupSignature
        )
    }
}

/**
 * Pure-Kotlin staleness guard and persistent bounded-LRU deduplication policy
 * for FCM-backed notification bridge triggers.
 */
object BridgeDedupPolicy {
    const val MAX_NOTIFICATION_AGE_MS = 5L * 60L * 1000L
    const val EVENT_KEY_DEDUP_WINDOW_MS = 12L * 60L * 60L * 1000L
    const val SIGNATURE_DEDUP_WINDOW_MS = 5L * 60L * 1000L
    const val MAX_CACHE_SIZE = 64

    fun resolveEffectiveMessageTimeMs(
        latestMessageTimestampMs: Long,
        notificationWhenMs: Long,
        postTimeMs: Long
    ): Long = when {
        latestMessageTimestampMs > 0L -> latestMessageTimestampMs
        notificationWhenMs > 0L -> notificationWhenMs
        else -> postTimeMs
    }

    fun isStaleNotification(
        effectiveMsgTimeMs: Long,
        nowMs: Long,
        maxAgeMs: Long = MAX_NOTIFICATION_AGE_MS
    ): Boolean = effectiveMsgTimeMs > 0L && (nowMs - effectiveMsgTimeMs) > maxAgeMs

    fun buildStableEventKey(sbnKey: String, dedupSignature: String): String =
        "$sbnKey|$dedupSignature"

    fun parsePersistedEntries(rawJson: String?): LinkedHashMap<String, Long> {
        val result = LinkedHashMap<String, Long>()
        val trimmed = rawJson?.trim().orEmpty()
        if (!trimmed.startsWith("{")) return result
        try {
            val obj = JSONObject(trimmed)
            val entries = mutableListOf<Pair<String, Long>>()
            val keys = obj.keys()
            while (keys.hasNext()) {
                val key = keys.next()?.trim().orEmpty()
                if (key.isNotEmpty()) {
                    val ts = obj.optLong(key, 0L)
                    if (ts > 0L) {
                        entries.add(key to ts)
                    }
                }
            }
            entries.sortBy { it.second }
            for ((k, v) in entries) {
                result[k] = v
            }
        } catch (_: Exception) {
            // Ignore malformed persisted bridge dedup state
        }
        return result
    }

    fun serializeEntries(map: Map<String, Long>): String {
        val obj = JSONObject()
        for ((key, ts) in map) {
            if (key.isNotBlank() && ts > 0L) {
                obj.put(key, ts)
            }
        }
        return obj.toString()
    }

    fun pruneAndTrim(
        map: LinkedHashMap<String, Long>,
        nowMs: Long,
        windowMs: Long,
        maxSize: Int = MAX_CACHE_SIZE
    ) {
        val it = map.entries.iterator()
        while (it.hasNext()) {
            val entry = it.next()
            if (nowMs - entry.value > windowMs) {
                it.remove()
            }
        }
        while (map.size > maxSize) {
            val firstKey = map.keys.firstOrNull() ?: break
            map.remove(firstKey)
        }
    }

    /**
     * Evaluates staleness, 12-hour stable-key dedup, 5-minute cross-key signature dedup,
     * and active-alarm overlap. Updates [seenEventKeys] and [seenSignatures] in place.
     *
     * @return true if the alarm should fire; false if dropped/deduplicated.
     */
    fun shouldTrigger(
        seenEventKeys: LinkedHashMap<String, Long>,
        seenSignatures: LinkedHashMap<String, Long>,
        eventKey: String,
        dedupSignature: String,
        matchedMarker: String,
        effectiveMsgTimeMs: Long,
        nowMs: Long,
        activeTitle: String? = null,
        activeStartedAtMs: Long = 0L,
        eventKeyWindowMs: Long = EVENT_KEY_DEDUP_WINDOW_MS,
        signatureWindowMs: Long = SIGNATURE_DEDUP_WINDOW_MS,
        maxNotificationAgeMs: Long = MAX_NOTIFICATION_AGE_MS,
        maxCacheSize: Int = MAX_CACHE_SIZE
    ): Boolean {
        pruneAndTrim(seenEventKeys, nowMs, eventKeyWindowMs, maxCacheSize)
        pruneAndTrim(seenSignatures, nowMs, signatureWindowMs, maxCacheSize)

        if (isStaleNotification(effectiveMsgTimeMs, nowMs, maxNotificationAgeMs)) {
            return false
        }

        if (eventKey.isNotBlank() && seenEventKeys.containsKey(eventKey)) {
            val originalTs = seenEventKeys.remove(eventKey)
            if (originalTs != null) {
                seenEventKeys[eventKey] = originalTs
            }
            return false
        }

        if (dedupSignature.isNotBlank() && seenSignatures.containsKey(dedupSignature)) {
            return false
        }

        if (activeTitle != null &&
            (nowMs - activeStartedAtMs) in 0L..signatureWindowMs &&
            activeTitle.contains(matchedMarker, ignoreCase = true)
        ) {
            return false
        }

        if (eventKey.isNotBlank()) {
            seenEventKeys.remove(eventKey)
            seenEventKeys[eventKey] = nowMs
            pruneAndTrim(seenEventKeys, nowMs, eventKeyWindowMs, maxCacheSize)
        }
        if (dedupSignature.isNotBlank()) {
            seenSignatures.remove(dedupSignature)
            seenSignatures[dedupSignature] = nowMs
            pruneAndTrim(seenSignatures, nowMs, signatureWindowMs, maxCacheSize)
        }
        return true
    }
}

package com.ticketreservation.sunlightalarm

import org.json.JSONArray
import org.json.JSONException
import org.json.JSONObject
import java.net.HttpURLConnection
import java.net.URI
import java.net.URLEncoder

/**
 * Shared pure-JVM helpers for HTTPS ntfy SSE/poll/publish URLs, Bearer auth headers,
 * and safe server display names (never exposing tokens in URLs or logs).
 */
object NtfyHttpHelper {
    fun normalizeBearerToken(rawToken: String?): String {
        val clean = rawToken?.trim().orEmpty()
        if (clean.isEmpty()) return ""
        require(!clean.any { it.isWhitespace() || it.code < 0x20 || it.code == 0x7F }) {
            "ntfy Bearer token must not contain whitespace or control characters."
        }
        return clean
    }

    fun applyBearerAuthHeader(conn: HttpURLConnection, rawToken: String?) {
        val clean = normalizeBearerToken(rawToken)
        if (clean.isNotEmpty()) {
            conn.setRequestProperty("Authorization", "Bearer $clean")
        }
    }

    fun formatServerHost(server: String): String =
        try {
            val uri = URI(server.trim())
            val host = uri.host ?: return server.trim().removePrefix("https://")
            if (uri.port > 0) "$host:${uri.port}" else host
        } catch (_: Exception) {
            server.trim().removePrefix("https://")
        }

    fun buildSseUrl(
        server: String = AlarmPreferences.DEFAULT_SERVER,
        topic: String,
        since: String = "30s"
    ): String {
        val cleanServer = server.trim().trimEnd('/')
        require(CryptoAuth.isStrictHttpsUrl(cleanServer)) {
            "ntfy SSE server URL must use strict https://: ${CryptoAuth.redactSecrets(server)}"
        }
        val cleanTopic = TopicSanitizer.sanitize(topic, fallback = "")
        require(cleanTopic.isNotEmpty()) { "ntfy SSE topic cannot be blank." }
        val encodedTopic = URLEncoder.encode(cleanTopic, "UTF-8").replace("+", "%20")
        val encodedSince = URLEncoder.encode(since.trim().ifEmpty { "30s" }, "UTF-8")
        return "$cleanServer/$encodedTopic/sse?since=$encodedSince"
    }
}

data class SseFrame(
    val event: String,
    val data: String
)

data class SseMetadata(
    val event: String,
    val id: String?,
    val timeSec: Long
)

/**
 * Pure-Kotlin Server-Sent Events (SSE) line accumulator following W3C SSE rules:
 * - Comment lines starting with `:` are ignored (and keep the socket alive).
 * - `event:` sets the event name for the current block (defaults to `"message"`).
 * - `data:` lines accumulate until a blank line dispatches the complete [SseFrame].
 */
class SseLineAccumulator {
    companion object {
        private const val MAX_EVENT_DATA_CHARS = 262_144
    }

    private var currentEvent: String = "message"
    private val dataBuilder = StringBuilder()
    private var sawLine = false
    private var overflowed = false

    fun feedLine(rawLine: String): SseFrame? {
        val line = if (!sawLine && rawLine.startsWith("\uFEFF")) {
            rawLine.removePrefix("\uFEFF")
        } else {
            rawLine
        }
        sawLine = true

        if (line.isEmpty()) {
            val eventName = currentEvent
            currentEvent = "message"
            val wasOverflowed = overflowed
            overflowed = false
            if (wasOverflowed || dataBuilder.isEmpty()) {
                dataBuilder.setLength(0)
                return null
            }
            val payload = dataBuilder.toString()
            dataBuilder.setLength(0)
            return SseFrame(event = eventName, data = payload)
        }

        if (line.startsWith(":")) {
            return null
        }

        if (line.startsWith("event:")) {
            currentEvent = line.removePrefix("event:").trim().ifEmpty { "message" }
            return null
        }

        if (line.startsWith("data:")) {
            if (overflowed) return null
            val chunk = line.removePrefix("data:").trim()
            if (dataBuilder.length + chunk.length + 1 > MAX_EVENT_DATA_CHARS) {
                overflowed = true
                dataBuilder.setLength(0)
                return null
            }
            if (dataBuilder.isNotEmpty()) {
                dataBuilder.append('\n')
            }
            dataBuilder.append(chunk)
        }

        return null
    }

    fun reset() {
        currentEvent = "message"
        dataBuilder.setLength(0)
        sawLine = false
        overflowed = false
    }
}

/**
 * Tracks the in-memory ntfy.sh SSE cursor for reconnects within the current
 * service session while keeping fresh starts at `?since=30s`.
 */
class SseCursorTracker(
    private val staleMessageWindowSec: Long = 300L,
    private val overlapSec: Long = 5L
) {
    companion object {
        private val VALID_ID_REGEX = Regex("^[A-Za-z0-9_-]{1,64}$")

        fun extractMetadata(frame: SseFrame): SseMetadata? {
            val trimmed = frame.data.trimStart()
            if (!trimmed.startsWith("{")) return null
            val obj = try {
                JSONObject(trimmed)
            } catch (_: JSONException) {
                return null
            }
            val event = if (obj.isNull("event")) "" else obj.optString("event", "").trim()
            val id = if (obj.isNull("id")) null else obj.optString("id", "").trim().ifEmpty { null }
            val timeSec = if (obj.isNull("time")) 0L else obj.optLong("time", 0L).coerceAtLeast(0L)
            return SseMetadata(event = event, id = id, timeSec = timeSec)
        }

        fun isMessageFrame(frame: SseFrame): Boolean =
            frame.event.equals("message", ignoreCase = false)

        fun parseRetryAfterMs(headerValue: String?): Long? {
            val seconds = headerValue?.trim()?.toLongOrNull() ?: return null
            if (seconds <= 0L) return null
            return (seconds * 1000L).coerceIn(5_000L, 120_000L)
        }
    }

    @Volatile
    private var lastMessageId: String? = null

    @Volatile
    private var lastMessageTimeSec: Long = 0L

    @Volatile
    private var lastStreamTimeSec: Long = 0L

    @Synchronized
    fun reset() {
        lastMessageId = null
        lastMessageTimeSec = 0L
        lastStreamTimeSec = 0L
    }

    @Synchronized
    fun recordFrame(frame: SseFrame) {
        val meta = extractMetadata(frame) ?: return
        if (meta.timeSec > lastStreamTimeSec) {
            lastStreamTimeSec = meta.timeSec
        }
        if (isMessageFrame(frame) && meta.event == "message") {
            val id = meta.id
            if (id != null && VALID_ID_REGEX.matches(id)) {
                lastMessageId = id
                if (meta.timeSec > 0L) {
                    lastMessageTimeSec = meta.timeSec
                }
            }
        }
    }

    @Synchronized
    fun buildSinceQueryValue(): String {
        val msgId = lastMessageId
        val streamTime = lastStreamTimeSec
        val msgTime = lastMessageTimeSec
        if (msgId != null) {
            if (streamTime <= 0L || (msgTime > 0L && (streamTime - msgTime) <= staleMessageWindowSec)) {
                return msgId
            }
        }
        if (streamTime > 0L) {
            return (streamTime - overlapSec).coerceAtLeast(1L).toString()
        }
        return "30s"
    }
}

/**
 * Pure-Kotlin bounded FIFO alert ID persistence helpers so restarts within the
 * `?since=30s` window never re-fire a previously triggered alarm.
 */
object AlertIdHistory {
    const val MAX_PERSISTED_IDS = 50
    const val MAX_MEMORY_IDS = 100

    fun parsePersistedIds(rawJson: String?, lastAlertId: String?): List<String> {
        val ordered = LinkedHashSet<String>()
        val trimmedJson = rawJson?.trim().orEmpty()
        if (trimmedJson.startsWith("[")) {
            try {
                val arr = JSONArray(trimmedJson)
                for (i in 0 until arr.length()) {
                    if (!arr.isNull(i)) {
                        val id = arr.optString(i, "").trim()
                        if (id.isNotEmpty()) {
                            ordered.add(id)
                        }
                    }
                }
            } catch (_: JSONException) {
                // Ignore malformed persisted history and fall back to lastAlertId
            }
        }
        val cleanLast = lastAlertId?.trim().orEmpty()
        if (cleanLast.isNotEmpty()) {
            ordered.remove(cleanLast)
            ordered.add(cleanLast)
        }
        return ordered.toList()
    }

    fun appendPersistedId(
        rawJson: String?,
        newId: String,
        maxSize: Int = MAX_PERSISTED_IDS
    ): String {
        val clean = newId.trim()
        val list = parsePersistedIds(rawJson, null).toMutableList()
        if (clean.isNotEmpty()) {
            list.remove(clean)
            list.add(clean)
        }
        while (list.size > maxSize) {
            list.removeAt(0)
        }
        val arr = JSONArray()
        for (id in list) {
            arr.put(id)
        }
        return arr.toString()
    }
}

package com.ticketreservation.sunlightalarm

import android.content.Context
import android.util.Log
import java.io.BufferedReader
import java.io.InputStreamReader
import java.net.HttpURLConnection
import java.net.URL
import java.net.URLEncoder

/**
 * Fast one-shot HTTPS poller (`https://ntfy.sh/<topic>/json?poll=1&since=15m`) used as a
 * Doze / 5G-CGNAT recovery path when [ListenerRestartReceiver] or [ListenerWatchdogWorker]
 * wakes up while [NtfyListenerService] is killed, blocked from FGS start, or had a dead/stale socket.
 */
object NtfyOneShotPoller {

    private const val TAG = "NtfyOneShotPoller"
    private const val DEFAULT_CONNECT_TIMEOUT_MS = 8_000
    private const val DEFAULT_READ_TIMEOUT_MS = 8_000

    fun buildPollUrl(
        server: String = AlarmPreferences.DEFAULT_SERVER,
        topic: String,
        since: String = ListenerWatchdogPolicy.POLL_LOOKBACK_WINDOW
    ): String {
        val cleanServer = server.trim().trimEnd('/')
        require(CryptoAuth.isStrictHttpsUrl(cleanServer)) {
            "ntfy poll server URL must use https://: ${CryptoAuth.redactSecrets(server)}"
        }
        val cleanTopic = TopicSanitizer.sanitize(topic)
        val encodedTopic = URLEncoder.encode(cleanTopic, "UTF-8").replace("+", "%20")
        val encodedSince = URLEncoder.encode(since.trim().ifEmpty { "15m" }, "UTF-8")
        return "$cleanServer/$encodedTopic/json?poll=1&since=$encodedSince"
    }

    fun fetchPollLines(
        urlString: String,
        connectTimeoutMs: Int = DEFAULT_CONNECT_TIMEOUT_MS,
        readTimeoutMs: Int = DEFAULT_READ_TIMEOUT_MS,
        ntfyToken: String = ""
    ): List<String> = fetchPollLinesWithOpener(
        urlString = urlString,
        connectTimeoutMs = connectTimeoutMs,
        readTimeoutMs = readTimeoutMs,
        ntfyToken = ntfyToken,
        connectionOpener = null
    )

    internal fun fetchPollLinesWithOpener(
        urlString: String,
        connectTimeoutMs: Int = DEFAULT_CONNECT_TIMEOUT_MS,
        readTimeoutMs: Int = DEFAULT_READ_TIMEOUT_MS,
        ntfyToken: String = "",
        connectionOpener: ((String) -> HttpURLConnection)? = null
    ): List<String> {
        require(CryptoAuth.isStrictHttpsUrl(urlString)) {
            "Poller URL must use https://: ${CryptoAuth.redactSecrets(urlString)}"
        }
        val cleanToken = NtfyHttpHelper.normalizeBearerToken(ntfyToken)
        var conn: HttpURLConnection? = null
        return try {
            conn = (connectionOpener?.invoke(urlString)
                ?: (URL(urlString).openConnection() as HttpURLConnection)).apply {
                requestMethod = "GET"
                connectTimeout = connectTimeoutMs
                readTimeout = readTimeoutMs
                useCaches = false
                setRequestProperty("Accept", "application/x-ndjson")
                setRequestProperty("Accept-Encoding", "identity")
                setRequestProperty("Cache-Control", "no-cache")
                NtfyHttpHelper.applyBearerAuthHeader(this, cleanToken)
            }
            val code = conn.responseCode
            if (code !in 200..299) {
                throw IllegalStateException("HTTP $code from ntfy poll")
            }
            BufferedReader(InputStreamReader(conn.inputStream, Charsets.UTF_8)).use { reader ->
                val out = mutableListOf<String>()
                while (true) {
                    val line = reader.readLine() ?: break
                    val trimmed = line.trim()
                    if (trimmed.isNotEmpty()) {
                        out.add(trimmed)
                    }
                }
                out
            }
        } finally {
            conn?.disconnect()
        }
    }

    fun parsePollLines(
        lines: Iterable<String>,
        remotePin: String = "",
        requireSignedAlerts: Boolean = true,
        replayCache: NonceReplayCache? = null,
        seenIds: MutableSet<String>? = null,
        nowMs: Long = System.currentTimeMillis(),
        maxClockSkewMs: Long = ListenerWatchdogPolicy.POLL_MAX_CLOCK_SKEW_MS,
        strictV2Only: Boolean? = null,
        expectedTopic: String? = null,
        expectedChannel: String? = "ntfy-alert",
        requireContextBinding: Boolean? = null,
        hasStoredAuthKey: Boolean = false,
        onVerifiedNonce: ((String) -> Unit)? = null
    ): List<NtfyAlarmPayload> {
        val triggered = mutableListOf<NtfyAlarmPayload>()
        for (line in lines) {
            val payload = NtfyEventFilter.parseAndFilter(
                jsonLine = line,
                remotePin = remotePin,
                requireSignedAlerts = requireSignedAlerts,
                replayCache = replayCache,
                nowMs = nowMs,
                maxClockSkewMs = maxClockSkewMs,
                strictV2Only = strictV2Only,
                expectedTopic = expectedTopic,
                expectedChannel = expectedChannel,
                requireContextBinding = requireContextBinding,
                hasStoredAuthKey = hasStoredAuthKey,
                onVerifiedNonce = onVerifiedNonce
            ) ?: continue
            if (payload.id.isNotBlank() && seenIds != null) {
                if (!seenIds.add(payload.id)) {
                    continue
                }
            }
            triggered.add(payload)
        }
        return triggered
    }

    fun pollMissedAlerts(
        context: Context,
        connectTimeoutMs: Int = DEFAULT_CONNECT_TIMEOUT_MS,
        readTimeoutMs: Int = DEFAULT_READ_TIMEOUT_MS
    ): Int {
        val appContext = context.applicationContext
        if (!AlarmPreferences.isListenerEnabled(appContext)) {
            return 0
        }
        val topic = AlarmPreferences.getTopic(appContext)
        val server = AlarmPreferences.getNtfyServer(appContext)
        val ntfyToken = AlarmPreferences.getNtfyToken(appContext)
        val pollUrl = buildPollUrl(
            server = server,
            topic = topic,
            since = ListenerWatchdogPolicy.POLL_LOOKBACK_WINDOW
        )
        return try {
            val lines = fetchPollLines(
                urlString = pollUrl,
                connectTimeoutMs = connectTimeoutMs,
                readTimeoutMs = readTimeoutMs,
                ntfyToken = ntfyToken
            )
            var triggeredCount = 0
            for (line in lines) {
                val payload = SunlightAlarmDispatcher.processNtfyJsonLine(
                    context = appContext,
                    jsonLine = line,
                    maxClockSkewMs = ListenerWatchdogPolicy.POLL_MAX_CLOCK_SKEW_MS,
                    sourceLabel = "poll=1"
                )
                if (payload != null) {
                    triggeredCount++
                }
            }
            if (triggeredCount > 0) {
                Log.i(TAG, "One-shot poll caught $triggeredCount missed alert(s) on $topic")
            }
            triggeredCount
        } catch (e: Exception) {
            val safeUrl = CryptoAuth.redactSecrets(pollUrl)
            val safeMsg = CryptoAuth.redactSecrets(e.message ?: e.javaClass.simpleName)
            Log.w(TAG, "One-shot ntfy poll failed ($safeUrl): $safeMsg")
            0
        }
    }
}

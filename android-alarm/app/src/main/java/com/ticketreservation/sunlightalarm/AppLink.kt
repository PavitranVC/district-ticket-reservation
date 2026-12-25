package com.ticketreservation.sunlightalarm

import org.json.JSONArray
import org.json.JSONObject
import java.io.BufferedReader
import java.io.ByteArrayOutputStream
import java.io.IOException
import java.io.InputStreamReader
import java.net.HttpURLConnection
import java.net.SocketTimeoutException
import java.net.URL
import java.util.Base64
import java.util.UUID
import java.util.zip.Inflater

/** Answer of the PC app; [status] 0 means the PC did not answer at all. */
data class AppReply(val status: Int, val data: JSONObject) {
    val ok: Boolean get() = status == 200
    val error: String get() = data.optString("error", "Something went wrong.")
}

/** One show in the picker. Bit order is shared with PhoneApi.shows in src/phone_link.py. */
data class ShowRow(val id: String, val theatre: String, val format: String, val time: String, val flags: Int) {
    val tracked get() = flags and 1 != 0
    val starred get() = flags and 2 != 0
    val started get() = flags and 4 != 0
    val soldOut get() = flags and 8 != 0
    val gone get() = flags and 16 != 0
    val followed get() = flags and 32 != 0
}

/** Taps that are not saved yet. Tapping twice returns to the saved state. */
class PendingTaps {
    private val changed = linkedMapOf<String, Boolean>()
    private val stars = linkedMapOf<String, Boolean>()

    val count: Int get() = changed.size + stars.size

    fun isTracked(row: ShowRow): Boolean = changed[row.id] ?: row.tracked

    fun isStarred(row: ShowRow): Boolean = stars[row.id] ?: row.starred

    fun toggle(row: ShowRow) {
        val next = !isTracked(row)
        if (next && row.started) return
        if (next == row.tracked) changed.remove(row.id) else changed[row.id] = next
        if (!next && isStarred(row)) setStar(row, false)
    }

    fun toggleStar(row: ShowRow) {
        if (isStarred(row)) return setStar(row, false)
        if (row.started || row.gone) return
        if (!isTracked(row)) toggle(row)
        setStar(row, true)
    }

    private fun setStar(row: ShowRow, on: Boolean) {
        if (on == row.starred) stars.remove(row.id) else stars[row.id] = on
    }

    fun clear() {
        changed.clear()
        stars.clear()
    }

    fun toBody(runId: String, date: String): JSONObject = JSONObject().apply {
        put("run_id", runId)
        put("date", date)
        put("on", JSONArray(changed.filterValues { it }.keys.toList()))
        put("off", JSONArray(changed.filterValues { !it }.keys.toList()))
        put("star", JSONArray(stars.filterValues { it }.keys.toList()))
        put("unstar", JSONArray(stars.filterValues { !it }.keys.toList()))
    }
}

/**
 * Small encrypted requests to the PC app over ntfy. The PC does all District work; this object
 * only signs a question, waits for the answer and checks it. Mirrors src/phone_link.py.
 */
object AppLink {
    const val REQUEST_SUFFIX = "-app"
    const val REPLY_SUFFIX = "-app-out"
    const val REQUEST_CHANNEL = "app-request"
    const val REPLY_CHANNEL = "app-reply"
    private const val MAX_PARTS = 8
    private const val MAX_UNPACKED_BYTES = 1_000_000
    const val ANSWER_TIMEOUT_MS = 20_000
    // Counts per server address. Mobile IPv6 sometimes swallows a connection, and the next address
    // then works at once, so waiting long here only makes every screen slow.
    private const val CONNECT_TIMEOUT_MS = 2_500
    private val READ_ONLY = setOf("home", "shows")

    fun buildRequest(
        op: String,
        body: JSONObject,
        requestId: String,
        key: String,
        topic: String,
        nowMs: Long = System.currentTimeMillis()
    ): String = CryptoAuth.signEnvelope(
        payload = JSONObject().put("type", "APP_REQUEST").put("id", requestId).put("op", op).put("body", body),
        secret = CryptoAuth.normalizeAuthKey(key),
        nowMs = nowMs,
        topic = topic + REQUEST_SUFFIX,
        channel = REQUEST_CHANNEL
    )

    /** Collects the parts of one answer and ignores everything that is not it. */
    class ReplyCollector(private val requestId: String, private val key: String, private val topic: String) {
        private val parts = sortedMapOf<Int, ByteArray>()

        fun accept(jsonLine: String, nowMs: Long = System.currentTimeMillis()): AppReply? {
            val event = try {
                JSONObject(jsonLine)
            } catch (_: Exception) {
                return null
            }
            if (event.optString("event") != "message") return null
            val result = CryptoAuth.verifyEnvelope(
                envelopeJson = event.optString("message"),
                secret = key,
                nowMs = nowMs,
                strictV2Only = true,
                expectedTopic = topic + REPLY_SUFFIX,
                expectedChannel = REPLY_CHANNEL,
                requireContextBinding = true
            )
            val payload = result.payload
            if (!result.valid || payload == null) return null
            if (payload.optString("type") != "APP_REPLY" || payload.optString("re") != requestId) return null
            val total = payload.optInt("parts")
            val part = payload.optInt("part", -1)
            if (total !in 1..MAX_PARTS || part !in 0 until total) return null
            return try {
                parts[part] = Base64.getDecoder().decode(payload.optString("data"))
                if (parts.size < total) return null
                val packed = ByteArrayOutputStream().apply { parts.values.forEach { write(it) } }.toByteArray()
                AppReply(payload.optInt("status"), JSONObject(unpack(packed)))
            } catch (_: Exception) {
                AppReply(0, errorData("The answer from the PC could not be read."))
            }
        }
    }

    internal fun unpack(packed: ByteArray): String {
        val inflater = Inflater()
        try {
            inflater.setInput(packed)
            val out = ByteArrayOutputStream()
            val buffer = ByteArray(8192)
            while (!inflater.finished()) {
                val n = inflater.inflate(buffer)
                if (n == 0 || out.size() + n > MAX_UNPACKED_BYTES) throw IOException("Bad answer")
                out.write(buffer, 0, n)
            }
            return out.toString("UTF-8")
        } finally {
            inflater.end()
        }
    }

    fun parseShows(data: JSONObject): List<ShowRow> {
        val theatres = data.getJSONArray("theatres")
        val formats = data.getJSONArray("formats")
        val rows = data.getJSONArray("shows")
        return (0 until rows.length()).map { i ->
            val row = rows.getJSONArray(i)
            ShowRow(
                id = row.getString(0),
                theatre = theatres.getString(row.getInt(1)),
                format = formats.getString(row.getInt(2)),
                time = row.getString(3),
                flags = row.getInt(4)
            )
        }
    }

    fun errorData(message: String): JSONObject = JSONObject().put("error", message)

    /**
     * Blocking; call it off the main thread. A lost question that only reads is asked once more;
     * actions are never repeated, because the first one may have worked.
     */
    fun ask(
        server: String,
        topic: String,
        key: String,
        ntfyToken: String,
        op: String,
        body: JSONObject = JSONObject(),
        timeoutMs: Int = ANSWER_TIMEOUT_MS,
        opener: (String) -> HttpURLConnection = { URL(it).openConnection() as HttpURLConnection }
    ): AppReply {
        if (op !in READ_ONLY) return askOnce(server, topic, key, ntfyToken, op, body, timeoutMs, opener)
        val firstMs = timeoutMs * 2 / 5
        val first = askOnce(server, topic, key, ntfyToken, op, body, firstMs, opener)
        if (first.status != 0 || first.error != NO_ANSWER) return first
        return askOnce(server, topic, key, ntfyToken, op, body, timeoutMs - firstMs, opener)
    }

    /** Listens first, then asks, so no answer is missed. */
    private fun askOnce(
        server: String,
        topic: String,
        key: String,
        ntfyToken: String,
        op: String,
        body: JSONObject,
        timeoutMs: Int,
        opener: (String) -> HttpURLConnection
    ): AppReply {
        if (!CryptoAuth.isMasterKeyFormat(key)) return AppReply(0, errorData("Pair this phone with the PC app first."))
        val requestId = UUID.randomUUID().toString()
        var listen: HttpURLConnection? = null
        return try {
            val token = NtfyHttpHelper.normalizeBearerToken(ntfyToken)
            val listenUrl = RemoteCommandSender.buildCommandUrl(server, topic + REPLY_SUFFIX) + "/json"
            val sendUrl = RemoteCommandSender.buildCommandUrl(server, topic + REQUEST_SUFFIX)
            listen = opener(listenUrl).apply {
                connectTimeout = CONNECT_TIMEOUT_MS
                readTimeout = timeoutMs
                setRequestProperty("Accept-Encoding", "identity") // compressed lines could be held back
                NtfyHttpHelper.applyBearerAuthHeader(this, token)
            }
            checkCode(listen.responseCode)
            val reader = BufferedReader(InputStreamReader(listen.inputStream, Charsets.UTF_8))
            send(opener(sendUrl), token, buildRequest(op, body, requestId, key, topic))
            val collector = ReplyCollector(requestId, key, topic)
            val deadline = System.nanoTime() + timeoutMs * 1_000_000L
            while (System.nanoTime() < deadline) {
                val line = reader.readLine() ?: break
                collector.accept(line)?.let { return it }
            }
            AppReply(0, errorData(NO_ANSWER))
        } catch (_: SocketTimeoutException) {
            AppReply(0, errorData(NO_ANSWER))
        } catch (e: TooManyRequestsException) {
            AppReply(0, errorData("Too many messages for now. Try again in a few minutes."))
        } catch (e: IllegalArgumentException) {
            AppReply(0, errorData("The pairing on this phone is not valid. Pair it again."))
        } catch (_: IOException) {
            AppReply(0, errorData("No connection. Check the phone's internet."))
        } finally {
            listen?.disconnect()
        }
    }

    private const val NO_ANSWER = "The PC did not answer. Check that it is on and the seat tracker app is open."

    private class TooManyRequestsException : IOException()

    private fun checkCode(code: Int) {
        if (code == 429) throw TooManyRequestsException()
        if (code !in 200..299) throw IOException("HTTP $code")
    }

    private fun send(conn: HttpURLConnection, token: String, message: String) {
        try {
            conn.requestMethod = "POST"
            conn.connectTimeout = CONNECT_TIMEOUT_MS
            conn.readTimeout = 10_000
            conn.doOutput = true
            conn.setRequestProperty("Content-Type", "text/plain; charset=utf-8")
            conn.setRequestProperty("Title", "Encrypted App Request")
            conn.setRequestProperty("Tags", "lock")
            conn.setRequestProperty("Priority", "min")
            NtfyHttpHelper.applyBearerAuthHeader(conn, token)
            conn.outputStream.use { it.write(message.toByteArray(Charsets.UTF_8)) }
            checkCode(conn.responseCode)
        } finally {
            conn.disconnect()
        }
    }
}

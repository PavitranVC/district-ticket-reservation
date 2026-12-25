package com.ticketreservation.sunlightalarm

import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test
import java.io.ByteArrayInputStream
import java.io.ByteArrayOutputStream
import java.io.IOException
import java.io.InputStream
import java.net.HttpURLConnection
import java.net.URL

class AppLinkTest {
    private val key = "dtk_" + "0123456789abcdef".repeat(4)
    private val topic = "demo-topic"
    private val at = 1797300000000L

    /** Made by encode_reply and sign_envelope in the Python code, for request "req-1". */
    private val fromPc = "{\"alg\":\"AES-256-GCM+HMAC-SHA256\",\"ct\":\"bbgugGRHE7ps3joNjH4+CxrO91Tqg3zFNG95KVcxkBxKp02QgeAL" +
        "zg7Wt2198R2O+6iNcVph5ZwTC+RclTQCFn9ADyeChcdpbg81piq+MXfjdA/VoHrLJ5OoWvwT0A/OtdbJboEZKeiahdFPJYAa9O6yswjMUJ2BuOMpz" +
        "Zoe1eRqqGgB3u0/W6ZIiWP54oInrXb3ZuFjL+Hr+Vgd4ta+x9ZzdBT2osw=\",\"ctx\":\"d7a9fd39280cf693\",\"iv\":\"00112233445566778899aabb\"," +
        "\"nonce\":\"00112233445566778899aabbccddeeff\",\"sig\":\"c4aa88ec57d9f4f7ef358838125265b3aa9a3a707efbd73e99631d765cebb335\"," +
        "\"ts\":1797300000000,\"v\":2}"

    private fun event(message: String) = JSONObject().put("event", "message").put("message", message).toString()

    @Test
    fun readsAnAnswerMadeByThePcCode() {
        val reply = AppLink.ReplyCollector("req-1", key, topic).accept(event(fromPc), at)!!
        assertTrue(reply.ok)
        assertEquals("Dune \u2605", reply.data.getString("title"))
        assertEquals(2, reply.data.getJSONArray("dates").getJSONArray(0).getInt(1))
    }

    @Test
    fun ignoresAnswersThatAreNotForThisRequest() {
        assertNull(AppLink.ReplyCollector("req-2", key, topic).accept(event(fromPc), at))
        assertNull(AppLink.ReplyCollector("req-1", key, "other-topic").accept(event(fromPc), at))
        assertNull(AppLink.ReplyCollector("req-1", "dtk_" + "f".repeat(64), topic).accept(event(fromPc), at))
        assertNull(AppLink.ReplyCollector("req-1", key, topic).accept(event(fromPc), at + 600_000))
        val collector = AppLink.ReplyCollector("req-1", key, topic)
        for (line in listOf("", "not json", "{\"event\":\"keepalive\"}", event("hello"))) assertNull(collector.accept(line, at))
    }

    @Test
    fun requestIsEncryptedAndBoundToItsChannel() {
        val sealed = AppLink.buildRequest("run", JSONObject().put("action", "pause"), "id-1", key, topic, at)
        assertFalse(sealed.contains("pause"))
        fun open(channel: String) = CryptoAuth.verifyEnvelope(
            envelopeJson = sealed, secret = key, nowMs = at, strictV2Only = true,
            expectedTopic = topic + AppLink.REQUEST_SUFFIX, expectedChannel = channel, requireContextBinding = true
        )
        assertFalse(open(AppLink.REPLY_CHANNEL).valid)
        val payload = open(AppLink.REQUEST_CHANNEL).payload!!
        assertEquals("APP_REQUEST", payload.getString("type"))
        assertEquals("pause", payload.getJSONObject("body").getString("action"))
    }

    private class FakeConnection(url: String, val code: Int, val lines: String = "") : HttpURLConnection(URL(url)) {
        val sent = ByteArrayOutputStream()
        override fun connect() = Unit
        override fun disconnect() = Unit
        override fun usingProxy() = false
        override fun getResponseCode() = code
        override fun getInputStream(): InputStream = ByteArrayInputStream(lines.toByteArray())
        override fun getOutputStream() = sent
    }

    @Test
    fun listensBeforeAskingAndExplainsFailures() {
        val opened = mutableListOf<FakeConnection>()
        fun ask(code: Int): AppReply {
            opened.clear()
            return AppLink.ask("https://ntfy.sh", topic, key, "", "home", timeoutMs = 2_000) { url ->
                FakeConnection(url, code, "{\"event\":\"open\"}\n").also { opened.add(it) }
            }
        }
        assertTrue(ask(200).error.contains("did not answer"))
        val once = listOf("/demo-topic-app-out/json", "/demo-topic-app")
        assertEquals(once + once, opened.map { it.url.path }) // a lost read is asked once more
        assertEquals("identity", opened[0].getRequestProperty("Accept-Encoding"))
        assertTrue(opened[1].sent.size() in 1..4096)
        assertTrue(ask(429).error.contains("Too many"))
        assertTrue(ask(500).error.contains("No connection"))
        val offline = AppLink.ask("https://ntfy.sh", topic, key, "", "home") { throw IOException("offline") }
        assertTrue(offline.error.contains("No connection"))
        val unpaired = AppLink.ask("https://ntfy.sh", topic, "", "", "home") { throw AssertionError("must not connect") }
        assertTrue(unpaired.error.contains("Pair this phone"))
    }

    @Test
    fun actionsAreNeverSentTwice() {
        for (op in listOf("tracker", "run", "mode", "refresh", "track")) {
            val sent = mutableListOf<String>()
            val reply = AppLink.ask("https://ntfy.sh", topic, key, "", op, timeoutMs = 500) { url ->
                sent.add(URL(url).path)
                FakeConnection(url, 200, "{\"event\":\"open\"}\n")
            }
            assertEquals(0, reply.status)
            assertEquals(op, 1, sent.count { it == "/demo-topic-app" })
        }
    }

    @Test
    fun showsKeepTheFlagsOfThePc() {
        val data = JSONObject(
            """{"theatres":["A","B"],"formats":["2D"],"shows":[["x",1,0,"18:30",35],["y",0,0,"10:00",28]]}"""
        )
        val (x, y) = AppLink.parseShows(data)
        assertEquals("B", x.theatre)
        assertTrue(x.tracked && x.starred && x.followed && !x.started && !x.soldOut && !x.gone)
        assertTrue(y.started && y.soldOut && y.gone && !y.tracked)
    }

    @Test
    fun tapsOnlySendWhatChanged() {
        val plain = ShowRow("a", "T", "2D", "10:00", 0)
        val tracked = ShowRow("b", "T", "2D", "12:00", 3)
        val started = ShowRow("c", "T", "2D", "08:00", 4)
        val taps = PendingTaps()
        taps.toggle(plain)
        taps.toggle(plain)
        taps.toggle(started)
        taps.toggleStar(started)
        assertEquals(0, taps.count)
        taps.toggle(tracked)
        assertFalse(taps.isTracked(tracked) || taps.isStarred(tracked))
        assertEquals("[\"b\"]", taps.toBody("r", "2026-12-26").getJSONArray("unstar").toString())
        taps.toggleStar(plain)
        val body = taps.toBody("r", "2026-12-26")
        assertEquals("[\"a\"]", body.getJSONArray("on").toString())
        assertEquals("[\"b\"]", body.getJSONArray("off").toString())
        assertEquals("[\"a\"]", body.getJSONArray("star").toString())
        taps.clear()
        assertEquals(0, taps.toBody("r", "2026-12-26").getJSONArray("star").length())
        val other = ShowRow("d", "T", "2D", "15:00", 1)
        taps.toggleStar(plain)
        taps.toggleStar(other) // several shows can be starred
        assertTrue(taps.isStarred(plain) && taps.isStarred(other) && taps.isStarred(tracked))
        taps.toggleStar(other)
        assertEquals("[\"a\"]", taps.toBody("r", "2026-12-26").getJSONArray("star").toString())
    }
}

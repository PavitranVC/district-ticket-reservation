package com.ticketreservation.sunlightalarm

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class NtfySseStreamHelperTest {

    @Test
    fun sseLineAccumulator_handlesOpenKeepaliveCommentsAndMessageEvents() {
        val acc = SseLineAccumulator()

        // Leading BOM + comment line should be ignored cleanly
        assertNull(acc.feedLine("\uFEFF: keepalive ping"))

        // event: open
        assertNull(acc.feedLine("event: open"))
        assertNull(acc.feedLine("""data: {"id":"op1","time":1700000000,"event":"open","topic":"dune"}"""))
        val openFrame = acc.feedLine("")
        assertNotNull(openFrame)
        assertEquals("open", openFrame!!.event)
        assertFalse(SseCursorTracker.isMessageFrame(openFrame))

        // event: keepalive
        assertNull(acc.feedLine("event: keepalive"))
        assertNull(acc.feedLine("""data: {"id":"ka1","time":1700000045,"event":"keepalive","topic":"dune"}"""))
        val keepaliveFrame = acc.feedLine("")
        assertNotNull(keepaliveFrame)
        assertEquals("keepalive", keepaliveFrame!!.event)
        assertFalse(SseCursorTracker.isMessageFrame(keepaliveFrame))

        // Next event omits `event:` header -> must reset to default "message" per SSE spec
        assertNull(acc.feedLine("""data: {"id":"m1","time":1700000050,"event":"message","priority":5,"message":"SEAT LOCKED"}"""))
        val msgFrame = acc.feedLine("")
        assertNotNull(msgFrame)
        assertEquals("message", msgFrame!!.event)
        assertTrue(SseCursorTracker.isMessageFrame(msgFrame))
        assertNotNull(NtfyEventFilter.parseAndFilter(msgFrame.data))

        // Explicit event: message also works
        assertNull(acc.feedLine("event: message"))
        assertNull(acc.feedLine("""data: {"id":"m2","time":1700000060,"event":"message","priority":5,"message":"SEAT LOCKED 2"}"""))
        val explicitMsgFrame = acc.feedLine("")
        assertNotNull(explicitMsgFrame)
        assertEquals("message", explicitMsgFrame!!.event)
        assertTrue(SseCursorTracker.isMessageFrame(explicitMsgFrame))
    }

    @Test
    fun sseLineAccumulator_handlesMultiLineDataAndIgnoresUnknownEvents() {
        val acc = SseLineAccumulator()
        assertNull(acc.feedLine("event: custom"))
        assertNull(acc.feedLine("data: line1"))
        assertNull(acc.feedLine("data: line2"))
        val frame = acc.feedLine("")
        assertNotNull(frame)
        assertEquals("custom", frame!!.event)
        assertEquals("line1\nline2", frame.data)
        assertFalse(SseCursorTracker.isMessageFrame(frame))
    }

    @Test
    fun sseCursorTracker_uses30sOnFreshStartAndTracksKeepaliveAndMessageCursors() {
        val tracker = SseCursorTracker(staleMessageWindowSec = 300L, overlapSec = 5L)

        // Fresh start -> ?since=30s
        assertEquals("30s", tracker.buildSinceQueryValue())

        // After open + keepalive (no messages yet) -> uses (lastStreamTimeSec - 5)
        tracker.recordFrame(SseFrame("open", """{"id":"op1","time":1000,"event":"open"}"""))
        assertEquals("995", tracker.buildSinceQueryValue())

        tracker.recordFrame(SseFrame("keepalive", """{"id":"ka1","time":1045,"event":"keepalive"}"""))
        assertEquals("1040", tracker.buildSinceQueryValue())

        // After message arrives -> uses exact message ID while recent
        tracker.recordFrame(SseFrame("message", """{"id":"msg123","time":1060,"event":"message","message":"hi"}"""))
        assertEquals("msg123", tracker.buildSinceQueryValue())

        // Keepalive 120s later (<= 300s window) -> still uses exact message ID
        tracker.recordFrame(SseFrame("keepalive", """{"id":"ka2","time":1180,"event":"keepalive"}"""))
        assertEquals("msg123", tracker.buildSinceQueryValue())

        // Keepalive 600s later (> 300s window) -> advances to stream timestamp - 5 to avoid stale 12h ID replay
        tracker.recordFrame(SseFrame("keepalive", """{"id":"ka3","time":1660,"event":"keepalive"}"""))
        assertEquals("1655", tracker.buildSinceQueryValue())

        // Reset (e.g. topic switch) -> back to 30s
        tracker.reset()
        assertEquals("30s", tracker.buildSinceQueryValue())
    }

    @Test
    fun sseCursorTracker_rejectsUnsafeMessageIdsAndParsesRetryAfter() {
        val tracker = SseCursorTracker()
        tracker.recordFrame(SseFrame("message", """{"id":"../bad?id","time":1000,"event":"message"}"""))
        assertEquals("995", tracker.buildSinceQueryValue())

        assertNull(SseCursorTracker.parseRetryAfterMs(null))
        assertNull(SseCursorTracker.parseRetryAfterMs("0"))
        assertNull(SseCursorTracker.parseRetryAfterMs("not-a-number"))
        assertEquals(5_000L, SseCursorTracker.parseRetryAfterMs("2"))
        assertEquals(30_000L, SseCursorTracker.parseRetryAfterMs("30"))
        assertEquals(120_000L, SseCursorTracker.parseRetryAfterMs("900"))
    }

    @Test
    fun alertIdHistory_persistsBoundedIdsAndPreventsDuplicateReplayAfterRestart() {
        var json = ""
        json = AlertIdHistory.appendPersistedId(json, "a1", maxSize = 3)
        json = AlertIdHistory.appendPersistedId(json, "a2", maxSize = 3)
        json = AlertIdHistory.appendPersistedId(json, "a3", maxSize = 3)
        json = AlertIdHistory.appendPersistedId(json, "a4", maxSize = 3)

        val parsed = AlertIdHistory.parsePersistedIds(json, "a4")
        assertEquals(listOf("a2", "a3", "a4"), parsed)

        // Fallback if JSON history is corrupt/missing but last_alert_id is set
        assertEquals(
            listOf("last99"),
            AlertIdHistory.parsePersistedIds("corrupt-json", "last99")
        )

        // Simulated restart within 30s: seeding seenIds blocks replay of both a3 and a4
        val seenOnRestart = LinkedHashSet(parsed)
        assertTrue(seenOnRestart.contains("a4"))
        assertTrue(seenOnRestart.contains("a3"))
        assertFalse(seenOnRestart.contains("a5"))
    }

    @Test
    fun ntfyHttpHelperAndPoller_supportCustomHttpsServerAndBearerAuthHeaderWithoutUrlLeak() {
        assertEquals(
            "https://ntfy.example.org:8443/my-topic/sse?since=30s",
            NtfyHttpHelper.buildSseUrl("https://ntfy.example.org:8443/", "my-topic", "30s")
        )
        assertEquals("ntfy.sh", NtfyHttpHelper.formatServerHost("https://ntfy.sh"))
        assertEquals("ntfy.example.org:8443", NtfyHttpHelper.formatServerHost("https://ntfy.example.org:8443/"))
        org.junit.Assert.assertThrows(IllegalArgumentException::class.java) {
            NtfyHttpHelper.buildSseUrl("http://ntfy.example.org", "my-topic", "30s")
        }
        org.junit.Assert.assertThrows(IllegalArgumentException::class.java) {
            NtfyHttpHelper.buildSseUrl("https://ntfy.example.org", "///!!!///", "30s")
        }
        org.junit.Assert.assertThrows(IllegalArgumentException::class.java) {
            NtfyHttpHelper.normalizeBearerToken("tk_bad\r\nInject: 1")
        }

        val capturedAuth = java.util.concurrent.atomic.AtomicReference<String?>(null)
        val capturedRequestLine = java.util.concurrent.atomic.AtomicReference<String>("")
        val body = """{"id":"ok","event":"open"}""".toByteArray(Charsets.UTF_8)
        val serverSocket = java.net.ServerSocket(0, 1, java.net.InetAddress.getByName("127.0.0.1"))
        val serverThread = Thread {
            try {
                serverSocket.accept().use { socket ->
                    val reader = java.io.BufferedReader(java.io.InputStreamReader(socket.getInputStream(), Charsets.UTF_8))
                    capturedRequestLine.set(reader.readLine().orEmpty())
                    while (true) {
                        val line = reader.readLine() ?: break
                        if (line.isEmpty()) break
                        if (line.startsWith("Authorization:", ignoreCase = true)) {
                            capturedAuth.set(line.substringAfter(':').trim())
                        }
                    }
                    val head = (
                        "HTTP/1.1 200 OK\r\n" +
                            "Content-Type: application/x-ndjson\r\n" +
                            "Content-Length: ${body.size}\r\n" +
                            "Connection: close\r\n\r\n"
                        ).toByteArray(Charsets.US_ASCII)
                    socket.getOutputStream().apply {
                        write(head)
                        write(body)
                        flush()
                    }
                }
            } catch (_: Exception) {
            }
        }.apply {
            isDaemon = true
            start()
        }
        try {
            val pollUrl = NtfyOneShotPoller.buildPollUrl(
                server = "https://127.0.0.1:${serverSocket.localPort}",
                topic = "private-alerts"
            )
            assertFalse(pollUrl.contains("tk_sse_poll_77"))
            val lines = NtfyOneShotPoller.fetchPollLinesWithOpener(
                urlString = pollUrl,
                ntfyToken = "tk_sse_poll_77"
            ) { httpsUrl ->
                java.net.URL(httpsUrl.replaceFirst("https://", "http://")).openConnection() as java.net.HttpURLConnection
            }
            serverThread.join(2000)
            assertEquals(1, lines.size)
            assertEquals("Bearer tk_sse_poll_77", capturedAuth.get())
            assertFalse(capturedRequestLine.get().contains("tk_sse_poll_77"))
        } finally {
            serverSocket.close()
        }
    }
}

package com.ticketreservation.sunlightalarm

import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertTrue
import org.junit.Test
import java.io.BufferedInputStream
import java.net.HttpURLConnection
import java.net.InetAddress
import java.net.ServerSocket
import java.net.URL
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicReference

class RemoteCommandSenderTest {

    private data class CapturedHttpRequest(
        val requestLine: String,
        val headers: Map<String, String>,
        val body: String
    )

    private fun startSingleRequestServer(
        statusCode: Int,
        responseBody: String,
        onRequest: (CapturedHttpRequest) -> Unit
    ): Pair<ServerSocket, Thread> {
        val serverSocket = ServerSocket(0, 1, InetAddress.getByName("127.0.0.1"))
        val thread = Thread({
            try {
                serverSocket.accept().use { socket ->
                    val input = BufferedInputStream(socket.getInputStream())
                    val headerBuf = StringBuilder()
                    var prev = -1
                    var matchState = 0
                    while (true) {
                        val b = input.read()
                        if (b == -1) break
                        headerBuf.append(b.toChar())
                        if (b == '\r'.code || b == '\n'.code) {
                            if (headerBuf.endsWith("\r\n\r\n")) break
                        }
                        prev = b
                        matchState += if (prev >= 0) 0 else 0
                    }

                    val headerLines = headerBuf.toString().split("\r\n").filter { it.isNotEmpty() }
                    val requestLine = headerLines.firstOrNull().orEmpty()
                    val headers = LinkedHashMap<String, String>()
                    for (line in headerLines.drop(1)) {
                        val idx = line.indexOf(':')
                        if (idx > 0) {
                            headers[line.substring(0, idx).trim().lowercase()] = line.substring(idx + 1).trim()
                        }
                    }

                    val contentLength = headers["content-length"]?.toIntOrNull() ?: 0
                    val bodyBytes = ByteArray(contentLength)
                    var readTotal = 0
                    while (readTotal < contentLength) {
                        val n = input.read(bodyBytes, readTotal, contentLength - readTotal)
                        if (n <= 0) break
                        readTotal += n
                    }
                    val body = String(bodyBytes, 0, readTotal, Charsets.UTF_8)
                    onRequest(CapturedHttpRequest(requestLine, headers, body))

                    val respBytes = responseBody.toByteArray(Charsets.UTF_8)
                    val statusText = if (statusCode in 200..299) "OK" else "Error"
                    val responseHead = buildString {
                        append("HTTP/1.1 $statusCode $statusText\r\n")
                        append("Content-Type: application/json\r\n")
                        append("Content-Length: ${respBytes.size}\r\n")
                        append("Connection: close\r\n\r\n")
                    }
                    socket.getOutputStream().apply {
                        write(responseHead.toByteArray(Charsets.US_ASCII))
                        write(respBytes)
                        flush()
                    }
                }
            } catch (_: Exception) {
                // Socket closed during teardown
            }
        }, "TestHttpServer").apply {
            isDaemon = true
            start()
        }
        return serverSocket to thread
    }

    @Test
    fun buildCommandPayload_serializesEncryptedV2EnvelopeWithoutPlaintextCommandOrKey() {
        val now = 1_797_300_000_000L
        val authKey = "dtk_0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
        val wrongKey = "dtk_ffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff"
        for (cmd in listOf("STOP", "pause", " Resume ", "STATUS")) {
            val expectedNorm = cmd.trim().uppercase()
            val jsonText = RemoteCommandSender.buildCommandPayload(cmd, " $authKey ", nowMs = now)
            assertFalse("Master key must never appear on the wire", jsonText.contains(authKey))
            assertFalse("Command plaintext must be encrypted inside ct", jsonText.contains(expectedNorm))

            val env = JSONObject(jsonText)
            assertEquals(2, env.getInt("v"))
            assertEquals("AES-256-GCM+HMAC-SHA256", env.getString("alg"))
            assertFalse(env.has("payload"))
            assertTrue(env.has("ct"))
            assertTrue(env.has("iv"))

            val verified = CryptoAuth.verifyEnvelope(jsonText, secret = authKey, nowMs = now)
            assertTrue(verified.valid)
            val inner = verified.payload!!
            assertEquals(expectedNorm, inner.getString("cmd"))
            assertFalse(inner.has("pin"))
            assertEquals("android", inner.getString("source"))
            assertFalse(CryptoAuth.verifyEnvelope(jsonText, secret = wrongKey, nowMs = now).valid)
        }
    }

    @Test(expected = IllegalArgumentException::class)
    fun buildCommandPayload_rejectsBlankPin() {
        RemoteCommandSender.buildCommandPayload("STOP", "   ")
    }

    @Test(expected = IllegalArgumentException::class)
    fun buildCommandPayload_rejectsUnsupportedCommand() {
        RemoteCommandSender.buildCommandPayload("RESTART", "123456")
    }

    @Test
    fun buildCommandUrl_normalizesServerAndCommandTopicAndRejectsHttp() {
        assertEquals(
            "https://ntfy.sh/my-topic-cmd",
            RemoteCommandSender.buildCommandUrl("https://ntfy.sh/", "/my-topic-cmd")
        )
        org.junit.Assert.assertThrows(IllegalArgumentException::class.java) {
            RemoteCommandSender.buildCommandUrl("http://ntfy.sh", "my-topic-cmd")
        }
        org.junit.Assert.assertThrows(IllegalArgumentException::class.java) {
            RemoteCommandSender.buildCommandUrl("http://127.0.0.1:8080", "my-topic-cmd")
        }
    }

    @Test
    fun sendCommandAsync_postsEncryptedV2PayloadWithoutCommandHeaderLeakage() {
        val capturedRef = AtomicReference<CapturedHttpRequest>()
        val authKey = "dtk_0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
        val (serverSocket, serverThread) = startSingleRequestServer(200, """{"id":"ok"}""") { req ->
            capturedRef.set(req)
        }

        try {
            val baseUrl = "https://127.0.0.1:${serverSocket.localPort}"
            val latch = CountDownLatch(1)
            val resultRef = AtomicReference<RemoteCommandResult>()

            Thread {
                val result = RemoteCommandSender.sendCommandSyncWithOpener(
                    server = baseUrl,
                    commandTopic = "dune3-alert-cmd",
                    cmd = "STOP",
                    pin = authKey
                ) { httpsUrl ->
                    URL(httpsUrl.replaceFirst("https://", "http://")).openConnection() as HttpURLConnection
                }
                resultRef.set(result)
                latch.countDown()
            }.start()

            assertTrue("Timed out waiting for async callback", latch.await(5, TimeUnit.SECONDS))
            val result = resultRef.get()
            assertNotNull(result)
            assertTrue(result.success)
            assertEquals(200, result.statusCode)
            assertEquals("STOP", result.command)
            assertEquals("dune3-alert-cmd", result.commandTopic)
            assertEquals("Sent STOP to dune3-alert-cmd", result.message)

            serverThread.join(2000)
            val req = capturedRef.get()
            assertNotNull(req)
            assertTrue(req.requestLine.startsWith("POST /dune3-alert-cmd "))
            assertEquals("Encrypted Remote Command", req.headers["title"])
            assertFalse("Master key must never be sent over HTTP", req.body.contains(authKey))
            assertFalse("Command name STOP must never be sent in plaintext", req.body.contains("STOP"))

            val parsedEnv = JSONObject(req.body)
            assertEquals(2, parsedEnv.getInt("v"))
            assertEquals("AES-256-GCM+HMAC-SHA256", parsedEnv.getString("alg"))
            val verified = CryptoAuth.verifyEnvelope(
                req.body,
                authKey,
                expectedTopic = "dune3-alert-cmd",
                expectedChannel = "remote-cmd",
                requireContextBinding = true
            )
            assertTrue(verified.valid)
            val parsedBody = verified.payload!!
            assertEquals("STOP", parsedBody.getString("cmd"))
            assertEquals("android", parsedBody.getString("source"))
            assertFalse(
                CryptoAuth.verifyEnvelope(
                    req.body,
                    authKey,
                    expectedTopic = "dune3-alert-cmd",
                    expectedChannel = "ntfy-alert"
                ).valid
            )
        } finally {
            serverSocket.close()
        }
    }

    @Test
    fun sendCommandAsync_returnsFailureForBlankPinInsecureHttpOrHttpError() {
        val blankLatch = CountDownLatch(1)
        val blankResultRef = AtomicReference<RemoteCommandResult>()
        RemoteCommandSender.sendCommandAsync(
            server = "https://ntfy.sh",
            commandTopic = "dune3-alert-cmd",
            cmd = "PAUSE",
            pin = ""
        ) { result ->
            blankResultRef.set(result)
            blankLatch.countDown()
        }
        assertTrue(blankLatch.await(3, TimeUnit.SECONDS))
        assertFalse(blankResultRef.get().success)

        val httpRejected = RemoteCommandSender.sendCommandSync(
            server = "http://ntfy.sh",
            commandTopic = "dune3-alert-cmd",
            cmd = "STOP",
            pin = "112233"
        )
        assertFalse(httpRejected.success)
        assertTrue(httpRejected.message.contains("https://", ignoreCase = true))

        val (serverSocket, _) = startSingleRequestServer(429, "rate limited") { }
        try {
            val errResult = RemoteCommandSender.sendCommandSyncWithOpener(
                server = "https://127.0.0.1:${serverSocket.localPort}",
                commandTopic = "dune3-alert-cmd",
                cmd = "STATUS",
                pin = "112233"
            ) { httpsUrl ->
                URL(httpsUrl.replaceFirst("https://", "http://")).openConnection() as HttpURLConnection
            }
            assertFalse(errResult.success)
            assertEquals(429, errResult.statusCode)
        } finally {
            serverSocket.close()
        }
    }

    @Test
    fun commandTopicSanitization_preventsDoubleCmdSuffixAndRejectsBlankInvalidTopics() {
        assertEquals("dune-topic-cmd", AlarmPreferences.formatCommandTopic("///dune topic!!"))
        assertEquals("dune-topic-cmd", AlarmPreferences.formatCommandTopic("dune-topic-cmd"))
        assertEquals("", AlarmPreferences.formatCommandTopic("///!!!///"))
        assertEquals(
            "https://ntfy.sh/dune-topic-cmd",
            RemoteCommandSender.buildCommandUrl("https://ntfy.sh", "///dune topic!!-cmd")
        )
        org.junit.Assert.assertThrows(IllegalArgumentException::class.java) {
            RemoteCommandSender.buildCommandUrl("https://ntfy.sh", "///!!!///")
        }
        val invalidTopicRes = RemoteCommandSender.sendCommandSync(
            server = "https://ntfy.sh",
            commandTopic = "///!!!///",
            cmd = "STOP",
            pin = "112233"
        )
        assertFalse(invalidTopicRes.success)
        assertEquals("", invalidTopicRes.commandTopic)
    }

    @Test
    fun sendCommandAsync_executesCommandsStrictlyInFifoOrder() {
        val executionLog = java.util.Collections.synchronizedList(mutableListOf<String>())
        val firstEntered = CountDownLatch(1)
        val allowFirstFinish = CountDownLatch(1)
        val allDone = CountDownLatch(2)
        val authKey = "dtk_0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"

        val (server1, _) = startSingleRequestServer(200, """{"id":"1"}""") {
            executionLog.add("start-1")
            firstEntered.countDown()
            allowFirstFinish.await(3, TimeUnit.SECONDS)
            executionLog.add("end-1")
        }
        val (server2, _) = startSingleRequestServer(200, """{"id":"2"}""") {
            executionLog.add("start-2")
            executionLog.add("end-2")
        }

        try {
            RemoteCommandSender.sendCommandAsyncWithOpener(
                server = "https://127.0.0.1:${server1.localPort}",
                commandTopic = "fifo-topic-cmd",
                cmd = "PAUSE",
                pin = authKey,
                connectionOpener = { httpsUrl ->
                    URL(httpsUrl.replaceFirst("https://", "http://")).openConnection() as HttpURLConnection
                }
            ) {
                executionLog.add("cb-PAUSE")
                allDone.countDown()
            }
            assertTrue("First command did not start in time", firstEntered.await(3, TimeUnit.SECONDS))

            RemoteCommandSender.sendCommandAsyncWithOpener(
                server = "https://127.0.0.1:${server2.localPort}",
                commandTopic = "fifo-topic-cmd",
                cmd = "RESUME",
                pin = authKey,
                connectionOpener = { httpsUrl ->
                    URL(httpsUrl.replaceFirst("https://", "http://")).openConnection() as HttpURLConnection
                }
            ) {
                executionLog.add("cb-RESUME")
                allDone.countDown()
            }

            // While command 1 is blocked, command 2 must NOT have started on the single-threaded executor.
            Thread.sleep(150L)
            assertFalse("Second command must wait for first command (FIFO)", executionLog.contains("start-2"))

            allowFirstFinish.countDown()
            assertTrue("Timed out waiting for FIFO commands", allDone.await(5, TimeUnit.SECONDS))
            assertEquals(
                listOf("start-1", "end-1", "cb-PAUSE", "start-2", "end-2", "cb-RESUME"),
                executionLog.toList()
            )
        } finally {
            allowFirstFinish.countDown()
            server1.close()
            server2.close()
        }
    }

    @Test
    fun sendCommandSync_attachesBearerTokenHeaderRedactsErrorSecretsAndRejectsBadToken() {
        val capturedRef = AtomicReference<CapturedHttpRequest>()
        val authKey = "dtk_0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
        val (okSocket, okThread) = startSingleRequestServer(200, """{"id":"ok"}""") { req ->
            capturedRef.set(req)
        }
        try {
            val res = RemoteCommandSender.sendCommandSyncWithOpener(
                server = "https://127.0.0.1:${okSocket.localPort}",
                commandTopic = "private-topic-cmd",
                cmd = "STOP",
                pin = authKey,
                ntfyToken = "tk_private_token_42"
            ) { httpsUrl ->
                URL(httpsUrl.replaceFirst("https://", "http://")).openConnection() as HttpURLConnection
            }
            assertTrue(res.success)
            okThread.join(2000)
            assertEquals("Bearer tk_private_token_42", capturedRef.get().headers["authorization"])
            assertFalse(capturedRef.get().requestLine.contains("tk_private_token_42"))
        } finally {
            okSocket.close()
        }

        val (errSocket, errThread) = startSingleRequestServer(
            401,
            "rejected Authorization: Bearer tk_err_111 and tk_err_222"
        ) { }
        try {
            val errRes = RemoteCommandSender.sendCommandSyncWithOpener(
                server = "https://127.0.0.1:${errSocket.localPort}",
                commandTopic = "private-topic-cmd",
                cmd = "STATUS",
                pin = authKey,
                ntfyToken = "tk_err_111"
            ) { httpsUrl ->
                URL(httpsUrl.replaceFirst("https://", "http://")).openConnection() as HttpURLConnection
            }
            errThread.join(2000)
            assertFalse(errRes.success)
            assertEquals(401, errRes.statusCode)
            assertFalse(errRes.message.contains("tk_err_111"))
            assertFalse(errRes.message.contains("tk_err_222"))
            assertTrue(errRes.message.contains("Authorization: Bearer <REDACTED>"))
            assertTrue(errRes.message.contains("<REDACTED_TOKEN>"))
        } finally {
            errSocket.close()
        }

        val badTokenRes = RemoteCommandSender.sendCommandSync(
            server = "https://ntfy.example.org",
            commandTopic = "private-topic-cmd",
            cmd = "STOP",
            pin = authKey,
            ntfyToken = "tk_bad\r\nX-Inject: 1"
        )
        assertFalse(badTokenRes.success)
        assertFalse(badTokenRes.message.contains("tk_bad"))
    }
}

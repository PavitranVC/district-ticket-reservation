package com.ticketreservation.sunlightalarm

import org.json.JSONArray
import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test
import java.io.BufferedReader
import java.io.InputStreamReader
import java.net.InetAddress
import java.net.ServerSocket
import java.nio.charset.StandardCharsets
import java.util.concurrent.atomic.AtomicReference

/**
 * Virtual simulation suite modeling Motorola Moto G54 5G (Android 15) + Indian 5G CGNAT
 * failure modes and verifying every layer of the permanent recovery architecture.
 */
class MotoG54SimulationTest {

    @Test
    fun simulate5gCgnatSilentTcpDrop_forcesReconnectWithUnchangedNetworkHandleAndTriggersFallbackPoll() {
        // 1. Socket read timeout lowered from 90s -> 55s (just above ntfy.sh's ~45s keepalive)
        assertEquals(55_000, NtfyListenerService.READ_TIMEOUT_MS)
        assertEquals(55_000, ListenerWatchdogPolicy.SSE_READ_TIMEOUT_MS)
        assertEquals(65_000L, ListenerWatchdogPolicy.STALE_STREAM_TIMEOUT_MS)

        val t0 = 10_000_000L
        val cellular5gHandle = 505L

        // At +45s (normal ntfy keepalive cadence): connection healthy, no reconnect or fallback poll needed
        assertEquals(
            ListenerWatchdogPolicy.WakeAction.NONE,
            ListenerWatchdogPolicy.evaluateWakeAction(
                hasUsableNetwork = true,
                workerAlive = true,
                hasActiveConnection = true,
                hasActiveReader = true,
                activeConnectionNetworkHandle = cellular5gHandle,
                currentNetworkHandle = cellular5gHandle,
                lastStreamActivityElapsedMs = t0,
                connectAttemptStartedElapsedMs = 0L,
                nowElapsedMs = t0 + 45_000L
            )
        )
        assertFalse(
            ListenerWatchdogPolicy.shouldRunFallbackPoll(
                listenerEnabled = true,
                serviceRunning = true,
                streamConnected = true,
                streamStale = false,
                keepaliveAgeMs = 45_000L
            )
        )

        // At +56s (>55s READ_TIMEOUT_MS): if CPU slept and readLine didn't time out yet, fallback poll triggers
        assertTrue(
            ListenerWatchdogPolicy.shouldRunFallbackPoll(
                listenerEnabled = true,
                serviceRunning = true,
                streamConnected = true,
                streamStale = false,
                keepaliveAgeMs = 56_000L
            )
        )

        // At +70s (>55s and past STALE_STREAM_TIMEOUT_MS=65s) while 5G network handle is UNCHANGED:
        // policy forces INTERRUPT_AND_RECONNECT to tear down the silent CGNAT zombie socket
        assertEquals(
            ListenerWatchdogPolicy.WakeAction.INTERRUPT_AND_RECONNECT,
            ListenerWatchdogPolicy.evaluateWakeAction(
                hasUsableNetwork = true,
                workerAlive = true,
                hasActiveConnection = true,
                hasActiveReader = true,
                activeConnectionNetworkHandle = cellular5gHandle,
                currentNetworkHandle = cellular5gHandle,
                lastStreamActivityElapsedMs = t0,
                connectAttemptStartedElapsedMs = 0L,
                nowElapsedMs = t0 + 70_000L
            )
        )

        // At +125s (>120s) while 5G network handle is STILL unchanged: forces INTERRUPT_AND_RECONNECT
        assertEquals(
            ListenerWatchdogPolicy.WakeAction.INTERRUPT_AND_RECONNECT,
            ListenerWatchdogPolicy.evaluateWakeAction(
                hasUsableNetwork = true,
                workerAlive = true,
                hasActiveConnection = true,
                hasActiveReader = true,
                activeConnectionNetworkHandle = cellular5gHandle,
                currentNetworkHandle = cellular5gHandle,
                lastStreamActivityElapsedMs = t0,
                connectAttemptStartedElapsedMs = 0L,
                nowElapsedMs = t0 + 125_000L
            )
        )

        // If force-disconnect at +125s remained wedged at +150s (>20s escalation): escalates to RESTART_LOOP
        assertEquals(
            ListenerWatchdogPolicy.WakeAction.RESTART_LOOP,
            ListenerWatchdogPolicy.evaluateWakeAction(
                hasUsableNetwork = true,
                workerAlive = true,
                hasActiveConnection = true,
                hasActiveReader = true,
                activeConnectionNetworkHandle = cellular5gHandle,
                currentNetworkHandle = cellular5gHandle,
                lastStreamActivityElapsedMs = t0,
                connectAttemptStartedElapsedMs = 0L,
                nowElapsedMs = t0 + 150_000L,
                lastForceDisconnectElapsedMs = t0 + 125_000L
            )
        )
    }

    @Test
    fun simulate72HourMotoG54DozeWithRepeatedFgsRejections_neverGivesUpAndOneShotPollCatchesAlerts() {
        // Simulate 72 hours = 288 x 15-minute Doze wakeup cycles where Motorola / Android 15
        // rejects every background foreground-service start (>8 rejections).
        val totalCycles72h = 72 * 4 // 288 cycles
        val startElapsed = 1_000_000L

        for (cycle in 0 until totalCycles72h) {
            val nowElapsed = startElapsed + cycle * ListenerWatchdogPolicy.WATCHDOG_ALARM_INTERVAL_MS

            // 1. Watchdog work decision still tries to start FGS
            assertEquals(
                ListenerWatchdogPolicy.WatchdogWorkDecision.START_SERVICE,
                ListenerWatchdogPolicy.evaluateWatchdogWork(
                    listenerEnabled = true,
                    serviceRunning = false
                )
            )

            // 2. Immediate & periodic failure decisions NEVER abandon the enabled listener
            val immediateDecision = ListenerWatchdogPolicy.evaluateStartFailure(
                outcome = ListenerWatchdogPolicy.ServiceStartOutcome.BLOCKED_FGS_NOT_ALLOWED,
                runAttemptCount = cycle,
                listenerEnabled = true,
                isPeriodicWork = false
            )
            assertTrue("Cycle $cycle abandoned immediate watchdog!", ListenerWatchdogPolicy.isWatchdogKeptAlive(immediateDecision))

            val periodicDecision = ListenerWatchdogPolicy.evaluateStartFailure(
                outcome = ListenerWatchdogPolicy.ServiceStartOutcome.BLOCKED_FGS_NOT_ALLOWED,
                runAttemptCount = cycle,
                listenerEnabled = true,
                isPeriodicWork = true
            )
            assertEquals(ListenerWatchdogPolicy.StartFailureDecision.REARM_CAPPED_WATCHDOG, periodicDecision)
            assertTrue("Cycle $cycle abandoned periodic watchdog!", ListenerWatchdogPolicy.isWatchdogKeptAlive(periodicDecision))

            // 3. Backoff stays capped at 15 minutes (900,000 ms) rather than growing forever or failing
            val backoffMs = ListenerWatchdogPolicy.computeCappedBackoffMs(cycle)
            assertTrue(backoffMs in 30_000L..ListenerWatchdogPolicy.MAX_BACKOFF_DELAY_MS)
            if (cycle >= 5) {
                assertEquals(ListenerWatchdogPolicy.MAX_BACKOFF_DELAY_MS, backoffMs)
            }

            // 4. Fallback poll (`?poll=1&since=15m`) MUST run whenever FGS is blocked/dead
            assertTrue(
                ListenerWatchdogPolicy.shouldRunFallbackPoll(
                    listenerEnabled = true,
                    serviceRunning = false,
                    streamConnected = false,
                    streamStale = false,
                    keepaliveAgeMs = null
                )
            )

            // 5. AlarmManager.setAndAllowWhileIdle heartbeat re-arms after firing
            assertTrue(
                ListenerWatchdogPolicy.shouldScheduleWatchdogAlarm(
                    listenerEnabled = true,
                    existingPendingIntentPresent = true,
                    nextScheduledElapsedMs = nowElapsed,
                    nowElapsedMs = nowElapsed
                )
            )
        }

        // Verify the exact ntfy.sh one-shot poll URL format
        assertEquals(
            "https://ntfy.sh/district-palazzo-dune3-chennai-alert/json?poll=1&since=15m",
            NtfyOneShotPoller.buildPollUrl(
                server = AlarmPreferences.DEFAULT_SERVER,
                topic = TopicSanitizer.DEFAULT_TOPIC,
                since = ListenerWatchdogPolicy.POLL_LOOKBACK_WINDOW
            )
        )

        // End-to-end localhost HTTP poll simulation at hour 48 of Doze:
        // An encrypted v2 SEAT LOCKED alert arrived 8 minutes ago while FGS was blocked and SSE was dead.
        val authKey = "dtk_0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
        val alertTimeMs = 1_800_000_000_000L
        val pollWakeTimeMs = alertTimeMs + 8 * 60_000L // 8 minutes later (well past 3m skew, inside 15m poll window)

        val inner = JSONObject()
            .put("type", "SEAT_LOCKED")
            .put("title", "SEAT LOCKED: Dune: Part Three (E7)")
            .put("message", "Theatre: PVR Palazzo\nCheckout: https://www.district.in/checkout/doze-catch")
            .put("priority", "urgent")
            .put("tags", JSONArray(listOf("rotating_light", "ticket")))
            .put("click", "https://www.district.in/checkout/doze-catch")
        val signedEnvelope = CryptoAuth.signEnvelope(
            inner,
            secret = authKey,
            nowMs = alertTimeMs,
            topic = "district-palazzo-dune3-chennai-alert",
            channel = "ntfy-alert"
        )

        val ndjsonPayload = listOf(
            """{"id":"op1","event":"open","topic":"district-palazzo-dune3-chennai-alert"}""",
            """{"id":"ka1","event":"keepalive","topic":"district-palazzo-dune3-chennai-alert"}""",
            JSONObject()
                .put("id", "status1")
                .put("event", "message")
                .put("topic", "district-palazzo-dune3-chennai-alert")
                .put("priority", 3)
                .put("title", "Bot Status: WATCHING")
                .put("tags", JSONArray(listOf("remote-status")))
                .put("message", "Movie: Dune: Part Three")
                .toString(),
            JSONObject()
                .put("id", "alert-doze-1")
                .put("event", "message")
                .put("topic", "district-palazzo-dune3-chennai-alert")
                .put("priority", 5)
                .put("title", "Encrypted Ticket Alert")
                .put("message", signedEnvelope)
                .toString()
        ).joinToString("\n")

        val bodyBytes = ndjsonPayload.toByteArray(StandardCharsets.UTF_8)
        val capturedRequestLine = AtomicReference<String>("")
        val serverSocket = ServerSocket(0, 5, InetAddress.getByName("127.0.0.1"))
        val serverThread = Thread {
            try {
                serverSocket.accept().use { client ->
                    val reader = BufferedReader(InputStreamReader(client.getInputStream(), StandardCharsets.UTF_8))
                    val reqLine = reader.readLine().orEmpty()
                    capturedRequestLine.set(reqLine)
                    while (true) {
                        val headerLine = reader.readLine() ?: break
                        if (headerLine.isEmpty()) break
                    }
                    val headers = (
                        "HTTP/1.1 200 OK\r\n" +
                            "Content-Type: application/x-ndjson; charset=utf-8\r\n" +
                            "Content-Length: ${bodyBytes.size}\r\n" +
                            "Connection: close\r\n\r\n"
                        ).toByteArray(StandardCharsets.US_ASCII)
                    client.getOutputStream().use { out ->
                        out.write(headers)
                        out.write(bodyBytes)
                        out.flush()
                    }
                }
            } catch (_: Exception) {
            }
        }.apply {
            isDaemon = true
            start()
        }
        try {
            org.junit.Assert.assertThrows(IllegalArgumentException::class.java) {
                NtfyOneShotPoller.buildPollUrl(
                    server = "http://127.0.0.1:${serverSocket.localPort}",
                    topic = "district-palazzo-dune3-chennai-alert"
                )
            }
            org.junit.Assert.assertThrows(IllegalArgumentException::class.java) {
                NtfyOneShotPoller.fetchPollLines("http://127.0.0.1:${serverSocket.localPort}/t/json?poll=1")
            }

            val pollUrl = NtfyOneShotPoller.buildPollUrl(
                server = "https://127.0.0.1:${serverSocket.localPort}",
                topic = "district-palazzo-dune3-chennai-alert"
            )
            assertTrue(pollUrl.endsWith("/district-palazzo-dune3-chennai-alert/json?poll=1&since=15m"))

            val lines = NtfyOneShotPoller.fetchPollLinesWithOpener(pollUrl) { httpsUrl ->
                java.net.URL(httpsUrl.replaceFirst("https://", "http://")).openConnection() as java.net.HttpURLConnection
            }
            assertEquals("GET /district-palazzo-dune3-chennai-alert/json?poll=1&since=15m HTTP/1.1", capturedRequestLine.get())
            val replayCache = NonceReplayCache()
            val seenIds = LinkedHashSet<String>()

            val firstPass = NtfyOneShotPoller.parsePollLines(
                lines = lines,
                remotePin = authKey,
                requireSignedAlerts = true,
                replayCache = replayCache,
                seenIds = seenIds,
                nowMs = pollWakeTimeMs
            )
            assertEquals(1, firstPass.size)
            assertEquals("alert-doze-1", firstPass[0].id)
            assertEquals("SEAT LOCKED: Dune: Part Three (E7)", firstPass[0].title)
            assertEquals("https://www.district.in/checkout/doze-catch", firstPass[0].clickUrl)
            assertTrue(firstPass[0].authenticated)

            // Next 15m poll cycle sees the same cached message on ntfy.sh -> deduplicated cleanly (0 re-fires)
            val secondPass = NtfyOneShotPoller.parsePollLines(
                lines = lines,
                remotePin = authKey,
                requireSignedAlerts = true,
                replayCache = replayCache,
                seenIds = seenIds,
                nowMs = pollWakeTimeMs + 15 * 60_000L
            )
            assertEquals(0, secondPass.size)
        } finally {
            serverSocket.close()
            serverThread.join(1_000L)
        }
    }

    @Test
    fun simulateFcmNotificationBridgeFallback_matchesTicketAlertsAcrossAppsAndIgnoresUnrelatedChats() {
        // Precondition: SSE listener is completely dead; FCM bridge must carry the alert
        assertFalse(
            ListenerWatchdogPolicy.evaluateWatchdogWork(
                listenerEnabled = true,
                serviceRunning = false
            ) == ListenerWatchdogPolicy.WatchdogWorkDecision.WAKE_RUNNING_SERVICE
        )

        // 1. Telegram @Dune3TicketBot -> SEAT LOCKED with checkout URL
        val telegramBotMatch = NotificationBridgeMatcher.match(
            NotificationBridgeInput(
                packageName = "org.telegram.messenger",
                title = "@Dune3TicketBot",
                text = "SEAT LOCKED: Dune: Part Three (E7)\nPVR Palazzo 1:05 PM\nhttps://www.district.in/checkout/tg123"
            )
        )
        assertNotNull(telegramBotMatch)
        assertEquals("Telegram", telegramBotMatch!!.sourceLabel)
        assertEquals("SEAT LOCKED", telegramBotMatch.matchedMarker)
        assertEquals("https://www.district.in/checkout/tg123", telegramBotMatch.checkoutUrl)
        assertTrue(telegramBotMatch.title.contains("SEAT LOCKED"))

        // 2. Telegram MessagingStyle notification from Dune3TicketBot with generic body
        val telegramBotHandleOnly = NotificationBridgeMatcher.match(
            NotificationBridgeInput(
                packageName = "org.telegram.messenger",
                conversationTitle = "Dune3TicketBot",
                latestMessageSender = "Dune3TicketBot",
                latestMessageText = "Instant booking window open right now!"
            )
        )
        assertNotNull(telegramBotHandleOnly)
        assertEquals("Dune3TicketBot", telegramBotHandleOnly!!.matchedMarker)

        // 3. Telegram Web BOOK-FAST marker
        val telegramWebBookFast = NotificationBridgeMatcher.match(
            NotificationBridgeInput(
                packageName = "org.telegram.messenger.web",
                title = "Ticket Bot",
                bigText = "BOOK-FAST: Palazzo IMAX seats released"
            )
        )
        assertNotNull(telegramWebBookFast)
        assertEquals("Telegram Web", telegramWebBookFast!!.sourceLabel)
        assertEquals("BOOK-FAST", telegramWebBookFast.matchedMarker)

        // 4. Pushover TEST: SEAT LOCKED & HOLD EXPIRED
        val pushoverTest = NotificationBridgeMatcher.match(
            NotificationBridgeInput(
                packageName = "net.superblock.pushover",
                title = "TEST: SEAT LOCKED - Dune: Part Three",
                text = "Verify silent sunlight vibration"
            )
        )
        assertNotNull(pushoverTest)
        assertEquals("Pushover", pushoverTest!!.sourceLabel)
        assertEquals("TEST: SEAT LOCKED", pushoverTest.matchedMarker)

        val pushoverHoldExpired = NotificationBridgeMatcher.match(
            NotificationBridgeInput(
                packageName = "net.superblock.pushover",
                title = "HOLD EXPIRED — Re-booking...",
                text = "Auto-rebook resuming watcher"
            )
        )
        assertNotNull(pushoverHoldExpired)
        assertEquals("HOLD EXPIRED", pushoverHoldExpired!!.matchedMarker)

        // 5. Discord CAPTCHA alert (compound phrase matches; casual mention ignored)
        val discordCaptcha = NotificationBridgeMatcher.match(
            NotificationBridgeInput(
                packageName = "com.discord",
                title = "District Ticket Watcher",
                text = "CAPTCHA / Verification needed (Extension) — solve captcha in Firefox!"
            )
        )
        assertNotNull(discordCaptcha)
        assertEquals("Discord", discordCaptcha!!.sourceLabel)
        assertEquals("CAPTCHA", discordCaptcha.matchedMarker)
        assertTrue(discordCaptcha.title.contains("CAPTCHA", ignoreCase = true))

        assertNull(
            NotificationBridgeMatcher.match(
                NotificationBridgeInput(
                    packageName = "com.discord",
                    title = "General Chat",
                    text = "ugh this captcha keeps looping"
                )
            )
        )

        // 6. Official ntfy app plaintext bare "Dune" without bot sender or high-priority marker is ignored
        val ntfyAppBareDune = NotificationBridgeMatcher.match(
            NotificationBridgeInput(
                packageName = "io.heckel.ntfy",
                title = "Booking Alert",
                text = "Dune: Part Three IMAX 2D slots live at Palazzo"
            )
        )
        assertNull(ntfyAppBareDune)

        // Official ntfy app plaintext high-priority marker still triggers
        val ntfyAppUrgent = NotificationBridgeMatcher.match(
            NotificationBridgeInput(
                packageName = "io.heckel.ntfy",
                title = "Booking Alert",
                text = "SEAT LOCKED: Dune: Part Three IMAX 2D at Palazzo"
            )
        )
        assertNotNull(ntfyAppUrgent)
        assertEquals("ntfy", ntfyAppUrgent!!.sourceLabel)
        assertEquals("SEAT LOCKED", ntfyAppUrgent.matchedMarker)

        // 7. Ignored: Unrelated WhatsApp messages (even if text mentions Dune or SEAT LOCKED)
        assertNull(
            NotificationBridgeMatcher.match(
                NotificationBridgeInput(
                    packageName = "com.whatsapp",
                    title = "Movie Friends",
                    text = "Did you book Dune tickets yet? SEAT LOCKED!"
                )
            )
        )

        // 8. Ignored: Unrelated Telegram personal/group chats
        assertNull(
            NotificationBridgeMatcher.match(
                NotificationBridgeInput(
                    packageName = "org.telegram.messenger",
                    title = "Mom",
                    text = "Dinner is ready, call me when you reach home"
                )
            )
        )
        assertNull(
            NotificationBridgeMatcher.match(
                NotificationBridgeInput(
                    packageName = "org.telegram.messenger",
                    title = "Team Standup",
                    text = "Moving sync to 11:30 AM today"
                )
            )
        )

        // 9. Ignored: Ongoing service notification, group summary, and Bot Status info pings
        assertNull(
            NotificationBridgeMatcher.match(
                NotificationBridgeInput(
                    packageName = "io.heckel.ntfy",
                    title = "ntfy",
                    text = "Subscribed to district-palazzo-dune3-chennai-alert",
                    isOngoing = true
                )
            )
        )
        assertNull(
            NotificationBridgeMatcher.match(
                NotificationBridgeInput(
                    packageName = "org.telegram.messenger",
                    title = "Telegram",
                    text = "3 new messages from @Dune3TicketBot",
                    isGroupSummary = true
                )
            )
        )
        assertNull(
            NotificationBridgeMatcher.match(
                NotificationBridgeInput(
                    packageName = "io.heckel.ntfy",
                    title = "Bot Status: WATCHING",
                    text = "Movie: Dune: Part Three\nState: WATCHING"
                )
            )
        )
    }

    @Test
    fun sseCatchupSkewAndReconnectGapRecoveryPoll_coverOutagesOver120s() {
        assertEquals(12 * 60_000L, ListenerWatchdogPolicy.SSE_CATCHUP_MAX_CLOCK_SKEW_MS)
        assertEquals(120_000L, ListenerWatchdogPolicy.RECONNECT_GAP_POLL_THRESHOLD_MS)
        assertEquals(30_000L, ListenerWatchdogPolicy.RECOVERY_POLL_COOLDOWN_MS)

        assertTrue(ListenerWatchdogPolicy.shouldRunRecoveryPollOnReconnect(false, null))
        assertTrue(ListenerWatchdogPolicy.shouldRunRecoveryPollOnReconnect(false, 25_000L))
        assertFalse(ListenerWatchdogPolicy.shouldRunRecoveryPollOnReconnect(false, 10_000L))

        assertFalse(ListenerWatchdogPolicy.shouldRunRecoveryPollOnReconnect(true, null))
        assertFalse(ListenerWatchdogPolicy.shouldRunRecoveryPollOnReconnect(true, 120_000L))
        assertTrue(ListenerWatchdogPolicy.shouldRunRecoveryPollOnReconnect(true, 120_001L))

        // 30s minimum cooldown prevents hammering pollMissedAlerts on rapid reconnect loops
        assertFalse(
            ListenerWatchdogPolicy.shouldRunRecoveryPollOnReconnect(
                startupRecoveryPollDone = true,
                keepaliveAgeMs = 150_000L,
                lastRecoveryPollElapsedMs = 100_000L,
                nowElapsedMs = 129_999L
            )
        )
        assertTrue(
            ListenerWatchdogPolicy.shouldRunRecoveryPollOnReconnect(
                startupRecoveryPollDone = true,
                keepaliveAgeMs = 150_000L,
                lastRecoveryPollElapsedMs = 100_000L,
                nowElapsedMs = 130_000L
            )
        )
        assertFalse(
            ListenerWatchdogPolicy.shouldRunRecoveryPollOnReconnect(
                startupRecoveryPollDone = false,
                keepaliveAgeMs = null,
                lastRecoveryPollElapsedMs = 50_000L,
                nowElapsedMs = 60_000L
            )
        )
    }
}

package com.ticketreservation.sunlightalarm

import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Test

class NotificationBridgeMatcherTest {

    @Test
    fun phoneAndWhatsappCallNotifications_neverTriggerBridgeAlarm() {
        val nonWatchedCallInputs = listOf(
            NotificationBridgeInput(
                packageName = "com.whatsapp",
                title = "Incoming voice call",
                text = "District SEAT LOCKED",
                isOngoing = false
            ),
            NotificationBridgeInput(
                packageName = "com.whatsapp.w4b",
                title = "Incoming WhatsApp call",
                text = "Dune",
                isOngoing = false
            ),
            NotificationBridgeInput(
                packageName = "com.google.android.dialer",
                title = "Incoming call",
                text = "SEAT LOCKED",
                isOngoing = false
            ),
            NotificationBridgeInput(
                packageName = "com.android.server.telecom",
                title = "Ongoing call",
                text = "Dune3TicketBot",
                isOngoing = true
            )
        )

        for (input in nonWatchedCallInputs) {
            assertFalse("Unexpectedly watched package: ${input.packageName}", NotificationBridgeMatcher.isWatchedPackage(input.packageName))
            assertNull("Call notification must never match: ${input.packageName}", NotificationBridgeMatcher.match(input))
        }
    }

    @Test
    fun watchedPackageOngoingNotification_isIgnored() {
        val ongoingTelegram = NotificationBridgeInput(
            packageName = "org.telegram.messenger",
            title = "SEAT LOCKED",
            text = "Voice chat in progress",
            isOngoing = true
        )
        assertNull(NotificationBridgeMatcher.match(ongoingTelegram))
    }

    @Test
    fun watchedPackageSeatLockedNotification_matches() {
        val telegramAlert = NotificationBridgeInput(
            packageName = "org.telegram.messenger",
            title = "Dune3TicketBot",
            text = "SEAT LOCKED! https://www.district.in/movies/dune-part-three-movie-tickets-in-chennai-MV207332",
            isOngoing = false
        )
        val match = NotificationBridgeMatcher.match(telegramAlert)
        assertNotNull(match)
    }

    @Test
    fun bareDuneKeywordOrBodyMentionOfBot_withoutHighPriorityMarker_isRejected() {
        assertNull(
            NotificationBridgeMatcher.match(
                NotificationBridgeInput(
                    packageName = "io.heckel.ntfy",
                    title = "Booking Alert",
                    text = "Dune: Part Three trailer dropped tonight"
                )
            )
        )
        assertNull(
            NotificationBridgeMatcher.match(
                NotificationBridgeInput(
                    packageName = "org.telegram.messenger",
                    title = "Movie Friends",
                    text = "Check out @Dune3TicketBot for Dune tickets!"
                )
            )
        )
        assertNotNull(
            NotificationBridgeMatcher.match(
                NotificationBridgeInput(
                    packageName = "org.telegram.messenger",
                    conversationTitle = "Dune3TicketBot",
                    latestMessageSender = "Dune3TicketBot",
                    latestMessageText = "Instant booking window open!"
                )
            )
        )
    }

    @Test
    fun checkoutUrlIsPinnedToDistrictHttpsOrDistrictScheme() {
        val phishMatch = NotificationBridgeMatcher.match(
            NotificationBridgeInput(
                packageName = "org.telegram.messenger",
                title = "@Dune3TicketBot",
                text = "SEAT LOCKED! https://evil.example/fake http://www.district.in/insecure"
            )
        )
        assertNotNull(phishMatch)
        org.junit.Assert.assertNull(phishMatch!!.checkoutUrl)

        val mixedMatch = NotificationBridgeMatcher.match(
            NotificationBridgeInput(
                packageName = "org.telegram.messenger",
                title = "@Dune3TicketBot",
                text = "SEAT LOCKED! https://evil.example/fake https://www.district.in/checkout/real."
            )
        )
        assertNotNull(mixedMatch)
        org.junit.Assert.assertEquals("https://www.district.in/checkout/real", mixedMatch!!.checkoutUrl)
    }

    @Test
    fun casualCaptchaIsIgnoredUnlessCompoundPhraseOrAllowlistedBotSender() {
        // Casual mentions on Discord / Telegram / ntfy must NOT fire false alarms
        assertNull(
            NotificationBridgeMatcher.match(
                NotificationBridgeInput(
                    packageName = "com.discord",
                    title = "General Chat",
                    text = "This website has the worst captcha ever"
                )
            )
        )
        assertNull(
            NotificationBridgeMatcher.match(
                NotificationBridgeInput(
                    packageName = "org.telegram.messenger",
                    title = "Friends",
                    text = "Did you get a captcha on login?"
                )
            )
        )
        assertNull(
            NotificationBridgeMatcher.match(
                NotificationBridgeInput(
                    packageName = "com.discord",
                    title = "District Ticket Watcher",
                    text = "CAPTCHA detected — please look at PC"
                )
            )
        )

        // Compound phrases trigger CAPTCHA alert across watched apps
        for (phrase in listOf(
            "CAPTCHA / Verification needed (Extension)",
            "Please verify you are human to continue",
            "Cloudflare Turnstile challenge active",
            "Please solve captcha in Firefox"
        )) {
            val match = NotificationBridgeMatcher.match(
                NotificationBridgeInput(
                    packageName = "com.discord",
                    title = "District Ticket Watcher",
                    text = phrase
                )
            )
            assertNotNull("Expected match for: $phrase", match)
            org.junit.Assert.assertEquals("CAPTCHA", match!!.matchedMarker)
        }

        // Allowlisted bot sender Dune3TicketBot triggers even on bare captcha text
        val botMatch = NotificationBridgeMatcher.match(
            NotificationBridgeInput(
                packageName = "org.telegram.messenger",
                title = "@Dune3TicketBot",
                text = "Captcha required right now"
            )
        )
        assertNotNull(botMatch)
        org.junit.Assert.assertEquals("CAPTCHA", botMatch!!.matchedMarker)
    }

    @Test
    fun staleNotificationRefresh_isRejectedEvenWhenPostTimeIsNow() {
        val nowMs = 1_760_000_000_000L
        val sixMinutesAgoMs = nowMs - (6L * 60L * 1000L)
        val effectiveMsgTimeMs = BridgeDedupPolicy.resolveEffectiveMessageTimeMs(
            latestMessageTimestampMs = sixMinutesAgoMs,
            notificationWhenMs = nowMs,
            postTimeMs = nowMs
        )
        org.junit.Assert.assertEquals(sixMinutesAgoMs, effectiveMsgTimeMs)
        org.junit.Assert.assertTrue(BridgeDedupPolicy.isStaleNotification(effectiveMsgTimeMs, nowMs))

        val seenKeys = LinkedHashMap<String, Long>()
        val seenSigs = LinkedHashMap<String, Long>()
        val shouldFire = BridgeDedupPolicy.shouldTrigger(
            seenEventKeys = seenKeys,
            seenSignatures = seenSigs,
            eventKey = BridgeDedupPolicy.buildStableEventKey("0|org.telegram.messenger|101", "sig"),
            dedupSignature = "sig",
            matchedMarker = "TEST: SEAT LOCKED",
            effectiveMsgTimeMs = effectiveMsgTimeMs,
            nowMs = nowMs
        )
        assertFalse("Stale notification refresh (>5m old) must be rejected", shouldFire)
        org.junit.Assert.assertTrue(seenKeys.isEmpty())
    }

    @Test
    fun sameStableKey_refreshedMinutesOrHoursLater_andAfterRestart_isBlocked() {
        val t0 = 1_760_000_000_000L
        val sbnKey = "0|org.telegram.messenger|42|null|10234"
        val sig = "org.telegram.messenger|dune3ticketbot|test: seat locked"
        val stableKey = BridgeDedupPolicy.buildStableEventKey(sbnKey, sig)

        val seenKeys1 = LinkedHashMap<String, Long>()
        val seenSigs1 = LinkedHashMap<String, Long>()

        // Initial fresh notification fires
        org.junit.Assert.assertTrue(
            BridgeDedupPolicy.shouldTrigger(
                seenEventKeys = seenKeys1,
                seenSignatures = seenSigs1,
                eventKey = stableKey,
                dedupSignature = sig,
                matchedMarker = "TEST: SEAT LOCKED",
                effectiveMsgTimeMs = t0 - 15_000L,
                nowMs = t0
            )
        )

        // Refreshed 10 minutes later (phone/WhatsApp call refresh) is blocked
        val t10m = t0 + (10L * 60L * 1000L)
        assertFalse(
            BridgeDedupPolicy.shouldTrigger(
                seenEventKeys = seenKeys1,
                seenSignatures = seenSigs1,
                eventKey = stableKey,
                dedupSignature = sig,
                matchedMarker = "TEST: SEAT LOCKED",
                effectiveMsgTimeMs = t10m - 5_000L,
                nowMs = t10m
            )
        )

        // Simulate process restart by serializing & re-parsing persisted bridge event keys
        val serialized = BridgeDedupPolicy.serializeEntries(seenKeys1)
        val seenKeysAfterRestart = BridgeDedupPolicy.parsePersistedEntries(serialized)
        val seenSigsAfterRestart = LinkedHashMap<String, Long>()

        // Refreshed 2 hours later after process restart is still blocked (12h window)
        val t2h = t0 + (2L * 60L * 60L * 1000L)
        assertFalse(
            BridgeDedupPolicy.shouldTrigger(
                seenEventKeys = seenKeysAfterRestart,
                seenSignatures = seenSigsAfterRestart,
                eventKey = stableKey,
                dedupSignature = sig,
                matchedMarker = "TEST: SEAT LOCKED",
                effectiveMsgTimeMs = t2h - 5_000L,
                nowMs = t2h
            )
        )
    }

    @Test
    fun freshNotificationWithNewSbnKey_triggersNormally() {
        val t0 = 1_760_000_000_000L
        val seenKeys = LinkedHashMap<String, Long>()
        val seenSigs = LinkedHashMap<String, Long>()
        val sig = "org.telegram.messenger|dune3ticketbot|seat locked"

        org.junit.Assert.assertTrue(
            BridgeDedupPolicy.shouldTrigger(
                seenEventKeys = seenKeys,
                seenSignatures = seenSigs,
                eventKey = BridgeDedupPolicy.buildStableEventKey("key-1", sig),
                dedupSignature = sig,
                matchedMarker = "SEAT LOCKED",
                effectiveMsgTimeMs = t0 - 10_000L,
                nowMs = t0
            )
        )

        // Same signature with a different sbn.key within 5 minutes is deduplicated
        assertFalse(
            BridgeDedupPolicy.shouldTrigger(
                seenEventKeys = seenKeys,
                seenSignatures = seenSigs,
                eventKey = BridgeDedupPolicy.buildStableEventKey("key-2", sig),
                dedupSignature = sig,
                matchedMarker = "SEAT LOCKED",
                effectiveMsgTimeMs = t0 + 50_000L,
                nowMs = t0 + 60_000L
            )
        )

        // Genuinely new fresh notification with a new sbn.key after 6 minutes fires normally
        val t6m = t0 + (6L * 60L * 1000L)
        org.junit.Assert.assertTrue(
            BridgeDedupPolicy.shouldTrigger(
                seenEventKeys = seenKeys,
                seenSignatures = seenSigs,
                eventKey = BridgeDedupPolicy.buildStableEventKey("key-3", sig),
                dedupSignature = sig,
                matchedMarker = "SEAT LOCKED",
                effectiveMsgTimeMs = t6m - 5_000L,
                nowMs = t6m
            )
        )
    }
}

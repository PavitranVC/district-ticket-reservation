package com.ticketreservation.sunlightalarm

import org.junit.Assert.assertEquals
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Test

class NtfyEventFilterTest {

    @Test
    fun ignoresNonJsonAndNonMessageEvents() {
        assertNull(NtfyEventFilter.parseAndFilter(""))
        assertNull(NtfyEventFilter.parseAndFilter("not json"))
        assertNull(NtfyEventFilter.parseAndFilter("""{"event":"open","topic":"abc"}"""))
        assertNull(NtfyEventFilter.parseAndFilter("""{"event":"keepalive","topic":"abc"}"""))
    }

    @Test
    fun filtersLowPriorityWithoutTriggerKeywords() {
        val low = """{"id":"m1","event":"message","priority":3,"title":"Status","message":"Everything normal"}"""
        assertNull(NtfyEventFilter.parseAndFilter(low))
    }

    @Test
    fun acceptsHighPriorityRegardlessOfKeywords() {
        val urgent = """
            {
              "id": "m2",
              "event": "message",
              "priority": 5,
              "title": "Booking Alert",
              "message": "Interstellar seat held at https://www.district.in/checkout/xyz.",
              "tags": ["rotating_light", "ticket"]
            }
        """.trimIndent()
        val parsed = NtfyEventFilter.parseAndFilter(urgent)
        assertNotNull(parsed)
        assertEquals("m2", parsed!!.id)
        assertEquals(5, parsed.priority)
        assertEquals("Booking Alert", parsed.title)
        assertEquals("https://www.district.in/checkout/xyz", parsed.clickUrl)
        assertEquals(listOf("rotating_light", "ticket"), parsed.tags)
    }

    @Test
    fun acceptsKeywordMatchAtDefaultPriority() {
        val testTag = """{"id":"m3","event":"message","priority":3,"title":"Ping","message":"Smoke","tags":["test"]}"""
        val parsed = NtfyEventFilter.parseAndFilter(testTag)
        assertNotNull(parsed)
        assertEquals("Ping", parsed!!.title)

        val locked = """{"id":"m4","event":"message","priority":3,"message":"Seat LOCKED in E7"}"""
        assertNotNull(NtfyEventFilter.parseAndFilter(locked))

        val captcha = """{"id":"m5","event":"message","priority":3,"title":"CAPTCHA needed","message":"Solve on PC"}"""
        assertNotNull(NtfyEventFilter.parseAndFilter(captcha))
    }

    @Test
    fun handlesNullJsonFieldsAndRejectsUnsafeClickSchemes() {
        val payload = """
            {
              "id": "m6",
              "event": "message",
              "priority": 5,
              "title": null,
              "message": "SEAT LOCKED!",
              "click": "javascript:alert(1)"
            }
        """.trimIndent()
        val parsed = NtfyEventFilter.parseAndFilter(payload)
        assertNotNull(parsed)
        assertEquals("Ticket Alert", parsed!!.title)
        assertEquals("SEAT LOCKED!", parsed.message)
        val httpUrl = """
            {
              "id": "m6b",
              "event": "message",
              "priority": 5,
              "title": "SEAT LOCKED",
              "message": "Checkout http://www.district.in/checkout/insecure",
              "click": "http://www.district.in/checkout/insecure"
            }
        """.trimIndent()
        val parsedHttp = NtfyEventFilter.parseAndFilter(httpUrl)
        assertNotNull(parsedHttp)
        assertNull("Insecure http:// click URLs must be stripped", parsedHttp!!.clickUrl)
    }

    @Test
    fun ignoresRemoteCommandTopicAndCommandPayloads() {
        val cmdTopicMsg = """
            {
              "id": "c1",
              "event": "message",
              "topic": "district-palazzo-dune3-chennai-alert-cmd",
              "priority": 5,
              "title": "Remote STOP",
              "message": "{\"cmd\":\"STOP\",\"pin\":\"123456\",\"source\":\"android\"}"
            }
        """.trimIndent()
        assertNull(NtfyEventFilter.parseAndFilter(cmdTopicMsg))

        val cmdPayloadOnMainTopic = """
            {
              "id": "c2",
              "event": "message",
              "topic": "district-palazzo-dune3-chennai-alert",
              "priority": 5,
              "message": "{\"cmd\":\"PAUSE\",\"pin\":\"654321\",\"source\":\"android\"}"
            }
        """.trimIndent()
        assertNull(NtfyEventFilter.parseAndFilter(cmdPayloadOnMainTopic))

        val remoteStatusReply = """
            {
              "id": "c3",
              "event": "message",
              "topic": "district-palazzo-dune3-chennai-alert",
              "priority": 3,
              "title": "Bot Status: WATCHING",
              "tags": ["remote-status", "information_source"],
              "message": "Movie: Dune: Part Three\nState: WATCHING"
            }
        """.trimIndent()
        assertNull(NtfyEventFilter.parseAndFilter(remoteStatusReply))
    }

    @Test
    fun verifiesEncryptedV2AlertsWhenKeyIsConfiguredAndDropsForgedOrReplayedMessages() {
        val now = 1_797_300_000_000L
        val authKey = "dtk_0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
        val wrongKey = "dtk_ffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff"
        val replayCache = NonceReplayCache()

        val inner = org.json.JSONObject()
            .put("type", "SEAT_LOCKED")
            .put("title", "SEAT LOCKED: Dune: Part Three (E7)")
            .put("message", "Theatre: PVR Palazzo\nCheckout: https://www.district.in/checkout/xyz")
            .put("priority", "urgent")
            .put("tags", org.json.JSONArray(listOf("rotating_light", "ticket")))
            .put("click", "https://www.district.in/checkout/xyz")
            .put("source", "firefox-extension")

        val encryptedMsg = CryptoAuth.signEnvelope(
            inner,
            secret = authKey,
            nowMs = now,
            topic = "district-palazzo-dune3-chennai-alert",
            channel = "ntfy-alert"
        )
        val sseFrame = org.json.JSONObject()
            .put("id", "s1")
            .put("event", "message")
            .put("topic", "district-palazzo-dune3-chennai-alert")
            .put("priority", 5)
            .put("title", "Encrypted Ticket Alert")
            .put("message", encryptedMsg)
            .toString()

        val verified = NtfyEventFilter.parseAndFilter(
            jsonLine = sseFrame,
            remotePin = authKey,
            requireSignedAlerts = true,
            replayCache = replayCache,
            nowMs = now + 1_000L
        )
        assertNotNull(verified)
        assertEquals(true, verified!!.authenticated)
        assertEquals("SEAT LOCKED: Dune: Part Three (E7)", verified.title)
        assertEquals("https://www.district.in/checkout/xyz", verified.clickUrl)
        assertEquals(5, verified.priority)

        // Replay of the exact same encrypted alert must be silently dropped
        assertNull(
            NtfyEventFilter.parseAndFilter(
                jsonLine = sseFrame,
                remotePin = authKey,
                requireSignedAlerts = true,
                replayCache = replayCache,
                nowMs = now + 2_000L
            )
        )

        // Unsigned forged alert must be dropped when authKey is set
        val forgedPlain = """{"id":"f1","event":"message","priority":5,"title":"SEAT LOCKED","message":"Fake"}"""
        assertNull(
            NtfyEventFilter.parseAndFilter(
                jsonLine = forgedPlain,
                remotePin = authKey,
                requireSignedAlerts = true,
                replayCache = replayCache,
                nowMs = now + 2_000L
            )
        )

        // Wrong key must drop valid encrypted message
        assertNull(
            NtfyEventFilter.parseAndFilter(
                jsonLine = sseFrame,
                remotePin = wrongKey,
                requireSignedAlerts = true,
                replayCache = NonceReplayCache(),
                nowMs = now + 1_000L
            )
        )

        // Unpaired mode must never display raw v2 ciphertext JSON as an alarm message
        assertNull(
            NtfyEventFilter.parseAndFilter(
                jsonLine = sseFrame,
                remotePin = "",
                requireSignedAlerts = false,
                replayCache = NonceReplayCache(),
                nowMs = now + 1_000L
            )
        )

        // Legacy v1 unencrypted alert rejected under strict v2-only default when dtk_ key configured
        val v1Encrypted = CryptoAuth.signEnvelope(
            inner,
            secret = authKey,
            version = CryptoAuth.ENVELOPE_VERSION_V1,
            nowMs = now
        )
        val v1Frame = org.json.JSONObject()
            .put("id", "s-v1")
            .put("event", "message")
            .put("topic", "district-palazzo-dune3-chennai-alert")
            .put("priority", 5)
            .put("message", v1Encrypted)
            .toString()
        assertNull(
            NtfyEventFilter.parseAndFilter(
                jsonLine = v1Frame,
                remotePin = authKey,
                requireSignedAlerts = true,
                replayCache = NonceReplayCache(),
                nowMs = now + 1_000L
            )
        )

        // Context-bound ntfy-alert succeeds on matching topic & channel, rejects cross-channel command
        val boundAlert = CryptoAuth.signEnvelope(
            inner,
            secret = authKey,
            nowMs = now,
            topic = "district-palazzo-dune3-chennai-alert",
            channel = "ntfy-alert"
        )
        val boundFrame = org.json.JSONObject(sseFrame).put("message", boundAlert).toString()
        assertNotNull(
            NtfyEventFilter.parseAndFilter(
                jsonLine = boundFrame,
                remotePin = authKey,
                requireSignedAlerts = true,
                replayCache = NonceReplayCache(),
                nowMs = now + 1_000L,
                expectedTopic = "district-palazzo-dune3-chennai-alert",
                expectedChannel = "ntfy-alert",
                requireContextBinding = true
            )
        )

        // Unbound v2 envelope (missing ctx) must be rejected by default when paired with dtk_ key
        val unboundMsg = CryptoAuth.signEnvelope(inner, secret = authKey, nowMs = now)
        val unboundFrame = org.json.JSONObject(sseFrame).put("message", unboundMsg).toString()
        assertNull(
            NtfyEventFilter.parseAndFilter(
                jsonLine = unboundFrame,
                remotePin = authKey,
                requireSignedAlerts = true,
                replayCache = NonceReplayCache(),
                nowMs = now + 1_000L,
                expectedTopic = "district-palazzo-dune3-chennai-alert",
                expectedChannel = "ntfy-alert"
            )
        )

        val remoteCmdBound = CryptoAuth.signEnvelope(
            inner,
            secret = authKey,
            nowMs = now,
            topic = "district-palazzo-dune3-chennai-alert",
            channel = "remote-cmd"
        )
        val crossChannelFrame = org.json.JSONObject(sseFrame).put("message", remoteCmdBound).toString()
        assertNull(
            NtfyEventFilter.parseAndFilter(
                jsonLine = crossChannelFrame,
                remotePin = authKey,
                requireSignedAlerts = true,
                replayCache = NonceReplayCache(),
                nowMs = now + 1_000L,
                expectedTopic = "district-palazzo-dune3-chennai-alert",
                expectedChannel = "ntfy-alert"
            )
        )
    }

    @Test
    fun failsClosedWhenStoredAuthKeyFailedToUnwrapAndPicksFirstValidDistrictClickUrl() {
        val plainUrgent = """
            {
              "id": "fc1",
              "event": "message",
              "priority": 5,
              "title": "SEAT LOCKED",
              "message": "Fake unsigned alert while keystore failed"
            }
        """.trimIndent()
        assertNull(
            NtfyEventFilter.parseAndFilter(
                jsonLine = plainUrgent,
                remotePin = "",
                requireSignedAlerts = true,
                hasStoredAuthKey = true
            )
        )
        assertNull(
            NtfyEventFilter.parseAndFilter(
                jsonLine = plainUrgent,
                remotePin = "",
                requireSignedAlerts = false,
                hasStoredAuthKey = true
            )
        )

        val multiUrl = """
            {
              "id": "mu1",
              "event": "message",
              "priority": 5,
              "title": "SEAT LOCKED",
              "message": "Ignore https://evil.example/phish and open https://www.district.in/checkout/real."
            }
        """.trimIndent()
        val parsed = NtfyEventFilter.parseAndFilter(multiUrl)
        assertNotNull(parsed)
        assertEquals("https://www.district.in/checkout/real", parsed!!.clickUrl)

        // One-shot poller forwards hasStoredAuthKey to fail closed on unsigned alerts
        val polledFailClosed = NtfyOneShotPoller.parsePollLines(
            lines = listOf(plainUrgent),
            remotePin = "",
            requireSignedAlerts = false,
            hasStoredAuthKey = true
        )
        assertEquals(0, polledFailClosed.size)

        val polledUnpaired = NtfyOneShotPoller.parsePollLines(
            lines = listOf(plainUrgent),
            remotePin = "",
            requireSignedAlerts = false
        )
        assertEquals(1, polledUnpaired.size)
    }

    @Test
    fun verifiedPriority3DuneAlertIsReturnedButDoesNotRingAndUnpairedEncryptedInvokesCallback() {
        val now = 1_797_300_000_000L
        val authKey = "dtk_0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
        val inner = org.json.JSONObject()
            .put("type", "STATUS")
            .put("title", "Dune: Part Three status update")
            .put("message", "Dune seats still filling")
            .put("priority", 3)

        val encryptedMsg = CryptoAuth.signEnvelope(
            inner,
            secret = authKey,
            nowMs = now,
            topic = "district-palazzo-dune3-chennai-alert",
            channel = "ntfy-alert"
        )
        val sseFrame = org.json.JSONObject()
            .put("id", "p3-dune")
            .put("event", "message")
            .put("topic", "district-palazzo-dune3-chennai-alert")
            .put("priority", 3)
            .put("title", "Encrypted Ticket Alert")
            .put("message", encryptedMsg)
            .toString()

        val parsed = NtfyEventFilter.parseAndFilter(
            jsonLine = sseFrame,
            remotePin = authKey,
            requireSignedAlerts = true,
            replayCache = NonceReplayCache(),
            nowMs = now + 1_000L
        )
        assertNotNull(parsed)
        assertEquals(true, parsed!!.authenticated)
        assertEquals(3, parsed.priority)
        assertEquals(false, SunlightAlarmDispatcher.shouldRingAlarm(parsed))

        // Unpaired encrypted alert must return null and invoke onEncryptedWhenUnpaired
        var callbackFired = false
        val unpaired = NtfyEventFilter.parseAndFilter(
            jsonLine = sseFrame,
            remotePin = "",
            requireSignedAlerts = false,
            replayCache = NonceReplayCache(),
            nowMs = now + 1_000L,
            onEncryptedWhenUnpaired = { callbackFired = true }
        )
        assertNull(unpaired)
        assertEquals(true, callbackFired)
    }

    @Test
    fun badgeForTitleShowsPayNowOnlyForRealSeatLocked() {
        assertEquals("SEAT LOCKED — PAY NOW!", SunlightAlarmController.badgeForTitle("SEAT LOCKED: Dune (E7)"))
        assertEquals("TEST SUNLIGHT ALARM", SunlightAlarmController.badgeForTitle("TEST: SEAT LOCKED - Dune (E7)"))
        assertEquals("BOOKING CONFIRMED", SunlightAlarmController.badgeForTitle("Booking Confirmed: Dune"))
        assertEquals("HOLD EXPIRED", SunlightAlarmController.badgeForTitle("Hold Expired - try again"))
        assertEquals("ACTION NEEDED: LOGIN", SunlightAlarmController.badgeForTitle("Login required on District"))
        assertEquals("ACTION NEEDED: CAPTCHA", SunlightAlarmController.badgeForTitle("CAPTCHA needed"))
        assertEquals("TICKET ALERT", SunlightAlarmController.badgeForTitle("Random info message"))
    }
}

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
        assertNull(parsed.clickUrl)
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
}

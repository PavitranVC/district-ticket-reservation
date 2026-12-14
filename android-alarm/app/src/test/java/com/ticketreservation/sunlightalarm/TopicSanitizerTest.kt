package com.ticketreservation.sunlightalarm

import org.junit.Assert.assertEquals
import org.junit.Test

class TopicSanitizerTest {

    @Test
    fun sanitizeTopic_stripsLeadingSlashesWhitespaceAndInvalidChars() {
        assertEquals(
            "my-private-topic_123",
            TopicSanitizer.sanitize("  ///my private topic_123!!?  ")
        )
        assertEquals(
            "district-palazzo-alert",
            AlarmPreferences.sanitizeTopic("/district palazzo alert")
        )
        assertEquals(
            "custom_topic-99",
            AlarmPreferences.sanitizeTopic("custom_topic-99")
        )
    }

    @Test
    fun sanitizeTopic_fallsBackToDefaultWhenEmptyOrAllInvalid() {
        assertEquals(TopicSanitizer.DEFAULT_TOPIC, TopicSanitizer.sanitize(""))
        assertEquals(TopicSanitizer.DEFAULT_TOPIC, TopicSanitizer.sanitize("   ///   "))
        assertEquals(TopicSanitizer.DEFAULT_TOPIC, TopicSanitizer.sanitize("   /// !!!   "))
        assertEquals("my-topic", TopicSanitizer.sanitize("/my / topic!!"))
        assertEquals(TopicSanitizer.DEFAULT_TOPIC, TopicSanitizer.sanitize("!@#$%^&*()"))
        assertEquals(TopicSanitizer.DEFAULT_TOPIC, AlarmPreferences.sanitizeTopic(null.orEmpty()))
    }
}

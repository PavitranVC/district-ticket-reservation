package com.ticketreservation.sunlightalarm

/**
 * Pure-Kotlin helper that normalizes ntfy.sh topic strings consistently across
 * Android Preferences, UI inputs, and unit tests.
 */
object TopicSanitizer {
    const val DEFAULT_TOPIC = "district-palazzo-dune3-chennai-alert"
    private val WHITESPACE_REGEX = Regex("\\s+")
    private val INVALID_TOPIC_CHAR_REGEX = Regex("[^A-Za-z0-9_\\s-]+")

    fun sanitize(raw: String?, fallback: String = DEFAULT_TOPIC): String {
        val cleaned = raw.orEmpty()
            .trim()
            .trimStart('/')
            .replace(INVALID_TOPIC_CHAR_REGEX, "")
            .trim()
            .replace(WHITESPACE_REGEX, "-")
            .trim('-')
        return cleaned.ifEmpty { fallback }
    }
}

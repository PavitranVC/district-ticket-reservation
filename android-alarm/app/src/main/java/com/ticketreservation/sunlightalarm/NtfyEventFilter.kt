package com.ticketreservation.sunlightalarm

import org.json.JSONArray
import org.json.JSONObject

data class NtfyAlarmPayload(
    val id: String,
    val title: String,
    val message: String,
    val priority: Int,
    val tags: List<String>,
    val clickUrl: String?
)

object NtfyEventFilter {
    private val TRIGGER_KEYWORDS = listOf("dune", "locked", "test", "captcha")
    private val CHECKOUT_URL_REGEX = Regex("""https://[^\s]+""")

    fun parseAndFilter(jsonLine: String): NtfyAlarmPayload? {
        val trimmed = jsonLine.trim()
        if (!trimmed.startsWith("{")) return null

        val obj = runCatching { JSONObject(trimmed) }.getOrNull() ?: return null
        val eventType = obj.optString("event", "")
        if (eventType != "message") return null

        val id = obj.optString("id", "")
        val priority = obj.optInt("priority", 3)
        val title = obj.optString("title", "").ifBlank { "Ticket Alert" }
        val message = obj.optString("message", "").ifBlank { title }

        val tagsList = mutableListOf<String>()
        val tagsArr: JSONArray? = obj.optJSONArray("tags")
        if (tagsArr != null) {
            for (i in 0 until tagsArr.length()) {
                val tag = tagsArr.optString(i, "").trim()
                if (tag.isNotEmpty()) tagsList.add(tag)
            }
        }

        val combinedText = buildString {
            append(title)
            append(' ')
            append(tagsList.joinToString(" "))
            append(' ')
            append(message)
        }.lowercase()

        val keywordMatch = TRIGGER_KEYWORDS.any { kw -> combinedText.contains(kw) }
        if (priority < 4 && !keywordMatch) {
            return null
        }

        val click = obj.optString("click", "").trim().ifBlank {
            CHECKOUT_URL_REGEX.find(message)?.value
        }

        return NtfyAlarmPayload(
            id = id,
            title = title,
            message = message,
            priority = priority,
            tags = tagsList,
            clickUrl = click?.takeIf { it.startsWith("http://") || it.startsWith("https://") }
        )
    }
}

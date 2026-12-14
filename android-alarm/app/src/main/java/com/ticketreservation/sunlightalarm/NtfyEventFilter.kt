package com.ticketreservation.sunlightalarm

import org.json.JSONArray
import org.json.JSONException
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
    private val CHECKOUT_URL_REGEX = Regex("""https?://[^\s<>"')\]]+""")

    private fun JSONObject.optNonNullString(key: String): String =
        if (isNull(key)) "" else optString(key, "")

    fun parseAndFilter(jsonLine: String): NtfyAlarmPayload? {
        val trimmed = jsonLine.trim()
        if (!trimmed.startsWith("{")) return null

        val obj = try {
            JSONObject(trimmed)
        } catch (_: JSONException) {
            return null
        }

        val eventType = obj.optNonNullString("event")
        if (eventType != "message") return null

        val topic = obj.optNonNullString("topic").trim()
        if (topic.endsWith("-cmd", ignoreCase = true)) return null

        val rawMessage = obj.optNonNullString("message").trim()
        if (rawMessage.startsWith("{")) {
            try {
                val cmdObj = JSONObject(rawMessage)
                if (cmdObj.has("cmd") && cmdObj.has("pin")) return null
            } catch (_: JSONException) {
                // Normal non-command message
            }
        }

        val id = obj.optNonNullString("id")
        val priority = if (obj.isNull("priority")) 3 else obj.optInt("priority", 3)
        val title = obj.optNonNullString("title").trim().ifBlank { "Ticket Alert" }
        val message = rawMessage.ifBlank { title }

        val tagsList = mutableListOf<String>()
        val tagsArr: JSONArray? = obj.optJSONArray("tags")
        if (tagsArr != null) {
            for (i in 0 until tagsArr.length()) {
                if (!tagsArr.isNull(i)) {
                    val tag = tagsArr.optString(i, "").trim()
                    if (tag.isNotEmpty()) tagsList.add(tag)
                }
            }
        }

        if (tagsList.any { it.equals("remote-status", ignoreCase = true) }) {
            return null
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

        val rawClick = obj.optNonNullString("click").trim().ifBlank {
            CHECKOUT_URL_REGEX.find(message)?.value?.trimEnd('.', ',', ';', ':', '!', '?')
        }
        val validClick = rawClick?.takeIf {
            it.startsWith("http://", ignoreCase = true) || it.startsWith("https://", ignoreCase = true)
        }

        return NtfyAlarmPayload(
            id = id,
            title = title,
            message = message,
            priority = priority,
            tags = tagsList,
            clickUrl = validClick
        )
    }
}

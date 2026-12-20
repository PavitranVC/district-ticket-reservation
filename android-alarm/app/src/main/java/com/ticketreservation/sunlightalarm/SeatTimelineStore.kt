package com.ticketreservation.sunlightalarm

import android.content.Context
import org.json.JSONArray
import org.json.JSONException
import org.json.JSONObject
import java.io.File
import java.time.Instant
import java.time.ZoneId
import java.time.format.DateTimeFormatter
import java.util.Base64
import java.util.Collections
import java.util.Locale

/**
 * Local store for PC -> Phone E2E-encrypted `SEAT_TIMELINE_UPDATE` telemetry.
 *
 * Retains all active/upcoming Palazzo shows using age-based pruning (shows older
 * than 14 days past `showDate` are pruned), keeping at most [MAX_FRAMES_PER_SHOW]
 * keyframes and [MAX_EVENTS_PER_SHOW] events per show in app-private storage (`filesDir`).
 */
object SeatTimelineStore {

    const val MESSAGE_TYPE_UPDATE = "SEAT_TIMELINE_UPDATE"
    const val ACTION_TIMELINE_UPDATED = "com.ticketreservation.sunlightalarm.TIMELINE_UPDATED"
    const val STORE_FILENAME = "seat_timeline_store.json"

    const val SHOW_RETENTION_DAYS = 14L
    const val PAST_GRACE_MS = 30L * 60L * 1000L
    const val UNPARSEABLE_SHOW_RETENTION_MS = 14L * 24L * 60L * 60L * 1000L
    const val COOLDOWN_RETENTION_MS = 24L * 60L * 60L * 1000L
    const val PAUSE_GAP_THRESHOLD_MS = 45L * 60L * 1000L
    const val MAX_FRAMES_PER_SHOW = 80
    const val MAX_EVENTS_PER_SHOW = 60
    const val PRIME_ALERT_COOLDOWN_MS = 30L * 60L * 1000L

    const val STATE_OPEN = 0
    const val STATE_BOOKED = 1
    const val STATE_BLOCKED = 2
    const val STATE_UNKNOWN = 3

    val PRIME_ROWS: List<String> = listOf("H", "F", "I", "G", "E")
    val PRIME_ROW_SET: Set<String> = PRIME_ROWS.toSet()
    val ALERT_PRIME_ROWS: Set<String> = setOf("H", "F", "I")

    private const val COLOR_PRIME = 0xFF22C55E.toInt()
    private const val COLOR_HOLD = 0xFF38BDF8.toInt()
    private const val COLOR_CANCEL = 0xFFF59E0B.toInt()
    private const val COLOR_BLOCK = 0xFFA855F7.toInt()
    private const val COLOR_HEAVY = 0xFFEF4444.toInt()
    private const val COLOR_DEFAULT_DOT = 0xFF94A3B8.toInt()

    private val ROW_PREFIX_REGEX = Regex("""^([A-Za-z]{1,3})\d""")
    private val IST_ZONE: ZoneId = ZoneId.of("Asia/Kolkata")
    private val IST_TIMESTAMP_FORMATTER: DateTimeFormatter =
        DateTimeFormatter.ofPattern("d MMM, h:mm a", Locale.US).withZone(IST_ZONE)
    private val SHORT_DATE_FORMATTER: DateTimeFormatter =
        DateTimeFormatter.ofPattern("d MMM", Locale.US)
    private val SHORT_TIME_12H_FORMATTER: DateTimeFormatter =
        DateTimeFormatter.ofPattern("h:mm a", Locale.US)
    private val ISO_DATE_REGEX = Regex("""^(\d{4})-(\d{2})-(\d{2})$""")
    private val TIME_24_REGEX = Regex("""^(\d{1,2}):(\d{2})$""")
    private val TIME_12_REGEX = Regex("""^(\d{1,2}):(\d{2})\s*([AaPp][Mm])$""")
    private const val MAX_CACHED_FILES = 4
    private val storeLock = Any()
    private val snapshotCache = object : LinkedHashMap<String, CachedStore>(MAX_CACHED_FILES, 0.75f, true) {
        override fun removeEldestEntry(eldest: MutableMap.MutableEntry<String, CachedStore>?): Boolean =
            size > MAX_CACHED_FILES
    }

    data class PrimeRowStat(
        val row: String,
        val open: Int,
        val total: Int,
        val maxRun: Int
    )

    data class LayoutRowInfo(
        val row: String,
        val count: Int
    )

    data class RowCountStat(
        val row: String,
        val open: Int,
        val booked: Int,
        val blocked: Int
    )

    data class TimelineEventEntry(
        val eventType: String,
        val seatIds: List<String>,
        val deltaOpen: Int,
        val deltaBooked: Int,
        val timestampMs: Long
    )

    data class TimelineFrame(
        val capturedAtMs: Long,
        val openCount: Int,
        val bookedCount: Int,
        val blockedCount: Int,
        val deltaOpen: Int,
        val deltaBooked: Int,
        val dotEventType: String,
        val dotLabel: String,
        val seatIds: List<String>,
        val primeRows: Map<String, PrimeRowStat>,
        val rowCounts: List<RowCountStat>,
        val occupancyB64: String,
        val layoutRows: List<LayoutRowInfo>
    )

    data class TimelineAnalytics(
        val t50Ms: Long?,
        val t90Ms: Long?,
        val bookScore: Double,
        val verdict: String
    )

    data class ShowTimelineRecord(
        val showKey: String,
        val theatreName: String,
        val movieName: String,
        val formatLabel: String,
        val showDate: String,
        val showTime: String,
        val lastUpdatedMs: Long,
        val lastStoredMs: Long,
        val analytics: TimelineAnalytics,
        val frames: List<TimelineFrame>,
        val events: List<TimelineEventEntry>
    )

    data class ParsedTimelineUpdate(
        val showKey: String,
        val theatreName: String,
        val movieName: String,
        val formatLabel: String,
        val showDate: String,
        val showTime: String,
        val frame: TimelineFrame,
        val events: List<TimelineEventEntry>,
        val analytics: TimelineAnalytics,
        val primeReopenedSeats: List<String>
    )

    data class TimelineIngestOutcome(
        val accepted: Boolean,
        val throttled: Boolean,
        val showKey: String,
        val showTitle: String,
        val primeReopenedSeats: List<String>,
        val shouldPostSilentPrimeNotif: Boolean
    )

    private data class StoreSnapshot(
        val shows: Map<String, ShowTimelineRecord>,
        val primeAlertCooldowns: Map<String, Long>
    )

    private data class CachedStore(
        val snapshot: StoreSnapshot,
        val sortedShows: List<ShowTimelineRecord>,
        val fileExists: Boolean,
        val lastModifiedMs: Long,
        val lengthBytes: Long
    )

    internal fun clearCacheForTesting() {
        synchronized(storeLock) {
            snapshotCache.clear()
        }
    }

    private fun eventPriorityRank(eventType: String): Int = when (eventType.trim().uppercase(Locale.US)) {
        "BLOCK_OPENED" -> 8
        "PRIME_ROW_OPENED" -> 7
        "CANCEL_REOPEN" -> 6
        "HOLD_RELEASED" -> 5
        "HEAVY_BOOKING" -> 4
        "OPENED" -> 3
        "BOOKED" -> 2
        "BLOCKED" -> 1
        else -> 0
    }

    fun dotColorForEvent(eventType: String): Int = when (eventType.trim().uppercase(Locale.US)) {
        "PRIME_ROW_OPENED" -> COLOR_PRIME
        "HOLD_RELEASED" -> COLOR_HOLD
        "CANCEL_REOPEN" -> COLOR_CANCEL
        "BLOCK_OPENED" -> COLOR_BLOCK
        "HEAVY_BOOKING" -> COLOR_HEAVY
        else -> COLOR_DEFAULT_DOT
    }

    fun dotLabelForEvent(eventType: String): String = when (eventType.trim().uppercase(Locale.US)) {
        "PRIME_ROW_OPENED" -> "Prime Row Opened"
        "HOLD_RELEASED" -> "Hold Released (<=18m)"
        "CANCEL_REOPEN" -> "Cancel Reopen (>18m)"
        "BLOCK_OPENED" -> "Block Opened"
        "HEAVY_BOOKING" -> "Heavy Booking"
        "OPENED" -> "Seat Opened"
        "BOOKED" -> "Seat Booked"
        "BLOCKED" -> "Seat Blocked"
        else -> ""
    }

    fun isTimelineUpdateType(typeRaw: String?): Boolean =
        typeRaw?.trim().equals(MESSAGE_TYPE_UPDATE, ignoreCase = true)

    fun formatIstTimestamp(epochMs: Long): String {
        if (epochMs <= 0L) return "—"
        return IST_TIMESTAMP_FORMATTER.format(Instant.ofEpochMilli(epochMs))
    }

    fun formatShortShowDate(rawDate: String): String {
        val clean = rawDate.trim()
        val m = ISO_DATE_REGEX.matchEntire(clean) ?: return clean
        return try {
            val d = java.time.LocalDate.of(m.groupValues[1].toInt(), m.groupValues[2].toInt(), m.groupValues[3].toInt())
            SHORT_DATE_FORMATTER.format(d)
        } catch (_: Exception) {
            clean
        }
    }

    fun formatShortShowTime(rawTime: String): String {
        val clean = rawTime.trim()
        val m12 = TIME_12_REGEX.matchEntire(clean)
        if (m12 != null) {
            val h = m12.groupValues[1].toIntOrNull() ?: return clean
            val min = m12.groupValues[2].toIntOrNull() ?: return clean
            if (h in 1..12 && min in 0..59) {
                val ampm = m12.groupValues[3].uppercase(Locale.US)
                return String.format(Locale.US, "%d:%02d %s", h, min, ampm)
            }
            return clean
        }
        val m24 = TIME_24_REGEX.matchEntire(clean)
        if (m24 != null) {
            return try {
                val t = java.time.LocalTime.of(m24.groupValues[1].toInt(), m24.groupValues[2].toInt())
                SHORT_TIME_12H_FORMATTER.format(t)
            } catch (_: Exception) {
                clean
            }
        }
        return clean
    }

    fun formatShowChipLabel(showDate: String, showTime: String): String {
        val d = formatShortShowDate(showDate)
        val t = formatShortShowTime(showTime)
        return when {
            d.isNotEmpty() && t.isNotEmpty() -> "$d • $t"
            d.isNotEmpty() -> d
            else -> t
        }
    }

    fun isShowPast(
        showDate: String,
        showTime: String,
        nowMs: Long = System.currentTimeMillis()
    ): Boolean {
        val mDate = ISO_DATE_REGEX.matchEntire(showDate.trim()) ?: return false
        val date = try {
            java.time.LocalDate.of(
                mDate.groupValues[1].toInt(),
                mDate.groupValues[2].toInt(),
                mDate.groupValues[3].toInt()
            )
        } catch (_: Exception) {
            return false
        }
        val timeClean = showTime.trim()
        val time = run {
            val m12 = TIME_12_REGEX.matchEntire(timeClean)
            if (m12 != null) {
                val h = m12.groupValues[1].toIntOrNull() ?: return false
                val mn = m12.groupValues[2].toIntOrNull() ?: return false
                if (h !in 1..12 || mn !in 0..59) return false
                val h24 = (h % 12) + if (m12.groupValues[3].equals("PM", ignoreCase = true)) 12 else 0
                java.time.LocalTime.of(h24, mn)
            } else {
                val m24 = TIME_24_REGEX.matchEntire(timeClean) ?: return false
                val h = m24.groupValues[1].toIntOrNull() ?: return false
                val mn = m24.groupValues[2].toIntOrNull() ?: return false
                if (h !in 0..23 || mn !in 0..59) return false
                java.time.LocalTime.of(h, mn)
            }
        }
        val startMs = date.atTime(time).atZone(IST_ZONE).toInstant().toEpochMilli()
        return (startMs + PAST_GRACE_MS) <= nowMs
    }

    fun formatDuration(ms: Long?): String {
        if (ms == null || ms < 0L) return "—"
        val totalMinutes = ((ms + 30_000L) / 60_000L).coerceAtLeast(0L)
        return if (totalMinutes < 60L) {
            "${totalMinutes}m"
        } else {
            val hrs = totalMinutes / 60L
            val mins = totalMinutes % 60L
            String.format(Locale.US, "%dh %02dm", hrs, mins)
        }
    }

    fun decodeOccupancyB64(b64: String, seatCount: Int): IntArray {
        if (seatCount <= 0 || b64.isBlank()) return IntArray(0)
        return try {
            val bytes = Base64.getDecoder().decode(b64.trim())
            val out = IntArray(seatCount)
            for (i in 0 until seatCount) {
                val byteIdx = i shr 2
                val rawByte = if (byteIdx < bytes.size) (bytes[byteIdx].toInt() and 0xFF) else 0
                out[i] = (rawByte shr ((i and 3) * 2)) and 0x03
            }
            out
        } catch (_: IllegalArgumentException) {
            IntArray(0)
        }
    }

    fun deriveRowCounts(frame: TimelineFrame): List<RowCountStat> {
        if (frame.rowCounts.isNotEmpty()) {
            return frame.rowCounts
        }
        if (frame.occupancyB64.isNotBlank() && frame.layoutRows.isNotEmpty()) {
            val totalSeats = frame.layoutRows.sumOf { it.count.coerceAtLeast(0) }
            val states = decodeOccupancyB64(frame.occupancyB64, totalSeats)
            if (states.size == totalSeats) {
                val out = mutableListOf<RowCountStat>()
                var offset = 0
                for (lr in frame.layoutRows) {
                    val count = lr.count.coerceAtLeast(0)
                    var openCnt = 0
                    var bookedCnt = 0
                    var blockedCnt = 0
                    for (j in 0 until count) {
                        when (states[offset + j]) {
                            STATE_OPEN -> openCnt++
                            STATE_BOOKED -> bookedCnt++
                            STATE_BLOCKED -> blockedCnt++
                        }
                    }
                    offset += count
                    out.add(RowCountStat(lr.row, openCnt, bookedCnt, blockedCnt))
                }
                return out
            }
        }
        return PRIME_ROWS.mapNotNull { rl ->
            val stat = frame.primeRows[rl] ?: return@mapNotNull null
            RowCountStat(
                row = rl,
                open = stat.open,
                booked = (stat.total - stat.open).coerceAtLeast(0),
                blocked = 0
            )
        }
    }

    private fun JSONObject.optNonNullStr(key: String): String =
        if (!has(key) || isNull(key)) "" else optString(key, "")

    private fun JSONObject.optNullableLong(key: String): Long? =
        if (!has(key) || isNull(key)) null else optLong(key)

    private fun extractRowPrefix(seatId: String): String =
        ROW_PREFIX_REGEX.find(seatId.trim())?.groupValues?.getOrNull(1)?.uppercase(Locale.US).orEmpty()

    fun parseUpdate(obj: JSONObject): ParsedTimelineUpdate? {
        if (!isTimelineUpdateType(obj.optNonNullStr("type"))) {
            return null
        }
        val showKey = obj.optNonNullStr("show_key").trim().take(180)
        if (showKey.isEmpty()) return null

        val theatreName = obj.optNonNullStr("theatre_name").trim().ifBlank { "PVR Palazzo" }.take(100)
        val movieName = obj.optNonNullStr("movie_name").trim().ifBlank { "Show" }.take(100)
        val formatLabel = obj.optNonNullStr("format_label").trim().ifBlank { "IMAX 2D" }.take(40)
        val showDate = obj.optNonNullStr("show_date").trim().take(24)
        val showTime = obj.optNonNullStr("show_time").trim().take(24)
        val capturedAtMs = obj.optLong("captured_at_ms", 0L).coerceAtLeast(0L)
        if (capturedAtMs <= 0L) return null

        val openCount = obj.optInt("open_count", 0).coerceAtLeast(0)
        val bookedCount = obj.optInt("booked_count", 0).coerceAtLeast(0)
        val blockedCount = obj.optInt("blocked_count", 0).coerceAtLeast(0)

        val primeRowsMap = linkedMapOf<String, PrimeRowStat>()
        val primeObj = obj.optJSONObject("prime_rows")
        if (primeObj != null) {
            for (rl in PRIME_ROWS) {
                val statObj = primeObj.optJSONObject(rl) ?: continue
                primeRowsMap[rl] = PrimeRowStat(
                    row = rl,
                    open = statObj.optInt("open", 0).coerceAtLeast(0),
                    total = statObj.optInt("total", 0).coerceAtLeast(0),
                    maxRun = statObj.optInt("max_run", 0).coerceAtLeast(0)
                )
            }
        }

        val eventsList = mutableListOf<TimelineEventEntry>()
        val eventsArr = obj.optJSONArray("events")
        if (eventsArr != null) {
            for (i in 0 until eventsArr.length().coerceAtMost(MAX_EVENTS_PER_SHOW)) {
                val evObj = eventsArr.optJSONObject(i) ?: continue
                val evType = evObj.optNonNullStr("event_type").trim().uppercase(Locale.US)
                if (evType.isEmpty()) continue
                val seats = mutableListOf<String>()
                val seatsArr = evObj.optJSONArray("seat_ids")
                if (seatsArr != null) {
                    for (j in 0 until seatsArr.length().coerceAtMost(16)) {
                        if (!seatsArr.isNull(j)) {
                            val s = seatsArr.optString(j, "").trim().take(16)
                            if (s.isNotEmpty()) seats.add(s)
                        }
                    }
                }
                eventsList.add(
                    TimelineEventEntry(
                        eventType = evType,
                        seatIds = seats,
                        deltaOpen = evObj.optInt("delta_open", 0).coerceAtLeast(0),
                        deltaBooked = evObj.optInt("delta_booked", 0).coerceAtLeast(0),
                        timestampMs = evObj.optLong("ts", capturedAtMs).coerceAtLeast(0L)
                    )
                )
            }
        }

        val layoutRowsList = mutableListOf<LayoutRowInfo>()
        val layoutArr = obj.optJSONArray("layout_rows")
        if (layoutArr != null) {
            for (i in 0 until layoutArr.length().coerceAtMost(64)) {
                val lrObj = layoutArr.optJSONObject(i) ?: continue
                val r = lrObj.optNonNullStr("r").trim().uppercase(Locale.US).take(6)
                val n = lrObj.optInt("n", 0).coerceAtLeast(0)
                if (r.isNotEmpty() && n > 0) {
                    layoutRowsList.add(LayoutRowInfo(r, n))
                }
            }
        }

        val rowCountsList = mutableListOf<RowCountStat>()
        val rowCountsArr = obj.optJSONArray("row_counts")
        if (rowCountsArr != null) {
            for (i in 0 until rowCountsArr.length().coerceAtMost(64)) {
                val rcObj = rowCountsArr.optJSONObject(i) ?: continue
                val r = rcObj.optNonNullStr("r").trim().uppercase(Locale.US).take(6)
                if (r.isNotEmpty()) {
                    rowCountsList.add(
                        RowCountStat(
                            row = r,
                            open = rcObj.optInt("open", 0).coerceAtLeast(0),
                            booked = rcObj.optInt("booked", 0).coerceAtLeast(0),
                            blocked = rcObj.optInt("blocked", 0).coerceAtLeast(0)
                        )
                    )
                }
            }
        }

        val occB64 = obj.optNonNullStr("occupancy_b64").trim()
        val anObj = obj.optJSONObject("analytics")
        val analytics = if (anObj != null) {
            val rawScore = anObj.optDouble("book_score", 0.0)
            TimelineAnalytics(
                t50Ms = anObj.optNullableLong("t50_ms"),
                t90Ms = anObj.optNullableLong("t90_ms"),
                bookScore = if (rawScore.isNaN() || rawScore.isInfinite()) 0.0 else rawScore.coerceIn(0.0, 100.0),
                verdict = anObj.optNonNullStr("verdict").trim().take(160)
            )
        } else {
            TimelineAnalytics(t50Ms = null, t90Ms = null, bookScore = 0.0, verdict = "")
        }

        val explicitPrimeReopened = mutableListOf<String>()
        val explicitPrimeArr = obj.optJSONArray("prime_reopened_seats")
        if (explicitPrimeArr != null) {
            for (i in 0 until explicitPrimeArr.length().coerceAtMost(64)) {
                if (!explicitPrimeArr.isNull(i)) {
                    val s = explicitPrimeArr.optString(i, "").trim().take(16)
                    if (s.isNotEmpty() && extractRowPrefix(s) in ALERT_PRIME_ROWS) {
                        explicitPrimeReopened.add(s)
                    }
                }
            }
        }

        val frameEvents = eventsList.filter { it.timestampMs == capturedAtMs }
        val topFrameEvent = frameEvents.maxByOrNull { eventPriorityRank(it.eventType) }
        val dotEventType = topFrameEvent?.eventType
            ?: if (explicitPrimeReopened.isNotEmpty()) "PRIME_ROW_OPENED" else ""
        val dotLabel = dotLabelForEvent(dotEventType)
        val explicitlySuppressed = explicitPrimeArr != null && explicitPrimeArr.length() == 0
        val derivedPrimeReopened = if (explicitlySuppressed) {
            emptyList()
        } else {
            frameEvents
                .filter { it.eventType == "PRIME_ROW_OPENED" }
                .flatMap { it.seatIds }
                .filter { extractRowPrefix(it) in ALERT_PRIME_ROWS }
        }
        val primeReopened = (explicitPrimeReopened + derivedPrimeReopened).distinct()
        val aggregatedDeltaOpen = frameEvents.sumOf { it.deltaOpen }
        val aggregatedDeltaBooked = frameEvents.sumOf { it.deltaBooked }
        val aggregatedSeatIds = frameEvents.flatMap { it.seatIds }.distinct()
            .ifEmpty { primeReopened }

        val frame = TimelineFrame(
            capturedAtMs = capturedAtMs,
            openCount = openCount,
            bookedCount = bookedCount,
            blockedCount = blockedCount,
            deltaOpen = aggregatedDeltaOpen,
            deltaBooked = aggregatedDeltaBooked,
            dotEventType = dotEventType,
            dotLabel = dotLabel,
            seatIds = aggregatedSeatIds,
            primeRows = primeRowsMap,
            rowCounts = rowCountsList,
            occupancyB64 = if (layoutRowsList.isNotEmpty()) occB64 else "",
            layoutRows = if (occB64.isNotEmpty()) layoutRowsList else emptyList()
        )

        return ParsedTimelineUpdate(
            showKey = showKey,
            theatreName = theatreName,
            movieName = movieName,
            formatLabel = formatLabel,
            showDate = showDate,
            showTime = showTime,
            frame = frame,
            events = eventsList,
            analytics = analytics,
            primeReopenedSeats = primeReopened
        )
    }

    private fun storeFile(context: Context): File = File(context.applicationContext.filesDir, STORE_FILENAME)

    fun ingestUpdate(
        context: Context,
        payloadObj: JSONObject,
        syncWindow: AlarmPreferences.RelaySyncWindow = AlarmPreferences.getRelaySyncWindow(context),
        nowMs: Long = System.currentTimeMillis()
    ): TimelineIngestOutcome = ingestIntoFile(
        file = storeFile(context),
        payloadObj = payloadObj,
        syncWindow = syncWindow,
        nowMs = nowMs
    )

    internal fun ingestIntoFile(
        file: File,
        payloadObj: JSONObject,
        syncWindow: AlarmPreferences.RelaySyncWindow = AlarmPreferences.RelaySyncWindow.AGGRESSIVE,
        nowMs: Long = System.currentTimeMillis()
    ): TimelineIngestOutcome {
        val parsed = parseUpdate(payloadObj) ?: return TimelineIngestOutcome(
            accepted = false,
            throttled = false,
            showKey = "",
            showTitle = "",
            primeReopenedSeats = emptyList(),
            shouldPostSilentPrimeNotif = false
        )
        val chipLabel = formatShowChipLabel(parsed.showDate, parsed.showTime)
        val showTitle = if (chipLabel.isNotEmpty()) "${parsed.movieName} ($chipLabel)".trim() else parsed.movieName.trim()

        synchronized(storeLock) {
            val cached = getOrLoadCachedLocked(file)
            val snap = cached.snapshot
            val existing = snap.shows[parsed.showKey]
            if (existing != null && syncWindow.minIntervalMs > 0L) {
                val elapsed = nowMs - existing.lastStoredMs
                if (elapsed in 0L until syncWindow.minIntervalMs) {
                    return TimelineIngestOutcome(
                        accepted = false,
                        throttled = true,
                        showKey = parsed.showKey,
                        showTitle = showTitle,
                        primeReopenedSeats = parsed.primeReopenedSeats,
                        shouldPostSilentPrimeNotif = false
                    )
                }
            }

            val nextShows = LinkedHashMap(snap.shows)
            val nextCooldowns = LinkedHashMap(snap.primeAlertCooldowns)
            val mergedFrames = mergeFrames(existing?.frames.orEmpty(), parsed.frame)
            val mergedEvents = mergeEvents(existing?.events.orEmpty(), parsed.events)
            val updatedRecord = ShowTimelineRecord(
                showKey = parsed.showKey,
                theatreName = parsed.theatreName,
                movieName = parsed.movieName,
                formatLabel = parsed.formatLabel,
                showDate = parsed.showDate,
                showTime = parsed.showTime,
                lastUpdatedMs = maxOf(existing?.lastUpdatedMs ?: 0L, parsed.frame.capturedAtMs),
                lastStoredMs = nowMs,
                analytics = parsed.analytics,
                frames = mergedFrames,
                events = mergedEvents
            )
            nextShows[parsed.showKey] = updatedRecord
            trimShowsLocked(nextShows, nowMs)

            var postSilentNotif = false
            if (parsed.primeReopenedSeats.isNotEmpty()) {
                val lastNotifMs = nextCooldowns[parsed.showKey] ?: 0L
                if (lastNotifMs <= 0L || (nowMs - lastNotifMs) >= PRIME_ALERT_COOLDOWN_MS) {
                    postSilentNotif = true
                    nextCooldowns[parsed.showKey] = nowMs
                }
            }
            trimCooldownsLocked(nextCooldowns, nowMs)

            val nextSnapshot = StoreSnapshot(
                shows = Collections.unmodifiableMap(nextShows),
                primeAlertCooldowns = Collections.unmodifiableMap(nextCooldowns)
            )
            val sortedShows = Collections.unmodifiableList(sortShowsChronologically(nextShows.values))
            saveSnapshotLocked(file, nextSnapshot)
            putCachedLocked(file, nextSnapshot, sortedShows)
            return TimelineIngestOutcome(
                accepted = true,
                throttled = false,
                showKey = parsed.showKey,
                showTitle = showTitle,
                primeReopenedSeats = parsed.primeReopenedSeats,
                shouldPostSilentPrimeNotif = postSilentNotif
            )
        }
    }

    fun listShows(context: Context): List<ShowTimelineRecord> = listShowsFromFile(storeFile(context))

    internal fun listShowsFromFile(file: File): List<ShowTimelineRecord> = synchronized(storeLock) {
        getOrLoadCachedLocked(file).sortedShows
    }

    fun getShow(context: Context, showKey: String): ShowTimelineRecord? = synchronized(storeLock) {
        getOrLoadCachedLocked(storeFile(context)).snapshot.shows[showKey]
    }

    private fun showChronoSortKey(rec: ShowTimelineRecord): Triple<String, Int, String> {
        val dateKey = rec.showDate.trim().ifEmpty { "9999-99-99" }
        val timeClean = rec.showTime.trim()
        var minutes = 1_000_000
        val m12 = TIME_12_REGEX.matchEntire(timeClean)
        if (m12 != null) {
            val h = m12.groupValues[1].toIntOrNull()
            val mn = m12.groupValues[2].toIntOrNull()
            if (h != null && mn != null && h in 1..12 && mn in 0..59) {
                val h24 = (h % 12) + if (m12.groupValues[3].equals("PM", ignoreCase = true)) 12 else 0
                minutes = h24 * 60 + mn
            }
        } else {
            val m24 = TIME_24_REGEX.matchEntire(timeClean)
            if (m24 != null) {
                val h = m24.groupValues[1].toIntOrNull()
                val mn = m24.groupValues[2].toIntOrNull()
                if (h != null && mn != null && h in 0..23 && mn in 0..59) {
                    minutes = h * 60 + mn
                }
            }
        }
        return Triple(dateKey, minutes, rec.showKey)
    }

    private fun sortShowsChronologically(shows: Collection<ShowTimelineRecord>): List<ShowTimelineRecord> =
        shows.sortedWith(compareBy({ showChronoSortKey(it).first }, { showChronoSortKey(it).second }, { showChronoSortKey(it).third }))

    private fun mergeFrames(existing: List<TimelineFrame>, incoming: TimelineFrame): List<TimelineFrame> {
        val byTs = LinkedHashMap<Long, TimelineFrame>()
        for (fr in existing) {
            byTs[fr.capturedAtMs] = fr
        }
        byTs[incoming.capturedAtMs] = incoming
        val sorted = byTs.values.sortedBy { it.capturedAtMs }
        return if (sorted.size > MAX_FRAMES_PER_SHOW) sorted.takeLast(MAX_FRAMES_PER_SHOW) else sorted
    }

    private fun mergeEvents(
        existing: List<TimelineEventEntry>,
        incoming: List<TimelineEventEntry>
    ): List<TimelineEventEntry> {
        val dedup = LinkedHashMap<String, TimelineEventEntry>()
        for (ev in incoming + existing) {
            val key = "${ev.timestampMs}|${ev.eventType}|${ev.seatIds.joinToString(",")}"
            if (!dedup.containsKey(key)) {
                dedup[key] = ev
            }
        }
        val sorted = dedup.values.sortedByDescending { it.timestampMs }
        return if (sorted.size > MAX_EVENTS_PER_SHOW) sorted.take(MAX_EVENTS_PER_SHOW) else sorted
    }

    private fun trimShowsLocked(
        shows: MutableMap<String, ShowTimelineRecord>,
        nowMs: Long = System.currentTimeMillis()
    ) {
        val todayIst = Instant.ofEpochMilli(nowMs).atZone(IST_ZONE).toLocalDate()
        val it = shows.entries.iterator()
        while (it.hasNext()) {
            val rec = it.next().value
            val m = ISO_DATE_REGEX.matchEntire(rec.showDate.trim())
            val expired = if (m != null) {
                try {
                    val showDay = java.time.LocalDate.of(
                        m.groupValues[1].toInt(),
                        m.groupValues[2].toInt(),
                        m.groupValues[3].toInt()
                    )
                    java.time.temporal.ChronoUnit.DAYS.between(showDay, todayIst) > SHOW_RETENTION_DAYS
                } catch (_: Exception) {
                    (nowMs - rec.lastUpdatedMs) > UNPARSEABLE_SHOW_RETENTION_MS
                }
            } else {
                (nowMs - rec.lastUpdatedMs) > UNPARSEABLE_SHOW_RETENTION_MS
            }
            if (expired) {
                it.remove()
            }
        }
    }

    private fun trimCooldownsLocked(
        cooldowns: MutableMap<String, Long>,
        nowMs: Long = System.currentTimeMillis()
    ) {
        val it = cooldowns.entries.iterator()
        while (it.hasNext()) {
            val ts = it.next().value
            if ((nowMs - ts) > COOLDOWN_RETENTION_MS) {
                it.remove()
            }
        }
    }

    private fun getOrLoadCachedLocked(file: File): CachedStore {
        val key = file.absolutePath
        val exists = file.exists()
        val lastMod = if (exists) file.lastModified() else 0L
        val length = if (exists) file.length() else 0L
        val existing = snapshotCache[key]
        if (existing != null &&
            existing.fileExists == exists &&
            existing.lastModifiedMs == lastMod &&
            existing.lengthBytes == length
        ) {
            return existing
        }
        val loaded = loadSnapshotLocked(file)
        val sorted = Collections.unmodifiableList(sortShowsChronologically(loaded.shows.values))
        val entry = CachedStore(
            snapshot = loaded,
            sortedShows = sorted,
            fileExists = exists,
            lastModifiedMs = lastMod,
            lengthBytes = length
        )
        snapshotCache[key] = entry
        return entry
    }

    private fun putCachedLocked(
        file: File,
        snapshot: StoreSnapshot,
        sortedShows: List<ShowTimelineRecord>
    ) {
        val exists = file.exists()
        val lastMod = if (exists) file.lastModified() else 0L
        val length = if (exists) file.length() else 0L
        snapshotCache[file.absolutePath] = CachedStore(
            snapshot = snapshot,
            sortedShows = sortedShows,
            fileExists = exists,
            lastModifiedMs = lastMod,
            lengthBytes = length
        )
    }

    private fun loadSnapshotLocked(file: File): StoreSnapshot {
        val showsMap = LinkedHashMap<String, ShowTimelineRecord>()
        val cooldownsMap = LinkedHashMap<String, Long>()
        if (!file.exists()) {
            return StoreSnapshot(
                Collections.unmodifiableMap(showsMap),
                Collections.unmodifiableMap(cooldownsMap)
            )
        }
        return try {
            val root = JSONObject(file.readText(Charsets.UTF_8))
            val showsArr = root.optJSONArray("shows")
            if (showsArr != null) {
                for (i in 0 until showsArr.length()) {
                    val rec = decodeShow(showsArr.optJSONObject(i) ?: continue) ?: continue
                    showsMap[rec.showKey] = rec
                }
            }
            val cdObj = root.optJSONObject("cooldowns")
            if (cdObj != null) {
                val keys = cdObj.keys()
                while (keys.hasNext()) {
                    val k = keys.next()
                    val v = cdObj.optLong(k, 0L)
                    if (v > 0L) cooldownsMap[k] = v
                }
            }
            trimShowsLocked(showsMap)
            trimCooldownsLocked(cooldownsMap)
            StoreSnapshot(
                Collections.unmodifiableMap(showsMap),
                Collections.unmodifiableMap(cooldownsMap)
            )
        } catch (_: JSONException) {
            StoreSnapshot(
                Collections.unmodifiableMap(showsMap),
                Collections.unmodifiableMap(cooldownsMap)
            )
        } catch (_: Exception) {
            StoreSnapshot(
                Collections.unmodifiableMap(showsMap),
                Collections.unmodifiableMap(cooldownsMap)
            )
        }
    }

    private fun saveSnapshotLocked(file: File, snap: StoreSnapshot) {
        val root = JSONObject()
        val showsArr = JSONArray()
        for (rec in sortShowsChronologically(snap.shows.values)) {
            showsArr.put(encodeShow(rec))
        }
        root.put("shows", showsArr)
        val cdObj = JSONObject()
        for ((k, v) in snap.primeAlertCooldowns) {
            cdObj.put(k, v)
        }
        root.put("cooldowns", cdObj)

        file.parentFile?.mkdirs()
        val tmp = File(file.parentFile ?: File("."), "${file.name}.tmp")
        tmp.writeText(root.toString(), Charsets.UTF_8)
        if (!tmp.renameTo(file)) {
            file.writeText(root.toString(), Charsets.UTF_8)
            tmp.delete()
        }
    }

    private fun encodeShow(rec: ShowTimelineRecord): JSONObject {
        val obj = JSONObject()
            .put("show_key", rec.showKey)
            .put("theatre_name", rec.theatreName)
            .put("movie_name", rec.movieName)
            .put("format_label", rec.formatLabel)
            .put("show_date", rec.showDate)
            .put("show_time", rec.showTime)
            .put("last_updated_ms", rec.lastUpdatedMs)
            .put("last_stored_ms", rec.lastStoredMs)

        val anObj = JSONObject()
            .put("book_score", rec.analytics.bookScore)
            .put("verdict", rec.analytics.verdict)
        if (rec.analytics.t50Ms != null) anObj.put("t50_ms", rec.analytics.t50Ms) else anObj.put("t50_ms", JSONObject.NULL)
        if (rec.analytics.t90Ms != null) anObj.put("t90_ms", rec.analytics.t90Ms) else anObj.put("t90_ms", JSONObject.NULL)
        obj.put("analytics", anObj)

        val framesArr = JSONArray()
        for (fr in rec.frames) {
            val fo = JSONObject()
                .put("ts", fr.capturedAtMs)
                .put("open", fr.openCount)
                .put("booked", fr.bookedCount)
                .put("blocked", fr.blockedCount)
                .put("d_open", fr.deltaOpen)
                .put("d_booked", fr.deltaBooked)
                .put("dot", fr.dotEventType)
                .put("dot_label", fr.dotLabel)
                .put("seats", JSONArray(fr.seatIds))
                .put("occ", fr.occupancyB64)
            val prObj = JSONObject()
            for ((rl, stat) in fr.primeRows) {
                prObj.put(
                    rl,
                    JSONObject()
                        .put("open", stat.open)
                        .put("total", stat.total)
                        .put("max_run", stat.maxRun)
                )
            }
            fo.put("prime", prObj)
            val rcArr = JSONArray()
            for (rc in fr.rowCounts) {
                rcArr.put(JSONObject().put("r", rc.row).put("o", rc.open).put("b", rc.booked).put("x", rc.blocked))
            }
            fo.put("rows", rcArr)
            val lrArr = JSONArray()
            for (lr in fr.layoutRows) {
                lrArr.put(JSONObject().put("r", lr.row).put("n", lr.count))
            }
            fo.put("layout_rows", lrArr)
            framesArr.put(fo)
        }
        obj.put("frames", framesArr)

        val eventsArr = JSONArray()
        for (ev in rec.events) {
            eventsArr.put(
                JSONObject()
                    .put("e", ev.eventType)
                    .put("seats", JSONArray(ev.seatIds))
                    .put("d_open", ev.deltaOpen)
                    .put("d_booked", ev.deltaBooked)
                    .put("ts", ev.timestampMs)
            )
        }
        obj.put("events", eventsArr)
        return obj
    }

    private fun decodeShow(obj: JSONObject): ShowTimelineRecord? {
        val showKey = obj.optNonNullStr("show_key").trim()
        if (showKey.isEmpty()) return null
        val anObj = obj.optJSONObject("analytics")
        val analytics = if (anObj != null) {
            TimelineAnalytics(
                t50Ms = anObj.optNullableLong("t50_ms"),
                t90Ms = anObj.optNullableLong("t90_ms"),
                bookScore = anObj.optDouble("book_score", 0.0).let { if (it.isNaN()) 0.0 else it.coerceIn(0.0, 100.0) },
                verdict = anObj.optNonNullStr("verdict")
            )
        } else {
            TimelineAnalytics(null, null, 0.0, "")
        }

        val frames = mutableListOf<TimelineFrame>()
        val framesArr = obj.optJSONArray("frames")
        if (framesArr != null) {
            for (i in 0 until framesArr.length()) {
                val fo = framesArr.optJSONObject(i) ?: continue
                val seats = mutableListOf<String>()
                val sa = fo.optJSONArray("seats")
                if (sa != null) {
                    for (j in 0 until sa.length()) {
                        val s = sa.optString(j, "")
                        if (s.isNotEmpty()) seats.add(s)
                    }
                }
                val primeMap = linkedMapOf<String, PrimeRowStat>()
                val prObj = fo.optJSONObject("prime")
                if (prObj != null) {
                    for (rl in PRIME_ROWS) {
                        val so = prObj.optJSONObject(rl) ?: continue
                        primeMap[rl] = PrimeRowStat(rl, so.optInt("open", 0), so.optInt("total", 0), so.optInt("max_run", 0))
                    }
                }
                val rcList = mutableListOf<RowCountStat>()
                val rca = fo.optJSONArray("rows")
                if (rca != null) {
                    for (j in 0 until rca.length()) {
                        val rco = rca.optJSONObject(j) ?: continue
                        val r = rco.optNonNullStr("r")
                        if (r.isNotEmpty()) rcList.add(RowCountStat(r, rco.optInt("o", 0), rco.optInt("b", 0), rco.optInt("x", 0)))
                    }
                }
                val lrList = mutableListOf<LayoutRowInfo>()
                val lra = fo.optJSONArray("layout_rows")
                if (lra != null) {
                    for (j in 0 until lra.length()) {
                        val lro = lra.optJSONObject(j) ?: continue
                        val r = lro.optNonNullStr("r")
                        val n = lro.optInt("n", 0)
                        if (r.isNotEmpty() && n > 0) lrList.add(LayoutRowInfo(r, n))
                    }
                }
                frames.add(
                    TimelineFrame(
                        capturedAtMs = fo.optLong("ts", 0L),
                        openCount = fo.optInt("open", 0),
                        bookedCount = fo.optInt("booked", 0),
                        blockedCount = fo.optInt("blocked", 0),
                        deltaOpen = fo.optInt("d_open", 0),
                        deltaBooked = fo.optInt("d_booked", 0),
                        dotEventType = fo.optNonNullStr("dot"),
                        dotLabel = fo.optNonNullStr("dot_label"),
                        seatIds = seats,
                        primeRows = primeMap,
                        rowCounts = rcList,
                        occupancyB64 = fo.optNonNullStr("occ"),
                        layoutRows = lrList
                    )
                )
            }
        }

        val events = mutableListOf<TimelineEventEntry>()
        val eventsArr = obj.optJSONArray("events")
        if (eventsArr != null) {
            for (i in 0 until eventsArr.length()) {
                val eo = eventsArr.optJSONObject(i) ?: continue
                val seats = mutableListOf<String>()
                val sa = eo.optJSONArray("seats")
                if (sa != null) {
                    for (j in 0 until sa.length()) {
                        val s = sa.optString(j, "")
                        if (s.isNotEmpty()) seats.add(s)
                    }
                }
                val et = eo.optNonNullStr("e")
                if (et.isNotEmpty()) {
                    events.add(
                        TimelineEventEntry(
                            eventType = et,
                            seatIds = seats,
                            deltaOpen = eo.optInt("d_open", 0),
                            deltaBooked = eo.optInt("d_booked", 0),
                            timestampMs = eo.optLong("ts", 0L)
                        )
                    )
                }
            }
        }

        return ShowTimelineRecord(
            showKey = showKey,
            theatreName = obj.optNonNullStr("theatre_name").ifBlank { "PVR Palazzo" },
            movieName = obj.optNonNullStr("movie_name").ifBlank { "Show" },
            formatLabel = obj.optNonNullStr("format_label").ifBlank { "IMAX 2D" },
            showDate = obj.optNonNullStr("show_date"),
            showTime = obj.optNonNullStr("show_time"),
            lastUpdatedMs = obj.optLong("last_updated_ms", 0L),
            lastStoredMs = obj.optLong("last_stored_ms", 0L),
            analytics = analytics,
            frames = frames,
            events = events
        )
    }
}

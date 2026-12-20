package com.ticketreservation.sunlightalarm

import android.content.Context
import org.json.JSONArray
import org.json.JSONException
import org.json.JSONObject
import java.io.File
import java.text.SimpleDateFormat
import java.util.Base64
import java.util.Date
import java.util.Locale
import java.util.TimeZone

/**
 * Bounded local store for PC -> Phone E2E-encrypted `SEAT_TIMELINE_UPDATE` telemetry.
 *
 * Keeps at most [MAX_SHOWS] Palazzo shows, [MAX_FRAMES_PER_SHOW] keyframes per show,
 * and [MAX_EVENTS_PER_SHOW] events per show in app-private storage (`filesDir`).
 */
object SeatTimelineStore {

    const val MESSAGE_TYPE_UPDATE = "SEAT_TIMELINE_UPDATE"
    const val ACTION_TIMELINE_UPDATED = "com.ticketreservation.sunlightalarm.TIMELINE_UPDATED"
    const val STORE_FILENAME = "seat_timeline_store.json"

    const val MAX_SHOWS = 8
    const val MAX_FRAMES_PER_SHOW = 80
    const val MAX_EVENTS_PER_SHOW = 60
    const val MAX_COOLDOWN_ENTRIES = 16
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
    private val storeLock = Any()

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
        val shows: MutableMap<String, ShowTimelineRecord>,
        val primeAlertCooldowns: MutableMap<String, Long>
    )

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
        val fmt = SimpleDateFormat("yyyy-MM-dd HH:mm:ss 'IST'", Locale.US).apply {
            timeZone = TimeZone.getTimeZone("Asia/Kolkata")
        }
        return fmt.format(Date(epochMs))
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

        val frameEvent = eventsList.firstOrNull { it.timestampMs == capturedAtMs }
        val dotEventType = frameEvent?.eventType.orEmpty()
        val dotLabel = dotLabelForEvent(dotEventType)
        val primeReopened = if (frameEvent != null && frameEvent.eventType == "PRIME_ROW_OPENED") {
            frameEvent.seatIds.filter { extractRowPrefix(it) in ALERT_PRIME_ROWS }.distinct()
        } else {
            emptyList()
        }

        val frame = TimelineFrame(
            capturedAtMs = capturedAtMs,
            openCount = openCount,
            bookedCount = bookedCount,
            blockedCount = blockedCount,
            deltaOpen = frameEvent?.deltaOpen ?: 0,
            deltaBooked = frameEvent?.deltaBooked ?: 0,
            dotEventType = dotEventType,
            dotLabel = dotLabel,
            seatIds = frameEvent?.seatIds ?: emptyList(),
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
        val showTitle = "${parsed.movieName} (${parsed.showDate} ${parsed.showTime})".trim()

        synchronized(storeLock) {
            val snap = loadSnapshotLocked(file)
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
            snap.shows[parsed.showKey] = updatedRecord
            trimShowsLocked(snap.shows)

            var postSilentNotif = false
            if (parsed.primeReopenedSeats.isNotEmpty()) {
                val lastNotifMs = snap.primeAlertCooldowns[parsed.showKey] ?: 0L
                if (lastNotifMs <= 0L || (nowMs - lastNotifMs) >= PRIME_ALERT_COOLDOWN_MS) {
                    postSilentNotif = true
                    snap.primeAlertCooldowns[parsed.showKey] = nowMs
                    trimCooldownsLocked(snap.primeAlertCooldowns)
                }
            }

            saveSnapshotLocked(file, snap)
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
        loadSnapshotLocked(file).shows.values.sortedByDescending { it.lastUpdatedMs }
    }

    fun getShow(context: Context, showKey: String): ShowTimelineRecord? = synchronized(storeLock) {
        loadSnapshotLocked(storeFile(context)).shows[showKey]
    }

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

    private fun trimShowsLocked(shows: MutableMap<String, ShowTimelineRecord>) {
        while (shows.size > MAX_SHOWS) {
            val oldestKey = shows.values.minByOrNull { it.lastUpdatedMs }?.showKey ?: break
            shows.remove(oldestKey)
        }
    }

    private fun trimCooldownsLocked(cooldowns: MutableMap<String, Long>) {
        while (cooldowns.size > MAX_COOLDOWN_ENTRIES) {
            val oldestKey = cooldowns.entries.minByOrNull { it.value }?.key ?: break
            cooldowns.remove(oldestKey)
        }
    }

    private fun loadSnapshotLocked(file: File): StoreSnapshot {
        val showsMap = LinkedHashMap<String, ShowTimelineRecord>()
        val cooldownsMap = LinkedHashMap<String, Long>()
        if (!file.exists()) {
            return StoreSnapshot(showsMap, cooldownsMap)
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
            StoreSnapshot(showsMap, cooldownsMap)
        } catch (_: JSONException) {
            StoreSnapshot(showsMap, cooldownsMap)
        } catch (_: Exception) {
            StoreSnapshot(showsMap, cooldownsMap)
        }
    }

    private fun saveSnapshotLocked(file: File, snap: StoreSnapshot) {
        val root = JSONObject()
        val showsArr = JSONArray()
        for (rec in snap.shows.values.sortedByDescending { it.lastUpdatedMs }) {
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

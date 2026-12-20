package com.ticketreservation.sunlightalarm

import android.content.SharedPreferences
import org.json.JSONArray
import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertThrows
import org.junit.Assert.assertTrue
import org.junit.Test
import java.io.File
import java.util.Base64

class SeatTimelineStoreTest {

    private class FakeSharedPreferences : SharedPreferences {
        private val data = LinkedHashMap<String, Any?>()
        override fun getAll(): MutableMap<String, *> = LinkedHashMap(data)
        override fun getString(key: String?, defValue: String?): String? = (data[key] as? String) ?: defValue
        @Suppress("UNCHECKED_CAST")
        override fun getStringSet(key: String?, defValues: MutableSet<String>?): MutableSet<String>? =
            (data[key] as? MutableSet<String>)?.let { LinkedHashSet(it) } ?: defValues
        override fun getInt(key: String?, defValue: Int): Int = (data[key] as? Int) ?: defValue
        override fun getLong(key: String?, defValue: Long): Long = (data[key] as? Long) ?: defValue
        override fun getFloat(key: String?, defValue: Float): Float = (data[key] as? Float) ?: defValue
        override fun getBoolean(key: String?, defValue: Boolean): Boolean = (data[key] as? Boolean) ?: defValue
        override fun contains(key: String?): Boolean = data.containsKey(key)
        override fun registerOnSharedPreferenceChangeListener(listener: SharedPreferences.OnSharedPreferenceChangeListener?) = Unit
        override fun unregisterOnSharedPreferenceChangeListener(listener: SharedPreferences.OnSharedPreferenceChangeListener?) = Unit
        override fun edit(): SharedPreferences.Editor = object : SharedPreferences.Editor {
            private val pending = LinkedHashMap<String, Any?>()
            private val removals = LinkedHashSet<String>()
            private var clearAll = false
            override fun putString(key: String?, value: String?) = apply { if (key != null) { removals.remove(key); pending[key] = value } }
            override fun putStringSet(key: String?, values: MutableSet<String>?) = apply { if (key != null) { removals.remove(key); pending[key] = values?.let { LinkedHashSet(it) } } }
            override fun putInt(key: String?, value: Int) = apply { if (key != null) { removals.remove(key); pending[key] = value } }
            override fun putLong(key: String?, value: Long) = apply { if (key != null) { removals.remove(key); pending[key] = value } }
            override fun putFloat(key: String?, value: Float) = apply { if (key != null) { removals.remove(key); pending[key] = value } }
            override fun putBoolean(key: String?, value: Boolean) = apply { if (key != null) { removals.remove(key); pending[key] = value } }
            override fun remove(key: String?) = apply { if (key != null) { pending.remove(key); removals.add(key) } }
            override fun clear() = apply { clearAll = true; pending.clear(); removals.clear() }
            override fun commit(): Boolean { apply(); return true }
            override fun apply() {
                if (clearAll) data.clear()
                removals.forEach { data.remove(it) }
                for ((k, v) in pending) {
                    if (v == null) data.remove(k) else data[k] = v
                }
            }
        }
    }

    private fun packOccupancy(states: IntArray): String {
        val out = ByteArray((states.size + 3) / 4)
        for (i in states.indices) {
            out[i shr 2] = (out[i shr 2].toInt() or ((states[i] and 0x03) shl ((i and 3) * 2))).toByte()
        }
        return Base64.getEncoder().encodeToString(out)
    }

    private fun makeTimelineJson(
        showKey: String = "dune-part-three|pvr-palazzo|2026-12-20|19:45|IMAX 2D",
        movieName: String = "Dune: Part Three",
        showDate: String = "2026-12-20",
        showTime: String = "07:45 PM",
        capturedAtMs: Long = 1_797_300_000_000L,
        eventType: String = "PRIME_ROW_OPENED",
        seatIds: List<String> = listOf("H12", "H13"),
        includeGrid: Boolean = true
    ): JSONObject {
        val obj = JSONObject()
            .put("type", "SEAT_TIMELINE_UPDATE")
            .put("show_key", showKey)
            .put("theatre_name", "PVR Palazzo, Nexus Vijaya Mall")
            .put("movie_name", movieName)
            .put("format_label", "IMAX 2D")
            .put("show_date", showDate)
            .put("show_time", showTime)
            .put("captured_at_ms", capturedAtMs)
            .put("open_count", 2)
            .put("booked_count", 4)
            .put("blocked_count", 0)
            .put(
                "prime_rows",
                JSONObject()
                    .put("H", JSONObject().put("open", 2).put("total", 3).put("max_run", 2))
                    .put("F", JSONObject().put("open", 0).put("total", 3).put("max_run", 0))
            )
            .put(
                "events",
                JSONArray().put(
                    JSONObject()
                        .put("event_type", eventType)
                        .put("seat_ids", JSONArray(seatIds))
                        .put("delta_open", 2)
                        .put("delta_booked", 0)
                        .put("ts", capturedAtMs)
                )
            )
            .put(
                "analytics",
                JSONObject()
                    .put("t50_ms", 900_000L)
                    .put("t90_ms", JSONObject.NULL)
                    .put("book_score", 72.5)
                    .put("verdict", "Strong H row reopening.")
            )
        if (includeGrid) {
            obj.put("occupancy_b64", packOccupancy(intArrayOf(1, 1, 1, 0, 0, 1)))
            obj.put(
                "layout_rows",
                JSONArray()
                    .put(JSONObject().put("r", "F").put("n", 3))
                    .put(JSONObject().put("r", "H").put("n", 3))
            )
        } else {
            obj.put(
                "row_counts",
                JSONArray()
                    .put(JSONObject().put("r", "F").put("open", 0).put("booked", 3).put("blocked", 0))
                    .put(JSONObject().put("r", "H").put("open", 2).put("booked", 1).put("blocked", 0))
            )
        }
        return obj
    }

    @Test
    fun parsesOccupancyB64AndRowFallbackAndEnforcesPrimeCooldown() {
        val tempFile = File.createTempFile("seat_timeline_parse_", ".json")
        tempFile.deleteOnExit()
        try {
            val t0 = 1_797_300_000_000L
            val parsedGrid = SeatTimelineStore.parseUpdate(makeTimelineJson(capturedAtMs = t0, includeGrid = true))
            assertNotNull(parsedGrid)
            val rowsFromGrid = SeatTimelineStore.deriveRowCounts(parsedGrid!!.frame)
            assertEquals(2, rowsFromGrid.size)
            assertEquals("F", rowsFromGrid[0].row)
            assertEquals(0, rowsFromGrid[0].open)
            assertEquals(3, rowsFromGrid[0].booked)
            assertEquals("H", rowsFromGrid[1].row)
            assertEquals(2, rowsFromGrid[1].open)
            assertEquals(1, rowsFromGrid[1].booked)
            assertEquals(900_000L, parsedGrid.analytics.t50Ms)
            assertNull(parsedGrid.analytics.t90Ms)
            assertEquals(72.5, parsedGrid.analytics.bookScore, 0.01)
            assertEquals(listOf("H12", "H13"), parsedGrid.primeReopenedSeats)

            // Fallback rows-only payload works cleanly without occupancy_b64.
            val parsedRowsOnly = SeatTimelineStore.parseUpdate(makeTimelineJson(capturedAtMs = t0 + 60_000L, includeGrid = false))
            assertNotNull(parsedRowsOnly)
            assertEquals("", parsedRowsOnly!!.frame.occupancyB64)
            assertEquals(2, SeatTimelineStore.deriveRowCounts(parsedRowsOnly.frame).size)

            // First PRIME_ROW_OPENED triggers silent notification; second within 30m is suppressed.
            val out1 = SeatTimelineStore.ingestIntoFile(tempFile, makeTimelineJson(capturedAtMs = t0), nowMs = t0)
            assertTrue(out1.accepted)
            assertTrue(out1.shouldPostSilentPrimeNotif)

            val out2 = SeatTimelineStore.ingestIntoFile(
                tempFile,
                makeTimelineJson(capturedAtMs = t0 + 600_000L),
                nowMs = t0 + 600_000L
            )
            assertTrue(out2.accepted)
            assertFalse(out2.shouldPostSilentPrimeNotif)

            val out3 = SeatTimelineStore.ingestIntoFile(
                tempFile,
                makeTimelineJson(capturedAtMs = t0 + SeatTimelineStore.PRIME_ALERT_COOLDOWN_MS),
                nowMs = t0 + SeatTimelineStore.PRIME_ALERT_COOLDOWN_MS
            )
            assertTrue(out3.accepted)
            assertTrue(out3.shouldPostSilentPrimeNotif)
        } finally {
            tempFile.delete()
        }
    }

    @Test
    fun enforcesBoundedRingBufferLimitsForShowsFramesAndEvents() {
        val tempFile = File.createTempFile("seat_timeline_ring_", ".json")
        tempFile.deleteOnExit()
        try {
            val base = 1_797_300_000_000L
            // Insert 32 active shows -> ALL 32 retained (no hard count cap).
            val totalShows = 32
            for (i in 0 until totalShows) {
                SeatTimelineStore.ingestIntoFile(
                    tempFile,
                    makeTimelineJson(showKey = "show-$i", showDate = "2026-12-20", capturedAtMs = base + i * 1000L),
                    nowMs = base + i * 1000L
                )
            }
            val showsAfterAll = SeatTimelineStore.listShowsFromFile(tempFile)
            assertEquals(totalShows, showsAfterAll.size)
            assertEquals("show-0", showsAfterAll.first().showKey)

            // Verify chronological ordering by showDate + parsed 24h showTime (never jumbled by lastUpdatedMs).
            val chronoFile = File.createTempFile("seat_timeline_chrono_", ".json")
            chronoFile.deleteOnExit()
            try {
                val entries = listOf(
                    Triple("k-21-late", "2026-12-21", "11:00 PM"),
                    Triple("k-20-eve", "2026-12-20", "07:45 PM"),
                    Triple("k-21-am", "2026-12-21", "09:40 AM"),
                    Triple("k-20-pm", "2026-12-20", "01:05 PM"),
                    Triple("k-20-aft", "2026-12-20", "04:30 PM")
                )
                entries.forEachIndexed { idx, (k, d, t) ->
                    SeatTimelineStore.ingestIntoFile(
                        chronoFile,
                        makeTimelineJson(showKey = k, showDate = d, showTime = t, capturedAtMs = base + idx * 1000L),
                        nowMs = base + idx * 1000L
                    )
                }
                assertEquals(
                    listOf("k-20-pm", "k-20-aft", "k-20-eve", "k-21-am", "k-21-late"),
                    SeatTimelineStore.listShowsFromFile(chronoFile).map { it.showKey }
                )
            } finally {
                chronoFile.delete()
            }

            // Insert a stale show whose showDate is > 14 days before nowMs -> pruned on ingest.
            SeatTimelineStore.ingestIntoFile(
                tempFile,
                makeTimelineJson(showKey = "stale-show", showDate = "2026-11-30", capturedAtMs = base + 50_000L),
                nowMs = base + 50_000L
            )
            val showsAfterPrune = SeatTimelineStore.listShowsFromFile(tempFile)
            assertEquals(totalShows, showsAfterPrune.size)
            assertFalse(showsAfterPrune.any { it.showKey == "stale-show" })

            // Verify show chip label & short timestamp formatting (no year, 12-hour AM/PM).
            assertEquals("23 Dec", SeatTimelineStore.formatShortShowDate("2026-12-23"))
            assertEquals("7:45 PM", SeatTimelineStore.formatShortShowTime("19:45"))
            assertEquals("7:45 PM", SeatTimelineStore.formatShortShowTime("07:45 PM"))
            assertEquals("23 Dec • 7:45 PM", SeatTimelineStore.formatShowChipLabel("2026-12-23", "19:45"))
            val dec20_1730IstMs = java.time.ZonedDateTime.of(
                2026, 12, 20, 17, 30, 0, 0, java.time.ZoneId.of("Asia/Kolkata")
            ).toInstant().toEpochMilli()
            assertEquals("20 Dec, 5:30 PM", SeatTimelineStore.formatIstTimestamp(dec20_1730IstMs))

            // Insert 95 frames + distinct events on show-9 -> cap at 80 frames / 60 events.
            for (f in 1..95) {
                val ts = base + 100_000L + f * 60_000L
                SeatTimelineStore.ingestIntoFile(
                    tempFile,
                    makeTimelineJson(
                        showKey = "show-9",
                        capturedAtMs = ts,
                        eventType = "HOLD_RELEASED",
                        seatIds = listOf("A$f")
                    ),
                    nowMs = ts
                )
            }
            val show9 = SeatTimelineStore.listShowsFromFile(tempFile).first { it.showKey == "show-9" }
            assertEquals(SeatTimelineStore.MAX_FRAMES_PER_SHOW, show9.frames.size)
            assertEquals(SeatTimelineStore.MAX_EVENTS_PER_SHOW, show9.events.size)
            assertEquals(base + 100_000L + 95 * 60_000L, show9.frames.last().capturedAtMs)
            assertEquals(base + 100_000L + 95 * 60_000L, show9.events.first().timestampMs)
        } finally {
            tempFile.delete()
        }
    }

    @Test
    fun syncWindowThrottlingMatchesAggressiveBalancedAndBatterySaver() {
        val sp = FakeSharedPreferences()
        assertEquals(AlarmPreferences.RelaySyncWindow.AGGRESSIVE, AlarmPreferences.getRelaySyncWindow(sp))
        AlarmPreferences.setRelaySyncWindow(sp, AlarmPreferences.RelaySyncWindow.BATTERY_SAVER)
        assertEquals(AlarmPreferences.RelaySyncWindow.BATTERY_SAVER, AlarmPreferences.getRelaySyncWindow(sp))

        val tempFile = File.createTempFile("seat_timeline_throttle_", ".json")
        tempFile.deleteOnExit()
        try {
            val t0 = 1_797_300_000_000L
            // First frame always accepted even in BATTERY_SAVER.
            val first = SeatTimelineStore.ingestIntoFile(
                tempFile,
                makeTimelineJson(showKey = "s1", capturedAtMs = t0),
                syncWindow = AlarmPreferences.RelaySyncWindow.BATTERY_SAVER,
                nowMs = t0
            )
            assertTrue(first.accepted)

            // Aggressive accepts immediately (even 10s later).
            val agg = SeatTimelineStore.ingestIntoFile(
                tempFile,
                makeTimelineJson(showKey = "s1", capturedAtMs = t0 + 10_000L),
                syncWindow = AlarmPreferences.RelaySyncWindow.AGGRESSIVE,
                nowMs = t0 + 10_000L
            )
            assertTrue(agg.accepted)

            // Balanced throttles within 5m, accepts at 5m.
            val balBlocked = SeatTimelineStore.ingestIntoFile(
                tempFile,
                makeTimelineJson(showKey = "s1", capturedAtMs = t0 + 120_000L),
                syncWindow = AlarmPreferences.RelaySyncWindow.BALANCED,
                nowMs = t0 + 120_000L
            )
            assertFalse(balBlocked.accepted)
            assertTrue(balBlocked.throttled)

            val balOk = SeatTimelineStore.ingestIntoFile(
                tempFile,
                makeTimelineJson(showKey = "s1", capturedAtMs = t0 + 310_000L),
                syncWindow = AlarmPreferences.RelaySyncWindow.BALANCED,
                nowMs = t0 + 310_000L
            )
            assertTrue(balOk.accepted)

            // Battery Saver throttles within 15m, accepts at 15m.
            val savBlocked = SeatTimelineStore.ingestIntoFile(
                tempFile,
                makeTimelineJson(showKey = "s1", capturedAtMs = t0 + 910_000L),
                syncWindow = AlarmPreferences.RelaySyncWindow.BATTERY_SAVER,
                nowMs = t0 + 910_000L
            )
            assertFalse(savBlocked.accepted)
            assertTrue(savBlocked.throttled)

            val savOk = SeatTimelineStore.ingestIntoFile(
                tempFile,
                makeTimelineJson(showKey = "s1", capturedAtMs = t0 + 1_210_000L),
                syncWindow = AlarmPreferences.RelaySyncWindow.BATTERY_SAVER,
                nowMs = t0 + 1_210_000L
            )
            assertTrue(savOk.accepted)
        } finally {
            tempFile.delete()
        }
    }

    @Test
    fun timelineUpdateNeverTriggersAlarmMatchingEvenWithDuneKeyword() {
        val now = 1_797_300_000_000L
        val authKey = "dtk_0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
        val topic = "district-palazzo-dune3-chennai-alert"
        val timelineObj = makeTimelineJson(movieName = "Dune: Part Three LOCKED TEST CAPTCHA")
        val envelope = CryptoAuth.signEnvelope(
            payload = timelineObj,
            secret = authKey,
            nowMs = now,
            topic = topic,
            channel = "ntfy-alert"
        )
        val sseLine = JSONObject()
            .put("id", "tl-1")
            .put("event", "message")
            .put("topic", topic)
            .put("priority", 5)
            .put("title", "Encrypted Ticket Alert")
            .put("message", envelope)
            .toString()

        var capturedId: String? = null
        var capturedPayload: JSONObject? = null
        val alarmPayload = NtfyEventFilter.parseAndFilter(
            jsonLine = sseLine,
            remotePin = authKey,
            requireSignedAlerts = true,
            replayCache = NonceReplayCache(),
            nowMs = now + 1_000L,
            expectedTopic = topic,
            expectedChannel = "ntfy-alert",
            requireContextBinding = true,
            onTimelineUpdate = { id, obj ->
                capturedId = id
                capturedPayload = obj
            }
        )
        assertNull("SEAT_TIMELINE_UPDATE must NEVER fire alarm matching", alarmPayload)
        assertEquals("tl-1", capturedId)
        assertNotNull(capturedPayload)
        assertEquals("SEAT_TIMELINE_UPDATE", capturedPayload!!.optString("type"))

        // Unsigned plaintext SEAT_TIMELINE_UPDATE with "Dune" must ALSO never trigger alarm or callback.
        val plainLine = JSONObject()
            .put("id", "tl-plain")
            .put("event", "message")
            .put("topic", topic)
            .put("priority", 5)
            .put("title", "SEAT_TIMELINE_UPDATE")
            .put("message", timelineObj.toString())
            .toString()
        var plainCallbackFired = false
        val plainAlarm = NtfyEventFilter.parseAndFilter(
            jsonLine = plainLine,
            remotePin = "",
            requireSignedAlerts = false,
            replayCache = NonceReplayCache(),
            nowMs = now + 1_000L,
            onTimelineUpdate = { _, _ -> plainCallbackFired = true }
        )
        assertNull("Plaintext SEAT_TIMELINE_UPDATE must never trigger alarm", plainAlarm)
        assertFalse("Plaintext SEAT_TIMELINE_UPDATE must not be ingested", plainCallbackFired)
    }

    @Test
    fun aggregatesMultiEventFramesWithPriorityRankReadsExplicitPrimeReopensAndCachesImmutably() {
        SeatTimelineStore.clearCacheForTesting()
        val t0 = 1_797_300_000_000L // 2026-12-15 07:30:00 IST
        val formatted = SeatTimelineStore.formatIstTimestamp(t0)
        assertEquals("15 Dec, 7:30 AM", formatted)
        assertEquals("—", SeatTimelineStore.formatIstTimestamp(0L))

        val multiObj = makeTimelineJson(capturedAtMs = t0, includeGrid = false)
            .put("prime_reopened_seats", JSONArray(listOf("I4", "G1", "H12")))
            .put(
                "events",
                JSONArray()
                    .put(
                        JSONObject()
                            .put("event_type", "HEAVY_BOOKING")
                            .put("seat_ids", JSONArray(listOf("A1", "A2")))
                            .put("delta_open", 0)
                            .put("delta_booked", 2)
                            .put("ts", t0)
                    )
                    .put(
                        JSONObject()
                            .put("event_type", "PRIME_ROW_OPENED")
                            .put("seat_ids", JSONArray(listOf("H12", "F7")))
                            .put("delta_open", 2)
                            .put("delta_booked", 0)
                            .put("ts", t0)
                    )
                    .put(
                        JSONObject()
                            .put("event_type", "BLOCK_OPENED")
                            .put("seat_ids", JSONArray(listOf("B3")))
                            .put("delta_open", 1)
                            .put("delta_booked", 0)
                            .put("ts", t0)
                    )
            )
        val parsed = SeatTimelineStore.parseUpdate(multiObj)
        assertNotNull(parsed)
        // Priority rank matches Python: BLOCK_OPENED > PRIME_ROW_OPENED > CANCEL_REOPEN > HOLD_RELEASED > HEAVY_BOOKING
        assertEquals("BLOCK_OPENED", parsed!!.frame.dotEventType)
        assertEquals(3, parsed.frame.deltaOpen)
        assertEquals(2, parsed.frame.deltaBooked)
        assertEquals(listOf("A1", "A2", "H12", "F7", "B3"), parsed.frame.seatIds)
        // Explicit prime_reopened_seats filtered to H/F/I (G1 excluded) merged with PRIME_ROW_OPENED event seats
        assertEquals(listOf("I4", "H12", "F7"), parsed.primeReopenedSeats)

        // Trimmed payload with empty events array still surfaces prime_reopened_seats
        val trimmedObj = makeTimelineJson(capturedAtMs = t0 + 60_000L, includeGrid = false)
            .put("events", JSONArray())
            .put("prime_reopened_seats", JSONArray(listOf("F2", "E5")))
        val parsedTrimmed = SeatTimelineStore.parseUpdate(trimmedObj)
        assertNotNull(parsedTrimmed)
        assertEquals(listOf("F2"), parsedTrimmed!!.primeReopenedSeats)
        assertEquals("PRIME_ROW_OPENED", parsedTrimmed.frame.dotEventType)

        // In-memory immutable cache serves reads without losing consistency across ingest and file deletion
        val tempFile = File.createTempFile("seat_timeline_cache_", ".json")
        tempFile.deleteOnExit()
        try {
            SeatTimelineStore.ingestIntoFile(tempFile, multiObj, nowMs = t0)
            val firstList = SeatTimelineStore.listShowsFromFile(tempFile)
            val secondList = SeatTimelineStore.listShowsFromFile(tempFile)
            assertEquals(1, firstList.size)
            assertTrue("Cached immutable list instance should be reused", firstList === secondList)
            assertThrows(UnsupportedOperationException::class.java) {
                (firstList as MutableList<SeatTimelineStore.ShowTimelineRecord>).clear()
            }
            tempFile.delete()
            assertTrue(SeatTimelineStore.listShowsFromFile(tempFile).isEmpty())
        } finally {
            tempFile.delete()
            SeatTimelineStore.clearCacheForTesting()
        }
    }

    @Test
    fun isShowPastUsesIstGraceAndRetainsFourteenDaysAndHonorsExplicitEmptySuppression() {
        val ist = java.time.ZoneId.of("Asia/Kolkata")
        fun istMs(y: Int, mo: Int, d: Int, h: Int, mn: Int): Long =
            java.time.ZonedDateTime.of(y, mo, d, h, mn, 0, 0, ist).toInstant().toEpochMilli()

        val beforeStart = istMs(2026, 12, 20, 12, 50)
        val withinGrace = istMs(2026, 12, 20, 13, 34)
        val atGrace = istMs(2026, 12, 20, 13, 35)
        val afterGrace = istMs(2026, 12, 20, 14, 0)

        assertEquals(14L, SeatTimelineStore.SHOW_RETENTION_DAYS)
        assertFalse(SeatTimelineStore.isShowPast("2026-12-20", "13:05", beforeStart))
        assertFalse(SeatTimelineStore.isShowPast("2026-12-20", "1:05 PM", withinGrace))
        assertTrue(SeatTimelineStore.isShowPast("2026-12-20", "13:05", atGrace))
        assertTrue(SeatTimelineStore.isShowPast("2026-12-20", "01:05 PM", afterGrace))
        assertFalse(SeatTimelineStore.isShowPast("bad-date", "13:05", afterGrace))
        assertFalse(SeatTimelineStore.isShowPast("2026-12-20", "bad-time", afterGrace))

        // 14-day retention keeps a 10-day-old show and prunes a 15-day-old show.
        val tempFile = File.createTempFile("seat_timeline_ret14_", ".json")
        tempFile.deleteOnExit()
        try {
            val nowMs = istMs(2026, 12, 20, 10, 0)
            SeatTimelineStore.ingestIntoFile(
                tempFile,
                makeTimelineJson(showKey = "keep-10d", showDate = "2026-12-10", capturedAtMs = nowMs - 10_000L),
                nowMs = nowMs
            )
            SeatTimelineStore.ingestIntoFile(
                tempFile,
                makeTimelineJson(showKey = "prune-15d", showDate = "2026-12-05", capturedAtMs = nowMs - 5_000L),
                nowMs = nowMs
            )
            val keys = SeatTimelineStore.listShowsFromFile(tempFile).map { it.showKey }
            assertTrue(keys.contains("keep-10d"))
            assertFalse(keys.contains("prune-15d"))
        } finally {
            tempFile.delete()
            SeatTimelineStore.clearCacheForTesting()
        }

        // Explicit empty prime_reopened_seats: [] suppresses phone alert derivation even on PRIME_ROW_OPENED event.
        val suppressedObj = makeTimelineJson(capturedAtMs = beforeStart, includeGrid = false)
            .put("prime_reopened_seats", JSONArray())
        val parsedSuppressed = SeatTimelineStore.parseUpdate(suppressedObj)
        assertNotNull(parsedSuppressed)
        assertTrue(parsedSuppressed!!.primeReopenedSeats.isEmpty())
    }
}

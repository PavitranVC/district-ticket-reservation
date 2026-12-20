package com.ticketreservation.sunlightalarm

import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.graphics.Color
import android.graphics.drawable.GradientDrawable
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.text.SpannableStringBuilder
import android.text.Spanned
import android.text.style.ForegroundColorSpan
import android.util.Log
import android.view.View
import android.view.WindowManager
import android.widget.Button
import android.widget.LinearLayout
import android.widget.TextView
import androidx.appcompat.app.AppCompatActivity
import java.util.Locale
import java.util.concurrent.ExecutorService
import java.util.concurrent.Executors
import java.util.concurrent.RejectedExecutionException
import androidx.core.content.ContextCompat
import androidx.core.view.WindowCompat

class SeatTrendsActivity : AppCompatActivity() {

    companion object {
        private const val TAG = "SeatTrendsActivity"
        const val EXTRA_SHOW_KEY = "extra_show_key"
        private const val PLAY_INTERVAL_MS = 900L
        private const val MAX_RENDERED_EVENTS = 30
    }

    private lateinit var trendsSubtitle: TextView
    private lateinit var trendsEmptyCard: View
    private lateinit var trendsBody: View
    private lateinit var tabLiveShowsBtn: Button
    private lateinit var tabPastShowsBtn: Button
    private lateinit var showChipsContainer: LinearLayout
    private lateinit var frameTimestampText: TextView
    private lateinit var frameCounterText: TextView
    private lateinit var frameEventDetailText: TextView
    private lateinit var timelineScrubber: TimelineScrubberView
    private lateinit var btnPrevEvent: Button
    private lateinit var btnPlayPause: Button
    private lateinit var btnNextEvent: Button
    private lateinit var statOpenText: TextView
    private lateinit var statBookedText: TextView
    private lateinit var statBlockedText: TextView
    private lateinit var miniSeatMapView: MiniSeatMapView
    private lateinit var primeRowsSummaryText: TextView
    private lateinit var analyticsSummaryText: TextView
    private lateinit var verdictText: TextView
    private lateinit var recentEventsContainer: LinearLayout
    private lateinit var syncWindowHintText: TextView
    private lateinit var syncAggressiveBtn: Button
    private lateinit var syncBalancedBtn: Button
    private lateinit var syncBatteryBtn: Button

    private var shows: List<SeatTimelineStore.ShowTimelineRecord> = emptyList()
    private var liveShows: List<SeatTimelineStore.ShowTimelineRecord> = emptyList()
    private var pastShows: List<SeatTimelineStore.ShowTimelineRecord> = emptyList()
    private var showPastArchive: Boolean = false
    private var hasAutoSelectedTab: Boolean = false
    private var selectedShowKey: String = ""
    private var currentShow: SeatTimelineStore.ShowTimelineRecord? = null
    private var currentFrameIdx: Int = 0
    private var isPlaying: Boolean = false
    private var receiverRegistered: Boolean = false
    private var loadSeq: Long = 0L
    private val storeExecutor: ExecutorService = Executors.newSingleThreadExecutor { r ->
        Thread(r, "SeatTrendsLoader").apply { isDaemon = true }
    }

    private val playHandler = Handler(Looper.getMainLooper())
    private val playRunnable = object : Runnable {
        override fun run() {
            val frames = currentShow?.frames.orEmpty()
            if (!isPlaying || frames.size <= 1 || currentFrameIdx >= frames.lastIndex) {
                stopPlayback()
                return
            }
            setFrame(currentFrameIdx + 1)
            playHandler.postDelayed(this, PLAY_INTERVAL_MS)
        }
    }

    private val timelineReceiver = object : BroadcastReceiver() {
        override fun onReceive(context: Context?, intent: Intent?) {
            val incomingKey = intent?.getStringExtra(EXTRA_SHOW_KEY)
            if (selectedShowKey.isEmpty() && !incomingKey.isNullOrBlank()) {
                selectedShowKey = incomingKey
            }
            reloadData(preserveFrameIfPossible = true)
        }
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        WindowCompat.setDecorFitsSystemWindows(window, false)
        setContentView(R.layout.activity_seat_trends)
        WindowCompat.getInsetsController(window, window.decorView).apply {
            isAppearanceLightStatusBars = false
            isAppearanceLightNavigationBars = false
        }
        WindowInsetsHelper.applySystemAndCutoutPadding(findViewById(R.id.trendsContent), includeIme = false)

        selectedShowKey = intent?.getStringExtra(EXTRA_SHOW_KEY).orEmpty()

        trendsSubtitle = findViewById(R.id.trendsSubtitle)
        trendsEmptyCard = findViewById(R.id.trendsEmptyCard)
        trendsBody = findViewById(R.id.trendsBody)
        tabLiveShowsBtn = findViewById(R.id.tabLiveShowsBtn)
        tabPastShowsBtn = findViewById(R.id.tabPastShowsBtn)
        showChipsContainer = findViewById(R.id.showChipsContainer)
        frameTimestampText = findViewById(R.id.frameTimestampText)
        frameCounterText = findViewById(R.id.frameCounterText)
        frameEventDetailText = findViewById(R.id.frameEventDetailText)
        timelineScrubber = findViewById(R.id.timelineScrubber)
        btnPrevEvent = findViewById(R.id.btnPrevEvent)
        btnPlayPause = findViewById(R.id.btnPlayPause)
        btnNextEvent = findViewById(R.id.btnNextEvent)
        statOpenText = findViewById(R.id.statOpenText)
        statBookedText = findViewById(R.id.statBookedText)
        statBlockedText = findViewById(R.id.statBlockedText)
        miniSeatMapView = findViewById(R.id.miniSeatMapView)
        primeRowsSummaryText = findViewById(R.id.primeRowsSummaryText)
        analyticsSummaryText = findViewById(R.id.analyticsSummaryText)
        verdictText = findViewById(R.id.verdictText)
        recentEventsContainer = findViewById(R.id.recentEventsContainer)
        syncWindowHintText = findViewById(R.id.syncWindowHintText)
        syncAggressiveBtn = findViewById(R.id.syncAggressiveBtn)
        syncBalancedBtn = findViewById(R.id.syncBalancedBtn)
        syncBatteryBtn = findViewById(R.id.syncBatteryBtn)

        findViewById<Button>(R.id.trendsBackBtn).setOnClickListener { finish() }
        renderColorLegend(findViewById(R.id.trendsLegendText))

        timelineScrubber.onFrameSelectedListener = { idx, fromUser ->
            if (fromUser) stopPlayback()
            setFrame(idx)
        }
        btnPrevEvent.setOnClickListener { jumpEvent(-1) }
        btnNextEvent.setOnClickListener { jumpEvent(1) }
        btnPlayPause.setOnClickListener {
            if (isPlaying) stopPlayback() else startPlayback()
        }

        syncAggressiveBtn.setOnClickListener { updateSyncWindow(AlarmPreferences.RelaySyncWindow.AGGRESSIVE) }
        syncBalancedBtn.setOnClickListener { updateSyncWindow(AlarmPreferences.RelaySyncWindow.BALANCED) }
        syncBatteryBtn.setOnClickListener { updateSyncWindow(AlarmPreferences.RelaySyncWindow.BATTERY_SAVER) }

        tabLiveShowsBtn.setOnClickListener { switchArchiveTab(past = false) }
        tabPastShowsBtn.setOnClickListener { switchArchiveTab(past = true) }

        renderArchiveTabButtons()
        renderSyncWindowButtons()
        reloadData(preserveFrameIfPossible = false)
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        setIntent(intent)
        val newKey = intent.getStringExtra(EXTRA_SHOW_KEY).orEmpty()
        if (newKey.isNotEmpty()) {
            selectedShowKey = newKey
        }
        reloadData(preserveFrameIfPossible = false)
    }

    override fun onStart() {
        super.onStart()
        if (!receiverRegistered) {
            ContextCompat.registerReceiver(
                this,
                timelineReceiver,
                IntentFilter(SeatTimelineStore.ACTION_TIMELINE_UPDATED),
                ContextCompat.RECEIVER_NOT_EXPORTED
            )
            receiverRegistered = true
        }
        reloadData(preserveFrameIfPossible = true)
    }

    override fun onResume() {
        super.onResume()
        if (AlarmPreferences.isScreenPrivacyEnabled(this)) {
            window.addFlags(WindowManager.LayoutParams.FLAG_SECURE)
        } else {
            window.clearFlags(WindowManager.LayoutParams.FLAG_SECURE)
        }
        renderSyncWindowButtons()
    }

    override fun onPause() {
        stopPlayback()
        super.onPause()
    }

    override fun onStop() {
        stopPlayback()
        if (receiverRegistered) {
            try {
                unregisterReceiver(timelineReceiver)
            } catch (e: IllegalArgumentException) {
                Log.w(TAG, "timelineReceiver already unregistered", e)
            } finally {
                receiverRegistered = false
            }
        }
        super.onStop()
    }

    override fun onDestroy() {
        stopPlayback()
        timelineScrubber.onFrameSelectedListener = null
        storeExecutor.shutdownNow()
        super.onDestroy()
    }

    private fun switchArchiveTab(past: Boolean) {
        if (showPastArchive == past) return
        stopPlayback()
        showPastArchive = past
        hasAutoSelectedTab = true
        val targetList = if (showPastArchive) pastShows else liveShows
        if (targetList.none { it.showKey == selectedShowKey }) {
            selectedShowKey = targetList.firstOrNull()?.showKey.orEmpty()
        }
        renderArchiveTabButtons()
        reloadData(preserveFrameIfPossible = false)
    }

    private fun renderArchiveTabButtons() {
        val density = resources.displayMetrics.density
        tabLiveShowsBtn.text = "Live (${liveShows.size})"
        tabPastShowsBtn.text = "Past Archive (${pastShows.size})"
        val pairs = listOf(
            tabLiveShowsBtn to !showPastArchive,
            tabPastShowsBtn to showPastArchive
        )
        for ((btn, active) in pairs) {
            btn.background = GradientDrawable().apply {
                shape = GradientDrawable.RECTANGLE
                cornerRadius = 10f * density
                setColor(if (active) 0xFF0C4A6E.toInt() else 0xFF10141C.toInt())
                setStroke(
                    (1f * density).toInt().coerceAtLeast(1),
                    if (active) 0xFF38BDF8.toInt() else 0xFF2E384D.toInt()
                )
            }
            btn.setTextColor(if (active) Color.parseColor("#E0F2FE") else Color.parseColor("#94A3B8"))
        }
    }

    private fun updateSyncWindow(window: AlarmPreferences.RelaySyncWindow) {
        AlarmPreferences.setRelaySyncWindow(this, window)
        renderSyncWindowButtons()
    }

    private fun renderSyncWindowButtons() {
        val current = AlarmPreferences.getRelaySyncWindow(this)
        val pairs = listOf(
            syncAggressiveBtn to AlarmPreferences.RelaySyncWindow.AGGRESSIVE,
            syncBalancedBtn to AlarmPreferences.RelaySyncWindow.BALANCED,
            syncBatteryBtn to AlarmPreferences.RelaySyncWindow.BATTERY_SAVER
        )
        for ((btn, mode) in pairs) {
            val active = mode == current
            val bg = GradientDrawable().apply {
                shape = GradientDrawable.RECTANGLE
                cornerRadius = 10f * resources.displayMetrics.density
                setColor(if (active) 0xFF0C4A6E.toInt() else 0xFF10141C.toInt())
                setStroke(
                    (1f * resources.displayMetrics.density).toInt().coerceAtLeast(1),
                    if (active) 0xFF38BDF8.toInt() else 0xFF2E384D.toInt()
                )
            }
            btn.background = bg
            btn.setTextColor(if (active) Color.parseColor("#E0F2FE") else Color.parseColor("#94A3B8"))
        }
        syncWindowHintText.text = when (current) {
            AlarmPreferences.RelaySyncWindow.AGGRESSIVE ->
                "Aggressive (Live): processes every encrypted update immediately."
            AlarmPreferences.RelaySyncWindow.BALANCED ->
                "Balanced (5 min): throttles repeated refreshes per show to save battery."
            AlarmPreferences.RelaySyncWindow.BATTERY_SAVER ->
                "Battery Saver (15 min): updates local trends at most once per 15 min/show."
        }
    }

    private fun reloadData(preserveFrameIfPossible: Boolean) {
        if (isFinishing || isDestroyed || storeExecutor.isShutdown) return
        val reqId = ++loadSeq
        val requestedShowKey = selectedShowKey
        val prevShowKey = currentShow?.showKey
        val prevTs = currentShow?.frames?.getOrNull(currentFrameIdx)?.capturedAtMs
        val wasAtLatest = currentShow?.let { it.frames.isEmpty() || currentFrameIdx >= it.frames.lastIndex } ?: true
        val appContext = applicationContext

        try {
            storeExecutor.execute {
                val loadedShows = SeatTimelineStore.listShows(appContext)
                runOnUiThread {
                    if (isFinishing || isDestroyed || reqId != loadSeq) return@runOnUiThread
                    applyLoadedShows(
                        loadedShows = loadedShows,
                        requestedShowKey = requestedShowKey,
                        preserveFrameIfPossible = preserveFrameIfPossible,
                        prevShowKey = prevShowKey,
                        prevTs = prevTs,
                        wasAtLatest = wasAtLatest
                    )
                }
            }
        } catch (_: RejectedExecutionException) {
            // Activity is shutting down.
        }
    }

    private fun applyLoadedShows(
        loadedShows: List<SeatTimelineStore.ShowTimelineRecord>,
        requestedShowKey: String,
        preserveFrameIfPossible: Boolean,
        prevShowKey: String?,
        prevTs: Long?,
        wasAtLatest: Boolean
    ) {
        shows = loadedShows
        val nowMs = System.currentTimeMillis()
        liveShows = loadedShows.filter { !SeatTimelineStore.isShowPast(it.showDate, it.showTime, nowMs) }
        pastShows = loadedShows.filter { SeatTimelineStore.isShowPast(it.showDate, it.showTime, nowMs) }

        if (shows.isEmpty()) {
            currentShow = null
            renderArchiveTabButtons()
            trendsEmptyCard.visibility = View.VISIBLE
            trendsBody.visibility = View.GONE
            trendsSubtitle.text = "E2E-encrypted PC relay • Waiting for first update"
            return
        }

        trendsEmptyCard.visibility = View.GONE
        trendsBody.visibility = View.VISIBLE

        val effectiveKey = selectedShowKey.ifBlank { requestedShowKey }
        if (!hasAutoSelectedTab) {
            showPastArchive = when {
                effectiveKey.isNotEmpty() && pastShows.any { it.showKey == effectiveKey } -> true
                liveShows.isNotEmpty() -> false
                else -> pastShows.isNotEmpty()
            }
            hasAutoSelectedTab = true
        }
        renderArchiveTabButtons()

        val activeList = if (showPastArchive) pastShows else liveShows
        if (activeList.isEmpty()) {
            currentShow = null
            renderShowChips()
            frameTimestampText.text = "—"
            frameCounterText.text = "0 / 0"
            frameEventDetailText.text = if (showPastArchive) "No archived past shows yet." else "No live shows right now."
            miniSeatMapView.setFrame(null)
            statOpenText.text = "0"
            statBookedText.text = "0"
            statBlockedText.text = "0"
            primeRowsSummaryText.text = "Prime rows (H/F/I/G/E): —"
            analyticsSummaryText.text = "Score: — • t50: — • t90: —"
            verdictText.text = "Verdict: —"
            recentEventsContainer.removeAllViews()
            trendsSubtitle.text = "Live: ${liveShows.size} • Archived: ${pastShows.size}"
            return
        }

        val chosen = activeList.firstOrNull { it.showKey == effectiveKey } ?: activeList.first()
        selectedShowKey = chosen.showKey
        currentShow = chosen
        trendsSubtitle.text = "Live: ${liveShows.size} • Past: ${pastShows.size} • ${SeatTimelineStore.formatIstTimestamp(chosen.lastUpdatedMs)}"

        renderShowChips()

        val frames = chosen.frames
        currentFrameIdx = if (frames.isEmpty()) {
            0
        } else if (preserveFrameIfPossible && prevShowKey == chosen.showKey && !wasAtLatest && prevTs != null) {
            val found = frames.indexOfFirst { it.capturedAtMs == prevTs }
            if (found >= 0) found else frames.lastIndex
        } else {
            frames.lastIndex
        }
        timelineScrubber.setFrames(frames, currentFrameIdx)
        setFrame(currentFrameIdx)
        renderAnalyticsAndEvents(chosen)
    }

    private fun renderShowChips() {
        showChipsContainer.removeAllViews()
        val density = resources.displayMetrics.density
        val activeList = if (showPastArchive) pastShows else liveShows
        for (show in activeList) {
            val active = show.showKey == selectedShowKey
            val chip = Button(this).apply {
                isAllCaps = false
                textSize = 12f
                text = SeatTimelineStore.formatShowChipLabel(show.showDate, show.showTime)
                setPadding((12 * density).toInt(), (6 * density).toInt(), (12 * density).toInt(), (6 * density).toInt())
                setTextColor(if (active) Color.parseColor("#0F1219") else Color.parseColor("#CBD5E1"))
                background = GradientDrawable().apply {
                    shape = GradientDrawable.RECTANGLE
                    cornerRadius = 18f * density
                    setColor(if (active) 0xFF38BDF8.toInt() else 0xFF171C26.toInt())
                    setStroke(
                        (1f * density).toInt().coerceAtLeast(1),
                        if (active) 0xFF38BDF8.toInt() else 0xFF2E384D.toInt()
                    )
                }
                setOnClickListener {
                    stopPlayback()
                    selectedShowKey = show.showKey
                    reloadData(preserveFrameIfPossible = false)
                }
            }
            val lp = LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.WRAP_CONTENT,
                (36 * density).toInt()
            ).apply {
                marginEnd = (8 * density).toInt()
            }
            showChipsContainer.addView(chip, lp)
        }
    }

    private fun setFrame(idx: Int) {
        val show = currentShow ?: return
        val frames = show.frames
        if (frames.isEmpty()) {
            frameTimestampText.text = "—"
            frameCounterText.text = "0 / 0"
            frameEventDetailText.text = "No frames stored yet."
            miniSeatMapView.setFrame(null)
            return
        }
        currentFrameIdx = idx.coerceIn(0, frames.lastIndex)
        val fr = frames[currentFrameIdx]
        timelineScrubber.setSelectedIndex(currentFrameIdx)

        frameTimestampText.text = SeatTimelineStore.formatIstTimestamp(fr.capturedAtMs)
        frameCounterText.text = "Frame ${currentFrameIdx + 1} / ${frames.size}"

        val deltaSummary = "+${fr.deltaOpen} open / -${fr.deltaBooked} booked"
        val detail = SpannableStringBuilder()
        if (currentFrameIdx > 0) {
            val gapMs = fr.capturedAtMs - frames[currentFrameIdx - 1].capturedAtMs
            if (gapMs >= SeatTimelineStore.PAUSE_GAP_THRESHOLD_MS) {
                detail.append("Paused ${SeatTimelineStore.formatDuration(gapMs)} • ")
            }
        }
        if (fr.dotLabel.isNotEmpty()) {
            val dotStart = detail.length
            val dotStr = "● ${fr.dotLabel}"
            detail.append(dotStr)
            detail.setSpan(
                ForegroundColorSpan(SeatTimelineStore.dotColorForEvent(fr.dotEventType)),
                dotStart,
                dotStart + dotStr.length,
                Spanned.SPAN_EXCLUSIVE_EXCLUSIVE
            )
            detail.append(" • ")
        }
        detail.append(deltaSummary)
        if (fr.seatIds.isNotEmpty()) {
            detail.append("\nSeats: ")
            detail.append(fr.seatIds.take(10).joinToString(", "))
            if (fr.seatIds.size > 10) {
                detail.append(" (+${fr.seatIds.size - 10} more)")
            }
        }
        frameEventDetailText.text = detail

        statOpenText.text = fr.openCount.toString()
        statBookedText.text = fr.bookedCount.toString()
        statBlockedText.text = fr.blockedCount.toString()
        miniSeatMapView.setFrame(fr)

        val primeParts = SeatTimelineStore.PRIME_ROWS.mapNotNull { rl ->
            val p = fr.primeRows[rl] ?: return@mapNotNull null
            "$rl:${p.open}/${p.total}(r${p.maxRun})"
        }
        primeRowsSummaryText.text = if (primeParts.isNotEmpty()) {
            "Prime: ${primeParts.joinToString("  ")}"
        } else {
            "Prime rows (H/F/I/G/E): —"
        }
    }

    private fun renderColorLegend(legendTv: TextView) {
        val items = listOf(
            "PRIME_ROW_OPENED" to "Prime (H/F/I/G/E)",
            "HOLD_RELEASED" to "Hold",
            "CANCEL_REOPEN" to "Cancel",
            "BLOCK_OPENED" to "Block",
            "HEAVY_BOOKING" to "Heavy"
        )
        val sb = SpannableStringBuilder()
        for ((idx, pair) in items.withIndex()) {
            if (idx > 0) sb.append("  ")
            val dotStart = sb.length
            sb.append("● ")
            sb.setSpan(
                ForegroundColorSpan(SeatTimelineStore.dotColorForEvent(pair.first)),
                dotStart,
                dotStart + 1,
                Spanned.SPAN_EXCLUSIVE_EXCLUSIVE
            )
            sb.append(pair.second)
        }
        legendTv.text = sb
    }

    private fun renderAnalyticsAndEvents(show: SeatTimelineStore.ShowTimelineRecord) {
        val an = show.analytics
        val scoreStr = if (an.bookScore % 1.0 == 0.0) {
            an.bookScore.toInt().toString()
        } else {
            String.format(Locale.US, "%.1f", an.bookScore)
        }
        analyticsSummaryText.text =
            "Score: $scoreStr/100 • t50: ${SeatTimelineStore.formatDuration(an.t50Ms)} • t90: ${SeatTimelineStore.formatDuration(an.t90Ms)}"
        verdictText.text = if (an.verdict.isNotBlank()) "Verdict: ${an.verdict}" else "Verdict: —"

        recentEventsContainer.removeAllViews()
        val density = resources.displayMetrics.density
        if (show.events.isEmpty()) {
            val emptyTv = TextView(this).apply {
                text = "No seat state changes recorded yet."
                setTextColor(Color.parseColor("#94A3B8"))
                textSize = 12f
            }
            recentEventsContainer.addView(emptyTv)
            return
        }

        for (ev in show.events.take(MAX_RENDERED_EVENTS)) {
            val dotColor = SeatTimelineStore.dotColorForEvent(ev.eventType)
            val label = SeatTimelineStore.dotLabelForEvent(ev.eventType).ifBlank { ev.eventType }
            val seatsPreview = if (ev.seatIds.isNotEmpty()) {
                " • ${ev.seatIds.take(6).joinToString(", ")}" + if (ev.seatIds.size > 6) " +${ev.seatIds.size - 6}" else ""
            } else {
                ""
            }
            val row = TextView(this).apply {
                val sb = SpannableStringBuilder()
                sb.append("● ")
                sb.setSpan(ForegroundColorSpan(dotColor), 0, 1, Spanned.SPAN_EXCLUSIVE_EXCLUSIVE)
                sb.append(label)
                sb.append("  (+${ev.deltaOpen}/-${ev.deltaBooked})")
                sb.append(seatsPreview)
                sb.append("\n")
                val tsStart = sb.length
                val tsText = SeatTimelineStore.formatIstTimestamp(ev.timestampMs)
                sb.append(tsText)
                sb.setSpan(ForegroundColorSpan(0xFF94A3B8.toInt()), tsStart, sb.length, Spanned.SPAN_EXCLUSIVE_EXCLUSIVE)
                text = sb
                setTextColor(Color.parseColor("#E2E8F0"))
                textSize = 12f
                setPadding((10 * density).toInt(), (8 * density).toInt(), (10 * density).toInt(), (8 * density).toInt())
                background = GradientDrawable().apply {
                    shape = GradientDrawable.RECTANGLE
                    cornerRadius = 8f * density
                    setColor(0xFF10141C.toInt())
                    setStroke((1f * density).toInt().coerceAtLeast(1), 0xFF262E3D.toInt())
                }
                setOnClickListener {
                    val matchIdx = show.frames.indexOfFirst { it.capturedAtMs == ev.timestampMs }
                    if (matchIdx >= 0) {
                        stopPlayback()
                        setFrame(matchIdx)
                    }
                }
            }
            val lp = LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT,
                LinearLayout.LayoutParams.WRAP_CONTENT
            ).apply {
                bottomMargin = (6 * density).toInt()
            }
            recentEventsContainer.addView(row, lp)
        }
    }

    private fun jumpEvent(dir: Int) {
        val frames = currentShow?.frames.orEmpty()
        if (frames.isEmpty()) return
        stopPlayback()
        var i = currentFrameIdx + dir
        while (i in frames.indices) {
            if (frames[i].dotEventType.isNotEmpty()) {
                setFrame(i)
                return
            }
            i += dir
        }
        setFrame(if (dir > 0) frames.lastIndex else 0)
    }

    private fun startPlayback() {
        val frames = currentShow?.frames.orEmpty()
        if (frames.size <= 1) return
        if (currentFrameIdx >= frames.lastIndex) {
            setFrame(0)
        }
        isPlaying = true
        btnPlayPause.text = "Pause"
        playHandler.removeCallbacks(playRunnable)
        playHandler.postDelayed(playRunnable, PLAY_INTERVAL_MS)
    }

    private fun stopPlayback() {
        isPlaying = false
        playHandler.removeCallbacks(playRunnable)
        if (::btnPlayPause.isInitialized) {
            btnPlayPause.text = "Play"
        }
    }
}

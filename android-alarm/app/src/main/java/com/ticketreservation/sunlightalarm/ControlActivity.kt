package com.ticketreservation.sunlightalarm

import android.app.AlertDialog
import android.content.Intent
import android.graphics.Color
import android.graphics.Typeface
import android.graphics.drawable.GradientDrawable
import android.os.Bundle
import android.text.Editable
import android.text.TextWatcher
import android.view.Gravity
import android.view.View
import android.view.ViewGroup.LayoutParams.MATCH_PARENT
import android.view.ViewGroup.LayoutParams.WRAP_CONTENT
import android.view.accessibility.AccessibilityNodeInfo
import android.widget.Button
import android.widget.EditText
import android.widget.HorizontalScrollView
import android.widget.LinearLayout
import android.widget.ScrollView
import android.widget.TextView
import androidx.activity.addCallback
import androidx.appcompat.app.AppCompatActivity
import androidx.core.view.WindowCompat
import androidx.lifecycle.Lifecycle
import org.json.JSONArray
import org.json.JSONObject
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale
import java.util.concurrent.Executors

/**
 * The phone's version of the desktop app: the same movies, buttons and show picker, drawn with
 * plain native views. Nothing runs in the background here; the PC does the work when asked.
 */
class ControlActivity : AppCompatActivity() {
    private val worker = Executors.newSingleThreadExecutor()
    private lateinit var content: LinearLayout
    private lateinit var scroll: ScrollView
    private lateinit var message: TextView
    private lateinit var saveBar: LinearLayout
    private lateinit var saveButton: Button
    private val tabs = mutableMapOf<String, Button>()

    private var home: JSONObject? = null
    private var homeAt = 0L
    private var shows: JSONObject? = null
    private var showing = "home"
    private var search = ""
    private var busy = false
    private val taps = PendingTaps()

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        WindowCompat.setDecorFitsSystemWindows(window, false)
        WindowCompat.getInsetsController(window, window.decorView).apply {
            isAppearanceLightStatusBars = false
            isAppearanceLightNavigationBars = false
        }
        val root = column().apply { setBackgroundColor(BG) }
        val bar = row().apply { setPadding(dp(12), dp(8), dp(12), dp(8)) }
        for ((name, text) in listOf("home" to "Home", "shows" to "Shows", "history" to "History", "alarm" to "Alarm")) {
            val tab = button(text) { openTab(name) }
            tabs[name] = tab
            bar.addView(tab, LinearLayout.LayoutParams(0, WRAP_CONTENT, 1f).apply { marginEnd = dp(4) })
        }
        root.addView(bar)
        message = text("", 14f, WARN).apply {
            setPadding(dp(16), dp(4), dp(16), dp(8))
            visibility = View.GONE
            accessibilityLiveRegion = View.ACCESSIBILITY_LIVE_REGION_POLITE
        }
        root.addView(message)
        content = column().apply { setPadding(dp(12), 0, dp(12), dp(16)) }
        scroll = ScrollView(this).apply { addView(content) }
        root.addView(scroll, LinearLayout.LayoutParams(MATCH_PARENT, 0, 1f))
        saveButton = button("Save", primary = true) { saveTaps() }
        saveBar = row().apply {
            setPadding(dp(12), dp(8), dp(12), dp(8))
            setBackgroundColor(PANEL)
            visibility = View.GONE
            addView(button("Undo") { taps.clear(); render() })
            addView(saveButton, LinearLayout.LayoutParams(0, WRAP_CONTENT, 1f).apply { marginStart = dp(8) })
        }
        root.addView(saveBar)
        setContentView(root)
        WindowInsetsHelper.applySystemAndCutoutPadding(root, includeIme = true)

        val saved = getSharedPreferences(CACHE, MODE_PRIVATE)
        homeAt = saved.getLong("at", 0L)
        home = saved.getString("home", null)?.let { runCatching { JSONObject(it) }.getOrNull() }
        onBackPressedDispatcher.addCallback(this) {
            when {
                showing == "shows" -> leaveShows { openTab("home") }
                else -> finish()
            }
        }
        render()
    }

    override fun onStart() {
        super.onStart()
        if (showing == "home") refreshHome()
    }

    override fun onDestroy() {
        worker.shutdownNow()
        super.onDestroy()
    }

    // ------------------------------------------------------------ talking to the PC

    private fun ask(op: String, body: JSONObject, waiting: String, done: (JSONObject) -> Unit) {
        if (busy) return
        busy = true
        say(waiting, MUTED)
        render()
        val app = applicationContext
        worker.execute {
            val reply = AppLink.ask(
                server = AlarmPreferences.getNtfyServer(app),
                topic = AlarmPreferences.getTopic(app),
                key = AlarmPreferences.getAuthKey(app),
                ntfyToken = AlarmPreferences.getNtfyToken(app),
                op = op,
                body = body
            )
            runOnUiThread {
                if (isDestroyed) return@runOnUiThread
                busy = false
                say(if (reply.ok) "" else reply.error, WARN)
                if (reply.ok) done(reply.data)
                render()
            }
        }
    }

    private fun gotHome(data: JSONObject) {
        home = data
        homeAt = System.currentTimeMillis()
        getSharedPreferences(CACHE, MODE_PRIVATE).edit().putString("home", data.toString()).putLong("at", homeAt).apply()
    }

    private fun refreshHome() {
        if (!AlarmPreferences.hasStoredAuthKey(this)) return render()
        ask("home", JSONObject(), "Asking the PC\u2026", ::gotHome)
    }

    private fun act(op: String, vararg values: Pair<String, String>) =
        ask(op, JSONObject().apply { values.forEach { (k, v) -> put(k, v) } }, "Sending to the PC\u2026", ::gotHome)

    private fun loadShows(runId: String, date: String?) = ask(
        "shows", JSONObject().put("run_id", runId).apply { if (date != null) put("date", date) }, "Getting shows\u2026"
    ) {
        taps.clear()
        shows = it
        scroll.scrollTo(0, 0)
    }

    private fun refreshShows(runId: String) =
        ask("refresh", JSONObject().put("run_id", runId), "Asking the PC\u2026") { answer ->
            if (answer.optString("state") !in LOADING) return@ask say(answer.optString("message"), MUTED)
            shows?.put("refresh", answer.optString("state"))
            say("The PC is loading the shows.", MUTED)
            checkAgain(runId, triesLeft = 5)
        }

    /** Looks for the new list a few times, only while this screen is open and nothing is unsaved. */
    private fun checkAgain(runId: String, triesLeft: Int) {
        content.postDelayed({
            val current = shows
            val here = showing == "shows" && current?.optString("run_id") == runId && taps.count == 0
            if (!here || busy || current == null || !lifecycle.currentState.isAtLeast(Lifecycle.State.STARTED)) return@postDelayed
            val before = current.optString("date").ifEmpty { null }
            ask("shows", JSONObject().put("run_id", runId).apply { if (before != null) put("date", before) }, "Getting shows\u2026") {
                shows = it
                if (it.optString("refresh") !in LOADING) return@ask
                if (triesLeft > 1) return@ask checkAgain(runId, triesLeft - 1)
                it.put("refresh", "")
                say("The PC is still loading. Try again in a few minutes.", MUTED)
            }
        }, CHECK_AGAIN_MS)
    }

    private fun saveTaps() {
        val data = shows ?: return
        ask("track", taps.toBody(data.getString("run_id"), data.getString("date")), "Saving on the PC\u2026") {
            taps.clear()
            shows = it
            say("Saved.", OK)
        }
    }

    // ------------------------------------------------------------ screens

    private fun openTab(name: String) {
        when (name) {
            "history" -> startActivity(Intent(this, SeatTrendsActivity::class.java))
            "alarm" -> startActivity(Intent(this, MainActivity::class.java))
            "home" -> leaveShows { showing = "home"; render(); refreshHome() }
            else -> {
                showing = "shows"
                render()
                val live = home?.optJSONArray("live")
                if (shows == null && live != null && live.length() > 0) loadShows(live.getJSONObject(0).getString("run_id"), null)
            }
        }
    }

    private fun leaveShows(next: () -> Unit) {
        if (taps.count == 0) return next()
        AlertDialog.Builder(this)
            .setMessage("You have changes that are not saved.")
            .setPositiveButton("Discard") { _, _ -> taps.clear(); next() }
            .setNegativeButton("Keep editing", null)
            .show()
    }

    private fun render() {
        for ((name, tab) in tabs) style(tab, primary = name == showing)
        content.removeAllViews()
        if (showing == "home") renderHome() else renderShows()
        saveBar.visibility = if (showing == "shows" && taps.count > 0) View.VISIBLE else View.GONE
        saveButton.text = if (taps.count == 1) "Save 1 change" else "Save ${taps.count} changes"
        saveButton.isEnabled = !busy
    }

    private fun renderHome() {
        if (!AlarmPreferences.hasStoredAuthKey(this)) {
            card {
                addView(text("Pair this phone", 20f, TEXT, bold = true))
                addView(text("On the PC open Connections and press Pair a phone. Then scan the code under Alarm.", 14f, MUTED))
                addView(button("Open Alarm", primary = true) { openTab("alarm") }, wide())
            }
            return
        }
        val data = home ?: return card { addView(text("Nothing received from the PC yet.", 16f, TEXT)) ; addView(button("Try again") { refreshHome() }, wide()) }
        val tracker = data.getJSONObject("tracker").optString("state")
        val plan = data.getJSONObject("plan")
        card {
            addView(text(STATES[tracker] ?: tracker, 24f, if (tracker == "running") OK else TEXT, bold = true))
            addView(text("Plan: ${plan.optString("status")}, ${plan.optInt("show_count")} shows", 14f, MUTED))
            val until = maxOf(data.optLong("blocked_until_ms", 0L), data.optLong("paused_until_ms", 0L))
            if (until > 0) addView(text("Paused until ${clock(until)}. Nothing is loaded before that.", 14f, WARN))
            val loads = data.getJSONObject("loads")
            addView(text("Last hour: ${loads.optInt("seat_reads")} of ${loads.optInt("seat_cap")} seat reads, " +
                "${loads.optInt("total")} of ${loads.optInt("total_cap")} page loads", 13f, MUTED))
            addView(text("From the PC at ${clock(homeAt)}", 13f, MUTED))
            val start = tracker == "stopped"
            addView(button(if (start) "Start" else "Stop", primary = start, on = tracker in setOf("stopped", "running")) {
                act("tracker", "action" to if (start) "start" else "stop")
            }, wide())
            addView(button("Mode: ${modeName(data)}") { chooseMode(data) }, wide())
            addView(button("Refresh") { refreshHome() }, wide())
        }
        for (movie in data.getJSONArray("live").objects()) movieCard(movie)
        val archived = data.getJSONArray("archived").objects()
        if (archived.isNotEmpty()) content.addView(text("Archive", 16f, TEXT, bold = true).apply { setPadding(dp(4), dp(14), 0, dp(4)) })
        for (movie in archived) card {
            addView(text(movie.optString("title"), 16f, TEXT, bold = true))
            addView(button("Continue tracking") { act("run", "run_id" to movie.getString("run_id"), "action" to "continue") }, wide())
        }
    }

    private fun movieCard(movie: JSONObject) = card {
        val runId = movie.getString("run_id")
        val title = movie.optString("title")
        val paused = movie.optString("choice") == "PAUSED"
        val last = movie.optLong("last_scan_ms", 0L)
        addView(text(title, 18f, TEXT, bold = true))
        addView(text(listOf(movie.optString("city"), if (paused) "Paused" else "Active",
            if (last > 0) "checked ${clock(last)}" else "not checked yet").joinToString(" \u00B7 "), 13f, MUTED))
        addView(button("Choose shows", primary = true) {
            showing = "shows"
            shows = null
            loadShows(runId, null)
        }, wide())
        addView(row().apply {
            addView(button(if (paused) "Resume" else "Pause") {
                act("run", "run_id" to runId, "action" to if (paused) "resume" else "pause")
            }, LinearLayout.LayoutParams(0, WRAP_CONTENT, 1f).apply { marginEnd = dp(8) })
            addView(button("Archive") {
                AlertDialog.Builder(this@ControlActivity)
                    .setMessage("Stop tracking \"$title\" and move it to the archive? Its seat history is kept.")
                    .setPositiveButton("Archive") { _, _ -> act("run", "run_id" to runId, "action" to "archive") }
                    .setNegativeButton("Cancel", null)
                    .show()
            }, LinearLayout.LayoutParams(0, WRAP_CONTENT, 1f))
        }, wide())
    }

    private fun modeName(data: JSONObject): String =
        data.getJSONArray("modes").objects().firstOrNull { it.optString("slug") == data.optString("mode") }?.optString("name").orEmpty()

    private fun chooseMode(data: JSONObject) {
        val modes = data.getJSONArray("modes").objects()
        AlertDialog.Builder(this)
            .setTitle("Mode (used after the next start)")
            .setItems(modes.map { "${it.optString("name")}, up to ${it.optInt("shows")} shows" }.toTypedArray()) { _, i ->
                act("mode", "mode" to modes[i].getString("slug"))
            }
            .show()
    }

    private fun renderShows() {
        val data = shows ?: return card { addView(text(if (busy) "Getting shows\u2026" else "Choose a movie on Home first.", 16f, TEXT)) }
        val runId = data.getString("run_id")
        val day = data.optString("date")
        content.addView(text(data.optString("title"), 20f, TEXT, bold = true).apply { setPadding(dp(4), dp(4), 0, dp(8)) })
        val dates = data.getJSONArray("dates")
        val strip = row()
        for (i in 0 until dates.length()) {
            val item = dates.getJSONArray(i)
            val date = item.getString(0)
            strip.addView(button("${dayName(date)}\n${item.getInt(1)} tracked", primary = date == day) {
                leaveShows { loadShows(runId, date) }
            }, LinearLayout.LayoutParams(WRAP_CONTENT, WRAP_CONTENT).apply { marginEnd = dp(6) })
        }
        if (dates.length() == 0) return card {
            val loading = data.optString("refresh") in LOADING
            addView(text(if (loading) "The PC is loading the shows" else "No show list on the PC yet", 18f, TEXT, bold = true))
            addView(text(if (loading) "They appear here by themselves. This can take a minute or two."
                else "The PC opens this movie's page on District once. After that you can choose shows here.", 14f, MUTED))
            if (!loading) addView(button("Load shows from District", primary = true) { refreshShows(runId) }, wide())
        }
        content.addView(HorizontalScrollView(this).apply { isHorizontalScrollBarEnabled = false; addView(strip) })
        val list = column()
        content.addView(EditText(this).apply {
            hint = "Search theatres"
            setText(search)
            setSingleLine()
            setTextColor(TEXT)
            setHintTextColor(MUTED)
            addTextChangedListener(object : TextWatcher {
                override fun beforeTextChanged(s: CharSequence?, a: Int, b: Int, c: Int) = Unit
                override fun onTextChanged(s: CharSequence?, a: Int, b: Int, c: Int) = Unit
                override fun afterTextChanged(s: Editable?) {
                    search = s?.toString().orEmpty()
                    fillShows(list, AppLink.parseShows(data))
                }
            })
        }, wide())
        content.addView(text("Tap a time to track it. Hold it to star it \u2605: starred shows get more snapshots (up to 4).", 13f, MUTED).apply { setPadding(dp(4), dp(6), 0, 0) })
        content.addView(list)
        fillShows(list, AppLink.parseShows(data))
        content.addView(button("Load new shows from District") { refreshShows(runId) }, wide())
    }

    private fun fillShows(list: LinearLayout, rows: List<ShowRow>) {
        list.removeAllViews()
        val found = rows.filter { it.theatre.contains(search.trim(), ignoreCase = true) }
        if (found.isEmpty()) list.addView(text("No shows here.", 15f, MUTED).apply { setPadding(dp(4), dp(16), 0, dp(16)) })
        for ((theatre, own) in found.groupBy { it.theatre }) {
            val box = cardBox()
            box.addView(text(theatre, 16f, TEXT, bold = true))
            for ((format, times) in own.groupBy { it.format }) {
                box.addView(text(format, 13f, MUTED).apply { setPadding(0, dp(8), 0, dp(4)) })
                box.addView(FlowLayout(this, dp(8)).apply { times.forEach { addView(showButton(it)) } })
            }
            list.addView(box, wide())
        }
    }

    private fun showButton(row: ShowRow): Button {
        val tracked = taps.isTracked(row)
        val note = when {
            row.started -> "Started"
            row.gone -> "Not listed"
            row.soldOut -> "Sold out"
            tracked && row.followed -> "Following"
            tracked -> "\u2713 Tracked"
            row.followed -> "Skipped"
            else -> ""
        }
        val star = if (taps.isStarred(row)) "\u2605 " else ""
        return button(star + row.time + if (note.isEmpty()) "" else "\n$note", on = !row.started || tracked) {
            taps.toggle(row)
            renderKeepingPlace()
        }.apply {
            if (tracked) background = shape(TRACKED, OK)
            contentDescription = listOf(row.theatre, row.format, row.time, note, if (tracked) "tracked" else "not tracked",
                if (star.isEmpty()) "" else "starred").filter { it.isNotEmpty() }.joinToString(", ")
            setOnLongClickListener { taps.toggleStar(row); renderKeepingPlace(); true }
            setAccessibilityDelegate(object : View.AccessibilityDelegate() {
                override fun onInitializeAccessibilityNodeInfo(host: View, info: AccessibilityNodeInfo) {
                    super.onInitializeAccessibilityNodeInfo(host, info)
                    info.addAction(AccessibilityNodeInfo.AccessibilityAction(
                        AccessibilityNodeInfo.ACTION_LONG_CLICK, if (star.isEmpty()) "add star" else "remove star"))
                }
            })
        }
    }

    private fun renderKeepingPlace() {
        val y = scroll.scrollY
        render()
        scroll.post { scroll.scrollTo(0, y) }
    }

    // ------------------------------------------------------------ small view helpers

    private fun say(what: String, color: Int) {
        message.text = what
        message.setTextColor(color)
        message.visibility = if (what.isEmpty()) View.GONE else View.VISIBLE
    }

    private fun dp(value: Int): Int = (value * resources.displayMetrics.density).toInt()

    private fun column() = LinearLayout(this).apply { orientation = LinearLayout.VERTICAL }

    private fun row() = LinearLayout(this).apply { orientation = LinearLayout.HORIZONTAL; gravity = Gravity.CENTER_VERTICAL }

    private fun wide() = LinearLayout.LayoutParams(MATCH_PARENT, WRAP_CONTENT).apply { topMargin = dp(8) }

    private fun cardBox() = column().apply { background = shape(PANEL, BORDER); setPadding(dp(14), dp(12), dp(14), dp(14)) }

    private fun card(fill: LinearLayout.() -> Unit) = content.addView(cardBox().apply(fill), wide())

    private fun text(value: String, size: Float, color: Int, bold: Boolean = false) = TextView(this).apply {
        text = value
        textSize = size
        setTextColor(color)
        if (bold) typeface = Typeface.DEFAULT_BOLD
    }

    private fun shape(fill: Int, line: Int) = GradientDrawable().apply {
        setColor(fill)
        setStroke(dp(1), line)
        cornerRadius = dp(10).toFloat()
    }

    private fun style(button: Button, primary: Boolean) {
        button.background = if (primary) shape(ACCENT, ACCENT) else shape(PANEL2, BORDER)
        button.setTextColor(if (primary) BG else TEXT)
    }

    private fun button(label: String, primary: Boolean = false, on: Boolean = true, click: () -> Unit) = Button(this).apply {
        text = label
        isAllCaps = false
        textSize = 14f
        minWidth = 0
        minimumWidth = 0
        minHeight = dp(48)
        stateListAnimator = null
        setPadding(dp(12), dp(6), dp(12), dp(6))
        style(this, primary)
        isEnabled = on && !busy
        alpha = if (on) 1f else 0.5f
        setOnClickListener { click() }
    }

    private fun clock(ms: Long): String = SimpleDateFormat("EEE HH:mm", Locale.getDefault()).format(Date(ms))

    private fun dayName(iso: String): String = runCatching {
        SimpleDateFormat("EEE d MMM", Locale.getDefault()).format(SimpleDateFormat("yyyy-MM-dd", Locale.US).parse(iso)!!)
    }.getOrDefault(iso)

    private fun JSONArray.objects(): List<JSONObject> = (0 until length()).map { getJSONObject(it) }

    private companion object {
        const val CACHE = "control_cache"
        const val CHECK_AGAIN_MS = 25_000L
        val LOADING = setOf("loading", "queued", "running")
        val STATES = mapOf(
            "running" to "Tracking", "stopped" to "Stopped", "stopping" to "Stopping\u2026",
            "elsewhere" to "Running in another window"
        )
        val BG = Color.parseColor("#0B1120")
        val PANEL = Color.parseColor("#111827")
        val PANEL2 = Color.parseColor("#0F172A")
        val BORDER = Color.parseColor("#334155")
        val TEXT = Color.parseColor("#E5E7EB")
        val MUTED = Color.parseColor("#A3B2C7")
        val ACCENT = Color.parseColor("#38BDF8")
        val OK = Color.parseColor("#34D399")
        val WARN = Color.parseColor("#FBBF24")
        val TRACKED = Color.parseColor("#052E22")
    }
}

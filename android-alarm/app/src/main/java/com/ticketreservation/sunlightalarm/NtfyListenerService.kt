package com.ticketreservation.sunlightalarm

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.Context
import android.content.Intent
import android.content.pm.ServiceInfo
import android.os.Build
import android.os.IBinder
import android.os.PowerManager
import androidx.core.app.NotificationCompat
import java.io.BufferedReader
import java.io.InputStreamReader
import java.net.HttpURLConnection
import java.net.URL
import java.net.URLEncoder
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale
import java.util.concurrent.atomic.AtomicBoolean

class NtfyListenerService : Service() {

    companion object {
        const val ACTION_START = "com.ticketreservation.sunlightalarm.START"
        const val ACTION_STOP = "com.ticketreservation.sunlightalarm.STOP"
        const val ACTION_STATUS_CHANGED = "com.ticketreservation.sunlightalarm.STATUS_CHANGED"

        const val LISTENER_CHANNEL_ID = "ntfy_listener_channel"
        const val ALARM_CHANNEL_ID = "sunlight_alarm_silent_channel"
        const val NOTIFICATION_ID_LISTENER = 1001
        const val NOTIFICATION_ID_ALARM = 2002

        fun startService(context: Context) {
            val intent = Intent(context, NtfyListenerService::class.java).apply {
                action = ACTION_START
            }
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
                context.startForegroundService(intent)
            } else {
                context.startService(intent)
            }
        }

        fun stopService(context: Context) {
            val intent = Intent(context, NtfyListenerService::class.java).apply {
                action = ACTION_STOP
            }
            context.startService(intent)
        }
    }

    private val running = AtomicBoolean(false)
    private val seenIds = LinkedHashSet<String>()
    private var workerThread: Thread? = null
    @Volatile
    private var activeConnection: HttpURLConnection? = null
    @Volatile
    private var lastEventId: String? = null

    override fun onCreate() {
        super.onCreate()
        createNotificationChannels()
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        if (intent?.action == ACTION_STOP) {
            stopEverything()
            return START_NOT_STICKY
        }

        val topic = AlarmPreferences.getTopic(this)
        AlarmPreferences.setListenerEnabled(this, true)
        promoteToForeground("Listening on ntfy.sh/$topic")

        // Restart SSE worker cleanly so topic updates apply immediately
        restartStreamLoop()
        return START_STICKY
    }

    override fun onDestroy() {
        running.set(false)
        runCatching { activeConnection?.disconnect() }
        workerThread?.interrupt()
        super.onDestroy()
    }

    override fun onBind(intent: Intent?): IBinder? = null

    private fun stopEverything() {
        running.set(false)
        runCatching { activeConnection?.disconnect() }
        workerThread?.interrupt()
        AlarmPreferences.setListenerEnabled(this, false)
        publishStatus("STOPPED", "Listener stopped by user.")
        stopForeground(STOP_FOREGROUND_REMOVE)
        stopSelf()
    }

    private fun restartStreamLoop() {
        running.set(false)
        runCatching { activeConnection?.disconnect() }
        workerThread?.interrupt()

        running.set(true)
        workerThread = Thread({ runSseLoop() }, "NtfySseWorker").apply {
            isDaemon = true
            start()
        }
    }

    private fun runSseLoop() {
        var backoffMs = 1000L

        while (running.get()) {
            val topic = AlarmPreferences.getTopic(this)
            var conn: HttpURLConnection? = null
            try {
                publishStatus("CONNECTING", "Connecting to ntfy.sh/$topic...")
                val encodedTopic = URLEncoder.encode(topic, "UTF-8").replace("+", "%20")
                val sinceParam = lastEventId?.takeIf { it.isNotBlank() }?.let { "?since=$it" } ?: ""
                val sseUrl = "${AlarmPreferences.DEFAULT_SERVER}/$encodedTopic/sse$sinceParam"

                conn = (URL(sseUrl).openConnection() as HttpURLConnection).apply {
                    requestMethod = "GET"
                    connectTimeout = 15000
                    readTimeout = 90000
                    setRequestProperty("Accept", "text/event-stream")
                    setRequestProperty("Cache-Control", "no-cache")
                }
                activeConnection = conn

                val code = conn.responseCode
                if (code !in 200..299) {
                    throw IllegalStateException("HTTP $code from ntfy.sh")
                }

                publishStatus("LISTENING", "Live SSE connected to ntfy.sh/$topic")
                updateListenerNotification("Live SSE active: ntfy.sh/$topic")
                backoffMs = 1000L

                BufferedReader(InputStreamReader(conn.inputStream, Charsets.UTF_8)).use { reader ->
                    val dataBuilder = StringBuilder()
                    while (running.get()) {
                        val line = reader.readLine() ?: break
                        if (line.isEmpty()) {
                            if (dataBuilder.isNotEmpty()) {
                                handleSseData(dataBuilder.toString())
                                dataBuilder.setLength(0)
                            }
                        } else if (line.startsWith("data:")) {
                            if (dataBuilder.isNotEmpty()) dataBuilder.append('\n')
                            dataBuilder.append(line.removePrefix("data:").trim())
                        }
                    }
                }
            } catch (e: InterruptedException) {
                break
            } catch (e: Exception) {
                if (!running.get()) break
                val msg = e.message ?: e.javaClass.simpleName
                publishStatus("RECONNECTING", "Disconnected ($msg). Retrying in ${backoffMs / 1000}s...")
                updateListenerNotification("Reconnecting in ${backoffMs / 1000}s (ntfy.sh/$topic)")
                try {
                    Thread.sleep(backoffMs)
                } catch (_: InterruptedException) {
                    break
                }
                backoffMs = (backoffMs * 2).coerceAtMost(60000L)
            } finally {
                runCatching { conn?.disconnect() }
                if (activeConnection === conn) {
                    activeConnection = null
                }
            }
        }
    }

    private fun handleSseData(jsonText: String) {
        val payload = NtfyEventFilter.parseAndFilter(jsonText) ?: return
        if (payload.id.isNotBlank()) {
            lastEventId = payload.id
            synchronized(seenIds) {
                if (seenIds.contains(payload.id)) return
                seenIds.add(payload.id)
                if (seenIds.size > 100) {
                    val first = seenIds.first()
                    seenIds.remove(first)
                }
            }
        }

        val ts = SimpleDateFormat("HH:mm:ss", Locale.getDefault()).format(Date())
        AlarmPreferences.setLastEvent(this, "Last alert ($ts): ${payload.title}")
        publishStatus("LISTENING", "Alert received at $ts — launching sunlight alarm!")
        triggerSilentSunlightAlarm(payload)
    }

    @Suppress("DEPRECATION")
    private fun triggerSilentSunlightAlarm(payload: NtfyAlarmPayload) {
        // Wake screen immediately even from deep sleep
        val pm = getSystemService(Context.POWER_SERVICE) as PowerManager
        val wakeLock = pm.newWakeLock(
            PowerManager.FULL_WAKE_LOCK or
                PowerManager.ACQUIRE_CAUSES_WAKEUP or
                PowerManager.ON_AFTER_RELEASE,
            "SunlightAlarm:UrgentWake"
        )
        runCatching { wakeLock.acquire(12000L) }

        val alarmIntent = AlarmActivity.createIntent(
            context = this,
            title = payload.title,
            message = payload.message,
            checkoutUrl = payload.clickUrl
        )

        val fullScreenPendingIntent = PendingIntent.getActivity(
            this,
            2002,
            alarmIntent,
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE
        )

        val notification = NotificationCompat.Builder(this, ALARM_CHANNEL_ID)
            .setSmallIcon(R.drawable.ic_sun_alarm)
            .setContentTitle(payload.title)
            .setContentText(payload.message)
            .setStyle(NotificationCompat.BigTextStyle().bigText(payload.message))
            .setPriority(NotificationCompat.PRIORITY_MAX)
            .setCategory(NotificationCompat.CATEGORY_ALARM)
            .setVisibility(NotificationCompat.VISIBILITY_PUBLIC)
            .setSilent(true)
            .setSound(null)
            .setAutoCancel(true)
            .setFullScreenIntent(fullScreenPendingIntent, true)
            .setContentIntent(fullScreenPendingIntent)
            .build()

        val nm = getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager
        nm.notify(NOTIFICATION_ID_ALARM, notification)

        // Draw real TYPE_APPLICATION_OVERLAY window so it pops over ANY app when unlocked
        if (SunlightOverlayManager.canShowOverlay(this)) {
            SunlightOverlayManager.show(
                context = this,
                title = payload.title,
                message = payload.message,
                checkoutUrl = payload.clickUrl
            )
        } else {
            runCatching { startActivity(alarmIntent) }
        }
    }

    private fun createNotificationChannels() {
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.O) return
        val nm = getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager

        val listenerChannel = NotificationChannel(
            LISTENER_CHANNEL_ID,
            "ntfy Background Listener",
            NotificationManager.IMPORTANCE_LOW
        ).apply {
            description = "Keeps ntfy.sh ticket stream active in background"
            setSound(null, null)
            enableVibration(false)
            setShowBadge(false)
        }
        nm.createNotificationChannel(listenerChannel)

        val alarmChannel = NotificationChannel(
            ALARM_CHANNEL_ID,
            "Silent Sunlight Alarm",
            NotificationManager.IMPORTANCE_HIGH
        ).apply {
            description = "Full-screen silent sunlight yellow/orange visual alarm"
            setSound(null, null)
            enableVibration(false)
            lockscreenVisibility = Notification.VISIBILITY_PUBLIC
            setBypassDnd(true)
        }
        nm.createNotificationChannel(alarmChannel)
    }

    private fun buildListenerNotification(text: String): Notification {
        val openMainIntent = PendingIntent.getActivity(
            this,
            1001,
            Intent(this, MainActivity::class.java),
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE
        )
        return NotificationCompat.Builder(this, LISTENER_CHANNEL_ID)
            .setSmallIcon(R.drawable.ic_sun_alarm)
            .setContentTitle("District Sunlight Alarm Active")
            .setContentText(text)
            .setOngoing(true)
            .setSilent(true)
            .setPriority(NotificationCompat.PRIORITY_LOW)
            .setContentIntent(openMainIntent)
            .build()
    }

    private fun promoteToForeground(text: String) {
        val notification = buildListenerNotification(text)
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
            startForeground(
                NOTIFICATION_ID_LISTENER,
                notification,
                ServiceInfo.FOREGROUND_SERVICE_TYPE_DATA_SYNC
            )
        } else {
            startForeground(NOTIFICATION_ID_LISTENER, notification)
        }
    }

    private fun updateListenerNotification(text: String) {
        val nm = getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager
        nm.notify(NOTIFICATION_ID_LISTENER, buildListenerNotification(text))
    }

    private fun publishStatus(status: String, detail: String) {
        AlarmPreferences.setStatus(this, status, detail)
        sendBroadcast(Intent(ACTION_STATUS_CHANGED).setPackage(packageName))
    }
}

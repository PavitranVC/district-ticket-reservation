package com.ticketreservation.sunlightalarm

import android.app.KeyguardManager
import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.Context
import android.content.Intent
import android.content.pm.ServiceInfo
import android.os.Build
import android.os.Handler
import android.os.IBinder
import android.os.Looper
import android.os.PowerManager
import android.util.Log
import androidx.core.app.NotificationCompat
import java.io.BufferedReader
import java.io.InputStreamReader
import java.net.HttpURLConnection
import java.net.URL
import java.net.URLEncoder
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale
import java.util.concurrent.ExecutorService
import java.util.concurrent.Executors
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicLong

class NtfyListenerService : Service() {

    companion object {
        private const val TAG = "NtfyListenerService"
        private const val FSI_FALLBACK_DELAY_MS = 450L

        const val ACTION_START = "com.ticketreservation.sunlightalarm.START"
        const val ACTION_STOP = "com.ticketreservation.sunlightalarm.STOP"
        const val ACTION_STATUS_CHANGED = "com.ticketreservation.sunlightalarm.STATUS_CHANGED"

        const val LISTENER_CHANNEL_ID = "ntfy_listener_channel"
        const val ALARM_CHANNEL_ID = "sunlight_alarm_silent_channel"
        const val NOTIFICATION_ID_LISTENER = 1001
        const val NOTIFICATION_ID_ALARM = 2002

        fun startService(context: Context) {
            val appContext = context.applicationContext
            AlarmPreferences.setListenerEnabled(appContext, true)
            val intent = Intent(appContext, NtfyListenerService::class.java).apply {
                action = ACTION_START
            }
            try {
                if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
                    appContext.startForegroundService(intent)
                } else {
                    appContext.startService(intent)
                }
            } catch (e: Exception) {
                Log.e(TAG, "Failed to start NtfyListenerService", e)
                AlarmPreferences.setListenerEnabled(appContext, false)
                AlarmPreferences.setStatus(
                    appContext,
                    "START ERROR",
                    "Could not start listener service: ${e.message ?: e.javaClass.simpleName}"
                )
                appContext.sendBroadcast(
                    Intent(ACTION_STATUS_CHANGED).setPackage(appContext.packageName)
                )
            }
        }

        fun stopService(context: Context) {
            val appContext = context.applicationContext
            AlarmPreferences.setListenerEnabled(appContext, false)
            val intent = Intent(appContext, NtfyListenerService::class.java).apply {
                action = ACTION_STOP
            }
            try {
                appContext.startService(intent)
            } catch (e: Exception) {
                Log.w(TAG, "Service not running or failed to deliver STOP intent cleanly", e)
                AlarmPreferences.setStatus(appContext, "STOPPED", "Listener stopped.")
                appContext.sendBroadcast(
                    Intent(ACTION_STATUS_CHANGED).setPackage(appContext.packageName)
                )
            }
        }
    }

    private val running = AtomicBoolean(false)
    private val streamGeneration = AtomicLong(0L)
    private val seenIds = LinkedHashSet<String>()
    private val mainHandler = Handler(Looper.getMainLooper())
    private val closeExecutor: ExecutorService = Executors.newSingleThreadExecutor { r ->
        Thread(r, "NtfyStreamCloser").apply { isDaemon = true }
    }

    private var workerThread: Thread? = null

    @Volatile
    private var activeConnection: HttpURLConnection? = null

    @Volatile
    private var activeReader: BufferedReader? = null

    @Volatile
    private var lastEventId: String? = null

    @Volatile
    private var activeTopic: String? = null

    override fun onCreate() {
        super.onCreate()
        createNotificationChannels()
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        if (intent?.action == ACTION_STOP) {
            stopEverything(preserveStatus = false)
            return START_NOT_STICKY
        }

        if (intent == null && !AlarmPreferences.isListenerEnabled(this)) {
            stopSelf()
            return START_NOT_STICKY
        }

        val topic = AlarmPreferences.getTopic(this)
        if (activeTopic != topic) {
            activeTopic = topic
            lastEventId = null
            synchronized(seenIds) {
                seenIds.clear()
            }
        }

        AlarmPreferences.setListenerEnabled(this, true)
        promoteToForeground("Listening on ntfy.sh/$topic")
        restartStreamLoop()
        return START_STICKY
    }

    override fun onTimeout(startId: Int, fgsType: Int) {
        Log.w(TAG, "Foreground service dataSync timeout reached (startId=$startId, type=$fgsType)")
        AlarmPreferences.setListenerEnabled(this, false)
        publishStatus("TIMEOUT", "Android paused background sync after 6h limit. Toggle listener to resume.")
        stopEverything(preserveStatus = true)
    }

    override fun onDestroy() {
        stopStreamWorker()
        SunlightAlarmCoordinator.releaseWakeLock()
        closeExecutor.shutdownNow()
        super.onDestroy()
    }

    override fun onBind(intent: Intent?): IBinder? = null

    private fun stopEverything(preserveStatus: Boolean) {
        stopStreamWorker()
        SunlightAlarmCoordinator.releaseWakeLock()
        AlarmPreferences.setListenerEnabled(this, false)
        if (!preserveStatus) {
            publishStatus("STOPPED", "Listener stopped by user.")
        }
        stopForeground(STOP_FOREGROUND_REMOVE)
        stopSelf()
    }

    private fun stopStreamWorker() {
        running.set(false)
        streamGeneration.incrementAndGet()
        val connToClose = activeConnection
        val readerToClose = activeReader
        activeConnection = null
        activeReader = null
        val threadToInterrupt = workerThread
        workerThread = null

        if (connToClose != null || readerToClose != null) {
            try {
                closeExecutor.execute {
                    closeStreamResources(readerToClose, connToClose)
                }
            } catch (e: Exception) {
                Log.w(TAG, "Failed to schedule stream close on executor", e)
            }
        }
        threadToInterrupt?.interrupt()
    }

    private fun restartStreamLoop() {
        stopStreamWorker()
        running.set(true)
        val gen = streamGeneration.incrementAndGet()
        workerThread = Thread({ runSseLoop(gen) }, "NtfySseWorker-$gen").apply {
            isDaemon = true
            start()
        }
    }

    private fun isCurrentWorker(gen: Long): Boolean =
        running.get() && streamGeneration.get() == gen

    private fun runSseLoop(gen: Long) {
        var backoffMs = 1000L

        while (isCurrentWorker(gen)) {
            val topic = AlarmPreferences.getTopic(this)
            var conn: HttpURLConnection? = null
            var reader: BufferedReader? = null
            try {
                publishStatusIfCurrent(gen, "CONNECTING", "Connecting to ntfy.sh/$topic...")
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
                if (!isCurrentWorker(gen)) {
                    closeStreamResources(null, conn)
                    break
                }
                activeConnection = conn

                val code = conn.responseCode
                if (code !in 200..299) {
                    throw IllegalStateException("HTTP $code from ntfy.sh")
                }

                publishStatusIfCurrent(gen, "LISTENING", "Live SSE connected to ntfy.sh/$topic")
                if (isCurrentWorker(gen)) {
                    updateListenerNotification("Live SSE active: ntfy.sh/$topic")
                }
                backoffMs = 1000L

                reader = BufferedReader(InputStreamReader(conn.inputStream, Charsets.UTF_8))
                activeReader = reader
                val dataBuilder = StringBuilder()
                while (isCurrentWorker(gen)) {
                    val line = reader.readLine() ?: break
                    if (line.isEmpty()) {
                        if (dataBuilder.isNotEmpty()) {
                            handleSseData(gen, dataBuilder.toString())
                            dataBuilder.setLength(0)
                        }
                    } else if (line.startsWith("data:")) {
                        if (dataBuilder.isNotEmpty()) dataBuilder.append('\n')
                        dataBuilder.append(line.removePrefix("data:").trim())
                    }
                }
            } catch (_: InterruptedException) {
                break
            } catch (e: Exception) {
                if (!isCurrentWorker(gen)) break
                val msg = e.message ?: e.javaClass.simpleName
                Log.w(TAG, "SSE connection interrupted/failed: $msg", e)
                publishStatusIfCurrent(gen, "RECONNECTING", "Disconnected ($msg). Retrying in ${backoffMs / 1000}s...")
                if (isCurrentWorker(gen)) {
                    updateListenerNotification("Reconnecting in ${backoffMs / 1000}s (ntfy.sh/$topic)")
                }
                try {
                    Thread.sleep(backoffMs)
                } catch (_: InterruptedException) {
                    break
                }
                backoffMs = (backoffMs * 2).coerceAtMost(60000L)
            } finally {
                closeStreamResources(reader, conn)
                if (activeReader === reader) {
                    activeReader = null
                }
                if (activeConnection === conn) {
                    activeConnection = null
                }
            }
        }
    }

    private fun closeStreamResources(reader: BufferedReader?, conn: HttpURLConnection?) {
        if (reader != null) {
            try {
                reader.close()
            } catch (e: Exception) {
                Log.d(TAG, "Ignoring SSE reader close exception: ${e.message}")
            }
        }
        if (conn != null) {
            try {
                conn.disconnect()
            } catch (e: Exception) {
                Log.d(TAG, "Ignoring HttpURLConnection disconnect exception: ${e.message}")
            }
        }
    }

    private fun handleSseData(gen: Long, jsonText: String) {
        if (!isCurrentWorker(gen)) return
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
        publishStatusIfCurrent(gen, "LISTENING", "Alert received at $ts — launching sunlight alarm!")
        triggerSilentSunlightAlarm(payload)
    }

    private fun triggerSilentSunlightAlarm(payload: NtfyAlarmPayload) {
        val session = SunlightAlarmCoordinator.beginAlarmSession(
            context = this,
            title = payload.title,
            message = payload.message,
            checkoutUrl = payload.clickUrl,
            wakeScreen = true
        )

        val alarmIntent = AlarmActivity.createIntent(
            context = this,
            title = session.title,
            message = session.message,
            checkoutUrl = session.checkoutUrl,
            alertId = session.alertId
        )

        val fullScreenPendingIntent = PendingIntent.getActivity(
            this,
            2002,
            alarmIntent,
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE
        )

        val km = getSystemService(Context.KEYGUARD_SERVICE) as KeyguardManager
        val pm = getSystemService(Context.POWER_SERVICE) as PowerManager
        val nm = getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager

        val isLockedOrScreenOff = km.isKeyguardLocked || !pm.isInteractive
        val canOverlay = SunlightOverlayManager.canShowOverlay(this)
        val canFullScreenIntent = Build.VERSION.SDK_INT < Build.VERSION_CODES.UPSIDE_DOWN_CAKE || nm.canUseFullScreenIntent()

        val notifBuilder = NotificationCompat.Builder(this, ALARM_CHANNEL_ID)
            .setSmallIcon(R.drawable.ic_sun_alarm)
            .setContentTitle(session.title)
            .setContentText(session.message)
            .setStyle(NotificationCompat.BigTextStyle().bigText(session.message))
            .setPriority(NotificationCompat.PRIORITY_MAX)
            .setCategory(NotificationCompat.CATEGORY_ALARM)
            .setVisibility(NotificationCompat.VISIBILITY_PUBLIC)
            .setSilent(true)
            .setSound(null)
            .setAutoCancel(true)
            .setContentIntent(fullScreenPendingIntent)

        if (isLockedOrScreenOff || !canOverlay) {
            notifBuilder.setFullScreenIntent(fullScreenPendingIntent, true)
        }

        try {
            nm.notify(NOTIFICATION_ID_ALARM, notifBuilder.build())
        } catch (e: Exception) {
            Log.e(TAG, "Failed to post alarm notification", e)
            publishStatus("ALARM ERROR", "Notification failed: ${e.message ?: e.javaClass.simpleName}")
        }

        if (!isLockedOrScreenOff) {
            if (canOverlay) {
                SunlightOverlayManager.show(
                    context = this,
                    alertId = session.alertId,
                    title = session.title,
                    message = session.message,
                    checkoutUrl = session.checkoutUrl,
                    startedAtMs = session.startedAtMs,
                    onFailureFallback = { startAlarmActivitySafe(alarmIntent) }
                )
            } else {
                startAlarmActivitySafe(alarmIntent)
            }
            return
        }

        if (!canFullScreenIntent) {
            Log.w(TAG, "USE_FULL_SCREEN_INTENT denied on API 34+; launching fallback alarm presentation")
            if (canOverlay) {
                SunlightOverlayManager.show(
                    context = this,
                    alertId = session.alertId,
                    title = session.title,
                    message = session.message,
                    checkoutUrl = session.checkoutUrl,
                    startedAtMs = session.startedAtMs,
                    onFailureFallback = { startAlarmActivitySafe(alarmIntent) }
                )
            } else {
                startAlarmActivitySafe(alarmIntent)
            }
            return
        }

        mainHandler.postDelayed({
            if (SunlightAlarmCoordinator.isAlertActive(session.alertId) &&
                !SunlightAlarmCoordinator.isActivityShowing(session.alertId)
            ) {
                Log.w(TAG, "FullScreenIntent did not open AlarmActivity within ${FSI_FALLBACK_DELAY_MS}ms; triggering fallback")
                if (canOverlay) {
                    SunlightOverlayManager.show(
                        context = this,
                        alertId = session.alertId,
                        title = session.title,
                        message = session.message,
                        checkoutUrl = session.checkoutUrl,
                        startedAtMs = session.startedAtMs,
                        onFailureFallback = { startAlarmActivitySafe(alarmIntent) }
                    )
                } else {
                    startAlarmActivitySafe(alarmIntent)
                }
            }
        }, FSI_FALLBACK_DELAY_MS)
    }

    private fun startAlarmActivitySafe(alarmIntent: Intent) {
        try {
            startActivity(alarmIntent)
        } catch (e: Exception) {
            Log.e(TAG, "Failed to start AlarmActivity directly from background service", e)
            publishStatus(
                "ALARM ERROR",
                "Background activity launch blocked (${e.javaClass.simpleName}). Grant Display Over Apps for instant popups."
            )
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
        try {
            val nm = getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager
            nm.notify(NOTIFICATION_ID_LISTENER, buildListenerNotification(text))
        } catch (e: Exception) {
            Log.w(TAG, "Failed to update listener notification", e)
        }
    }

    private fun publishStatusIfCurrent(gen: Long, status: String, detail: String) {
        if (!isCurrentWorker(gen)) return
        publishStatus(status, detail)
    }

    private fun publishStatus(status: String, detail: String) {
        AlarmPreferences.setStatus(this, status, detail)
        sendBroadcast(Intent(ACTION_STATUS_CHANGED).setPackage(packageName))
    }
}

package com.ticketreservation.sunlightalarm

import android.app.ForegroundServiceStartNotAllowedException
import android.app.KeyguardManager
import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.Context
import android.content.Intent
import android.content.pm.ServiceInfo
import android.net.ConnectivityManager
import android.net.Network
import android.net.NetworkCapabilities
import android.os.Build
import android.os.Handler
import android.os.IBinder
import android.os.Looper
import android.os.PowerManager
import android.util.Log
import androidx.annotation.RequiresApi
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
        private const val CONNECT_TIMEOUT_MS = 15_000
        private const val READ_TIMEOUT_MS = 90_000
        private const val INITIAL_BACKOFF_MS = 1_000L
        private const val MAX_BACKOFF_MS = 60_000L
        private const val OFFLINE_WAIT_MS = 60_000L
        private const val HEALTHY_CONNECTION_MS = 30_000L

        const val ACTION_START = "com.ticketreservation.sunlightalarm.START"
        const val ACTION_STOP = "com.ticketreservation.sunlightalarm.STOP"
        const val ACTION_STATUS_CHANGED = "com.ticketreservation.sunlightalarm.STATUS_CHANGED"

        const val LISTENER_CHANNEL_ID = "ntfy_listener_channel"
        const val ALARM_CHANNEL_ID = "sunlight_alarm_silent_channel"
        const val NOTIFICATION_ID_LISTENER = 1001
        const val NOTIFICATION_ID_ALARM = 2002

        private val serviceRunning = AtomicBoolean(false)

        @Volatile
        private var activeInstance: NtfyListenerService? = null

        fun isRunning(): Boolean =
            serviceRunning.get() && (activeInstance?.isWorkerHealthy() ?: false)

        fun wakeIfRunning() {
            activeInstance?.wakeOrRefreshNetwork()
        }

        fun isIgnoringBatteryOptimizations(context: Context): Boolean {
            val appContext = context.applicationContext
            val pm = appContext.getSystemService(Context.POWER_SERVICE) as? PowerManager ?: return false
            return pm.isIgnoringBatteryOptimizations(appContext.packageName)
        }

        @RequiresApi(Build.VERSION_CODES.S)
        private fun isFgsStartNotAllowedException(error: Exception): Boolean =
            error is ForegroundServiceStartNotAllowedException

        fun startService(context: Context, disableOnFailure: Boolean = true): Boolean =
            startServiceWithOutcome(context, disableOnFailure) == ListenerWatchdogPolicy.ServiceStartOutcome.STARTED

        fun startServiceWithOutcome(
            context: Context,
            disableOnFailure: Boolean = true
        ): ListenerWatchdogPolicy.ServiceStartOutcome {
            val appContext = context.applicationContext
            AlarmPreferences.setListenerEnabled(appContext, true)
            AlarmPreferences.setTopicLocked(appContext, true)
            ListenerWatchdogWorker.ensureScheduled(appContext)
            val intent = Intent(appContext, NtfyListenerService::class.java).apply {
                action = ACTION_START
            }
            return try {
                if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
                    appContext.startForegroundService(intent)
                } else {
                    appContext.startService(intent)
                }
                ListenerRestartReceiver.cancelBackupRestart(appContext)
                ListenerWatchdogPolicy.ServiceStartOutcome.STARTED
            } catch (e: Exception) {
                val isFgsBlocked = Build.VERSION.SDK_INT >= Build.VERSION_CODES.S &&
                    isFgsStartNotAllowedException(e)
                val batteryUnrestricted = isIgnoringBatteryOptimizations(appContext)
                Log.e(
                    TAG,
                    "Failed to start NtfyListenerService (fgsBlocked=$isFgsBlocked, batteryUnrestricted=$batteryUnrestricted)",
                    e
                )
                if (disableOnFailure) {
                    AlarmPreferences.setListenerEnabled(appContext, false)
                    ListenerWatchdogWorker.cancel(appContext)
                }
                val errorDetail = if (disableOnFailure) {
                    "Could not start listener service: ${e.message ?: e.javaClass.simpleName}"
                } else {
                    ListenerWatchdogPolicy.formatBlockedStatusDetail(
                        batteryUnrestricted = batteryUnrestricted,
                        errorName = e.javaClass.simpleName
                    )
                }
                AlarmPreferences.setStatus(appContext, "START ERROR", errorDetail)
                appContext.sendBroadcast(
                    Intent(ACTION_STATUS_CHANGED).setPackage(appContext.packageName)
                )
                if (isFgsBlocked) {
                    ListenerWatchdogPolicy.ServiceStartOutcome.BLOCKED_FGS_NOT_ALLOWED
                } else {
                    ListenerWatchdogPolicy.ServiceStartOutcome.FAILED
                }
            }
        }

        fun stopService(context: Context) {
            val appContext = context.applicationContext
            AlarmPreferences.setListenerEnabled(appContext, false)
            ListenerWatchdogWorker.cancel(appContext)
            if (!isRunning()) {
                AlarmPreferences.setStatus(appContext, "STOPPED", "Listener stopped by user.")
                appContext.sendBroadcast(
                    Intent(ACTION_STATUS_CHANGED).setPackage(appContext.packageName)
                )
                return
            }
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

    private enum class BackoffWaitResult {
        STOPPED,
        ELAPSED,
        WOKEN_BY_NETWORK
    }

    private val running = AtomicBoolean(false)
    private val streamGeneration = AtomicLong(0L)
    private val seenIds = LinkedHashSet<String>()
    private val nonceReplayCache = NonceReplayCache()
    private val cursorTracker = SseCursorTracker()
    private val reconnectLock = Object()
    private val mainHandler = Handler(Looper.getMainLooper())
    private val closeExecutor: ExecutorService = Executors.newSingleThreadExecutor { r ->
        Thread(r, "NtfyStreamCloser").apply { isDaemon = true }
    }

    private var workerThread: Thread? = null
    private var connectivityManager: ConnectivityManager? = null
    private var defaultNetworkCallback: ConnectivityManager.NetworkCallback? = null

    @Volatile
    private var activeConnection: HttpURLConnection? = null

    @Volatile
    private var activeReader: BufferedReader? = null

    @Volatile
    private var activeConnectionNetwork: Network? = null

    @Volatile
    private var reconnectWakeRequested: Boolean = false

    @Volatile
    private var activeTopic: String? = null

    @Volatile
    private var lastListenerNotificationText: String = "Listening for ntfy.sh alerts"

    @Volatile
    private var startForegroundFailed: Boolean = false

    @Volatile
    private var lastDefaultNetworkValidated: Boolean = false

    override fun onCreate() {
        super.onCreate()
        activeInstance = this
        createNotificationChannels()
        val persistedIds = AlarmPreferences.getRecentAlertIds(this)
        synchronized(seenIds) {
            seenIds.clear()
            for (id in persistedIds) {
                seenIds.add(id)
            }
            while (seenIds.size > AlertIdHistory.MAX_MEMORY_IDS) {
                val first = seenIds.first()
                seenIds.remove(first)
            }
        }
        nonceReplayCache.seed(AlarmPreferences.getSeenNonces(this))
        registerDefaultNetworkCallback()
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        startForegroundFailed = false
        if (intent?.action == ACTION_STOP) {
            stopEverything(preserveStatus = false, disableListener = true)
            return START_NOT_STICKY
        }

        if (intent == null && !AlarmPreferences.isListenerEnabled(this)) {
            stopSelf()
            return START_NOT_STICKY
        }

        val topic = AlarmPreferences.getTopic(this)
        val topicChanged = activeTopic != topic
        if (topicChanged) {
            activeTopic = topic
            cursorTracker.reset()
        }

        val alreadyHealthy = !topicChanged && isWorkerHealthy()
        val notifText = if (alreadyHealthy) lastListenerNotificationText else "Listening on ntfy.sh/$topic"
        AlarmPreferences.setListenerEnabled(this, true)
        try {
            promoteToForeground(notifText)
            serviceRunning.set(true)
            ListenerWatchdogWorker.ensureScheduled(this)
            ListenerRestartReceiver.cancelBackupRestart(this)
        } catch (e: Exception) {
            Log.e(TAG, "Failed to promote NtfyListenerService to foreground", e)
            startForegroundFailed = true
            serviceRunning.set(false)
            stopStreamWorker()
            val batteryUnrestricted = isIgnoringBatteryOptimizations(this)
            publishStatus(
                "START ERROR",
                ListenerWatchdogPolicy.formatBlockedStatusDetail(
                    batteryUnrestricted = batteryUnrestricted,
                    errorName = e.javaClass.simpleName
                )
            )
            if (AlarmPreferences.isListenerEnabled(this)) {
                ListenerWatchdogWorker.ensureScheduled(this)
            }
            stopSelf()
            return START_NOT_STICKY
        }

        if (!alreadyHealthy) {
            restartStreamLoop()
        }
        return START_STICKY
    }

    override fun onTaskRemoved(rootIntent: Intent?) {
        super.onTaskRemoved(rootIntent)
        if (ListenerWatchdogPolicy.shouldScheduleImmediateOnTaskRemoved(AlarmPreferences.isListenerEnabled(this))) {
            Log.i(TAG, "Task removed from Recents while listener enabled; scheduling watchdog and backup restart")
            ListenerWatchdogWorker.ensureScheduled(this)
            ListenerWatchdogWorker.scheduleImmediateReconnect(this)
            ListenerRestartReceiver.scheduleBackupRestart(this)
        }
    }

    override fun onTimeout(startId: Int) {
        handleOsTimeout(startId, -1)
    }

    override fun onTimeout(startId: Int, fgsType: Int) {
        handleOsTimeout(startId, fgsType)
    }

    private fun handleOsTimeout(startId: Int, fgsType: Int) {
        Log.w(TAG, "Foreground service timeout reached (startId=$startId, type=$fgsType)")
        publishStatus("TIMEOUT", "Android paused foreground listener (type=$fgsType). Watchdog will resume automatically.")
        stopEverything(preserveStatus = true, disableListener = false)
        if (AlarmPreferences.isListenerEnabled(this)) {
            ListenerWatchdogWorker.ensureScheduled(this)
            ListenerWatchdogWorker.scheduleImmediateReconnect(this)
        }
    }

    override fun onDestroy() {
        val shouldScheduleReconnect = ListenerWatchdogPolicy.shouldScheduleImmediateOnDestroy(
            listenerEnabled = AlarmPreferences.isListenerEnabled(this),
            startForegroundFailed = startForegroundFailed
        )
        serviceRunning.set(false)
        if (activeInstance === this) {
            activeInstance = null
        }
        unregisterDefaultNetworkCallback()
        stopStreamWorker()
        SunlightAlarmCoordinator.releaseWakeLock()
        closeExecutor.shutdown()
        if (shouldScheduleReconnect) {
            Log.w(TAG, "NtfyListenerService destroyed while listener enabled; scheduling WorkManager reconnect")
            ListenerWatchdogWorker.ensureScheduled(this)
            ListenerWatchdogWorker.scheduleImmediateReconnect(this)
        }
        super.onDestroy()
    }

    override fun onBind(intent: Intent?): IBinder? = null

    private fun isWorkerHealthy(): Boolean = running.get() && (workerThread?.isAlive == true)

    private fun stopEverything(preserveStatus: Boolean, disableListener: Boolean = !preserveStatus) {
        serviceRunning.set(false)
        stopStreamWorker()
        SunlightAlarmCoordinator.releaseWakeLock()
        if (disableListener) {
            AlarmPreferences.setListenerEnabled(this, false)
            ListenerWatchdogWorker.cancel(this)
        }
        if (!preserveStatus) {
            publishStatus("STOPPED", "Listener stopped by user.")
        }
        stopForeground(STOP_FOREGROUND_REMOVE)
        stopSelf()
    }

    private fun stopStreamWorker() {
        running.set(false)
        streamGeneration.incrementAndGet()
        synchronized(reconnectLock) {
            reconnectLock.notifyAll()
        }
        val connToClose = activeConnection
        val readerToClose = activeReader
        activeConnection = null
        activeReader = null
        activeConnectionNetwork = null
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

    private fun registerDefaultNetworkCallback() {
        try {
            val cm = getSystemService(Context.CONNECTIVITY_SERVICE) as? ConnectivityManager ?: return
            connectivityManager = cm
            lastDefaultNetworkValidated = cm.activeNetwork?.let { net ->
                val caps = cm.getNetworkCapabilities(net)
                caps != null &&
                    caps.hasCapability(NetworkCapabilities.NET_CAPABILITY_INTERNET) &&
                    caps.hasCapability(NetworkCapabilities.NET_CAPABILITY_VALIDATED)
            } ?: false

            val callback = object : ConnectivityManager.NetworkCallback() {
                override fun onAvailable(network: Network) {
                    if (!running.get()) return
                    val hasActiveConn = activeConnection != null || activeReader != null
                    val shouldInterrupt = ListenerWatchdogPolicy.shouldInterruptActiveSocketOnAvailable(
                        hasActiveConnection = hasActiveConn,
                        activeConnectionNetworkHandle = activeConnectionNetwork?.networkHandle,
                        availableNetworkHandle = network.networkHandle
                    )
                    wakeReconnect()
                    if (shouldInterrupt) {
                        Log.i(TAG, "Default network available/switched; closing stale SSE socket to reconnect")
                        interruptActiveConnection()
                    }
                }

                override fun onCapabilitiesChanged(network: Network, networkCapabilities: NetworkCapabilities) {
                    if (!running.get()) return
                    val hasInternet = networkCapabilities.hasCapability(NetworkCapabilities.NET_CAPABILITY_INTERNET)
                    val isValidated = networkCapabilities.hasCapability(NetworkCapabilities.NET_CAPABILITY_VALIDATED)
                    val shouldWake = ListenerWatchdogPolicy.shouldWakeOnCapabilitiesChanged(
                        wasValidated = lastDefaultNetworkValidated,
                        hasInternet = hasInternet,
                        isValidated = isValidated,
                        hasActiveReader = activeReader != null
                    )
                    lastDefaultNetworkValidated = hasInternet && isValidated
                    if (shouldWake) {
                        Log.i(TAG, "Default network became validated; waking SSE reconnect")
                        wakeReconnect()
                    }
                }

                override fun onLost(network: Network) {
                    if (!running.get()) return
                    lastDefaultNetworkValidated = false
                    val currentConnNetwork = activeConnectionNetwork
                    if (currentConnNetwork == network || currentConnNetwork == null) {
                        Log.w(TAG, "Active default network lost; closing stale SSE socket")
                        interruptActiveConnection()
                    }
                }
            }
            cm.registerDefaultNetworkCallback(callback)
            defaultNetworkCallback = callback
        } catch (e: Exception) {
            Log.w(TAG, "Failed to register default network callback", e)
        }
    }

    private fun hasUsableNetwork(): Boolean {
        val cm = connectivityManager
            ?: (getSystemService(Context.CONNECTIVITY_SERVICE) as? ConnectivityManager)?.also {
                connectivityManager = it
            }
            ?: return true
        val network = cm.activeNetwork ?: return false
        val caps = cm.getNetworkCapabilities(network) ?: return false
        return caps.hasCapability(NetworkCapabilities.NET_CAPABILITY_INTERNET)
    }

    private fun unregisterDefaultNetworkCallback() {
        val cm = connectivityManager
        val callback = defaultNetworkCallback
        defaultNetworkCallback = null
        if (cm != null && callback != null) {
            try {
                cm.unregisterNetworkCallback(callback)
            } catch (e: Exception) {
                Log.d(TAG, "Ignoring network callback unregister error: ${e.message}")
            }
        }
    }

    private fun wakeReconnect() {
        synchronized(reconnectLock) {
            reconnectWakeRequested = true
            reconnectLock.notifyAll()
        }
    }

    private fun wakeOrRefreshNetwork() {
        wakeReconnect()
        val currentActiveNetwork = connectivityManager?.activeNetwork ?: return
        val hasActiveConn = activeConnection != null || activeReader != null
        if (ListenerWatchdogPolicy.shouldInterruptActiveSocketOnAvailable(
                hasActiveConnection = hasActiveConn,
                activeConnectionNetworkHandle = activeConnectionNetwork?.networkHandle,
                availableNetworkHandle = currentActiveNetwork.networkHandle
            )
        ) {
            Log.i(TAG, "Watchdog detected stale SSE network handle; closing socket to reconnect")
            interruptActiveConnection()
        }
    }

    private fun interruptActiveConnection() {
        val connToClose = activeConnection
        val readerToClose = activeReader
        if (connToClose != null || readerToClose != null) {
            try {
                closeExecutor.execute {
                    closeStreamResources(readerToClose, connToClose)
                }
            } catch (e: Exception) {
                Log.d(TAG, "Ignoring network-change close schedule error: ${e.message}")
            }
        }
    }

    private fun waitForBackoffOrWake(gen: Long, delayMs: Long): BackoffWaitResult {
        synchronized(reconnectLock) {
            if (!isCurrentWorker(gen)) return BackoffWaitResult.STOPPED
            if (reconnectWakeRequested) {
                reconnectWakeRequested = false
                return BackoffWaitResult.WOKEN_BY_NETWORK
            }
            try {
                reconnectLock.wait(delayMs)
            } catch (_: InterruptedException) {
                return BackoffWaitResult.STOPPED
            }
            if (!isCurrentWorker(gen)) return BackoffWaitResult.STOPPED
            val woken = reconnectWakeRequested
            reconnectWakeRequested = false
            return if (woken) BackoffWaitResult.WOKEN_BY_NETWORK else BackoffWaitResult.ELAPSED
        }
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
        var backoffMs = INITIAL_BACKOFF_MS

        while (isCurrentWorker(gen)) {
            val topic = AlarmPreferences.getTopic(this)
            var conn: HttpURLConnection? = null
            var reader: BufferedReader? = null
            var connectedAtMs = 0L
            var retryAfterMsOverride: Long? = null

            synchronized(reconnectLock) {
                reconnectWakeRequested = false
            }

            if (!hasUsableNetwork()) {
                Log.i(TAG, "No active internet network; waiting for Wi-Fi or mobile data")
                publishStatusIfCurrent(gen, "RECONNECTING", "Offline — waiting for Wi-Fi or mobile data...")
                if (isCurrentWorker(gen)) {
                    updateListenerNotification("Waiting for Wi-Fi or mobile data...")
                }
                when (waitForBackoffOrWake(gen, OFFLINE_WAIT_MS)) {
                    BackoffWaitResult.STOPPED -> break
                    BackoffWaitResult.WOKEN_BY_NETWORK,
                    BackoffWaitResult.ELAPSED -> backoffMs = INITIAL_BACKOFF_MS
                }
                continue
            }

            try {
                publishStatusIfCurrent(gen, "CONNECTING", "Connecting to ntfy.sh/$topic...")
                val encodedTopic = URLEncoder.encode(topic, "UTF-8").replace("+", "%20")
                val sinceValue = URLEncoder.encode(cursorTracker.buildSinceQueryValue(), "UTF-8")
                val sseUrl = "${AlarmPreferences.DEFAULT_SERVER}/$encodedTopic/sse?since=$sinceValue"

                activeConnectionNetwork = connectivityManager?.activeNetwork
                conn = (URL(sseUrl).openConnection() as HttpURLConnection).apply {
                    requestMethod = "GET"
                    connectTimeout = CONNECT_TIMEOUT_MS
                    readTimeout = READ_TIMEOUT_MS
                    useCaches = false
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
                    if (code == 429 || code == 503) {
                        retryAfterMsOverride = SseCursorTracker.parseRetryAfterMs(conn.getHeaderField("Retry-After"))
                    }
                    throw IllegalStateException("HTTP $code from ntfy.sh")
                }

                connectedAtMs = System.currentTimeMillis()
                publishStatusIfCurrent(gen, "LISTENING", "Live SSE connected to ntfy.sh/$topic")
                if (isCurrentWorker(gen)) {
                    updateListenerNotification("Live SSE active: ntfy.sh/$topic")
                }

                reader = BufferedReader(InputStreamReader(conn.inputStream, Charsets.UTF_8))
                activeReader = reader
                val accumulator = SseLineAccumulator()
                while (isCurrentWorker(gen)) {
                    val line = reader.readLine() ?: break
                    if (backoffMs != INITIAL_BACKOFF_MS &&
                        System.currentTimeMillis() - connectedAtMs >= HEALTHY_CONNECTION_MS
                    ) {
                        backoffMs = INITIAL_BACKOFF_MS
                    }
                    val frame = accumulator.feedLine(line) ?: continue
                    if (frame.event == "message" || frame.event == "keepalive") {
                        backoffMs = INITIAL_BACKOFF_MS
                    }
                    handleSseFrame(gen, frame)
                }

                if (!isCurrentWorker(gen)) break

                val sessionDurationMs = if (connectedAtMs > 0L) System.currentTimeMillis() - connectedAtMs else 0L
                if (sessionDurationMs >= HEALTHY_CONNECTION_MS) {
                    backoffMs = INITIAL_BACKOFF_MS
                }
                Log.i(TAG, "SSE stream closed by server (EOF); reconnecting in ${backoffMs / 1000}s")
                publishStatusIfCurrent(gen, "RECONNECTING", "Stream closed. Reconnecting in ${backoffMs / 1000}s...")
                if (isCurrentWorker(gen)) {
                    updateListenerNotification("Reconnecting in ${backoffMs / 1000}s (ntfy.sh/$topic)")
                }
                when (waitForBackoffOrWake(gen, backoffMs)) {
                    BackoffWaitResult.STOPPED -> break
                    BackoffWaitResult.WOKEN_BY_NETWORK -> backoffMs = INITIAL_BACKOFF_MS
                    BackoffWaitResult.ELAPSED -> backoffMs = (backoffMs * 2).coerceAtMost(MAX_BACKOFF_MS)
                }
            } catch (_: InterruptedException) {
                break
            } catch (e: Exception) {
                if (!isCurrentWorker(gen)) break
                val msg = e.message ?: e.javaClass.simpleName
                val sessionDurationMs = if (connectedAtMs > 0L) System.currentTimeMillis() - connectedAtMs else 0L
                if (sessionDurationMs >= HEALTHY_CONNECTION_MS) {
                    backoffMs = INITIAL_BACKOFF_MS
                }
                val delayMs = (retryAfterMsOverride ?: backoffMs).coerceAtLeast(INITIAL_BACKOFF_MS)
                Log.w(TAG, "SSE connection interrupted/failed: $msg", e)
                publishStatusIfCurrent(gen, "RECONNECTING", "Disconnected ($msg). Retrying in ${delayMs / 1000}s...")
                if (isCurrentWorker(gen)) {
                    updateListenerNotification("Reconnecting in ${delayMs / 1000}s (ntfy.sh/$topic)")
                }
                when (waitForBackoffOrWake(gen, delayMs)) {
                    BackoffWaitResult.STOPPED -> break
                    BackoffWaitResult.WOKEN_BY_NETWORK -> backoffMs = INITIAL_BACKOFF_MS
                    BackoffWaitResult.ELAPSED -> backoffMs = (backoffMs * 2).coerceAtMost(MAX_BACKOFF_MS)
                }
            } finally {
                closeStreamResources(reader, conn)
                if (activeReader === reader) {
                    activeReader = null
                }
                if (activeConnection === conn) {
                    activeConnection = null
                }
                activeConnectionNetwork = null
            }
        }
    }

    private fun closeStreamResources(reader: BufferedReader?, conn: HttpURLConnection?) {
        // Disconnect HttpURLConnection FIRST so any blocked BufferedReader.readLine()
        // unblocks and releases BufferedReader's internal lock before reader.close().
        if (conn != null) {
            try {
                conn.disconnect()
            } catch (e: Exception) {
                Log.d(TAG, "Ignoring HttpURLConnection disconnect exception: ${e.message}")
            }
        }
        if (reader != null) {
            try {
                reader.close()
            } catch (e: Exception) {
                Log.d(TAG, "Ignoring SSE reader close exception: ${e.message}")
            }
        }
    }

    private fun handleSseFrame(gen: Long, frame: SseFrame) {
        if (!isCurrentWorker(gen)) return
        cursorTracker.recordFrame(frame)
        if (!SseCursorTracker.isMessageFrame(frame)) return

        val remotePin = AlarmPreferences.getRemotePin(this)
        val requireSigned = AlarmPreferences.isRequireSignedAlerts(this)
        val payload = NtfyEventFilter.parseAndFilter(
            jsonLine = frame.data,
            remotePin = remotePin,
            requireSignedAlerts = requireSigned,
            replayCache = nonceReplayCache,
            onVerifiedNonce = { nonce -> AlarmPreferences.recordSeenNonce(this, nonce) }
        ) ?: return
        if (payload.id.isNotBlank()) {
            synchronized(seenIds) {
                if (seenIds.contains(payload.id)) return
                seenIds.add(payload.id)
                while (seenIds.size > AlertIdHistory.MAX_MEMORY_IDS) {
                    val first = seenIds.first()
                    seenIds.remove(first)
                }
            }
            AlarmPreferences.recordAlertId(this, payload.id)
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
            .setOnlyAlertOnce(true)
            .setCategory(NotificationCompat.CATEGORY_SERVICE)
            .setForegroundServiceBehavior(NotificationCompat.FOREGROUND_SERVICE_IMMEDIATE)
            .setPriority(NotificationCompat.PRIORITY_LOW)
            .setContentIntent(openMainIntent)
            .build()
    }

    private fun promoteToForeground(text: String) {
        lastListenerNotificationText = text
        val notification = buildListenerNotification(text)
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.UPSIDE_DOWN_CAKE) {
            startForeground(
                NOTIFICATION_ID_LISTENER,
                notification,
                ServiceInfo.FOREGROUND_SERVICE_TYPE_SPECIAL_USE
            )
        } else {
            startForeground(NOTIFICATION_ID_LISTENER, notification)
        }
    }

    private fun updateListenerNotification(text: String) {
        if (text == lastListenerNotificationText) return
        lastListenerNotificationText = text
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

package com.ticketreservation.sunlightalarm

import android.app.ForegroundServiceStartNotAllowedException
import android.app.Notification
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
import android.os.IBinder
import android.os.PowerManager
import android.os.SystemClock
import android.util.Log
import androidx.annotation.RequiresApi
import androidx.core.app.NotificationCompat
import java.io.BufferedReader
import java.io.InputStreamReader
import java.net.HttpURLConnection
import java.net.URL
import java.util.concurrent.ExecutorService
import java.util.concurrent.Executors
import java.util.concurrent.LinkedBlockingQueue
import java.util.concurrent.ScheduledExecutorService
import java.util.concurrent.ThreadPoolExecutor
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicLong

class NtfyListenerService : Service() {

    companion object {
        private const val TAG = "NtfyListenerService"
        private const val CONNECT_TIMEOUT_MS = 15_000
        const val READ_TIMEOUT_MS = ListenerWatchdogPolicy.SSE_READ_TIMEOUT_MS
        private const val INITIAL_BACKOFF_MS = 1_000L
        private const val MAX_BACKOFF_MS = 60_000L
        private const val OFFLINE_WAIT_MS = 60_000L
        private const val HEALTHY_CONNECTION_MS = 30_000L
        private const val KEEPALIVE_PERSIST_INTERVAL_MS = 60_000L

        const val ACTION_START = "com.ticketreservation.sunlightalarm.START"
        const val ACTION_STOP = "com.ticketreservation.sunlightalarm.STOP"
        const val ACTION_STATUS_CHANGED = "com.ticketreservation.sunlightalarm.STATUS_CHANGED"

        const val LISTENER_CHANNEL_ID = "ntfy_listener_channel"
        const val ALARM_CHANNEL_ID = "sunlight_alarm_silent_channel"
        const val SEAT_TRENDS_CHANNEL_ID = "seat_trends_silent_channel"
        const val NOTIFICATION_ID_LISTENER = 1001
        const val NOTIFICATION_ID_ALARM = 2002
        const val NOTIFICATION_ID_TRENDS = 3003

        private val serviceRunning = AtomicBoolean(false)
        private val streamConnected = AtomicBoolean(false)
        private val lastStreamActivityElapsedMs = AtomicLong(0L)
        private val lastKeepaliveElapsedMs = AtomicLong(0L)
        private val lastPersistedKeepaliveEpochMs = AtomicLong(0L)
        private val connectAttemptStartedElapsedMs = AtomicLong(0L)
        private val lastForceDisconnectElapsedMs = AtomicLong(0L)
        private val lastRecoveryPollElapsedMs = AtomicLong(0L)
        private val handoffWakeLock = TimedWakeLock("SunlightAlarm:WatchdogHandoff")

        @Volatile
        private var activeInstance: NtfyListenerService? = null

        fun isRunning(): Boolean =
            serviceRunning.get() && (activeInstance?.isWorkerHealthy() ?: false)

        fun isStreamConnected(): Boolean = isRunning() && streamConnected.get()

        fun isStreamStaleNow(): Boolean = activeInstance?.isCurrentStreamStale() ?: false

        fun getLastKeepaliveAgeMs(context: Context): Long? {
            val inMemoryElapsed = lastKeepaliveElapsedMs.get()
            if (inMemoryElapsed > 0L) {
                return (SystemClock.elapsedRealtime() - inMemoryElapsed).coerceAtLeast(0L)
            }
            val persistedEpoch = AlarmPreferences.getLastKeepaliveEpochMs(context.applicationContext)
            if (persistedEpoch > 0L) {
                return (System.currentTimeMillis() - persistedEpoch).coerceAtLeast(0L)
            }
            return null
        }

        fun acquireHandoffWakeLock(
            context: Context,
            timeoutMs: Long = ListenerWatchdogPolicy.WAKE_LOCK_HANDOFF_TIMEOUT_MS
        ) {
            handoffWakeLock.acquire(context, timeoutMs)
        }

        fun releaseHandoffWakeLock() {
            handoffWakeLock.release()
        }

        fun wakeIfRunning() {
            val instance = activeInstance
            if (instance == null) {
                handoffWakeLock.release()
                return
            }
            instance.wakeOrRefreshNetwork()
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
                ListenerRestartReceiver.ensureWatchdogAlarm(appContext)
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
                } else {
                    ListenerWatchdogWorker.ensureScheduled(appContext)
                    ListenerRestartReceiver.ensureWatchdogAlarm(appContext)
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
            handoffWakeLock.release()
            if (!serviceRunning.get() && activeInstance == null) {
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
                serviceRunning.set(false)
                streamConnected.set(false)
                AlarmPreferences.setStatus(appContext, "STOPPED", "Listener stopped.")
                appContext.sendBroadcast(
                    Intent(ACTION_STATUS_CHANGED).setPackage(appContext.packageName)
                )
            }
        }
    }

    private class TimedWakeLock(private val lockTag: String) {
        private val lock = Any()
        private var wakeLock: PowerManager.WakeLock? = null

        fun acquire(context: Context, timeoutMs: Long = ListenerWatchdogPolicy.WAKE_LOCK_HANDOFF_TIMEOUT_MS) {
            val pm = context.applicationContext.getSystemService(Context.POWER_SERVICE) as? PowerManager ?: return
            synchronized(lock) {
                try {
                    val wl = wakeLock ?: pm.newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, lockTag).apply {
                        setReferenceCounted(false)
                        wakeLock = this
                    }
                    wl.acquire(timeoutMs)
                } catch (e: Exception) {
                    Log.w(TAG, "Failed to acquire $lockTag wake lock", e)
                }
            }
        }

        fun release() {
            synchronized(lock) {
                val wl = wakeLock ?: return
                try {
                    if (wl.isHeld) {
                        wl.release()
                    }
                } catch (e: Exception) {
                    Log.d(TAG, "Ignoring $lockTag wake lock release error: ${e.message}")
                }
            }
        }
    }

    internal class ActiveStreamSlot<C : Any, R : Any, N : Any>(
        private val streamConnected: AtomicBoolean,
        private val connectAttemptStartedElapsedMs: AtomicLong,
        private val lastForceDisconnectElapsedMs: AtomicLong,
        private val lastStreamActivityElapsedMs: AtomicLong
    ) {
        data class Resources<C : Any, R : Any>(val connection: C?, val reader: R?)

        private val lock = Any()
        private val running = AtomicBoolean(false)
        private val generation = AtomicLong(0L)

        @Volatile
        var connection: C? = null
            private set

        @Volatile
        var reader: R? = null
            private set

        @Volatile
        var network: N? = null
            private set

        fun isRunning(): Boolean = running.get()

        fun isCurrentWorker(gen: Long): Boolean = running.get() && generation.get() == gen

        fun startNextGeneration(nowElapsedMs: Long): Long = synchronized(lock) {
            running.set(true)
            lastStreamActivityElapsedMs.set(nowElapsedMs)
            generation.incrementAndGet()
        }

        fun stopAndDrain(): Resources<C, R> = synchronized(lock) {
            running.set(false)
            generation.incrementAndGet()
            streamConnected.set(false)
            connectAttemptStartedElapsedMs.set(0L)
            lastForceDisconnectElapsedMs.set(0L)
            val drained = Resources(connection, reader)
            connection = null
            reader = null
            network = null
            drained
        }

        fun snapshotResources(): Resources<C, R> = synchronized(lock) {
            Resources(connection, reader)
        }

        fun markConnectAttemptStarted(gen: Long, nowElapsedMs: Long): Boolean = synchronized(lock) {
            if (!isCurrentWorker(gen)) return false
            connectAttemptStartedElapsedMs.set(nowElapsedMs)
            true
        }

        fun tryRegisterConnection(gen: Long, conn: C, connNetwork: N?): Boolean = synchronized(lock) {
            if (!isCurrentWorker(gen)) return false
            network = connNetwork
            connection = conn
            true
        }

        fun tryRegisterReader(gen: Long, newReader: R, openElapsedMs: Long): Boolean = synchronized(lock) {
            if (!isCurrentWorker(gen)) return false
            connectAttemptStartedElapsedMs.set(0L)
            lastForceDisconnectElapsedMs.set(0L)
            lastStreamActivityElapsedMs.set(openElapsedMs)
            reader = newReader
            streamConnected.set(true)
            true
        }

        fun releaseIfMatches(conn: C?, rdr: R?) = synchronized(lock) {
            val matchesConn = conn != null && connection === conn
            val matchesReader = rdr != null && reader === rdr
            if (matchesConn || matchesReader) {
                streamConnected.set(false)
                connectAttemptStartedElapsedMs.set(0L)
            }
            if (matchesReader) {
                reader = null
            }
            if (matchesConn) {
                connection = null
                network = null
            }
        }
    }

    private enum class BackoffWaitResult {
        STOPPED,
        ELAPSED,
        WOKEN_BY_NETWORK
    }

    private val streamSlot = ActiveStreamSlot<HttpURLConnection, BufferedReader, Network>(
        streamConnected = streamConnected,
        connectAttemptStartedElapsedMs = connectAttemptStartedElapsedMs,
        lastForceDisconnectElapsedMs = lastForceDisconnectElapsedMs,
        lastStreamActivityElapsedMs = lastStreamActivityElapsedMs
    )
    private val cursorTracker = SseCursorTracker()
    private val reconnectLock = Object()
    private val ioWakeLock = TimedWakeLock("SunlightAlarm:SseConnect")
    private val eventWakeLock = TimedWakeLock("SunlightAlarm:SseEvent")
    private val closeExecutor: ExecutorService = ThreadPoolExecutor(
        0,
        4,
        30L,
        TimeUnit.SECONDS,
        LinkedBlockingQueue(16),
        { r -> Thread(r, "NtfyStreamCloser").apply { isDaemon = true } },
        ThreadPoolExecutor.DiscardOldestPolicy()
    )
    private val heartbeatExecutor: ScheduledExecutorService = Executors.newSingleThreadScheduledExecutor { r ->
        Thread(r, "NtfyHeartbeat").apply { isDaemon = true }
    }

    private val workerLifecycleLock = Any()

    @Volatile
    private var workerThread: Thread? = null
    private var connectivityManager: ConnectivityManager? = null
    private var defaultNetworkCallback: ConnectivityManager.NetworkCallback? = null

    @Volatile
    private var reconnectWakeRequested: Boolean = false

    @Volatile
    private var activeTopic: String? = null

    @Volatile
    private var activeServer: String? = null

    @Volatile
    private var activeTokenHash: String? = null

    @Volatile
    private var lastListenerNotificationText: String = "Listening for ntfy.sh alerts"

    @Volatile
    private var startForegroundFailed: Boolean = false

    @Volatile
    private var lastDefaultNetworkValidated: Boolean = false

    override fun onCreate() {
        super.onCreate()
        activeInstance = this
        SunlightAlarmDispatcher.ensureNotificationChannels(this)
        registerDefaultNetworkCallback()
        try {
            heartbeatExecutor.scheduleWithFixedDelay(
                { runInProcessHeartbeat() },
                ListenerWatchdogPolicy.IN_PROCESS_HEARTBEAT_INTERVAL_MS,
                ListenerWatchdogPolicy.IN_PROCESS_HEARTBEAT_INTERVAL_MS,
                TimeUnit.MILLISECONDS
            )
        } catch (e: Exception) {
            Log.w(TAG, "Failed to schedule in-process heartbeat", e)
        }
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
        val server = AlarmPreferences.getNtfyServer(this)
        val serverHost = NtfyHttpHelper.formatServerHost(server)
        val tokenHash = AlarmPreferences.getNtfyToken(this).let {
            if (it.isEmpty()) "" else CryptoAuth.sha256Hex(it)
        }
        val endpointChanged = activeTopic != topic || activeServer != server
        val tokenChanged = activeTokenHash != tokenHash
        if (endpointChanged) {
            activeTopic = topic
            activeServer = server
            cursorTracker.reset()
            lastRecoveryPollElapsedMs.set(0L)
        }
        if (tokenChanged) {
            activeTokenHash = tokenHash
        }

        val alreadyHealthy = !endpointChanged && !tokenChanged && isWorkerHealthy()
        val notifText = if (alreadyHealthy) lastListenerNotificationText else "Listening on $serverHost/$topic"
        AlarmPreferences.setListenerEnabled(this, true)
        try {
            promoteToForeground(notifText)
            serviceRunning.set(true)
            ListenerWatchdogWorker.ensureScheduled(this)
            ListenerRestartReceiver.cancelBackupRestart(this)
            ListenerRestartReceiver.ensureWatchdogAlarm(this)
        } catch (e: Exception) {
            Log.e(TAG, "Failed to promote NtfyListenerService to foreground", e)
            startForegroundFailed = true
            serviceRunning.set(false)
            stopStreamWorker()
            handoffWakeLock.release()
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
                ListenerWatchdogWorker.scheduleImmediateReconnect(
                    this,
                    initialDelayMs = ListenerWatchdogPolicy.FGS_BLOCKED_RETRY_DELAY_MS
                )
                ListenerRestartReceiver.ensureWatchdogAlarm(this)
                ListenerRestartReceiver.scheduleBackupRestart(
                    this,
                    ListenerWatchdogPolicy.FGS_BLOCKED_RETRY_DELAY_MS
                )
            }
            stopSelf()
            return START_NOT_STICKY
        }

        if (!alreadyHealthy) {
            restartStreamLoop()
        } else {
            handoffWakeLock.release()
        }
        return START_STICKY
    }

    override fun onTaskRemoved(rootIntent: Intent?) {
        super.onTaskRemoved(rootIntent)
        if (ListenerWatchdogPolicy.shouldScheduleImmediateOnTaskRemoved(AlarmPreferences.isListenerEnabled(this))) {
            Log.i(TAG, "Task removed from Recents while listener enabled; scheduling watchdog and backup restart")
            ListenerWatchdogWorker.ensureScheduled(this)
            ListenerWatchdogWorker.scheduleImmediateReconnect(this)
            ListenerRestartReceiver.ensureWatchdogAlarm(this)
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
            ListenerRestartReceiver.ensureWatchdogAlarm(this)
            ListenerRestartReceiver.scheduleBackupRestart(this)
        }
    }

    override fun onDestroy() {
        val shouldScheduleReconnect = ListenerWatchdogPolicy.shouldScheduleImmediateOnDestroy(
            listenerEnabled = AlarmPreferences.isListenerEnabled(this),
            startForegroundFailed = startForegroundFailed
        )
        serviceRunning.set(false)
        streamConnected.set(false)
        lastStreamActivityElapsedMs.set(0L)
        lastKeepaliveElapsedMs.set(0L)
        connectAttemptStartedElapsedMs.set(0L)
        lastForceDisconnectElapsedMs.set(0L)
        if (activeInstance === this) {
            activeInstance = null
        }
        unregisterDefaultNetworkCallback()
        stopStreamWorker()
        ioWakeLock.release()
        eventWakeLock.release()
        handoffWakeLock.release()
        SunlightAlarmCoordinator.releaseWakeLock()
        heartbeatExecutor.shutdownNow()
        closeExecutor.shutdown()
        if (shouldScheduleReconnect) {
            Log.w(TAG, "NtfyListenerService destroyed while listener enabled; scheduling WorkManager and AlarmManager reconnect")
            ListenerWatchdogWorker.ensureScheduled(this)
            ListenerWatchdogWorker.scheduleImmediateReconnect(this)
            ListenerRestartReceiver.ensureWatchdogAlarm(this)
            ListenerRestartReceiver.scheduleBackupRestart(this)
        }
        super.onDestroy()
    }

    override fun onBind(intent: Intent?): IBinder? = null

    private fun isWorkerHealthy(): Boolean = streamSlot.isRunning() && (workerThread?.isAlive == true)

    private fun isCurrentStreamStale(): Boolean = ListenerWatchdogPolicy.isStreamStale(
        hasUsableNetwork = hasUsableNetwork(),
        hasActiveReader = streamSlot.reader != null,
        lastStreamActivityElapsedMs = lastStreamActivityElapsedMs.get(),
        nowElapsedMs = SystemClock.elapsedRealtime()
    )

    private fun stopEverything(preserveStatus: Boolean, disableListener: Boolean = !preserveStatus) {
        serviceRunning.set(false)
        stopStreamWorker()
        ioWakeLock.release()
        eventWakeLock.release()
        handoffWakeLock.release()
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

    private fun stopStreamWorkerLocked(): Pair<ActiveStreamSlot.Resources<HttpURLConnection, BufferedReader>, Thread?> {
        val drained = streamSlot.stopAndDrain()
        synchronized(reconnectLock) {
            reconnectLock.notifyAll()
        }
        val threadToInterrupt = workerThread
        workerThread = null
        return drained to threadToInterrupt
    }

    private fun cleanupDrainedStream(
        drained: ActiveStreamSlot.Resources<HttpURLConnection, BufferedReader>,
        threadToInterrupt: Thread?
    ) {
        val (connToClose, readerToClose) = drained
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

    private fun stopStreamWorker() {
        val (drained, threadToInterrupt) = synchronized(workerLifecycleLock) {
            stopStreamWorkerLocked()
        }
        cleanupDrainedStream(drained, threadToInterrupt)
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
                    if (!streamSlot.isRunning()) return
                    val (snapConn, snapReader) = streamSlot.snapshotResources()
                    val hasActiveConn = snapConn != null || snapReader != null
                    val shouldInterrupt = ListenerWatchdogPolicy.shouldInterruptActiveSocketOnAvailable(
                        hasActiveConnection = hasActiveConn,
                        activeConnectionNetworkHandle = streamSlot.network?.networkHandle,
                        availableNetworkHandle = network.networkHandle
                    ) || isCurrentStreamStale()
                    wakeReconnect()
                    if (shouldInterrupt) {
                        Log.i(TAG, "Default network available/switched or stream stale; closing SSE socket to reconnect")
                        ioWakeLock.acquire(this@NtfyListenerService)
                        interruptActiveConnection()
                    }
                }

                override fun onCapabilitiesChanged(network: Network, networkCapabilities: NetworkCapabilities) {
                    if (!streamSlot.isRunning()) return
                    val hasInternet = networkCapabilities.hasCapability(NetworkCapabilities.NET_CAPABILITY_INTERNET)
                    val isValidated = networkCapabilities.hasCapability(NetworkCapabilities.NET_CAPABILITY_VALIDATED)
                    val streamStale = isCurrentStreamStale()
                    val shouldWake = ListenerWatchdogPolicy.shouldWakeOnCapabilitiesChanged(
                        wasValidated = lastDefaultNetworkValidated,
                        hasInternet = hasInternet,
                        isValidated = isValidated,
                        hasActiveReader = streamSlot.reader != null,
                        streamStale = streamStale
                    )
                    lastDefaultNetworkValidated = hasInternet && isValidated
                    if (shouldWake) {
                        Log.i(TAG, "Default network became validated (stale=$streamStale); refreshing SSE connection")
                        wakeOrRefreshNetwork()
                    }
                }

                override fun onLost(network: Network) {
                    if (!streamSlot.isRunning()) return
                    lastDefaultNetworkValidated = false
                    val currentConnNetwork = streamSlot.network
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

    private fun currentActiveNetworkHandle(): Long? {
        val cm = connectivityManager
            ?: (getSystemService(Context.CONNECTIVITY_SERVICE) as? ConnectivityManager)?.also {
                connectivityManager = it
            }
        return cm?.activeNetwork?.networkHandle
    }

    private fun wakeReconnect() {
        synchronized(reconnectLock) {
            reconnectWakeRequested = true
            reconnectLock.notifyAll()
        }
    }

    private fun runInProcessHeartbeat() {
        try {
            if (!AlarmPreferences.isListenerEnabled(this) || !serviceRunning.get()) {
                return
            }
            ListenerWatchdogWorker.ensureScheduled(this)
            ListenerRestartReceiver.ensureWatchdogAlarm(this)
            wakeOrRefreshNetwork()
        } catch (t: Throwable) {
            Log.w(TAG, "In-process heartbeat check encountered error", t)
        }
    }

    private fun wakeOrRefreshNetwork() {
        val nowElapsed = SystemClock.elapsedRealtime()
        val (snapConn, snapReader) = streamSlot.snapshotResources()
        val action = ListenerWatchdogPolicy.evaluateWakeAction(
            hasUsableNetwork = hasUsableNetwork(),
            workerAlive = isWorkerHealthy(),
            hasActiveConnection = snapConn != null,
            hasActiveReader = snapReader != null,
            activeConnectionNetworkHandle = streamSlot.network?.networkHandle,
            currentNetworkHandle = currentActiveNetworkHandle(),
            lastStreamActivityElapsedMs = lastStreamActivityElapsedMs.get(),
            connectAttemptStartedElapsedMs = connectAttemptStartedElapsedMs.get(),
            nowElapsedMs = nowElapsed,
            lastForceDisconnectElapsedMs = lastForceDisconnectElapsedMs.get()
        )
        when (action) {
            ListenerWatchdogPolicy.WakeAction.NONE -> {
                handoffWakeLock.release()
            }
            ListenerWatchdogPolicy.WakeAction.WAKE_BACKOFF -> {
                handoffWakeLock.acquire(this)
                wakeReconnect()
            }
            ListenerWatchdogPolicy.WakeAction.INTERRUPT_AND_RECONNECT -> {
                handoffWakeLock.acquire(this)
                lastForceDisconnectElapsedMs.compareAndSet(0L, nowElapsed)
                Log.i(TAG, "Watchdog detected stale/switched SSE socket; forcing reconnect")
                wakeReconnect()
                interruptActiveConnection()
            }
            ListenerWatchdogPolicy.WakeAction.RESTART_LOOP -> {
                handoffWakeLock.acquire(this)
                Log.w(TAG, "Watchdog detected wedged SSE worker/connect; restarting SSE worker loop")
                restartStreamLoop()
            }
        }
    }

    private fun interruptActiveConnection() {
        val (connToClose, readerToClose) = streamSlot.snapshotResources()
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
        val (drained, oldThread) = synchronized(workerLifecycleLock) {
            val stopped = stopStreamWorkerLocked()
            val gen = streamSlot.startNextGeneration(SystemClock.elapsedRealtime())
            workerThread = Thread({ runSseLoop(gen) }, "NtfySseWorker-$gen").apply {
                isDaemon = true
                start()
            }
            stopped
        }
        cleanupDrainedStream(drained, oldThread)
    }

    private fun isCurrentWorker(gen: Long): Boolean = streamSlot.isCurrentWorker(gen)

    private fun recordKeepaliveActivity(persistImmediately: Boolean) {
        val nowElapsed = SystemClock.elapsedRealtime()
        lastStreamActivityElapsedMs.set(nowElapsed)
        lastKeepaliveElapsedMs.set(nowElapsed)
        val nowEpoch = System.currentTimeMillis()
        val prevPersisted = lastPersistedKeepaliveEpochMs.get()
        if (persistImmediately || nowEpoch - prevPersisted >= KEEPALIVE_PERSIST_INTERVAL_MS) {
            if (persistImmediately) {
                lastPersistedKeepaliveEpochMs.set(nowEpoch)
                AlarmPreferences.setLastKeepaliveEpochMs(this, nowEpoch)
            } else if (lastPersistedKeepaliveEpochMs.compareAndSet(prevPersisted, nowEpoch)) {
                AlarmPreferences.setLastKeepaliveEpochMs(this, nowEpoch)
            }
        }
    }

    private fun runSseLoop(gen: Long) {
        var backoffMs = INITIAL_BACKOFF_MS
        var startupRecoveryPollDone = false

        while (isCurrentWorker(gen)) {
            val topic = AlarmPreferences.getTopic(this)
            val server = AlarmPreferences.getNtfyServer(this)
            val serverHost = NtfyHttpHelper.formatServerHost(server)
            val ntfyToken = AlarmPreferences.getNtfyToken(this)
            var conn: HttpURLConnection? = null
            var reader: BufferedReader? = null
            var connectedAtMs = 0L
            var retryAfterMsOverride: Long? = null

            synchronized(reconnectLock) {
                reconnectWakeRequested = false
            }

            if (!hasUsableNetwork()) {
                handoffWakeLock.release()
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
                if (!streamSlot.markConnectAttemptStarted(gen, SystemClock.elapsedRealtime())) {
                    break
                }
                ioWakeLock.acquire(this)
                handoffWakeLock.release()

                val nowElapsed = SystemClock.elapsedRealtime()
                val keepaliveAge = getLastKeepaliveAgeMs(this)
                if (ListenerWatchdogPolicy.shouldRunRecoveryPollOnReconnect(
                        startupRecoveryPollDone = startupRecoveryPollDone,
                        keepaliveAgeMs = keepaliveAge,
                        lastRecoveryPollElapsedMs = lastRecoveryPollElapsedMs.get(),
                        nowElapsedMs = nowElapsed
                    )
                ) {
                    startupRecoveryPollDone = true
                    lastRecoveryPollElapsedMs.set(nowElapsed)
                    NtfyOneShotPoller.pollMissedAlerts(this, connectTimeoutMs = 5_000, readTimeoutMs = 5_000)
                } else {
                    startupRecoveryPollDone = true
                }
                if (!isCurrentWorker(gen)) break

                publishStatusIfCurrent(gen, "CONNECTING", "Connecting to $serverHost/$topic...")
                val sseUrl = NtfyHttpHelper.buildSseUrl(
                    server = server,
                    topic = topic,
                    since = cursorTracker.buildSinceQueryValue()
                )

                val cm = connectivityManager
                    ?: (getSystemService(Context.CONNECTIVITY_SERVICE) as? ConnectivityManager)?.also {
                        connectivityManager = it
                    }
                val connNetwork = cm?.activeNetwork
                conn = (URL(sseUrl).openConnection() as HttpURLConnection).apply {
                    requestMethod = "GET"
                    connectTimeout = CONNECT_TIMEOUT_MS
                    readTimeout = READ_TIMEOUT_MS
                    useCaches = false
                    setRequestProperty("Accept", "text/event-stream")
                    setRequestProperty("Accept-Encoding", "identity")
                    setRequestProperty("Cache-Control", "no-cache")
                    NtfyHttpHelper.applyBearerAuthHeader(this, ntfyToken)
                }
                if (!streamSlot.tryRegisterConnection(gen, conn, connNetwork)) {
                    break
                }

                val code = conn.responseCode
                if (code !in 200..299) {
                    if (code == 429 || code == 503) {
                        retryAfterMsOverride = SseCursorTracker.parseRetryAfterMs(conn.getHeaderField("Retry-After"))
                    }
                    throw IllegalStateException("HTTP $code from $serverHost")
                }

                connectedAtMs = System.currentTimeMillis()
                publishStatusIfCurrent(gen, "LISTENING", "Live SSE connected to $serverHost/$topic")
                if (isCurrentWorker(gen)) {
                    updateListenerNotification("Live SSE active: $serverHost/$topic")
                }

                reader = BufferedReader(InputStreamReader(conn.inputStream, Charsets.UTF_8))
                if (!streamSlot.tryRegisterReader(gen, reader, SystemClock.elapsedRealtime())) {
                    break
                }
                ioWakeLock.release()

                val accumulator = SseLineAccumulator()
                while (isCurrentWorker(gen)) {
                    val line = reader.readLine() ?: break
                    lastStreamActivityElapsedMs.set(SystemClock.elapsedRealtime())
                    if (line.startsWith(":")) {
                        recordKeepaliveActivity(persistImmediately = false)
                    }
                    if (backoffMs != INITIAL_BACKOFF_MS &&
                        System.currentTimeMillis() - connectedAtMs >= HEALTHY_CONNECTION_MS
                    ) {
                        backoffMs = INITIAL_BACKOFF_MS
                    }
                    val frame = accumulator.feedLine(line) ?: continue
                    if (frame.event == "open" || frame.event == "keepalive" || frame.event == "message") {
                        recordKeepaliveActivity(persistImmediately = frame.event != "keepalive")
                    }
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
                    updateListenerNotification("Reconnecting in ${backoffMs / 1000}s ($serverHost/$topic)")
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
                val msg = CryptoAuth.redactSecrets(e.message ?: e.javaClass.simpleName)
                val sessionDurationMs = if (connectedAtMs > 0L) System.currentTimeMillis() - connectedAtMs else 0L
                if (sessionDurationMs >= HEALTHY_CONNECTION_MS) {
                    backoffMs = INITIAL_BACKOFF_MS
                }
                val delayMs = (retryAfterMsOverride ?: backoffMs).coerceAtLeast(INITIAL_BACKOFF_MS)
                Log.w(TAG, "SSE connection interrupted/failed: $msg")
                publishStatusIfCurrent(gen, "RECONNECTING", "Disconnected ($msg). Retrying in ${delayMs / 1000}s...")
                if (isCurrentWorker(gen)) {
                    updateListenerNotification("Reconnecting in ${delayMs / 1000}s ($serverHost/$topic)")
                }
                when (waitForBackoffOrWake(gen, delayMs)) {
                    BackoffWaitResult.STOPPED -> break
                    BackoffWaitResult.WOKEN_BY_NETWORK -> backoffMs = INITIAL_BACKOFF_MS
                    BackoffWaitResult.ELAPSED -> backoffMs = (backoffMs * 2).coerceAtMost(MAX_BACKOFF_MS)
                }
            } finally {
                ioWakeLock.release()
                streamSlot.releaseIfMatches(conn, reader)
                closeStreamResources(reader, conn)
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
        handleSseData(gen, frame)
    }

    private fun handleSseData(gen: Long, frame: SseFrame) {
        eventWakeLock.acquire(this)
        try {
            if (!isCurrentWorker(gen)) return
            val payload = SunlightAlarmDispatcher.processNtfyJsonLine(
                context = this,
                jsonLine = frame.data,
                maxClockSkewMs = ListenerWatchdogPolicy.SSE_CATCHUP_MAX_CLOCK_SKEW_MS,
                sourceLabel = "SSE"
            ) ?: return
            publishStatusIfCurrent(gen, "LISTENING", "Alert received (${payload.title}) — " +
                if (SunlightAlarmDispatcher.shouldRingAlarm(payload)) "launching sunlight alarm!" else "shown as a silent notification.")
        } finally {
            eventWakeLock.release()
        }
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

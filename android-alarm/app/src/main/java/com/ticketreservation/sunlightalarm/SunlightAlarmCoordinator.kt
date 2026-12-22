package com.ticketreservation.sunlightalarm

import android.app.Activity
import android.app.KeyguardManager
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.Context
import android.content.Intent
import android.media.AudioAttributes
import android.os.Build
import android.os.PowerManager
import android.os.VibrationAttributes
import android.os.VibrationEffect
import android.os.Vibrator
import android.os.VibratorManager
import android.util.Log
import android.widget.Toast
import java.util.concurrent.atomic.AtomicLong

data class ActiveAlarmState(
    val alertId: Long,
    val title: String,
    val message: String,
    val checkoutUrl: String?,
    val startedAtMs: Long
)

/**
 * Coordinates WakeLock, silent heavy vibration, notification dismissal,
 * and Overlay <-> AlarmActivity handoffs so simultaneous triggers never
 * double-vibrate, leak WakeLocks, or race on UI presentation.
 */
object SunlightAlarmCoordinator {

    private const val TAG = "SunlightAlarmCoord"
    private const val WAKE_LOCK_TIMEOUT_MS = 30_000L
    private const val MAX_DISMISSED_ALERT_IDS = 128

    internal interface AlarmActivityHandle {
        val isActivityFinishingOrDestroyed: Boolean
        fun finishAlarmTask()
    }

    internal interface AlarmPlatformBackend {
        fun acquireWakeLock(appContext: Context?)
        fun releaseWakeLock()
        fun startVibration(appContext: Context?, alertId: Long)
        fun cancelVibration()
        fun cancelNotification(appContext: Context?)
        fun dismissOverlay()
        fun cancelPendingFallback(alertId: Long)
        fun finishActivity(activity: AlarmActivityHandle)
        fun isKeyguardLocked(activity: AlarmActivityHandle): Boolean
        fun requestDismissKeyguard(
            activity: AlarmActivityHandle,
            onSucceeded: () -> Unit,
            onError: () -> Unit,
            onCancelled: () -> Unit
        )
        fun launchDistrict(
            appContext: Context?,
            targetUrl: String?,
            activity: AlarmActivityHandle? = null
        )
    }

    internal class AlarmSessionCore(
        private val backend: AlarmPlatformBackend
    ) {
        private val lock = Any()
        private val alertIdGen = AtomicLong(0L)
        private val dismissedAlertIds = LinkedHashSet<Long>()

        @Volatile
        private var activeState: ActiveAlarmState? = null

        @Volatile
        private var activeActivity: AlarmActivityHandle? = null

        @Volatile
        private var keyguardDismissActivity: AlarmActivityHandle? = null

        fun currentState(): ActiveAlarmState? = activeState

        fun isAwaitingKeyguardDismiss(activity: AlarmActivityHandle): Boolean =
            synchronized(lock) { keyguardDismissActivity === activity }

        fun shouldFinishOnResume(activity: AlarmActivityHandle, boundAlertId: Long): Boolean {
            if (isAwaitingKeyguardDismiss(activity)) return false
            return boundAlertId <= 0L || !isAlertActive(boundAlertId)
        }

        fun isAlertDismissed(alertId: Long): Boolean {
            if (alertId <= 0L) return false
            return synchronized(lock) { dismissedAlertIds.contains(alertId) }
        }

        fun isAlertActive(alertId: Long): Boolean {
            val state = synchronized(lock) {
                if (alertId > 0L && dismissedAlertIds.contains(alertId)) {
                    return false
                }
                activeState
            } ?: return false
            return alertId <= 0L || state.alertId == alertId
        }

        fun isActivityShowing(alertId: Long = 0L): Boolean {
            val act = activeActivity ?: return false
            if (act.isActivityFinishingOrDestroyed) return false
            if (alertId > 0L) {
                if (isAlertDismissed(alertId)) return false
                val state = activeState
                if (state != null && state.alertId != alertId) return false
            }
            return true
        }

        fun beginAlarmSession(
            appContext: Context?,
            title: String,
            message: String,
            checkoutUrl: String?,
            wakeScreen: Boolean
        ): ActiveAlarmState {
            val alertId = alertIdGen.incrementAndGet()
            val state = ActiveAlarmState(
                alertId = alertId,
                title = title.ifBlank { "SEAT LOCKED!" },
                message = message.ifBlank {
                    "District ticket alert triggered. Open District to complete payment!"
                },
                checkoutUrl = sanitizeCheckoutUrl(checkoutUrl),
                startedAtMs = System.currentTimeMillis()
            )
            synchronized(lock) {
                activeState = state
            }
            if (wakeScreen) {
                backend.acquireWakeLock(appContext)
            }
            backend.startVibration(appContext, alertId)
            return state
        }

        fun ensureSessionForActivity(
            appContext: Context?,
            incomingAlertId: Long,
            title: String,
            message: String,
            checkoutUrl: String?
        ): ActiveAlarmState? {
            val existing = synchronized(lock) {
                if (incomingAlertId <= 0L || dismissedAlertIds.contains(incomingAlertId)) {
                    return null
                }
                activeState
            }
            if (existing != null && existing.alertId == incomingAlertId) {
                backend.startVibration(appContext, existing.alertId)
                return existing
            }
            return null
        }

        fun registerActivity(activity: AlarmActivityHandle) {
            synchronized(lock) {
                activeActivity = activity
            }
        }

        fun unregisterActivity(
            activity: AlarmActivityHandle,
            boundAlertId: Long,
            isFinishing: Boolean,
            isChangingConfigurations: Boolean,
            appContext: Context? = null
        ) {
            val shouldStop = synchronized(lock) {
                if (activeActivity === activity) {
                    activeActivity = null
                }
                if (keyguardDismissActivity === activity) {
                    keyguardDismissActivity = null
                }
                isFinishing && !isChangingConfigurations && activeState?.alertId == boundAlertId
            }
            if (shouldStop) {
                stopAlarm(appContext, boundAlertId)
            }
        }

        fun stopAlarm(appContext: Context?, expectedAlertId: Long = 0L, finishRegisteredActivity: Boolean = true) {
            val activityToFinish: AlarmActivityHandle?
            val alertIdToDismiss: Long
            synchronized(lock) {
                val current = activeState
                if (expectedAlertId > 0L && current != null && current.alertId != expectedAlertId) {
                    return
                }
                alertIdToDismiss = if (expectedAlertId > 0L) expectedAlertId else current?.alertId ?: 0L
                markDismissedLocked(alertIdToDismiss)
                activeState = null
                activityToFinish = activeActivity
                activeActivity = null
                if (finishRegisteredActivity) {
                    keyguardDismissActivity = null
                }
                backend.cancelVibration()
                backend.releaseWakeLock()
            }

            backend.cancelPendingFallback(alertIdToDismiss)
            backend.cancelNotification(appContext)
            backend.dismissOverlay()

            if (finishRegisteredActivity && activityToFinish != null) {
                backend.finishActivity(activityToFinish)
            }
        }

        fun openDistrictAndStop(
            appContext: Context?,
            checkoutUrl: String?,
            activity: AlarmActivityHandle? = null
        ) {
            val targetUrl = sanitizeCheckoutUrl(checkoutUrl)
            if (activity != null && backend.isKeyguardLocked(activity)) {
                stopAlarm(appContext, finishRegisteredActivity = false)
                synchronized(lock) {
                    keyguardDismissActivity = activity
                }
                backend.requestDismissKeyguard(
                    activity = activity,
                    onSucceeded = {
                        synchronized(lock) {
                            if (keyguardDismissActivity === activity) {
                                keyguardDismissActivity = null
                            }
                        }
                        // Launch from the visible Activity BEFORE finishing it so Android 14/15 BAL permits it.
                        backend.launchDistrict(appContext, targetUrl, activity)
                        backend.finishActivity(activity)
                    },
                    onError = {
                        synchronized(lock) {
                            if (keyguardDismissActivity === activity) {
                                keyguardDismissActivity = null
                            }
                        }
                        backend.launchDistrict(appContext, targetUrl, activity)
                        backend.finishActivity(activity)
                    },
                    onCancelled = {
                        synchronized(lock) {
                            if (keyguardDismissActivity === activity) {
                                keyguardDismissActivity = null
                            }
                        }
                        backend.finishActivity(activity)
                    }
                )
                return
            }

            stopAlarm(appContext, finishRegisteredActivity = (activity == null))
            backend.launchDistrict(appContext, targetUrl, activity)
            if (activity != null) {
                backend.finishActivity(activity)
            }
        }

        private fun markDismissedLocked(alertId: Long) {
            if (alertId <= 0L) return
            dismissedAlertIds.add(alertId)
            while (dismissedAlertIds.size > MAX_DISMISSED_ALERT_IDS) {
                val oldest = dismissedAlertIds.firstOrNull() ?: break
                dismissedAlertIds.remove(oldest)
            }
        }
    }

    private val lock = Any()

    @Volatile
    private var vibratingAlertId: Long = 0L

    private var activeWakeLock: PowerManager.WakeLock? = null
    private var activeVibrator: Vibrator? = null

    private val androidBackend = object : AlarmPlatformBackend {
        override fun acquireWakeLock(appContext: Context?) {
            if (appContext != null) {
                this@SunlightAlarmCoordinator.acquireWakeLock(appContext)
            }
        }

        override fun releaseWakeLock() {
            synchronized(lock) {
                releaseWakeLockLocked()
            }
        }

        override fun startVibration(appContext: Context?, alertId: Long) {
            if (appContext != null) {
                startVibrationForAlert(appContext, alertId)
            }
        }

        override fun cancelVibration() {
            synchronized(lock) {
                vibratingAlertId = 0L
                cancelVibratorLocked()
            }
        }

        override fun cancelNotification(appContext: Context?) {
            if (appContext != null) {
                cancelAlarmNotification(appContext)
            }
        }

        override fun dismissOverlay() {
            SunlightOverlayManager.dismissViewOnly()
        }

        override fun cancelPendingFallback(alertId: Long) {
            SunlightAlarmDispatcher.cancelPendingFallback(alertId)
        }

        override fun finishActivity(activity: AlarmActivityHandle) {
            activity.finishAlarmTask()
        }

        override fun isKeyguardLocked(activity: AlarmActivityHandle): Boolean {
            val androidActivity = activity as? Activity ?: return false
            val km = androidActivity.getSystemService(Context.KEYGUARD_SERVICE) as? KeyguardManager
            return km?.isKeyguardLocked == true
        }

        override fun requestDismissKeyguard(
            activity: AlarmActivityHandle,
            onSucceeded: () -> Unit,
            onError: () -> Unit,
            onCancelled: () -> Unit
        ) {
            val androidActivity = activity as? Activity
            val km = androidActivity?.getSystemService(Context.KEYGUARD_SERVICE) as? KeyguardManager
            if (androidActivity == null || km == null) {
                onSucceeded()
                return
            }
            km.requestDismissKeyguard(
                androidActivity,
                object : KeyguardManager.KeyguardDismissCallback() {
                    override fun onDismissSucceeded() {
                        onSucceeded()
                    }

                    override fun onDismissError() {
                        Log.w(TAG, "Keyguard dismiss error; attempting District launch anyway")
                        onError()
                    }

                    override fun onDismissCancelled() {
                        Log.i(TAG, "User cancelled keyguard unlock before opening District")
                        onCancelled()
                    }
                }
            )
        }

        override fun launchDistrict(
            appContext: Context?,
            targetUrl: String?,
            activity: AlarmActivityHandle?
        ) {
            val androidActivity = (activity as? Activity)?.takeIf { !it.isFinishing && !it.isDestroyed }
            val launchContext = androidActivity ?: appContext ?: return
            val toastContext = appContext ?: launchContext.applicationContext
            launchDistrictIntent(launchContext, toastContext, targetUrl)
        }
    }

    private val core = AlarmSessionCore(androidBackend)

    fun currentState(): ActiveAlarmState? = core.currentState()

    fun isAlertDismissed(alertId: Long): Boolean = core.isAlertDismissed(alertId)

    fun isAlertActive(alertId: Long): Boolean = core.isAlertActive(alertId)

    fun isActivityShowing(alertId: Long = 0L): Boolean = core.isActivityShowing(alertId)

    fun shouldFinishOnResume(activity: AlarmActivity, boundAlertId: Long): Boolean =
        core.shouldFinishOnResume(activity, boundAlertId)

    fun beginAlarmSession(
        context: Context,
        title: String,
        message: String,
        checkoutUrl: String?,
        wakeScreen: Boolean
    ): ActiveAlarmState = core.beginAlarmSession(
        appContext = context.applicationContext,
        title = title,
        message = message,
        checkoutUrl = checkoutUrl,
        wakeScreen = wakeScreen
    )

    fun ensureSessionForActivity(
        context: Context,
        incomingAlertId: Long,
        title: String,
        message: String,
        checkoutUrl: String?
    ): ActiveAlarmState? = core.ensureSessionForActivity(
        appContext = context.applicationContext,
        incomingAlertId = incomingAlertId,
        title = title,
        message = message,
        checkoutUrl = checkoutUrl
    )

    fun registerActivity(activity: AlarmActivity) {
        core.registerActivity(activity)
    }

    fun unregisterActivity(
        activity: AlarmActivity,
        boundAlertId: Long,
        isFinishing: Boolean,
        isChangingConfigurations: Boolean
    ) {
        core.unregisterActivity(
            activity = activity,
            boundAlertId = boundAlertId,
            isFinishing = isFinishing,
            isChangingConfigurations = isChangingConfigurations,
            appContext = activity.applicationContext
        )
    }

    fun stopAlarm(context: Context, expectedAlertId: Long = 0L) {
        core.stopAlarm(context.applicationContext, expectedAlertId)
    }

    fun releaseWakeLock() {
        synchronized(lock) {
            releaseWakeLockLocked()
        }
    }

    fun openDistrictAndStop(
        context: Context,
        checkoutUrl: String?,
        activity: Activity? = null
    ) {
        core.openDistrictAndStop(context.applicationContext, checkoutUrl, activity as? AlarmActivityHandle)
    }

    private fun launchDistrictIntent(launchContext: Context, toastContext: Context, targetUrl: String?) {
        val intents = DistrictDeepLinkHelper.resolveLaunchIntents(launchContext.packageManager, targetUrl)
        var lastError: Exception? = null
        for (intent in intents) {
            try {
                launchContext.startActivity(intent)
                return
            } catch (e: Exception) {
                lastError = e
                Log.w(
                    TAG,
                    "Failed to launch District intent (action=${intent.action}, pkg=${intent.`package`}, data=${intent.data}); trying next fallback",
                    e
                )
            }
        }

        val displayUrl = targetUrl ?: DistrictDeepLinkHelper.DISTRICT_FALLBACK_URL
        Log.e(TAG, "Failed to open District app or browser for: $displayUrl", lastError)
        Toast.makeText(
            toastContext,
            "Unable to open District app or browser (${lastError?.javaClass?.simpleName ?: "UnknownError"})",
            Toast.LENGTH_LONG
        ).show()
    }

    @Suppress("DEPRECATION")
    private fun acquireWakeLock(appContext: Context) {
        synchronized(lock) {
            releaseWakeLockLocked()
            try {
                val pm = appContext.getSystemService(Context.POWER_SERVICE) as PowerManager
                val wl = pm.newWakeLock(
                    PowerManager.FULL_WAKE_LOCK or
                        PowerManager.ACQUIRE_CAUSES_WAKEUP or
                        PowerManager.ON_AFTER_RELEASE,
                    "SunlightAlarm:UrgentWake"
                )
                wl.setReferenceCounted(false)
                wl.acquire(WAKE_LOCK_TIMEOUT_MS)
                activeWakeLock = wl
            } catch (e: Exception) {
                Log.e(TAG, "Failed to acquire WakeLock for sunlight alarm", e)
                AlarmPreferences.setStatus(
                    appContext,
                    "WAKE ERROR",
                    "WakeLock failed: ${e.message ?: e.javaClass.simpleName}"
                )
                appContext.sendBroadcast(
                    Intent(NtfyListenerService.ACTION_STATUS_CHANGED).setPackage(appContext.packageName)
                )
            }
        }
    }

    private fun releaseWakeLockLocked() {
        val wl = activeWakeLock ?: return
        activeWakeLock = null
        try {
            if (wl.isHeld) {
                wl.release()
            }
        } catch (e: Exception) {
            Log.e(TAG, "Failed to release WakeLock cleanly", e)
        }
    }

    @Suppress("DEPRECATION")
    private fun startVibrationForAlert(appContext: Context, alertId: Long) {
        synchronized(lock) {
            if (vibratingAlertId == alertId) {
                return
            }
            cancelVibratorLocked()
            try {
                val vib = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
                    val vm = appContext.getSystemService(Context.VIBRATOR_MANAGER_SERVICE) as VibratorManager
                    vm.defaultVibrator
                } else {
                    appContext.getSystemService(Context.VIBRATOR_SERVICE) as Vibrator
                }
                if (!vib.hasVibrator()) {
                    Log.w(TAG, "Device reports no vibrator hardware")
                    return
                }

                val timings = longArrayOf(0L, 900L, 200L, 900L, 200L)
                val amplitudes = intArrayOf(0, 255, 0, 255, 0)
                val effect = if (vib.hasAmplitudeControl()) {
                    VibrationEffect.createWaveform(timings, amplitudes, 0)
                } else {
                    VibrationEffect.createWaveform(timings, 0)
                }

                if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
                    val attrs = VibrationAttributes.Builder()
                        .setUsage(VibrationAttributes.USAGE_ALARM)
                        .build()
                    vib.vibrate(effect, attrs)
                } else {
                    val attrs = AudioAttributes.Builder()
                        .setUsage(AudioAttributes.USAGE_ALARM)
                        .setContentType(AudioAttributes.CONTENT_TYPE_SONIFICATION)
                        .build()
                    vib.vibrate(effect, attrs)
                }

                activeVibrator = vib
                vibratingAlertId = alertId
            } catch (e: Exception) {
                Log.e(TAG, "Failed to start heavy silent vibration", e)
            }
        }
    }

    private fun cancelVibratorLocked() {
        val vib = activeVibrator
        activeVibrator = null
        if (vib != null) {
            try {
                vib.cancel()
            } catch (e: Exception) {
                Log.w(TAG, "Failed to cancel vibrator cleanly", e)
            }
        }
    }

    private fun cancelAlarmNotification(appContext: Context) {
        try {
            val nm = appContext.getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager
            nm.cancel(NtfyListenerService.NOTIFICATION_ID_ALARM)
        } catch (e: Exception) {
            Log.w(TAG, "Failed to cancel alarm notification", e)
        }
        try {
            val alarmIntent = Intent(appContext, AlarmActivity::class.java)
            val existingPendingIntent = PendingIntent.getActivity(
                appContext,
                NtfyListenerService.NOTIFICATION_ID_ALARM,
                alarmIntent,
                PendingIntent.FLAG_NO_CREATE or PendingIntent.FLAG_IMMUTABLE
            )
            existingPendingIntent?.cancel()
        } catch (e: Exception) {
            Log.w(TAG, "Failed to cancel alarm PendingIntent", e)
        }
    }

    private fun sanitizeCheckoutUrl(raw: String?): String? =
        DistrictDeepLinkHelper.sanitizeTargetUrl(raw)
}

package com.ticketreservation.sunlightalarm

import android.app.Activity
import android.app.KeyguardManager
import android.app.NotificationManager
import android.content.Context
import android.content.Intent
import android.media.AudioAttributes
import android.net.Uri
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
    private const val DISTRICT_PACKAGE = "com.application.zomato.district"
    private const val DISTRICT_FALLBACK_URL = "https://www.district.in"
    private const val WAKE_LOCK_TIMEOUT_MS = 30_000L

    private val lock = Any()
    private val alertIdGen = AtomicLong(0L)

    @Volatile
    private var activeState: ActiveAlarmState? = null

    @Volatile
    private var vibratingAlertId: Long = 0L

    @Volatile
    private var activeActivity: AlarmActivity? = null

    private var activeWakeLock: PowerManager.WakeLock? = null
    private var activeVibrator: Vibrator? = null

    fun currentState(): ActiveAlarmState? = activeState

    fun isAlertActive(alertId: Long): Boolean {
        val state = activeState ?: return false
        return alertId <= 0L || state.alertId == alertId
    }

    fun isActivityShowing(alertId: Long = 0L): Boolean {
        val act = activeActivity ?: return false
        if (act.isFinishing || act.isDestroyed) return false
        if (alertId > 0L) {
            val state = activeState
            if (state != null && state.alertId != alertId) return false
        }
        return true
    }

    fun beginAlarmSession(
        context: Context,
        title: String,
        message: String,
        checkoutUrl: String?,
        wakeScreen: Boolean
    ): ActiveAlarmState {
        val appContext = context.applicationContext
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
            acquireWakeLock(appContext)
        }
        startVibrationForAlert(appContext, alertId)
        return state
    }

    fun ensureSessionForActivity(
        context: Context,
        incomingAlertId: Long,
        title: String,
        message: String,
        checkoutUrl: String?
    ): ActiveAlarmState {
        val appContext = context.applicationContext
        val existing = synchronized(lock) { activeState }
        if (incomingAlertId > 0L && existing != null && existing.alertId == incomingAlertId) {
            startVibrationForAlert(appContext, existing.alertId)
            return existing
        }
        return beginAlarmSession(
            context = appContext,
            title = title,
            message = message,
            checkoutUrl = checkoutUrl,
            wakeScreen = false
        )
    }

    fun registerActivity(activity: AlarmActivity) {
        synchronized(lock) {
            activeActivity = activity
        }
    }

    fun unregisterActivity(activity: AlarmActivity, boundAlertId: Long, isFinishing: Boolean, isChangingConfigurations: Boolean) {
        val shouldStop = synchronized(lock) {
            if (activeActivity === activity) {
                activeActivity = null
            }
            isFinishing && !isChangingConfigurations && activeState?.alertId == boundAlertId
        }
        if (shouldStop) {
            stopAlarm(activity.applicationContext, boundAlertId)
        }
    }

    fun stopAlarm(context: Context, expectedAlertId: Long = 0L) {
        val appContext = context.applicationContext
        val activityToFinish: AlarmActivity?
        synchronized(lock) {
            val current = activeState
            if (expectedAlertId > 0L && current != null && current.alertId != expectedAlertId) {
                return
            }
            activeState = null
            vibratingAlertId = 0L
            activityToFinish = activeActivity
            activeActivity = null
            cancelVibratorLocked()
            releaseWakeLockLocked()
        }

        cancelAlarmNotification(appContext)
        SunlightOverlayManager.dismissViewOnly()

        if (activityToFinish != null && !activityToFinish.isFinishing && !activityToFinish.isDestroyed) {
            activityToFinish.runOnUiThread {
                if (!activityToFinish.isFinishing && !activityToFinish.isDestroyed) {
                    activityToFinish.finish()
                }
            }
        }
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
        val appContext = context.applicationContext
        stopAlarm(appContext)

        val validUrl = sanitizeCheckoutUrl(checkoutUrl) ?: DISTRICT_FALLBACK_URL
        if (activity != null) {
            val km = activity.getSystemService(Context.KEYGUARD_SERVICE) as? KeyguardManager
            if (km != null && km.isKeyguardLocked) {
                km.requestDismissKeyguard(
                    activity,
                    object : KeyguardManager.KeyguardDismissCallback() {
                        override fun onDismissSucceeded() {
                            launchDistrictIntent(appContext, validUrl)
                        }

                        override fun onDismissError() {
                            Log.w(TAG, "Keyguard dismiss error; attempting District launch anyway")
                            launchDistrictIntent(appContext, validUrl)
                        }

                        override fun onDismissCancelled() {
                            Log.i(TAG, "User cancelled keyguard unlock before opening District")
                        }
                    }
                )
                return
            }
        }

        launchDistrictIntent(appContext, validUrl)
    }

    private fun launchDistrictIntent(appContext: Context, validUrl: String) {
        val pm = appContext.packageManager
        val appIntent = pm.getLaunchIntentForPackage(DISTRICT_PACKAGE)?.apply {
            addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
        }
        val webIntent = Intent(Intent.ACTION_VIEW, Uri.parse(validUrl)).apply {
            addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
        }

        if (appIntent != null) {
            try {
                appContext.startActivity(appIntent)
                return
            } catch (e: Exception) {
                Log.e(TAG, "Failed to launch District app package $DISTRICT_PACKAGE; falling back to URL", e)
            }
        }

        try {
            appContext.startActivity(webIntent)
        } catch (e: Exception) {
            Log.e(TAG, "Failed to open fallback District URL: $validUrl", e)
            Toast.makeText(
                appContext,
                "Unable to open District app or browser (${e.javaClass.simpleName})",
                Toast.LENGTH_LONG
            ).show()
        }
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
    }

    private fun sanitizeCheckoutUrl(raw: String?): String? {
        val trimmed = raw?.trim().orEmpty()
        return trimmed.takeIf {
            it.startsWith("https://", ignoreCase = true) ||
                it.startsWith("http://", ignoreCase = true)
        }
    }
}

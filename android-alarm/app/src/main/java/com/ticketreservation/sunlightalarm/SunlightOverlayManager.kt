package com.ticketreservation.sunlightalarm

import android.app.KeyguardManager
import android.content.Context
import android.content.Intent
import android.graphics.PixelFormat
import android.os.Build
import android.os.Handler
import android.os.Looper
import android.provider.Settings
import android.util.Log
import android.view.ContextThemeWrapper
import android.view.Gravity
import android.view.LayoutInflater
import android.view.View
import android.view.WindowManager
import java.util.concurrent.atomic.AtomicLong

object SunlightOverlayManager {

    private const val TAG = "SunlightOverlayManager"

    private val mainHandler = Handler(Looper.getMainLooper())
    private val showGeneration = AtomicLong(0L)

    private var windowManager: WindowManager? = null
    private var overlayView: View? = null
    private var controller: SunlightAlarmController? = null

    fun canShowOverlay(context: Context): Boolean = Settings.canDrawOverlays(context)

    fun show(
        context: Context,
        alertId: Long,
        title: String,
        message: String,
        checkoutUrl: String?,
        startedAtMs: Long,
        onFailureFallback: (() -> Unit)? = null
    ) {
        val appContext = context.applicationContext
        if (!SunlightAlarmCoordinator.isAlertActive(alertId)) {
            Log.d(TAG, "Skipped overlay show for inactive/dismissed alertId=$alertId")
            return
        }
        if (!Settings.canDrawOverlays(appContext)) {
            Log.w(TAG, "SYSTEM_ALERT_WINDOW permission not granted; triggering fallback")
            onFailureFallback?.invoke()
            return
        }

        val myGen = showGeneration.incrementAndGet()
        mainHandler.post {
            if (showGeneration.get() != myGen) {
                Log.d(TAG, "Skipped stale overlay show request (gen=$myGen)")
                return@post
            }
            if (!SunlightAlarmCoordinator.isAlertActive(alertId)) {
                Log.d(TAG, "Skipped overlay show on main thread for inactive/dismissed alertId=$alertId")
                return@post
            }
            if (SunlightAlarmCoordinator.isActivityShowing(alertId)) {
                Log.d(TAG, "AlarmActivity already active for alertId=$alertId; skipping overlay")
                return@post
            }
            val km = appContext.getSystemService(Context.KEYGUARD_SERVICE) as? KeyguardManager
            if (km?.isKeyguardLocked == true) {
                Log.d(TAG, "Keyguard locked; skipping TYPE_APPLICATION_OVERLAY and triggering fallback")
                onFailureFallback?.invoke()
                return@post
            }

            removeViewOnlyInternal()

            try {
                val wm = appContext.getSystemService(Context.WINDOW_SERVICE) as WindowManager
                val themedContext = ContextThemeWrapper(appContext, R.style.Theme_SunlightAlarm_FullScreen)
                val view = LayoutInflater.from(themedContext).inflate(R.layout.activity_alarm, null, false)

                @Suppress("DEPRECATION")
                val layoutType = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
                    WindowManager.LayoutParams.TYPE_APPLICATION_OVERLAY
                } else {
                    WindowManager.LayoutParams.TYPE_PHONE
                }

                @Suppress("DEPRECATION")
                val params = WindowManager.LayoutParams(
                    WindowManager.LayoutParams.MATCH_PARENT,
                    WindowManager.LayoutParams.MATCH_PARENT,
                    layoutType,
                    WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON or
                        WindowManager.LayoutParams.FLAG_SHOW_WHEN_LOCKED or
                        WindowManager.LayoutParams.FLAG_TURN_SCREEN_ON or
                        WindowManager.LayoutParams.FLAG_LAYOUT_IN_SCREEN,
                    PixelFormat.TRANSLUCENT
                ).apply {
                    gravity = Gravity.TOP or Gravity.START
                    screenBrightness = WindowManager.LayoutParams.BRIGHTNESS_OVERRIDE_FULL
                    WindowInsetsHelper.applyDisplayCutoutMode(this)
                    if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.R) {
                        fitInsetsTypes = 0
                    }
                }

                val alarmRoot = view.findViewById<View>(R.id.alarmRoot) ?: view
                WindowInsetsHelper.applySystemAndCutoutPadding(alarmRoot)

                val ctrl = SunlightAlarmController(appContext, view, activity = null) {
                    dismissViewOnly()
                }

                wm.addView(view, params)
                windowManager = wm
                overlayView = view
                controller = ctrl
                ctrl.start(alertId, title, message, checkoutUrl, startedAtMs)
            } catch (e: Exception) {
                Log.e(TAG, "Failed to display TYPE_APPLICATION_OVERLAY sunlight alarm", e)
                removeViewOnlyInternal()
                AlarmPreferences.setStatus(
                    appContext,
                    "OVERLAY ERROR",
                    "Overlay display failed: ${e.message ?: e.javaClass.simpleName}"
                )
                appContext.sendBroadcast(
                    Intent(NtfyListenerService.ACTION_STATUS_CHANGED).setPackage(appContext.packageName)
                )
                onFailureFallback?.invoke()
            }
        }
    }

    /**
     * Dismisses the overlay UI when handing off presentation to AlarmActivity
     * without stopping active vibration, WakeLock, or notification state.
     */
    fun dismissForActivityHandoff() {
        showGeneration.incrementAndGet()
        dismissViewOnly()
    }

    fun dismissViewOnly() {
        showGeneration.incrementAndGet()
        if (Looper.myLooper() == Looper.getMainLooper()) {
            removeViewOnlyInternal()
        } else {
            mainHandler.post { removeViewOnlyInternal() }
        }
    }

    private fun removeViewOnlyInternal() {
        controller?.stopUi()
        controller = null
        val view = overlayView
        val wm = windowManager
        overlayView = null
        windowManager = null
        if (view != null && wm != null) {
            try {
                wm.removeViewImmediate(view)
            } catch (e: Exception) {
                Log.w(TAG, "Failed to remove sunlight overlay view cleanly", e)
            }
        }
    }
}

package com.ticketreservation.sunlightalarm

import android.content.Context
import android.graphics.PixelFormat
import android.os.Build
import android.os.Handler
import android.os.Looper
import android.provider.Settings
import android.view.ContextThemeWrapper
import android.view.Gravity
import android.view.LayoutInflater
import android.view.View
import android.view.WindowManager

object SunlightOverlayManager {

    private val mainHandler = Handler(Looper.getMainLooper())
    private var windowManager: WindowManager? = null
    private var overlayView: View? = null
    private var controller: SunlightAlarmController? = null

    fun canShowOverlay(context: Context): Boolean = Settings.canDrawOverlays(context)

    fun show(context: Context, title: String, message: String, checkoutUrl: String?) {
        val appContext = context.applicationContext
        if (!Settings.canDrawOverlays(appContext)) return

        mainHandler.post {
            dismissInternal()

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
            }

            val ctrl = SunlightAlarmController(appContext, view) {
                dismiss()
            }

            runCatching {
                wm.addView(view, params)
                windowManager = wm
                overlayView = view
                controller = ctrl
                ctrl.start(title, message, checkoutUrl)
            }.onFailure {
                ctrl.stop()
            }
        }
    }

    fun dismiss() {
        if (Looper.myLooper() == Looper.getMainLooper()) {
            dismissInternal()
        } else {
            mainHandler.post { dismissInternal() }
        }
    }

    private fun dismissInternal() {
        controller?.stop()
        controller = null
        val view = overlayView
        val wm = windowManager
        if (view != null && wm != null) {
            runCatching { wm.removeViewImmediate(view) }
        }
        overlayView = null
        windowManager = null
    }
}

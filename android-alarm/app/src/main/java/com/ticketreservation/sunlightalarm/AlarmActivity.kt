package com.ticketreservation.sunlightalarm

import android.content.Context
import android.content.Intent
import android.os.Build
import android.os.Bundle
import android.view.View
import android.view.WindowManager
import androidx.appcompat.app.AppCompatActivity
import androidx.core.view.WindowCompat

class AlarmActivity : AppCompatActivity(), SunlightAlarmCoordinator.AlarmActivityHandle {

    companion object {
        private const val EXTRA_TITLE = "extra_title"
        private const val EXTRA_MESSAGE = "extra_message"
        private const val EXTRA_CHECKOUT_URL = "extra_checkout_url"
        private const val EXTRA_ALERT_ID = "extra_alert_id"

        fun createIntent(
            context: Context,
            title: String,
            message: String,
            checkoutUrl: String?,
            alertId: Long = 0L
        ): Intent = Intent(context, AlarmActivity::class.java).apply {
            flags = Intent.FLAG_ACTIVITY_NEW_TASK or
                Intent.FLAG_ACTIVITY_CLEAR_TOP or
                Intent.FLAG_ACTIVITY_SINGLE_TOP
            putExtra(EXTRA_TITLE, title)
            putExtra(EXTRA_MESSAGE, message)
            putExtra(EXTRA_CHECKOUT_URL, checkoutUrl ?: "")
            putExtra(EXTRA_ALERT_ID, alertId)
        }
    }

    private lateinit var controller: SunlightAlarmController
    private var boundAlertId: Long = 0L

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        SunlightOverlayManager.dismissForActivityHandoff()
        SunlightAlarmCoordinator.registerActivity(this)
        configureLockscreenAndMaxBrightness()
        setContentView(R.layout.activity_alarm)
        WindowCompat.getInsetsController(window, window.decorView).apply {
            isAppearanceLightStatusBars = true
            isAppearanceLightNavigationBars = true
        }

        val alarmRoot = findViewById<View>(R.id.alarmRoot)
        WindowInsetsHelper.applySystemAndCutoutPadding(alarmRoot)

        controller = SunlightAlarmController(this, alarmRoot, activity = this) {
            if (!isFinishing && !isDestroyed) {
                finishAndRemoveTask()
            }
        }
        applyIntentContent(intent)
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        SunlightOverlayManager.dismissForActivityHandoff()
        SunlightAlarmCoordinator.registerActivity(this)
        setIntent(intent)
        applyIntentContent(intent)
    }

    override val isActivityFinishingOrDestroyed: Boolean
        get() = isFinishing || isDestroyed

    override fun finishAlarmTask() {
        if (!isFinishing && !isDestroyed) {
            runOnUiThread {
                if (!isFinishing && !isDestroyed) {
                    finishAndRemoveTask()
                }
            }
        }
    }

    override fun onResume() {
        super.onResume()
        if (boundAlertId <= 0L || !SunlightAlarmCoordinator.isAlertActive(boundAlertId)) {
            if (!isFinishing && !isDestroyed) {
                finishAndRemoveTask()
            }
        }
    }

    override fun onDestroy() {
        if (::controller.isInitialized) {
            controller.stopUi()
        }
        SunlightAlarmCoordinator.unregisterActivity(
            activity = this,
            boundAlertId = boundAlertId,
            isFinishing = isFinishing,
            isChangingConfigurations = isChangingConfigurations
        )
        super.onDestroy()
    }

    @Suppress("DEPRECATION")
    private fun configureLockscreenAndMaxBrightness() {
        WindowCompat.setDecorFitsSystemWindows(window, false)
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O_MR1) {
            setShowWhenLocked(true)
            setTurnScreenOn(true)
        } else {
            window.addFlags(
                WindowManager.LayoutParams.FLAG_SHOW_WHEN_LOCKED or
                    WindowManager.LayoutParams.FLAG_TURN_SCREEN_ON
            )
        }
        window.addFlags(
            WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON or
                WindowManager.LayoutParams.FLAG_ALLOW_LOCK_WHILE_SCREEN_ON
        )

        window.attributes = window.attributes.apply {
            screenBrightness = WindowManager.LayoutParams.BRIGHTNESS_OVERRIDE_FULL
            WindowInsetsHelper.applyDisplayCutoutMode(this)
        }
    }

    private fun applyIntentContent(intent: Intent?) {
        val incomingAlertId = intent?.getLongExtra(EXTRA_ALERT_ID, 0L) ?: 0L
        if (incomingAlertId > 0L && boundAlertId == incomingAlertId && SunlightAlarmCoordinator.isAlertActive(incomingAlertId)) {
            return
        }

        val title = intent?.getStringExtra(EXTRA_TITLE).orEmpty().ifBlank { "SEAT LOCKED!" }
        val message = intent?.getStringExtra(EXTRA_MESSAGE).orEmpty().ifBlank {
            "District ticket alert triggered. Open District to complete payment!"
        }
        val checkoutUrl = intent?.getStringExtra(EXTRA_CHECKOUT_URL)

        val session = SunlightAlarmCoordinator.ensureSessionForActivity(
            context = this,
            incomingAlertId = incomingAlertId,
            title = title,
            message = message,
            checkoutUrl = checkoutUrl
        )
        if (session == null) {
            if (!isFinishing && !isDestroyed) {
                finishAndRemoveTask()
            }
            return
        }
        boundAlertId = session.alertId
        controller.start(
            alertId = session.alertId,
            title = session.title,
            message = session.message,
            checkoutUrl = session.checkoutUrl,
            startedAtMs = session.startedAtMs
        )
    }
}

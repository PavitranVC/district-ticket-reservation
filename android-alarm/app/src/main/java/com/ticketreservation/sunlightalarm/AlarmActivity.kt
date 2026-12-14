package com.ticketreservation.sunlightalarm

import android.app.KeyguardManager
import android.content.Context
import android.content.Intent
import android.os.Build
import android.os.Bundle
import android.view.WindowManager
import androidx.appcompat.app.AppCompatActivity

class AlarmActivity : AppCompatActivity() {

    companion object {
        private const val EXTRA_TITLE = "extra_title"
        private const val EXTRA_MESSAGE = "extra_message"
        private const val EXTRA_CHECKOUT_URL = "extra_checkout_url"

        fun createIntent(
            context: Context,
            title: String,
            message: String,
            checkoutUrl: String?
        ): Intent = Intent(context, AlarmActivity::class.java).apply {
            flags = Intent.FLAG_ACTIVITY_NEW_TASK or
                Intent.FLAG_ACTIVITY_CLEAR_TOP or
                Intent.FLAG_ACTIVITY_SINGLE_TOP
            putExtra(EXTRA_TITLE, title)
            putExtra(EXTRA_MESSAGE, message)
            putExtra(EXTRA_CHECKOUT_URL, checkoutUrl ?: "")
        }
    }

    private lateinit var controller: SunlightAlarmController

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        SunlightOverlayManager.dismiss()
        configureLockscreenAndMaxBrightness()
        setContentView(R.layout.activity_alarm)

        controller = SunlightAlarmController(this, findViewById(R.id.alarmRoot)) {
            finish()
        }
        applyIntentContent(intent)
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        SunlightOverlayManager.dismiss()
        setIntent(intent)
        applyIntentContent(intent)
    }

    override fun onDestroy() {
        if (::controller.isInitialized) {
            controller.stop()
        }
        super.onDestroy()
    }

    @Suppress("DEPRECATION")
    private fun configureLockscreenAndMaxBrightness() {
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

        val keyguardManager = getSystemService(Context.KEYGUARD_SERVICE) as? KeyguardManager
        keyguardManager?.requestDismissKeyguard(this, null)

        window.attributes = window.attributes.apply {
            screenBrightness = WindowManager.LayoutParams.BRIGHTNESS_OVERRIDE_FULL
        }
    }

    private fun applyIntentContent(intent: Intent?) {
        val title = intent?.getStringExtra(EXTRA_TITLE).orEmpty().ifBlank { "SEAT LOCKED!" }
        val message = intent?.getStringExtra(EXTRA_MESSAGE).orEmpty().ifBlank {
            "District ticket alert triggered. Open District to complete payment!"
        }
        val checkoutUrl = intent?.getStringExtra(EXTRA_CHECKOUT_URL)
        controller.start(title, message, checkoutUrl)
    }
}

package com.ticketreservation.sunlightalarm

import android.animation.ArgbEvaluator
import android.animation.ValueAnimator
import android.app.KeyguardManager
import android.app.NotificationManager
import android.content.Context
import android.content.Intent
import android.graphics.Color
import android.media.AudioAttributes
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.os.VibrationAttributes
import android.os.VibrationEffect
import android.os.Vibrator
import android.os.VibratorManager
import android.view.View
import android.view.WindowManager
import android.widget.Button
import android.widget.TextView
import androidx.appcompat.app.AppCompatActivity

class AlarmActivity : AppCompatActivity() {

    companion object {
        private const val EXTRA_TITLE = "extra_title"
        private const val EXTRA_MESSAGE = "extra_message"
        private const val EXTRA_CHECKOUT_URL = "extra_checkout_url"
        private const val DISTRICT_PACKAGE = "com.application.zomato.district"
        private const val DISTRICT_FALLBACK_URL = "https://www.district.in"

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

    private lateinit var rootView: View
    private lateinit var badgeView: TextView
    private lateinit var titleView: TextView
    private lateinit var timerView: TextView
    private lateinit var messageView: TextView

    private var pulseAnimator: ValueAnimator? = null
    private var vibrator: Vibrator? = null
    private var checkoutUrl: String? = null
    private var startedAtMs: Long = 0L

    private val tickerHandler = Handler(Looper.getMainLooper())
    private val tickerRunnable = object : Runnable {
        override fun run() {
            val elapsedSec = ((System.currentTimeMillis() - startedAtMs) / 1000L).coerceAtLeast(0L)
            timerView.text = "SILENT VIBRATION ACTIVE (${elapsedSec}s) • 100% BRIGHTNESS"
            tickerHandler.postDelayed(this, 1000L)
        }
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        configureLockscreenAndMaxBrightness()
        setContentView(R.layout.activity_alarm)

        rootView = findViewById(R.id.alarmRoot)
        badgeView = findViewById(R.id.alarmBadge)
        titleView = findViewById(R.id.alarmTitle)
        timerView = findViewById(R.id.alarmTimer)
        messageView = findViewById(R.id.alarmMessage)

        findViewById<Button>(R.id.openDistrictBtn).setOnClickListener {
            openDistrictAndStop()
        }
        findViewById<Button>(R.id.dismissAlarmBtn).setOnClickListener {
            dismissAlarm()
        }

        applyIntentContent(intent)
        startSunlightPulse()
        startHeavySilentVibration()
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        setIntent(intent)
        applyIntentContent(intent)
        startHeavySilentVibration()
    }

    override fun onDestroy() {
        stopVibrationAndAnimations()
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

        // Force 100% window screen brightness for sunlight visibility
        window.attributes = window.attributes.apply {
            screenBrightness = WindowManager.LayoutParams.BRIGHTNESS_OVERRIDE_FULL
        }
    }

    private fun applyIntentContent(intent: Intent?) {
        val title = intent?.getStringExtra(EXTRA_TITLE).orEmpty().ifBlank { "SEAT LOCKED!" }
        val message = intent?.getStringExtra(EXTRA_MESSAGE).orEmpty().ifBlank {
            "District ticket alert triggered. Open District to complete payment!"
        }
        checkoutUrl = intent?.getStringExtra(EXTRA_CHECKOUT_URL)?.takeIf { it.isNotBlank() }

        val upper = title.uppercase()
        badgeView.text = when {
            upper.contains("CAPTCHA") -> "ACTION NEEDED: CAPTCHA"
            upper.contains("TEST") -> "TEST SUNLIGHT ALARM"
            else -> "SEAT LOCKED — PAY NOW!"
        }
        titleView.text = title
        messageView.text = message

        startedAtMs = System.currentTimeMillis()
        tickerHandler.removeCallbacks(tickerRunnable)
        tickerHandler.post(tickerRunnable)
    }

    private fun startSunlightPulse() {
        pulseAnimator?.cancel()
        val yellow = Color.parseColor("#FFD54F")
        val amber = Color.parseColor("#FFB300")
        val orange = Color.parseColor("#FF6D00")

        pulseAnimator = ValueAnimator.ofObject(ArgbEvaluator(), yellow, amber, orange, amber, yellow).apply {
            duration = 1400L
            repeatCount = ValueAnimator.INFINITE
            addUpdateListener { anim ->
                val color = anim.animatedValue as Int
                rootView.setBackgroundColor(color)
            }
            start()
        }
    }

    @Suppress("DEPRECATION")
    private fun startHeavySilentVibration() {
        vibrator = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
            val vm = getSystemService(Context.VIBRATOR_MANAGER_SERVICE) as VibratorManager
            vm.defaultVibrator
        } else {
            getSystemService(Context.VIBRATOR_SERVICE) as Vibrator
        }

        val vib = vibrator ?: return
        if (!vib.hasVibrator()) return
        vib.cancel()

        // Continuous heavy vibration waveform (0 audio, purely haptic)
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
    }

    private fun stopVibrationAndAnimations() {
        tickerHandler.removeCallbacks(tickerRunnable)
        pulseAnimator?.cancel()
        pulseAnimator = null
        runCatching { vibrator?.cancel() }
        val nm = getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager
        nm.cancel(NtfyListenerService.NOTIFICATION_ID_ALARM)
    }

    private fun openDistrictAndStop() {
        stopVibrationAndAnimations()
        val appIntent = packageManager.getLaunchIntentForPackage(DISTRICT_PACKAGE)
        val targetUri = Uri.parse(checkoutUrl ?: DISTRICT_FALLBACK_URL)
        val webIntent = Intent(Intent.ACTION_VIEW, targetUri).apply {
            addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
        }

        runCatching {
            if (appIntent != null) {
                appIntent.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
                startActivity(appIntent)
            } else {
                startActivity(webIntent)
            }
        }.onFailure {
            runCatching { startActivity(webIntent) }
        }
        finish()
    }

    private fun dismissAlarm() {
        stopVibrationAndAnimations()
        finish()
    }
}

package com.ticketreservation.sunlightalarm

import android.animation.ArgbEvaluator
import android.animation.ValueAnimator
import android.app.NotificationManager
import android.content.Context
import android.content.Intent
import android.graphics.Color
import android.media.AudioAttributes
import android.net.Uri
import android.os.Build
import android.os.Handler
import android.os.Looper
import android.os.VibrationAttributes
import android.os.VibrationEffect
import android.os.Vibrator
import android.os.VibratorManager
import android.view.View
import android.widget.Button
import android.widget.TextView

class SunlightAlarmController(
    private val context: Context,
    private val rootView: View,
    private val onFinish: () -> Unit
) {
    companion object {
        private const val DISTRICT_PACKAGE = "com.application.zomato.district"
        private const val DISTRICT_FALLBACK_URL = "https://www.district.in"
    }

    private val badgeView: TextView = rootView.findViewById(R.id.alarmBadge)
    private val titleView: TextView = rootView.findViewById(R.id.alarmTitle)
    private val timerView: TextView = rootView.findViewById(R.id.alarmTimer)
    private val messageView: TextView = rootView.findViewById(R.id.alarmMessage)
    private val openDistrictBtn: Button = rootView.findViewById(R.id.openDistrictBtn)
    private val dismissAlarmBtn: Button = rootView.findViewById(R.id.dismissAlarmBtn)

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

    init {
        openDistrictBtn.setOnClickListener { openDistrictAndStop() }
        dismissAlarmBtn.setOnClickListener { dismiss() }
    }

    fun start(title: String, message: String, checkoutUrl: String?) {
        this.checkoutUrl = checkoutUrl?.takeIf { it.isNotBlank() }

        val upper = title.uppercase()
        badgeView.text = when {
            upper.contains("CAPTCHA") -> "ACTION NEEDED: CAPTCHA"
            upper.contains("TEST") -> "TEST SUNLIGHT ALARM"
            else -> "SEAT LOCKED — PAY NOW!"
        }
        titleView.text = title.ifBlank { "SEAT LOCKED!" }
        messageView.text = message.ifBlank {
            "District ticket alert triggered. Open District to complete payment!"
        }

        startedAtMs = System.currentTimeMillis()
        tickerHandler.removeCallbacks(tickerRunnable)
        tickerHandler.post(tickerRunnable)

        startSunlightPulse()
        startHeavySilentVibration()
    }

    fun stop() {
        tickerHandler.removeCallbacks(tickerRunnable)
        pulseAnimator?.cancel()
        pulseAnimator = null
        runCatching { vibrator?.cancel() }
        val nm = context.getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager
        nm.cancel(NtfyListenerService.NOTIFICATION_ID_ALARM)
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
                rootView.setBackgroundColor(anim.animatedValue as Int)
            }
            start()
        }
    }

    @Suppress("DEPRECATION")
    private fun startHeavySilentVibration() {
        vibrator = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
            val vm = context.getSystemService(Context.VIBRATOR_MANAGER_SERVICE) as VibratorManager
            vm.defaultVibrator
        } else {
            context.getSystemService(Context.VIBRATOR_SERVICE) as Vibrator
        }

        val vib = vibrator ?: return
        if (!vib.hasVibrator()) return
        vib.cancel()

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

    private fun openDistrictAndStop() {
        stop()
        val pm = context.packageManager
        val appIntent = pm.getLaunchIntentForPackage(DISTRICT_PACKAGE)
        val targetUri = Uri.parse(checkoutUrl ?: DISTRICT_FALLBACK_URL)
        val webIntent = Intent(Intent.ACTION_VIEW, targetUri).apply {
            addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
        }

        runCatching {
            if (appIntent != null) {
                appIntent.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
                context.startActivity(appIntent)
            } else {
                context.startActivity(webIntent)
            }
        }.onFailure {
            runCatching { context.startActivity(webIntent) }
        }
        onFinish()
    }

    private fun dismiss() {
        stop()
        onFinish()
    }
}

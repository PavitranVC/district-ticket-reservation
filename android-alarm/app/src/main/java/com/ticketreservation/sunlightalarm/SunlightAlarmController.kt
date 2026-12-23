package com.ticketreservation.sunlightalarm

import android.animation.ArgbEvaluator
import android.animation.ValueAnimator
import android.app.Activity
import android.content.Context
import android.graphics.Color
import android.os.Handler
import android.os.Looper
import android.view.View
import android.widget.Button
import android.widget.TextView
import android.widget.Toast
import java.util.Locale

class SunlightAlarmController(
    private val context: Context,
    private val rootView: View,
    private val activity: Activity? = null,
    private val onFinish: () -> Unit
) {
    private val badgeView: TextView = rootView.findViewById(R.id.alarmBadge)
    private val titleView: TextView = rootView.findViewById(R.id.alarmTitle)
    private val timerView: TextView = rootView.findViewById(R.id.alarmTimer)
    private val messageView: TextView = rootView.findViewById(R.id.alarmMessage)
    private val openDistrictBtn: Button = rootView.findViewById(R.id.openDistrictBtn)
    private val dismissAlarmBtn: Button = rootView.findViewById(R.id.dismissAlarmBtn)
    private val stopBotBtn: Button = rootView.findViewById(R.id.stopBotBtn)

    private var pulseAnimator: ValueAnimator? = null
    private var checkoutUrl: String? = null
    private var alertId: Long = 0L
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
        stopBotBtn.setOnClickListener { stopBotAndDismiss() }
    }

    companion object {
        internal fun badgeForTitle(title: String): String {
            val upper = title.trim().uppercase(Locale.US)
            return when {
                upper.startsWith("TEST:") -> "TEST SUNLIGHT ALARM"
                upper.contains("BOOKING CONFIRMED") -> "BOOKING CONFIRMED"
                upper.contains("HOLD EXPIRED") -> "HOLD EXPIRED"
                upper.contains("CAPTCHA") -> "ACTION NEEDED: CAPTCHA"
                upper.contains("LOGIN") || upper.contains("LOG IN") || upper.contains("SIGN IN") -> "ACTION NEEDED: LOGIN"
                upper.contains("SEAT LOCKED") -> "SEAT LOCKED — PAY NOW!"
                else -> "TICKET ALERT"
            }
        }
    }

    fun start(
        alertId: Long,
        title: String,
        message: String,
        checkoutUrl: String?,
        startedAtMs: Long = System.currentTimeMillis()
    ) {
        this.alertId = alertId
        this.checkoutUrl = checkoutUrl?.takeIf { it.isNotBlank() }
        this.startedAtMs = startedAtMs

        badgeView.text = badgeForTitle(title)
        titleView.text = title.ifBlank { "SEAT LOCKED!" }
        messageView.text = message.ifBlank {
            "District ticket alert triggered. Open District to complete payment!"
        }

        tickerHandler.removeCallbacks(tickerRunnable)
        tickerHandler.post(tickerRunnable)
        startSunlightPulse()
    }

    fun stopUi() {
        tickerHandler.removeCallbacks(tickerRunnable)
        pulseAnimator?.cancel()
        pulseAnimator = null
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

    private fun openDistrictAndStop() {
        stopUi()
        SunlightAlarmCoordinator.openDistrictAndStop(context, checkoutUrl, activity)
        if (activity == null) {
            onFinish()
        }
    }

    private fun dismiss() {
        stopUi()
        SunlightAlarmCoordinator.stopAlarm(context, 0L)
        onFinish()
    }

    private fun stopBotAndDismiss() {
        val appContext = context.applicationContext
        val pin = AlarmPreferences.getRemotePin(appContext)
        val server = AlarmPreferences.getNtfyServer(appContext)
        val ntfyToken = AlarmPreferences.getNtfyToken(appContext)
        val commandTopic = AlarmPreferences.getCommandTopic(appContext)

        if (pin.isNotEmpty()) {
            RemoteCommandSender.sendCommandAsync(
                server = server,
                commandTopic = commandTopic,
                cmd = "STOP",
                pin = pin,
                ntfyToken = ntfyToken
            ) { result ->
                Handler(Looper.getMainLooper()).post {
                    val msg = if (result.success) {
                        "Sent STOP to $commandTopic"
                    } else {
                        "Stop Bot failed: ${CryptoAuth.redactSecrets(result.message)}"
                    }
                    Toast.makeText(appContext, msg, Toast.LENGTH_SHORT).show()
                }
            }
        } else {
            Toast.makeText(appContext, "Phone key not paired — dismissed alarm", Toast.LENGTH_SHORT).show()
        }

        dismiss()
    }
}

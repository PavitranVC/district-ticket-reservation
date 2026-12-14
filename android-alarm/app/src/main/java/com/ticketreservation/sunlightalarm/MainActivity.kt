package com.ticketreservation.sunlightalarm

import android.Manifest
import android.app.NotificationManager
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.content.pm.PackageManager
import android.graphics.Color
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.os.PowerManager
import android.provider.Settings
import android.util.Log
import android.widget.Button
import android.widget.EditText
import android.widget.TextView
import android.widget.Toast
import androidx.activity.result.contract.ActivityResultContracts
import androidx.appcompat.app.AppCompatActivity
import androidx.appcompat.widget.SwitchCompat
import androidx.core.content.ContextCompat

class MainActivity : AppCompatActivity() {

    companion object {
        private const val TAG = "MainActivity"
    }

    private lateinit var topicInput: EditText
    private lateinit var listenerSwitch: SwitchCompat
    private lateinit var statusBadge: TextView
    private lateinit var statusDetail: TextView
    private lateinit var lastEventText: TextView
    private lateinit var permissionsSummary: TextView
    private lateinit var fixFullScreenBtn: Button
    private lateinit var fixBatteryBtn: Button

    private var updatingSwitchUi = false
    private var statusReceiverRegistered = false

    private val notificationPermissionLauncher = registerForActivityResult(
        ActivityResultContracts.RequestPermission()
    ) { granted ->
        if (granted) {
            saveTopicAndStart()
        } else {
            updatingSwitchUi = true
            listenerSwitch.isChecked = false
            updatingSwitchUi = false
            AlarmPreferences.setListenerEnabled(this, false)
            AlarmPreferences.setStatus(
                this,
                "PERMISSION NEEDED",
                "Grant Notification permission to keep foreground service alive."
            )
            refreshUi()
        }
    }

    private val statusReceiver = object : BroadcastReceiver() {
        override fun onReceive(context: Context?, intent: Intent?) {
            refreshUi()
        }
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setContentView(R.layout.activity_main)

        topicInput = findViewById(R.id.topicInput)
        listenerSwitch = findViewById(R.id.listenerSwitch)
        statusBadge = findViewById(R.id.statusBadge)
        statusDetail = findViewById(R.id.statusDetail)
        lastEventText = findViewById(R.id.lastEventText)
        permissionsSummary = findViewById(R.id.permissionsSummary)
        fixFullScreenBtn = findViewById(R.id.fixFullScreenBtn)
        fixBatteryBtn = findViewById(R.id.fixBatteryBtn)

        topicInput.setText(AlarmPreferences.getTopic(this))

        listenerSwitch.setOnCheckedChangeListener { _, isChecked ->
            if (updatingSwitchUi) return@setOnCheckedChangeListener
            if (isChecked) {
                ensureNotificationsAndStart()
            } else {
                NtfyListenerService.stopService(this)
                refreshUi()
            }
        }

        findViewById<Button>(R.id.testAlarmButton).setOnClickListener {
            val sanitizedTopic = saveTopicInputToPrefs()
            val testIntent = AlarmActivity.createIntent(
                context = this,
                title = "TEST: SEAT LOCKED - Dune: Part Three (E7)",
                message = "Theatre: PVR Palazzo - The Nexus Vijaya Mall\nShowtime: 1:05 PM (IMAX 2D)\nTopic: $sanitizedTopic\n\nTap 'Open District' or 'Dismiss' to stop heavy silent vibration.",
                checkoutUrl = "https://www.district.in"
            )
            launchSettingsOrActivity(testIntent, "Unable to launch test alarm screen")
        }

        fixFullScreenBtn.setOnClickListener {
            if (!Settings.canDrawOverlays(this)) {
                val overlayIntent = Intent(
                    Settings.ACTION_MANAGE_OVERLAY_PERMISSION,
                    Uri.parse("package:$packageName")
                )
                launchSettingsOrActivity(overlayIntent, "Unable to open Display Over Apps settings")
                return@setOnClickListener
            }
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.UPSIDE_DOWN_CAKE) {
                val intent = Intent(Settings.ACTION_MANAGE_APP_USE_FULL_SCREEN_INTENT).apply {
                    data = Uri.fromParts("package", packageName, null)
                }
                launchSettingsOrActivity(intent, "Unable to open Lockscreen Full-Screen Intent settings")
            } else {
                val intent = Intent(Settings.ACTION_APP_NOTIFICATION_SETTINGS).apply {
                    putExtra(Settings.EXTRA_APP_PACKAGE, packageName)
                }
                launchSettingsOrActivity(intent, "Unable to open app notification settings")
            }
        }

        fixBatteryBtn.setOnClickListener {
            val intent = Intent(Settings.ACTION_REQUEST_IGNORE_BATTERY_OPTIMIZATIONS).apply {
                data = Uri.parse("package:$packageName")
            }
            try {
                startActivity(intent)
            } catch (e: Exception) {
                Log.w(TAG, "Direct battery exemption intent unavailable; opening general battery settings", e)
                launchSettingsOrActivity(
                    Intent(Settings.ACTION_IGNORE_BATTERY_OPTIMIZATION_SETTINGS),
                    "Unable to open Battery Optimization settings"
                )
            }
        }

        refreshUi()
    }

    override fun onStart() {
        super.onStart()
        if (!statusReceiverRegistered) {
            ContextCompat.registerReceiver(
                this,
                statusReceiver,
                IntentFilter(NtfyListenerService.ACTION_STATUS_CHANGED),
                ContextCompat.RECEIVER_NOT_EXPORTED
            )
            statusReceiverRegistered = true
        }
        refreshUi()
    }

    override fun onStop() {
        if (statusReceiverRegistered) {
            try {
                unregisterReceiver(statusReceiver)
            } catch (e: IllegalArgumentException) {
                Log.w(TAG, "statusReceiver was already unregistered", e)
            } finally {
                statusReceiverRegistered = false
            }
        }
        super.onStop()
    }

    private fun launchSettingsOrActivity(intent: Intent, errorMessage: String) {
        try {
            startActivity(intent)
        } catch (e: Exception) {
            Log.e(TAG, "$errorMessage (${intent.action})", e)
            Toast.makeText(this, "$errorMessage: ${e.javaClass.simpleName}", Toast.LENGTH_LONG).show()
            AlarmPreferences.setStatus(this, "UI ERROR", "$errorMessage: ${e.message ?: e.javaClass.simpleName}")
            refreshUi()
        }
    }

    private fun saveTopicInputToPrefs(): String {
        val sanitized = AlarmPreferences.setTopic(this, topicInput.text.toString())
        if (topicInput.text.toString() != sanitized) {
            topicInput.setText(sanitized)
            topicInput.setSelection(sanitized.length)
        }
        return sanitized
    }

    private fun ensureNotificationsAndStart() {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            val granted = ContextCompat.checkSelfPermission(
                this,
                Manifest.permission.POST_NOTIFICATIONS
            ) == PackageManager.PERMISSION_GRANTED
            if (!granted) {
                notificationPermissionLauncher.launch(Manifest.permission.POST_NOTIFICATIONS)
                return
            }
        }
        saveTopicAndStart()
    }

    private fun saveTopicAndStart() {
        saveTopicInputToPrefs()
        NtfyListenerService.startService(this)
        refreshUi()
    }

    private fun refreshUi() {
        val status = AlarmPreferences.getStatus(this)
        val detail = AlarmPreferences.getStatusDetail(this)
        val enabled = AlarmPreferences.isListenerEnabled(this)

        updatingSwitchUi = true
        listenerSwitch.isChecked = enabled
        updatingSwitchUi = false

        statusBadge.text = status
        statusBadge.setTextColor(
            when (status) {
                "LISTENING" -> Color.parseColor("#34D399")
                "CONNECTING", "RECONNECTING" -> Color.parseColor("#FFD54F")
                "PERMISSION NEEDED", "START ERROR", "WAKE ERROR", "OVERLAY ERROR", "ALARM ERROR", "UI ERROR", "TIMEOUT" ->
                    Color.parseColor("#F87171")
                else -> Color.parseColor("#CBD5E1")
            }
        )
        statusDetail.text = detail
        lastEventText.text = AlarmPreferences.getLastEvent(this)

        val nm = getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager
        val notifOk = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            ContextCompat.checkSelfPermission(this, Manifest.permission.POST_NOTIFICATIONS) == PackageManager.PERMISSION_GRANTED
        } else {
            true
        }
        val fullScreenOk = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.UPSIDE_DOWN_CAKE) {
            nm.canUseFullScreenIntent()
        } else {
            true
        }
        val overlayOk = Settings.canDrawOverlays(this)
        val pm = getSystemService(Context.POWER_SERVICE) as PowerManager
        val batteryOk = pm.isIgnoringBatteryOptimizations(packageName)

        fixFullScreenBtn.text = when {
            !overlayOk -> "Grant Overlay"
            !fullScreenOk -> "Lockscreen Access"
            else -> "Overlay & Lock OK"
        }

        permissionsSummary.text = buildString {
            append("Notifications: ").append(if (notifOk) "OK" else "GRANT REQUIRED")
            append(" • Display Over Apps: ").append(if (overlayOk) "OK" else "ENABLE BELOW")
            append(" • Lockscreen: ").append(if (fullScreenOk) "OK" else "ENABLE BELOW")
            append(" • Battery: ").append(if (batteryOk) "OK" else "RECOMMENDED")
        }
    }
}

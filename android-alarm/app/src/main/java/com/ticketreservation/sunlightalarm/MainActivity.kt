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
import android.text.Editable
import android.text.InputType
import android.text.TextWatcher
import android.util.Log
import android.widget.Button
import android.widget.EditText
import android.widget.LinearLayout
import android.widget.TextView
import android.widget.Toast
import androidx.activity.result.contract.ActivityResultContracts
import androidx.appcompat.app.AlertDialog
import androidx.appcompat.app.AppCompatActivity
import androidx.appcompat.widget.SwitchCompat
import androidx.core.content.ContextCompat

class MainActivity : AppCompatActivity() {

    companion object {
        private const val TAG = "MainActivity"
    }

    private lateinit var topicInput: EditText
    private lateinit var topicLockBtn: Button
    private lateinit var topicSecurityHint: TextView
    private lateinit var listenerSwitch: SwitchCompat
    private lateinit var statusBadge: TextView
    private lateinit var statusDetail: TextView
    private lateinit var lastEventText: TextView
    private lateinit var permissionsSummary: TextView
    private lateinit var fixFullScreenBtn: Button
    private lateinit var fixBatteryBtn: Button
    private lateinit var remoteTopicHint: TextView
    private lateinit var remotePinInput: EditText
    private lateinit var requireSignedSwitch: SwitchCompat
    private lateinit var remoteStopBtn: Button
    private lateinit var remotePauseBtn: Button
    private lateinit var remoteResumeBtn: Button
    private lateinit var remoteStatusBtn: Button
    private lateinit var remoteFeedbackText: TextView

    private var updatingSwitchUi = false
    private var updatingPinUi = false
    private var updatingSignedUi = false
    private var statusReceiverRegistered = false
    private var remoteReqSeq = 0L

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
        topicLockBtn = findViewById(R.id.topicLockBtn)
        topicSecurityHint = findViewById(R.id.topicSecurityHint)
        listenerSwitch = findViewById(R.id.listenerSwitch)
        statusBadge = findViewById(R.id.statusBadge)
        statusDetail = findViewById(R.id.statusDetail)
        lastEventText = findViewById(R.id.lastEventText)
        permissionsSummary = findViewById(R.id.permissionsSummary)
        fixFullScreenBtn = findViewById(R.id.fixFullScreenBtn)
        fixBatteryBtn = findViewById(R.id.fixBatteryBtn)
        remoteTopicHint = findViewById(R.id.remoteTopicHint)
        remotePinInput = findViewById(R.id.remotePinInput)
        requireSignedSwitch = findViewById(R.id.requireSignedSwitch)
        remoteStopBtn = findViewById(R.id.remoteStopBtn)
        remotePauseBtn = findViewById(R.id.remotePauseBtn)
        remoteResumeBtn = findViewById(R.id.remoteResumeBtn)
        remoteStatusBtn = findViewById(R.id.remoteStatusBtn)
        remoteFeedbackText = findViewById(R.id.remoteFeedbackText)

        topicInput.setText(AlarmPreferences.getTopic(this))
        updatingPinUi = true
        remotePinInput.setText(AlarmPreferences.getRemotePin(this))
        updatingPinUi = false
        updatingSignedUi = true
        requireSignedSwitch.isChecked = AlarmPreferences.isRequireSignedAlerts(this)
        updatingSignedUi = false

        topicInput.addTextChangedListener(object : TextWatcher {
            override fun beforeTextChanged(s: CharSequence?, start: Int, count: Int, after: Int) = Unit
            override fun onTextChanged(s: CharSequence?, start: Int, before: Int, count: Int) = Unit
            override fun afterTextChanged(s: Editable?) {
                val previewTopic = AlarmPreferences.sanitizeTopic(s?.toString().orEmpty())
                remoteTopicHint.text = "Command topic: ${previewTopic}-cmd"
            }
        })

        remotePinInput.addTextChangedListener(object : TextWatcher {
            override fun beforeTextChanged(s: CharSequence?, start: Int, count: Int, after: Int) = Unit
            override fun onTextChanged(s: CharSequence?, start: Int, before: Int, count: Int) = Unit
            override fun afterTextChanged(s: Editable?) {
                if (updatingPinUi) return
                AlarmPreferences.setRemotePin(this@MainActivity, s?.toString().orEmpty())
                updateTopicSecurityHint()
            }
        })

        requireSignedSwitch.setOnCheckedChangeListener { _, isChecked ->
            if (updatingSignedUi) return@setOnCheckedChangeListener
            AlarmPreferences.setRequireSignedAlerts(this, isChecked)
            refreshUi()
        }

        topicLockBtn.setOnClickListener { handleTopicLockToggle() }

        remoteStopBtn.setOnClickListener { sendRemoteCommand("STOP") }
        remotePauseBtn.setOnClickListener { sendRemoteCommand("PAUSE") }
        remoteResumeBtn.setOnClickListener { sendRemoteCommand("RESUME") }
        remoteStatusBtn.setOnClickListener { sendRemoteCommand("STATUS") }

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
            saveRemotePinInputToPrefs()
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
        ensureEnabledListenerRunning()
        refreshUi()
    }

    private fun ensureEnabledListenerRunning() {
        if (!AlarmPreferences.isListenerEnabled(this) || NtfyListenerService.isRunning()) {
            return
        }
        val notifGranted = Build.VERSION.SDK_INT < Build.VERSION_CODES.TIRAMISU ||
            ContextCompat.checkSelfPermission(
                this,
                Manifest.permission.POST_NOTIFICATIONS
            ) == PackageManager.PERMISSION_GRANTED
        if (notifGranted) {
            NtfyListenerService.startService(this, disableOnFailure = false)
        } else {
            AlarmPreferences.setStatus(
                this,
                "PERMISSION NEEDED",
                "Grant Notification permission to keep foreground service alive."
            )
        }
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
        if (AlarmPreferences.isTopicLocked(this)) {
            return AlarmPreferences.getTopic(this)
        }
        val sanitized = AlarmPreferences.setTopic(this, topicInput.text.toString())
        if (topicInput.text.toString() != sanitized) {
            topicInput.setText(sanitized)
            topicInput.setSelection(sanitized.length)
        }
        return sanitized
    }

    private fun saveRemotePinInputToPrefs(): String {
        val currentPin = AlarmPreferences.getRemotePin(this)
        if (AlarmPreferences.isTopicLocked(this) && currentPin.isNotEmpty()) {
            return currentPin
        }
        val cleaned = AlarmPreferences.setRemotePin(this, remotePinInput.text.toString())
        if (remotePinInput.text.toString() != cleaned) {
            updatingPinUi = true
            remotePinInput.setText(cleaned)
            remotePinInput.setSelection(cleaned.length)
            updatingPinUi = false
        }
        return cleaned
    }

    private fun handleTopicLockToggle() {
        val currentlyLocked = AlarmPreferences.isTopicLocked(this)
        if (!currentlyLocked) {
            saveTopicInputToPrefs()
            saveRemotePinInputToPrefs()
            AlarmPreferences.setTopicLocked(this, true)
            refreshUi()
            Toast.makeText(this, "Topic locked", Toast.LENGTH_SHORT).show()
            return
        }

        val savedPin = AlarmPreferences.getRemotePin(this)
        if (savedPin.isEmpty()) {
            AlarmPreferences.setTopicLocked(this, false)
            refreshUi()
            Toast.makeText(this, "Topic unlocked", Toast.LENGTH_SHORT).show()
            return
        }

        val pinField = EditText(this).apply {
            hint = "Enter Remote PIN"
            inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_PASSWORD
            setSingleLine(true)
        }
        val container = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            val pad = (18 * resources.displayMetrics.density).toInt()
            setPadding(pad, pad / 2, pad, 0)
            addView(pinField)
        }

        AlertDialog.Builder(this)
            .setTitle("Unlock Topic")
            .setMessage("Enter Remote PIN to unlock the ntfy.sh topic and security settings.")
            .setView(container)
            .setPositiveButton("Unlock") { _, _ ->
                val entered = pinField.text?.toString().orEmpty().trim()
                if (entered.isNotEmpty() && CryptoAuth.constantTimeEquals(entered, savedPin)) {
                    AlarmPreferences.setTopicLocked(this, false)
                    refreshUi()
                    Toast.makeText(this, "Topic unlocked", Toast.LENGTH_SHORT).show()
                } else {
                    Toast.makeText(this, "Incorrect Remote PIN", Toast.LENGTH_SHORT).show()
                }
            }
            .setNegativeButton("Cancel", null)
            .show()
    }

    private fun sendRemoteCommand(cmd: String) {
        saveTopicInputToPrefs()
        val pin = saveRemotePinInputToPrefs()
        val commandTopic = AlarmPreferences.getCommandTopic(this)
        remoteTopicHint.text = "Command topic: $commandTopic"

        if (pin.isEmpty()) {
            remoteFeedbackText.setTextColor(Color.parseColor("#F87171"))
            remoteFeedbackText.text = "Enter Remote PIN first"
            return
        }

        val reqId = ++remoteReqSeq
        remoteFeedbackText.setTextColor(Color.parseColor("#FFD54F"))
        remoteFeedbackText.text = "Sending $cmd to $commandTopic..."

        RemoteCommandSender.sendCommandAsync(
            server = AlarmPreferences.DEFAULT_SERVER,
            commandTopic = commandTopic,
            cmd = cmd,
            pin = pin
        ) { result ->
            runOnUiThread {
                if (isFinishing || isDestroyed || reqId != remoteReqSeq) return@runOnUiThread
                if (result.success) {
                    remoteFeedbackText.setTextColor(Color.parseColor("#34D399"))
                    remoteFeedbackText.text = "Sent ${result.command} to ${result.commandTopic}"
                } else {
                    remoteFeedbackText.setTextColor(Color.parseColor("#F87171"))
                    remoteFeedbackText.text = "Failed (${result.command}): ${result.message}"
                }
            }
        }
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
        saveRemotePinInputToPrefs()
        AlarmPreferences.setTopicLocked(this, true)
        NtfyListenerService.startService(this)
        refreshUi()
    }

    private fun updateTopicSecurityHint() {
        val locked = AlarmPreferences.isTopicLocked(this)
        val pin = AlarmPreferences.getRemotePin(this)
        val requireSigned = AlarmPreferences.isRequireSignedAlerts(this)

        when {
            pin.isEmpty() -> {
                topicSecurityHint.setTextColor(Color.parseColor("#FBBF24"))
                topicSecurityHint.text = if (locked) {
                    "Topic locked • Unsigned mode (set Remote PIN for HMAC-SHA256 alerts)"
                } else {
                    "Unsigned mode active — set Remote PIN below for HMAC-SHA256 verification"
                }
            }
            !requireSigned -> {
                topicSecurityHint.setTextColor(Color.parseColor("#FBBF24"))
                topicSecurityHint.text = "Remote PIN set, but HMAC-SHA256 alert verification is OFF"
            }
            locked -> {
                topicSecurityHint.setTextColor(Color.parseColor("#34D399"))
                topicSecurityHint.text = "Topic locked • HMAC-SHA256 signed alert verification active"
            }
            else -> {
                topicSecurityHint.setTextColor(Color.parseColor("#34D399"))
                topicSecurityHint.text = "Topic unlocked • HMAC-SHA256 signed alert verification active"
            }
        }
    }

    private fun refreshUi() {
        val status = AlarmPreferences.getStatus(this)
        val detail = AlarmPreferences.getStatusDetail(this)
        val enabled = AlarmPreferences.isListenerEnabled(this)
        val locked = AlarmPreferences.isTopicLocked(this)
        val pin = AlarmPreferences.getRemotePin(this)
        val requireSigned = AlarmPreferences.isRequireSignedAlerts(this)

        updatingSwitchUi = true
        listenerSwitch.isChecked = enabled
        updatingSwitchUi = false

        updatingSignedUi = true
        requireSignedSwitch.isChecked = requireSigned
        updatingSignedUi = false

        topicInput.isEnabled = !locked
        topicInput.alpha = if (locked) 0.55f else 1.0f
        topicLockBtn.text = if (locked) "Unlock Topic" else "Lock Topic"

        val lockSensitivePinControls = locked && pin.isNotEmpty()
        remotePinInput.isEnabled = !lockSensitivePinControls
        remotePinInput.alpha = if (lockSensitivePinControls) 0.55f else 1.0f
        requireSignedSwitch.isEnabled = !lockSensitivePinControls

        updateTopicSecurityHint()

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
        remoteTopicHint.text = "Command topic: ${AlarmPreferences.getCommandTopic(this)}"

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

package com.ticketreservation.sunlightalarm

import android.Manifest
import android.app.ActivityManager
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
import android.os.Handler
import android.os.Looper
import android.os.PowerManager
import android.provider.Settings
import android.text.Editable
import android.text.InputType
import android.text.TextWatcher
import android.util.Log
import android.view.View
import android.view.WindowManager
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
import androidx.core.view.WindowCompat
import com.journeyapps.barcodescanner.ScanContract
import com.journeyapps.barcodescanner.ScanOptions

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
    private lateinit var healthDiagnosticText: TextView
    private lateinit var permissionsSummary: TextView
    private lateinit var fixFullScreenBtn: Button
    private lateinit var fixBatteryBtn: Button
    private lateinit var appInfoSettingsBtn: Button
    private lateinit var notificationBridgeStatusText: TextView
    private lateinit var notificationBridgeBtn: Button
    private lateinit var remoteTopicHint: TextView
    private lateinit var stopAlarmButton: Button
    private lateinit var pairedKeyStatusText: TextView
    private lateinit var scanQrBtn: Button
    private lateinit var pasteKeyBtn: Button
    private lateinit var requireSignedSwitch: SwitchCompat
    private lateinit var strictV2Switch: SwitchCompat
    private lateinit var screenPrivacySwitch: SwitchCompat
    private lateinit var remoteStopBtn: Button
    private lateinit var remotePauseBtn: Button
    private lateinit var remoteResumeBtn: Button
    private lateinit var remoteStatusBtn: Button
    private lateinit var remoteFeedbackText: TextView

    private var updatingSwitchUi = false
    private var updatingSignedUi = false
    private var updatingStrictV2Ui = false
    private var updatingPrivacyUi = false
    private var pasteDialogOpen = false
    private var pasteDialog: AlertDialog? = null
    private var statusReceiverRegistered = false
    private var remoteReqSeq = 0L
    private val healthHandler = Handler(Looper.getMainLooper())
    private val healthTickerRunnable = object : Runnable {
        override fun run() {
            updateHealthDiagnostics()
            healthHandler.postDelayed(this, 1_000L)
        }
    }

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

    private val cameraPermissionLauncher = registerForActivityResult(
        ActivityResultContracts.RequestPermission()
    ) { granted ->
        if (granted) {
            launchQrScanner()
        } else {
            Toast.makeText(
                this,
                "Camera permission denied — use Paste Pairing Key/JSON or pair_phone.py via USB ADB.",
                Toast.LENGTH_LONG
            ).show()
        }
    }

    private val qrScanLauncher = registerForActivityResult(ScanContract()) { result ->
        val rawContents = result?.contents?.trim().orEmpty()
        if (rawContents.isEmpty()) {
            return@registerForActivityResult
        }
        handlePairingInput(rawContents, sourceLabel = "QR scan")
    }

    private val statusReceiver = object : BroadcastReceiver() {
        override fun onReceive(context: Context?, intent: Intent?) {
            refreshUi()
        }
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        WindowCompat.setDecorFitsSystemWindows(window, false)
        setContentView(R.layout.activity_main)
        WindowCompat.getInsetsController(window, window.decorView).apply {
            isAppearanceLightStatusBars = false
            isAppearanceLightNavigationBars = false
        }
        WindowInsetsHelper.applySystemAndCutoutPadding(findViewById<View>(R.id.mainContent), includeIme = true)

        topicInput = findViewById(R.id.topicInput)
        topicLockBtn = findViewById(R.id.topicLockBtn)
        topicSecurityHint = findViewById(R.id.topicSecurityHint)
        listenerSwitch = findViewById(R.id.listenerSwitch)
        statusBadge = findViewById(R.id.statusBadge)
        statusDetail = findViewById(R.id.statusDetail)
        lastEventText = findViewById(R.id.lastEventText)
        healthDiagnosticText = findViewById(R.id.healthDiagnosticText)
        permissionsSummary = findViewById(R.id.permissionsSummary)
        fixFullScreenBtn = findViewById(R.id.fixFullScreenBtn)
        fixBatteryBtn = findViewById(R.id.fixBatteryBtn)
        appInfoSettingsBtn = findViewById(R.id.appInfoSettingsBtn)
        notificationBridgeStatusText = findViewById(R.id.notificationBridgeStatusText)
        notificationBridgeBtn = findViewById(R.id.notificationBridgeBtn)
        remoteTopicHint = findViewById(R.id.remoteTopicHint)
        stopAlarmButton = findViewById(R.id.stopAlarmButton)
        stopAlarmButton.setOnClickListener {
            SunlightAlarmCoordinator.stopAlarm(this, 0L)
            refreshUi()
        }
        pairedKeyStatusText = findViewById(R.id.pairedKeyStatusText)
        scanQrBtn = findViewById(R.id.scanQrBtn)
        pasteKeyBtn = findViewById(R.id.pasteKeyBtn)
        requireSignedSwitch = findViewById(R.id.requireSignedSwitch)
        strictV2Switch = findViewById(R.id.strictV2Switch)
        screenPrivacySwitch = findViewById(R.id.screenPrivacySwitch)
        remoteStopBtn = findViewById(R.id.remoteStopBtn)
        remotePauseBtn = findViewById(R.id.remotePauseBtn)
        remoteResumeBtn = findViewById(R.id.remoteResumeBtn)
        remoteStatusBtn = findViewById(R.id.remoteStatusBtn)
        remoteFeedbackText = findViewById(R.id.remoteFeedbackText)

        topicInput.setText(AlarmPreferences.getTopic(this))
        updatingSignedUi = true
        requireSignedSwitch.isChecked = AlarmPreferences.isRequireSignedAlerts(this)
        updatingSignedUi = false

        updatingStrictV2Ui = true
        strictV2Switch.isChecked = AlarmPreferences.isStrictV2Only(this)
        updatingStrictV2Ui = false

        updatingPrivacyUi = true
        screenPrivacySwitch.isChecked = AlarmPreferences.isScreenPrivacyEnabled(this)
        updatingPrivacyUi = false
        updateSecureWindowFlag()

        topicInput.addTextChangedListener(object : TextWatcher {
            override fun beforeTextChanged(s: CharSequence?, start: Int, count: Int, after: Int) = Unit
            override fun onTextChanged(s: CharSequence?, start: Int, before: Int, count: Int) = Unit
            override fun afterTextChanged(s: Editable?) {
                val previewCmd = AlarmPreferences.formatCommandTopic(s?.toString().orEmpty())
                remoteTopicHint.text = if (previewCmd.isNotEmpty()) {
                    "Command topic: $previewCmd"
                } else {
                    "Command topic: (invalid topic)"
                }
            }
        })

        requireSignedSwitch.setOnCheckedChangeListener { _, isChecked ->
            if (updatingSignedUi) return@setOnCheckedChangeListener
            AlarmPreferences.setRequireSignedAlerts(this, isChecked)
            refreshUi()
        }

        strictV2Switch.setOnCheckedChangeListener { _, isChecked ->
            if (updatingStrictV2Ui) return@setOnCheckedChangeListener
            AlarmPreferences.setStrictV2Only(this, isChecked)
            refreshUi()
        }

        screenPrivacySwitch.setOnCheckedChangeListener { _, isChecked ->
            if (updatingPrivacyUi) return@setOnCheckedChangeListener
            AlarmPreferences.setScreenPrivacyEnabled(this, isChecked)
            updateSecureWindowFlag()
        }

        topicLockBtn.setOnClickListener { handleTopicLockToggle() }
        scanQrBtn.setOnClickListener { startQrPairingFlow() }
        pasteKeyBtn.setOnClickListener { showMaskedPasteDialog() }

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
            val title = "TEST: SEAT LOCKED - Dune: Part Three (E7)"
            val message = "Theatre: PVR Palazzo - The Nexus Vijaya Mall\nShowtime: 1:05 PM (IMAX 2D)\nTopic: $sanitizedTopic\n\nTap 'Open District' or 'Dismiss' to stop heavy silent vibration."
            val session = SunlightAlarmCoordinator.beginAlarmSession(
                context = this,
                title = title,
                message = message,
                checkoutUrl = DistrictDeepLinkHelper.TEST_DUNE_3_URL,
                wakeScreen = true
            )
            refreshUi()
            val testIntent = AlarmActivity.createIntent(
                context = this,
                title = session.title,
                message = session.message,
                checkoutUrl = session.checkoutUrl,
                alertId = session.alertId
            )
            launchSettingsOrActivity(testIntent, "Unable to launch test alarm screen")
        }

        findViewById<Button>(R.id.openSeatTrendsBtn).setOnClickListener {
            launchSettingsOrActivity(
                Intent(this, SeatTrendsActivity::class.java),
                "Unable to open Palazzo Seat Trends"
            )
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
            val pm = getSystemService(Context.POWER_SERVICE) as PowerManager
            if (!pm.isIgnoringBatteryOptimizations(packageName)) {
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
            } else {
                openAppInfoSettings()
            }
        }

        appInfoSettingsBtn.setOnClickListener {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.R && !packageManager.isAutoRevokeWhitelisted) {
                val revokeIntent = Intent(
                    Intent.ACTION_AUTO_REVOKE_PERMISSIONS,
                    Uri.fromParts("package", packageName, null)
                )
                try {
                    startActivity(revokeIntent)
                    return@setOnClickListener
                } catch (e: Exception) {
                    Log.w(TAG, "ACTION_AUTO_REVOKE_PERMISSIONS unavailable; falling back to App Info", e)
                }
            }
            openAppInfoSettings()
        }

        notificationBridgeBtn.setOnClickListener {
            launchSettingsOrActivity(
                Intent(Settings.ACTION_NOTIFICATION_LISTENER_SETTINGS),
                "Unable to open Notification Listener settings"
            )
        }

        refreshUi()
    }

    private fun openAppInfoSettings() {
        val intent = Intent(Settings.ACTION_APPLICATION_DETAILS_SETTINGS).apply {
            data = Uri.fromParts("package", packageName, null)
        }
        launchSettingsOrActivity(intent, "Unable to open App Info settings")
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
        TicketNotificationBridgeService.requestRebindIfGranted(this)
        refreshUi()
        healthHandler.removeCallbacks(healthTickerRunnable)
        healthHandler.post(healthTickerRunnable)
    }

    override fun onResume() {
        super.onResume()
        refreshUi()
    }

    private fun ensureEnabledListenerRunning() {
        if (!AlarmPreferences.isListenerEnabled(this)) {
            return
        }
        ListenerWatchdogWorker.ensureScheduled(this)
        ListenerRestartReceiver.ensureWatchdogAlarm(this)
        if (NtfyListenerService.isRunning()) {
            NtfyListenerService.wakeIfRunning()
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
        healthHandler.removeCallbacks(healthTickerRunnable)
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

    private fun handleTopicLockToggle() {
        val currentlyLocked = AlarmPreferences.isTopicLocked(this)
        if (!currentlyLocked) {
            saveTopicInputToPrefs()
            AlarmPreferences.setTopicLocked(this, true)
            if (AlarmPreferences.isListenerEnabled(this)) {
                NtfyListenerService.startService(this, disableOnFailure = false)
            }
            refreshUi()
            Toast.makeText(this, "Topic locked", Toast.LENGTH_SHORT).show()
        } else {
            AlarmPreferences.setTopicLocked(this, false)
            refreshUi()
            Toast.makeText(this, "Topic unlocked", Toast.LENGTH_SHORT).show()
        }
    }

    private fun startQrPairingFlow() {
        val camGranted = ContextCompat.checkSelfPermission(
            this,
            Manifest.permission.CAMERA
        ) == PackageManager.PERMISSION_GRANTED
        if (camGranted) {
            launchQrScanner()
        } else {
            cameraPermissionLauncher.launch(Manifest.permission.CAMERA)
        }
    }

    private fun launchQrScanner() {
        val options = ScanOptions().apply {
            setDesiredBarcodeFormats(ScanOptions.QR_CODE)
            setPrompt("Scan Firefox 30s Pairing QR")
            setCameraId(0)
            setBeepEnabled(false)
            setBarcodeImageEnabled(false)
            setOrientationLocked(false)
        }
        try {
            qrScanLauncher.launch(options)
        } catch (e: Exception) {
            Log.w(TAG, "QR scanner launch failed", e)
            Toast.makeText(
                this,
                "QR scanner unavailable — use Paste Pairing Key/JSON or USB ADB.",
                Toast.LENGTH_LONG
            ).show()
        }
    }

    private fun updateSecureWindowFlag() {
        val shouldSecure = pasteDialogOpen || AlarmPreferences.isScreenPrivacyEnabled(this)
        if (shouldSecure) {
            window.addFlags(WindowManager.LayoutParams.FLAG_SECURE)
        } else {
            window.clearFlags(WindowManager.LayoutParams.FLAG_SECURE)
        }
    }

    private fun showMaskedPasteDialog() {
        val keyField = EditText(this).apply {
            hint = "{\"v\":2,\"topic\":\"...\",\"key\":\"dtk_...\"} or dtk_..."
            inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_PASSWORD
            setSingleLine(true)
        }
        val container = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            val pad = (18 * resources.displayMetrics.density).toInt()
            setPadding(pad, pad / 2, pad, 0)
            addView(keyField)
        }

        val dialog = AlertDialog.Builder(this)
            .setTitle("Paste Pairing Key/JSON")
            .setMessage("Input is masked and wiped immediately after saving.")
            .setView(container)
            .setPositiveButton("Pair") { _, _ ->
                val raw = keyField.text?.toString().orEmpty().trim()
                keyField.text?.clear()
                if (raw.isNotEmpty()) {
                    handlePairingInput(raw, sourceLabel = "one-time paste")
                }
            }
            .setNeutralButton("Unpair") { _, _ ->
                keyField.text?.clear()
                AlarmPreferences.clearAuthKey(this)
                AlarmPreferences.clearNtfyToken(this)
                AlarmPreferences.clearNtfyServer(this)
                if (AlarmPreferences.isListenerEnabled(this)) {
                    NtfyListenerService.startService(this, disableOnFailure = false)
                }
                refreshUi()
                Toast.makeText(this, "Paired key cleared", Toast.LENGTH_SHORT).show()
            }
            .setNegativeButton("Cancel") { _, _ ->
                keyField.text?.clear()
            }
            .create()

        dialog.window?.setFlags(
            WindowManager.LayoutParams.FLAG_SECURE,
            WindowManager.LayoutParams.FLAG_SECURE
        )
        pasteDialogOpen = true
        updateSecureWindowFlag()
        dialog.setOnDismissListener {
            keyField.text?.clear()
            pasteDialogOpen = false
            pasteDialog = null
            updateSecureWindowFlag()
        }
        pasteDialog = dialog
        dialog.show()
    }

    override fun onDestroy() {
        pasteDialog?.dismiss()
        pasteDialog = null
        healthHandler.removeCallbacks(healthTickerRunnable)
        super.onDestroy()
    }

    private fun handlePairingInput(rawText: String, sourceLabel: String) {
        val parsed = try {
            CryptoAuth.parsePairingPayload(rawText)
        } catch (e: Exception) {
            val msg = CryptoAuth.redactSecrets(e.message ?: "Invalid pairing QR/key")
            remoteFeedbackText.setTextColor(Color.parseColor("#F87171"))
            remoteFeedbackText.text = "Pairing failed: $msg"
            Toast.makeText(this, "Pairing failed: $msg", Toast.LENGTH_LONG).show()
            return
        }

        val isJsonPayload = rawText.trim().startsWith("{")
        try {
            AlarmPreferences.applyPairingPayload(
                context = this,
                key = parsed.key,
                server = parsed.server,
                ntfyToken = parsed.ntfyToken,
                isJsonPayload = isJsonPayload
            )
        } catch (e: Exception) {
            val msg = CryptoAuth.redactSecrets(e.message ?: "Unable to store credentials securely in Android Keystore")
            remoteFeedbackText.setTextColor(Color.parseColor("#F87171"))
            remoteFeedbackText.text = "Pairing failed: $msg"
            Toast.makeText(this, "Pairing failed: $msg", Toast.LENGTH_LONG).show()
            return
        }
        if (!parsed.topic.isNullOrBlank()) {
            val sanitized = AlarmPreferences.setTopic(this, parsed.topic)
            topicInput.setText(sanitized)
            topicInput.setSelection(sanitized.length)
        }
        AlarmPreferences.setRequireSignedAlerts(this, true)
        AlarmPreferences.setStrictV2Only(this, CryptoAuth.isMasterKeyFormat(parsed.key))
        AlarmPreferences.setTopicLocked(this, true)

        if (AlarmPreferences.isListenerEnabled(this)) {
            NtfyListenerService.startService(this, disableOnFailure = false)
        }

        val fp = CryptoAuth.keyFingerprint(parsed.key)
        refreshUi()
        val activeServer = AlarmPreferences.getNtfyServer(this)
        val isCustomServer = !activeServer.equals(AlarmPreferences.DEFAULT_SERVER, ignoreCase = true)
        val authBadge = if (AlarmPreferences.hasStoredNtfyToken(this)) " + Bearer auth" else ""
        remoteFeedbackText.setTextColor(Color.parseColor("#34D399"))
        remoteFeedbackText.text = if (isCustomServer) {
            "Paired via $sourceLabel: ${fp.masked} (SHA-256: ${fp.sha256Prefix}) • Server: $activeServer$authBadge"
        } else {
            "Paired via $sourceLabel: ${fp.masked} (SHA-256: ${fp.sha256Prefix})$authBadge"
        }
        Toast.makeText(
            this,
            if (isCustomServer) "Paired Key: ${fp.masked} ($activeServer)" else "Paired Key: ${fp.masked}",
            Toast.LENGTH_SHORT
        ).show()
    }

    private fun sendRemoteCommand(cmd: String) {
        saveTopicInputToPrefs()
        val authKey = AlarmPreferences.getAuthKey(this)
        val server = AlarmPreferences.getNtfyServer(this)
        val ntfyToken = AlarmPreferences.getNtfyToken(this)
        val commandTopic = AlarmPreferences.getCommandTopic(this)
        remoteTopicHint.text = "Command topic: $commandTopic"

        if (authKey.isEmpty()) {
            remoteFeedbackText.setTextColor(Color.parseColor("#F87171"))
            remoteFeedbackText.text = "Pair phone key first (Scan QR, Paste Key, or USB ADB)"
            return
        }

        val reqId = ++remoteReqSeq
        remoteFeedbackText.setTextColor(Color.parseColor("#FFD54F"))
        remoteFeedbackText.text = "Sending encrypted $cmd to $commandTopic..."

        RemoteCommandSender.sendCommandAsync(
            server = server,
            commandTopic = commandTopic,
            cmd = cmd,
            pin = authKey,
            ntfyToken = ntfyToken
        ) { result ->
            runOnUiThread {
                if (isFinishing || isDestroyed || reqId != remoteReqSeq) return@runOnUiThread
                if (result.success) {
                    remoteFeedbackText.setTextColor(Color.parseColor("#34D399"))
                    remoteFeedbackText.text = "Sent ${result.command} (AES-256-GCM) to ${result.commandTopic}"
                } else {
                    remoteFeedbackText.setTextColor(Color.parseColor("#F87171"))
                    remoteFeedbackText.text = "Failed (${result.command}): ${CryptoAuth.redactSecrets(result.message)}"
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
        AlarmPreferences.setTopicLocked(this, true)
        NtfyListenerService.startService(this)
        refreshUi()
    }

    private fun updateTopicSecurityHint() {
        val locked = AlarmPreferences.isTopicLocked(this)
        val authKey = AlarmPreferences.getAuthKey(this)
        val requireSigned = AlarmPreferences.isRequireSignedAlerts(this)
        val strictV2 = AlarmPreferences.isStrictV2Only(this)
        val modeSuffix = if (strictV2) "Strict v2-only" else "v1+v2"

        when {
            authKey.isEmpty() -> {
                topicSecurityHint.setTextColor(Color.parseColor("#FBBF24"))
                topicSecurityHint.text = if (locked) {
                    "Topic locked • Unpaired mode (pair 256-bit key for AES-256-GCM)"
                } else {
                    "Unpaired mode — scan QR or paste 256-bit key for AES-256-GCM E2E"
                }
                pairedKeyStatusText.setTextColor(Color.parseColor("#FBBF24"))
                pairedKeyStatusText.text = "Not paired — scan QR from Firefox or paste key"
            }
            !requireSigned -> {
                val fp = CryptoAuth.keyFingerprint(authKey)
                topicSecurityHint.setTextColor(Color.parseColor("#FBBF24"))
                topicSecurityHint.text = "Key paired (${fp.masked}), but E2E verification is OFF"
                pairedKeyStatusText.setTextColor(Color.parseColor("#34D399"))
                pairedKeyStatusText.text = fp.display
            }
            locked -> {
                val fp = CryptoAuth.keyFingerprint(authKey)
                topicSecurityHint.setTextColor(Color.parseColor("#34D399"))
                topicSecurityHint.text = "Topic locked • AES-256-GCM+HMAC-SHA256 E2E active ($modeSuffix)"
                pairedKeyStatusText.setTextColor(Color.parseColor("#34D399"))
                pairedKeyStatusText.text = fp.display
            }
            else -> {
                val fp = CryptoAuth.keyFingerprint(authKey)
                topicSecurityHint.setTextColor(Color.parseColor("#34D399"))
                topicSecurityHint.text = "Topic unlocked • AES-256-GCM+HMAC-SHA256 E2E active ($modeSuffix)"
                pairedKeyStatusText.setTextColor(Color.parseColor("#34D399"))
                pairedKeyStatusText.text = fp.display
            }
        }
    }

    private fun refreshUi() {
        val status = AlarmPreferences.getStatus(this)
        val detail = AlarmPreferences.getStatusDetail(this)
        val enabled = AlarmPreferences.isListenerEnabled(this)
        val locked = AlarmPreferences.isTopicLocked(this)
        val authKey = AlarmPreferences.getAuthKey(this)
        val requireSigned = AlarmPreferences.isRequireSignedAlerts(this)
        val strictV2 = AlarmPreferences.isStrictV2Only(this)
        val screenPrivacy = AlarmPreferences.isScreenPrivacyEnabled(this)

        updatingSwitchUi = true
        listenerSwitch.isChecked = enabled
        updatingSwitchUi = false

        updatingSignedUi = true
        requireSignedSwitch.isChecked = requireSigned
        updatingSignedUi = false

        updatingStrictV2Ui = true
        strictV2Switch.isChecked = strictV2
        updatingStrictV2Ui = false

        updatingPrivacyUi = true
        screenPrivacySwitch.isChecked = screenPrivacy
        updatingPrivacyUi = false
        updateSecureWindowFlag()

        val currentSavedTopic = AlarmPreferences.getTopic(this)
        if (topicInput.text.toString() != currentSavedTopic && !topicInput.hasFocus()) {
            topicInput.setText(currentSavedTopic)
        }

        topicInput.isEnabled = !locked
        topicInput.alpha = if (locked) 0.55f else 1.0f
        topicLockBtn.text = if (locked) "Unlock Topic" else "Lock Topic"

        requireSignedSwitch.isEnabled = !(locked && authKey.isNotEmpty() && enabled)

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
        updateHealthDiagnostics()
        remoteTopicHint.text = "Command topic: ${AlarmPreferences.getCommandTopic(this)}"
        stopAlarmButton.visibility = if (SunlightAlarmCoordinator.currentState() != null) {
            View.VISIBLE
        } else {
            View.GONE
        }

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
        val am = getSystemService(Context.ACTIVITY_SERVICE) as? ActivityManager
        val bgRestricted = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.P) {
            am?.isBackgroundRestricted == true
        } else {
            false
        }
        val autoRevokeExempt = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.R) {
            packageManager.isAutoRevokeWhitelisted
        } else {
            true
        }

        fixFullScreenBtn.text = when {
            !overlayOk -> "Grant Overlay"
            !fullScreenOk -> "Lockscreen Access"
            else -> "Overlay & Lock OK"
        }
        fixFullScreenBtn.setTextColor(
            Color.parseColor(if (overlayOk && fullScreenOk) "#34D399" else "#FFD54F")
        )

        fixBatteryBtn.text = if (batteryOk && !bgRestricted) {
            "Battery Unrestricted OK"
        } else {
            "Set Battery Unrestricted"
        }
        fixBatteryBtn.setTextColor(
            Color.parseColor(if (batteryOk && !bgRestricted) "#34D399" else "#F87171")
        )

        appInfoSettingsBtn.text = when {
            bgRestricted -> "Fix Background Restricted in App Info"
            !autoRevokeExempt -> "Disable 'Pause app if unused' in App Info"
            else -> "App Info (AutoStart / Pause if Unused OK)"
        }
        appInfoSettingsBtn.setTextColor(
            Color.parseColor(
                when {
                    bgRestricted -> "#F87171"
                    !autoRevokeExempt -> "#FFD54F"
                    else -> "#34D399"
                }
            )
        )

        permissionsSummary.text = buildString {
            append("Notifications: ").append(if (notifOk) "OK" else "GRANT REQUIRED")
            append(" • Display Over Apps: ").append(if (overlayOk) "OK" else "ENABLE BELOW")
            append(" • Lockscreen: ").append(if (fullScreenOk) "OK" else "ENABLE BELOW")
            append(" • Battery: ").append(
                if (batteryOk) "UNRESTRICTED (OK)" else "RESTRICTED — SET UNRESTRICTED BELOW"
            )
            append(" • Background Usage: ").append(
                if (!bgRestricted) "ALLOWED (OK)" else "RESTRICTED — ENABLE IN APP INFO"
            )
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.R) {
                append(" • Pause if Unused: ").append(
                    if (autoRevokeExempt) "OFF (OK)" else "ON — TURN OFF IN APP INFO"
                )
            }
        }
        permissionsSummary.setTextColor(
            Color.parseColor(
                if (!notifOk || !batteryOk || bgRestricted || !autoRevokeExempt) "#FBBF24" else "#CBD5E1"
            )
        )

        val bridgeGranted = TicketNotificationBridgeService.isNotificationAccessGranted(this)
        val bridgeConnected = TicketNotificationBridgeService.isListenerConnected()
        when {
            bridgeGranted && bridgeConnected -> {
                notificationBridgeStatusText.text =
                    "Notification Bridge: ACTIVE (FCM-backed: Telegram, Pushover, Discord, ntfy)"
                notificationBridgeStatusText.setTextColor(Color.parseColor("#34D399"))
                notificationBridgeBtn.text = "Telegram/Pushover Bridge OK"
                notificationBridgeBtn.setTextColor(Color.parseColor("#34D399"))
            }
            bridgeGranted -> {
                notificationBridgeStatusText.text =
                    "Notification Bridge: ENABLED (binding to Android system...)"
                notificationBridgeStatusText.setTextColor(Color.parseColor("#FFD54F"))
                notificationBridgeBtn.text = "Telegram/Pushover Bridge Settings"
                notificationBridgeBtn.setTextColor(Color.parseColor("#FFD54F"))
            }
            else -> {
                notificationBridgeStatusText.text =
                    "Notification Bridge: OFF — Tap below for 100% FCM-backed Telegram/Pushover alerts even if Moto kills sockets. (If grayed out on Android 15: App Info -> 3-dots -> Allow restricted settings.)"
                notificationBridgeStatusText.setTextColor(Color.parseColor("#FBBF24"))
                notificationBridgeBtn.text = "Enable Telegram/Pushover Bridge"
                notificationBridgeBtn.setTextColor(Color.parseColor("#FFD54F"))
            }
        }
    }

    private fun updateHealthDiagnostics() {
        val enabled = AlarmPreferences.isListenerEnabled(this)
        val serviceAlive = NtfyListenerService.isRunning()
        val streamConnected = NtfyListenerService.isStreamConnected()
        val streamStale = NtfyListenerService.isStreamStaleNow()
        val keepaliveAgeMs = NtfyListenerService.getLastKeepaliveAgeMs(this)
        healthDiagnosticText.text = ListenerWatchdogPolicy.formatHealthSummary(
            serviceAlive = serviceAlive,
            streamConnected = streamConnected,
            streamStale = streamStale,
            keepaliveAgeMs = keepaliveAgeMs,
            listenerEnabled = enabled
        )
        healthDiagnosticText.setTextColor(
            Color.parseColor(
                when {
                    serviceAlive && streamConnected && !streamStale -> "#34D399"
                    serviceAlive -> "#FFD54F"
                    enabled -> "#F87171"
                    else -> "#98A4B8"
                }
            )
        )
    }
}

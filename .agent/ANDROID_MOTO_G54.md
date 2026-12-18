# .agent/ANDROID_MOTO_G54.md — Android 15 & 5G CGNAT Invariants

Target: `Motorola Moto G54 5G` | `compileSdk=35`, `targetSdk=35`, `minSdk=26` | Package: `com.ticketreservation.sunlightalarm`

## 1. Background & 5G Carrier NAT Survival
- **FGS Type:** `foregroundServiceType="specialUse"` (`FOREGROUND_SERVICE_SPECIAL_USE`, `stopWithTask="false"`). Never revert to `dataSync` (blocked on `BOOT_COMPLETED` and killed after 6h on Android 15).
- **CGNAT Timeouts (`ListenerWatchdogPolicy.kt`):** `READ_TIMEOUT_MS = 55_000`, `STALE_STREAM_TIMEOUT_MS = 65_000L` (below Indian 5G CGNAT silent drop).
- **Watchdog:** `ListenerWatchdogWorker` (`WorkManager`, `NetworkType.CONNECTED`) has **no** permanent give-up (`Result.failure()` removed; caps at `900_000L` ms). Armed alongside `ListenerRestartReceiver` (`AlarmManager.setAndAllowWhileIdle` 15m heartbeat + 2s `onTaskRemoved` backup).
- **Socket Deadlock Rule:** Always call `conn.disconnect()` **before** `reader.close()` in `closeStreamResources()` to avoid blocking on `BufferedReader.readLine()`'s internal lock.
- **Doze Fallback:** On wakeup/reconnect, `NtfyOneShotPoller` fetches `https://ntfy.sh/<topic>/json?poll=1&since=15m` (16m clock skew tolerance + `NonceReplayCache`).
- **FCM Bridge:** `TicketNotificationBridgeService` (`NotificationListenerService`) intercepts Telegram (`@Dune3TicketBot`), Pushover, Discord, and `io.heckel.ntfy` notifications via `NotificationBridgeMatcher.kt` as a Google-FCM-backed wake trigger.

## 2. Presentation, Insets & Deep-Linking
- **Single Coordinator:** `SunlightAlarmCoordinator` owns `WakeLock`, `Vibrator` (`USAGE_ALARM`, zero audio), and handoff between `SunlightOverlayManager` (`TYPE_APPLICATION_OVERLAY` when unlocked) and `AlarmActivity` (`FullScreenIntent` when locked). `requestDismissKeyguard()` runs only on **Open District** tap.
- **Android 15 Edge-to-Edge (`WindowInsetsHelper.kt`):** `MainActivity`, `AlarmActivity`, and `SunlightOverlayManager` apply `WindowInsetsCompat.Type.systemBars() or displayCutout()` dynamically (avoiding Moto G54 punch-hole camera & status bar overlap).
- **Deep-Linking (`DistrictDeepLinkHelper.kt`):** **Open District** resolves `Intent(ACTION_VIEW, targetUri).setPackage("com.application.zomato.district")` (`DeeplinkActivity`) -> launcher fallback -> browser fallback.
- **Transport:** `network_security_config.xml` enforces `cleartextTrafficPermitted="false"`.

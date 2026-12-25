# AGENTS.md — Machine-First Project Index

Repo: `c:\Projects\Ticket-Reservation` | Remote: `PavitranVC/district-ticket-reservation` | Current state, untested parts and lessons: `HANDOFF.md`
Principle: **Zero-latency hot paths, deterministic local DOM execution, strict E2E crypto, no CAPTCHA bypass.**

## 1. Component Map (Read Only Target Module)
| Component | Path | Runtime | Detailed Context |
| :--- | :--- | :--- | :--- |
| Firefox Extension (Primary) | `firefox-extension/` | Firefox 128+ MV2 | `.agent/EXTENSION_SCORER.md` |
| Android Sunlight Alarm | `android-alarm/` (`SeatTimelineStore.kt`, `SeatTrendsActivity.kt`) | Android 8–15 (`targetSdk=35`, Moto G54 5G) | `.agent/ANDROID_MOTO_G54.md` |
| Python Beta Bot & Tracker | `src/` (`seat_timeline.py`, `local_vault.py`), `native_host/sync_host.py`, `scripts/register_native_host.ps1`, `main.py`, `track_pattern.py`, `pair_phone.py` | Python 3.12 `.venv` + Playwright Firefox | `.agent/ARCHITECTURE.md` |
| Desktop App | `seat_app.py`, `src/app_server.py`, `src/app_page/`, `src/tray.py`, `src/connections.py`, `src/district_window.py` | Python 3.12 + installed Firefox | `README.md` section 7 |
| Phone Control Link | `src/phone_link.py` <-> `AppLink.kt`, `ControlActivity.kt` (channels `app-request` / `app-reply`, v2 envelope unchanged) | ntfy | `README.md` section 7 |
| Local WhatsApp Bridge | `whatsapp-bridge/` | Node.js + `@whiskeysockets/baileys` (`127.0.0.1:8787`) | `.agent/ARCHITECTURE.md` |
| Cross-Platform Crypto/Pairing | `CryptoAuth.kt`, `crypto_auth.js`, `crypto_auth.py` | Zero-dep / `cryptography` | `.agent/CRYPTO_PAIRING.md` |

## 2. Hard Invariants (Never Violate)
1. **Checkout Safety:** `stop_at_checkout = true` / `proceedToCheckoutStop()` MUST halt at checkout/payment; never auto-submit payment.
2. **Anti-Bot / CAPTCHA:** Never bypass CAPTCHAs, Cloudflare Turnstile, or Akamai/EdgeSuite. Pause, alert via `ntfy` + secondary channels, and await human resolution.
3. **Cross-Platform Crypto Parity:** Any change to `v2` envelope, AAD, HMAC, `ctx` binding, or `ntfy` topic sanitization MUST update Kotlin, JS, and Python simultaneously and pass the shared golden vector.
4. **Transport Security:** Enforce `https://` on all remote endpoints (`ntfy`, Telegram, Discord, Pushover, Resend, Apps Script, CallMeBot). Loopback `http://127.0.0.1` / `http://localhost` is permitted **only** for `whatsappBridge`.
5. **Hot-Path Latency:** No fixed `sleep()` inside showtime-to-checkout transitions; use `MutationObserver` + 50ms `waitFor`.

## 3. Verification Commands (Run After Any Edit)
```powershell
# Python Beta Bot & Pattern Tracker (expected: 473 passed)
.\.venv\Scripts\python.exe -m pytest -v

# Firefox Extension (expected: 94 passed, 0 lint errors)
Push-Location firefox-extension; npm test; npm run lint; npm run build; Pop-Location

# WhatsApp Bridge (expected: 13 passed)
Push-Location whatsapp-bridge; npm test; Pop-Location

# Android App (expected: 106 passed, 0 lint errors)
Push-Location android-alarm; .\gradlew.bat testDebugUnitTest assembleDebug lintDebug --no-daemon; Pop-Location
```

## 4. ADB Deploy Command (Moto G54 5G)
```powershell
adb install -r "android-alarm\app\build\outputs\apk\debug\app-debug.apk"
adb shell appops set com.ticketreservation.sunlightalarm SYSTEM_ALERT_WINDOW allow
adb shell appops set com.ticketreservation.sunlightalarm USE_FULL_SCREEN_INTENT allow
adb shell appops set com.ticketreservation.sunlightalarm TURN_SCREEN_ON allow
adb shell appops set com.ticketreservation.sunlightalarm RUN_IN_BACKGROUND allow
adb shell appops set com.ticketreservation.sunlightalarm RUN_ANY_IN_BACKGROUND allow
adb shell dumpsys deviceidle whitelist +com.ticketreservation.sunlightalarm
```

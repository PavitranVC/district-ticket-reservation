# .agent/ARCHITECTURE.md — System Topology & Parity

## Data Flow
`Firefox Extension` / `Python Bot` -> `district.in` (DOM match -> single-pass seat extract -> checkout hold) ->
  1. Primary: `v2` E2E encrypted `ntfy` (`ntfy_server`, default `https://ntfy.sh`, strict `https://`; optional `ntfy_token` via `Authorization: Bearer <token>`) -> `NtfyListenerService` (SSE) / `NtfyOneShotPoller` (`?poll=1`) -> `SunlightOverlayManager` / `AlarmActivity` -> `DistrictDeepLinkHelper` (`com.application.zomato.district`).
  2. Secondary (parallel `Promise.allSettled` / `asyncio.gather`, comma/newline multi-recipient): Telegram, Discord, Pushover, Resend/SMTP, Gmail Apps Script (`script.google.com`), Signal (CallMeBot), WhatsApp (`Baileys` `127.0.0.1:8787` or CallMeBot), Laptop WebAudio chime.
  3. FCM Fallback: Telegram/Pushover/Discord/`ntfy` notifications -> `TicketNotificationBridgeService` (`NotificationListenerService`) -> `SunlightAlarmDispatcher`.
  4. Remote Control: Android `RemoteCommandSender` -> `v2` encrypted `STOP|PAUSE|RESUME|STATUS` on `<ntfy_server>/<topic>-cmd` (with optional `Authorization: Bearer <ntfy_token>`) -> Extension `EventSource`.

## Parity Matrix (Keep Synchronized)
| Concern | Firefox Extension | Python Bot | Android |
| :--- | :--- | :--- | :--- |
| Theatre/Format/Date Match | `lib/matcher.js`, `lib/theatres.js` | `src/matcher.py`, `src/config.py` | N/A |
| Seat Scoring + Preferred Rows | `lib/seat_scorer.js` | `src/seat_scorer.py` | N/A |
| Hold Monitor + Jitter/Backoff | `lib/hold_hygiene.js`, `background.js` | `src/district_bot.py` | N/A |
| Pattern Tracker + Recommender | `lib/pattern_tracker.js` | `src/pattern_tracker.py`, `track_pattern.py` | N/A |
| Multi-Channel Dispatch | `lib/multi_notifier.js` | `src/notifier.py` | N/A |
| `v2` Crypto & Topic Sanitizer | `lib/crypto_auth.js`, `lib/theatres.js` | `src/crypto_auth.py`, `src/config.py` | `CryptoAuth.kt`, `TopicSanitizer.kt` |

## Local WhatsApp Bridge (`whatsapp-bridge/server.js`)
- Pure-WebSocket `@whiskeysockets/baileys` (~50 MB RAM, no Chrome).
- Strictly bound to `127.0.0.1:8787`; auth via constant-time `X-Bridge-Token` (`bridge_token.txt` or `BRIDGE_TOKEN`).
- Endpoints: `GET /health`, `POST /send` (`{ recipients: string[], message: string }`).
- Security & latency: `Origin` on `POST /send` restricted to `moz-extension://` or loopback `http(s)` (port `1..65535`, else `403`); `DEFAULT_SEND_TIMEOUT_MS = 8000` (fits callers' 10s HTTP timeout); multi-recipient bounded fan-out of 3 via `Promise.allSettled`.
- Gitignored runtime state: `auth_info/`, `bridge_token.txt`, `node_modules/`.

# Handoff

State of the project on 25 December 2026. Part 1 is for the person using it. Part 2 is for whoever changes the code next, human or AI.

This repository is public. Never add keys, channel names, phone numbers, emails, logs, databases or screenshots to it.

---

# Part 1: Using it

## What it does

A Windows app watches seats for chosen movies on District.in and alerts your phone when seats you want open up. A phone app shows the same movies and buttons. The PC does all the work.

The tracker only reads pages. It never picks seats, books or pays.

## Everyday use

1. Open **Seat tracker** from the desktop.
2. Under **Choose shows**, tap the times you want. Tap ☆ on the one or two that matter most. Save.
3. Set the alert type under **Seats & alerts** on the same page.
4. On **Home**, press **Start**.

Good to know:

- Closing the window does not stop tracking. The icon near the clock opens it again. Right-click it and choose **Quit** to stop everything.
- The PC must be on and awake. After a restart, open the app and press **Start** again. It does not start by itself.
- The phone can only load movies and send controls while the PC app is open.

## Alerts

| Setting | What the phone does |
|---|---|
| Ring | Full-screen, full-brightness alarm with vibration. It makes no sound. |
| Silent | A quiet notification only |
| Off | Nothing |

**Connections > Send test alert** triggers the real full-screen alarm. Telegram, Discord, WhatsApp and other backups are optional and are set up on the same screen.

## Stars

You can star up to 4 shows per movie. Fewer stars means more snapshots of each.

| | Starred | Other shows |
|---|---|---|
| Days before the show | about every 6 to 8 minutes | every 1.5 to 2 hours |
| Last 24 hours | about every 3 to 10 minutes | usually up to 30 minutes, longer with many shows |

A plan marked **TIGHT** still works, but the hour is nearly full. **TOO MUCH** will not start until you untrack something.

## If something is wrong

| Problem | What to do |
|---|---|
| Phone says the PC did not answer | Check that the PC is awake and the app is open, then refresh |
| No shows in the picker | Press **Refresh**, or **Load shows from District** on the phone. Allow a minute or two |
| Test alert does nothing | In the phone app under **Alarm**, check that the listener is on. Then pair again |
| Tracking is paused after a block | Wait. It pauses 30 minutes, then 2 hours, then 6 hours. Do not try to get around it |
| "Running in another window" | An older tracker window is open. Close that one first |

## What is not on GitHub

These stay on the PC on purpose. Back them up yourself if you care about them:

- `logs/`: chosen movies, settings and all seat history. **This is the one to back up.** Quit the app before copying it.
- `ff_profile/`, `ff_profile_multi/`: browser profiles, which may hold a District sign-in. Keep copies private.
- The phone pairing and saved alert details. They are encrypted for this Windows user and do not work on another PC, so pair again there.
- The built Android app file. It can be rebuilt, see below.

## Changing the phone channel

Alerts travel through a named channel on ntfy.sh. Contents are encrypted, but anyone who guesses the name can see that messages are being sent, or flood it. If yours is a normal word or phrase, replace it with a random one. Quit the app, connect the phone by USB, then run:

```powershell
.\.venv\Scripts\python.exe pair_phone.py --random-topic
```

This also makes a new key, so the old pairing stops working on the phone and in any browser that has the extension. It prints private details: do not share or paste the output.

---

# Part 2: Changing it

Read `AGENTS.md` first. It has the component map and the rules that must never be broken.

## Set up on a new PC

Needs Windows, Python 3.12, Git and Firefox. Node.js is needed for the extension tests and WhatsApp bridge. JDK 17 and Android SDK 35 are needed for the phone app.

```powershell
git clone https://github.com/PavitranVC/district-ticket-reservation.git
cd district-ticket-reservation
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\playwright.exe install firefox
powershell -ExecutionPolicy Bypass -File scripts\create_desktop_shortcut.ps1
```

To keep the seat history, copy the old `logs/` folder in before the first start. Then open the app, go to **Connections** and pair the phone.

Build and install the phone app (`android-alarm/local.properties` must hold the SDK path as `sdk.dir=...`):

```powershell
cd android-alarm
.\gradlew.bat assembleDebug
adb install -r app\build\outputs\apk\debug\app-debug.apk
```

An app built on another PC is signed with a different debug key, so Android refuses it over the old one. Uninstalling the old app first deletes the seat history and pairing on the phone.

## How the parts connect

```
Phone app  <-- encrypted messages over ntfy -->  seat_app.py (window, tray, local web server)
                                                   |-- src/phone_link.py    answers the phone
                                                   |-- src/connections.py   alerts, pairing, WhatsApp
                                                   |-- src/district_window.py  Firefox for booking by hand
                                                   '-- track_movies.py      tracker, a separate process
                                                         |-- src/scan_planner.py  how often each show is read
                                                         |-- src/multi_sweep.py   reads District, sends alerts
                                                         '-- logs/multi/          watchlist, catalog, history
```

| To change | Look at |
|---|---|
| App screens | `src/app_page/`, `src/app_server.py` |
| Show picker | `src/picker_page/`, `src/picker_server.py` |
| Stars and snapshot timing | `src/scan_planner.py`, `src/watchlist.py` |
| Phone screens | `ControlActivity.kt`, `AppLink.kt` |
| Phone alarm | `SunlightAlarmDispatcher.kt`, `SunlightOverlayManager.kt` |
| Encryption | `crypto_auth.py`, `crypto_auth.js`, `CryptoAuth.kt`, always together |

## Rules

- District stays read-only in the tracker. The separate booking helper stops at checkout. No CAPTCHA bypass, no automatic payment.
- Keep the shared hourly limits of 36 seat reads and 60 page loads, and the pauses after a block.
- `start_seat_tracker.bat`, the original Palazzo tracker, must keep behaving as it does. It shares one lock with the movie tracker, so only one of them runs at a time.
- Never stop a running tracker without asking its owner.
- Tests use temporary folders and fake pages. They must not touch `logs/`, contact District or send real alerts.
- The pairing file is **not** in the project folder. A script that runs the real app must set `DISTRICT_VAULT_PATH` to a temporary file, or it will use the real phone channel.
- Never weaken a test to make it pass.

## Tests

Last run on 25 December 2026, all passing:

| Part | Passed |
|---|---|
| Python | 473 |
| Android | 106, no lint errors |
| Firefox extension | 94 |
| WhatsApp bridge | 13 |

The commands are in `AGENTS.md`. The Python and extension tests also passed on a fresh copy from GitHub.

## Lessons worth keeping

- **Mobile IPv6 can silently drop connections.** The phone link therefore gives each address 2.5 seconds. The alarm listener still uses 15 seconds, so reconnecting can be slow.
- **Alert priority decides what the phone does.** Only high priority and above shows the alarm. Normal priority is a silent notification.
- **ntfy.sh limits messages to 250 a day.** Phone answers are capped at 150 to leave room for alerts. Tracker snapshots are not sent to the phone, so its History screen does not show them.
- **Firefox needs `devtools.chrome.enabled`** before it accepts the local connection that loads our unsigned extension.
- **Page files are read live from disk.** Quit the app before updating, or the open app mixes old and new code.

## Not tested yet

- Starred shows on the live District site. The timing is tested with fake data only.
- The booking helper on the live site in the District window, and uBlock Origin there. The helper was confirmed to load on a blank page.
- Real messages through Telegram, Discord, Pushover, email and WhatsApp from the new Connections screen.
- "Do not load pictures while tracking". It is off by default for this reason.
- Archiving a real movie and then continuing it.
- The setup steps above on a truly new PC.

## Ideas for later

None of these is started:

- Start the app when signing in to Windows, as an option.
- Warn on the phone when the PC app has gone quiet.
- Use the shorter connection wait in the alarm listener too.
- Show movie tracker snapshots in the phone's History.

## Recent history

| Commits | What changed |
|---|---|
| `[Multi 7]` to `[Multi 10]` | Reliable new-show detection, full show lists, flexible choices, District-style picker |
| `[App 1]` to `[App 3]` | Desktop app, phone link, pairing, alerts, District window, tray icon, phone screens |
| `[App 4]` to `[App 5]` | Clearer empty show list, fast phone requests on mobile internet |
| `[App 6]` | Several starred shows, test alert uses the real alarm |

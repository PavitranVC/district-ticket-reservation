# District.in Low-Latency Ticket Monitor & Seat Reservation Bot

A low-latency, production-grade Playwright (Firefox persistent profile) ticket monitoring and single-seat reservation tool for **District by Zomato (`district.in`)**, engineered for **Dune 3 (`IMAX 2D`) at PVR Palazzo, The Nexus Vijaya Mall, Chennai** with a live **Demo** mode, strict **anti-parallelogram seat scoring**, and instant **ntfy.sh + MacroDroid** Android silent sunlight alarms.

---

## Key Features

- **Isolated Persistent Firefox Session (`./ff_profile`)**: Uses `playwright.async_api` `firefox.launch_persistent_context` so your District OTP login persists across runs without touching your daily Firefox browser.
- **Production & Demo Modes**:
  - **Production (`--mode prod` / `config.prod.json`)**: Monitors **Dune: Part Three** (and variants `Dune 3`, `Dune Messiah`, `Dune`) in **Chennai**, strictly matching **PVR Palazzo / The Nexus Vijaya Mall** and **`IMAX 2D`**, for **Dec 27, 2026**, targeting **`1:05 PM`** (within `12:50 PM – 1:20 PM`). Polls every **45–60s** with random jitter while waiting, then executes with **zero artificial sleep** the instant the showtime opens.
  - **Demo (`--mode demo` / `config.demo.json`)**: Targets the live **Dune: Part Three (`IMAX 2D`)** booking currently open at **PVR Palazzo, The Nexus Vijaya Mall, Chennai** on **Dec 20, 2026 (`11:00 PM`)** *(Dec 17–20 shows at `09:40 AM`, `01:05 PM`, `04:30 PM`, `07:45 PM`, `11:00 PM` are also active)* so you can test end-to-end matching, seat selection, checkout holding, and your phone alarm right now.
- **Single-Pass Geometric Anti-Parallelogram Seat Selection (1 Seat)**:
  - Scans the entire auditorium DOM in **one single `page.evaluate(...)` pass** (~45ms for 440+ seats, zero per-seat Playwright round trips).
  - Completely excludes **`Box`**, **`VIP`**, and **`Recliner`** tiers.
  - Correctly detects screen orientation (`SCREEN THIS WAY` at top or bottom — PVR Palazzo places it at the bottom).
  - Priority hierarchy:
    1. **Middle rows (~40%–70% back from screen) & dead-center columns**
    2. **Adjacent rows/columns near middle-center** (never left/right wings)
    3. **Last-resort front/rear center fallback**, still **excluding extreme outer 15% wall columns** on both sides to prevent parallelogram screen distortion.
- **Hard Checkout Safety Guardrail**: Always stops at the checkout/payment screen (`stop_at_checkout: true`) — never submits payment automatically.
- **Instant Phone Sync (`ntfy.sh` + `MacroDroid`)**: Fires a `Priority: urgent` push notification with movie, theatre, showtime, seat, and hold-timer warning the instant the seat locks at checkout, plus a distinct urgent alert if a CAPTCHA/verification pause occurs.
- **Strict Anti-Bot Policy**: Never attempts to solve, click through, or bypass CAPTCHAs or Cloudflare/EdgeSuite challenges — immediately alerts via `ntfy.sh` and pauses for manual resolution in Firefox.

---

## 1. Environment Setup (Windows)

```powershell
cd c:\Projects\Ticket-Reservation
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install --upgrade pip
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\playwright.exe install firefox
```

---

## 2. Configure Your Private `ntfy.sh` Topic & Phone Alarm

1. Pick a private, hard-to-guess topic name (e.g., `district-palazzo-dune3-9482`).
2. Update `"ntfy_topic"` in [config.prod.json](file:///c:/Projects/Ticket-Reservation/config.prod.json) and [config.demo.json](file:///c:/Projects/Ticket-Reservation/config.demo.json) (or set `$env:DISTRICT_NTFY_TOPIC="your-topic"`).
3. Install and configure the native Android Sunlight Alarm app in [android-alarm/](file:///c:/Projects/Ticket-Reservation/android-alarm/) (see [AGENTS.md](file:///c:/Projects/Ticket-Reservation/AGENTS.md)) for a **silent**, **100% brightness**, **full-screen sunlight yellow/orange overlay** with **heavy vibration**.
4. Test your phone alarm immediately:
   ```powershell
   .\.venv\Scripts\python.exe main.py --mode demo --test-ntfy
   ```

---

## 3. One-Time District.in Login (`./ff_profile`)

Run either command to open `https://www.district.in` in the isolated Firefox profile:

```powershell
.\.venv\Scripts\python.exe main.py --login
# or standalone wrapper:
.\.venv\Scripts\python.exe setup_login.py
```

1. Click **Login** in Firefox and complete your **+91 Phone + OTP** sign-in.
2. Return to the terminal and press **Enter** — the script reloads and re-opens `./ff_profile` to verify your session persists cleanly on disk.

---

## 4. Running Demo Mode (Safe Verification)

### A. Dry-Run (Selects Best Seat Without Holding at Checkout)
```powershell
.\.venv\Scripts\python.exe main.py --mode demo --dry-run --once
```

### B. Full Demo Run (Seat Lock at Checkout + Urgent Phone Alarm — Stops Before Payment)
```powershell
.\.venv\Scripts\python.exe main.py --mode demo
```
The bot discovers the live show at PVR Palazzo, selects the highest-scoring available seat, clicks **Proceed**, stops at the checkout/payment screen, saves a screenshot in `./screenshots/`, and fires your urgent `ntfy.sh` phone alarm.

*(Note: After testing Demo checkout hold, remember to cancel/let the 10-minute lock expire if you don't wish to purchase the demo ticket.)*

---

## 5. Running Production Mode (Dune 3 — Dec 27, 1:05 PM IMAX 2D)

```powershell
.\.venv\Scripts\python.exe main.py --mode prod
```

- Polls every **45–60 seconds** with random jitter until **Dec 27** and **PVR Palazzo `IMAX 2D`** (`1:05 PM` preferred, `12:50 PM – 1:20 PM` window) appear.
- Executes seat extraction, anti-parallelogram scoring, and checkout lock with **zero artificial delay** once detected.
- Leaves Firefox open at the Checkout/Payment screen and immediately triggers your phone alarm.

### Useful CLI Options

| Flag | Description |
| :--- | :--- |
| `--mode prod \| demo` | Selects `config.prod.json` or `config.demo.json` (default: `demo`) |
| `--config PATH` | Load a custom JSON config file |
| `--login` | Launch interactive login & session persistence verifier |
| `--dry-run` | Select optimal seat on screen and stop before clicking Proceed |
| `--once` | Execute a single polling pass instead of looping |
| `--headless` | Run Firefox headless (cannot be used with `--login`) |
| `--no-wait` | Exit after checkout lock + notification instead of waiting for Enter |
| `--ntfy-topic TOPIC` | Override the configured `ntfy_topic` at runtime |
| `--test-ntfy` | Send an urgent sample `SEAT LOCKED` push to test your Android alarm |

---

## 6. IMAX Release Pattern Tracker (`track_pattern.py`)

Use [track_pattern.py](file:///c:/Projects/Ticket-Reservation/track_pattern.py) to log when **PVR Palazzo (`IMAX 2D`)** and other Chennai theatres open new dates, measure booking fill velocity, predict when **Dec 27** will drop, and output tuned bot/extension settings.

```powershell
# Capture 1 baseline snapshot headlessly
.\.venv\Scripts\python.exe track_pattern.py --once --headless

# Continuously track every 5-7 min (300-420s triangular jitter) + gentle ntfy drop reminders
.\.venv\Scripts\python.exe track_pattern.py --headless --notify-on-drop

# Track any other District movie URL directly
.\.venv\Scripts\python.exe track_pattern.py --url "https://www.district.in/movies/..." --once --headless

# Print current summary, Dec 27 prediction & recommended bot settings without opening Firefox
.\.venv\Scripts\python.exe track_pattern.py --summary
```

- **Outputs**: Appends snapshots to `logs/release_pattern.jsonl`, release events (`NEW_DATE`, `PALAZZO_IMAX_OPENED`) to `logs/release_events.jsonl`, and writes a readable report with booking velocity (`LOW`/`MODERATE`/`FAST`/`HIGH_DEMAND`) and recommended `jitterMin`/`jitterMax`, `timeWindowMinutes`, and `autoRebookOnExpire` settings to `logs/release_pattern_summary.md`.
- **Anti-Bot Safety**: Never bypasses CAPTCHAs/blocks—pauses with exponential backoff and sends a `CAPTCHA / Verification needed` `ntfy` alert if challenged.

---

## 7. Multi-Movie Seat Tracker (`start_movie_tracker.bat` / `track_movies.py`)

Use [start_movie_tracker.bat](file:///c:/Projects/Ticket-Reservation/start_movie_tracker.bat) (thin wrapper forwarding args to [track_movies.py](file:///c:/Projects/Ticket-Reservation/track_movies.py)) to manage multiple District movies safely with shared hourly page-load limits (`36` seat reads/hr, `60` total page loads/hr), separate per-release SQLite databases under `logs/multi/`, and a static offline viewer at `logs/multi/report/index.html`.

```powershell
# Desktop app: tracker controls, picker and seat history in one Firefox window
.\open_app.bat

# Open the interactive launcher menu (Start, Add movie, Edit, Pause/Resume, Archive, Mode, Viewer)
.\start_movie_tracker.bat

# Open the browser picker only (also usable while the tracker is running)
.\open_picker.bat

# Bypass the menu and run supervised scanning directly
.\start_movie_tracker.bat --run

# Read-only import of an existing single-movie DB (e.g. Dune history) into a new run DB
.\.venv\Scripts\python.exe -m src.run_catalog import --source logs\seat_timeline.db --link "https://www.district.in/movies/..." --title "Dune: Part Three"
```

- **Desktop app**: `open_app.bat` opens its own Firefox window (installed Firefox, separate profile in `logs/multi/app_profile`). Closing the window frees its memory and tracking goes on; the icon near the clock opens it again, starts or stops tracking, or quits. The terminal menu still works, but only one tracker can run at a time. `scripts/create_desktop_shortcut.ps1` puts a shortcut on the desktop.
- **Connections screen**: pair the phone, choose backup alerts (saved encrypted in `logs/alerts.vault`), run the WhatsApp bridge, and open the District window (a separate Firefox with `firefox-extension/` loaded; uBlock Origin is installed there by you from Mozilla's page).
- **Stars**: star up to 4 shows per movie to take more snapshots of just those. A starred show is read about every 3 to 10 minutes, also days before it starts, and other shows give way (at most 30 minutes apart in the last day). The hourly limits of 36 seat reads and 60 page loads stay the same, so fewer stars means more snapshots for each.
- **Phone app**: shows the same movies, controls and show picker. It sends small encrypted requests over ntfy and this PC does the work, so the PC app must be open. At most 150 answers a day are sent, to leave room for alerts.
- **Picker**: "Add movie" and "Edit" in the menu, or `open_picker.bat`, open a local page (127.0.0.1 only) with date tabs and every theatre, format and time. Tap a time to track it, star a must-have show, follow a theatre or format, set seats and alerts, then Save. "Edit in terminal" (option 10) keeps the old prompts.
- **Isolation**: Uses a separate Firefox profile (`./ff_profile_multi`) and stores watchlist/settings/catalog/reports in `logs/multi/`.
- **Shared Lock**: Acquires the exact same exclusive lock file (`logs/seat_tracker.lock`) as `start_seat_tracker.bat`, so both trackers never run simultaneously.
- **Safety**: Strictly read-only — never selects seats, clicks Proceed, or bypasses CAPTCHAs. Closing the window only interrupts scanning (runs stay in Live and resume with a gap recorded); archiving requires explicit confirmation.

---

## 8. Running Automated Tests

```powershell
.\.venv\Scripts\python.exe -m pytest -v
```

---

## Project Structure

- [main.py](file:///c:/Projects/Ticket-Reservation/main.py) — Unified CLI entry point (`--mode prod|demo`, `--login`, `--dry-run`, `--test-ntfy`)
- [track_pattern.py](file:///c:/Projects/Ticket-Reservation/track_pattern.py) — Stealthy CLI for IMAX release pattern tracking, velocity logging, and Dec 27 drop prediction
- [setup_login.py](file:///c:/Projects/Ticket-Reservation/setup_login.py) — Standalone login helper delegating to `--login`
- [config.prod.json](file:///c:/Projects/Ticket-Reservation/config.prod.json) — Production target (Dune 3, Chennai, PVR Palazzo, IMAX 2D, Dec 27, 1:05 PM)
- [config.demo.json](file:///c:/Projects/Ticket-Reservation/config.demo.json) — Live Demo target (Dune: Part Three, PVR Palazzo, IMAX 2D, Dec 20, 11:00 PM)
- [src/config.py](file:///c:/Projects/Ticket-Reservation/src/config.py) — Typed configuration dataclasses, validation, and env/CLI overrides
- [src/matcher.py](file:///c:/Projects/Ticket-Reservation/src/matcher.py) — Movie alias, strict theatre, strict format, date, and showtime window matching
- [src/seat_scorer.py](file:///c:/Projects/Ticket-Reservation/src/seat_scorer.py) — Single-pass DOM seat extractor + anti-parallelogram scoring engine
- [src/notifier.py](file:///c:/Projects/Ticket-Reservation/src/notifier.py) — Async `httpx` `ntfy.sh` alert builder and sender
- [src/district_bot.py](file:///c:/Projects/Ticket-Reservation/src/district_bot.py) — Playwright Firefox persistent-context automation & polling engine
- [src/pattern_tracker.py](file:///c:/Projects/Ticket-Reservation/src/pattern_tracker.py) — Release pattern snapshot summarizer, diff engine, velocity analyzer, Dec 27 predictor, and settings recommender
- [src/logging_utils.py](file:///c:/Projects/Ticket-Reservation/src/logging_utils.py) — Millisecond-precision file and console logging
- [tests/](file:///c:/Projects/Ticket-Reservation/tests) — Unit and Playwright DOM integration test suites

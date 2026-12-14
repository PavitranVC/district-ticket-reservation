# Android Silent Sunlight Alarm Setup (ntfy + MacroDroid)

This guide turns your Android phone into an unmistakable **silent, full-brightness, full-screen sunlight yellow/orange vibrating alarm** whenever the bot locks a ticket at checkout (or detects a CAPTCHA needing manual verification).

---

## Architecture Overview

```text
[District Bot (PC)]
   │  Seat locked at checkout -> instant HTTP POST
   ▼
[ntfy.sh Topic]  (Priority: urgent / 5)
   │  Real-time push notification
   ▼
[ntfy Android App]
   │  Notification intercepted instantly
   ▼
[MacroDroid Macro]
   ├── Set Screen Brightness = 100% (auto-brightness OFF)
   ├── Keep Screen Awake / Wake Screen
   ├── Heavy Continuous Vibration Pattern (silent — NO audio/ringtone)
   ├── Show Full-Screen Sunlight Yellow/Orange Overlay ("SEAT LOCKED!")
   └── One-Tap Button -> Launch District App / Checkout URL
```

---

## Step 1: Install Required Android Apps

1. Install **ntfy** from Google Play Store or F-Droid (`io.heckel.ntfy`).
2. Install **MacroDroid** from Google Play Store (`com.arlosoft.macrodroid`).

---

## Step 2: Subscribe to Your Private `ntfy.sh` Topic

1. Choose a hard-to-guess topic name (treat it like a private channel), for example:
   `district-palazzo-dune3-chennai-9482`
2. Put that exact topic name in:
   - `config.prod.json` -> `"notifications": { "ntfy_topic": "..." }`
   - `config.demo.json` -> `"notifications": { "ntfy_topic": "..." }`
   *(Or set environment variable `$env:DISTRICT_NTFY_TOPIC="your-topic"`.)*
3. Open the **ntfy** app on Android:
   - Tap **`+`** -> enter your exact topic name -> **Subscribe**.
   - Tap the **3-dots / Settings** on that topic -> enable **Instant delivery** (if shown) and set Android notification importance to **High / Urgent**.
   - In Android **Settings -> Apps -> ntfy -> Battery**, set to **Unrestricted** so Android never delays pushes in Doze mode.
4. Set ntfy Android notification sound to **Silent / None** (MacroDroid will handle the silent visual + vibration alarm, or leave ntfy silent so it never makes noise in a quiet room/office).

---

## Step 3: Disable Battery Optimization for MacroDroid

1. Android **Settings -> Apps -> MacroDroid -> Battery** -> select **Unrestricted**.
2. Grant MacroDroid these permissions when prompted:
   - **Notification Access** (required to read incoming ntfy notifications)
   - **Display over other apps / Appear on top** (required for the full-screen sunlight overlay)
   - **Modify system settings** (required to force screen brightness to 100%)

---

## Step 4: Create the "Ticket Seat Locked — Silent Sunlight Alarm" Macro

Open **MacroDroid -> Add Macro**:

### A. Trigger (Red)
1. Tap **`+` on Triggers** -> **Device Events** -> **Notification** -> **Notification Received**.
2. Choose **Select Application(s)** -> pick **ntfy**.
3. **Text Content**: select **Matches** or **Contains** -> enter:
   `SEAT LOCKED`
   *(Case-insensitive; matches the bot's `Title: SEAT LOCKED: ...` header.)*

### B. Actions (Blue)
Add these actions in order:

1. **Wake Screen**:
   - **Screen** -> **Screen On** (or **Popup / Wake Screen**).
2. **Force 100% Maximum Brightness (Sunlight Visibility)**:
   - **Screen** -> **Brightness** -> disable **Auto Brightness** -> set slider to **100%** (255).
3. **Ensure Silent Mode / Zero Alarm Audio**:
   - Do **NOT** add any Play Sound / Beep / Ringtone action.
   - *(Optional extra safety)* **Volume** -> **Volume Change** -> leave Media/Alarm/Ringtone unchanged or silent; the macro relies purely on high-intensity light + haptics.
4. **Heavy Continuous Vibration Pattern**:
   - Add a **Repeat Actions** loop (e.g., **Fixed number of times = 20**, or **While/Until** dismissed):
     - Inside the loop:
       1. **Device Actions -> Vibrate** -> choose **Long / Heavy Buzz** (or custom pattern: `0, 800, 200, 800, 200, 800` ms).
       2. **MacroDroid Specific -> Wait Before Next Action** -> `2 seconds`.
   - *Tip:* Alternatively, create a **Stop Alarm** floating button or tap action on the overlay (Step 5 below) that sets a local boolean variable `alarm_active = false` and breaks out of a `While (alarm_active == true)` vibration loop!
5. **Full-Screen Sunlight Yellow/Orange Overlay**:
   - Option A (Built-in **Custom Scene / UI Overlay** or **Dialog**):
     - **Notification / User Prompt** -> **Display Dialog** (or MacroDroid **UI Interaction / Overlay** / **Floating Text** / **WebView Scene**):
     - If your MacroDroid version supports **Custom Screen / Overlay** or **Alert Dialog**:
       - Background Color: **`#FF8C00`** (Sunlight Amber/Orange) or **`#FFD600`** (High-Contrast Sunlight Yellow)
       - Text Color: **`#000000`** (Pure Black for maximum outdoor readability)
       - Title: **`SEAT LOCKED — PAY NOW! (~10 MIN HOLD)`**
       - Body: **`{notif_text}`** *(MacroDroid magic text inserts Movie, Theatre, Showtime, Seat, and Hold Timer directly from ntfy!)*
       - Button 1: **`OPEN DISTRICT`** -> Action: **Applications -> Launch Application -> District** (package `com.application.zomato.district` / District by Zomato, or **Open Website** `{notif_text}` checkout URL).
       - Button 2: **`DISMISS ALARM`** -> cancels vibration loop & restores auto-brightness.
   - Option B (**Full-Screen Bright HTML Overlay via `Open Website` / MacroDroid Local HTML** — 100% full-screen yellow/orange strobe):
     - Save a tiny `alarm.html` file on your phone (e.g., `/sdcard/Download/seat_alarm.html`) with `#FF9800` / `#FFEA00` full-screen background, bold black text `"SEAT LOCKED - OPEN DISTRICT NOW"`, and a giant `<a href="https://www.district.in">` button.
     - Add action **Applications -> Open Website / File** pointing to `file:///sdcard/Download/seat_alarm.html` (or `https://www.district.in`) right after setting 100% brightness and starting vibration!
6. **Restore Auto-Brightness After Dismissal**:
   - **Screen -> Brightness -> Auto Brightness ON** (after the overlay/dialog is dismissed).

### C. Constraints (Green)
- None required (leave empty so it fires whether the screen is locked, in your pocket, or in another app).

---

## Step 5: Create a Second Macro for CAPTCHA / Verification Alerts (Recommended)

Duplicate the macro above and adjust:
- **Trigger**: ntfy notification containing `CAPTCHA / Verification needed`
- **Vibration**: 3 quick pulses (`0, 300, 150, 300, 150, 300`) instead of continuous heavy alarm
- **Color / Title**: Bright Amber (`#FFB300`) — **`ACTION NEEDED: SOLVE CAPTCHA ON PC`**
- That way you immediately distinguish a **CAPTCHA pause** from a **Seat Locked checkout alarm** without even reading the text.

---

## Step 6: End-to-End Verification Before Showtime Drop

1. Run the bot's built-in notification test from your project directory:
   ```powershell
   .\.venv\Scripts\python.exe main.py --mode demo --test-ntfy
   ```
2. Confirm your Android phone immediately:
   - Wakes up at **100% brightness**
   - Displays the **sunlight yellow/orange overlay** with movie/seat details
   - Runs **heavy vibration with zero sound**
   - Opens the **District** app when tapped
3. Next, run `--mode demo` to verify the full live seat-selection -> checkout lock -> instant alarm pipeline end-to-end.

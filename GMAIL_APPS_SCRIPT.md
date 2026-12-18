# Google Apps Script Gmail Webhook (0 MB RAM, Any `@gmail.com` Sender)

Send ticket alerts from **any `@gmail.com` account** to **any friend list** without storing a Gmail password or OAuth refresh token on your machine and with **0 MB extra RAM**.

---

## 1. Paste `Code.gs` (15 Lines)

1. Open [https://script.new](https://script.new) while signed into the `@gmail.com` account you want alerts sent from.
2. Replace the default editor contents with:

```javascript
const SECRET = PropertiesService.getScriptProperties().getProperty("WEBHOOK_SECRET") || "CHANGE_ME_SECRET";

function doPost(e) {
  const data = JSON.parse((e && e.postData && e.postData.contents) || "{}");
  if (!SECRET || SECRET === "CHANGE_ME_SECRET" || data.secret !== SECRET || !data.to) {
    return ContentService.createTextOutput(JSON.stringify({ ok: false, error: "Unauthorized" }))
      .setMimeType(ContentService.MimeType.JSON);
  }
  MailApp.sendEmail({
    to: String(data.to).trim(),
    subject: String(data.subject || "District Ticket Alert").slice(0, 250),
    body: String(data.body || "")
  });
  return ContentService.createTextOutput(JSON.stringify({ ok: true }))
    .setMimeType(ContentService.MimeType.JSON);
}
```

---

## 2. Set Your Webhook Secret

1. In the Apps Script sidebar, open **Project Settings** (gear icon) &rarr; **Script Properties** &rarr; **Add script property**.
2. Set:
   - **Property**: `WEBHOOK_SECRET`
   - **Value**: a long random secret string (for example from `openssl rand -hex 24` or PowerShell).
3. Click **Save script properties**.

---

## 3. Deploy as Web App (1 Minute)

1. Click **Deploy** &rarr; **New deployment**.
2. Click the gear icon beside **Select type** and choose **Web app**.
3. Configure:
   - **Execute as**: **Me (`yourname@gmail.com`)**
   - **Who has access**: **Anyone** *(required so Firefox/Python can `POST` without interactive OAuth; access is still gated by `WEBHOOK_SECRET`)*.
4. Click **Deploy** &rarr; **Authorize access** &rarr; choose your Gmail account &rarr; click **Advanced** &rarr; **Go to ... (unsafe)** &rarr; **Allow**.
5. Copy the **Web app URL** (`https://script.google.com/macros/s/.../exec`).

---

## 4. Connect to Firefox Extension & Python Bot

### Firefox Extension
1. Open the extension popup &rarr; expand **Backup Notification Channels**.
2. Enable **Gmail Webhook (Apps Script)**.
3. Paste:
   - **Webhook URL**: `https://script.google.com/macros/s/.../exec` (strict `https://` required)
   - **Webhook Secret**: your `WEBHOOK_SECRET` value (stored masked)
   - **Recipient Email(s)**: comma- or newline-separated emails (`you@gmail.com, friend@gmail.com`)
4. Click **Test Alarm** to verify instant Gmail delivery.

### Python Bot (`config.*.json` or Environment Variables)
Update `"notifications"` in `config.prod.json` / `config.demo.json`:

```json
"gmail_webhook_enabled": true,
"gmail_webhook_url": "https://script.google.com/macros/s/.../exec",
"gmail_webhook_secret": "your-webhook-secret",
"gmail_to": "you@gmail.com, friend@gmail.com"
```

Or use environment overrides (`DISTRICT_GMAIL_WEBHOOK_ENABLED=true`, `DISTRICT_GMAIL_WEBHOOK_URL`, `DISTRICT_GMAIL_WEBHOOK_SECRET`, `DISTRICT_GMAIL_TO`), then run:

```powershell
.\.venv\Scripts\python.exe main.py --mode demo --test-ntfy
```

---

## Notes
- **One request per recipient**: Each recipient in `gmailTo` / `gmail_to` receives an individual email so friends don't see each other's addresses.
- **Daily quota**: Consumer `@gmail.com` accounts allow ~100 `MailApp.sendEmail` recipients per day (~1,500/day for Google Workspace).
- **Updating `Code.gs`**: If you edit `Code.gs` later, choose **Deploy &rarr; Manage deployments &rarr; Edit &rarr; New version &rarr; Deploy** so the `/exec` URL updates.

(function (root, factory) {
  if (typeof module === "object" && module.exports) {
    module.exports = factory(require("./theatres.js"), require("./hold_hygiene.js"));
  } else {
    root.DistrictMultiNotifier = factory(root.DistrictTheatres || null, root.DistrictHoldHygiene || null);
  }
}(typeof globalThis !== "undefined" ? globalThis : this, function (theatresMod, holdHygieneMod) {
  "use strict";

  const CHANNEL_SPECS = [
    { key: "telegram", label: "Telegram" },
    { key: "discord", label: "Discord" },
    { key: "pushover", label: "Pushover" },
    { key: "email", label: "Email (Resend)" },
    { key: "gmailWebhook", label: "Gmail Webhook (Apps Script)" },
    { key: "whatsapp", label: "WhatsApp" },
    { key: "whatsappBridge", label: "WhatsApp Bridge (Local)" },
    { key: "signal", label: "Signal" }
  ];

  const DISCORD_WEBHOOK_HOSTS = new Set(["discord.com", "discordapp.com"]);
  const CHIME_FREQUENCIES_HZ = (holdHygieneMod && holdHygieneMod.CHIME_FREQUENCIES_HZ) || [523.25, 659.25, 783.99, 1046.5];
  const FALLBACK_LOOPBACK_HOSTS = new Set(["127.0.0.1", "localhost", "[::1]"]);
  const FETCH_TIMEOUT_MS = 10000;

  function cleanStr(value) {
    return String(value ?? "").trim();
  }

  function redactSecrets(value) {
    return String(value ?? "")
      .replace(/\/bot[^/\s?#]+/gi, "/bot<REDACTED>")
      .replace(/([?&](?:apikey|token|key|secret)=)[^&\s]+/gi, "$1<REDACTED>")
      .replace(/Authorization:\s*Bearer\s+\S+/gi, "Authorization: Bearer <REDACTED>")
      .replace(/\btk_[A-Za-z0-9_-]+/g, "<REDACTED_TOKEN>");
  }

  function fallbackHasAuthorityUserinfoOrBackslash(clean) {
    const match = clean.match(/^[a-zA-Z][a-zA-Z0-9+.-]*:\/\/([^/?#]*)/);
    return Boolean(match && (match[1].includes("@") || match[1].includes("\\")));
  }

  function fallbackIsValidPort(parsed) {
    if (!parsed || parsed.port === "") return true;
    const portNum = Number(parsed.port);
    return Number.isInteger(portNum) && portNum >= 1 && portNum <= 65535;
  }

  function isHttpsUrl(url) {
    if (theatresMod && typeof theatresMod.isStrictHttpsUrl === "function") {
      return theatresMod.isStrictHttpsUrl(url);
    }
    const clean = cleanStr(url);
    if (!clean || !/^https:\/\//i.test(clean) || /\s|\\/.test(clean) || fallbackHasAuthorityUserinfoOrBackslash(clean)) {
      return false;
    }
    try {
      const parsed = new URL(clean);
      if (parsed.protocol !== "https:" || !parsed.hostname) return false;
      if (!fallbackIsValidPort(parsed)) return false;
      return !parsed.username && !parsed.password;
    } catch (_) {
      return false;
    }
  }

  function isDiscordWebhookUrl(url) {
    const clean = cleanStr(url);
    if (!isHttpsUrl(clean) || clean.includes("\\")) return false;
    const rawPath = clean
      .replace(/^[a-zA-Z][a-zA-Z0-9+.-]*:\/\/[^/?#]*/, "")
      .split(/[?#]/, 1)[0];
    const rawPathLower = rawPath.toLowerCase();
    if (
      !rawPath.startsWith("/api/webhooks/") ||
      rawPathLower.includes("..") ||
      rawPathLower.includes("%2e") ||
      rawPathLower.includes("%2f") ||
      rawPathLower.includes("%5c")
    ) {
      return false;
    }
    try {
      const parsed = new URL(clean);
      if (!DISCORD_WEBHOOK_HOSTS.has(parsed.hostname.toLowerCase())) return false;
      if (!parsed.pathname.startsWith("/api/webhooks/")) return false;
      const tail = parsed.pathname.slice("/api/webhooks/".length);
      const segments = tail.split("/");
      if (segments.length < 2 || segments.length > 3 || segments.some((seg) => !seg)) {
        return false;
      }
      return /^\d+$/.test(segments[0]);
    } catch (_) {
      return false;
    }
  }

  function isLoopbackBridgeUrl(url) {
    if (theatresMod && typeof theatresMod.isLoopbackBridgeUrl === "function") {
      return theatresMod.isLoopbackBridgeUrl(url);
    }
    const clean = cleanStr(url);
    if (!clean || !/^https?:\/\//i.test(clean) || /\s|\\/.test(clean) || fallbackHasAuthorityUserinfoOrBackslash(clean)) {
      return false;
    }
    try {
      const parsed = new URL(clean);
      if (parsed.protocol !== "http:" && parsed.protocol !== "https:") return false;
      if (!fallbackIsValidPort(parsed)) return false;
      if (parsed.username || parsed.password) return false;
      return FALLBACK_LOOPBACK_HOSTS.has(parsed.hostname.toLowerCase());
    } catch (_) {
      return false;
    }
  }

  function isAllowedChannelUrl(channel, url) {
    if (channel === "whatsappBridge") {
      return isLoopbackBridgeUrl(url) || isHttpsUrl(url);
    }
    return isHttpsUrl(url);
  }

  function splitMultiValues(raw) {
    const seen = new Set();
    const out = [];
    for (const part of cleanStr(raw).split(/[,\r\n]+/)) {
      const item = part.trim();
      if (item && !seen.has(item)) {
        seen.add(item);
        out.push(item);
      }
    }
    return out;
  }

  function formatAlertText(alert = {}) {
    const title = cleanStr(alert.title) || "District Ticket Alert";
    const body = cleanStr(alert.body);
    const clickUrl = cleanStr(alert.clickUrl);
    const parts = [title];
    if (body) {
      parts.push("", body);
    }
    if (clickUrl && !body.includes(clickUrl)) {
      parts.push("", `Link: ${clickUrl}`);
    }
    return parts.join("\n");
  }

  function resolveDiscordColor(alert = {}) {
    const alertType = cleanStr(alert.alertType).toUpperCase();
    const priority = cleanStr(alert.priority).toLowerCase();
    if (alertType === "BOOKING_CONFIRMED") return 0x10b981;
    if (alertType === "CAPTCHA" || alertType === "HOLD_EXPIRED" || alertType === "LOGIN_REQUIRED") return 0xef4444;
    if (alertType === "SEAT_LOCKED" || alertType === "TEST_ALARM" || priority === "urgent") return 0xff9800;
    return 0x3b82f6;
  }

  function buildTelegramRequests(config, alert = {}) {
    const cfg = config || {};
    if (!cfg.telegramEnabled) {
      return { enabled: false, ready: false, reason: "disabled", requests: [], invalidErrors: [] };
    }
    const token = cleanStr(cfg.telegramBotToken);
    const chatIds = splitMultiValues(cfg.telegramChatId);
    if (!token || chatIds.length === 0) {
      return { enabled: true, ready: false, reason: "Missing Telegram bot token or chat ID", requests: [], invalidErrors: [] };
    }
    if (/[\s/?#]/.test(token)) {
      return { enabled: true, ready: false, reason: "Invalid Telegram bot token format", requests: [], invalidErrors: [] };
    }
    const endpoint = `https://api.telegram.org/bot${token}/sendMessage`;
    const text = formatAlertText(alert).slice(0, 4096);
    const requests = [];
    const invalidErrors = [];

    for (const chatId of chatIds) {
      if (/\s/.test(chatId)) {
        invalidErrors.push(`Invalid Telegram chat ID "${chatId}"`);
        continue;
      }
      requests.push({
        enabled: true,
        ready: true,
        target: chatId,
        method: "POST",
        url: endpoint,
        headers: {
          "Content-Type": "application/json"
        },
        body: JSON.stringify({
          chat_id: chatId,
          text,
          disable_web_page_preview: true
        })
      });
    }

    if (requests.length === 0) {
      return {
        enabled: true,
        ready: false,
        reason: invalidErrors[0] || "Invalid Telegram chat ID",
        requests: [],
        invalidErrors
      };
    }

    return {
      enabled: true,
      ready: true,
      requests,
      invalidErrors
    };
  }

  function buildTelegramRequest(config, alert = {}) {
    const batch = buildTelegramRequests(config, alert);
    if (!batch.enabled || !batch.ready) {
      return { enabled: batch.enabled, ready: false, reason: batch.reason };
    }
    return batch.requests[0];
  }

  function buildDiscordRequests(config, alert = {}) {
    const cfg = config || {};
    if (!cfg.discordEnabled) {
      return { enabled: false, ready: false, reason: "disabled", requests: [], invalidErrors: [] };
    }
    const webhookUrls = splitMultiValues(cfg.discordWebhookUrl);
    if (webhookUrls.length === 0) {
      return { enabled: true, ready: false, reason: "Missing Discord webhook URL", requests: [], invalidErrors: [] };
    }

    const title = cleanStr(alert.title) || "District Ticket Alert";
    const body = cleanStr(alert.body);
    const clickUrl = cleanStr(alert.clickUrl);
    const priority = cleanStr(alert.priority).toLowerCase();

    const embed = {
      title: title.slice(0, 256),
      description: (body || title).slice(0, 4000),
      color: resolveDiscordColor(alert)
    };
    if (isHttpsUrl(clickUrl)) {
      embed.url = clickUrl;
    }

    const payloadStr = JSON.stringify({
      username: "District Ticket Watcher",
      content: priority === "urgent" ? `**${title}**` : title,
      embeds: [embed]
    });

    const requests = [];
    const invalidErrors = [];
    for (const webhookUrl of webhookUrls) {
      if (!isDiscordWebhookUrl(webhookUrl)) {
        invalidErrors.push(
          "Discord webhook URL must start with https://discord.com/api/webhooks/ or https://discordapp.com/api/webhooks/"
        );
        continue;
      }
      requests.push({
        enabled: true,
        ready: true,
        target: webhookUrl,
        method: "POST",
        url: webhookUrl,
        headers: {
          "Content-Type": "application/json"
        },
        body: payloadStr
      });
    }

    if (requests.length === 0) {
      return {
        enabled: true,
        ready: false,
        reason: invalidErrors[0] || "Invalid Discord webhook URL",
        requests: [],
        invalidErrors
      };
    }

    return {
      enabled: true,
      ready: true,
      requests,
      invalidErrors
    };
  }

  function buildDiscordRequest(config, alert = {}) {
    const batch = buildDiscordRequests(config, alert);
    if (!batch.enabled || !batch.ready) {
      return { enabled: batch.enabled, ready: false, reason: batch.reason };
    }
    return batch.requests[0];
  }

  function normalizePushoverPriority(rawPriority) {
    const parsed = Number.parseInt(String(rawPriority ?? "2"), 10);
    if (!Number.isFinite(parsed)) return 2;
    return Math.max(-2, Math.min(2, parsed));
  }

  function buildPushoverRequests(config, alert = {}) {
    const cfg = config || {};
    if (!cfg.pushoverEnabled) {
      return { enabled: false, ready: false, reason: "disabled", requests: [], invalidErrors: [] };
    }
    const appToken = cleanStr(cfg.pushoverAppToken);
    const userKeys = splitMultiValues(cfg.pushoverUserKey);
    if (!appToken || userKeys.length === 0) {
      return { enabled: true, ready: false, reason: "Missing Pushover app token or user key", requests: [], invalidErrors: [] };
    }

    const priority = normalizePushoverPriority(cfg.pushoverPriority);
    const title = cleanStr(alert.title) || "District Ticket Alert";
    const message = cleanStr(alert.body) || title;
    const clickUrl = cleanStr(alert.clickUrl);

    const requests = [];
    const invalidErrors = [];
    for (const userKey of userKeys) {
      if (/\s/.test(userKey)) {
        invalidErrors.push("Pushover user key contains whitespace");
        continue;
      }
      const payload = {
        token: appToken,
        user: userKey,
        title: title.slice(0, 250),
        message: message.slice(0, 1024),
        priority
      };
      if (priority === 2) {
        payload.retry = 30;
        payload.expire = 300;
      }
      if (isHttpsUrl(clickUrl)) {
        payload.url = clickUrl;
        payload.url_title = "Open District Checkout";
      }
      requests.push({
        enabled: true,
        ready: true,
        target: userKey,
        method: "POST",
        url: "https://api.pushover.net/1/messages.json",
        headers: {
          "Content-Type": "application/json"
        },
        body: JSON.stringify(payload)
      });
    }

    if (requests.length === 0) {
      return {
        enabled: true,
        ready: false,
        reason: invalidErrors[0] || "Invalid Pushover user key",
        requests: [],
        invalidErrors
      };
    }

    return {
      enabled: true,
      ready: true,
      requests,
      invalidErrors
    };
  }

  function buildPushoverRequest(config, alert = {}) {
    const batch = buildPushoverRequests(config, alert);
    if (!batch.enabled || !batch.ready) {
      return { enabled: batch.enabled, ready: false, reason: batch.reason };
    }
    return batch.requests[0];
  }

  function parseEmailRecipients(rawTo) {
    return splitMultiValues(rawTo).filter((s) => {
      const parts = s.split("@");
      return parts.length === 2 && Boolean(parts[0]) && Boolean(parts[1]) && !/\s/.test(s);
    });
  }

  function buildEmailRequests(config, alert = {}) {
    const cfg = config || {};
    if (!cfg.emailEnabled) {
      return { enabled: false, ready: false, reason: "disabled", requests: [], invalidErrors: [] };
    }
    const apiKey = cleanStr(cfg.resendApiKey);
    const recipients = parseEmailRecipients(cfg.emailTo);
    const fromAddr = cleanStr(cfg.emailFrom) || "onboarding@resend.dev";
    if (!apiKey || recipients.length === 0) {
      return { enabled: true, ready: false, reason: "Missing Resend API key or valid recipient email", requests: [], invalidErrors: [] };
    }
    if (!fromAddr.includes("@") || /\s/.test(fromAddr)) {
      return { enabled: true, ready: false, reason: "Invalid sender email address", requests: [], invalidErrors: [] };
    }

    const title = cleanStr(alert.title) || "District Ticket Alert";
    const textBody = formatAlertText(alert);
    const requests = [];
    for (let i = 0; i < recipients.length; i += 50) {
      const batch = recipients.slice(i, i + 50);
      requests.push({
        enabled: true,
        ready: true,
        target: batch.join(", "),
        method: "POST",
        url: "https://api.resend.com/emails",
        headers: {
          Authorization: `Bearer ${apiKey}`,
          "Content-Type": "application/json"
        },
        body: JSON.stringify({
          from: fromAddr,
          to: batch,
          subject: title.slice(0, 250),
          text: textBody
        })
      });
    }

    return {
      enabled: true,
      ready: true,
      requests,
      invalidErrors: []
    };
  }

  function buildEmailRequest(config, alert = {}) {
    const batch = buildEmailRequests(config, alert);
    if (!batch.enabled || !batch.ready) {
      return { enabled: batch.enabled, ready: false, reason: batch.reason };
    }
    return batch.requests[0];
  }

  function buildGmailWebhookRequests(config, alert = {}) {
    const cfg = config || {};
    if (!cfg.gmailWebhookEnabled) {
      return { enabled: false, ready: false, reason: "disabled", requests: [], invalidErrors: [] };
    }
    const webhookUrl = cleanStr(cfg.gmailWebhookUrl);
    const secret = cleanStr(cfg.gmailWebhookSecret);
    const rawRecipients = splitMultiValues(cfg.gmailTo);
    if (!webhookUrl) {
      return { enabled: true, ready: false, reason: "Missing Gmail Webhook URL", requests: [], invalidErrors: [] };
    }
    if (!isHttpsUrl(webhookUrl)) {
      return { enabled: true, ready: false, reason: "Gmail Webhook URL must use https://", requests: [], invalidErrors: [] };
    }
    if (!secret) {
      return { enabled: true, ready: false, reason: "Missing Gmail Webhook secret", requests: [], invalidErrors: [] };
    }
    if (rawRecipients.length === 0) {
      return { enabled: true, ready: false, reason: "Missing Gmail recipient email(s)", requests: [], invalidErrors: [] };
    }

    const recipients = [];
    const invalidErrors = [];
    for (const addr of rawRecipients) {
      const parts = addr.split("@");
      if (parts.length === 2 && Boolean(parts[0]) && Boolean(parts[1]) && !/\s/.test(addr)) {
        recipients.push(addr);
      } else {
        invalidErrors.push(`Invalid Gmail recipient "${addr}"`);
      }
    }

    if (recipients.length === 0) {
      return {
        enabled: true,
        ready: false,
        reason: invalidErrors[0] || "Invalid Gmail recipient email",
        requests: [],
        invalidErrors
      };
    }

    const title = cleanStr(alert.title) || "District Ticket Alert";
    const textBody = formatAlertText(alert);
    const requests = recipients.map((to) => ({
      enabled: true,
      ready: true,
      target: to,
      method: "POST",
      url: webhookUrl,
      headers: {
        "Content-Type": "application/json"
      },
      body: JSON.stringify({
        secret,
        to,
        subject: title.slice(0, 250),
        body: textBody
      })
    }));

    return {
      enabled: true,
      ready: true,
      requests,
      invalidErrors
    };
  }

  function buildGmailWebhookRequest(config, alert = {}) {
    const batch = buildGmailWebhookRequests(config, alert);
    if (!batch.enabled || !batch.ready) {
      return { enabled: batch.enabled, ready: false, reason: batch.reason };
    }
    return batch.requests[0];
  }

  const CALLMEBOT_PHONE_RE = /^\+?\d{7,18}$/;
  const CALLMEBOT_UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

  function normalizeCallMeBotRecipient(rawRecipient, { allowUuid = false } = {}) {
    const trimmed = cleanStr(rawRecipient);
    if (allowUuid && CALLMEBOT_UUID_RE.test(trimmed)) {
      return trimmed;
    }
    return trimmed.replace(/[\s()-]+/g, "");
  }

  function isValidCallMeBotRecipient(recipient, { allowUuid = false } = {}) {
    if (CALLMEBOT_PHONE_RE.test(recipient)) {
      return true;
    }
    return Boolean(allowUuid && CALLMEBOT_UUID_RE.test(recipient));
  }

  function parseCallMeBotTargets(rawPhone, rawApiKey, { allowUuid = false, label = "CallMeBot" } = {}) {
    const phoneEntries = splitMultiValues(rawPhone);
    const keyEntries = splitMultiValues(rawApiKey);
    if (phoneEntries.length === 0) {
      return {
        targets: [],
        invalidErrors: [`Missing ${label} ${allowUuid ? "phone/UUID" : "phone"}`]
      };
    }

    const targets = [];
    const invalidErrors = [];
    const seenPairs = new Set();

    for (let i = 0; i < phoneEntries.length; i++) {
      const entry = phoneEntries[i];
      const colonIdx = entry.indexOf(":");
      let rawRecip;
      let apiKey;
      if (colonIdx !== -1) {
        rawRecip = entry.slice(0, colonIdx);
        apiKey = entry.slice(colonIdx + 1).trim();
      } else {
        rawRecip = entry;
        if (keyEntries.length === phoneEntries.length) {
          apiKey = keyEntries[i];
        } else if (keyEntries.length === 1) {
          apiKey = keyEntries[0];
        } else {
          apiKey = "";
        }
      }

      const phone = normalizeCallMeBotRecipient(rawRecip, { allowUuid });
      if (!phone || !apiKey) {
        invalidErrors.push(`Missing ${label} ${allowUuid ? "phone/UUID" : "phone"} or CallMeBot API key`);
        continue;
      }
      if (!isValidCallMeBotRecipient(phone, { allowUuid })) {
        invalidErrors.push(`Invalid ${label} ${allowUuid ? "phone number or UUID" : "phone number"} format`);
        continue;
      }

      const pairKey = `${phone}:${apiKey}`;
      if (!seenPairs.has(pairKey)) {
        seenPairs.add(pairKey);
        targets.push({ phone, apiKey });
      }
    }

    return { targets, invalidErrors };
  }

  function buildCallMeBotRequests(config, alert = {}, spec) {
    const cfg = config || {};
    if (!cfg[spec.enabledKey]) {
      return { enabled: false, ready: false, reason: "disabled", requests: [], invalidErrors: [] };
    }
    if (!isHttpsUrl(spec.endpoint)) {
      return { enabled: true, ready: false, reason: `${spec.label} endpoint must use https://`, requests: [], invalidErrors: [] };
    }

    const { targets, invalidErrors } = parseCallMeBotTargets(cfg[spec.phoneKey], cfg[spec.apiKeyKey], {
      allowUuid: spec.allowUuid,
      label: spec.label
    });

    if (targets.length === 0) {
      return {
        enabled: true,
        ready: false,
        reason: invalidErrors[0] || `Missing ${spec.label} ${spec.allowUuid ? "phone/UUID" : "phone"} or CallMeBot API key`,
        requests: [],
        invalidErrors
      };
    }

    const textPayload = formatAlertText(alert).slice(0, 2000);
    const requests = targets.map(({ phone, apiKey }) => {
      const params = new URLSearchParams({
        phone,
        text: textPayload,
        apikey: apiKey
      });
      return {
        enabled: true,
        ready: true,
        target: phone,
        method: "GET",
        url: `${spec.endpoint}?${params.toString()}`,
        headers: {},
        body: undefined
      };
    });

    return {
      enabled: true,
      ready: true,
      requests,
      invalidErrors
    };
  }

  function buildWhatsappRequests(config, alert = {}) {
    return buildCallMeBotRequests(config, alert, {
      label: "WhatsApp",
      enabledKey: "whatsappEnabled",
      phoneKey: "whatsappPhone",
      apiKeyKey: "whatsappApiKey",
      endpoint: "https://api.callmebot.com/whatsapp.php",
      allowUuid: false
    });
  }

  function buildWhatsappRequest(config, alert = {}) {
    const batch = buildWhatsappRequests(config, alert);
    if (!batch.enabled || !batch.ready) {
      return { enabled: batch.enabled, ready: false, reason: batch.reason };
    }
    return batch.requests[0];
  }

  function buildWhatsappBridgeRequests(config, alert = {}) {
    const cfg = config || {};
    if (!cfg.whatsappBridgeEnabled) {
      return { enabled: false, ready: false, reason: "disabled", requests: [], invalidErrors: [] };
    }

    const rawUrl = cfg.whatsappBridgeUrl === undefined || cfg.whatsappBridgeUrl === null
      ? "http://127.0.0.1:8787/send"
      : String(cfg.whatsappBridgeUrl);
    const bridgeUrl = cleanStr(rawUrl).replace(/\/+$/, "");
    const token = cleanStr(cfg.whatsappBridgeToken);
    const rawRecipients = splitMultiValues(cfg.whatsappBridgeRecipients);

    if (!bridgeUrl) {
      return { enabled: true, ready: false, reason: "Missing WhatsApp Bridge URL", requests: [], invalidErrors: [] };
    }
    if (!isLoopbackBridgeUrl(bridgeUrl) && !isHttpsUrl(bridgeUrl)) {
      return {
        enabled: true,
        ready: false,
        reason: "WhatsApp Bridge URL must use http://127.0.0.1, http://localhost, or https://",
        requests: [],
        invalidErrors: []
      };
    }
    if (!token) {
      return { enabled: true, ready: false, reason: "Missing WhatsApp Bridge token", requests: [], invalidErrors: [] };
    }
    if (rawRecipients.length === 0) {
      return { enabled: true, ready: false, reason: "Missing WhatsApp Bridge recipient phone(s)", requests: [], invalidErrors: [] };
    }

    const recipients = [];
    const seenDigits = new Set();
    const invalidErrors = [];
    for (const entry of rawRecipients) {
      const normalized = normalizeCallMeBotRecipient(entry, { allowUuid: false });
      if (!CALLMEBOT_PHONE_RE.test(normalized)) {
        invalidErrors.push(`Invalid WhatsApp Bridge phone "${entry}"`);
        continue;
      }
      const digits = normalized.replace(/^\+/, "");
      if (!seenDigits.has(digits)) {
        seenDigits.add(digits);
        recipients.push(normalized);
      }
    }

    if (recipients.length === 0) {
      return {
        enabled: true,
        ready: false,
        reason: invalidErrors[0] || "Invalid WhatsApp Bridge recipient phone",
        requests: [],
        invalidErrors
      };
    }

    return {
      enabled: true,
      ready: true,
      requests: [
        {
          enabled: true,
          ready: true,
          target: recipients.join(", "),
          method: "POST",
          url: bridgeUrl,
          headers: {
            "Content-Type": "application/json",
            "X-Bridge-Token": token
          },
          body: JSON.stringify({
            recipients,
            message: formatAlertText(alert)
          })
        }
      ],
      invalidErrors
    };
  }

  function buildWhatsappBridgeRequest(config, alert = {}) {
    const batch = buildWhatsappBridgeRequests(config, alert);
    if (!batch.enabled || !batch.ready) {
      return { enabled: batch.enabled, ready: false, reason: batch.reason };
    }
    return batch.requests[0];
  }

  function buildSignalRequests(config, alert = {}) {
    return buildCallMeBotRequests(config, alert, {
      label: "Signal",
      enabledKey: "signalEnabled",
      phoneKey: "signalPhone",
      apiKeyKey: "signalApiKey",
      endpoint: "https://signal.callmebot.com/signal/send.php",
      allowUuid: true
    });
  }

  function buildSignalRequest(config, alert = {}) {
    const batch = buildSignalRequests(config, alert);
    if (!batch.enabled || !batch.ready) {
      return { enabled: batch.enabled, ready: false, reason: batch.reason };
    }
    return batch.requests[0];
  }

  const BATCH_BUILDERS = {
    telegram: buildTelegramRequests,
    discord: buildDiscordRequests,
    pushover: buildPushoverRequests,
    email: buildEmailRequests,
    gmailWebhook: buildGmailWebhookRequests,
    whatsapp: buildWhatsappRequests,
    whatsappBridge: buildWhatsappBridgeRequests,
    signal: buildSignalRequests
  };

  async function sendChannelRequest(channel, label, spec, fetchFn) {
    if (!isAllowedChannelUrl(channel, spec && spec.url)) {
      throw new Error(
        channel === "whatsappBridge"
          ? "WhatsApp Bridge URL must use loopback http(s)://127.0.0.1|localhost or https://"
          : "Insecure non-HTTPS URL rejected"
      );
    }
    if (!fetchFn) {
      return {
        channel,
        label,
        target: spec.target || "",
        enabled: true,
        skipped: false,
        ok: false,
        status: "failed",
        error: "fetch API unavailable"
      };
    }

    const fetchOpts = {
      method: spec.method,
      headers: spec.headers
    };
    if (spec.method !== "GET" && spec.body !== undefined) {
      fetchOpts.body = spec.body;
    }

    let controller = null;
    let timeoutId = null;
    if (typeof AbortController === "function") {
      controller = new AbortController();
      timeoutId = setTimeout(() => {
        try { controller.abort(); } catch (_) {}
      }, FETCH_TIMEOUT_MS);
      if (timeoutId && typeof timeoutId.unref === "function") {
        timeoutId.unref();
      }
      fetchOpts.signal = controller.signal;
    }

    let resp;
    try {
      resp = await fetchFn(spec.url, fetchOpts);
      if (!resp || !resp.ok) {
        const code = resp && resp.status !== undefined ? resp.status : "unknown";
        throw new Error(`HTTP ${code}`);
      }

      if (channel === "gmailWebhook" || channel === "whatsappBridge") {
        let parsed = null;
        if (typeof resp.text === "function") {
          const rawText = await resp.text();
          if (rawText) {
            try {
              parsed = JSON.parse(rawText);
            } catch (_) {
              parsed = null;
            }
          }
        } else if (typeof resp.json === "function") {
          try {
            parsed = await resp.json();
          } catch (_) {
            parsed = null;
          }
        }
        if (parsed && parsed.ok === false) {
          const fallbackMsg = channel === "whatsappBridge"
            ? "WhatsApp Bridge returned ok=false"
            : "Gmail Webhook returned ok=false";
          throw new Error(redactSecrets(parsed.error || fallbackMsg));
        }
      }
    } catch (err) {
      const msg = err && err.name === "AbortError"
        ? `Request timed out after ${FETCH_TIMEOUT_MS}ms`
        : (err && err.message ? err.message : String(err || "Request failed"));
      throw new Error(redactSecrets(msg));
    } finally {
      if (timeoutId !== null) {
        clearTimeout(timeoutId);
      }
    }

    return {
      channel,
      label,
      target: spec.target || "",
      enabled: true,
      skipped: false,
      ok: true,
      status: "sent",
      httpStatus: resp.status ?? 200
    };
  }

  async function dispatchAlerts(config, alert = {}, options = {}) {
    const fetchFn = options.fetchFn || (typeof fetch === "function" ? fetch.bind(globalThis) : null);
    const results = {};
    const summaryList = [];
    const activeTasks = [];
    const channelMeta = new Map();

    for (const { key, label } of CHANNEL_SPECS) {
      const batch = BATCH_BUILDERS[key](config, alert);
      if (!batch.enabled) {
        const res = {
          channel: key,
          label,
          enabled: false,
          skipped: true,
          ok: true,
          status: "skipped",
          reason: "disabled"
        };
        results[key] = res;
        summaryList.push(res);
        continue;
      }
      if (!batch.ready || batch.requests.length === 0) {
        const res = {
          channel: key,
          label,
          enabled: true,
          skipped: true,
          ok: false,
          status: "skipped",
          reason: batch.reason
        };
        results[key] = res;
        summaryList.push(res);
        continue;
      }

      const invalidErrors = Array.isArray(batch.invalidErrors) ? batch.invalidErrors : [];
      channelMeta.set(key, { label, invalidErrors, outcomes: [] });
      for (const spec of batch.requests) {
        activeTasks.push({ key, label, spec });
      }
    }

    const settled = await Promise.allSettled(
      activeTasks.map(({ key, label, spec }) => sendChannelRequest(key, label, spec, fetchFn))
    );

    let sentCount = 0;
    let failedCount = 0;

    for (let i = 0; i < activeTasks.length; i++) {
      const { key, label, spec } = activeTasks[i];
      const outcome = settled[i];
      let targetRes;
      if (outcome.status === "fulfilled") {
        targetRes = outcome.value;
        if (targetRes.ok) {
          sentCount += 1;
        } else {
          failedCount += 1;
        }
      } else {
        failedCount += 1;
        const msg = redactSecrets(
          outcome.reason && outcome.reason.message
            ? outcome.reason.message
            : String(outcome.reason || "Request failed")
        );
        targetRes = {
          channel: key,
          label,
          target: spec.target || "",
          enabled: true,
          skipped: false,
          ok: false,
          status: "failed",
          error: msg
        };
      }
      channelMeta.get(key).outcomes.push(targetRes);
    }

    for (const { key } of CHANNEL_SPECS) {
      const meta = channelMeta.get(key);
      if (!meta) continue;

      const { label, invalidErrors, outcomes } = meta;
      failedCount += invalidErrors.length;
      const sentTargets = outcomes.filter((o) => o.ok).length;
      const failedTargets = outcomes.filter((o) => !o.ok).length + invalidErrors.length;
      const targetCount = outcomes.length + invalidErrors.length;
      const allErrors = [
        ...outcomes.filter((o) => !o.ok).map((o) => redactSecrets(o.error || "Request failed")),
        ...invalidErrors.map((e) => redactSecrets(e))
      ];

      let res;
      if (outcomes.length === 1 && invalidErrors.length === 0) {
        res = Object.assign({}, outcomes[0], {
          targetCount: 1,
          sentTargets,
          failedTargets,
          targetResults: outcomes
        });
      } else {
        const allOk = failedTargets === 0 && sentTargets > 0;
        const status = allOk ? "sent" : (sentTargets > 0 ? "partial" : "failed");
        res = {
          channel: key,
          label,
          enabled: true,
          skipped: false,
          ok: allOk,
          status,
          targetCount,
          sentTargets,
          failedTargets,
          targetResults: outcomes,
          error: allErrors.length > 0 ? allErrors.join("; ") : undefined
        };
      }
      results[key] = res;
      summaryList.push(res);
    }

    const skippedCount = summaryList.filter((r) => r.skipped).length;
    return {
      attemptedCount: activeTasks.length,
      sentCount,
      failedCount,
      skippedCount,
      results,
      summaryList
    };
  }

  async function playChime(options = {}) {
    if (holdHygieneMod && typeof holdHygieneMod.playChime === "function") {
      return holdHygieneMod.playChime(options);
    }
    return { ok: false, played: false, reason: "Audio chime helper unavailable" };
  }

  return {
    CHANNEL_SPECS,
    CHIME_FREQUENCIES_HZ,
    FETCH_TIMEOUT_MS,
    redactSecrets,
    isHttpsUrl,
    isLoopbackBridgeUrl,
    splitMultiValues,
    formatAlertText,
    normalizePushoverPriority,
    buildTelegramRequest,
    buildTelegramRequests,
    buildDiscordRequest,
    buildDiscordRequests,
    buildPushoverRequest,
    buildPushoverRequests,
    buildEmailRequest,
    buildEmailRequests,
    buildGmailWebhookRequest,
    buildGmailWebhookRequests,
    buildWhatsappRequest,
    buildWhatsappRequests,
    buildWhatsappBridgeRequest,
    buildWhatsappBridgeRequests,
    buildSignalRequest,
    buildSignalRequests,
    dispatchAlerts,
    playChime
  };
}));

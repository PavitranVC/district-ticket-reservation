(function (root, factory) {
  if (typeof module === "object" && module.exports) {
    module.exports = factory();
  } else {
    root.DistrictMultiNotifier = factory();
  }
}(typeof globalThis !== "undefined" ? globalThis : this, function () {
  "use strict";

  const CHANNEL_SPECS = [
    { key: "telegram", label: "Telegram" },
    { key: "discord", label: "Discord" },
    { key: "pushover", label: "Pushover" },
    { key: "email", label: "Email (Resend)" },
    { key: "whatsapp", label: "WhatsApp" },
    { key: "signal", label: "Signal" }
  ];

  const DISCORD_WEBHOOK_RE = /^https:\/\/(?:discord|discordapp)\.com\/api\/webhooks\/\S+$/i;
  const CHIME_FREQUENCIES_HZ = [523.25, 659.25, 783.99, 1046.5];

  function cleanStr(value) {
    return String(value ?? "").trim();
  }

  function isHttpUrl(url) {
    return /^https?:\/\/\S+$/i.test(cleanStr(url));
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

  function buildTelegramRequest(config, alert = {}) {
    const cfg = config || {};
    if (!cfg.telegramEnabled) {
      return { enabled: false, ready: false, reason: "disabled" };
    }
    const token = cleanStr(cfg.telegramBotToken);
    const chatId = cleanStr(cfg.telegramChatId);
    if (!token || !chatId) {
      return { enabled: true, ready: false, reason: "Missing Telegram bot token or chat ID" };
    }
    if (/[\s/?#]/.test(token)) {
      return { enabled: true, ready: false, reason: "Invalid Telegram bot token format" };
    }
    return {
      enabled: true,
      ready: true,
      method: "POST",
      url: `https://api.telegram.org/bot${token}/sendMessage`,
      headers: {
        "Content-Type": "application/json"
      },
      body: JSON.stringify({
        chat_id: chatId,
        text: formatAlertText(alert).slice(0, 4096),
        disable_web_page_preview: true
      })
    };
  }

  function buildDiscordRequest(config, alert = {}) {
    const cfg = config || {};
    if (!cfg.discordEnabled) {
      return { enabled: false, ready: false, reason: "disabled" };
    }
    const webhookUrl = cleanStr(cfg.discordWebhookUrl);
    if (!webhookUrl) {
      return { enabled: true, ready: false, reason: "Missing Discord webhook URL" };
    }
    if (!DISCORD_WEBHOOK_RE.test(webhookUrl)) {
      return {
        enabled: true,
        ready: false,
        reason: "Discord webhook URL must start with https://discord.com/api/webhooks/ or https://discordapp.com/api/webhooks/"
      };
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
    if (isHttpUrl(clickUrl)) {
      embed.url = clickUrl;
    }

    return {
      enabled: true,
      ready: true,
      method: "POST",
      url: webhookUrl,
      headers: {
        "Content-Type": "application/json"
      },
      body: JSON.stringify({
        username: "District Ticket Watcher",
        content: priority === "urgent" ? `**${title}**` : title,
        embeds: [embed]
      })
    };
  }

  function normalizePushoverPriority(rawPriority) {
    const parsed = Number.parseInt(String(rawPriority ?? "2"), 10);
    if (!Number.isFinite(parsed)) return 2;
    return Math.max(-2, Math.min(2, parsed));
  }

  function buildPushoverRequest(config, alert = {}) {
    const cfg = config || {};
    if (!cfg.pushoverEnabled) {
      return { enabled: false, ready: false, reason: "disabled" };
    }
    const appToken = cleanStr(cfg.pushoverAppToken);
    const userKey = cleanStr(cfg.pushoverUserKey);
    if (!appToken || !userKey) {
      return { enabled: true, ready: false, reason: "Missing Pushover app token or user key" };
    }

    const priority = normalizePushoverPriority(cfg.pushoverPriority);
    const title = cleanStr(alert.title) || "District Ticket Alert";
    const message = cleanStr(alert.body) || title;
    const clickUrl = cleanStr(alert.clickUrl);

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
    if (isHttpUrl(clickUrl)) {
      payload.url = clickUrl;
      payload.url_title = "Open District Checkout";
    }

    return {
      enabled: true,
      ready: true,
      method: "POST",
      url: "https://api.pushover.net/1/messages.json",
      headers: {
        "Content-Type": "application/json"
      },
      body: JSON.stringify(payload)
    };
  }

  function parseEmailRecipients(rawTo) {
    return cleanStr(rawTo)
      .split(",")
      .map((s) => s.trim())
      .filter((s) => s.includes("@") && !/\s/.test(s));
  }

  function buildEmailRequest(config, alert = {}) {
    const cfg = config || {};
    if (!cfg.emailEnabled) {
      return { enabled: false, ready: false, reason: "disabled" };
    }
    const apiKey = cleanStr(cfg.resendApiKey);
    const recipients = parseEmailRecipients(cfg.emailTo);
    const fromAddr = cleanStr(cfg.emailFrom) || "onboarding@resend.dev";
    if (!apiKey || recipients.length === 0) {
      return { enabled: true, ready: false, reason: "Missing Resend API key or valid recipient email" };
    }
    if (!fromAddr.includes("@") || /\s/.test(fromAddr)) {
      return { enabled: true, ready: false, reason: "Invalid sender email address" };
    }

    const title = cleanStr(alert.title) || "District Ticket Alert";
    const textBody = formatAlertText(alert);

    return {
      enabled: true,
      ready: true,
      method: "POST",
      url: "https://api.resend.com/emails",
      headers: {
        Authorization: `Bearer ${apiKey}`,
        "Content-Type": "application/json"
      },
      body: JSON.stringify({
        from: fromAddr,
        to: recipients,
        subject: title.slice(0, 250),
        text: textBody
      })
    };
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

  function buildCallMeBotRequest(config, alert = {}, spec) {
    const cfg = config || {};
    if (!cfg[spec.enabledKey]) {
      return { enabled: false, ready: false, reason: "disabled" };
    }
    const phone = normalizeCallMeBotRecipient(cfg[spec.phoneKey], { allowUuid: spec.allowUuid });
    const apiKey = cleanStr(cfg[spec.apiKeyKey]);
    if (!phone || !apiKey) {
      return {
        enabled: true,
        ready: false,
        reason: `Missing ${spec.label} ${spec.allowUuid ? "phone/UUID" : "phone"} or CallMeBot API key`
      };
    }
    if (!isValidCallMeBotRecipient(phone, { allowUuid: spec.allowUuid })) {
      return {
        enabled: true,
        ready: false,
        reason: `Invalid ${spec.label} ${spec.allowUuid ? "phone number or UUID" : "phone number"} format`
      };
    }

    const params = new URLSearchParams({
      phone,
      text: formatAlertText(alert).slice(0, 2000),
      apikey: apiKey
    });

    return {
      enabled: true,
      ready: true,
      method: "GET",
      url: `${spec.endpoint}?${params.toString()}`,
      headers: {},
      body: undefined
    };
  }

  function buildWhatsappRequest(config, alert = {}) {
    return buildCallMeBotRequest(config, alert, {
      label: "WhatsApp",
      enabledKey: "whatsappEnabled",
      phoneKey: "whatsappPhone",
      apiKeyKey: "whatsappApiKey",
      endpoint: "https://api.callmebot.com/whatsapp.php",
      allowUuid: false
    });
  }

  function buildSignalRequest(config, alert = {}) {
    return buildCallMeBotRequest(config, alert, {
      label: "Signal",
      enabledKey: "signalEnabled",
      phoneKey: "signalPhone",
      apiKeyKey: "signalApiKey",
      endpoint: "https://signal.callmebot.com/signal/send.php",
      allowUuid: true
    });
  }

  const BUILDERS = {
    telegram: buildTelegramRequest,
    discord: buildDiscordRequest,
    pushover: buildPushoverRequest,
    email: buildEmailRequest,
    whatsapp: buildWhatsappRequest,
    signal: buildSignalRequest
  };

  async function sendChannelRequest(channel, label, spec, fetchFn) {
    if (!fetchFn) {
      return {
        channel,
        label,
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

    const resp = await fetchFn(spec.url, fetchOpts);
    if (!resp || !resp.ok) {
      const code = resp && resp.status !== undefined ? resp.status : "unknown";
      throw new Error(`HTTP ${code}`);
    }

    return {
      channel,
      label,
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

    for (const { key, label } of CHANNEL_SPECS) {
      const spec = BUILDERS[key](config, alert);
      if (!spec.enabled) {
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
      if (!spec.ready) {
        const res = {
          channel: key,
          label,
          enabled: true,
          skipped: true,
          ok: false,
          status: "skipped",
          reason: spec.reason
        };
        results[key] = res;
        summaryList.push(res);
        continue;
      }

      activeTasks.push({ key, label, spec });
    }

    const settled = await Promise.allSettled(
      activeTasks.map(({ key, label, spec }) => sendChannelRequest(key, label, spec, fetchFn))
    );

    let sentCount = 0;
    let failedCount = 0;

    for (let i = 0; i < activeTasks.length; i++) {
      const { key, label } = activeTasks[i];
      const outcome = settled[i];
      let res;
      if (outcome.status === "fulfilled") {
        res = outcome.value;
        if (res.ok) {
          sentCount += 1;
        } else {
          failedCount += 1;
        }
      } else {
        failedCount += 1;
        const msg = outcome.reason && outcome.reason.message
          ? outcome.reason.message
          : String(outcome.reason || "Request failed");
        res = {
          channel: key,
          label,
          enabled: true,
          skipped: false,
          ok: false,
          status: "failed",
          error: msg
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
    const AudioContextCtor =
      options.AudioContextCtor ||
      (typeof globalThis !== "undefined" ? (globalThis.AudioContext || globalThis.webkitAudioContext) : null);

    if (typeof AudioContextCtor !== "function") {
      return { ok: false, played: false, reason: "AudioContext unavailable" };
    }

    let ctx = null;
    try {
      ctx = new AudioContextCtor();
      if (ctx.state === "suspended" && typeof ctx.resume === "function") {
        try {
          await ctx.resume();
        } catch (_) {
          // Ignore resume rejection; check state below
        }
      }
      if (ctx.state === "suspended") {
        if (typeof ctx.close === "function") {
          try {
            await ctx.close();
          } catch (_) {
            // Ignore close errors
          }
        }
        return { ok: false, played: false, reason: "AudioContext suspended" };
      }

      const baseTime = Number.isFinite(ctx.currentTime) ? ctx.currentTime : 0;
      const stepSec = 0.11;
      const noteDurSec = 0.34;

      for (let i = 0; i < CHIME_FREQUENCIES_HZ.length; i++) {
        const freq = CHIME_FREQUENCIES_HZ[i];
        const startAt = baseTime + i * stepSec;
        const osc = ctx.createOscillator();
        const gain = ctx.createGain();
        osc.type = i === CHIME_FREQUENCIES_HZ.length - 1 ? "sine" : "triangle";
        osc.frequency.setValueAtTime(freq, startAt);

        gain.gain.setValueAtTime(0.0001, startAt);
        gain.gain.linearRampToValueAtTime(0.22, startAt + 0.015);
        gain.gain.exponentialRampToValueAtTime(0.0001, startAt + noteDurSec);

        osc.connect(gain);
        gain.connect(ctx.destination);
        osc.start(startAt);
        osc.stop(startAt + noteDurSec + 0.02);
      }

      const closeDelayMs = Number.isFinite(options.closeDelayMs) ? options.closeDelayMs : 1200;
      if (typeof ctx.close === "function" && closeDelayMs > 0) {
        const closeTimer = setTimeout(() => {
          try {
            ctx.close();
          } catch (_) {
            // Ignore close errors
          }
        }, closeDelayMs);
        if (closeTimer && typeof closeTimer.unref === "function") {
          closeTimer.unref();
        }
      }

      return { ok: true, played: true, notes: CHIME_FREQUENCIES_HZ.length };
    } catch (err) {
      if (ctx && typeof ctx.close === "function") {
        try {
          await ctx.close();
        } catch (_) {
          // Ignore close errors
        }
      }
      return {
        ok: false,
        played: false,
        reason: err && err.message ? err.message : String(err || "Audio playback failed")
      };
    }
  }

  return {
    CHANNEL_SPECS,
    CHIME_FREQUENCIES_HZ,
    formatAlertText,
    normalizePushoverPriority,
    buildTelegramRequest,
    buildDiscordRequest,
    buildPushoverRequest,
    buildEmailRequest,
    buildWhatsappRequest,
    buildSignalRequest,
    dispatchAlerts,
    playChime
  };
}));

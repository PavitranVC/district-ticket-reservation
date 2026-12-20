const { describe, it } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");

const multiNotifier = require("../lib/multi_notifier.js");
const theatres = require("../lib/theatres.js");

function createFakeAudioContext({ suspended = false } = {}) {
  const oscillators = [];
  const gains = [];
  let closed = false;

  class FakeAudioContext {
    constructor() {
      this.currentTime = 1.0;
      this.state = suspended ? "suspended" : "running";
      this.destination = { id: "speakers" };
    }
    async resume() {
      // Remains suspended in suspended test mode
    }
    async close() {
      closed = true;
      this.state = "closed";
    }
    createOscillator() {
      const osc = {
        type: "sine",
        startedAt: null,
        stoppedAt: null,
        connectedTo: null,
        frequency: {
          value: null,
          at: null,
          setValueAtTime(freq, t) {
            this.value = freq;
            this.at = t;
          }
        },
        connect(target) {
          this.connectedTo = target;
        },
        start(t) {
          this.startedAt = t;
        },
        stop(t) {
          this.stoppedAt = t;
        }
      };
      oscillators.push(osc);
      return osc;
    }
    createGain() {
      const g = {
        connectedTo: null,
        ramps: [],
        gain: {
          setValueAtTime(v, t) {
            g.ramps.push(["set", v, t]);
          },
          linearRampToValueAtTime(v, t) {
            g.ramps.push(["linear", v, t]);
          },
          exponentialRampToValueAtTime(v, t) {
            g.ramps.push(["exp", v, t]);
          }
        },
        connect(target) {
          this.connectedTo = target;
        }
      };
      gains.push(g);
      return g;
    }
  }

  return {
    FakeAudioContext,
    oscillators,
    gains,
    isClosed: () => closed
  };
}

describe("multi_notifier request builders and validation", () => {
  const sampleAlert = {
    alertType: "SEAT_LOCKED",
    title: "SEAT LOCKED: Dune: Part Three (H15)",
    priority: "urgent",
    clickUrl: "https://www.district.in/checkout/order-1",
    body: "Movie: Dune: Part Three (IMAX 2D)\nTheatre: PVR Palazzo\nSeats: H15"
  };

  it("skips disabled or incomplete channels cleanly without throwing", () => {
    const disabled = theatres.normalizeConfig({});
    assert.equal(multiNotifier.buildTelegramRequest(disabled, sampleAlert).enabled, false);
    assert.equal(multiNotifier.buildDiscordRequest(disabled, sampleAlert).enabled, false);
    assert.equal(multiNotifier.buildPushoverRequest(disabled, sampleAlert).enabled, false);
    assert.equal(multiNotifier.buildEmailRequest(disabled, sampleAlert).enabled, false);
    assert.equal(multiNotifier.buildGmailWebhookRequest(disabled, sampleAlert).enabled, false);
    assert.equal(multiNotifier.buildWhatsappRequest(disabled, sampleAlert).enabled, false);
    assert.equal(multiNotifier.buildWhatsappBridgeRequest(disabled, sampleAlert).enabled, false);
    assert.equal(multiNotifier.buildSignalRequest(disabled, sampleAlert).enabled, false);

    assert.equal(
      multiNotifier.buildTelegramRequest({ telegramEnabled: true, telegramBotToken: "", telegramChatId: "123" }, sampleAlert).ready,
      false
    );
    assert.equal(
      multiNotifier.buildDiscordRequest({ discordEnabled: true, discordWebhookUrl: "https://example.com/hook" }, sampleAlert).ready,
      false
    );
    assert.equal(
      multiNotifier.buildPushoverRequest({ pushoverEnabled: true, pushoverAppToken: "tok", pushoverUserKey: "" }, sampleAlert).ready,
      false
    );
    assert.equal(
      multiNotifier.buildEmailRequest({ emailEnabled: true, resendApiKey: "re_123", emailTo: "not-an-email" }, sampleAlert).ready,
      false
    );
    assert.equal(
      multiNotifier.buildGmailWebhookRequest({
        gmailWebhookEnabled: true,
        gmailWebhookUrl: "http://script.google.com/macros/s/abc/exec",
        gmailWebhookSecret: "sec",
        gmailTo: "friend@gmail.com"
      }, sampleAlert).ready,
      false
    );
    assert.equal(
      multiNotifier.buildGmailWebhookRequest({
        gmailWebhookEnabled: true,
        gmailWebhookUrl: "https://script.google.com/macros/s/abc/exec",
        gmailWebhookSecret: "",
        gmailTo: "friend@gmail.com"
      }, sampleAlert).ready,
      false
    );
    assert.equal(
      multiNotifier.buildGmailWebhookRequest({
        gmailWebhookEnabled: true,
        gmailWebhookUrl: "https://script.google.com/macros/s/abc/exec",
        gmailWebhookSecret: "sec",
        gmailTo: "not-an-email"
      }, sampleAlert).ready,
      false
    );
    assert.equal(
      multiNotifier.buildWhatsappRequest({ whatsappEnabled: true, whatsappPhone: "abc", whatsappApiKey: "k" }, sampleAlert).ready,
      false
    );
    assert.equal(
      multiNotifier.buildWhatsappBridgeRequest({
        whatsappBridgeEnabled: true,
        whatsappBridgeUrl: "http://192.168.1.50:8787/send",
        whatsappBridgeToken: "tok",
        whatsappBridgeRecipients: "+919876543210"
      }, sampleAlert).ready,
      false
    );
    assert.equal(
      multiNotifier.buildWhatsappBridgeRequest({
        whatsappBridgeEnabled: true,
        whatsappBridgeUrl: "http://127.0.0.1:8787/send",
        whatsappBridgeToken: "",
        whatsappBridgeRecipients: "+919876543210"
      }, sampleAlert).ready,
      false
    );
    assert.equal(
      multiNotifier.buildWhatsappBridgeRequest({
        whatsappBridgeEnabled: true,
        whatsappBridgeUrl: "http://127.0.0.1:8787/send",
        whatsappBridgeToken: "tok",
        whatsappBridgeRecipients: "invalid-phone"
      }, sampleAlert).ready,
      false
    );
    assert.equal(
      multiNotifier.buildSignalRequest({ signalEnabled: true, signalPhone: "abc", signalApiKey: "k" }, sampleAlert).ready,
      false
    );
    assert.equal(
      multiNotifier.buildSignalRequest({ signalEnabled: true, signalPhone: "+919876543210", signalApiKey: "" }, sampleAlert).ready,
      false
    );
  });

  it("builds valid Telegram, Discord, Pushover, Email (Resend), WhatsApp, and Signal requests", () => {
    const cfg = {
      telegramEnabled: true,
      telegramBotToken: "123456:ABC-token",
      telegramChatId: "998877",
      discordEnabled: true,
      discordWebhookUrl: "https://discord.com/api/webhooks/111/secret-hook",
      pushoverEnabled: true,
      pushoverAppToken: "po-app",
      pushoverUserKey: "po-user",
      pushoverPriority: 2,
      emailEnabled: true,
      resendApiKey: "re_secret_123",
      emailTo: "a@example.com, b@example.com",
      emailFrom: "",
      whatsappEnabled: true,
      whatsappPhone: "+91 98765-43210",
      whatsappApiKey: "cmb-key-99",
      signalEnabled: true,
      signalPhone: "+91 98765-43210",
      signalApiKey: "sig-key-77"
    };

    const tg = multiNotifier.buildTelegramRequest(cfg, sampleAlert);
    assert.equal(tg.ready, true);
    assert.equal(tg.url, "https://api.telegram.org/bot123456:ABC-token/sendMessage");
    const tgBody = JSON.parse(tg.body);
    assert.equal(tgBody.chat_id, "998877");
    assert.match(tgBody.text, /SEAT LOCKED/);
    assert.match(tgBody.text, /checkout\/order-1/);

    const dc = multiNotifier.buildDiscordRequest(cfg, sampleAlert);
    assert.equal(dc.ready, true);
    assert.equal(dc.url, "https://discord.com/api/webhooks/111/secret-hook");
    const dcBody = JSON.parse(dc.body);
    assert.equal(dcBody.embeds[0].title, sampleAlert.title);
    assert.equal(dcBody.embeds[0].url, sampleAlert.clickUrl);

    const po = multiNotifier.buildPushoverRequest(cfg, sampleAlert);
    assert.equal(po.ready, true);
    assert.equal(po.url, "https://api.pushover.net/1/messages.json");
    const poBody = JSON.parse(po.body);
    assert.equal(poBody.priority, 2);
    assert.equal(poBody.retry, 30);
    assert.equal(poBody.expire, 300);

    const poHigh = multiNotifier.buildPushoverRequest(
      Object.assign({}, cfg, { pushoverPriority: 1 }),
      sampleAlert
    );
    const poHighBody = JSON.parse(poHigh.body);
    assert.equal(poHighBody.priority, 1);
    assert.equal(poHighBody.retry, undefined);
    assert.equal(poHighBody.expire, undefined);

    const em = multiNotifier.buildEmailRequest(cfg, sampleAlert);
    assert.equal(em.ready, true);
    assert.equal(em.url, "https://api.resend.com/emails");
    assert.equal(em.headers.Authorization, "Bearer re_secret_123");
    const emBody = JSON.parse(em.body);
    assert.equal(emBody.from, "onboarding@resend.dev");
    assert.deepEqual(emBody.to, ["a@example.com", "b@example.com"]);
    assert.equal(emBody.subject, sampleAlert.title);

    const wa = multiNotifier.buildWhatsappRequest(cfg, sampleAlert);
    assert.equal(wa.ready, true);
    assert.equal(wa.method, "GET");
    const parsedWa = new URL(wa.url);
    assert.equal(parsedWa.origin + parsedWa.pathname, "https://api.callmebot.com/whatsapp.php");
    assert.equal(parsedWa.searchParams.get("phone"), "+919876543210");
    assert.equal(parsedWa.searchParams.get("apikey"), "cmb-key-99");
    assert.match(parsedWa.searchParams.get("text"), /PVR Palazzo/);

    const sig = multiNotifier.buildSignalRequest(cfg, sampleAlert);
    assert.equal(sig.ready, true);
    assert.equal(sig.method, "GET");
    const parsedSig = new URL(sig.url);
    assert.equal(parsedSig.origin + parsedSig.pathname, "https://signal.callmebot.com/signal/send.php");
    assert.equal(parsedSig.searchParams.get("phone"), "+919876543210");
    assert.equal(parsedSig.searchParams.get("apikey"), "sig-key-77");
    assert.match(parsedSig.searchParams.get("text"), /PVR Palazzo/);

    const sigUuid = multiNotifier.buildSignalRequest(
      {
        signalEnabled: true,
        signalPhone: "  a1b2c3d4-e5f6-47a8-9b0c-1234567890ab  ",
        signalApiKey: "sig-uuid-key"
      },
      sampleAlert
    );
    assert.equal(sigUuid.ready, true);
    const parsedSigUuid = new URL(sigUuid.url);
    assert.equal(parsedSigUuid.searchParams.get("phone"), "a1b2c3d4-e5f6-47a8-9b0c-1234567890ab");
    assert.equal(parsedSigUuid.searchParams.get("apikey"), "sig-uuid-key");
  });

  it("dispatches all 6 channels in parallel and isolates per-channel HTTP/network errors", async () => {
    const calls = [];
    async function mockFetch(url, opts) {
      calls.push({ url, opts });
      if (url.includes("discord.com")) {
        return { ok: false, status: 500 };
      }
      if (url.includes("api.callmebot.com")) {
        throw new Error("Network timeout");
      }
      return { ok: true, status: 200 };
    }

    const cfg = {
      telegramEnabled: true,
      telegramBotToken: "111:tok",
      telegramChatId: "222",
      discordEnabled: true,
      discordWebhookUrl: "https://discord.com/api/webhooks/1/a",
      pushoverEnabled: true,
      pushoverAppToken: "app",
      pushoverUserKey: "usr",
      pushoverPriority: 2,
      emailEnabled: true,
      resendApiKey: "re_123",
      emailTo: "user@example.com",
      emailFrom: "onboarding@resend.dev",
      whatsappEnabled: true,
      whatsappPhone: "+919876543210",
      whatsappApiKey: "key123",
      signalEnabled: true,
      signalPhone: "+919876543210",
      signalApiKey: "sigkey123"
    };

    const res = await multiNotifier.dispatchAlerts(cfg, sampleAlert, { fetchFn: mockFetch });
    assert.equal(calls.length, 6);
    assert.equal(res.attemptedCount, 6);
    assert.equal(res.sentCount, 4);
    assert.equal(res.failedCount, 2);
    assert.equal(res.results.telegram.ok, true);
    assert.equal(res.results.discord.ok, false);
    assert.equal(res.results.discord.error, "HTTP 500");
    assert.equal(res.results.pushover.ok, true);
    assert.equal(res.results.email.ok, true);
    assert.equal(res.results.whatsapp.ok, false);
    assert.match(res.results.whatsapp.error, /Network timeout/);
    assert.equal(res.results.signal.ok, true);
    assert.equal(res.results.signal.status, "sent");
    const sigCall = calls.find((c) => c.url.startsWith("https://signal.callmebot.com/signal/send.php?"));
    assert.ok(sigCall, "Expected GET call to signal.callmebot.com");
    assert.equal(sigCall.opts.method, "GET");

    // Signal HTTP failure should also isolate cleanly without affecting other channels
    const sigFailRes = await multiNotifier.dispatchAlerts(
      {
        telegramEnabled: true,
        telegramBotToken: "111:tok",
        telegramChatId: "222",
        signalEnabled: true,
        signalPhone: "a1b2c3d4-e5f6-47a8-9b0c-1234567890ab",
        signalApiKey: "sigkey123"
      },
      sampleAlert,
      {
        fetchFn: async (url) => (url.includes("signal.callmebot.com") ? { ok: false, status: 503 } : { ok: true, status: 200 })
      }
    );
    assert.equal(sigFailRes.attemptedCount, 2);
    assert.equal(sigFailRes.sentCount, 1);
    assert.equal(sigFailRes.failedCount, 1);
    assert.equal(sigFailRes.results.telegram.ok, true);
    assert.equal(sigFailRes.results.signal.ok, false);
    assert.equal(sigFailRes.results.signal.error, "HTTP 503");
  });

  it("fans out multi-recipient targets in parallel across all 6 secondary channels and enforces HTTPS-only", async () => {
    const calls = [];
    async function mockFetch(url, opts) {
      calls.push({ url, opts });
      return { ok: true, status: 200 };
    }

    const multiCfg = {
      telegramEnabled: true,
      telegramBotToken: "111:tok",
      telegramChatId: "8089267055, 123456789\n8089267055",
      discordEnabled: true,
      discordWebhookUrl: "https://discord.com/api/webhooks/1/a\nhttps://discordapp.com/api/webhooks/2/b",
      pushoverEnabled: true,
      pushoverAppToken: "po-app",
      pushoverUserKey: "userKey1, userKey2",
      pushoverPriority: 2,
      emailEnabled: true,
      resendApiKey: "re_123",
      emailTo: "a@example.com\nb@example.com, c@example.com",
      emailFrom: "onboarding@resend.dev",
      whatsappEnabled: true,
      whatsappPhone: "+919876543210:waKey1, +919123456789:waKey2",
      signalEnabled: true,
      signalPhone: "+919876543210:sigKey1\na1b2c3d4-e5f6-47a8-9b0c-1234567890ab:sigKey2"
    };

    assert.equal(multiNotifier.buildTelegramRequests(multiCfg, sampleAlert).requests.length, 2);
    assert.equal(multiNotifier.buildDiscordRequests(multiCfg, sampleAlert).requests.length, 2);
    assert.equal(multiNotifier.buildPushoverRequests(multiCfg, sampleAlert).requests.length, 2);
    assert.equal(multiNotifier.buildWhatsappRequests(multiCfg, sampleAlert).requests.length, 2);
    assert.equal(multiNotifier.buildSignalRequests(multiCfg, sampleAlert).requests.length, 2);

    const res = await multiNotifier.dispatchAlerts(multiCfg, sampleAlert, { fetchFn: mockFetch });
    // 2 tg + 2 dc + 2 po + 1 resend (3 recipients) + 2 wa + 2 sig = 11 parallel HTTP calls
    assert.equal(calls.length, 11);
    assert.equal(res.attemptedCount, 11);
    assert.equal(res.sentCount, 11);
    assert.equal(res.failedCount, 0);
    for (const ch of ["telegram", "discord", "pushover", "email", "whatsapp", "signal"]) {
      assert.equal(res.results[ch].ok, true);
      assert.equal(res.results[ch].status, "sent");
    }

    const tgChats = calls
      .filter((c) => c.url.includes("api.telegram.org"))
      .map((c) => JSON.parse(c.opts.body).chat_id);
    assert.deepEqual(tgChats, ["8089267055", "123456789"]);

    const poUsers = calls
      .filter((c) => c.url.includes("api.pushover.net"))
      .map((c) => JSON.parse(c.opts.body).user);
    assert.deepEqual(poUsers, ["userKey1", "userKey2"]);

    const emCall = calls.find((c) => c.url.includes("api.resend.com"));
    assert.deepEqual(JSON.parse(emCall.opts.body).to, ["a@example.com", "b@example.com", "c@example.com"]);

    const waPairs = calls
      .filter((c) => c.url.startsWith("https://api.callmebot.com/"))
      .map((c) => {
        const u = new URL(c.url);
        return `${u.searchParams.get("phone")}:${u.searchParams.get("apikey")}`;
      })
      .sort();
    assert.deepEqual(waPairs, ["+919123456789:waKey2", "+919876543210:waKey1"]);

    const sigPairs = calls
      .filter((c) => c.url.startsWith("https://signal.callmebot.com/"))
      .map((c) => {
        const u = new URL(c.url);
        return `${u.searchParams.get("phone")}:${u.searchParams.get("apikey")}`;
      })
      .sort();
    assert.deepEqual(sigPairs, [
      "+919876543210:sigKey1",
      "a1b2c3d4-e5f6-47a8-9b0c-1234567890ab:sigKey2"
    ]);

    // Strict HTTPS-only rejects http:// Discord webhooks even when mixed with https:// webhook
    calls.length = 0;
    const mixedDc = await multiNotifier.dispatchAlerts(
      {
        discordEnabled: true,
        discordWebhookUrl: "http://discord.com/api/webhooks/1/insecure, https://discord.com/api/webhooks/2/secure"
      },
      sampleAlert,
      { fetchFn: mockFetch }
    );
    assert.equal(calls.length, 1);
    assert.equal(calls[0].url, "https://discord.com/api/webhooks/2/secure");
    assert.equal(mixedDc.results.discord.ok, false);
    assert.equal(mixedDc.results.discord.status, "partial");

    // Insecure http:// only webhook is completely skipped with ready=false
    const badDcOnly = multiNotifier.buildDiscordRequest(
      { discordEnabled: true, discordWebhookUrl: "http://discord.com/api/webhooks/1/insecure" },
      sampleAlert
    );
    assert.equal(badDcOnly.ready, false);
    assert.equal(multiNotifier.isHttpsUrl("http://ntfy.sh"), false);
    assert.equal(multiNotifier.isHttpsUrl("https://ntfy.sh"), true);
  });

  it("builds & dispatches Gmail Webhook (Apps Script) and Local WhatsApp Bridge with loopback-only HTTP validation", async () => {
    // Loopback validation helper checks
    assert.equal(multiNotifier.isLoopbackBridgeUrl("http://127.0.0.1:8787/send"), true);
    assert.equal(multiNotifier.isLoopbackBridgeUrl("http://localhost:8787/send"), true);
    assert.equal(multiNotifier.isLoopbackBridgeUrl("http://[::1]:8787/send"), true);
    assert.equal(multiNotifier.isLoopbackBridgeUrl("https://127.0.0.1:8787/send"), true);
    assert.equal(multiNotifier.isLoopbackBridgeUrl("http://192.168.1.50:8787/send"), false);
    assert.equal(multiNotifier.isLoopbackBridgeUrl("http://example.com/send"), false);
    assert.equal(multiNotifier.isLoopbackBridgeUrl("http://127.0.0.1.evil.com/send"), false);
    assert.equal(multiNotifier.isLoopbackBridgeUrl("http://localhost@evil.com/send"), false);
    assert.equal(multiNotifier.isLoopbackBridgeUrl("https://example.com/send"), false);

    // Non-bridge channels must still reject loopback http://127.0.0.1
    assert.equal(multiNotifier.isHttpsUrl("http://127.0.0.1:8787/exec"), false);
    assert.equal(
      multiNotifier.buildGmailWebhookRequest(
        {
          gmailWebhookEnabled: true,
          gmailWebhookUrl: "http://127.0.0.1:8787/exec",
          gmailWebhookSecret: "sec",
          gmailTo: "a@gmail.com"
        },
        sampleAlert
      ).ready,
      false
    );

    const calls = [];
    async function mockFetch(url, opts) {
      calls.push({ url, opts });
      if (url.includes("script.google.com")) {
        return {
          ok: true,
          status: 200,
          async text() {
            return JSON.stringify({ ok: true });
          }
        };
      }
      return { ok: true, status: 200 };
    }

    const cfg = theatres.normalizeConfig({
      gmailWebhookEnabled: true,
      gmailWebhookUrl: "https://script.google.com/macros/s/AKfycb123/exec",
      gmailWebhookSecret: "super-secret-token",
      gmailTo: "you@gmail.com, friend1@gmail.com\nfriend2@gmail.com, you@gmail.com",
      whatsappBridgeEnabled: true,
      whatsappBridgeUrl: "http://localhost:8787/send",
      whatsappBridgeToken: "bridge-hex-token",
      whatsappBridgeRecipients: "+91 98765-43210, +919876543210\n+919123456789"
    });

    const gmailBatch = multiNotifier.buildGmailWebhookRequests(cfg, sampleAlert);
    assert.equal(gmailBatch.ready, true);
    assert.equal(gmailBatch.requests.length, 3);
    const firstGmailBody = JSON.parse(gmailBatch.requests[0].body);
    assert.equal(firstGmailBody.secret, "super-secret-token");
    assert.equal(firstGmailBody.to, "you@gmail.com");
    assert.equal(firstGmailBody.subject, sampleAlert.title);
    assert.match(firstGmailBody.body, /PVR Palazzo/);

    const bridgeBatch = multiNotifier.buildWhatsappBridgeRequests(cfg, sampleAlert);
    assert.equal(bridgeBatch.ready, true);
    assert.equal(bridgeBatch.requests.length, 1);
    assert.equal(bridgeBatch.requests[0].url, "http://localhost:8787/send");
    assert.equal(bridgeBatch.requests[0].headers["X-Bridge-Token"], "bridge-hex-token");
    const bridgeBody = JSON.parse(bridgeBatch.requests[0].body);
    assert.deepEqual(bridgeBody.recipients, ["+919876543210", "+919123456789"]);
    assert.match(bridgeBody.message, /SEAT LOCKED/);

    const res = await multiNotifier.dispatchAlerts(cfg, sampleAlert, { fetchFn: mockFetch });
    assert.equal(calls.length, 4);
    assert.equal(res.attemptedCount, 4);
    assert.equal(res.sentCount, 4);
    assert.equal(res.failedCount, 0);
    assert.equal(res.results.gmailWebhook.ok, true);
    assert.equal(res.results.gmailWebhook.targetCount, 3);
    assert.equal(res.results.whatsappBridge.ok, true);

    // Apps Script returning HTTP 200 with { ok: false } is reported as failed
    const authFailRes = await multiNotifier.dispatchAlerts(
      {
        gmailWebhookEnabled: true,
        gmailWebhookUrl: "https://script.google.com/macros/s/AKfycb123/exec",
        gmailWebhookSecret: "bad-secret",
        gmailTo: "you@gmail.com"
      },
      sampleAlert,
      {
        fetchFn: async () => ({
          ok: true,
          status: 200,
          async text() {
            return JSON.stringify({ ok: false, error: "Unauthorized" });
          }
        })
      }
    );
    assert.equal(authFailRes.results.gmailWebhook.ok, false);
    assert.match(authFailRes.results.gmailWebhook.error, /Unauthorized/);
  });
});

describe("WebAudio chime, config normalization, manifest & popup UI wiring", () => {
  it("plays a 4-note synthesized WebAudio chime when AudioContext is active and handles unavailable/suspended cleanly", async () => {
    const active = createFakeAudioContext({ suspended: false });
    const okRes = await multiNotifier.playChime({ AudioContextCtor: active.FakeAudioContext, closeDelayMs: 0 });
    assert.equal(okRes.ok, true);
    assert.equal(okRes.played, true);
    assert.equal(okRes.notes, 4);
    assert.equal(active.oscillators.length, 4);
    assert.equal(active.gains.length, 4);
    assert.equal(active.oscillators[0].frequency.value, 523.25);
    assert.equal(active.oscillators[3].frequency.value, 1046.5);

    const susp = createFakeAudioContext({ suspended: true });
    const suspRes = await multiNotifier.playChime({ AudioContextCtor: susp.FakeAudioContext });
    assert.equal(suspRes.played, false);
    assert.equal(susp.isClosed(), true);

    const missingRes = await multiNotifier.playChime({ AudioContextCtor: null });
    assert.equal(missingRes.played, false);
  });

  it("normalizes backup notification fields and defaults in theatres.normalizeConfig", () => {
    const defaults = theatres.normalizeConfig({});
    assert.equal(defaults.telegramEnabled, false);
    assert.equal(defaults.discordEnabled, false);
    assert.equal(defaults.pushoverEnabled, false);
    assert.equal(defaults.pushoverPriority, 2);
    assert.equal(defaults.emailEnabled, false);
    assert.equal(defaults.emailFrom, "onboarding@resend.dev");
    assert.equal(defaults.gmailWebhookEnabled, false);
    assert.equal(defaults.gmailWebhookUrl, "");
    assert.equal(defaults.gmailWebhookSecret, "");
    assert.equal(defaults.gmailTo, "");
    assert.equal(defaults.whatsappEnabled, false);
    assert.equal(defaults.whatsappBridgeEnabled, false);
    assert.equal(defaults.whatsappBridgeUrl, "http://127.0.0.1:8787/send");
    assert.equal(defaults.whatsappBridgeToken, "");
    assert.equal(defaults.whatsappBridgeRecipients, "");
    assert.equal(defaults.signalEnabled, false);
    assert.equal(defaults.signalPhone, "");
    assert.equal(defaults.signalApiKey, "");
    assert.equal(defaults.laptopChimeEnabled, true);

    const custom = theatres.normalizeConfig({
      telegramEnabled: "true",
      telegramBotToken: "  123:abc  ",
      pushoverPriority: 99,
      emailFrom: "   ",
      gmailWebhookEnabled: "true",
      gmailWebhookUrl: "  https://script.google.com/macros/s/abc/exec  ",
      gmailWebhookSecret: "  sec-123  ",
      gmailTo: "  a@gmail.com, b@gmail.com  ",
      whatsappBridgeEnabled: "true",
      whatsappBridgeUrl: "  http://localhost:8787/send/  ",
      whatsappBridgeToken: "  tok-456  ",
      whatsappBridgeRecipients: "  +919876543210  ",
      signalEnabled: "true",
      signalPhone: "  +919876543210  ",
      signalApiKey: "  sig-tok  ",
      laptopChimeEnabled: false
    });
    assert.equal(custom.telegramEnabled, true);
    assert.equal(custom.telegramBotToken, "123:abc");
    assert.equal(custom.pushoverPriority, 2);
    assert.equal(custom.emailFrom, "onboarding@resend.dev");
    assert.equal(custom.gmailWebhookEnabled, true);
    assert.equal(custom.gmailWebhookUrl, "https://script.google.com/macros/s/abc/exec");
    assert.equal(custom.gmailWebhookSecret, "sec-123");
    assert.equal(custom.gmailTo, "a@gmail.com, b@gmail.com");
    assert.equal(custom.whatsappBridgeEnabled, true);
    assert.equal(custom.whatsappBridgeUrl, "http://localhost:8787/send");
    assert.equal(custom.whatsappBridgeToken, "tok-456");
    assert.equal(custom.whatsappBridgeRecipients, "+919876543210");
    assert.equal(custom.signalEnabled, true);
    assert.equal(custom.signalPhone, "+919876543210");
    assert.equal(custom.signalApiKey, "sig-tok");
    assert.equal(custom.laptopChimeEnabled, false);

    // Reject insecure non-HTTPS gmailWebhookUrl and non-loopback http:// whatsappBridgeUrl
    const insecureUrls = theatres.normalizeConfig({
      gmailWebhookEnabled: true,
      gmailWebhookUrl: "http://script.google.com/macros/s/abc/exec",
      whatsappBridgeEnabled: true,
      whatsappBridgeUrl: "http://192.168.1.50:8787/send"
    });
    assert.equal(insecureUrls.gmailWebhookUrl, "");
    assert.equal(insecureUrls.whatsappBridgeUrl, "");
  });

  it("wires manifest permissions, background scripts, collapsible <details>, and masked password inputs", () => {
    const manifest = JSON.parse(fs.readFileSync(path.join(__dirname, "../manifest.json"), "utf8"));
    for (const perm of [
      "nativeMessaging",
      "https://api.telegram.org/*",
      "https://discord.com/*",
      "https://discordapp.com/*",
      "https://api.pushover.net/*",
      "https://api.callmebot.com/*",
      "https://signal.callmebot.com/*",
      "https://api.resend.com/*",
      "https://script.google.com/*",
      "https://script.googleusercontent.com/*",
      "http://127.0.0.1/*",
      "http://localhost/*"
    ]) {
      assert.ok(manifest.permissions.includes(perm), `Missing manifest permission ${perm}`);
    }
    assert.ok(manifest.background.scripts.includes("lib/multi_notifier.js"));

    const html = fs.readFileSync(path.join(__dirname, "../popup.html"), "utf8");
    const js = fs.readFileSync(path.join(__dirname, "../popup.js"), "utf8");

    assert.match(html, /<details[^>]*id="backupChannelsDetails"/);
    assert.match(
      html,
      /Backup Notification Channels \(Telegram, Discord, Pushover, Email, Gmail Webhook, WhatsApp, Bridge, Signal, Laptop Chime\)/
    );
    assert.match(html, /lib\/multi_notifier\.js/);

    for (const maskedId of [
      "telegramBotToken",
      "discordWebhookUrl",
      "pushoverAppToken",
      "pushoverUserKey",
      "resendApiKey",
      "gmailWebhookSecret",
      "whatsappApiKey",
      "whatsappBridgeToken",
      "signalApiKey"
    ]) {
      const re = new RegExp(`id="${maskedId}"[^>]*type="password"|type="password"[^>]*id="${maskedId}"`);
      assert.match(html, re, `Expected ${maskedId} to be type="password"`);
    }

    for (const field of [
      "laptopChimeEnabled",
      "telegramEnabled",
      "discordEnabled",
      "pushoverEnabled",
      "pushoverPriority",
      "emailEnabled",
      "emailTo",
      "emailFrom",
      "gmailWebhookEnabled",
      "gmailWebhookUrl",
      "gmailTo",
      "whatsappEnabled",
      "whatsappPhone",
      "whatsappBridgeEnabled",
      "whatsappBridgeUrl",
      "whatsappBridgeRecipients",
      "signalEnabled",
      "signalPhone"
    ]) {
      assert.match(html, new RegExp(`id="${field}"`));
      assert.match(js, new RegExp(field));
    }
    assert.match(js, /cfg\.signalEnabled/);
    assert.match(js, /normalized\.signalEnabled/);
    assert.match(js, /cfg\.gmailWebhookEnabled/);
    assert.match(js, /cfg\.whatsappBridgeEnabled/);
    assert.match(html, /id="strictV2Only"/);
    assert.match(html, /phone:apikey/);
    assert.match(js, /isStrictHttpsUrl/);
    assert.match(js, /isLoopbackBridgeUrl/);
    assert.match(html, /id="nativeSyncBadge"/);
    assert.match(js, /nativeSyncState/);
    assert.match(js, /PC Sync: Linked/);
    assert.match(js, /PC Sync: Setup/);
    assert.match(js, /PC Sync: Off/);
  });

  it("rejects URL userinfo, backslashes, and Discord webhook path traversal", () => {
    for (const bad of [
      "https://discord.com/api/webhooks/../guilds",
      "https://discord.com/api/webhooks/123/../456",
      "https://discord.com/api/webhooks/%2e%2e/foo",
      "https://discord.com/api/webhooks/123%2f..%2f456",
      "https://discord.com/api/webhooks/123%5cfoo",
      "https://discord.com/api/webhooks/123\\foo",
      "https://user@discord.com/api/webhooks/123/abc",
      "https://@discord.com/api/webhooks/123/abc",
      "https://discord.com/api/webhooks/",
      "https://discord.com/api/webhooks/12345",
      "https://discord.com/api/webhooks//foo",
      "https://discord.com/api/webhooks/123//foo",
      "https://discord.com/api/webhooks/123/abc/",
      "https://discord.com/api/webhooks/notanumber/abc",
      "https://discord.com:0/api/webhooks/123/abc"
    ]) {
      assert.equal(
        multiNotifier.buildDiscordRequest(
          { discordEnabled: true, discordWebhookUrl: bad },
          { title: "T", body: "M" }
        ).ready,
        false,
        `Expected Discord webhook reject: ${bad}`
      );
    }

    for (const bad of [
      "https://user:pass@ntfy.sh",
      "https://@ntfy.sh",
      "https://:@ntfy.sh",
      "https://ntfy.sh\\@evil.com",
      "https://ntfy.sh:0/topic"
    ]) {
      assert.equal(multiNotifier.isHttpsUrl(bad), false, `Expected isHttpsUrl reject: ${bad}`);
      assert.equal(theatres.isStrictHttpsUrl(bad), false, `Expected isStrictHttpsUrl reject: ${bad}`);
    }
    assert.equal(multiNotifier.isLoopbackBridgeUrl("http://@127.0.0.1:8787/send"), false);
    assert.equal(theatres.isLoopbackBridgeUrl("http://@127.0.0.1:8787/send"), false);
    assert.equal(multiNotifier.isLoopbackBridgeUrl("http://127.0.0.1:0/send"), false);
    assert.equal(theatres.isLoopbackBridgeUrl("http://127.0.0.1:0/send"), false);
    assert.equal(theatres.isDistrictUrl("https://www.district.in/movies/dune-MV1"), true);
    assert.equal(theatres.isDistrictUrl("https://www.district.in:443/movies/dune-MV1"), true);
    assert.equal(theatres.isDistrictUrl("https://www.district.in:8443/movies/dune-MV1"), false);
    assert.equal(theatres.isDistrictUrl("https://www.district.in:0/movies/dune-MV1"), false);
    assert.equal(theatres.isDistrictUrl("https://user@www.district.in/movies/dune-MV1"), false);
    assert.equal(theatres.rewriteMovieUrlForCity("https://evil.example/movie-tickets-MV1", "chennai"), "");

    const popupJs = fs.readFileSync(path.join(__dirname, "..", "popup.js"), "utf8");
    assert.doesNotMatch(
      popupJs,
      /sendMessage\(\{ type: "START_WATCHER"[\s\S]{0,400}storage\.local\.set\(\{ watcherConfig: normalized \}\)/
    );
    assert.match(popupJs, /document\.activeElement !== els\.ntfyTopic/);
    assert.match(popupJs, /document\.activeElement !== els\.ntfyServer/);
    assert.match(popupJs, /if \(rewritten\)/);
  });

  it("redacts secrets in errors (C3), fails whatsappBridge on HTTP 200 ok:false (C5), times out fetches, and handles null theatresMod", async () => {
    const secretErr = "Failed https://api.telegram.org/bot999:SUPERSECRET/sendMessage?apikey=k1&token=t2&key=k3&secret=s4";
    const redacted = multiNotifier.redactSecrets(secretErr);
    assert.equal(redacted.includes("999:SUPERSECRET"), false);
    assert.equal(redacted.includes("k1"), false);
    assert.equal(redacted.includes("t2"), false);
    assert.equal(redacted.includes("k3"), false);
    assert.equal(redacted.includes("s4"), false);
    assert.match(redacted, /\/bot<REDACTED>\/sendMessage\?apikey=<REDACTED>&token=<REDACTED>&key=<REDACTED>&secret=<REDACTED>/);

    const dispatchRes = await multiNotifier.dispatchAlerts(
      {
        telegramEnabled: true,
        telegramBotToken: "999:SUPERSECRET",
        telegramChatId: "123",
        whatsappBridgeEnabled: true,
        whatsappBridgeUrl: "http://127.0.0.1:8787/send",
        whatsappBridgeToken: "tok",
        whatsappBridgeRecipients: "+919876543210"
      },
      { title: "T", body: "M" },
      {
        fetchFn: async (url, opts) => {
          assert.ok(opts.signal, "Expected AbortController signal passed to fetchFn");
          if (url.includes("api.telegram.org")) {
            throw new Error(secretErr);
          }
          return {
            ok: true,
            status: 200,
            async text() {
              return JSON.stringify({ ok: false, error: "Bridge offline https://127.0.0.1:8787/send?token=abc123" });
            }
          };
        }
      }
    );
    assert.equal(dispatchRes.results.telegram.ok, false);
    assert.equal(dispatchRes.results.telegram.error.includes("SUPERSECRET"), false);
    assert.equal(dispatchRes.results.whatsappBridge.ok, false);
    assert.match(dispatchRes.results.whatsappBridge.error, /Bridge offline https:\/\/127\.0\.0\.1:8787\/send\?token=<REDACTED>/);

    // AbortError translates cleanly to timeout message
    const abortRes = await multiNotifier.dispatchAlerts(
      {
        pushoverEnabled: true,
        pushoverAppToken: "app",
        pushoverUserKey: "usr"
      },
      { title: "T", body: "M" },
      {
        fetchFn: async () => {
          const e = new Error("aborted");
          e.name = "AbortError";
          throw e;
        }
      }
    );
    assert.equal(abortRes.results.pushover.ok, false);
    assert.match(abortRes.results.pushover.error, /timed out/i);

    // Path backslash rejected (C6)
    assert.equal(theatres.isStrictHttpsUrl("https://ntfy.sh/foo\\bar"), false);
    assert.equal(multiNotifier.isHttpsUrl("https://ntfy.sh/foo\\bar"), false);

    // Fallback URL validators work when theatresMod is null
    const vm = require("node:vm");
    const multiCode = fs.readFileSync(path.join(__dirname, "../lib/multi_notifier.js"), "utf8");
    const cryptoCode = fs.readFileSync(path.join(__dirname, "../lib/crypto_auth.js"), "utf8");
    const sandbox = {
      URL,
      URLSearchParams,
      TextEncoder,
      TextDecoder,
      AbortController,
      setTimeout,
      clearTimeout,
      crypto: globalThis.crypto,
      btoa: globalThis.btoa,
      atob: globalThis.atob,
      console
    };
    sandbox.globalThis = sandbox;
    vm.runInNewContext(multiCode, sandbox);
    vm.runInNewContext(cryptoCode, sandbox);
    assert.equal(sandbox.DistrictMultiNotifier.isHttpsUrl("https://ntfy.sh"), true);
    assert.equal(sandbox.DistrictMultiNotifier.isHttpsUrl("http://ntfy.sh"), false);
    assert.equal(sandbox.DistrictMultiNotifier.isHttpsUrl("https://ntfy.sh/a\\b"), false);
    assert.equal(sandbox.DistrictMultiNotifier.isLoopbackBridgeUrl("http://127.0.0.1:8787/send"), true);
    assert.equal(sandbox.DistrictMultiNotifier.isLoopbackBridgeUrl("http://192.168.1.5:8787/send"), false);
    const parsed = sandbox.DistrictCryptoAuth.parsePairingPayload(
      JSON.stringify({ v: 2, topic: "t", key: "dtk_" + "ab".repeat(32), server: "https://ntfy.sh" })
    );
    assert.equal(parsed.server, "https://ntfy.sh");
    assert.throws(() => {
      sandbox.DistrictCryptoAuth.parsePairingPayload(
        JSON.stringify({ v: 2, topic: "t", key: "dtk_" + "ab".repeat(32), server: "http://ntfy.sh" })
      );
    }, /https:\/\//);

    // C3 secret redaction for Authorization: Bearer and tk_ tokens without corrupting dtk_ keys
    const bearerSample = "ERR Authorization: Bearer mySecretJwt123 standalone=tk_liveToken_ABC-9 master=dtk_0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef";
    const redactedBearer = multiNotifier.redactSecrets(bearerSample);
    assert.equal(redactedBearer.includes("mySecretJwt123"), false);
    assert.equal(redactedBearer.includes("tk_liveToken_ABC-9"), false);
    assert.match(redactedBearer, /Authorization: Bearer <REDACTED>/);
    assert.match(redactedBearer, /standalone=<REDACTED_TOKEN>/);
    assert.match(redactedBearer, /master=dtk_0123456789abcdef/);

    // ntfyToken normalization + masked input wiring in popup.html / popup.js
    assert.equal(theatres.normalizeConfig({ ntfyToken: "  tk_valid_123  " }).ntfyToken, "tk_valid_123");
    assert.equal(theatres.normalizeConfig({ ntfyToken: "tk_bad\r\nInject: 1" }).ntfyToken, "");
    const popupHtml = fs.readFileSync(path.join(__dirname, "../popup.html"), "utf8");
    const popupJs = fs.readFileSync(path.join(__dirname, "../popup.js"), "utf8");
    assert.match(popupHtml, /id="ntfyToken"[^>]*type="password"|type="password"[^>]*id="ntfyToken"/);
    assert.match(popupJs, /ntfyToken/);
    assert.match(popupJs, /ntfy_token/);
  });

  it("requests optional https://*/* host permission for custom ntfyServer and always emits server in pairing JSON", async () => {
    const manifest = JSON.parse(fs.readFileSync(path.join(__dirname, "../manifest.json"), "utf8"));
    assert.ok(Array.isArray(manifest.optional_permissions));
    assert.ok(manifest.optional_permissions.includes("https://*/*"));

    const vm = require("node:vm");
    const theatresCode = fs.readFileSync(path.join(__dirname, "../lib/theatres.js"), "utf8");
    const matcherCode = fs.readFileSync(path.join(__dirname, "../lib/matcher.js"), "utf8");
    const holdCode = fs.readFileSync(path.join(__dirname, "../lib/hold_hygiene.js"), "utf8");
    const patternCode = fs.readFileSync(path.join(__dirname, "../lib/pattern_tracker.js"), "utf8");
    const cryptoCode = fs.readFileSync(path.join(__dirname, "../lib/crypto_auth.js"), "utf8");
    const popupCode = fs.readFileSync(path.join(__dirname, "../popup.js"), "utf8");

    function createPopupHarness({ withPermissions = true, grantPermission = true, initialConfig = {} } = {}) {
      const elements = new Map();
      const storageData = { watcherConfig: theatres.normalizeConfig(initialConfig) };
      const storageListeners = [];
      const permRequests = [];
      const runtimeMessages = [];
      let lastRenderedQrJson = "";
      let activeTimerIds = [];

      function makeEl(id) {
        const listeners = new Map();
        const el = {
          id,
          value: "",
          checked: false,
          disabled: false,
          textContent: "",
          className: "",
          style: {},
          dataset: {},
          children: [],
          classList: {
            add(...cls) {
              const s = new Set(String(el.className || "").split(/\s+/).filter(Boolean));
              cls.forEach((c) => s.add(c));
              el.className = Array.from(s).join(" ");
            },
            remove(...cls) {
              const s = new Set(String(el.className || "").split(/\s+/).filter(Boolean));
              cls.forEach((c) => s.delete(c));
              el.className = Array.from(s).join(" ");
            },
            contains(c) {
              return String(el.className || "").split(/\s+/).includes(c);
            }
          },
          addEventListener(type, fn) {
            if (!listeners.has(type)) listeners.set(type, []);
            listeners.get(type).push(fn);
          },
          async dispatch(type, ev = {}) {
            const list = listeners.get(type) || [];
            let res;
            for (const fn of list) res = await fn(ev);
            return res;
          },
          appendChild(child) { this.children.push(child); return child; },
          focus() {},
          select() {},
          setAttribute() {}
        };
        return el;
      }

      const document = {
        activeElement: null,
        body: makeEl("body"),
        getElementById(id) {
          if (!elements.has(id)) elements.set(id, makeEl(id));
          return elements.get(id);
        },
        createElement(tag) { return makeEl(tag); },
        execCommand() { return true; }
      };

      const browser = {
        storage: {
          local: {
            async get(keys) {
              if (typeof keys === "string") return { [keys]: storageData[keys] };
              if (Array.isArray(keys)) {
                const out = {};
                for (const k of keys) out[k] = storageData[k];
                return out;
              }
              return Object.assign({}, storageData);
            },
            async set(patch) {
              Object.assign(storageData, patch);
            }
          },
          onChanged: {
            addListener(fn) {
              storageListeners.push(fn);
            }
          }
        },
        runtime: {
          async sendMessage(msg) {
            runtimeMessages.push(msg);
            if (msg && msg.type === "START_WATCHER") return { ok: true, config: msg.config };
            return { ok: true };
          }
        }
      };
      if (withPermissions) {
        browser.permissions = {
          async request(req) {
            permRequests.push(JSON.parse(JSON.stringify(req)));
            return grantPermission;
          }
        };
      }

      const sandbox = {
        URL,
        URLSearchParams,
        TextEncoder,
        TextDecoder,
        crypto: globalThis.crypto,
        btoa: globalThis.btoa,
        atob: globalThis.atob,
        console,
        document,
        window: { addEventListener() {} },
        navigator: {
          clipboard: {
            async writeText(text) {
              sandbox._copied = text;
            }
          }
        },
        browser,
        setTimeout(fn, ms) {
          const id = setTimeout(fn, ms);
          activeTimerIds.push(id);
          return id;
        },
        clearTimeout,
        setInterval() { return 1; },
        clearInterval() {},
        DistrictQrCode: {
          renderToCanvas(_canvas, text) { lastRenderedQrJson = text; },
          clearCanvas() {}
        }
      };
      sandbox.globalThis = sandbox;
      vm.runInNewContext(theatresCode, sandbox);
      vm.runInNewContext(matcherCode, sandbox);
      vm.runInNewContext(holdCode, sandbox);
      vm.runInNewContext(patternCode, sandbox);
      vm.runInNewContext(cryptoCode, sandbox);
      sandbox.DistrictMultiNotifier = multiNotifier;
      vm.runInNewContext(popupCode, sandbox);

      return {
        elements,
        permRequests,
        runtimeMessages,
        storageData,
        emitStorageChanged(changes, area = "local") {
          for (const fn of storageListeners) fn(changes, area);
        },
        getLastQrJson: () => lastRenderedQrJson,
        cleanup() {
          for (const id of activeTimerIds) clearTimeout(id);
          activeTimerIds = [];
        }
      };
    }

    const baseCfg = {
      movieNames: "Dune",
      region: "Chennai",
      selectedTheatreIds: ["pvr-palazzo-nexus-vijaya"],
      targetDate: "27",
      preferredTime: "1:05 PM",
      ntfyTopic: "my-topic",
      ntfyServer: "https://ntfy.sh",
      authKey: "dtk_" + "12".repeat(32)
    };

    // 1. Default server https://ntfy.sh is ALWAYS emitted in QR pairing JSON and never triggers permission request
    const defH = createPopupHarness({ withPermissions: true, grantPermission: true, initialConfig: baseCfg });
    await new Promise((r) => setTimeout(r, 15));
    await defH.elements.get("pairPhoneQrBtn").dispatch("click");
    const defQr = JSON.parse(defH.getLastQrJson());
    assert.equal(defQr.server, "https://ntfy.sh");
    assert.equal(defH.permRequests.length, 0);

    // 2. Saving custom strict https:// server requests exact origin/* permission
    defH.elements.get("ntfyServer").value = "https://ntfy.private.example/subpath";
    await defH.elements.get("ntfyServer").dispatch("change");
    await new Promise((r) => setTimeout(r, 15));
    assert.deepEqual(defH.permRequests, [{ origins: ["https://ntfy.private.example/*"] }]);

    // 3. Re-pairing with custom server emits custom server; insecure http:// does not request permission
    await defH.elements.get("pairPhoneQrBtn").dispatch("click");
    assert.equal(JSON.parse(defH.getLastQrJson()).server, "https://ntfy.private.example/subpath");
    defH.elements.get("ntfyServer").value = "http://insecure.example";
    await defH.elements.get("ntfyServer").dispatch("change");
    await new Promise((r) => setTimeout(r, 15));
    assert.equal(defH.permRequests.length, 1);
    defH.cleanup();

    // 4. Denied permission shows inline warn on save, import (not overwritten), and start
    const denyH = createPopupHarness({ withPermissions: true, grantPermission: false, initialConfig: baseCfg });
    await new Promise((r) => setTimeout(r, 15));
    denyH.elements.get("ntfyServer").value = "https://denied.ntfy.example";
    await denyH.elements.get("ntfyServer").dispatch("change");
    await new Promise((r) => setTimeout(r, 15));
    assert.deepEqual(denyH.permRequests, [{ origins: ["https://denied.ntfy.example/*"] }]);
    assert.match(denyH.elements.get("pairingFeedbackText").className, /\bwarn\b/);
    assert.match(denyH.elements.get("pairingFeedbackText").textContent, /denied/i);

    denyH.elements.get("pairingFeedbackText").textContent = "";
    denyH.elements.get("importKeyInput").value = JSON.stringify({
      v: 2,
      topic: "priv-topic",
      key: "dtk_" + "ab".repeat(32),
      server: "https://import.ntfy.example"
    });
    await denyH.elements.get("confirmImportKeyBtn").dispatch("click");
    assert.deepEqual(denyH.permRequests[1], { origins: ["https://import.ntfy.example/*"] });
    assert.match(denyH.elements.get("pairingFeedbackText").className, /\bwarn\b/);
    assert.match(denyH.elements.get("pairingFeedbackText").textContent, /permission denied/i);

    denyH.elements.get("pairingFeedbackText").textContent = "";
    denyH.elements.get("ntfyServer").value = "https://start.ntfy.example";
    await denyH.elements.get("startBtn").dispatch("click");
    assert.deepEqual(denyH.permRequests[2], { origins: ["https://start.ntfy.example/*"] });
    assert.match(denyH.elements.get("pairingFeedbackText").className, /\bwarn\b/);
    assert.match(denyH.elements.get("pairingFeedbackText").textContent, /denied/i);
    denyH.cleanup();

    // 5. Missing browser.permissions API degrades gracefully without throwing
    const noPermH = createPopupHarness({
      withPermissions: false,
      initialConfig: Object.assign({}, baseCfg, { ntfyServer: "https://noperm.ntfy.example" })
    });
    await new Promise((r) => setTimeout(r, 15));
    await noPermH.elements.get("ntfyServer").dispatch("change");
    await noPermH.elements.get("startBtn").dispatch("click");
    assert.ok(noPermH.runtimeMessages.some((m) => m && m.type === "START_WATCHER"));
    noPermH.cleanup();

    // 6. #nativeSyncBadge updates from storage.local & storage.onChanged for SYNCED / NOT_REGISTERED / ERROR / OFF
    const syncH = createPopupHarness({ withPermissions: false, initialConfig: baseCfg });
    await new Promise((r) => setTimeout(r, 15));
    const badge = syncH.elements.get("nativeSyncBadge");
    assert.equal(badge.textContent, "PC Sync: Off");
    assert.equal(badge.className, "pill");

    syncH.emitStorageChanged({
      nativeSyncState: { newValue: { status: "SYNCED", fingerprint: "••••1212", lastSyncedAt: 1797300000000, lastError: null } }
    });
    assert.equal(badge.textContent, "PC Sync: Linked");
    assert.equal(badge.className, "pill pill-listening");

    syncH.emitStorageChanged({
      nativeSyncState: { newValue: { status: "NOT_REGISTERED", fingerprint: "", lastSyncedAt: null, lastError: "No such native application" } }
    });
    assert.equal(badge.textContent, "PC Sync: Setup");
    assert.equal(badge.className, "pill pill-reconnecting");

    syncH.emitStorageChanged({
      nativeSyncState: { newValue: { status: "ERROR", fingerprint: "", lastSyncedAt: null, lastError: "Redacted err" } }
    });
    assert.equal(badge.textContent, "PC Sync: Off");
    assert.equal(badge.className, "pill");
    assert.match(badge.title, /Redacted err/);
    syncH.cleanup();
  });
});

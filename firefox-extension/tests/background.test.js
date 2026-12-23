const { describe, it } = require("node:test");
const assert = require("node:assert/strict");

const { createWatcherController } = require("../background.js");
const cryptoAuth = require("../lib/crypto_auth.js");

const TEST_MASTER_KEY = "dtk_0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef";
const OTHER_MASTER_KEY = "dtk_" + "ff".repeat(32);

function createMockEnvironment(initialStorage = {}, options = {}) {
  const storageData = Object.assign({}, initialStorage);
  const storageListeners = [];
  const messageListeners = [];
  const createdTabs = [];
  const tabUpdates = [];
  const tabMessages = [];
  const notifications = [];
  const fetchCalls = [];
  const eventSources = [];
  const scheduledTimers = new Map();
  let nextTimerId = 1;
  const tabUpdatedListeners = new Set();
  const tabRemovedListeners = new Set();
  let autoEmitTabEvents = true;

  function emitTabUpdated(tabId, changeInfo, tabInfo) {
    for (const fn of Array.from(tabUpdatedListeners)) {
      fn(tabId, changeInfo, tabInfo);
    }
  }

  class FakeEventSource {
    constructor(url) {
      this.url = url;
      this.readyState = 0;
      this.onopen = null;
      this.onmessage = null;
      this.onerror = null;
      this.closed = false;
      eventSources.push(this);
    }
    emitOpen() {
      this.readyState = 1;
      if (this.onopen) this.onopen();
    }
    emitMessage(data) {
      if (this.onmessage) return this.onmessage({ data });
      return undefined;
    }
    emitError() {
      this.readyState = 2;
      if (this.onerror) this.onerror(new Error("SSE disconnected"));
    }
    close() {
      this.readyState = 2;
      this.closed = true;
    }
  }

  const fakeBrowser = {
    storage: {
      local: {
        async get(keys) {
          if (typeof keys === "string") {
            return { [keys]: storageData[keys] };
          }
          if (Array.isArray(keys)) {
            const out = {};
            for (const k of keys) out[k] = storageData[k];
            return out;
          }
          return Object.assign({}, storageData);
        },
        async set(patch) {
          const changes = {};
          for (const [k, v] of Object.entries(patch || {})) {
            changes[k] = { oldValue: storageData[k], newValue: v };
            storageData[k] = v;
          }
          for (const fn of storageListeners) {
            fn(changes, "local");
          }
        }
      },
      onChanged: {
        addListener(fn) {
          storageListeners.push(fn);
        }
      }
    },
    runtime: {
      onMessage: {
        addListener(fn) {
          messageListeners.push(fn);
        }
      },
      getURL(p) {
        return `moz-extension://test/${p}`;
      },
      ...(typeof options.sendNativeMessage === "function" ? { sendNativeMessage: options.sendNativeMessage } : {})
    },
    notifications: {
      create(opts) {
        notifications.push(opts);
      }
    },
    tabs: {
      async get(id) {
        return { id, url: "https://www.district.in/movies/dune-part-three-movie-tickets-in-chennai-MV207332", status: "complete" };
      },
      async query() {
        return [{ id: 7, url: "https://www.district.in/movies/dune-part-three-movie-tickets-in-chennai-MV207332", status: "complete" }];
      },
      async update(id, patch) {
        tabUpdates.push({ id, patch });
        const nextUrl = patch.url || "https://www.district.in/movies/test";
        if (autoEmitTabEvents && patch.url) {
          emitTabUpdated(id, { status: "loading", url: nextUrl }, { id, url: nextUrl, status: "loading" });
          emitTabUpdated(id, { status: "complete", url: nextUrl }, { id, url: nextUrl, status: "complete" });
        }
        return { id, url: nextUrl, status: "complete" };
      },
      async create(opts) {
        const tab = { id: 10 + createdTabs.length, url: opts.url, status: "complete" };
        createdTabs.push(tab);
        return tab;
      },
      async sendMessage(tabId, payload) {
        tabMessages.push({ tabId, payload });
        if (payload && payload.type === "PLAY_CHIME") {
          return { ok: true, played: true };
        }
        return {
          status: "NOT_OPEN_YET",
          detail: "Date 27 not open yet",
          patternData: {
            movieTitle: "Dune: Part Three",
            movieUrl: "https://www.district.in/movies/dune-MV207332",
            dates: [{ text: "20 Sun", href: "/movies/dune?fromdate=2026-12-20", is_active: true }],
            activeDateText: "20 Sun",
            sessionsByDate: {
              "20 Sun": [
                {
                  theatre_name: "PVR Palazzo, The Nexus Vijaya Mall, Chennai",
                  time_text: "01:05 PM",
                  format_text: "IMAX 2D",
                  is_available: true
                }
              ]
            }
          }
        };
      },
      onUpdated: {
        addListener(fn) {
          tabUpdatedListeners.add(fn);
        },
        removeListener(fn) {
          tabUpdatedListeners.delete(fn);
        }
      },
      onRemoved: {
        addListener(fn) {
          tabRemovedListeners.add(fn);
        },
        removeListener(fn) {
          tabRemovedListeners.delete(fn);
        }
      }
    }
  };

  async function fakeFetch(url, opts) {
    fetchCalls.push({ url, opts });
    return { ok: true, status: 200 };
  }

  function fakeSetTimeout(fn, delayMs) {
    const id = nextTimerId++;
    scheduledTimers.set(id, { fn, delayMs });
    return id;
  }

  function fakeClearTimeout(id) {
    scheduledTimers.delete(id);
  }

  return {
    storageData,
    fetchCalls,
    tabUpdates,
    tabMessages,
    eventSources,
    scheduledTimers,
    notifications,
    tabUpdatedListeners,
    tabRemovedListeners,
    emitTabUpdated,
    setAutoEmitTabEvents(flag) {
      autoEmitTabEvents = Boolean(flag);
    },
    fakeBrowser,
    FakeEventSource,
    fakeFetch,
    fakeSetTimeout,
    fakeClearTimeout
  };
}

describe("background remote control SSE, pattern recording & Pattern Watch", () => {
  it("generates 256-bit key on fresh init, connects EventSource to <topic>-cmd/sse, and rejects wrong/plaintext/expired/replayed commands", async () => {
    const freshEnv = createMockEnvironment();
    const freshCtrl = createWatcherController({
      browser: freshEnv.fakeBrowser,
      EventSource: freshEnv.FakeEventSource,
      fetch: freshEnv.fakeFetch,
      setTimeout: freshEnv.fakeSetTimeout,
      clearTimeout: freshEnv.fakeClearTimeout
    });
    await freshCtrl.init();
    assert.match(freshEnv.storageData.watcherConfig.authKey, /^dtk_[0-9a-f]{64}$/);
    freshCtrl.shutdown();

    const fixedNow = 1797300000000;
    const env = createMockEnvironment({
      watcherConfig: {
        ntfyTopic: "my-dune-topic",
        ntfyServer: "https://ntfy.sh",
        remoteControlEnabled: true,
        authKey: TEST_MASTER_KEY
      }
    });

    const controller = createWatcherController({
      browser: env.fakeBrowser,
      EventSource: env.FakeEventSource,
      fetch: env.fakeFetch,
      setTimeout: env.fakeSetTimeout,
      clearTimeout: env.fakeClearTimeout,
      now: () => fixedNow
    });

    await controller.init();
    assert.equal(env.eventSources.length, 1);
    assert.equal(env.eventSources[0].url, "https://ntfy.sh/my-dune-topic-cmd/sse?since=30s");

    env.eventSources[0].emitOpen();
    assert.equal(env.storageData.remoteState.status, "LISTENING");

    controller.runtimeState.status = "WATCHING";
    controller.runtimeState.holdDeadlineAt = fixedNow + 300000;

    // Plaintext PIN must be rejected
    const plaintextRes = await controller.handleRemoteSseMessage(
      JSON.stringify({
        id: "e0",
        event: "message",
        message: JSON.stringify({ cmd: "STOP", pin: "482910", source: "android" })
      })
    );
    assert.equal(plaintextRes.ok, false);
    assert.match(plaintextRes.reason, /Plaintext PIN/i);
    assert.equal(controller.runtimeState.status, "WATCHING");

    // Encrypted with wrong key must be rejected
    const wrongSigned = await cryptoAuth.signEnvelope({ cmd: "STOP", source: "android" }, OTHER_MASTER_KEY, { nowMs: fixedNow });
    const wrongKeyRes = await controller.handleRemoteSseMessage(
      JSON.stringify({ id: "e1", event: "message", message: wrongSigned })
    );
    assert.equal(wrongKeyRes.ok, false);
    assert.equal(controller.runtimeState.status, "WATCHING");

    // Expired timestamp must be rejected
    const expiredSigned = await cryptoAuth.signEnvelope(
      { cmd: "STOP", source: "android" },
      TEST_MASTER_KEY,
      { nowMs: fixedNow - 200000, topic: "my-dune-topic-cmd", channel: "remote-cmd" }
    );
    const expiredRes = await controller.handleRemoteSseMessage(
      JSON.stringify({ id: "e2", event: "message", message: expiredSigned })
    );
    assert.equal(expiredRes.ok, false);
    assert.match(expiredRes.reason, /skew/i);

    // Tampered ciphertext must be rejected
    const validStop = await cryptoAuth.signEnvelope(
      { cmd: "STOP", source: "android" },
      TEST_MASTER_KEY,
      { nowMs: fixedNow, topic: "my-dune-topic-cmd", channel: "remote-cmd" }
    );
    const tamperedStop = JSON.parse(validStop);
    tamperedStop.ct = (tamperedStop.ct[0] === "A" ? "B" : "A") + tamperedStop.ct.slice(1);
    const tamperedRes = await controller.handleRemoteSseMessage(
      JSON.stringify({ id: "e3", event: "message", message: JSON.stringify(tamperedStop) })
    );
    assert.equal(tamperedRes.ok, false);
    assert.equal(controller.runtimeState.status, "WATCHING");

    // Unbound v2 envelope (missing ctx) must be rejected when strictV2Only is enabled
    const unboundStop = await cryptoAuth.signEnvelope({ cmd: "STOP", source: "android" }, TEST_MASTER_KEY, { nowMs: fixedNow });
    const unboundRes = await controller.handleRemoteSseMessage(
      JSON.stringify({ id: "e3b", event: "message", message: unboundStop })
    );
    assert.equal(unboundRes.ok, false);
    assert.match(unboundRes.reason, /context binding/i);
    assert.equal(controller.runtimeState.status, "WATCHING");

    // Valid context-bound encrypted STOP succeeds, then replaying same nonce fails
    const validBoundStop = await cryptoAuth.signEnvelope(
      { cmd: "STOP", source: "android" },
      TEST_MASTER_KEY,
      { nowMs: fixedNow, topic: "my-dune-topic-cmd", channel: "remote-cmd" }
    );
    const validSse1 = JSON.stringify({ id: "e4", event: "message", message: validBoundStop });
    const okRes = await controller.handleRemoteSseMessage(validSse1);
    assert.equal(okRes.ok, true);
    assert.equal(controller.runtimeState.status, "IDLE");

    controller.runtimeState.status = "WATCHING";
    const replayRes = await controller.handleRemoteSseMessage(
      JSON.stringify({ id: "e5-different-id", event: "message", message: validBoundStop })
    );
    assert.equal(replayRes.ok, false);
    assert.match(replayRes.reason, /Replay/i);
    assert.equal(controller.runtimeState.status, "WATCHING");

    controller.shutdown();
  });

  it("auto-locks topic, handles encrypted v2 PAUSE/RESUME/STATUS/STOP, encrypts outbound alerts without header leakage, and handles SSE reconnect backoff", async () => {
    const fixedNow = 1797300000000;
    const key = TEST_MASTER_KEY;
    const env = createMockEnvironment({
      watcherConfig: {
        ntfyTopic: "my-dune-topic",
        ntfyServer: "https://ntfy.sh",
        remoteControlEnabled: true,
        authKey: key,
        patternWatchEnabled: true
      }
    });

    const controller = createWatcherController({
      browser: env.fakeBrowser,
      EventSource: env.FakeEventSource,
      fetch: env.fakeFetch,
      setTimeout: env.fakeSetTimeout,
      clearTimeout: env.fakeClearTimeout,
      now: () => fixedNow
    });

    await controller.init();
    assert.equal(controller.runtimeState.activeConfig.topicLocked, false);
    const es = env.eventSources[0];
    es.emitOpen();

    // Start watcher (auto-locks topicLocked, returns authoritative config, runs poll 1 -> records patternHistory & schedules 300-420s Pattern Watch sleep)
    const startRes = await controller.startWatcher(env.storageData.watcherConfig);
    assert.equal(startRes.ok, true);
    assert.equal(startRes.config.topicLocked, true);
    await new Promise((resolve) => globalThis.setTimeout(resolve, 15));
    assert.equal(env.storageData.watcherConfig.topicLocked, true);
    assert.equal(controller.runtimeState.status, "WATCHING");
    assert.equal(env.storageData.patternHistory.length, 1);
    assert.deepEqual(env.storageData.patternHistory[0].open_dates, ["20 Sun"]);

    const pollTimers = Array.from(env.scheduledTimers.values());
    assert.ok(pollTimers.length >= 1);
    assert.ok(pollTimers[0].delayMs >= 300000 && pollTimers[0].delayMs <= 448000);

    // PAUSE stops poll timer while keeping EventSource alive
    const pauseEnvelope = await cryptoAuth.signEnvelope(
      { cmd: "PAUSE", source: "android" },
      key,
      { nowMs: fixedNow, topic: "my-dune-topic-cmd", channel: "remote-cmd" }
    );
    const pauseRes = await controller.handleRemoteSseMessage(
      JSON.stringify({ id: "cmd1", event: "message", message: pauseEnvelope })
    );
    assert.equal(pauseRes.ok, true);
    assert.equal(controller.runtimeState.status, "PAUSED");
    assert.equal(env.scheduledTimers.size, 0);
    assert.equal(es.closed, false);

    // STATUS posts encrypted v2 AES-256-GCM+HMAC-SHA256 summary back to main ntfyTopic with zero plaintext headers
    const statusEnvelope = await cryptoAuth.signEnvelope(
      { cmd: "STATUS", source: "android" },
      key,
      { nowMs: fixedNow, topic: "my-dune-topic-cmd", channel: "remote-cmd" }
    );
    const statusRes = await controller.handleRemoteSseMessage(
      JSON.stringify({ id: "cmd2", event: "message", message: statusEnvelope })
    );
    assert.equal(statusRes.ok, true);
    assert.equal(env.fetchCalls.length, 1);
    assert.equal(env.fetchCalls[0].url, "https://ntfy.sh/my-dune-topic");
    assert.equal(env.fetchCalls[0].opts.headers.Title, "Encrypted Ticket Alert");
    assert.equal(env.fetchCalls[0].opts.headers.Click, undefined);
    assert.equal(env.fetchCalls[0].opts.body.includes("PAUSED"), false);

    const statusVerified = await cryptoAuth.verifyEnvelope(env.fetchCalls[0].opts.body, key, { nowMs: fixedNow });
    assert.equal(statusVerified.valid, true);
    assert.equal(statusVerified.version, 2);
    assert.match(statusVerified.payload.message, /State: PAUSED/);
    assert.match(statusVerified.payload.message, /Open Dates: 20 Sun/);

    // TEST_ALARM posts encrypted v2 envelope without leaking movie/URL in headers or body
    const testRes = await controller.handleRuntimeMessage({
      type: "TEST_ALARM",
      config: env.storageData.watcherConfig
    });
    assert.equal(testRes.ok, true);
    assert.equal(env.fetchCalls.length, 2);
    assert.equal(env.fetchCalls[1].opts.headers.Title, "Encrypted Ticket Alert");
    assert.equal(env.fetchCalls[1].opts.headers.Click, undefined);
    assert.equal(env.fetchCalls[1].opts.body.includes("Dune"), false);
    assert.equal(env.fetchCalls[1].opts.body.includes("district.in"), false);
    const testVerified = await cryptoAuth.verifyEnvelope(env.fetchCalls[1].opts.body, key, { nowMs: fixedNow });
    assert.equal(testVerified.valid, true);
    assert.equal(testVerified.version, 2);
    assert.equal(testVerified.payload.type, "TEST_ALARM");
    assert.match(testVerified.payload.title, /TEST: SEAT LOCKED/);

    // RESUME restarts polling
    const resumeEnvelope = await cryptoAuth.signEnvelope(
      { cmd: "RESUME", source: "android" },
      key,
      { nowMs: fixedNow, topic: "my-dune-topic-cmd", channel: "remote-cmd" }
    );
    const resumeRes = await controller.handleRemoteSseMessage(
      JSON.stringify({ id: "cmd3", event: "message", message: resumeEnvelope })
    );
    assert.equal(resumeRes.ok, true);
    await new Promise((resolve) => globalThis.setTimeout(resolve, 15));
    assert.equal(controller.runtimeState.status, "WATCHING");

    // STOP cleans up watcher & hold monitor
    controller.runtimeState.holdDeadlineAt = fixedNow + 180000;
    const stopEnvelope = await cryptoAuth.signEnvelope(
      { cmd: "STOP", source: "android" },
      key,
      { nowMs: fixedNow, topic: "my-dune-topic-cmd", channel: "remote-cmd" }
    );
    const stopRes = await controller.handleRemoteSseMessage(
      JSON.stringify({ id: "cmd4", event: "message", message: stopEnvelope })
    );
    assert.equal(stopRes.ok, true);
    assert.equal(controller.runtimeState.status, "IDLE");
    assert.equal(controller.runtimeState.holdDeadlineAt, null);

    // Test SSE reconnect backoff on error
    es.emitError();
    assert.equal(env.storageData.remoteState.status, "RECONNECTING");
    assert.equal(env.scheduledTimers.size, 1);
    const reconnectTimer = Array.from(env.scheduledTimers.values())[0];
    assert.equal(reconnectTimer.delayMs, 2000);
    reconnectTimer.fn();
    assert.equal(env.eventSources.length, 2);

    controller.shutdown();
  });

  it("dispatches all 5 backup channels + laptop chime in parallel on SEAT_LOCKED, TEST_ALARM, and alert events with error isolation", async () => {
    const oscillatorsCreated = [];
    class FakeAudioContext {
      constructor() {
        this.currentTime = 0;
        this.state = "running";
        this.destination = {};
      }
      createOscillator() {
        const osc = {
          type: "sine",
          frequency: { setValueAtTime() {} },
          connect() {},
          start() {},
          stop() {}
        };
        oscillatorsCreated.push(osc);
        return osc;
      }
      createGain() {
        return {
          gain: { setValueAtTime() {}, linearRampToValueAtTime() {}, exponentialRampToValueAtTime() {} },
          connect() {}
        };
      }
    }

    const fullBackupCfg = {
      ntfyTopic: "my-dune-topic",
      ntfyServer: "https://ntfy.sh",
      remoteControlEnabled: false,
      authKey: TEST_MASTER_KEY,
      laptopChimeEnabled: true,
      telegramEnabled: true,
      telegramBotToken: "111:bot-tok",
      telegramChatId: "555",
      discordEnabled: true,
      discordWebhookUrl: "https://discord.com/api/webhooks/99/hook",
      pushoverEnabled: true,
      pushoverAppToken: "po-app",
      pushoverUserKey: "po-user",
      pushoverPriority: 2,
      emailEnabled: true,
      resendApiKey: "re_key",
      emailTo: "buyer@example.com",
      emailFrom: "onboarding@resend.dev",
      whatsappEnabled: true,
      whatsappPhone: "+919876543210",
      whatsappApiKey: "wa-key"
    };

    const env = createMockEnvironment({ watcherConfig: fullBackupCfg });
    let networkDelayMs = 0;
    const failingFetch = async (url, opts) => {
      if (networkDelayMs > 0) {
        await new Promise((r) => globalThis.setTimeout(r, networkDelayMs));
      }
      env.fetchCalls.push({ url, opts });
      if (url.includes("discord.com")) {
        return { ok: false, status: 502 };
      }
      if (url.includes("ntfy.sh")) {
        return { ok: false, status: 500 };
      }
      return { ok: true, status: 200 };
    };

    const controller = createWatcherController({
      browser: env.fakeBrowser,
      EventSource: env.FakeEventSource,
      fetch: failingFetch,
      AudioContext: FakeAudioContext,
      setTimeout: env.fakeSetTimeout,
      clearTimeout: env.fakeClearTimeout
    });

    await controller.init();

    // TEST_ALARM triggers ntfy + all 5 backup channels + chime concurrently, isolating ntfy/Discord errors
    const testRes = await controller.handleRuntimeMessage({
      type: "TEST_ALARM",
      config: fullBackupCfg
    });
    assert.equal(testRes.ok, false);
    assert.equal(testRes.chimePlayed, true);
    assert.equal(oscillatorsCreated.length, 4);
    assert.equal(env.fetchCalls.length, 6);
    assert.equal(testRes.backup.sentCount, 4);
    assert.equal(testRes.backup.failedCount, 1);

    // SEAT_LOCKED updates UI state & focuses tab IMMEDIATELY without blocking on slow network alerts
    env.fetchCalls.length = 0;
    env.tabUpdates.length = 0;
    oscillatorsCreated.length = 0;
    networkDelayMs = 60;
    const tLockStart = Date.now();
    await controller.handleContentResult(
      {
        status: "SEAT_LOCKED",
        movie: "Dune: Part Three",
        theatre: "PVR Palazzo",
        dateLabel: "27 Dec",
        showtime: "01:05 PM",
        format: "IMAX 2D",
        seats: ["H15"],
        seatLabel: "H15",
        tierLabel: "ELITE",
        checkoutUrl: "https://www.district.in/checkout/xyz",
        detectedHoldSeconds: 480
      },
      fullBackupCfg,
      7,
      0
    );
    const lockUiElapsed = Date.now() - tLockStart;
    assert.ok(lockUiElapsed < 45, `SEAT_LOCKED UI/focus blocked on network (${lockUiElapsed}ms)`);
    assert.equal(controller.runtimeState.status, "HOLD_MONITORING");
    assert.match(env.storageData.watcherState.statusText, /LOCKED/);
    assert.ok(env.tabUpdates.some((u) => u.id === 7 && u.patch.active === true));

    await controller.flushPendingAlerts();
    networkDelayMs = 0;
    assert.equal(oscillatorsCreated.length, 4);
    assert.equal(env.fetchCalls.length, 6);

    // CAPTCHA & LOGIN_REQUIRED also dispatch all 5 backup channels without playing SEAT_LOCKED chime
    env.fetchCalls.length = 0;
    oscillatorsCreated.length = 0;
    await controller.handleContentResult(
      { status: "CAPTCHA", reason: "Cloudflare Turnstile", url: "https://www.district.in/movies" },
      fullBackupCfg,
      7,
      0
    );
    await controller.flushPendingAlerts();
    assert.equal(oscillatorsCreated.length, 0);
    assert.equal(env.fetchCalls.length, 6);

    env.fetchCalls.length = 0;
    await controller.handleContentResult(
      { status: "LOGIN_REQUIRED", seatLabel: "H15", url: "https://www.district.in/checkout/xyz" },
      fullBackupCfg,
      7,
      0
    );
    await controller.flushPendingAlerts();
    assert.equal(env.fetchCalls.length, 6);

    // Tab fallback when background AudioContext is unavailable
    const fallbackCtrl = createWatcherController({
      browser: env.fakeBrowser,
      EventSource: env.FakeEventSource,
      fetch: env.fakeFetch,
      AudioContext: null,
      setTimeout: env.fakeSetTimeout,
      clearTimeout: env.fakeClearTimeout
    });
    const fallbackChime = await fallbackCtrl.playLaptopChime(fullBackupCfg, { tabId: 7 });
    assert.equal(fallbackChime.played, true);
    assert.equal(fallbackChime.source, "tab");
    assert.ok(env.tabMessages.some((m) => m.tabId === 7 && m.payload.type === "PLAY_CHIME"));

    controller.shutdown();
    fallbackCtrl.shutdown();
  });

  it("enforces strict https:// ntfyServer and rejects v1 remote commands when paired with dtk_ key", async () => {
    const insecureEnv = createMockEnvironment({
      watcherConfig: {
        ntfyTopic: "my-dune-topic",
        ntfyServer: "http://ntfy.sh",
        remoteControlEnabled: true,
        authKey: TEST_MASTER_KEY
      }
    });
    const ctrl = createWatcherController({
      browser: insecureEnv.fakeBrowser,
      EventSource: insecureEnv.FakeEventSource,
      fetch: insecureEnv.fakeFetch,
      setTimeout: insecureEnv.fakeSetTimeout,
      clearTimeout: insecureEnv.fakeClearTimeout
    });
    await ctrl.init();
    assert.equal(insecureEnv.eventSources.length, 0);
    assert.equal(insecureEnv.storageData.remoteState.status, "ERROR");

    const startRes = await ctrl.startWatcher(insecureEnv.storageData.watcherConfig);
    assert.equal(startRes.ok, false);
    assert.match(startRes.error, /https:\/\//);

    const testRes = await ctrl.handleRuntimeMessage({
      type: "TEST_ALARM",
      config: insecureEnv.storageData.watcherConfig
    });
    assert.equal(testRes.ok, false);
    assert.match(testRes.error, /https:\/\//);
    ctrl.shutdown();

    // Strict v2-only check on remote SSE message
    const fixedNow = 1797300000000;
    const secEnv = createMockEnvironment({
      watcherConfig: {
        ntfyTopic: "my-dune-topic",
        ntfyServer: "https://ntfy.sh",
        remoteControlEnabled: true,
        authKey: TEST_MASTER_KEY
      }
    });
    const secCtrl = createWatcherController({
      browser: secEnv.fakeBrowser,
      EventSource: secEnv.FakeEventSource,
      fetch: secEnv.fakeFetch,
      setTimeout: secEnv.fakeSetTimeout,
      clearTimeout: secEnv.fakeClearTimeout,
      now: () => fixedNow
    });
    await secCtrl.init();
    secCtrl.runtimeState.status = "WATCHING";

    const v1Cmd = await cryptoAuth.signEnvelope({ cmd: "STOP" }, TEST_MASTER_KEY, { version: 1, nowMs: fixedNow });
    const v1Rejected = await secCtrl.handleRemoteSseMessage(
      JSON.stringify({ id: "v1-cmd", event: "message", message: v1Cmd })
    );
    assert.equal(v1Rejected.ok, false);
    assert.match(v1Rejected.reason, /strict v2/i);
    assert.equal(secCtrl.runtimeState.status, "WATCHING");
    secCtrl.shutdown();
  });

  it("immediately reschedules active poll timer on CONFIG_UPDATED while WATCHING when patternWatchEnabled or jitter changes", async () => {
    const fixedNow = 1797300000000;
    const initialCfg = {
      ntfyTopic: "my-dune-topic",
      ntfyServer: "https://ntfy.sh",
      remoteControlEnabled: false,
      authKey: TEST_MASTER_KEY,
      patternWatchEnabled: true,
      jitterMinSeconds: 45,
      jitterMaxSeconds: 60
    };
    const env = createMockEnvironment({ watcherConfig: initialCfg });
    const controller = createWatcherController({
      browser: env.fakeBrowser,
      EventSource: env.FakeEventSource,
      fetch: env.fakeFetch,
      setTimeout: env.fakeSetTimeout,
      clearTimeout: env.fakeClearTimeout,
      now: () => fixedNow
    });

    await controller.init();
    await controller.startWatcher(env.storageData.watcherConfig);
    await new Promise((resolve) => globalThis.setTimeout(resolve, 15));

    assert.equal(controller.runtimeState.status, "WATCHING");
    assert.equal(controller.runtimeState.pollCount, 1);
    assert.equal(env.scheduledTimers.size, 1);
    const [[patternTimerId, patternTimer]] = Array.from(env.scheduledTimers.entries());
    assert.ok(patternTimer.delayMs >= 300000 && patternTimer.delayMs <= 448000);

    // 1. Mimic popup persistConfig() + CONFIG_UPDATED disabling Pattern Watch in favor of 10-15s jitter
    const fastJitterCfg = Object.assign({}, env.storageData.watcherConfig, {
      patternWatchEnabled: false,
      jitterMinSeconds: 10,
      jitterMaxSeconds: 15
    });
    await env.fakeBrowser.storage.local.set({ watcherConfig: fastJitterCfg });
    const res1 = await controller.handleRuntimeMessage({
      type: "CONFIG_UPDATED",
      config: fastJitterCfg
    });
    assert.equal(res1.ok, true);
    assert.equal(env.scheduledTimers.has(patternTimerId), false);
    assert.equal(env.scheduledTimers.size, 1);
    const [[fastTimerId, fastTimer]] = Array.from(env.scheduledTimers.entries());
    assert.notEqual(fastTimerId, patternTimerId);
    assert.ok(fastTimer.delayMs >= 10000 && fastTimer.delayMs <= 43000);
    assert.equal(controller.runtimeState.nextPollAt, fixedNow + fastTimer.delayMs);
    assert.match(controller.runtimeState.statusText, /Updated cadence to Jitter \(10-15s\)/);

    // 2. Updating jitterMinSeconds/jitterMaxSeconds via CONFIG_UPDATED while WATCHING immediately reschedules
    const mediumJitterCfg = Object.assign({}, fastJitterCfg, {
      jitterMinSeconds: 90,
      jitterMaxSeconds: 120
    });
    const res2 = await controller.handleRuntimeMessage({
      type: "CONFIG_UPDATED",
      config: mediumJitterCfg
    });
    assert.equal(res2.ok, true);
    assert.equal(env.scheduledTimers.has(fastTimerId), false);
    assert.equal(env.scheduledTimers.size, 1);
    const [[mediumTimerId, mediumTimer]] = Array.from(env.scheduledTimers.entries());
    assert.notEqual(mediumTimerId, fastTimerId);
    assert.ok(mediumTimer.delayMs >= 90000 && mediumTimer.delayMs <= 148000);
    assert.equal(controller.runtimeState.nextPollAt, fixedNow + mediumTimer.delayMs);
    assert.match(controller.runtimeState.statusText, /Updated cadence to Jitter \(90-120s\)/);

    // 3. Re-enabling patternWatchEnabled after storage update immediately restores 5-7m cadence
    const rePatternCfg = Object.assign({}, mediumJitterCfg, {
      patternWatchEnabled: true
    });
    await env.fakeBrowser.storage.local.set({ watcherConfig: rePatternCfg });
    const res3 = await controller.handleRuntimeMessage({
      type: "CONFIG_UPDATED",
      config: rePatternCfg
    });
    assert.equal(res3.ok, true);
    assert.equal(env.scheduledTimers.has(mediumTimerId), false);
    assert.equal(env.scheduledTimers.size, 1);
    const [[rePatternTimerId, rePatternTimer]] = Array.from(env.scheduledTimers.entries());
    assert.notEqual(rePatternTimerId, mediumTimerId);
    assert.ok(rePatternTimer.delayMs >= 300000 && rePatternTimer.delayMs <= 448000);
    assert.equal(controller.runtimeState.nextPollAt, fixedNow + rePatternTimer.delayMs);
    assert.match(controller.runtimeState.statusText, /Updated cadence to Pattern Watch \(5-7m\)/);

    // 4. Non-timing config update while WATCHING keeps the existing poll timer intact
    const nonTimingCfg = Object.assign({}, rePatternCfg, {
      seatHoldMinutes: 10
    });
    await env.fakeBrowser.storage.local.set({ watcherConfig: nonTimingCfg });
    const res4 = await controller.handleRuntimeMessage({
      type: "CONFIG_UPDATED",
      config: nonTimingCfg
    });
    assert.equal(res4.ok, true);
    assert.equal(env.scheduledTimers.size, 1);
    assert.equal(env.scheduledTimers.has(rePatternTimerId), true);

    // 5. Switch back to 10-15s jitter, trigger the rescheduled timer, and verify next poll uses updated cadence
    await env.fakeBrowser.storage.local.set({ watcherConfig: fastJitterCfg });
    await controller.handleRuntimeMessage({
      type: "CONFIG_UPDATED",
      config: fastJitterCfg
    });
    assert.equal(env.scheduledTimers.size, 1);
    const [[finalFastId, finalFastTimer]] = Array.from(env.scheduledTimers.entries());
    assert.ok(finalFastTimer.delayMs >= 10000 && finalFastTimer.delayMs <= 43000);
    env.scheduledTimers.delete(finalFastId);
    finalFastTimer.fn();
    await new Promise((resolve) => globalThis.setTimeout(resolve, 15));

    assert.equal(controller.runtimeState.status, "WATCHING");
    assert.equal(controller.runtimeState.pollCount, 2);
    assert.equal(env.scheduledTimers.size, 1);
    const [[poll3TimerId, poll3Timer]] = Array.from(env.scheduledTimers.entries());
    assert.notEqual(poll3TimerId, finalFastId);
    assert.ok(poll3Timer.delayMs >= 10000 && poll3Timer.delayMs <= 43000);

    controller.shutdown();
  });

  it("blocks untrusted NAVIGATE, SEAT_MAP_NAVIGATING, and directMovieUrl outside district.in", async () => {
    const initialCfg = {
      ntfyTopic: "my-dune-topic",
      ntfyServer: "https://ntfy.sh",
      remoteControlEnabled: false,
      authKey: TEST_MASTER_KEY
    };
    const env = createMockEnvironment({ watcherConfig: initialCfg });
    const tabUpdates = [];
    env.fakeBrowser.tabs.update = async (tabId, info) => {
      tabUpdates.push({ tabId, url: info.url });
      return { id: tabId, url: info.url };
    };
    const controller = createWatcherController({
      browser: env.fakeBrowser,
      EventSource: env.FakeEventSource,
      fetch: env.fakeFetch,
      setTimeout: env.fakeSetTimeout,
      clearTimeout: env.fakeClearTimeout
    });

    const navBlocked = await controller.handleContentResult(
      { status: "NAVIGATE", url: "https://evil.example/movies/fake-MV1" },
      initialCfg,
      1,
      0,
      "chennai",
      0
    );
    assert.equal(navBlocked.done, false);
    assert.match(navBlocked.note, /untrusted/i);
    assert.equal(tabUpdates.length, 0);

    const seatBlocked = await controller.handleContentResult(
      { status: "SEAT_MAP_NAVIGATING", url: "https://user@www.district.in/seat-layout/1", showMeta: {} },
      initialCfg,
      1,
      0,
      "chennai",
      0
    );
    assert.equal(seatBlocked.done, false);
    assert.match(seatBlocked.note, /untrusted/i);
    assert.equal(controller.runtimeState.pendingShowMeta, null);
    assert.equal(tabUpdates.length, 0);

    const startBlocked = await controller.startWatcher(
      Object.assign({}, initialCfg, { directMovieUrl: "https://evil.example/movies/dune-MV1" })
    );
    assert.equal(startBlocked.ok, false);
    assert.match(startBlocked.error, /district\.in/i);

    controller.shutdown();
  });

  it("attaches tabs.onUpdated before tabs.update and ignores stale complete events until loading or target URL match", async () => {
    const cfg = {
      ntfyTopic: "race-topic",
      ntfyServer: "https://ntfy.sh",
      remoteControlEnabled: false,
      authKey: TEST_MASTER_KEY
    };
    const env = createMockEnvironment({ watcherConfig: cfg });
    env.setAutoEmitTabEvents(false);

    let listenerCountDuringUpdate = 0;
    const origUpdate = env.fakeBrowser.tabs.update;
    env.fakeBrowser.tabs.update = async (id, patch) => {
      listenerCountDuringUpdate = env.tabUpdatedListeners.size;
      return origUpdate(id, patch);
    };

    let pollResolved = false;
    const controller = createWatcherController({
      browser: env.fakeBrowser,
      EventSource: env.FakeEventSource,
      fetch: env.fakeFetch,
      setTimeout: env.fakeSetTimeout,
      clearTimeout: env.fakeClearTimeout
    });

    await controller.init();
    const navPromise = controller.handleContentResult(
      { status: "NAVIGATE", url: "https://www.district.in/movies/dune-MV207332?fromdate=2026-12-27" },
      cfg,
      7,
      0,
      "chennai",
      0
    ).then((r) => {
      pollResolved = true;
      return r;
    });

    await new Promise((r) => globalThis.setTimeout(r, 15));
    assert.equal(listenerCountDuringUpdate, 1);
    assert.equal(pollResolved, false);

    // Stale "complete" from prior page (no loading, wrong URL) must NOT resolve
    env.emitTabUpdated(7, { status: "complete" }, { id: 7, url: "https://www.district.in/movies/other-MV1" });
    await new Promise((r) => globalThis.setTimeout(r, 15));
    assert.equal(pollResolved, false);

    // Real transition: loading -> complete resolves cleanly
    env.emitTabUpdated(7, { status: "loading" }, { id: 7 });
    env.emitTabUpdated(7, { status: "complete" }, { id: 7 });
    await navPromise;
    assert.equal(pollResolved, true);
    assert.equal(env.tabUpdatedListeners.size, 0);

    controller.shutdown();
  });

  it("serializes es.onmessage via FIFO remoteCmdQueue, tracks ?since=lastRemoteEventId, and guards SSE reconnect backoff", async () => {
    const fixedNow = 1797300000000;
    const cfg = {
      ntfyTopic: "fifo-topic",
      ntfyServer: "https://ntfy.sh",
      remoteControlEnabled: true,
      authKey: TEST_MASTER_KEY
    };
    const env = createMockEnvironment({ watcherConfig: cfg });
    const controller = createWatcherController({
      browser: env.fakeBrowser,
      EventSource: env.FakeEventSource,
      fetch: env.fakeFetch,
      setTimeout: env.fakeSetTimeout,
      clearTimeout: env.fakeClearTimeout,
      now: () => fixedNow
    });

    await controller.init();
    const es = env.eventSources[0];
    assert.equal(es.url, "https://ntfy.sh/fifo-topic-cmd/sse?since=30s");
    es.emitOpen();
    controller.runtimeState.status = "WATCHING";

    const pauseCmd = await cryptoAuth.signEnvelope(
      { cmd: "PAUSE", source: "android" },
      TEST_MASTER_KEY,
      { nowMs: fixedNow, topic: "fifo-topic-cmd", channel: "remote-cmd" }
    );
    const resumeCmd = await cryptoAuth.signEnvelope(
      { cmd: "RESUME", source: "android" },
      TEST_MASTER_KEY,
      { nowMs: fixedNow, topic: "fifo-topic-cmd", channel: "remote-cmd" }
    );

    const unhandled = [];
    const onUnhandled = (err) => unhandled.push(err);
    process.on("unhandledRejection", onUnhandled);
    try {
      es.emitMessage("not-json");
      es.emitMessage(JSON.stringify({ id: "evt-1", event: "message", message: pauseCmd }));
      es.emitMessage(JSON.stringify({ id: "evt-2", event: "message", message: resumeCmd }));
      await controller.flushPendingAlerts();
    } finally {
      process.off("unhandledRejection", onUnhandled);
    }
    assert.equal(unhandled.length, 0);
    assert.equal(controller.remoteState.lastCommand, "RESUME");

    // Reconnect after error preserves lastRemoteEventId in ?since=
    es.emitError();
    assert.equal(env.storageData.remoteState.status, "RECONNECTING");
    const timerBefore = Array.from(env.scheduledTimers.entries())[0];
    assert.equal(timerBefore[1].delayMs, 2000);

    // Unrelated CONFIG_UPDATED while reconnect timer is pending must NOT reset backoff or open a new EventSource
    await controller.handleRuntimeMessage({
      type: "CONFIG_UPDATED",
      config: Object.assign({}, cfg, { movieNames: "Updated Title" })
    });
    assert.equal(env.eventSources.length, 1);
    assert.equal(env.scheduledTimers.has(timerBefore[0]), true);

    timerBefore[1].fn();
    assert.equal(env.eventSources.length, 2);
    assert.equal(env.eventSources[1].url, "https://ntfy.sh/fifo-topic-cmd/sse?since=evt-2");

    // storage.onChanged debounces rapid topic edits
    await env.fakeBrowser.storage.local.set({
      watcherConfig: Object.assign({}, cfg, { ntfyTopic: "debounce-1" })
    });
    await env.fakeBrowser.storage.local.set({
      watcherConfig: Object.assign({}, cfg, { ntfyTopic: "debounce-2" })
    });
    assert.equal(env.eventSources.length, 2);
    const debounceTimers = Array.from(env.scheduledTimers.values()).filter((t) => t.delayMs === 300);
    assert.equal(debounceTimers.length, 1);
    debounceTimers[0].fn();
    assert.equal(env.eventSources.length, 3);
    assert.equal(env.eventSources[2].url, "https://ntfy.sh/debounce-2-cmd/sse?since=30s");

    // Verify popup.js debounces input events by 300ms
    const fs = require("node:fs");
    const path = require("node:path");
    const popupJs = fs.readFileSync(path.join(__dirname, "../popup.js"), "utf8");
    assert.match(popupJs, /scheduleDebouncedPersist/);
    assert.match(popupJs, /300/);

    controller.shutdown();
  });

  it("caches watcherLogs in memory (cap 80), avoids storage.local.get per log, syncs clears, and redacts secrets", async () => {
    const seededLogs = Array.from({ length: 79 }, (_, i) => ({
      time: "00:00:00",
      level: "info",
      message: `seed-${i}`
    }));
    const env = createMockEnvironment({
      watcherConfig: {
        ntfyTopic: "log-topic",
        ntfyServer: "https://ntfy.sh",
        remoteControlEnabled: false,
        authKey: TEST_MASTER_KEY
      },
      watcherLogs: seededLogs
    });
    let getCountAfterInit = 0;
    let tracking = false;
    const origGet = env.fakeBrowser.storage.local.get;
    env.fakeBrowser.storage.local.get = async (keys) => {
      if (tracking && (keys === "watcherLogs" || (Array.isArray(keys) && keys.includes("watcherLogs")))) {
        getCountAfterInit += 1;
      }
      return origGet(keys);
    };

    const controller = createWatcherController({
      browser: env.fakeBrowser,
      EventSource: env.FakeEventSource,
      fetch: async () => {
        throw new Error("https://api.telegram.org/bot12345:SECRET/sendMessage?apikey=xyz&token=abc");
      },
      setTimeout: env.fakeSetTimeout,
      clearTimeout: env.fakeClearTimeout
    });

    await controller.init();
    tracking = true;

    const testRes = await controller.handleRuntimeMessage({
      type: "TEST_ALARM",
      config: env.storageData.watcherConfig
    });
    assert.equal(testRes.ok, false);
    assert.equal(testRes.error.includes("12345:SECRET"), false);
    assert.match(testRes.error, /\/bot<REDACTED>\//);
    assert.match(testRes.error, /apikey=<REDACTED>/);
    assert.match(testRes.error, /token=<REDACTED>/);

    await controller.stopWatcher("Stopped", "log-after-1");
    await controller.stopWatcher("Stopped", "log-after-2");
    await controller.flushPendingAlerts();

    assert.equal(getCountAfterInit, 0);
    assert.equal(env.storageData.watcherLogs.length, 80);
    assert.equal(env.storageData.watcherLogs[env.storageData.watcherLogs.length - 1].message, "log-after-2");

    // External Clear Logs syncs in-memory buffer
    await env.fakeBrowser.storage.local.set({ watcherLogs: [] });
    await controller.stopWatcher("Stopped", "fresh-after-clear");
    await controller.flushPendingAlerts();
    assert.equal(env.storageData.watcherLogs.length, 1);
    assert.equal(env.storageData.watcherLogs[0].message, "fresh-after-clear");

    controller.shutdown();
  });

  it("retries up to 3 total showtimes on NO_ACCEPTABLE_SEATS, stops on SEAT_LOCKED, and skips untrusted fallbacks", async () => {
    const cfg = {
      ntfyTopic: "fallback-topic",
      ntfyServer: "https://ntfy.sh",
      remoteControlEnabled: false,
      authKey: TEST_MASTER_KEY
    };
    const env = createMockEnvironment({ watcherConfig: cfg });
    const visitedUrls = [];
    const responses = [
      { status: "NO_ACCEPTABLE_SEATS", detail: "Show 1 full" },
      { status: "SEAT_LOCKED", movie: "Dune", theatre: "PVR Palazzo", showtime: "1:15 PM", seats: ["H10"], seatLabel: "H10", checkoutUrl: "https://www.district.in/checkout/fb1" },
      { status: "NO_ACCEPTABLE_SEATS", detail: "Should never run" }
    ];
    let respIdx = 0;
    env.fakeBrowser.tabs.update = async (id, patch) => {
      if (patch && patch.url) {
        visitedUrls.push(patch.url);
        env.emitTabUpdated(id, { status: "loading", url: patch.url }, { id, url: patch.url, status: "loading" });
        env.emitTabUpdated(id, { status: "complete", url: patch.url }, { id, url: patch.url, status: "complete" });
      }
      return { id, url: patch.url };
    };
    env.fakeBrowser.tabs.sendMessage = async (tabId, payload) => {
      env.tabMessages.push({ tabId, payload });
      if (payload && payload.type === "RUN_SEAT_STEP") {
        return responses[respIdx++];
      }
      return { ok: true, played: true };
    };

    const controller = createWatcherController({
      browser: env.fakeBrowser,
      EventSource: env.FakeEventSource,
      fetch: env.fakeFetch,
      setTimeout: env.fakeSetTimeout,
      clearTimeout: env.fakeClearTimeout
    });

    const lockOutcome = await controller.handleContentResult(
      {
        status: "SEAT_MAP_NAVIGATING",
        url: "https://www.district.in/seat-layout/1",
        showMeta: { showtime: "1:05 PM" },
        fallbackCandidates: [
          { url: "https://evil.example/seat-layout/bad", showMeta: { showtime: "1:10 PM" } },
          { url: "https://www.district.in/seat-layout/2", showMeta: { showtime: "1:15 PM" } },
          { url: "https://www.district.in/seat-layout/3", showMeta: { showtime: "1:25 PM" } }
        ]
      },
      cfg,
      7,
      0,
      "chennai",
      0
    );
    assert.equal(lockOutcome.done, true);
    assert.equal(controller.runtimeState.status, "HOLD_MONITORING");
    assert.deepEqual(visitedUrls, [
      "https://www.district.in/seat-layout/1",
      "https://www.district.in/seat-layout/2"
    ]);

    // Also test inline NO_ACCEPTABLE_SEATS falling through all remaining valid candidates (max 2 fallbacks)
    visitedUrls.length = 0;
    responses.splice(
      0,
      responses.length,
      { status: "NO_ACCEPTABLE_SEATS", detail: "fb1 full" },
      { status: "NO_ACCEPTABLE_SEATS", detail: "fb2 full" },
      { status: "NO_ACCEPTABLE_SEATS", detail: "fb3 should be capped" }
    );
    respIdx = 0;
    const exhausted = await controller.handleContentResult(
      {
        status: "NO_ACCEPTABLE_SEATS",
        detail: "inline primary full",
        fallbackCandidates: [
          { url: "https://www.district.in/seat-layout/fb-1", showMeta: { showtime: "1:15 PM" } },
          { url: "https://www.district.in/seat-layout/fb-2", showMeta: { showtime: "1:25 PM" } },
          { url: "https://www.district.in/seat-layout/fb-3", showMeta: { showtime: "1:35 PM" } }
        ]
      },
      cfg,
      7,
      0,
      "chennai",
      0
    );
    assert.equal(exhausted.done, false);
    assert.deepEqual(visitedUrls, [
      "https://www.district.in/seat-layout/fb-1",
      "https://www.district.in/seat-layout/fb-2"
    ]);

    controller.shutdown();
  });

  it("cancels activeLoadCancel immediately in stopWatcher() and shutdown(), and requires transition on stepErr", async () => {
    const cfg = {
      ntfyTopic: "cancel-topic",
      ntfyServer: "https://ntfy.sh",
      remoteControlEnabled: false,
      authKey: TEST_MASTER_KEY
    };
    const env = createMockEnvironment({ watcherConfig: cfg });
    env.setAutoEmitTabEvents(false);

    const controller = createWatcherController({
      browser: env.fakeBrowser,
      EventSource: env.FakeEventSource,
      fetch: env.fakeFetch,
      setTimeout: env.fakeSetTimeout,
      clearTimeout: env.fakeClearTimeout
    });

    await controller.init();
    const pendingNav = controller.handleContentResult(
      { status: "NAVIGATE", url: "https://www.district.in/movies/dune-MV207332?fromdate=2026-12-27" },
      cfg,
      7,
      0,
      "chennai",
      0
    );
    await new Promise((r) => globalThis.setTimeout(r, 10));
    assert.equal(env.tabUpdatedListeners.size, 1);
    assert.equal(env.tabRemovedListeners.size, 1);
    assert.equal(env.scheduledTimers.size, 1);

    await controller.stopWatcher("Stopped", "Cancel pending load");
    const stopNavRes = await pendingNav;
    assert.equal(stopNavRes.done, true);
    assert.equal(env.tabUpdatedListeners.size, 0);
    assert.equal(env.tabRemovedListeners.size, 0);
    assert.equal(env.scheduledTimers.size, 0);

    // shutdown() also cancels pending tab-load waiters
    const pendingNav2 = controller.handleContentResult(
      { status: "NAVIGATE", url: "https://www.district.in/movies/dune-MV207332?fromdate=2026-12-28" },
      cfg,
      7,
      1,
      "chennai",
      0
    );
    await new Promise((r) => globalThis.setTimeout(r, 10));
    assert.equal(env.tabUpdatedListeners.size, 1);
    controller.shutdown();
    const shutdownNavRes = await pendingNav2;
    assert.equal(shutdownNavRes.done, true);
    assert.equal(env.tabUpdatedListeners.size, 0);
    assert.equal(env.scheduledTimers.size, 0);

    // stepErr with pendingShowMeta must NOT send RUN_SEAT_STEP on stale same-URL complete event
    const stepEnv = createMockEnvironment({ watcherConfig: cfg });
    stepEnv.setAutoEmitTabEvents(false);
    let stepCtrl;
    const seatMessages = [];
    stepEnv.fakeBrowser.tabs.sendMessage = async (tabId, payload) => {
      if (payload && payload.type === "RUN_POLL_STEP") {
        await stepCtrl.handleRuntimeMessage({
          type: "SHOWTIME_CLICKED",
          showMeta: { showtime: "1:05 PM" },
          preClickUrl: "https://www.district.in/movies/dune-MV207332"
        });
        throw new Error("Message manager disconnected");
      }
      if (payload && payload.type === "RUN_SEAT_STEP") {
        seatMessages.push(payload);
        return { status: "NOT_OPEN_YET", detail: "Seat map checked" };
      }
      return { ok: true };
    };
    stepCtrl = createWatcherController({
      browser: stepEnv.fakeBrowser,
      EventSource: stepEnv.FakeEventSource,
      fetch: stepEnv.fakeFetch,
      setTimeout: stepEnv.fakeSetTimeout,
      clearTimeout: stepEnv.fakeClearTimeout
    });
    await stepCtrl.init();
    await stepCtrl.startWatcher(cfg);
    await new Promise((r) => globalThis.setTimeout(r, 10));
    // First complete the initial movie page load
    stepEnv.emitTabUpdated(7, { status: "loading" }, { id: 7 });
    stepEnv.emitTabUpdated(
      7,
      { status: "complete", url: "https://www.district.in/movies/dune-MV207332" },
      { id: 7, url: "https://www.district.in/movies/dune-MV207332" }
    );
    await new Promise((r) => globalThis.setTimeout(r, 15));
    // Now stuck waiting on transition after stepErr + pendingShowMeta
    assert.equal(stepEnv.tabUpdatedListeners.size, 1);
    assert.equal(seatMessages.length, 0);

    // Stale complete event with same preClickUrl MUST be ignored
    stepEnv.emitTabUpdated(
      7,
      { status: "complete", url: "https://www.district.in/movies/dune-MV207332" },
      { id: 7, url: "https://www.district.in/movies/dune-MV207332" }
    );
    await new Promise((r) => globalThis.setTimeout(r, 15));
    assert.equal(seatMessages.length, 0);

    // URL change + complete resolves and triggers RUN_SEAT_STEP
    stepEnv.emitTabUpdated(
      7,
      { url: "https://www.district.in/seat-layout/999" },
      { id: 7, url: "https://www.district.in/seat-layout/999" }
    );
    stepEnv.emitTabUpdated(
      7,
      { status: "complete", url: "https://www.district.in/seat-layout/999" },
      { id: 7, url: "https://www.district.in/seat-layout/999" }
    );
    await new Promise((r) => globalThis.setTimeout(r, 20));
    assert.equal(seatMessages.length, 1);
    stepCtrl.shutdown();
  });

  it("uses authenticated fetch() SSE streaming with Bearer auth when ntfyToken is set, parses split chunks, redacts token errors, and aborts on shutdown", async () => {
    const fixedNow = 1797300000000;
    const token = "tk_superSecretNtfyToken_99";
    const cfg = {
      ntfyTopic: "priv-topic",
      ntfyServer: "https://ntfy.private.example",
      ntfyToken: token,
      remoteControlEnabled: true,
      authKey: TEST_MASTER_KEY
    };
    const env = createMockEnvironment({ watcherConfig: cfg });
    const encoder = new TextEncoder();
    const sseRequests = [];
    const publishRequests = [];
    let activeAbortSignal = null;
    let streamController = null;
    let failNextSseWith401 = false;

    const customFetch = async (url, opts) => {
      if (opts && opts.method === "POST") {
        publishRequests.push({ url, opts });
        if (url.includes("fail-auth")) {
          throw new Error(`Failed Authorization: Bearer ${token} token=${token}`);
        }
        return { ok: true, status: 200 };
      }
      sseRequests.push({ url, opts });
      activeAbortSignal = opts && opts.signal;
      if (failNextSseWith401) {
        return { ok: false, status: 401 };
      }
      const stream = {
        getReader() {
          const queue = [];
          let waiter = null;
          let closed = false;
          streamController = {
            pushText(chunk) {
              const bytes = encoder.encode(chunk);
              if (waiter) {
                const resolve = waiter;
                waiter = null;
                resolve({ value: bytes, done: false });
              } else {
                queue.push(bytes);
              }
            },
            close() {
              closed = true;
              if (waiter) {
                const resolve = waiter;
                waiter = null;
                resolve({ value: undefined, done: true });
              }
            }
          };
          return {
            read() {
              if (queue.length > 0) {
                return Promise.resolve({ value: queue.shift(), done: false });
              }
              if (closed) {
                return Promise.resolve({ value: undefined, done: true });
              }
              return new Promise((resolve) => {
                waiter = resolve;
                if (activeAbortSignal) {
                  activeAbortSignal.addEventListener("abort", () => {
                    const err = new Error("Aborted");
                    err.name = "AbortError";
                    resolve({ value: undefined, done: true });
                  }, { once: true });
                }
              });
            },
            cancel() {
              closed = true;
              return Promise.resolve();
            },
            releaseLock() {}
          };
        }
      };
      return { ok: true, status: 200, body: stream };
    };

    const controller = createWatcherController({
      browser: env.fakeBrowser,
      EventSource: env.FakeEventSource,
      fetch: customFetch,
      setTimeout: env.fakeSetTimeout,
      clearTimeout: env.fakeClearTimeout,
      now: () => fixedNow
    });

    await controller.init();
    await new Promise((r) => globalThis.setTimeout(r, 15));

    // EventSource must NOT be used when ntfyToken is configured
    assert.equal(env.eventSources.length, 0);
    assert.equal(sseRequests.length, 1);
    assert.equal(sseRequests[0].url, "https://ntfy.private.example/priv-topic-cmd/sse?since=30s");
    assert.equal(sseRequests[0].url.includes(token), false);
    assert.equal(sseRequests[0].opts.headers.Accept, "text/event-stream");
    assert.equal(sseRequests[0].opts.headers.Authorization, `Bearer ${token}`);
    assert.ok(activeAbortSignal);
    assert.equal(controller.remoteState.status, "LISTENING");

    controller.runtimeState.status = "WATCHING";
    const stopEnvelope = await cryptoAuth.signEnvelope(
      { cmd: "STOP", source: "android" },
      TEST_MASTER_KEY,
      { nowMs: fixedNow, topic: "priv-topic-cmd", channel: "remote-cmd" }
    );
    const sseMsgJson = JSON.stringify({ id: "evt-99", event: "message", message: stopEnvelope });

    // Split CRLF across chunk boundaries + keepalive + named open event
    streamController.pushText(": keepalive\r\nevent: open\r\ndata: {\"event\":\"open\"}\r");
    streamController.pushText("\n\r\nid: evt-99\r\ndata: " + sseMsgJson.slice(0, 40));
    streamController.pushText(sseMsgJson.slice(40) + "\r\n\r");
    streamController.pushText("\n");
    await new Promise((r) => globalThis.setTimeout(r, 20));
    await controller.flushPendingAlerts();

    assert.equal(controller.runtimeState.status, "IDLE");
    assert.equal(controller.remoteState.lastCommand, "STOP");

    // sendNtfy sends Authorization: Bearer <token> and never embeds token in URL
    const testAlarmRes = await controller.handleRuntimeMessage({
      type: "TEST_ALARM",
      config: cfg
    });
    assert.equal(testAlarmRes.ok, true);
    assert.equal(publishRequests.length, 1);
    assert.equal(publishRequests[0].url, "https://ntfy.private.example/priv-topic");
    assert.equal(publishRequests[0].url.includes(token), false);
    assert.equal(publishRequests[0].opts.headers.Authorization, `Bearer ${token}`);

    // Redaction when sendNtfy fails with a Bearer/token error message
    const plainErrRes = await controller.handleRuntimeMessage({
      type: "TEST_ALARM",
      config: Object.assign({}, cfg, { authKey: "", remotePin: "", ntfyTopic: "fail-auth" })
    });
    assert.equal(plainErrRes.ok, false);
    assert.equal(plainErrRes.error.includes(token), false);
    assert.match(plainErrRes.error, /Authorization: Bearer <REDACTED>/);

    // HTTP 401 on reconnect triggers RECONNECTING and passes ?since=evt-99 without token in URL
    failNextSseWith401 = true;
    streamController.close();
    await new Promise((r) => globalThis.setTimeout(r, 20));
    assert.equal(controller.remoteState.status, "RECONNECTING");
    const reconnectTimer = Array.from(env.scheduledTimers.values())[0];
    env.scheduledTimers.clear();
    reconnectTimer.fn();
    await new Promise((r) => globalThis.setTimeout(r, 20));
    assert.equal(sseRequests.length, 2);
    assert.equal(sseRequests[1].url, "https://ntfy.private.example/priv-topic-cmd/sse?since=evt-99");
    assert.equal(sseRequests[1].url.includes(token), false);
    assert.equal(controller.remoteState.status, "RECONNECTING");
    assert.equal(String(controller.remoteState.lastError || "").includes(token), false);

    // Next reconnect succeeds, switching to blank ntfyToken aborts fetch SSE & falls back to EventSource
    failNextSseWith401 = false;
    const reconnectTimer2 = Array.from(env.scheduledTimers.values())[0];
    env.scheduledTimers.clear();
    reconnectTimer2.fn();
    await new Promise((r) => globalThis.setTimeout(r, 20));
    assert.equal(sseRequests.length, 3);
    const liveSignal = activeAbortSignal;
    assert.equal(liveSignal.aborted, false);
    await controller.handleRuntimeMessage({
      type: "CONFIG_UPDATED",
      config: Object.assign({}, cfg, { ntfyToken: "" })
    });
    assert.equal(liveSignal.aborted, true);
    assert.equal(env.eventSources.length, 1);

    // Fresh fetch SSE stream is also aborted immediately on shutdown()
    await controller.handleRuntimeMessage({
      type: "CONFIG_UPDATED",
      config: cfg
    });
    assert.equal(sseRequests.length, 4);
    const shutdownSignal = activeAbortSignal;
    assert.equal(shutdownSignal.aborted, false);
    controller.shutdown();
    assert.equal(shutdownSignal.aborted, true);
  });

  it("aborts stalled fetch() SSE reader.read() on idle timeout, transitions to RECONNECTING, and reconnects with ?since=", async () => {
    const fixedNow = 1797300000000;
    const token = "tk_idleTestToken_42";
    const cfg = {
      ntfyTopic: "idle-topic",
      ntfyServer: "https://ntfy.private.example",
      ntfyToken: token,
      remoteControlEnabled: true,
      authKey: TEST_MASTER_KEY
    };
    const env = createMockEnvironment({ watcherConfig: cfg });
    const encoder = new TextEncoder();
    const sseRequests = [];
    const signals = [];
    let cancelCalls = 0;
    let attempt = 0;

    const customFetch = async (url, opts) => {
      attempt += 1;
      sseRequests.push(url);
      signals.push(opts && opts.signal);

      if (attempt === 1) {
        const chunks = [
          ": keepalive\r\n\r\n",
          "id: evt-idle-1\r\ndata: {\"event\":\"keepalive\"}\r\n\r\n"
        ];
        let idx = 0;
        return {
          ok: true,
          status: 200,
          body: {
            getReader() {
              return {
                read() {
                  if (idx < chunks.length) {
                    const chunk = chunks[idx++];
                    // Emit chunks spaced inside idle timeout (2 * 28ms = 56ms > 50ms) to verify timer resets on each chunk
                    return new Promise((resolve) => {
                      globalThis.setTimeout(() => {
                        resolve({ value: encoder.encode(chunk), done: false });
                      }, 28);
                    });
                  }
                  // Stall indefinitely (simulate silent mobile-hotspot TCP drop that ignores abort)
                  return new Promise(() => {});
                },
                cancel() {
                  cancelCalls += 1;
                  return Promise.resolve();
                },
                releaseLock() {}
              };
            }
          }
        };
      }

      return {
        ok: true,
        status: 200,
        body: {
          getReader() {
            return {
              read() {
                return new Promise(() => {});
              },
              cancel() { return Promise.resolve(); },
              releaseLock() {}
            };
          }
        }
      };
    };

    const reconnectTimers = [];
    const controller = createWatcherController({
      browser: env.fakeBrowser,
      EventSource: env.FakeEventSource,
      fetch: customFetch,
      fetchSseIdleTimeoutMs: 50,
      setTimeout: (fn, delayMs) => {
        if (delayMs >= 1000) {
          const id = { kind: "reconnect", fn, delayMs };
          reconnectTimers.push(id);
          return id;
        }
        return globalThis.setTimeout(fn, delayMs);
      },
      clearTimeout: (id) => {
        if (id && id.kind === "reconnect") return;
        globalThis.clearTimeout(id);
      },
      now: () => fixedNow
    });

    await controller.init();
    // Wait long enough for two 28ms chunks (56ms total > 50ms timeout, proves reset!) plus 50ms idle stall
    await new Promise((r) => globalThis.setTimeout(r, 180));

    assert.equal(sseRequests.length, 1);
    assert.equal(sseRequests[0], "https://ntfy.private.example/idle-topic-cmd/sse?since=30s");
    assert.equal(signals[0].aborted, true);
    assert.equal(cancelCalls, 1);
    assert.equal(controller.remoteState.status, "RECONNECTING");
    assert.match(String(controller.remoteState.lastError || ""), /idle timeout/i);
    assert.equal(reconnectTimers.length, 1);

    // Fire scheduled reconnect and verify ?since=evt-idle-1 is sent
    reconnectTimers[0].fn();
    await new Promise((r) => globalThis.setTimeout(r, 15));
    assert.equal(sseRequests.length, 2);
    assert.equal(sseRequests[1], "https://ntfy.private.example/idle-topic-cmd/sse?since=evt-idle-1");
    assert.equal(controller.remoteState.status, "LISTENING");

    controller.shutdown();
    assert.equal(signals[1].aborted, true);
  });

  it("syncs credentials via Native Messaging on init/rotation/start, deduplicates unchanged creds, handles NOT_REGISTERED, skips invalid configs, and redacts errors", async () => {
    const fixedNow = 1797300000000;
    const customToken = "customBearerVal_98765";
    const nativeCalls = [];
    let nativeHandler = async (host, msg) => ({
      ok: true,
      fingerprint: `••••${msg.key.slice(-4)}`,
      synced_at_ms: fixedNow
    });

    const baseCfg = {
      ntfyTopic: "sync-topic",
      ntfyServer: "https://ntfy.private.example",
      ntfyToken: customToken,
      remoteControlEnabled: false,
      authKey: TEST_MASTER_KEY
    };
    const env = createMockEnvironment(
      { watcherConfig: baseCfg },
      {
        sendNativeMessage: async (host, msg) => {
          nativeCalls.push({ host, msg });
          return nativeHandler(host, msg);
        }
      }
    );

    const controller = createWatcherController({
      browser: env.fakeBrowser,
      EventSource: env.FakeEventSource,
      fetch: env.fakeFetch,
      setTimeout: env.fakeSetTimeout,
      clearTimeout: env.fakeClearTimeout,
      now: () => fixedNow
    });

    // 1. init() sends exact §3 SYNC_CREDENTIALS payload with ntfy_token
    await controller.init();
    assert.equal(controller.NATIVE_HOST_NAME, "com.ticketreservation.keysync");
    assert.equal(nativeCalls.length, 1);
    assert.equal(nativeCalls[0].host, "com.ticketreservation.keysync");
    assert.deepEqual(nativeCalls[0].msg, {
      action: "SYNC_CREDENTIALS",
      v: 2,
      topic: "sync-topic",
      key: TEST_MASTER_KEY,
      server: "https://ntfy.private.example",
      ntfy_token: customToken
    });
    assert.equal(controller.nativeSyncState.status, "SYNCED");
    assert.equal(env.storageData.nativeSyncState.status, "SYNCED");
    assert.equal(env.storageData.nativeSyncState.fingerprint, `••••${TEST_MASTER_KEY.slice(-4)}`);
    assert.equal(env.storageData.nativeSyncState.lastSyncedAt, fixedNow);
    assert.equal(env.storageData.nativeSyncState.lastError, null);

    // 2. Repeated saves/CONFIG_UPDATED with unchanged credentials are deduplicated via SHA-256
    const dupRes = await controller.syncCredentialsToNativeHost(
      Object.assign({}, baseCfg, { movieNames: "Changed Title" })
    );
    assert.equal(dupRes.ok, true);
    assert.equal(dupRes.deduplicated, true);
    await controller.handleRuntimeMessage({
      type: "CONFIG_UPDATED",
      config: Object.assign({}, baseCfg, { seatCount: 3 })
    });
    assert.equal(nativeCalls.length, 1);

    // 3. Key rotation via CONFIG_UPDATED sends new key; clearing ntfyToken omits ntfy_token
    const rotatedCfg = Object.assign({}, baseCfg, { authKey: OTHER_MASTER_KEY, ntfyToken: "" });
    await controller.handleRuntimeMessage({ type: "CONFIG_UPDATED", config: rotatedCfg });
    assert.equal(nativeCalls.length, 2);
    assert.deepEqual(nativeCalls[1].msg, {
      action: "SYNC_CREDENTIALS",
      v: 2,
      topic: "sync-topic",
      key: OTHER_MASTER_KEY,
      server: "https://ntfy.private.example"
    });
    assert.equal(Object.prototype.hasOwnProperty.call(nativeCalls[1].msg, "ntfy_token"), false);

    // 4. Debounced storage.onChanged collapses rapid edits into a single 300ms timer with latest topic
    await env.fakeBrowser.storage.local.set({
      watcherConfig: Object.assign({}, rotatedCfg, { ntfyTopic: "topic-one" })
    });
    await env.fakeBrowser.storage.local.set({
      watcherConfig: Object.assign({}, rotatedCfg, { ntfyTopic: "topic-two" })
    });
    assert.equal(nativeCalls.length, 2);
    const debounceTimers = Array.from(env.scheduledTimers.values()).filter((t) => t.delayMs === 300);
    assert.equal(debounceTimers.length, 1);
    env.scheduledTimers.clear();
    debounceTimers[0].fn();
    await controller.flushPendingAlerts();
    assert.equal(nativeCalls.length, 3);
    assert.equal(nativeCalls[2].msg.topic, "topic-two");

    // 5. Missing host sets NOT_REGISTERED cleanly without crashing or alerting
    nativeHandler = async () => {
      throw new Error("No such native application com.ticketreservation.keysync");
    };
    const missingRes = await controller.syncCredentialsToNativeHost(
      Object.assign({}, rotatedCfg, { ntfyTopic: "topic-missing" })
    );
    assert.equal(missingRes.ok, false);
    assert.equal(missingRes.status, "NOT_REGISTERED");
    assert.equal(controller.nativeSyncState.status, "NOT_REGISTERED");
    assert.equal(env.storageData.nativeSyncState.status, "NOT_REGISTERED");
    assert.equal(env.notifications.length, 0);

    // 6. START_WATCHER retries sync and recovers to SYNCED once host is registered
    nativeHandler = async (_host, msg) => ({
      ok: true,
      fingerprint: msg.key, // Intentionally echo raw key to verify client-side safety guard
      synced_at_ms: fixedNow + 5000
    });
    const startRes = await controller.startWatcher(
      Object.assign({}, rotatedCfg, { ntfyTopic: "topic-missing" })
    );
    assert.equal(startRes.ok, true);
    await controller.flushPendingAlerts();
    assert.equal(controller.nativeSyncState.status, "SYNCED");
    assert.equal(controller.nativeSyncState.fingerprint, `••••${OTHER_MASTER_KEY.slice(-4)}`);
    assert.equal(controller.nativeSyncState.fingerprint.includes(OTHER_MASTER_KEY), false);

    // 7. Skips invalid configs (non-dtk_ key, empty topic, non-https server) and transitions state OFF
    const legacyRes = await controller.syncCredentialsToNativeHost(
      Object.assign({}, baseCfg, { authKey: "123456", remotePin: "123456" })
    );
    assert.equal(legacyRes.skipped, true);
    assert.equal(controller.nativeSyncState.status, "OFF");
    const emptyTopicRes = await controller.syncCredentialsToNativeHost(
      Object.assign({}, baseCfg, { ntfyTopic: "   " })
    );
    assert.equal(emptyTopicRes.skipped, true);
    const httpRes = await controller.syncCredentialsToNativeHost(
      Object.assign({}, baseCfg, { ntfyServer: "http://ntfy.private.example" })
    );
    assert.equal(httpRes.skipped, true);

    // 8. Redacts raw key, Authorization Bearer, tk_, and custom ntfyToken on host errors & rejections
    const callsBeforeErr = nativeCalls.length;
    nativeHandler = async () => ({
      ok: false,
      error: `Auth failed key=${TEST_MASTER_KEY} Authorization: Bearer hdrSecret tk_rawTok_11 token=${customToken}`
    });
    const errResp = await controller.syncCredentialsToNativeHost(baseCfg);
    assert.equal(nativeCalls.length, callsBeforeErr + 1);
    assert.equal(errResp.ok, false);
    assert.equal(controller.nativeSyncState.status, "ERROR");
    for (const secret of [TEST_MASTER_KEY, "hdrSecret", "tk_rawTok_11", customToken]) {
      assert.equal(errResp.error.includes(secret), false);
      assert.equal(controller.nativeSyncState.lastError.includes(secret), false);
    }

    nativeHandler = async () => {
      throw new Error(`IPC boom ${OTHER_MASTER_KEY} ${customToken}`);
    };
    const rejResp = await controller.syncCredentialsToNativeHost(
      Object.assign({}, baseCfg, { authKey: OTHER_MASTER_KEY })
    );
    assert.equal(rejResp.ok, false);
    assert.equal(rejResp.error.includes(OTHER_MASTER_KEY), false);
    assert.equal(rejResp.error.includes(customToken), false);

    // 9. Concurrent identical calls share one in-flight sendNativeMessage
    let releaseDeferred;
    nativeHandler = () => new Promise((resolve) => {
      releaseDeferred = () => resolve({ ok: true, fingerprint: `••••${TEST_MASTER_KEY.slice(-4)}`, synced_at_ms: fixedNow + 9000 });
    });
    const countBeforeConcurrent = nativeCalls.length;
    const p1 = controller.syncCredentialsToNativeHost(Object.assign({}, baseCfg, { ntfyTopic: "topic-concurrent" }));
    const p2 = controller.syncCredentialsToNativeHost(Object.assign({}, baseCfg, { ntfyTopic: "topic-concurrent" }));
    await new Promise((r) => globalThis.setTimeout(r, 10));
    assert.equal(nativeCalls.length, countBeforeConcurrent + 1);
    releaseDeferred();
    const [r1, r2] = await Promise.all([p1, p2]);
    assert.equal(r1.ok, true);
    assert.equal(r2.ok, true);

    // 10. Skips cleanly when sendNativeMessage API is unavailable
    const noNativeEnv = createMockEnvironment({ watcherConfig: baseCfg });
    const noNativeCtrl = createWatcherController({
      browser: noNativeEnv.fakeBrowser,
      EventSource: noNativeEnv.FakeEventSource,
      fetch: noNativeEnv.fakeFetch,
      setTimeout: noNativeEnv.fakeSetTimeout,
      clearTimeout: noNativeEnv.fakeClearTimeout
    });
    await noNativeCtrl.init();
    const skipApiRes = await noNativeCtrl.syncCredentialsToNativeHost(baseCfg);
    assert.equal(skipApiRes.skipped, true);
    assert.equal(noNativeCtrl.nativeSyncState.status, "OFF");
    noNativeCtrl.shutdown();

    // 11. shutdown() cancels pending native sync debounce timer and ignores late response
    let releaseLate;
    nativeHandler = () => new Promise((resolve) => {
      releaseLate = () => resolve({ ok: true, fingerprint: "••••late", synced_at_ms: fixedNow + 99999 });
    });
    const latePromise = controller.syncCredentialsToNativeHost(Object.assign({}, baseCfg, { ntfyTopic: "topic-late" }));
    await new Promise((r) => globalThis.setTimeout(r, 10));
    await env.fakeBrowser.storage.local.set({
      watcherConfig: Object.assign({}, baseCfg, { ntfyTopic: "topic-cancelled" })
    });
    controller.shutdown();
    releaseLate();
    const lateRes = await latePromise;
    assert.equal(lateRes.stale, true);
    assert.equal(controller.nativeSyncState.fingerprint, `••••${TEST_MASTER_KEY.slice(-4)}`);
  });

  it("marks fresh auto-generated keys, skips native sync for them, and syncs unmarked legacy keys", async () => {
    const theatres = require("../lib/theatres");
    const freshCfg = theatres.normalizeConfig({ ntfyTopic: "fresh-topic" });
    assert.equal(freshCfg.authKeyAutoGenerated, true);

    const unmarkedCfg = theatres.normalizeConfig({
      ntfyTopic: "existing-topic",
      authKey: TEST_MASTER_KEY
    });
    assert.equal(unmarkedCfg.authKeyAutoGenerated, false);

    // Fresh install: init() must send nothing to native host
    const freshEnv = createMockEnvironment({});
    const freshNativeCalls = [];
    freshEnv.fakeBrowser.runtime.sendNativeMessage = async (host, payload) => {
      freshNativeCalls.push({ host, payload });
      return { ok: true, fingerprint: "••••0000", synced_at_ms: 1700000000000 };
    };
    const freshCtrl = createWatcherController({
      browser: freshEnv.fakeBrowser,
      EventSource: freshEnv.FakeEventSource,
      fetch: freshEnv.fakeFetch,
      setTimeout: freshEnv.fakeSetTimeout,
      clearTimeout: freshEnv.fakeClearTimeout
    });
    await freshCtrl.init();
    assert.equal(freshNativeCalls.length, 0);
    const skipAuto = await freshCtrl.syncCredentialsToNativeHost(freshCfg);
    assert.equal(skipAuto.skipped, true);
    assert.equal(freshNativeCalls.length, 0);
    freshCtrl.shutdown();

    // Existing stored key without mark: must still sync
    const legacyEnv = createMockEnvironment({
      watcherConfig: {
        ntfyTopic: "existing-topic",
        ntfyServer: "https://ntfy.sh",
        authKey: TEST_MASTER_KEY,
        remoteControlEnabled: false
      }
    });
    const legacyNativeCalls = [];
    legacyEnv.fakeBrowser.runtime.sendNativeMessage = async (host, payload) => {
      legacyNativeCalls.push({ host, payload });
      return { ok: true, fingerprint: `••••${TEST_MASTER_KEY.slice(-4)}`, synced_at_ms: 1700000000000 };
    };
    const legacyCtrl = createWatcherController({
      browser: legacyEnv.fakeBrowser,
      EventSource: legacyEnv.FakeEventSource,
      fetch: legacyEnv.fakeFetch,
      setTimeout: legacyEnv.fakeSetTimeout,
      clearTimeout: legacyEnv.fakeClearTimeout
    });
    await legacyCtrl.init();
    assert.equal(legacyNativeCalls.length, 1);
    assert.equal(legacyNativeCalls[0].payload.key, TEST_MASTER_KEY);
    legacyCtrl.shutdown();
  });

  it("clears pendingShowMeta after NO_ACCEPTABLE_SEATS, NOT_OPEN_YET, and TRANSIENT_ERROR so Chennai+Vellore both poll", async () => {
    const dualCfg = {
      ntfyTopic: "dual-city-topic",
      ntfyServer: "https://ntfy.sh",
      remoteControlEnabled: false,
      region: "Chennai + Vellore",
      selectedTheatreIds: [],
      authKey: TEST_MASTER_KEY
    };
    const env = createMockEnvironment({ watcherConfig: dualCfg });
    const controller = createWatcherController({
      browser: env.fakeBrowser,
      EventSource: env.FakeEventSource,
      fetch: env.fakeFetch,
      setTimeout: env.fakeSetTimeout,
      clearTimeout: env.fakeClearTimeout
    });

    await controller.init();

    // Direct handleContentResult checks for all three terminal statuses
    for (const res of [
      { status: "NO_ACCEPTABLE_SEATS", detail: "no seats" },
      { status: "NOT_OPEN_YET", detail: "not open" },
      { status: "TRANSIENT_ERROR", reason: "429" }
    ]) {
      controller.runtimeState.pendingShowMeta = { showtime: "1:05 PM" };
      const out = await controller.handleContentResult(res, dualCfg, 1, 0, "chennai", 0);
      assert.equal(out.done, false);
      assert.equal(controller.runtimeState.pendingShowMeta, null);
    }

    // Both cities polled after Chennai returns NO_ACCEPTABLE_SEATS
    const polledCities = [];
    env.fakeBrowser.tabs.sendMessage = async (_tabId, msg) => {
      if (msg && msg.type === "RUN_POLL_STEP") {
        polledCities.push(msg.citySlug);
        if (msg.citySlug === "chennai") {
          controller.runtimeState.pendingShowMeta = { showtime: "1:05 PM" };
          return { status: "NO_ACCEPTABLE_SEATS", detail: "no seats in chennai" };
        }
        return { status: "NOT_OPEN_YET", detail: "vellore checked" };
      }
      return { ok: true };
    };
    await controller.startWatcher(dualCfg);
    for (let i = 0; i < 40 && polledCities.length < 2; i++) {
      await new Promise((r) => globalThis.setTimeout(r, 20));
    }
    assert.ok(polledCities.includes("chennai"));
    assert.ok(polledCities.includes("vellore"));
    assert.equal(controller.runtimeState.pendingShowMeta, null);

    controller.shutdown();
  });
});

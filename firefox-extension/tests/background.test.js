const { describe, it } = require("node:test");
const assert = require("node:assert/strict");

const { createWatcherController } = require("../background.js");
const cryptoAuth = require("../lib/crypto_auth.js");

const TEST_MASTER_KEY = "dtk_0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef";
const OTHER_MASTER_KEY = "dtk_" + "ff".repeat(32);

function createMockEnvironment(initialStorage = {}) {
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
      }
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
});

const { describe, it } = require("node:test");
const assert = require("node:assert/strict");

const { createWatcherController } = require("../background.js");

function createMockEnvironment(initialStorage = {}) {
  const storageData = Object.assign({}, initialStorage);
  const storageListeners = [];
  const messageListeners = [];
  const createdTabs = [];
  const notifications = [];
  const fetchCalls = [];
  const eventSources = [];
  const scheduledTimers = new Map();
  let nextTimerId = 1;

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
        return { id, url: patch.url || "https://www.district.in/movies/test", status: "complete" };
      },
      async create(opts) {
        const tab = { id: 10 + createdTabs.length, url: opts.url, status: "complete" };
        createdTabs.push(tab);
        return tab;
      },
      async sendMessage() {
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
      onUpdated: { addListener() {}, removeListener() {} },
      onRemoved: { addListener() {}, removeListener() {} }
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
    eventSources,
    scheduledTimers,
    notifications,
    fakeBrowser,
    FakeEventSource,
    fakeFetch,
    fakeSetTimeout,
    fakeClearTimeout
  };
}

describe("background remote control SSE, pattern recording & Pattern Watch", () => {
  it("generates PIN on init, connects EventSource to <topic>-cmd/sse, and rejects wrong/missing PIN", async () => {
    const env = createMockEnvironment({
      watcherConfig: {
        ntfyTopic: "my-dune-topic",
        ntfyServer: "https://ntfy.sh",
        remoteControlEnabled: true,
        remotePin: "482910"
      }
    });

    const controller = createWatcherController({
      browser: env.fakeBrowser,
      EventSource: env.FakeEventSource,
      fetch: env.fakeFetch,
      setTimeout: env.fakeSetTimeout,
      clearTimeout: env.fakeClearTimeout
    });

    await controller.init();
    assert.equal(env.eventSources.length, 1);
    assert.equal(env.eventSources[0].url, "https://ntfy.sh/my-dune-topic-cmd/sse");

    env.eventSources[0].emitOpen();
    assert.equal(env.storageData.remoteState.status, "LISTENING");

    controller.runtimeState.status = "WATCHING";
    controller.runtimeState.holdDeadlineAt = Date.now() + 300000;

    const wrongPinRes = await controller.handleRemoteSseMessage(
      JSON.stringify({
        id: "e1",
        event: "message",
        message: JSON.stringify({ cmd: "STOP", pin: "000000", source: "android" })
      })
    );
    assert.equal(wrongPinRes.ok, false);
    assert.equal(controller.runtimeState.status, "WATCHING");

    const missingPinRes = await controller.handleRemoteSseMessage(
      JSON.stringify({
        id: "e2",
        event: "message",
        message: JSON.stringify({ cmd: "STOP", source: "android" })
      })
    );
    assert.equal(missingPinRes.ok, false);
    assert.equal(controller.runtimeState.status, "WATCHING");
    controller.shutdown();
  });

  it("handles PAUSE, RESUME, STATUS, STOP and SSE reconnect backoff", async () => {
    const env = createMockEnvironment({
      watcherConfig: {
        ntfyTopic: "my-dune-topic",
        ntfyServer: "https://ntfy.sh",
        remoteControlEnabled: true,
        remotePin: "654321",
        patternWatchEnabled: true
      }
    });

    const controller = createWatcherController({
      browser: env.fakeBrowser,
      EventSource: env.FakeEventSource,
      fetch: env.fakeFetch,
      setTimeout: env.fakeSetTimeout,
      clearTimeout: env.fakeClearTimeout
    });

    await controller.init();
    const es = env.eventSources[0];
    es.emitOpen();

    // Start watcher (runs poll 1 -> records patternHistory & schedules 300-420s Pattern Watch sleep)
    await controller.startWatcher(env.storageData.watcherConfig);
    await new Promise((resolve) => globalThis.setTimeout(resolve, 15));
    assert.equal(controller.runtimeState.status, "WATCHING");
    assert.equal(env.storageData.patternHistory.length, 1);
    assert.deepEqual(env.storageData.patternHistory[0].open_dates, ["20 Sun"]);

    const pollTimers = Array.from(env.scheduledTimers.values());
    assert.ok(pollTimers.length >= 1);
    assert.ok(pollTimers[0].delayMs >= 300000 && pollTimers[0].delayMs <= 448000);

    // PAUSE stops poll timer while keeping EventSource alive
    const pauseRes = await controller.handleRemoteSseMessage(
      JSON.stringify({
        id: "cmd1",
        event: "message",
        message: JSON.stringify({ cmd: "PAUSE", pin: "654321", source: "android" })
      })
    );
    assert.equal(pauseRes.ok, true);
    assert.equal(controller.runtimeState.status, "PAUSED");
    assert.equal(env.scheduledTimers.size, 0);
    assert.equal(es.closed, false);

    // STATUS posts summary back to main ntfyTopic
    const statusRes = await controller.handleRemoteSseMessage(
      JSON.stringify({
        id: "cmd2",
        event: "message",
        message: JSON.stringify({ cmd: "STATUS", pin: "654321", source: "android" })
      })
    );
    assert.equal(statusRes.ok, true);
    assert.equal(env.fetchCalls.length, 1);
    assert.equal(env.fetchCalls[0].url, "https://ntfy.sh/my-dune-topic");
    assert.match(env.fetchCalls[0].opts.body, /State: PAUSED/);
    assert.match(env.fetchCalls[0].opts.body, /Open Dates: 20 Sun/);

    // RESUME restarts polling
    const resumeRes = await controller.handleRemoteSseMessage(
      JSON.stringify({
        id: "cmd3",
        event: "message",
        message: JSON.stringify({ cmd: "RESUME", pin: "654321", source: "android" })
      })
    );
    assert.equal(resumeRes.ok, true);
    await new Promise((resolve) => globalThis.setTimeout(resolve, 15));
    assert.equal(controller.runtimeState.status, "WATCHING");

    // STOP cleans up watcher & hold monitor
    controller.runtimeState.holdDeadlineAt = Date.now() + 180000;
    const stopRes = await controller.handleRemoteSseMessage(
      JSON.stringify({
        id: "cmd4",
        event: "message",
        message: JSON.stringify({ cmd: "STOP", pin: "654321", source: "android" })
      })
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
});

"use strict";

const { describe, it } = require("node:test");
const assert = require("node:assert/strict");
const EventEmitter = require("node:events");
const fs = require("node:fs");
const http = require("node:http");
const os = require("node:os");
const path = require("node:path");

const {
  BRIDGE_HOST,
  DEFAULT_PORT,
  DEFAULT_SEND_TIMEOUT_MS,
  MAX_SEND_CONCURRENCY,
  normalizePhoneToJid,
  parseRecipients,
  isTokenValid,
  isOriginAllowed,
  resolveOrCreateBridgeToken,
  createBridgeApp
} = require("../server.js");

describe("whatsapp-bridge helpers", () => {
  it("normalizes phone numbers to @s.whatsapp.net JIDs and rejects invalid values", () => {
    assert.equal(normalizePhoneToJid("+91 98765 43210"), "919876543210@s.whatsapp.net");
    assert.equal(normalizePhoneToJid("+1 (415) 555-2671"), "14155552671@s.whatsapp.net");
    assert.equal(normalizePhoneToJid("919876543210"), "919876543210@s.whatsapp.net");
    assert.equal(normalizePhoneToJid("919876543210@S.WHATSAPP.NET"), "919876543210@s.whatsapp.net");

    assert.equal(normalizePhoneToJid(""), null);
    assert.equal(normalizePhoneToJid("   "), null);
    assert.equal(normalizePhoneToJid("12345"), null);
    assert.equal(normalizePhoneToJid("abc"), null);
    assert.equal(normalizePhoneToJid("+91-98765-abcde"), null);
  });

  it("parses and deduplicates recipient lists across string and array inputs", () => {
    const parsedArr = parseRecipients(["+91 98765 43210", "919876543210", "+91-91234-56789", "bad-phone"]);
    assert.deepEqual(parsedArr.jids, [
      { recipient: "+91 98765 43210", jid: "919876543210@s.whatsapp.net" },
      { recipient: "+91-91234-56789", jid: "919123456789@s.whatsapp.net" }
    ]);
    assert.deepEqual(parsedArr.invalid, ["bad-phone"]);

    const parsedStr = parseRecipients("+919876543210,\n+91 91234 56789");
    assert.equal(parsedStr.jids.length, 2);
    assert.equal(parsedStr.invalid.length, 0);
  });

  it("generates, persists, and validates 32-byte hex bridge tokens", () => {
    const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), "wa-bridge-tok-"));
    try {
      const tokenPath = path.join(tmpDir, "bridge_token.txt");
      const first = resolveOrCreateBridgeToken({ envToken: "", tokenFilePath: tokenPath });
      assert.equal(first.source, "generated");
      assert.equal(first.isNewlyGenerated, true);
      assert.match(first.token, /^[0-9a-f]{64}$/);
      assert.equal(fs.readFileSync(tokenPath, "utf8").trim(), first.token);

      const second = resolveOrCreateBridgeToken({ envToken: "", tokenFilePath: tokenPath });
      assert.equal(second.source, "file");
      assert.equal(second.isNewlyGenerated, false);
      assert.equal(second.token, first.token);

      const fromEnv = resolveOrCreateBridgeToken({ envToken: "  custom-env-token  ", tokenFilePath: tokenPath });
      assert.equal(fromEnv.source, "env");
      assert.equal(fromEnv.token, "custom-env-token");

      assert.equal(isTokenValid(first.token, first.token), true);
      assert.equal(isTokenValid("wrong", first.token), false);
      assert.equal(isTokenValid("", first.token), false);
    } finally {
      fs.rmSync(tmpDir, { recursive: true, force: true });
    }
  });
});

describe("whatsapp-bridge HTTP server and Baileys lifecycle", () => {
  it("binds strictly to 127.0.0.1, enforces X-Bridge-Token, and sends messages via Baileys socket", async () => {
    assert.equal(BRIDGE_HOST, "127.0.0.1");
    assert.equal(DEFAULT_PORT, 8787);

    const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), "wa-bridge-srv-"));
    const sentPayloads = [];
    const mockSock = {
      async sendMessage(jid, content) {
        sentPayloads.push({ jid, content });
        if (jid.startsWith("910000000000")) {
          throw new Error("Delivery failed");
        }
        return { key: { id: `msg-${sentPayloads.length}` } };
      },
      async end() {}
    };

    const app = createBridgeApp({
      baseDir: tmpDir,
      port: 0,
      socket: mockSock,
      initialConnected: false,
      log() {},
      logError() {}
    });

    try {
      const info = await app.start({ connectSocket: false });
      assert.equal(info.host, "127.0.0.1");
      assert.equal(app.httpServer.address().address, "127.0.0.1");
      assert.match(info.token, /^[0-9a-f]{64}$/);
      const baseUrl = `http://${info.host}:${info.port}`;

      // GET /health reports disconnected state initially
      const healthRes1 = await fetch(`${baseUrl}/health`);
      assert.equal(healthRes1.status, 200);
      assert.deepEqual(await healthRes1.json(), {
        ok: true,
        connected: false,
        connection: "close"
      });

      // Missing or wrong X-Bridge-Token returns 401
      const unauthRes = await fetch(`${baseUrl}/send`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ recipients: ["+919876543210"], message: "hi" })
      });
      assert.equal(unauthRes.status, 401);

      const badTokRes = await fetch(`${baseUrl}/send`, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-Bridge-Token": "wrong-token"
        },
        body: JSON.stringify({ recipients: ["+919876543210"], message: "hi" })
      });
      assert.equal(badTokRes.status, 401);

      // Disconnected socket returns 503 for valid authorized send
      const offlineRes = await fetch(`${baseUrl}/send`, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-Bridge-Token": info.token
        },
        body: JSON.stringify({ recipients: ["+919876543210"], message: "SEAT LOCKED" })
      });
      assert.equal(offlineRes.status, 503);

      // Mark socket connected and test validation + send
      app.setSocketState({ connected: true, connection: "open" });

      const healthRes2 = await fetch(`${baseUrl}/health`);
      assert.deepEqual(await healthRes2.json(), {
        ok: true,
        connected: true,
        connection: "open"
      });

      const emptyMsgRes = await fetch(`${baseUrl}/send`, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-Bridge-Token": info.token
        },
        body: JSON.stringify({ recipients: ["+919876543210"], message: "   " })
      });
      assert.equal(emptyMsgRes.status, 400);

      const sendOkRes = await fetch(`${baseUrl}/send`, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-Bridge-Token": info.token
        },
        body: JSON.stringify({
          recipients: ["+91 98765 43210", "919876543210", "+919123456789"],
          message: "SEAT LOCKED: Dune (H15)"
        })
      });
      assert.equal(sendOkRes.status, 200);
      const okJson = await sendOkRes.json();
      assert.equal(okJson.ok, true);
      assert.equal(okJson.sent.length, 2);
      assert.equal(okJson.failed.length, 0);
      assert.deepEqual(sentPayloads, [
        { jid: "919876543210@s.whatsapp.net", content: { text: "SEAT LOCKED: Dune (H15)" } },
        { jid: "919123456789@s.whatsapp.net", content: { text: "SEAT LOCKED: Dune (H15)" } }
      ]);

      // Partial delivery failure returns 502 with details
      const failRes = await fetch(`${baseUrl}/send`, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-Bridge-Token": info.token
        },
        body: JSON.stringify({
          recipients: ["+910000000000"],
          message: "Test fail"
        })
      });
      assert.equal(failRes.status, 502);
      const failJson = await failRes.json();
      assert.equal(failJson.ok, false);
      assert.equal(failJson.failed.length, 1);
    } finally {
      await app.stop();
      fs.rmSync(tmpDir, { recursive: true, force: true });
    }
  });

  it("prints QR on connection.update, saves creds, and auto-reconnects on stream close except loggedOut", async () => {
    const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), "wa-bridge-baileys-"));
    const socketsCreated = [];
    const printedQrs = [];
    let credsSavedCount = 0;
    const timers = [];

    const mockBaileys = {
      DisconnectReason: { loggedOut: 401, connectionReplaced: 440, restartRequired: 515 },
      async useMultiFileAuthState() {
        return {
          state: { creds: {}, keys: {} },
          async saveCreds() {
            credsSavedCount += 1;
          }
        };
      },
      async fetchLatestBaileysVersion() {
        return { version: [2, 3000, 1], isLatest: true };
      },
      makeWASocket() {
        const sock = {
          ev: new EventEmitter(),
          async sendMessage() {
            return { key: { id: "m1" } };
          },
          async end() {}
        };
        socketsCreated.push(sock);
        return sock;
      }
    };

    const app = createBridgeApp({
      baseDir: tmpDir,
      port: 0,
      loadBaileys: async () => mockBaileys,
      qrPrinter: (qr) => printedQrs.push(qr),
      log() {},
      logError() {},
      setTimeout(fn, delayMs) {
        timers.push({ fn, delayMs });
        return timers.length;
      },
      clearTimeout() {}
    });

    try {
      await app.start({ connectSocket: true });
      assert.equal(socketsCreated.length, 1);

      const sock1 = socketsCreated[0];
      sock1.ev.emit("creds.update");
      assert.equal(credsSavedCount, 1);

      sock1.ev.emit("connection.update", { qr: "MOCK_QR_DATA" });
      assert.deepEqual(printedQrs, ["MOCK_QR_DATA"]);

      sock1.ev.emit("connection.update", { connection: "open" });
      assert.equal(app.getState().connected, true);

      // Stream close (515 restartRequired) schedules reconnect
      sock1.ev.emit("connection.update", {
        connection: "close",
        lastDisconnect: { error: { output: { statusCode: 515 } } }
      });
      assert.equal(app.getState().connected, false);
      assert.equal(timers.length, 1);
      assert.equal(timers[0].delayMs, 500);

      await timers[0].fn();
      assert.equal(socketsCreated.length, 2);

      // loggedOut (401) must NOT schedule reconnect
      const sock2 = socketsCreated[1];
      sock2.ev.emit("connection.update", {
        connection: "close",
        lastDisconnect: { error: { output: { statusCode: 401 } } }
      });
      assert.equal(timers.length, 1);
    } finally {
      await app.stop();
      fs.rmSync(tmpDir, { recursive: true, force: true });
    }
  });

  it("masks newly generated X-Bridge-Token in startup logs, uses targeted ev.off(), and prevents post-stop socket creation", async () => {
    const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), "wa-bridge-sec-"));
    const logs = [];
    const socketsCreated = [];
    let endCalls = 0;

    const mockBaileys = {
      DisconnectReason: { loggedOut: 401, connectionReplaced: 440, restartRequired: 515 },
      async useMultiFileAuthState() {
        return { state: { creds: {}, keys: {} }, async saveCreds() {} };
      },
      makeWASocket() {
        const sock = {
          ev: new EventEmitter(),
          async sendMessage() {
            return { key: { id: "m1" } };
          },
          end() {
            endCalls += 1;
            if (endCalls === 1 && onFirstEnd) {
              onFirstEnd();
              return Promise.reject(new Error("benign close error"));
            }
            return Promise.resolve();
          }
        };
        socketsCreated.push(sock);
        return sock;
      }
    };
    let onFirstEnd = null;

    const app = createBridgeApp({
      baseDir: tmpDir,
      port: 0,
      loadBaileys: async () => mockBaileys,
      log(msg) {
        logs.push(msg);
      },
      logError() {}
    });

    try {
      const info = await app.start({ connectSocket: true });
      const genLog = logs.find((m) => m.includes("Generated X-Bridge-Token"));
      assert.ok(genLog, "Expected generated token startup log");
      assert.equal(genLog.includes(info.token), false, "Full token must not be logged in plaintext");
      assert.ok(genLog.includes(info.token.slice(-4)));
      assert.ok(genLog.includes("bridge_token.txt"));

      const sock1 = socketsCreated[0];
      let thirdPartyHits = 0;
      sock1.ev.on("connection.update", () => {
        thirdPartyHits += 1;
      });
      assert.equal(sock1.ev.listenerCount("connection.update"), 2);

      // Trigger stop() specifically inside cleanupSocket(prevSock, false) microtask yield
      let stopPromise = null;
      onFirstEnd = () => {
        stopPromise = app.stop();
      };
      const reconnectedSock = await app.connectWhatsApp();
      assert.ok(stopPromise, "Expected stop() to run during cleanupSocket");
      await stopPromise;
      assert.equal(reconnectedSock, null);
      assert.equal(socketsCreated.length, 1);
      assert.equal(sock1.ev.listenerCount("connection.update"), 1);
      sock1.ev.emit("connection.update", { connection: "open" });
      assert.equal(thirdPartyHits, 1);
    } finally {
      await app.stop();
      fs.rmSync(tmpDir, { recursive: true, force: true });
    }
  });

  it("falls back cleanly when mock event emitter lacks off() and removeListener()", async () => {
    const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), "wa-bridge-fb-"));
    const removedEvents = [];
    const mockBaileys = {
      DisconnectReason: { loggedOut: 401, connectionReplaced: 440, restartRequired: 515 },
      async useMultiFileAuthState() {
        return { state: { creds: {}, keys: {} }, async saveCreds() {} };
      },
      makeWASocket() {
        return {
          ev: {
            on() {},
            removeAllListeners(name) {
              removedEvents.push(name);
            }
          },
          async sendMessage() {
            return { key: { id: "m1" } };
          },
          async end() {}
        };
      }
    };

    const app = createBridgeApp({
      baseDir: tmpDir,
      port: 0,
      loadBaileys: async () => mockBaileys,
      log() {},
      logError() {}
    });

    try {
      await app.start({ connectSocket: true });
      await app.stop();
      assert.deepEqual(removedEvents, ["creds.update", "connection.update"]);
    } finally {
      fs.rmSync(tmpDir, { recursive: true, force: true });
    }
  });

  it("rejects non-loopback Host headers with 403 and enforces HTTP timeouts", async () => {
    const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), "wa-bridge-host-"));
    const app = createBridgeApp({
      baseDir: tmpDir,
      port: 0,
      socket: { async sendMessage() { return { key: { id: "m1" } }; }, async end() {} },
      initialConnected: true,
      log() {},
      logError() {}
    });

    function rawRequest({ port, method, reqPath, headers = {}, body = null }) {
      return new Promise((resolve, reject) => {
        const req = http.request({
          host: "127.0.0.1",
          port,
          method,
          path: reqPath,
          headers,
          setHost: false
        }, (res) => {
          const chunks = [];
          res.on("data", (chunk) => chunks.push(chunk));
          res.on("end", () => {
            const text = Buffer.concat(chunks).toString("utf8");
            resolve({ status: res.statusCode, json: text ? JSON.parse(text) : null });
          });
        });
        req.on("error", reject);
        if (body !== null) req.write(body);
        req.end();
      });
    }

    try {
      assert.equal(app.httpServer.headersTimeout, 5000);
      assert.equal(app.httpServer.requestTimeout, 10000);

      const info = await app.start({ connectSocket: false });
      for (const badHost of ["evil.com", "127.0.0.1.evil.com", `localhost:${info.port}.evil.com`, "127.0.0.1:8787@evil.com", ""]) {
        const headers = { Host: badHost };
        const healthRes = await rawRequest({ port: info.port, method: "GET", reqPath: "/health", headers });
        assert.equal(healthRes.status, 403, `Expected 403 on /health for Host=${JSON.stringify(badHost)}`);

        const sendBody = JSON.stringify({ recipients: ["+919876543210"], message: "hi" });
        const sendRes = await rawRequest({
          port: info.port,
          method: "POST",
          reqPath: "/send",
          headers: {
            ...headers,
            "Content-Type": "application/json",
            "Content-Length": Buffer.byteLength(sendBody, "utf8"),
            "X-Bridge-Token": info.token
          },
          body: sendBody
        });
        assert.equal(sendRes.status, 403, `Expected 403 on /send for Host=${JSON.stringify(badHost)}`);
      }

      // HTTP/1.1 request completely omitting Host is rejected by Node's parser (400)
      const missingHostRes = await rawRequest({ port: info.port, method: "GET", reqPath: "/health", headers: {} });
      assert.equal(missingHostRes.status, 400);

      for (const goodHost of [`127.0.0.1:${info.port}`, `localhost:${info.port}`, `[::1]:${info.port}`]) {
        const res = await rawRequest({ port: info.port, method: "GET", reqPath: "/health", headers: { Host: goodHost } });
        assert.equal(res.status, 200, `Expected 200 on /health for Host=${goodHost}`);
      }
    } finally {
      await app.stop();
      fs.rmSync(tmpDir, { recursive: true, force: true });
    }
  });

  it("times out stalled sendMessage with 502 and always clears its timeout timer", async () => {
    const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), "wa-bridge-timeout-"));
    const scheduled = [];
    const cleared = [];
    let rejectStalled = null;
    const mockSock = {
      sendMessage() {
        return new Promise((_, reject) => {
          rejectStalled = reject;
        });
      },
      async end() {}
    };

    const app = createBridgeApp({
      baseDir: tmpDir,
      port: 0,
      socket: mockSock,
      initialConnected: true,
      log() {},
      logError() {},
      setTimeout(fn, delayMs) {
        const id = setTimeout(fn, 25);
        scheduled.push({ id, delayMs });
        return id;
      },
      clearTimeout(id) {
        cleared.push(id);
        clearTimeout(id);
      }
    });

    try {
      const info = await app.start({ connectSocket: false });
      const res = await fetch(`http://${info.host}:${info.port}/send`, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-Bridge-Token": info.token
        },
        body: JSON.stringify({ recipients: ["+919876543210"], message: "SEAT LOCKED" })
      });
      assert.equal(res.status, 502);
      const body = await res.json();
      assert.equal(body.ok, false);
      assert.equal(DEFAULT_SEND_TIMEOUT_MS, 8000);
      assert.equal(body.failed.length, 1);
      assert.match(body.failed[0].error, /timed out after 8000ms/i);
      assert.equal(scheduled.length, 1);
      assert.equal(scheduled[0].delayMs, 8000);
      assert.deepEqual(cleared, [scheduled[0].id]);

      // Late rejection after timeout must not cause an unhandled rejection
      rejectStalled(new Error("late socket failure"));
      await new Promise((resolve) => setImmediate(resolve));

      // Also verify clearTimeout runs in finally on successful send
      const clearedBeforeOk = cleared.length;
      app.setSocketState({
        sock: { async sendMessage() { return { key: { id: "ok-1" } }; }, async end() {} },
        connected: true,
        connection: "open"
      });
      const okRes = await fetch(`http://${info.host}:${info.port}/send`, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-Bridge-Token": info.token
        },
        body: JSON.stringify({ recipients: ["+919876543210"], message: "OK" })
      });
      assert.equal(okRes.status, 200);
      assert.equal(cleared.length, clearedBeforeOk + 1);
    } finally {
      await app.stop();
      fs.rmSync(tmpDir, { recursive: true, force: true });
    }
  });

  it("awaits connectInFlight in stop() (catching errors) and cleans up if stopped during makeWASocket()", async () => {
    // Case 1: stop() awaits pending rejecting connectInFlight without propagating the error
    const tmpDir1 = fs.mkdtempSync(path.join(os.tmpdir(), "wa-bridge-race1-"));
    let rejectLoad = null;
    let stopResolved = false;
    const app1 = createBridgeApp({
      baseDir: tmpDir1,
      port: 0,
      loadBaileys: () => new Promise((_, reject) => {
        rejectLoad = reject;
      }),
      log() {},
      logError() {}
    });

    try {
      await app1.start({ connectSocket: false });
      const connectPromise = app1.connectWhatsApp().catch((err) => err);
      const stopPromise = app1.stop().then(() => {
        stopResolved = true;
      });
      await new Promise((resolve) => setImmediate(resolve));
      assert.equal(stopResolved, false, "stop() must await connectInFlight");
      rejectLoad(new Error("simulated baileys load failure"));
      const connectErr = await connectPromise;
      assert.match(connectErr.message, /simulated baileys load failure/);
      await stopPromise;
      assert.equal(stopResolved, true);
    } finally {
      await app1.stop();
      fs.rmSync(tmpDir1, { recursive: true, force: true });
    }

    // Case 2: stop() invoked synchronously during makeWASocket() cleans up the new socket and returns null
    const tmpDir2 = fs.mkdtempSync(path.join(os.tmpdir(), "wa-bridge-race2-"));
    let endedCount = 0;
    let stopPromise2 = null;
    const mockBaileys = {
      DisconnectReason: { loggedOut: 401, connectionReplaced: 440, restartRequired: 515 },
      async useMultiFileAuthState() {
        return { state: { creds: {}, keys: {} }, async saveCreds() {} };
      },
      makeWASocket() {
        stopPromise2 = app2.stop();
        return {
          ev: new EventEmitter(),
          async sendMessage() { return { key: { id: "m1" } }; },
          async end() {
            endedCount += 1;
          }
        };
      }
    };
    const app2 = createBridgeApp({
      baseDir: tmpDir2,
      port: 0,
      loadBaileys: async () => mockBaileys,
      log() {},
      logError() {}
    });

    try {
      await app2.start({ connectSocket: false });
      const sock = await app2.connectWhatsApp();
      assert.ok(stopPromise2, "Expected stop() to be triggered during makeWASocket()");
      await stopPromise2;
      assert.equal(sock, null);
      assert.equal(endedCount, 1);
      assert.equal(app2.getState().connected, false);
    } finally {
      await app2.stop();
      fs.rmSync(tmpDir2, { recursive: true, force: true });
    }
  });

  it("writes bridge token atomically with wx/0o600 and falls back to reading on EEXIST", (t) => {
    const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), "wa-bridge-wx-"));
    const tokenPath = path.join(tmpDir, "bridge_token.txt");
    const realWriteFileSync = fs.writeFileSync;
    const winnerToken = "a".repeat(64);
    let capturedOptions = null;

    t.mock.method(fs, "writeFileSync", (filePath, data, opts) => {
      if (path.resolve(String(filePath)) === path.resolve(tokenPath)) {
        capturedOptions = opts;
        realWriteFileSync.call(fs, tokenPath, `${winnerToken}\n`, { encoding: "utf8", mode: 0o600 });
        const err = new Error("EEXIST: file already exists");
        err.code = "EEXIST";
        throw err;
      }
      return realWriteFileSync.call(fs, filePath, data, opts);
    });

    try {
      const resolved = resolveOrCreateBridgeToken({ envToken: "", tokenFilePath: tokenPath });
      assert.equal(capturedOptions?.flag, "wx");
      assert.equal(capturedOptions?.mode, 0o600);
      assert.equal(resolved.source, "file");
      assert.equal(resolved.isNewlyGenerated, false);
      assert.equal(resolved.token, winnerToken);
    } finally {
      fs.rmSync(tmpDir, { recursive: true, force: true });
    }
  });

  it("sends to 3 recipients concurrently (~1x latency) with bounded pool of 3 via Promise.allSettled", async () => {
    assert.equal(MAX_SEND_CONCURRENCY, 3);
    const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), "wa-bridge-par-"));
    let inFlight = 0;
    let maxInFlight = 0;
    let delayMs = 120;
    const mockSock = {
      async sendMessage(jid) {
        inFlight += 1;
        if (inFlight > maxInFlight) maxInFlight = inFlight;
        try {
          await new Promise((resolve) => setTimeout(resolve, delayMs));
          if (jid.startsWith("910000000003")) {
            throw new Error("Simulated single-recipient failure");
          }
          return { key: { id: `id-${jid}` } };
        } finally {
          inFlight -= 1;
        }
      },
      async end() {}
    };

    const app = createBridgeApp({
      baseDir: tmpDir,
      port: 0,
      socket: mockSock,
      initialConnected: true,
      log() {},
      logError() {}
    });

    try {
      const info = await app.start({ connectSocket: false });
      const baseUrl = `http://${info.host}:${info.port}`;

      // 3 recipients run concurrently in ~1x latency (not 3x)
      const startNs = process.hrtime.bigint();
      const res3 = await fetch(`${baseUrl}/send`, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-Bridge-Token": info.token
        },
        body: JSON.stringify({
          recipients: ["+919876543201", "+919876543202", "+919876543204"],
          message: "Parallel 3"
        })
      });
      const elapsedMs = Number(process.hrtime.bigint() - startNs) / 1e6;
      assert.equal(res3.status, 200);
      const body3 = await res3.json();
      assert.equal(body3.ok, true);
      assert.equal(body3.sent.length, 3);
      assert.equal(body3.failed.length, 0);
      assert.equal(maxInFlight, 3);
      assert.ok(elapsedMs < 300, `Expected 3 parallel sends in <300ms (~1x 120ms), got ${elapsedMs.toFixed(1)}ms`);

      // 5 recipients cap concurrency at 3 and preserve deterministic ordering on partial failure
      inFlight = 0;
      maxInFlight = 0;
      delayMs = 30;
      const res5 = await fetch(`${baseUrl}/send`, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-Bridge-Token": info.token
        },
        body: JSON.stringify({
          recipients: [
            "+919876543201",
            "+919876543202",
            "+910000000003",
            "+919876543204",
            "+919876543205"
          ],
          message: "Bounded 5"
        })
      });
      assert.equal(res5.status, 502);
      const body5 = await res5.json();
      assert.equal(body5.ok, false);
      assert.equal(maxInFlight, 3);
      assert.deepEqual(
        body5.sent.map((entry) => entry.jid),
        [
          "919876543201@s.whatsapp.net",
          "919876543202@s.whatsapp.net",
          "919876543204@s.whatsapp.net",
          "919876543205@s.whatsapp.net"
        ]
      );
      assert.equal(body5.failed.length, 1);
      assert.equal(body5.failed[0].jid, "910000000003@s.whatsapp.net");
    } finally {
      await app.stop();
      fs.rmSync(tmpDir, { recursive: true, force: true });
    }
  });

  it("enforces Origin allowlist on /send (403 for untrusted origins, allows moz-extension and loopback)", async () => {
    const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), "wa-bridge-origin-"));
    const app = createBridgeApp({
      baseDir: tmpDir,
      port: 0,
      socket: { async sendMessage() { return { key: { id: "m1" } }; }, async end() {} },
      initialConnected: true,
      log() {},
      logError() {}
    });

    try {
      const info = await app.start({ connectSocket: false });
      const sendUrl = `http://${info.host}:${info.port}/send`;
      const payload = JSON.stringify({ recipients: ["+919876543210"], message: "Origin test" });

      assert.equal(isOriginAllowed("https://evil.com"), false);
      assert.equal(isOriginAllowed("http://127.0.0.1:99999"), false);
      assert.equal(isOriginAllowed("http://127.0.0.1:0"), false);
      assert.equal(isOriginAllowed("moz-extension://550e8400-e29b-41d4-a716-446655440000"), true);
      assert.equal(isOriginAllowed("http://127.0.0.1:8787"), true);

      const blockedOrigins = [
        "https://evil.com",
        "http://127.0.0.1.evil.com",
        "http://localhost:8787/evil",
        "http://127.0.0.1:99999",
        "http://127.0.0.1:0",
        "null",
        ""
      ];
      for (const origin of blockedOrigins) {
        const res = await fetch(sendUrl, {
          method: "POST",
          headers: {
            "Content-Type": "application/json",
            "X-Bridge-Token": info.token,
            Origin: origin
          },
          body: payload
        });
        assert.equal(res.status, 403, `Expected 403 for Origin=${JSON.stringify(origin)}`);
      }

      const allowedOrigins = [
        "moz-extension://550e8400-e29b-41d4-a716-446655440000",
        "http://127.0.0.1:8787",
        "https://localhost:3000",
        "http://[::1]:8787"
      ];
      for (const origin of allowedOrigins) {
        const res = await fetch(sendUrl, {
          method: "POST",
          headers: {
            "Content-Type": "application/json",
            "X-Bridge-Token": info.token,
            Origin: origin
          },
          body: payload
        });
        assert.equal(res.status, 200, `Expected 200 for Origin=${JSON.stringify(origin)}`);
      }

      // Absent Origin header (e.g. Python bot / CLI) remains allowed
      const noOriginRes = await fetch(sendUrl, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-Bridge-Token": info.token
        },
        body: payload
      });
      assert.equal(noOriginRes.status, 200);
    } finally {
      await app.stop();
      fs.rmSync(tmpDir, { recursive: true, force: true });
    }
  });
});

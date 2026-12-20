"use strict";

const { describe, it } = require("node:test");
const assert = require("node:assert/strict");
const EventEmitter = require("node:events");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");

const {
  BRIDGE_HOST,
  DEFAULT_PORT,
  normalizePhoneToJid,
  parseRecipients,
  isTokenValid,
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
});

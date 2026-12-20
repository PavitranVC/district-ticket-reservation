"use strict";

const crypto = require("node:crypto");
const fs = require("node:fs");
const http = require("node:http");
const path = require("node:path");
const qrcodeTerminal = require("qrcode-terminal");

const BRIDGE_HOST = "127.0.0.1";
const DEFAULT_PORT = 8787;
const MAX_BODY_BYTES = 64 * 1024;
const ALLOWED_HOST_RE = /^(?:127\.0\.0\.1|localhost|\[::1\])(?::\d{1,5})?$/i;
const ALLOWED_ORIGIN_RE = /^(?:moz-extension:\/\/|https?:\/\/(?:127\.0\.0\.1|localhost|\[::1\])(?::(\d{1,5}))?$)/i;
const DEFAULT_SEND_TIMEOUT_MS = 8000;
const MAX_SEND_CONCURRENCY = 3;
const HTTP_HEADERS_TIMEOUT_MS = 5000;
const HTTP_REQUEST_TIMEOUT_MS = 10000;
const PHONE_RE = /^\+?\d{7,18}$/;
const S_WHATSAPP_JID_RE = /^(\d{7,18})@s\.whatsapp\.net$/i;

const SILENT_LOGGER = {
  level: "silent",
  child() {
    return this;
  },
  trace() {},
  debug() {},
  info() {},
  warn() {},
  error() {},
  fatal() {}
};

/**
 * Normalize a phone number (e.g. "+91 98765 43210") to a WhatsApp JID
 * ("919876543210@s.whatsapp.net"), or return null if invalid.
 */
function normalizePhoneToJid(phone) {
  const raw = String(phone ?? "").trim();
  if (!raw) return null;

  const existingJid = S_WHATSAPP_JID_RE.exec(raw);
  if (existingJid) {
    return `${existingJid[1]}@s.whatsapp.net`;
  }

  const stripped = raw.replace(/[\s().-]+/g, "");
  if (!PHONE_RE.test(stripped)) {
    return null;
  }

  const digits = stripped.replace(/^\+/, "");
  if (!/^\d{7,18}$/.test(digits)) {
    return null;
  }
  return `${digits}@s.whatsapp.net`;
}

/**
 * Parse comma/newline-separated string or array of recipients into deduplicated JIDs.
 */
function parseRecipients(rawRecipients) {
  let items = [];
  if (Array.isArray(rawRecipients)) {
    items = rawRecipients.map((item) => String(item ?? "").trim()).filter(Boolean);
  } else if (typeof rawRecipients === "string") {
    items = rawRecipients
      .split(/[,\r\n]+/)
      .map((item) => item.trim())
      .filter(Boolean);
  }

  const jids = [];
  const invalid = [];
  const seen = new Set();

  for (const item of items) {
    const jid = normalizePhoneToJid(item);
    if (!jid) {
      invalid.push(item);
      continue;
    }
    if (!seen.has(jid)) {
      seen.add(jid);
      jids.push({ recipient: item, jid });
    }
  }

  return { jids, invalid };
}

function sha256Buffer(value) {
  return crypto.createHash("sha256").update(String(value ?? ""), "utf8").digest();
}

function isTokenValid(providedToken, expectedToken) {
  if (typeof providedToken !== "string" || !providedToken || typeof expectedToken !== "string" || !expectedToken) {
    return false;
  }
  return crypto.timingSafeEqual(sha256Buffer(providedToken), sha256Buffer(expectedToken));
}

function isOriginAllowed(origin) {
  if (typeof origin !== "string") {
    return false;
  }
  const match = ALLOWED_ORIGIN_RE.exec(origin);
  if (!match) {
    return false;
  }
  if (match[1] !== undefined) {
    const portNum = Number(match[1]);
    if (!Number.isInteger(portNum) || portNum < 1 || portNum > 65535) {
      return false;
    }
  }
  return true;
}

function resolveOrCreateBridgeToken({
  envToken = process.env.BRIDGE_TOKEN,
  tokenFilePath = path.join(__dirname, "bridge_token.txt")
} = {}) {
  const cleanedEnv = String(envToken ?? "").trim();
  if (cleanedEnv) {
    return { token: cleanedEnv, source: "env", isNewlyGenerated: false };
  }

  const resolvedPath = path.resolve(tokenFilePath);
  try {
    const existing = fs.readFileSync(resolvedPath, "utf8").trim();
    if (existing) {
      return { token: existing, source: "file", filePath: resolvedPath, isNewlyGenerated: false };
    }
  } catch (err) {
    if (err?.code !== "ENOENT") {
      throw err;
    }
  }

  const generated = crypto.randomBytes(32).toString("hex");
  fs.mkdirSync(path.dirname(resolvedPath), { recursive: true });
  try {
    fs.writeFileSync(resolvedPath, `${generated}\n`, { encoding: "utf8", flag: "wx", mode: 0o600 });
    return { token: generated, source: "generated", filePath: resolvedPath, isNewlyGenerated: true };
  } catch (err) {
    if (err?.code === "EEXIST") {
      const existing = fs.readFileSync(resolvedPath, "utf8").trim();
      if (existing) {
        return { token: existing, source: "file", filePath: resolvedPath, isNewlyGenerated: false };
      }
      throw new Error(`Bridge token file already exists but is empty: ${resolvedPath}`);
    }
    throw err;
  }
}

function sendJson(res, statusCode, payload) {
  if (res.headersSent || res.writableEnded || res.destroyed) return;
  const body = JSON.stringify(payload);
  res.writeHead(statusCode, {
    "Content-Type": "application/json; charset=utf-8",
    "Content-Length": Buffer.byteLength(body, "utf8"),
    "Cache-Control": "no-store"
  });
  res.end(body);
}

function readJsonBody(req, maxBytes = MAX_BODY_BYTES) {
  return new Promise((resolve, reject) => {
    const chunks = [];
    let totalBytes = 0;
    let settled = false;

    req.on("data", (chunk) => {
      if (settled) return;
      totalBytes += chunk.length;
      if (totalBytes > maxBytes) {
        settled = true;
        const err = new Error("Payload too large");
        err.statusCode = 413;
        reject(err);
        req.destroy();
        return;
      }
      chunks.push(chunk);
    });

    req.on("end", () => {
      if (settled) return;
      settled = true;
      const rawText = Buffer.concat(chunks).toString("utf8").trim();
      if (!rawText) {
        const err = new Error("Empty JSON body");
        err.statusCode = 400;
        reject(err);
        return;
      }
      try {
        resolve(JSON.parse(rawText));
      } catch (_) {
        const err = new Error("Invalid JSON body");
        err.statusCode = 400;
        reject(err);
      }
    });

    req.on("error", (err) => {
      if (settled) return;
      settled = true;
      reject(err);
    });
  });
}

async function defaultLoadBaileys() {
  return import("@whiskeysockets/baileys");
}

function createBridgeApp(options = {}) {
  const baseDir = options.baseDir || __dirname;
  const authDir = path.resolve(options.authDir || path.join(baseDir, "auth_info"));
  const tokenInfo = options.token
    ? { token: String(options.token).trim(), source: "option", isNewlyGenerated: false }
    : resolveOrCreateBridgeToken({
        envToken: options.envToken !== undefined ? options.envToken : process.env.BRIDGE_TOKEN,
        tokenFilePath: options.tokenFilePath || path.join(baseDir, "bridge_token.txt")
      });
  const bridgeToken = tokenInfo.token;
  const port = options.port !== undefined
    ? Number(options.port)
    : (Number.parseInt(process.env.BRIDGE_PORT || process.env.PORT || String(DEFAULT_PORT), 10) || DEFAULT_PORT);
  const loadBaileys = options.loadBaileys || defaultLoadBaileys;
  const qrPrinter = options.qrPrinter || ((qr) => qrcodeTerminal.generate(qr, { small: true }));
  const log = options.log || ((msg) => console.log(msg));
  const logError = options.logError || ((msg) => console.error(msg));
  const setTimeoutFn = options.setTimeout || setTimeout;
  const clearTimeoutFn = options.clearTimeout || clearTimeout;
  const sendTimeoutMs = Number(options.sendTimeoutMs) > 0
    ? Number(options.sendTimeoutMs)
    : DEFAULT_SEND_TIMEOUT_MS;

  const state = {
    connected: false,
    connection: "close",
    stopped: false,
    reconnectAttempt: 0,
    lastDisconnectReason: null
  };

  let activeSock = options.socket || null;
  if (activeSock && options.initialConnected) {
    state.connected = true;
    state.connection = "open";
  }
  let reconnectTimerId = null;
  let connectInFlight = null;
  const socketListeners = new WeakMap();

  function clearReconnectTimer() {
    if (reconnectTimerId !== null) {
      clearTimeoutFn(reconnectTimerId);
      reconnectTimerId = null;
    }
  }

  function sendMessageWithTimeout(sock, jid, content) {
    let timerId = null;
    const sendPromise = new Promise((resolve, reject) => {
      try {
        Promise.resolve(sock.sendMessage(jid, content)).then(resolve, reject);
      } catch (err) {
        reject(err);
      }
    });
    const timeoutPromise = new Promise((_, reject) => {
      timerId = setTimeoutFn(() => {
        const err = new Error(`WhatsApp sendMessage timed out after ${sendTimeoutMs}ms`);
        err.code = "ETIMEDOUT";
        reject(err);
      }, sendTimeoutMs);
      if (timerId && typeof timerId.unref === "function") {
        timerId.unref();
      }
    });
    return Promise.race([sendPromise, timeoutPromise]).finally(() => {
      if (timerId !== null) {
        clearTimeoutFn(timerId);
        timerId = null;
      }
    });
  }

  async function handleHttpRequest(req, res) {
    const hostHeader = req.headers?.host;
    if (typeof hostHeader !== "string" || !ALLOWED_HOST_RE.test(hostHeader)) {
      sendJson(res, 403, { ok: false, error: "Forbidden: invalid Host header" });
      return;
    }

    const method = String(req.method || "GET").toUpperCase();
    const pathname = String(req.url || "/").split("?")[0];

    if (pathname === "/health") {
      if (method !== "GET") {
        sendJson(res, 405, { ok: false, error: "Method not allowed; use GET /health" });
        return;
      }
      sendJson(res, 200, {
        ok: true,
        connected: Boolean(state.connected),
        connection: state.connection
      });
      return;
    }

    if (pathname === "/send") {
      if (method !== "POST") {
        sendJson(res, 405, { ok: false, error: "Method not allowed; use POST /send" });
        return;
      }

      const originHeader = req.headers?.origin;
      if (originHeader !== undefined && !isOriginAllowed(originHeader)) {
        sendJson(res, 403, { ok: false, error: "Forbidden: invalid Origin header" });
        return;
      }

      const providedHeader = req.headers["x-bridge-token"];
      const providedToken = Array.isArray(providedHeader) ? providedHeader[0] : providedHeader;
      if (!isTokenValid(providedToken, bridgeToken)) {
        sendJson(res, 401, { ok: false, error: "Unauthorized: missing or invalid X-Bridge-Token" });
        return;
      }

      let payload;
      try {
        payload = await readJsonBody(req);
      } catch (err) {
        sendJson(res, err.statusCode || 400, { ok: false, error: err.message || "Invalid request body" });
        return;
      }

      const message = typeof payload?.message === "string" ? payload.message.trim() : "";
      if (!message) {
        sendJson(res, 400, { ok: false, error: "Field 'message' must be a non-empty string" });
        return;
      }

      const { jids, invalid } = parseRecipients(payload?.recipients);
      if (jids.length === 0) {
        sendJson(res, 400, {
          ok: false,
          error: "Field 'recipients' must include at least one valid phone number",
          invalid
        });
        return;
      }

      const sock = activeSock;
      if (!sock || !state.connected) {
        sendJson(res, 503, {
          ok: false,
          error: "WhatsApp WebSocket is not connected yet; scan QR under Linked Devices",
          connection: state.connection
        });
        return;
      }

      const results = new Array(jids.length);
      let nextIndex = 0;

      async function sendOne(idx) {
        const target = jids[idx];
        if (!activeSock || activeSock !== sock || !state.connected || state.stopped) {
          results[idx] = {
            ok: false,
            entry: {
              recipient: target.recipient,
              jid: target.jid,
              error: "WhatsApp WebSocket disconnected during send"
            }
          };
          return;
        }
        try {
          const result = await sendMessageWithTimeout(sock, target.jid, { text: message });
          results[idx] = {
            ok: true,
            entry: {
              recipient: target.recipient,
              jid: target.jid,
              id: result?.key?.id || null
            }
          };
        } catch (err) {
          results[idx] = {
            ok: false,
            entry: {
              recipient: target.recipient,
              jid: target.jid,
              error: err?.message ? err.message : String(err)
            }
          };
        }
      }

      const workerCount = Math.min(MAX_SEND_CONCURRENCY, jids.length);
      await Promise.allSettled(
        Array.from({ length: workerCount }, async () => {
          while (nextIndex < jids.length) {
            const idx = nextIndex++;
            await sendOne(idx);
          }
        })
      );

      const sent = [];
      const failed = [];
      for (const item of results) {
        if (item?.ok) {
          sent.push(item.entry);
        } else if (item) {
          failed.push(item.entry);
        }
      }

      const allOk = failed.length === 0 && invalid.length === 0;
      const statusCode = failed.length > 0 ? 502 : 200;
      sendJson(res, statusCode, {
        ok: allOk,
        sent,
        failed,
        invalid
      });
      return;
    }

    sendJson(res, 404, { ok: false, error: "Not found" });
  }

  const httpServer = http.createServer((req, res) => {
    handleHttpRequest(req, res).catch((err) => {
      logError(`[whatsapp-bridge] Unexpected HTTP handler error: ${err?.stack || err}`);
      if (!res.headersSent) {
        sendJson(res, 500, { ok: false, error: "Internal server error" });
      }
    });
  });
  httpServer.headersTimeout = HTTP_HEADERS_TIMEOUT_MS;
  httpServer.requestTimeout = HTTP_REQUEST_TIMEOUT_MS;

  async function connectWhatsApp() {
    if (state.stopped) return null;
    if (connectInFlight) return connectInFlight;

    connectInFlight = (async () => {
      const baileys = await loadBaileys();
      const makeWASocket = baileys.default || baileys.makeWASocket;
      const useMultiFileAuthState = baileys.useMultiFileAuthState;
      const DisconnectReason = baileys.DisconnectReason || { loggedOut: 401, connectionReplaced: 440, restartRequired: 515 };
      const fetchLatestBaileysVersion = baileys.fetchLatestBaileysVersion;

      fs.mkdirSync(authDir, { recursive: true });
      const { state: authState, saveCreds } = await useMultiFileAuthState(authDir);

      let version;
      if (typeof fetchLatestBaileysVersion === "function") {
        try {
          const verInfo = await fetchLatestBaileysVersion();
          if (Array.isArray(verInfo?.version)) {
            version = verInfo.version;
          }
        } catch (_) {
          // Fall back to Baileys bundled WA Web version
        }
      }

      if (state.stopped) return null;
      state.connection = "connecting";
      if (activeSock) {
        const prevSock = activeSock;
        activeSock = null;
        await cleanupSocket(prevSock, false);
      }
      if (state.stopped) return null;
      const sock = makeWASocket({
        auth: authState,
        logger: SILENT_LOGGER,
        ...(version ? { version } : {})
      });
      if (state.stopped) {
        await cleanupSocket(sock, true);
        return null;
      }
      activeSock = sock;

      const onConnectionUpdate = (update) => {
        if (activeSock !== sock || state.stopped) return;

        if (update?.qr) {
          log("[whatsapp-bridge] Scan this QR code in WhatsApp -> Settings -> Linked Devices:");
          qrPrinter(update.qr);
        }

        if (update?.connection === "open") {
          state.connected = true;
          state.connection = "open";
          state.reconnectAttempt = 0;
          state.lastDisconnectReason = null;
          log("[whatsapp-bridge] WhatsApp WebSocket connected and ready.");
          return;
        }

        if (update?.connection === "close") {
          state.connected = false;
          state.connection = "close";
          const lastErr = update?.lastDisconnect?.error;
          const statusCode = lastErr?.output?.statusCode ?? lastErr?.statusCode;
          state.lastDisconnectReason = statusCode ?? (lastErr?.message || "closed");

          const loggedOutCode = DisconnectReason.loggedOut ?? 401;
          const replacedCode = DisconnectReason.connectionReplaced ?? 440;
          const restartCode = DisconnectReason.restartRequired ?? 515;

          if (statusCode === loggedOutCode || statusCode === replacedCode) {
            logError(
              `[whatsapp-bridge] Session closed (code ${statusCode}). Delete "${authDir}" and restart to link a new device.`
            );
            return;
          }

          const delayMs = statusCode === restartCode
            ? 500
            : Math.min(30000, 1000 * (2 ** Math.min(state.reconnectAttempt, 5)));
          state.reconnectAttempt += 1;
          log(`[whatsapp-bridge] Stream closed (code ${statusCode ?? "unknown"}). Reconnecting in ${delayMs}ms...`);
          clearReconnectTimer();
          reconnectTimerId = setTimeoutFn(() => {
            reconnectTimerId = null;
            return connectWhatsApp().catch((err) => {
              logError(`[whatsapp-bridge] Reconnect failed: ${err?.message || err}`);
            });
          }, delayMs);
        }
      };

      socketListeners.set(sock, { saveCreds, onConnectionUpdate });
      sock.ev.on("creds.update", saveCreds);
      sock.ev.on("connection.update", onConnectionUpdate);

      return sock;
    })();

    try {
      return await connectInFlight;
    } finally {
      connectInFlight = null;
    }
  }

  async function start({ connectSocket = true } = {}) {
    state.stopped = false;
    await new Promise((resolve, reject) => {
      const onError = (err) => {
        httpServer.off("listening", onListening);
        reject(err);
      };
      const onListening = () => {
        httpServer.off("error", onError);
        resolve();
      };
      httpServer.once("error", onError);
      httpServer.once("listening", onListening);
      httpServer.listen(port, BRIDGE_HOST);
    });

    const address = httpServer.address();
    const boundPort = typeof address === "object" && address ? address.port : port;
    log(`[whatsapp-bridge] HTTP server listening strictly on http://${BRIDGE_HOST}:${boundPort}`);
    if (tokenInfo.isNewlyGenerated) {
      const maskedSuffix = bridgeToken.length > 4 ? `••••${bridgeToken.slice(-4)}` : "••••";
      log(`[whatsapp-bridge] Generated X-Bridge-Token (${maskedSuffix}) — read full token from ${tokenInfo.filePath}`);
    } else if (tokenInfo.source === "file") {
      log(`[whatsapp-bridge] Loaded X-Bridge-Token from ${tokenInfo.filePath}`);
    } else if (tokenInfo.source === "env") {
      log("[whatsapp-bridge] Using X-Bridge-Token from BRIDGE_TOKEN environment variable");
    }

    if (connectSocket && !options.socket) {
      await connectWhatsApp();
    }

    return {
      host: BRIDGE_HOST,
      port: boundPort,
      token: bridgeToken
    };
  }

  async function cleanupSocket(sock, awaitEnd = true) {
    if (!sock) return;
    const handlers = socketListeners.get(sock);
    if (handlers) {
      socketListeners.delete(sock);
    }
    if (handlers && sock.ev) {
      try {
        if (typeof sock.ev.off === "function") {
          sock.ev.off("creds.update", handlers.saveCreds);
          sock.ev.off("connection.update", handlers.onConnectionUpdate);
        } else if (typeof sock.ev.removeListener === "function") {
          sock.ev.removeListener("creds.update", handlers.saveCreds);
          sock.ev.removeListener("connection.update", handlers.onConnectionUpdate);
        } else if (typeof sock.ev.removeAllListeners === "function") {
          sock.ev.removeAllListeners("creds.update");
          sock.ev.removeAllListeners("connection.update");
        }
      } catch (_) {
        // Ignore listener cleanup errors
      }
    }
    if (typeof sock.end === "function") {
      try {
        if (awaitEnd) {
          await sock.end(undefined);
        } else {
          Promise.resolve(sock.end(undefined)).catch(() => {});
        }
      } catch (_) {
        // Ignore socket shutdown error
      }
    }
  }

  async function stop() {
    state.stopped = true;
    clearReconnectTimer();
    state.connected = false;
    state.connection = "close";
    if (activeSock) {
      const sockToClose = activeSock;
      activeSock = null;
      await cleanupSocket(sockToClose, true);
    }
    const pendingConnect = connectInFlight;
    if (pendingConnect) {
      await pendingConnect.catch(() => {});
    }
    if (activeSock) {
      const sockToClose = activeSock;
      activeSock = null;
      await cleanupSocket(sockToClose, true);
    }
    if (httpServer.listening) {
      await new Promise((resolve) => {
        httpServer.close(() => resolve());
      });
    }
  }

  return {
    host: BRIDGE_HOST,
    port,
    token: bridgeToken,
    tokenInfo,
    httpServer,
    start,
    stop,
    connectWhatsApp,
    getState: () => Object.assign({}, state),
    setSocketState: ({ sock, connected, connection }) => {
      if (sock !== undefined) activeSock = sock;
      if (connected !== undefined) state.connected = Boolean(connected);
      if (connection !== undefined) state.connection = connection;
    }
  };
}

async function startCli() {
  const app = createBridgeApp();
  const shutdown = async () => {
    console.log("\n[whatsapp-bridge] Shutting down...");
    await app.stop();
    process.exit(0);
  };
  process.on("SIGINT", shutdown);
  process.on("SIGTERM", shutdown);
  await app.start({ connectSocket: true });
}

if (require.main === module) {
  startCli().catch((err) => {
    console.error("[whatsapp-bridge] Fatal startup error:", err);
    process.exit(1);
  });
}

module.exports = {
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
};

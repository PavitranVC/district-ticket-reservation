(function (root, factory) {
  if (typeof module === "object" && module.exports) {
    module.exports = factory();
  } else {
    root.DistrictCryptoAuth = factory();
  }
}(typeof globalThis !== "undefined" ? globalThis : this, function () {
  "use strict";

  const ENVELOPE_VERSION = 1;
  const ALG_HMAC_SHA256 = "HMAC-SHA256";
  const ALG_ML_DSA_65 = "ML-DSA-65";
  const ALG_ML_KEM_768_AES_GCM = "ML-KEM-768+AES-256-GCM";

  const SUPPORTED_ALGORITHMS = Object.freeze([ALG_HMAC_SHA256]);
  const REGISTERED_ALGORITHMS = Object.freeze([
    ALG_HMAC_SHA256,
    ALG_ML_DSA_65,
    ALG_ML_KEM_768_AES_GCM
  ]);

  const PBKDF2_SALT = "district-ticket-watcher-v1";
  const PBKDF2_ITERATIONS = 100000;
  const KEY_BITS = 256;
  const NONCE_BYTES = 16;
  const MAX_CLOCK_SKEW_MS = 180000;
  const MAX_KEY_CACHE_SIZE = 16;
  const DEFAULT_MAX_NONCES = 256;

  const NONCE_REGEX = /^[A-Za-z0-9_-]{16,128}$/;
  const HEX_SIG_REGEX = /^[0-9a-fA-F]{64}$/;

  const encoder = new TextEncoder();
  const keyCache = new Map();

  function getWebCrypto() {
    if (typeof globalThis !== "undefined" && globalThis.crypto && globalThis.crypto.subtle) {
      return globalThis.crypto;
    }
    if (typeof module === "object" && module.exports && typeof require === "function") {
      const nodeCrypto = require("node:crypto");
      if (nodeCrypto && nodeCrypto.webcrypto) {
        return nodeCrypto.webcrypto;
      }
    }
    throw new Error("WebCrypto API unavailable.");
  }

  function bytesToHex(bytes) {
    let out = "";
    for (let i = 0; i < bytes.length; i++) {
      out += bytes[i].toString(16).padStart(2, "0");
    }
    return out;
  }

  function hexToBytes(hex) {
    if (typeof hex !== "string" || hex.length % 2 !== 0) return null;
    const out = new Uint8Array(hex.length / 2);
    for (let i = 0; i < out.length; i++) {
      const byteVal = parseInt(hex.slice(i * 2, i * 2 + 2), 16);
      if (Number.isNaN(byteVal)) return null;
      out[i] = byteVal;
    }
    return out;
  }

  function constantTimeEqualBytes(a, b) {
    if (!(a instanceof Uint8Array) || !(b instanceof Uint8Array)) {
      return false;
    }
    let diff = a.length ^ b.length;
    const minLen = Math.min(a.length, b.length);
    for (let i = 0; i < minLen; i++) {
      diff |= a[i] ^ b[i];
    }
    return diff === 0;
  }

  async function sha256Hex(input) {
    const webCrypto = getWebCrypto();
    const digest = await webCrypto.subtle.digest("SHA-256", encoder.encode(String(input ?? "")));
    return bytesToHex(new Uint8Array(digest));
  }

  async function constantTimeEqualSecrets(candidate, expected) {
    const [aHex, bHex] = await Promise.all([
      sha256Hex(String(candidate ?? "").trim()),
      sha256Hex(String(expected ?? "").trim())
    ]);
    const aBytes = hexToBytes(aHex);
    const bBytes = hexToBytes(bHex);
    return Boolean(aBytes && bBytes && constantTimeEqualBytes(aBytes, bBytes));
  }

  function canonicalJson(value) {
    if (value === null || value === undefined) {
      return "null";
    }
    if (typeof value === "boolean") {
      return value ? "true" : "false";
    }
    if (typeof value === "number") {
      if (!Number.isFinite(value)) {
        throw new Error(`Non-finite JSON number: ${value}`);
      }
      return Object.is(value, -0) ? "0" : String(value);
    }
    if (typeof value === "string") {
      return JSON.stringify(value);
    }
    if (Array.isArray(value)) {
      const parts = [];
      for (let i = 0; i < value.length; i++) {
        const item = value[i];
        if (item === undefined || typeof item === "function" || typeof item === "symbol") {
          parts.push("null");
        } else {
          parts.push(canonicalJson(item));
        }
      }
      return `[${parts.join(",")}]`;
    }
    if (typeof value === "object") {
      const keys = Object.keys(value)
        .filter((k) => value[k] !== undefined && typeof value[k] !== "function" && typeof value[k] !== "symbol")
        .sort();
      const parts = [];
      for (let i = 0; i < keys.length; i++) {
        const k = keys[i];
        parts.push(`${JSON.stringify(k)}:${canonicalJson(value[k])}`);
      }
      return `{${parts.join(",")}}`;
    }
    return JSON.stringify(String(value));
  }

  async function deriveHmacKey(secret) {
    const clean = String(secret ?? "").trim();
    if (!clean) {
      throw new Error("Secret/PIN cannot be blank.");
    }
    const cacheKey = await sha256Hex(clean);
    if (keyCache.has(cacheKey)) {
      const cached = keyCache.get(cacheKey);
      keyCache.delete(cacheKey);
      keyCache.set(cacheKey, cached);
      return cached;
    }

    const webCrypto = getWebCrypto();
    const promise = (async () => {
      const keyMaterial = await webCrypto.subtle.importKey(
        "raw",
        encoder.encode(clean),
        "PBKDF2",
        false,
        ["deriveBits"]
      );
      const derivedBits = await webCrypto.subtle.deriveBits(
        {
          name: "PBKDF2",
          salt: encoder.encode(PBKDF2_SALT),
          iterations: PBKDF2_ITERATIONS,
          hash: "SHA-256"
        },
        keyMaterial,
        KEY_BITS
      );
      return webCrypto.subtle.importKey(
        "raw",
        derivedBits,
        { name: "HMAC", hash: "SHA-256" },
        false,
        ["sign", "verify"]
      );
    })();

    keyCache.set(cacheKey, promise);
    if (keyCache.size > MAX_KEY_CACHE_SIZE) {
      const oldest = keyCache.keys().next().value;
      keyCache.delete(oldest);
    }

    try {
      return await promise;
    } catch (err) {
      keyCache.delete(cacheKey);
      throw err;
    }
  }

  function clearKeyCache() {
    keyCache.clear();
  }

  function generateNonceHex() {
    const webCrypto = getWebCrypto();
    const bytes = new Uint8Array(NONCE_BYTES);
    webCrypto.getRandomValues(bytes);
    return bytesToHex(bytes);
  }

  const hmacSha256Provider = {
    algorithm: ALG_HMAC_SHA256,
    async sign(messageBytes, secret) {
      const webCrypto = getWebCrypto();
      const key = await deriveHmacKey(secret);
      const sigBuf = await webCrypto.subtle.sign("HMAC", key, messageBytes);
      return bytesToHex(new Uint8Array(sigBuf));
    },
    async verify(messageBytes, signatureHex, secret) {
      if (typeof signatureHex !== "string" || !HEX_SIG_REGEX.test(signatureHex)) {
        return false;
      }
      const actualBytes = hexToBytes(signatureHex);
      if (!actualBytes) {
        return false;
      }
      const webCrypto = getWebCrypto();
      const key = await deriveHmacKey(secret);
      const expectedBuf = await webCrypto.subtle.sign("HMAC", key, messageBytes);
      return constantTimeEqualBytes(new Uint8Array(expectedBuf), actualBytes);
    }
  };

  function createPqcStubProvider(algorithm) {
    return {
      algorithm,
      async sign() {
        throw new Error(`PQC provider not yet enabled: ${algorithm}`);
      },
      async verify() {
        throw new Error(`PQC provider not yet enabled: ${algorithm}`);
      }
    };
  }

  const PROVIDERS = Object.freeze({
    [ALG_HMAC_SHA256]: hmacSha256Provider,
    [ALG_ML_DSA_65]: createPqcStubProvider(ALG_ML_DSA_65),
    [ALG_ML_KEM_768_AES_GCM]: createPqcStubProvider(ALG_ML_KEM_768_AES_GCM)
  });

  function isPqcStubAlgorithm(alg) {
    return alg === ALG_ML_DSA_65 || alg === ALG_ML_KEM_768_AES_GCM;
  }

  function getProvider(alg) {
    if (!Object.prototype.hasOwnProperty.call(PROVIDERS, alg)) {
      throw new Error(`Unsupported algorithm: ${alg}`);
    }
    return PROVIDERS[alg];
  }

  function createNonceReplayCache({ maxSize = DEFAULT_MAX_NONCES, initialNonces = [] } = {}) {
    const limit = Math.max(1, Math.trunc(Number(maxSize) || DEFAULT_MAX_NONCES));
    const seen = new Set();

    function trimToLimit() {
      while (seen.size > limit) {
        const oldest = seen.values().next().value;
        seen.delete(oldest);
      }
    }

    function seed(nonces) {
      if (!Array.isArray(nonces)) return;
      for (const raw of nonces) {
        const clean = String(raw || "").trim();
        if (clean) {
          seen.delete(clean);
          seen.add(clean);
        }
      }
      trimToLimit();
    }

    if (initialNonces.length > 0) {
      seed(initialNonces);
    }

    return {
      has(nonce) {
        return seen.has(String(nonce || "").trim());
      },
      checkAndRecord(nonce) {
        const clean = String(nonce || "").trim();
        if (!clean || seen.has(clean)) {
          return false;
        }
        seen.add(clean);
        trimToLimit();
        return true;
      },
      seed,
      snapshot() {
        return Array.from(seen);
      },
      clear() {
        seen.clear();
      },
      get size() {
        return seen.size;
      }
    };
  }

  async function signEnvelope(payload, secret, { alg = ALG_HMAC_SHA256, nowMs = Date.now(), nonce = null } = {}) {
    if (!payload || typeof payload !== "object" || Array.isArray(payload)) {
      throw new Error("Envelope payload must be a plain object.");
    }
    const provider = getProvider(alg);
    const ts = Math.trunc(Number(nowMs));
    if (!Number.isFinite(ts) || ts <= 0) {
      throw new Error("Invalid envelope timestamp.");
    }
    const effNonce = nonce === null || nonce === undefined ? generateNonceHex() : String(nonce).trim();
    if (!NONCE_REGEX.test(effNonce)) {
      throw new Error("Invalid nonce format.");
    }

    const payloadJson = canonicalJson(payload);
    const canonicalInput = `${ENVELOPE_VERSION}|${alg}|${ts}|${effNonce}|${payloadJson}`;
    const sig = await provider.sign(encoder.encode(canonicalInput), secret);

    return canonicalJson({
      v: ENVELOPE_VERSION,
      alg,
      ts,
      nonce: effNonce,
      payload,
      sig
    });
  }

  async function verifyEnvelope(
    envelopeInput,
    secret,
    { replayCache = null, nowMs = Date.now(), maxClockSkewMs = MAX_CLOCK_SKEW_MS } = {}
  ) {
    const cleanSecret = String(secret ?? "").trim();
    if (!cleanSecret) {
      return { valid: false, reason: "Secret/PIN is not configured" };
    }

    let obj = envelopeInput;
    if (typeof envelopeInput === "string") {
      const trimmed = envelopeInput.trim();
      if (!trimmed.startsWith("{")) {
        return { valid: false, reason: "Envelope is not JSON" };
      }
      try {
        obj = JSON.parse(trimmed);
      } catch (_) {
        return { valid: false, reason: "Malformed JSON envelope" };
      }
    }

    if (!obj || typeof obj !== "object" || Array.isArray(obj)) {
      return { valid: false, reason: "Invalid envelope object" };
    }

    if (typeof obj.v !== "number" || !Number.isInteger(obj.v)) {
      return { valid: false, reason: "Invalid envelope version" };
    }
    if (obj.v !== ENVELOPE_VERSION) {
      return { valid: false, reason: `Unsupported envelope version: ${obj.v}` };
    }

    if (typeof obj.alg !== "string" || !obj.alg.trim()) {
      return { valid: false, reason: "Missing algorithm" };
    }
    const alg = obj.alg.trim();
    if (isPqcStubAlgorithm(alg)) {
      return { valid: false, alg, reason: `PQC provider not yet enabled: ${alg}` };
    }
    let provider;
    try {
      provider = getProvider(alg);
    } catch (_) {
      return { valid: false, alg, reason: `Unsupported algorithm: ${alg}` };
    }

    if (typeof obj.ts !== "number" || !Number.isInteger(obj.ts) || obj.ts <= 0) {
      return { valid: false, alg, reason: "Invalid envelope timestamp" };
    }
    const ts = obj.ts;
    if (Math.abs(Number(nowMs) - ts) > maxClockSkewMs) {
      return { valid: false, alg, ts, reason: "Envelope timestamp outside clock skew window" };
    }

    if (typeof obj.nonce !== "string" || !NONCE_REGEX.test(obj.nonce.trim())) {
      return { valid: false, alg, ts, reason: "Invalid envelope nonce" };
    }
    const nonce = obj.nonce.trim();

    if (!obj.payload || typeof obj.payload !== "object" || Array.isArray(obj.payload)) {
      return { valid: false, alg, ts, nonce, reason: "Missing envelope payload object" };
    }

    if (typeof obj.sig !== "string" || !HEX_SIG_REGEX.test(obj.sig.trim())) {
      return { valid: false, alg, ts, nonce, reason: "Invalid signature format" };
    }
    const sig = obj.sig.trim();

    const payloadJson = canonicalJson(obj.payload);
    const canonicalInput = `${ENVELOPE_VERSION}|${alg}|${ts}|${nonce}|${payloadJson}`;
    let sigOk = false;
    try {
      sigOk = await provider.verify(encoder.encode(canonicalInput), sig, cleanSecret);
    } catch (err) {
      return { valid: false, alg, ts, nonce, reason: err && err.message ? err.message : "Verification error" };
    }
    if (!sigOk) {
      return { valid: false, alg, ts, nonce, reason: "Invalid cryptographic signature" };
    }

    if (replayCache && !replayCache.checkAndRecord(nonce)) {
      return { valid: false, alg, ts, nonce, reason: "Replay detected: duplicate nonce" };
    }

    return {
      valid: true,
      payload: obj.payload,
      alg,
      ts,
      nonce,
      reason: "OK"
    };
  }

  return {
    ENVELOPE_VERSION,
    ALG_HMAC_SHA256,
    ALG_ML_DSA_65,
    ALG_ML_KEM_768_AES_GCM,
    SUPPORTED_ALGORITHMS,
    REGISTERED_ALGORITHMS,
    PBKDF2_SALT,
    PBKDF2_ITERATIONS,
    KEY_BITS,
    NONCE_BYTES,
    MAX_CLOCK_SKEW_MS,
    PROVIDERS,
    canonicalJson,
    sha256Hex,
    constantTimeEqualBytes,
    constantTimeEqualSecrets,
    deriveHmacKey,
    clearKeyCache,
    generateNonceHex,
    getProvider,
    isPqcStubAlgorithm,
    createNonceReplayCache,
    signEnvelope,
    verifyEnvelope
  };
}));

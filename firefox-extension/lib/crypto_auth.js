(function (root, factory) {
  if (typeof module === "object" && module.exports) {
    module.exports = factory(require("./theatres.js"));
  } else {
    root.DistrictCryptoAuth = factory(root.DistrictTheatres || null);
  }
}(typeof globalThis !== "undefined" ? globalThis : this, function (theatresMod) {
  "use strict";

  const ENVELOPE_VERSION_V1 = 1;
  const ENVELOPE_VERSION_V2 = 2;
  const ENVELOPE_VERSION = ENVELOPE_VERSION_V2;

  const ALG_AES_GCM_HMAC_SHA256 = "AES-256-GCM+HMAC-SHA256";
  const ALG_HMAC_SHA256 = "HMAC-SHA256";
  const ALG_ML_DSA_65 = "ML-DSA-65";
  const ALG_ML_KEM_768_AES_GCM = "ML-KEM-768+AES-256-GCM";

  const SUPPORTED_ALGORITHMS = Object.freeze([
    ALG_AES_GCM_HMAC_SHA256,
    ALG_HMAC_SHA256
  ]);
  const ALLOWED_VERIFY_ALGORITHMS = Object.freeze([
    ALG_AES_GCM_HMAC_SHA256,
    ALG_HMAC_SHA256
  ]);
  const REGISTERED_ALGORITHMS = Object.freeze([
    ALG_AES_GCM_HMAC_SHA256,
    ALG_HMAC_SHA256,
    ALG_ML_DSA_65,
    ALG_ML_KEM_768_AES_GCM
  ]);

  const KEY_PREFIX = "dtk_";
  const PBKDF2_SALT = "district-ticket-watcher-v1";
  const PBKDF2_ITERATIONS = 100000;
  const KEY_BITS = 256;
  const KEY_BYTES = 32;
  const NONCE_BYTES = 16;
  const IV_BYTES = 12;
  const GCM_TAG_BYTES = 16;
  const MAX_CLOCK_SKEW_MS = 180000;
  const MAX_KEY_CACHE_SIZE = 16;
  const DEFAULT_MAX_NONCES = 256;

  const MASTER_KEY_REGEX = /^dtk_([0-9a-fA-F]{64})$/i;
  const NONCE_REGEX = /^[A-Za-z0-9_-]{16,128}$/;
  const IV_HEX_REGEX = /^[0-9a-fA-F]{24}$/;
  const HEX_SIG_REGEX = /^[0-9a-fA-F]{64}$/;
  const CTX_HEX_REGEX = /^[0-9a-fA-F]{16}$/;
  const BASE64_REGEX = /^[A-Za-z0-9+/]+={0,2}$/;

  const encoder = new TextEncoder();
  const decoder = new TextDecoder("utf-8", { fatal: true });
  const keyCache = new Map();
  const v2SubkeyCache = new Map();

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
    if (typeof hex !== "string" || hex.length % 2 !== 0 || !/^[0-9a-fA-F]*$/.test(hex)) return null;
    const out = new Uint8Array(hex.length / 2);
    for (let i = 0; i < out.length; i++) {
      const byteVal = parseInt(hex.slice(i * 2, i * 2 + 2), 16);
      if (Number.isNaN(byteVal)) return null;
      out[i] = byteVal;
    }
    return out;
  }

  function bytesToBase64(bytes) {
    if (typeof btoa === "function") {
      let binary = "";
      const chunkSize = 0x8000;
      for (let i = 0; i < bytes.length; i += chunkSize) {
        const chunk = bytes.subarray(i, i + chunkSize);
        binary += String.fromCharCode.apply(null, chunk);
      }
      return btoa(binary);
    }
    if (typeof Buffer === "function") {
      return Buffer.from(bytes).toString("base64");
    }
    throw new Error("Base64 encoder unavailable.");
  }

  function base64ToBytes(b64) {
    if (typeof b64 !== "string") return null;
    const clean = b64.trim();
    if (!clean || clean.length % 4 !== 0 || !BASE64_REGEX.test(clean)) {
      return null;
    }
    try {
      if (typeof atob === "function") {
        const binary = atob(clean);
        const out = new Uint8Array(binary.length);
        for (let i = 0; i < binary.length; i++) {
          out[i] = binary.charCodeAt(i);
        }
        return out;
      }
      if (typeof Buffer === "function") {
        return new Uint8Array(Buffer.from(clean, "base64"));
      }
    } catch (_) {
      return null;
    }
    return null;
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
    const bytes = input instanceof Uint8Array ? input : encoder.encode(String(input ?? ""));
    const digest = await webCrypto.subtle.digest("SHA-256", bytes);
    return bytesToHex(new Uint8Array(digest));
  }

  async function computeContextTag(topic = null, channel = null) {
    const cleanTopic = String(topic ?? "").trim();
    const cleanChannel = String(channel ?? "").trim();
    if (!cleanTopic && !cleanChannel) {
      return null;
    }
    const digestHex = await sha256Hex(`ctx-v2|${cleanTopic}|${cleanChannel}`);
    return digestHex.slice(0, 16);
  }

  async function constantTimeEqualSecrets(candidate, expected) {
    const [aHex, bHex] = await Promise.all([
      sha256Hex(normalizeAuthKey(candidate)),
      sha256Hex(normalizeAuthKey(expected))
    ]);
    const aBytes = hexToBytes(aHex);
    const bBytes = hexToBytes(bHex);
    return Boolean(aBytes && bBytes && constantTimeEqualBytes(aBytes, bBytes));
  }

  function isMasterKeyFormat(secret) {
    return MASTER_KEY_REGEX.test(String(secret ?? "").trim());
  }

  function normalizeAuthKey(secret) {
    const clean = String(secret ?? "").trim();
    const match = MASTER_KEY_REGEX.exec(clean);
    if (match) {
      return `${KEY_PREFIX}${match[1].toLowerCase()}`;
    }
    return clean;
  }

  function generateAuthKey() {
    const webCrypto = getWebCrypto();
    const bytes = new Uint8Array(KEY_BYTES);
    webCrypto.getRandomValues(bytes);
    return `${KEY_PREFIX}${bytesToHex(bytes)}`;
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

  async function deriveMasterKeyBytes(secret) {
    const clean = normalizeAuthKey(secret);
    if (!clean) {
      throw new Error("Auth key / secret cannot be blank.");
    }

    const match = MASTER_KEY_REGEX.exec(clean);
    if (match) {
      const rawBytes = hexToBytes(match[1]);
      if (!rawBytes || rawBytes.length !== KEY_BYTES) {
        throw new Error("Invalid 256-bit master key.");
      }
      return rawBytes;
    }

    const webCrypto = getWebCrypto();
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
    return new Uint8Array(derivedBits);
  }

  async function deriveHmacKey(secret) {
    const clean = normalizeAuthKey(secret);
    if (!clean) {
      throw new Error("Auth key / secret cannot be blank.");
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
      const masterBytes = await deriveMasterKeyBytes(clean);
      return webCrypto.subtle.importKey(
        "raw",
        masterBytes,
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

  async function deriveSubkeysV2(secret) {
    const clean = normalizeAuthKey(secret);
    if (!clean) {
      throw new Error("Auth key / secret cannot be blank.");
    }
    const cacheKey = await sha256Hex(clean);
    if (v2SubkeyCache.has(cacheKey)) {
      const cached = v2SubkeyCache.get(cacheKey);
      v2SubkeyCache.delete(cacheKey);
      v2SubkeyCache.set(cacheKey, cached);
      return cached;
    }

    const webCrypto = getWebCrypto();
    const promise = (async () => {
      const masterBytes = await deriveMasterKeyBytes(clean);
      const prfKey = await webCrypto.subtle.importKey(
        "raw",
        masterBytes,
        { name: "HMAC", hash: "SHA-256" },
        false,
        ["sign"]
      );
      const [encRaw, macRaw, fpDigest] = await Promise.all([
        webCrypto.subtle.sign("HMAC", prfKey, encoder.encode("enc-v2")),
        webCrypto.subtle.sign("HMAC", prfKey, encoder.encode("mac-v2")),
        webCrypto.subtle.digest("SHA-256", masterBytes)
      ]);
      const [encKey, macKey] = await Promise.all([
        webCrypto.subtle.importKey("raw", encRaw, { name: "AES-GCM", length: 256 }, false, ["encrypt", "decrypt"]),
        webCrypto.subtle.importKey("raw", macRaw, { name: "HMAC", hash: "SHA-256" }, false, ["sign", "verify"])
      ]);
      const shaHex = bytesToHex(new Uint8Array(fpDigest));
      return { encKey, macKey, shaHex };
    })();

    v2SubkeyCache.set(cacheKey, promise);
    if (v2SubkeyCache.size > MAX_KEY_CACHE_SIZE) {
      const oldest = v2SubkeyCache.keys().next().value;
      v2SubkeyCache.delete(oldest);
    }

    try {
      return await promise;
    } catch (err) {
      v2SubkeyCache.delete(cacheKey);
      throw err;
    }
  }

  async function keyFingerprint(secret, shaPrefixLen = 8) {
    const clean = normalizeAuthKey(secret);
    if (!clean) {
      return { last4: "", sha256Prefix: "", masked: "", display: "Not paired" };
    }
    const { shaHex } = await deriveSubkeysV2(clean);
    const sha256Prefix = shaHex.slice(0, Math.max(4, Math.trunc(shaPrefixLen)));
    const last4 = clean.length >= 4 ? clean.slice(-4) : clean;
    const masked = `••••${last4}`;
    return {
      last4,
      sha256Prefix,
      masked,
      display: `Paired Key: ${masked} (SHA-256: ${sha256Prefix})`
    };
  }

  function isStrictHttpsUrlSafe(url) {
    if (theatresMod && typeof theatresMod.isStrictHttpsUrl === "function") {
      return theatresMod.isStrictHttpsUrl(url);
    }
    const clean = String(url ?? "").trim();
    if (!clean || !/^https:\/\//i.test(clean) || /\s|\\/.test(clean)) return false;
    const authMatch = clean.match(/^[a-zA-Z][a-zA-Z0-9+.-]*:\/\/([^/?#]*)/);
    if (authMatch && authMatch[1].includes("@")) return false;
    try {
      const parsed = new URL(clean);
      if (parsed.protocol !== "https:" || !parsed.hostname) return false;
      if (parsed.port !== "") {
        const portNum = Number(parsed.port);
        if (!Number.isInteger(portNum) || portNum < 1 || portNum > 65535) return false;
      }
      return !parsed.username && !parsed.password;
    } catch (_) {
      return false;
    }
  }

  function isValidNtfyTokenSafe(raw) {
    if (theatresMod && typeof theatresMod.isValidNtfyToken === "function") {
      return theatresMod.isValidNtfyToken(raw);
    }
    const clean = String(raw ?? "").trim();
    if (!clean) return false;
    // eslint-disable-next-line no-control-regex
    return clean.length <= 512 && !/[\s\x00-\x1f\x7f]/.test(clean);
  }

  function parsePairingPayload(rawText) {
    const clean = String(rawText ?? "").trim();
    if (!clean) {
      throw new Error("Pairing payload cannot be empty.");
    }
    if (MASTER_KEY_REGEX.test(clean)) {
      return { v: ENVELOPE_VERSION_V2, topic: null, key: normalizeAuthKey(clean), server: null, ntfyToken: null };
    }
    if (!clean.startsWith("{")) {
      throw new Error("Expected pairing JSON object or dtk_<64-hex> key.");
    }
    let obj;
    try {
      obj = JSON.parse(clean);
    } catch (_) {
      throw new Error("Malformed pairing JSON.");
    }
    if (!obj || typeof obj !== "object" || Array.isArray(obj)) {
      throw new Error("Pairing payload must be a JSON object.");
    }
    const rawKey = obj.key || obj.auth_key || obj.authKey || obj.remote_pin || obj.remotePin || "";
    if (typeof rawKey !== "string" || !rawKey.trim()) {
      throw new Error("Pairing JSON is missing 'key'.");
    }
    const key = normalizeAuthKey(rawKey);
    if (!MASTER_KEY_REGEX.test(key)) {
      throw new Error("Pairing JSON 'key' must be a valid dtk_<64-hex> 256-bit key.");
    }
    const rawTopic = obj.topic || obj.ntfy_topic || obj.ntfyTopic;
    const topic = typeof rawTopic === "string" && rawTopic.trim() ? rawTopic.trim() : null;
    const rawServer = obj.server || obj.ntfy_server || obj.ntfyServer;
    const server = typeof rawServer === "string" && rawServer.trim() ? rawServer.trim().replace(/\/+$/, "") : null;
    if (server !== null && !isStrictHttpsUrlSafe(server)) {
      throw new Error("Pairing JSON 'server' must use https://.");
    }
    const rawNtfyToken = obj.ntfy_token !== undefined ? obj.ntfy_token : obj.ntfyToken;
    let ntfyToken = null;
    if (rawNtfyToken !== undefined && rawNtfyToken !== null) {
      if (typeof rawNtfyToken !== "string") {
        throw new Error("Pairing JSON 'ntfy_token' must be a string.");
      }
      const trimmedToken = rawNtfyToken.trim();
      if (trimmedToken) {
        if (!isValidNtfyTokenSafe(trimmedToken)) {
          throw new Error("Pairing JSON 'ntfy_token' contains invalid characters.");
        }
        ntfyToken = trimmedToken;
      }
    }
    const rawV = obj.v !== undefined ? obj.v : ENVELOPE_VERSION_V2;
    if (typeof rawV !== "number" || !Number.isInteger(rawV) || (rawV !== 1 && rawV !== 2)) {
      throw new Error(`Unsupported pairing version: ${rawV}`);
    }
    return { v: rawV, topic, key, server, ntfyToken };
  }

  function clearKeyCache() {
    keyCache.clear();
    v2SubkeyCache.clear();
  }

  function generateNonceHex() {
    const webCrypto = getWebCrypto();
    const bytes = new Uint8Array(NONCE_BYTES);
    webCrypto.getRandomValues(bytes);
    return bytesToHex(bytes);
  }

  function generateIvHex() {
    const webCrypto = getWebCrypto();
    const bytes = new Uint8Array(IV_BYTES);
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

  const aesGcmHmacSha256Provider = {
    algorithm: ALG_AES_GCM_HMAC_SHA256,
    async sign(messageBytes, secret) {
      const webCrypto = getWebCrypto();
      const { macKey } = await deriveSubkeysV2(secret);
      const sigBuf = await webCrypto.subtle.sign("HMAC", macKey, messageBytes);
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
      const { macKey } = await deriveSubkeysV2(secret);
      const expectedBuf = await webCrypto.subtle.sign("HMAC", macKey, messageBytes);
      return constantTimeEqualBytes(new Uint8Array(expectedBuf), actualBytes);
    },
    async encryptPayload(plaintextBytes, secret, ivBytes, aadBytes) {
      const webCrypto = getWebCrypto();
      const { encKey } = await deriveSubkeysV2(secret);
      const ctBuf = await webCrypto.subtle.encrypt(
        { name: "AES-GCM", iv: ivBytes, additionalData: aadBytes, tagLength: 128 },
        encKey,
        plaintextBytes
      );
      return bytesToBase64(new Uint8Array(ctBuf));
    },
    async decryptPayload(ctB64, secret, ivBytes, aadBytes) {
      const ctBytes = base64ToBytes(ctB64);
      if (!ctBytes || ctBytes.length < GCM_TAG_BYTES) {
        throw new Error("Ciphertext invalid or shorter than GCM tag.");
      }
      const webCrypto = getWebCrypto();
      const { encKey } = await deriveSubkeysV2(secret);
      const ptBuf = await webCrypto.subtle.decrypt(
        { name: "AES-GCM", iv: ivBytes, additionalData: aadBytes, tagLength: 128 },
        encKey,
        ctBytes
      );
      return new Uint8Array(ptBuf);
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
    [ALG_AES_GCM_HMAC_SHA256]: aesGcmHmacSha256Provider,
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

  async function signEnvelope(
    payload,
    secret,
    { alg = null, nowMs = Date.now(), nonce = null, iv = null, version = null, topic = null, channel = null } = {}
  ) {
    if (!payload || typeof payload !== "object" || Array.isArray(payload)) {
      throw new Error("Envelope payload must be a plain object.");
    }

    const effAlg = alg !== null && alg !== undefined
      ? alg
      : (version === ENVELOPE_VERSION_V1 ? ALG_HMAC_SHA256 : ALG_AES_GCM_HMAC_SHA256);
    const effVersion = version !== null && version !== undefined
      ? version
      : (effAlg === ALG_HMAC_SHA256 ? ENVELOPE_VERSION_V1 : ENVELOPE_VERSION_V2);

    const provider = getProvider(effAlg);
    const ts = Math.trunc(Number(nowMs));
    if (!Number.isFinite(ts) || ts <= 0) {
      throw new Error("Invalid envelope timestamp.");
    }
    const effNonce = nonce === null || nonce === undefined ? generateNonceHex() : String(nonce).trim();
    if (!NONCE_REGEX.test(effNonce)) {
      throw new Error("Invalid nonce format.");
    }
    const ctxTag = await computeContextTag(topic, channel);

    if (isPqcStubAlgorithm(effAlg)) {
      await provider.sign(new Uint8Array(0), secret);
    }

    if (effVersion === ENVELOPE_VERSION_V1) {
      if (effAlg !== ALG_HMAC_SHA256) {
        throw new Error(`Algorithm ${effAlg} is incompatible with v1 envelope.`);
      }
      const payloadJson = canonicalJson(payload);
      const canonicalInput = ctxTag
        ? `${ENVELOPE_VERSION_V1}|${effAlg}|${ts}|${effNonce}|${ctxTag}|${payloadJson}`
        : `${ENVELOPE_VERSION_V1}|${effAlg}|${ts}|${effNonce}|${payloadJson}`;
      const sig = await provider.sign(encoder.encode(canonicalInput), secret);
      const envV1 = {
        v: ENVELOPE_VERSION_V1,
        alg: effAlg,
        ts,
        nonce: effNonce,
        payload,
        sig
      };
      if (ctxTag !== null) {
        envV1.ctx = ctxTag;
      }
      return canonicalJson(envV1);
    }

    if (effVersion !== ENVELOPE_VERSION_V2 || effAlg !== ALG_AES_GCM_HMAC_SHA256) {
      throw new Error(`Unsupported envelope version/algorithm combination: v=${effVersion}, alg=${effAlg}`);
    }

    const effIv = iv === null || iv === undefined ? generateIvHex() : String(iv).trim().toLowerCase();
    if (!IV_HEX_REGEX.test(effIv)) {
      throw new Error("Invalid AES-GCM IV format (expected 24 hex chars).");
    }
    const ivBytes = hexToBytes(effIv);
    const payloadJson = canonicalJson(payload);
    const aad = encoder.encode(
      ctxTag
        ? `${ENVELOPE_VERSION_V2}|${effAlg}|${ts}|${effNonce}|${ctxTag}`
        : `${ENVELOPE_VERSION_V2}|${effAlg}|${ts}|${effNonce}`
    );
    const ctB64 = await provider.encryptPayload(encoder.encode(payloadJson), secret, ivBytes, aad);
    const macInput = ctxTag
      ? `${ENVELOPE_VERSION_V2}|${effAlg}|${ts}|${effNonce}|${effIv}|${ctB64}|${ctxTag}`
      : `${ENVELOPE_VERSION_V2}|${effAlg}|${ts}|${effNonce}|${effIv}|${ctB64}`;
    const sig = await provider.sign(encoder.encode(macInput), secret);

    const envV2 = {
      v: ENVELOPE_VERSION_V2,
      alg: effAlg,
      ts,
      nonce: effNonce,
      iv: effIv,
      ct: ctB64,
      sig
    };
    if (ctxTag !== null) {
      envV2.ctx = ctxTag;
    }
    return canonicalJson(envV2);
  }

  async function verifyEnvelope(
    envelopeInput,
    secret,
    {
      replayCache = null,
      nowMs = Date.now(),
      maxClockSkewMs = MAX_CLOCK_SKEW_MS,
      strictV2Only = null,
      rejectLegacyV1 = null,
      expectedTopic = null,
      expectedChannel = null,
      requireContextBinding = false
    } = {}
  ) {
    const cleanSecret = normalizeAuthKey(secret);
    if (!cleanSecret) {
      return { valid: false, reason: "Auth key is not configured" };
    }

    let effectiveStrictV2;
    if (typeof rejectLegacyV1 === "boolean") {
      effectiveStrictV2 = rejectLegacyV1;
    } else if (typeof strictV2Only === "boolean") {
      effectiveStrictV2 = strictV2Only;
    } else {
      effectiveStrictV2 = isMasterKeyFormat(cleanSecret);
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
    const v = obj.v;
    if (v !== ENVELOPE_VERSION_V1 && v !== ENVELOPE_VERSION_V2) {
      return { valid: false, reason: `Unsupported envelope version: ${v}` };
    }
    if (effectiveStrictV2 && v !== ENVELOPE_VERSION_V2) {
      return {
        valid: false,
        version: v,
        reason: "Legacy v1 unencrypted envelope rejected (strict v2-only mode active)"
      };
    }

    if (typeof obj.alg !== "string" || !obj.alg.trim()) {
      return { valid: false, version: v, reason: "Missing algorithm" };
    }
    const alg = obj.alg.trim();
    if (alg.toLowerCase() === "none") {
      return { valid: false, alg, version: v, reason: "Algorithm 'none' is forbidden" };
    }
    if (isPqcStubAlgorithm(alg)) {
      return { valid: false, alg, version: v, reason: `PQC provider not yet enabled: ${alg}` };
    }
    if (!ALLOWED_VERIFY_ALGORITHMS.includes(alg)) {
      return { valid: false, alg, version: v, reason: `Unsupported algorithm: ${alg}` };
    }
    const provider = getProvider(alg);

    if (v === ENVELOPE_VERSION_V2 && alg !== ALG_AES_GCM_HMAC_SHA256) {
      return { valid: false, alg, version: v, reason: `Algorithm ${alg} requires v1 envelope` };
    }
    if (v === ENVELOPE_VERSION_V1 && alg !== ALG_HMAC_SHA256) {
      return { valid: false, alg, version: v, reason: `Algorithm ${alg} requires v2 envelope` };
    }

    let ctxTag = null;
    if (obj.ctx !== undefined && obj.ctx !== null) {
      if (typeof obj.ctx !== "string" || !CTX_HEX_REGEX.test(obj.ctx.trim())) {
        return { valid: false, alg, version: v, reason: "Invalid envelope context tag" };
      }
      ctxTag = obj.ctx.trim().toLowerCase();
    }

    const expectedCtx = await computeContextTag(expectedTopic, expectedChannel);
    if (expectedCtx !== null) {
      if (ctxTag === null) {
        if (requireContextBinding) {
          return { valid: false, alg, version: v, reason: "Missing required envelope context binding" };
        }
      } else if (!constantTimeEqualBytes(hexToBytes(ctxTag), hexToBytes(expectedCtx))) {
        return { valid: false, alg, version: v, ctx: ctxTag, reason: "Envelope context binding mismatch (topic/channel)" };
      }
    } else if (requireContextBinding && ctxTag === null) {
      return { valid: false, alg, version: v, reason: "Missing required envelope context binding" };
    }

    if (typeof obj.ts !== "number" || !Number.isInteger(obj.ts) || obj.ts <= 0) {
      return { valid: false, alg, version: v, reason: "Invalid envelope timestamp" };
    }
    const ts = obj.ts;
    const effNowMs = Number(nowMs);
    const effSkewMs = Number(maxClockSkewMs);
    if (!Number.isFinite(effNowMs) || !Number.isFinite(effSkewMs) || effSkewMs < 0 || Math.abs(effNowMs - ts) > effSkewMs) {
      return { valid: false, alg, ts, version: v, reason: "Envelope timestamp outside clock skew window" };
    }

    if (typeof obj.nonce !== "string" || !NONCE_REGEX.test(obj.nonce.trim())) {
      return { valid: false, alg, ts, version: v, reason: "Invalid envelope nonce" };
    }
    const nonce = obj.nonce.trim();

    if (typeof obj.sig !== "string" || !HEX_SIG_REGEX.test(obj.sig.trim())) {
      return { valid: false, alg, ts, nonce, version: v, reason: "Invalid signature format" };
    }
    const sig = obj.sig.trim();

    let payloadObj;
    if (v === ENVELOPE_VERSION_V1) {
      if (!obj.payload || typeof obj.payload !== "object" || Array.isArray(obj.payload)) {
        return { valid: false, alg, ts, nonce, version: v, reason: "Missing envelope payload object" };
      }
      const payloadJson = canonicalJson(obj.payload);
      const canonicalInput = ctxTag
        ? `${ENVELOPE_VERSION_V1}|${alg}|${ts}|${nonce}|${ctxTag}|${payloadJson}`
        : `${ENVELOPE_VERSION_V1}|${alg}|${ts}|${nonce}|${payloadJson}`;
      let sigOk = false;
      try {
        sigOk = await provider.verify(encoder.encode(canonicalInput), sig, cleanSecret);
      } catch (err) {
        return { valid: false, alg, ts, nonce, version: v, reason: err && err.message ? err.message : "Verification error" };
      }
      if (!sigOk) {
        return { valid: false, alg, ts, nonce, version: v, reason: "Invalid cryptographic signature" };
      }
      payloadObj = obj.payload;
    } else {
      if (typeof obj.iv !== "string" || !IV_HEX_REGEX.test(obj.iv.trim())) {
        return { valid: false, alg, ts, nonce, version: v, reason: "Invalid AES-GCM IV" };
      }
      const iv = obj.iv.trim();
      const ivBytes = hexToBytes(iv);
      if (!ivBytes) {
        return { valid: false, alg, ts, nonce, version: v, reason: "Invalid AES-GCM IV" };
      }
      if (typeof obj.ct !== "string" || !obj.ct.trim()) {
        return { valid: false, alg, ts, nonce, version: v, reason: "Missing ciphertext" };
      }
      const ctB64 = obj.ct.trim();

      const macInput = ctxTag
        ? `${ENVELOPE_VERSION_V2}|${alg}|${ts}|${nonce}|${iv}|${ctB64}|${ctxTag}`
        : `${ENVELOPE_VERSION_V2}|${alg}|${ts}|${nonce}|${iv}|${ctB64}`;
      let sigOk = false;
      try {
        sigOk = await provider.verify(encoder.encode(macInput), sig, cleanSecret);
      } catch (err) {
        return { valid: false, alg, ts, nonce, version: v, reason: err && err.message ? err.message : "Verification error" };
      }
      if (!sigOk) {
        return { valid: false, alg, ts, nonce, version: v, reason: "Invalid cryptographic signature" };
      }

      const aad = encoder.encode(
        ctxTag
          ? `${ENVELOPE_VERSION_V2}|${alg}|${ts}|${nonce}|${ctxTag}`
          : `${ENVELOPE_VERSION_V2}|${alg}|${ts}|${nonce}`
      );
      let plaintextBytes;
      try {
        plaintextBytes = await provider.decryptPayload(ctB64, cleanSecret, ivBytes, aad);
      } catch (_) {
        return { valid: false, alg, ts, nonce, version: v, reason: "AES-GCM decryption failed" };
      }
      let decrypted;
      try {
        decrypted = JSON.parse(decoder.decode(plaintextBytes));
      } catch (_) {
        return { valid: false, alg, ts, nonce, version: v, reason: "Decrypted payload is not valid JSON" };
      }
      if (!decrypted || typeof decrypted !== "object" || Array.isArray(decrypted)) {
        return { valid: false, alg, ts, nonce, version: v, reason: "Decrypted payload is not a JSON object" };
      }
      payloadObj = decrypted;
    }

    if (replayCache && !replayCache.checkAndRecord(nonce)) {
      return { valid: false, alg, ts, nonce, version: v, reason: "Replay detected: duplicate nonce" };
    }

    return {
      valid: true,
      payload: payloadObj,
      alg,
      ts,
      nonce,
      version: v,
      ctx: ctxTag || "",
      reason: "OK"
    };
  }

  return {
    ENVELOPE_VERSION,
    ENVELOPE_VERSION_V1,
    ENVELOPE_VERSION_V2,
    ALG_AES_GCM_HMAC_SHA256,
    ALG_HMAC_SHA256,
    ALG_ML_DSA_65,
    ALG_ML_KEM_768_AES_GCM,
    SUPPORTED_ALGORITHMS,
    ALLOWED_VERIFY_ALGORITHMS,
    REGISTERED_ALGORITHMS,
    KEY_PREFIX,
    PBKDF2_SALT,
    PBKDF2_ITERATIONS,
    KEY_BITS,
    KEY_BYTES,
    NONCE_BYTES,
    IV_BYTES,
    MAX_CLOCK_SKEW_MS,
    PROVIDERS,
    canonicalJson,
    sha256Hex,
    computeContextTag,
    constantTimeEqualBytes,
    constantTimeEqualSecrets,
    isMasterKeyFormat,
    normalizeAuthKey,
    generateAuthKey,
    deriveMasterKeyBytes,
    deriveHmacKey,
    deriveSubkeysV2,
    keyFingerprint,
    parsePairingPayload,
    clearKeyCache,
    generateNonceHex,
    generateIvHex,
    getProvider,
    isPqcStubAlgorithm,
    createNonceReplayCache,
    signEnvelope,
    verifyEnvelope
  };
}));

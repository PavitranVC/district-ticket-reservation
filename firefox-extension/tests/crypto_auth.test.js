const { describe, it } = require("node:test");
const assert = require("node:assert/strict");

const cryptoAuth = require("../lib/crypto_auth.js");

const TEST_MASTER_KEY = "dtk_0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef";
const GOLDEN_V2_ENV =
  '{"alg":"AES-256-GCM+HMAC-SHA256",' +
  '"ct":"osHBYTixLcvSe8X9i817zeLdnkvwQ+yemq3da/9/3OlaNKN/Tn179cy7KL5rofuTx8SlfCeIVB0Acf67at5aZWg5kqruFKfu5sqDXqUfR7xr7AHqfrNJR4x2jO3h514ABFOdrIUIl7lRGf4esbGBpDgefJiSRXDPtfPON4WH3OZnbFUD2+pS5N7UBQOBcnn9s5quhhiA1pgnQwsStT67hcaPnEJA",' +
  '"iv":"aabbccddeeff001122334455",' +
  '"nonce":"0123456789abcdef0123456789abcdef",' +
  '"sig":"d3b06402dd0704f046a018f4d9feb72cf9b54e0d0fdfaa7b8be8f6cd2093793e",' +
  '"ts":1797300000000,"v":2}';

describe("CryptoAuth v2 AES-256-GCM+HMAC-SHA256, 256-bit Master Keys, & PQC dispatch", () => {
  it("generates dtk_<64-hex> keys, computes fingerprints, and parses pairing payloads", async () => {
    const key = cryptoAuth.generateAuthKey();
    assert.equal(cryptoAuth.isMasterKeyFormat(key), true);
    assert.match(key, /^dtk_[0-9a-f]{64}$/);
    assert.equal(cryptoAuth.isMasterKeyFormat("482910"), false);

    const fp = await cryptoAuth.keyFingerprint(TEST_MASTER_KEY);
    assert.equal(fp.last4, "cdef");
    assert.equal(fp.sha256Prefix, "4884fdaa");
    assert.equal(fp.masked, "••••cdef");
    assert.match(fp.display, /Paired Key: ••••cdef \(SHA-256: 4884fdaa\)/);

    const parsedJson = cryptoAuth.parsePairingPayload(
      JSON.stringify({ v: 2, topic: "my-dune-topic", key: TEST_MASTER_KEY.toUpperCase() })
    );
    assert.equal(parsedJson.v, 2);
    assert.equal(parsedJson.topic, "my-dune-topic");
    assert.equal(parsedJson.key, TEST_MASTER_KEY);

    const parsedBare = cryptoAuth.parsePairingPayload(TEST_MASTER_KEY.toUpperCase());
    assert.equal(parsedBare.topic, null);
    assert.equal(parsedBare.key, TEST_MASTER_KEY);

    assert.throws(() => cryptoAuth.parsePairingPayload('{"v":2,"topic":"abc","key":"482910"}'), /dtk_/);
    assert.throws(
      () =>
        cryptoAuth.parsePairingPayload(
          JSON.stringify({ v: 2, topic: "abc", key: TEST_MASTER_KEY, server: "http://ntfy.sh" })
        ),
      /https:\/\//
    );
  });

  it("encrypts and verifies v2 AES-256-GCM+HMAC-SHA256 envelopes with zero plaintext leakage", async () => {
    cryptoAuth.clearKeyCache();
    const now = 1797300000000;
    const payload = {
      title: "SEAT LOCKED: Dune: Part Three (H15)",
      message: "Theatre: PVR Palazzo\nTier: ELITE ₹508",
      click: "https://www.district.in/checkout/abc",
      priority: 5,
      tags: ["rotating_light", "ticket"]
    };

    const envelopeJson = await cryptoAuth.signEnvelope(payload, TEST_MASTER_KEY, { nowMs: now });
    const envObj = JSON.parse(envelopeJson);
    assert.equal(envObj.v, 2);
    assert.equal(envObj.alg, "AES-256-GCM+HMAC-SHA256");
    assert.equal(envObj.ts, now);
    assert.match(envObj.nonce, /^[0-9a-f]{32}$/);
    assert.match(envObj.iv, /^[0-9a-f]{24}$/);
    assert.match(envObj.sig, /^[0-9a-f]{64}$/);
    assert.equal(envObj.payload, undefined);

    assert.equal(envelopeJson.includes("Dune"), false);
    assert.equal(envelopeJson.includes("Palazzo"), false);
    assert.equal(envelopeJson.includes("H15"), false);
    assert.equal(envelopeJson.includes("district.in"), false);

    // Canonical JSON preserves / and UTF-8 ₹ and sorts keys lexicographically
    const canonA = cryptoAuth.canonicalJson({ b: 2, a: "https://district.in/x", c: "₹508" });
    const canonB = cryptoAuth.canonicalJson({ c: "₹508", a: "https://district.in/x", b: 2 });
    assert.equal(canonA, canonB);
    assert.equal(canonA, '{"a":"https://district.in/x","b":2,"c":"₹508"}');

    const replayCache = cryptoAuth.createNonceReplayCache();
    const verified = await cryptoAuth.verifyEnvelope(envelopeJson, TEST_MASTER_KEY, {
      replayCache,
      nowMs: now + 5000
    });
    assert.equal(verified.valid, true);
    assert.equal(verified.version, 2);
    assert.equal(verified.payload.title, payload.title);
    assert.equal(verified.payload.click, payload.click);

    // Legacy PIN PBKDF2 fallback also works under v2
    const legacyEnv = await cryptoAuth.signEnvelope({ cmd: "STOP" }, "482910", { nowMs: now });
    const legacyVerified = await cryptoAuth.verifyEnvelope(legacyEnv, "482910", { nowMs: now });
    assert.equal(legacyVerified.valid, true);
    assert.equal(legacyVerified.payload.cmd, "STOP");
  });

  it("rejects tampered ciphertext, iv, invalid signatures, and wrong keys", async () => {
    const now = 1797300000000;
    const otherKey = "dtk_" + "ff".repeat(32);
    const envelopeJson = await cryptoAuth.signEnvelope(
      { cmd: "STOP", source: "android" },
      TEST_MASTER_KEY,
      { nowMs: now }
    );

    const tamperedCt = JSON.parse(envelopeJson);
    const firstChar = tamperedCt.ct[0] === "A" ? "B" : "A";
    tamperedCt.ct = firstChar + tamperedCt.ct.slice(1);
    const tamperedRes = await cryptoAuth.verifyEnvelope(JSON.stringify(tamperedCt), TEST_MASTER_KEY, { nowMs: now });
    assert.equal(tamperedRes.valid, false);
    assert.match(tamperedRes.reason, /signature/i);

    const tamperedIv = JSON.parse(envelopeJson);
    tamperedIv.iv = "00".repeat(12);
    assert.equal((await cryptoAuth.verifyEnvelope(JSON.stringify(tamperedIv), TEST_MASTER_KEY, { nowMs: now })).valid, false);

    const wrongKeyRes = await cryptoAuth.verifyEnvelope(envelopeJson, otherKey, { nowMs: now });
    assert.equal(wrongKeyRes.valid, false);
    assert.match(wrongKeyRes.reason, /signature/i);
  });

  it("enforces replay cache FIFO and 180_000 ms clock skew window", async () => {
    const now = 1797300000000;
    const cache = cryptoAuth.createNonceReplayCache({ maxSize: 2 });

    const env1 = await cryptoAuth.signEnvelope({ cmd: "STATUS" }, TEST_MASTER_KEY, { nowMs: now });
    const first = await cryptoAuth.verifyEnvelope(env1, TEST_MASTER_KEY, { replayCache: cache, nowMs: now + 1000 });
    assert.equal(first.valid, true);

    const replay = await cryptoAuth.verifyEnvelope(env1, TEST_MASTER_KEY, { replayCache: cache, nowMs: now + 2000 });
    assert.equal(replay.valid, false);
    assert.match(replay.reason, /Replay/i);

    // FIFO eviction test
    const env2 = await cryptoAuth.signEnvelope({ cmd: "PAUSE" }, TEST_MASTER_KEY, { nowMs: now });
    const env3 = await cryptoAuth.signEnvelope({ cmd: "RESUME" }, TEST_MASTER_KEY, { nowMs: now });
    assert.equal((await cryptoAuth.verifyEnvelope(env2, TEST_MASTER_KEY, { replayCache: cache, nowMs: now })).valid, true);
    assert.equal((await cryptoAuth.verifyEnvelope(env3, TEST_MASTER_KEY, { replayCache: cache, nowMs: now })).valid, true);
    assert.equal(cache.size, 2);
    assert.equal(cache.has(JSON.parse(env1).nonce), false);

    // Expired past & future skew rejection
    const expiredOld = await cryptoAuth.verifyEnvelope(env1, TEST_MASTER_KEY, { nowMs: now + 180001 });
    assert.equal(expiredOld.valid, false);
    assert.match(expiredOld.reason, /skew/i);

    const expiredFuture = await cryptoAuth.verifyEnvelope(env1, TEST_MASTER_KEY, { nowMs: now - 180001 });
    assert.equal(expiredFuture.valid, false);
    assert.match(expiredFuture.reason, /skew/i);
  });

  it("supports PQC-ready provider registry and rejects PQC stubs clearly", async () => {
    assert.deepEqual(cryptoAuth.SUPPORTED_ALGORITHMS, ["AES-256-GCM+HMAC-SHA256", "HMAC-SHA256"]);
    assert.ok(cryptoAuth.REGISTERED_ALGORITHMS.includes("ML-DSA-65"));
    assert.ok(cryptoAuth.REGISTERED_ALGORITHMS.includes("ML-KEM-768+AES-256-GCM"));

    await assert.rejects(
      () => cryptoAuth.signEnvelope({ msg: "hi" }, TEST_MASTER_KEY, { alg: "ML-DSA-65" }),
      /PQC provider not yet enabled/
    );
    await assert.rejects(
      () => cryptoAuth.getProvider("ML-KEM-768+AES-256-GCM").verify(new Uint8Array(4), "00", TEST_MASTER_KEY),
      /PQC provider not yet enabled/
    );

    const pqcVerify = await cryptoAuth.verifyEnvelope(
      {
        v: 2,
        alg: "ML-DSA-65",
        ts: 1797300000000,
        nonce: "0123456789abcdef0123456789abcdef",
        iv: "aabbccddeeff001122334455",
        ct: "AAAA",
        sig: "a".repeat(64)
      },
      TEST_MASTER_KEY,
      { nowMs: 1797300000000 }
    );
    assert.equal(pqcVerify.valid, false);
    assert.match(pqcVerify.reason, /PQC provider not yet enabled/);

    const unknownVerify = await cryptoAuth.verifyEnvelope(
      {
        v: 2,
        alg: "UNKNOWN-ALG",
        ts: 1797300000000,
        nonce: "0123456789abcdef0123456789abcdef",
        iv: "aabbccddeeff001122334455",
        ct: "AAAA",
        sig: "a".repeat(64)
      },
      TEST_MASTER_KEY,
      { nowMs: 1797300000000 }
    );
    assert.equal(unknownVerify.valid, false);
    assert.match(unknownVerify.reason, /Unsupported algorithm/);

    const noneVerify = await cryptoAuth.verifyEnvelope(
      {
        v: 2,
        alg: "none",
        ts: 1797300000000,
        nonce: "0123456789abcdef0123456789abcdef",
        iv: "aabbccddeeff001122334455",
        ct: "AAAA",
        sig: "a".repeat(64)
      },
      TEST_MASTER_KEY,
      { nowMs: 1797300000000 }
    );
    assert.equal(noneVerify.valid, false);
    assert.match(noneVerify.reason, /forbidden/i);
  });

  it("enforces strictV2Only for dtk_ keys and verifies topic/channel context binding", async () => {
    const now = 1797300000000;
    const v1WithMaster = await cryptoAuth.signEnvelope({ cmd: "STOP" }, TEST_MASTER_KEY, { version: 1, nowMs: now });
    const strictReject = await cryptoAuth.verifyEnvelope(v1WithMaster, TEST_MASTER_KEY, { nowMs: now });
    assert.equal(strictReject.valid, false);
    assert.match(strictReject.reason, /strict v2/i);

    const relaxedOk = await cryptoAuth.verifyEnvelope(v1WithMaster, TEST_MASTER_KEY, {
      nowMs: now,
      strictV2Only: false
    });
    assert.equal(relaxedOk.valid, true);

    const v1WithPin = await cryptoAuth.signEnvelope({ cmd: "STOP" }, "482910", { version: 1, nowMs: now });
    assert.equal(
      (await cryptoAuth.verifyEnvelope(v1WithPin, "482910", { nowMs: now, rejectLegacyV1: true })).valid,
      false
    );

    const bound = await cryptoAuth.signEnvelope(
      { title: "SEAT LOCKED", message: "G10" },
      TEST_MASTER_KEY,
      { nowMs: now, topic: "Secret-Dune-Topic", channel: "ntfy-alert" }
    );
    assert.equal(bound.includes("Secret-Dune-Topic"), false);
    assert.equal(bound.includes("ntfy-alert"), false);

    assert.equal(
      (
        await cryptoAuth.verifyEnvelope(bound, TEST_MASTER_KEY, {
          nowMs: now,
          expectedTopic: "Secret-Dune-Topic",
          expectedChannel: "ntfy-alert",
          requireContextBinding: true
        })
      ).valid,
      true
    );
    assert.equal(
      (
        await cryptoAuth.verifyEnvelope(bound, TEST_MASTER_KEY, {
          nowMs: now,
          expectedTopic: "Wrong-Topic",
          expectedChannel: "ntfy-alert"
        })
      ).valid,
      false
    );
    assert.equal(
      (
        await cryptoAuth.verifyEnvelope(bound, TEST_MASTER_KEY, {
          nowMs: now,
          expectedTopic: "Secret-Dune-Topic",
          expectedChannel: "remote-cmd"
        })
      ).valid,
      false
    );

    const tamperedCtx = JSON.parse(bound);
    tamperedCtx.ctx = "0".repeat(16);
    assert.equal((await cryptoAuth.verifyEnvelope(tamperedCtx, TEST_MASTER_KEY, { nowMs: now })).valid, false);
  });

  it("verifies secrets using constant-time byte comparison", async () => {
    assert.equal(await cryptoAuth.constantTimeEqualSecrets(TEST_MASTER_KEY, ` ${TEST_MASTER_KEY.toUpperCase()} `), true);
    assert.equal(await cryptoAuth.constantTimeEqualSecrets(TEST_MASTER_KEY, "dtk_" + "ff".repeat(32)), false);
  });

  it("matches cross-platform golden v2 and legacy v1 vectors with Python and Android", async () => {
    const payload = {
      title: "SEAT LOCKED",
      message: "PVR Palazzo ₹508",
      click: "https://www.district.in/checkout/abc",
      priority: 5,
      tags: ["rotating_light", "ticket"]
    };

    const signedV2 = await cryptoAuth.signEnvelope(
      payload,
      TEST_MASTER_KEY,
      {
        nowMs: 1797300000000,
        nonce: "0123456789abcdef0123456789abcdef",
        iv: "aabbccddeeff001122334455"
      }
    );
    assert.equal(signedV2, GOLDEN_V2_ENV);
    const verifiedV2 = await cryptoAuth.verifyEnvelope(GOLDEN_V2_ENV, TEST_MASTER_KEY, { nowMs: 1797300000000 });
    assert.equal(verifiedV2.valid, true);
    assert.equal(verifiedV2.version, 2);
    assert.equal(verifiedV2.payload.message, "PVR Palazzo ₹508");

    // Legacy v1 golden vector
    const goldenV1 =
      '{"alg":"HMAC-SHA256","nonce":"0123456789abcdef0123456789abcdef",' +
      '"payload":{"click":"https://www.district.in/checkout/abc",' +
      '"message":"PVR Palazzo ₹508","priority":5,' +
      '"tags":["rotating_light","ticket"],"title":"SEAT LOCKED"},' +
      '"sig":"047d02f3292acfe7f35ede429ed908c36d70dbb951bedc73169dacc081e22cd2",' +
      '"ts":1797300000000,"v":1}';

    const signedV1 = await cryptoAuth.signEnvelope(
      payload,
      "482910",
      { version: 1, nowMs: 1797300000000, nonce: "0123456789abcdef0123456789abcdef" }
    );
    assert.equal(signedV1, goldenV1);
    const verifiedV1 = await cryptoAuth.verifyEnvelope(goldenV1, "482910", { nowMs: 1797300000000 });
    assert.equal(verifiedV1.valid, true);
    assert.equal(verifiedV1.version, 1);
  });

  it("rejects NaN/negative clock skew, invalid hex, missing required ctx, and pairing server userinfo", async () => {
    const now = 1797300000000;
    const unbound = await cryptoAuth.signEnvelope({ title: "SEAT LOCKED" }, TEST_MASTER_KEY, { nowMs: now });
    assert.equal((await cryptoAuth.verifyEnvelope(unbound, TEST_MASTER_KEY, { nowMs: NaN })).valid, false);
    assert.equal((await cryptoAuth.verifyEnvelope(unbound, TEST_MASTER_KEY, { nowMs: now, maxClockSkewMs: NaN })).valid, false);
    assert.equal((await cryptoAuth.verifyEnvelope(unbound, TEST_MASTER_KEY, { nowMs: now, maxClockSkewMs: -1 })).valid, false);
    const missingCtx = await cryptoAuth.verifyEnvelope(unbound, TEST_MASTER_KEY, {
      nowMs: now,
      requireContextBinding: true
    });
    assert.equal(missingCtx.valid, false);
    assert.match(missingCtx.reason, /context/i);

    const badHexEnv = JSON.parse(unbound);
    badHexEnv.sig = "zz" + badHexEnv.sig.slice(2);
    assert.equal((await cryptoAuth.verifyEnvelope(badHexEnv, TEST_MASTER_KEY, { nowMs: now })).valid, false);
    const badIvEnv = JSON.parse(unbound);
    badIvEnv.iv = "gg" + badIvEnv.iv.slice(2);
    assert.equal((await cryptoAuth.verifyEnvelope(badIvEnv, TEST_MASTER_KEY, { nowMs: now })).valid, false);
    const badNonceEnv = JSON.parse(unbound);
    badNonceEnv.nonce = "xx" + badNonceEnv.nonce.slice(2);
    assert.equal((await cryptoAuth.verifyEnvelope(badNonceEnv, TEST_MASTER_KEY, { nowMs: now })).valid, false);
    const badCtxEnv = JSON.parse(unbound);
    badCtxEnv.ctx = "zz" + "0".repeat(14);
    assert.equal((await cryptoAuth.verifyEnvelope(badCtxEnv, TEST_MASTER_KEY, { nowMs: now })).valid, false);

    assert.throws(() =>
      cryptoAuth.parsePairingPayload(JSON.stringify({ v: 2, key: TEST_MASTER_KEY, server: "https://user@ntfy.sh" }))
    );
    assert.throws(() =>
      cryptoAuth.parsePairingPayload(JSON.stringify({ v: 2, key: TEST_MASTER_KEY, server: "https://@ntfy.sh" }))
    );
    assert.throws(() =>
      cryptoAuth.parsePairingPayload(JSON.stringify({ v: 2, key: TEST_MASTER_KEY, server: "https://ntfy.sh:0" }))
    );

    // Optional ntfy_token / ntfyToken support in PairingPayload (C2)
    const withToken = cryptoAuth.parsePairingPayload(
      JSON.stringify({ v: 2, topic: "priv", key: TEST_MASTER_KEY, server: "https://ntfy.example.com", ntfy_token: "  tk_abc123_XYZ  " })
    );
    assert.equal(withToken.ntfyToken, "tk_abc123_XYZ");
    const withCamelToken = cryptoAuth.parsePairingPayload(
      JSON.stringify({ v: 2, topic: "priv", key: TEST_MASTER_KEY, ntfyToken: "tk_camel99" })
    );
    assert.equal(withCamelToken.ntfyToken, "tk_camel99");
    const withoutToken = cryptoAuth.parsePairingPayload(
      JSON.stringify({ v: 2, topic: "priv", key: TEST_MASTER_KEY })
    );
    assert.equal(withoutToken.ntfyToken, null);
    assert.throws(
      () =>
        cryptoAuth.parsePairingPayload(
          JSON.stringify({ v: 2, key: TEST_MASTER_KEY, ntfy_token: "tk_bad\r\nX-Injected: 1" })
        ),
      (err) => !err.message.includes("tk_bad") && /invalid characters/i.test(err.message)
    );
    assert.throws(
      () => cryptoAuth.parsePairingPayload(JSON.stringify({ v: 2, key: TEST_MASTER_KEY, ntfy_token: 12345 })),
      /string/i
    );
  });
});

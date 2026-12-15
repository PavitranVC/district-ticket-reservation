const { describe, it } = require("node:test");
const assert = require("node:assert/strict");

const cryptoAuth = require("../lib/crypto_auth.js");

describe("CryptoAuth PBKDF2 + HMAC-SHA256 envelope & PQC dispatch", () => {
  it("signs and verifies v1 HMAC-SHA256 envelopes with deterministic canonical JSON", async () => {
    cryptoAuth.clearKeyCache();
    const now = 1797300000000;
    const payload = {
      title: "SEAT LOCKED: Dune: Part Three (H15)",
      message: "Theatre: PVR Palazzo\nTier: ELITE ₹508",
      click: "https://www.district.in/checkout/abc",
      priority: 5,
      tags: ["rotating_light", "ticket"]
    };

    const envelopeJson = await cryptoAuth.signEnvelope(payload, "482910", { nowMs: now });
    const envObj = JSON.parse(envelopeJson);
    assert.equal(envObj.v, 1);
    assert.equal(envObj.alg, "HMAC-SHA256");
    assert.equal(envObj.ts, now);
    assert.match(envObj.nonce, /^[0-9a-f]{32}$/);
    assert.match(envObj.sig, /^[0-9a-f]{64}$/);

    // Canonical JSON preserves / and UTF-8 ₹ and sorts keys lexicographically
    const canonA = cryptoAuth.canonicalJson({ b: 2, a: "https://district.in/x", c: "₹508" });
    const canonB = cryptoAuth.canonicalJson({ c: "₹508", a: "https://district.in/x", b: 2 });
    assert.equal(canonA, canonB);
    assert.equal(canonA, '{"a":"https://district.in/x","b":2,"c":"₹508"}');

    const replayCache = cryptoAuth.createNonceReplayCache();
    const verified = await cryptoAuth.verifyEnvelope(envelopeJson, "482910", {
      replayCache,
      nowMs: now + 5000
    });
    assert.equal(verified.valid, true);
    assert.equal(verified.payload.title, payload.title);
    assert.equal(verified.payload.click, payload.click);
  });

  it("rejects tampered payloads, invalid signatures, and wrong PINs", async () => {
    const now = 1797300000000;
    const envelopeJson = await cryptoAuth.signEnvelope(
      { cmd: "STOP", source: "android" },
      "482910",
      { nowMs: now }
    );

    const tampered = JSON.parse(envelopeJson);
    tampered.payload.cmd = "RESUME";
    const tamperedRes = await cryptoAuth.verifyEnvelope(JSON.stringify(tampered), "482910", { nowMs: now });
    assert.equal(tamperedRes.valid, false);
    assert.match(tamperedRes.reason, /signature/i);

    const wrongPinRes = await cryptoAuth.verifyEnvelope(envelopeJson, "999999", { nowMs: now });
    assert.equal(wrongPinRes.valid, false);
    assert.match(wrongPinRes.reason, /signature/i);
  });

  it("enforces replay cache FIFO and 180_000 ms clock skew window", async () => {
    const now = 1797300000000;
    const cache = cryptoAuth.createNonceReplayCache({ maxSize: 2 });

    const env1 = await cryptoAuth.signEnvelope({ cmd: "STATUS" }, "654321", { nowMs: now });
    const first = await cryptoAuth.verifyEnvelope(env1, "654321", { replayCache: cache, nowMs: now + 1000 });
    assert.equal(first.valid, true);

    const replay = await cryptoAuth.verifyEnvelope(env1, "654321", { replayCache: cache, nowMs: now + 2000 });
    assert.equal(replay.valid, false);
    assert.match(replay.reason, /Replay/i);

    // FIFO eviction test
    const env2 = await cryptoAuth.signEnvelope({ cmd: "PAUSE" }, "654321", { nowMs: now });
    const env3 = await cryptoAuth.signEnvelope({ cmd: "RESUME" }, "654321", { nowMs: now });
    assert.equal((await cryptoAuth.verifyEnvelope(env2, "654321", { replayCache: cache, nowMs: now })).valid, true);
    assert.equal((await cryptoAuth.verifyEnvelope(env3, "654321", { replayCache: cache, nowMs: now })).valid, true);
    assert.equal(cache.size, 2);
    assert.equal(cache.has(JSON.parse(env1).nonce), false);

    // Expired past & future skew rejection
    const expiredOld = await cryptoAuth.verifyEnvelope(env1, "654321", { nowMs: now + 180001 });
    assert.equal(expiredOld.valid, false);
    assert.match(expiredOld.reason, /skew/i);

    const expiredFuture = await cryptoAuth.verifyEnvelope(env1, "654321", { nowMs: now - 180001 });
    assert.equal(expiredFuture.valid, false);
    assert.match(expiredFuture.reason, /skew/i);
  });

  it("supports PQC-ready provider registry and rejects PQC stubs clearly", async () => {
    assert.deepEqual(cryptoAuth.SUPPORTED_ALGORITHMS, ["HMAC-SHA256"]);
    assert.ok(cryptoAuth.REGISTERED_ALGORITHMS.includes("ML-DSA-65"));
    assert.ok(cryptoAuth.REGISTERED_ALGORITHMS.includes("ML-KEM-768+AES-256-GCM"));

    await assert.rejects(
      () => cryptoAuth.signEnvelope({ msg: "hi" }, "482910", { alg: "ML-DSA-65" }),
      /PQC provider not yet enabled/
    );
    await assert.rejects(
      () => cryptoAuth.getProvider("ML-KEM-768+AES-256-GCM").verify(new Uint8Array(4), "00", "482910"),
      /PQC provider not yet enabled/
    );

    const pqcVerify = await cryptoAuth.verifyEnvelope(
      {
        v: 1,
        alg: "ML-DSA-65",
        ts: 1797300000000,
        nonce: "0123456789abcdef0123456789abcdef",
        payload: { msg: "hi" },
        sig: "a".repeat(64)
      },
      "482910",
      { nowMs: 1797300000000 }
    );
    assert.equal(pqcVerify.valid, false);
    assert.match(pqcVerify.reason, /PQC provider not yet enabled/);

    const unknownVerify = await cryptoAuth.verifyEnvelope(
      {
        v: 1,
        alg: "UNKNOWN-ALG",
        ts: 1797300000000,
        nonce: "0123456789abcdef0123456789abcdef",
        payload: { msg: "hi" },
        sig: "a".repeat(64)
      },
      "482910",
      { nowMs: 1797300000000 }
    );
    assert.equal(unknownVerify.valid, false);
    assert.match(unknownVerify.reason, /Unsupported algorithm/);
  });

  it("verifies secrets using constant-time byte comparison", async () => {
    assert.equal(await cryptoAuth.constantTimeEqualSecrets("482910", " 482910 "), true);
    assert.equal(await cryptoAuth.constantTimeEqualSecrets("482910", "482911"), false);
  });

  it("matches cross-platform golden HMAC-SHA256 vector with Python and Android", async () => {
    const goldenEnv =
      '{"alg":"HMAC-SHA256","nonce":"0123456789abcdef0123456789abcdef",' +
      '"payload":{"click":"https://www.district.in/checkout/abc",' +
      '"message":"PVR Palazzo ₹508","priority":5,' +
      '"tags":["rotating_light","ticket"],"title":"SEAT LOCKED"},' +
      '"sig":"047d02f3292acfe7f35ede429ed908c36d70dbb951bedc73169dacc081e22cd2",' +
      '"ts":1797300000000,"v":1}';

    const signed = await cryptoAuth.signEnvelope(
      {
        title: "SEAT LOCKED",
        message: "PVR Palazzo ₹508",
        click: "https://www.district.in/checkout/abc",
        priority: 5,
        tags: ["rotating_light", "ticket"]
      },
      "482910",
      { nowMs: 1797300000000, nonce: "0123456789abcdef0123456789abcdef" }
    );
    assert.equal(signed, goldenEnv);
    const verified = await cryptoAuth.verifyEnvelope(goldenEnv, "482910", { nowMs: 1797300000000 });
    assert.equal(verified.valid, true);
    assert.equal(verified.payload.message, "PVR Palazzo ₹508");
  });
});

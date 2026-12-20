const { describe, it } = require("node:test");
const assert = require("node:assert/strict");

const holdHygiene = require("../lib/hold_hygiene.js");
const cryptoAuth = require("../lib/crypto_auth.js");

describe("checkout MM:SS countdown parsing & hold deadline fallback", () => {
  it("parses valid hold countdowns near timer keywords and rejects non-timer numbers", () => {
    assert.equal(holdHygiene.parseHoldCountdownSeconds("Order Summary — Time Left 07:54"), 474);
    assert.equal(holdHygiene.parseHoldCountdownSeconds("Hold expires in 08:00"), 480);
    assert.equal(holdHygiene.parseHoldCountdownSeconds("09:59 min left"), 599);
    assert.equal(holdHygiene.parseHoldCountdownSeconds("Complete booking within 06:30 sec"), 390);
    assert.equal(holdHygiene.parseHoldCountdownSeconds("01:00 left"), 60);
    assert.equal(holdHygiene.parseHoldCountdownSeconds("20:00 remaining"), 1200);

    // Out of bounds (<60s or >1200s)
    assert.equal(holdHygiene.parseHoldCountdownSeconds("00:45 left"), null);
    assert.equal(holdHygiene.parseHoldCountdownSeconds("20:01 left"), null);

    // Clock times, showtimes, and HH:MM:SS timestamps must not false-match
    assert.equal(holdHygiene.parseHoldCountdownSeconds("Showtime: 01:05 PM"), null);
    assert.equal(holdHygiene.parseHoldCountdownSeconds("Showtime 07:30"), null);
    assert.equal(holdHygiene.parseHoldCountdownSeconds("Duration 02:35 hrs"), null);
    assert.equal(holdHygiene.parseHoldCountdownSeconds("Timestamp 12:34:56 time left"), null);

    // Prefers countdown closest to timer keyword when showtime and countdown appear together
    assert.equal(holdHygiene.parseHoldCountdownSeconds("Show 01:05 | Time Left 07:54"), 474);
  });

  it("adds 15s buffer to detected countdown or falls back to seatHoldMinutes * 60 + 15", () => {
    const live = holdHygiene.computeHoldDeadlineSeconds(474, 8);
    assert.equal(live.totalSeconds, 489);
    assert.equal(live.detectedSeconds, 474);
    assert.equal(live.usedFallback, false);

    const fallbackNull = holdHygiene.computeHoldDeadlineSeconds(null, 8);
    assert.equal(fallbackNull.totalSeconds, 495);
    assert.equal(fallbackNull.detectedSeconds, null);
    assert.equal(fallbackNull.usedFallback, true);

    const fallbackOutOfRange = holdHygiene.computeHoldDeadlineSeconds(30, 10);
    assert.equal(fallbackOutOfRange.totalSeconds, 615);
    assert.equal(fallbackOutOfRange.usedFallback, true);
  });
});

describe("checkout hold state detection (BOOKED vs EXPIRED vs ACTIVE)", () => {
  it("stays ACTIVE on pre-payment checkout pages including Order Summary text", () => {
    const res = holdHygiene.evaluateCheckoutHoldState({
      url: "https://www.district.in/checkout/order-99",
      bodyText: "Order Summary — Time Left 09:59 Pay ₹500",
      nowMs: 1000,
      holdDeadlineAtMs: 500000
    });
    assert.equal(res.state, "ACTIVE");
  });

  it("detects BOOKED across confirmation URLs and confirmed DOM phrases", () => {
    for (const url of [
      "https://www.district.in/confirmation/ORD-123",
      "https://www.district.in/booking-confirmed/ORD-123",
      "https://www.district.in/order-summary/ORD-123",
      "https://www.district.in/ticket-booked/ORD-123"
    ]) {
      const res = holdHygiene.evaluateCheckoutHoldState({
        url,
        bodyText: "Total paid ₹500",
        nowMs: 1000,
        holdDeadlineAtMs: 500000
      });
      assert.equal(res.state, "BOOKED", `Expected BOOKED for URL ${url}`);
    }

    // Guard against pre-payment /order-summary page still showing active payment prompt
    const prePayOrderSummary = holdHygiene.evaluateCheckoutHoldState({
      url: "https://www.district.in/checkout/order-summary",
      bodyText: "Time Left 07:30 Complete your booking Pay ₹500",
      nowMs: 1000,
      holdDeadlineAtMs: 500000
    });
    assert.equal(prePayOrderSummary.state, "ACTIVE");

    for (const phrase of [
      "Booking Confirmed! Here is your QR code.",
      "Tickets Booked successfully",
      "Your tickets are ready to download"
    ]) {
      const res = holdHygiene.evaluateCheckoutHoldState({
        url: "https://www.district.in/checkout/123",
        bodyText: phrase,
        nowMs: 1000,
        holdDeadlineAtMs: 500000
      });
      assert.equal(res.state, "BOOKED", `Expected BOOKED for phrase ${phrase}`);
    }
  });

  it("detects EXPIRED on failure/expiry DOM text, reverted URLs, and deadline timeout", () => {
    for (const phrase of [
      "Your session expired due to inactivity",
      "Time expired for this transaction",
      "Request timed out",
      "Your seats released back to inventory",
      "Payment failed — amount not deducted",
      "Booking failed please try again"
    ]) {
      const res = holdHygiene.evaluateCheckoutHoldState({
        url: "https://www.district.in/checkout/123",
        bodyText: phrase,
        nowMs: 1000,
        holdDeadlineAtMs: 500000
      });
      assert.equal(res.state, "EXPIRED", `Expected EXPIRED for phrase ${phrase}`);
    }

    assert.equal(
      holdHygiene.evaluateCheckoutHoldState({
        url: "https://www.district.in/seat-layout/123",
        bodyText: "Select seats",
        nowMs: 1000,
        holdDeadlineAtMs: 500000
      }).state,
      "EXPIRED"
    );

    assert.equal(
      holdHygiene.evaluateCheckoutHoldState({
        url: "https://www.district.in/movies/dune-part-three-movie-tickets-in-chennai-MV207332",
        bodyText: "Showtimes",
        nowMs: 1000,
        holdDeadlineAtMs: 500000
      }).state,
      "EXPIRED"
    );

    assert.equal(
      holdHygiene.evaluateCheckoutHoldState({
        url: "https://www.district.in/checkout/123",
        bodyText: "Order Summary — Time Left 00:00",
        nowMs: 500000,
        holdDeadlineAtMs: 500000
      }).state,
      "EXPIRED"
    );

    assert.equal(
      holdHygiene.evaluateCheckoutHoldState({
        url: "https://api.razorpay.com/v1/checkout/embedded",
        bodyText: "",
        nowMs: 1000,
        holdDeadlineAtMs: 500000
      }).state,
      "EXTERNAL_PAYMENT"
    );

    assert.equal(
      holdHygiene.evaluateCheckoutHoldState({
        url: "https://api.razorpay.com/v1/checkout/embedded",
        bodyText: "",
        nowMs: 500001,
        holdDeadlineAtMs: 500000
      }).state,
      "EXPIRED"
    );

    // External payment gateway with /order-summary in path must NOT falsely mark BOOKED
    assert.equal(
      holdHygiene.evaluateCheckoutHoldState({
        url: "https://api.razorpay.com/v1/checkout/order-summary",
        bodyText: "Processing UPI payment",
        nowMs: 1000,
        holdDeadlineAtMs: 500000
      }).state,
      "EXTERNAL_PAYMENT"
    );

    // External payment gateways with strong confirmation keywords in URL must NOT falsely mark BOOKED
    for (const extUrl of [
      "https://api.razorpay.com/v1/confirmation/123",
      "https://payments.example/booking-confirmed/123",
      "https://gateway.example/ticket-booked/123"
    ]) {
      assert.equal(
        holdHygiene.evaluateCheckoutHoldState({
          url: extUrl,
          bodyText: "Awaiting bank OTP",
          nowMs: 1000,
          holdDeadlineAtMs: 500000
        }).state,
        "EXTERNAL_PAYMENT",
        `Expected EXTERNAL_PAYMENT for ${extUrl}`
      );
    }

    // District /order-summary with empty bodyText (e.g. content script unreachable) must stay ACTIVE
    assert.equal(
      holdHygiene.evaluateCheckoutHoldState({
        url: "https://www.district.in/checkout/order-summary",
        bodyText: "   ",
        nowMs: 1000,
        holdDeadlineAtMs: 500000
      }).state,
      "ACTIVE"
    );
  });
});

describe("triangular jitter bounds and exponential backoff", () => {
  it("computes triangular jitter within [min, max + 28s] and honors 15% extra human pause", () => {
    const seq = (values) => {
      let i = 0;
      return () => values[i++ % values.length];
    };

    const low = holdHygiene.computeTriangularJitterSeconds(45, 60, {
      pollCount: 1,
      rng: seq([0.0, 0.0, 0.9])
    });
    assert.equal(low.baseSeconds, 45);
    assert.equal(low.extraPauseSeconds, 0);
    assert.equal(low.seconds, 45);

    const mid = holdHygiene.computeTriangularJitterSeconds(45, 60, {
      pollCount: 1,
      rng: seq([0.5, 0.5, 0.9])
    });
    assert.equal(mid.baseSeconds, 52.5);
    assert.equal(mid.seconds, 52.5);

    const paused = holdHygiene.computeTriangularJitterSeconds(45, 60, {
      pollCount: 1,
      rng: seq([0.5, 0.5, 0.05, 0.5])
    });
    assert.equal(paused.extraPauseSeconds, 20);
    assert.equal(paused.seconds, 72.5);

    // Statistical bounds check across 500 samples
    let seed = 1337;
    const lcg = () => {
      seed = (seed * 1664525 + 1013904223) >>> 0;
      return seed / 4294967296;
    };
    let sawExtraPause = false;
    for (let i = 1; i <= 500; i++) {
      const sample = holdHygiene.computeTriangularJitterSeconds(45, 60, { pollCount: i, rng: lcg });
      assert.ok(sample.baseSeconds >= 45 && sample.baseSeconds <= 60);
      assert.ok(sample.seconds >= 45 && sample.seconds <= 88);
      if (sample.extraPauseSeconds > 0) {
        sawExtraPause = true;
        assert.ok(sample.extraPauseSeconds >= 12 && sample.extraPauseSeconds <= 28);
      }
      const holdCheck = holdHygiene.computeHoldCheckIntervalSeconds(lcg);
      assert.ok(holdCheck >= 10 && holdCheck <= 15);
      const cooldown = holdHygiene.computeRebookCooldownSeconds(lcg);
      assert.ok(cooldown >= 18 && cooldown <= 35);
    }
    assert.equal(sawExtraPause, true);
  });

  it("computes 1.5x exponential backoff per consecutive failure capped at 300s", () => {
    assert.equal(holdHygiene.computeBackoffDelaySeconds(40, 0), 40);
    assert.equal(holdHygiene.computeBackoffDelaySeconds(40, 1), 60);
    assert.equal(holdHygiene.computeBackoffDelaySeconds(40, 2), 90);
    assert.equal(holdHygiene.computeBackoffDelaySeconds(40, 3), 135);
    assert.equal(holdHygiene.computeBackoffDelaySeconds(40, 6), 300);
    assert.equal(holdHygiene.computeBackoffDelaySeconds(100, 10), 300);
  });
});

describe("popup UI wiring for hold wait, pattern insights, masked key pairing, & 30s QR", () => {
  it("contains masked pairing, 30s QR, 1-click topic lock, and no visible PIN inputs in popup.html and popup.js", () => {
    const fs = require("node:fs");
    const path = require("node:path");
    const html = fs.readFileSync(path.join(__dirname, "../popup.html"), "utf8");
    const js = fs.readFileSync(path.join(__dirname, "../popup.js"), "utf8");
    assert.match(html, /id="seatHoldMinutes"/);
    assert.match(html, /id="preferredRows"/);
    assert.match(html, /placeholder="e\.g\. H, F, I, G, E \(blank = auto\)"/);
    assert.match(html, /Hold Wait \(min\)/);
    assert.match(html, /id="autoRebookOnExpire"/);
    assert.match(html, /Auto-Rebook on Expiry/);
    assert.match(html, /id="patternWatchEnabled"/);
    assert.match(html, /id="applyRecommendedBtn"/);
    assert.match(html, /id="remoteControlEnabled"/);
    assert.match(html, /id="pairedKeyDisplay"/);
    assert.match(html, /id="pairPhoneQrBtn"/);
    assert.match(html, /id="qrPairingBox"/);
    assert.match(html, /id="qrCanvas"/);
    assert.match(html, /id="qrCountdownText"/);
    assert.match(html, /id="copyPairingJsonBtn"/);
    assert.match(html, /id="closeQrBtn"/);
    assert.match(html, /id="toggleImportKeyBtn"/);
    assert.match(html, /id="importKeyInput"/);
    assert.match(html, /id="rotateKeyBtn"/);
    assert.match(html, /id="remoteCmdTopicText"/);
    assert.match(html, /id="toggleTopicLockBtn"/);
    assert.match(html, /lib\/qrcode\.js/);
    assert.doesNotMatch(html, /id="remotePin"/);
    assert.doesNotMatch(html, /id="topicUnlockPinInput"/);
    assert.match(js, /seatHoldMinutes/);
    assert.match(js, /preferredRows/);
    assert.match(js, /autoRebookOnExpire/);
    assert.match(js, /HOLD_MONITORING/);
    assert.match(js, /patternWatchEnabled/);
    assert.match(js, /applyRecommendedBtn/);
    assert.match(js, /remoteControlEnabled/);
    assert.match(js, /DistrictQrCode/);
    assert.match(js, /clearEphemeralQr/);
    assert.match(js, /topicLocked/);
    assert.match(js, /DistrictCryptoAuth/);
  });
});

describe("remote command cryptographic verification and status summary formatting", () => {
  it("derives <topic>-cmd without double suffixing", () => {
    assert.equal(holdHygiene.getCommandTopic("my-topic"), "my-topic-cmd");
    assert.equal(holdHygiene.getCommandTopic("/my-topic/"), "my-topic-cmd");
    assert.equal(holdHygiene.getCommandTopic("my-topic-cmd"), "my-topic-cmd");
    assert.equal(holdHygiene.getCommandTopic(""), "");
  });

  it("verifies encrypted v2 command envelopes and rejects plaintext PINs, tampering, expiry, and replays", async () => {
    const now = 1797300000000;
    const authKey = "dtk_0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef";
    const otherKey = "dtk_" + "ff".repeat(32);
    const replayCache = cryptoAuth.createNonceReplayCache();

    const encryptedStop = await cryptoAuth.signEnvelope(
      { cmd: "stop", source: "android" },
      authKey,
      { nowMs: now, topic: "dune-cmd", channel: "remote-cmd" }
    );
    assert.equal(encryptedStop.includes("stop"), false);
    const validSse = JSON.stringify({
      id: "m1",
      time: 1797300000,
      event: "message",
      topic: "dune-cmd",
      message: encryptedStop
    });
    const parsed = await holdHygiene.parseAndValidateRemoteCommand(validSse, authKey, {
      replayCache,
      nowMs: now + 1000,
      expectedTopic: "dune-cmd",
      expectedChannel: "remote-cmd"
    });
    assert.equal(parsed.valid, true);
    assert.equal(parsed.cmd, "STOP");
    assert.equal(parsed.source, "android");

    // Replaying exact same SSE command must fail
    const replayed = await holdHygiene.parseAndValidateRemoteCommand(validSse, authKey, {
      replayCache,
      nowMs: now + 2000,
      expectedTopic: "dune-cmd",
      expectedChannel: "remote-cmd"
    });
    assert.equal(replayed.valid, false);
    assert.match(replayed.reason, /Replay/i);

    for (const cmd of ["PAUSE", "RESUME", "STATUS"]) {
      const signedCmd = await cryptoAuth.signEnvelope(
        { cmd, source: "android" },
        authKey,
        { nowMs: now, topic: "dune-cmd", channel: "remote-cmd" }
      );
      const ok = await holdHygiene.parseAndValidateRemoteCommand(signedCmd, authKey, {
        nowMs: now,
        expectedTopic: "dune-cmd",
        expectedChannel: "remote-cmd"
      });
      assert.equal(ok.valid, true);
      assert.equal(ok.cmd, cmd);
    }

    // Unbound v2 envelope (missing ctx) must be rejected by default for dtk_ master keys
    const unboundCmd = await cryptoAuth.signEnvelope({ cmd: "STOP", source: "android" }, authKey, { nowMs: now });
    const unboundRejected = await holdHygiene.parseAndValidateRemoteCommand(unboundCmd, authKey, {
      nowMs: now,
      expectedTopic: "dune-cmd",
      expectedChannel: "remote-cmd"
    });
    assert.equal(unboundRejected.valid, false);
    assert.match(unboundRejected.reason, /context binding/i);

    // Legacy v1 PIN envelope still accepted cleanly for backward compatibility
    const legacyV1Stop = await cryptoAuth.signEnvelope(
      { cmd: "STOP", pin_hash: await cryptoAuth.sha256Hex("482910"), source: "android" },
      "482910",
      { version: 1, nowMs: now }
    );
    const legacyOk = await holdHygiene.parseAndValidateRemoteCommand(legacyV1Stop, "482910", { nowMs: now });
    assert.equal(legacyOk.valid, true);
    assert.equal(legacyOk.cmd, "STOP");

    // Rejects plaintext PIN payloads (both unwrapped and inside ntfy SSE)
    const plaintextDirect = await holdHygiene.parseAndValidateRemoteCommand(
      JSON.stringify({ cmd: "STOP", pin: "482910" }),
      authKey,
      { nowMs: now }
    );
    assert.equal(plaintextDirect.valid, false);
    assert.match(plaintextDirect.reason, /Plaintext PIN/i);

    const plaintextSse = await holdHygiene.parseAndValidateRemoteCommand(
      JSON.stringify({ id: "p1", event: "message", message: JSON.stringify({ cmd: "STOP", pin: "482910" }) }),
      authKey,
      { nowMs: now }
    );
    assert.equal(plaintextSse.valid, false);
    assert.match(plaintextSse.reason, /Plaintext PIN/i);

    // Rejects plaintext PIN even if wrapped inside encrypted envelope
    const signedWithPlainPin = await cryptoAuth.signEnvelope(
      { cmd: "STOP", pin: "482910" },
      authKey,
      { nowMs: now, topic: "dune-cmd", channel: "remote-cmd" }
    );
    assert.equal(
      (await holdHygiene.parseAndValidateRemoteCommand(signedWithPlainPin, authKey, {
        nowMs: now,
        expectedTopic: "dune-cmd",
        expectedChannel: "remote-cmd"
      })).valid,
      false
    );

    // Rejects tampered ciphertext, wrong key, expired timestamp, blank key, unsupported command
    const tamperedEnv = JSON.parse(encryptedStop);
    tamperedEnv.ct = (tamperedEnv.ct[0] === "A" ? "B" : "A") + tamperedEnv.ct.slice(1);
    assert.equal(
      (await holdHygiene.parseAndValidateRemoteCommand(JSON.stringify(tamperedEnv), authKey, { nowMs: now })).valid,
      false
    );
    assert.equal(
      (await holdHygiene.parseAndValidateRemoteCommand(encryptedStop, otherKey, { nowMs: now })).valid,
      false
    );
    assert.equal(
      (await holdHygiene.parseAndValidateRemoteCommand(encryptedStop, authKey, { nowMs: now + 200000 })).valid,
      false
    );
    assert.equal(
      (await holdHygiene.parseAndValidateRemoteCommand(encryptedStop, "", { nowMs: now })).valid,
      false
    );
    const badCmd = await cryptoAuth.signEnvelope(
      { cmd: "KILL" },
      authKey,
      { nowMs: now, topic: "dune-cmd", channel: "remote-cmd" }
    );
    assert.equal(
      (await holdHygiene.parseAndValidateRemoteCommand(badCmd, authKey, {
        nowMs: now,
        expectedTopic: "dune-cmd",
        expectedChannel: "remote-cmd"
      })).valid,
      false
    );

    // Ignores ntfy open/keepalive events cleanly
    const keepalive = await holdHygiene.parseAndValidateRemoteCommand(
      JSON.stringify({ id: "k1", event: "keepalive" }),
      authKey,
      { nowMs: now }
    );
    assert.equal(keepalive.valid, false);
    assert.equal(keepalive.ignore, true);

    // Rejects legacy v1 command when paired with dtk_ 256-bit key (strictV2Only default true)
    const v1WithDtk = await cryptoAuth.signEnvelope({ cmd: "STOP" }, authKey, { version: 1, nowMs: now });
    const strictReject = await holdHygiene.parseAndValidateRemoteCommand(v1WithDtk, authKey, { nowMs: now });
    assert.equal(strictReject.valid, false);
    assert.match(strictReject.reason, /strict v2/i);

    // Rejects cross-topic or cross-channel context mismatch
    const wrongChannelCmd = await cryptoAuth.signEnvelope(
      { cmd: "STOP", source: "android" },
      authKey,
      { nowMs: now, topic: "dune-cmd", channel: "ntfy-alert" }
    );
    const ctxMismatch = await holdHygiene.parseAndValidateRemoteCommand(wrongChannelCmd, authKey, {
      nowMs: now,
      expectedTopic: "dune-cmd",
      expectedChannel: "remote-cmd"
    });
    assert.equal(ctxMismatch.valid, false);
    assert.match(ctxMismatch.reason, /context binding/i);
  });

  it("formats concise status summary with state, hold timer, open dates, and demand tier", () => {
    const text = holdHygiene.formatRemoteStatusSummary({
      state: {
        status: "HOLD_MONITORING",
        statusText: "HOLDING E7",
        pollCount: 12,
        holdDeadlineAt: 1000 + 245000,
        lockedMeta: { seatSummary: "E7, E8" }
      },
      latestSnapshot: {
        open_dates: ["20 Sun", "21 Mon"],
        target_format_open: false
      },
      velocity: { demand_tier: "FAST" },
      prediction: { has_prediction: true, message: "Expected Dec 20 around 10:00 IST" },
      nowMs: 1000
    });
    assert.match(text, /State: HOLD_MONITORING/);
    assert.match(text, /Hold Timer: 04:05 left \(E7, E8\)/);
    assert.match(text, /Open Dates: 20 Sun, 21 Mon/);
    assert.match(text, /Demand Tier: FAST/);
  });

  it("sanitizes getCommandTopic and prevents -cmd-cmd double suffix", () => {
    assert.equal(holdHygiene.getCommandTopic("  ///dune topic!!?  "), "dune-topic-cmd");
    assert.equal(holdHygiene.getCommandTopic("dune-topic-cmd"), "dune-topic-cmd");
    assert.equal(holdHygiene.getCommandTopic("///!!!///"), "");
  });
});

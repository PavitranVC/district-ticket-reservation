(function (root, factory) {
  if (typeof module === "object" && module.exports) {
    module.exports = factory(require("./crypto_auth.js"));
  } else {
    root.DistrictHoldHygiene = factory(root.DistrictCryptoAuth || null);
  }
}(typeof globalThis !== "undefined" ? globalThis : this, function (cryptoAuth) {
  "use strict";

  const DEFAULT_SEAT_HOLD_MINUTES = 8;
  const HOLD_DEADLINE_BUFFER_SECONDS = 15;
  const MIN_DETECTED_HOLD_SECONDS = 60;
  const MAX_DETECTED_HOLD_SECONDS = 1200;

  const HOLD_CHECK_MIN_SECONDS = 10;
  const HOLD_CHECK_MAX_SECONDS = 15;
  const REBOOK_COOLDOWN_MIN_SECONDS = 18;
  const REBOOK_COOLDOWN_MAX_SECONDS = 35;

  const BACKOFF_FACTOR = 1.5;
  const BACKOFF_MAX_SECONDS = 300;
  const EXTRA_PAUSE_CHANCE = 0.15;
  const EXTRA_PAUSE_MIN_SECONDS = 12;
  const EXTRA_PAUSE_MAX_SECONDS = 28;
  const PATTERN_WATCH_MIN_SECONDS = 300;
  const PATTERN_WATCH_MAX_SECONDS = 420;
  const ALLOWED_REMOTE_COMMANDS = ["STOP", "PAUSE", "RESUME", "STATUS"];
  const REMOTE_SSE_BACKOFF_INITIAL_MS = 2000;
  const REMOTE_SSE_BACKOFF_MAX_MS = 60000;

  const TIMER_KEYWORD_RE = /\b(time|timer|mins?|minutes?|secs?|seconds?|hold|expire[sd]?|expiring|left|complete|remaining|countdown)\b/gi;
  const MMSS_CANDIDATE_RE = /(?<![\d:])(\d{1,2}):([0-5]\d)(?![\d:])/g;
  const CLOCK_OR_DURATION_SUFFIX_RE = /^\s*(?:am|pm|hrs?|hours?)\b/i;

  const CONFIRMED_URL_RE = /(?:confirmation|booking-confirmed|order-summary|ticket-booked)/i;
  const STRONG_CONFIRMED_URL_RE = /(?:confirmation|booking-confirmed|ticket-booked)/i;
  const CONFIRMED_DOM_RE = /\b(booking\s+confirmed|tickets?\s+booked|your\s+tickets)\b/i;
  const PREPAYMENT_CHECKOUT_UI_RE = /\b(time\s+left|complete\s+(?:your\s+)?booking|payment\s+options|pay\s*₹)\b/i;
  const EXPIRY_OR_FAILURE_DOM_RE = /\b(session\s+expired|time\s+expired|timed\s+out|seats?\s+released|payment\s+failed|booking\s+failed)\b/i;
  const REVERTED_URL_RE = /\/seat-layout\/|\/movies\/[^?#]*-MV/i;

  function parseHoldCountdownSeconds(text) {
    const raw = String(text || "");
    if (!raw) return null;

    let bestCandidate = null;
    MMSS_CANDIDATE_RE.lastIndex = 0;
    let match;
    while ((match = MMSS_CANDIDATE_RE.exec(raw)) !== null) {
      const fullEnd = match.index + match[0].length;
      const suffix = raw.slice(fullEnd, fullEnd + 12);
      if (CLOCK_OR_DURATION_SUFFIX_RE.test(suffix)) {
        continue;
      }

      const minutes = parseInt(match[1], 10);
      const seconds = parseInt(match[2], 10);
      const totalSeconds = minutes * 60 + seconds;
      if (totalSeconds < MIN_DETECTED_HOLD_SECONDS || totalSeconds > MAX_DETECTED_HOLD_SECONDS) {
        continue;
      }

      const winStart = Math.max(0, match.index - 80);
      const winEnd = Math.min(raw.length, fullEnd + 80);
      const windowText = raw.slice(winStart, winEnd);
      const relStart = match.index - winStart;
      const relEnd = fullEnd - winStart;

      TIMER_KEYWORD_RE.lastIndex = 0;
      let kwMatch;
      let minDistance = Infinity;
      while ((kwMatch = TIMER_KEYWORD_RE.exec(windowText)) !== null) {
        const kwStart = kwMatch.index;
        const kwEnd = kwStart + kwMatch[0].length;
        let dist;
        if (kwEnd <= relStart) {
          dist = relStart - kwEnd;
        } else if (kwStart >= relEnd) {
          dist = kwStart - relEnd;
        } else {
          dist = 0;
        }
        if (dist < minDistance) {
          minDistance = dist;
        }
      }

      if (minDistance < Infinity) {
        if (!bestCandidate || minDistance < bestCandidate.distance) {
          bestCandidate = { totalSeconds, distance: minDistance };
        }
      }
    }

    return bestCandidate ? bestCandidate.totalSeconds : null;
  }

  function computeHoldDeadlineSeconds(detectedSeconds, seatHoldMinutes = DEFAULT_SEAT_HOLD_MINUTES) {
    if (
      typeof detectedSeconds === "number" &&
      Number.isFinite(detectedSeconds) &&
      detectedSeconds >= MIN_DETECTED_HOLD_SECONDS &&
      detectedSeconds <= MAX_DETECTED_HOLD_SECONDS
    ) {
      const cleanDetected = Math.round(detectedSeconds);
      return {
        totalSeconds: cleanDetected + HOLD_DEADLINE_BUFFER_SECONDS,
        detectedSeconds: cleanDetected,
        usedFallback: false
      };
    }

    const parsedMins = Math.trunc(Number(seatHoldMinutes));
    const safeMins = Number.isFinite(parsedMins) ? Math.max(1, Math.min(60, parsedMins)) : DEFAULT_SEAT_HOLD_MINUTES;
    return {
      totalSeconds: safeMins * 60 + HOLD_DEADLINE_BUFFER_SECONDS,
      detectedSeconds: null,
      usedFallback: true
    };
  }

  function isDistrictOrLocalUrl(url) {
    const raw = String(url || "").trim();
    if (!raw || raw === "about:blank") return true;
    try {
      const parsed = new URL(raw);
      const host = parsed.hostname.toLowerCase();
      return host === "district.in" || host.endsWith(".district.in");
    } catch (_) {
      return raw.startsWith("/");
    }
  }

  function evaluateCheckoutHoldState({
    url = "",
    bodyText = "",
    nowMs = Date.now(),
    holdDeadlineAtMs = null,
    initialCheckoutUrl = ""
  } = {}) {
    const cleanUrl = String(url || "").trim();
    const text = String(bodyText || "");
    const onDistrict = isDistrictOrLocalUrl(cleanUrl);

    if (onDistrict) {
      const expMatch = text.match(EXPIRY_OR_FAILURE_DOM_RE);
      if (expMatch) {
        return {
          state: "EXPIRED",
          reason: `Checkout expiry/failure detected: "${expMatch[0]}"`
        };
      }

      const domBookedMatch = text.match(CONFIRMED_DOM_RE);
      if (domBookedMatch) {
        return {
          state: "BOOKED",
          reason: `Booking confirmation detected: "${domBookedMatch[0]}"`
        };
      }
    }

    if (onDistrict && CONFIRMED_URL_RE.test(cleanUrl)) {
      const isOrderSummaryOnly = /order-summary/i.test(cleanUrl) && !STRONG_CONFIRMED_URL_RE.test(cleanUrl);
      if (isOrderSummaryOnly) {
        if (text.trim().length > 0 && !PREPAYMENT_CHECKOUT_UI_RE.test(text)) {
          return {
            state: "BOOKED",
            reason: `Booking confirmation URL detected: ${cleanUrl}`
          };
        }
      } else {
        return {
          state: "BOOKED",
          reason: `Booking confirmation URL detected: ${cleanUrl}`
        };
      }
    }

    if (!onDistrict) {
      if (typeof holdDeadlineAtMs === "number" && Number.isFinite(holdDeadlineAtMs) && nowMs >= holdDeadlineAtMs) {
        return {
          state: "EXPIRED",
          reason: "Hold deadline expired while on external payment page"
        };
      }
      return {
        state: "EXTERNAL_PAYMENT",
        reason: "User on external payment gateway"
      };
    }

    if (REVERTED_URL_RE.test(cleanUrl)) {
      const sameAsInitialWithCheckoutUi =
        initialCheckoutUrl &&
        cleanUrl === String(initialCheckoutUrl).trim() &&
        PREPAYMENT_CHECKOUT_UI_RE.test(text);
      if (!sameAsInitialWithCheckoutUi) {
        return {
          state: "EXPIRED",
          reason: `Navigated back to booking page without confirmation (${cleanUrl})`
        };
      }
    }

    if (typeof holdDeadlineAtMs === "number" && Number.isFinite(holdDeadlineAtMs) && nowMs >= holdDeadlineAtMs) {
      return {
        state: "EXPIRED",
        reason: "Seat hold timer deadline expired"
      };
    }

    return {
      state: "ACTIVE",
      reason: "Seat hold active at checkout"
    };
  }

  function computeTriangularJitterSeconds(minSeconds, maxSeconds, { pollCount = 0, rng = Math.random } = {}) {
    const rawMin = Number(minSeconds);
    const rawMax = Number(maxSeconds);
    const minS = Number.isFinite(rawMin) ? Math.max(1, rawMin) : 45;
    const maxS = Number.isFinite(rawMax) ? Math.max(minS, rawMax) : Math.max(minS, 60);

    const tri = (rng() + rng()) / 2;
    const baseSeconds = minS + tri * (maxS - minS);

    let extraPauseSeconds = 0;
    if (rng() < EXTRA_PAUSE_CHANCE) {
      extraPauseSeconds = EXTRA_PAUSE_MIN_SECONDS + rng() * (EXTRA_PAUSE_MAX_SECONDS - EXTRA_PAUSE_MIN_SECONDS);
    }

    let periodicVarianceSeconds = 0;
    if (pollCount > 0 && pollCount % 4 === 0) {
      periodicVarianceSeconds = (rng() - 0.5) * 3.0;
    }

    const totalSeconds = Math.max(
      minS,
      Math.min(maxS + EXTRA_PAUSE_MAX_SECONDS, baseSeconds + extraPauseSeconds + periodicVarianceSeconds)
    );

    return {
      seconds: totalSeconds,
      baseSeconds,
      extraPauseSeconds,
      periodicVarianceSeconds
    };
  }

  function computeBackoffDelaySeconds(
    baseSeconds,
    consecutiveFailures,
    { factor = BACKOFF_FACTOR, capSeconds = BACKOFF_MAX_SECONDS } = {}
  ) {
    const safeBase = Math.max(1, Number(baseSeconds) || 1);
    const failures = Math.max(0, Math.trunc(Number(consecutiveFailures) || 0));
    if (failures <= 0) {
      return safeBase;
    }
    return Math.min(capSeconds, safeBase * Math.pow(factor, failures));
  }

  function computeHoldCheckIntervalSeconds(rng = Math.random) {
    const tri = (rng() + rng()) / 2;
    return HOLD_CHECK_MIN_SECONDS + tri * (HOLD_CHECK_MAX_SECONDS - HOLD_CHECK_MIN_SECONDS);
  }

  function computeRebookCooldownSeconds(rng = Math.random) {
    const tri = (rng() + rng()) / 2;
    return REBOOK_COOLDOWN_MIN_SECONDS + tri * (REBOOK_COOLDOWN_MAX_SECONDS - REBOOK_COOLDOWN_MIN_SECONDS);
  }

  function formatDurationMMSS(totalSeconds) {
    const secs = Math.max(0, Math.ceil(Number(totalSeconds) || 0));
    const mm = String(Math.floor(secs / 60)).padStart(2, "0");
    const ss = String(secs % 60).padStart(2, "0");
    return `${mm}:${ss}`;
  }

  function getCommandTopic(ntfyTopic) {
    const clean = String(ntfyTopic || "")
      .trim()
      .replace(/^\/+/, "")
      .replace(/[^A-Za-z0-9_\s-]+/g, "")
      .trim()
      .replace(/\s+/g, "-")
      .replace(/^-+|-+$/g, "");
    if (!clean) return "";
    return clean.endsWith("-cmd") ? clean : `${clean}-cmd`;
  }

  async function parseAndValidateRemoteCommand(rawSseData, expectedPin, options = {}) {
    const cleanExpected = cryptoAuth && typeof cryptoAuth.normalizeAuthKey === "function"
      ? cryptoAuth.normalizeAuthKey(expectedPin)
      : (typeof expectedPin === "string" ? expectedPin.trim() : "");
    if (!cleanExpected) {
      return { valid: false, reason: "Auth key is not configured" };
    }
    if (!cryptoAuth) {
      return { valid: false, reason: "CryptoAuth module unavailable" };
    }

    let envelope = rawSseData;
    if (typeof rawSseData === "string") {
      const trimmed = rawSseData.trim();
      if (!trimmed.startsWith("{")) {
        return { valid: false, reason: "Non-JSON SSE message" };
      }
      try {
        envelope = JSON.parse(trimmed);
      } catch (_) {
        return { valid: false, reason: "Malformed JSON envelope" };
      }
    }

    if (!envelope || typeof envelope !== "object" || Array.isArray(envelope)) {
      return { valid: false, reason: "Invalid command envelope" };
    }

    let signedEnvelopeInput = envelope;
    if (Object.prototype.hasOwnProperty.call(envelope, "event")) {
      if (envelope.event !== "message") {
        return { valid: false, ignore: true, reason: `Ignored ntfy event "${envelope.event}"` };
      }
      if (typeof envelope.message !== "string") {
        return { valid: false, reason: "Missing ntfy message payload" };
      }
      const innerTrimmed = envelope.message.trim();
      if (!innerTrimmed.startsWith("{")) {
        return { valid: false, reason: "Non-JSON command message body" };
      }
      try {
        signedEnvelopeInput = JSON.parse(innerTrimmed);
      } catch (_) {
        return { valid: false, reason: "Malformed JSON command body" };
      }
    }

    if (!signedEnvelopeInput || typeof signedEnvelopeInput !== "object" || Array.isArray(signedEnvelopeInput)) {
      return { valid: false, reason: "Invalid signed command envelope" };
    }

    if (
      !Object.prototype.hasOwnProperty.call(signedEnvelopeInput, "v") &&
      Object.prototype.hasOwnProperty.call(signedEnvelopeInput, "pin")
    ) {
      return { valid: false, reason: "Plaintext PIN rejected: encrypted v2 envelope required" };
    }

    const effectiveStrictV2 = options.strictV2Only !== undefined
      ? Boolean(options.strictV2Only)
      : (typeof cryptoAuth.isMasterKeyFormat === "function" ? cryptoAuth.isMasterKeyFormat(cleanExpected) : false);
    const effectiveRequireCtx = options.requireContextBinding !== undefined
      ? Boolean(options.requireContextBinding)
      : effectiveStrictV2;
    const verification = await cryptoAuth.verifyEnvelope(signedEnvelopeInput, cleanExpected, {
      replayCache: options.replayCache || null,
      nowMs: options.nowMs !== undefined ? options.nowMs : Date.now(),
      maxClockSkewMs: options.maxClockSkewMs !== undefined ? options.maxClockSkewMs : cryptoAuth.MAX_CLOCK_SKEW_MS,
      strictV2Only: options.strictV2Only,
      rejectLegacyV1: options.rejectLegacyV1,
      expectedTopic: options.expectedTopic !== undefined ? options.expectedTopic : null,
      expectedChannel: options.expectedChannel !== undefined ? options.expectedChannel : null,
      requireContextBinding: effectiveRequireCtx
    });
    if (!verification.valid || !verification.payload) {
      return { valid: false, reason: verification.reason };
    }

    const payload = verification.payload;
    if (Object.prototype.hasOwnProperty.call(payload, "pin")) {
      return { valid: false, reason: "Plaintext PIN rejected inside signed command" };
    }
    if (Object.prototype.hasOwnProperty.call(payload, "pin_hash") && payload.pin_hash !== undefined && payload.pin_hash !== null) {
      if (typeof payload.pin_hash !== "string") {
        return { valid: false, reason: "Invalid pin_hash format" };
      }
      const matchesPinHash = await cryptoAuth.constantTimeEqualSecrets(payload.pin_hash.trim().toLowerCase(), await cryptoAuth.sha256Hex(cleanExpected));
      if (!matchesPinHash) {
        return { valid: false, reason: "Mismatched pin_hash" };
      }
    }

    if (typeof payload.cmd !== "string") {
      return { valid: false, reason: "Missing remote command" };
    }
    const normalizedCmd = payload.cmd.trim().toUpperCase();
    if (!ALLOWED_REMOTE_COMMANDS.includes(normalizedCmd)) {
      return { valid: false, reason: `Unsupported command "${payload.cmd}"` };
    }

    return {
      valid: true,
      cmd: normalizedCmd,
      id: typeof envelope.id === "string" ? envelope.id : "",
      time: typeof envelope.time === "number" ? envelope.time : null,
      nonce: verification.nonce,
      ts: verification.ts,
      source: typeof payload.source === "string" ? payload.source.trim() : ""
    };
  }

  function formatRemoteStatusSummary({
    state = {},
    latestSnapshot = null,
    velocity = null,
    prediction = null,
    nowMs = Date.now()
  } = {}) {
    const status = String(state.status || "IDLE").toUpperCase();
    const statusText = String(state.statusText || "Ready");
    const pollCount = Number(state.pollCount || 0);

    let holdLine = "Hold Timer: None";
    if (state.holdDeadlineAt && Number.isFinite(Number(state.holdDeadlineAt))) {
      const remSec = Math.max(0, Math.ceil((Number(state.holdDeadlineAt) - nowMs) / 1000));
      const seat = state.lockedMeta && state.lockedMeta.seatSummary ? ` (${state.lockedMeta.seatSummary})` : "";
      holdLine = `Hold Timer: ${formatDurationMMSS(remSec)} left${seat}`;
    }

    let nextPollLine = "";
    if ((status === "WATCHING" || status === "COOLING_DOWN") && state.nextPollAt) {
      const remSec = Math.max(0, Math.ceil((Number(state.nextPollAt) - nowMs) / 1000));
      nextPollLine = `Next Poll: in ${remSec}s`;
    }

    const openDates = latestSnapshot && Array.isArray(latestSnapshot.open_dates) && latestSnapshot.open_dates.length > 0
      ? latestSnapshot.open_dates.join(", ")
      : "None recorded yet";

    let targetLine = "Target Status: Awaiting snapshot";
    if (latestSnapshot) {
      const isOpen = Boolean(latestSnapshot.target_format_open || latestSnapshot.palazzo_imax_open);
      const avail = Number(latestSnapshot.target_available_count ?? latestSnapshot.palazzo_available_count ?? 0);
      const total = Number(latestSnapshot.target_total_count ?? latestSnapshot.palazzo_total_count ?? 0);
      targetLine = isOpen
        ? `Target Status: OPEN (${avail}/${total} available slots)`
        : "Target Status: Not open yet";
    }

    const demandTier = (velocity && velocity.demand_tier) || "LOW";
    const lines = [
      `State: ${status} — ${statusText}`,
      `Polls: ${pollCount}`,
      holdLine
    ];
    if (nextPollLine) lines.push(nextPollLine);
    lines.push(`Open Dates: ${openDates}`);
    lines.push(targetLine);
    lines.push(`Demand Tier: ${demandTier}`);
    if (prediction && prediction.has_prediction && prediction.message) {
      lines.push(`Prediction: ${prediction.message}`);
    }
    return lines.join("\n");
  }

  const CHIME_FREQUENCIES_HZ = [523.25, 659.25, 783.99, 1046.5];

  async function playChime(options = {}) {
    const AudioContextCtor =
      options.AudioContextCtor ||
      (typeof globalThis !== "undefined" ? (globalThis.AudioContext || globalThis.webkitAudioContext) : null);

    if (typeof AudioContextCtor !== "function") {
      return { ok: false, played: false, reason: "AudioContext unavailable" };
    }

    let ctx = null;
    try {
      ctx = new AudioContextCtor();
      if (ctx.state === "suspended" && typeof ctx.resume === "function") {
        try {
          await ctx.resume();
        } catch (_) {
          // Ignore resume rejection; check state below
        }
      }
      if (ctx.state === "suspended") {
        if (typeof ctx.close === "function") {
          try {
            await ctx.close();
          } catch (_) {
            // Ignore close errors
          }
        }
        return { ok: false, played: false, reason: "AudioContext suspended" };
      }

      const baseTime = Number.isFinite(ctx.currentTime) ? ctx.currentTime : 0;
      const stepSec = 0.11;
      const noteDurSec = 0.34;

      for (let i = 0; i < CHIME_FREQUENCIES_HZ.length; i++) {
        const freq = CHIME_FREQUENCIES_HZ[i];
        const startAt = baseTime + i * stepSec;
        const osc = ctx.createOscillator();
        const gain = ctx.createGain();
        osc.type = i === CHIME_FREQUENCIES_HZ.length - 1 ? "sine" : "triangle";
        osc.frequency.setValueAtTime(freq, startAt);

        gain.gain.setValueAtTime(0.0001, startAt);
        gain.gain.linearRampToValueAtTime(0.22, startAt + 0.015);
        gain.gain.exponentialRampToValueAtTime(0.0001, startAt + noteDurSec);

        osc.connect(gain);
        gain.connect(ctx.destination);
        osc.start(startAt);
        osc.stop(startAt + noteDurSec + 0.02);
      }

      const closeDelayMs = Number.isFinite(options.closeDelayMs) ? options.closeDelayMs : 1200;
      if (typeof ctx.close === "function" && closeDelayMs > 0) {
        const closeTimer = setTimeout(() => {
          try {
            Promise.resolve(ctx.close()).catch(() => {});
          } catch (_) {
            // Ignore close errors
          }
        }, closeDelayMs);
        if (closeTimer && typeof closeTimer.unref === "function") {
          closeTimer.unref();
        }
      }

      return { ok: true, played: true, notes: CHIME_FREQUENCIES_HZ.length };
    } catch (err) {
      if (ctx && typeof ctx.close === "function") {
        try {
          await ctx.close();
        } catch (_) {
          // Ignore close errors
        }
      }
      return {
        ok: false,
        played: false,
        reason: err && err.message ? err.message : String(err || "Audio playback failed")
      };
    }
  }

  return {
    DEFAULT_SEAT_HOLD_MINUTES,
    HOLD_DEADLINE_BUFFER_SECONDS,
    MIN_DETECTED_HOLD_SECONDS,
    MAX_DETECTED_HOLD_SECONDS,
    HOLD_CHECK_MIN_SECONDS,
    HOLD_CHECK_MAX_SECONDS,
    REBOOK_COOLDOWN_MIN_SECONDS,
    REBOOK_COOLDOWN_MAX_SECONDS,
    BACKOFF_FACTOR,
    BACKOFF_MAX_SECONDS,
    PATTERN_WATCH_MIN_SECONDS,
    PATTERN_WATCH_MAX_SECONDS,
    ALLOWED_REMOTE_COMMANDS,
    REMOTE_SSE_BACKOFF_INITIAL_MS,
    REMOTE_SSE_BACKOFF_MAX_MS,
    CHIME_FREQUENCIES_HZ,
    parseHoldCountdownSeconds,
    computeHoldDeadlineSeconds,
    isDistrictOrLocalUrl,
    evaluateCheckoutHoldState,
    computeTriangularJitterSeconds,
    computeBackoffDelaySeconds,
    computeHoldCheckIntervalSeconds,
    computeRebookCooldownSeconds,
    formatDurationMMSS,
    getCommandTopic,
    parseAndValidateRemoteCommand,
    formatRemoteStatusSummary,
    playChime
  };
}));

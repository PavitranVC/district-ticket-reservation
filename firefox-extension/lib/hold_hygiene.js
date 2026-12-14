(function (root, factory) {
  if (typeof module === "object" && module.exports) {
    module.exports = factory();
  } else {
    root.DistrictHoldHygiene = factory();
  }
}(typeof globalThis !== "undefined" ? globalThis : this, function () {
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

    if (CONFIRMED_URL_RE.test(cleanUrl)) {
      const isOrderSummaryOnly = /order-summary/i.test(cleanUrl) && !STRONG_CONFIRMED_URL_RE.test(cleanUrl);
      if (!(isOrderSummaryOnly && PREPAYMENT_CHECKOUT_UI_RE.test(text))) {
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
    parseHoldCountdownSeconds,
    computeHoldDeadlineSeconds,
    isDistrictOrLocalUrl,
    evaluateCheckoutHoldState,
    computeTriangularJitterSeconds,
    computeBackoffDelaySeconds,
    computeHoldCheckIntervalSeconds,
    computeRebookCooldownSeconds,
    formatDurationMMSS
  };
}));

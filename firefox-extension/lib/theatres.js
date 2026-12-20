(function (root, factory) {
  if (typeof module === "object" && module.exports) {
    module.exports = factory();
  } else {
    root.DistrictTheatres = factory();
  }
}(typeof globalThis !== "undefined" ? globalThis : this, function () {
  "use strict";

  const PRESET_THEATRES = [
    // Chennai
    {
      id: "pvr-palazzo-nexus-vijaya",
      region: "Chennai",
      label: "PVR Palazzo - The Nexus Vijaya Mall",
      requiredAll: ["palazzo"],
      requiredAny: ["pvr", "nexus", "vijaya"],
      exclude: ["vr mall", "anna nagar", "grand galada"]
    },
    {
      id: "pvr-sathyam-royapettah",
      region: "Chennai",
      label: "PVR Sathyam - Royapettah",
      requiredAll: ["sathyam"],
      requiredAny: ["pvr", "royapettah", "sathyam"],
      exclude: []
    },
    {
      id: "pvr-escape-express-avenue",
      region: "Chennai",
      label: "PVR Escape - Express Avenue",
      requiredAll: ["escape"],
      requiredAny: ["pvr", "express", "avenue", "royapettah", "escape"],
      exclude: []
    },
    {
      id: "pvr-luxe-phoenix-marketcity",
      region: "Chennai",
      label: "PVR Luxe - Phoenix MarketCity",
      requiredAll: [],
      requiredAny: ["luxe", "phoenix marketcity", "phoenix market city", "phoenix", "velachery"],
      exclude: []
    },
    {
      id: "pvr-vr-mall-anna-nagar",
      region: "Chennai",
      label: "PVR VR Mall - Anna Nagar",
      requiredAll: ["pvr"],
      requiredAny: ["vr mall", "vr chennai", "anna nagar"],
      exclude: ["palazzo", "nexus"]
    },
    {
      id: "pvr-grand-galada",
      region: "Chennai",
      label: "PVR Grand Galada",
      requiredAll: [],
      requiredAny: ["grand galada", "galada"],
      exclude: []
    },
    {
      id: "inox-national-arcot-road",
      region: "Chennai",
      label: "INOX National - Arcot Road",
      requiredAll: ["inox"],
      requiredAny: ["national", "arcot", "virugambakkam"],
      exclude: ["marina"]
    },
    {
      id: "inox-marina-mall",
      region: "Chennai",
      label: "INOX Marina Mall",
      requiredAll: ["inox"],
      requiredAny: ["marina"],
      exclude: []
    },
    {
      id: "ags-cinemas-chennai",
      region: "Chennai",
      label: "AGS Cinemas - T. Nagar / Navallur / Villivakkam",
      requiredAll: ["ags"],
      requiredAny: [],
      exclude: []
    },
    {
      id: "cinepolis-bsr-mall",
      region: "Chennai",
      label: "Cinepolis - BSR Mall",
      requiredAll: ["cinepolis"],
      requiredAny: ["bsr", "thoraipakkam", "omr"],
      exclude: []
    },

    // Vellore
    {
      id: "pvr-velocity-silk-mill",
      region: "Vellore",
      label: "PVR Velocity - Silk Mill",
      requiredAll: [],
      requiredAny: ["velocity", "silk mill"],
      exclude: []
    },
    {
      id: "galaxy-cinemas-katpadi",
      region: "Vellore",
      label: "Galaxy Cinemas - Katpadi",
      requiredAll: ["galaxy"],
      requiredAny: ["katpadi", "vellore", "cinemas", "theatre", "multiplex", "galaxy"],
      exclude: []
    },
    {
      id: "venus-cinemas-vellore",
      region: "Vellore",
      label: "Venus Cinemas - Vellore",
      requiredAll: ["venus"],
      requiredAny: ["vellore", "cinemas", "theatre", "venus"],
      exclude: []
    },
    {
      id: "vishnu-cinemas-vellore",
      region: "Vellore",
      label: "Vishnu Cinemas - Vellore",
      requiredAll: ["vishnu"],
      requiredAny: ["vellore", "cinemas", "theatre", "vishnu"],
      exclude: []
    },
    {
      id: "apsara-theatre-vellore",
      region: "Vellore",
      label: "Apsara Theatre - Vellore",
      requiredAll: ["apsara"],
      requiredAny: ["vellore", "theatre", "cinemas", "apsara"],
      exclude: []
    }
  ];

  const DEFAULT_CONFIG = {
    movieNames: "Dune: Part Three, Dune 3, Dune Messiah, Dune",
    directMovieUrl: "https://www.district.in/movies/dune-part-three-movie-tickets-in-chennai-MV207332",
    region: "Chennai",
    selectedTheatreIds: ["pvr-palazzo-nexus-vijaya"],
    customTheatreKeywords: "",
    showFormat: "IMAX 2D",
    targetDate: "27",
    targetMonthHint: "Dec",
    preferredTime: "1:05 PM",
    timeWindowMinutes: 15,
    seatCount: 1,
    preferredRows: "H, F, I, G, E",
    excludedTiers: ["Box", "VIP", "Recliner"],
    jitterMinSeconds: 45,
    jitterMaxSeconds: 60,
    seatHoldMinutes: 8,
    autoRebookOnExpire: true,
    patternWatchEnabled: false,
    remoteControlEnabled: true,
    authKey: "",
    remotePin: "",
    strictV2Only: true,
    topicLocked: false,
    ntfyServer: "https://ntfy.sh",
    ntfyTopic: "district-palazzo-dune3-chennai-alert",
    ntfyToken: "",
    telegramEnabled: false,
    telegramBotToken: "",
    telegramChatId: "",
    discordEnabled: false,
    discordWebhookUrl: "",
    pushoverEnabled: false,
    pushoverAppToken: "",
    pushoverUserKey: "",
    pushoverPriority: 2,
    emailEnabled: false,
    resendApiKey: "",
    emailTo: "",
    emailFrom: "onboarding@resend.dev",
    gmailWebhookEnabled: false,
    gmailWebhookUrl: "",
    gmailWebhookSecret: "",
    gmailTo: "",
    whatsappEnabled: false,
    whatsappPhone: "",
    whatsappApiKey: "",
    whatsappBridgeEnabled: false,
    whatsappBridgeUrl: "http://127.0.0.1:8787/send",
    whatsappBridgeToken: "",
    whatsappBridgeRecipients: "",
    signalEnabled: false,
    signalPhone: "",
    signalApiKey: "",
    laptopChimeEnabled: true
  };

  function generateAuthKey() {
    const bytes = new Uint8Array(32);
    if (typeof globalThis !== "undefined" && globalThis.crypto && typeof globalThis.crypto.getRandomValues === "function") {
      globalThis.crypto.getRandomValues(bytes);
    } else if (typeof module === "object" && module.exports && typeof require === "function") {
      const nodeCrypto = require("node:crypto");
      bytes.set(nodeCrypto.randomBytes(32));
    } else {
      throw new Error("Secure CSPRNG unavailable for generating auth key.");
    }
    let hex = "";
    for (let i = 0; i < bytes.length; i++) {
      hex += bytes[i].toString(16).padStart(2, "0");
    }
    return `dtk_${hex}`;
  }

  function generateRemotePin() {
    return generateAuthKey();
  }

  function parseBooleanFlag(rawVal, fallback) {
    if (typeof rawVal === "string") {
      const cleanedFlag = rawVal.trim().toLowerCase();
      if (!cleanedFlag) return fallback;
      return !["false", "0", "no", "off"].includes(cleanedFlag);
    }
    if (rawVal === undefined || rawVal === null) {
      return fallback;
    }
    return Boolean(rawVal);
  }

  const LOOPBACK_HOSTS = new Set(["127.0.0.1", "localhost", "[::1]"]);

  function hasAuthorityUserinfoOrBackslash(clean) {
    const match = clean.match(/^[a-zA-Z][a-zA-Z0-9+.-]*:\/\/([^/?#]*)/);
    return Boolean(match && (match[1].includes("@") || match[1].includes("\\")));
  }

  function isValidPort(parsed) {
    if (!parsed || parsed.port === "") return true;
    const portNum = Number(parsed.port);
    return Number.isInteger(portNum) && portNum >= 1 && portNum <= 65535;
  }

  function isStrictHttpsUrl(url) {
    const clean = String(url || "").trim();
    if (!clean || !/^https:\/\//i.test(clean) || /\s|\\/.test(clean) || hasAuthorityUserinfoOrBackslash(clean)) return false;
    try {
      const parsed = new URL(clean);
      if (parsed.protocol !== "https:" || !parsed.hostname) return false;
      if (!isValidPort(parsed)) return false;
      return !parsed.username && !parsed.password;
    } catch (_) {
      return false;
    }
  }

  function isDistrictUrl(url) {
    const clean = String(url || "").trim();
    if (!isStrictHttpsUrl(clean)) return false;
    try {
      const parsed = new URL(clean);
      const host = parsed.hostname.toLowerCase();
      if (parsed.port && parsed.port !== "443") return false;
      return host === "district.in" || host === "www.district.in";
    } catch (_) {
      return false;
    }
  }

  function isLoopbackBridgeUrl(url) {
    const clean = String(url || "").trim();
    if (!clean || !/^https?:\/\//i.test(clean) || /\s|\\/.test(clean) || hasAuthorityUserinfoOrBackslash(clean)) return false;
    try {
      const parsed = new URL(clean);
      if (parsed.protocol !== "http:" && parsed.protocol !== "https:") return false;
      if (!isValidPort(parsed)) return false;
      if (parsed.username || parsed.password) return false;
      return LOOPBACK_HOSTS.has(parsed.hostname.toLowerCase());
    } catch (_) {
      return false;
    }
  }

  function sanitizeNtfyTopic(raw) {
    return String(raw || "")
      .trim()
      .replace(/^\/+/, "")
      .replace(/[^A-Za-z0-9_\s-]+/g, "")
      .trim()
      .replace(/\s+/g, "-")
      .replace(/^-+|-+$/g, "");
  }

  function isValidNtfyToken(raw) {
    const clean = String(raw ?? "").trim();
    if (!clean) return false;
    // eslint-disable-next-line no-control-regex
    return clean.length <= 512 && !/[\s\x00-\x1f\x7f]/.test(clean);
  }

  function parsePreferredRows(raw) {
    if (raw === undefined || raw === null) return [];
    const rawItems = Array.isArray(raw) ? raw : [raw];
    const seen = new Set();
    const out = [];
    for (const item of rawItems) {
      const parts = String(item ?? "").split(/[\s,;]+/);
      for (const part of parts) {
        const cleaned = part.trim().toUpperCase();
        if (cleaned && !seen.has(cleaned)) {
          seen.add(cleaned);
          out.push(cleaned);
        }
      }
    }
    return out;
  }

  function parseBoundedInt(value, fallback, min, max) {
    const parsed = typeof value === "number" ? Math.trunc(value) : parseInt(String(value ?? ""), 10);
    if (!Number.isFinite(parsed)) return fallback;
    let clamped = Math.max(min, parsed);
    if (typeof max === "number") {
      clamped = Math.min(max, clamped);
    }
    return clamped;
  }

  function normalizeConfig(rawConfig) {
    const merged = Object.assign({}, DEFAULT_CONFIG, rawConfig || {});
    const jitterMin = parseBoundedInt(merged.jitterMinSeconds, DEFAULT_CONFIG.jitterMinSeconds, 5, 600);
    const jitterMax = Math.max(
      jitterMin,
      parseBoundedInt(merged.jitterMaxSeconds, DEFAULT_CONFIG.jitterMaxSeconds, 5, 600)
    );

    merged.movieNames = String(merged.movieNames || "").trim();
    merged.directMovieUrl = String(merged.directMovieUrl || "").trim();
    merged.region = String(merged.region || DEFAULT_CONFIG.region);
    merged.selectedTheatreIds = Array.isArray(merged.selectedTheatreIds)
      ? merged.selectedTheatreIds.map((id) => String(id)).filter(Boolean)
      : DEFAULT_CONFIG.selectedTheatreIds.slice();
    merged.customTheatreKeywords = String(merged.customTheatreKeywords || "").trim();
    merged.showFormat = String(merged.showFormat || DEFAULT_CONFIG.showFormat);
    merged.targetDate = String(merged.targetDate || "").trim();
    merged.targetMonthHint = String(merged.targetMonthHint || "").trim();
    merged.preferredTime = String(merged.preferredTime || "").trim();
    merged.timeWindowMinutes = parseBoundedInt(merged.timeWindowMinutes, DEFAULT_CONFIG.timeWindowMinutes, 0, 180);
    merged.seatCount = parseBoundedInt(merged.seatCount, DEFAULT_CONFIG.seatCount, 1, 6);
    const rawPreferredRows =
      rawConfig && Object.prototype.hasOwnProperty.call(rawConfig, "preferredRows") && rawConfig.preferredRows !== undefined
        ? rawConfig.preferredRows
        : DEFAULT_CONFIG.preferredRows;
    merged.preferredRows = parsePreferredRows(rawPreferredRows);
    merged.excludedTiers = Array.isArray(merged.excludedTiers)
      ? merged.excludedTiers.map((t) => String(t).trim()).filter(Boolean)
      : DEFAULT_CONFIG.excludedTiers.slice();
    merged.jitterMinSeconds = jitterMin;
    merged.jitterMaxSeconds = jitterMax;
    merged.seatHoldMinutes = parseBoundedInt(merged.seatHoldMinutes, DEFAULT_CONFIG.seatHoldMinutes, 1, 60);

    const hasAutoRebook = rawConfig && Object.prototype.hasOwnProperty.call(rawConfig, "autoRebookOnExpire");
    merged.autoRebookOnExpire = parseBooleanFlag(
      hasAutoRebook ? rawConfig.autoRebookOnExpire : DEFAULT_CONFIG.autoRebookOnExpire,
      DEFAULT_CONFIG.autoRebookOnExpire
    );

    const hasPatternWatch = rawConfig && Object.prototype.hasOwnProperty.call(rawConfig, "patternWatchEnabled");
    merged.patternWatchEnabled = parseBooleanFlag(
      hasPatternWatch ? rawConfig.patternWatchEnabled : DEFAULT_CONFIG.patternWatchEnabled,
      DEFAULT_CONFIG.patternWatchEnabled
    );

    const hasRemoteControl = rawConfig && Object.prototype.hasOwnProperty.call(rawConfig, "remoteControlEnabled");
    merged.remoteControlEnabled = parseBooleanFlag(
      hasRemoteControl ? rawConfig.remoteControlEnabled : DEFAULT_CONFIG.remoteControlEnabled,
      DEFAULT_CONFIG.remoteControlEnabled
    );

    const rawAuthKey = String(merged.authKey ?? "").trim();
    const rawPin = String(merged.remotePin ?? "").trim();
    let effKey = rawAuthKey || rawPin || generateAuthKey();
    const dtkMatch = /^dtk_([0-9a-fA-F]{64})$/i.exec(effKey);
    if (dtkMatch) {
      effKey = `dtk_${dtkMatch[1].toLowerCase()}`;
    }
    merged.authKey = effKey;
    merged.remotePin = effKey;

    const hasStrictV2 = rawConfig && Object.prototype.hasOwnProperty.call(rawConfig, "strictV2Only");
    const hasRejectV1 = rawConfig && Object.prototype.hasOwnProperty.call(rawConfig, "rejectLegacyV1");
    const defaultStrictV2 = /^dtk_[0-9a-f]{64}$/i.test(effKey);
    if (hasRejectV1) {
      merged.strictV2Only = parseBooleanFlag(rawConfig.rejectLegacyV1, defaultStrictV2);
    } else if (hasStrictV2) {
      merged.strictV2Only = parseBooleanFlag(rawConfig.strictV2Only, defaultStrictV2);
    } else {
      merged.strictV2Only = defaultStrictV2;
    }

    const hasTopicLocked = rawConfig && Object.prototype.hasOwnProperty.call(rawConfig, "topicLocked");
    merged.topicLocked = parseBooleanFlag(
      hasTopicLocked ? rawConfig.topicLocked : DEFAULT_CONFIG.topicLocked,
      DEFAULT_CONFIG.topicLocked
    );

    const rawServer = String(merged.ntfyServer ?? "").trim().replace(/\/+$/, "");
    merged.ntfyServer = rawServer || DEFAULT_CONFIG.ntfyServer;
    merged.ntfyTopic = sanitizeNtfyTopic(merged.ntfyTopic);
    const rawNtfyToken = String(merged.ntfyToken ?? "").trim();
    merged.ntfyToken = rawNtfyToken && isValidNtfyToken(rawNtfyToken) ? rawNtfyToken : "";

    const hasBoolFlag = (key) => rawConfig && Object.prototype.hasOwnProperty.call(rawConfig, key);
    merged.telegramEnabled = parseBooleanFlag(
      hasBoolFlag("telegramEnabled") ? rawConfig.telegramEnabled : DEFAULT_CONFIG.telegramEnabled,
      DEFAULT_CONFIG.telegramEnabled
    );
    merged.telegramBotToken = String(merged.telegramBotToken ?? "").trim();
    merged.telegramChatId = String(merged.telegramChatId ?? "").trim();

    merged.discordEnabled = parseBooleanFlag(
      hasBoolFlag("discordEnabled") ? rawConfig.discordEnabled : DEFAULT_CONFIG.discordEnabled,
      DEFAULT_CONFIG.discordEnabled
    );
    merged.discordWebhookUrl = String(merged.discordWebhookUrl ?? "").trim();

    merged.pushoverEnabled = parseBooleanFlag(
      hasBoolFlag("pushoverEnabled") ? rawConfig.pushoverEnabled : DEFAULT_CONFIG.pushoverEnabled,
      DEFAULT_CONFIG.pushoverEnabled
    );
    merged.pushoverAppToken = String(merged.pushoverAppToken ?? "").trim();
    merged.pushoverUserKey = String(merged.pushoverUserKey ?? "").trim();
    merged.pushoverPriority = parseBoundedInt(merged.pushoverPriority, DEFAULT_CONFIG.pushoverPriority, -2, 2);

    merged.emailEnabled = parseBooleanFlag(
      hasBoolFlag("emailEnabled") ? rawConfig.emailEnabled : DEFAULT_CONFIG.emailEnabled,
      DEFAULT_CONFIG.emailEnabled
    );
    merged.resendApiKey = String(merged.resendApiKey ?? "").trim();
    merged.emailTo = String(merged.emailTo ?? "").trim();
    merged.emailFrom = String(merged.emailFrom ?? "").trim() || DEFAULT_CONFIG.emailFrom;

    merged.gmailWebhookEnabled = parseBooleanFlag(
      hasBoolFlag("gmailWebhookEnabled") ? rawConfig.gmailWebhookEnabled : DEFAULT_CONFIG.gmailWebhookEnabled,
      DEFAULT_CONFIG.gmailWebhookEnabled
    );
    const rawGmailUrl = String(merged.gmailWebhookUrl ?? "").trim();
    merged.gmailWebhookUrl = isStrictHttpsUrl(rawGmailUrl) ? rawGmailUrl : "";
    merged.gmailWebhookSecret = String(merged.gmailWebhookSecret ?? "").trim();
    merged.gmailTo = String(merged.gmailTo ?? "").trim();

    for (const prefix of ["whatsapp", "signal"]) {
      const enabledKey = `${prefix}Enabled`;
      const phoneKey = `${prefix}Phone`;
      const apiKeyKey = `${prefix}ApiKey`;
      merged[enabledKey] = parseBooleanFlag(
        hasBoolFlag(enabledKey) ? rawConfig[enabledKey] : DEFAULT_CONFIG[enabledKey],
        DEFAULT_CONFIG[enabledKey]
      );
      merged[phoneKey] = String(merged[phoneKey] ?? "").trim();
      merged[apiKeyKey] = String(merged[apiKeyKey] ?? "").trim();
    }

    merged.whatsappBridgeEnabled = parseBooleanFlag(
      hasBoolFlag("whatsappBridgeEnabled") ? rawConfig.whatsappBridgeEnabled : DEFAULT_CONFIG.whatsappBridgeEnabled,
      DEFAULT_CONFIG.whatsappBridgeEnabled
    );
    const rawBridgeUrl = String(merged.whatsappBridgeUrl ?? "").trim().replace(/\/+$/, "");
    if (!rawBridgeUrl) {
      merged.whatsappBridgeUrl = DEFAULT_CONFIG.whatsappBridgeUrl;
    } else if (isLoopbackBridgeUrl(rawBridgeUrl) || isStrictHttpsUrl(rawBridgeUrl)) {
      merged.whatsappBridgeUrl = rawBridgeUrl;
    } else {
      merged.whatsappBridgeUrl = "";
    }
    merged.whatsappBridgeToken = String(merged.whatsappBridgeToken ?? "").trim();
    merged.whatsappBridgeRecipients = String(merged.whatsappBridgeRecipients ?? "").trim();

    merged.laptopChimeEnabled = parseBooleanFlag(
      hasBoolFlag("laptopChimeEnabled") ? rawConfig.laptopChimeEnabled : DEFAULT_CONFIG.laptopChimeEnabled,
      DEFAULT_CONFIG.laptopChimeEnabled
    );

    return merged;
  }

  function getTheatresByRegion(region) {
    if (region === "Chennai" || region === "Vellore") {
      return PRESET_THEATRES.filter((t) => t.region === region);
    }
    return PRESET_THEATRES.slice();
  }

  function getCitySlugForRegion(region) {
    if (region === "Vellore") return "vellore";
    if (region === "Chennai") return "chennai";
    return "chennai";
  }

  function getTargetCitySlugs(config) {
    const cfg = config || DEFAULT_CONFIG;
    const selectedIds = new Set(Array.isArray(cfg.selectedTheatreIds) ? cfg.selectedTheatreIds : []);
    const selectedRegions = new Set();
    for (const preset of PRESET_THEATRES) {
      if (selectedIds.has(preset.id)) {
        selectedRegions.add(preset.region.toLowerCase());
      }
    }

    const hasCustom = Boolean(String(cfg.customTheatreKeywords || "").trim());
    const region = String(cfg.region || "Chennai");

    if (region === "Vellore") {
      if (selectedRegions.has("chennai")) return ["vellore", "chennai"];
      return ["vellore"];
    }
    if (region === "Chennai") {
      if (selectedRegions.has("vellore") && !selectedRegions.has("chennai")) return ["vellore"];
      if (selectedRegions.has("vellore") && selectedRegions.has("chennai")) return ["chennai", "vellore"];
      return ["chennai"];
    }
    if (region === "Chennai + Vellore") {
      if (!hasCustom && selectedRegions.size === 1) {
        return Array.from(selectedRegions);
      }
      return ["chennai", "vellore"];
    }

    // Custom region
    if (selectedRegions.size > 0) {
      return Array.from(selectedRegions);
    }
    return ["chennai"];
  }

  function rewriteMovieUrlForCity(url, citySlug) {
    const raw = String(url || "").trim();
    const slug = String(citySlug || "chennai").trim().toLowerCase();
    if (!raw || !isDistrictUrl(raw)) return "";
    if (!raw.includes(`-in-${slug}-`) && raw.includes("-movie-tickets-MV")) {
      return raw.replace("-movie-tickets-MV", `-movie-tickets-in-${slug}-MV`);
    }
    if (!raw.includes(`-in-${slug}-`) && raw.includes("-movie-tickets-in-")) {
      return raw.replace(/-movie-tickets-in-[^/]+-MV/, `-movie-tickets-in-${slug}-MV`);
    }
    return raw;
  }

  return {
    PRESET_THEATRES,
    DEFAULT_CONFIG,
    generateAuthKey,
    generateRemotePin,
    hasAuthorityUserinfoOrBackslash,
    isValidPort,
    isStrictHttpsUrl,
    isDistrictUrl,
    isLoopbackBridgeUrl,
    sanitizeNtfyTopic,
    isValidNtfyToken,
    parsePreferredRows,
    normalizeConfig,
    getTheatresByRegion,
    getCitySlugForRegion,
    getTargetCitySlugs,
    rewriteMovieUrlForCity
  };
}));

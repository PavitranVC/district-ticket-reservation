(function () {
  "use strict";

  const {
    DEFAULT_CONFIG,
    PRESET_THEATRES,
    generateAuthKey,
    getTheatresByRegion,
    isStrictHttpsUrl,
    isDistrictUrl,
    isLoopbackBridgeUrl,
    normalizeConfig,
    sanitizeNtfyTopic,
    rewriteMovieUrlForCity,
    getCitySlugForRegion
  } = globalThis.DistrictTheatres;
  const matcher = globalThis.DistrictMatcher;
  const holdHygiene = globalThis.DistrictHoldHygiene;
  const patternTracker = globalThis.DistrictPatternTracker;
  const cryptoAuth = globalThis.DistrictCryptoAuth;
  const qrCode = globalThis.DistrictQrCode;
  const multiNotifier = globalThis.DistrictMultiNotifier;

  const QR_TTL_SECONDS = 30;

  const els = {
    statusBadge: document.getElementById("statusBadge"),
    statusDetail: document.getElementById("statusDetail"),
    countdownText: document.getElementById("countdownText"),
    movieNames: document.getElementById("movieNames"),
    directMovieUrl: document.getElementById("directMovieUrl"),
    region: document.getElementById("region"),
    theatreSearch: document.getElementById("theatreSearch"),
    selectVisibleBtn: document.getElementById("selectVisibleBtn"),
    clearTheatresBtn: document.getElementById("clearTheatresBtn"),
    theatreList: document.getElementById("theatreList"),
    selectedTheatreCount: document.getElementById("selectedTheatreCount"),
    customTheatreKeywords: document.getElementById("customTheatreKeywords"),
    showFormat: document.getElementById("showFormat"),
    targetDate: document.getElementById("targetDate"),
    targetMonthHint: document.getElementById("targetMonthHint"),
    preferredTime: document.getElementById("preferredTime"),
    timeWindowMinutes: document.getElementById("timeWindowMinutes"),
    seatCount: document.getElementById("seatCount"),
    preferredRows: document.getElementById("preferredRows"),
    jitterMinSeconds: document.getElementById("jitterMinSeconds"),
    jitterMaxSeconds: document.getElementById("jitterMaxSeconds"),
    seatHoldMinutes: document.getElementById("seatHoldMinutes"),
    autoRebookOnExpire: document.getElementById("autoRebookOnExpire"),
    demandTierBadge: document.getElementById("demandTierBadge"),
    patternOpenDates: document.getElementById("patternOpenDates"),
    patternTargetStatus: document.getElementById("patternTargetStatus"),
    patternDropWindow: document.getElementById("patternDropWindow"),
    patternMetaText: document.getElementById("patternMetaText"),
    patternWatchEnabled: document.getElementById("patternWatchEnabled"),
    applyRecommendedBtn: document.getElementById("applyRecommendedBtn"),
    patternFeedback: document.getElementById("patternFeedback"),
    ntfyTopic: document.getElementById("ntfyTopic"),
    ntfyServer: document.getElementById("ntfyServer"),
    ntfyToken: document.getElementById("ntfyToken"),
    toggleTopicLockBtn: document.getElementById("toggleTopicLockBtn"),
    topicLockStatusText: document.getElementById("topicLockStatusText"),
    remoteControlEnabled: document.getElementById("remoteControlEnabled"),
    strictV2Only: document.getElementById("strictV2Only"),
    rotateKeyBtn: document.getElementById("rotateKeyBtn"),
    pairedKeyDisplay: document.getElementById("pairedKeyDisplay"),
    pairPhoneQrBtn: document.getElementById("pairPhoneQrBtn"),
    toggleImportKeyBtn: document.getElementById("toggleImportKeyBtn"),
    qrPairingBox: document.getElementById("qrPairingBox"),
    qrCountdownText: document.getElementById("qrCountdownText"),
    qrCanvas: document.getElementById("qrCanvas"),
    qrMetaText: document.getElementById("qrMetaText"),
    copyPairingJsonBtn: document.getElementById("copyPairingJsonBtn"),
    closeQrBtn: document.getElementById("closeQrBtn"),
    importKeyBox: document.getElementById("importKeyBox"),
    importKeyInput: document.getElementById("importKeyInput"),
    confirmImportKeyBtn: document.getElementById("confirmImportKeyBtn"),
    cancelImportKeyBtn: document.getElementById("cancelImportKeyBtn"),
    pairingFeedbackText: document.getElementById("pairingFeedbackText"),
    remoteCmdTopicText: document.getElementById("remoteCmdTopicText"),
    nativeSyncBadge: document.getElementById("nativeSyncBadge"),
    remoteSseBadge: document.getElementById("remoteSseBadge"),
    backupChannelsDetails: document.getElementById("backupChannelsDetails"),
    backupActiveBadge: document.getElementById("backupActiveBadge"),
    laptopChimeEnabled: document.getElementById("laptopChimeEnabled"),
    telegramEnabled: document.getElementById("telegramEnabled"),
    telegramBotToken: document.getElementById("telegramBotToken"),
    telegramChatId: document.getElementById("telegramChatId"),
    discordEnabled: document.getElementById("discordEnabled"),
    discordWebhookUrl: document.getElementById("discordWebhookUrl"),
    pushoverEnabled: document.getElementById("pushoverEnabled"),
    pushoverAppToken: document.getElementById("pushoverAppToken"),
    pushoverUserKey: document.getElementById("pushoverUserKey"),
    pushoverPriority: document.getElementById("pushoverPriority"),
    emailEnabled: document.getElementById("emailEnabled"),
    resendApiKey: document.getElementById("resendApiKey"),
    emailTo: document.getElementById("emailTo"),
    emailFrom: document.getElementById("emailFrom"),
    gmailWebhookEnabled: document.getElementById("gmailWebhookEnabled"),
    gmailWebhookUrl: document.getElementById("gmailWebhookUrl"),
    gmailWebhookSecret: document.getElementById("gmailWebhookSecret"),
    gmailTo: document.getElementById("gmailTo"),
    whatsappEnabled: document.getElementById("whatsappEnabled"),
    whatsappPhone: document.getElementById("whatsappPhone"),
    whatsappApiKey: document.getElementById("whatsappApiKey"),
    whatsappBridgeEnabled: document.getElementById("whatsappBridgeEnabled"),
    whatsappBridgeUrl: document.getElementById("whatsappBridgeUrl"),
    whatsappBridgeToken: document.getElementById("whatsappBridgeToken"),
    whatsappBridgeRecipients: document.getElementById("whatsappBridgeRecipients"),
    signalEnabled: document.getElementById("signalEnabled"),
    signalPhone: document.getElementById("signalPhone"),
    signalApiKey: document.getElementById("signalApiKey"),
    startBtn: document.getElementById("startBtn"),
    stopBtn: document.getElementById("stopBtn"),
    testAlarmBtn: document.getElementById("testAlarmBtn"),
    clearLogsBtn: document.getElementById("clearLogsBtn"),
    logBox: document.getElementById("logBox")
  };

  let currentConfig = normalizeConfig(DEFAULT_CONFIG);
  let currentState = { status: "IDLE", statusText: "Ready — configure target and start watcher", nextPollAt: null };
  let currentRemoteState = { status: "OFF", commandTopic: "", lastError: null };
  let currentNativeSyncState = { status: "OFF", lastSyncedAt: null, fingerprint: "", lastError: null };
  let latestRecommendations = null;

  let qrCountdownTimerId = null;
  let qrExpiresAtMs = 0;
  let ephemeralPairingJson = "";
  let persistDebounceTimerId = null;

  function cancelDebouncedPersist() {
    if (persistDebounceTimerId !== null) {
      clearTimeout(persistDebounceTimerId);
      persistDebounceTimerId = null;
    }
  }

  function scheduleDebouncedPersist() {
    cancelDebouncedPersist();
    persistDebounceTimerId = setTimeout(() => {
      persistDebounceTimerId = null;
      persistConfig();
    }, 300);
  }

  function setPairingFeedback(message, isWarn = false) {
    if (!els.pairingFeedbackText) return;
    if (!message) {
      els.pairingFeedbackText.textContent = "";
      els.pairingFeedbackText.classList.add("hidden");
      return;
    }
    els.pairingFeedbackText.textContent = message;
    els.pairingFeedbackText.className = `remote-topic-hint ${isWarn ? "warn" : ""}`;
    els.pairingFeedbackText.classList.remove("hidden");
  }

  function clearEphemeralQr({ statusMessage = "" } = {}) {
    if (qrCountdownTimerId !== null) {
      clearInterval(qrCountdownTimerId);
      qrCountdownTimerId = null;
    }
    qrExpiresAtMs = 0;
    ephemeralPairingJson = "";
    if (qrCode && els.qrCanvas) {
      qrCode.clearCanvas(els.qrCanvas);
    }
    if (els.qrPairingBox) {
      els.qrPairingBox.classList.add("hidden");
    }
    if (els.qrCountdownText) {
      els.qrCountdownText.textContent = "0s";
    }
    if (els.copyPairingJsonBtn) {
      els.copyPairingJsonBtn.disabled = true;
      els.copyPairingJsonBtn.textContent = "Copy Pairing JSON (One-Time)";
    }
    if (els.qrMetaText) {
      els.qrMetaText.textContent = "QR cleared";
    }
    if (statusMessage) {
      setPairingFeedback(statusMessage);
    }
  }

  async function ensureCustomNtfyPermission(server) {
    const clean = String(server || "").trim().replace(/\/+$/, "");
    if (!clean || clean === DEFAULT_CONFIG.ntfyServer || !isStrictHttpsUrl(clean)) {
      return true;
    }
    if (
      typeof browser === "undefined" ||
      !browser ||
      !browser.permissions ||
      typeof browser.permissions.request !== "function"
    ) {
      return true;
    }
    let origin;
    try {
      origin = new URL(clean).origin;
    } catch (_) {
      return false;
    }
    try {
      if (origin === new URL(DEFAULT_CONFIG.ntfyServer).origin) {
        return true;
      }
    } catch (_) {
      // Ignore fallback default origin parse error
    }
    const originPattern = `${origin}/*`;
    try {
      const granted = await browser.permissions.request({ origins: [originPattern] });
      if (!granted) {
        setPairingFeedback(
          `Host permission denied for ${originPattern} — custom ntfy alerts and remote SSE may fail.`,
          true
        );
        return false;
      }
      return true;
    } catch (err) {
      const msg = err && err.message ? err.message : String(err || "Permission request failed");
      setPairingFeedback(`Could not request host permission for ${originPattern}: ${msg}`, true);
      return false;
    }
  }

  async function renderKeyFingerprint(cfg) {
    if (!els.pairedKeyDisplay) return;
    const effectiveCfg = cfg || currentConfig;
    const activeKey = String((effectiveCfg && (effectiveCfg.authKey || effectiveCfg.remotePin)) || "").trim();
    if (!activeKey) {
      els.pairedKeyDisplay.textContent = "Not paired — generate or import a 256-bit key";
      els.pairedKeyDisplay.style.color = "#fbbf24";
      return;
    }
    if (effectiveCfg && effectiveCfg.authKeyAutoGenerated === true) {
      els.pairedKeyDisplay.textContent = "Key created - phone not paired yet";
      els.pairedKeyDisplay.style.color = "#fbbf24";
      return;
    }
    if (cryptoAuth && typeof cryptoAuth.keyFingerprint === "function") {
      try {
        const fp = await cryptoAuth.keyFingerprint(activeKey);
        const modeTag = cryptoAuth.isMasterKeyFormat(activeKey) ? "256-bit" : "Legacy";
        els.pairedKeyDisplay.textContent = `${fp.display} • ${modeTag}`;
        els.pairedKeyDisplay.style.color = "#34d399";
        return;
      } catch (_) {
        // Fallback below
      }
    }
    const last4 = activeKey.length >= 4 ? activeKey.slice(-4) : activeKey;
    els.pairedKeyDisplay.textContent = `Paired Key: ••••${last4}`;
    els.pairedKeyDisplay.style.color = "#34d399";
  }

  function readRawFormValues() {
    const rawMin = parseInt(els.jitterMinSeconds.value, 10);
    const rawMax = parseInt(els.jitterMaxSeconds.value, 10);
    const rawWindow = parseInt(els.timeWindowMinutes.value, 10);
    const rawSeats = parseInt(els.seatCount.value, 10);
    const rawHold = parseInt(els.seatHoldMinutes.value, 10);
    const activeKey = String(currentConfig.authKey || currentConfig.remotePin || "").trim();

    return {
      movieNames: els.movieNames.value.trim(),
      directMovieUrl: els.directMovieUrl.value.trim(),
      region: els.region.value,
      selectedTheatreIds: currentConfig.selectedTheatreIds,
      customTheatreKeywords: els.customTheatreKeywords.value.trim(),
      showFormat: els.showFormat.value,
      targetDate: els.targetDate.value.trim(),
      targetMonthHint: els.targetMonthHint.value.trim(),
      preferredTime: els.preferredTime.value.trim(),
      timeWindowMinutes: Number.isFinite(rawWindow) ? Math.max(0, rawWindow) : DEFAULT_CONFIG.timeWindowMinutes,
      seatCount: Number.isFinite(rawSeats) ? Math.max(1, Math.min(6, rawSeats)) : DEFAULT_CONFIG.seatCount,
      preferredRows: els.preferredRows ? els.preferredRows.value.trim() : DEFAULT_CONFIG.preferredRows,
      jitterMinSeconds: Number.isFinite(rawMin) ? Math.max(5, rawMin) : DEFAULT_CONFIG.jitterMinSeconds,
      jitterMaxSeconds: Number.isFinite(rawMax) ? Math.max(5, rawMax) : DEFAULT_CONFIG.jitterMaxSeconds,
      seatHoldMinutes: Number.isFinite(rawHold) ? Math.max(1, Math.min(60, rawHold)) : DEFAULT_CONFIG.seatHoldMinutes,
      autoRebookOnExpire: Boolean(els.autoRebookOnExpire.checked),
      patternWatchEnabled: Boolean(els.patternWatchEnabled.checked),
      remoteControlEnabled: Boolean(els.remoteControlEnabled.checked),
      strictV2Only: els.strictV2Only ? Boolean(els.strictV2Only.checked) : DEFAULT_CONFIG.strictV2Only,
      authKey: activeKey,
      remotePin: activeKey,
      authKeyAutoGenerated: Boolean(currentConfig.authKeyAutoGenerated),
      topicLocked: Boolean(currentConfig.topicLocked),
      ntfyTopic: els.ntfyTopic.disabled ? currentConfig.ntfyTopic : sanitizeNtfyTopic(els.ntfyTopic.value),
      ntfyServer: (els.ntfyServer.value.trim() || DEFAULT_CONFIG.ntfyServer).replace(/\/+$/, ""),
      ntfyToken: els.ntfyToken ? els.ntfyToken.value.trim() : "",
      laptopChimeEnabled: els.laptopChimeEnabled ? Boolean(els.laptopChimeEnabled.checked) : DEFAULT_CONFIG.laptopChimeEnabled,
      telegramEnabled: els.telegramEnabled ? Boolean(els.telegramEnabled.checked) : false,
      telegramBotToken: els.telegramBotToken ? els.telegramBotToken.value.trim() : "",
      telegramChatId: els.telegramChatId ? els.telegramChatId.value.trim() : "",
      discordEnabled: els.discordEnabled ? Boolean(els.discordEnabled.checked) : false,
      discordWebhookUrl: els.discordWebhookUrl ? els.discordWebhookUrl.value.trim() : "",
      pushoverEnabled: els.pushoverEnabled ? Boolean(els.pushoverEnabled.checked) : false,
      pushoverAppToken: els.pushoverAppToken ? els.pushoverAppToken.value.trim() : "",
      pushoverUserKey: els.pushoverUserKey ? els.pushoverUserKey.value.trim() : "",
      pushoverPriority: els.pushoverPriority ? parseInt(els.pushoverPriority.value, 10) : DEFAULT_CONFIG.pushoverPriority,
      emailEnabled: els.emailEnabled ? Boolean(els.emailEnabled.checked) : false,
      resendApiKey: els.resendApiKey ? els.resendApiKey.value.trim() : "",
      emailTo: els.emailTo ? els.emailTo.value.trim() : "",
      emailFrom: (els.emailFrom ? els.emailFrom.value.trim() : "") || DEFAULT_CONFIG.emailFrom,
      gmailWebhookEnabled: els.gmailWebhookEnabled ? Boolean(els.gmailWebhookEnabled.checked) : false,
      gmailWebhookUrl: els.gmailWebhookUrl ? els.gmailWebhookUrl.value.trim() : "",
      gmailWebhookSecret: els.gmailWebhookSecret ? els.gmailWebhookSecret.value.trim() : "",
      gmailTo: els.gmailTo ? els.gmailTo.value.trim() : "",
      whatsappEnabled: els.whatsappEnabled ? Boolean(els.whatsappEnabled.checked) : false,
      whatsappPhone: els.whatsappPhone ? els.whatsappPhone.value.trim() : "",
      whatsappApiKey: els.whatsappApiKey ? els.whatsappApiKey.value.trim() : "",
      whatsappBridgeEnabled: els.whatsappBridgeEnabled ? Boolean(els.whatsappBridgeEnabled.checked) : false,
      whatsappBridgeUrl: els.whatsappBridgeUrl ? els.whatsappBridgeUrl.value.trim() : DEFAULT_CONFIG.whatsappBridgeUrl,
      whatsappBridgeToken: els.whatsappBridgeToken ? els.whatsappBridgeToken.value.trim() : "",
      whatsappBridgeRecipients: els.whatsappBridgeRecipients ? els.whatsappBridgeRecipients.value.trim() : "",
      signalEnabled: els.signalEnabled ? Boolean(els.signalEnabled.checked) : false,
      signalPhone: els.signalPhone ? els.signalPhone.value.trim() : "",
      signalApiKey: els.signalApiKey ? els.signalApiKey.value.trim() : ""
    };
  }

  function renderBackupActiveBadge(cfg) {
    if (!els.backupActiveBadge || !cfg) return;
    const count = [
      cfg.laptopChimeEnabled,
      cfg.telegramEnabled,
      cfg.discordEnabled,
      cfg.pushoverEnabled,
      cfg.emailEnabled,
      cfg.gmailWebhookEnabled,
      cfg.whatsappEnabled,
      cfg.whatsappBridgeEnabled,
      cfg.signalEnabled
    ].filter(Boolean).length;
    els.backupActiveBadge.textContent = `${count} active`;
    els.backupActiveBadge.className = count > 0 ? "pill pill-listening" : "pill";
  }

  function applyConfigToForm(cfg) {
    currentConfig = normalizeConfig(cfg);
    els.movieNames.value = currentConfig.movieNames;
    els.directMovieUrl.value = currentConfig.directMovieUrl;
    els.region.value = currentConfig.region;
    els.customTheatreKeywords.value = currentConfig.customTheatreKeywords;
    els.showFormat.value = currentConfig.showFormat;
    els.targetDate.value = currentConfig.targetDate;
    els.targetMonthHint.value = currentConfig.targetMonthHint;
    els.preferredTime.value = currentConfig.preferredTime;
    els.timeWindowMinutes.value = String(currentConfig.timeWindowMinutes);
    els.seatCount.value = String(currentConfig.seatCount);
    if (els.preferredRows) {
      els.preferredRows.value = Array.isArray(currentConfig.preferredRows)
        ? currentConfig.preferredRows.join(", ")
        : String(currentConfig.preferredRows || "");
    }
    els.jitterMinSeconds.value = String(currentConfig.jitterMinSeconds);
    els.jitterMaxSeconds.value = String(currentConfig.jitterMaxSeconds);
    els.seatHoldMinutes.value = String(currentConfig.seatHoldMinutes);
    els.autoRebookOnExpire.checked = Boolean(currentConfig.autoRebookOnExpire);
    els.patternWatchEnabled.checked = Boolean(currentConfig.patternWatchEnabled);
    els.remoteControlEnabled.checked = Boolean(currentConfig.remoteControlEnabled);
    if (els.strictV2Only) els.strictV2Only.checked = Boolean(currentConfig.strictV2Only);
    els.ntfyTopic.value = currentConfig.ntfyTopic;
    els.ntfyServer.value = currentConfig.ntfyServer;
    if (els.ntfyToken) els.ntfyToken.value = currentConfig.ntfyToken || "";
    if (els.laptopChimeEnabled) els.laptopChimeEnabled.checked = Boolean(currentConfig.laptopChimeEnabled);
    if (els.telegramEnabled) els.telegramEnabled.checked = Boolean(currentConfig.telegramEnabled);
    if (els.telegramBotToken) els.telegramBotToken.value = currentConfig.telegramBotToken;
    if (els.telegramChatId) els.telegramChatId.value = currentConfig.telegramChatId;
    if (els.discordEnabled) els.discordEnabled.checked = Boolean(currentConfig.discordEnabled);
    if (els.discordWebhookUrl) els.discordWebhookUrl.value = currentConfig.discordWebhookUrl;
    if (els.pushoverEnabled) els.pushoverEnabled.checked = Boolean(currentConfig.pushoverEnabled);
    if (els.pushoverAppToken) els.pushoverAppToken.value = currentConfig.pushoverAppToken;
    if (els.pushoverUserKey) els.pushoverUserKey.value = currentConfig.pushoverUserKey;
    if (els.pushoverPriority) els.pushoverPriority.value = String(currentConfig.pushoverPriority);
    if (els.emailEnabled) els.emailEnabled.checked = Boolean(currentConfig.emailEnabled);
    if (els.resendApiKey) els.resendApiKey.value = currentConfig.resendApiKey;
    if (els.emailTo) els.emailTo.value = currentConfig.emailTo;
    if (els.emailFrom) els.emailFrom.value = currentConfig.emailFrom;
    if (els.gmailWebhookEnabled) els.gmailWebhookEnabled.checked = Boolean(currentConfig.gmailWebhookEnabled);
    if (els.gmailWebhookUrl) els.gmailWebhookUrl.value = currentConfig.gmailWebhookUrl;
    if (els.gmailWebhookSecret) els.gmailWebhookSecret.value = currentConfig.gmailWebhookSecret;
    if (els.gmailTo) els.gmailTo.value = currentConfig.gmailTo;
    if (els.whatsappEnabled) els.whatsappEnabled.checked = Boolean(currentConfig.whatsappEnabled);
    if (els.whatsappPhone) els.whatsappPhone.value = currentConfig.whatsappPhone;
    if (els.whatsappApiKey) els.whatsappApiKey.value = currentConfig.whatsappApiKey;
    if (els.whatsappBridgeEnabled) els.whatsappBridgeEnabled.checked = Boolean(currentConfig.whatsappBridgeEnabled);
    if (els.whatsappBridgeUrl) els.whatsappBridgeUrl.value = currentConfig.whatsappBridgeUrl;
    if (els.whatsappBridgeToken) els.whatsappBridgeToken.value = currentConfig.whatsappBridgeToken;
    if (els.whatsappBridgeRecipients) els.whatsappBridgeRecipients.value = currentConfig.whatsappBridgeRecipients;
    if (els.signalEnabled) els.signalEnabled.checked = Boolean(currentConfig.signalEnabled);
    if (els.signalPhone) els.signalPhone.value = currentConfig.signalPhone;
    if (els.signalApiKey) els.signalApiKey.value = currentConfig.signalApiKey;
    renderBackupActiveBadge(currentConfig);
    renderTopicLockUi(currentConfig, currentState);
    renderRemoteState(currentRemoteState, currentConfig);
    renderKeyFingerprint(currentConfig);
    renderTheatreList();
  }

  function isActiveWatcherStatus(status) {
    return ["WATCHING", "CHECKING", "HOLD_MONITORING", "COOLING_DOWN", "PAUSED"].includes(
      String(status || "").toUpperCase()
    );
  }

  function renderTopicLockUi(cfg, state) {
    const effectiveCfg = cfg || currentConfig;
    const isLocked = Boolean(effectiveCfg && effectiveCfg.topicLocked);
    const activeKey = String((effectiveCfg && (effectiveCfg.authKey || effectiveCfg.remotePin)) || "").trim();
    const hasKey = Boolean(activeKey);
    const activeWatcher = isActiveWatcherStatus(state && state.status);

    els.ntfyTopic.disabled = isLocked;
    els.toggleTopicLockBtn.textContent = isLocked ? "Unlock Topic" : "Lock Topic";
    if (els.rotateKeyBtn) {
      els.rotateKeyBtn.disabled = isLocked && activeWatcher;
    }

    if (!els.topicLockStatusText) return;
    if (!hasKey) {
      els.topicLockStatusText.className = "topic-lock-status warn";
      els.topicLockStatusText.textContent = isLocked
        ? "Topic locked • Unencrypted mode (generate or import key)"
        : "Unencrypted mode (generate or import 256-bit key)";
    } else if (isLocked) {
      els.topicLockStatusText.className = "topic-lock-status locked";
      els.topicLockStatusText.textContent = activeWatcher
        ? "Topic auto-locked while watcher active • AES-256-GCM+HMAC-SHA256 E2E ON"
        : "Topic locked • AES-256-GCM+HMAC-SHA256 E2E ON";
    } else {
      els.topicLockStatusText.className = "topic-lock-status";
      els.topicLockStatusText.textContent = "Topic unlocked • AES-256-GCM+HMAC-SHA256 E2E ON";
    }
  }

  function getVisibleTheatres() {
    const region = els.region.value;
    const query = matcher.normalizeText(els.theatreSearch.value);
    const pool = region === "Custom" ? PRESET_THEATRES : getTheatresByRegion(region);
    if (!query) return pool;
    return pool.filter((t) => matcher.normalizeText(`${t.label} ${t.region}`).includes(query));
  }

  function renderTheatreList() {
    const selectedSet = new Set(currentConfig.selectedTheatreIds || []);
    const visible = getVisibleTheatres();
    els.selectedTheatreCount.textContent = `${selectedSet.size} selected`;
    els.theatreList.textContent = "";

    if (visible.length === 0) {
      const empty = document.createElement("div");
      empty.className = "theatre-empty";
      empty.textContent = els.region.value === "Custom"
        ? "Use Custom Theatre Keyword(s) below or search presets."
        : "No theatres match your search filter.";
      els.theatreList.appendChild(empty);
      return;
    }

    for (const theatre of visible) {
      const row = document.createElement("label");
      row.className = "theatre-item";

      const cb = document.createElement("input");
      cb.type = "checkbox";
      cb.checked = selectedSet.has(theatre.id);
      cb.dataset.theatreId = theatre.id;
      cb.addEventListener("change", () => {
        const next = new Set(currentConfig.selectedTheatreIds || []);
        if (cb.checked) next.add(theatre.id);
        else next.delete(theatre.id);
        currentConfig.selectedTheatreIds = Array.from(next);
        els.selectedTheatreCount.textContent = `${next.size} selected`;
        persistConfig();
      });

      const nameSpan = document.createElement("span");
      nameSpan.className = "theatre-name";
      nameSpan.textContent = theatre.label;

      const tagSpan = document.createElement("span");
      tagSpan.className = "theatre-tag";
      tagSpan.textContent = theatre.region;

      row.appendChild(cb);
      row.appendChild(nameSpan);
      row.appendChild(tagSpan);
      els.theatreList.appendChild(row);
    }
  }

  async function persistConfig({ syncTopicField = false } = {}) {
    cancelDebouncedPersist();
    const raw = readRawFormValues();
    currentConfig = normalizeConfig(raw);
    if (syncTopicField && els.ntfyTopic.value !== currentConfig.ntfyTopic) {
      els.ntfyTopic.value = currentConfig.ntfyTopic;
    }
    renderRemoteState(currentRemoteState, currentConfig);
    renderKeyFingerprint(currentConfig);
    renderBackupActiveBadge(currentConfig);
    await browser.storage.local.set({ watcherConfig: currentConfig });
    return { raw, normalized: currentConfig };
  }

  async function notifyBackgroundConfigUpdated(cfg) {
    try {
      await browser.runtime.sendMessage({ type: "CONFIG_UPDATED", config: cfg });
    } catch (_) {
      // Ignore if background is sleeping
    }
  }

  function validateConfig(raw, normalized) {
    if (!matcher.parseCommaList(normalized.movieNames).length && !normalized.directMovieUrl) {
      return "Enter at least one Movie Title or a Direct District Movie URL.";
    }
    if (normalized.directMovieUrl && !isDistrictUrl(normalized.directMovieUrl)) {
      return "Direct URL must be on https://www.district.in/.";
    }
    const hasTheatres =
      (normalized.selectedTheatreIds || []).length > 0 ||
      matcher.parseCommaList(normalized.customTheatreKeywords).length > 0;
    if (!hasTheatres) {
      return "Select at least one theatre or enter a Custom Theatre Keyword.";
    }
    if (!normalized.targetDate) {
      return "Enter a Target Date (e.g. 27).";
    }
    if (matcher.parseTimeToMinutes(normalized.preferredTime) === null) {
      return "Preferred Time must look like '1:05 PM' or '13:05'.";
    }
    if (raw.jitterMaxSeconds < raw.jitterMinSeconds) {
      return "Jitter Max (sec) must be >= Jitter Min (sec).";
    }
    if (!normalized.ntfyTopic) {
      return "Enter an ntfy.sh topic name.";
    }
    if (!isStrictHttpsUrl(normalized.ntfyServer)) {
      return "ntfy Server must use https:// (insecure http:// is not allowed).";
    }
    // eslint-disable-next-line no-control-regex
    if (raw && raw.ntfyToken && /[\s\x00-\x1f\x7f]/.test(String(raw.ntfyToken))) {
      return "ntfy Bearer Token must not contain whitespace or control characters.";
    }
    if (normalized.discordEnabled && normalized.discordWebhookUrl && multiNotifier) {
      const dcBatch = multiNotifier.buildDiscordRequests(normalized, {});
      if (!dcBatch.ready || (dcBatch.invalidErrors && dcBatch.invalidErrors.length > 0)) {
        return "Discord Webhook URL(s) must use https://discord.com/api/webhooks/ or https://discordapp.com/api/webhooks/.";
      }
    }
    if (normalized.gmailWebhookEnabled && raw && raw.gmailWebhookUrl && !isStrictHttpsUrl(raw.gmailWebhookUrl)) {
      return "Gmail Webhook URL must use https:// (Apps Script /exec URL).";
    }
    if (
      normalized.whatsappBridgeEnabled &&
      raw &&
      raw.whatsappBridgeUrl &&
      !isLoopbackBridgeUrl(raw.whatsappBridgeUrl) &&
      !isStrictHttpsUrl(raw.whatsappBridgeUrl)
    ) {
      return "WhatsApp Bridge URL must use http://127.0.0.1, http://localhost, or https://.";
    }
    return null;
  }

  function renderState(state) {
    const prevStatus = String((currentState && currentState.status) || "IDLE").toUpperCase();
    currentState = state || { status: "IDLE", statusText: "Ready" };
    const status = String(currentState.status || "IDLE").toUpperCase();
    els.statusBadge.textContent = status.replace(/_/g, " ");
    els.statusBadge.className = `badge badge-${status.toLowerCase()}`;
    els.statusDetail.textContent = currentState.statusText || "Ready";

    if (isActiveWatcherStatus(status) && !isActiveWatcherStatus(prevStatus) && !currentConfig.topicLocked) {
      currentConfig.topicLocked = true;
    }

    const isRunning = ["WATCHING", "CHECKING", "HOLD_MONITORING", "COOLING_DOWN"].includes(status);
    const isStoppable = isRunning || status === "PAUSED";
    els.startBtn.disabled = isRunning;
    els.stopBtn.disabled = !isStoppable;
    renderTopicLockUi(currentConfig, currentState);
    updateCountdown();
  }

  function renderRemoteState(remoteState, cfg) {
    currentRemoteState = remoteState || { status: "OFF", commandTopic: "", lastError: null };
    const effectiveCfg = cfg || currentConfig;
    const cmdTopic = holdHygiene.getCommandTopic(effectiveCfg && effectiveCfg.ntfyTopic);
    els.remoteCmdTopicText.textContent = cmdTopic
      ? `Cmd topic: ${cmdTopic}`
      : "Cmd topic: enter an ntfy.sh topic above";

    const st = String(currentRemoteState.status || "OFF").toUpperCase();
    els.remoteSseBadge.textContent = st;
    if (st === "LISTENING") {
      els.remoteSseBadge.className = "pill pill-listening";
    } else if (st === "CONNECTING" || st === "RECONNECTING") {
      els.remoteSseBadge.className = "pill pill-reconnecting";
    } else if (st === "ERROR") {
      els.remoteSseBadge.className = "pill pill-high_demand";
    } else {
      els.remoteSseBadge.className = "pill";
    }
  }

  function renderNativeSyncState(nativeSyncState) {
    currentNativeSyncState = nativeSyncState || { status: "OFF", lastSyncedAt: null, fingerprint: "", lastError: null };
    if (!els.nativeSyncBadge) return;
    const st = String(currentNativeSyncState.status || "OFF").toUpperCase();
    if (st === "SYNCED") {
      els.nativeSyncBadge.textContent = "PC Sync: Linked";
      els.nativeSyncBadge.className = "pill pill-listening";
      const fp = currentNativeSyncState.fingerprint ? ` (${currentNativeSyncState.fingerprint})` : "";
      els.nativeSyncBadge.title = `PC native key sync active${fp}`;
    } else if (st === "NOT_REGISTERED") {
      els.nativeSyncBadge.textContent = "PC Sync: Setup";
      els.nativeSyncBadge.className = "pill pill-reconnecting";
      els.nativeSyncBadge.title = "Native messaging host not registered on this PC — run installer script to auto-sync credentials.";
    } else {
      els.nativeSyncBadge.textContent = "PC Sync: Off";
      els.nativeSyncBadge.className = "pill";
      els.nativeSyncBadge.title = currentNativeSyncState.lastError
        ? `PC sync unavailable: ${currentNativeSyncState.lastError}`
        : "PC native key sync inactive";
    }
  }

  function renderPatternInsights(insights, history, events, cfg) {
    const safeHistory = Array.isArray(history) ? history : [];
    const safeEvents = Array.isArray(events) ? events : [];
    const effectiveCfg = cfg || currentConfig;

    const latestSnap = (insights && insights.latestSnapshot) ||
      (safeHistory.length > 0 ? safeHistory[safeHistory.length - 1] : null);
    const velocity = (insights && insights.velocity) || patternTracker.analyzeVelocity(safeHistory);
    const prediction = (insights && insights.prediction) || patternTracker.predictDropWindow(safeEvents, effectiveCfg);
    const recs = (insights && insights.recommendations) || patternTracker.recommendSettings(prediction, velocity);
    latestRecommendations = recs;

    const tier = String((velocity && velocity.demand_tier) || "LOW").toUpperCase();
    els.demandTierBadge.textContent = tier.replace(/_/g, " ");
    els.demandTierBadge.className = `pill pill-${tier.toLowerCase()}`;

    if (latestSnap && Array.isArray(latestSnap.open_dates) && latestSnap.open_dates.length > 0) {
      els.patternOpenDates.textContent = latestSnap.open_dates.slice(0, 6).join(", ") +
        (latestSnap.open_dates.length > 6 ? ` (+${latestSnap.open_dates.length - 6})` : "");
    } else {
      els.patternOpenDates.textContent = "No snapshots yet";
    }

    if (latestSnap) {
      const targetOpen = Boolean(latestSnap.target_format_open || latestSnap.palazzo_imax_open);
      const avail = Number(latestSnap.target_available_count ?? latestSnap.palazzo_available_count ?? 0);
      const total = Number(latestSnap.target_total_count ?? latestSnap.palazzo_total_count ?? 0);
      const imaxAvail = Number(latestSnap.imax_available_count ?? 0);
      const imaxTotal = Number(latestSnap.imax_total_count ?? 0);
      if (targetOpen) {
        els.patternTargetStatus.textContent = `OPEN (${avail}/${total} slots) • IMAX ${imaxAvail}/${imaxTotal}`;
      } else {
        els.patternTargetStatus.textContent = `Not open yet • ${latestSnap.total_theatres || 0} theatres (IMAX ${imaxAvail}/${imaxTotal})`;
      }
    } else {
      els.patternTargetStatus.textContent = "Awaiting first poll";
    }

    if (prediction && prediction.has_prediction) {
      const dateStr = prediction.predicted_open_start_date && prediction.predicted_open_end_date
        ? (prediction.predicted_open_start_date === prediction.predicted_open_end_date
          ? prediction.predicted_open_start_date
          : `${prediction.predicted_open_start_date}..${prediction.predicted_open_end_date}`)
        : "Pending date";
      const timeStr = prediction.time_window_start_hhmm && prediction.time_window_end_hhmm
        ? `${prediction.time_window_start_hhmm}–${prediction.time_window_end_hhmm} IST`
        : "pending time";
      els.patternDropWindow.textContent = `${dateStr} @ ${timeStr}`;
    } else {
      els.patternDropWindow.textContent = (prediction && prediction.message) || "Collecting baseline — no new drop observed yet";
    }

    const snapCount = velocity ? velocity.snapshot_count : safeHistory.length;
    const rateStr = velocity && velocity.slots_filled_per_hour !== null
      ? ` • ${velocity.slots_filled_per_hour.toFixed(1)} slots/hr`
      : "";
    els.patternMetaText.textContent = `${snapCount} snapshot(s) • ${safeEvents.length} release event(s)${rateStr}`;
  }

  function updateCountdown() {
    const status = String((currentState && currentState.status) || "").toUpperCase();
    if (status === "HOLD_MONITORING" && currentState.holdDeadlineAt) {
      const remSec = Math.max(0, Math.ceil((currentState.holdDeadlineAt - Date.now()) / 1000));
      els.countdownText.textContent = `Hold left: ${holdHygiene.formatDurationMMSS(remSec)}`;
    } else if ((status === "WATCHING" || status === "COOLING_DOWN") && currentState.nextPollAt) {
      const remSec = Math.max(0, Math.ceil((currentState.nextPollAt - Date.now()) / 1000));
      els.countdownText.textContent = status === "COOLING_DOWN"
        ? `Rebook in: ${remSec}s`
        : `Next check: ${remSec}s`;
    } else if (currentState && currentState.pollCount > 0 && status === "CHECKING") {
      els.countdownText.textContent = `Poll #${currentState.pollCount}`;
    } else {
      els.countdownText.textContent = "";
    }
  }

  function renderLogs(logs) {
    const list = Array.isArray(logs) ? logs : [];
    els.logBox.textContent = "";
    if (list.length === 0) {
      const empty = document.createElement("div");
      empty.className = "log-line";
      empty.textContent = "No activity yet.";
      els.logBox.appendChild(empty);
      return;
    }
    for (const entry of list.slice(-40).reverse()) {
      const line = document.createElement("div");
      line.className = `log-line ${entry.level || "info"}`;
      line.textContent = `[${entry.time || "--:--:--"}] ${entry.message || ""}`;
      els.logBox.appendChild(line);
    }
  }

  function showInlineValidationError(msg) {
    els.statusBadge.textContent = "CHECK INPUT";
    els.statusBadge.className = "badge badge-error";
    els.statusDetail.textContent = msg;
  }

  async function startEphemeralQrPairing() {
    const { normalized } = await persistConfig({ syncTopicField: true });
    if (!normalized.ntfyTopic) {
      setPairingFeedback("Enter an ntfy.sh topic before generating a pairing QR.", true);
      return;
    }

    let activeKey = String(normalized.authKey || normalized.remotePin || "").trim();
    const wasAutoGenerated = Boolean(currentConfig.authKeyAutoGenerated);
    if (!cryptoAuth || !cryptoAuth.isMasterKeyFormat(activeKey) || wasAutoGenerated) {
      if (!cryptoAuth || !cryptoAuth.isMasterKeyFormat(activeKey)) {
        activeKey = cryptoAuth ? cryptoAuth.generateAuthKey() : generateAuthKey();
      }
      currentConfig.authKey = activeKey;
      currentConfig.remotePin = activeKey;
      currentConfig.authKeyAutoGenerated = false;
      await browser.storage.local.set({ watcherConfig: currentConfig });
      await notifyBackgroundConfigUpdated(currentConfig);
      await renderKeyFingerprint(currentConfig);
      renderTopicLockUi(currentConfig, currentState);
    }

    clearEphemeralQr();

    const pairingObj = {
      v: 2,
      topic: currentConfig.ntfyTopic,
      key: activeKey,
      server: currentConfig.ntfyServer || DEFAULT_CONFIG.ntfyServer
    };
    if (currentConfig.ntfyToken) {
      pairingObj.ntfy_token = currentConfig.ntfyToken;
    }
    ephemeralPairingJson = JSON.stringify(pairingObj);

    try {
      qrCode.renderToCanvas(els.qrCanvas, ephemeralPairingJson, {
        moduleSize: 4,
        quietZone: 4
      });
    } catch (err) {
      ephemeralPairingJson = "";
      setPairingFeedback(`QR generation failed: ${err && err.message ? err.message : err}`, true);
      return;
    }

    const last4 = activeKey.slice(-4);
    els.qrMetaText.textContent = `Topic: ${currentConfig.ntfyTopic} • Key ••••${last4} (auto-wipes in 30s)`;
    els.copyPairingJsonBtn.disabled = false;
    els.copyPairingJsonBtn.textContent = "Copy Pairing JSON (One-Time)";
    els.qrPairingBox.classList.remove("hidden");
    setPairingFeedback("");

    qrExpiresAtMs = Date.now() + QR_TTL_SECONDS * 1000;
    const updateQrCountdown = () => {
      const remSec = Math.max(0, Math.ceil((qrExpiresAtMs - Date.now()) / 1000));
      if (els.qrCountdownText) {
        els.qrCountdownText.textContent = `${remSec}s`;
      }
      if (remSec <= 0) {
        clearEphemeralQr({ statusMessage: "Pairing QR expired after 30s and was wiped from memory." });
      }
    };
    updateQrCountdown();
    qrCountdownTimerId = setInterval(updateQrCountdown, 250);
  }

  async function copyPairingJsonOneTime() {
    if (!ephemeralPairingJson) {
      setPairingFeedback("One-time pairing JSON already cleared. Open Pair Phone (30s QR) again if needed.", true);
      return;
    }
    const toCopy = ephemeralPairingJson;
    let copied = false;
    try {
      if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
        await navigator.clipboard.writeText(toCopy);
        copied = true;
      }
    } catch (_) {
      copied = false;
    }
    if (!copied) {
      try {
        const tmp = document.createElement("textarea");
        tmp.value = toCopy;
        tmp.setAttribute("readonly", "");
        tmp.style.position = "fixed";
        tmp.style.opacity = "0";
        document.body.appendChild(tmp);
        tmp.select();
        copied = document.execCommand("copy");
        document.body.removeChild(tmp);
      } catch (_) {
        copied = false;
      }
    }
    if (copied) {
      ephemeralPairingJson = "";
      els.copyPairingJsonBtn.disabled = true;
      els.copyPairingJsonBtn.textContent = "Copied! (One-Time Cleared)";
      setPairingFeedback("Copied one-time Pairing JSON to clipboard (cleared from extension memory).");
    } else {
      setPairingFeedback("Clipboard copy failed — scan the QR directly on Android.", true);
    }
  }

  async function handleImportPairingInput() {
    const rawText = String(els.importKeyInput.value || "").trim();
    els.importKeyInput.value = "";
    if (!rawText) {
      setPairingFeedback("Paste Pairing JSON or a dtk_<64-hex> key first.", true);
      return;
    }

    let parsed;
    try {
      parsed = cryptoAuth.parsePairingPayload(rawText);
    } catch (err) {
      setPairingFeedback(err && err.message ? err.message : "Invalid pairing payload.", true);
      return;
    }

    clearEphemeralQr();

    currentConfig.authKey = parsed.key;
    currentConfig.remotePin = parsed.key;
    currentConfig.authKeyAutoGenerated = false;
    currentConfig.strictV2Only = true;
    if (els.strictV2Only) {
      els.strictV2Only.checked = true;
    }
    if (parsed.topic) {
      const cleanTopic = sanitizeNtfyTopic(parsed.topic);
      if (cleanTopic) {
        currentConfig.ntfyTopic = cleanTopic;
        els.ntfyTopic.value = cleanTopic;
      }
    }
    let serverPermGranted = true;
    if (parsed.server) {
      serverPermGranted = await ensureCustomNtfyPermission(parsed.server);
      currentConfig.ntfyServer = parsed.server;
      els.ntfyServer.value = parsed.server;
    }
    if (Object.prototype.hasOwnProperty.call(parsed, "ntfyToken") && parsed.ntfyToken !== null) {
      currentConfig.ntfyToken = parsed.ntfyToken;
      if (els.ntfyToken) {
        els.ntfyToken.value = parsed.ntfyToken;
      }
    }
    currentConfig = normalizeConfig(currentConfig);
    await browser.storage.local.set({ watcherConfig: currentConfig });
    await notifyBackgroundConfigUpdated(currentConfig);

    els.importKeyBox.classList.add("hidden");
    renderTopicLockUi(currentConfig, currentState);
    renderRemoteState(currentRemoteState, currentConfig);
    await renderKeyFingerprint(currentConfig);
    if (serverPermGranted) {
      setPairingFeedback(`Imported key ••••${currentConfig.authKey.slice(-4)} cleanly (stored masked).`);
    } else {
      let deniedOrigin = parsed.server;
      try {
        deniedOrigin = `${new URL(parsed.server).origin}/*`;
      } catch (_) {}
      setPairingFeedback(
        `Imported key ••••${currentConfig.authKey.slice(-4)}, but host permission denied for ${deniedOrigin} — custom ntfy alerts and remote SSE may fail.`,
        true
      );
    }
  }

  async function init() {
    const stored = await browser.storage.local.get([
      "watcherConfig",
      "watcherState",
      "watcherLogs",
      "remoteState",
      "nativeSyncState",
      "patternInsights",
      "patternHistory",
      "patternEvents"
    ]);
    const rawStoredCfg = stored.watcherConfig || DEFAULT_CONFIG;
    const hadKey = Boolean(rawStoredCfg && String(rawStoredCfg.authKey || rawStoredCfg.remotePin || "").trim());
    applyConfigToForm(rawStoredCfg);
    if (!stored.watcherConfig || !hadKey) {
      await browser.storage.local.set({ watcherConfig: currentConfig });
    }
    renderState(stored.watcherState || { status: "IDLE", statusText: "Ready — configure target and start watcher" });
    renderRemoteState(stored.remoteState, currentConfig);
    renderNativeSyncState(stored.nativeSyncState);
    renderPatternInsights(stored.patternInsights, stored.patternHistory, stored.patternEvents, currentConfig);
    renderLogs(stored.watcherLogs || []);

    const autoSaveFields = [
      els.movieNames,
      els.directMovieUrl,
      els.customTheatreKeywords,
      els.showFormat,
      els.targetDate,
      els.targetMonthHint,
      els.preferredTime,
      els.timeWindowMinutes,
      els.seatCount,
      els.preferredRows,
      els.jitterMinSeconds,
      els.jitterMaxSeconds,
      els.seatHoldMinutes,
      els.autoRebookOnExpire,
      els.patternWatchEnabled,
      els.remoteControlEnabled,
      els.strictV2Only,
      els.ntfyTopic,
      els.ntfyServer,
      els.ntfyToken,
      els.laptopChimeEnabled,
      els.telegramEnabled,
      els.telegramBotToken,
      els.telegramChatId,
      els.discordEnabled,
      els.discordWebhookUrl,
      els.pushoverEnabled,
      els.pushoverAppToken,
      els.pushoverUserKey,
      els.pushoverPriority,
      els.emailEnabled,
      els.resendApiKey,
      els.emailTo,
      els.emailFrom,
      els.gmailWebhookEnabled,
      els.gmailWebhookUrl,
      els.gmailWebhookSecret,
      els.gmailTo,
      els.whatsappEnabled,
      els.whatsappPhone,
      els.whatsappApiKey,
      els.whatsappBridgeEnabled,
      els.whatsappBridgeUrl,
      els.whatsappBridgeToken,
      els.whatsappBridgeRecipients,
      els.signalEnabled,
      els.signalPhone,
      els.signalApiKey
    ].filter(Boolean);

    for (const field of autoSaveFields) {
      field.addEventListener("input", () => { scheduleDebouncedPersist(); });
      field.addEventListener("change", () => {
        const permPromise = field === els.ntfyServer
          ? ensureCustomNtfyPermission(els.ntfyServer.value)
          : null;
        persistConfig({
          syncTopicField: field === els.ntfyTopic
        }).then(async ({ normalized }) => {
          if (permPromise) {
            await permPromise;
          }
          await notifyBackgroundConfigUpdated(normalized);
        });
      });
    }

    // Clean 1-click Lock / Unlock toggle (auto-locks while watching/listening; no local PIN prompt)
    els.toggleTopicLockBtn.addEventListener("click", async () => {
      currentConfig.topicLocked = !currentConfig.topicLocked;
      await persistConfig({ syncTopicField: true });
      renderTopicLockUi(currentConfig, currentState);
      await notifyBackgroundConfigUpdated(currentConfig);
    });

    els.rotateKeyBtn.addEventListener("click", async () => {
      if (currentConfig.topicLocked && isActiveWatcherStatus(currentState && currentState.status)) {
        setPairingFeedback("Stop watcher before rotating the active 256-bit key.", true);
        return;
      }
      clearEphemeralQr();
      const freshKey = cryptoAuth ? cryptoAuth.generateAuthKey() : generateAuthKey();
      currentConfig.authKey = freshKey;
      currentConfig.remotePin = freshKey;
      currentConfig.authKeyAutoGenerated = false;
      currentConfig.strictV2Only = true;
      currentConfig = normalizeConfig(currentConfig);
      if (els.strictV2Only) els.strictV2Only.checked = Boolean(currentConfig.strictV2Only);
      await browser.storage.local.set({ watcherConfig: currentConfig });
      await notifyBackgroundConfigUpdated(currentConfig);
      await renderKeyFingerprint(currentConfig);
      renderTopicLockUi(currentConfig, currentState);
      setPairingFeedback(`Rotated to fresh 256-bit key ••••${freshKey.slice(-4)}. Click "Pair Phone (30s QR)" to sync phone.`);
    });

    els.pairPhoneQrBtn.addEventListener("click", startEphemeralQrPairing);
    els.copyPairingJsonBtn.addEventListener("click", copyPairingJsonOneTime);
    els.closeQrBtn.addEventListener("click", () => {
      clearEphemeralQr({ statusMessage: "Pairing QR closed and wiped." });
    });

    els.toggleImportKeyBtn.addEventListener("click", () => {
      const opening = els.importKeyBox.classList.contains("hidden");
      els.importKeyInput.value = "";
      if (opening) {
        els.importKeyBox.classList.remove("hidden");
        els.importKeyInput.focus();
      } else {
        els.importKeyBox.classList.add("hidden");
      }
    });

    els.confirmImportKeyBtn.addEventListener("click", handleImportPairingInput);
    els.cancelImportKeyBtn.addEventListener("click", () => {
      els.importKeyInput.value = "";
      els.importKeyBox.classList.add("hidden");
    });
    els.importKeyInput.addEventListener("keydown", (ev) => {
      if (ev.key === "Enter") {
        ev.preventDefault();
        handleImportPairingInput();
      } else if (ev.key === "Escape") {
        els.importKeyInput.value = "";
        els.importKeyBox.classList.add("hidden");
      }
    });

    els.applyRecommendedBtn.addEventListener("click", async () => {
      try {
        const storedPattern = await browser.storage.local.get(["patternInsights", "patternHistory", "patternEvents"]);
        const recs = latestRecommendations || patternTracker.recommendSettings(
          patternTracker.predictDropWindow(storedPattern.patternEvents || [], currentConfig),
          patternTracker.analyzeVelocity(storedPattern.patternHistory || [])
        );
        const extRec = (recs && recs.firefox_extension) || recs || {};
        const recMin = Number(extRec.jitterMinSeconds || currentConfig.jitterMinSeconds);
        const recMax = Number(extRec.jitterMaxSeconds || currentConfig.jitterMaxSeconds);
        const recWin = Number(extRec.timeWindowMinutes ?? currentConfig.timeWindowMinutes);
        const recRebook = extRec.autoRebookOnExpire !== undefined ? Boolean(extRec.autoRebookOnExpire) : true;

        els.jitterMinSeconds.value = String(recMin);
        els.jitterMaxSeconds.value = String(recMax);
        els.timeWindowMinutes.value = String(recWin);
        els.autoRebookOnExpire.checked = recRebook;
        els.patternWatchEnabled.checked = false;

        const { normalized } = await persistConfig();
        await notifyBackgroundConfigUpdated(normalized);
        els.patternFeedback.textContent =
          `Applied ${recs.demand_tier}: ${normalized.jitterMinSeconds}-${normalized.jitterMaxSeconds}s, ±${normalized.timeWindowMinutes}m, auto-rebook=${normalized.autoRebookOnExpire}`;
      } catch (err) {
        els.patternFeedback.textContent = `Failed to apply settings: ${err && err.message ? err.message : err}`;
      }
    });

    els.region.addEventListener("change", () => {
      const regionVal = els.region.value;
      if ((regionVal === "Chennai" || regionVal === "Vellore") && els.directMovieUrl.value.trim()) {
        const rewritten = rewriteMovieUrlForCity(
          els.directMovieUrl.value,
          getCitySlugForRegion(regionVal)
        );
        if (rewritten) {
          els.directMovieUrl.value = rewritten;
        } else {
          showInlineValidationError("Direct Movie URL must start with https://www.district.in/");
        }
      }
      renderTheatreList();
      persistConfig();
    });

    els.theatreSearch.addEventListener("input", () => {
      renderTheatreList();
    });

    els.selectVisibleBtn.addEventListener("click", () => {
      const next = new Set(currentConfig.selectedTheatreIds || []);
      for (const t of getVisibleTheatres()) next.add(t.id);
      currentConfig.selectedTheatreIds = Array.from(next);
      renderTheatreList();
      persistConfig();
    });

    els.clearTheatresBtn.addEventListener("click", () => {
      currentConfig.selectedTheatreIds = [];
      renderTheatreList();
      persistConfig();
    });

    els.startBtn.addEventListener("click", async () => {
      const preRaw = readRawFormValues();
      const preNorm = normalizeConfig(preRaw);
      const preErr = validateConfig(preRaw, preNorm);
      if (preErr) {
        showInlineValidationError(preErr);
        return;
      }
      await ensureCustomNtfyPermission(preNorm.ntfyServer);
      const { raw, normalized } = await persistConfig({ syncTopicField: true });
      const err = validateConfig(raw, normalized);
      if (err) {
        showInlineValidationError(err);
        return;
      }
      const prevTopicLocked = Boolean(currentConfig.topicLocked);
      currentConfig.topicLocked = true;
      normalized.topicLocked = true;
      try {
        const startRes = await browser.runtime.sendMessage({ type: "START_WATCHER", config: normalized });
        if (startRes && startRes.ok === false) {
          currentConfig.topicLocked = prevTopicLocked;
          normalized.topicLocked = prevTopicLocked;
          renderTopicLockUi(normalized, currentState);
          showInlineValidationError(startRes.error || "Unable to start watcher.");
          return;
        }
        currentConfig = startRes && startRes.config ? normalizeConfig(startRes.config) : normalized;
        renderTopicLockUi(currentConfig, currentState);
      } catch (sendErr) {
        currentConfig.topicLocked = prevTopicLocked;
        normalized.topicLocked = prevTopicLocked;
        renderTopicLockUi(normalized, currentState);
        showInlineValidationError(`Unable to start watcher: ${sendErr.message || sendErr}`);
      }
    });

    els.stopBtn.addEventListener("click", async () => {
      try {
        await browser.runtime.sendMessage({ type: "STOP_WATCHER" });
      } catch (sendErr) {
        showInlineValidationError(`Unable to stop watcher: ${sendErr.message || sendErr}`);
      }
    });

    els.testAlarmBtn.addEventListener("click", async () => {
      const { normalized } = await persistConfig({ syncTopicField: true });
      const hasBackupEnabled = Boolean(
        normalized.telegramEnabled ||
        normalized.discordEnabled ||
        normalized.pushoverEnabled ||
        normalized.emailEnabled ||
        normalized.gmailWebhookEnabled ||
        normalized.whatsappEnabled ||
        normalized.whatsappBridgeEnabled ||
        normalized.signalEnabled ||
        normalized.laptopChimeEnabled
      );
      if (!normalized.ntfyTopic && !hasBackupEnabled) {
        showInlineValidationError("Enter an ntfy.sh topic or enable a backup channel before testing alarm.");
        return;
      }
      els.testAlarmBtn.disabled = true;
      try {
        const res = await browser.runtime.sendMessage({ type: "TEST_ALARM", config: normalized });
        if (normalized.laptopChimeEnabled && (!res || !res.chimePlayed) && multiNotifier) {
          multiNotifier.playChime();
        }
        if (!res || !res.ok) {
          showInlineValidationError((res && res.error) || "Failed to send test alarm.");
        }
      } catch (sendErr) {
        showInlineValidationError(`Test alarm error: ${sendErr.message || sendErr}`);
      } finally {
        els.testAlarmBtn.disabled = false;
      }
    });

    els.clearLogsBtn.addEventListener("click", async () => {
      await browser.storage.local.set({ watcherLogs: [] });
      renderLogs([]);
    });

    browser.storage.onChanged.addListener(async (changes, area) => {
      if (area !== "local") return;
      if (changes.watcherConfig && changes.watcherConfig.newValue) {
        currentConfig = normalizeConfig(changes.watcherConfig.newValue);
        if (document.activeElement !== els.ntfyTopic && els.ntfyTopic.value !== currentConfig.ntfyTopic) {
          els.ntfyTopic.value = currentConfig.ntfyTopic;
        }
        if (els.ntfyServer && document.activeElement !== els.ntfyServer && els.ntfyServer.value !== currentConfig.ntfyServer) {
          els.ntfyServer.value = currentConfig.ntfyServer;
        }
        if (els.ntfyToken && document.activeElement !== els.ntfyToken && els.ntfyToken.value !== (currentConfig.ntfyToken || "")) {
          els.ntfyToken.value = currentConfig.ntfyToken || "";
        }
        if (els.strictV2Only) {
          els.strictV2Only.checked = Boolean(currentConfig.strictV2Only);
        }
        renderTopicLockUi(currentConfig, currentState);
        renderRemoteState(currentRemoteState, currentConfig);
        renderKeyFingerprint(currentConfig);
        renderBackupActiveBadge(currentConfig);
      }
      if (changes.watcherState) renderState(changes.watcherState.newValue);
      if (changes.remoteState) renderRemoteState(changes.remoteState.newValue, currentConfig);
      if (changes.nativeSyncState) renderNativeSyncState(changes.nativeSyncState.newValue);
      if (changes.watcherLogs) renderLogs(changes.watcherLogs.newValue);
      if (changes.patternInsights || changes.patternHistory || changes.patternEvents) {
        const latestPattern = await browser.storage.local.get(["patternInsights", "patternHistory", "patternEvents"]);
        renderPatternInsights(
          latestPattern.patternInsights,
          latestPattern.patternHistory,
          latestPattern.patternEvents,
          currentConfig
        );
      }
    });

    const countdownTimerId = setInterval(updateCountdown, 1000);
    window.addEventListener("pagehide", () => {
      clearInterval(countdownTimerId);
      if (persistDebounceTimerId !== null) {
        cancelDebouncedPersist();
        persistConfig();
      }
      if (els.importKeyInput) els.importKeyInput.value = "";
      clearEphemeralQr();
    });
  }

  init();
}());

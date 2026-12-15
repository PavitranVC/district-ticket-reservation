(function () {
  "use strict";

  const {
    DEFAULT_CONFIG,
    PRESET_THEATRES,
    generateRemotePin,
    getTheatresByRegion,
    normalizeConfig,
    sanitizeNtfyTopic,
    rewriteMovieUrlForCity,
    getCitySlugForRegion
  } = globalThis.DistrictTheatres;
  const matcher = globalThis.DistrictMatcher;
  const holdHygiene = globalThis.DistrictHoldHygiene;
  const patternTracker = globalThis.DistrictPatternTracker;
  const cryptoAuth = globalThis.DistrictCryptoAuth;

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
    toggleTopicLockBtn: document.getElementById("toggleTopicLockBtn"),
    topicUnlockBox: document.getElementById("topicUnlockBox"),
    topicUnlockPinInput: document.getElementById("topicUnlockPinInput"),
    confirmUnlockTopicBtn: document.getElementById("confirmUnlockTopicBtn"),
    cancelUnlockTopicBtn: document.getElementById("cancelUnlockTopicBtn"),
    topicLockStatusText: document.getElementById("topicLockStatusText"),
    remoteControlEnabled: document.getElementById("remoteControlEnabled"),
    remotePin: document.getElementById("remotePin"),
    regeneratePinBtn: document.getElementById("regeneratePinBtn"),
    remoteCmdTopicText: document.getElementById("remoteCmdTopicText"),
    remoteSseBadge: document.getElementById("remoteSseBadge"),
    startBtn: document.getElementById("startBtn"),
    stopBtn: document.getElementById("stopBtn"),
    testAlarmBtn: document.getElementById("testAlarmBtn"),
    clearLogsBtn: document.getElementById("clearLogsBtn"),
    logBox: document.getElementById("logBox")
  };

  let currentConfig = normalizeConfig(DEFAULT_CONFIG);
  let currentState = { status: "IDLE", statusText: "Ready — configure target and start watcher", nextPollAt: null };
  let currentRemoteState = { status: "OFF", commandTopic: "", lastError: null };
  let latestRecommendations = null;

  function readRawFormValues() {
    const rawMin = parseInt(els.jitterMinSeconds.value, 10);
    const rawMax = parseInt(els.jitterMaxSeconds.value, 10);
    const rawWindow = parseInt(els.timeWindowMinutes.value, 10);
    const rawSeats = parseInt(els.seatCount.value, 10);
    const rawHold = parseInt(els.seatHoldMinutes.value, 10);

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
      jitterMinSeconds: Number.isFinite(rawMin) ? Math.max(5, rawMin) : DEFAULT_CONFIG.jitterMinSeconds,
      jitterMaxSeconds: Number.isFinite(rawMax) ? Math.max(5, rawMax) : DEFAULT_CONFIG.jitterMaxSeconds,
      seatHoldMinutes: Number.isFinite(rawHold) ? Math.max(1, Math.min(60, rawHold)) : DEFAULT_CONFIG.seatHoldMinutes,
      autoRebookOnExpire: Boolean(els.autoRebookOnExpire.checked),
      patternWatchEnabled: Boolean(els.patternWatchEnabled.checked),
      remoteControlEnabled: Boolean(els.remoteControlEnabled.checked),
      remotePin: els.remotePin.value.trim(),
      topicLocked: Boolean(currentConfig.topicLocked),
      ntfyTopic: els.ntfyTopic.disabled ? currentConfig.ntfyTopic : sanitizeNtfyTopic(els.ntfyTopic.value),
      ntfyServer: (els.ntfyServer.value.trim() || DEFAULT_CONFIG.ntfyServer).replace(/\/+$/, "")
    };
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
    els.jitterMinSeconds.value = String(currentConfig.jitterMinSeconds);
    els.jitterMaxSeconds.value = String(currentConfig.jitterMaxSeconds);
    els.seatHoldMinutes.value = String(currentConfig.seatHoldMinutes);
    els.autoRebookOnExpire.checked = Boolean(currentConfig.autoRebookOnExpire);
    els.patternWatchEnabled.checked = Boolean(currentConfig.patternWatchEnabled);
    els.remoteControlEnabled.checked = Boolean(currentConfig.remoteControlEnabled);
    els.remotePin.value = currentConfig.remotePin;
    els.ntfyTopic.value = currentConfig.ntfyTopic;
    els.ntfyServer.value = currentConfig.ntfyServer;
    renderTopicLockUi(currentConfig, currentState);
    renderRemoteState(currentRemoteState, currentConfig);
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
    const hasPin = Boolean(effectiveCfg && String(effectiveCfg.remotePin || "").trim());
    const activeWatcher = isActiveWatcherStatus(state && state.status);

    els.ntfyTopic.disabled = isLocked;
    els.toggleTopicLockBtn.textContent = isLocked ? "Unlock Topic" : "Lock Topic";
    els.remotePin.disabled = isLocked && hasPin;
    els.regeneratePinBtn.disabled = isLocked && hasPin;

    if (!isLocked && els.topicUnlockBox) {
      els.topicUnlockBox.classList.add("hidden");
    }

    if (!els.topicLockStatusText) return;
    if (!hasPin) {
      els.topicLockStatusText.className = "topic-lock-status warn";
      els.topicLockStatusText.textContent = isLocked
        ? "Topic locked • Unsigned mode (no Remote PIN)"
        : "Unsigned mode (set Remote PIN for HMAC-SHA256)";
    } else if (isLocked) {
      els.topicLockStatusText.className = "topic-lock-status locked";
      els.topicLockStatusText.textContent = activeWatcher
        ? "Topic auto-locked while watcher active • HMAC-SHA256 signing ON"
        : "Topic locked (PIN required to unlock) • HMAC-SHA256 signing ON";
    } else {
      els.topicLockStatusText.className = "topic-lock-status";
      els.topicLockStatusText.textContent = "Topic unlocked • HMAC-SHA256 signing ON";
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

  async function persistConfig({ syncTopicField = false, syncPinField = false } = {}) {
    const raw = readRawFormValues();
    if (!raw.remotePin && !syncPinField) {
      raw.remotePin = currentConfig.remotePin;
    }
    currentConfig = normalizeConfig(raw);
    if (syncTopicField && els.ntfyTopic.value !== currentConfig.ntfyTopic) {
      els.ntfyTopic.value = currentConfig.ntfyTopic;
    }
    if (syncPinField && els.remotePin.value !== currentConfig.remotePin) {
      els.remotePin.value = currentConfig.remotePin;
    }
    renderRemoteState(currentRemoteState, currentConfig);
    await browser.storage.local.set({ watcherConfig: currentConfig });
    return { raw, normalized: currentConfig };
  }

  function validateConfig(raw, normalized) {
    if (!matcher.parseCommaList(normalized.movieNames).length && !normalized.directMovieUrl) {
      return "Enter at least one Movie Title or a Direct District Movie URL.";
    }
    if (normalized.directMovieUrl && !/^https:\/\/(www\.)?district\.in\//i.test(normalized.directMovieUrl)) {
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
    if (!/^https?:\/\/.+/i.test(normalized.ntfyServer)) {
      return "ntfy Server must start with https:// or http://.";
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

  async function init() {
    const stored = await browser.storage.local.get([
      "watcherConfig",
      "watcherState",
      "watcherLogs",
      "remoteState",
      "patternInsights",
      "patternHistory",
      "patternEvents"
    ]);
    const rawStoredCfg = stored.watcherConfig || DEFAULT_CONFIG;
    const hadPin = Boolean(rawStoredCfg && String(rawStoredCfg.remotePin || "").trim());
    applyConfigToForm(rawStoredCfg);
    if (!stored.watcherConfig || !hadPin) {
      await browser.storage.local.set({ watcherConfig: currentConfig });
    }
    renderState(stored.watcherState || { status: "IDLE", statusText: "Ready — configure target and start watcher" });
    renderRemoteState(stored.remoteState, currentConfig);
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
      els.jitterMinSeconds,
      els.jitterMaxSeconds,
      els.seatHoldMinutes,
      els.autoRebookOnExpire,
      els.patternWatchEnabled,
      els.remoteControlEnabled,
      els.remotePin,
      els.ntfyTopic,
      els.ntfyServer
    ];

    for (const field of autoSaveFields) {
      field.addEventListener("input", () => { persistConfig(); });
      field.addEventListener("change", () => {
        persistConfig({
          syncTopicField: field === els.ntfyTopic,
          syncPinField: field === els.remotePin
        });
      });
    }

    els.regeneratePinBtn.addEventListener("click", async () => {
      if (currentConfig.topicLocked && currentConfig.remotePin) return;
      els.remotePin.value = generateRemotePin();
      await persistConfig({ syncPinField: true });
      try {
        await browser.runtime.sendMessage({ type: "CONFIG_UPDATED", config: currentConfig });
      } catch (_) {
        // Ignore if background is sleeping
      }
    });

    async function setTopicLockedAndSave(locked) {
      currentConfig.topicLocked = Boolean(locked);
      await persistConfig({ syncTopicField: true, syncPinField: true });
      renderTopicLockUi(currentConfig, currentState);
      try {
        await browser.runtime.sendMessage({ type: "CONFIG_UPDATED", config: currentConfig });
      } catch (_) {
        // Ignore if background is sleeping
      }
    }

    async function verifyAndUnlockTopic() {
      const expectedPin = String(currentConfig.remotePin || "").trim();
      if (!expectedPin) {
        await setTopicLockedAndSave(false);
        return;
      }
      const enteredPin = String(els.topicUnlockPinInput.value || "").trim();
      if (!enteredPin) {
        els.topicLockStatusText.className = "topic-lock-status warn";
        els.topicLockStatusText.textContent = "Enter Remote PIN to unlock topic";
        els.topicUnlockPinInput.focus();
        return;
      }
      const matches = cryptoAuth
        ? await cryptoAuth.constantTimeEqualSecrets(enteredPin, expectedPin)
        : enteredPin === expectedPin;
      if (!matches) {
        els.topicLockStatusText.className = "topic-lock-status warn";
        els.topicLockStatusText.textContent = "Incorrect Remote PIN — topic remains locked";
        els.topicUnlockPinInput.select();
        return;
      }
      els.topicUnlockPinInput.value = "";
      els.topicUnlockBox.classList.add("hidden");
      await setTopicLockedAndSave(false);
    }

    els.toggleTopicLockBtn.addEventListener("click", async () => {
      if (!currentConfig.topicLocked) {
        await setTopicLockedAndSave(true);
        return;
      }
      if (!String(currentConfig.remotePin || "").trim()) {
        await setTopicLockedAndSave(false);
        return;
      }
      els.topicUnlockPinInput.value = "";
      els.topicUnlockBox.classList.remove("hidden");
      els.topicUnlockPinInput.focus();
    });

    els.confirmUnlockTopicBtn.addEventListener("click", verifyAndUnlockTopic);
    els.cancelUnlockTopicBtn.addEventListener("click", () => {
      els.topicUnlockPinInput.value = "";
      els.topicUnlockBox.classList.add("hidden");
      renderTopicLockUi(currentConfig, currentState);
    });
    els.topicUnlockPinInput.addEventListener("keydown", (ev) => {
      if (ev.key === "Enter") {
        ev.preventDefault();
        verifyAndUnlockTopic();
      } else if (ev.key === "Escape") {
        els.topicUnlockPinInput.value = "";
        els.topicUnlockBox.classList.add("hidden");
        renderTopicLockUi(currentConfig, currentState);
      }
    });

    els.applyRecommendedBtn.addEventListener("click", async () => {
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
      try {
        await browser.runtime.sendMessage({ type: "CONFIG_UPDATED", config: normalized });
      } catch (_) {
        // Ignore if background not active
      }
      els.patternFeedback.textContent =
        `Applied ${recs.demand_tier}: ${normalized.jitterMinSeconds}-${normalized.jitterMaxSeconds}s, ±${normalized.timeWindowMinutes}m, auto-rebook=${normalized.autoRebookOnExpire}`;
    });

    els.region.addEventListener("change", () => {
      const regionVal = els.region.value;
      if ((regionVal === "Chennai" || regionVal === "Vellore") && els.directMovieUrl.value.trim()) {
        els.directMovieUrl.value = rewriteMovieUrlForCity(
          els.directMovieUrl.value,
          getCitySlugForRegion(regionVal)
        );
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
      const { raw, normalized } = await persistConfig({ syncTopicField: true, syncPinField: true });
      const err = validateConfig(raw, normalized);
      if (err) {
        showInlineValidationError(err);
        return;
      }
      currentConfig.topicLocked = true;
      normalized.topicLocked = true;
      await browser.storage.local.set({ watcherConfig: normalized });
      renderTopicLockUi(normalized, currentState);
      try {
        await browser.runtime.sendMessage({ type: "START_WATCHER", config: normalized });
      } catch (sendErr) {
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
      const { normalized } = await persistConfig({ syncTopicField: true, syncPinField: true });
      if (!normalized.ntfyTopic) {
        showInlineValidationError("Enter an ntfy.sh topic name before testing alarm.");
        return;
      }
      els.testAlarmBtn.disabled = true;
      try {
        const res = await browser.runtime.sendMessage({ type: "TEST_ALARM", config: normalized });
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
        if (els.ntfyTopic.value !== currentConfig.ntfyTopic) {
          els.ntfyTopic.value = currentConfig.ntfyTopic;
        }
        renderTopicLockUi(currentConfig, currentState);
        renderRemoteState(currentRemoteState, currentConfig);
      }
      if (changes.watcherState) renderState(changes.watcherState.newValue);
      if (changes.remoteState) renderRemoteState(changes.remoteState.newValue, currentConfig);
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

    setInterval(updateCountdown, 1000);
  }

  init();
}());

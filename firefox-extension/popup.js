(function () {
  "use strict";

  const {
    DEFAULT_CONFIG,
    PRESET_THEATRES,
    getTheatresByRegion,
    normalizeConfig,
    sanitizeNtfyTopic,
    rewriteMovieUrlForCity,
    getCitySlugForRegion
  } = globalThis.DistrictTheatres;
  const matcher = globalThis.DistrictMatcher;
  const holdHygiene = globalThis.DistrictHoldHygiene;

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
    ntfyTopic: document.getElementById("ntfyTopic"),
    ntfyServer: document.getElementById("ntfyServer"),
    startBtn: document.getElementById("startBtn"),
    stopBtn: document.getElementById("stopBtn"),
    testAlarmBtn: document.getElementById("testAlarmBtn"),
    clearLogsBtn: document.getElementById("clearLogsBtn"),
    logBox: document.getElementById("logBox")
  };

  let currentConfig = normalizeConfig(DEFAULT_CONFIG);
  let currentState = { status: "IDLE", statusText: "Ready — configure target and start watcher", nextPollAt: null };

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
      ntfyTopic: sanitizeNtfyTopic(els.ntfyTopic.value),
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
    els.ntfyTopic.value = currentConfig.ntfyTopic;
    els.ntfyServer.value = currentConfig.ntfyServer;
    renderTheatreList();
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
    const raw = readRawFormValues();
    currentConfig = normalizeConfig(raw);
    if (syncTopicField && els.ntfyTopic.value !== currentConfig.ntfyTopic) {
      els.ntfyTopic.value = currentConfig.ntfyTopic;
    }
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
    currentState = state || { status: "IDLE", statusText: "Ready" };
    const status = String(currentState.status || "IDLE").toUpperCase();
    els.statusBadge.textContent = status.replace(/_/g, " ");
    els.statusBadge.className = `badge badge-${status.toLowerCase()}`;
    els.statusDetail.textContent = currentState.statusText || "Ready";

    const isRunning = ["WATCHING", "CHECKING", "HOLD_MONITORING", "COOLING_DOWN"].includes(status);
    els.startBtn.disabled = isRunning;
    els.stopBtn.disabled = !isRunning;
    updateCountdown();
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
    const stored = await browser.storage.local.get(["watcherConfig", "watcherState", "watcherLogs"]);
    applyConfigToForm(stored.watcherConfig || DEFAULT_CONFIG);
    renderState(stored.watcherState || { status: "IDLE", statusText: "Ready — configure target and start watcher" });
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
      els.ntfyTopic,
      els.ntfyServer
    ];

    for (const field of autoSaveFields) {
      field.addEventListener("input", () => { persistConfig(); });
      field.addEventListener("change", () => { persistConfig({ syncTopicField: field === els.ntfyTopic }); });
    }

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
      const { raw, normalized } = await persistConfig({ syncTopicField: true });
      const err = validateConfig(raw, normalized);
      if (err) {
        showInlineValidationError(err);
        return;
      }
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
      const { normalized } = await persistConfig({ syncTopicField: true });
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

    browser.storage.onChanged.addListener((changes, area) => {
      if (area !== "local") return;
      if (changes.watcherState) renderState(changes.watcherState.newValue);
      if (changes.watcherLogs) renderLogs(changes.watcherLogs.newValue);
    });

    setInterval(updateCountdown, 1000);
  }

  init();
}());

(function () {
  "use strict";

  const DEFAULT_CONFIG = globalThis.DistrictTheatres.DEFAULT_CONFIG;
  const PRESET_THEATRES = globalThis.DistrictTheatres.PRESET_THEATRES;
  const getTheatresByRegion = globalThis.DistrictTheatres.getTheatresByRegion;
  const matcher = globalThis.DistrictMatcher;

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
    ntfyTopic: document.getElementById("ntfyTopic"),
    ntfyServer: document.getElementById("ntfyServer"),
    startBtn: document.getElementById("startBtn"),
    stopBtn: document.getElementById("stopBtn"),
    testAlarmBtn: document.getElementById("testAlarmBtn"),
    clearLogsBtn: document.getElementById("clearLogsBtn"),
    logBox: document.getElementById("logBox")
  };

  let currentConfig = Object.assign({}, DEFAULT_CONFIG);
  let currentState = { status: "IDLE", statusText: "Ready — configure target and start watcher", nextPollAt: null };

  function readFormConfig() {
    return Object.assign({}, currentConfig, {
      movieNames: els.movieNames.value.trim(),
      directMovieUrl: els.directMovieUrl.value.trim(),
      region: els.region.value,
      customTheatreKeywords: els.customTheatreKeywords.value.trim(),
      showFormat: els.showFormat.value,
      targetDate: els.targetDate.value.trim(),
      targetMonthHint: els.targetMonthHint.value.trim(),
      preferredTime: els.preferredTime.value.trim(),
      timeWindowMinutes: Math.max(0, parseInt(els.timeWindowMinutes.value, 10) || 0),
      seatCount: Math.max(1, Math.min(6, parseInt(els.seatCount.value, 10) || 1)),
      jitterMinSeconds: Math.max(5, parseInt(els.jitterMinSeconds.value, 10) || 45),
      jitterMaxSeconds: Math.max(5, parseInt(els.jitterMaxSeconds.value, 10) || 60),
      ntfyTopic: els.ntfyTopic.value
        .trim()
        .replace(/^\/+/, "")
        .replace(/\s+/g, "-")
        .replace(/[^A-Za-z0-9_-]/g, ""),
      ntfyServer: (els.ntfyServer.value.trim() || "https://ntfy.sh").replace(/\/+$/, "")
    });
  }

  function applyConfigToForm(cfg) {
    currentConfig = Object.assign({}, DEFAULT_CONFIG, cfg || {});
    if (!Array.isArray(currentConfig.selectedTheatreIds)) {
      currentConfig.selectedTheatreIds = DEFAULT_CONFIG.selectedTheatreIds.slice();
    }
    els.movieNames.value = currentConfig.movieNames || "";
    els.directMovieUrl.value = currentConfig.directMovieUrl || "";
    els.region.value = currentConfig.region || "Chennai";
    els.customTheatreKeywords.value = currentConfig.customTheatreKeywords || "";
    els.showFormat.value = currentConfig.showFormat || "IMAX 2D";
    els.targetDate.value = currentConfig.targetDate || "";
    els.targetMonthHint.value = currentConfig.targetMonthHint || "";
    els.preferredTime.value = currentConfig.preferredTime || "1:05 PM";
    els.timeWindowMinutes.value = String(currentConfig.timeWindowMinutes ?? 15);
    els.seatCount.value = String(currentConfig.seatCount ?? 1);
    els.jitterMinSeconds.value = String(currentConfig.jitterMinSeconds ?? 45);
    els.jitterMaxSeconds.value = String(currentConfig.jitterMaxSeconds ?? 60);
    els.ntfyTopic.value = currentConfig.ntfyTopic || "";
    els.ntfyServer.value = currentConfig.ntfyServer || "https://ntfy.sh";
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

  async function persistConfig() {
    currentConfig = readFormConfig();
    await browser.storage.local.set({ watcherConfig: currentConfig });
    return currentConfig;
  }

  function validateConfig(cfg) {
    if (!matcher.parseCommaList(cfg.movieNames).length && !cfg.directMovieUrl) {
      return "Enter at least one Movie Title or a Direct District Movie URL.";
    }
    if (cfg.directMovieUrl && !/^https:\/\/(www\.)?district\.in\//i.test(cfg.directMovieUrl)) {
      return "Direct URL must be on https://www.district.in/.";
    }
    const hasTheatres = (cfg.selectedTheatreIds || []).length > 0 || matcher.parseCommaList(cfg.customTheatreKeywords).length > 0;
    if (!hasTheatres) {
      return "Select at least one theatre or enter a Custom Theatre Keyword.";
    }
    if (!cfg.targetDate) {
      return "Enter a Target Date (e.g. 27).";
    }
    if (matcher.parseTimeToMinutes(cfg.preferredTime) === null) {
      return "Preferred Time must look like '1:05 PM' or '13:05'.";
    }
    if (cfg.jitterMaxSeconds < cfg.jitterMinSeconds) {
      return "Jitter Max (sec) must be >= Jitter Min (sec).";
    }
    if (!cfg.ntfyTopic) {
      return "Enter an ntfy.sh topic name.";
    }
    return null;
  }

  function renderState(state) {
    currentState = state || { status: "IDLE", statusText: "Ready" };
    const status = String(currentState.status || "IDLE").toUpperCase();
    els.statusBadge.textContent = status.replace("_", " ");
    els.statusBadge.className = `badge badge-${status.toLowerCase()}`;
    els.statusDetail.textContent = currentState.statusText || "Ready";

    const isRunning = status === "WATCHING" || status === "CHECKING";
    els.startBtn.disabled = isRunning;
    els.stopBtn.disabled = !isRunning;
    updateCountdown();
  }

  function updateCountdown() {
    if (currentState && currentState.status === "WATCHING" && currentState.nextPollAt) {
      const remSec = Math.max(0, Math.ceil((currentState.nextPollAt - Date.now()) / 1000));
      els.countdownText.textContent = `Next check: ${remSec}s`;
    } else if (currentState && currentState.pollCount > 0 && currentState.status === "CHECKING") {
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
      els.ntfyTopic,
      els.ntfyServer
    ];

    for (const field of autoSaveFields) {
      field.addEventListener("input", () => { persistConfig(); });
      field.addEventListener("change", () => { persistConfig(); });
    }

    els.region.addEventListener("change", () => {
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
      const cfg = await persistConfig();
      const err = validateConfig(cfg);
      if (err) {
        showInlineValidationError(err);
        return;
      }
      await browser.runtime.sendMessage({ type: "START_WATCHER", config: cfg });
    });

    els.stopBtn.addEventListener("click", async () => {
      await browser.runtime.sendMessage({ type: "STOP_WATCHER" });
    });

    els.testAlarmBtn.addEventListener("click", async () => {
      const cfg = await persistConfig();
      if (!cfg.ntfyTopic) {
        showInlineValidationError("Enter an ntfy.sh topic name before testing alarm.");
        return;
      }
      els.testAlarmBtn.disabled = true;
      try {
        const res = await browser.runtime.sendMessage({ type: "TEST_ALARM", config: cfg });
        if (!res || !res.ok) {
          showInlineValidationError((res && res.error) || "Failed to send test alarm.");
        }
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

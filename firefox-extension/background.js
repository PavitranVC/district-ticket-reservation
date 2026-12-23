(function (root, factory) {
  if (typeof module === "object" && module.exports) {
    module.exports = factory(
      require("./lib/theatres.js"),
      require("./lib/matcher.js"),
      require("./lib/hold_hygiene.js"),
      require("./lib/pattern_tracker.js"),
      require("./lib/crypto_auth.js"),
      require("./lib/multi_notifier.js")
    );
  } else {
    const mod = factory(
      root.DistrictTheatres,
      root.DistrictMatcher,
      root.DistrictHoldHygiene,
      root.DistrictPatternTracker,
      root.DistrictCryptoAuth,
      root.DistrictMultiNotifier
    );
    const controller = mod.createWatcherController();
    controller.init();
    root.DistrictBackground = controller;
  }
}(typeof globalThis !== "undefined" ? globalThis : this, function (theatresMod, matcher, holdHygiene, patternTracker, cryptoAuth, multiNotifier) {
  "use strict";

  const {
    DEFAULT_CONFIG,
    normalizeConfig,
    isStrictHttpsUrl,
    isDistrictUrl,
    sanitizeNtfyTopic,
    getTargetCitySlugs,
    rewriteMovieUrlForCity
  } = theatresMod;

  function createWatcherController(overrides = {}) {
    const browserApi = overrides.browser || (typeof browser !== "undefined" ? browser : null);
    const EventSourceCtor = overrides.EventSource !== undefined
      ? overrides.EventSource
      : (typeof EventSource !== "undefined" ? EventSource : null);
    const fetchFn = overrides.fetch || (typeof fetch === "function" ? fetch.bind(globalThis) : null);
    const AudioContextCtor = overrides.AudioContext !== undefined
      ? overrides.AudioContext
      : (typeof AudioContext !== "undefined"
        ? AudioContext
        : (typeof webkitAudioContext !== "undefined" ? webkitAudioContext : null));
    const setTimeoutFn = overrides.setTimeout || setTimeout;
    const clearTimeoutFn = overrides.clearTimeout || clearTimeout;
    const nowFn = overrides.now || (() => Date.now());

    const FETCH_TIMEOUT_MS = 10000;
    const parsedIdleTimeoutMs = Number(overrides.fetchSseIdleTimeoutMs);
    const FETCH_SSE_IDLE_TIMEOUT_MS =
      overrides.fetchSseIdleTimeoutMs !== undefined && Number.isFinite(parsedIdleTimeoutMs) && parsedIdleTimeoutMs > 0
        ? parsedIdleTimeoutMs
        : 90000;
    const REMOTE_DEBOUNCE_MS = 300;
    let isShutdown = false;

    let pollTimerId = null;
    let scheduledPollCadence = null;
    let activeCycleToken = 0;
    let activeLoadCancel = null;
    let lastLoadedTabUrl = "";
    let pendingPreClickUrl = "";

    let remoteEventSource = null;
    let remoteSseAbortController = null;
    let remoteReconnectTimerId = null;
    let remoteDebounceTimerId = null;
    let remoteBackoffMs = holdHygiene.REMOTE_SSE_BACKOFF_INITIAL_MS;
    let activeRemoteKey = "";
    let activeRemoteTopic = "";
    let lastRemoteEventId = "";
    let remoteCmdQueue = Promise.resolve();
    const seenRemoteIds = new Set();
    const remoteReplayCache = cryptoAuth ? cryptoAuth.createNonceReplayCache({ maxSize: 256 }) : null;
    const pendingAlertTasks = new Set();
    let logQueue = Promise.resolve();
    let cachedLogs = [];
    let logsLoaded = false;

    const MAX_FALLBACK_SHOWTIME_CANDIDATES = 3;
    const MAX_SSE_BUFFER_CHARS = 1024 * 1024;
    const NATIVE_HOST_NAME = "com.ticketreservation.keysync";
    const NATIVE_SYNC_DEBOUNCE_MS = 300;
    const NATIVE_HOST_MISSING_REGEX = /no such native application|native messaging host not found|native application .*not found|not registered|not installed/i;

    let nativeSyncDebounceTimerId = null;
    let lastNativeSyncHash = "";
    let nativeSyncInFlightHash = "";
    let nativeSyncInFlightPromise = null;
    let activeNativeSyncToken = 0;

    function isValidNtfyTokenSafe(raw) {
      if (theatresMod && typeof theatresMod.isValidNtfyToken === "function") {
        return theatresMod.isValidNtfyToken(raw);
      }
      const clean = String(raw ?? "").trim();
      if (!clean) return false;
      // eslint-disable-next-line no-control-regex
      return clean.length <= 512 && !/[\s\x00-\x1f\x7f]/.test(clean);
    }

    function redactSecretsSafe(value) {
      if (multiNotifier && typeof multiNotifier.redactSecrets === "function") {
        return multiNotifier.redactSecrets(value);
      }
      return String(value ?? "")
        .replace(/\/bot[^/\s?#]+/gi, "/bot<REDACTED>")
        .replace(/([?&](?:apikey|token|key|secret)=)[^&\s]+/gi, "$1<REDACTED>")
        .replace(/Authorization:\s*Bearer\s+\S+/gi, "Authorization: Bearer <REDACTED>")
        .replace(/\btk_[A-Za-z0-9_-]+/g, "<REDACTED_TOKEN>");
    }

    const runtimeState = {
      status: "IDLE",
      statusText: "Ready — configure target and start watcher",
      tabId: null,
      pollCount: 0,
      nextPollAt: null,
      holdDeadlineAt: null,
      lockedMeta: null,
      pendingShowMeta: null,
      activeConfig: null,
      consecutiveErrors: 0,
      lastSoftEligible: false,
      lastWasSoftRefresh: false,
      pausedFromHold: false
    };

    const remoteState = {
      status: "OFF",
      commandTopic: "",
      lastCommandAt: null,
      lastCommand: null,
      lastError: null
    };

    const nativeSyncState = {
      status: "OFF",
      lastSyncedAt: null,
      fingerprint: "",
      lastError: null
    };

    function formatTimeStamp(date = new Date(nowFn())) {
      const pad = (n) => String(n).padStart(2, "0");
      return `${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`;
    }

    function asciiHeader(str) {
      return String(str || "").replace(/[^\x20-\x7E]/g, "").trim();
    }

    function appendLog(message, level = "info") {
      if (!browserApi || !browserApi.storage || !browserApi.storage.local) return Promise.resolve();
      const safeMessage = redactSecretsSafe(message);
      const task = logQueue
        .then(async () => {
          if (!logsLoaded) {
            const stored = await browserApi.storage.local.get("watcherLogs");
            cachedLogs = Array.isArray(stored.watcherLogs) ? stored.watcherLogs.slice(-80) : [];
            logsLoaded = true;
          }
          cachedLogs.push({ time: formatTimeStamp(), level, message: safeMessage });
          if (cachedLogs.length > 80) {
            cachedLogs.splice(0, cachedLogs.length - 80);
          }
          await browserApi.storage.local.set({ watcherLogs: cachedLogs.slice() });
        })
        .catch((err) => {
          console.warn("[DistrictWatcher] appendLog failed:", redactSecretsSafe(err && err.message ? err.message : err));
        });
      logQueue = task;
      return task;
    }

    function fireAlertTask(promise) {
      const tracked = Promise.resolve(promise)
        .catch((err) => {
          console.warn("[DistrictWatcher] Async alert task error:", err);
        })
        .finally(() => {
          pendingAlertTasks.delete(tracked);
        });
      pendingAlertTasks.add(tracked);
      return tracked;
    }

    async function flushPendingAlerts() {
      await remoteCmdQueue;
      while (pendingAlertTasks.size > 0) {
        await Promise.allSettled(Array.from(pendingAlertTasks));
      }
      await logQueue;
    }

    async function syncState(patch) {
      Object.assign(runtimeState, patch || {});
      if (!browserApi || !browserApi.storage || !browserApi.storage.local) return;
      await browserApi.storage.local.set({
        watcherState: {
          status: runtimeState.status,
          statusText: runtimeState.statusText,
          tabId: runtimeState.tabId,
          pollCount: runtimeState.pollCount,
          nextPollAt: runtimeState.nextPollAt,
          holdDeadlineAt: runtimeState.holdDeadlineAt
        }
      });
    }

    async function syncRemoteState(patch) {
      Object.assign(remoteState, patch || {});
      if (!browserApi || !browserApi.storage || !browserApi.storage.local) return;
      await browserApi.storage.local.set({
        remoteState: Object.assign({}, remoteState)
      });
    }

    async function syncNativeState(patch) {
      Object.assign(nativeSyncState, patch || {});
      if (!browserApi || !browserApi.storage || !browserApi.storage.local) return;
      await browserApi.storage.local.set({
        nativeSyncState: Object.assign({}, nativeSyncState)
      });
    }

    function clearNativeSyncDebounceTimer() {
      if (nativeSyncDebounceTimerId !== null) {
        clearTimeoutFn(nativeSyncDebounceTimerId);
        nativeSyncDebounceTimerId = null;
      }
    }

    function hasNativeMessagingApi() {
      return Boolean(browserApi && browserApi.runtime && typeof browserApi.runtime.sendNativeMessage === "function");
    }

    function isMasterKeyFormatSafe(rawKey) {
      const clean = String(rawKey ?? "").trim();
      if (cryptoAuth && typeof cryptoAuth.isMasterKeyFormat === "function") {
        return cryptoAuth.isMasterKeyFormat(clean);
      }
      return /^dtk_[0-9a-f]{64}$/i.test(clean);
    }

    function redactNativeSyncError(value, key, ntfyToken) {
      let msg = redactSecretsSafe(value).replace(/\bdtk_[0-9a-f]{64}\b/gi, "<REDACTED_KEY>");
      if (key && msg.includes(key)) {
        msg = msg.split(key).join("<REDACTED_KEY>");
      }
      if (ntfyToken && msg.includes(ntfyToken)) {
        msg = msg.split(ntfyToken).join("<REDACTED_TOKEN>");
      }
      return msg;
    }

    async function syncCredentialsToNativeHost(cfg) {
      if (isShutdown) {
        return { ok: false, skipped: true, reason: "Controller shut down" };
      }
      clearNativeSyncDebounceTimer();
      if (!hasNativeMessagingApi()) {
        return { ok: false, skipped: true, reason: "Native messaging unavailable" };
      }

      const sourceCfg = cfg && typeof cfg === "object" ? cfg : runtimeState.activeConfig;
      const rawKey = String((sourceCfg && (sourceCfg.authKey || sourceCfg.remotePin)) || "").trim();
      const isMaster = isMasterKeyFormatSafe(rawKey);
      const key = isMaster
        ? (cryptoAuth && typeof cryptoAuth.normalizeAuthKey === "function"
          ? cryptoAuth.normalizeAuthKey(rawKey)
          : rawKey.toLowerCase())
        : "";
      const topic = sanitizeNtfyTopic(sourceCfg && sourceCfg.ntfyTopic);
      const server = String((sourceCfg && sourceCfg.ntfyServer) || DEFAULT_CONFIG.ntfyServer)
        .trim()
        .replace(/\/+$/, "");
      const ntfyToken = String((sourceCfg && sourceCfg.ntfyToken) || "").trim();

      let skipReason = "";
      if (!isMaster) {
        skipReason = "authKey is not a dtk_ master key";
      } else if (sourceCfg && sourceCfg.authKeyAutoGenerated === true) {
        skipReason = "authKey was auto-generated and not paired yet";
      } else if (!topic) {
        skipReason = "ntfyTopic is empty";
      } else if (!isStrictHttpsUrl(server)) {
        skipReason = "ntfyServer must use https://";
      } else if (ntfyToken && !isValidNtfyTokenSafe(ntfyToken)) {
        skipReason = "Invalid ntfyToken format";
      } else if (!cryptoAuth || typeof cryptoAuth.sha256Hex !== "function") {
        skipReason = "SHA-256 unavailable";
      }

      if (skipReason) {
        if (nativeSyncState.status !== "OFF") {
          activeNativeSyncToken += 1;
          lastNativeSyncHash = "";
          nativeSyncInFlightHash = "";
          nativeSyncInFlightPromise = null;
          await syncNativeState({
            status: "OFF",
            lastSyncedAt: null,
            fingerprint: "",
            lastError: null
          });
        }
        return { ok: false, skipped: true, reason: skipReason };
      }

      const credHash = await cryptoAuth.sha256Hex(`${topic}|${key}|${server}|${ntfyToken}`);
      if (isShutdown) {
        return { ok: false, skipped: true, reason: "Controller shut down" };
      }
      if (lastNativeSyncHash === credHash && nativeSyncState.status === "SYNCED") {
        return {
          ok: true,
          skipped: true,
          deduplicated: true,
          fingerprint: nativeSyncState.fingerprint
        };
      }
      if (nativeSyncInFlightHash === credHash && nativeSyncInFlightPromise) {
        return nativeSyncInFlightPromise;
      }

      const syncToken = ++activeNativeSyncToken;
      nativeSyncInFlightHash = credHash;
      const payload = {
        action: "SYNC_CREDENTIALS",
        v: 2,
        topic,
        key,
        server
      };
      if (ntfyToken) {
        payload.ntfy_token = ntfyToken;
      }

      const task = (async () => {
        try {
          const resp = await browserApi.runtime.sendNativeMessage(NATIVE_HOST_NAME, payload);
          if (syncToken !== activeNativeSyncToken || isShutdown) {
            return { ok: false, skipped: true, stale: true };
          }
          if (resp && resp.ok === true) {
            const rawFp = typeof resp.fingerprint === "string" ? resp.fingerprint.trim() : "";
            const safeFp = rawFp && rawFp.length <= 32
              ? redactNativeSyncError(rawFp, key, ntfyToken)
              : `••••${key.slice(-4)}`;
            const parsedTs = Number(resp.synced_at_ms);
            const syncedAtMs = Number.isFinite(parsedTs) && parsedTs > 0 ? parsedTs : nowFn();
            lastNativeSyncHash = credHash;
            await syncNativeState({
              status: "SYNCED",
              lastSyncedAt: syncedAtMs,
              fingerprint: safeFp,
              lastError: null
            });
            return { ok: true, fingerprint: safeFp, synced_at_ms: syncedAtMs };
          }

          const rawErr = resp && resp.error
            ? String(resp.error)
            : "Native sync host returned an invalid response";
          const safeErr = redactNativeSyncError(rawErr, key, ntfyToken);
          lastNativeSyncHash = "";
          await syncNativeState({
            status: "ERROR",
            lastSyncedAt: null,
            fingerprint: "",
            lastError: safeErr
          });
          return { ok: false, status: "ERROR", error: safeErr };
        } catch (err) {
          if (syncToken !== activeNativeSyncToken || isShutdown) {
            return { ok: false, skipped: true, stale: true };
          }
          const rawErr = err && err.message ? err.message : String(err || "Native sync failed");
          const safeErr = redactNativeSyncError(rawErr, key, ntfyToken);
          const nextStatus = NATIVE_HOST_MISSING_REGEX.test(rawErr) ? "NOT_REGISTERED" : "ERROR";
          lastNativeSyncHash = "";
          await syncNativeState({
            status: nextStatus,
            lastSyncedAt: null,
            fingerprint: "",
            lastError: safeErr
          });
          return { ok: false, status: nextStatus, error: safeErr };
        } finally {
          if (syncToken === activeNativeSyncToken) {
            nativeSyncInFlightHash = "";
            nativeSyncInFlightPromise = null;
          }
        }
      })();

      nativeSyncInFlightPromise = task;
      return task;
    }

    function scheduleNativeSync(cfg, { debounceMs = NATIVE_SYNC_DEBOUNCE_MS } = {}) {
      if (isShutdown || !hasNativeMessagingApi()) return;
      clearNativeSyncDebounceTimer();
      nativeSyncDebounceTimerId = setTimeoutFn(() => {
        nativeSyncDebounceTimerId = null;
        if (isShutdown) return;
        fireAlertTask(syncCredentialsToNativeHost(cfg));
      }, debounceMs);
    }

    function clearPollTimer() {
      if (pollTimerId !== null) {
        clearTimeoutFn(pollTimerId);
        pollTimerId = null;
      }
      scheduledPollCadence = null;
    }

    function clearRemoteReconnectTimer() {
      if (remoteReconnectTimerId !== null) {
        clearTimeoutFn(remoteReconnectTimerId);
        remoteReconnectTimerId = null;
      }
    }

    function clearRemoteDebounceTimer() {
      if (remoteDebounceTimerId !== null) {
        clearTimeoutFn(remoteDebounceTimerId);
        remoteDebounceTimerId = null;
      }
    }

    function cancelActiveLoadWait() {
      if (typeof activeLoadCancel === "function") {
        const cancelFn = activeLoadCancel;
        activeLoadCancel = null;
        try {
          cancelFn();
        } catch (_) {
          // Ignore cancel errors
        }
      }
    }

    function trackLoadWaiter(waiter) {
      cancelActiveLoadWait();
      const cancelFn = () => {
        if (activeLoadCancel === cancelFn) {
          activeLoadCancel = null;
        }
        waiter.cancel();
      };
      activeLoadCancel = cancelFn;
      const clearIfCurrent = () => {
        if (activeLoadCancel === cancelFn) {
          activeLoadCancel = null;
        }
      };
      waiter.promise.then(clearIfCurrent, clearIfCurrent);
      return cancelFn;
    }

    function closeRemoteEventSource() {
      clearRemoteReconnectTimer();
      clearRemoteDebounceTimer();
      if (remoteSseAbortController) {
        const abortCtrl = remoteSseAbortController;
        remoteSseAbortController = null;
        try {
          abortCtrl.abort();
        } catch (_) {
          // Ignore abort errors
        }
      }
      if (remoteEventSource) {
        try {
          remoteEventSource.onopen = null;
          remoteEventSource.onmessage = null;
          remoteEventSource.onerror = null;
          remoteEventSource.close();
        } catch (_) {
          // Ignore close errors
        }
        remoteEventSource = null;
      }
    }

    async function focusTab(tabId) {
      if (tabId === null || tabId === undefined || !browserApi || !browserApi.tabs) return;
      try {
        await browserApi.tabs.update(tabId, { active: true });
      } catch (err) {
        console.warn("[DistrictWatcher] Unable to focus District tab:", err);
      }
    }

    async function sendNtfy(config, { title, body, priority = "urgent", tags = "rotating_light,ticket", clickUrl = "", alertType = "ALERT" }) {
      const topic = sanitizeNtfyTopic(config && config.ntfyTopic);
      const server = String((config && config.ntfyServer) || "https://ntfy.sh").trim().replace(/\/+$/, "");
      if (!topic) {
        throw new Error("ntfy topic is empty.");
      }
      if (!isStrictHttpsUrl(server)) {
        throw new Error("ntfyServer must use https:// (cleartext http:// is rejected).");
      }
      if (!fetchFn) {
        throw new Error("fetch API unavailable.");
      }
      const ntfyToken = String((config && config.ntfyToken) || "").trim();
      if (ntfyToken && !isValidNtfyTokenSafe(ntfyToken)) {
        throw new Error("Invalid ntfyToken format.");
      }
      const cleanKey = String((config && (config.authKey || config.remotePin)) || "").trim();
      let wireBody = body;
      let headers;
      if (cleanKey && cryptoAuth) {
        const innerPayload = {
          type: alertType,
          title: String(title || ""),
          message: String(body || ""),
          priority: String(priority || "urgent"),
          tags: String(tags || "").split(",").map((s) => s.trim()).filter(Boolean),
          click: String(clickUrl || ""),
          source: "firefox-extension"
        };
        wireBody = await cryptoAuth.signEnvelope(innerPayload, cleanKey, {
          nowMs: nowFn(),
          topic,
          channel: "ntfy-alert"
        });
        headers = {
          Title: "Encrypted Ticket Alert",
          Priority: priority,
          Tags: "lock",
          "Content-Type": "text/plain; charset=utf-8"
        };
      } else {
        headers = {
          Title: asciiHeader(title),
          Priority: priority,
          Tags: asciiHeader(tags),
          "Content-Type": "text/plain; charset=utf-8"
        };
        if (clickUrl) {
          headers.Click = asciiHeader(clickUrl);
        }
      }
      if (ntfyToken) {
        headers.Authorization = `Bearer ${ntfyToken}`;
      }

      const url = `${server}/${encodeURIComponent(topic)}`;
      const fetchOpts = {
        method: "POST",
        headers,
        body: wireBody
      };
      let controller = null;
      let timeoutId = null;
      if (typeof AbortController === "function") {
        controller = new AbortController();
        timeoutId = setTimeoutFn(() => {
          try { controller.abort(); } catch (_) {}
        }, FETCH_TIMEOUT_MS);
        if (timeoutId && typeof timeoutId.unref === "function") {
          timeoutId.unref();
        }
        fetchOpts.signal = controller.signal;
      }
      try {
        const resp = await fetchFn(url, fetchOpts);
        if (!resp || !resp.ok) {
          throw new Error(`ntfy HTTP ${resp ? resp.status : "unknown"}`);
        }
      } catch (err) {
        const rawMsg = err && err.name === "AbortError"
          ? `ntfy request timed out after ${FETCH_TIMEOUT_MS}ms`
          : (err && err.message ? err.message : String(err || "ntfy request failed"));
        throw new Error(redactSecretsSafe(rawMsg));
      } finally {
        if (timeoutId !== null) {
          clearTimeoutFn(timeoutId);
        }
      }
      return url;
    }

    async function playLaptopChime(config, { tabId = null } = {}) {
      const cfg = normalizeConfig(config || DEFAULT_CONFIG);
      if (!cfg.laptopChimeEnabled) {
        return { ok: true, skipped: true, played: false };
      }

      if (multiNotifier && typeof multiNotifier.playChime === "function") {
        const bgRes = await multiNotifier.playChime({ AudioContextCtor });
        if (bgRes && bgRes.played) {
          return Object.assign({ source: "background" }, bgRes);
        }
      }

      if (tabId !== null && tabId !== undefined && browserApi && browserApi.tabs && typeof browserApi.tabs.sendMessage === "function") {
        try {
          const tabRes = await browserApi.tabs.sendMessage(tabId, { type: "PLAY_CHIME" });
          if (tabRes && tabRes.played) {
            return { ok: true, played: true, source: "tab" };
          }
        } catch (_) {
          // Tab might not have content script injected (e.g. external gateway)
        }
      }

      return { ok: false, played: false, reason: "AudioContext unavailable or suspended" };
    }

    async function dispatchMultiAlerts(config, payload) {
      if (!multiNotifier || typeof multiNotifier.dispatchAlerts !== "function") {
        return { attemptedCount: 0, sentCount: 0, failedCount: 0, skippedCount: 0, results: {}, summaryList: [] };
      }
      return multiNotifier.dispatchAlerts(config, payload, { fetchFn });
    }

    async function logBackupDispatchResults(multiResult) {
      if (!multiResult || !Array.isArray(multiResult.summaryList)) return;
      for (const item of multiResult.summaryList) {
        if (!item.enabled) continue;
        const targetInfo = item.targetCount > 1 ? ` (${item.sentTargets}/${item.targetCount} targets)` : "";
        if (item.status === "sent") {
          await appendLog(`Backup alert delivered via ${item.label}${targetInfo}.`, "success");
        } else if (item.status === "partial") {
          await appendLog(
            `Backup alert partially delivered via ${item.label}${targetInfo}: ${item.error || "Some targets failed"}`,
            "warn"
          );
        } else if (item.status === "failed") {
          await appendLog(`Backup alert failed via ${item.label}: ${item.error || "Unknown error"}`, "warn");
        } else if (item.skipped) {
          await appendLog(`Backup alert skipped (${item.label}): ${item.reason || "incomplete config"}`, "warn");
        }
      }
    }

    async function dispatchAllAlertsAndLog(config, payload, successLabel, successLevel, failurePrefix) {
      const [ntfySettled, multiSettled] = await Promise.allSettled([
        sendNtfy(config, payload),
        dispatchMultiAlerts(config, payload)
      ]);

      let ntfyOk = false;
      let ntfyError = null;
      if (ntfySettled.status === "fulfilled") {
        ntfyOk = true;
        await appendLog(successLabel, successLevel);
      } else {
        const err = ntfySettled.reason;
        ntfyError = err && err.message ? err.message : String(err || "Unknown error");
        await appendLog(`${failurePrefix}: ${ntfyError}`, "error");
      }

      let multiResult = null;
      if (multiSettled.status === "fulfilled") {
        multiResult = multiSettled.value;
        await logBackupDispatchResults(multiResult);
      } else {
        const err = multiSettled.reason;
        await appendLog(`Backup dispatch error: ${err && err.message ? err.message : err}`, "warn");
      }

      return {
        ntfyOk,
        ntfyUrl: ntfyOk ? ntfySettled.value : null,
        ntfyError,
        multiResult
      };
    }

    function showDesktopNotification(title, message) {
      if (!browserApi || !browserApi.notifications) return;
      try {
        browserApi.notifications.create({
          type: "basic",
          iconUrl: browserApi.runtime.getURL("icons/icon.svg"),
          title,
          message
        });
      } catch (err) {
        console.warn("[DistrictWatcher] Desktop notification failed:", err);
      }
    }

    async function recordPatternObservation(patternData, config) {
      if (!patternData || !Array.isArray(patternData.dates) || patternData.dates.length === 0) {
        return null;
      }
      if (!browserApi || !browserApi.storage || !browserApi.storage.local) return null;

      const observedAtIso = new Date(nowFn()).toISOString();
      const normCfg = normalizeConfig(config || runtimeState.activeConfig || DEFAULT_CONFIG);
      const snapshot = patternTracker.summarizeSnapshot(
        patternData.dates,
        patternData.sessionsByDate || {},
        observedAtIso,
        {
          config: normCfg,
          movieTitle: patternData.movieTitle || "",
          movieUrl: patternData.movieUrl || ""
        }
      );

      const stored = await browserApi.storage.local.get(["patternHistory", "patternEvents"]);
      const history = Array.isArray(stored.patternHistory) ? stored.patternHistory.slice() : [];
      const events = Array.isArray(stored.patternEvents) ? stored.patternEvents.slice() : [];

      const prevSnapshot = history.length > 0 ? history[history.length - 1] : null;
      const newEvents = patternTracker.diffSnapshots(prevSnapshot, snapshot, observedAtIso);

      history.push(snapshot);
      if (history.length > 200) {
        history.splice(0, history.length - 200);
      }

      if (newEvents.length > 0) {
        for (const ev of newEvents) {
          events.push(ev);
          await appendLog(
            `Pattern event: ${ev.event_type} on ${ev.date_label} (${ev.local_time_hhmm} IST)`,
            ev.event_type === "NEW_DATE" ? "info" : "success"
          );
        }
        if (events.length > 200) {
          events.splice(0, events.length - 200);
        }
      }

      const velocity = patternTracker.analyzeVelocity(history);
      const prediction = patternTracker.predictDropWindow(events, normCfg);
      const recommendations = patternTracker.recommendSettings(prediction, velocity);

      const insights = {
        latestSnapshot: snapshot,
        velocity,
        prediction,
        recommendations,
        updatedAtIso: observedAtIso
      };

      await browserApi.storage.local.set({
        patternHistory: history,
        patternEvents: events,
        patternInsights: insights
      });
      return { snapshot, newEvents, insights };
    }

    function urlsMatch(actual, expected) {
      const a = String(actual || "").split("#")[0].trim();
      const b = String(expected || "").split("#")[0].trim();
      return Boolean(a && b && a === b);
    }

    function createTabLoadWaiter(tabId, timeoutMs = 25000, { targetUrl = null, oldUrl = null, requireTransition = false } = {}) {
      let settled = false;
      let sawLoading = false;
      let sawTargetUrl = false;
      let sawUrlChange = false;
      let timer = null;
      let resolveFn = null;
      let rejectFn = null;

      function cleanup() {
        if (timer !== null) {
          clearTimeoutFn(timer);
          timer = null;
        }
        browserApi.tabs.onUpdated.removeListener(onUpdated);
        browserApi.tabs.onRemoved.removeListener(onRemoved);
      }

      function settleResolve(completed = true) {
        if (settled) return;
        settled = true;
        cleanup();
        resolveFn(completed);
      }

      function settleReject(err) {
        if (settled) return;
        settled = true;
        cleanup();
        rejectFn(err);
      }

      function onUpdated(updatedTabId, changeInfo, tabInfo) {
        if (updatedTabId !== tabId || settled) return;
        if (changeInfo && changeInfo.status === "loading") {
          sawLoading = true;
        }
        const nextUrl = (changeInfo && changeInfo.url) || (tabInfo && tabInfo.url) || "";
        if (targetUrl) {
          if (nextUrl && urlsMatch(nextUrl, targetUrl) && (!oldUrl || !urlsMatch(oldUrl, targetUrl) || sawLoading)) {
            sawTargetUrl = true;
          }
        } else if (oldUrl && nextUrl && !urlsMatch(nextUrl, oldUrl)) {
          sawUrlChange = true;
        }
        if (changeInfo && changeInfo.status === "complete") {
          if (!requireTransition || sawLoading || sawTargetUrl || sawUrlChange) {
            settleResolve(true);
          }
        }
      }

      function onRemoved(removedTabId) {
        if (removedTabId !== tabId || settled) return;
        runtimeState.tabId = null;
        settleReject(new Error("District watcher tab was closed."));
      }

      const promise = new Promise((resolve, reject) => {
        resolveFn = resolve;
        rejectFn = reject;

        timer = setTimeoutFn(() => {
          settleReject(new Error("Timed out waiting for District tab to finish loading."));
        }, timeoutMs);

        browserApi.tabs.onUpdated.addListener(onUpdated);
        browserApi.tabs.onRemoved.addListener(onRemoved);

        if (!requireTransition) {
          browserApi.tabs.get(tabId).then((tab) => {
            if (!settled && tab && tab.status === "complete" && (!targetUrl || sawLoading || urlsMatch(tab.url, targetUrl))) {
              settleResolve(true);
            }
          }).catch((err) => {
            settleReject(err);
          });
        }
      });

      return {
        promise,
        cancel() {
          settleResolve(false);
        }
      };
    }

    async function navigateTabAndWait(tabId, targetUrl, timeoutMs = 25000, oldUrl = null) {
      const waiter = createTabLoadWaiter(tabId, timeoutMs, {
        targetUrl,
        oldUrl,
        requireTransition: true
      });
      const cancelWait = trackLoadWaiter(waiter);
      waiter.promise.catch(() => {});
      try {
        await browserApi.tabs.update(tabId, { url: targetUrl });
      } catch (err) {
        cancelWait();
        throw err;
      }
      const completed = await waiter.promise;
      if (completed) {
        lastLoadedTabUrl = targetUrl;
      }
      return completed;
    }

    async function ensureWatcherTab(targetUrl, timeoutMs = 25000) {
      if (runtimeState.tabId !== null) {
        try {
          const existing = await browserApi.tabs.get(runtimeState.tabId);
          if (existing && existing.id !== undefined) {
            const waiter = createTabLoadWaiter(existing.id, timeoutMs, {
              targetUrl,
              oldUrl: existing.url || null,
              requireTransition: true
            });
            const cancelWait = trackLoadWaiter(waiter);
            waiter.promise.catch(() => {});
            try {
              await browserApi.tabs.update(existing.id, { url: targetUrl });
            } catch (updateErr) {
              cancelWait();
              throw updateErr;
            }
            return { tabId: existing.id, loadPromise: waiter.promise, cancelWait };
          }
        } catch (err) {
          console.debug("[DistrictWatcher] Previously tracked tab no longer exists:", err);
          runtimeState.tabId = null;
        }
      }

      try {
        const existingDistrictTabs = await browserApi.tabs.query({ url: ["https://www.district.in/*", "https://district.in/*"] });
        if (existingDistrictTabs && existingDistrictTabs.length > 0) {
          const tab = existingDistrictTabs[0];
          runtimeState.tabId = tab.id;
          const waiter = createTabLoadWaiter(tab.id, timeoutMs, {
            targetUrl,
            oldUrl: tab.url || null,
            requireTransition: true
          });
          const cancelWait = trackLoadWaiter(waiter);
          waiter.promise.catch(() => {});
          try {
            await browserApi.tabs.update(tab.id, { url: targetUrl });
          } catch (updateErr) {
            cancelWait();
            throw updateErr;
          }
          return { tabId: tab.id, loadPromise: waiter.promise, cancelWait };
        }
      } catch (err) {
        console.warn("[DistrictWatcher] Tab query failed; creating new tab:", err);
      }

      const created = await browserApi.tabs.create({ url: targetUrl, active: true });
      runtimeState.tabId = created.id;
      const waiter = createTabLoadWaiter(created.id, timeoutMs, { targetUrl, requireTransition: false });
      const cancelWait = trackLoadWaiter(waiter);
      return { tabId: created.id, loadPromise: waiter.promise, cancelWait };
    }

    function waitForTabComplete(tabId, timeoutMs = 25000, options = {}) {
      const waiter = createTabLoadWaiter(tabId, timeoutMs, options);
      trackLoadWaiter(waiter);
      return waiter.promise;
    }

    async function sendTabMessageWithRetry(tabId, payload, maxAttempts = 12, shouldAbort = null) {
      let lastError = null;
      for (let i = 0; i < maxAttempts; i++) {
        if (shouldAbort && shouldAbort()) {
          throw lastError || new Error("Aborted message retry due to route navigation or stop.");
        }
        try {
          return await browserApi.tabs.sendMessage(tabId, payload);
        } catch (err) {
          lastError = err;
          const msg = String((err && err.message) || err || "");
          if (shouldAbort && shouldAbort()) {
            throw err;
          }
          if (/channel closed|message manager disconnected/i.test(msg) && runtimeState.pendingShowMeta) {
            throw err;
          }
          await new Promise((r) => setTimeoutFn(r, 50));
        }
      }
      throw lastError || new Error("Unable to reach District content script.");
    }

    function resolveInitialTargets(config) {
      const citySlugs = getTargetCitySlugs(config);
      const rawDirect = String(config.directMovieUrl || "").trim();
      if (rawDirect) {
        return citySlugs.map((slug) => ({
          citySlug: slug,
          url: rewriteMovieUrlForCity(rawDirect, slug) || "https://www.district.in/movies/"
        }));
      }
      return citySlugs.map((slug) => ({
        citySlug: slug,
        url: "https://www.district.in/movies/"
      }));
    }

    function isMovieDetailUrl(url) {
      const raw = String(url || "");
      return /-MV\d+/i.test(raw) && !/\/seat-layout\//i.test(raw) && !/\/checkout/i.test(raw);
    }

    function scheduleNextPoll(config, cycleToken, note, { backoffLevel = 0 } = {}) {
      if (cycleToken !== activeCycleToken) return;
      const norm = normalizeConfig(config);
      const isPatternWatch = Boolean(norm.patternWatchEnabled);
      const minS = isPatternWatch ? holdHygiene.PATTERN_WATCH_MIN_SECONDS : norm.jitterMinSeconds;
      const maxS = isPatternWatch ? holdHygiene.PATTERN_WATCH_MAX_SECONDS : norm.jitterMaxSeconds;
      const jitter = holdHygiene.computeTriangularJitterSeconds(minS, maxS, {
        pollCount: runtimeState.pollCount
      });
      const delaySeconds = backoffLevel > 0
        ? holdHygiene.computeBackoffDelaySeconds(jitter.seconds, backoffLevel)
        : jitter.seconds;
      const delayMs = Math.round(delaySeconds * 1000);
      const nextPollAt = nowFn() + delayMs;

      const pauseTag = jitter.extraPauseSeconds > 0
        ? ` +${jitter.extraPauseSeconds.toFixed(1)}s human pause`
        : "";
      const backoffTag = backoffLevel > 0
        ? ` | backoff x1.5^${backoffLevel} (cap ${holdHygiene.BACKOFF_MAX_SECONDS}s)`
        : "";
      const modeTag = isPatternWatch ? "Pattern Watch 300-420s" : `triangular jitter ${minS}-${maxS}s`;
      const statusPrefix = isPatternWatch ? "[Pattern Watch] " : "";

      syncState({
        status: "WATCHING",
        statusText: `${statusPrefix}${note} — next check in ${Math.round(delayMs / 1000)}s`,
        nextPollAt,
        holdDeadlineAt: null
      });
      appendLog(
        `${note} Sleeping ${(delayMs / 1000).toFixed(1)}s (${modeTag}${pauseTag}${backoffTag}).`,
        backoffLevel > 0 ? "warn" : "info"
      );

      clearPollTimer();
      scheduledPollCadence = {
        patternWatchEnabled: isPatternWatch,
        jitterMinSeconds: norm.jitterMinSeconds,
        jitterMaxSeconds: norm.jitterMaxSeconds
      };
      pollTimerId = setTimeoutFn(() => {
        pollTimerId = null;
        scheduledPollCadence = null;
        if (cycleToken === activeCycleToken) {
          runPollCycle(cycleToken);
        }
      }, delayMs);
    }

    function scheduleHoldCheck(config, cycleToken) {
      if (cycleToken !== activeCycleToken) return;
      const checkSeconds = holdHygiene.computeHoldCheckIntervalSeconds();
      const delayMs = Math.round(checkSeconds * 1000);
      clearPollTimer();
      pollTimerId = setTimeoutFn(() => {
        pollTimerId = null;
        scheduledPollCadence = null;
        if (cycleToken === activeCycleToken) {
          runHoldCheck(cycleToken);
        }
      }, delayMs);
    }

    async function handleHoldExpired(config, cycleToken, reason) {
      if (cycleToken !== activeCycleToken) return;
      const norm = normalizeConfig(config);
      const meta = runtimeState.lockedMeta || {};
      const seatSummary = meta.seatSummary || "Selected";
      runtimeState.holdDeadlineAt = null;
      runtimeState.lockedMeta = null;

      if (norm.autoRebookOnExpire) {
        const cooldownSec = holdHygiene.computeRebookCooldownSeconds();
        const cooldownMs = Math.round(cooldownSec * 1000);
        await syncState({
          status: "COOLING_DOWN",
          statusText: `Hold expired — cooling down ${Math.round(cooldownSec)}s before auto-rebook`,
          nextPollAt: nowFn() + cooldownMs,
          holdDeadlineAt: null
        });
        showDesktopNotification("HOLD EXPIRED — Re-booking...", `${seatSummary} — resuming watcher after cooldown`);

        clearPollTimer();
        pollTimerId = setTimeoutFn(() => {
          pollTimerId = null;
          scheduledPollCadence = null;
          if (cycleToken === activeCycleToken) {
            runtimeState.lastSoftEligible = false;
            runtimeState.lastWasSoftRefresh = false;
            runPollCycle(cycleToken);
          }
        }, cooldownMs);

        fireAlertTask(appendLog(`Hold expired or payment failed — cooling down before auto-rebook (${reason})`, "warn"));
        fireAlertTask(
          dispatchAllAlertsAndLog(
            norm,
            {
              alertType: "HOLD_EXPIRED",
              title: "HOLD EXPIRED — Re-booking...",
              priority: "urgent",
              tags: "warning,rotating_light,ticket",
              clickUrl: norm.directMovieUrl || meta.checkoutUrl || "",
              body: [
                `Movie: ${meta.movie || ""}`,
                `Theatre: ${meta.theatre || ""}`,
                `Showtime: ${meta.dateLabel || ""} ${meta.showtime || ""}`.trim(),
                `Seats: ${seatSummary}`,
                `Reason: ${reason}`,
                "Cooling down briefly, then resuming watcher to re-book automatically."
              ].filter(Boolean).join("\n")
            },
            "Sent HOLD EXPIRED — Re-booking alert to ntfy.sh.",
            "warn",
            "Failed to send hold expiry ntfy alert"
          )
        );
        fireAlertTask(appendLog(`Auto-rebook cooldown: waiting ${cooldownSec.toFixed(1)}s before resuming polling.`, "info"));
        return;
      }

      await syncState({
        status: "EXPIRED",
        statusText: "Hold expired or payment failed — stopped (auto-rebook disabled)",
        nextPollAt: null,
        holdDeadlineAt: null
      });
      await appendLog(`Hold expired or payment failed — stopped cleanly (${reason}).`, "warn");
      showDesktopNotification("Hold Expired", "Auto-rebook disabled — watcher stopped.");
    }

    async function runHoldCheck(cycleToken) {
      if (cycleToken !== activeCycleToken) return;
      const config = normalizeConfig(runtimeState.activeConfig || DEFAULT_CONFIG);
      const meta = runtimeState.lockedMeta || {};
      const tabId = runtimeState.tabId;

      if (tabId === null || tabId === undefined) {
        await handleHoldExpired(config, cycleToken, "Watcher tab reference lost");
        return;
      }

      let tab;
      try {
        tab = await browserApi.tabs.get(tabId);
      } catch (_) {
        await handleHoldExpired(config, cycleToken, "Checkout tab was closed");
        return;
      }
      if (cycleToken !== activeCycleToken) return;

      const currentUrl = (tab && tab.url) || "";
      let holdResult = null;

      if (holdHygiene.isDistrictOrLocalUrl(currentUrl)) {
        try {
          holdResult = await browserApi.tabs.sendMessage(tabId, {
            type: "CHECK_HOLD_STATE",
            holdDeadlineAtMs: runtimeState.holdDeadlineAt,
            initialCheckoutUrl: meta.initialCheckoutUrl || ""
          });
        } catch (_) {
          holdResult = holdHygiene.evaluateCheckoutHoldState({
            url: currentUrl,
            bodyText: "",
            nowMs: nowFn(),
            holdDeadlineAtMs: runtimeState.holdDeadlineAt,
            initialCheckoutUrl: meta.initialCheckoutUrl || ""
          });
        }
      } else {
        holdResult = holdHygiene.evaluateCheckoutHoldState({
          url: currentUrl,
          bodyText: "",
          nowMs: nowFn(),
          holdDeadlineAtMs: runtimeState.holdDeadlineAt,
          initialCheckoutUrl: meta.initialCheckoutUrl || ""
        });
      }

      if (cycleToken !== activeCycleToken) return;

      if (holdResult && holdResult.state === "CAPTCHA") {
        clearPollTimer();
        runtimeState.holdDeadlineAt = null;
        await Promise.all([
          syncState({
            status: "CAPTCHA_PAUSED",
            statusText: `CAPTCHA detected: ${holdResult.reason}`,
            nextPollAt: null,
            holdDeadlineAt: null
          }),
          focusTab(tabId)
        ]);
        showDesktopNotification("CAPTCHA Detected", `${holdResult.reason} — solve in Firefox`);
        fireAlertTask(appendLog(`CAPTCHA / Verification pause during hold: ${holdResult.reason}.`, "warn"));
        fireAlertTask(
          dispatchAllAlertsAndLog(
            config,
            {
              alertType: "CAPTCHA",
              title: "CAPTCHA / Verification needed (Extension)",
              priority: "urgent",
              tags: "warning,shield,lock",
              clickUrl: holdResult.url || currentUrl,
              body: `CAPTCHA detected while holding seat(s): ${holdResult.reason}. Solve manually in Firefox.`
            },
            "Sent urgent CAPTCHA alert to ntfy.sh.",
            "warn",
            "Failed to send CAPTCHA ntfy alert"
          )
        );
        return;
      }

      if (holdResult && holdResult.state === "BOOKED") {
        clearPollTimer();
        const seatSummary = meta.seatSummary || "Selected";
        runtimeState.holdDeadlineAt = null;
        runtimeState.lockedMeta = null;
        await syncState({
          status: "BOOKED",
          statusText: `BOOKED: ${seatSummary} @ ${meta.showtime || ""}`,
          nextPollAt: null,
          holdDeadlineAt: null
        });
        showDesktopNotification("BOOKING CONFIRMED!", `${seatSummary} — ${meta.theatre || ""}`);
        fireAlertTask(
          appendLog(
            `BOOKING CONFIRMED! ${meta.movie || ""} | ${meta.theatre || ""} | ${meta.showtime || ""} | Seats: ${seatSummary}`,
            "success"
          )
        );
        fireAlertTask(
          dispatchAllAlertsAndLog(
            config,
            {
              alertType: "BOOKING_CONFIRMED",
              title: `BOOKING CONFIRMED: ${meta.movie || "Ticket"} (${seatSummary})`,
              priority: "high",
              tags: "white_check_mark,ticket,cinema",
              clickUrl: holdResult.url || currentUrl,
              body: [
                `Movie: ${meta.movie || ""}` + (meta.format ? ` (${meta.format})` : ""),
                `Theatre: ${meta.theatre || ""}`,
                `Date/Showtime: ${meta.dateLabel || ""} ${meta.showtime || ""}`.trim(),
                `Seats: ${seatSummary}` + (meta.tierLabel ? ` [${meta.tierLabel}]` : ""),
                "Payment confirmed on District.in — watcher stopped."
              ].filter(Boolean).join("\n")
            },
            "Sent BOOKING CONFIRMED notification to ntfy.sh!",
            "success",
            "Booking confirmed, but ntfy push failed"
          )
        );
        return;
      }

      if (holdResult && holdResult.state === "EXPIRED") {
        await handleHoldExpired(config, cycleToken, holdResult.reason || "Hold expired");
        return;
      }

      const remSec = runtimeState.holdDeadlineAt
        ? Math.max(0, Math.ceil((runtimeState.holdDeadlineAt - nowFn()) / 1000))
        : 0;
      const seatSummary = meta.seatSummary || "Selected";
      const extNote = holdResult && holdResult.state === "EXTERNAL_PAYMENT" ? " (payment gateway)" : "";
      await syncState({
        status: "HOLD_MONITORING",
        statusText: `HOLDING: ${seatSummary} — ${holdHygiene.formatDurationMMSS(remSec)} left${extNote}`,
        nextPollAt: null
      });
      scheduleHoldCheck(config, cycleToken);
    }

    async function enterHoldMonitoring(res, config, tabId, cycleToken) {
      clearPollTimer();
      runtimeState.pendingShowMeta = null;
      pendingPreClickUrl = "";
      runtimeState.consecutiveErrors = 0;
      runtimeState.lastSoftEligible = false;
      runtimeState.lastWasSoftRefresh = false;

      const norm = normalizeConfig(config);
      const deadlineInfo = holdHygiene.computeHoldDeadlineSeconds(res.detectedHoldSeconds, norm.seatHoldMinutes);
      const holdDeadlineAt = nowFn() + deadlineInfo.totalSeconds * 1000;
      const seatSummary = res.seatLabel || (Array.isArray(res.seats) ? res.seats.join(", ") : "Selected");
      const approxHoldMins = Math.max(1, Math.round(deadlineInfo.totalSeconds / 60));

      runtimeState.holdDeadlineAt = holdDeadlineAt;
      runtimeState.lockedMeta = {
        movie: res.movie || "",
        theatre: res.theatre || "",
        dateLabel: res.dateLabel || "",
        showtime: res.showtime || "",
        format: res.format || norm.showFormat,
        seatSummary,
        tierLabel: res.tierLabel || "STANDARD",
        checkoutUrl: res.checkoutUrl || "",
        initialCheckoutUrl: res.checkoutUrl || ""
      };

      const timerSourceMsg = deadlineInfo.usedFallback
        ? `Hold timer fallback: ${norm.seatHoldMinutes}m + 15s buffer (${deadlineInfo.totalSeconds}s)`
        : `Live hold timer detected: ${holdHygiene.formatDurationMMSS(deadlineInfo.detectedSeconds)} + 15s buffer (${deadlineInfo.totalSeconds}s)`;

      await Promise.all([
        syncState({
          status: "HOLD_MONITORING",
          statusText: `LOCKED (${seatSummary}) @ ${res.showtime || ""} — ${holdHygiene.formatDurationMMSS(deadlineInfo.totalSeconds)} left`,
          nextPollAt: null,
          holdDeadlineAt
        }),
        focusTab(tabId)
      ]);
      showDesktopNotification("SEAT LOCKED AT CHECKOUT!", `${seatSummary} — ${res.theatre || ""} (${res.showtime || ""})`);
      scheduleHoldCheck(norm, cycleToken);

      fireAlertTask(
        appendLog(
          `SEAT LOCKED AT CHECKOUT! ${res.movie || ""} | ${res.theatre || ""} | ${res.showtime || ""} | Seats: ${seatSummary} [${res.tierLabel || "STANDARD"}] | ${timerSourceMsg}`,
          "success"
        )
      );
      fireAlertTask(playLaptopChime(norm, { tabId }));
      fireAlertTask(
        dispatchAllAlertsAndLog(
          norm,
          {
            alertType: "SEAT_LOCKED",
            title: `SEAT LOCKED: ${res.movie || "Ticket"} (${seatSummary})`,
            priority: "urgent",
            tags: "rotating_light,ticket,cinema",
            clickUrl: res.checkoutUrl || "",
            body: [
              `Movie: ${res.movie || ""}` + (res.format ? ` (${res.format})` : ""),
              `Theatre: ${res.theatre || ""}`,
              `Date/Showtime: ${res.dateLabel || ""} ${res.showtime || ""}`.trim(),
              `Seats: ${seatSummary}` + (res.tierLabel ? ` [${res.tierLabel}]` : ""),
              `HOLD TIMER: Complete payment within ~${approxHoldMins} min (${holdHygiene.formatDurationMMSS(deadlineInfo.totalSeconds)}) before hold expires!`,
              res.checkoutUrl ? `Checkout URL: ${res.checkoutUrl}` : ""
            ].filter(Boolean).join("\n")
          },
          "Urgent SEAT LOCKED alert sent to ntfy.sh!",
          "success",
          "Seat locked, but ntfy push failed"
        )
      );
    }

    function normalizeFallbackCandidates(rawList, excludeUrl = "", maxItems = MAX_FALLBACK_SHOWTIME_CANDIDATES - 1) {
      if (!Array.isArray(rawList) || maxItems <= 0) return [];
      const seen = new Set();
      if (excludeUrl) seen.add(String(excludeUrl).trim());
      const out = [];
      for (const entry of rawList) {
        if (out.length >= maxItems) break;
        const candidateUrl = typeof entry === "string"
          ? entry.trim()
          : (entry && typeof entry.url === "string" ? entry.url.trim() : "");
        if (!candidateUrl || seen.has(candidateUrl)) continue;
        if (!isDistrictUrl(candidateUrl)) {
          appendLog(`Blocked fallback seat-map navigation to untrusted URL: ${candidateUrl}`, "warn");
          continue;
        }
        seen.add(candidateUrl);
        out.push({
          url: candidateUrl,
          showMeta: (entry && typeof entry === "object" && entry.showMeta && typeof entry.showMeta === "object")
            ? entry.showMeta
            : {}
        });
      }
      return out;
    }

    async function handleContentResult(res, config, tabId, cycleToken, citySlug, depth = 0) {
      if (cycleToken !== activeCycleToken) return { done: true };
      if (!res || !res.status) {
        return { done: false, note: "No response from page" };
      }

      if (res.patternData) {
        try {
          await recordPatternObservation(res.patternData, config);
        } catch (err) {
          console.warn("[DistrictWatcher] Failed to record pattern observation:", err);
        }
      }

      if (res.status === "NAVIGATE" && res.url && depth < 4) {
        if (!isDistrictUrl(res.url)) {
          await appendLog(`Blocked navigation to untrusted URL: ${res.url}`, "warn");
          return { done: false, note: "Blocked untrusted navigation URL" };
        }
        await appendLog(`${res.detail || "Navigating"} -> ${res.url}`, "info");
        const loaded = await navigateTabAndWait(tabId, res.url, 25000);
        if (!loaded || cycleToken !== activeCycleToken) return { done: true };
        const nextRes = await sendTabMessageWithRetry(
          tabId,
          { type: "RUN_POLL_STEP", config, citySlug },
          8,
          () => cycleToken !== activeCycleToken || Boolean(runtimeState.pendingShowMeta)
        );
        return handleContentResult(nextRes, config, tabId, cycleToken, citySlug, depth + 1);
      }

      if (res.status === "SEAT_MAP_NAVIGATING") {
        runtimeState.pendingShowMeta = res.showMeta || {};
        const ownFallbacks = normalizeFallbackCandidates(res.fallbackCandidates, res.url || "");
        await syncState({
          status: "CHECKING",
          statusText: "Showtime clicked — loading seat map..."
        });
        let loaded = false;
        if (res.url) {
          if (!isDistrictUrl(res.url)) {
            runtimeState.pendingShowMeta = null;
            pendingPreClickUrl = "";
            await appendLog(`Blocked seat-map navigation to untrusted URL: ${res.url}`, "warn");
            return { done: false, note: "Blocked untrusted seat-map URL" };
          }
          loaded = await navigateTabAndWait(tabId, res.url, 20000);
        } else {
          loaded = await waitForTabComplete(tabId, 20000, {
            oldUrl: pendingPreClickUrl || lastLoadedTabUrl || null,
            requireTransition: true
          });
        }
        if (!loaded || cycleToken !== activeCycleToken) return { done: true };
        const seatRes = await sendTabMessageWithRetry(
          tabId,
          {
            type: "RUN_SEAT_STEP",
            config,
            showMeta: runtimeState.pendingShowMeta
          },
          8,
          () => cycleToken !== activeCycleToken
        );
        runtimeState.pendingShowMeta = null;
        pendingPreClickUrl = "";
        if (seatRes && seatRes.status === "NO_ACCEPTABLE_SEATS" && ownFallbacks.length > 0 && depth < 6) {
          const [nextFallback, ...restFallbacks] = ownFallbacks;
          await appendLog(
            `No acceptable seats for ${(res.showMeta && res.showMeta.showtime) || res.url} — trying fallback showtime ${(nextFallback.showMeta && nextFallback.showMeta.showtime) || nextFallback.url}...`,
            "info"
          );
          return handleContentResult(
            {
              status: "SEAT_MAP_NAVIGATING",
              url: nextFallback.url,
              showMeta: nextFallback.showMeta,
              fallbackCandidates: restFallbacks
            },
            config,
            tabId,
            cycleToken,
            citySlug,
            depth + 1
          );
        }
        return handleContentResult(seatRes, config, tabId, cycleToken, citySlug, depth + 1);
      }

      if (res.status === "CAPTCHA") {
        clearPollTimer();
        runtimeState.pendingShowMeta = null;
        pendingPreClickUrl = "";
        runtimeState.consecutiveErrors = 0;
        runtimeState.lastSoftEligible = false;
        runtimeState.lastWasSoftRefresh = false;
        await Promise.all([
          syncState({
            status: "CAPTCHA_PAUSED",
            statusText: `CAPTCHA detected: ${res.reason}`,
            nextPollAt: null,
            holdDeadlineAt: null
          }),
          focusTab(tabId)
        ]);
        showDesktopNotification("CAPTCHA Detected", `${res.reason} — solve in Firefox`);
        fireAlertTask(appendLog(`CAPTCHA / Verification pause: ${res.reason}. Solve manually in Firefox then click Start Watcher.`, "warn"));
        fireAlertTask(
          dispatchAllAlertsAndLog(
            config,
            {
              alertType: "CAPTCHA",
              title: "CAPTCHA / Verification needed (Extension)",
              priority: "urgent",
              tags: "warning,shield,lock",
              clickUrl: res.url || "",
              body: [
                "Manual verification required: CAPTCHA / anti-bot challenge detected.",
                `Details: ${res.reason}`,
                res.url ? `Page: ${res.url}` : "",
                "Solve the challenge directly in Firefox, then resume the watcher."
              ].filter(Boolean).join("\n")
            },
            "Sent urgent CAPTCHA alert to ntfy.sh.",
            "warn",
            "Failed to send CAPTCHA ntfy alert"
          )
        );
        return { done: true };
      }

      if (res.status === "LOGIN_REQUIRED") {
        clearPollTimer();
        runtimeState.pendingShowMeta = null;
        pendingPreClickUrl = "";
        runtimeState.consecutiveErrors = 0;
        runtimeState.lastSoftEligible = false;
        runtimeState.lastWasSoftRefresh = false;
        await Promise.all([
          syncState({
            status: "LOGIN_REQUIRED",
            statusText: "District requested OTP login at Proceed — sign in and restart",
            nextPollAt: null,
            holdDeadlineAt: null
          }),
          focusTab(tabId)
        ]);
        showDesktopNotification("District Login Required", "Sign in via OTP in the open Firefox tab.");
        fireAlertTask(appendLog("District requested login at checkout. Log in on district.in in Firefox and restart watcher.", "warn"));
        fireAlertTask(
          dispatchAllAlertsAndLog(
            config,
            {
              alertType: "LOGIN_REQUIRED",
              title: "LOGIN REQUIRED on District.in",
              priority: "urgent",
              tags: "warning,lock",
              clickUrl: res.url || "",
              body: `District prompted for OTP login when locking seat(s): ${res.seatLabel || ""}. Log in on Firefox now!`
            },
            "Sent urgent LOGIN REQUIRED alert to ntfy.sh.",
            "warn",
            "Failed to send LOGIN REQUIRED ntfy alert"
          )
        );
        return { done: true };
      }

      if (res.status === "SEAT_LOCKED") {
        await enterHoldMonitoring(res, config, tabId, cycleToken);
        return { done: true };
      }

      if (res.status === "TRANSIENT_ERROR") {
        runtimeState.pendingShowMeta = null;
        pendingPreClickUrl = "";
        return {
          done: false,
          isTransientError: true,
          usedSoftRefresh: false,
          note: res.reason || "Transient page error"
        };
      }

      if (res.status === "NO_ACCEPTABLE_SEATS") {
        const inlineFallbacks = normalizeFallbackCandidates(res.fallbackCandidates, "");
        if (inlineFallbacks.length > 0 && depth < 6) {
          const [nextFallback, ...restFallbacks] = inlineFallbacks;
          await appendLog(
            `No acceptable seats (${res.detail || "unavailable"}) — trying fallback showtime ${(nextFallback.showMeta && nextFallback.showMeta.showtime) || nextFallback.url}...`,
            "info"
          );
          return handleContentResult(
            {
              status: "SEAT_MAP_NAVIGATING",
              url: nextFallback.url,
              showMeta: nextFallback.showMeta,
              fallbackCandidates: restFallbacks
            },
            config,
            tabId,
            cycleToken,
            citySlug,
            depth + 1
          );
        }
        runtimeState.pendingShowMeta = null;
        pendingPreClickUrl = "";
        return {
          done: false,
          usedSoftRefresh: Boolean(res.usedSoftRefresh),
          note: res.detail || "Show open, no acceptable adjacent seats"
        };
      }

      runtimeState.pendingShowMeta = null;
      pendingPreClickUrl = "";
      return {
        done: false,
        usedSoftRefresh: Boolean(res.usedSoftRefresh),
        note: res.detail || "Show not open yet"
      };
    }

    async function pollSingleTarget(config, target, cycleToken, { softRefresh = false } = {}) {
      if (cycleToken !== activeCycleToken) return { done: true };
      runtimeState.pendingShowMeta = null;
      pendingPreClickUrl = "";
      const { citySlug, url } = target;

      let didSoftRefresh = false;
      let tabId = null;

      if (softRefresh && runtimeState.tabId !== null) {
        try {
          const existing = await browserApi.tabs.get(runtimeState.tabId);
          if (existing && existing.id !== undefined && isMovieDetailUrl(existing.url)) {
            tabId = existing.id;
            didSoftRefresh = true;
            await syncState({
              status: "CHECKING",
              statusText: `Soft-checking District (${citySlug} date-tab re-click)...`,
              nextPollAt: null
            });
            const softRes = await sendTabMessageWithRetry(
              tabId,
              { type: "RUN_POLL_STEP", config, citySlug, softRefresh: true },
              4,
              () => cycleToken !== activeCycleToken || Boolean(runtimeState.pendingShowMeta)
            );
            if (softRes && softRes.status !== "SOFT_REFRESH_UNAVAILABLE") {
              return await handleContentResult(softRes, config, tabId, cycleToken, citySlug, 0);
            }
            didSoftRefresh = false;
          }
        } catch (_) {
          didSoftRefresh = false;
        }
      }

      await syncState({
        status: "CHECKING",
        statusText: `Checking District (${citySlug}${url.includes("-MV") ? " movie page" : " index"})...`,
        nextPollAt: null
      });

      const nav = await ensureWatcherTab(url, 25000);
      tabId = nav.tabId;
      if (cycleToken !== activeCycleToken) {
        if (nav.cancelWait) nav.cancelWait();
        return { done: true };
      }
      const loaded = await nav.loadPromise;
      if (!loaded || cycleToken !== activeCycleToken) return { done: true };
      lastLoadedTabUrl = url;

      try {
        const res = await sendTabMessageWithRetry(
          tabId,
          { type: "RUN_POLL_STEP", config, citySlug, softRefresh: didSoftRefresh },
          8,
          () => cycleToken !== activeCycleToken || Boolean(runtimeState.pendingShowMeta)
        );
        return await handleContentResult(res, config, tabId, cycleToken, citySlug, 0);
      } catch (stepErr) {
        if (cycleToken !== activeCycleToken) return { done: true };
        if (runtimeState.pendingShowMeta) {
          await appendLog("Showtime navigation detected — continuing seat selection on new route...", "info");
          const oldUrl = pendingPreClickUrl || lastLoadedTabUrl || url;
          const navCompleted = await waitForTabComplete(tabId, 20000, {
            oldUrl,
            requireTransition: true
          });
          if (!navCompleted || cycleToken !== activeCycleToken) return { done: true };
          const seatRes = await sendTabMessageWithRetry(
            tabId,
            {
              type: "RUN_SEAT_STEP",
              config,
              showMeta: runtimeState.pendingShowMeta
            },
            8,
            () => cycleToken !== activeCycleToken
          );
          runtimeState.pendingShowMeta = null;
          pendingPreClickUrl = "";
          return await handleContentResult(seatRes, config, tabId, cycleToken, citySlug, 1);
        }
        throw stepErr;
      }
    }

    async function runPollCycle(cycleToken) {
      if (cycleToken !== activeCycleToken) return;
      const config = normalizeConfig(runtimeState.activeConfig || DEFAULT_CONFIG);
      runtimeState.pollCount += 1;
      const targets = resolveInitialTargets(config);

      const useSoftThisCycle =
        targets.length === 1 &&
        runtimeState.lastSoftEligible &&
        !runtimeState.lastWasSoftRefresh &&
        runtimeState.consecutiveErrors === 0;

      try {
        let lastNote = "Show not open yet";
        let anyTransientError = false;
        let usedSoftThisCycle = false;

        for (const target of targets) {
          const outcome = await pollSingleTarget(config, target, cycleToken, {
            softRefresh: useSoftThisCycle
          });
          if (outcome.done || cycleToken !== activeCycleToken) {
            return;
          }
          if (outcome.isTransientError) {
            anyTransientError = true;
          }
          if (outcome.usedSoftRefresh) {
            usedSoftThisCycle = true;
          }
          lastNote = targets.length > 1 ? `[${target.citySlug}] ${outcome.note}` : outcome.note;
        }

        if (anyTransientError) {
          runtimeState.consecutiveErrors += 1;
          runtimeState.lastSoftEligible = false;
          runtimeState.lastWasSoftRefresh = false;
          const latestCfg = normalizeConfig(runtimeState.activeConfig || config);
          scheduleNextPoll(latestCfg, cycleToken, lastNote, { backoffLevel: runtimeState.consecutiveErrors });
          return;
        }

        runtimeState.consecutiveErrors = 0;
        let tabStillOnMoviePage = false;
        if (targets.length === 1 && runtimeState.tabId !== null) {
          try {
            const tab = await browserApi.tabs.get(runtimeState.tabId);
            tabStillOnMoviePage = Boolean(tab && isMovieDetailUrl(tab.url));
          } catch (_) {
            tabStillOnMoviePage = false;
          }
        }
        runtimeState.lastSoftEligible = tabStillOnMoviePage;
        runtimeState.lastWasSoftRefresh = usedSoftThisCycle;
        const latestCfg = normalizeConfig(runtimeState.activeConfig || config);
        scheduleNextPoll(latestCfg, cycleToken, lastNote);
      } catch (err) {
        if (cycleToken !== activeCycleToken) return;
        runtimeState.pendingShowMeta = null;
        pendingPreClickUrl = "";
        runtimeState.consecutiveErrors += 1;
        runtimeState.lastSoftEligible = false;
        runtimeState.lastWasSoftRefresh = false;
        const msg = err && err.message ? err.message : String(err);
        await appendLog(`Poll #${runtimeState.pollCount} error: ${msg}`, "error");
        const latestCfg = normalizeConfig(runtimeState.activeConfig || config);
        scheduleNextPoll(latestCfg, cycleToken, `Recovering from error (${msg})`, {
          backoffLevel: runtimeState.consecutiveErrors
        });
      }
    }

    async function startWatcher(rawConfig, startReason = null) {
      clearPollTimer();
      cancelActiveLoadWait();
      activeCycleToken += 1;
      const cycleToken = activeCycleToken;
      const cfg = normalizeConfig(rawConfig || runtimeState.activeConfig || DEFAULT_CONFIG);
      if (!isStrictHttpsUrl(cfg.ntfyServer)) {
        await syncState({
          status: "IDLE",
          statusText: "Invalid ntfyServer: must use https://",
          nextPollAt: null,
          holdDeadlineAt: null
        });
        await appendLog("Refused to start watcher: ntfyServer must use https://.", "error");
        return { ok: false, error: "ntfyServer must use https://" };
      }
      if (cfg.directMovieUrl && !isDistrictUrl(cfg.directMovieUrl)) {
        await syncState({
          status: "IDLE",
          statusText: "Invalid directMovieUrl: must be on https://www.district.in/",
          nextPollAt: null,
          holdDeadlineAt: null
        });
        await appendLog("Refused to start watcher: directMovieUrl must be on https://www.district.in/.", "error");
        return { ok: false, error: "directMovieUrl must be on https://www.district.in/" };
      }
      cfg.topicLocked = true;
      runtimeState.activeConfig = cfg;
      runtimeState.pollCount = 0;
      runtimeState.pendingShowMeta = null;
      pendingPreClickUrl = "";
      runtimeState.holdDeadlineAt = null;
      runtimeState.lockedMeta = null;
      runtimeState.consecutiveErrors = 0;
      runtimeState.lastSoftEligible = false;
      runtimeState.lastWasSoftRefresh = false;
      runtimeState.pausedFromHold = false;

      if (browserApi && browserApi.storage && browserApi.storage.local) {
        await browserApi.storage.local.set({ watcherConfig: cfg });
      }
      ensureRemoteListener(cfg);
      fireAlertTask(syncCredentialsToNativeHost(cfg));
      const modeDesc = cfg.patternWatchEnabled ? "Pattern Watch 5-7m" : `Jitter ${cfg.jitterMinSeconds}-${cfg.jitterMaxSeconds}s`;
      const prefRowsDesc = Array.isArray(cfg.preferredRows) && cfg.preferredRows.length > 0
        ? cfg.preferredRows.join(",")
        : "auto";
      await appendLog(
        startReason ||
          `Watcher started: "${cfg.movieNames}" | ${cfg.region} | Date ${cfg.targetDate} ${cfg.targetMonthHint || ""} | ${cfg.preferredTime} (±${cfg.timeWindowMinutes}m) | ${cfg.showFormat} | ${cfg.seatCount} seat(s) | Rows ${prefRowsDesc} | Hold ${cfg.seatHoldMinutes}m | ${modeDesc}`,
        "success"
      );
      runPollCycle(cycleToken);
      return { ok: true, config: cfg };
    }

    async function stopWatcher(statusText = "Stopped by user", logMessage = "Watcher stopped by user.") {
      clearPollTimer();
      cancelActiveLoadWait();
      activeCycleToken += 1;
      runtimeState.pendingShowMeta = null;
      pendingPreClickUrl = "";
      runtimeState.holdDeadlineAt = null;
      runtimeState.lockedMeta = null;
      runtimeState.consecutiveErrors = 0;
      runtimeState.lastSoftEligible = false;
      runtimeState.lastWasSoftRefresh = false;
      runtimeState.pausedFromHold = false;
      await syncState({
        status: "IDLE",
        statusText,
        nextPollAt: null,
        holdDeadlineAt: null
      });
      await appendLog(logMessage, "warn");
      return { ok: true };
    }

    async function postRemoteStatus(cfg) {
      let latestSnapshot = null;
      let velocity = null;
      let prediction = null;

      if (browserApi && browserApi.storage && browserApi.storage.local) {
        const stored = await browserApi.storage.local.get(["patternInsights", "patternHistory", "patternEvents"]);
        if (stored.patternInsights && stored.patternInsights.latestSnapshot) {
          latestSnapshot = stored.patternInsights.latestSnapshot;
          velocity = stored.patternInsights.velocity || null;
          prediction = stored.patternInsights.prediction || null;
        } else {
          const hist = Array.isArray(stored.patternHistory) ? stored.patternHistory : [];
          const evs = Array.isArray(stored.patternEvents) ? stored.patternEvents : [];
          latestSnapshot = hist.length > 0 ? hist[hist.length - 1] : null;
          velocity = patternTracker.analyzeVelocity(hist);
          prediction = patternTracker.predictDropWindow(evs, cfg);
        }
      }

      const body = holdHygiene.formatRemoteStatusSummary({
        state: runtimeState,
        latestSnapshot,
        velocity,
        prediction,
        nowMs: nowFn()
      });

      await sendNtfy(cfg, {
        alertType: "REMOTE_STATUS",
        title: `Bot Status: ${runtimeState.status}`,
        priority: "default",
        tags: "remote-status,information_source",
        body
      });
      await appendLog(`Remote STATUS reply sent to ${cfg.ntfyTopic}.`, "info");
      return body;
    }

    async function handleRemoteSseMessage(rawData) {
      let cfg = runtimeState.activeConfig;
      if (!cfg && browserApi && browserApi.storage && browserApi.storage.local) {
        const stored = await browserApi.storage.local.get("watcherConfig");
        cfg = stored.watcherConfig || DEFAULT_CONFIG;
      }
      const norm = normalizeConfig(cfg || DEFAULT_CONFIG);

      const activeKey = norm.authKey || norm.remotePin;
      if (!norm.remoteControlEnabled || !activeKey) {
        return { ok: false, ignored: true, reason: "Remote control disabled" };
      }

      const cmdTopic = holdHygiene.getCommandTopic(norm.ntfyTopic);
      const parsed = await holdHygiene.parseAndValidateRemoteCommand(rawData, activeKey, {
        replayCache: remoteReplayCache,
        nowMs: nowFn(),
        strictV2Only: norm.strictV2Only,
        expectedTopic: cmdTopic || null,
        expectedChannel: "remote-cmd",
        requireContextBinding: Boolean(norm.strictV2Only)
      });
      if (!parsed.valid) {
        if (parsed.ignore) {
          return { ok: false, ignored: true, reason: parsed.reason };
        }
        await appendLog(`Rejected remote command (${parsed.reason}).`, "warn");
        await syncRemoteState({ lastError: redactSecretsSafe(parsed.reason) });
        return { ok: false, reason: parsed.reason };
      }

      if (parsed.nonce && remoteReplayCache && browserApi && browserApi.storage && browserApi.storage.local) {
        await browserApi.storage.local.set({ seenNonces: remoteReplayCache.snapshot() });
      }

      if (parsed.id) {
        lastRemoteEventId = parsed.id;
        if (seenRemoteIds.has(parsed.id)) {
          return { ok: false, duplicate: true };
        }
        seenRemoteIds.add(parsed.id);
        if (seenRemoteIds.size > 100) {
          const first = seenRemoteIds.values().next().value;
          seenRemoteIds.delete(first);
        }
      }

      await syncRemoteState({
        lastCommandAt: new Date(nowFn()).toISOString(),
        lastCommand: parsed.cmd,
        lastError: null
      });

      if (parsed.cmd === "STOP") {
        await stopWatcher("Stopped remotely via Android", "Remote STOP received: watcher & hold monitor stopped cleanly.");
        showDesktopNotification("Remote STOP", "Watcher stopped via remote command.");
        return { ok: true, cmd: "STOP" };
      }

      if (parsed.cmd === "PAUSE") {
        const activeStatuses = ["WATCHING", "CHECKING", "COOLING_DOWN", "HOLD_MONITORING"];
        if (activeStatuses.includes(runtimeState.status)) {
          runtimeState.pausedFromHold = runtimeState.status === "HOLD_MONITORING";
          clearPollTimer();
          cancelActiveLoadWait();
          activeCycleToken += 1;
          await syncState({
            status: "PAUSED",
            statusText: "Paused remotely (remote listener active)",
            nextPollAt: null
          });
          await appendLog("Remote PAUSE received: polling paused; remote listener stays active.", "warn");
          showDesktopNotification("Remote PAUSE", "Polling paused; remote listener active.");
          return { ok: true, cmd: "PAUSE" };
        }
        await appendLog(`Remote PAUSE received while ${runtimeState.status}.`, "info");
        return { ok: true, cmd: "PAUSE", noop: true };
      }

      if (parsed.cmd === "RESUME") {
        if (runtimeState.status === "PAUSED") {
          norm.topicLocked = true;
          runtimeState.activeConfig = norm;
          if (browserApi && browserApi.storage && browserApi.storage.local) {
            await browserApi.storage.local.set({ watcherConfig: norm });
          }
          clearPollTimer();
          activeCycleToken += 1;
          const cycleToken = activeCycleToken;
          if (runtimeState.pausedFromHold && runtimeState.holdDeadlineAt && runtimeState.tabId !== null) {
            runtimeState.pausedFromHold = false;
            await syncState({
              status: "HOLD_MONITORING",
              statusText: "Resumed hold monitoring remotely"
            });
            await appendLog("Remote RESUME received: resuming hold monitoring.", "success");
            runHoldCheck(cycleToken);
          } else {
            runtimeState.pausedFromHold = false;
            runtimeState.consecutiveErrors = 0;
            runtimeState.lastSoftEligible = false;
            runtimeState.lastWasSoftRefresh = false;
            await syncState({
              status: "WATCHING",
              statusText: "Resumed remotely — checking District..."
            });
            await appendLog("Remote RESUME received: resuming watcher polling.", "success");
            runPollCycle(cycleToken);
          }
          showDesktopNotification("Remote RESUME", "Watcher resumed via remote command.");
          return { ok: true, cmd: "RESUME" };
        }
        if (["IDLE", "EXPIRED"].includes(runtimeState.status)) {
          await startWatcher(norm, "Remote RESUME received: starting watcher polling.");
          showDesktopNotification("Remote RESUME", "Watcher started via remote command.");
          return { ok: true, cmd: "RESUME" };
        }
        await appendLog(`Remote RESUME ignored: watcher already ${runtimeState.status}.`, "info");
        return { ok: true, cmd: "RESUME", noop: true };
      }

      if (parsed.cmd === "STATUS") {
        try {
          const summary = await postRemoteStatus(norm);
          return { ok: true, cmd: "STATUS", summary };
        } catch (err) {
          const msg = redactSecretsSafe(err && err.message ? err.message : String(err));
          await appendLog(`Remote STATUS reply failed: ${msg}`, "error");
          await syncRemoteState({ lastError: msg });
          return { ok: false, cmd: "STATUS", error: msg };
        }
      }

      return { ok: false, reason: `Unhandled command ${parsed.cmd}` };
    }

    function createSseLineParser(onMessage) {
      let buffer = "";
      let dataLines = [];
      let dataChars = 0;
      let eventType = "";
      let pendingId = null;
      let lastWasCR = false;

      function resetEvent() {
        dataLines = [];
        dataChars = 0;
        eventType = "";
      }

      function processLine(line) {
        if (line === "") {
          if (dataLines.length > 0) {
            const payload = dataLines.join("\n");
            const effectiveType = eventType || "message";
            const evId = pendingId;
            resetEvent();
            if (effectiveType === "message") {
              onMessage({ data: payload, lastEventId: evId || "" });
            }
          } else {
            resetEvent();
          }
          return;
        }
        if (line.startsWith(":")) {
          return;
        }
        const colonIdx = line.indexOf(":");
        let field;
        let value;
        if (colonIdx === -1) {
          field = line;
          value = "";
        } else {
          field = line.slice(0, colonIdx);
          value = line.slice(colonIdx + 1);
          if (value.startsWith(" ")) {
            value = value.slice(1);
          }
        }
        if (field === "data") {
          dataChars += value.length;
          if (dataChars > MAX_SSE_BUFFER_CHARS) {
            throw new Error("SSE event exceeded maximum buffer size.");
          }
          dataLines.push(value);
        } else if (field === "event") {
          eventType = value;
        } else if (field === "id") {
          if (!value.includes("\0")) {
            pendingId = value;
          }
        }
      }

      return {
        push(chunk) {
          let text = String(chunk || "");
          if (!text) return;
          if (lastWasCR) {
            lastWasCR = false;
            if (text.startsWith("\n")) {
              text = text.slice(1);
            }
          }
          buffer += text;
          if (buffer.length > MAX_SSE_BUFFER_CHARS) {
            throw new Error("SSE line buffer exceeded maximum size.");
          }
          let start = 0;
          for (let i = 0; i < buffer.length; i++) {
            const ch = buffer.charCodeAt(i);
            if (ch === 10 || ch === 13) {
              const line = buffer.slice(start, i);
              processLine(line);
              if (ch === 13) {
                if (i + 1 < buffer.length) {
                  if (buffer.charCodeAt(i + 1) === 10) {
                    i += 1;
                  }
                } else {
                  lastWasCR = true;
                }
              }
              start = i + 1;
            }
          }
          buffer = start > 0 ? buffer.slice(start) : buffer;
        }
      };
    }

    function enqueueRemoteSseEvent(event, isStillCurrent) {
      if (!isStillCurrent()) return;
      if (event && typeof event.lastEventId === "string" && event.lastEventId.trim()) {
        lastRemoteEventId = event.lastEventId.trim();
      }
      const rawData = event && event.data;
      remoteCmdQueue = remoteCmdQueue
        .then(() => {
          if (!isStillCurrent() || isShutdown) return undefined;
          return handleRemoteSseMessage(rawData);
        })
        .catch((err) => {
          const msg = redactSecretsSafe(err && err.message ? err.message : String(err || "Remote command error"));
          console.warn("[DistrictWatcher] Remote SSE command error:", msg);
          return appendLog(`Remote SSE command error: ${msg}`, "error");
        });
    }

    function scheduleRemoteReconnect(norm, cmdTopic, errorMsg = null) {
      if (isShutdown) return;
      closeRemoteEventSource();
      const currentCfg = normalizeConfig(runtimeState.activeConfig || norm);
      const stillCmdTopic = holdHygiene.getCommandTopic(currentCfg.ntfyTopic);
      const currentKey = currentCfg.authKey || currentCfg.remotePin;
      if (!currentCfg.remoteControlEnabled || !currentKey || !stillCmdTopic) {
        syncRemoteState({ status: "OFF", commandTopic: stillCmdTopic || "" });
        return;
      }
      const delayMs = remoteBackoffMs;
      remoteBackoffMs = Math.min(holdHygiene.REMOTE_SSE_BACKOFF_MAX_MS, remoteBackoffMs * 2);
      const safeErr = errorMsg
        ? redactSecretsSafe(errorMsg)
        : `Disconnected — retrying in ${Math.round(delayMs / 1000)}s`;
      syncRemoteState({
        status: "RECONNECTING",
        commandTopic: stillCmdTopic,
        lastError: safeErr
      });
      clearRemoteReconnectTimer();
      remoteReconnectTimerId = setTimeoutFn(() => {
        remoteReconnectTimerId = null;
        if (isShutdown) return;
        const latestCfg = normalizeConfig(runtimeState.activeConfig || currentCfg);
        const latestTopic = holdHygiene.getCommandTopic(latestCfg.ntfyTopic);
        const latestKey = latestCfg.authKey || latestCfg.remotePin;
        if (latestCfg.remoteControlEnabled && latestKey && latestTopic) {
          connectRemoteSse(latestCfg, latestTopic);
        }
      }, delayMs);
    }

    function connectRemoteFetchSse(norm, cmdTopic, url, ntfyToken) {
      if (typeof fetchFn !== "function") {
        syncRemoteState({ status: "ERROR", commandTopic: cmdTopic, lastError: "fetch API unavailable" });
        return;
      }
      if (!isValidNtfyTokenSafe(ntfyToken)) {
        syncRemoteState({ status: "ERROR", commandTopic: cmdTopic, lastError: "Invalid ntfyToken format" });
        return;
      }
      if (typeof AbortController !== "function") {
        syncRemoteState({ status: "ERROR", commandTopic: cmdTopic, lastError: "AbortController unavailable" });
        return;
      }

      const abortController = new AbortController();
      remoteSseAbortController = abortController;
      const isStillCurrent = () => remoteSseAbortController === abortController && !isShutdown;

      function readWithIdleTimeout(streamReader) {
        return new Promise((resolve, reject) => {
          let settled = false;
          let timerId = null;

          function cleanup() {
            if (timerId !== null) {
              clearTimeoutFn(timerId);
              timerId = null;
            }
            if (abortController.signal && typeof abortController.signal.removeEventListener === "function") {
              abortController.signal.removeEventListener("abort", onAbort);
            }
          }

          function onAbort() {
            if (settled) return;
            settled = true;
            cleanup();
            const abortErr = new Error("SSE read aborted");
            abortErr.name = "AbortError";
            reject(abortErr);
          }

          timerId = setTimeoutFn(() => {
            if (settled) return;
            settled = true;
            cleanup();
            const timeoutErr = new Error(`SSE idle timeout after ${FETCH_SSE_IDLE_TIMEOUT_MS}ms`);
            timeoutErr.name = "SseIdleTimeoutError";
            reject(timeoutErr);
          }, FETCH_SSE_IDLE_TIMEOUT_MS);
          if (timerId && typeof timerId.unref === "function") {
            timerId.unref();
          }

          if (abortController.signal && abortController.signal.aborted) {
            onAbort();
            return;
          }
          if (abortController.signal && typeof abortController.signal.addEventListener === "function") {
            abortController.signal.addEventListener("abort", onAbort, { once: true });
          }

          let readPromise;
          try {
            readPromise = Promise.resolve(streamReader.read());
          } catch (syncErr) {
            if (!settled) {
              settled = true;
              cleanup();
              reject(syncErr);
            }
            return;
          }
          readPromise.then(
            (res) => {
              if (settled) return;
              settled = true;
              cleanup();
              resolve(res);
            },
            (err) => {
              if (settled) return;
              settled = true;
              cleanup();
              reject(err);
            }
          );
        });
      }

      (async () => {
        let reader = null;
        try {
          const resp = await fetchFn(url, {
            method: "GET",
            headers: {
              Accept: "text/event-stream",
              Authorization: `Bearer ${ntfyToken}`,
              "Cache-Control": "no-cache"
            },
            signal: abortController.signal
          });
          if (!isStillCurrent()) return;
          if (!resp || !resp.ok) {
            throw new Error(`SSE HTTP ${resp ? resp.status : "unknown"}`);
          }
          remoteBackoffMs = holdHygiene.REMOTE_SSE_BACKOFF_INITIAL_MS;
          syncRemoteState({
            status: "LISTENING",
            commandTopic: cmdTopic,
            lastError: null
          });

          const parser = createSseLineParser((ev) => enqueueRemoteSseEvent(ev, isStillCurrent));
          const decoder = new TextDecoder("utf-8");

          if (resp.body && typeof resp.body.getReader === "function") {
            reader = resp.body.getReader();
            while (isStillCurrent()) {
              const { value, done } = await readWithIdleTimeout(reader);
              if (!isStillCurrent()) break;
              if (done) {
                const tail = decoder.decode();
                if (tail) parser.push(tail);
                break;
              }
              if (value) {
                const textChunk = typeof value === "string" ? value : decoder.decode(value, { stream: true });
                parser.push(textChunk);
              }
            }
          } else if (typeof resp.text === "function") {
            const textBody = await resp.text();
            if (!isStillCurrent()) return;
            parser.push(textBody);
          } else {
            throw new Error("SSE response body stream unavailable");
          }

          if (isStillCurrent()) {
            scheduleRemoteReconnect(norm, cmdTopic);
          }
        } catch (err) {
          if (!isStillCurrent() || (err && err.name === "AbortError")) return;
          if (err && err.name === "SseIdleTimeoutError") {
            try { abortController.abort(); } catch (_) {}
          }
          const msg = redactSecretsSafe(err && err.message ? err.message : String(err || "SSE connection error"));
          scheduleRemoteReconnect(norm, cmdTopic, `${msg} — retrying in ${Math.round(remoteBackoffMs / 1000)}s`);
        } finally {
          if (reader) {
            try {
              if (!isStillCurrent()) {
                Promise.resolve(reader.cancel()).catch(() => {});
              }
              reader.releaseLock();
            } catch (_) {
              // Ignore release errors
            }
          }
        }
      })();
    }

    function connectRemoteSse(norm, cmdTopic) {
      if (isShutdown) return;
      closeRemoteEventSource();
      if (!isStrictHttpsUrl(norm.ntfyServer)) {
        syncRemoteState({
          status: "ERROR",
          commandTopic: cmdTopic,
          lastError: "ntfyServer must use https://"
        });
        return;
      }
      const sinceParam = encodeURIComponent(lastRemoteEventId || "30s");
      const url = `${norm.ntfyServer}/${encodeURIComponent(cmdTopic)}/sse?since=${sinceParam}`;
      const ntfyToken = String(norm.ntfyToken || "").trim();
      syncRemoteState({
        status: "CONNECTING",
        commandTopic: cmdTopic,
        lastError: null
      });

      if (ntfyToken) {
        connectRemoteFetchSse(norm, cmdTopic, url, ntfyToken);
        return;
      }

      try {
        const es = new EventSourceCtor(url);
        remoteEventSource = es;
        const isStillCurrent = () => remoteEventSource === es && !isShutdown;

        es.onopen = () => {
          if (!isStillCurrent()) return;
          remoteBackoffMs = holdHygiene.REMOTE_SSE_BACKOFF_INITIAL_MS;
          syncRemoteState({
            status: "LISTENING",
            commandTopic: cmdTopic,
            lastError: null
          });
        };

        es.onmessage = (event) => {
          enqueueRemoteSseEvent(event, isStillCurrent);
        };

        es.onerror = () => {
          if (!isStillCurrent()) return;
          scheduleRemoteReconnect(norm, cmdTopic);
        };
      } catch (err) {
        const msg = redactSecretsSafe(err && err.message ? err.message : String(err));
        syncRemoteState({
          status: "ERROR",
          commandTopic: cmdTopic,
          lastError: msg
        });
      }
    }

    function ensureRemoteListener(config, { debounceMs = 0 } = {}) {
      if (isShutdown) return;
      const norm = normalizeConfig(config || runtimeState.activeConfig || DEFAULT_CONFIG);
      const cmdTopic = holdHygiene.getCommandTopic(norm.ntfyTopic);
      const activeKey = norm.authKey || norm.remotePin;
      const ntfyToken = String(norm.ntfyToken || "").trim();
      const hasTransport = ntfyToken
        ? typeof fetchFn === "function"
        : typeof EventSourceCtor === "function";
      const canListen = Boolean(
        norm.remoteControlEnabled &&
        activeKey &&
        cmdTopic &&
        isStrictHttpsUrl(norm.ntfyServer) &&
        hasTransport
      );

      if (!canListen) {
        activeRemoteKey = "";
        activeRemoteTopic = "";
        lastRemoteEventId = "";
        closeRemoteEventSource();
        syncRemoteState({
          status: norm.remoteControlEnabled && activeKey && cmdTopic && !isStrictHttpsUrl(norm.ntfyServer) ? "ERROR" : "OFF",
          commandTopic: cmdTopic,
          lastError: norm.remoteControlEnabled && activeKey && cmdTopic && !isStrictHttpsUrl(norm.ntfyServer)
            ? "ntfyServer must use https://"
            : null
        });
        return;
      }

      const nextKey = `${norm.ntfyServer}|${cmdTopic}|${activeKey}|${ntfyToken}`;
      const isStreamActive = Boolean(
        remoteReconnectTimerId !== null ||
        (remoteEventSource && remoteEventSource.readyState !== 2) ||
        remoteSseAbortController !== null
      );
      if (activeRemoteKey === nextKey && isStreamActive) {
        clearRemoteDebounceTimer();
        return;
      }

      clearRemoteDebounceTimer();
      if (debounceMs > 0) {
        remoteDebounceTimerId = setTimeoutFn(() => {
          remoteDebounceTimerId = null;
          if (isShutdown) return;
          if (activeRemoteTopic !== cmdTopic) {
            lastRemoteEventId = "";
            activeRemoteTopic = cmdTopic;
          }
          activeRemoteKey = nextKey;
          remoteBackoffMs = holdHygiene.REMOTE_SSE_BACKOFF_INITIAL_MS;
          connectRemoteSse(norm, cmdTopic);
        }, debounceMs);
        return;
      }

      if (activeRemoteTopic !== cmdTopic) {
        lastRemoteEventId = "";
        activeRemoteTopic = cmdTopic;
      }
      activeRemoteKey = nextKey;
      remoteBackoffMs = holdHygiene.REMOTE_SSE_BACKOFF_INITIAL_MS;
      connectRemoteSse(norm, cmdTopic);
    }

    async function handleRuntimeMessage(message) {
      if (!message || !message.type) return undefined;

      if (message.type === "SHOWTIME_CLICKED") {
        runtimeState.pendingShowMeta = message.showMeta || {};
        pendingPreClickUrl = typeof message.preClickUrl === "string" ? message.preClickUrl : "";
        return { ok: true };
      }

      if (message.type === "START_WATCHER") {
        return startWatcher(message.config || {});
      }

      if (message.type === "STOP_WATCHER") {
        return stopWatcher("Stopped by user", "Watcher stopped by user.");
      }

      if (message.type === "CONFIG_UPDATED") {
        const rawCfg = message.config || DEFAULT_CONFIG;
        const prev = scheduledPollCadence || normalizeConfig(runtimeState.activeConfig || DEFAULT_CONFIG);
        const cfg = normalizeConfig(rawCfg);
        runtimeState.activeConfig = cfg;
        ensureRemoteListener(cfg);
        const timingChanged =
          prev.patternWatchEnabled !== cfg.patternWatchEnabled ||
          prev.jitterMinSeconds !== cfg.jitterMinSeconds ||
          prev.jitterMaxSeconds !== cfg.jitterMaxSeconds;
        if (timingChanged && runtimeState.status === "WATCHING" && pollTimerId !== null) {
          const modeLabel = cfg.patternWatchEnabled
            ? "Pattern Watch (5-7m)"
            : `Jitter (${cfg.jitterMinSeconds}-${cfg.jitterMaxSeconds}s)`;
          scheduleNextPoll(cfg, activeCycleToken, `Updated cadence to ${modeLabel}`, {
            backoffLevel: runtimeState.consecutiveErrors
          });
        }
        await syncCredentialsToNativeHost(rawCfg);
        return { ok: true };
      }

      if (message.type === "TEST_ALARM") {
        const cfg = normalizeConfig(message.config || {});
        const firstMovie = matcher.parseCommaList(cfg.movieNames)[0] || "District Ticket";
        const testPayload = {
          alertType: "TEST_ALARM",
          title: `TEST: SEAT LOCKED: ${firstMovie} (E7)`,
          priority: "urgent",
          tags: "rotating_light,ticket,cinema,test",
          clickUrl: (cfg.directMovieUrl && isDistrictUrl(cfg.directMovieUrl))
            ? cfg.directMovieUrl
            : "https://www.district.in",
          body: [
            `Movie: ${firstMovie} (${cfg.showFormat})`,
            `Target Date/Time: ${cfg.targetDate} ${cfg.targetMonthHint || ""} ${cfg.preferredTime}`.trim(),
            `Seats: ${cfg.seatCount} adjacent seat(s) [TEST]`,
            "This is a TEST notification from District Ticket Watcher Firefox extension."
          ].join("\n")
        };

        const hasNtfyTopic = Boolean(sanitizeNtfyTopic(cfg.ntfyTopic));
        const [ntfySettled, multiSettled, chimeSettled] = await Promise.allSettled([
          hasNtfyTopic ? sendNtfy(cfg, testPayload) : Promise.resolve(null),
          dispatchMultiAlerts(cfg, testPayload),
          playLaptopChime(cfg, { tabId: runtimeState.tabId })
        ]);

        const multiResult = multiSettled.status === "fulfilled"
          ? multiSettled.value
          : { attemptedCount: 0, sentCount: 0, failedCount: 0, skippedCount: 0, results: {}, summaryList: [] };
        const chimeResult = chimeSettled.status === "fulfilled"
          ? chimeSettled.value
          : { ok: false, played: false };

        let ntfyOk = false;
        let ntfyError = null;
        if (hasNtfyTopic) {
          if (ntfySettled.status === "fulfilled") {
            ntfyOk = true;
            await appendLog(`Test alarm sent to ${ntfySettled.value}`, "success");
          } else {
            ntfyError = ntfySettled.reason && ntfySettled.reason.message
              ? ntfySettled.reason.message
              : String(ntfySettled.reason || "ntfy failed");
            await appendLog(`Test alarm failed: ${ntfyError}`, "error");
          }
        } else {
          await appendLog("Test alarm: ntfy topic empty — skipped ntfy.", "warn");
        }

        await logBackupDispatchResults(multiResult);

        const anyBackupSent = multiResult.sentCount > 0;
        const ok = hasNtfyTopic ? ntfyOk : (anyBackupSent || Boolean(chimeResult.played));

        if (ok) {
          showDesktopNotification(
            "Test Alarm Sent",
            hasNtfyTopic
              ? `Sent urgent test alert to ntfy topic "${cfg.ntfyTopic}"`
              : "Dispatched test alert to enabled backup channels"
          );
        }

        return {
          ok,
          error: ntfyError || (!ok ? "No notification channels succeeded." : undefined),
          chimePlayed: Boolean(chimeResult && chimeResult.played),
          backup: multiResult
        };
      }

      return undefined;
    }

    async function init() {
      isShutdown = false;
      if (!browserApi || !browserApi.runtime) return;

      browserApi.runtime.onMessage.addListener((message) => {
        if (!message || !message.type) return undefined;
        return handleRuntimeMessage(message);
      });

      if (browserApi.storage && browserApi.storage.onChanged) {
        browserApi.storage.onChanged.addListener((changes, area) => {
          if (area !== "local") return;
          if (changes.watcherLogs) {
            cachedLogs = Array.isArray(changes.watcherLogs.newValue)
              ? changes.watcherLogs.newValue.slice(-80)
              : [];
            logsLoaded = true;
          }
          if (changes.watcherConfig && changes.watcherConfig.newValue) {
            const updatedCfg = normalizeConfig(changes.watcherConfig.newValue);
            runtimeState.activeConfig = updatedCfg;
            ensureRemoteListener(updatedCfg, { debounceMs: REMOTE_DEBOUNCE_MS });
            scheduleNativeSync(changes.watcherConfig.newValue, { debounceMs: NATIVE_SYNC_DEBOUNCE_MS });
          }
        });
      }

      await syncState({
        status: "IDLE",
        statusText: "Ready — configure target and start watcher",
        tabId: null,
        pollCount: 0,
        nextPollAt: null,
        holdDeadlineAt: null
      });

      if (browserApi.storage && browserApi.storage.local) {
        const stored = await browserApi.storage.local.get(["watcherConfig", "seenNonces", "watcherLogs", "nativeSyncState"]);
        cachedLogs = Array.isArray(stored.watcherLogs) ? stored.watcherLogs.slice(-80) : [];
        logsLoaded = true;
        if (hasNativeMessagingApi() && stored.nativeSyncState && typeof stored.nativeSyncState === "object") {
          Object.assign(nativeSyncState, {
            status: stored.nativeSyncState.status || "OFF",
            lastSyncedAt: stored.nativeSyncState.lastSyncedAt || null,
            fingerprint: stored.nativeSyncState.fingerprint || "",
            lastError: stored.nativeSyncState.lastError || null
          });
        } else {
          await syncNativeState({
            status: "OFF",
            lastSyncedAt: null,
            fingerprint: "",
            lastError: null
          });
        }
        if (remoteReplayCache && Array.isArray(stored.seenNonces)) {
          remoteReplayCache.seed(stored.seenNonces);
        }
        const rawStored = stored.watcherConfig;
        const hadKey = Boolean(rawStored && String(rawStored.authKey || rawStored.remotePin || "").trim());
        const initialCfg = normalizeConfig(rawStored || DEFAULT_CONFIG);
        runtimeState.activeConfig = initialCfg;
        if (!rawStored || !hadKey) {
          await browserApi.storage.local.set({ watcherConfig: initialCfg });
        }
        ensureRemoteListener(initialCfg);
        await syncCredentialsToNativeHost(initialCfg);
      }
    }

    function shutdown() {
      isShutdown = true;
      clearPollTimer();
      clearNativeSyncDebounceTimer();
      activeNativeSyncToken += 1;
      nativeSyncInFlightHash = "";
      nativeSyncInFlightPromise = null;
      cancelActiveLoadWait();
      activeCycleToken += 1;
      runtimeState.pendingShowMeta = null;
      pendingPreClickUrl = "";
      activeRemoteKey = "";
      activeRemoteTopic = "";
      closeRemoteEventSource();
    }

    return {
      NATIVE_HOST_NAME,
      runtimeState,
      remoteState,
      nativeSyncState,
      init,
      shutdown,
      startWatcher,
      stopWatcher,
      scheduleNextPoll,
      recordPatternObservation,
      ensureRemoteListener,
      syncCredentialsToNativeHost,
      handleRemoteSseMessage,
      handleRuntimeMessage,
      handleContentResult,
      postRemoteStatus,
      dispatchMultiAlerts,
      playLaptopChime,
      flushPendingAlerts
    };
  }

  return {
    createWatcherController
  };
}));

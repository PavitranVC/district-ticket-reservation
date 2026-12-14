(function () {
  "use strict";

  const {
    DEFAULT_CONFIG,
    normalizeConfig,
    sanitizeNtfyTopic,
    getTargetCitySlugs,
    rewriteMovieUrlForCity
  } = globalThis.DistrictTheatres;
  const matcher = globalThis.DistrictMatcher;
  const holdHygiene = globalThis.DistrictHoldHygiene;

  let pollTimerId = null;
  let activeCycleToken = 0;

  let runtimeState = {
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
    lastWasSoftRefresh: false
  };

  function formatTimeStamp(date = new Date()) {
    const pad = (n) => String(n).padStart(2, "0");
    return `${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`;
  }

  function asciiHeader(str) {
    return String(str || "").replace(/[^\x20-\x7E]/g, "").trim();
  }

  async function appendLog(message, level = "info") {
    const stored = await browser.storage.local.get("watcherLogs");
    const logs = Array.isArray(stored.watcherLogs) ? stored.watcherLogs : [];
    logs.push({ time: formatTimeStamp(), level, message });
    if (logs.length > 80) {
      logs.splice(0, logs.length - 80);
    }
    await browser.storage.local.set({ watcherLogs: logs });
  }

  async function syncState(patch) {
    Object.assign(runtimeState, patch || {});
    await browser.storage.local.set({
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

  function clearPollTimer() {
    if (pollTimerId !== null) {
      clearTimeout(pollTimerId);
      pollTimerId = null;
    }
  }

  async function focusTab(tabId) {
    if (tabId === null || tabId === undefined) return;
    try {
      await browser.tabs.update(tabId, { active: true });
    } catch (err) {
      console.warn("[DistrictWatcher] Unable to focus District tab:", err);
    }
  }

  async function sendNtfy(config, { title, body, priority = "urgent", tags = "rotating_light,ticket", clickUrl = "" }) {
    const topic = sanitizeNtfyTopic(config && config.ntfyTopic);
    const server = String((config && config.ntfyServer) || "https://ntfy.sh").trim().replace(/\/+$/, "");
    if (!topic) {
      throw new Error("ntfy topic is empty.");
    }
    const url = `${server}/${encodeURIComponent(topic)}`;
    const headers = {
      Title: asciiHeader(title),
      Priority: priority,
      Tags: asciiHeader(tags),
      "Content-Type": "text/plain; charset=utf-8"
    };
    if (clickUrl) {
      headers.Click = asciiHeader(clickUrl);
    }

    const resp = await fetch(url, {
      method: "POST",
      headers,
      body
    });
    if (!resp.ok) {
      throw new Error(`ntfy HTTP ${resp.status}`);
    }
    return url;
  }

  async function trySendNtfyAndLog(config, payload, successLabel, successLevel, failurePrefix) {
    try {
      await sendNtfy(config, payload);
      await appendLog(successLabel, successLevel);
    } catch (err) {
      await appendLog(`${failurePrefix}: ${err && err.message ? err.message : err}`, "error");
    }
  }

  function showDesktopNotification(title, message) {
    try {
      browser.notifications.create({
        type: "basic",
        iconUrl: browser.runtime.getURL("icons/icon.svg"),
        title,
        message
      });
    } catch (err) {
      console.warn("[DistrictWatcher] Desktop notification failed:", err);
    }
  }

  async function ensureWatcherTab(targetUrl) {
    if (runtimeState.tabId !== null) {
      try {
        const existing = await browser.tabs.get(runtimeState.tabId);
        if (existing && existing.id !== undefined) {
          await browser.tabs.update(existing.id, { url: targetUrl });
          return existing.id;
        }
      } catch (err) {
        console.debug("[DistrictWatcher] Previously tracked tab no longer exists:", err);
        runtimeState.tabId = null;
      }
    }

    try {
      const existingDistrictTabs = await browser.tabs.query({ url: ["https://www.district.in/*", "https://district.in/*"] });
      if (existingDistrictTabs && existingDistrictTabs.length > 0) {
        const tab = existingDistrictTabs[0];
        runtimeState.tabId = tab.id;
        await browser.tabs.update(tab.id, { url: targetUrl });
        return tab.id;
      }
    } catch (err) {
      console.warn("[DistrictWatcher] Tab query failed; creating new tab:", err);
    }

    const created = await browser.tabs.create({ url: targetUrl, active: true });
    runtimeState.tabId = created.id;
    return created.id;
  }

  function waitForTabComplete(tabId, timeoutMs = 25000) {
    return new Promise((resolve, reject) => {
      let settled = false;

      function cleanup() {
        clearTimeout(timer);
        browser.tabs.onUpdated.removeListener(onUpdated);
        browser.tabs.onRemoved.removeListener(onRemoved);
      }

      const timer = setTimeout(() => {
        if (settled) return;
        settled = true;
        cleanup();
        reject(new Error("Timed out waiting for District tab to finish loading."));
      }, timeoutMs);

      function onUpdated(updatedTabId, changeInfo) {
        if (updatedTabId !== tabId) return;
        if (changeInfo.status === "complete") {
          if (settled) return;
          settled = true;
          cleanup();
          resolve();
        }
      }

      function onRemoved(removedTabId) {
        if (removedTabId !== tabId || settled) return;
        settled = true;
        cleanup();
        runtimeState.tabId = null;
        reject(new Error("District watcher tab was closed."));
      }

      browser.tabs.onUpdated.addListener(onUpdated);
      browser.tabs.onRemoved.addListener(onRemoved);

      browser.tabs.get(tabId).then((tab) => {
        if (!settled && tab && tab.status === "complete") {
          settled = true;
          cleanup();
          resolve();
        }
      }).catch((err) => {
        if (!settled) {
          settled = true;
          cleanup();
          reject(err);
        }
      });
    });
  }

  async function sendTabMessageWithRetry(tabId, payload, maxAttempts = 8, shouldAbort = null) {
    let lastError = null;
    for (let i = 0; i < maxAttempts; i++) {
      if (shouldAbort && shouldAbort()) {
        throw lastError || new Error("Aborted message retry due to route navigation or stop.");
      }
      try {
        return await browser.tabs.sendMessage(tabId, payload);
      } catch (err) {
        lastError = err;
        const msg = String((err && err.message) || err || "");
        // Do not retry RUN_POLL_STEP if a showtime click triggered page unload/navigation
        if (shouldAbort && shouldAbort()) {
          throw err;
        }
        if (/channel closed|message manager disconnected/i.test(msg) && runtimeState.pendingShowMeta) {
          throw err;
        }
        await new Promise((r) => setTimeout(r, 250));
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
        url: rewriteMovieUrlForCity(rawDirect, slug)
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
    const minS = norm.jitterMinSeconds;
    const maxS = norm.jitterMaxSeconds;
    const jitter = holdHygiene.computeTriangularJitterSeconds(minS, maxS, {
      pollCount: runtimeState.pollCount
    });
    const delaySeconds = backoffLevel > 0
      ? holdHygiene.computeBackoffDelaySeconds(jitter.seconds, backoffLevel)
      : jitter.seconds;
    const delayMs = Math.round(delaySeconds * 1000);
    const nextPollAt = Date.now() + delayMs;

    const pauseTag = jitter.extraPauseSeconds > 0
      ? ` +${jitter.extraPauseSeconds.toFixed(1)}s human pause`
      : "";
    const backoffTag = backoffLevel > 0
      ? ` | backoff x1.5^${backoffLevel} (cap ${holdHygiene.BACKOFF_MAX_SECONDS}s)`
      : "";

    syncState({
      status: "WATCHING",
      statusText: `${note} — next check in ${Math.round(delayMs / 1000)}s`,
      nextPollAt,
      holdDeadlineAt: null
    });
    appendLog(
      `${note} Sleeping ${(delayMs / 1000).toFixed(1)}s (triangular jitter ${minS}-${maxS}s${pauseTag}${backoffTag}).`,
      backoffLevel > 0 ? "warn" : "info"
    );

    clearPollTimer();
    pollTimerId = setTimeout(() => {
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
    pollTimerId = setTimeout(() => {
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
      await appendLog(`Hold expired or payment failed — cooling down before auto-rebook (${reason})`, "warn");
      await trySendNtfyAndLog(
        norm,
        {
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
      );
      showDesktopNotification("HOLD EXPIRED — Re-booking...", `${seatSummary} — resuming watcher after cooldown`);

      const cooldownSec = holdHygiene.computeRebookCooldownSeconds();
      const cooldownMs = Math.round(cooldownSec * 1000);
      await syncState({
        status: "COOLING_DOWN",
        statusText: `Hold expired — cooling down ${Math.round(cooldownSec)}s before auto-rebook`,
        nextPollAt: Date.now() + cooldownMs,
        holdDeadlineAt: null
      });
      await appendLog(`Auto-rebook cooldown: waiting ${cooldownSec.toFixed(1)}s before resuming polling.`, "info");

      clearPollTimer();
      pollTimerId = setTimeout(() => {
        if (cycleToken === activeCycleToken) {
          runtimeState.lastSoftEligible = false;
          runtimeState.lastWasSoftRefresh = false;
          runPollCycle(cycleToken);
        }
      }, cooldownMs);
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
      tab = await browser.tabs.get(tabId);
    } catch (_) {
      await handleHoldExpired(config, cycleToken, "Checkout tab was closed");
      return;
    }
    if (cycleToken !== activeCycleToken) return;

    const currentUrl = (tab && tab.url) || "";
    let holdResult = null;

    if (holdHygiene.isDistrictOrLocalUrl(currentUrl)) {
      try {
        holdResult = await browser.tabs.sendMessage(tabId, {
          type: "CHECK_HOLD_STATE",
          holdDeadlineAtMs: runtimeState.holdDeadlineAt,
          initialCheckoutUrl: meta.initialCheckoutUrl || ""
        });
      } catch (_) {
        // Tab may be transitioning between checkout and confirmation; fall back passively to URL + deadline check
        holdResult = holdHygiene.evaluateCheckoutHoldState({
          url: currentUrl,
          bodyText: "",
          nowMs: Date.now(),
          holdDeadlineAtMs: runtimeState.holdDeadlineAt,
          initialCheckoutUrl: meta.initialCheckoutUrl || ""
        });
      }
    } else {
      holdResult = holdHygiene.evaluateCheckoutHoldState({
        url: currentUrl,
        bodyText: "",
        nowMs: Date.now(),
        holdDeadlineAtMs: runtimeState.holdDeadlineAt,
        initialCheckoutUrl: meta.initialCheckoutUrl || ""
      });
    }

    if (cycleToken !== activeCycleToken) return;

    if (holdResult && holdResult.state === "CAPTCHA") {
      clearPollTimer();
      runtimeState.holdDeadlineAt = null;
      await syncState({
        status: "CAPTCHA_PAUSED",
        statusText: `CAPTCHA detected: ${holdResult.reason}`,
        nextPollAt: null,
        holdDeadlineAt: null
      });
      await appendLog(`CAPTCHA / Verification pause during hold: ${holdResult.reason}.`, "warn");
      await focusTab(tabId);
      await trySendNtfyAndLog(
        config,
        {
          title: "CAPTCHA / Verification needed (Extension)",
          priority: "urgent",
          tags: "warning,shield,lock",
          clickUrl: holdResult.url || currentUrl,
          body: `CAPTCHA detected while holding seat(s): ${holdResult.reason}. Solve manually in Firefox.`
        },
        "Sent urgent CAPTCHA alert to ntfy.sh.",
        "warn",
        "Failed to send CAPTCHA ntfy alert"
      );
      showDesktopNotification("CAPTCHA Detected", `${holdResult.reason} — solve in Firefox`);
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
      await appendLog(
        `BOOKING CONFIRMED! ${meta.movie || ""} | ${meta.theatre || ""} | ${meta.showtime || ""} | Seats: ${seatSummary}`,
        "success"
      );
      await trySendNtfyAndLog(
        config,
        {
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
      );
      showDesktopNotification("BOOKING CONFIRMED!", `${seatSummary} — ${meta.theatre || ""}`);
      return;
    }

    if (holdResult && holdResult.state === "EXPIRED") {
      await handleHoldExpired(config, cycleToken, holdResult.reason || "Hold expired");
      return;
    }

    const remSec = runtimeState.holdDeadlineAt
      ? Math.max(0, Math.ceil((runtimeState.holdDeadlineAt - Date.now()) / 1000))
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
    runtimeState.consecutiveErrors = 0;
    runtimeState.lastSoftEligible = false;
    runtimeState.lastWasSoftRefresh = false;

    const norm = normalizeConfig(config);
    const deadlineInfo = holdHygiene.computeHoldDeadlineSeconds(res.detectedHoldSeconds, norm.seatHoldMinutes);
    const holdDeadlineAt = Date.now() + deadlineInfo.totalSeconds * 1000;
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

    await syncState({
      status: "HOLD_MONITORING",
      statusText: `HOLDING: ${seatSummary} @ ${res.showtime || ""} — ${holdHygiene.formatDurationMMSS(deadlineInfo.totalSeconds)} left`,
      nextPollAt: null,
      holdDeadlineAt
    });
    await appendLog(
      `SEAT LOCKED AT CHECKOUT! ${res.movie || ""} | ${res.theatre || ""} | ${res.showtime || ""} | Seats: ${seatSummary} [${res.tierLabel || "STANDARD"}] | ${timerSourceMsg}`,
      "success"
    );
    await focusTab(tabId);
    await trySendNtfyAndLog(
      norm,
      {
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
    );
    showDesktopNotification("SEAT LOCKED AT CHECKOUT!", `${seatSummary} — ${res.theatre || ""} (${res.showtime || ""})`);

    scheduleHoldCheck(norm, cycleToken);
  }

  async function handleContentResult(res, config, tabId, cycleToken, citySlug, depth = 0) {
    if (cycleToken !== activeCycleToken) return { done: true };
    if (!res || !res.status) {
      return { done: false, note: "No response from page" };
    }

    if (res.status === "NAVIGATE" && res.url && depth < 4) {
      await appendLog(`${res.detail || "Navigating"} -> ${res.url}`, "info");
      await browser.tabs.update(tabId, { url: res.url });
      await waitForTabComplete(tabId, 25000);
      if (cycleToken !== activeCycleToken) return { done: true };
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
      await syncState({
        status: "CHECKING",
        statusText: "Showtime clicked — loading seat map..."
      });
      if (res.url) {
        await browser.tabs.update(tabId, { url: res.url });
      }
      await waitForTabComplete(tabId, 20000);
      if (cycleToken !== activeCycleToken) return { done: true };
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
      return handleContentResult(seatRes, config, tabId, cycleToken, citySlug, depth + 1);
    }

    if (res.status === "CAPTCHA") {
      clearPollTimer();
      runtimeState.pendingShowMeta = null;
      runtimeState.consecutiveErrors = 0;
      runtimeState.lastSoftEligible = false;
      runtimeState.lastWasSoftRefresh = false;
      await syncState({
        status: "CAPTCHA_PAUSED",
        statusText: `CAPTCHA detected: ${res.reason}`,
        nextPollAt: null,
        holdDeadlineAt: null
      });
      await appendLog(`CAPTCHA / Verification pause: ${res.reason}. Solve manually in Firefox then click Start Watcher.`, "warn");
      await focusTab(tabId);
      await trySendNtfyAndLog(
        config,
        {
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
      );
      showDesktopNotification("CAPTCHA Detected", `${res.reason} — solve in Firefox`);
      return { done: true };
    }

    if (res.status === "LOGIN_REQUIRED") {
      clearPollTimer();
      runtimeState.pendingShowMeta = null;
      runtimeState.consecutiveErrors = 0;
      runtimeState.lastSoftEligible = false;
      runtimeState.lastWasSoftRefresh = false;
      await syncState({
        status: "LOGIN_REQUIRED",
        statusText: "District requested OTP login at Proceed — sign in and restart",
        nextPollAt: null,
        holdDeadlineAt: null
      });
      await appendLog("District requested login at checkout. Log in on district.in in Firefox and restart watcher.", "warn");
      await focusTab(tabId);
      await trySendNtfyAndLog(
        config,
        {
          title: "LOGIN REQUIRED on District.in",
          priority: "urgent",
          tags: "warning,lock",
          clickUrl: res.url || "",
          body: `District prompted for OTP login when locking seat(s): ${res.seatLabel || ""}. Log in on Firefox now!`
        },
        "Sent urgent LOGIN REQUIRED alert to ntfy.sh.",
        "warn",
        "Failed to send LOGIN REQUIRED ntfy alert"
      );
      showDesktopNotification("District Login Required", "Sign in via OTP in the open Firefox tab.");
      return { done: true };
    }

    if (res.status === "SEAT_LOCKED") {
      await enterHoldMonitoring(res, config, tabId, cycleToken);
      return { done: true };
    }

    if (res.status === "TRANSIENT_ERROR") {
      return {
        done: false,
        isTransientError: true,
        usedSoftRefresh: false,
        note: res.reason || "Transient page error"
      };
    }

    if (res.status === "NO_ACCEPTABLE_SEATS") {
      return {
        done: false,
        usedSoftRefresh: Boolean(res.usedSoftRefresh),
        note: res.detail || "Show open, no acceptable adjacent seats"
      };
    }

    return {
      done: false,
      usedSoftRefresh: Boolean(res.usedSoftRefresh),
      note: res.detail || "Show not open yet"
    };
  }

  async function pollSingleTarget(config, target, cycleToken, { softRefresh = false } = {}) {
    if (cycleToken !== activeCycleToken) return { done: true };
    const { citySlug, url } = target;

    let didSoftRefresh = false;
    let tabId = null;

    if (softRefresh && runtimeState.tabId !== null) {
      try {
        const existing = await browser.tabs.get(runtimeState.tabId);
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

    tabId = await ensureWatcherTab(url);
    if (cycleToken !== activeCycleToken) return { done: true };
    await waitForTabComplete(tabId, 25000);
    if (cycleToken !== activeCycleToken) return { done: true };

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
        await waitForTabComplete(tabId, 20000);
        if (cycleToken !== activeCycleToken) return { done: true };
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
        scheduleNextPoll(config, cycleToken, lastNote, { backoffLevel: runtimeState.consecutiveErrors });
        return;
      }

      runtimeState.consecutiveErrors = 0;
      let tabStillOnMoviePage = false;
      if (targets.length === 1 && runtimeState.tabId !== null) {
        try {
          const tab = await browser.tabs.get(runtimeState.tabId);
          tabStillOnMoviePage = Boolean(tab && isMovieDetailUrl(tab.url));
        } catch (_) {
          tabStillOnMoviePage = false;
        }
      }
      runtimeState.lastSoftEligible = tabStillOnMoviePage;
      runtimeState.lastWasSoftRefresh = usedSoftThisCycle;
      scheduleNextPoll(config, cycleToken, lastNote);
    } catch (err) {
      if (cycleToken !== activeCycleToken) return;
      runtimeState.pendingShowMeta = null;
      runtimeState.consecutiveErrors += 1;
      runtimeState.lastSoftEligible = false;
      runtimeState.lastWasSoftRefresh = false;
      const msg = err && err.message ? err.message : String(err);
      await appendLog(`Poll #${runtimeState.pollCount} error: ${msg}`, "error");
      scheduleNextPoll(config, cycleToken, `Recovering from error (${msg})`, {
        backoffLevel: runtimeState.consecutiveErrors
      });
    }
  }

  browser.runtime.onMessage.addListener((message) => {
    if (!message || !message.type) return undefined;

    if (message.type === "SHOWTIME_CLICKED") {
      runtimeState.pendingShowMeta = message.showMeta || {};
      return Promise.resolve({ ok: true });
    }

    if (message.type === "START_WATCHER") {
      return (async () => {
        clearPollTimer();
        activeCycleToken += 1;
        const cycleToken = activeCycleToken;
        const cfg = normalizeConfig(message.config || {});
        runtimeState.activeConfig = cfg;
        runtimeState.pollCount = 0;
        runtimeState.pendingShowMeta = null;
        runtimeState.holdDeadlineAt = null;
        runtimeState.lockedMeta = null;
        runtimeState.consecutiveErrors = 0;
        runtimeState.lastSoftEligible = false;
        runtimeState.lastWasSoftRefresh = false;

        await browser.storage.local.set({ watcherConfig: cfg });
        await appendLog(
          `Watcher started: "${cfg.movieNames}" | ${cfg.region} | Date ${cfg.targetDate} ${cfg.targetMonthHint || ""} | ${cfg.preferredTime} (±${cfg.timeWindowMinutes}m) | ${cfg.showFormat} | ${cfg.seatCount} seat(s) | Hold ${cfg.seatHoldMinutes}m (auto-rebook=${cfg.autoRebookOnExpire})`,
          "success"
        );
        runPollCycle(cycleToken);
        return { ok: true };
      })();
    }

    if (message.type === "STOP_WATCHER") {
      return (async () => {
        clearPollTimer();
        activeCycleToken += 1;
        runtimeState.pendingShowMeta = null;
        runtimeState.holdDeadlineAt = null;
        runtimeState.lockedMeta = null;
        runtimeState.consecutiveErrors = 0;
        runtimeState.lastSoftEligible = false;
        runtimeState.lastWasSoftRefresh = false;
        await syncState({
          status: "IDLE",
          statusText: "Stopped by user",
          nextPollAt: null,
          holdDeadlineAt: null
        });
        await appendLog("Watcher stopped by user.", "warn");
        return { ok: true };
      })();
    }

    if (message.type === "TEST_ALARM") {
      return (async () => {
        const cfg = normalizeConfig(message.config || {});
        const firstMovie = matcher.parseCommaList(cfg.movieNames)[0] || "District Ticket";
        try {
          const url = await sendNtfy(cfg, {
            title: `TEST: SEAT LOCKED: ${firstMovie} (E7)`,
            priority: "urgent",
            tags: "rotating_light,ticket,cinema,test",
            clickUrl: cfg.directMovieUrl || "https://www.district.in",
            body: [
              `Movie: ${firstMovie} (${cfg.showFormat})`,
              `Target Date/Time: ${cfg.targetDate} ${cfg.targetMonthHint || ""} ${cfg.preferredTime}`.trim(),
              `Seats: ${cfg.seatCount} adjacent seat(s) [TEST]`,
              "This is a TEST notification from District Ticket Watcher Firefox extension."
            ].join("\n")
          });
          await appendLog(`Test alarm sent to ${url}`, "success");
          showDesktopNotification("Test Alarm Sent", `Sent urgent test alert to ntfy topic "${cfg.ntfyTopic}"`);
          return { ok: true };
        } catch (err) {
          await appendLog(`Test alarm failed: ${err.message}`, "error");
          return { ok: false, error: err.message };
        }
      })();
    }

    return undefined;
  });

  syncState({
    status: "IDLE",
    statusText: "Ready — configure target and start watcher",
    tabId: null,
    pollCount: 0,
    nextPollAt: null,
    holdDeadlineAt: null
  });
}());

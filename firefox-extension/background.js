(function () {
  "use strict";

  const DEFAULT_CONFIG = globalThis.DistrictTheatres.DEFAULT_CONFIG;
  const getCitySlugForRegion = globalThis.DistrictTheatres.getCitySlugForRegion;
  const matcher = globalThis.DistrictMatcher;

  let pollTimerId = null;
  let activeCycleToken = 0;

  let runtimeState = {
    status: "IDLE",
    statusText: "Ready — configure target and start watcher",
    tabId: null,
    pollCount: 0,
    nextPollAt: null,
    pendingShowMeta: null,
    activeConfig: null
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
        nextPollAt: runtimeState.nextPollAt
      }
    });
  }

  function clearPollTimer() {
    if (pollTimerId !== null) {
      clearTimeout(pollTimerId);
      pollTimerId = null;
    }
  }

  async function sendNtfy(config, { title, body, priority = "urgent", tags = "rotating_light,ticket", clickUrl = "" }) {
    const topic = String((config && config.ntfyTopic) || "")
      .trim()
      .replace(/^\/+/, "")
      .replace(/\s+/g, "-")
      .replace(/[^A-Za-z0-9_-]/g, "");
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

  function showDesktopNotification(title, message) {
    try {
      browser.notifications.create({
        type: "basic",
        iconUrl: browser.runtime.getURL("icons/icon.svg"),
        title,
        message
      });
    } catch (_) {
      // Ignore notification permission edge cases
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
      } catch (_) {
        runtimeState.tabId = null;
      }
    }

    // Reuse an open District tab if one already exists in active window
    try {
      const existingDistrictTabs = await browser.tabs.query({ url: ["https://www.district.in/*", "https://district.in/*"] });
      if (existingDistrictTabs && existingDistrictTabs.length > 0) {
        const tab = existingDistrictTabs[0];
        runtimeState.tabId = tab.id;
        await browser.tabs.update(tab.id, { url: targetUrl });
        return tab.id;
      }
    } catch (_) {
      // Fall through to creating a new tab
    }

    const created = await browser.tabs.create({ url: targetUrl, active: true });
    runtimeState.tabId = created.id;
    return created.id;
  }

  function waitForTabComplete(tabId, timeoutMs = 25000) {
    return new Promise((resolve, reject) => {
      let settled = false;
      const timer = setTimeout(() => {
        if (settled) return;
        settled = true;
        browser.tabs.onUpdated.removeListener(onUpdated);
        reject(new Error("Timed out waiting for District tab to finish loading."));
      }, timeoutMs);

      function onUpdated(updatedTabId, changeInfo) {
        if (updatedTabId !== tabId) return;
        if (changeInfo.status === "complete") {
          if (settled) return;
          settled = true;
          clearTimeout(timer);
          browser.tabs.onUpdated.removeListener(onUpdated);
          resolve();
        }
      }

      browser.tabs.onUpdated.addListener(onUpdated);

      // Handle case where tab already finished loading right before listener attached
      browser.tabs.get(tabId).then((tab) => {
        if (!settled && tab && tab.status === "complete") {
          settled = true;
          clearTimeout(timer);
          browser.tabs.onUpdated.removeListener(onUpdated);
          resolve();
        }
      }).catch(() => {});
    });
  }

  async function sendTabMessageWithRetry(tabId, payload, maxAttempts = 8) {
    let lastError = null;
    for (let i = 0; i < maxAttempts; i++) {
      try {
        return await browser.tabs.sendMessage(tabId, payload);
      } catch (err) {
        lastError = err;
        await new Promise((r) => setTimeout(r, 250));
      }
    }
    throw lastError || new Error("Unable to reach District content script.");
  }

  function resolveInitialUrl(config) {
    if (config.directMovieUrl && config.directMovieUrl.trim()) {
      return config.directMovieUrl.trim();
    }
    return "https://www.district.in/movies/";
  }

  function scheduleNextPoll(config, cycleToken, note) {
    if (cycleToken !== activeCycleToken) return;
    const minS = Math.max(5, Number(config.jitterMinSeconds || 45));
    const maxS = Math.max(minS, Number(config.jitterMaxSeconds || 60));
    const delayMs = Math.round((minS + Math.random() * (maxS - minS)) * 1000);
    const nextPollAt = Date.now() + delayMs;

    syncState({
      status: "WATCHING",
      statusText: `${note} — next check in ${Math.round(delayMs / 1000)}s`,
      nextPollAt
    });
    appendLog(`${note} Sleeping ${(delayMs / 1000).toFixed(1)}s (jitter ${minS}-${maxS}s).`, "info");

    clearPollTimer();
    pollTimerId = setTimeout(() => {
      if (cycleToken === activeCycleToken) {
        runPollCycle(cycleToken);
      }
    }, delayMs);
  }

  async function handleContentResult(res, config, tabId, cycleToken, depth = 0) {
    if (cycleToken !== activeCycleToken) return;
    if (!res || !res.status) {
      scheduleNextPoll(config, cycleToken, "No response from page");
      return;
    }

    if (res.status === "NAVIGATE" && res.url && depth < 4) {
      await appendLog(`${res.detail || "Navigating"} -> ${res.url}`, "info");
      await browser.tabs.update(tabId, { url: res.url });
      await waitForTabComplete(tabId, 25000);
      if (cycleToken !== activeCycleToken) return;
      const nextRes = await sendTabMessageWithRetry(tabId, { type: "RUN_POLL_STEP", config });
      return handleContentResult(nextRes, config, tabId, cycleToken, depth + 1);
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
      if (cycleToken !== activeCycleToken) return;
      const seatRes = await sendTabMessageWithRetry(tabId, {
        type: "RUN_SEAT_STEP",
        config,
        showMeta: runtimeState.pendingShowMeta
      });
      runtimeState.pendingShowMeta = null;
      return handleContentResult(seatRes, config, tabId, cycleToken, depth + 1);
    }

    if (res.status === "CAPTCHA") {
      clearPollTimer();
      runtimeState.pendingShowMeta = null;
      await syncState({
        status: "CAPTCHA_PAUSED",
        statusText: `CAPTCHA detected: ${res.reason}`,
        nextPollAt: null
      });
      await appendLog(`CAPTCHA / Verification pause: ${res.reason}. Solve manually in Firefox then click Start Watcher.`, "warn");
      try {
        await browser.tabs.update(tabId, { active: true });
      } catch (_) {}

      try {
        await sendNtfy(config, {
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
        });
        await appendLog("Sent urgent CAPTCHA alert to ntfy.sh.", "warn");
      } catch (err) {
        await appendLog(`Failed to send CAPTCHA ntfy alert: ${err.message}`, "error");
      }
      showDesktopNotification("CAPTCHA Detected", `${res.reason} — solve in Firefox`);
      return;
    }

    if (res.status === "LOGIN_REQUIRED") {
      clearPollTimer();
      runtimeState.pendingShowMeta = null;
      await syncState({
        status: "LOGIN_REQUIRED",
        statusText: "District requested OTP login at Proceed — sign in and restart",
        nextPollAt: null
      });
      await appendLog("District requested login at checkout. Log in on district.in in Firefox and restart watcher.", "warn");
      try {
        await browser.tabs.update(tabId, { active: true });
        await sendNtfy(config, {
          title: "LOGIN REQUIRED on District.in",
          priority: "urgent",
          tags: "warning,lock",
          clickUrl: res.url || "",
          body: `District prompted for OTP login when locking seat(s): ${res.seatLabel || ""}. Log in on Firefox now!`
        });
      } catch (_) {}
      showDesktopNotification("District Login Required", "Sign in via OTP in the open Firefox tab.");
      return;
    }

    if (res.status === "SEAT_LOCKED") {
      clearPollTimer();
      runtimeState.pendingShowMeta = null;
      const seatSummary = res.seatLabel || (Array.isArray(res.seats) ? res.seats.join(", ") : "Selected");
      await syncState({
        status: "LOCKED",
        statusText: `LOCKED: ${seatSummary} @ ${res.showtime || ""}`,
        nextPollAt: null
      });
      await appendLog(
        `SEAT LOCKED AT CHECKOUT! ${res.movie || ""} | ${res.theatre || ""} | ${res.showtime || ""} | Seats: ${seatSummary} [${res.tierLabel || "STANDARD"}]`,
        "success"
      );
      try {
        await browser.tabs.update(tabId, { active: true });
      } catch (_) {}

      try {
        await sendNtfy(config, {
          title: `SEAT LOCKED: ${res.movie || "Ticket"} (${seatSummary})`,
          priority: "urgent",
          tags: "rotating_light,ticket,cinema",
          clickUrl: res.checkoutUrl || "",
          body: [
            `Movie: ${res.movie || ""}` + (res.format ? ` (${res.format})` : ""),
            `Theatre: ${res.theatre || ""}`,
            `Date/Showtime: ${res.dateLabel || ""} ${res.showtime || ""}`.trim(),
            `Seats: ${seatSummary}` + (res.tierLabel ? ` [${res.tierLabel}]` : ""),
            "HOLD TIMER: Complete payment before seat hold expires!",
            res.checkoutUrl ? `Checkout URL: ${res.checkoutUrl}` : ""
          ].filter(Boolean).join("\n")
        });
        await appendLog("Urgent SEAT LOCKED alert sent to ntfy.sh!", "success");
      } catch (err) {
        await appendLog(`Seat locked, but ntfy push failed: ${err.message}`, "error");
      }
      showDesktopNotification("SEAT LOCKED AT CHECKOUT!", `${seatSummary} — ${res.theatre || ""} (${res.showtime || ""})`);
      return;
    }

    if (res.status === "NO_ACCEPTABLE_SEATS") {
      scheduleNextPoll(config, cycleToken, res.detail || "Show open, no acceptable adjacent seats");
      return;
    }

    scheduleNextPoll(config, cycleToken, res.detail || "Show not open yet");
  }

  async function runPollCycle(cycleToken) {
    if (cycleToken !== activeCycleToken) return;
    const config = runtimeState.activeConfig || DEFAULT_CONFIG;
    runtimeState.pollCount += 1;
    const targetUrl = resolveInitialUrl(config);

    await syncState({
      status: "CHECKING",
      statusText: `Checking District (${targetUrl.includes("-MV") ? "movie page" : "movies index"})...`,
      nextPollAt: null
    });

    try {
      const tabId = await ensureWatcherTab(targetUrl);
      if (cycleToken !== activeCycleToken) return;
      await waitForTabComplete(tabId, 25000);
      if (cycleToken !== activeCycleToken) return;

      try {
        const res = await sendTabMessageWithRetry(tabId, {
          type: "RUN_POLL_STEP",
          config,
          citySlug: getCitySlugForRegion(config.region)
        });
        await handleContentResult(res, config, tabId, cycleToken, 0);
      } catch (stepErr) {
        if (cycleToken !== activeCycleToken) return;
        if (runtimeState.pendingShowMeta) {
          await appendLog("Showtime navigation detected — continuing seat selection on new route...", "info");
          await waitForTabComplete(tabId, 20000);
          if (cycleToken !== activeCycleToken) return;
          const seatRes = await sendTabMessageWithRetry(tabId, {
            type: "RUN_SEAT_STEP",
            config,
            showMeta: runtimeState.pendingShowMeta
          });
          runtimeState.pendingShowMeta = null;
          await handleContentResult(seatRes, config, tabId, cycleToken, 1);
        } else {
          throw stepErr;
        }
      }
    } catch (err) {
      if (cycleToken !== activeCycleToken) return;
      runtimeState.pendingShowMeta = null;
      const msg = err && err.message ? err.message : String(err);
      await appendLog(`Poll #${runtimeState.pollCount} error: ${msg}`, "error");
      scheduleNextPoll(config, cycleToken, `Recovering from error (${msg})`);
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
        const cfg = Object.assign({}, DEFAULT_CONFIG, message.config || {});
        runtimeState.activeConfig = cfg;
        runtimeState.pollCount = 0;
        runtimeState.pendingShowMeta = null;

        await browser.storage.local.set({ watcherConfig: cfg });
        await appendLog(
          `Watcher started: "${cfg.movieNames}" | Date ${cfg.targetDate} ${cfg.targetMonthHint || ""} | ${cfg.preferredTime} (±${cfg.timeWindowMinutes}m) | ${cfg.showFormat} | ${cfg.seatCount} seat(s)`,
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
        await syncState({
          status: "IDLE",
          statusText: "Stopped by user",
          nextPollAt: null
        });
        await appendLog("Watcher stopped by user.", "warn");
        return { ok: true };
      })();
    }

    if (message.type === "TEST_ALARM") {
      return (async () => {
        const cfg = Object.assign({}, DEFAULT_CONFIG, message.config || {});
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

  // Reset transient running status cleanly on extension load
  syncState({
    status: "IDLE",
    statusText: "Ready — configure target and start watcher",
    tabId: null,
    pollCount: 0,
    nextPollAt: null
  });
}());

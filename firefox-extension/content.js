(function () {
  "use strict";

  const matcher = globalThis.DistrictMatcher;
  const scorer = globalThis.DistrictSeatScorer;
  const getCitySlugForRegion = globalThis.DistrictTheatres.getCitySlugForRegion;

  let stepBusy = false;

  const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

  async function waitFor(predicate, timeoutMs = 8000, intervalMs = 150) {
    const deadline = Date.now() + timeoutMs;
    while (Date.now() < deadline) {
      const value = predicate();
      if (value) return value;
      await sleep(intervalMs);
    }
    return predicate();
  }

  function detectCaptchaOrBlock() {
    const title = (document.title || "").toLowerCase();
    const bodyText = (document.body ? document.body.innerText : "").slice(0, 4000).toLowerCase();
    const url = (window.location.href || "").toLowerCase();

    if (title.includes("access denied") || bodyText.includes("errors.edgesuite.net") || bodyText.includes("reference #")) {
      return "EdgeSuite / Akamai Access Denied page detected";
    }
    if (
      title.includes("just a moment") ||
      bodyText.includes("verify you are human") ||
      bodyText.includes("checking your browser") ||
      document.querySelector('#cf-challenge-running, [class*="cf-turnstile"], iframe[src*="challenges.cloudflare.com"]')
    ) {
      return "Cloudflare / Turnstile verification detected";
    }
    if (document.querySelector('.g-recaptcha, .h-captcha, iframe[src*="recaptcha"], iframe[src*="hcaptcha"]')) {
      return "reCAPTCHA / hCaptcha challenge detected";
    }
    if (/unusual traffic|bot verification|complete the security check|enter captcha/.test(bodyText)) {
      return "Anti-bot verification text detected on page";
    }
    if (url.includes("/cdn-cgi/challenge")) {
      return "Cloudflare challenge URL detected";
    }
    return null;
  }

  function discoverMovieUrl(config) {
    const citySlug = getCitySlugForRegion(config.region);
    const links = Array.from(document.querySelectorAll('a[href*="/movies/"]'));
    for (const a of links) {
      const href = a.getAttribute("href") || "";
      if (!href.includes("-MV")) continue;
      const text = (a.innerText || "").replace(/\s+/g, " ").trim();
      if (
        matcher.matchMovieTitle(text, config.movieNames) ||
        matcher.matchMovieTitle(href.replace(/-/g, " "), config.movieNames)
      ) {
        let full = href.startsWith("http") ? href : `${window.location.origin}${href}`;
        if (!full.includes(`-in-${citySlug}-`) && full.includes("-movie-tickets-MV")) {
          full = full.replace("-movie-tickets-MV", `-movie-tickets-in-${citySlug}-MV`);
        } else if (!full.includes(`-in-${citySlug}-`) && full.includes("-movie-tickets-in-")) {
          full = full.replace(/-movie-tickets-in-[^/]+-MV/, `-movie-tickets-in-${citySlug}-MV`);
        }
        return full;
      }
    }
    return null;
  }

  function extractDates() {
    document.querySelectorAll("[data-ext-date-idx]").forEach((el) => el.removeAttribute("data-ext-date-idx"));
    const items = [];
    const seen = new Set();
    const nodes = document.querySelectorAll(
      'a[class*="cinemaDates" i], a[href*="fromdate="], [class*="movieDateText" i], [role="button"][data-date]'
    );
    nodes.forEach((el, idx) => {
      const r = el.getBoundingClientRect();
      if (r.width < 10 || r.height < 10) return;
      const text = (el.innerText || el.textContent || "").replace(/\s+/g, " ").trim();
      const href = el.getAttribute("href") || "";
      const cls = typeof el.className === "string" ? el.className : "";
      const key = `${text}::${href}`;
      if (seen.has(key)) return;
      seen.add(key);
      el.setAttribute("data-ext-date-idx", String(idx));
      items.push({
        dom_idx: idx,
        text,
        href,
        is_active: /active/i.test(cls) || el.getAttribute("aria-selected") === "true"
      });
    });
    return items;
  }

  function extractSessions() {
    document.querySelectorAll("[data-ext-show-idx]").forEach((el) => el.removeAttribute("data-ext-show-idx"));
    const candidates = [];
    let showIdx = 0;

    let rows = Array.from(document.querySelectorAll('li[class*="movieSessions" i]'));
    if (rows.length === 0) {
      const rawRows = Array.from(document.querySelectorAll("li, section, div")).filter((el) => {
        const txt = el.innerText || "";
        return (
          txt.length > 15 &&
          txt.length < 1800 &&
          /\d{1,2}:\d{2}\s*(AM|PM)/i.test(txt) &&
          /pvr|inox|cinepolis|ags|palazzo|sathyam|escape|luxe|galaxy|venus|vishnu|apsara|mall/i.test(txt)
        );
      });
      // Keep only leaf containers so outer wrappers never merge multiple theatres
      rows = rawRows.filter((el) => !rawRows.some((other) => other !== el && el.contains(other)));
    }

    const activeFormatPill = Array.from(
      document.querySelectorAll('[aria-selected="true"], [class*="active" i]')
    )
      .map((el) => (el.innerText || "").replace(/\s+/g, " ").trim())
      .find((t) => /^(imax\s*2d|imax\s*3d|2d|3d|4dx|mx4d|screenx|ice)$/i.test(t)) || "";

    const seenBlocks = new WeakSet();

    for (const row of rows) {
      const theatreLinks = Array.from(
        row.querySelectorAll('a[href*="-CD"], [class*="titleFlex" i] a, [class*="details" i] a, h2, h3')
      );
      const namedEl = theatreLinks.find((el) => (el.innerText || "").replace(/\s+/g, " ").trim().length > 0);
      const imgAlt = row.querySelector("img[alt]")?.getAttribute("alt") || "";
      const theatreName = ((namedEl ? namedEl.innerText : "") || imgAlt || (row.innerText || "").split("\n")[0] || "")
        .replace(/\s+/g, " ")
        .trim();

      let timeBlocks = Array.from(row.querySelectorAll('li[data-time-selection], li[class*="timeblock" i]'));
      if (timeBlocks.length === 0) {
        timeBlocks = Array.from(row.querySelectorAll('[role="button"], button, a')).filter((el) =>
          /^\s*\d{1,2}:\d{2}\s*(AM|PM)/i.test((el.innerText || "").trim())
        );
      }

      for (const block of timeBlocks) {
        if (seenBlocks.has(block)) continue;
        seenBlocks.add(block);

        const rawText = (block.innerText || "").replace(/\s+/g, " ").trim();
        const timeMatch = rawText.match(/\b(\d{1,2}:\d{2}\s*(?:AM|PM))\b/i);
        if (!timeMatch) continue;

        const timeText = timeMatch[1].toUpperCase();
        let formatText = rawText.replace(timeMatch[0], "").replace(/\s+/g, " ").trim();
        if (!formatText) {
          formatText =
            block.getAttribute("data-format") ||
            block.getAttribute("aria-label")?.replace(timeMatch[0], "").trim() ||
            activeFormatPill ||
            "";
        }
        const cls = typeof block.className === "string" ? block.className : "";
        const style = window.getComputedStyle(block);
        const disabled =
          block.hasAttribute("disabled") ||
          block.getAttribute("aria-disabled") === "true" ||
          /disable|sold|unavailable|housefull/i.test(cls) ||
          style.pointerEvents === "none" ||
          style.cursor === "not-allowed";

        block.setAttribute("data-ext-show-idx", String(showIdx));
        candidates.push({
          dom_index: showIdx,
          theatre_name: theatreName,
          time_text: timeText,
          format_text: formatText,
          status_text: rawText,
          is_available: !disabled,
          href: block.getAttribute("href") || null
        });
        showIdx++;
      }
    }

    return candidates;
  }

  function extractSeatsSnapshot() {
    document.querySelectorAll("[data-ext-seat-id]").forEach((el) => el.removeAttribute("data-ext-seat-id"));

    const isVisible = (el) => {
      if (!el) return false;
      const style = window.getComputedStyle(el);
      if (!style || style.display === "none" || style.visibility === "hidden" || parseFloat(style.opacity || "1") === 0) {
        return false;
      }
      const r = el.getBoundingClientRect();
      return r.width > 4 && r.height > 4;
    };

    let screen = null;
    const screenKeywords = /screen\s*(this\s*way|here)?/i;
    const screenCandidates = Array.from(document.querySelectorAll("div, span, p, text, svg, header, footer")).filter((el) => {
      if (!isVisible(el)) return false;
      const txt = (el.innerText || el.textContent || "").replace(/\s+/g, " ").trim();
      if (!txt || txt.length > 45) return false;
      return screenKeywords.test(txt) || /all\s*eyes\s*this\s*way/i.test(txt);
    });

    if (screenCandidates.length > 0) {
      screenCandidates.sort((a, b) => {
        const ra = a.getBoundingClientRect();
        const rb = b.getBoundingClientRect();
        return ra.width * ra.height - rb.width * rb.height;
      });
      const sr = screenCandidates[0].getBoundingClientRect();
      screen = {
        x: sr.left + window.scrollX,
        y: sr.top + window.scrollY,
        width: sr.width,
        height: sr.height,
        position: "top"
      };
    }

    const tierHeaderRegex = /\b(recliners?|vip|box|royal|prime|classic|executive|club|normal|gold|silver|platinum|elite|imax|lounge|balcony)\b/i;
    const tierHeaders = [];
    const seenHeaderTexts = new Set();
    const mapRoot = document.querySelector('[class*="seatLayoutContainer" i], [class*="seatLayoutWrap" i]') || document.body;

    mapRoot.querySelectorAll("h1, h2, h3, h4, h5, p, span, div").forEach((el) => {
      if (!isVisible(el)) return;
      if (el.closest('[class*="seatDiv" i], [class*="legend" i], [class*="headerWrap" i]')) return;
      if (el.children.length > 3) return;
      const txt = (el.innerText || el.textContent || "").replace(/\s+/g, " ").trim();
      if (!txt || txt.length > 75) return;
      if (!tierHeaderRegex.test(txt)) return;
      if (/^(available|selected|booked|sold|occupied)$/i.test(txt)) return;
      const rect = el.getBoundingClientRect();
      const absY = rect.top + window.scrollY;
      const key = `${Math.round(absY)}:${txt}`;
      if (!seenHeaderTexts.has(key)) {
        seenHeaderTexts.add(key);
        tierHeaders.push({ y: absY, text: txt });
      }
    });
    tierHeaders.sort((a, b) => a.y - b.y);

    const rawNodesSet = new Set();
    const primarySelectors = [
      '[class*="seatDiv" i] > span',
      'span.available[role="button"]',
      'span[id="available-seat"]',
      '[aria-label*="seat" i]',
      '[data-testid*="seat" i]',
      "[data-seat-id]",
      'button[aria-label*="row" i]',
      "svg rect[data-seat]",
      "svg g[data-seat]"
    ];
    primarySelectors.forEach((sel) => {
      try {
        mapRoot.querySelectorAll(sel).forEach((el) => rawNodesSet.add(el));
      } catch (_) {}
    });

    if (rawNodesSet.size < 10) {
      mapRoot.querySelectorAll('button, [role="button"], span[data-seat], div[data-seat]').forEach((el) => {
        if (!isVisible(el)) return;
        const r = el.getBoundingClientRect();
        if (r.width >= 10 && r.width <= 60 && r.height >= 10 && r.height <= 60) {
          rawNodesSet.add(el);
        }
      });
    }

    const allNodes = Array.from(rawNodesSet).filter((el) => {
      if (!isVisible(el)) return false;
      const cls = typeof el.className === "string" ? el.className : (el.getAttribute("class") || "");
      if (/\bblank\b|__blank\b|noPointerEvent|tooltipWrap|unavailableIcon|legend/i.test(cls)) {
        return false;
      }
      if (el.closest('[class*="Legend" i]')) return false;
      const r = el.getBoundingClientRect();
      return r.width >= 10 && r.height >= 10 && r.width <= 80 && r.height <= 80;
    });

    const nodeSet = new Set(allNodes);
    const seatNodes = allNodes.filter((el) => {
      let cur = el.parentElement;
      while (cur && cur !== mapRoot) {
        if (nodeSet.has(cur)) return false;
        cur = cur.parentElement;
      }
      return true;
    });

    const seats = [];
    let idx = 0;

    for (const el of seatNodes) {
      const r = el.getBoundingClientRect();
      const absX = r.left + window.scrollX;
      const absY = r.top + window.scrollY;
      const style = window.getComputedStyle(el);

      const ariaLabel = el.getAttribute("aria-label") || "";
      const titleAttr = el.getAttribute("title") || "";
      const dataSeat = el.getAttribute("data-seat") || el.getAttribute("data-seat-id") || el.getAttribute("data-id") || "";
      const dataRow = el.getAttribute("data-row") || el.closest("[data-row]")?.getAttribute("data-row") || "";
      const dataTier =
        el.getAttribute("data-tier") ||
        el.getAttribute("data-category") ||
        el.closest("[data-tier],[data-category]")?.getAttribute("data-tier") ||
        el.closest("[data-category]")?.getAttribute("data-category") ||
        "";

      const labelChild = el.querySelector("label");
      const textLabel = ((labelChild ? labelChild.innerText : el.innerText) || el.textContent || "")
        .replace(/\s+/g, " ")
        .trim();
      const classStr = typeof el.className === "string" ? el.className : (el.getAttribute("class") || "");
      const disabledAttr =
        el.hasAttribute("disabled") || el.getAttribute("aria-disabled") === "true" || el.getAttribute("data-disabled") === "true";
      const dataStatus = (el.getAttribute("data-status") || el.getAttribute("data-state") || "").toLowerCase();

      const unavailableRegex = /\b(unavailable|booked|sold|occupied|disabled|disable|blocked|locked|reserved)\b/i;
      const availableRegex = /\b(available|open|vacant|free)\b/i;

      let isAvailable = false;
      if (disabledAttr) {
        isAvailable = false;
      } else if (
        unavailableRegex.test(ariaLabel) ||
        unavailableRegex.test(dataStatus) ||
        /disable|unavailable|booked|occupied/i.test(classStr)
      ) {
        isAvailable = false;
      } else if (style.pointerEvents === "none") {
        isAvailable = false;
      } else if (
        availableRegex.test(ariaLabel) ||
        availableRegex.test(dataStatus) ||
        /\bavailable\b/i.test(classStr) ||
        el.id === "available-seat"
      ) {
        isAvailable = true;
      } else if (style.cursor === "pointer" && (el.getAttribute("role") === "button" || el.tagName.toLowerCase() === "button")) {
        isAvailable = true;
      }

      let rowLabel = dataRow;
      if (!rowLabel) {
        const ariaRowMatch = ariaLabel.match(/\brow\s+([A-Z]{1,3})\b/i);
        if (ariaRowMatch) rowLabel = ariaRowMatch[1].toUpperCase();
      }
      if (!rowLabel) {
        const li = el.closest("li");
        const rowNameEl = li ? li.querySelector('[class*="seatName" i], [class*="row-name" i], [class*="rowLabel" i]') : null;
        if (rowNameEl) rowLabel = (rowNameEl.innerText || "").trim().toUpperCase();
      }
      if (!rowLabel) {
        const m = (textLabel || dataSeat).match(/^([A-Z]{1,2})[-:]?\d{1,2}$/);
        if (m) rowLabel = m[1];
      }

      let tierLabel = dataTier;
      if (!tierLabel) {
        const ariaTierMatch = ariaLabel.match(/\bclass\s+([^,]+)/i);
        if (ariaTierMatch) tierLabel = ariaTierMatch[1].trim();
      }
      if (!tierLabel && tierHeaders.length > 0) {
        let bestHeader = null;
        for (const h of tierHeaders) {
          if (h.y <= absY + 8) bestHeader = h;
          else break;
        }
        if (bestHeader) tierLabel = bestHeader.text;
      }

      let displayLabel = textLabel;
      if (rowLabel && /^\d{1,2}$/.test(textLabel)) {
        displayLabel = `${rowLabel}${textLabel}`;
      } else if (!displayLabel) {
        const colMatch = ariaLabel.match(/\bcolumn\s+(\d{1,2})\b/i);
        if (rowLabel && colMatch) displayLabel = `${rowLabel}-col${colMatch[1]}`;
        else displayLabel = dataSeat || ariaLabel || `S${idx}`;
      }

      const semanticAttrs = [ariaLabel, titleAttr, dataStatus, dataTier].filter(Boolean).join(" ");
      const domId = `ext-seat-${idx++}`;
      el.setAttribute("data-ext-seat-id", domId);

      seats.push({
        dom_id: domId,
        label: displayLabel,
        x: absX,
        y: absY,
        width: r.width,
        height: r.height,
        is_available: isAvailable,
        row_label: rowLabel,
        tier_label: tierLabel,
        semantic_attrs: semanticAttrs
      });
    }

    return { screen, seats, url: window.location.href };
  }

  async function handleOptionalSeatCountPrompt(seatCount) {
    const hasPrompt =
      /how many seats|select seats/i.test(document.body?.innerText || "") &&
      !document.querySelector('span.available[role="button"], span[id="available-seat"], [aria-label*="seat" i]');
    if (!hasPrompt) return;

    const targetNum = String(seatCount);
    const numBtn = Array.from(document.querySelectorAll('button, [role="button"], li, span')).find(
      (el) => (el.innerText || "").trim() === targetNum
    );
    if (numBtn) {
      numBtn.click();
      await sleep(120);
    }

    const proceedBtn = Array.from(document.querySelectorAll('button, [role="button"]')).find((el) =>
      /^(select seats|proceed|continue)$/i.test((el.innerText || "").replace(/\s+/g, " ").trim())
    );
    if (proceedBtn) {
      proceedBtn.click();
    }
  }

  async function proceedToCheckoutStop() {
    const proceedBtn = await waitFor(() => {
      const btns = Array.from(document.querySelectorAll('button, [role="button"]'));
      return btns.find((b) => {
        const txt = (b.innerText || "").replace(/\s+/g, " ").trim();
        if (!txt || b.hasAttribute("disabled") || b.getAttribute("aria-disabled") === "true") return false;
        return /\b(proceed|book|continue)\b/i.test(txt) && !/pay|upi|card|wallet|netbanking/i.test(txt);
      });
    }, 5000, 120);

    if (!proceedBtn) {
      return { ok: false, reason: "Proceed button not visible after selecting seat(s)." };
    }
    proceedBtn.click();

    const deadline = Date.now() + 12000;
    while (Date.now() < deadline) {
      const captcha = detectCaptchaOrBlock();
      if (captcha) return { captcha };

      const url = window.location.href || "";
      const text = (document.body?.innerText || "").toLowerCase();
      if (/log\s*in\s*or\s*sign\s*up|send otp via/i.test(text)) {
        return { loginRequired: true };
      }

      const isCheckoutUrl = /checkout|payment|order|summary|review/i.test(url);
      const hasCheckoutUi = /order summary|payment options|upi|debit|credit card|pay ₹|complete booking|time left|minutes? remaining/i.test(text);

      const acceptOrSkip = Array.from(document.querySelectorAll("button")).find((b) => {
        const t = (b.innerText || "").replace(/\s+/g, " ").trim().toLowerCase();
        if (/pay|upi|card|wallet|netbanking|confirm payment|place order/.test(t)) return false;
        return /^(accept|i agree|agree|skip|no thanks|skip & continue|proceed to pay)$/.test(t);
      });

      if ((isCheckoutUrl || hasCheckoutUi) && !acceptOrSkip) {
        return { ok: true, checkoutUrl: url };
      }
      if (acceptOrSkip) {
        acceptOrSkip.click();
        await sleep(250);
        continue;
      }
      if (isCheckoutUrl || hasCheckoutUi) {
        return { ok: true, checkoutUrl: url };
      }
      await sleep(150);
    }

    return { ok: false, reason: `Timed out waiting for checkout confirmation (${window.location.href}).` };
  }

  async function completeSeatSelectionAndCheckout(config, showMeta) {
    const ready = await waitFor(() => {
      if (detectCaptchaOrBlock()) return "CAPTCHA";
      if (document.querySelector('span.available[role="button"], span[id="available-seat"], [aria-label*="seat" i], [class*="seatDiv" i] > span')) {
        return "SEATS";
      }
      if (/how many seats/i.test(document.body?.innerText || "")) return "PROMPT";
      return null;
    }, 12000, 150);

    if (ready === "CAPTCHA") {
      return { status: "CAPTCHA", reason: detectCaptchaOrBlock(), url: window.location.href };
    }

    if (ready === "PROMPT") {
      await handleOptionalSeatCountPrompt(config.seatCount);
      const loadedAfterPrompt = await waitFor(() => {
        if (detectCaptchaOrBlock()) return "CAPTCHA";
        if (document.querySelector('span.available[role="button"], span[id="available-seat"], [aria-label*="seat" i], [class*="seatDiv" i] > span')) {
          return "SEATS";
        }
        return null;
      }, 10000, 150);
      if (loadedAfterPrompt === "CAPTCHA") {
        return { status: "CAPTCHA", reason: detectCaptchaOrBlock(), url: window.location.href };
      }
    }

    const hasSeatNodes = await waitFor(
      () => document.querySelector('span.available[role="button"], span[id="available-seat"], [aria-label*="seat" i], [class*="seatDiv" i] > span'),
      4000,
      150
    );
    if (!hasSeatNodes) {
      return { status: "NOT_OPEN_YET", detail: "Seat map did not render yet after clicking showtime" };
    }

    const snapshot = extractSeatsSnapshot();
    const seatRes = scorer.selectBestSeatGroup(
      snapshot.seats,
      config.seatCount,
      { excludedTiers: config.excludedTiers || ["Box", "VIP", "Recliner"] },
      snapshot.screen
    );

    if (!seatRes.winner) {
      return {
        status: "NO_ACCEPTABLE_SEATS",
        detail: `Show ${showMeta.showtime || ""} open, but no ${config.seatCount} adjacent non-wall/non-excluded seat(s) available (avail=${seatRes.availableSeatsSeen})`
      };
    }

    // Click all N winning seats cleanly
    for (const s of seatRes.winner.seats) {
      const el = document.querySelector(`[data-ext-seat-id="${s.dom_id}"]`);
      if (!el) {
        return { status: "NO_ACCEPTABLE_SEATS", detail: `Selected seat DOM element ${s.label} disappeared` };
      }
      el.scrollIntoView({ behavior: "instant", block: "center", inline: "center" });
      el.click();
      await sleep(35);
    }

    const checkoutOutcome = await proceedToCheckoutStop();
    if (checkoutOutcome.captcha) {
      return { status: "CAPTCHA", reason: checkoutOutcome.captcha, url: window.location.href };
    }
    if (checkoutOutcome.loginRequired) {
      return { status: "LOGIN_REQUIRED", url: window.location.href, seatLabel: seatRes.winner.labelSummary };
    }
    if (!checkoutOutcome.ok) {
      return { status: "NOT_OPEN_YET", detail: checkoutOutcome.reason };
    }

    return {
      status: "SEAT_LOCKED",
      movie: showMeta.movie || "",
      theatre: showMeta.theatre || "",
      dateLabel: showMeta.dateLabel || "",
      showtime: showMeta.showtime || "",
      format: showMeta.format || config.showFormat,
      seats: seatRes.winner.labels,
      seatLabel: seatRes.winner.labelSummary,
      tierLabel: seatRes.winner.tierLabel,
      zone: seatRes.winner.zoneName,
      checkoutUrl: checkoutOutcome.checkoutUrl || window.location.href
    };
  }

  async function runPollStep(config) {
    const captchaInitial = detectCaptchaOrBlock();
    if (captchaInitial) {
      return { status: "CAPTCHA", reason: captchaInitial, url: window.location.href };
    }

    // Wait briefly for District SPA hydration
    await waitFor(() => {
      if (detectCaptchaOrBlock()) return true;
      if (document.querySelector('a[class*="cinemaDates" i], a[href*="fromdate="], [class*="movieDateText" i], li[class*="movieSessions" i]')) {
        return true;
      }
      if (/\/movies\/?$/i.test(window.location.pathname) && document.querySelector('a[href*="-MV"]')) {
        return true;
      }
      return false;
    }, 7500, 150);

    const captchaPostHydrate = detectCaptchaOrBlock();
    if (captchaPostHydrate) {
      return { status: "CAPTCHA", reason: captchaPostHydrate, url: window.location.href };
    }

    // If we're on a movie listing index rather than a -MV movie page, discover the movie link
    const isMovieDetailUrl = /-MV\d+/i.test(window.location.href);
    const hasDatesOrSessions = Boolean(
      document.querySelector('a[class*="cinemaDates" i], a[href*="fromdate="], [class*="movieDateText" i], li[class*="movieSessions" i]')
    );
    if (!isMovieDetailUrl && !hasDatesOrSessions) {
      const discovered = discoverMovieUrl(config);
      if (discovered && discovered !== window.location.href) {
        return { status: "NAVIGATE", url: discovered, detail: "Discovered matching movie page" };
      }
      return { status: "NOT_OPEN_YET", detail: "Movie not listed on District yet" };
    }

    const h1Text = (document.querySelector("h1")?.innerText || document.title || "").trim();
    const dates = extractDates();
    if (dates.length === 0) {
      return { status: "NOT_OPEN_YET", detail: "Bookings/date tabs not open yet" };
    }

    const matchedDate = dates.find(
      (p) =>
        matcher.matchDateLabel(p.text, config.targetDate, config.targetMonthHint) ||
        (p.href && matcher.matchDateLabel(p.href, config.targetDate, config.targetMonthHint))
    );

    if (!matchedDate) {
      return {
        status: "NOT_OPEN_YET",
        detail: `Date ${config.targetDate} not open yet (visible: ${dates.slice(0, 5).map((d) => d.text).join(", ")})`
      };
    }

    if (!matchedDate.is_active) {
      if (matchedDate.href && matchedDate.href.includes("fromdate=")) {
        const nextUrl = matchedDate.href.startsWith("http")
          ? matchedDate.href
          : `${window.location.origin}${matchedDate.href}`;
        if (nextUrl !== window.location.href) {
          return { status: "NAVIGATE", url: nextUrl, detail: `Switching to date ${matchedDate.text}` };
        }
      }
      const dateEl = document.querySelector(`[data-ext-date-idx="${matchedDate.dom_idx}"]`);
      if (dateEl) {
        dateEl.click();
        await waitFor(
          () => detectCaptchaOrBlock() || document.querySelector('li[class*="movieSessions" i], [data-time-selection]'),
          7500,
          150
        );
      }
    }

    const captchaAfterDate = detectCaptchaOrBlock();
    if (captchaAfterDate) {
      return { status: "CAPTCHA", reason: captchaAfterDate, url: window.location.href };
    }

    const candidates = extractSessions();
    if (candidates.length === 0) {
      return { status: "NOT_OPEN_YET", detail: `Date ${matchedDate.text} open, no showtimes listed yet` };
    }

    const ranked = matcher.matchAndRankShowtimes(candidates, config);
    if (ranked.length === 0) {
      return {
        status: "NOT_OPEN_YET",
        detail: `Date ${matchedDate.text} open (${candidates.length} slots), no match for selected theatre/format/${config.preferredTime}`
      };
    }

    const bestShow = ranked[0].candidate;
    const showMeta = {
      movie: h1Text || matcher.parseCommaList(config.movieNames)[0] || "Ticket",
      theatre: bestShow.theatre_name,
      dateLabel: matchedDate.text,
      showtime: bestShow.time_text,
      format: bestShow.format_text || config.showFormat
    };

    const showEl = document.querySelector(`[data-ext-show-idx="${bestShow.dom_index}"]`);
    if (!showEl) {
      return { status: "NOT_OPEN_YET", detail: "Matched showtime element vanished before click" };
    }

    const anchor = showEl.tagName.toLowerCase() === "a" ? showEl : showEl.querySelector("a[href]");
    const rawHref = anchor ? anchor.getAttribute("href") : "";
    if (rawHref && !rawHref.startsWith("#") && !rawHref.startsWith("javascript:")) {
      const targetUrl = rawHref.startsWith("http") ? rawHref : `${window.location.origin}${rawHref}`;
      return {
        status: "SEAT_MAP_NAVIGATING",
        url: targetUrl,
        showMeta
      };
    }

    try {
      await browser.runtime.sendMessage({ type: "SHOWTIME_CLICKED", showMeta });
    } catch (_) {}

    const preClickUrl = window.location.href;
    showEl.scrollIntoView({ behavior: "instant", block: "center" });
    showEl.click();

    // Wait briefly to see whether clicking triggered an SPA seat-map view
    await sleep(250);
    if (window.location.href !== preClickUrl && !document.querySelector('span.available[role="button"], [aria-label*="seat" i]')) {
      await sleep(300);
    }

    return completeSeatSelectionAndCheckout(config, showMeta);
  }

  browser.runtime.onMessage.addListener((message) => {
    if (!message || !message.type) return undefined;

    if (message.type === "RUN_POLL_STEP") {
      if (stepBusy) return Promise.resolve({ status: "NOT_OPEN_YET", detail: "Step already in progress" });
      stepBusy = true;
      return runPollStep(message.config).finally(() => {
        stepBusy = false;
      });
    }

    if (message.type === "RUN_SEAT_STEP") {
      if (stepBusy) return Promise.resolve({ status: "NOT_OPEN_YET", detail: "Step already in progress" });
      stepBusy = true;
      return completeSeatSelectionAndCheckout(message.config, message.showMeta || {}).finally(() => {
        stepBusy = false;
      });
    }

    return undefined;
  });
}());

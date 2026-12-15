(function (root, factory) {
  if (typeof module === "object" && module.exports) {
    module.exports = factory(
      require("./lib/theatres.js"),
      require("./lib/matcher.js"),
      require("./lib/seat_scorer.js"),
      require("./lib/hold_hygiene.js")
    );
  } else {
    root.DistrictContent = factory(
      root.DistrictTheatres,
      root.DistrictMatcher,
      root.DistrictSeatScorer,
      root.DistrictHoldHygiene
    );
  }
}(typeof globalThis !== "undefined" ? globalThis : this, function (theatresMod, matcher, scorer, holdHygiene) {
  "use strict";

  const rewriteMovieUrlForCity = theatresMod.rewriteMovieUrlForCity;
  const getCitySlugForRegion = theatresMod.getCitySlugForRegion;

  const DATE_NODE_SELECTOR =
    'a[class*="cinemaDates" i], a[href*="fromdate="], a[href*="date="], [class*="movieDateText" i], [role="button"][data-date], [data-date]';
  const SESSION_ROW_SELECTOR =
    'li[class*="movieSessions" i], [class*="cinemaSession" i], [class*="theatreSession" i], [data-cinema-id], [data-theatre-id]';
  const SEAT_NODE_SELECTOR =
    'span.available[role="button"], span[id="available-seat"], [aria-label*="seat" i], [class*="seatDiv" i] > span, [class*="seatDiv" i] > button';

  const CORE_FORMAT_TOKEN_RE = /\b(imax\s*2d|imax\s*3d|imax|4dx|mx4d|screenx|ice|pxl|p\[xl\]|ms\s*infinity|infinity\s*vision|3d|2d)\b/i;
  const STATUS_NOISE_RE = /\b(sold\s*out|house\s*full|housefull|filling\s*fast|fast\s*filling|almost\s*full|available|unavailable|disabled|booking\s*closed)\b/gi;
  const TIME_TOKEN_RE = /\b(\d{1,2}:\d{2}\s*(?:AM|PM))\b/i;
  const TIME_TOKEN_GLOBAL_RE = /\b\d{1,2}:\d{2}\s*(?:AM|PM)\b/gi;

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

  function cleanSpace(text) {
    return String(text || "").replace(/\s+/g, " ").trim();
  }

  function isVisible(el) {
    if (!el) return false;
    const style = window.getComputedStyle(el);
    if (!style || style.display === "none" || style.visibility === "hidden" || parseFloat(style.opacity || "1") === 0) {
      return false;
    }
    const r = el.getBoundingClientRect();
    return r.width > 4 && r.height > 4;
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
      title.includes("attention required") ||
      bodyText.includes("verify you are human") ||
      bodyText.includes("checking your browser") ||
      document.querySelector('#cf-challenge-running, [class*="cf-turnstile"], iframe[src*="challenges.cloudflare.com"]')
    ) {
      return "Cloudflare / Turnstile verification detected";
    }
    const visibleCaptchaIframe = Array.from(
      document.querySelectorAll('.g-recaptcha, .h-captcha, iframe[src*="recaptcha/api2/bframe"], iframe[src*="hcaptcha"]')
    ).some((el) => {
      const r = el.getBoundingClientRect();
      return r.width > 60 && r.height > 60;
    });
    if (visibleCaptchaIframe) {
      return "reCAPTCHA / hCaptcha challenge detected";
    }
    if (/unusual traffic|bot verification|complete the security check|enter captcha/.test(bodyText)) {
      return "Anti-bot verification text detected on page";
    }
    if (url.includes("/cdn-cgi/challenge") || url.includes("cf-chl")) {
      return "Cloudflare challenge URL detected";
    }
    return null;
  }

  function detectTransientPageError() {
    const bodyText = cleanSpace(document.body ? (document.body.innerText || document.body.textContent || "") : "").toLowerCase();
    const title = cleanSpace(document.title || "").toLowerCase();
    const combined = `${title} ${bodyText}`.trim();
    if (/\b(429\s*too\s*many\s*requests|too\s*many\s*requests|rate\s*limit(?:ed|\s+exceeded)|403\s*forbidden)\b/i.test(combined)) {
      return {
        reason: "Rate-limit / HTTP 403/429 page detected",
        isRateLimit: true,
        isEmptyHydration: false
      };
    }

    const hasInteractiveOrContent = Boolean(
      document.querySelector(`${DATE_NODE_SELECTOR}, ${SESSION_ROW_SELECTOR}, a[href*="-MV"], h1, h2, button, a`)
    );
    if (!hasInteractiveOrContent && bodyText.length < 30) {
      return {
        reason: "Empty or incomplete page hydration",
        isRateLimit: false,
        isEmptyHydration: true
      };
    }
    return null;
  }

  function extractCheckoutHoldSeconds() {
    const candidates = [];
    const nodes = document.querySelectorAll("div, span, p, time, strong, b, small, label, h1, h2, h3, h4");
    for (const el of nodes) {
      if (!isVisible(el)) continue;
      const text = cleanSpace(el.innerText || el.textContent);
      if (!text || text.length > 200) continue;
      candidates.push({ el, text });
    }
    candidates.sort((a, b) => a.text.length - b.text.length);

    for (const item of candidates) {
      const secs = holdHygiene.parseHoldCountdownSeconds(item.text);
      if (secs !== null) {
        return secs;
      }
    }

    if (document.body) {
      const bodyText = cleanSpace(document.body.innerText || document.body.textContent);
      if (bodyText) {
        return holdHygiene.parseHoldCountdownSeconds(bodyText);
      }
    }
    return null;
  }

  function checkCheckoutHoldState(options = {}) {
    const captcha = detectCaptchaOrBlock();
    if (captcha) {
      return {
        state: "CAPTCHA",
        reason: captcha,
        url: window.location.href || "",
        detectedHoldSeconds: null
      };
    }

    const url = window.location.href || "";
    const bodyText = cleanSpace(document.body ? (document.body.innerText || document.body.textContent || "") : "");
    const detectedHoldSeconds = extractCheckoutHoldSeconds();
    const evaluated = holdHygiene.evaluateCheckoutHoldState({
      url,
      bodyText,
      nowMs: Date.now(),
      holdDeadlineAtMs: options.holdDeadlineAtMs ?? null,
      initialCheckoutUrl: options.initialCheckoutUrl || ""
    });

    return {
      state: evaluated.state,
      reason: evaluated.reason,
      url,
      detectedHoldSeconds
    };
  }

  function discoverMovieUrl(config, overrideCitySlug) {
    const citySlug = overrideCitySlug || getCitySlugForRegion(config.region);
    const links = Array.from(document.querySelectorAll('a[href*="/movies/"]'));
    for (const a of links) {
      const href = a.getAttribute("href") || "";
      if (!href.includes("-MV")) continue;
      const imgAlt = a.querySelector("img[alt]") ? a.querySelector("img[alt]").getAttribute("alt") : "";
      const candidateText = cleanSpace(
        [a.innerText, a.getAttribute("aria-label"), imgAlt].filter(Boolean).join(" ")
      );
      if (
        matcher.matchMovieTitle(candidateText, config.movieNames) ||
        matcher.matchMovieTitle(href.replace(/-/g, " "), config.movieNames)
      ) {
        const full = href.startsWith("http") ? href : new URL(href, window.location.origin).href;
        return rewriteMovieUrlForCity(full, citySlug);
      }
    }
    return null;
  }

  function detectTransientPageError() {
    const bodyText = cleanSpace(document.body ? (document.body.innerText || document.body.textContent || "") : "").toLowerCase();
    const title = cleanSpace(document.title || "").toLowerCase();
    const combined = `${title} ${bodyText}`.trim();
    if (/\b(429\s*too\s*many\s*requests|too\s*many\s*requests|rate\s*limit(?:ed|\s+exceeded)|403\s*forbidden)\b/i.test(combined)) {
      return {
        reason: "Rate-limit / HTTP 403/429 page detected",
        isRateLimit: true,
        isEmptyHydration: false
      };
    }

    const hasInteractiveOrContent = Boolean(
      document.querySelector(`${DATE_NODE_SELECTOR}, ${SESSION_ROW_SELECTOR}, a[href*="-MV"], h1, h2, button, a`)
    );
    if (!hasInteractiveOrContent && bodyText.length < 30) {
      return {
        reason: "Empty or incomplete page hydration",
        isRateLimit: false,
        isEmptyHydration: true
      };
    }
    return null;
  }

  function extractCheckoutHoldSeconds() {
    const candidates = [];
    const nodes = document.querySelectorAll("div, span, p, time, strong, b, small, label, h1, h2, h3, h4");
    for (const el of nodes) {
      if (!isVisible(el)) continue;
      const text = cleanSpace(el.innerText || el.textContent);
      if (!text || text.length > 200) continue;
      candidates.push({ el, text });
    }
    candidates.sort((a, b) => a.text.length - b.text.length);

    for (const item of candidates) {
      const secs = holdHygiene.parseHoldCountdownSeconds(item.text);
      if (secs !== null) {
        return secs;
      }
    }

    if (document.body) {
      const bodyText = cleanSpace(document.body.innerText || document.body.textContent);
      if (bodyText) {
        return holdHygiene.parseHoldCountdownSeconds(bodyText);
      }
    }
    return null;
  }

  function checkCheckoutHoldState(options = {}) {
    const captcha = detectCaptchaOrBlock();
    if (captcha) {
      return {
        state: "CAPTCHA",
        reason: captcha,
        url: window.location.href || "",
        detectedHoldSeconds: null
      };
    }

    const url = window.location.href || "";
    const bodyText = cleanSpace(document.body ? (document.body.innerText || document.body.textContent || "") : "");
    const detectedHoldSeconds = extractCheckoutHoldSeconds();
    const evaluated = holdHygiene.evaluateCheckoutHoldState({
      url,
      bodyText,
      nowMs: Date.now(),
      holdDeadlineAtMs: options.holdDeadlineAtMs ?? null,
      initialCheckoutUrl: options.initialCheckoutUrl || ""
    });

    return {
      state: evaluated.state,
      reason: evaluated.reason,
      url,
      detectedHoldSeconds
    };
  }

  function extractDates() {
    document.querySelectorAll("[data-ext-date-idx]").forEach((el) => el.removeAttribute("data-ext-date-idx"));
    const candidates = Array.from(document.querySelectorAll(DATE_NODE_SELECTOR)).filter((el) => {
      const r = el.getBoundingClientRect();
      return r.width >= 10 && r.height >= 10;
    });

    // Deduplicate nested nodes (e.g. a[class*=cinemaDates] containing span[class*=movieDateText])
    const candidateSet = new Set(candidates);
    const outerNodes = candidates.filter((el) => {
      let cur = el.parentElement;
      while (cur) {
        if (candidateSet.has(cur)) return false;
        cur = cur.parentElement;
      }
      return true;
    });

    const items = [];
    const seen = new Set();
    const currentUrl = window.location.href || "";

    outerNodes.forEach((el, idx) => {
      const text = cleanSpace(el.innerText || el.textContent || el.getAttribute("data-date"));
      const href = el.getAttribute("href") || "";
      const cls = typeof el.className === "string" ? el.className : "";
      const key = `${text}::${href}`;
      if (!text || seen.has(key)) return;
      seen.add(key);

      const fromDateMatch = href.match(/fromdate=([^&]+)/i);
      const urlHasDate = Boolean(fromDateMatch && currentUrl.includes(`fromdate=${fromDateMatch[1]}`));
      const isActive =
        urlHasDate ||
        /\b(active|selected|current)\b/i.test(cls) ||
        /active/i.test(cls) ||
        el.getAttribute("aria-selected") === "true" ||
        el.getAttribute("aria-current") === "date" ||
        el.getAttribute("aria-current") === "true" ||
        el.getAttribute("data-active") === "true";

      el.setAttribute("data-ext-date-idx", String(idx));
      items.push({
        dom_idx: idx,
        text,
        href,
        is_active: isActive
      });
    });
    return items;
  }

  function findTheatreSessionRows() {
    let rows = Array.from(document.querySelectorAll(SESSION_ROW_SELECTOR));
    if (rows.length > 0) {
      const rowSet = new Set(rows);
      return rows.filter((el) => {
        let cur = el.parentElement;
        while (cur) {
          if (rowSet.has(cur)) return false;
          cur = cur.parentElement;
        }
        return true;
      });
    }

    const rawRows = Array.from(document.querySelectorAll("li, section, div")).filter((el) => {
      const txt = el.innerText || "";
      if (txt.length <= 15 || txt.length >= 2200) return false;
      if (!TIME_TOKEN_RE.test(txt)) return false;
      const cinemaLinks = new Set(
        Array.from(el.querySelectorAll('a[href*="-CD"]')).map((a) => a.getAttribute("href") || "")
      );
      if (cinemaLinks.size > 1) return false;
      const hasVenueHeader = Boolean(
        cinemaLinks.size === 1 ||
        el.querySelector('h2, h3, h4, [class*="cinema" i], [class*="theatre" i], [class*="venue" i]') ||
        /pvr|inox|cinepolis|ags|palazzo|sathyam|escape|luxe|galaxy|venus|vishnu|apsara|rohini|broadway|sangam|vettri|kasi|mall|cinemas|theatre/i.test(txt)
      );
      return hasVenueHeader;
    });
    return rawRows.filter((el) => !rawRows.some((other) => other !== el && el.contains(other)));
  }

  function extractTheatreName(row) {
    const selectors = [
      'a[href*="-CD"]',
      '[class*="cinemaName" i]',
      '[class*="theatreName" i]',
      '[class*="venueName" i]',
      '[class*="cinemaTitle" i]',
      '[class*="titleFlex" i] a',
      '[class*="details" i] a',
      "h2",
      "h3",
      "h4"
    ];
    for (const sel of selectors) {
      const matches = Array.from(row.querySelectorAll(sel));
      for (const el of matches) {
        if (TIME_TOKEN_RE.test(el.innerText || "")) continue;
        const txt = cleanSpace(el.innerText);
        if (txt && !/^(info|directions|m-ticket|cancel)$/i.test(txt)) {
          return txt;
        }
      }
    }

    const imgAlt = cleanSpace(row.querySelector("img[alt]")?.getAttribute("alt"));
    const lines = String(row.innerText || "")
      .split(/\n+/)
      .map((l) => cleanSpace(l))
      .filter((l) => l && !TIME_TOKEN_RE.test(l) && !/^(info|m-ticket|food|cancel)/i.test(l));
    return lines[0] || imgAlt || "";
  }

  function findShowtimeBlocks(row) {
    let blocks = Array.from(
      row.querySelectorAll('[data-time-selection], [class*="timeblock" i], [class*="showTime" i], [class*="sessionTime" i]')
    );
    if (blocks.length === 0) {
      blocks = Array.from(row.querySelectorAll('[role="button"], button, a')).filter((el) => {
        const txt = cleanSpace(el.innerText);
        const matches = txt.match(TIME_TOKEN_GLOBAL_RE) || [];
        return matches.length === 1 && /^\d{1,2}:\d{2}\s*(AM|PM)/i.test(txt);
      });
    }

    const singleTimeBlocks = blocks.filter((el) => {
      const txt = cleanSpace(el.innerText);
      const matches = txt.match(TIME_TOKEN_GLOBAL_RE) || [];
      return matches.length === 1;
    });

    const blockSet = new Set(singleTimeBlocks);
    return singleTimeBlocks.filter((el) => {
      // Keep the outermost clickable single-time block (ignore inner child spans/divs)
      let cur = el.parentElement;
      while (cur && cur !== row) {
        if (blockSet.has(cur)) return false;
        cur = cur.parentElement;
      }
      return true;
    });
  }

  function detectActiveFormatPill() {
    const candidates = Array.from(
      document.querySelectorAll('[aria-selected="true"], [aria-pressed="true"], [class*="active" i], [class*="selected" i]')
    );
    for (const el of candidates) {
      if (el.closest(SESSION_ROW_SELECTOR)) continue;
      const txt = cleanSpace(el.innerText);
      if (!txt || txt.length > 40 || TIME_TOKEN_RE.test(txt)) continue;
      const m = txt.match(CORE_FORMAT_TOKEN_RE);
      if (m) return m[1].toUpperCase().replace(/\s+/g, " ");
    }
    return "";
  }

  function findLocalFormatContext(block, row) {
    const directAttr = cleanSpace(block.getAttribute("data-format"));
    if (directAttr) return directAttr;

    const closestWithAttr = block.closest("[data-format]");
    if (closestWithAttr && row.contains(closestWithAttr)) {
      const attrVal = cleanSpace(closestWithAttr.getAttribute("data-format"));
      if (attrVal) return attrVal;
    }

    // Look for a format header inside the same theatre row directly preceding this block
    const formatHeaders = Array.from(
      row.querySelectorAll('[class*="format" i], [class*="dimension" i], [class*="screenType" i], h4, h5, span, div, p')
    ).filter((el) => {
      if (el.contains(block) || TIME_TOKEN_RE.test(el.innerText || "")) return false;
      const txt = cleanSpace(el.innerText);
      return txt.length > 0 && txt.length <= 32 && CORE_FORMAT_TOKEN_RE.test(txt);
    });

    if (formatHeaders.length > 0) {
      let best = null;
      for (const hdr of formatHeaders) {
        const rel = hdr.compareDocumentPosition(block);
        if (rel & Node.DOCUMENT_POSITION_FOLLOWING) {
          best = cleanSpace(hdr.innerText);
        }
      }
      if (best) return best;
    }

    return "";
  }

  function resolveFormatText(block, row, timeMatch, activeFormatPill) {
    const rawWithoutTime = cleanSpace(
      cleanSpace(block.innerText).replace(timeMatch[0], "").replace(STATUS_NOISE_RE, "")
    );
    if (CORE_FORMAT_TOKEN_RE.test(rawWithoutTime)) {
      return rawWithoutTime;
    }

    const ariaWithoutTime = cleanSpace(
      (block.getAttribute("aria-label") || "").replace(timeMatch[0], "").replace(STATUS_NOISE_RE, "")
    );
    if (CORE_FORMAT_TOKEN_RE.test(ariaWithoutTime)) {
      return [ariaWithoutTime, rawWithoutTime].filter(Boolean).join(" ").trim();
    }

    const localFormat = findLocalFormatContext(block, row);
    const contextFormat = localFormat || activeFormatPill || "";
    if (contextFormat) {
      return cleanSpace([contextFormat, rawWithoutTime].filter(Boolean).join(" "));
    }

    return rawWithoutTime;
  }

  function isShowtimeBlockDisabled(block) {
    const cls = typeof block.className === "string" ? block.className : "";
    const style = window.getComputedStyle(block);
    return (
      block.hasAttribute("disabled") ||
      block.getAttribute("aria-disabled") === "true" ||
      /disable|sold|unavailable|housefull/i.test(cls) ||
      style.pointerEvents === "none" ||
      style.cursor === "not-allowed"
    );
  }

  function extractSessions() {
    document.querySelectorAll("[data-ext-show-idx]").forEach((el) => el.removeAttribute("data-ext-show-idx"));
    const candidates = [];
    let showIdx = 0;

    const rows = findTheatreSessionRows();
    const activeFormatPill = detectActiveFormatPill();
    const seenBlocks = new WeakSet();

    for (const row of rows) {
      const theatreName = extractTheatreName(row);
      const timeBlocks = findShowtimeBlocks(row);

      for (const block of timeBlocks) {
        if (seenBlocks.has(block)) continue;
        seenBlocks.add(block);

        const rawText = cleanSpace(block.innerText);
        const timeMatch = rawText.match(TIME_TOKEN_RE);
        if (!timeMatch) continue;

        const timeText = timeMatch[1].toUpperCase();
        const formatText = resolveFormatText(block, row, timeMatch, activeFormatPill);
        const anchor = block.tagName.toLowerCase() === "a" ? block : block.querySelector("a[href]");

        block.setAttribute("data-ext-show-idx", String(showIdx));
        candidates.push({
          dom_index: showIdx,
          theatre_name: theatreName,
          time_text: timeText,
          format_text: formatText,
          status_text: rawText,
          is_available: !isShowtimeBlockDisabled(block),
          href: (anchor && anchor.getAttribute("href")) || block.getAttribute("href") || null
        });
        showIdx++;
      }
    }

    return candidates;
  }

  function detectScreenBounds() {
    const screenKeywords = /screen\s*(this\s*way|here)?/i;
    const screenCandidates = Array.from(document.querySelectorAll("div, span, p, text, svg, header, footer")).filter((el) => {
      if (!isVisible(el)) return false;
      const txt = cleanSpace(el.innerText || el.textContent);
      if (!txt || txt.length > 45) return false;
      return screenKeywords.test(txt) || /all\s*eyes\s*this\s*way/i.test(txt);
    });
    if (screenCandidates.length === 0) return null;

    screenCandidates.sort((a, b) => {
      const ra = a.getBoundingClientRect();
      const rb = b.getBoundingClientRect();
      return ra.width * ra.height - rb.width * rb.height;
    });
    const sr = screenCandidates[0].getBoundingClientRect();
    return {
      x: sr.left + window.scrollX,
      y: sr.top + window.scrollY,
      width: sr.width,
      height: sr.height,
      position: "top"
    };
  }

  function collectTierHeaders(mapRoot) {
    const tierHeaderRegex = /\b(recliners?|vip|box|royal|prime|classic|executive|club|normal|gold|silver|platinum|elite|imax|lounge|balcony)\b/i;
    const tierHeaders = [];
    const seenHeaderTexts = new Set();

    mapRoot.querySelectorAll("h1, h2, h3, h4, h5, p, span, div").forEach((el) => {
      if (!isVisible(el)) return;
      if (el.closest('[class*="seatDiv" i], [class*="legend" i], [class*="headerWrap" i]')) return;
      if (el.children.length > 3) return;
      const txt = cleanSpace(el.innerText || el.textContent);
      if (!txt || txt.length > 75 || !tierHeaderRegex.test(txt)) return;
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
    return tierHeaders;
  }

  function collectSeatNodes(mapRoot) {
    const rawNodesSet = new Set();
    const primarySelectors = [
      '[class*="seatDiv" i] > span',
      '[class*="seatDiv" i] > button',
      '[class*="seatCell" i]',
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
      } catch (err) {
        console.warn("[DistrictWatcher] Seat selector failed:", sel, err);
      }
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
    return allNodes.filter((el) => {
      let cur = el.parentElement;
      while (cur && cur !== mapRoot) {
        if (nodeSet.has(cur)) return false;
        cur = cur.parentElement;
      }
      return true;
    });
  }

  function parseSeatNode(el, tierHeaders, idx) {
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
    const textLabel = cleanSpace((labelChild ? labelChild.innerText : el.innerText) || el.textContent);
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
      /disable|unavailable|booked|occupied|sold|blocked|reserved/i.test(classStr)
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
      if (rowNameEl) rowLabel = cleanSpace(rowNameEl.innerText).toUpperCase();
    }
    if (!rowLabel) {
      const m = (textLabel || dataSeat).match(/^([A-Za-z]{1,2})[-:]?\d{1,3}$/);
      if (m) rowLabel = m[1].toUpperCase();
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
    if (rowLabel && /^\d{1,3}$/.test(textLabel)) {
      displayLabel = `${rowLabel}${textLabel}`;
    } else if (!displayLabel) {
      const colMatch = ariaLabel.match(/\bcolumn\s+(\d{1,3})\b/i);
      if (rowLabel && colMatch) displayLabel = `${rowLabel}-col${colMatch[1]}`;
      else displayLabel = dataSeat || ariaLabel || `S${idx}`;
    }

    const semanticAttrs = [ariaLabel, titleAttr, dataStatus, dataTier].filter(Boolean).join(" ");
    const domId = `ext-seat-${idx}`;
    el.setAttribute("data-ext-seat-id", domId);

    return {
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
    };
  }

  function extractSeatsSnapshot() {
    document.querySelectorAll("[data-ext-seat-id]").forEach((el) => el.removeAttribute("data-ext-seat-id"));
    const mapRoot = document.querySelector('[class*="seatLayoutContainer" i], [class*="seatLayoutWrap" i]') || document.body;
    const screen = detectScreenBounds();
    const tierHeaders = collectTierHeaders(mapRoot);
    const seatNodes = collectSeatNodes(mapRoot);
    const seats = seatNodes.map((el, idx) => parseSeatNode(el, tierHeaders, idx));
    return { screen, seats, url: window.location.href };
  }

  function findSeatCountModal() {
    const promptRegex = /how many seats|number of seats|select\s+(?:no\.?\s*of\s*)?seats/i;
    const dialogs = Array.from(
      document.querySelectorAll('[role="dialog"], [class*="modal" i], [class*="popup" i], [class*="drawer" i]')
    );
    for (const dlg of dialogs) {
      if (isVisible(dlg) && promptRegex.test(dlg.innerText || "")) {
        return dlg;
      }
    }
    if (
      promptRegex.test(document.body?.innerText || "") &&
      !document.querySelector(SEAT_NODE_SELECTOR)
    ) {
      return document.body;
    }
    return null;
  }

  function detectTransientPageError() {
    const bodyText = cleanSpace(document.body ? (document.body.innerText || document.body.textContent || "") : "").toLowerCase();
    const title = cleanSpace(document.title || "").toLowerCase();
    const combined = `${title} ${bodyText}`.trim();
    if (/\b(429\s*too\s*many\s*requests|too\s*many\s*requests|rate\s*limit(?:ed|\s+exceeded)|403\s*forbidden)\b/i.test(combined)) {
      return {
        reason: "Rate-limit / HTTP 403/429 page detected",
        isRateLimit: true,
        isEmptyHydration: false
      };
    }

    const hasInteractiveOrContent = Boolean(
      document.querySelector(`${DATE_NODE_SELECTOR}, ${SESSION_ROW_SELECTOR}, a[href*="-MV"], h1, h2, button, a`)
    );
    if (!hasInteractiveOrContent && bodyText.length < 30) {
      return {
        reason: "Empty or incomplete page hydration",
        isRateLimit: false,
        isEmptyHydration: true
      };
    }
    return null;
  }

  function extractCheckoutHoldSeconds() {
    const candidates = [];
    const nodes = document.querySelectorAll("div, span, p, time, strong, b, small, label, h1, h2, h3, h4");
    for (const el of nodes) {
      if (!isVisible(el)) continue;
      const text = cleanSpace(el.innerText || el.textContent);
      if (!text || text.length > 200) continue;
      candidates.push({ el, text });
    }
    candidates.sort((a, b) => a.text.length - b.text.length);

    for (const item of candidates) {
      const secs = holdHygiene.parseHoldCountdownSeconds(item.text);
      if (secs !== null) {
        return secs;
      }
    }

    if (document.body) {
      const bodyText = cleanSpace(document.body.innerText || document.body.textContent);
      if (bodyText) {
        return holdHygiene.parseHoldCountdownSeconds(bodyText);
      }
    }
    return null;
  }

  function checkCheckoutHoldState(options = {}) {
    const captcha = detectCaptchaOrBlock();
    if (captcha) {
      return {
        state: "CAPTCHA",
        reason: captcha,
        url: window.location.href || "",
        detectedHoldSeconds: null
      };
    }

    const url = window.location.href || "";
    const bodyText = cleanSpace(document.body ? (document.body.innerText || document.body.textContent || "") : "");
    const detectedHoldSeconds = extractCheckoutHoldSeconds();
    const evaluated = holdHygiene.evaluateCheckoutHoldState({
      url,
      bodyText,
      nowMs: Date.now(),
      holdDeadlineAtMs: options.holdDeadlineAtMs ?? null,
      initialCheckoutUrl: options.initialCheckoutUrl || ""
    });

    return {
      state: evaluated.state,
      reason: evaluated.reason,
      url,
      detectedHoldSeconds
    };
  }

  async function handleOptionalSeatCountPrompt(seatCount) {
    const scope = findSeatCountModal();
    if (!scope) return false;

    const targetNum = String(seatCount);
    const numBtn = Array.from(scope.querySelectorAll('button, [role="button"], li, span')).find(
      (el) => isVisible(el) && cleanSpace(el.innerText) === targetNum
    );
    if (numBtn) {
      numBtn.click();
      await sleep(120);
    }

    const proceedBtn = Array.from(scope.querySelectorAll('button, [role="button"]')).find(
      (el) => isVisible(el) && /^(select seats|proceed|continue|confirm)$/i.test(cleanSpace(el.innerText))
    );
    if (proceedBtn) {
      proceedBtn.click();
    }
    return true;
  }

  function isSeatSelected(el) {
    if (!el) return false;
    if (el.getAttribute("aria-selected") === "true" || el.getAttribute("aria-pressed") === "true") {
      return true;
    }
    const status = (el.getAttribute("data-status") || el.getAttribute("data-state") || "").toLowerCase();
    if (status === "selected") return true;
    const cls = typeof el.className === "string" ? el.className : (el.getAttribute("class") || "");
    if (/selected/i.test(cls) && !/unselected|deselected/i.test(cls)) {
      return true;
    }
    const aria = el.getAttribute("aria-label") || "";
    return /\bselected\b/i.test(aria) && !/\bunavailable\b/i.test(aria);
  }

  async function clickWinningSeats(winnerSeats) {
    for (const s of winnerSeats) {
      const el = document.querySelector(`[data-ext-seat-id="${s.dom_id}"]`);
      if (!el) {
        return { ok: false, reason: `Selected seat DOM element ${s.label} disappeared` };
      }
      if (!isSeatSelected(el)) {
        el.scrollIntoView({ behavior: "instant", block: "center", inline: "center" });
        el.click();
        await sleep(50);
      }
    }

    // Verify all intended seats registered selection; retry once if District dropped a click
    for (const s of winnerSeats) {
      const el = document.querySelector(`[data-ext-seat-id="${s.dom_id}"]`);
      if (el && !isSeatSelected(el)) {
        el.click();
        await sleep(50);
      }
    }
    return { ok: true };
  }

  function detectSeatMapError(text) {
    const match = text.match(
      /(cannot leave a single|single\s*(?:vacant\s*)?seat|seats?\s*(?:are\s*)?no longer available|already\s*booked|maximum\s*\d+\s*seats)/i
    );
    return match ? match[0] : null;
  }

  async function proceedToCheckoutStop() {
    const proceedBtn = await waitFor(() => {
      const btns = Array.from(document.querySelectorAll('button, [role="button"]'));
      return btns.find((b) => {
        if (!isVisible(b)) return false;
        const style = window.getComputedStyle(b);
        if (style.pointerEvents === "none" || b.hasAttribute("disabled") || b.getAttribute("aria-disabled") === "true") {
          return false;
        }
        const txt = cleanSpace(b.innerText);
        if (!txt) return false;
        return /\b(proceed|book|continue)\b/i.test(txt) && !/pay|upi|card|wallet|netbanking/i.test(txt);
      });
    }, 5000, 120);

    if (!proceedBtn) {
      return { ok: false, reason: "Proceed button not visible or disabled after selecting seat(s)." };
    }
    proceedBtn.click();

    const clickedInterstitials = new WeakSet();
    const deadline = Date.now() + 12000;
    while (Date.now() < deadline) {
      const captcha = detectCaptchaOrBlock();
      if (captcha) return { captcha };

      const url = window.location.href || "";
      const text = (document.body?.innerText || "").toLowerCase();
      if (/log\s*in\s*or\s*sign\s*up|send otp via/i.test(text)) {
        return { loginRequired: true };
      }

      const inlineErr = detectSeatMapError(text);
      const isCheckoutUrl = /checkout|payment|order|summary|review/i.test(url);
      if (inlineErr && !isCheckoutUrl) {
        return { ok: false, reason: `Seat selection rejected by District: ${inlineErr}` };
      }

      const hasCheckoutUi = /order summary|payment options|upi|debit|credit card|pay ₹|complete booking|time left|minutes? remaining/i.test(text);

      const acceptOrSkip = Array.from(document.querySelectorAll("button")).find((b) => {
        if (clickedInterstitials.has(b) || !isVisible(b)) return false;
        const t = cleanSpace(b.innerText).toLowerCase();
        if (/pay|upi|card|wallet|netbanking|confirm payment|place order/.test(t)) return false;
        return /^(accept|i agree|agree|skip|no thanks|skip & continue)$/.test(t);
      });

      if ((isCheckoutUrl || hasCheckoutUi) && !acceptOrSkip) {
        return { ok: true, checkoutUrl: url };
      }
      if (acceptOrSkip) {
        clickedInterstitials.add(acceptOrSkip);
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
      if (findSeatCountModal()) return "PROMPT";
      if (document.querySelector(SEAT_NODE_SELECTOR)) return "SEATS";
      return null;
    }, 12000, 150);

    if (ready === "CAPTCHA") {
      return { status: "CAPTCHA", reason: detectCaptchaOrBlock(), url: window.location.href };
    }

    if (ready === "PROMPT") {
      await handleOptionalSeatCountPrompt(config.seatCount);
      const loadedAfterPrompt = await waitFor(() => {
        if (detectCaptchaOrBlock()) return "CAPTCHA";
        if (document.querySelector(SEAT_NODE_SELECTOR) && !findSeatCountModal()) return "SEATS";
        return null;
      }, 10000, 150);
      if (loadedAfterPrompt === "CAPTCHA") {
        return { status: "CAPTCHA", reason: detectCaptchaOrBlock(), url: window.location.href };
      }
    }

    const hasSeatNodes = await waitFor(
      () => document.querySelector(SEAT_NODE_SELECTOR),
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

    const clickOutcome = await clickWinningSeats(seatRes.winner.seats);
    if (!clickOutcome.ok) {
      return { status: "NO_ACCEPTABLE_SEATS", detail: clickOutcome.reason };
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

    const detectedHoldSeconds = extractCheckoutHoldSeconds();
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
      checkoutUrl: checkoutOutcome.checkoutUrl || window.location.href,
      detectedHoldSeconds
    };
  }

  async function tryActivateFormatFilterTab(requiredFormat) {
    const normReq = matcher.normalizeText(requiredFormat);
    if (!normReq || normReq === "any" || normReq === "all") return false;

    const sessionRows = findTheatreSessionRows();
    const isInsideSessionRow = (el) => sessionRows.some((row) => row.contains(el));

    const pillCandidates = Array.from(
      document.querySelectorAll('button, [role="tab"], [role="button"], li, span')
    ).filter((el) => {
      if (!isVisible(el) || el.closest(SESSION_ROW_SELECTOR) || isInsideSessionRow(el)) return false;
      const txt = cleanSpace(el.innerText);
      if (!txt || txt.length > 35 || TIME_TOKEN_RE.test(txt)) return false;
      if (!CORE_FORMAT_TOKEN_RE.test(txt)) return false;
      const cls = typeof el.className === "string" ? el.className : "";
      const alreadyActive =
        el.getAttribute("aria-selected") === "true" ||
        el.getAttribute("aria-pressed") === "true" ||
        /\b(active|selected)\b/i.test(cls);
      return !alreadyActive && matcher.matchFormat(txt, requiredFormat);
    });

    if (pillCandidates.length === 0) return false;
    pillCandidates[0].click();
    await sleep(350);
    return true;
  }

  function buildPatternObservation(movieTitle, dates, activeDateText, sessions) {
    const safeDates = (dates || []).map((d) => ({
      text: d.text,
      href: d.href || "",
      is_active: Boolean(d.is_active)
    }));
    const resolvedActive =
      activeDateText ||
      (safeDates.find((d) => d.is_active) || safeDates[0] || {}).text ||
      "";
    const sessionsByDate = {};
    if (resolvedActive && Array.isArray(sessions)) {
      sessionsByDate[resolvedActive] = sessions.map((s) => ({
        theatre_name: s.theatre_name,
        time_text: s.time_text,
        format_text: s.format_text,
        status_text: s.status_text,
        is_available: s.is_available,
        href: s.href || null
      }));
    }
    return {
      movieTitle: movieTitle || "",
      movieUrl: window.location.href || "",
      dates: safeDates,
      activeDateText: resolvedActive,
      sessionsByDate
    };
  }

  async function runPollStep(config, targetCitySlug, options = {}) {
    const softRefresh = Boolean(options && options.softRefresh);
    const captchaInitial = detectCaptchaOrBlock();
    if (captchaInitial) {
      return { status: "CAPTCHA", reason: captchaInitial, url: window.location.href };
    }

    // Wait briefly for District SPA hydration
    await waitFor(() => {
      if (detectCaptchaOrBlock()) return true;
      const transientNow = detectTransientPageError();
      if (transientNow && transientNow.isRateLimit) return true;
      if (document.querySelector(`${DATE_NODE_SELECTOR}, ${SESSION_ROW_SELECTOR}`)) {
        return true;
      }
      if (/\/movies\/?$/i.test(window.location.pathname) && document.querySelector('a[href*="-MV"]')) {
        return true;
      }
      return false;
    }, softRefresh ? 2500 : 7500, 150);

    const captchaPostHydrate = detectCaptchaOrBlock();
    if (captchaPostHydrate) {
      return { status: "CAPTCHA", reason: captchaPostHydrate, url: window.location.href };
    }

    const transientErr = detectTransientPageError();
    if (transientErr) {
      return {
        status: "TRANSIENT_ERROR",
        reason: transientErr.reason,
        isRateLimit: transientErr.isRateLimit,
        isEmptyHydration: transientErr.isEmptyHydration,
        url: window.location.href
      };
    }

    const isMovieDetailUrl = /-MV\d+/i.test(window.location.href) && !/\/seat-layout\//i.test(window.location.href);
    const hasDatesOrSessions = Boolean(
      document.querySelector(`${DATE_NODE_SELECTOR}, ${SESSION_ROW_SELECTOR}`)
    );
    if (!isMovieDetailUrl && !hasDatesOrSessions) {
      if (softRefresh) {
        return { status: "SOFT_REFRESH_UNAVAILABLE", detail: "Not on movie detail page for soft refresh" };
      }
      const discovered = discoverMovieUrl(config, targetCitySlug);
      if (discovered && discovered !== window.location.href) {
        return { status: "NAVIGATE", url: discovered, detail: "Discovered matching movie page" };
      }
      return { status: "NOT_OPEN_YET", detail: "Movie not listed on District yet" };
    }

    const h1Text = cleanSpace(document.querySelector("h1")?.innerText || document.title || "");
    let dates = extractDates();
    if (dates.length === 0) {
      if (softRefresh) {
        return { status: "SOFT_REFRESH_UNAVAILABLE", detail: "No date tabs visible for soft refresh" };
      }
      return { status: "NOT_OPEN_YET", detail: "Bookings/date tabs not open yet" };
    }

    let matchedDate = dates.find(
      (p) =>
        matcher.matchDateLabel(p.text, config.targetDate, config.targetMonthHint) ||
        (p.href && matcher.matchDateLabel(p.href, config.targetDate, config.targetMonthHint))
    );

    if (softRefresh && (!matchedDate || matchedDate.is_active || !(matchedDate.href && matchedDate.href.includes("fromdate=")))) {
      const targetTab = matchedDate || dates.find((d) => d.is_active) || dates[dates.length - 1];
      const tabEl = targetTab ? document.querySelector(`[data-ext-date-idx="${targetTab.dom_idx}"]`) : null;
      if (tabEl) {
        tabEl.click();
        await sleep(350);
        await waitFor(
          () => detectCaptchaOrBlock() || document.querySelector(`${SESSION_ROW_SELECTOR}, [data-time-selection]`),
          3500,
          150
        );
        const captchaAfterSoft = detectCaptchaOrBlock();
        if (captchaAfterSoft) {
          return { status: "CAPTCHA", reason: captchaAfterSoft, url: window.location.href };
        }
        dates = extractDates();
        matchedDate = dates.find(
          (p) =>
            matcher.matchDateLabel(p.text, config.targetDate, config.targetMonthHint) ||
            (p.href && matcher.matchDateLabel(p.href, config.targetDate, config.targetMonthHint))
        );
      }
    }

    if (!matchedDate) {
      const visibleSessions = document.querySelector(SESSION_ROW_SELECTOR) ? extractSessions() : [];
      return {
        status: "NOT_OPEN_YET",
        usedSoftRefresh: softRefresh,
        detail: `Date ${config.targetDate} not open yet (visible: ${dates.slice(0, 5).map((d) => d.text).join(", ")})`,
        patternData: buildPatternObservation(h1Text, dates, "", visibleSessions)
      };
    }

    if (!matchedDate.is_active) {
      if (matchedDate.href && matchedDate.href.includes("fromdate=")) {
        const nextUrl = matchedDate.href.startsWith("http")
          ? matchedDate.href
          : new URL(matchedDate.href, window.location.origin).href;
        if (nextUrl !== window.location.href) {
          return { status: "NAVIGATE", url: nextUrl, detail: `Switching to date ${matchedDate.text}` };
        }
      }
      const dateEl = document.querySelector(`[data-ext-date-idx="${matchedDate.dom_idx}"]`);
      if (dateEl) {
        dateEl.click();
        await waitFor(
          () => detectCaptchaOrBlock() || document.querySelector(`${SESSION_ROW_SELECTOR}, [data-time-selection]`),
          7500,
          150
        );
      }
    }

    const captchaAfterDate = detectCaptchaOrBlock();
    if (captchaAfterDate) {
      return { status: "CAPTCHA", reason: captchaAfterDate, url: window.location.href };
    }

    let candidates = extractSessions();
    let ranked = candidates.length > 0 ? matcher.matchAndRankShowtimes(candidates, config) : [];

    // If District defaulted to another format filter tab (e.g. 2D instead of 3D/4DX/IMAX 2D), switch tab and retry once
    if (ranked.length === 0 && (await tryActivateFormatFilterTab(config.showFormat))) {
      candidates = extractSessions();
      ranked = candidates.length > 0 ? matcher.matchAndRankShowtimes(candidates, config) : [];
    }

    if (candidates.length === 0) {
      return {
        status: "NOT_OPEN_YET",
        usedSoftRefresh: softRefresh,
        detail: `Date ${matchedDate.text} open, no showtimes listed yet`,
        patternData: buildPatternObservation(h1Text, dates, matchedDate.text, candidates)
      };
    }

    if (ranked.length === 0) {
      return {
        status: "NOT_OPEN_YET",
        usedSoftRefresh: softRefresh,
        detail: `Date ${matchedDate.text} open (${candidates.length} slots), no match for selected theatre/${config.showFormat}/${config.preferredTime}`,
        patternData: buildPatternObservation(h1Text, dates, matchedDate.text, candidates)
      };
    }

    const patternData = buildPatternObservation(h1Text, dates, matchedDate.text, candidates);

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
      return { status: "NOT_OPEN_YET", detail: "Matched showtime element vanished before click", patternData };
    }

    const anchor = showEl.tagName.toLowerCase() === "a" ? showEl : showEl.querySelector("a[href]");
    const rawHref = anchor ? anchor.getAttribute("href") : "";
    if (rawHref && !rawHref.startsWith("#") && !rawHref.startsWith("javascript:")) {
      const targetUrl = rawHref.startsWith("http") ? rawHref : new URL(rawHref, window.location.origin).href;
      return {
        status: "SEAT_MAP_NAVIGATING",
        url: targetUrl,
        showMeta,
        patternData
      };
    }

    try {
      await browser.runtime.sendMessage({ type: "SHOWTIME_CLICKED", showMeta });
    } catch (err) {
      console.warn("[DistrictWatcher] Failed to notify background of SHOWTIME_CLICKED:", err);
    }

    const preClickUrl = window.location.href;
    showEl.scrollIntoView({ behavior: "instant", block: "center" });
    showEl.click();

    await sleep(250);
    if (window.location.href !== preClickUrl && !document.querySelector(SEAT_NODE_SELECTOR)) {
      await sleep(300);
    }

    const seatOutcome = await completeSeatSelectionAndCheckout(config, showMeta);
    if (seatOutcome && typeof seatOutcome === "object") {
      seatOutcome.patternData = patternData;
    }
    return seatOutcome;
  }

  if (typeof browser !== "undefined" && browser.runtime && browser.runtime.onMessage) {
    browser.runtime.onMessage.addListener((message) => {
      if (!message || !message.type) return undefined;

      if (message.type === "RUN_POLL_STEP") {
        if (stepBusy) return Promise.resolve({ status: "NOT_OPEN_YET", detail: "Step already in progress" });
        stepBusy = true;
        return runPollStep(message.config, message.citySlug, { softRefresh: Boolean(message.softRefresh) })
          .catch((err) => {
            console.error("[DistrictWatcher] RUN_POLL_STEP error:", err);
            return { status: "TRANSIENT_ERROR", reason: `Page scan error: ${err.message || err}` };
          })
          .finally(() => {
            stepBusy = false;
          });
      }

      if (message.type === "RUN_SEAT_STEP") {
        if (stepBusy) return Promise.resolve({ status: "NOT_OPEN_YET", detail: "Step already in progress" });
        stepBusy = true;
        return completeSeatSelectionAndCheckout(message.config, message.showMeta || {})
          .catch((err) => {
            console.error("[DistrictWatcher] RUN_SEAT_STEP error:", err);
            return { status: "TRANSIENT_ERROR", reason: `Seat step error: ${err.message || err}` };
          })
          .finally(() => {
            stepBusy = false;
          });
      }

      if (message.type === "CHECK_HOLD_STATE") {
        try {
          return Promise.resolve(checkCheckoutHoldState(message));
        } catch (err) {
          return Promise.resolve({
            state: "ACTIVE",
            reason: `Passive hold check error: ${err.message || err}`,
            url: window.location.href || "",
            detectedHoldSeconds: null
          });
        }
      }

      if (message.type === "PLAY_CHIME") {
        try {
          const Ctor = typeof AudioContext !== "undefined"
            ? AudioContext
            : (typeof webkitAudioContext !== "undefined" ? webkitAudioContext : null);
          if (typeof Ctor !== "function") {
            return Promise.resolve({ ok: false, played: false });
          }
          const ctx = new Ctor();
          const playNotes = () => {
            const freqs = [523.25, 659.25, 783.99, 1046.5];
            const base = ctx.currentTime || 0;
            for (let i = 0; i < freqs.length; i++) {
              const t = base + i * 0.11;
              const osc = ctx.createOscillator();
              const gain = ctx.createGain();
              osc.type = i === freqs.length - 1 ? "sine" : "triangle";
              osc.frequency.setValueAtTime(freqs[i], t);
              gain.gain.setValueAtTime(0.0001, t);
              gain.gain.linearRampToValueAtTime(0.22, t + 0.015);
              gain.gain.exponentialRampToValueAtTime(0.0001, t + 0.34);
              osc.connect(gain);
              gain.connect(ctx.destination);
              osc.start(t);
              osc.stop(t + 0.36);
            }
            const tmr = setTimeout(() => {
              try { ctx.close(); } catch (_) {}
            }, 1200);
            if (tmr && typeof tmr.unref === "function") tmr.unref();
          };
          if (ctx.state === "suspended" && typeof ctx.resume === "function") {
            return ctx.resume()
              .then(() => {
                if (ctx.state === "suspended") return { ok: false, played: false };
                playNotes();
                return { ok: true, played: true };
              })
              .catch(() => ({ ok: false, played: false }));
          }
          playNotes();
          return Promise.resolve({ ok: true, played: true });
        } catch (_) {
          return Promise.resolve({ ok: false, played: false });
        }
      }

      return undefined;
    });
  }

  return {
    detectCaptchaOrBlock,
    detectTransientPageError,
    extractCheckoutHoldSeconds,
    checkCheckoutHoldState,
    discoverMovieUrl,
    extractDates,
    extractSessions,
    extractSeatsSnapshot,
    handleOptionalSeatCountPrompt,
    isSeatSelected,
    proceedToCheckoutStop,
    completeSeatSelectionAndCheckout,
    runPollStep
  };
}));

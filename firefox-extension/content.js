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
  const MMSS_FAST_RE = /\d{1,2}:[0-5]\d/;
  const CHECKOUT_URL_RE = /(?:^|\/)(?:checkout|payments?|order-summary|booking-summary|review-booking)(?:\/|$|\?)/i;
  const NON_CHECKOUT_PATH_RE = /\/(?:seat-layout|movies)\//i;
  const CHECKOUT_UI_RE = /(?:order\s+summary|payment\s+options|complete\s+(?:your\s+)?booking|pay\s*₹|proceed\s+to\s+pay|time\s+left\s+to\s+complete)/i;
  const SKIP_TEXT_TAGS = new Set(["SCRIPT", "STYLE", "NOSCRIPT"]);
  const MAX_FALLBACK_SHOWTIME_CANDIDATES = 3;
  const MUTATION_COALESCE_MS = 16;

  let stepBusy = false;

  async function waitFor(predicate, timeoutMs = 8000, intervalMs = 50) {
    try {
      const immediate = predicate();
      if (immediate) return immediate;
    } catch (_) {
      // Ignore transient DOM evaluation error on initial check
    }

    const effTimeout = Math.max(0, Number(timeoutMs) || 0);
    if (effTimeout === 0) {
      return predicate();
    }
    const pollMs = Math.max(10, Math.min(Number(intervalMs) || 50, effTimeout));

    return new Promise((resolve) => {
      let settled = false;
      let observer = null;
      let intervalId = null;
      let timeoutId = null;
      let coalesceTimerId = null;
      let lastCheckMs = Date.now();

      function finish(value) {
        if (settled) return;
        settled = true;
        if (observer) {
          try { observer.disconnect(); } catch (_) {}
        }
        if (coalesceTimerId !== null) {
          clearTimeout(coalesceTimerId);
          coalesceTimerId = null;
        }
        if (intervalId !== null) clearInterval(intervalId);
        if (timeoutId !== null) clearTimeout(timeoutId);
        resolve(value);
      }

      function check() {
        if (settled) return;
        lastCheckMs = Date.now();
        try {
          const value = predicate();
          if (value) finish(value);
        } catch (_) {
          // Ignore transient errors while SPA mutates DOM
        }
      }

      function scheduleCoalescedCheck() {
        if (settled || coalesceTimerId !== null) return;
        const elapsed = Date.now() - lastCheckMs;
        if (elapsed >= MUTATION_COALESCE_MS) {
          check();
          return;
        }
        const waitMs = Math.max(0, MUTATION_COALESCE_MS - elapsed);
        coalesceTimerId = setTimeout(() => {
          coalesceTimerId = null;
          check();
        }, waitMs);
      }

      if (typeof MutationObserver === "function" && typeof document !== "undefined") {
        const target = document.documentElement || document.body;
        if (target) {
          try {
            observer = new MutationObserver(scheduleCoalescedCheck);
            observer.observe(target, {
              childList: true,
              subtree: true,
              attributes: true,
              characterData: true
            });
          } catch (_) {
            observer = null;
          }
        }
      }

      intervalId = setInterval(check, pollMs);
      timeoutId = setTimeout(() => {
        let finalVal = null;
        try {
          finalVal = predicate();
        } catch (_) {}
        finish(finalVal);
      }, effTimeout);
    });
  }

  function cleanSpace(text) {
    return String(text || "").replace(/\s+/g, " ").trim();
  }

  function pushTextChunk(parts, rawChunk, splitLines, state, maxChars) {
    const raw = String(rawChunk ?? "");
    if (!raw) return false;
    if (splitLines) {
      const lines = raw.split(/\n+/);
      for (const line of lines) {
        const cleaned = cleanSpace(line);
        if (!cleaned) continue;
        state.totalLen += (parts.length > 0 ? 1 : 0) + cleaned.length;
        parts.push(cleaned);
        if (maxChars > 0 && state.totalLen >= maxChars) return true;
      }
      return false;
    }
    const cleaned = cleanSpace(raw);
    if (!cleaned) return false;
    state.totalLen += (parts.length > 0 ? 1 : 0) + cleaned.length;
    parts.push(cleaned);
    return maxChars > 0 && state.totalLen >= maxChars;
  }

  function collectTextParts(el, { splitLines = false, maxChars = 0 } = {}) {
    if (!el) return [];
    const parts = [];
    const state = { totalLen: 0 };

    if (el.nodeType === 3) {
      pushTextChunk(parts, el.nodeValue !== undefined ? el.nodeValue : el.textContent, splitLines, state, maxChars);
      return parts;
    }
    if (el.nodeType === 1 && SKIP_TEXT_TAGS.has(String(el.tagName || "").toUpperCase())) {
      return parts;
    }

    if (el.childNodes && typeof el.childNodes.length === "number") {
      const stack = [];
      for (let i = el.childNodes.length - 1; i >= 0; i--) {
        stack.push(el.childNodes[i]);
      }
      while (stack.length > 0) {
        const node = stack.pop();
        if (!node) continue;
        const nt = node.nodeType;
        if (nt === 3) {
          const val = node.nodeValue !== undefined ? node.nodeValue : node.textContent;
          if (pushTextChunk(parts, val, splitLines, state, maxChars)) {
            break;
          }
        } else if (nt === 1) {
          const tag = String(node.tagName || "").toUpperCase();
          if (SKIP_TEXT_TAGS.has(tag)) continue;
          const children = node.childNodes;
          if (children && typeof children.length === "number") {
            for (let i = children.length - 1; i >= 0; i--) {
              stack.push(children[i]);
            }
          }
        }
      }
      return parts;
    }

    // Minimal Node mock fallback when childNodes is not implemented
    if (Array.isArray(el.children) && el.children.length > 0) {
      const own = String(el.innerText || el.textContent || "");
      if (cleanSpace(own)) {
        pushTextChunk(parts, own, splitLines, state, maxChars);
        return parts;
      }
      for (const ch of el.children) {
        const childParts = collectTextParts(ch, {
          splitLines,
          maxChars: maxChars > 0 ? Math.max(1, maxChars - state.totalLen) : 0
        });
        for (const cp of childParts) {
          state.totalLen += (parts.length > 0 ? 1 : 0) + cp.length;
          parts.push(cp);
          if (maxChars > 0 && state.totalLen >= maxChars) {
            return parts;
          }
        }
      }
      return parts;
    }

    pushTextChunk(parts, el.innerText || el.textContent || "", splitLines, state, maxChars);
    return parts;
  }

  function joinText(el, maxChars = 0) {
    return collectTextParts(el, { splitLines: false, maxChars })
      .join(" ")
      .replace(/(\d)\s*:\s*(?=\d)/g, "$1:");
  }

  function safeResolveUrl(rawHref) {
    const clean = String(rawHref || "").trim();
    if (!clean) return null;
    try {
      return /^https?:\/\//i.test(clean)
        ? new URL(clean).href
        : new URL(clean, window.location.origin).href;
    } catch (_) {
      return null;
    }
  }

  function getVisibleGeom(el) {
    if (!el) return null;
    const style = window.getComputedStyle(el);
    if (!style || style.display === "none" || style.visibility === "hidden" || parseFloat(style.opacity || "1") === 0) {
      return null;
    }
    const rect = el.getBoundingClientRect();
    if (rect.width <= 4 || rect.height <= 4) {
      return null;
    }
    return { rect, style };
  }

  function isVisible(el) {
    return getVisibleGeom(el) !== null;
  }

  function detectCaptchaOrBlock() {
    const title = (document.title || "").toLowerCase();
    const bodyText = joinText(document.body, 4000).slice(0, 4000).toLowerCase();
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
    const bodyText = joinText(document.body).toLowerCase();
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
      if (el.childNodes && typeof el.textContent === "string" && !MMSS_FAST_RE.test(el.textContent)) continue;
      const text = joinText(el, 205);
      if (!text || text.length > 200 || !MMSS_FAST_RE.test(text)) continue;
      if (!isVisible(el)) continue;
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
      const bodyText = joinText(document.body);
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
    const bodyText = joinText(document.body);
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
        [joinText(a), a.getAttribute("aria-label"), imgAlt].filter(Boolean).join(" ")
      );
      if (
        matcher.matchMovieTitle(candidateText, config.movieNames) ||
        matcher.matchMovieTitle(href.replace(/-/g, " "), config.movieNames)
      ) {
        const full = safeResolveUrl(href);
        if (!full) {
          continue;
        }
        if (theatresMod && typeof theatresMod.isDistrictUrl === "function" && !theatresMod.isDistrictUrl(full)) {
          continue;
        }
        return rewriteMovieUrlForCity(full, citySlug) || null;
      }
    }
    return null;
  }

  function extractDates() {
    // Pass 1: all DOM reads before any attribute writes to avoid layout thrash
    const oldMarked = Array.from(document.querySelectorAll("[data-ext-date-idx]"));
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
    const pendingWrites = [];
    const seen = new Set();
    const currentUrl = window.location.href || "";

    outerNodes.forEach((el, idx) => {
      const text = joinText(el) || cleanSpace(el.getAttribute("data-date"));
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

      pendingWrites.push({ el, idx: String(idx) });
      items.push({
        dom_idx: idx,
        text,
        href,
        is_active: isActive
      });
    });

    // Pass 2: batched attribute writes
    for (const el of oldMarked) el.removeAttribute("data-ext-date-idx");
    for (const w of pendingWrites) w.el.setAttribute("data-ext-date-idx", w.idx);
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
      if (el.childNodes && typeof el.textContent === "string" && el.textContent.length <= 15) return false;
      const txt = joinText(el, 2205);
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
        const txt = joinText(el);
        if (!txt || TIME_TOKEN_RE.test(txt)) continue;
        if (!/^(info|directions|m-ticket|cancel)$/i.test(txt)) {
          return txt;
        }
      }
    }

    const imgAlt = cleanSpace(row.querySelector("img[alt]")?.getAttribute("alt"));
    const lines = collectTextParts(row, { splitLines: true })
      .filter((l) => l && !TIME_TOKEN_RE.test(l) && !/^(info|m-ticket|food|cancel)/i.test(l));
    return lines[0] || imgAlt || "";
  }

  function findShowtimeBlocks(row) {
    let blocks = Array.from(
      row.querySelectorAll('[data-time-selection], [class*="timeblock" i], [class*="showTime" i], [class*="sessionTime" i]')
    );
    if (blocks.length === 0) {
      blocks = Array.from(row.querySelectorAll('[role="button"], button, a')).filter((el) => {
        const txt = joinText(el);
        const matches = txt.match(TIME_TOKEN_GLOBAL_RE) || [];
        return matches.length === 1 && /^\d{1,2}:\d{2}\s*(AM|PM)/i.test(txt);
      });
    }

    const singleTimeBlocks = blocks.filter((el) => {
      const txt = joinText(el);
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
      const txt = joinText(el, 45);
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
    const formatHeaders = [];
    for (const el of row.querySelectorAll('[class*="format" i], [class*="dimension" i], [class*="screenType" i], h4, h5, span, div, p')) {
      if (el.contains(block)) continue;
      const txt = joinText(el, 40);
      if (!txt || txt.length > 32 || TIME_TOKEN_RE.test(txt) || !CORE_FORMAT_TOKEN_RE.test(txt)) continue;
      formatHeaders.push({ el, txt });
    }

    if (formatHeaders.length > 0) {
      let best = null;
      for (const hdr of formatHeaders) {
        const rel = hdr.el.compareDocumentPosition(block);
        if (rel & Node.DOCUMENT_POSITION_FOLLOWING) {
          best = hdr.txt;
        }
      }
      if (best) return best;
    }

    return "";
  }

  function dedupeFormatTokens(text) {
    const cleaned = cleanSpace(text);
    if (!cleaned) return "";
    const seen = new Set();
    const out = [];
    for (const token of cleaned.split(" ")) {
      const key = token.toLowerCase();
      if (!seen.has(key)) {
        seen.add(key);
        out.push(token);
      }
    }
    return out.join(" ");
  }

  function resolveFormatText(block, row, timeMatch, activeFormatPill, precomputedText = null) {
    const baseText = precomputedText !== null ? precomputedText : joinText(block);
    const rawWithoutTime = dedupeFormatTokens(
      baseText.replace(timeMatch[0], "").replace(STATUS_NOISE_RE, "")
    );
    if (CORE_FORMAT_TOKEN_RE.test(rawWithoutTime)) {
      return rawWithoutTime;
    }

    const ariaWithoutTime = dedupeFormatTokens(
      (block.getAttribute("aria-label") || "").replace(timeMatch[0], "").replace(STATUS_NOISE_RE, "")
    );
    if (CORE_FORMAT_TOKEN_RE.test(ariaWithoutTime)) {
      return dedupeFormatTokens([ariaWithoutTime, rawWithoutTime].filter(Boolean).join(" "));
    }

    const localFormat = findLocalFormatContext(block, row);
    const contextFormat = localFormat || activeFormatPill || "";
    if (contextFormat) {
      return dedupeFormatTokens([contextFormat, rawWithoutTime].filter(Boolean).join(" "));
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
    // Pass 1: all DOM reads before any attribute writes to avoid layout thrash
    const oldMarked = Array.from(document.querySelectorAll("[data-ext-show-idx]"));
    const candidates = [];
    const pendingWrites = [];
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

        const rawText = joinText(block);
        const timeMatch = rawText.match(TIME_TOKEN_RE);
        if (!timeMatch) continue;

        const timeText = timeMatch[1].toUpperCase();
        const formatText = resolveFormatText(block, row, timeMatch, activeFormatPill, rawText);
        const anchor = block.tagName.toLowerCase() === "a" ? block : block.querySelector("a[href]");

        pendingWrites.push({ el: block, idx: String(showIdx) });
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

    // Pass 2: batched attribute writes
    for (const el of oldMarked) el.removeAttribute("data-ext-show-idx");
    for (const w of pendingWrites) w.el.setAttribute("data-ext-show-idx", w.idx);

    return candidates;
  }

  function detectScreenBounds() {
    const screenKeywords = /screen\s*(this\s*way|here)?/i;
    const screenCandidates = Array.from(document.querySelectorAll("div, span, p, text, svg, header, footer")).filter((el) => {
      const txt = joinText(el, 50);
      if (!txt || txt.length > 45) return false;
      if (!(screenKeywords.test(txt) || /all\s*eyes\s*this\s*way/i.test(txt))) return false;
      return isVisible(el);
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
      if (el.children.length > 3) return;
      const txt = joinText(el, 85);
      if (!txt || txt.length > 75 || !tierHeaderRegex.test(txt)) return;
      if (/^(available|selected|booked|sold|occupied)$/i.test(txt)) return;
      if (el.closest('[class*="seatDiv" i], [class*="legend" i], [class*="headerWrap" i]')) return;
      const geom = getVisibleGeom(el);
      if (!geom) return;
      const absY = geom.rect.top + window.scrollY;
      const key = `${Math.round(absY)}:${txt}`;
      if (!seenHeaderTexts.has(key)) {
        seenHeaderTexts.add(key);
        tierHeaders.push({ y: absY, text: txt });
      }
    });

    tierHeaders.sort((a, b) => a.y - b.y);
    return tierHeaders;
  }

  function collectSeatNodes(mapRoot, geomMap) {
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
        const geom = getVisibleGeom(el);
        if (!geom) return;
        const r = geom.rect;
        if (r.width >= 10 && r.width <= 60 && r.height >= 10 && r.height <= 60) {
          rawNodesSet.add(el);
          if (geomMap) geomMap.set(el, geom);
        }
      });
    }

    const blacklistRe = /\bblank\b|__blank\b|noPointerEvent|tooltipWrap|unavailableIcon|legend/i;
    const allNodes = Array.from(rawNodesSet).filter((el) => {
      const cls = typeof el.className === "string" ? el.className : (el.getAttribute("class") || "");
      if (blacklistRe.test(cls)) {
        return false;
      }
      if (el.closest('[class*="Legend" i]')) return false;
      let geom = geomMap ? geomMap.get(el) : null;
      if (!geom) {
        geom = getVisibleGeom(el);
        if (!geom) return false;
        if (geomMap) geomMap.set(el, geom);
      }
      const r = geom.rect;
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

  function parseSeatNode(el, tierHeaders, idx, cachedGeom, pendingWrites) {
    const geom = cachedGeom || { rect: el.getBoundingClientRect(), style: window.getComputedStyle(el) };
    const r = geom.rect;
    const absX = r.left + window.scrollX;
    const absY = r.top + window.scrollY;
    const style = geom.style;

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
    const textLabel = joinText(labelChild || el);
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
      if (rowNameEl) rowLabel = joinText(rowNameEl).toUpperCase();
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
    if (pendingWrites) {
      pendingWrites.push({ el, domId });
    } else {
      el.setAttribute("data-ext-seat-id", domId);
    }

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
    // Pass 1: all DOM reads before any attribute writes to avoid layout thrash
    const oldMarked = Array.from(document.querySelectorAll("[data-ext-seat-id]"));
    const mapRoot = document.querySelector('[class*="seatLayoutContainer" i], [class*="seatLayoutWrap" i]') || document.body;
    const screen = detectScreenBounds();
    const tierHeaders = collectTierHeaders(mapRoot);
    const geomMap = new WeakMap();
    const seatNodes = collectSeatNodes(mapRoot, geomMap);
    const pendingWrites = [];
    const seats = seatNodes.map((el, idx) => parseSeatNode(el, tierHeaders, idx, geomMap.get(el), pendingWrites));

    // Pass 2: batched attribute writes
    for (const el of oldMarked) el.removeAttribute("data-ext-seat-id");
    for (const w of pendingWrites) w.el.setAttribute("data-ext-seat-id", w.domId);

    return { screen, seats, url: window.location.href };
  }

  function findSeatCountModal() {
    const promptRegex = /how many seats|number of seats|select\s+(?:no\.?\s*of\s*)?seats/i;
    const dialogs = Array.from(
      document.querySelectorAll('[role="dialog"], [class*="modal" i], [class*="popup" i], [class*="drawer" i]')
    );
    for (const dlg of dialogs) {
      if (promptRegex.test(joinText(dlg)) && isVisible(dlg)) {
        return dlg;
      }
    }
    if (
      promptRegex.test(joinText(document.body)) &&
      !document.querySelector(SEAT_NODE_SELECTOR)
    ) {
      return document.body;
    }
    return null;
  }

  async function handleOptionalSeatCountPrompt(seatCount) {
    const scope = findSeatCountModal();
    if (!scope) return false;

    const targetNum = String(seatCount);
    const numBtn = Array.from(scope.querySelectorAll('button, [role="button"], li, span')).find(
      (el) => joinText(el) === targetNum && isVisible(el)
    );
    if (numBtn) {
      numBtn.click();
      await waitFor(() => {
        if (!findSeatCountModal() || document.querySelector(SEAT_NODE_SELECTOR)) return true;
        return Array.from(scope.querySelectorAll('button, [role="button"]')).find(
          (el) =>
            /^(select seats|proceed|continue|confirm)$/i.test(joinText(el)) &&
            !el.hasAttribute("disabled") &&
            el.getAttribute("aria-disabled") !== "true" &&
            isVisible(el)
        );
      }, 500, 50);
    }

    const proceedBtn = Array.from(scope.querySelectorAll('button, [role="button"]')).find(
      (el) => /^(select seats|proceed|continue|confirm)$/i.test(joinText(el)) && isVisible(el)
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
        if (!isSeatSelected(el)) {
          await waitFor(() => isSeatSelected(el), 100, 50);
        }
      }
    }

    // Verify all intended seats registered selection; retry once if District dropped a click
    for (const s of winnerSeats) {
      const el = document.querySelector(`[data-ext-seat-id="${s.dom_id}"]`);
      if (el && !isSeatSelected(el)) {
        el.click();
        if (!isSeatSelected(el)) {
          await waitFor(() => isSeatSelected(el), 80, 50);
        }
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
        const txt = joinText(b);
        if (!txt) return false;
        if (!/\b(proceed|book|continue)\b/i.test(txt) || /pay|upi|card|wallet|netbanking/i.test(txt)) return false;
        if (!isVisible(b)) return false;
        const style = window.getComputedStyle(b);
        return style.pointerEvents !== "none" && !b.hasAttribute("disabled") && b.getAttribute("aria-disabled") !== "true";
      });
    }, 5000, 50);

    if (!proceedBtn) {
      return { ok: false, reason: "Proceed button not visible or disabled after selecting seat(s)." };
    }
    proceedBtn.click();

    const clickedInterstitials = new WeakSet();
    const outcome = await waitFor(() => {
      for (let hop = 0; hop < 4; hop++) {
        const captcha = detectCaptchaOrBlock();
        if (captcha) return { captcha };

        const url = window.location.href || "";
        const text = joinText(document.body).toLowerCase();
        if (/log\s*in\s*or\s*sign\s*up|send otp via/i.test(text)) {
          return { loginRequired: true };
        }

        const inlineErr = detectSeatMapError(text);
        const isCheckoutUrl = CHECKOUT_URL_RE.test(url) && !NON_CHECKOUT_PATH_RE.test(url);
        if (inlineErr && !isCheckoutUrl) {
          return { ok: false, reason: `Seat selection rejected by District: ${inlineErr}` };
        }

        const onSeatLayout = /\/seat-layout\//i.test(url);
        const hasHoldTimer = onSeatLayout && holdHygiene.parseHoldCountdownSeconds(text) !== null;
        const hasCheckoutUi = CHECKOUT_UI_RE.test(text) && (!onSeatLayout || hasHoldTimer);
        const acceptOrSkip = Array.from(document.querySelectorAll("button")).find((b) => {
          if (clickedInterstitials.has(b)) return false;
          const t = joinText(b).toLowerCase();
          if (/pay|upi|card|wallet|netbanking|confirm payment|place order/.test(t)) return false;
          if (!/^(accept|i agree|agree|skip|no thanks|skip & continue)$/.test(t)) return false;
          return isVisible(b);
        });

        if ((isCheckoutUrl || hasCheckoutUi) && !acceptOrSkip) {
          return { ok: true, checkoutUrl: url };
        }
        if (acceptOrSkip) {
          clickedInterstitials.add(acceptOrSkip);
          acceptOrSkip.click();
          continue;
        }
        return null;
      }
      return null;
    }, 12000, 50);

    if (outcome) {
      return outcome;
    }
    return { ok: false, reason: `Timed out waiting for checkout confirmation (${window.location.href}).` };
  }

  async function completeSeatSelectionAndCheckout(config, showMeta) {
    const ready = await waitFor(() => {
      if (detectCaptchaOrBlock()) return "CAPTCHA";
      if (findSeatCountModal()) return "PROMPT";
      if (document.querySelector(SEAT_NODE_SELECTOR)) return "SEATS";
      return null;
    }, 12000, 50);

    if (ready === "CAPTCHA") {
      return { status: "CAPTCHA", reason: detectCaptchaOrBlock(), url: window.location.href };
    }

    if (ready === "PROMPT") {
      await handleOptionalSeatCountPrompt(config.seatCount);
      const loadedAfterPrompt = await waitFor(() => {
        if (detectCaptchaOrBlock()) return "CAPTCHA";
        if (document.querySelector(SEAT_NODE_SELECTOR) && !findSeatCountModal()) return "SEATS";
        return null;
      }, 10000, 50);
      if (loadedAfterPrompt === "CAPTCHA") {
        return { status: "CAPTCHA", reason: detectCaptchaOrBlock(), url: window.location.href };
      }
    }

    const hasSeatNodes = await waitFor(
      () => document.querySelector(SEAT_NODE_SELECTOR),
      4000,
      50
    );
    if (!hasSeatNodes) {
      return { status: "NOT_OPEN_YET", detail: "Seat map did not render yet after clicking showtime" };
    }

    const snapshot = extractSeatsSnapshot();
    const seatRes = scorer.selectBestSeatGroup(
      snapshot.seats,
      config.seatCount,
      {
        excludedTiers: config.excludedTiers || ["Box", "VIP", "Recliner"],
        preferredRows: config.preferredRows
      },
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
      const txt = joinText(el, 45);
      if (!txt || txt.length > 35 || TIME_TOKEN_RE.test(txt)) return false;
      if (!CORE_FORMAT_TOKEN_RE.test(txt)) return false;
      const cls = typeof el.className === "string" ? el.className : "";
      const alreadyActive =
        el.getAttribute("aria-selected") === "true" ||
        el.getAttribute("aria-pressed") === "true" ||
        /\b(active|selected)\b/i.test(cls);
      if (alreadyActive || !matcher.matchFormat(txt, requiredFormat)) return false;
      if (el.closest(SESSION_ROW_SELECTOR) || isInsideSessionRow(el)) return false;
      return isVisible(el);
    });

    if (pillCandidates.length === 0) return false;
    const targetPill = pillCandidates[0];
    const getSessionsSignature = () =>
      Array.from(document.querySelectorAll(SESSION_ROW_SELECTOR))
        .map((r) => joinText(r))
        .join("|");
    const prevSignature = getSessionsSignature();

    targetPill.click();
    await waitFor(() => {
      const nextSignature = getSessionsSignature();
      if (nextSignature !== prevSignature) return true;
      if (prevSignature === "") {
        const cls = typeof targetPill.className === "string" ? targetPill.className : "";
        return (
          targetPill.getAttribute("aria-selected") === "true" ||
          targetPill.getAttribute("aria-pressed") === "true" ||
          /\b(active|selected)\b/i.test(cls)
        );
      }
      return false;
    }, 600, 50);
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

    // Wait briefly for District SPA hydration (MutationObserver + 50ms polling)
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
    }, softRefresh ? 2500 : 7500, 50);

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

    const h1Text = joinText(document.querySelector("h1")) || cleanSpace(document.title || "");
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
        const getSessionSig = () =>
          Array.from(document.querySelectorAll(`${SESSION_ROW_SELECTOR}, [data-time-selection]`))
            .map((el) => joinText(el))
            .join("|");
        const prevSig = getSessionSig();
        tabEl.click();
        if (prevSig) {
          await waitFor(
            () => detectCaptchaOrBlock() || getSessionSig() !== prevSig,
            450,
            50
          );
        }
        await waitFor(
          () => detectCaptchaOrBlock() || document.querySelector(`${SESSION_ROW_SELECTOR}, [data-time-selection]`),
          1500,
          50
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
        const nextUrl = safeResolveUrl(matchedDate.href);
        if (nextUrl && nextUrl !== window.location.href) {
          return { status: "NAVIGATE", url: nextUrl, detail: `Switching to date ${matchedDate.text}` };
        }
      }
      const dateEl = document.querySelector(`[data-ext-date-idx="${matchedDate.dom_idx}"]`);
      if (dateEl) {
        dateEl.click();
        await waitFor(
          () => detectCaptchaOrBlock() || document.querySelector(`${SESSION_ROW_SELECTOR}, [data-time-selection]`),
          7500,
          50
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
    const movieName = h1Text || matcher.parseCommaList(config.movieNames)[0] || "Ticket";
    const showMeta = {
      movie: movieName,
      theatre: bestShow.theatre_name,
      dateLabel: matchedDate.text,
      showtime: bestShow.time_text,
      format: bestShow.format_text || config.showFormat
    };

    const showEl = document.querySelector(`[data-ext-show-idx="${bestShow.dom_index}"]`);
    if (!showEl) {
      return { status: "NOT_OPEN_YET", detail: "Matched showtime element vanished before click", patternData };
    }

    const resolveSafeShowHref = (rawCandidateHref) => {
      const trimmed = String(rawCandidateHref || "").trim();
      const lower = trimmed.toLowerCase();
      if (
        !trimmed ||
        lower.startsWith("#") ||
        lower.startsWith("javascript:") ||
        lower.startsWith("data:") ||
        lower.startsWith("vbscript:")
      ) {
        return null;
      }
      const resolved = safeResolveUrl(trimmed);
      if (!resolved) return null;
      if (theatresMod && typeof theatresMod.isDistrictUrl === "function" && !theatresMod.isDistrictUrl(resolved)) {
        return null;
      }
      return resolved;
    };

    const buildFallbackCandidates = (primaryUrl = "") => {
      const maxFallbacks = Math.max(0, MAX_FALLBACK_SHOWTIME_CANDIDATES - 1);
      const seenUrls = new Set();
      if (primaryUrl) seenUrls.add(primaryUrl);
      const out = [];
      for (let i = 1; i < ranked.length && out.length < maxFallbacks; i++) {
        const cand = ranked[i].candidate;
        let rawCandHref = cand.href || "";
        if (!rawCandHref) {
          const candEl = document.querySelector(`[data-ext-show-idx="${cand.dom_index}"]`);
          const candAnchor = candEl ? (candEl.tagName.toLowerCase() === "a" ? candEl : candEl.querySelector("a[href]")) : null;
          rawCandHref = candAnchor ? candAnchor.getAttribute("href") : "";
        }
        const safeUrl = resolveSafeShowHref(rawCandHref);
        if (!safeUrl || seenUrls.has(safeUrl)) continue;
        seenUrls.add(safeUrl);
        out.push({
          url: safeUrl,
          showMeta: {
            movie: movieName,
            theatre: cand.theatre_name,
            dateLabel: matchedDate.text,
            showtime: cand.time_text,
            format: cand.format_text || config.showFormat
          }
        });
      }
      return out;
    };

    const anchor = showEl.tagName.toLowerCase() === "a" ? showEl : showEl.querySelector("a[href]");
    const rawHref = anchor ? anchor.getAttribute("href") : "";
    const targetUrl = resolveSafeShowHref(rawHref);
    const fallbackCandidates = buildFallbackCandidates(targetUrl || "");
    if (targetUrl) {
      return {
        status: "SEAT_MAP_NAVIGATING",
        url: targetUrl,
        showMeta,
        fallbackCandidates,
        patternData
      };
    }

    const preClickUrl = window.location.href;
    try {
      await browser.runtime.sendMessage({ type: "SHOWTIME_CLICKED", showMeta, preClickUrl });
    } catch (err) {
      console.warn("[DistrictWatcher] Failed to notify background of SHOWTIME_CLICKED:", err);
    }

    showEl.scrollIntoView({ behavior: "instant", block: "center" });
    showEl.click();

    await waitFor(
      () =>
        detectCaptchaOrBlock() ||
        findSeatCountModal() ||
        document.querySelector(SEAT_NODE_SELECTOR) ||
        window.location.href !== preClickUrl,
      1500,
      50
    );

    const seatOutcome = await completeSeatSelectionAndCheckout(config, showMeta);
    if (seatOutcome && typeof seatOutcome === "object") {
      seatOutcome.patternData = patternData;
      if (seatOutcome.status === "NO_ACCEPTABLE_SEATS" && fallbackCandidates.length > 0) {
        seatOutcome.fallbackCandidates = fallbackCandidates;
      }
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
        const chimeFn = (holdHygiene && typeof holdHygiene.playChime === "function")
          ? holdHygiene.playChime
          : null;
        if (!chimeFn) {
          return Promise.resolve({ ok: false, played: false });
        }
        const Ctor = typeof AudioContext !== "undefined"
          ? AudioContext
          : (typeof webkitAudioContext !== "undefined" ? webkitAudioContext : null);
        return chimeFn({ AudioContextCtor: Ctor })
          .then((res) => ({ ok: Boolean(res && res.ok), played: Boolean(res && res.played) }))
          .catch(() => ({ ok: false, played: false }));
      }

      return undefined;
    });
  }

  return {
    waitFor,
    joinText,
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
    clickWinningSeats,
    tryActivateFormatFilterTab,
    proceedToCheckoutStop,
    completeSeatSelectionAndCheckout,
    runPollStep
  };
}));

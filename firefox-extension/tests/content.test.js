const { describe, it, beforeEach } = require("node:test");
const assert = require("node:assert/strict");

// Minimal DOM harness so content.js DOM extraction & checkout logic can be regression-tested under Node
class FakeElement {
  constructor(tag, attrs = {}, text = "") {
    this.tagName = tag.toUpperCase();
    this._attrs = Object.assign({}, attrs);
    this.className = attrs.class || "";
    this.id = attrs.id || "";
    this.innerText = text;
    this.textContent = text;
    this.children = [];
    this.parentElement = null;
    this._rect = { left: 10, top: 10, width: 100, height: 32 };
    this._style = { display: "block", visibility: "visible", opacity: "1", pointerEvents: "auto", cursor: "pointer" };
    this._clickHandlers = [];
  }

  appendChild(child) {
    child.parentElement = this;
    this.children.push(child);
    return child;
  }

  getAttribute(name) {
    if (name === "class") return this.className;
    if (name === "id") return this.id || null;
    return Object.prototype.hasOwnProperty.call(this._attrs, name) ? this._attrs[name] : null;
  }

  setAttribute(name, val) {
    if (name === "class") this.className = String(val);
    else if (name === "id") this.id = String(val);
    else this._attrs[name] = String(val);
  }

  removeAttribute(name) {
    if (name === "class") this.className = "";
    else if (name === "id") this.id = "";
    else delete this._attrs[name];
  }

  hasAttribute(name) {
    return Object.prototype.hasOwnProperty.call(this._attrs, name);
  }

  getBoundingClientRect() {
    return this._rect;
  }

  contains(other) {
    let cur = other;
    while (cur) {
      if (cur === this) return true;
      cur = cur.parentElement;
    }
    return false;
  }

  closest(selector) {
    let cur = this;
    while (cur) {
      if (matchesSimpleSelectorList(cur, selector)) return cur;
      cur = cur.parentElement;
    }
    return null;
  }

  querySelectorAll(selector) {
    const out = [];
    const walk = (node) => {
      for (const ch of node.children) {
        if (matchesSimpleSelectorList(ch, selector)) out.push(ch);
        walk(ch);
      }
    };
    walk(this);
    return out;
  }

  querySelector(selector) {
    return this.querySelectorAll(selector)[0] || null;
  }

  compareDocumentPosition(other) {
    const all = [];
    const root = findRoot(this);
    const walk = (n) => {
      all.push(n);
      n.children.forEach(walk);
    };
    walk(root);
    const i1 = all.indexOf(this);
    const i2 = all.indexOf(other);
    return i2 > i1 ? 4 : 2;
  }

  scrollIntoView() {}

  click() {
    for (const fn of this._clickHandlers) fn(this);
  }
}

function findRoot(el) {
  let cur = el;
  while (cur.parentElement) cur = cur.parentElement;
  return cur;
}

function matchesSingleSelector(el, sel) {
  const s = sel.trim();
  if (!s) return false;
  if (s === "*") return true;
  if (s.includes(" > ")) {
    const [parentSel, childSel] = s.split(" > ").map((p) => p.trim());
    return Boolean(el.parentElement && matchesSingleSelector(el.parentElement, parentSel) && matchesSingleSelector(el, childSel));
  }
  const parts = s.match(/([a-zA-Z0-9_-]+|\[[^\]]+\]|\.[a-zA-Z0-9_-]+|#[a-zA-Z0-9_-]+)/g) || [];
  for (const p of parts) {
    if (p.startsWith("#")) {
      if (el.id !== p.slice(1)) return false;
    } else if (p.startsWith(".")) {
      const classes = (el.className || "").split(/\s+/);
      if (!classes.includes(p.slice(1))) return false;
    } else if (p.startsWith("[")) {
      const m = p.match(/^\[([a-zA-Z0-9_-]+)(?:([*^]?=)"([^"]*)"(?:\s+i)?)?\]$/);
      if (!m) return false;
      const [, attr, op, val] = m;
      const actual = el.getAttribute(attr);
      if (actual === null || actual === undefined) return false;
      if (op === "=") {
        if (actual !== val) return false;
      } else if (op === "*=") {
        if (!actual.toLowerCase().includes(val.toLowerCase())) return false;
      }
    } else if (el.tagName !== p.toUpperCase()) {
      return false;
    }
  }
  return parts.length > 0;
}

function matchesSimpleSelectorList(el, selectorList) {
  return selectorList.split(",").some((part) => matchesSingleSelector(el, part));
}

function setupFakeDom({ url = "https://www.district.in/movies/test-MV1", title = "District", bodyText = "" } = {}) {
  const body = new FakeElement("body", {}, bodyText);
  const doc = {
    title,
    body,
    querySelectorAll: (sel) => body.querySelectorAll(sel),
    querySelector: (sel) => body.querySelector(sel)
  };
  globalThis.Node = { DOCUMENT_POSITION_FOLLOWING: 4 };
  globalThis.document = doc;
  globalThis.window = {
    location: { href: url, origin: "https://www.district.in", pathname: "/movies/test-MV1" },
    scrollX: 0,
    scrollY: 0,
    getComputedStyle: (el) => el._style
  };
  return { body, doc };
}

describe("content.js DOM extraction & multi-seat checkout", () => {
  beforeEach(() => {
    setupFakeDom();
  });

  it("extracts non-IMAX formats from active pills / local headers and deduplicates nested time blocks", () => {
    const { body } = setupFakeDom();
    const content = require("../content.js");

    // Active format pill: "English • 3D"
    const pill = new FakeElement("button", { "aria-selected": "true", class: "activePill" }, "English • 3D");
    body.appendChild(pill);

    // Non-Palazzo generic fallback row (Rohini Silver Screens) without movieSessions class
    const row = new FakeElement("div", {}, "Rohini Silver Screens, Koyambedu\n1:05 PM\n4:30 PM 4DX");
    const h3 = new FakeElement("h3", {}, "Rohini Silver Screens, Koyambedu");
    row.appendChild(h3);

    // Nested timeblock: <li class="timeblock"><a href="/seat-layout/1">1:05 PM FILLING FAST</a></li>
    const li1 = new FakeElement("li", { class: "timeblock" }, "1:05 PM FILLING FAST");
    const a1 = new FakeElement("a", { href: "/seat-layout/1" }, "1:05 PM FILLING FAST");
    li1.appendChild(a1);
    row.appendChild(li1);

    // Explicit 4DX button inside a local header
    const li2 = new FakeElement("li", { class: "timeblock" }, "4:30 PM 4DX");
    row.appendChild(li2);

    body.appendChild(row);

    const sessions = content.extractSessions();
    assert.equal(sessions.length, 2);
    assert.equal(sessions[0].theatre_name, "Rohini Silver Screens, Koyambedu");
    assert.equal(sessions[0].time_text, "1:05 PM");
    assert.equal(sessions[0].format_text, "3D");
    assert.equal(sessions[0].href, "/seat-layout/1");
    assert.equal(sessions[1].time_text, "4:30 PM");
    assert.equal(sessions[1].format_text, "4DX");
  });

  it("deduplicates nested date nodes and treats URL fromdate match as active", () => {
    const { body } = setupFakeDom({
      url: "https://www.district.in/movies/test-MV1?fromdate=2026-12-27"
    });
    const content = require("../content.js");

    const a = new FakeElement("a", { class: "cinemaDates", href: "?fromdate=2026-12-27" }, "Sun 27 Dec");
    const span = new FakeElement("span", { class: "movieDateText" }, "Sun 27 Dec");
    a.appendChild(span);
    body.appendChild(a);

    const dates = content.extractDates();
    assert.equal(dates.length, 1);
    assert.equal(dates[0].text, "Sun 27 Dec");
    assert.equal(dates[0].is_active, true);
  });

  it("discovers movie URL via img alt and rewrites city slug for Vellore", () => {
    const { body } = setupFakeDom({ url: "https://www.district.in/movies/" });
    const content = require("../content.js");

    const link = new FakeElement("a", { href: "/movies/coolie-movie-tickets-in-chennai-MV9988" }, "");
    const img = new FakeElement("img", { alt: "Coolie" }, "");
    link.appendChild(img);
    body.appendChild(link);

    const url = content.discoverMovieUrl({ movieNames: "Coolie", region: "Vellore" }, "vellore");
    assert.equal(url, "https://www.district.in/movies/coolie-movie-tickets-in-vellore-MV9988");
  });

  it("does not double-click auto-selected multi-seats and stops cleanly at checkout", async () => {
    const { body } = setupFakeDom({ url: "https://www.district.in/seat-layout/123" });
    const content = require("../content.js");

    const seatClicks = [];
    const seatEls = [];
    for (let r = 0; r < 5; r++) {
      const rowLetter = String.fromCharCode(65 + r);
      for (let c = 1; c <= 10; c++) {
        const sp = new FakeElement("span", {
          id: "available-seat",
          role: "button",
          class: "available",
          "aria-label": `available seat, class ELITE, row ${rowLetter}, column ${c}`
        }, String(c));
        sp._rect = { left: 100 + c * 36, top: 100 + r * 38, width: 30, height: 30 };
        sp._clickHandlers.push(() => {
          seatClicks.push(`${rowLetter}${c}`);
          // Simulate District auto-selecting the next 2 seats when seat 1 is clicked
          if (sp.getAttribute("aria-selected") === "true") {
            sp.setAttribute("aria-selected", "false");
          } else {
            sp.setAttribute("aria-selected", "true");
            const idx = seatEls.indexOf(sp);
            if (idx >= 0 && seatEls[idx + 1]) seatEls[idx + 1].setAttribute("aria-selected", "true");
            if (idx >= 0 && seatEls[idx + 2]) seatEls[idx + 2].setAttribute("aria-selected", "true");
          }
        });
        seatEls.push(sp);
        body.appendChild(sp);
      }
    }

    const proceedBtn = new FakeElement("button", {}, "Proceed");
    proceedBtn._clickHandlers.push(() => {
      globalThis.window.location.href = "https://www.district.in/checkout/order-99";
      body.innerText = "Order Summary — Time Left 09:59";
    });
    body.appendChild(proceedBtn);

    const res = await content.completeSeatSelectionAndCheckout(
      { seatCount: 3, showFormat: "2D", excludedTiers: ["Box", "VIP", "Recliner"] },
      { movie: "Coolie", theatre: "PVR Sathyam", showtime: "1:05 PM", dateLabel: "27 Dec" }
    );

    assert.equal(res.status, "SEAT_LOCKED");
    assert.equal(res.seats.length, 3);
    assert.equal(res.detectedHoldSeconds, 599);
    // Only the first seat needed to be clicked; seats 2 & 3 were auto-selected and NOT toggled off!
    assert.equal(seatClicks.length, 1);

    // Also verify preferredRows from config is passed into seat scoring
    body.innerText = "";
    globalThis.window.location.href = "https://www.district.in/seat-layout/123";
    for (const el of seatEls) el.removeAttribute("aria-selected");
    const proceedBtn2 = new FakeElement("button", {}, "Proceed");
    proceedBtn2._clickHandlers.push(() => {
      globalThis.window.location.href = "https://www.district.in/checkout/order-100";
      body.innerText = "Order Summary — Time Left 08:00";
    });
    body.appendChild(proceedBtn2);
    const prefRes = await content.completeSeatSelectionAndCheckout(
      { seatCount: 2, showFormat: "2D", excludedTiers: ["Box", "VIP", "Recliner"], preferredRows: ["E", "C"] },
      { movie: "Coolie", theatre: "PVR Sathyam", showtime: "1:05 PM", dateLabel: "27 Dec" }
    );
    assert.equal(prefRes.status, "SEAT_LOCKED");
    assert.equal(prefRes.zone, "preferred_row_center");
    assert.ok(prefRes.seats.every((lbl) => lbl.startsWith("E")));
  });

  it("extracts visible MM:SS checkout countdown and ignores hidden timers", () => {
    const { body } = setupFakeDom({ url: "https://www.district.in/checkout/order-99" });
    const content = require("../content.js");

    const hiddenTimer = new FakeElement("div", {}, "Time Left 02:30");
    hiddenTimer._style.display = "none";
    body.appendChild(hiddenTimer);

    const timerBox = new FakeElement("div", { class: "hold-timer" }, "Complete booking in 07:54");
    body.appendChild(timerBox);

    assert.equal(content.extractCheckoutHoldSeconds(), 474);
  });

  it("evaluates passive checkout hold state (BOOKED, EXPIRED, CAPTCHA)", () => {
    const { body } = setupFakeDom({
      url: "https://www.district.in/checkout/order-99",
      bodyText: "Order Summary — Time Left 07:54"
    });
    const content = require("../content.js");

    assert.equal(
      content.checkCheckoutHoldState({ holdDeadlineAtMs: Date.now() + 300000 }).state,
      "ACTIVE"
    );

    body.innerText = "Booking Confirmed! Your tickets are ready.";
    assert.equal(
      content.checkCheckoutHoldState({ holdDeadlineAtMs: Date.now() + 300000 }).state,
      "BOOKED"
    );

    body.innerText = "Session expired — seats released";
    assert.equal(
      content.checkCheckoutHoldState({ holdDeadlineAtMs: Date.now() + 300000 }).state,
      "EXPIRED"
    );

    body.innerText = "Verify you are human";
    globalThis.document.title = "Just a moment...";
    assert.equal(
      content.checkCheckoutHoldState({ holdDeadlineAtMs: Date.now() + 300000 }).state,
      "CAPTCHA"
    );
  });

  it("performs soft in-page date-tab re-click on alternate polls and flags 429 rate-limit as TRANSIENT_ERROR", async () => {
    const { body } = setupFakeDom({
      url: "https://www.district.in/movies/dune-part-three-movie-tickets-in-chennai-MV207332"
    });
    const content = require("../content.js");

    let dateClicks = 0;
    const dateBtn = new FakeElement("button", { "data-date": "27", class: "active" }, "Sun 27 Dec");
    dateBtn._clickHandlers.push(() => {
      dateClicks += 1;
    });
    body.appendChild(dateBtn);

    const stepRes = await content.runPollStep(
      {
        movieNames: "Dune 3",
        region: "Chennai",
        selectedTheatreIds: ["pvr-palazzo-nexus-vijaya"],
        customTheatreKeywords: "",
        showFormat: "IMAX 2D",
        targetDate: "27",
        targetMonthHint: "Dec",
        preferredTime: "1:05 PM",
        timeWindowMinutes: 15
      },
      "chennai",
      { softRefresh: true }
    );

    assert.equal(stepRes.status, "NOT_OPEN_YET");
    assert.equal(stepRes.usedSoftRefresh, true);
    assert.equal(dateClicks, 1);

    const rateDom = setupFakeDom({
      url: "https://www.district.in/movies/dune-part-three-movie-tickets-in-chennai-MV207332",
      bodyText: "429 Too Many Requests — Please slow down"
    });
    assert.ok(rateDom.body);
    const rateRes = await content.runPollStep({ movieNames: "Dune 3" }, "chennai");
    assert.equal(rateRes.status, "TRANSIENT_ERROR");
    assert.equal(rateRes.isRateLimit, true);
  });

  it("fails fast with clear message when District shows single-vacant-seat error after Proceed", async () => {
    const { body } = setupFakeDom({ url: "https://www.district.in/seat-layout/123" });
    const content = require("../content.js");

    const proceedBtn = new FakeElement("button", {}, "Proceed");
    proceedBtn._clickHandlers.push(() => {
      body.innerText = "You cannot leave a single vacant seat";
    });
    body.appendChild(proceedBtn);

    const outcome = await content.proceedToCheckoutStop();
    assert.equal(outcome.ok, false);
    assert.match(outcome.reason, /cannot leave a single/i);
  });

  it("switches inactive page format tab (e.g. 4DX) when initial active tab has no match", async () => {
    const { body } = setupFakeDom({
      url: "https://www.district.in/movies/coolie-movie-tickets-in-chennai-MV12345"
    });
    const content = require("../content.js");

    const dateA = new FakeElement("a", { class: "cinemaDates active", href: "?fromdate=2026-12-27" }, "Sun 27 Dec");
    body.appendChild(dateA);

    const pill2d = new FakeElement("button", { "aria-selected": "true", class: "active" }, "2D");
    const pill4dx = new FakeElement("button", { "aria-selected": "false" }, "4DX");
    body.appendChild(pill2d);
    body.appendChild(pill4dx);

    const row = new FakeElement("li", { class: "movieSessions" }, "");
    const title = new FakeElement("h3", {}, "PVR Palazzo, The Nexus Vijaya Mall");
    const slot = new FakeElement("li", { class: "timeblock" }, "1:05 PM 2D");
    const link = new FakeElement("a", { href: "/seat-layout/4dx-99" }, "1:05 PM 2D");
    slot.appendChild(link);
    row.appendChild(title);
    row.appendChild(slot);
    body.appendChild(row);

    pill4dx._clickHandlers.push(() => {
      pill2d.setAttribute("aria-selected", "false");
      pill4dx.setAttribute("aria-selected", "true");
      slot.innerText = "1:05 PM 4DX";
      link.innerText = "1:05 PM 4DX";
    });

    const stepRes = await content.runPollStep({
      movieNames: "Coolie",
      region: "Chennai",
      selectedTheatreIds: ["pvr-palazzo-nexus-vijaya"],
      customTheatreKeywords: "",
      showFormat: "4DX",
      targetDate: "27",
      targetMonthHint: "Dec",
      preferredTime: "1:05 PM",
      timeWindowMinutes: 15
    });

    assert.equal(stepRes.status, "SEAT_MAP_NAVIGATING");
    assert.equal(stepRes.url, "https://www.district.in/seat-layout/4dx-99");
    assert.equal(stepRes.showMeta.format, "4DX");
  });

  it("fires waitFor immediately via MutationObserver on DOM mutation without wasted sleep", async () => {
    const { body } = setupFakeDom({ url: "https://www.district.in/seat-layout/999" });
    let observerCallback = null;
    let disconnected = false;
    globalThis.MutationObserver = class FakeMutationObserver {
      constructor(cb) {
        observerCallback = cb;
      }
      observe() {}
      disconnect() {
        disconnected = true;
      }
    };
    try {
      const content = require("../content.js");
      let ready = false;
      const t0 = Date.now();
      const promise = content.waitFor(() => (ready ? "FOUND" : null), 3000, 50);
      setTimeout(() => {
        ready = true;
        body.innerText = "Seats loaded";
        if (observerCallback) observerCallback([]);
      }, 5);
      const val = await promise;
      const elapsed = Date.now() - t0;
      assert.equal(val, "FOUND");
      assert.equal(disconnected, true);
      assert.ok(elapsed < 100, `Expected immediate MutationObserver wakeup (<100ms), got ${elapsed}ms`);
    } finally {
      delete globalThis.MutationObserver;
    }
  });

  it("ignores untrusted non-District movie links in discoverMovieUrl", () => {
    const { body } = setupFakeDom({ url: "https://www.district.in/movies/" });
    const badLink = {
      innerText: "Dune: Part Three",
      getAttribute(name) {
        if (name === "href") return "https://evil.example/movies/dune-part-three-movie-tickets-MV207332";
        return null;
      },
      querySelector() {
        return null;
      }
    };
    const origQsa = body.querySelectorAll;
    globalThis.document.querySelectorAll = (sel) => (sel.includes('/movies/') ? [badLink] : origQsa.call(body, sel));
    const content = require("../content.js");
    const url = content.discoverMovieUrl({ movieNames: "Dune: Part Three", region: "Chennai" }, "chennai");
    assert.equal(url, null);
  });

  it("handles rejecting AudioContext.close() in PLAY_CHIME without unhandled rejection", async () => {
    let listener = null;
    globalThis.browser = {
      runtime: {
        onMessage: {
          addListener(fn) {
            listener = fn;
          }
        }
      }
    };
    const origAudioContext = globalThis.AudioContext;
    let closeCalls = 0;
    globalThis.AudioContext = class FakeAudioContext {
      constructor() {
        this.state = "suspended";
        this.currentTime = 0;
      }
      resume() {
        return Promise.resolve();
      }
      close() {
        closeCalls += 1;
        return Promise.reject(new Error("close failed"));
      }
    };

    const unhandled = [];
    const onUnhandled = (err) => unhandled.push(err);
    process.on("unhandledRejection", onUnhandled);
    try {
      const contentPath = require.resolve("../content.js");
      delete require.cache[contentPath];
      require("../content.js");
      assert.ok(listener);
      const res = await listener({ type: "PLAY_CHIME" });
      await new Promise((r) => setTimeout(r, 10));
      assert.deepEqual(res, { ok: false, played: false });
      assert.equal(closeCalls, 1);
      assert.equal(unhandled.length, 0);
    } finally {
      process.off("unhandledRejection", onUnhandled);
      if (origAudioContext === undefined) {
        delete globalThis.AudioContext;
      } else {
        globalThis.AudioContext = origAudioContext;
      }
      delete globalThis.browser;
    }
  });

  it("deduplicates repeated format tokens in extractSessions (e.g. 'IMAX IMAX 2D' -> 'IMAX 2D')", () => {
    const timeBlock = {
      tagName: "DIV",
      className: "MovieSessionsListing_timeblock__abc",
      innerText: "09:40 AM\nIMAX IMAX 2D",
      getAttribute() {
        return null;
      },
      hasAttribute() {
        return false;
      },
      setAttribute() {},
      removeAttribute() {},
      querySelector() {
        return null;
      },
      closest() {
        return null;
      },
      parentElement: null
    };
    const row = {
      innerText: "PVR Palazzo\n09:40 AM\nIMAX IMAX 2D",
      querySelector(sel) {
        if (sel.includes("img[alt]")) return null;
        return null;
      },
      querySelectorAll(sel) {
        if (sel.includes("timeblock")) return [timeBlock];
        return [];
      },
      parentElement: null
    };
    timeBlock.parentElement = row;
    setupFakeDom({ url: "https://www.district.in/movies/dune-MV1" });
    globalThis.window.getComputedStyle = () => ({ pointerEvents: "auto", cursor: "pointer" });
    const origQsa = globalThis.document.querySelectorAll;
    globalThis.document.querySelectorAll = (sel) => {
      if (sel.includes("movieSessions")) return [row];
      if (sel.includes("data-ext-show-idx") || sel.includes("aria-selected")) return [];
      return origQsa.call(globalThis.document, sel);
    };
    const content = require("../content.js");
    const sessions = content.extractSessions();
    assert.equal(sessions.length, 1);
    assert.equal(sessions[0].format_text, "IMAX 2D");
  });

  it("enforces strict C1 checkout URL/UI detection and avoids false positives on /movies/ or /seat-layout/", async () => {
    const { body } = setupFakeDom({
      url: "https://www.district.in/movies/order-to-kill-MV1",
      bodyText: "You can pay via UPI, debit or credit card"
    });
    const content = require("../content.js");

    const proceedBtn = new FakeElement("button", {}, "Proceed");
    body.appendChild(proceedBtn);

    // /movies/order-to-kill-MV1 with UPI/card text must NOT falsely trigger checkout
    const movieOutcome = await Promise.race([
      content.proceedToCheckoutStop(),
      new Promise((r) => setTimeout(() => r({ timedOutEarly: true }), 120))
    ]);
    assert.equal(Boolean(movieOutcome && movieOutcome.ok), false);

    // /seat-layout/checkout-123 with "Pay ₹500" and NO hold timer must NOT falsely trigger checkout
    globalThis.window.location.href = "https://www.district.in/seat-layout/checkout-123";
    body.innerText = "Pay ₹500 via UPI or debit card";
    const seatLayoutNoTimer = await Promise.race([
      content.proceedToCheckoutStop(),
      new Promise((r) => setTimeout(() => r({ timedOutEarly: true }), 120))
    ]);
    assert.equal(Boolean(seatLayoutNoTimer && seatLayoutNoTimer.ok), false);

    // /seat-layout/123 WITH checkout UI + active hold timer DOES succeed
    globalThis.window.location.href = "https://www.district.in/seat-layout/123";
    body.innerText = "Order Summary — Time Left to complete 08:15 Pay ₹500";
    const seatLayoutWithTimer = await content.proceedToCheckoutStop();
    assert.equal(seatLayoutWithTimer.ok, true);

    // Real checkout URL succeeds even without extra phrases
    globalThis.window.location.href = "https://www.district.in/order-summary/ORD-123";
    body.innerText = "Total ₹500";
    const orderSummaryRes = await content.proceedToCheckoutStop();
    assert.equal(orderSummaryRes.ok, true);
  });

  it("handles malformed hrefs safely in runPollStep without throwing", async () => {
    const { body } = setupFakeDom({
      url: "https://www.district.in/movies/dune-MV1"
    });
    const content = require("../content.js");

    const badDate = new FakeElement("a", { class: "cinemaDates", href: "http://[::bad-url]?fromdate=2026-12-27" }, "Sun 27 Dec");
    badDate._clickHandlers.push(() => {
      const placeholderRow = new FakeElement("li", { class: "movieSessions" }, "Other Cinema");
      body.appendChild(placeholderRow);
    });
    body.appendChild(badDate);

    const res = await content.runPollStep(
      {
        movieNames: "Dune",
        region: "Chennai",
        selectedTheatreIds: ["pvr-palazzo-nexus-vijaya"],
        customTheatreKeywords: "",
        showFormat: "IMAX 2D",
        targetDate: "27",
        targetMonthHint: "Dec",
        preferredTime: "1:05 PM",
        timeWindowMinutes: 15
      },
      "chennai"
    );
    assert.equal(res.status, "NOT_OPEN_YET");

    // Also verify malformed showtime anchor href falls through cleanly instead of throwing
    body.children.length = 0;
    const activeDate = new FakeElement("a", { class: "cinemaDates active", href: "?fromdate=2026-12-27" }, "Sun 27 Dec");
    const row = new FakeElement("li", { class: "movieSessions" }, "");
    const title = new FakeElement("h3", {}, "PVR Palazzo, The Nexus Vijaya Mall");
    const slot = new FakeElement("li", { class: "timeblock" }, "1:05 PM IMAX 2D");
    const badLink = new FakeElement("a", { href: "http://[::invalid" }, "1:05 PM IMAX 2D");
    slot._clickHandlers.push(() => {
      body.innerText = "verify you are human";
    });
    slot.appendChild(badLink);
    row.appendChild(title);
    row.appendChild(slot);
    body.appendChild(activeDate);
    body.appendChild(row);

    const showRes = await content.runPollStep(
      {
        movieNames: "Dune",
        region: "Chennai",
        selectedTheatreIds: ["pvr-palazzo-nexus-vijaya"],
        customTheatreKeywords: "",
        showFormat: "IMAX 2D",
        targetDate: "27",
        targetMonthHint: "Dec",
        preferredTime: "1:05 PM",
        timeWindowMinutes: 15
      },
      "chennai"
    );
    assert.equal(showRes.status, "CAPTCHA");
  });

  it("separates DOM reads from attribute writes in 442-seat extractSeatsSnapshot and coalesces MutationObserver bursts", async () => {
    const { body } = setupFakeDom({ url: "https://www.district.in/seat-layout/palazzo-imax" });
    const content = require("../content.js");
    const ops = [];

    const hdr = new FakeElement("div", {}, "ELITE ₹250");
    hdr._rect = { left: 20, top: 60, width: 200, height: 24 };
    body.appendChild(hdr);

    // 442-seat fixture (17 rows x 26 cols)
    for (let r = 0; r < 17; r++) {
      const rowLetter = String.fromCharCode(65 + r);
      for (let c = 1; c <= 26; c++) {
        const sp = new FakeElement("span", {
          id: "available-seat",
          role: "button",
          class: "available",
          "aria-label": `available seat, class ELITE, row ${rowLetter}, column ${c}`
        }, String(c));
        sp._rect = { left: 40 + c * 32, top: 100 + r * 34, width: 28, height: 28 };
        const origRect = sp.getBoundingClientRect.bind(sp);
        sp.getBoundingClientRect = () => {
          ops.push("read");
          return origRect();
        };
        const origSet = sp.setAttribute.bind(sp);
        sp.setAttribute = (k, v) => {
          if (k === "data-ext-seat-id") ops.push("write");
          return origSet(k, v);
        };
        body.appendChild(sp);
      }
    }

    const snap = content.extractSeatsSnapshot();
    assert.equal(snap.seats.length, 442);
    const firstWriteIdx = ops.indexOf("write");
    const lastReadIdx = ops.lastIndexOf("read");
    assert.ok(firstWriteIdx > 0, "Expected batched attribute writes");
    assert.ok(lastReadIdx < firstWriteIdx, `DOM read (${lastReadIdx}) occurred after write (${firstWriteIdx})`);

    // Coalesce burst of 50 rapid MutationObserver notifications
    let observerCb = null;
    globalThis.MutationObserver = class FakeMO {
      constructor(cb) { observerCb = cb; }
      observe() {}
      disconnect() {}
    };
    try {
      let calls = 0;
      let done = false;
      const p = content.waitFor(() => {
        calls += 1;
        return done ? "OK" : null;
      }, 500, 50);
      for (let i = 0; i < 50; i++) {
        if (i === 49) done = true;
        observerCb([]);
      }
      const res = await p;
      assert.equal(res, "OK");
      assert.ok(calls <= 3, `Expected coalesced checks (<=3), got ${calls}`);
    } finally {
      delete globalThis.MutationObserver;
    }
  });

  it("extracts zero-whitespace React sibling tags via joinText without calling innerText and skips script/style/noscript", async () => {
    let innerTextReads = 0;
    function makeDomNode(tag, attrs = {}, children = []) {
      const el = new FakeElement(tag, attrs, "");
      Object.defineProperty(el, "nodeType", { value: 1 });
      Object.defineProperty(el, "innerText", {
        get() {
          innerTextReads += 1;
          throw new Error(`innerText must not be read on <${tag}> during zero-reflow scan`);
        },
        configurable: true
      });
      el.childNodes = [];
      for (const ch of children) {
        if (typeof ch === "string") {
          el.childNodes.push({ nodeType: 3, nodeValue: ch, textContent: ch });
        } else {
          ch.parentElement = el;
          el.children.push(ch);
          el.childNodes.push(ch);
        }
      }
      Object.defineProperty(el, "textContent", {
        get() {
          return el.childNodes.map((n) => n.textContent || "").join("");
        },
        configurable: true
      });
      return el;
    }

    const { body } = setupFakeDom({
      url: "https://www.district.in/movies/dune-part-three-movie-tickets-in-chennai-MV207332"
    });
    const content = require("../content.js");
    body.childNodes = [];
    Object.defineProperty(body, "nodeType", { value: 1 });
    Object.defineProperty(body, "innerText", {
      get() {
        innerTextReads += 1;
        throw new Error("innerText must not be read on <body>");
      },
      configurable: true
    });
    Object.defineProperty(body, "textContent", {
      get() {
        return body.childNodes.map((n) => n.textContent || "").join("");
      },
      configurable: true
    });

    const addBody = (child) => {
      child.parentElement = body;
      body.children.push(child);
      body.childNodes.push(child);
      return child;
    };

    // Zero-whitespace date sibling tags: <a><div>Sun</div><div>27</div><div>Dec</div></a>
    const dateA = addBody(makeDomNode("a", { class: "cinemaDates active", href: "?fromdate=2026-12-27" }, [
      makeDomNode("div", {}, ["Sun"]),
      makeDomNode("div", {}, ["27"]),
      makeDomNode("div", {}, ["Dec"]),
      makeDomNode("script", {}, ["window.__noise=1;"])
    ]));
    assert.ok(dateA);

    // Format pill with adjacent spans: <button><span>IMAX</span><span>2D</span></button>
    const pill = addBody(makeDomNode("button", { "aria-selected": "true", class: "active" }, [
      makeDomNode("span", {}, ["IMAX"]),
      makeDomNode("span", {}, ["2D"])
    ]));
    assert.ok(pill);

    // Showtime row with zero-whitespace sibling tags and script/style/noscript noise
    const showBlock = makeDomNode("div", { class: "timeblock" }, [
      makeDomNode("a", { href: "/seat-layout/imax-1" }, [
        makeDomNode("div", {}, ["1:05 PM"]),
        makeDomNode("span", {}, ["IMAX 2D"]),
        makeDomNode("style", {}, [".x{color:red}"]),
        makeDomNode("noscript", {}, ["enable js"])
      ])
    ]);
    const row = addBody(makeDomNode("li", { class: "movieSessions" }, [
      makeDomNode("h3", {}, ["PVR Palazzo, The Nexus Vijaya Mall"]),
      showBlock
    ]));
    assert.ok(row);

    assert.equal(content.joinText(showBlock), "1:05 PM IMAX 2D");
    const dates = content.extractDates();
    assert.equal(dates.length, 1);
    assert.equal(dates[0].text, "Sun 27 Dec");

    const sessions = content.extractSessions();
    assert.equal(sessions.length, 1);
    assert.equal(sessions[0].time_text, "1:05 PM");
    assert.equal(sessions[0].format_text, "IMAX 2D");

    // Tier header + hold countdown with zero-whitespace React sibling tags
    const tierHdr = makeDomNode("div", {}, [
      makeDomNode("span", {}, ["ELITE"]),
      makeDomNode("span", {}, ["₹250"])
    ]);
    tierHdr._rect = { left: 20, top: 60, width: 200, height: 24 };
    const seat = makeDomNode("span", {
      id: "available-seat",
      role: "button",
      class: "available",
      "aria-label": "available seat, row H, column 10"
    }, ["10"]);
    seat._rect = { left: 100, top: 120, width: 28, height: 28 };
    const holdNode = makeDomNode("div", {}, [
      makeDomNode("span", {}, ["Time Left"]),
      makeDomNode("span", {}, ["07:54"])
    ]);
    body.children.length = 0;
    body.childNodes.length = 0;
    addBody(tierHdr);
    addBody(seat);
    addBody(holdNode);

    const snap = content.extractSeatsSnapshot();
    assert.equal(snap.seats.length, 1);
    assert.equal(snap.seats[0].tier_label, "ELITE ₹250");
    assert.equal(content.extractCheckoutHoldSeconds(), 474);
    assert.equal(innerTextReads, 0);

    // Format filter tab switching with zero-whitespace sibling spans
    body.children.length = 0;
    body.childNodes.length = 0;
    const inactivePill = addBody(makeDomNode("button", { "aria-selected": "false" }, [
      makeDomNode("span", {}, ["IMAX"]),
      makeDomNode("span", {}, ["2D"])
    ]));
    inactivePill._clickHandlers.push(() => inactivePill.setAttribute("aria-selected", "true"));
    const switched = await content.tryActivateFormatFilterTab("IMAX 2D");
    assert.equal(switched, true);
    assert.equal(innerTextReads, 0);
  });

  it("returns up to 2 fallbackCandidates (3 total showtimes) from runPollStep for href and inline showtimes", async () => {
    const { body } = setupFakeDom({
      url: "https://www.district.in/movies/dune-part-three-movie-tickets-in-chennai-MV207332"
    });
    const content = require("../content.js");
    const cfg = {
      movieNames: "Dune",
      region: "Chennai",
      selectedTheatreIds: ["pvr-palazzo-nexus-vijaya"],
      customTheatreKeywords: "",
      showFormat: "IMAX 2D",
      targetDate: "27",
      targetMonthHint: "Dec",
      preferredTime: "1:05 PM",
      timeWindowMinutes: 30,
      seatCount: 2
    };

    const dateA = new FakeElement("a", { class: "cinemaDates active", href: "?fromdate=2026-12-27" }, "Sun 27 Dec");
    const row = new FakeElement("li", { class: "movieSessions" }, "");
    row.appendChild(new FakeElement("h3", {}, "PVR Palazzo, The Nexus Vijaya Mall"));

    for (const [time, href] of [
      ["1:05 PM", "/seat-layout/show-1"],
      ["1:10 PM", "https://evil.example/seat-layout/bad"],
      ["1:15 PM", "/seat-layout/show-2"],
      ["1:20 PM", "/seat-layout/show-1"],
      ["1:25 PM", "/seat-layout/show-3"],
      ["1:30 PM", "/seat-layout/show-4"]
    ]) {
      const slot = new FakeElement("li", { class: "timeblock" }, `${time} IMAX 2D`);
      slot.appendChild(new FakeElement("a", { href }, `${time} IMAX 2D`));
      row.appendChild(slot);
    }
    body.appendChild(dateA);
    body.appendChild(row);

    const navRes = await content.runPollStep(cfg, "chennai");
    assert.equal(navRes.status, "SEAT_MAP_NAVIGATING");
    assert.equal(navRes.url, "https://www.district.in/seat-layout/show-1");
    assert.equal(navRes.fallbackCandidates.length, 2);
    assert.deepEqual(
      navRes.fallbackCandidates.map((c) => c.url),
      [
        "https://www.district.in/seat-layout/show-2",
        "https://www.district.in/seat-layout/show-3"
      ]
    );

    // Inline click fallback: ranked[0] has no href and returns NO_ACCEPTABLE_SEATS -> attaches fallbackCandidates
    body.children.length = 0;
    const inlineDate = new FakeElement("a", { class: "cinemaDates active", href: "?fromdate=2026-12-27" }, "Sun 27 Dec");
    const inlineRow = new FakeElement("li", { class: "movieSessions" }, "");
    inlineRow.appendChild(new FakeElement("h3", {}, "PVR Palazzo, The Nexus Vijaya Mall"));
    const primarySlot = new FakeElement("li", { class: "timeblock" }, "1:05 PM IMAX 2D");
    primarySlot._clickHandlers.push(() => {
      const bookedSeat = new FakeElement("span", {
        id: "available-seat",
        role: "button",
        class: "unavailable",
        "aria-label": "unavailable seat, row A, column 1"
      }, "1");
      body.appendChild(bookedSeat);
    });
    const fbSlot1 = new FakeElement("li", { class: "timeblock" }, "1:15 PM IMAX 2D");
    fbSlot1.appendChild(new FakeElement("a", { href: "/seat-layout/fb-1" }, "1:15 PM IMAX 2D"));
    const fbSlot2 = new FakeElement("li", { class: "timeblock" }, "1:25 PM IMAX 2D");
    fbSlot2.appendChild(new FakeElement("a", { href: "/seat-layout/fb-2" }, "1:25 PM IMAX 2D"));
    inlineRow.appendChild(primarySlot);
    inlineRow.appendChild(fbSlot1);
    inlineRow.appendChild(fbSlot2);
    body.appendChild(inlineDate);
    body.appendChild(inlineRow);

    const inlineRes = await content.runPollStep(cfg, "chennai");
    assert.equal(inlineRes.status, "NO_ACCEPTABLE_SEATS");
    assert.equal(inlineRes.fallbackCandidates.length, 2);
    assert.deepEqual(
      inlineRes.fallbackCandidates.map((c) => c.url),
      [
        "https://www.district.in/seat-layout/fb-1",
        "https://www.district.in/seat-layout/fb-2"
      ]
    );
  });

  it("collapses split-node countdown digits around colons in joinText and extractCheckoutHoldSeconds", () => {
    const { body } = setupFakeDom({ url: "https://www.district.in/checkout/order-split" });
    const content = require("../content.js");

    function makeNode(tag, children = []) {
      const el = new FakeElement(tag, {}, "");
      Object.defineProperty(el, "nodeType", { value: 1 });
      el.childNodes = [];
      for (const ch of children) {
        if (typeof ch === "string") {
          el.childNodes.push({ nodeType: 3, nodeValue: ch, textContent: ch });
        } else {
          ch.parentElement = el;
          el.children.push(ch);
          el.childNodes.push(ch);
        }
      }
      Object.defineProperty(el, "textContent", {
        get() {
          return el.childNodes.map((n) => n.textContent || "").join("");
        },
        configurable: true
      });
      return el;
    }

    const splitTimer = makeNode("div", [
      makeNode("span", ["07"]),
      makeNode("span", [":"]),
      makeNode("span", ["54"])
    ]);
    assert.equal(content.joinText(splitTimer), "07:54");

    const splitChain = makeNode("div", [
      makeNode("span", ["1"]),
      makeNode("span", [":"]),
      makeNode("span", ["2"]),
      makeNode("span", [":"]),
      makeNode("span", ["3"])
    ]);
    assert.equal(content.joinText(splitChain), "1:2:3");

    const splitLabeled = makeNode("div", [
      makeNode("span", ["Time Left"]),
      makeNode("span", ["07"]),
      makeNode("span", [":"]),
      makeNode("span", ["54"])
    ]);
    splitLabeled.parentElement = body;
    body.children.push(splitLabeled);
    assert.equal(content.extractCheckoutHoldSeconds(), 474);
  });
});

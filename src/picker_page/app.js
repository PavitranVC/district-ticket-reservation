"use strict";
// All District text reaches the page through textContent only.

const $ = (id) => document.getElementById(id);
const WEEKDAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];
const TIMES = [["Morning", 0, 720], ["Afternoon", 720, 960], ["Evening", 960, 1200], ["Night", 1200, 1440]];
const WHY_TEXT = { picked: "\u2713 Picked", followed: "\u21BB Following", skipped: "\u2298 Skipped", none: "" };
const PREVIEW_DELAY_MS = 250;

const S = {
  token: "", movies: [], runId: null, version: null, saved: null, draft: null,
  rows: [], dates: {}, date: "", formats: new Set(), times: new Set(), query: "",
  plan: null, planError: "", refused: false, seq: 0, loadSeq: 0, timer: null, pending: false,
  job: Promise.resolve(), updating: false, followsPending: false, editing: null, watch: null, pollTimer: null,
  sigs: {}, closed: false, saving: false,
};

// ---------------------------------------------------------------- helpers

function el(tag, props = {}, ...children) {
  const node = document.createElement(tag);
  for (const [name, value] of Object.entries(props)) {
    if (name === "text") node.textContent = value;
    else if (name === "cls") node.className = value;
    else if (name === "on") for (const [type, fn] of Object.entries(value)) node.addEventListener(type, fn);
    else node.setAttribute(name, value);
  }
  node.append(...children);
  return node;
}

function show(id, text) {
  const node = $(id);
  node.hidden = !text;
  node.textContent = text || "";
}

const MAX_STARS = 4;
const clone = (value) => JSON.parse(JSON.stringify(value));
const unique = (list) => [...new Set(list)];

function normal(c) {
  return JSON.stringify([
    [...c.picks].sort(), [...c.skips].sort(), c.follows, [...c.starred].sort(),
    c.wanted_rows, c.seat_number_range.min, c.seat_number_range.max, c.seats_together, c.alert_style,
  ]);
}
const isDirty = () => Boolean(S.draft && S.saved && normal(S.draft) !== normal(S.saved));

function minutes(text) {
  const m = /(\d{1,2}):(\d{2})\s*([ap]m)?/i.exec(text || "");
  if (!m) return 1e6;
  let hours = Number(m[1]);
  if (m[3]) hours = (hours % 12) + (m[3].toLowerCase() === "pm" ? 12 : 0);
  return hours * 60 + Number(m[2]);
}

const clockText = (ms) => new Date(ms).toLocaleString([], { weekday: "short", hour: "2-digit", minute: "2-digit" });

function dayText(day) {
  const date = new Date(day + "T00:00:00");
  return Number.isNaN(date.getTime())
    ? day
    : date.toLocaleDateString("en-IN", { weekday: "short", day: "numeric", month: "short" });
}

async function api(path, body) {
  const options = { headers: { "X-Picker-Token": S.token } };
  if (body !== undefined) {
    options.method = "POST";
    options.headers["Content-Type"] = "application/json";
    options.body = JSON.stringify(body);
  }
  try {
    const response = await fetch(path, options);
    const data = await response.json();
    if (response.status === 401) lock();
    return { status: response.status, data };
  } catch {
    return { status: 0, data: { error: "Could not reach the picker. Is it still running?" } };
  }
}

function lock() {
  S.closed = true;
  clearTimeout(S.pollTimer);
  sessionStorage.removeItem("pickerToken");
  $("app").hidden = true;
  $("add-dialog").close();
  $("locked").hidden = false;
}

// ---------------------------------------------------------------- loading data

function applyMovies(data) {
  S.movies = data.movies;
  const select = $("movie");
  const sig = JSON.stringify(data.movies.map((m) => [m.run_id, m.title, m.state]));
  if (S.sigs.movies !== sig) {
    S.sigs.movies = sig;
    select.replaceChildren(...data.movies.map((m) =>
      el("option", { value: m.run_id, text: m.state === "PAUSED" ? m.title + " (paused)" : m.title })));
  }
  if (S.runId) select.value = S.runId;
  const parts = [];
  if (data.blocked_until_ms) parts.push("Blocked until " + clockText(data.blocked_until_ms) + ". Nothing is loaded until then.");
  show("global", parts.join(" "));
  renderUpdated();
}

function renderUpdated() {
  const movie = S.movies.find((m) => m.run_id === S.runId);
  if (!movie) return show("updated", "");
  const at = movie.last_updated_ms;
  if (!at) return show("updated", "Not loaded yet");
  const min = Math.max(0, Math.round((Date.now() - at) / 60000));
  show("updated", "updated " + (min < 90 ? min + " min" : Math.round(min / 60) + " h") + " ago");
}

async function loadMovies() {
  const r = await api("/api/movies");
  if (r.status !== 200) {
    show("notice", r.data.error);
    return false;
  }
  applyMovies(r.data);
  return true;
}

async function loadListing(runId, keepDraft) {
  const seq = ++S.loadSeq;
  const r = await api("/api/listing?run_id=" + encodeURIComponent(runId));
  if (seq !== S.loadSeq) return false;
  if (r.status !== 200) {
    show("notice", r.data.error);
    return false;
  }
  const data = r.data;
  const choices = data.choices;
  const same = keepDraft && S.runId === runId;
  if (!same || !isDirty()) {
    S.saved = choices;
    S.draft = clone(choices);
    S.version = data.version;
    S.runId = runId;
    fillSeats();
  } else if (normal(choices) === normal(S.saved)) {
    S.version = data.version; // only other movies changed, so saving stays safe
  }
  S.rows = data.shows;
  S.dates = data.dates;
  if (isDirty()) S.rows.forEach(applyProvisional);
  if (!same || !allDates().includes(S.date)) S.date = firstDate();
  $("movie").value = runId;
  renderUpdated();
  render();
  schedulePreview();
  await flush();
  return true;
}

async function selectMovie(runId) {
  if (runId === S.runId) return loadListing(runId, true);
  if (isDirty() && !window.confirm("You have unsaved changes. Discard them and switch movie?")) {
    $("movie").value = S.runId;
    return false;
  }
  stopWatching();
  S.formats.clear();
  S.times.clear();
  S.query = "";
  $("search").value = "";
  S.plan = null;
  S.planError = "";
  S.refused = false;
  show("load-status", "");
  show("notice", "");
  show("save-state", "");
  $("conflict").hidden = true;
  cancelPreview();
  S.draft = S.saved = null;
  resetFollowForm();
  const ok = await loadListing(runId, false);
  const movie = S.movies.find((m) => m.run_id === runId);
  if (ok && movie && movie.refresh && ["queued", "running"].includes(movie.refresh.state)) {
    loadMessage(movie.refresh.state === "queued" ? "Queued for the running tracker." : "Loading the movie page.");
    watch({ kind: "refresh", runId });
  }
  return ok;
}

// ---------------------------------------------------------------- preview

function cancelPreview() {
  S.seq += 1;
  clearTimeout(S.timer);
  S.pending = false;
}

function applyProvisional(row) {
  const d = S.draft;
  const skipped = d.skips.includes(row.show_key);
  const picked = d.picks.includes(row.show_key);
  row.why = skipped ? "skipped" : picked ? "picked" : row.followed ? "followed" : "none";
  row.tracked = !skipped && (picked || row.followed);
  row.must_have = d.starred.includes(row.show_key);
}

function schedulePreview() {
  S.seq += 1; // answers for older drafts are now ignored
  S.pending = true;
  S.updating = true; // the plan on screen is for an older draft
  clearTimeout(S.timer);
  S.timer = setTimeout(flush, PREVIEW_DELAY_MS);
}

function flush() {
  if (!S.pending) return S.job;
  S.pending = false;
  clearTimeout(S.timer);
  S.job = runPreview();
  return S.job;
}

async function runPreview() {
  const seq = ++S.seq;
  const runId = S.runId;
  const r = await api("/api/preview", { run_id: runId, ...S.draft });
  if (seq !== S.seq || runId !== S.runId) return;
  S.updating = false;
  if (r.status === 200) {
    S.rows = r.data.shows;
    S.plan = r.data.plan;
    S.planError = "";
    S.refused = false;
    S.followsPending = false;
  } else if (r.status === 400 && /'(must_have_show|starred)' (is not|has already)/.test(r.data.error) && S.draft.starred.length) {
    // Ask once without stars to learn what is still tracked, then keep every star that may stay.
    const before = S.draft.starred;
    show("notice", "A star was removed because that show " +
      (/started/.test(r.data.error) ? "has already started." : "is no longer tracked."));
    setStars([]);
    await runPreview();
    const kept = before.filter((key) => {
      const row = findRow(key);
      return row && row.tracked && (S.saved.starred.includes(key) || (row.listed_now && !row.started));
    });
    if (runId !== S.runId || !kept.length || kept.length === before.length || S.draft.starred.length) return;
    setStars(kept);
    S.rows.forEach(applyProvisional);
    await runPreview();
    return;
  } else {
    S.plan = null;
    S.planError = r.data.error;
    S.refused = r.status === 400;
  }
  render();
}

function changed() {
  show("save-state", "");
  schedulePreview();
  render();
}

// ---------------------------------------------------------------- choosing

function setStars(keys) {
  S.draft.starred = keys;
  S.draft.must_have_show = keys[0] || null; // kept filled for older versions; all stars count the same
}
const without = (list, key) => list.filter((k) => k !== key);
const findRow = (key) => S.rows.find((r) => r.show_key === key);

async function ready() {
  // Tracking depends on "followed", which only the server can answer.
  if (S.followsPending) await flush();
}

async function toggle(key) {
  await ready();
  const row = findRow(key);
  if (!row || !S.draft) return;
  const d = S.draft;
  if (d.skips.includes(key)) {
    d.skips = without(d.skips, key);
  } else if (row.tracked) {
    d.picks = without(d.picks, key);
    if (row.followed) d.skips = [...d.skips, key];
    setStars(without(d.starred, key));
  } else {
    d.picks = unique([...d.picks, key]);
  }
  show("notice", "");
  applyProvisional(row);
  row.pending = true;
  changed();
}

async function star(key) {
  await ready();
  const row = findRow(key);
  if (!row || !S.draft) return;
  const d = S.draft;
  if (d.starred.includes(key)) {
    setStars(without(d.starred, key));
  } else if (d.starred.length >= MAX_STARS) {
    show("notice", "You can star up to " + MAX_STARS + " shows for each movie. Remove a star first.");
    return;
  } else {
    d.skips = without(d.skips, key);
    if (!row.followed) d.picks = unique([...d.picks, key]);
    setStars([...d.starred, key]);
  }
  show("notice", "");
  S.rows.forEach(applyProvisional);
  row.pending = true;
  changed();
}

function removeGone(key) {
  const d = S.draft;
  d.picks = without(d.picks, key);
  d.skips = without(d.skips, key);
  setStars(without(d.starred, key));
  S.rows = S.rows.filter((r) => r.show_key !== key);
  changed();
}

// ---------------------------------------------------------------- rendering

const allDates = () => unique([...Object.keys(S.dates), ...S.rows.map((r) => r.date)].filter(Boolean)).sort();

function firstDate() {
  const days = allDates();
  return days.find((d) => S.rows.some((r) => r.date === d && r.listed_now && !r.started)) || days[0] || "";
}

function timeName(row) {
  const at = minutes(row.time);
  const found = TIMES.find((t) => at >= t[1] && at < t[2]);
  return found ? found[0] : "";
}

function visible(row) {
  return (!S.formats.size || S.formats.has(row.format)) &&
    (!S.times.size || S.times.has(timeName(row))) &&
    row.theatre.toLowerCase().includes(S.query);
}

/** Rebuild a container only when its structure changed, keeping keyboard focus. */
function rebuild(id, signature, build) {
  const sig = JSON.stringify(signature);
  if (S.sigs[id] === sig) return false;
  S.sigs[id] = sig;
  const active = document.activeElement;
  const key = active && $(id).contains(active) ? active.dataset.fk : null;
  const x = window.scrollX;
  const y = window.scrollY;
  $(id).replaceChildren(...build());
  if (key) {
    const again = [...$(id).querySelectorAll("[data-fk]")].find((n) => n.dataset.fk === key);
    if (again) again.focus({ preventScroll: true });
  }
  window.scrollTo(x, y);
  return true;
}

function render() {
  const has = Boolean(S.draft);
  $("movie-view").hidden = !has;
  $("bar").hidden = !has;
  $("no-movies").hidden = has || S.movies.length > 0;
  $("refresh").disabled = !has;
  if (!has) return;
  renderTabs();
  renderChips();
  renderTheatres();
  renderGone();
  renderFollows();
  renderBar();
}

function selectDate(day) {
  S.date = day;
  render();
}

function tabKey(event) {
  const days = allDates();
  const step = { ArrowRight: 1, ArrowLeft: -1 }[event.key];
  let next = null;
  if (step) next = days[(days.indexOf(S.date) + step + days.length) % days.length];
  else if (event.key === "Home") next = days[0];
  else if (event.key === "End") next = days[days.length - 1];
  if (next === null) return;
  event.preventDefault();
  selectDate(next);
  $("date-tabs").querySelector('[aria-selected="true"]').focus();
}

function renderTabs() {
  const days = allDates();
  rebuild("date-tabs", days, () => days.map((day) => el("button",
    { type: "button", role: "tab", "data-fk": "tab " + day, "data-day": day, "aria-controls": "date-panel",
      on: { click: () => selectDate(day), keydown: tabKey } },
    el("span", { text: dayText(day) }), el("small"))));
  for (const tab of $("date-tabs").children) {
    const day = tab.dataset.day;
    const on = day === S.date;
    tab.setAttribute("aria-selected", String(on));
    tab.tabIndex = on ? 0 : -1;
    tab.lastChild.textContent = S.rows.filter((r) => r.date === day && r.tracked && !r.started).length + " tracked";
  }
}

function chips(id, names, chosen) {
  rebuild(id, names, () => names.map((name) => el("button",
    { type: "button", cls: "chip", "data-fk": id + name, "data-name": name, text: name,
      on: { click: () => { if (!chosen.delete(name)) chosen.add(name); render(); } } })));
  for (const chip of $(id).children) chip.setAttribute("aria-pressed", String(chosen.has(chip.dataset.name)));
}

function renderChips() {
  const dated = S.rows.filter((r) => r.date);
  chips("format-chips", unique([...dated.map((r) => r.format), ...S.formats]).sort(), S.formats);
  chips("time-chips", TIMES.map((t) => t[0]).filter((n) => S.times.has(n) || dated.some((r) => timeName(r) === n)), S.times);
}

function showCell(row) {
  const key = row.show_key;
  return el("div", { cls: "show" },
    el("button", { type: "button", cls: "time", "data-fk": "time " + key, "data-key": key, on: { click: () => toggle(key) } },
      el("b", { text: row.time }), el("small")),
    el("button", { type: "button", cls: "star", "data-fk": "star " + key, "data-key": key, on: { click: () => star(key) } }));
}

function stateWords(row) {
  const words = [];
  if (WHY_TEXT[row.why]) words.push(WHY_TEXT[row.why]);
  if (row.started) words.push("Started");
  else if (!row.listed_now) words.push("Not listed now");
  else if (!row.availability) words.push("Sold out");
  return words;
}

function updateCell(cell, row) {
  const [time, starButton] = cell.children;
  const words = stateWords(row);
  const name = [row.theatre, row.format, row.time].join(", ");
  time.dataset.why = row.why;
  time.classList.toggle("sold", row.listed_now && !row.availability);
  time.classList.toggle("pending", Boolean(row.pending));
  time.disabled = row.started && !row.tracked && row.why !== "skipped";
  time.lastChild.textContent = words.join(" \u00B7 ");
  time.setAttribute("aria-pressed", String(row.tracked));
  time.setAttribute("aria-label", [name, row.tracked ? "tracked" : "not tracked",
    ...words.map((w) => w.replace(/^\W+/, ""))].join(", "));
  starButton.textContent = row.must_have ? "\u2605" : "\u2606";
  starButton.disabled = !row.must_have && (!row.listed_now || row.started);
  starButton.setAttribute("aria-pressed", String(row.must_have));
  starButton.setAttribute("aria-label", "Star for more snapshots: " + name);
  starButton.title = "Star: more snapshots of this show";
}

function theatreCard(theatre, rows) {
  const formats = unique(rows.map((r) => r.format)).sort();
  return el("section", { cls: "card theatre" },
    el("div", { cls: "theatre-head" },
      el("h2", { text: theatre }),
      el("button", { type: "button", "data-fk": "follow " + theatre, text: "Follow theatre",
        "aria-label": "Follow theatre " + theatre, on: { click: () => followTheatre(theatre) } })),
    ...formats.flatMap((format) => [
      el("p", { cls: "format-name", text: format }),
      el("div", { cls: "shows" }, ...rows.filter((r) => r.format === format).map(showCell)),
    ]));
}

function renderTheatres() {
  const onDate = S.rows.filter((r) => r.date === S.date && S.date);
  const rows = onDate.filter(visible).sort((a, b) =>
    a.theatre.localeCompare(b.theatre) || minutes(a.time) - minutes(b.time) || a.show_key.localeCompare(b.show_key));
  rebuild("theatres", [S.date, rows.map((r) => [r.theatre, r.format, r.show_key, r.time])], () =>
    unique(rows.map((r) => r.theatre)).map((t) => theatreCard(t, rows.filter((r) => r.theatre === t))));
  const byKey = new Map(rows.map((r) => [r.show_key, r]));
  for (const cell of $("theatres").querySelectorAll(".show")) updateCell(cell, byKey.get(cell.firstChild.dataset.key));
  const noListing = !allDates().length;
  const hidden = onDate.length > 0 && !rows.length;
  $("empty").hidden = rows.length > 0;
  $("empty-text").textContent = noListing
    ? "No listing yet for this movie. Press Refresh to load it."
    : hidden ? "Your filters hide every show on this date." : "No shows are listed on this date.";
  $("clear-filters").hidden = !hidden;
  $("empty-refresh").hidden = !noListing;
  $("stale").hidden = !((S.dates[S.date] || {}).stale || onDate.some((r) => r.stale && r.listed_now));
}

function renderGone() {
  const rows = S.rows.filter((r) => !r.date);
  $("gone").hidden = !rows.length;
  rebuild("gone-list", rows.map((r) => [r.show_key, r.why, r.must_have]), () => rows.map((r) => el("li", {},
    el("span", { text: [r.show_key, WHY_TEXT[r.why], "Not listed now", r.must_have ? "\u2605 Starred" : ""]
      .filter(Boolean).join(" \u00B7 ") }),
    el("button", { type: "button", "data-fk": "gone " + r.show_key, text: "Remove",
      "aria-label": "Remove " + r.show_key, on: { click: () => removeGone(r.show_key) } }))));
}

// ---------------------------------------------------------------- follows

function ruleText(rule) {
  return [
    rule.theatres.join(", ") || "Any theatre",
    rule.formats.join(", ") || "Any format",
    [...rule.weekdays, ...rule.dates.map(dayText)].join(", ") || "Any day",
    rule.time_range ? rule.time_range.start + " to " + rule.time_range.end : "Any time",
  ].join(" \u00B7 ");
}

function checks(id, values, label = (v) => v) {
  rebuild(id, values, () => {
    const old = new Set(ticked(id));
    return values.map((value) => {
      const box = el("input", { type: "checkbox", value, "data-fk": id + value });
      box.checked = old.has(value);
      return el("label", {}, box, el("span", { text: label(value) }));
    });
  });
}
const ticked = (id) => [...$(id).querySelectorAll("input:checked")].map((b) => b.value);
const tick = (id, values) => {
  for (const box of $(id).querySelectorAll("input")) box.checked = values.includes(box.value);
};

function renderFollows() {
  const rules = S.draft.follows;
  const of = (name) => rules.flatMap((r) => r[name]);
  checks("f-theatres", unique([...S.rows.map((r) => r.theatre), ...of("theatres")].filter(Boolean)).sort());
  const formats = unique([...S.rows.map((r) => r.format), ...of("formats")].filter(Boolean)).sort();
  checks("f-formats", formats);
  checks("f-weekdays", WEEKDAYS);
  checks("f-dates", unique([...allDates(), ...of("dates")]).sort(), dayText);
  rebuild("any-format", formats, () => formats.map((f) => el("option", { value: f, text: f })));
  $("any-format-add").disabled = !formats.length;
  $("follow-summary").textContent = "Follow theatre (" + rules.length + (rules.length === 1 ? " rule)" : " rules)");
  rebuild("follow-list", rules, () => rules.map((rule, i) => el("li", {},
    el("span", { text: ruleText(rule) }),
    el("button", { type: "button", "data-fk": "edit" + i, text: "Edit", "aria-label": "Edit follow: " + ruleText(rule),
      on: { click: () => editRule(i) } }),
    el("button", { type: "button", "data-fk": "delete" + i, text: "Delete", "aria-label": "Delete follow: " + ruleText(rule),
      on: { click: () => deleteRule(i) } }))));
}

function resetFollowForm() {
  S.editing = null;
  $("follow-form").reset();
  $("follow-heading").textContent = "Follow theatre";
  $("follow-submit").textContent = "Add follow";
  $("follow-cancel").hidden = true;
  show("follow-error", "");
}

function setRules(rules) {
  S.draft.follows = rules;
  S.followsPending = true;
  show("notice", "");
  changed();
}

function editRule(i) {
  const rule = S.draft.follows[i];
  resetFollowForm();
  S.editing = i;
  for (const name of ["theatres", "formats", "weekdays", "dates"]) tick("f-" + name, rule[name]);
  $("f-start").value = rule.time_range ? rule.time_range.start : "";
  $("f-end").value = rule.time_range ? rule.time_range.end : "";
  $("follow-heading").textContent = "Edit follow";
  $("follow-submit").textContent = "Save follow";
  $("follow-cancel").hidden = false;
  $("follow-submit").focus();
}

function deleteRule(i) {
  resetFollowForm();
  setRules(S.draft.follows.filter((_r, n) => n !== i));
  $("follow-summary").focus({ preventScroll: true });
}

function followTheatre(theatre) {
  resetFollowForm();
  tick("f-theatres", [theatre]);
  $("follow-panel").open = true;
  $("follow-submit").focus();
}

function submitRule(event) {
  event.preventDefault();
  const rule = {
    theatres: ticked("f-theatres"), formats: ticked("f-formats"), dates: ticked("f-dates"),
    weekdays: ticked("f-weekdays"), time_range: null,
  };
  const start = $("f-start").value;
  const end = $("f-end").value;
  const old = S.editing === null ? null : S.draft.follows[S.editing];
  if (!rule.theatres.length && !(old && !old.theatres.length)) return show("follow-error", "Tick at least one theatre.");
  if (Boolean(start) !== Boolean(end) || (start && start >= end)) {
    return show("follow-error", "Give a start time and a later end time, or leave both empty.");
  }
  if (start) rule.time_range = { start, end };
  const rules = [...S.draft.follows];
  if (S.editing === null) rules.push(rule);
  else rules[S.editing] = rule;
  resetFollowForm();
  setRules(rules);
}

function followFormat() {
  const format = $("any-format").value;
  if (!format) return;
  const rule = { theatres: [], formats: [format], dates: [], weekdays: [], time_range: null };
  if (S.draft.follows.some((r) => JSON.stringify(r) === JSON.stringify(rule))) return;
  setRules([...S.draft.follows, rule]);
}

// ---------------------------------------------------------------- seats

function fillSeats() {
  const d = S.draft;
  $("s-rows").value = d.wanted_rows.join(", ");
  $("s-min").value = d.seat_number_range.min;
  $("s-max").value = d.seat_number_range.max;
  $("s-together").value = d.seats_together;
  $("s-alert").value = d.alert_style;
}

function readSeats() {
  const d = S.draft;
  if (!d) return;
  const number = (id) => (/^\d+$/.test($(id).value) ? Number($(id).value) : null);
  d.wanted_rows = unique($("s-rows").value.toUpperCase().split(/[\s,]+/).filter(Boolean));
  d.seat_number_range = { min: number("s-min"), max: number("s-max") };
  d.seats_together = number("s-together");
  d.alert_style = $("s-alert").value;
  changed();
}

// ---------------------------------------------------------------- bar, save

function renderBar() {
  const count = S.rows.filter((r) => r.tracked && !r.started).length;
  $("chosen").textContent = count + (count === 1 ? " show chosen" : " shows chosen");
  const plan = S.plan;
  const lines = [];
  let text = "Checking the plan\u2026";
  let cls = "";
  if (S.planError) {
    text = "Plan not checked: " + S.planError;
    cls = "bad";
  } else if (plan) {
    text = "Plan: " + plan.status + " \u00B7 " + plan.seat_reads_per_hour + " seat reads/h, " +
      plan.total_loads_per_hour + " page loads/h";
    if (plan.expected_gap_max !== null) {
      text += " \u00B7 each show about every " + unique([plan.expected_gap_min, plan.expected_gap_max]
        .map(Math.round)).join(" to ") + " min";
    }
    if (plan.starred_gap_max !== null) text += " \u00B7 \u2605 about every " + Math.round(plan.starred_gap_max) + " min";
    cls = plan.can_start ? "good" : "bad";
    lines.push(...plan.reasons);
    if (!plan.can_start) {
      lines.push("You can still save, but Start will refuse this plan.");
      lines.push(...plan.suggestions.map((s) => "Suggestion: " + s.label + ". " + s.reason));
    }
  }
  $("plan").textContent = S.updating && plan ? text + " (updating\u2026)" : text;
  $("plan").className = cls;
  $("plan-details").replaceChildren(...lines.map((line) => el("p", { text: line })));
  $("save").disabled = S.refused || S.saving;
  if (isDirty()) $("save-state").textContent = "Unsaved changes";
  else if ($("save-state").textContent === "Unsaved changes") $("save-state").textContent = "";
  $("save-state").hidden = false;
}

async function save() {
  if (S.saving || !S.draft) return;
  S.saving = true;
  try {
    await flush(); // lets a removed star settle before saving
    const runId = S.runId;
    const sent = clone(S.draft);
    const r = await api("/api/save", { run_id: runId, version: S.version, ...sent });
    if (runId !== S.runId) return;
    if (r.status === 200) {
      S.version = r.data.version;
      S.saved = sent;
      $("conflict").hidden = true;
      show("notice", "");
      show("save-state", "Saved");
    } else if (r.status === 409) {
      $("conflict").hidden = false;
      $("conflict-reload").focus();
    } else {
      show("notice", "Not saved: " + r.data.error);
    }
  } finally {
    S.saving = false;
    render();
  }
}

async function conflictReload() {
  $("conflict").hidden = true;
  cancelPreview();
  S.draft = S.saved = null;
  resetFollowForm();
  await loadListing(S.runId, false);
}

async function conflictKeep() {
  const r = await api("/api/listing?run_id=" + encodeURIComponent(S.runId));
  if (r.status !== 200) return show("notice", r.data.error);
  if (!window.confirm("Save your choices for this movie over the newer saved ones?")) return;
  S.version = r.data.version;
  S.saved = r.data.choices;
  $("conflict").hidden = true;
  await save();
}

// ---------------------------------------------------------------- refresh, add

const loadMessage = (text) => show("load-status", text);

function refusalText(data) {
  let text = data.message || data.error || "That did not work.";
  if (data.state === "too_soon") text += " Try again after " + clockText(data.retry_at_ms) + ".";
  if (data.state === "blocked") text = "Blocked until " + clockText(data.resume_at_ms) + ". " + text;
  if (data.state === "paused" && data.resume_at_ms) text += " Try again after " + clockText(data.resume_at_ms) + ".";
  return text;
}

function stopWatching() {
  clearTimeout(S.pollTimer);
  S.watch = null;
}

function watch(what) {
  stopWatching();
  S.watch = what;
  S.pollTimer = setTimeout(poll, 1000);
}

async function poll() {
  const what = S.watch;
  if (!what) return;
  const r = await api("/api/status");
  if (S.watch !== what || S.closed) return;
  const again = (ms) => { S.pollTimer = setTimeout(poll, ms); };
  if (r.status !== 200) return again(3000);
  applyMovies(r.data);
  const job = r.data.job;
  if (what.kind === "add") {
    if (job && job.state === "loading") return again(1000);
    S.watch = null;
    if (job && job.state === "done") {
      loadMessage("Movie added.");
      await selectMovie(job.run_id);
      loadMessage("Movie added.");
    } else {
      loadMessage("Adding the movie failed. " + ((job && job.message) || ""));
    }
    return;
  }
  const movie = r.data.movies.find((m) => m.run_id === what.runId);
  const state = movie && movie.refresh ? movie.refresh.state : "failed";
  if (state === "queued" || state === "running") return again(state === "queued" ? 2000 : 1000);
  S.watch = null;
  if (state === "done") {
    await loadListing(what.runId, true);
    loadMessage("Listing updated.");
  } else {
    loadMessage("Refresh failed. " + ((movie && movie.refresh && movie.refresh.message) || ""));
  }
}

async function refresh() {
  const runId = S.runId;
  loadMessage("Asking for a refresh\u2026");
  const r = await api("/api/refresh", { run_id: runId });
  if (runId !== S.runId) return;
  const data = r.data;
  loadMessage(refusalText(data));
  if (r.status === 200 && (data.state === "loading" || data.state === "queued")) watch({ kind: "refresh", runId });
}

function openAdd() {
  $("add-form").reset();
  $("add-choices").replaceChildren();
  show("add-message", "");
  $("add-message").hidden = false;
  $("add-submit").disabled = false;
  if (!$("add-dialog").open) $("add-dialog").showModal();
  $("add-link").focus();
}

function askChoice(data) {
  $("add-message").textContent = "This movie was tracked before. Continue that run or start a new release?";
  const options = [["new", "Start a new release"], ...data.runs.map((run) =>
    ["continue " + run.run_id, "Continue " + run.title + " (last show " + (run.last_show_date || "unknown") + ")"])];
  const suggested = data.suggested === "continue" && data.runs.length ? "continue " + data.runs[0].run_id : "new";
  $("add-choices").replaceChildren(...options.map(([value, text]) => {
    const radio = el("input", { type: "radio", name: "choice", value });
    radio.checked = value === suggested;
    return el("label", {}, radio, el("span", { text }));
  }));
  $("add-choices").querySelector("input:checked").focus();
}

async function submitAdd(event) {
  event.preventDefault();
  const body = { link: $("add-link").value.trim() };
  const choice = $("add-choices").querySelector("input:checked");
  if (choice) body.choice = choice.value;
  $("add-submit").disabled = true;
  $("add-message").hidden = false;
  $("add-message").textContent = "Adding\u2026";
  const r = await api("/api/add", body);
  $("add-submit").disabled = false;
  const data = r.data;
  if (r.status === 200 && data.state === "needs_choice") return askChoice(data);
  if (r.status !== 200 || !["selected", "added", "queued", "loading"].includes(data.state)) {
    $("add-message").textContent = refusalText(data);
    return;
  }
  $("add-dialog").close();
  if (data.state === "loading") {
    watch({ kind: "add" });
    loadMessage(data.message);
    return;
  }
  await loadMovies();
  if (!(await selectMovie(data.run_id))) return;
  if (data.state === "queued") {
    loadMessage(data.message);
    watch({ kind: "refresh", runId: data.run_id });
  } else {
    loadMessage(data.state === "selected" ? "That movie is already tracked." : "Movie added.");
  }
}

async function closePicker() {
  if (isDirty() && !window.confirm("You have unsaved changes. Close the picker without saving?")) return;
  const r = await api("/api/close", {});
  if (r.status !== 200) return show("notice", r.data.error);
  S.closed = true;
  stopWatching();
  sessionStorage.removeItem("pickerToken");
  $("app").hidden = true;
  $("closed").hidden = false;
}

// ---------------------------------------------------------------- start

function takeToken() {
  const parts = location.hash.slice(1).split("&");
  if (parts[0]) {
    sessionStorage.setItem("pickerToken", parts[0]);
    history.replaceState(null, "", location.pathname);
  }
  S.token = sessionStorage.getItem("pickerToken") || "";
  return parts.includes("add");
}

async function start() {
  const params = new URLSearchParams(location.search); // used by the desktop app's links
  const wantsAdd = takeToken() || params.has("add");
  if (!S.token) return lock();
  $("movie").addEventListener("change", (e) => selectMovie(e.target.value));
  $("add-open").addEventListener("click", openAdd);
  $("add-cancel").addEventListener("click", () => $("add-dialog").close());
  $("add-form").addEventListener("submit", submitAdd);
  $("add-link").addEventListener("input", () => $("add-choices").replaceChildren());
  $("refresh").addEventListener("click", refresh);
  $("empty-refresh").addEventListener("click", refresh);
  $("close").addEventListener("click", closePicker);
  $("search").addEventListener("input", (e) => { S.query = e.target.value.trim().toLowerCase(); render(); });
  $("clear-filters").addEventListener("click", () => {
    S.formats.clear();
    S.times.clear();
    S.query = "";
    $("search").value = "";
    render();
    $("search").focus({ preventScroll: true });
  });
  $("follow-form").addEventListener("submit", submitRule);
  $("follow-cancel").addEventListener("click", resetFollowForm);
  $("any-format-add").addEventListener("click", followFormat);
  for (const id of ["s-rows", "s-min", "s-max", "s-together"]) $(id).addEventListener("input", readSeats);
  $("s-alert").addEventListener("change", readSeats);
  $("save").addEventListener("click", save);
  $("conflict-reload").addEventListener("click", conflictReload);
  $("conflict-keep").addEventListener("click", conflictKeep);
  window.addEventListener("beforeunload", (event) => {
    if (S.closed || !isDirty()) return;
    event.preventDefault();
    event.returnValue = "";
  });
  setInterval(renderUpdated, 30000);

  const first = await api("/api/movies");
  if (first.status === 401) return;
  $("app").hidden = false;
  if (first.status !== 200) return show("notice", first.data.error);
  applyMovies(first.data);
  render();
  const wanted = S.movies.find((m) => m.run_id === params.get("run_id")) || S.movies[0];
  if (wanted) await selectMovie(wanted.run_id);
  if (wantsAdd) openAdd();
}

start();

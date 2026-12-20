(function (root, factory) {
  if (typeof module === "object" && module.exports) {
    module.exports = factory(require("./theatres.js"), require("./matcher.js"));
  } else {
    root.DistrictPatternTracker = factory(root.DistrictTheatres, root.DistrictMatcher);
  }
}(typeof globalThis !== "undefined" ? globalThis : this, function (theatresMod, matcher) {
  "use strict";

  const IST_OFFSET_MS = 330 * 60 * 1000;
  const DEFAULT_TARGET_DATE = "2026-12-27";

  const MONTH_ABBR_TO_NUM = {
    jan: 1,
    feb: 2,
    mar: 3,
    apr: 4,
    may: 5,
    jun: 6,
    jul: 7,
    aug: 8,
    sep: 9,
    oct: 10,
    nov: 11,
    dec: 12
  };

  function cleanSpace(text) {
    return String(text || "").replace(/\s+/g, " ").trim();
  }

  function dedupeFormatLabel(text) {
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

  function pad2(n) {
    return String(n).padStart(2, "0");
  }

  function parseIsoMs(observedAtIso) {
    let cleaned = String(observedAtIso || "").trim();
    if (!cleaned) return NaN;
    if (/^\d{4}-\d{2}-\d{2}$/.test(cleaned)) {
      cleaned += "T00:00:00+05:30";
    } else if (/^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?$/.test(cleaned)) {
      cleaned = cleaned.replace(" ", "T") + "+05:30";
    }
    return Date.parse(cleaned);
  }

  function toIstComponents(observedAtIso) {
    const ms = observedAtIso instanceof Date ? observedAtIso.getTime() : parseIsoMs(observedAtIso);
    if (!Number.isFinite(ms)) return null;
    const ist = new Date(ms + IST_OFFSET_MS);
    const year = ist.getUTCFullYear();
    const month = ist.getUTCMonth() + 1;
    const day = ist.getUTCDate();
    const hour = ist.getUTCHours();
    const minute = ist.getUTCMinutes();
    return {
      ms,
      year,
      month,
      day,
      hour,
      minute,
      localDate: `${year}-${pad2(month)}-${pad2(day)}`,
      localTimeHHMM: `${pad2(hour)}:${pad2(minute)}`
    };
  }

  function formatIsoDateUtc(year, month, day) {
    const d = new Date(Date.UTC(year, month - 1, day));
    if (
      d.getUTCFullYear() !== year ||
      d.getUTCMonth() + 1 !== month ||
      d.getUTCDate() !== day
    ) {
      return null;
    }
    return `${year}-${pad2(month)}-${pad2(day)}`;
  }

  function parseIsoDateParts(isoStr) {
    const m = String(isoStr || "").trim().match(/^(\d{4})-(\d{2})-(\d{2})$/);
    if (!m) return null;
    const year = parseInt(m[1], 10);
    const month = parseInt(m[2], 10);
    const day = parseInt(m[3], 10);
    if (!formatIsoDateUtc(year, month, day)) return null;
    return { year, month, day };
  }

  function addDaysToIsoDate(isoStr, deltaDays) {
    const parts = parseIsoDateParts(isoStr);
    if (!parts) return null;
    const ms = Date.UTC(parts.year, parts.month - 1, parts.day) + deltaDays * 86400000;
    const d = new Date(ms);
    return `${d.getUTCFullYear()}-${pad2(d.getUTCMonth() + 1)}-${pad2(d.getUTCDate())}`;
  }

  function diffIsoDays(targetIso, baseIso) {
    const t = parseIsoDateParts(targetIso);
    const b = parseIsoDateParts(baseIso);
    if (!t || !b) return null;
    const tMs = Date.UTC(t.year, t.month - 1, t.day);
    const bMs = Date.UTC(b.year, b.month - 1, b.day);
    return Math.round((tMs - bMs) / 86400000);
  }

  function extractIsoDate(dateText, href = "", referenceDateStr = null) {
    const textStr = String(dateText || "");
    const hrefStr = String(href || "");

    const fromDateMatch = hrefStr.match(/fromdate=(\d{4}-\d{2}-\d{2})/i);
    if (fromDateMatch && parseIsoDateParts(fromDateMatch[1])) {
      return fromDateMatch[1];
    }

    for (const src of [textStr, hrefStr]) {
      const fullMatch = src.match(/\b(\d{4}-\d{2}-\d{2})\b/);
      if (fullMatch && parseIsoDateParts(fullMatch[1])) {
        return fullMatch[1];
      }
    }

    const cleaned = cleanSpace(textStr);
    if (!cleaned) return null;

    const scrubbed = cleaned.replace(/\d{1,2}[:.]\d{2}/g, " ");
    const dayMatches = scrubbed.match(/\b\d{1,2}\b/g) || [];
    const dayCandidates = dayMatches.map((d) => parseInt(d, 10)).filter((d) => d >= 1 && d <= 31);
    if (dayCandidates.length === 0) return null;
    const dayNum = dayCandidates[0];

    const tokens = matcher.normalizeText(scrubbed).split(" ").filter(Boolean);
    let monthNum = null;
    for (const tok of tokens) {
      for (const [abbr, num] of Object.entries(MONTH_ABBR_TO_NUM)) {
        if (tok === abbr || tok.startsWith(abbr)) {
          monthNum = num;
          break;
        }
      }
      if (monthNum !== null) break;
    }

    const refParts =
      parseIsoDateParts(referenceDateStr) ||
      parseIsoDateParts(toIstComponents(new Date()).localDate);

    if (monthNum !== null) {
      let year = refParts.year;
      if (refParts.month >= 11 && monthNum <= 2) {
        year += 1;
      } else if (refParts.month <= 2 && monthNum >= 11) {
        year -= 1;
      }
      return formatIsoDateUtc(year, monthNum, dayNum);
    }

    let year = refParts.year;
    let month = refParts.month;
    if (refParts.day - dayNum >= 10) {
      if (month === 12) {
        year += 1;
        month = 1;
      } else {
        month += 1;
      }
    }
    const firstTry = formatIsoDateUtc(year, month, dayNum);
    if (firstTry) return firstTry;

    if (month === 12) {
      year += 1;
      month = 1;
    } else {
      month += 1;
    }
    return formatIsoDateUtc(year, month, dayNum);
  }

  function resolveTargetIsoDate(configOrDate, referenceDateStr = null) {
    if (typeof configOrDate === "string") {
      return extractIsoDate(configOrDate, "", referenceDateStr) || DEFAULT_TARGET_DATE;
    }
    const cfg = configOrDate || {};
    const hint = `${cfg.targetDate || ""} ${cfg.targetMonthHint || ""}`.trim();
    return extractIsoDate(hint, "", referenceDateStr) || DEFAULT_TARGET_DATE;
  }

  function formatMinutesHHMM(minutesSinceMidnight) {
    const dayMins = 24 * 60;
    const wrapped = ((Math.round(minutesSinceMidnight) % dayMins) + dayMins) % dayMins;
    const hh = Math.floor(wrapped / 60);
    const mm = wrapped % 60;
    return `${pad2(hh)}:${pad2(mm)}`;
  }

  function parseHHMMToMinutes(hhmm) {
    const m = String(hhmm || "").match(/^\s*(\d{1,2}):(\d{2})\s*$/);
    if (!m) return null;
    const hh = parseInt(m[1], 10);
    const mm = parseInt(m[2], 10);
    if (hh < 0 || hh > 23 || mm < 0 || mm > 59) return null;
    return hh * 60 + mm;
  }

  function dedupePreserveOrder(items, sortChronologically = false) {
    const seen = new Set();
    const out = [];
    for (const item of items || []) {
      const cleaned = cleanSpace(item);
      if (!cleaned) continue;
      const key = matcher.normalizeText(cleaned) || cleaned.toLowerCase();
      if (!seen.has(key)) {
        seen.add(key);
        out.push(cleaned);
      }
    }
    if (sortChronologically) {
      out.sort((a, b) => {
        const ma = matcher.parseTimeToMinutes(a);
        const mb = matcher.parseTimeToMinutes(b);
        const va = ma !== null ? ma : 9999;
        const vb = mb !== null ? mb : 9999;
        if (va !== vb) return va - vb;
        return a.localeCompare(b);
      });
    }
    return out;
  }

  function lookupSessionsForDate(sessionsByDate, { dateLabel, isoDate, href, refDateStr }) {
    if (!sessionsByDate || typeof sessionsByDate !== "object") return [];
    for (const key of [dateLabel, isoDate || "", href || ""]) {
      if (key && Object.prototype.hasOwnProperty.call(sessionsByDate, key)) {
        return Array.isArray(sessionsByDate[key]) ? sessionsByDate[key] : [];
      }
    }

    const normLabel = matcher.normalizeText(dateLabel);
    for (const [key, val] of Object.entries(sessionsByDate)) {
      if (isoDate && extractIsoDate(key, "", refDateStr) === isoDate) {
        return Array.isArray(val) ? val : [];
      }
      if (normLabel && matcher.normalizeText(key) === normLabel) {
        return Array.isArray(val) ? val : [];
      }
    }
    return [];
  }

  function summarizeSnapshot(
    dates = [],
    sessionsByDate = {},
    observedAtIso = new Date().toISOString(),
    options = {}
  ) {
    const baseDefault = (theatresMod && theatresMod.DEFAULT_CONFIG) || {};
    const effectiveConfig = theatresMod && typeof theatresMod.normalizeConfig === "function"
      ? theatresMod.normalizeConfig(options.config || options.target || baseDefault)
      : Object.assign({}, baseDefault, options.config || options.target || {});

    const palazzoTarget = {
      selectedTheatreIds: ["pvr-palazzo-nexus-vijaya"],
      customTheatreKeywords: ""
    };
    const targetFormat = effectiveConfig.showFormat || "IMAX 2D";

    const obs = toIstComponents(observedAtIso) || toIstComponents(new Date());
    const obsLocalDate = obs.localDate;

    const normalizedDates = [];
    const seenKeys = new Set();

    function addDateSpec(rawText, rawHref) {
      const text = cleanSpace(rawText);
      const href = cleanSpace(rawHref);
      const iso = extractIsoDate(text, href, obsLocalDate);
      const label = text || iso || "";
      if (!label) return;
      const canon = iso || matcher.normalizeText(label);
      if (!canon || seenKeys.has(canon)) return;
      seenKeys.add(canon);
      normalizedDates.push({ dateLabel: label, isoDate: iso, href });
    }

    for (const item of dates || []) {
      if (item && typeof item === "object") {
        addDateSpec(item.text || item.date_label || "", item.href || "");
      } else {
        addDateSpec(String(item || ""), "");
      }
    }

    if (sessionsByDate && typeof sessionsByDate === "object") {
      for (const key of Object.keys(sessionsByDate)) {
        const iso = extractIsoDate(key, "", obsLocalDate);
        const canon = iso || matcher.normalizeText(key);
        if (canon && !seenKeys.has(canon)) {
          addDateSpec(key, "");
        }
      }
    }

    const dateSummaries = [];
    const allTheatresMap = new Map();
    const allImaxTheatresMap = new Map();
    const allTargetTheatresMap = new Map();
    const palazzoShowtimesByDate = {};
    const targetShowtimesByDate = {};

    for (const { dateLabel, isoDate, href } of normalizedDates) {
      const candidates = lookupSessionsForDate(sessionsByDate, {
        dateLabel,
        isoDate,
        href,
        refDateStr: obsLocalDate
      });

      const dateTheatresMap = new Map();
      const dateImaxMap = new Map();
      const dateOtherImaxMap = new Map();
      const palazzoImaxTimes = [];
      const targetShowtimes = [];
      const palazzoFormats = [];
      let palazzoAnyOpen = false;
      let palazzoAvailableCount = 0;
      let palazzoTotalCount = 0;
      let targetAnyOpen = false;
      let targetAvailableCount = 0;
      let targetTotalCount = 0;
      let imaxAvailableCount = 0;
      let imaxTotalCount = 0;

      for (const cand of candidates) {
        if (!cand) continue;
        const theatreClean = cleanSpace(cand.theatre_name);
        const theatreNorm = matcher.normalizeText(theatreClean);
        if (theatreNorm) {
          if (!dateTheatresMap.has(theatreNorm)) dateTheatresMap.set(theatreNorm, theatreClean);
          if (!allTheatresMap.has(theatreNorm)) allTheatresMap.set(theatreNorm, theatreClean);
        }

        const avail = matcher.isShowtimeAvailable(cand);
        const isImax2d = matcher.matchFormat(cand.format_text, "IMAX 2D");
        const isTargetFormat = matcher.matchFormat(cand.format_text, targetFormat);
        const isPalazzo = matcher.matchTheatre(theatreClean, palazzoTarget);
        const isTargetTheatre = matcher.matchTheatre(theatreClean, effectiveConfig);

        if (avail && isPalazzo) {
          palazzoAnyOpen = true;
          if (cand.format_text) {
            const cleanFmt = dedupeFormatLabel(cand.format_text);
            if (cleanFmt) palazzoFormats.push(cleanFmt);
          }
        }
        if (avail && isTargetTheatre) {
          targetAnyOpen = true;
          if (theatreNorm && !allTargetTheatresMap.has(theatreNorm)) {
            allTargetTheatresMap.set(theatreNorm, theatreClean);
          }
        }

        if (isTargetTheatre && isTargetFormat) {
          targetTotalCount += 1;
          if (avail) {
            targetAvailableCount += 1;
            targetShowtimes.push(cand.time_text);
          }
        }

        if (isImax2d) {
          imaxTotalCount += 1;
          if (isPalazzo) palazzoTotalCount += 1;
          if (avail) {
            imaxAvailableCount += 1;
            if (theatreNorm) {
              if (!dateImaxMap.has(theatreNorm)) dateImaxMap.set(theatreNorm, theatreClean);
              if (!allImaxTheatresMap.has(theatreNorm)) allImaxTheatresMap.set(theatreNorm, theatreClean);
            }
            if (isPalazzo) {
              palazzoAvailableCount += 1;
              palazzoImaxTimes.push(cand.time_text);
            } else if (theatreNorm && !dateOtherImaxMap.has(theatreNorm)) {
              dateOtherImaxMap.set(theatreNorm, theatreClean);
            }
          }
        }
      }

      const orderedPalazzoTimes = dedupePreserveOrder(palazzoImaxTimes, true);
      const orderedTargetTimes = dedupePreserveOrder(targetShowtimes, true);
      palazzoShowtimesByDate[dateLabel] = orderedPalazzoTimes;
      targetShowtimesByDate[dateLabel] = orderedTargetTimes;

      const sortCaseFold = (arr) => arr.sort((a, b) => a.toLowerCase().localeCompare(b.toLowerCase()));

      dateSummaries.push({
        date_label: dateLabel,
        iso_date: isoDate,
        href,
        total_theatres: dateTheatresMap.size,
        theatres: sortCaseFold(Array.from(dateTheatresMap.values())),
        imax_2d_open: imaxAvailableCount > 0,
        imax_2d_theatres: sortCaseFold(Array.from(dateImaxMap.values())),
        other_imax_theatres: sortCaseFold(Array.from(dateOtherImaxMap.values())),
        palazzo_open: palazzoAnyOpen,
        palazzo_imax_open: orderedPalazzoTimes.length > 0,
        palazzo_showtimes: orderedPalazzoTimes,
        palazzo_all_formats: dedupePreserveOrder(palazzoFormats),
        palazzo_available_count: palazzoAvailableCount,
        palazzo_total_count: palazzoTotalCount,
        target_open: targetAnyOpen,
        target_format_open: orderedTargetTimes.length > 0,
        target_showtimes: orderedTargetTimes,
        target_available_count: targetAvailableCount,
        target_total_count: targetTotalCount,
        imax_available_count: imaxAvailableCount,
        imax_total_count: imaxTotalCount,
        total_sessions: candidates.length,
        imax_2d_sessions: imaxAvailableCount
      });
    }

    const sortCaseFold = (arr) => arr.sort((a, b) => a.toLowerCase().localeCompare(b.toLowerCase()));

    return {
      observed_at_iso: observedAtIso,
      local_date: obsLocalDate,
      local_time_hhmm: obs.localTimeHHMM,
      movie_title: cleanSpace(options.movieTitle || ""),
      movie_url: cleanSpace(options.movieUrl || ""),
      target_format: targetFormat,
      open_dates: dateSummaries.map((d) => d.date_label),
      open_iso_dates: dateSummaries.map((d) => d.iso_date).filter(Boolean),
      total_theatres: allTheatresMap.size,
      theatres: sortCaseFold(Array.from(allTheatresMap.values())),
      imax_2d_open: dateSummaries.some((d) => d.imax_2d_open),
      imax_2d_theatres: sortCaseFold(Array.from(allImaxTheatresMap.values())),
      palazzo_open: dateSummaries.some((d) => d.palazzo_open),
      palazzo_imax_open: dateSummaries.some((d) => d.palazzo_imax_open),
      palazzo_available_count: dateSummaries.reduce((acc, d) => acc + d.palazzo_available_count, 0),
      palazzo_total_count: dateSummaries.reduce((acc, d) => acc + d.palazzo_total_count, 0),
      palazzo_showtimes_by_date: palazzoShowtimesByDate,
      target_open: dateSummaries.some((d) => d.target_open),
      target_format_open: dateSummaries.some((d) => d.target_format_open),
      target_theatres_open: sortCaseFold(Array.from(allTargetTheatresMap.values())),
      target_available_count: dateSummaries.reduce((acc, d) => acc + d.target_available_count, 0),
      target_total_count: dateSummaries.reduce((acc, d) => acc + d.target_total_count, 0),
      target_showtimes_by_date: targetShowtimesByDate,
      imax_available_count: dateSummaries.reduce((acc, d) => acc + d.imax_available_count, 0),
      imax_total_count: dateSummaries.reduce((acc, d) => acc + d.imax_total_count, 0),
      dates: dateSummaries
    };
  }

  function extractDateEntriesFromSnapshot(snapshot, referenceDateStr) {
    if (!snapshot || typeof snapshot !== "object") return [];
    if (Array.isArray(snapshot.dates)) {
      return snapshot.dates
        .filter((item) => item && typeof item === "object")
        .map((item) => {
          const label = cleanSpace(item.date_label || item.text || item.iso_date || "");
          const iso = item.iso_date || extractIsoDate(label, item.href || "", referenceDateStr);
          return {
            date_label: label || iso || "",
            iso_date: iso,
            palazzo_imax_open: Boolean(item.palazzo_imax_open),
            palazzo_showtimes: Array.isArray(item.palazzo_showtimes) ? item.palazzo_showtimes.slice() : [],
            target_format_open: Boolean(
              item.target_format_open !== undefined ? item.target_format_open : item.palazzo_imax_open
            ),
            target_showtimes: Array.isArray(item.target_showtimes)
              ? item.target_showtimes.slice()
              : (Array.isArray(item.palazzo_showtimes) ? item.palazzo_showtimes.slice() : []),
            imax_2d_theatres: Array.isArray(item.imax_2d_theatres) ? item.imax_2d_theatres.slice() : [],
            total_theatres: Number(item.total_theatres || 0)
          };
        });
    }

    const showtimesMap = snapshot.palazzo_showtimes_by_date || {};
    const labels = Array.isArray(snapshot.open_dates) ? snapshot.open_dates : Object.keys(showtimesMap);
    return labels.map((rawLabel) => {
      const label = cleanSpace(rawLabel);
      const iso = extractIsoDate(label, "", referenceDateStr);
      const times = Array.isArray(showtimesMap[label]) ? showtimesMap[label].slice() : [];
      return {
        date_label: label,
        iso_date: iso,
        palazzo_imax_open: times.length > 0,
        palazzo_showtimes: times,
        target_format_open: times.length > 0,
        target_showtimes: times,
        imax_2d_theatres: Array.isArray(snapshot.imax_2d_theatres) ? snapshot.imax_2d_theatres.slice() : [],
        total_theatres: Number(snapshot.total_theatres || 0)
      };
    });
  }

  function diffSnapshots(prevSnapshot, currSnapshot, observedAtIso = new Date().toISOString()) {
    if (!prevSnapshot || !currSnapshot) return [];

    const obs = toIstComponents(observedAtIso) || toIstComponents(new Date());
    const obsLocalDate = obs.localDate;
    const localTimeHHMM = obs.localTimeHHMM;

    const prevObs = prevSnapshot.observed_at_iso ? toIstComponents(prevSnapshot.observed_at_iso) : null;
    const prevRefDate = prevObs ? prevObs.localDate : obsLocalDate;

    const prevEntries = extractDateEntriesFromSnapshot(prevSnapshot, prevRefDate);
    const currEntries = extractDateEntriesFromSnapshot(currSnapshot, obsLocalDate);

    const prevByKey = new Map();
    for (const entry of prevEntries) {
      const key = entry.iso_date || matcher.normalizeText(entry.date_label);
      if (key) prevByKey.set(key, entry);
    }

    const events = [];
    for (const curr of currEntries) {
      const key = curr.iso_date || matcher.normalizeText(curr.date_label);
      if (!key) continue;
      const prev = prevByKey.get(key) || null;
      const leadDays = curr.iso_date ? diffIsoDays(curr.iso_date, obsLocalDate) : null;
      const palazzoTimes = curr.palazzo_showtimes.map(String);
      const targetTimes = curr.target_showtimes.map(String);
      const imaxTheatres = curr.imax_2d_theatres.map(String);
      const totalTheatres = Number(curr.total_theatres || 0);

      if (!prev) {
        events.push({
          event_type: "NEW_DATE",
          date_label: curr.date_label,
          date_iso: curr.iso_date || null,
          observed_at_iso: observedAtIso,
          local_time_hhmm: localTimeHHMM,
          lead_days: leadDays,
          palazzo_showtimes: palazzoTimes,
          target_showtimes: targetTimes,
          imax_theatres: imaxTheatres,
          total_theatres: totalTheatres
        });
        if (curr.palazzo_imax_open) {
          events.push({
            event_type: "PALAZZO_IMAX_OPENED",
            date_label: curr.date_label,
            date_iso: curr.iso_date || null,
            observed_at_iso: observedAtIso,
            local_time_hhmm: localTimeHHMM,
            lead_days: leadDays,
            palazzo_showtimes: palazzoTimes,
            target_showtimes: targetTimes,
            imax_theatres: imaxTheatres,
            total_theatres: totalTheatres
          });
        } else if (curr.target_format_open) {
          events.push({
            event_type: "TARGET_OPENED",
            date_label: curr.date_label,
            date_iso: curr.iso_date || null,
            observed_at_iso: observedAtIso,
            local_time_hhmm: localTimeHHMM,
            lead_days: leadDays,
            palazzo_showtimes: palazzoTimes,
            target_showtimes: targetTimes,
            imax_theatres: imaxTheatres,
            total_theatres: totalTheatres
          });
        }
      } else if (!prev.palazzo_imax_open && curr.palazzo_imax_open) {
        events.push({
          event_type: "PALAZZO_IMAX_OPENED",
          date_label: curr.date_label,
          date_iso: curr.iso_date || null,
          observed_at_iso: observedAtIso,
          local_time_hhmm: localTimeHHMM,
          lead_days: leadDays,
          palazzo_showtimes: palazzoTimes,
          target_showtimes: targetTimes,
          imax_theatres: imaxTheatres,
          total_theatres: totalTheatres
        });
      } else if (!prev.target_format_open && curr.target_format_open) {
        events.push({
          event_type: "TARGET_OPENED",
          date_label: curr.date_label,
          date_iso: curr.iso_date || null,
          observed_at_iso: observedAtIso,
          local_time_hhmm: localTimeHHMM,
          lead_days: leadDays,
          palazzo_showtimes: palazzoTimes,
          target_showtimes: targetTimes,
          imax_theatres: imaxTheatres,
          total_theatres: totalTheatres
        });
      }
    }

    return events;
  }

  function medianNumbers(values) {
    const ordered = values.slice().sort((a, b) => a - b);
    const n = ordered.length;
    if (n === 0) return null;
    const mid = Math.floor(n / 2);
    if (n % 2 === 1) return ordered[mid];
    return (ordered[mid - 1] + ordered[mid]) / 2;
  }

  function seriesVelocity(points) {
    const valid = (points || [])
      .map((p) => ({
        ms: p.ms,
        avail: Math.max(0, Math.trunc(Number(p.avail) || 0)),
        total: Math.max(0, Math.trunc(Number(p.total) || 0))
      }))
      .filter((p) => p.total > 0);

    if (valid.length === 0) {
      return { rate: null, halfMinutes: null, peakFillRatio: 0.0 };
    }

    const first = valid[0];
    const last = valid[valid.length - 1];
    const firstFilled = Math.max(0, first.total - first.avail);
    const lastFilled = Math.max(0, last.total - last.avail);
    let peakFillRatio = 0;
    for (const pt of valid) {
      const ratio = Math.max(0, pt.total - pt.avail) / pt.total;
      if (ratio > peakFillRatio) peakFillRatio = ratio;
    }

    const elapsedHours = (last.ms - first.ms) / 3600000;
    let rate = null;
    if (elapsedHours > 0) {
      const filledDelta = Math.max(0, lastFilled - firstFilled);
      rate = Math.round((filledDelta / elapsedHours) * 100) / 100;
    }

    let halfMinutes = null;
    if (first.avail / first.total > 0.5) {
      for (let i = 1; i < valid.length; i++) {
        const pt = valid[i];
        if (pt.avail / pt.total <= 0.5) {
          halfMinutes = Math.round(Math.max(0, (pt.ms - first.ms) / 60000) * 10) / 10;
          break;
        }
      }
    }

    return {
      rate,
      halfMinutes,
      peakFillRatio: Math.round(peakFillRatio * 10000) / 10000
    };
  }

  function classifyDemandTier({ slotsFilledPerHour, minutesTo50pctFull, peakFillRatio }) {
    if (
      (minutesTo50pctFull !== null && minutesTo50pctFull <= 30.0) ||
      (slotsFilledPerHour !== null && slotsFilledPerHour >= 4.0) ||
      peakFillRatio >= 0.80
    ) {
      return "HIGH_DEMAND";
    }
    if (
      (minutesTo50pctFull !== null && minutesTo50pctFull <= 120.0) ||
      (slotsFilledPerHour !== null && slotsFilledPerHour >= 1.5) ||
      peakFillRatio >= 0.50
    ) {
      return "FAST";
    }
    if (
      (minutesTo50pctFull !== null && minutesTo50pctFull <= 360.0) ||
      (slotsFilledPerHour !== null && slotsFilledPerHour >= 0.25) ||
      peakFillRatio >= 0.20
    ) {
      return "MODERATE";
    }
    return "LOW";
  }

  function analyzeVelocity(snapshots = []) {
    const ordered = [];
    for (const snap of snapshots || []) {
      if (!snap || typeof snap !== "object") continue;
      const obs = toIstComponents(snap.observed_at_iso);
      if (!obs) continue;
      ordered.push({ ms: obs.ms, snap });
    }
    ordered.sort((a, b) => a.ms - b.ms);

    if (ordered.length === 0) {
      return {
        snapshot_count: 0,
        observation_span_minutes: 0.0,
        demand_tier: "LOW",
        palazzo_slots_filled_per_hour: null,
        palazzo_minutes_to_50pct_full: null,
        imax_slots_filled_per_hour: null,
        imax_minutes_to_50pct_full: null,
        slots_filled_per_hour: null,
        minutes_to_50pct_full: null,
        latest_palazzo_available: 0,
        latest_palazzo_total: 0,
        latest_target_available: 0,
        latest_target_total: 0,
        latest_imax_available: 0,
        latest_imax_total: 0,
        peak_fill_ratio: 0.0,
        per_date: [],
        summary: "No snapshots recorded yet; demand tier defaults to LOW."
      };
    }

    const spanMinutes = Math.round(Math.max(0, (ordered[ordered.length - 1].ms - ordered[0].ms) / 60000) * 10) / 10;
    const byDateLabel = new Map();
    const byDateIso = new Map();
    const targetSeries = new Map();
    const palazzoSeries = new Map();
    const imaxSeries = new Map();

    for (const { ms, snap } of ordered) {
      for (const entry of snap.dates || []) {
        if (!entry || typeof entry !== "object") continue;
        const label = cleanSpace(entry.date_label || entry.iso_date || "");
        const iso = entry.iso_date || null;
        const key = String(iso || matcher.normalizeText(label));
        if (!key) continue;
        byDateLabel.set(key, label || String(iso));
        byDateIso.set(key, iso ? String(iso) : null);

        const palAvail = entry.palazzo_available_count !== undefined && entry.palazzo_available_count !== null
          ? Number(entry.palazzo_available_count)
          : (Array.isArray(entry.palazzo_showtimes) ? entry.palazzo_showtimes.length : 0);
        const palTotal = entry.palazzo_total_count !== undefined && entry.palazzo_total_count !== null
          ? Number(entry.palazzo_total_count)
          : palAvail;

        const tgtAvail = entry.target_available_count !== undefined && entry.target_available_count !== null
          ? Number(entry.target_available_count)
          : palAvail;
        const tgtTotal = entry.target_total_count !== undefined && entry.target_total_count !== null
          ? Number(entry.target_total_count)
          : palTotal;

        const imaxAvail = entry.imax_available_count !== undefined && entry.imax_available_count !== null
          ? Number(entry.imax_available_count)
          : Number(entry.imax_2d_sessions || 0);
        const imaxTotal = entry.imax_total_count !== undefined && entry.imax_total_count !== null
          ? Number(entry.imax_total_count)
          : imaxAvail;

        if (!palazzoSeries.has(key)) palazzoSeries.set(key, []);
        if (!targetSeries.has(key)) targetSeries.set(key, []);
        if (!imaxSeries.has(key)) imaxSeries.set(key, []);
        palazzoSeries.get(key).push({ ms, avail: palAvail, total: palTotal });
        targetSeries.get(key).push({ ms, avail: tgtAvail, total: tgtTotal });
        imaxSeries.get(key).push({ ms, avail: imaxAvail, total: imaxTotal });
      }
    }

    const perDate = [];
    const targetRates = [];
    const targetHalfs = [];
    const palRates = [];
    const palHalfs = [];
    const imaxRates = [];
    const imaxHalfs = [];
    const peakRatios = [];

    for (const [key, label] of byDateLabel.entries()) {
      const tPoints = targetSeries.get(key) || [];
      const pPoints = palazzoSeries.get(key) || [];
      const iPoints = imaxSeries.get(key) || [];

      const tVel = seriesVelocity(tPoints);
      const pVel = seriesVelocity(pPoints);
      const iVel = seriesVelocity(iPoints);

      if (tVel.rate !== null) targetRates.push(tVel.rate);
      if (tVel.halfMinutes !== null) targetHalfs.push(tVel.halfMinutes);
      if (pVel.rate !== null) palRates.push(pVel.rate);
      if (pVel.halfMinutes !== null) palHalfs.push(pVel.halfMinutes);
      if (iVel.rate !== null) imaxRates.push(iVel.rate);
      if (iVel.halfMinutes !== null) imaxHalfs.push(iVel.halfMinutes);

      const latestT = tPoints.length ? tPoints[tPoints.length - 1] : { avail: 0, total: 0 };
      const latestP = pPoints.length ? pPoints[pPoints.length - 1] : { avail: 0, total: 0 };
      const latestI = iPoints.length ? iPoints[iPoints.length - 1] : { avail: 0, total: 0 };

      if (latestT.total > 0) peakRatios.push(tVel.peakFillRatio);
      else if (latestP.total > 0) peakRatios.push(pVel.peakFillRatio);
      else if (latestI.total > 0) peakRatios.push(iVel.peakFillRatio);

      perDate.push({
        date_label: label,
        iso_date: byDateIso.get(key) || null,
        palazzo_available_count: latestP.avail,
        palazzo_total_count: latestP.total,
        target_available_count: latestT.avail,
        target_total_count: latestT.total,
        imax_available_count: latestI.avail,
        imax_total_count: latestI.total,
        palazzo_slots_filled_per_hour: pVel.rate,
        palazzo_minutes_to_50pct_full: pVel.halfMinutes,
        imax_slots_filled_per_hour: iVel.rate,
        imax_minutes_to_50pct_full: iVel.halfMinutes
      });
    }

    const targetRate = targetRates.length ? Math.max(...targetRates) : null;
    const targetHalf = targetHalfs.length ? Math.min(...targetHalfs) : null;
    const palazzoRate = palRates.length ? Math.max(...palRates) : null;
    const palazzoHalf = palHalfs.length ? Math.min(...palHalfs) : null;
    const imaxRate = imaxRates.length ? Math.max(...imaxRates) : null;
    const imaxHalf = imaxHalfs.length ? Math.min(...imaxHalfs) : null;

    const primaryRate = targetRate !== null ? targetRate : (palazzoRate !== null ? palazzoRate : imaxRate);
    const primaryHalf = targetHalf !== null ? targetHalf : (palazzoHalf !== null ? palazzoHalf : imaxHalf);
    const peakFillRatio = peakRatios.length ? Math.max(...peakRatios) : 0.0;

    const demandTier = classifyDemandTier({
      slotsFilledPerHour: primaryRate,
      minutesTo50pctFull: primaryHalf,
      peakFillRatio
    });

    const latestSnap = ordered[ordered.length - 1].snap;
    const latestDates = Array.isArray(latestSnap.dates) ? latestSnap.dates : [];
    const sumDates = (fn) => latestDates.reduce((acc, d) => acc + fn(d), 0);

    const latestPalAvail = sumDates((d) =>
      d.palazzo_available_count !== undefined && d.palazzo_available_count !== null
        ? Number(d.palazzo_available_count)
        : (Array.isArray(d.palazzo_showtimes) ? d.palazzo_showtimes.length : 0)
    );
    const latestPalTotal = sumDates((d) =>
      d.palazzo_total_count !== undefined && d.palazzo_total_count !== null
        ? Number(d.palazzo_total_count)
        : (Array.isArray(d.palazzo_showtimes) ? d.palazzo_showtimes.length : 0)
    );
    const latestTgtAvail = sumDates((d) =>
      d.target_available_count !== undefined && d.target_available_count !== null
        ? Number(d.target_available_count)
        : (d.palazzo_available_count !== undefined && d.palazzo_available_count !== null
          ? Number(d.palazzo_available_count)
          : (Array.isArray(d.palazzo_showtimes) ? d.palazzo_showtimes.length : 0))
    );
    const latestTgtTotal = sumDates((d) =>
      d.target_total_count !== undefined && d.target_total_count !== null
        ? Number(d.target_total_count)
        : (d.palazzo_total_count !== undefined && d.palazzo_total_count !== null
          ? Number(d.palazzo_total_count)
          : (Array.isArray(d.palazzo_showtimes) ? d.palazzo_showtimes.length : 0))
    );
    const latestImaxAvail = sumDates((d) =>
      d.imax_available_count !== undefined && d.imax_available_count !== null
        ? Number(d.imax_available_count)
        : Number(d.imax_2d_sessions || 0)
    );
    const latestImaxTotal = sumDates((d) =>
      d.imax_total_count !== undefined && d.imax_total_count !== null
        ? Number(d.imax_total_count)
        : Number(d.imax_2d_sessions || 0)
    );

    const rateNote = primaryRate !== null ? `${primaryRate.toFixed(2)} slots/hr` : "n/a (need >=2 polls)";
    const halfNote = primaryHalf !== null ? `${primaryHalf.toFixed(1)} min to 50% full` : "not yet >=50% filled after drop";
    const summary =
      `Demand tier: ${demandTier} | Target open ${latestTgtAvail}/${latestTgtTotal}, ` +
      `IMAX open ${latestImaxAvail}/${latestImaxTotal} | fill rate: ${rateNote} | ${halfNote}.`;

    return {
      snapshot_count: ordered.length,
      observation_span_minutes: spanMinutes,
      demand_tier: demandTier,
      palazzo_slots_filled_per_hour: palazzoRate,
      palazzo_minutes_to_50pct_full: palazzoHalf,
      imax_slots_filled_per_hour: imaxRate,
      imax_minutes_to_50pct_full: imaxHalf,
      slots_filled_per_hour: primaryRate,
      minutes_to_50pct_full: primaryHalf,
      latest_palazzo_available: latestPalAvail,
      latest_palazzo_total: latestPalTotal,
      latest_target_available: latestTgtAvail,
      latest_target_total: latestTgtTotal,
      latest_imax_available: latestImaxAvail,
      latest_imax_total: latestImaxTotal,
      peak_fill_ratio: peakFillRatio,
      per_date: perDate,
      summary
    };
  }

  function predictDropWindow(events = [], targetDateOrConfig = DEFAULT_TARGET_DATE) {
    const targetIso = resolveTargetIsoDate(targetDateOrConfig);
    const list = Array.isArray(events) ? events.filter(Boolean) : [];
    const targetEvents = list.filter(
      (ev) => ev.event_type === "PALAZZO_IMAX_OPENED" || ev.event_type === "TARGET_OPENED"
    );
    const newDateEvents = list.filter((ev) => ev.event_type === "NEW_DATE");

    let selected = [];
    let sourceType = null;
    if (targetEvents.length > 0) {
      selected = targetEvents;
      sourceType = targetEvents[0].event_type;
    } else if (newDateEvents.length > 0) {
      selected = newDateEvents;
      sourceType = "NEW_DATE";
    } else {
      return {
        has_prediction: false,
        status: "collecting_baseline",
        target_date: targetIso,
        source_event_type: null,
        sample_count: 0,
        drop_batch_count: 0,
        palazzo_event_count: 0,
        new_date_event_count: 0,
        earliest_time_hhmm: null,
        latest_time_hhmm: null,
        median_time_hhmm: null,
        time_window_start_hhmm: null,
        time_window_end_hhmm: null,
        median_window_start_hhmm: null,
        median_window_end_hhmm: null,
        min_lead_days: null,
        max_lead_days: null,
        median_lead_days: null,
        predicted_open_start_date: null,
        predicted_open_end_date: null,
        predicted_open_median_date: null,
        message: "Collecting baseline — no new drop observed yet"
      };
    }

    const dropMinutesByBatch = new Map();
    const fallbackMinutes = [];
    const leadDaysList = [];

    for (const ev of selected) {
      let hhmm = ev.local_time_hhmm || "";
      const obs = ev.observed_at_iso ? toIstComponents(ev.observed_at_iso) : null;
      if (!hhmm && obs) hhmm = obs.localTimeHHMM;

      const mins = parseHHMMToMinutes(hhmm);
      if (mins !== null) {
        if (ev.observed_at_iso) {
          dropMinutesByBatch.set(`${ev.observed_at_iso}::${hhmm}`, mins);
        } else {
          fallbackMinutes.push(mins);
        }
      }

      let lead = ev.lead_days !== undefined && ev.lead_days !== null ? Number(ev.lead_days) : null;
      if (lead === null && obs) {
        const evIso = ev.date_iso || extractIsoDate(ev.date_label, "", obs.localDate);
        if (evIso) lead = diffIsoDays(evIso, obs.localDate);
      }
      if (lead !== null && Number.isFinite(lead)) {
        leadDaysList.push(Math.trunc(lead));
      }
    }

    const timeSamples = Array.from(dropMinutesByBatch.values()).concat(fallbackMinutes);

    let earliestHHMM = null;
    let latestHHMM = null;
    let medianHHMM = null;
    let winStartHHMM = null;
    let winEndHHMM = null;
    let medStartHHMM = null;
    let medEndHHMM = null;

    if (timeSamples.length > 0) {
      const earliestMin = Math.min(...timeSamples);
      const latestMin = Math.max(...timeSamples);
      const medianMin = Math.round(medianNumbers(timeSamples));
      earliestHHMM = formatMinutesHHMM(earliestMin);
      latestHHMM = formatMinutesHHMM(latestMin);
      medianHHMM = formatMinutesHHMM(medianMin);
      winStartHHMM = formatMinutesHHMM(earliestMin - 30);
      winEndHHMM = formatMinutesHHMM(latestMin + 30);
      medStartHHMM = formatMinutesHHMM(medianMin - 30);
      medEndHHMM = formatMinutesHHMM(medianMin + 30);
    }

    let minLead = null;
    let maxLead = null;
    let medianLead = null;
    let predStartDate = null;
    let predEndDate = null;
    let predMedDate = null;

    if (leadDaysList.length > 0) {
      minLead = Math.min(...leadDaysList);
      maxLead = Math.max(...leadDaysList);
      medianLead = medianNumbers(leadDaysList);
      predStartDate = addDaysToIsoDate(targetIso, -maxLead);
      predEndDate = addDaysToIsoDate(targetIso, -minLead);
      predMedDate = addDaysToIsoDate(targetIso, -Math.round(medianLead));
    }

    const sourceNote = sourceType === "NEW_DATE"
      ? `${selected.length} NEW_DATE drop(s) (fallback — awaiting target theatre drop)`
      : `${selected.length} ${sourceType} drop(s)`;

    let datePhrase = "date window pending lead-day data";
    if (predStartDate && predEndDate) {
      datePhrase = predStartDate === predEndDate
        ? `on ${predStartDate} (lead ${minLead}d)`
        : `between ${predStartDate} and ${predEndDate} (lead ${minLead}-${maxLead}d)`;
    }

    const timePhrase = winStartHHMM && winEndHHMM
      ? `around ${winStartHHMM}-${winEndHHMM} IST (median ${medianHHMM} IST)`
      : "time window pending";

    return {
      has_prediction: true,
      status: "predicted",
      target_date: targetIso,
      source_event_type: sourceType,
      sample_count: selected.length,
      drop_batch_count: timeSamples.length,
      palazzo_event_count: targetEvents.length,
      new_date_event_count: newDateEvents.length,
      earliest_time_hhmm: earliestHHMM,
      latest_time_hhmm: latestHHMM,
      median_time_hhmm: medianHHMM,
      time_window_start_hhmm: winStartHHMM,
      time_window_end_hhmm: winEndHHMM,
      median_window_start_hhmm: medStartHHMM,
      median_window_end_hhmm: medEndHHMM,
      min_lead_days: minLead,
      max_lead_days: maxLead,
      median_lead_days: medianLead,
      predicted_open_start_date: predStartDate,
      predicted_open_end_date: predEndDate,
      predicted_open_median_date: predMedDate,
      message: `Based on ${sourceNote}: expected ${targetIso} opening ${datePhrase}, ${timePhrase}.`
    };
  }

  function recommendSettings(prediction, velocityStats) {
    const pred = prediction || {};
    const vel = velocityStats || {};
    let tier = String(vel.demand_tier || "LOW").toUpperCase();
    if (!["LOW", "MODERATE", "FAST", "HIGH_DEMAND"].includes(tier)) {
      tier = "LOW";
    }

    const cadenceByTier = {
      HIGH_DEMAND: { normalMin: 45, normalMax: 60, burstMin: 15, burstMax: 25, timeWindowMinutes: 30, autoRebook: true },
      FAST: { normalMin: 60, normalMax: 90, burstMin: 20, burstMax: 35, timeWindowMinutes: 20, autoRebook: true },
      MODERATE: { normalMin: 90, normalMax: 150, burstMin: 30, burstMax: 45, timeWindowMinutes: 15, autoRebook: true },
      LOW: { normalMin: 120, normalMax: 240, burstMin: 45, burstMax: 60, timeWindowMinutes: 15, autoRebook: true }
    };
    const cfg = cadenceByTier[tier];

    let burstStart = null;
    let burstEnd = null;
    if (pred.has_prediction) {
      const earliestMin = parseHHMMToMinutes(pred.earliest_time_hhmm);
      const latestMin = parseHHMMToMinutes(pred.latest_time_hhmm);
      if (earliestMin !== null && latestMin !== null) {
        burstStart = formatMinutesHHMM(earliestMin - 15);
        burstEnd = formatMinutesHHMM(latestMin + 15);
      }
    }

    const hasDropWindow = Boolean(burstStart && burstEnd);
    const dropWindowLabel = hasDropWindow ? `${burstStart}-${burstEnd} IST` : "Pending drop prediction";

    const rationaleByTier = {
      HIGH_DEMAND:
        "Rapid sell-out velocity detected: widen timeWindowMinutes to 30m, keep autoRebookOnExpire=true, and tighten jitter to 15-25s inside [predicted_drop - 15m .. +15m].",
      FAST:
        "Fast booking velocity: use 20-35s jitter inside the predicted drop window, 60-90s outside, 20m showtime flexibility, and autoRebookOnExpire=true.",
      MODERATE:
        "Moderate fill speed: stay stealthy at 90-150s normally, step up to 30-45s in the predicted drop window, keep +/-15m showtime window and autoRebookOnExpire=true.",
      LOW:
        "Low/baseline fill velocity: use gentle 120-240s normal jitter (45-60s during predicted drop window), +/-15m showtime window, and autoRebookOnExpire=true."
    };

    const appliedJitterMin = hasDropWindow ? cfg.burstMin : cfg.normalMin;
    const appliedJitterMax = hasDropWindow ? cfg.burstMax : cfg.normalMax;

    return {
      demand_tier: tier,
      has_drop_window: hasDropWindow,
      burst_window_start_hhmm: burstStart,
      burst_window_end_hhmm: burstEnd,
      predicted_drop_date_start: pred.predicted_open_start_date || null,
      predicted_drop_date_end: pred.predicted_open_end_date || null,
      normal_hours: {
        jitterMin: cfg.normalMin,
        jitterMax: cfg.normalMax,
        jitterMinSeconds: cfg.normalMin,
        jitterMaxSeconds: cfg.normalMax
      },
      drop_window: {
        window_ist: dropWindowLabel,
        jitterMin: cfg.burstMin,
        jitterMax: cfg.burstMax,
        jitterMinSeconds: cfg.burstMin,
        jitterMaxSeconds: cfg.burstMax
      },
      jitterMinSeconds: appliedJitterMin,
      jitterMaxSeconds: appliedJitterMax,
      timeWindowMinutes: cfg.timeWindowMinutes,
      autoRebookOnExpire: cfg.autoRebook,
      firefox_extension: {
        jitterMinSeconds: appliedJitterMin,
        jitterMaxSeconds: appliedJitterMax,
        normalJitterMinSeconds: cfg.normalMin,
        normalJitterMaxSeconds: cfg.normalMax,
        burstJitterMinSeconds: cfg.burstMin,
        burstJitterMaxSeconds: cfg.burstMax,
        timeWindowMinutes: cfg.timeWindowMinutes,
        autoRebookOnExpire: cfg.autoRebook
      },
      rationale: rationaleByTier[tier]
    };
  }

  return {
    DEFAULT_TARGET_DATE,
    toIstComponents,
    extractIsoDate,
    resolveTargetIsoDate,
    summarizeSnapshot,
    summarizePageSnapshot: summarizeSnapshot,
    diffSnapshots,
    analyzeVelocity,
    analyzeBookingVelocity: analyzeVelocity,
    predictDropWindow,
    predictReleaseWindow: predictDropWindow,
    recommendSettings,
    recommendBotSettings: recommendSettings
  };
}));

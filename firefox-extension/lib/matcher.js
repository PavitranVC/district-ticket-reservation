(function (root, factory) {
  if (typeof module === "object" && module.exports) {
    module.exports = factory(require("./theatres.js"));
  } else {
    root.DistrictMatcher = factory(root.DistrictTheatres);
  }
}(typeof globalThis !== "undefined" ? globalThis : this, function (theatresMod) {
  "use strict";

  const PRESET_THEATRES = (theatresMod && theatresMod.PRESET_THEATRES) || [];

  const SOLD_OUT_MARKERS = [
    "sold out",
    "housefull",
    "house full",
    "unavailable",
    "not available",
    "booking closed",
    "closed",
    "disabled"
  ];

  const KNOWN_OTHER_FORMATS = [
    "imax 3d",
    "4dx",
    "screenx",
    "mx4d",
    "ms infinity",
    "infinity vision",
    "p xl",
    "pxl",
    "ice"
  ];

  const MONTHS = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"];

  function normalizeText(text) {
    return String(text || "")
      .toLowerCase()
      .replace(/[^a-z0-9]+/g, " ")
      .trim();
  }

  function hasNormalizedPhrase(normText, candTokens, phrase) {
    if (!normText || !phrase) return false;
    const phraseTokens = phrase.split(" ");
    if (phraseTokens.length === 1) {
      return candTokens.includes(phraseTokens[0]);
    }
    for (let i = 0; i <= candTokens.length - phraseTokens.length; i++) {
      let matched = true;
      for (let j = 0; j < phraseTokens.length; j++) {
        if (candTokens[i + j] !== phraseTokens[j]) {
          matched = false;
          break;
        }
      }
      if (matched) return true;
    }
    return false;
  }

  function parseCommaList(input) {
    if (Array.isArray(input)) {
      return input.map((x) => String(x || "").trim()).filter(Boolean);
    }
    return String(input || "")
      .split(/[,\n]+/)
      .map((s) => s.trim())
      .filter(Boolean);
  }

  function matchMovieTitle(candidateTitle, movieNames, excludeKeywords) {
    const normCand = normalizeText(candidateTitle);
    if (!normCand) return false;

    const candTokens = normCand.split(" ");
    const excludes = parseCommaList(excludeKeywords || []);
    for (const bad of excludes) {
      const normBad = normalizeText(bad);
      if (normBad && (normCand.includes(normBad) || hasNormalizedPhrase(normCand, candTokens, normBad))) {
        return false;
      }
    }

    const aliases = parseCommaList(movieNames);
    for (const alias of aliases) {
      const normAlias = normalizeText(alias);
      if (!normAlias) continue;
      if (normCand === normAlias || hasNormalizedPhrase(normCand, candTokens, normAlias)) {
        return true;
      }
    }
    return false;
  }

  function matchPresetTheatre(normTheatreName, preset) {
    if (!normTheatreName || !preset) return false;
    for (const ex of preset.exclude || []) {
      const normEx = normalizeText(ex);
      if (normEx && normTheatreName.includes(normEx)) {
        return false;
      }
    }
    for (const req of preset.requiredAll || []) {
      const normReq = normalizeText(req);
      if (normReq && !normTheatreName.includes(normReq)) {
        return false;
      }
    }
    const anyList = (preset.requiredAny || []).map(normalizeText).filter(Boolean);
    if (anyList.length > 0) {
      const hasAny = anyList.some((tok) => normTheatreName.includes(tok));
      if (!hasAny) return false;
    }
    return true;
  }

  function matchCustomTheatreKeyword(normTheatreName, keyword) {
    const normKw = normalizeText(keyword);
    if (!normKw) return false;
    if (normTheatreName.includes(normKw)) return true;
    const kwTokens = normKw.split(" ");
    const candTokens = normTheatreName.split(" ");
    return kwTokens.every((t) => candTokens.includes(t));
  }

  function matchTheatre(theatreName, opts) {
    const norm = normalizeText(theatreName);
    if (!norm) return false;

    const selectedIds = Array.isArray(opts && opts.selectedTheatreIds) ? opts.selectedTheatreIds : [];
    const customKeywords = parseCommaList((opts && opts.customTheatreKeywords) || "");
    const theatrePresets = (opts && opts.presets) || PRESET_THEATRES;

    for (const id of selectedIds) {
      const preset = theatrePresets.find((p) => p.id === id);
      if (preset && matchPresetTheatre(norm, preset)) {
        return true;
      }
    }

    for (const kw of customKeywords) {
      if (matchCustomTheatreKeyword(norm, kw)) {
        return true;
      }
    }

    return false;
  }

  function matchFormat(formatText, requiredFormat) {
    const normReq = normalizeText(requiredFormat);
    if (!normReq || normReq === "any" || normReq === "all") {
      return true;
    }

    const normCand = normalizeText(formatText);
    const candTokens = normCand ? normCand.split(" ") : [];

    if (normReq === "imax 2d") {
      if (!normCand) return false;
      const hasImax = candTokens.includes("imax");
      const has2d = candTokens.includes("2d");
      const has3d = candTokens.includes("3d");
      if (!hasImax || !has2d || has3d) return false;
      for (const other of ["4dx", "mx4d", "screenx", "ice"]) {
        if (hasNormalizedPhrase(normCand, candTokens, other)) return false;
      }
      return true;
    }

    const reqTokens = normReq.split(" ");
    if (reqTokens.length === 1) {
      const tok = reqTokens[0];
      if (tok === "2d" || tok === "3d") {
        if (
          KNOWN_OTHER_FORMATS.some((other) => hasNormalizedPhrase(normCand, candTokens, other)) ||
          candTokens.includes("imax")
        ) {
          return false;
        }
        // District often omits "2D" on standard 2D showtime buttons (e.g. "1:05 PM" or "1:05 PM DOLBY ATMOS")
        if (tok === "2d" && !candTokens.includes("3d")) {
          return true;
        }
      }
      if (!normCand) return false;
      return candTokens.includes(tok);
    }

    if (!normCand) return false;

    if (reqTokens.includes("2d") && candTokens.includes("3d")) return false;
    if (reqTokens.includes("3d") && candTokens.includes("2d")) return false;
    return reqTokens.every((tok) => candTokens.includes(tok));
  }

  function matchDateLabel(dateText, targetDate, monthHint) {
    const cleaned = String(dateText || "").trim();
    const targetClean = String(targetDate || "").trim();
    if (!cleaned || !targetClean) return false;

    // Ignore clock time strings like "1:27 PM"
    if (/\b\d{1,2}[:.]\d{2}\s*[ap]m\b/i.test(cleaned)) {
      return false;
    }

    // Check ISO date on targetDate FIRST (e.g. "2026-12-27"); else extract first 1-2 digit day token
    let effectiveMonthHint = monthHint ? String(monthHint).trim() : "";
    let targetDayInt = null;

    const targetIsoMatch = targetClean.match(/\b(\d{4})-(\d{2})-(\d{2})\b/);
    if (targetIsoMatch) {
      const targetIsoMonthIdx = parseInt(targetIsoMatch[2], 10) - 1;
      targetDayInt = parseInt(targetIsoMatch[3], 10);
      if (!effectiveMonthHint && targetIsoMonthIdx >= 0 && targetIsoMonthIdx < 12) {
        effectiveMonthHint = MONTHS[targetIsoMonthIdx];
      }
    } else {
      const firstDayMatch = targetClean.match(/\b(\d{1,2})\b/);
      if (!firstDayMatch) {
        return normalizeText(targetClean) === normalizeText(cleaned);
      }
      targetDayInt = parseInt(firstDayMatch[1], 10);
    }

    // Check explicit month hint from targetDate if user wrote "27 Dec"
    if (!effectiveMonthHint) {
      const normTarget = normalizeText(targetClean);
      const targetTokens = normTarget.split(" ");
      for (const m of MONTHS) {
        if (targetTokens.some((tok) => tok.startsWith(m))) {
          effectiveMonthHint = m;
          break;
        }
      }
    }
    const hintNorm = effectiveMonthHint ? normalizeText(effectiveMonthHint).slice(0, 3) : "";

    const isoMatch = cleaned.match(/\b\d{4}-(\d{2})-(\d{2})\b/);
    if (isoMatch) {
      const isoMonthIdx = parseInt(isoMatch[1], 10) - 1;
      const isoDay = parseInt(isoMatch[2], 10);
      if (isoDay !== targetDayInt) return false;
      if (hintNorm && isoMonthIdx >= 0 && isoMonthIdx < 12) {
        return MONTHS[isoMonthIdx] === hintNorm;
      }
      return true;
    }

    const scrubbed = cleaned.replace(/\d{1,2}[:.]\d{2}/g, " ");
    const dayMatches = scrubbed.match(/\b\d{1,2}\b/g) || [];
    const dayNumbers = dayMatches.map((d) => parseInt(d, 10));
    if (!dayNumbers.includes(targetDayInt)) {
      return false;
    }

    if (hintNorm) {
      const norm = normalizeText(cleaned);
      const tokens = norm.split(" ");
      const foundMonths = MONTHS.filter((m) => tokens.includes(m) || tokens.some((tok) => tok.startsWith(m)));
      if (foundMonths.length > 0 && !foundMonths.includes(hintNorm)) {
        return false;
      }
    }

    return true;
  }

  function parseTimeToMinutes(timeText) {
    const s = String(timeText || "").trim();
    if (!s) return null;

    const m12 = s.match(/\b(\d{1,2})[:.](\d{2})\s*([AaPp][Mm])\b/);
    if (m12) {
      let hour = parseInt(m12[1], 10);
      const minute = parseInt(m12[2], 10);
      const meridiem = m12[3].toLowerCase();
      if (hour < 1 || hour > 12 || minute < 0 || minute > 59) return null;
      if (meridiem === "am") {
        hour = hour === 12 ? 0 : hour;
      } else {
        hour = hour === 12 ? 12 : hour + 12;
      }
      return hour * 60 + minute;
    }

    const m24 = s.match(/\b([01]?\d|2[0-3])[:.](\d{2})\b/);
    if (m24) {
      const hour = parseInt(m24[1], 10);
      const minute = parseInt(m24[2], 10);
      if (hour < 0 || hour > 23 || minute < 0 || minute > 59) return null;
      return hour * 60 + minute;
    }

    return null;
  }

  function isShowtimeAvailable(candidate) {
    if (!candidate || candidate.is_available === false) return false;
    const combined = normalizeText(`${candidate.status_text || ""} ${candidate.time_text || ""}`);
    for (const marker of SOLD_OUT_MARKERS) {
      if (combined.includes(marker)) return false;
    }
    return true;
  }

  function matchAndRankShowtimes(candidates, config) {
    const preferredMins = parseTimeToMinutes(config.preferredTime);
    if (preferredMins === null) {
      throw new Error(`Invalid preferredTime: ${config.preferredTime}`);
    }

    const rawWindow = Number(config.timeWindowMinutes);
    const windowMins = Number.isFinite(rawWindow) ? Math.max(0, rawWindow) : 15;
    const minAllowed = preferredMins - windowMins;
    const maxAllowed = preferredMins + windowMins;

    const matches = [];
    for (const cand of candidates || []) {
      if (!matchTheatre(cand.theatre_name, config)) continue;
      if (!matchFormat(cand.format_text, config.showFormat)) continue;
      if (!isShowtimeAvailable(cand)) continue;

      const candMins = parseTimeToMinutes(cand.time_text);
      if (candMins === null) continue;
      if (candMins < minAllowed || candMins > maxAllowed) continue;

      const delta = Math.abs(candMins - preferredMins);
      matches.push({
        candidate: cand,
        minutesFromMidnight: candMins,
        deltaMinutes: delta,
        exactTimeMatch: delta === 0
      });
    }

    matches.sort((a, b) => {
      if (a.exactTimeMatch !== b.exactTimeMatch) return a.exactTimeMatch ? -1 : 1;
      if (a.deltaMinutes !== b.deltaMinutes) return a.deltaMinutes - b.deltaMinutes;
      if (a.minutesFromMidnight !== b.minutesFromMidnight) return a.minutesFromMidnight - b.minutesFromMidnight;
      return (a.candidate.dom_index ?? 0) - (b.candidate.dom_index ?? 0);
    });

    return matches;
  }

  return {
    normalizeText,
    parseCommaList,
    matchMovieTitle,
    matchTheatre,
    matchFormat,
    matchDateLabel,
    parseTimeToMinutes,
    isShowtimeAvailable,
    matchAndRankShowtimes
  };
}));

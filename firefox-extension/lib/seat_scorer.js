(function (root, factory) {
  if (typeof module === "object" && module.exports) {
    module.exports = factory();
  } else {
    root.DistrictSeatScorer = factory();
  }
}(typeof globalThis !== "undefined" ? globalThis : this, function () {
  "use strict";

  const DEFAULT_SEAT_CONFIG = {
    excludedTiers: ["Box", "VIP", "Recliner"],
    preferredRows: [],
    middleRowMinRatio: 0.40,
    middleRowMaxRatio: 0.70,
    idealRowRatio: 0.55,
    centerColMinRatio: 0.30,
    centerColMaxRatio: 0.70,
    adjacentRowMinRatio: 0.25,
    adjacentRowMaxRatio: 0.85,
    nonWingMinRatio: 0.25,
    nonWingMaxRatio: 0.75,
    outerWallExcludeRatio: 0.15,
    allowExtremeWallFallback: false
  };

  function normalizePreferredRows(rawRows) {
    if (!rawRows) return [];
    const rawItems = Array.isArray(rawRows) ? rawRows : [rawRows];
    const seen = new Set();
    const out = [];
    for (const item of rawItems) {
      const parts = String(item ?? "").split(/[\s,;]+/);
      for (const part of parts) {
        const cleaned = part.trim().toUpperCase();
        if (cleaned && !seen.has(cleaned)) {
          seen.add(cleaned);
          out.push(cleaned);
        }
      }
    }
    return out;
  }

  function extractRowLabel(seat) {
    const direct = String((seat && seat.row_label) || "").trim().toUpperCase();
    if (direct) return direct;
    const rawLabel = String((seat && seat.label) || "").trim();
    const m = /^([A-Za-z]{1,3})[-:]?\d{1,3}$/.exec(rawLabel);
    return m ? m[1].toUpperCase() : "";
  }

  function escapeRegex(str) {
    return str.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  }

  const excludedPatternCache = new Map();
  const MAX_EXCLUDED_PATTERN_CACHE = 32;

  function buildExcludedPattern(excludedTiers) {
    const tokens = [];
    for (const raw of excludedTiers || []) {
      const cleaned = String(raw || "").trim().toLowerCase();
      if (!cleaned) continue;
      if (cleaned === "recliner") {
        tokens.push("recliners?");
      } else {
        tokens.push(escapeRegex(cleaned));
      }
    }
    if (tokens.length === 0) return null;
    return new RegExp(`\\b(?:${tokens.join("|")})\\b`, "i");
  }

  function getExcludedPattern(excludedTiers) {
    if (!excludedTiers || excludedTiers.length === 0) return null;
    let key = "";
    for (let i = 0; i < excludedTiers.length; i++) {
      if (i > 0) key += "\0";
      key += String(excludedTiers[i] || "").trim().toLowerCase();
    }
    if (excludedPatternCache.has(key)) {
      const cached = excludedPatternCache.get(key);
      excludedPatternCache.delete(key);
      excludedPatternCache.set(key, cached);
      return cached;
    }
    const pattern = buildExcludedPattern(excludedTiers);
    excludedPatternCache.set(key, pattern);
    if (excludedPatternCache.size > MAX_EXCLUDED_PATTERN_CACHE) {
      const oldest = excludedPatternCache.keys().next().value;
      excludedPatternCache.delete(oldest);
    }
    return pattern;
  }

  function isExcludedSeat(seat, excludedTiers, precompiledPattern) {
    const pattern = precompiledPattern !== undefined ? precompiledPattern : getExcludedPattern(excludedTiers);
    if (!pattern) return false;
    let text = seat.tier_label || "";
    if (seat.row_label) text = text ? `${text} ${seat.row_label}` : seat.row_label;
    if (seat.label) text = text ? `${text} ${seat.label}` : seat.label;
    if (seat.semantic_attrs) text = text ? `${text} ${seat.semantic_attrs}` : seat.semantic_attrs;
    return Boolean(text) && pattern.test(text);
  }

  function seatCenterX(seat) {
    return seat.x + (seat.width || 0) / 2.0;
  }

  function seatCenterY(seat) {
    return seat.y + (seat.height || 0) / 2.0;
  }

  function inferScreenPosition(seats, screen, precomputedMinCy, precomputedMaxCy) {
    if (!seats || seats.length === 0 || !screen) return "top";
    if (screen.position === "top" || screen.position === "bottom") {
      let minCy;
      let maxCy;
      if (precomputedMinCy !== undefined && precomputedMaxCy !== undefined) {
        minCy = precomputedMinCy;
        maxCy = precomputedMaxCy;
      } else {
        minCy = Infinity;
        maxCy = -Infinity;
        for (let i = 0; i < seats.length; i++) {
          const cy = seatCenterY(seats[i]);
          if (cy < minCy) minCy = cy;
          if (cy > maxCy) maxCy = cy;
        }
      }
      const midCy = (minCy + maxCy) / 2.0;
      const screenCy = screen.y + (screen.height || 0) / 2.0;
      if (screenCy > midCy) return "bottom";
      if (screenCy < midCy) return "top";
      return screen.position;
    }
    return "top";
  }

  function median(values, fallback) {
    if (!values || values.length === 0) return fallback;
    const sorted = values.slice().sort((a, b) => a - b);
    const mid = Math.floor(sorted.length / 2);
    return sorted.length % 2 !== 0 ? sorted[mid] : (sorted[mid - 1] + sorted[mid]) / 2.0;
  }

  function clusterRows(seats, medianHeight) {
    const labeledBuckets = new Map();
    const unlabeled = [];

    for (const seat of seats) {
      const rl = String(seat.row_label || "").trim().toUpperCase();
      if (rl) {
        if (!labeledBuckets.has(rl)) labeledBuckets.set(rl, []);
        labeledBuckets.get(rl).push(seat);
      } else {
        unlabeled.push(seat);
      }
    }

    const rows = [];
    const yTolerance = Math.max(8, medianHeight * 0.65);

    // Split labeled bucket only if two physically disconnected rows share a label
    for (const bucket of labeledBuckets.values()) {
      bucket.sort((a, b) => seatCenterY(a) - seatCenterY(b) || seatCenterX(a) - seatCenterX(b));
      let cur = [bucket[0]];
      for (let i = 1; i < bucket.length; i++) {
        if (Math.abs(seatCenterY(bucket[i]) - seatCenterY(cur[cur.length - 1])) <= medianHeight * 1.3) {
          cur.push(bucket[i]);
        } else {
          rows.push(cur);
          cur = [bucket[i]];
        }
      }
      rows.push(cur);
    }

    if (unlabeled.length > 0) {
      unlabeled.sort((a, b) => seatCenterY(a) - seatCenterY(b) || seatCenterX(a) - seatCenterX(b));
      let cur = [unlabeled[0]];
      for (let i = 1; i < unlabeled.length; i++) {
        if (Math.abs(seatCenterY(unlabeled[i]) - seatCenterY(cur[0])) <= yTolerance) {
          cur.push(unlabeled[i]);
        } else {
          rows.push(cur);
          cur = [unlabeled[i]];
        }
      }
      rows.push(cur);
    }

    for (const row of rows) {
      row.sort((a, b) => seatCenterX(a) - seatCenterX(b));
    }

    return rows;
  }

  function estimateMaxAdjacentGap(rows, medianWidth) {
    const steps = [];
    for (const row of rows) {
      for (let i = 1; i < row.length; i++) {
        const dx = seatCenterX(row[i]) - seatCenterX(row[i - 1]);
        if (dx > 4 && dx < medianWidth * 2.2) {
          steps.push(dx);
        }
      }
    }
    const baseStep = median(steps, Math.max(24, medianWidth * 1.2));
    return Math.max(baseStep * 1.45, medianWidth * 1.6);
  }

  function selectBestSeatGroup(seats, seatCountInput, userConfig, screen) {
    const parsedCount = parseInt(seatCountInput || 1, 10);
    const seatCount = Math.max(1, Math.min(6, Number.isFinite(parsedCount) ? parsedCount : 1));
    const cfg = Object.assign({}, DEFAULT_SEAT_CONFIG, userConfig || {});
    const totalSeats = (seats || []).length;

    if (totalSeats === 0) {
      return {
        winner: null,
        rankedCandidates: [],
        totalSeatsSeen: 0,
        availableSeatsSeen: 0,
        excludedTierCount: 0,
        excludedWallCount: 0,
        screenPosition: "top",
        seatCount
      };
    }

    const excludedPattern = getExcludedPattern(cfg.excludedTiers);
    const excludedSeatSet = new Set();

    let allMinCx = Infinity;
    let allMaxCx = -Infinity;
    let allMinCy = Infinity;
    let allMaxCy = -Infinity;
    const allWidths = [];
    const allHeights = [];

    let neMinCx = Infinity;
    let neMaxCx = -Infinity;
    let neMinCy = Infinity;
    let neMaxCy = -Infinity;
    const neWidths = [];
    const neHeights = [];
    let nonExcludedCount = 0;

    let availableSeatsSeen = 0;
    let excludedTierCount = 0;

    for (let i = 0; i < totalSeats; i++) {
      const s = seats[i];
      const cx = seatCenterX(s);
      const cy = seatCenterY(s);
      const w = s.width || 30;
      const h = s.height || 30;

      if (cx < allMinCx) allMinCx = cx;
      if (cx > allMaxCx) allMaxCx = cx;
      if (cy < allMinCy) allMinCy = cy;
      if (cy > allMaxCy) allMaxCy = cy;
      if (w > 0) allWidths.push(w);
      if (h > 0) allHeights.push(h);

      const isExcl = isExcludedSeat(s, cfg.excludedTiers, excludedPattern);
      if (isExcl) {
        excludedSeatSet.add(s);
      } else {
        nonExcludedCount++;
        if (cx < neMinCx) neMinCx = cx;
        if (cx > neMaxCx) neMaxCx = cx;
        if (cy < neMinCy) neMinCy = cy;
        if (cy > neMaxCy) neMaxCy = cy;
        if (w > 0) neWidths.push(w);
        if (h > 0) neHeights.push(h);
      }

      if (s.is_available) {
        availableSeatsSeen++;
        if (isExcl) excludedTierCount++;
      }
    }

    const screenPos = inferScreenPosition(seats, screen, allMinCy, allMaxCy);
    const minCx = nonExcludedCount > 0 ? neMinCx : allMinCx;
    const maxCx = nonExcludedCount > 0 ? neMaxCx : allMaxCx;
    const minCy = nonExcludedCount > 0 ? neMinCy : allMinCy;
    const maxCy = nonExcludedCount > 0 ? neMaxCy : allMaxCy;
    const spanX = maxCx - minCx;
    const spanY = maxCy - minCy;

    const medianWidth = median(nonExcludedCount > 0 ? neWidths : allWidths, 30);
    const medianHeight = median(nonExcludedCount > 0 ? neHeights : allHeights, 30);

    const rows = clusterRows(seats, medianHeight);
    const maxAdjacentGap = estimateMaxAdjacentGap(rows, medianWidth);
    const minAdjacentGap = Math.max(4, medianWidth * 0.4);
    const maxRowDy = Math.max(12, medianHeight * 0.75);

    const wallMin = cfg.outerWallExcludeRatio;
    const wallMax = 1.0 - cfg.outerWallExcludeRatio;

    let excludedWallCount = 0;
    const ranked = [];
    const preferredRows = normalizePreferredRows(cfg.preferredRows);
    const preferredIndexMap = new Map();
    preferredRows.forEach((rowLabel, idx) => preferredIndexMap.set(rowLabel, idx));
    const hasPreferredRows = preferredIndexMap.size > 0;

    for (let r = 0; r < rows.length; r++) {
      const row = rows[r];
      const m = row.length;
      if (m < seatCount) continue;

      const cxs = new Float64Array(m);
      const cys = new Float64Array(m);
      const valid = new Uint8Array(m);
      const colRatios = new Float64Array(m);
      const rowRatios = new Float64Array(m);
      const runLen = new Int32Array(m);
      const flatRunLen = new Int32Array(m);
      const rowLabels = hasPreferredRows ? new Array(m) : null;
      const sameRowRunLen = hasPreferredRows ? new Int32Array(m) : null;

      for (let j = 0; j < m; j++) {
        const s = row[j];
        const cx = seatCenterX(s);
        const cy = seatCenterY(s);
        cxs[j] = cx;
        cys[j] = cy;

        const isValid = Boolean(s.is_available) && !excludedSeatSet.has(s);
        valid[j] = isValid ? 1 : 0;

        let cr = spanX < 1.0 ? 0.5 : (cx - minCx) / spanX;
        if (cr < 0.0) cr = 0.0;
        else if (cr > 1.0) cr = 1.0;
        colRatios[j] = cr;

        let rr;
        if (spanY < 1.0) {
          rr = 0.5;
        } else if (screenPos === "bottom") {
          rr = (maxCy - cy) / spanY;
        } else {
          rr = (cy - minCy) / spanY;
        }
        if (rr < 0.0) rr = 0.0;
        else if (rr > 1.0) rr = 1.0;
        rowRatios[j] = rr;
        flatRunLen[j] = (j > 0 && rowRatios[j - 1] === rr) ? flatRunLen[j - 1] + 1 : 1;

        if (!isValid) {
          runLen[j] = 0;
        } else if (j > 0 && valid[j - 1]) {
          const dx = cx - cxs[j - 1];
          const dy = Math.abs(cy - cys[j - 1]);
          runLen[j] = (dx >= minAdjacentGap && dx <= maxAdjacentGap && dy <= maxRowDy)
            ? runLen[j - 1] + 1
            : 1;
        } else {
          runLen[j] = 1;
        }

        if (hasPreferredRows) {
          const rl = extractRowLabel(s);
          rowLabels[j] = rl;
          if (!rl) {
            sameRowRunLen[j] = 0;
          } else if (j > 0 && rowLabels[j - 1] === rl) {
            sameRowRunLen[j] = sameRowRunLen[j - 1] + 1;
          } else {
            sameRowRunLen[j] = 1;
          }
        }
      }

      let rowRatioSum = 0.0;
      for (let j = 0; j < seatCount - 1; j++) {
        rowRatioSum += rowRatios[j];
      }

      for (let i = 0; i <= m - seatCount; i++) {
        const end = i + seatCount - 1;
        rowRatioSum += rowRatios[end];
        if (i > 0) rowRatioSum -= rowRatios[i - 1];
        if (runLen[end] < seatCount) continue;

        const minBlockCol = colRatios[i];
        const maxBlockCol = colRatios[end];
        const groupColRatio = (minBlockCol + maxBlockCol) / 2.0;
        const groupRowRatio = (seatCount === 1 || flatRunLen[end] >= seatCount)
          ? rowRatios[end]
          : rowRatioSum / seatCount;

        const inOuterWall = minBlockCol < wallMin || maxBlockCol > wallMax;
        if (inOuterWall && !cfg.allowExtremeWallFallback) {
          excludedWallCount++;
          continue;
        }

        const colDist = Math.abs(groupColRatio - 0.5);
        const rowDist = Math.abs(groupRowRatio - cfg.idealRowRatio);

        const wingBleed =
          seatCount > 1
            ? Math.max(0, cfg.nonWingMinRatio - minBlockCol) + Math.max(0, maxBlockCol - cfg.nonWingMaxRatio)
            : 0;

        const inMiddleRows = groupRowRatio >= cfg.middleRowMinRatio && groupRowRatio <= cfg.middleRowMaxRatio;
        const inCenterCols = groupColRatio >= cfg.centerColMinRatio && groupColRatio <= cfg.centerColMaxRatio;
        const inAdjacentRows = groupRowRatio >= cfg.adjacentRowMinRatio && groupRowRatio <= cfg.adjacentRowMaxRatio;
        const inNonWingCols = groupColRatio >= cfg.nonWingMinRatio && groupColRatio <= cfg.nonWingMaxRatio;

        let preferredIndex;
        if (hasPreferredRows && rowLabels[end] && sameRowRunLen[end] >= seatCount) {
          preferredIndex = preferredIndexMap.get(rowLabels[end]);
        }

        let priorityTier;
        let zoneName;
        let penalty;

        if (preferredIndex !== undefined && inNonWingCols) {
          priorityTier = 0;
          zoneName = "preferred_row_center";
          penalty = preferredIndex * 2.0 + colDist * 1.4 + wingBleed * 0.35;
        } else if (inMiddleRows && inCenterCols) {
          priorityTier = 1;
          zoneName = "middle_center";
          penalty = colDist * 1.4 + rowDist * 1.0 + wingBleed * 0.35;
        } else if (inAdjacentRows && inNonWingCols) {
          priorityTier = 2;
          zoneName = "adjacent_center";
          let bandGap = 0.0;
          if (groupRowRatio < cfg.middleRowMinRatio) {
            bandGap = cfg.middleRowMinRatio - groupRowRatio + 0.02;
          } else if (groupRowRatio > cfg.middleRowMaxRatio) {
            bandGap = groupRowRatio - cfg.middleRowMaxRatio;
          }
          penalty = colDist * 1.6 + bandGap * 1.1 + rowDist * 0.4 + wingBleed * 0.35;
        } else if (inNonWingCols) {
          priorityTier = 3;
          zoneName = "fallback_front_or_rear_center";
          penalty = colDist * 2.5 + rowDist * 0.6 + wingBleed * 0.35;
        } else if (!inOuterWall) {
          priorityTier = 4;
          zoneName = "fallback_inner_wing";
          penalty = colDist * 2.5 + rowDist * 0.6 + wingBleed * 0.35;
        } else {
          priorityTier = 5;
          zoneName = "extreme_outer_wall";
          penalty = colDist * 3.0 + rowDist * 0.6;
        }

        const block = row.slice(i, end + 1);
        const labels = block.map((s) => s.label);
        const score = Number(((6 - priorityTier) * 100.0 - penalty * 20.0).toFixed(4));
        ranked.push({
          seats: block,
          seat: block[0],
          labels,
          labelSummary: labels.join(", "),
          tierLabel: block[0].tier_label || "STANDARD",
          priorityTier,
          zoneName,
          rowRatio: Number(groupRowRatio.toFixed(4)),
          colRatio: Number(groupColRatio.toFixed(4)),
          score
        });
      }
    }

    ranked.sort((a, b) => {
      if (a.priorityTier !== b.priorityTier) return a.priorityTier - b.priorityTier;
      if (a.score !== b.score) return b.score - a.score;
      const da = Math.abs(a.colRatio - 0.5);
      const db = Math.abs(b.colRatio - 0.5);
      if (da !== db) return da - db;
      const ra = Math.abs(a.rowRatio - cfg.idealRowRatio);
      const rb = Math.abs(b.rowRatio - cfg.idealRowRatio);
      if (ra !== rb) return ra - rb;
      return String(a.seat.dom_id).localeCompare(String(b.seat.dom_id));
    });

    return {
      winner: ranked[0] || null,
      rankedCandidates: ranked,
      totalSeatsSeen: totalSeats,
      availableSeatsSeen,
      excludedTierCount,
      excludedWallCount,
      screenPosition: screenPos,
      seatCount
    };
  }

  return {
    DEFAULT_SEAT_CONFIG,
    normalizePreferredRows,
    isExcludedSeat,
    inferScreenPosition,
    selectBestSeatGroup
  };
}));

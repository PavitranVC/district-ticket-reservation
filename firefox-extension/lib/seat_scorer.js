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

  function isExcludedSeat(seat, excludedTiers) {
    const pattern = buildExcludedPattern(excludedTiers);
    if (!pattern) return false;
    const textFields = [seat.tier_label, seat.row_label, seat.label, seat.semantic_attrs]
      .filter(Boolean)
      .join(" ");
    return pattern.test(textFields);
  }

  function seatCenterX(seat) {
    return seat.x + (seat.width || 0) / 2.0;
  }

  function seatCenterY(seat) {
    return seat.y + (seat.height || 0) / 2.0;
  }

  function inferScreenPosition(seats, screen) {
    if (!seats || seats.length === 0 || !screen) return "top";
    if (screen.position === "top" || screen.position === "bottom") {
      const minCy = Math.min(...seats.map(seatCenterY));
      const maxCy = Math.max(...seats.map(seatCenterY));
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

    const screenPos = inferScreenPosition(seats, screen);
    const nonExcludedAll = seats.filter((s) => !isExcludedSeat(s, cfg.excludedTiers));
    const geometryPool = nonExcludedAll.length > 0 ? nonExcludedAll : seats;

    const minCx = Math.min(...geometryPool.map(seatCenterX));
    const maxCx = Math.max(...geometryPool.map(seatCenterX));
    const minCy = Math.min(...geometryPool.map(seatCenterY));
    const maxCy = Math.max(...geometryPool.map(seatCenterY));
    const spanX = maxCx - minCx;
    const spanY = maxCy - minCy;

    const medianWidth = median(geometryPool.map((s) => s.width || 30).filter((w) => w > 0), 30);
    const medianHeight = median(geometryPool.map((s) => s.height || 30).filter((h) => h > 0), 30);

    const availableSeats = seats.filter((s) => Boolean(s.is_available));
    let excludedTierCount = 0;
    for (const s of availableSeats) {
      if (isExcludedSeat(s, cfg.excludedTiers)) excludedTierCount++;
    }

    const rows = clusterRows(seats, medianHeight);
    const maxAdjacentGap = estimateMaxAdjacentGap(rows, medianWidth);
    const minAdjacentGap = Math.max(4, medianWidth * 0.4);
    const maxRowDy = Math.max(12, medianHeight * 0.75);

    const wallMin = cfg.outerWallExcludeRatio;
    const wallMax = 1.0 - cfg.outerWallExcludeRatio;

    const computeRatios = (seat) => {
      const cx = seatCenterX(seat);
      const cy = seatCenterY(seat);
      let colRatio = spanX < 1.0 ? 0.5 : (cx - minCx) / spanX;
      colRatio = Math.max(0.0, Math.min(1.0, colRatio));

      let rowRatio;
      if (spanY < 1.0) {
        rowRatio = 0.5;
      } else if (screenPos === "bottom") {
        rowRatio = (maxCy - cy) / spanY;
      } else {
        rowRatio = (cy - minCy) / spanY;
      }
      rowRatio = Math.max(0.0, Math.min(1.0, rowRatio));
      return { rowRatio, colRatio };
    };

    let excludedWallCount = 0;
    const ranked = [];
    const preferredRows = normalizePreferredRows(cfg.preferredRows);
    const preferredIndexMap = new Map();
    preferredRows.forEach((rowLabel, idx) => preferredIndexMap.set(rowLabel, idx));

    for (const row of rows) {
      if (row.length < seatCount) continue;
      for (let i = 0; i <= row.length - seatCount; i++) {
        const block = row.slice(i, i + seatCount);

        let validBlock = true;
        for (let k = 0; k < block.length; k++) {
          const s = block[k];
          if (!s.is_available || isExcludedSeat(s, cfg.excludedTiers)) {
            validBlock = false;
            break;
          }
          if (k > 0) {
            const prev = block[k - 1];
            const dx = seatCenterX(s) - seatCenterX(prev);
            const dy = Math.abs(seatCenterY(s) - seatCenterY(prev));
            if (dx < minAdjacentGap || dx > maxAdjacentGap || dy > maxRowDy) {
              validBlock = false;
              break;
            }
          }
        }
        if (!validBlock) continue;

        const ratios = block.map(computeRatios);
        const colRatios = ratios.map((r) => r.colRatio);
        const rowRatios = ratios.map((r) => r.rowRatio);
        const minBlockCol = Math.min(...colRatios);
        const maxBlockCol = Math.max(...colRatios);
        const groupColRatio = (minBlockCol + maxBlockCol) / 2.0;
        const groupRowRatio = rowRatios.reduce((acc, v) => acc + v, 0) / rowRatios.length;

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
        if (preferredIndexMap.size > 0) {
          const blockRow = extractRowLabel(block[0]);
          if (blockRow && block.every((s) => extractRowLabel(s) === blockRow)) {
            preferredIndex = preferredIndexMap.get(blockRow);
          }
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

        const score = Number(((6 - priorityTier) * 100.0 - penalty * 20.0).toFixed(4));
        ranked.push({
          seats: block,
          seat: block[0],
          labels: block.map((s) => s.label),
          labelSummary: block.map((s) => s.label).join(", "),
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
      availableSeatsSeen: availableSeats.length,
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

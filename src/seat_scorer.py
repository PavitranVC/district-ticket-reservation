"""Single-pass geometric anti-parallelogram seat scoring and DOM extraction script."""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
import math
import re

from src.config import SeatSelectionConfig, normalize_preferred_rows


_ROW_PREFIX_RE = re.compile(r"^([A-Za-z]{1,3})[-:]?\d{1,3}$")


@dataclass(frozen=True, slots=True)
class RawSeat:
    """Raw seat geometry and metadata collected in a single ``page.evaluate`` DOM pass."""

    dom_id: str
    label: str
    x: float
    y: float
    width: float
    height: float
    is_available: bool
    row_label: str = ""
    tier_label: str = ""
    semantic_attrs: str = ""

    @property
    def center_x(self) -> float:
        return self.x + (self.width / 2.0)

    @property
    def center_y(self) -> float:
        return self.y + (self.height / 2.0)


@dataclass(frozen=True, slots=True)
class ScreenBounds:
    """Detected cinema SCREEN banner geometry and orientation."""

    x: float
    y: float
    width: float
    height: float
    position: str = "top"  # "top" or "bottom"

    @property
    def center_x(self) -> float:
        return self.x + (self.width / 2.0)

    @property
    def center_y(self) -> float:
        return self.y + (self.height / 2.0)


@dataclass(frozen=True, slots=True)
class ScoredSeat:
    """Candidate seat enriched with normalized hall ratios, priority tier, and final score."""

    seat: RawSeat
    priority_tier: int  # 0 = preferred row center, 1 = middle-center, 2 = adjacent non-wing, 3 = front/rear center, 4 = inner-wing fallback
    zone_name: str
    row_ratio: float
    col_ratio: float
    score: float


@dataclass(frozen=True, slots=True)
class SeatSelectionResult:
    """Complete result from evaluating a seat map."""

    winner: ScoredSeat | None
    ranked_candidates: list[ScoredSeat]
    total_seats_seen: int
    available_seats_seen: int
    excluded_tier_count: int
    excluded_wall_count: int
    screen_position: str


@lru_cache(maxsize=32)
def _compile_excluded_pattern(tiers_key: tuple[str, ...]) -> re.Pattern[str] | None:
    if not tiers_key:
        return None
    tokens = [r"recliners?" if cleaned == "recliner" else re.escape(cleaned) for cleaned in tiers_key]
    return re.compile(r"\b(?:" + "|".join(tokens) + r")\b", re.IGNORECASE)


def _build_excluded_pattern(excluded_tiers: list[str]) -> re.Pattern[str] | None:
    tiers_key = tuple(raw.strip().lower() for raw in excluded_tiers if raw and raw.strip())
    return _compile_excluded_pattern(tiers_key)


def _matches_excluded_pattern(seat: RawSeat, pattern: re.Pattern[str] | None) -> bool:
    if pattern is None:
        return False
    # Inspect human-facing tier/row/seat labels and semantic attributes,
    # deliberately avoiding arbitrary CSS layout classes like 'flexbox' or 'seat-box'.
    text_fields = " ".join(
        part for part in (seat.tier_label, seat.row_label, seat.label, seat.semantic_attrs) if part
    )
    return bool(pattern.search(text_fields))


def is_excluded_seat(seat: RawSeat, excluded_tiers: list[str]) -> bool:
    """Return True if seat belongs to an excluded tier such as Box, VIP, or Recliner."""
    return _matches_excluded_pattern(seat, _build_excluded_pattern(excluded_tiers))


def _extract_row_label(seat: RawSeat) -> str:
    direct = (seat.row_label or "").strip().upper()
    if direct:
        return direct
    match = _ROW_PREFIX_RE.match((seat.label or "").strip())
    return match.group(1).upper() if match else ""


def infer_screen_position(seats: list[RawSeat], screen: ScreenBounds | None) -> str:
    """Determine whether the auditorium SCREEN is at the 'top' or 'bottom' of the seat map."""
    if not seats or screen is None:
        return "top"
    if screen.position in {"top", "bottom"}:
        min_cy = min(s.center_y for s in seats)
        max_cy = max(s.center_y for s in seats)
        mid_cy = (min_cy + max_cy) / 2.0
        if screen.center_y > mid_cy:
            return "bottom"
        if screen.center_y < mid_cy:
            return "top"
        return screen.position
    return "top"


def select_best_seat(
    seats: list[RawSeat],
    cfg: SeatSelectionConfig,
    screen: ScreenBounds | None = None,
) -> SeatSelectionResult:
    """Score all available seats and pick the best anti-parallelogram single seat.

    Priorities:
        0. Preferred rows (``cfg.preferred_rows`` order) within the center/non-wing columns.
        1. Middle rows (~40%-70% back from screen) & dead-center columns.
        2. Adjacent rows/columns near the middle-center zone (never left/right wings).
        3. Last-resort fallback: bottom/front (or rear) rows, still excluding
           extreme outer wall columns (~outer 15% on each side).
    """
    total_seats = len(seats)
    if total_seats == 0:
        return SeatSelectionResult(
            winner=None,
            ranked_candidates=[],
            total_seats_seen=0,
            available_seats_seen=0,
            excluded_tier_count=0,
            excluded_wall_count=0,
            screen_position="top",
        )

    preferred_rows = normalize_preferred_rows(cfg.preferred_rows)
    preferred_index_map = {row: idx for idx, row in enumerate(preferred_rows)}
    excluded_pattern = _build_excluded_pattern(cfg.excluded_tiers)

    ne_min_x = ne_min_y = math.inf
    ne_max_x = ne_max_y = -math.inf
    all_min_x = all_min_y = math.inf
    all_max_x = all_max_y = -math.inf
    has_non_excluded = False
    available_seats_seen = 0
    excluded_tier_count = 0
    candidates_to_score: list[RawSeat] = []

    for seat in seats:
        cx = seat.center_x
        cy = seat.center_y
        if cx < all_min_x:
            all_min_x = cx
        if cx > all_max_x:
            all_max_x = cx
        if cy < all_min_y:
            all_min_y = cy
        if cy > all_max_y:
            all_max_y = cy

        is_ex = _matches_excluded_pattern(seat, excluded_pattern)
        if not is_ex:
            has_non_excluded = True
            if cx < ne_min_x:
                ne_min_x = cx
            if cx > ne_max_x:
                ne_max_x = cx
            if cy < ne_min_y:
                ne_min_y = cy
            if cy > ne_max_y:
                ne_max_y = cy

        if seat.is_available:
            available_seats_seen += 1
            if is_ex:
                excluded_tier_count += 1
            else:
                candidates_to_score.append(seat)

    screen_pos = "top"
    if screen is not None and screen.position in {"top", "bottom"}:
        mid_cy = (all_min_y + all_max_y) / 2.0
        if screen.center_y > mid_cy:
            screen_pos = "bottom"
        elif screen.center_y < mid_cy:
            screen_pos = "top"
        else:
            screen_pos = screen.position

    if has_non_excluded:
        min_cx, max_cx, min_cy, max_cy = ne_min_x, ne_max_x, ne_min_y, ne_max_y
    else:
        min_cx, max_cx, min_cy, max_cy = all_min_x, all_max_x, all_min_y, all_max_y

    span_x = max_cx - min_cx
    span_y = max_cy - min_cy

    excluded_wall_count = 0
    ranked: list[ScoredSeat] = []

    wall_min = cfg.outer_wall_exclude_ratio
    wall_max = 1.0 - cfg.outer_wall_exclude_ratio

    for seat in candidates_to_score:

        col_ratio = 0.5 if span_x < 1.0 else (seat.center_x - min_cx) / span_x
        col_ratio = max(0.0, min(1.0, col_ratio))

        if span_y < 1.0:
            row_ratio = 0.5
        elif screen_pos == "bottom":
            row_ratio = (max_cy - seat.center_y) / span_y
        else:
            row_ratio = (seat.center_y - min_cy) / span_y
        row_ratio = max(0.0, min(1.0, row_ratio))

        in_outer_wall = col_ratio < wall_min or col_ratio > wall_max
        if in_outer_wall and not cfg.allow_extreme_wall_fallback:
            excluded_wall_count += 1
            continue

        col_dist = abs(col_ratio - 0.5)
        row_dist = abs(row_ratio - cfg.ideal_row_ratio)

        in_middle_rows = cfg.middle_row_min_ratio <= row_ratio <= cfg.middle_row_max_ratio
        in_center_cols = cfg.center_col_min_ratio <= col_ratio <= cfg.center_col_max_ratio
        in_adjacent_rows = cfg.adjacent_row_min_ratio <= row_ratio <= cfg.adjacent_row_max_ratio
        in_non_wing_cols = cfg.non_wing_min_ratio <= col_ratio <= cfg.non_wing_max_ratio

        preferred_idx = preferred_index_map.get(_extract_row_label(seat)) if preferred_index_map else None

        if preferred_idx is not None and in_non_wing_cols:
            priority_tier = 0
            zone_name = "preferred_row_center"
            penalty = (preferred_idx * 2.0) + (col_dist * 1.4)
        elif in_middle_rows and in_center_cols:
            priority_tier = 1
            zone_name = "middle_center"
            penalty = (col_dist * 1.4) + (row_dist * 1.0)
        elif in_adjacent_rows and in_non_wing_cols:
            priority_tier = 2
            zone_name = "adjacent_center"
            if row_ratio < cfg.middle_row_min_ratio:
                band_gap = (cfg.middle_row_min_ratio - row_ratio) + 0.02
            elif row_ratio > cfg.middle_row_max_ratio:
                band_gap = row_ratio - cfg.middle_row_max_ratio
            else:
                band_gap = 0.0
            penalty = (col_dist * 1.6) + (band_gap * 1.1) + (row_dist * 0.4)
        elif in_non_wing_cols:
            priority_tier = 3
            zone_name = "fallback_front_or_rear_center"
            # Slightly prefer closer to center first, then less extreme row depth
            penalty = (col_dist * 2.5) + (row_dist * 0.6)
        elif not in_outer_wall:
            priority_tier = 4
            zone_name = "fallback_inner_wing"
            penalty = (col_dist * 2.5) + (row_dist * 0.6)
        else:
            priority_tier = 5
            zone_name = "extreme_outer_wall"
            penalty = (col_dist * 3.0) + (row_dist * 0.6)

        score = round(((6 - priority_tier) * 100.0) - (penalty * 20.0), 4)
        ranked.append(
            ScoredSeat(
                seat=seat,
                priority_tier=priority_tier,
                zone_name=zone_name,
                row_ratio=round(row_ratio, 4),
                col_ratio=round(col_ratio, 4),
                score=score,
            )
        )

    ranked.sort(
        key=lambda item: (
            item.priority_tier,
            -item.score,
            abs(item.col_ratio - 0.5),
            abs(item.row_ratio - cfg.ideal_row_ratio),
            item.seat.dom_id,
        )
    )

    winner = ranked[0] if ranked else None
    return SeatSelectionResult(
        winner=winner,
        ranked_candidates=ranked,
        total_seats_seen=total_seats,
        available_seats_seen=available_seats_seen,
        excluded_tier_count=excluded_tier_count,
        excluded_wall_count=excluded_wall_count,
        screen_position=screen_pos,
    )


_JOIN_TEXT_JS = r"""
  const joinText = (el, maxLen = 0) => {
    if (!el) return '';
    if (el.nodeType === 3) {
      const s = String(el.nodeValue || '').replace(/\s+/g, ' ').trim();
      return (maxLen > 0 && s.length > maxLen) ? '' : s;
    }
    const fc = el.firstChild;
    if (fc && fc === el.lastChild && fc.nodeType === 3) {
      const s = String(fc.nodeValue || '').replace(/\s+/g, ' ').trim();
      return (maxLen > 0 && s.length > maxLen) ? '' : s;
    }
    const parts = [];
    let total = 0;
    let exceeded = false;
    const walk = (node) => {
      if (exceeded || !node) return;
      const nt = node.nodeType;
      if (nt === 3) {
        const v = String(node.nodeValue || '').replace(/\s+/g, ' ').trim();
        if (v) {
          total += (parts.length > 0 ? 1 : 0) + v.length;
          if (maxLen > 0 && total > maxLen) {
            exceeded = true;
            return;
          }
          parts.push(v);
        }
        return;
      }
      if (nt === 1) {
        const tag = String(node.tagName || '').toUpperCase();
        if (tag === 'SCRIPT' || tag === 'STYLE' || tag === 'NOSCRIPT') return;
        for (let c = node.firstChild; c; c = c.nextSibling) walk(c);
      }
    };
    walk(el);
    return exceeded ? '' : parts.join(' ').replace(/(\d)\s*:\s*(?=\d)/g, '$1:');
  };
"""

# Executed inside a single fast page.evaluate() pass on District seat-map DOMs.
SINGLE_PASS_SEAT_EXTRACT_JS = (
    r"""
() => {
  /*__JOIN_TEXT_JS__*/
  const scrollX = window.scrollX || 0;
  const scrollY = window.scrollY || 0;
  const geomCache = new Map();

  const readGeom = (el) => {
    if (!el) return null;
    if (geomCache.has(el)) return geomCache.get(el);
    const style = window.getComputedStyle(el);
    if (!style || style.display === 'none' || style.visibility === 'hidden' || parseFloat(style.opacity || '1') === 0) {
      geomCache.set(el, null);
      return null;
    }
    const r = el.getBoundingClientRect();
    const entry = { style, r, visible: r.width > 4 && r.height > 4 };
    geomCache.set(el, entry);
    return entry;
  };

  const isVisible = (el) => {
    const g = readGeom(el);
    return Boolean(g && g.visible);
  };

  // PASS 1: Pure DOM / style / geometry reads (zero attribute writes before reads finish).
  // 1. Detect SCREEN indicator geometry (top vs bottom — District PVR Palazzo places "SCREEN THIS WAY" at bottom)
  let screen = null;
  const screenKeywords = /screen\s*(this\s*way|here)?/i;
  const allEyesRegex = /all\s*eyes\s*this\s*way/i;
  const screenCandidates = [];
  for (const el of document.querySelectorAll('div, span, p, text, svg, header, footer')) {
    const txt = joinText(el, 45);
    if (!txt) continue;
    if (!screenKeywords.test(txt) && !allEyesRegex.test(txt)) continue;
    const g = readGeom(el);
    if (!g || !g.visible) continue;
    screenCandidates.push({ r: g.r, area: g.r.width * g.r.height });
  }
  if (screenCandidates.length > 0) {
    screenCandidates.sort((a, b) => a.area - b.area);
    const sr = screenCandidates[0].r;
    screen = {
      x: sr.left + scrollX,
      y: sr.top + scrollY,
      width: sr.width,
      height: sr.height,
      position: 'top',
    };
  }

  // 2. Collect tier/category headers vertically (e.g., "ELITE : ₹508.34", "RECLINER : ₹850")
  const tierHeaderRegex = /\b(recliners?|vip|box|royal|prime|classic|executive|club|normal|gold|silver|platinum|elite|imax|lounge|balcony)\b/i;
  const statusWordRegex = /^(available|selected|booked|sold|occupied)$/i;
  const tierHeaders = [];
  const seenHeaderTexts = new Set();
  const mapRoot = document.querySelector('[class*="seatLayoutContainer" i], [class*="seatLayoutWrap" i]') || document.body;

  const tierHeaderEls = new Set();
  const rawTierHeaders = [];
  mapRoot.querySelectorAll('h1, h2, h3, h4, h5, p, span, div').forEach(el => {
    if (el.children.length > 3) return;
    const txt = joinText(el, 75);
    if (!txt) return;
    if (!tierHeaderRegex.test(txt) || statusWordRegex.test(txt)) return;
    if (el.closest('[class*="seatDiv" i], [class*="legend" i], [class*="headerWrap" i]')) return;
    if (el.querySelector('li, [class*="seatDiv" i]')) return;
    const g = readGeom(el);
    if (!g || !g.visible) return;
    tierHeaderEls.add(el);
    rawTierHeaders.push({ el, y: g.r.top + scrollY, text: txt });
  });
  for (const h of rawTierHeaders) {
    let cur = h.el.parentElement;
    let hasHeaderAncestor = false;
    while (cur && cur !== mapRoot) {
      if (tierHeaderEls.has(cur)) {
        hasHeaderAncestor = true;
        break;
      }
      cur = cur.parentElement;
    }
    if (hasHeaderAncestor) continue;
    const key = `${Math.round(h.y)}:${h.text}`;
    if (!seenHeaderTexts.has(key)) {
      seenHeaderTexts.add(key);
      tierHeaders.push({ y: h.y, text: h.text });
    }
  }
  tierHeaders.sort((a, b) => a.y - b.y);

  // 3. Locate actual seat elements on District (primary: aria-label="... seat, ...", seatDiv spans, span.available)
  const rawNodesSet = new Set();
  const primarySelectors = [
    '[class*="seatDiv" i] > span',
    '[class*="seatDiv" i] > button',
    '[class*="seatCell" i]',
    'span.available[role="button"]',
    'span[id="available-seat"]',
    '[aria-label*="seat" i]',
    '[data-testid*="seat" i]',
    '[data-seat-id]',
    'button[aria-label*="row" i]',
    'svg rect[data-seat]',
    'svg g[data-seat]',
  ];

  primarySelectors.forEach(sel => {
    try {
      mapRoot.querySelectorAll(sel).forEach(el => rawNodesSet.add(el));
    } catch (_) {}
  });

  // Fallback discovery only if primary selectors found nothing
  if (rawNodesSet.size < 10) {
    mapRoot.querySelectorAll('button, [role="button"], span[data-seat], div[data-seat]').forEach(el => {
      const g = readGeom(el);
      if (!g || !g.visible) return;
      if (g.r.width >= 10 && g.r.width <= 60 && g.r.height >= 10 && g.r.height <= 60) {
        rawNodesSet.add(el);
      }
    });
  }

  const skipClassRegex = /\bblank\b|__blank\b|noPointerEvent|tooltipWrap|unavailableIcon|legend/i;
  const allNodes = Array.from(rawNodesSet).filter(el => {
    const cls = typeof el.className === 'string' ? el.className : (el.getAttribute('class') || '');
    // Skip aisle blank spaces, legend swatches, tooltips, wrapper divs, and icons
    if (skipClassRegex.test(cls)) return false;
    if (el.closest('[class*="Legend" i]')) return false;
    const g = readGeom(el);
    if (!g || !g.visible) return false;
    if (g.r.width < 10 || g.r.height < 10 || g.r.width > 80 || g.r.height > 80) return false;
    return true;
  });

  // Keep outermost semantic seat node (e.g., span.available contains <label>, so keep span, not child)
  const nodeSet = new Set(allNodes);
  const seatNodes = allNodes.filter(el => {
    let cur = el.parentElement;
    while (cur && cur !== mapRoot) {
      if (nodeSet.has(cur)) return false;
      cur = cur.parentElement;
    }
    return true;
  });

  const unavailableRegex = /\b(unavailable|booked|sold|occupied|disabled|disable|blocked|locked|reserved)\b/i;
  const availableRegex = /\b(available|open|vacant|free)\b/i;
  const seats = [];
  const pendingTags = [];
  let idx = 0;

  for (const el of seatNodes) {
    const g = readGeom(el);
    const r = g.r;
    const style = g.style;
    const absX = r.left + scrollX;
    const absY = r.top + scrollY;

    const ariaLabel = el.getAttribute('aria-label') || '';
    const titleAttr = el.getAttribute('title') || '';
    const dataSeat = el.getAttribute('data-seat') || el.getAttribute('data-seat-id') || el.getAttribute('data-id') || '';
    const dataRow = el.getAttribute('data-row') || el.closest('[data-row]')?.getAttribute('data-row') || '';
    const tierHost = el.closest('[data-tier],[data-category]');
    const dataTier = el.getAttribute('data-tier') || el.getAttribute('data-category') || tierHost?.getAttribute('data-tier') || tierHost?.getAttribute('data-category') || '';

    const labelChild = el.querySelector('label');
    const textLabel = joinText(labelChild || el);
    const classStr = typeof el.className === 'string' ? el.className : (el.getAttribute('class') || '');
    const disabledAttr = el.hasAttribute('disabled') || el.getAttribute('aria-disabled') === 'true' || el.getAttribute('data-disabled') === 'true';
    const dataStatus = (el.getAttribute('data-status') || el.getAttribute('data-state') || '').toLowerCase();

    // IMPORTANT: Check "unavailable" BEFORE "available" (since "unavailable" contains substring "available")
    let isAvailable = false;
    if (disabledAttr) {
      isAvailable = false;
    } else if (
      unavailableRegex.test(ariaLabel) ||
      unavailableRegex.test(dataStatus) ||
      /disable|unavailable|booked|occupied|sold|blocked|reserved/i.test(classStr)
    ) {
      isAvailable = false;
    } else if (style.pointerEvents === 'none') {
      isAvailable = false;
    } else if (
      availableRegex.test(ariaLabel) ||
      availableRegex.test(dataStatus) ||
      /\bavailable\b/i.test(classStr) ||
      el.id === 'available-seat'
    ) {
      isAvailable = true;
    } else if (style.cursor === 'pointer' && (el.getAttribute('role') === 'button' || el.tagName.toLowerCase() === 'button')) {
      isAvailable = true;
    }

    // Parse District aria-label e.g. "available seat, class ELITE, row N, column 1, price 508.34"
    let rowLabel = dataRow;
    if (!rowLabel) {
      const ariaRowMatch = ariaLabel.match(/\brow\s+([A-Z]{1,3})\b/i);
      if (ariaRowMatch) {
        rowLabel = ariaRowMatch[1].toUpperCase();
      }
    }
    if (!rowLabel) {
      const li = el.closest('li');
      const rowNameEl = li ? li.querySelector('[class*="seatName" i], [class*="row-name" i], [class*="rowLabel" i]') : null;
      if (rowNameEl) {
        rowLabel = joinText(rowNameEl).toUpperCase();
      }
    }
    if (!rowLabel) {
      const m = (textLabel || dataSeat).match(/^([A-Za-z]{1,2})[-:]?\d{1,3}$/);
      if (m) rowLabel = m[1].toUpperCase();
    }

    let tierLabel = dataTier;
    if (!tierLabel) {
      const ariaTierMatch = ariaLabel.match(/\bclass\s+([^,]+)/i);
      if (ariaTierMatch) {
        tierLabel = ariaTierMatch[1].trim();
      }
    }
    if (!tierLabel && tierHeaders.length > 0) {
      let bestHeader = null;
      for (const h of tierHeaders) {
        if (h.y <= absY + 8) {
          bestHeader = h;
        } else {
          break;
        }
      }
      if (bestHeader) tierLabel = bestHeader.text;
    }

    // Build readable seat label like "N31" or "A2"
    let displayLabel = textLabel;
    if (rowLabel && /^\d{1,3}$/.test(textLabel)) {
      displayLabel = `${rowLabel}${textLabel}`;
    } else if (!displayLabel) {
      const colMatch = ariaLabel.match(/\bcolumn\s+(\d{1,3})\b/i);
      if (rowLabel && colMatch) {
        displayLabel = `${rowLabel}-col${colMatch[1]}`;
      } else {
        displayLabel = dataSeat || ariaLabel || `S${idx}`;
      }
    }

    const semanticAttrs = [ariaLabel, titleAttr, dataStatus, dataTier].filter(Boolean).join(' ');
    const domId = `bot-seat-${idx++}`;
    pendingTags.push([el, domId]);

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
      semantic_attrs: semanticAttrs,
    });
  }

  // PASS 2: Batch all attribute writes after reads complete.
  document.querySelectorAll('[data-bot-seat-id]').forEach(el => el.removeAttribute('data-bot-seat-id'));
  for (const [el, domId] of pendingTags) {
    el.setAttribute('data-bot-seat-id', domId);
  }

  return {
    screen,
    seats,
    url: window.location.href,
  };
}
""".replace("/*__JOIN_TEXT_JS__*/", _JOIN_TEXT_JS)
)

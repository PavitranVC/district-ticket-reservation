"""Single-pass geometric anti-parallelogram seat scoring and DOM extraction script."""

from __future__ import annotations

from dataclasses import dataclass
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


def _build_excluded_pattern(excluded_tiers: list[str]) -> re.Pattern[str] | None:
    tokens: list[str] = []
    for raw in excluded_tiers:
        cleaned = raw.strip().lower()
        if not cleaned:
            continue
        escaped = re.escape(cleaned)
        if cleaned == "recliner":
            tokens.append(r"recliners?")
        else:
            tokens.append(escaped)
    if not tokens:
        return None
    return re.compile(r"\b(?:" + "|".join(tokens) + r")\b", re.IGNORECASE)


def is_excluded_seat(seat: RawSeat, excluded_tiers: list[str]) -> bool:
    """Return True if seat belongs to an excluded tier such as Box, VIP, or Recliner."""
    pattern = _build_excluded_pattern(excluded_tiers)
    if pattern is None:
        return False

    # Inspect human-facing tier/row/seat labels and semantic attributes,
    # deliberately avoiding arbitrary CSS layout classes like 'flexbox' or 'seat-box'.
    text_fields = " ".join(
        part for part in (seat.tier_label, seat.row_label, seat.label, seat.semantic_attrs) if part
    )
    return bool(pattern.search(text_fields))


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

    screen_pos = infer_screen_position(seats, screen)
    preferred_rows = normalize_preferred_rows(cfg.preferred_rows)
    preferred_index_map = {row: idx for idx, row in enumerate(preferred_rows)}

    non_excluded_all = [s for s in seats if not is_excluded_seat(s, cfg.excluded_tiers)]
    geometry_pool = non_excluded_all if non_excluded_all else seats

    min_cx = min(s.center_x for s in geometry_pool)
    max_cx = max(s.center_x for s in geometry_pool)
    min_cy = min(s.center_y for s in geometry_pool)
    max_cy = max(s.center_y for s in geometry_pool)

    span_x = max_cx - min_cx
    span_y = max_cy - min_cy

    available_seats = [s for s in seats if s.is_available]
    excluded_tier_count = 0
    excluded_wall_count = 0
    ranked: list[ScoredSeat] = []

    wall_min = cfg.outer_wall_exclude_ratio
    wall_max = 1.0 - cfg.outer_wall_exclude_ratio

    for seat in available_seats:
        if is_excluded_seat(seat, cfg.excluded_tiers):
            excluded_tier_count += 1
            continue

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
        available_seats_seen=len(available_seats),
        excluded_tier_count=excluded_tier_count,
        excluded_wall_count=excluded_wall_count,
        screen_position=screen_pos,
    )


# Executed inside a single fast page.evaluate() pass on District seat-map DOMs.
SINGLE_PASS_SEAT_EXTRACT_JS = r"""
() => {
  // Clean up any prior bot attributes from earlier checks
  document.querySelectorAll('[data-bot-seat-id]').forEach(el => el.removeAttribute('data-bot-seat-id'));

  const isVisible = (el) => {
    if (!el) return false;
    const style = window.getComputedStyle(el);
    if (!style || style.display === 'none' || style.visibility === 'hidden' || parseFloat(style.opacity || '1') === 0) {
      return false;
    }
    const r = el.getBoundingClientRect();
    return r.width > 4 && r.height > 4;
  };

  // 1. Detect SCREEN indicator geometry (top vs bottom — District PVR Palazzo places "SCREEN THIS WAY" at bottom)
  let screen = null;
  const screenKeywords = /screen\s*(this\s*way|here)?/i;
  const screenCandidates = Array.from(document.querySelectorAll('div, span, p, text, svg, header, footer'))
    .filter(el => {
      if (!isVisible(el)) return false;
      const txt = (el.innerText || el.textContent || '').replace(/\s+/g, ' ').trim();
      if (!txt || txt.length > 45) return false;
      return screenKeywords.test(txt) || /all\s*eyes\s*this\s*way/i.test(txt);
    });
  if (screenCandidates.length > 0) {
    screenCandidates.sort((a, b) => {
      const ra = a.getBoundingClientRect();
      const rb = b.getBoundingClientRect();
      return (ra.width * ra.height) - (rb.width * rb.height);
    });
    const bestScreen = screenCandidates[0];
    const sr = bestScreen.getBoundingClientRect();
    screen = {
      x: sr.left + window.scrollX,
      y: sr.top + window.scrollY,
      width: sr.width,
      height: sr.height,
      position: 'top',
    };
  }

  // 2. Collect tier/category headers vertically (e.g., "ELITE : ₹508.34", "RECLINER : ₹850")
  const tierHeaderRegex = /\b(recliners?|vip|box|royal|prime|classic|executive|club|normal|gold|silver|platinum|elite|imax|lounge|balcony)\b/i;
  const tierHeaders = [];
  const seenHeaderTexts = new Set();
  const mapRoot = document.querySelector('[class*="seatLayoutContainer" i], [class*="seatLayoutWrap" i]') || document.body;

  mapRoot.querySelectorAll('h1, h2, h3, h4, h5, p, span, div').forEach(el => {
    if (!isVisible(el)) return;
    if (el.closest('[class*="seatDiv" i], [class*="legend" i], [class*="headerWrap" i]')) return;
    if (el.children.length > 3) return;
    const txt = (el.innerText || el.textContent || '').replace(/\s+/g, ' ').trim();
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
      if (!isVisible(el)) return;
      const r = el.getBoundingClientRect();
      if (r.width >= 10 && r.width <= 60 && r.height >= 10 && r.height <= 60) {
        rawNodesSet.add(el);
      }
    });
  }

  const allNodes = Array.from(rawNodesSet).filter(el => {
    if (!isVisible(el)) return false;
    const cls = typeof el.className === 'string' ? el.className : (el.getAttribute('class') || '');
    // Skip aisle blank spaces, legend swatches, tooltips, wrapper divs, and icons
    if (/\bblank\b|__blank\b|noPointerEvent|tooltipWrap|unavailableIcon|legend/i.test(cls)) {
      return false;
    }
    if (el.closest('[class*="Legend" i]')) return false;
    const r = el.getBoundingClientRect();
    if (r.width < 10 || r.height < 10 || r.width > 80 || r.height > 80) return false;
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

  const seats = [];
  let idx = 0;

  for (const el of seatNodes) {
    const r = el.getBoundingClientRect();
    const absX = r.left + window.scrollX;
    const absY = r.top + window.scrollY;
    const style = window.getComputedStyle(el);

    const ariaLabel = el.getAttribute('aria-label') || '';
    const titleAttr = el.getAttribute('title') || '';
    const dataSeat = el.getAttribute('data-seat') || el.getAttribute('data-seat-id') || el.getAttribute('data-id') || '';
    const dataRow = el.getAttribute('data-row') || el.closest('[data-row]')?.getAttribute('data-row') || '';
    const dataTier = el.getAttribute('data-tier') || el.getAttribute('data-category') || el.closest('[data-tier],[data-category]')?.getAttribute('data-tier') || el.closest('[data-category]')?.getAttribute('data-category') || '';

    const labelChild = el.querySelector('label');
    const textLabel = ((labelChild ? labelChild.innerText : el.innerText) || el.textContent || '').replace(/\s+/g, ' ').trim();
    const classStr = typeof el.className === 'string' ? el.className : (el.getAttribute('class') || '');
    const disabledAttr = el.hasAttribute('disabled') || el.getAttribute('aria-disabled') === 'true' || el.getAttribute('data-disabled') === 'true';
    const dataStatus = (el.getAttribute('data-status') || el.getAttribute('data-state') || '').toLowerCase();

    // IMPORTANT: Check "unavailable" BEFORE "available" (since "unavailable" contains substring "available")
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
        rowLabel = (rowNameEl.innerText || '').trim().toUpperCase();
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
    el.setAttribute('data-bot-seat-id', domId);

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

  return {
    screen,
    seats,
    url: window.location.href,
  };
}
"""

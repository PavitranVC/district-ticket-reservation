# .agent/EXTENSION_SCORER.md — District DOM, Seat Scorer & Hold Monitor

## 1. Live District DOM Pitfalls (Verified)
- **Nested `__timeblock` BEM Trap:** `<li class="...__timeblock">` contains child `<div class="...__timeblock__sessionInfo">` and `<span class="...__timeblock__frmt">`. **Filter to single-time-token elements FIRST**, then keep the **outermost** block (`findShowtimeBlocks` in `content.js` & `_EXTRACT_SESSIONS_JS` in `src/district_bot.py`).
- **Untagged `2D` & `Dolby Atmos`:** Standard `2D` buttons often omit `"2D"` or only say `"DOLBY ATMOS"` / `"4K DOLBY 7.1"`. `matchFormat` treats untagged/audio-only labels as `2D` while rejecting `IMAX`, `3D`, `4DX`, `ICE`, `ScreenX`. Use word/phrase boundaries (`hasNormalizedPhrase`), never raw `.includes("ice")` (breaks on `"Price"`).
- **Inactive Format Tabs:** District defaults to `2D` (`frmtid=...`). `tryActivateFormatFilterTab` clicks `MDPFilterPills` (`IMAX 2D`, `4DX`, etc.) and awaits DOM render via `MutationObserver`.

## 2. Seat Scorer (`lib/seat_scorer.js`, `src/seat_scorer.py`)
- Single-pass `page.evaluate` bounding-box extraction (`442` Palazzo IMAX seats scored in `<50ms`).
- **Exclusions (always enforced):** Booked seats, `Box`/`VIP`/`Recliner` tiers, outer `15%` wall columns (`allowExtremeWallFallback = false`), aisle gaps (`> max(baseStep * 1.45, medianWidth * 1.6)`), duplicate overlapping coords.
- **Priority Tiers:**
  - `0`: `preferred_row_center` (`preferredRows = ["H", "F", "I", "G", "E"]` for Palazzo IMAX, dodging Row `G` walkway, within `col_ratio [0.25, 0.75]`).
  - `1`: `middle_center` (`row_ratio [0.40, 0.70]`, `col_ratio [0.30, 0.70]`).
  - `2`: `adjacent_center` → `3`: `fallback_front_or_rear_center` → `4`: `fallback_inner_wing`.

## 3. Hold Monitoring & Anti-Detection (`lib/hold_hygiene.js`)
- Extracts live `MM:SS` checkout countdown (`detectedSeconds + 15s`, default `8` min).
- Passive `HOLD_MONITORING` checks every `10–15s` with **zero reloads** -> `BOOKED` (stop) or `EXPIRED` (`18–35s` cooldown + auto-rebook).
- **Stealth:** Triangular jitter `(r1 + r2) / 2` + 15% human pause, soft in-page date re-clicks on alternate polls, exponential backoff (`1.5x`, max `300s`).

"""Playwright DOM integration test verifying SINGLE_PASS_SEAT_EXTRACT_JS + select_best_seat."""

import asyncio
from playwright.async_api import async_playwright

from src.config import SeatSelectionConfig
from src.seat_scorer import RawSeat, ScreenBounds, SINGLE_PASS_SEAT_EXTRACT_JS, select_best_seat


_SYNTHETIC_DISTRICT_SEAT_MAP_HTML = """
<!doctype html>
<html>
<head>
  <style>
    body { font-family: sans-serif; margin: 20px; }
    .SeatLayout-module__seatLayoutContainer { width: 960px; }
    .row-li { display: flex; align-items: center; margin-bottom: 10px; list-style: none; }
    .seatName { width: 28px; font-weight: bold; }
    .seatL { display: flex; gap: 6px; }
    .seatDiv { width: 32px; height: 32px; }
    .available, .FixedSeatingOld-module__disable {
      display: inline-flex; align-items: center; justify-content: center;
      width: 30px; height: 30px; border: 1px solid #333; cursor: pointer;
    }
    .FixedSeatingOld-module__disable { background: #ccc; cursor: not-allowed; }
    .blank { display: inline-block; width: 32px; height: 32px; }
    .tier-header { font-weight: bold; margin: 12px 0 6px; }
    .screen { margin-top: 24px; text-align: center; padding: 8px; background: #ddd; }
  </style>
</head>
<body>
  <div class="SeatLayout-module__seatLayoutContainer">
    <div id="grid"></div>
    <div class="screen">SCREEN THIS WAY</div>
  </div>
  <script>
    const grid = document.getElementById('grid');
    // Screen is at bottom -> row I is front (near screen), row A is back (recliner)
    const rows = [
      { name: 'A', tier: 'RECLINER', bookedAll: false },
      { name: 'B', tier: 'VIP', bookedAll: false },
      { name: 'C', tier: 'BOX', bookedAll: false },
      { name: 'D', tier: 'ELITE', bookedAll: false },
      { name: 'E', tier: 'ELITE', bookedAll: false },
      { name: 'F', tier: 'ELITE', bookedAll: true }, // middle row F booked out
      { name: 'G', tier: 'ELITE', bookedCols: [8] }, // row G col 8 booked, col 7/9 open
      { name: 'H', tier: 'ELITE', bookedAll: false },
      { name: 'I', tier: 'ELITE', bookedAll: false },
    ];
    let lastTier = '';
    for (const row of rows) {
      if (row.tier !== lastTier) {
        const hdr = document.createElement('div');
        hdr.className = 'tier-header';
        hdr.textContent = row.tier + ' : ₹500';
        grid.appendChild(hdr);
        lastTier = row.tier;
      }
      const li = document.createElement('li');
      li.className = 'row-li';
      const rn = document.createElement('div');
      rn.className = 'seatName';
      rn.textContent = row.name;
      li.appendChild(rn);

      const seatL = document.createElement('div');
      seatL.className = 'seatL';
      for (let c = 1; c <= 15; c++) {
        if (c === 8) {
          const aisle = document.createElement('span');
          aisle.className = 'FixedSeatingOld-module__blank';
          seatL.appendChild(aisle);
        }
        const wrap = document.createElement('div');
        wrap.className = 'FixedSeatingOld-module__seatDiv';
        const isBooked = row.bookedAll || (row.bookedCols && row.bookedCols.includes(c));
        const sp = document.createElement('span');
        if (isBooked) {
          sp.className = 'FixedSeatingOld-module__disable';
          sp.setAttribute('aria-label', `unavailable seat, class ${row.tier}, row ${row.name}, column ${c}`);
        } else {
          sp.id = 'available-seat';
          sp.className = 'available';
          sp.setAttribute('role', 'button');
          sp.setAttribute('aria-label', `available  seat, class ${row.tier}, row ${row.name}, column ${c}, price 500`);
          const lbl = document.createElement('label');
          lbl.textContent = String(c);
          sp.appendChild(lbl);
        }
        wrap.appendChild(sp);
        seatL.appendChild(wrap);
      }
      li.appendChild(seatL);
      grid.appendChild(li);
    }
  </script>
</body>
</html>
"""


def test_single_pass_dom_extract_and_scoring() -> None:
    async def _run() -> None:
        async with async_playwright() as p:
            browser = await p.firefox.launch(headless=True)
            try:
                page = await browser.new_page(viewport={"width": 1280, "height": 900})
                await page.set_content(_SYNTHETIC_DISTRICT_SEAT_MAP_HTML)
                snapshot = await page.evaluate(SINGLE_PASS_SEAT_EXTRACT_JS)
            finally:
                await browser.close()

        seats = [RawSeat(**s) for s in snapshot["seats"]]
        screen = ScreenBounds(**snapshot["screen"])
        cfg = SeatSelectionConfig()
        result = select_best_seat(seats, cfg, screen=screen)

        # 9 rows * 15 seats = 135 seats (aisle blanks must NOT be counted)
        assert result.total_seats_seen == 135
        # Rows A(15), B(15), C(15) are excluded Recliner/VIP/Box -> 45 excluded
        assert result.excluded_tier_count == 45
        assert result.screen_position == "bottom"
        assert result.winner is not None
        assert result.winner.seat.tier_label == "ELITE"
        assert result.winner.seat.row_label in {"E", "G"}
        assert result.winner.priority_tier == 1
        assert 0.40 <= result.winner.row_ratio <= 0.70

    asyncio.run(_run())

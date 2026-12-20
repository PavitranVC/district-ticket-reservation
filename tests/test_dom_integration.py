"""Playwright DOM integration test verifying SINGLE_PASS_SEAT_EXTRACT_JS + select_best_seat."""

import asyncio
from pathlib import Path
from playwright.async_api import async_playwright

from src.config import SeatSelectionConfig, load_config
from src.district_bot import check_login_status, detect_captcha_or_block, run_login_flow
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


def test_detect_captcha_and_login_state_edge_cases() -> None:
    async def _run() -> None:
        async with async_playwright() as p:
            browser = await p.firefox.launch(headless=True)
            try:
                page = await browser.new_page(viewport={"width": 1280, "height": 800})

                # 1. Blank/unhydrated page must NOT report logged_in=True
                await page.set_content("<html><body></body></html>")
                blank_login = await check_login_status(page)
                assert blank_login["logged_in"] is False
                assert await detect_captcha_or_block(page) is None

                # 2. Tiny invisible reCAPTCHA badge must NOT false-positive as CAPTCHA block;
                # visible Login button must report logged_in=False
                await page.set_content(
                    """
                    <html><body>
                      <header>
                        <a href="/movies">Movies</a>
                        <a href="/events">Events</a>
                        <button style="width:90px;height:36px;">Login</button>
                      </header>
                      <iframe src="https://www.google.com/recaptcha/api2/anchor" style="width:1px;height:1px;"></iframe>
                    </body></html>
                    """
                )
                assert await detect_captcha_or_block(page) is None
                unauth = await check_login_status(page)
                assert unauth["logged_in"] is False
                assert unauth["has_login_button"] is True

                # 3. Authenticated navbar (e.g. Profile/My Bookings) reports logged_in=True
                # even when localStorage throws SecurityError on about:blank
                await page.set_content(
                    """
                    <html><body>
                      <header>
                        <a href="/movies">Movies</a>
                        <a href="/events">Events</a>
                        <button style="width:90px;height:36px;" aria-label="Profile">My Bookings</button>
                      </header>
                    </body></html>
                    """
                )
                authed = await check_login_status(page)
                assert authed["logged_in"] is True

                # 4. Cloudflare Turnstile / Access Denied triggers CAPTCHA detection
                await page.set_content("<html><title>Just a moment...</title><body>Verify you are human</body></html>")
                reason = await detect_captcha_or_block(page)
                assert reason is not None and "Cloudflare" in reason
            finally:
                await browser.close()

    asyncio.run(_run())


def test_run_login_flow_handles_eof_and_verifies_persisted_session(monkeypatch, tmp_path: Path) -> None:
    cfg = load_config(mode="demo")
    cfg.browser.profile_dir = str(tmp_path / "ff_prof")

    class FakePage:
        def __init__(self) -> None:
            self.url = "https://www.district.in/movies/"
            self._closed = False

        def set_default_navigation_timeout(self, _ms: int) -> None:
            pass

        def set_default_timeout(self, _ms: int) -> None:
            pass

        async def goto(self, url: str, **_kwargs):
            self.url = url
            return type("Resp", (), {"status": 200})()

        async def wait_for_timeout(self, _ms: int) -> None:
            pass

        async def reload(self, **_kwargs) -> None:
            pass

        def is_closed(self) -> bool:
            return self._closed

        async def evaluate(self, script: str):
            if "edgesuite" in script:
                return None
            return {
                "logged_in": True,
                "has_login_button": False,
                "has_login_modal": False,
                "has_auth_storage": True,
                "page_hydrated": True,
            }

    class FakeContext:
        def __init__(self) -> None:
            self.pages = [FakePage()]

        async def cookies(self):
            return [{"name": "session", "value": "xyz"}]

        async def close(self) -> None:
            pass

    class FakePlaywrightCM:
        async def __aenter__(self):
            return object()

        async def __aexit__(self, *_args):
            pass

    async def fake_launch(_p, _cfg, *, headless_override=None):
        return FakeContext()

    monkeypatch.setattr("src.district_bot.async_playwright", lambda: FakePlaywrightCM())
    monkeypatch.setattr("src.district_bot._launch_firefox_context", fake_launch)
    monkeypatch.setattr("builtins.input", lambda _prompt="": (_ for _ in ()).throw(EOFError()))

    assert asyncio.run(run_login_flow(cfg)) is True


def test_proceed_guard_checkout_false_positives_and_442_seat_perf() -> None:
    import time
    from src.district_bot import _proceed_to_checkout_stop

    cfg = load_config(mode="demo")
    cfg.browser.headless = True
    cfg.notifications.notify_on_captcha = False

    async def _run() -> None:
        async with async_playwright() as p:
            browser = await p.firefox.launch(headless=True)
            try:
                page = await browser.new_page(viewport={"width": 1280, "height": 900})

                # 1. P0-1: Only payment buttons -> never clicked, returns False
                await page.set_content(
                    """
                    <html><body>
                      <button id="pay1" onclick="window.PAY_CLICKED=1">Proceed to Pay ₹508</button>
                      <button id="pay2" onclick="window.PAY_CLICKED=2">Book &amp; Pay</button>
                    </body></html>
                    """
                )
                ok_pay, _ = await _proceed_to_checkout_stop(page, cfg)
                assert ok_pay is False
                assert await page.evaluate("() => window.PAY_CLICKED || 0") == 0

                # 2. P0-1 + P0-2: Safe "Proceed" clicked & tagged; /movies/last-order-MV123 + UPI banner != checkout
                await page.route(
                    "https://www.district.in/movies/last-order-MV123",
                    lambda route: route.fulfill(
                        content_type="text/html",
                        body="""
                        <html><body>
                          <div>10% off UPI/Debit card offers</div>
                          <button id="pay1" onclick="window.PAY_CLICKED=1">Pay via UPI (₹508)</button>
                          <button id="safe" onclick="window.SAFE_CLICKED=1">Proceed</button>
                        </body></html>
                        """,
                    ),
                )
                await page.goto("https://www.district.in/movies/last-order-MV123", wait_until="domcontentloaded")
                # Shorten deadline inside test without mutating stdlib time.monotonic (used by asyncio)
                import src.district_bot as db_mod
                orig_time = db_mod.time
                calls = {"n": 0}
                def fake_mono():
                    calls["n"] += 1
                    now = orig_time.monotonic()
                    return now if calls["n"] <= 2 else now + 20.0
                class _TimeProxy:
                    monotonic = staticmethod(fake_mono)
                    def __getattr__(self, name: str):
                        return getattr(orig_time, name)
                db_mod.time = _TimeProxy()
                try:
                    locked_fp, _ = await _proceed_to_checkout_stop(page, cfg)
                finally:
                    db_mod.time = orig_time
                assert locked_fp is False
                assert await page.evaluate("() => window.PAY_CLICKED || 0") == 0
                assert await page.evaluate("() => window.SAFE_CLICKED || 0") == 1
                assert await page.evaluate("() => document.getElementById('safe').getAttribute('data-bot-proceed')") == "1"

                # 3. P0-2: /checkout/order-123 with "Order Summary" reaches checkout stop cleanly
                await page.route(
                    "https://www.district.in/checkout/order-123",
                    lambda route: route.fulfill(
                        content_type="text/html",
                        body="""
                        <html><body>
                          <div>Order Summary — Time Left 07:50</div>
                          <button id="safe" onclick="window.SAFE_CLICKED=1">Proceed</button>
                        </body></html>
                        """,
                    ),
                )
                await page.goto("https://www.district.in/checkout/order-123", wait_until="domcontentloaded")
                locked_ok, _ = await _proceed_to_checkout_stop(page, cfg)
                assert locked_ok is True

                # 4. P2-1: 442-seat fixture extracts in <50ms and tags data-bot-seat-id
                html_442 = """
                <html><head><style>
                  .seatDiv { display:inline-block; width:24px; height:24px; margin:2px; }
                  .available { display:inline-block; width:22px; height:22px; cursor:pointer; }
                </style></head><body>
                <div class="seatLayoutContainer"><div id="g"></div><div class="screen">SCREEN THIS WAY</div></div>
                <script>
                  const g = document.getElementById('g');
                  for (let r = 0; r < 17; r++) {
                    const rl = String.fromCharCode(65 + r);
                    const li = document.createElement('li');
                    const rn = document.createElement('span'); rn.className='seatName'; rn.textContent=rl; li.appendChild(rn);
                    for (let c = 1; c <= 26; c++) {
                      const d = document.createElement('div'); d.className='seatDiv';
                      const sp = document.createElement('span'); sp.className='available'; sp.setAttribute('role','button');
                      sp.setAttribute('aria-label', `available seat, class ELITE, row ${rl}, column ${c}, price 500`);
                      const lb = document.createElement('label'); lb.textContent = String(c); sp.appendChild(lb);
                      d.appendChild(sp); li.appendChild(d);
                    }
                    g.appendChild(li);
                  }
                </script></body></html>
                """
                await page.set_content(html_442)
                # Warm pass + timed pass
                _ = await page.evaluate(SINGLE_PASS_SEAT_EXTRACT_JS)
                t0 = time.perf_counter()
                snap = await page.evaluate(SINGLE_PASS_SEAT_EXTRACT_JS)
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                assert len(snap["seats"]) == 442
                assert elapsed_ms < 50.0, f"442-seat extract took {elapsed_ms:.1f}ms (expected <50ms)"
                tagged_count = await page.evaluate("() => document.querySelectorAll('[data-bot-seat-id]').length")
                assert tagged_count == 442
            finally:
                await browser.close()

    asyncio.run(_run())


def test_discover_movie_url_uses_urljoin_and_rejects_external_hosts(monkeypatch) -> None:
    from src.district_bot import _discover_movie_url

    cfg = load_config(mode="demo")
    cfg.target.direct_movie_url = None
    cfg.browser.headless = True
    cfg.notifications.notify_on_captcha = False

    class FakePage:
        def __init__(self) -> None:
            self.url = "https://www.district.in/movies/"

        async def goto(self, url: str, **_kw):
            self.url = url
            return type("Resp", (), {"status": 200})()

        async def evaluate(self, script: str, *_args):
            if "edgesuite" in script:
                return None
            if "new Promise" in script:
                return True
            return [
                {"text": "Dune: Part Three", "href": "https://evil.example/movies/dune-MV999"},
                {"text": "Dune: Part Three", "href": "/movies/dune-part-three-movie-tickets-MV207332"},
            ]

    found = asyncio.run(_discover_movie_url(FakePage(), cfg))
    assert found == "https://www.district.in/movies/dune-part-three-movie-tickets-in-chennai-MV207332"


def test_join_text_react_siblings_and_hold_timer_proximity_parity() -> None:
    from src.district_bot import (
        _EXTRACT_DATES_JS,
        _EXTRACT_HOLD_CANDIDATES_JS,
        _EXTRACT_SESSIONS_JS,
        _proceed_to_checkout_stop,
        parse_hold_countdown_seconds,
    )

    cfg = load_config(mode="demo")
    cfg.browser.headless = True
    cfg.notifications.notify_on_captcha = False

    async def _run() -> None:
        async with async_playwright() as p:
            browser = await p.firefox.launch(headless=True)
            try:
                page = await browser.new_page(viewport={"width": 1280, "height": 900})

                # 1. C1 / P0-1: zero-whitespace React sibling tags preserve word boundaries
                await page.set_content(
                    """
                    <html><body>
                      <a class="cinemaDates_tab" href="?fromdate=2026-12-27" style="display:inline-flex;width:60px;height:40px;"><div>Sun</div><div>27</div><div>Dec</div></a>
                      <ul>
                        <li class="movieSessions_row">
                          <a href="/cinemas/pvr-palazzo-CD1"><div>PVR</div><div>Palazzo</div></a>
                          <div class="timeblock" data-time-selection="1"><div>1:05 PM</div><script>const secret='IGNORED_SCRIPT';</script><span>IMAX 2D</span></div>
                        </li>
                      </ul>
                      <div class="SeatLayout-module__seatLayoutContainer">
                        <div class="tier-header"><style>.x{color:red}</style><span>RECLINER</span><span>₹850</span></div>
                        <li class="row-li">
                          <span class="seatName">A</span>
                          <div class="seatDiv"><span class="available" role="button" style="display:inline-block;width:28px;height:28px;"><label>1</label></span></div>
                        </li>
                        <div class="tier-header"><span>ELITE</span><span>₹508</span></div>
                        <li class="row-li">
                          <span class="seatName">H</span>
                          <div class="seatDiv"><span class="available" role="button" style="display:inline-block;width:28px;height:28px;"><label>10</label></span></div>
                        </li>
                        <div class="screen"><span>SCREEN</span><span>THIS WAY</span></div>
                      </div>
                      <div class="timer-banner"><span>Time Left</span><span>07:54</span></div>
                    </body></html>
                    """
                )

                dates = await page.evaluate(_EXTRACT_DATES_JS)
                assert len(dates) == 1
                assert dates[0]["text"] == "Sun 27 Dec"

                sessions = await page.evaluate(_EXTRACT_SESSIONS_JS)
                assert len(sessions) == 1
                assert sessions[0]["theatre_name"] == "PVR Palazzo"
                assert sessions[0]["time_text"] == "1:05 PM"
                assert sessions[0]["format_text"] == "IMAX 2D"
                assert "IGNORED_SCRIPT" not in sessions[0]["status_text"]

                seat_snap = await page.evaluate(SINGLE_PASS_SEAT_EXTRACT_JS)
                assert seat_snap["screen"] is not None
                seats_by_label = {s["label"]: s for s in seat_snap["seats"]}
                assert seats_by_label["A1"]["tier_label"] == "RECLINER ₹850"
                assert seats_by_label["H10"]["tier_label"] == "ELITE ₹508"

                hold_cands = await page.evaluate(_EXTRACT_HOLD_CANDIDATES_JS)
                assert any(parse_hold_countdown_seconds(c) == 474 for c in hold_cands)

                # 2. P1-1: /seat-layout/1 with "1:05 PM" + "seat hold policy" + "Pay ₹508" must NOT trigger SEAT_LOCKED
                import src.district_bot as db_mod

                async def _run_proceed_once(url: str, html_body: str) -> bool:
                    await page.route(
                        url,
                        lambda route: route.fulfill(content_type="text/html; charset=utf-8", body=html_body),
                    )
                    await page.goto(url, wait_until="domcontentloaded")
                    orig_time = db_mod.time
                    calls = {"n": 0}

                    def fake_mono():
                        calls["n"] += 1
                        now = orig_time.monotonic()
                        return now if calls["n"] <= 2 else now + 20.0

                    class _TimeProxy:
                        monotonic = staticmethod(fake_mono)

                        def __getattr__(self, name: str):
                            return getattr(orig_time, name)

                    db_mod.time = _TimeProxy()
                    try:
                        locked, _ = await _proceed_to_checkout_stop(page, cfg)
                        return locked
                    finally:
                        db_mod.time = orig_time

                false_pos_html = """
                <html><body>
                  <div>Showtime: 1:05 PM</div>
                  <div>Read our seat hold policy before continuing.</div>
                  <div>Pay ₹508</div>
                  <button id="safe">Proceed</button>
                </body></html>
                """
                assert await _run_proceed_once("https://www.district.in/seat-layout/1", false_pos_html) is False

                # Distant MM:SS (>80 chars from "hold") also must NOT trigger on /seat-layout/1
                filler = "x" * 120
                distant_html = f"""
                <html><body>
                  <div>07:54</div>
                  <div>{filler}</div>
                  <div>seat hold policy</div>
                  <div>Pay ₹508</div>
                  <button id="safe">Proceed</button>
                </body></html>
                """
                assert await _run_proceed_once("https://www.district.in/seat-layout/2", distant_html) is False

                # Valid proximity countdown within 80 chars DOES trigger checkout stop
                valid_html = """
                <html><body>
                  <div>Time Left 07:54 to finish</div>
                  <div>Pay ₹508</div>
                  <button id="safe">Proceed</button>
                </body></html>
                """
                assert await _run_proceed_once("https://www.district.in/seat-layout/3", valid_html) is True
            finally:
                await browser.close()

    asyncio.run(_run())


def test_split_node_countdown_collapses_colons_without_altering_dates_or_times() -> None:
    from src.district_bot import (
        _EXTRACT_HOLD_CANDIDATES_JS,
        extract_checkout_hold_seconds,
        parse_hold_countdown_seconds,
    )
    from src.seat_scorer import _JOIN_TEXT_JS

    async def _run() -> None:
        async with async_playwright() as p:
            browser = await p.firefox.launch(headless=True)
            try:
                page = await browser.new_page(viewport={"width": 1280, "height": 800})
                await page.set_content(
                    """
                    <html><body>
                      <div id="split-timer"><span>Time Left</span><span>07</span><span>:</span><span>54</span></div>
                      <div id="split-hms"><span>12</span><span>:</span><span>34</span><span>:</span><span>56</span></div>
                      <div id="showtime"><div>1:05 PM</div><span>IMAX 2D</span></div>
                      <div id="date-pill"><div>Sun</div><div>27</div><div>Dec</div></div>
                    </body></html>
                    """
                )

                joined = await page.evaluate(
                    f"""() => {{
                        {_JOIN_TEXT_JS}
                        return {{
                            timer: joinText(document.getElementById('split-timer')),
                            hms: joinText(document.getElementById('split-hms')),
                            showtime: joinText(document.getElementById('showtime')),
                            date: joinText(document.getElementById('date-pill')),
                        }};
                    }}"""
                )
                assert joined["timer"] == "Time Left 07:54"
                assert joined["hms"] == "12:34:56"
                assert joined["showtime"] == "1:05 PM IMAX 2D"
                assert joined["date"] == "Sun 27 Dec"
                assert parse_hold_countdown_seconds(f"Time Left {joined['hms']}") is None

                hold_cands = await page.evaluate(_EXTRACT_HOLD_CANDIDATES_JS)
                assert any(c == "Time Left 07:54" for c in hold_cands)
                assert await extract_checkout_hold_seconds(page) == 474
            finally:
                await browser.close()

    asyncio.run(_run())

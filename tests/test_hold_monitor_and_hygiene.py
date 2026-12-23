"""Unit and Playwright DOM tests for hold monitoring, countdown parsing, and anti-bot behavioral hygiene."""

from __future__ import annotations

import asyncio
import random
from pathlib import Path

from playwright.async_api import async_playwright
import pytest

from src.config import load_config
from src.district_bot import (
    compute_backoff_delay_seconds,
    compute_hold_check_interval_seconds,
    compute_hold_deadline_seconds,
    compute_rebook_cooldown_seconds,
    compute_triangular_jitter_seconds,
    evaluate_checkout_hold_state,
    extract_checkout_hold_seconds,
    parse_hold_countdown_seconds,
    run_booking_loop,
)
from src.seat_scorer import RawSeat, ScoredSeat


class TestCheckoutCountdownParsing:
    def test_parses_valid_mmss_near_timer_keywords_and_rejects_false_positives(self) -> None:
        assert parse_hold_countdown_seconds("Order Summary — Time Left 07:54") == 474
        assert parse_hold_countdown_seconds("Hold expires in 08:00") == 480
        assert parse_hold_countdown_seconds("09:59 min left") == 599
        assert parse_hold_countdown_seconds("Complete booking within 06:30 sec") == 390
        assert parse_hold_countdown_seconds("01:00 left") == 60
        assert parse_hold_countdown_seconds("20:00 remaining") == 1200

        # Out-of-bounds (< 60s or > 1200s)
        assert parse_hold_countdown_seconds("00:45 left") is None
        assert parse_hold_countdown_seconds("20:01 left") is None

        # Clock times, showtimes, and HH:MM:SS timestamps must not match
        assert parse_hold_countdown_seconds("Showtime: 01:05 PM") is None
        assert parse_hold_countdown_seconds("Showtime 07:30") is None
        assert parse_hold_countdown_seconds("Duration 02:35 hrs") is None
        assert parse_hold_countdown_seconds("Timestamp 12:34:56 time left") is None

        # Prefers timer closest to keyword when showtime and countdown appear together
        assert parse_hold_countdown_seconds("Show 01:05 | Time Left 07:54") == 474

    def test_hold_deadline_buffer_and_fallback(self) -> None:
        assert compute_hold_deadline_seconds(474, seat_hold_minutes=8) == (489, False)
        assert compute_hold_deadline_seconds(None, seat_hold_minutes=8) == (495, True)
        assert compute_hold_deadline_seconds(30, seat_hold_minutes=10) == (615, True)

    def test_playwright_dom_extract_checkout_hold_seconds(self) -> None:
        async def _run() -> int | None:
            async with async_playwright() as p:
                browser = await p.firefox.launch(headless=True)
                try:
                    page = await browser.new_page()
                    await page.set_content(
                        """
                        <html><body>
                          <div style="display:none">Time Left 02:00</div>
                          <div class="meta">Showtime: 01:05 PM</div>
                          <div class="timer-banner">Complete your booking in <span>07:54</span></div>
                        </body></html>
                        """
                    )
                    return await extract_checkout_hold_seconds(page)
                finally:
                    await browser.close()

        assert asyncio.run(_run()) == 474


class TestCheckoutHoldStateDetection:
    def test_stays_active_on_prepayment_order_summary_text(self) -> None:
        state, _ = evaluate_checkout_hold_state(
            url="https://www.district.in/checkout/order-99",
            body_text="Order Summary — Time Left 09:59 Pay ₹500",
            now_monotonic=10.0,
            hold_deadline_monotonic=500.0,
        )
        assert state == "ACTIVE"

    def test_detects_booked_by_url_and_dom_phrases(self) -> None:
        for url in (
            "https://www.district.in/confirmation/ORD1",
            "https://www.district.in/booking-confirmed/ORD1",
            "https://www.district.in/order-summary/ORD1",
            "https://www.district.in/ticket-booked/ORD1",
        ):
            state, _ = evaluate_checkout_hold_state(
                url=url,
                body_text="Total paid ₹500",
                now_monotonic=10.0,
                hold_deadline_monotonic=500.0,
            )
            assert state == "BOOKED"

        # Guard against pre-payment /order-summary URL with active countdown & payment buttons
        pre_pay_state, _ = evaluate_checkout_hold_state(
            url="https://www.district.in/checkout/order-summary",
            body_text="Time Left 07:50 Complete your booking Pay ₹500",
            now_monotonic=10.0,
            hold_deadline_monotonic=500.0,
        )
        assert pre_pay_state == "ACTIVE"

        for phrase in ("Booking Confirmed", "Tickets Booked", "Your tickets are ready"):
            state, _ = evaluate_checkout_hold_state(
                url="https://www.district.in/checkout/123",
                body_text=phrase,
                now_monotonic=10.0,
                hold_deadline_monotonic=500.0,
            )
            assert state == "BOOKED"

    def test_detects_expired_on_failure_phrases_reverted_url_and_deadline(self) -> None:
        for phrase in (
            "Session expired",
            "Time expired",
            "Request timed out",
            "Your seats released",
            "Payment failed",
            "Booking failed",
        ):
            state, _ = evaluate_checkout_hold_state(
                url="https://www.district.in/checkout/123",
                body_text=phrase,
                now_monotonic=10.0,
                hold_deadline_monotonic=500.0,
            )
            assert state == "EXPIRED"

        for reverted_url in (
            "https://www.district.in/seat-layout/123",
            "https://www.district.in/movies/dune-part-three-movie-tickets-in-chennai-MV207332",
        ):
            state, _ = evaluate_checkout_hold_state(
                url=reverted_url,
                body_text="Select showtime",
                now_monotonic=10.0,
                hold_deadline_monotonic=500.0,
            )
            assert state == "EXPIRED"

        deadline_state, _ = evaluate_checkout_hold_state(
            url="https://www.district.in/checkout/123",
            body_text="Order Summary",
            now_monotonic=500.0,
            hold_deadline_monotonic=500.0,
        )
        assert deadline_state == "EXPIRED"

        ext_active, _ = evaluate_checkout_hold_state(
            url="https://api.razorpay.com/v1/checkout",
            body_text="",
            now_monotonic=10.0,
            hold_deadline_monotonic=500.0,
        )
        assert ext_active == "EXTERNAL_PAYMENT"

        ext_expired, _ = evaluate_checkout_hold_state(
            url="https://api.razorpay.com/v1/checkout",
            body_text="",
            now_monotonic=500.0,
            hold_deadline_monotonic=500.0,
        )
        assert ext_expired == "EXPIRED"

        # C2: External confirmation / order-summary and empty District order-summary never false-BOOKED
        bank_state, _ = evaluate_checkout_hold_state(
            url="https://acs.bank.in/3ds/confirmation",
            body_text="Authentication successful",
            now_monotonic=10.0,
            hold_deadline_monotonic=500.0,
        )
        assert bank_state == "EXTERNAL_PAYMENT"

        gw_state, _ = evaluate_checkout_hold_state(
            url="https://pay.gw.in/order-summary",
            body_text="",
            now_monotonic=10.0,
            hold_deadline_monotonic=500.0,
        )
        assert gw_state == "EXTERNAL_PAYMENT"

        empty_district_summary, _ = evaluate_checkout_hold_state(
            url="https://www.district.in/order-summary",
            body_text="   ",
            now_monotonic=10.0,
            hold_deadline_monotonic=500.0,
        )
        assert empty_district_summary == "ACTIVE"


class TestTriangularJitterAndBackoff:
    def test_triangular_jitter_bounds_and_human_pause(self) -> None:
        seq = iter([0.0, 0.0, 0.9, 1.0, 1.0, 0.9, 0.5, 0.5, 0.05, 0.5])
        rng = lambda: next(seq)  # noqa: E731

        assert compute_triangular_jitter_seconds(45, 60, poll_count=1, rng=rng) == pytest.approx(45.0)
        assert compute_triangular_jitter_seconds(45, 60, poll_count=1, rng=rng) == pytest.approx(60.0)
        # midpoint 52.5 + 20.0 (extra 12..28s pause when r < 0.15)
        assert compute_triangular_jitter_seconds(45, 60, poll_count=1, rng=rng) == pytest.approx(72.5)

        prng = random.Random(42)
        saw_extra_pause = False
        for i in range(1, 400):
            val = compute_triangular_jitter_seconds(45.0, 60.0, poll_count=i, rng=prng)
            assert 45.0 <= val <= 88.0
            if val > 60.0:
                saw_extra_pause = True
            assert 10.0 <= compute_hold_check_interval_seconds(rng=prng) <= 15.0
            assert 18.0 <= compute_rebook_cooldown_seconds(rng=prng) <= 35.0
        assert saw_extra_pause

    def test_exponential_backoff_1_5x_capped_at_300s(self) -> None:
        assert compute_backoff_delay_seconds(40.0, 0) == 40.0
        assert compute_backoff_delay_seconds(40.0, 1) == pytest.approx(60.0)
        assert compute_backoff_delay_seconds(40.0, 2) == pytest.approx(90.0)
        assert compute_backoff_delay_seconds(40.0, 3) == pytest.approx(135.0)
        assert compute_backoff_delay_seconds(40.0, 6) == pytest.approx(300.0)
        assert compute_backoff_delay_seconds(100.0, 10) == pytest.approx(300.0)


class TestBookingLoopIntegrationMocks:
    def test_hold_expiry_triggers_auto_rebook_then_booked_and_soft_refresh(self, monkeypatch, tmp_path: Path) -> None:
        cfg = load_config(mode="demo")
        cfg.browser.profile_dir = str(tmp_path / "ff")
        cfg.browser.headless = True
        cfg.safety.save_screenshots = False
        cfg.polling.min_interval_seconds = 1.0
        cfg.polling.max_interval_seconds = 1.0
        cfg.polling.max_attempts = None
        cfg.polling.auto_rebook_on_expire = True

        events: list[str] = []
        ntfy_titles: list[str] = []
        sleeps: list[float] = []

        class FakeLocator:
            def __init__(self, page, selector: str) -> None:
                self.page = page
                self.selector = selector
                self.first = self

            async def scroll_into_view_if_needed(self) -> None:
                pass

            async def click(self) -> None:
                if "data-bot-show-idx" in self.selector:
                    self.page.url = "https://www.district.in/seat-layout/1"
                elif "data-bot-date-idx" in self.selector:
                    events.append("soft_date_click")

        class FakePage:
            def __init__(self) -> None:
                self.url = cfg.target.direct_movie_url or "https://www.district.in/movies/dune-MV207332"
                self.goto_calls = 0

            def set_default_navigation_timeout(self, _ms: int) -> None:
                pass

            def set_default_timeout(self, _ms: int) -> None:
                pass

            def locator(self, selector: str) -> FakeLocator:
                return FakeLocator(self, selector)

            async def wait_for_timeout(self, _ms: int) -> None:
                pass

            async def wait_for_selector(self, _sel: str, timeout: int = 8000) -> None:
                pass

            async def goto(self, url: str, **_kwargs):
                self.goto_calls += 1
                self.url = url
                events.append(f"goto:{self.goto_calls}")
                # Cycle 1: 503 transient server error (triggers backoff); Cycle 2 & 3: healthy movie page
                if self.goto_calls == 1:
                    return type("Resp", (), {"status": 503})()
                return type("Resp", (), {"status": 200})()

            async def evaluate(self, script: str):
                if "edgesuite" in script:
                    return None
                if "rate_limit" in script:
                    return {"rate_limit": False, "empty_hydration": False}
                if "data-bot-date-idx" in script:
                    return [{"dom_idx": 0, "text": "Sun 20 Dec", "href": "", "is_active": True}]
                if "document.querySelector('h1')" in script:
                    return "Dune: Part Three"
                return ""

        fake_page = FakePage()

        class FakeContext:
            def __init__(self) -> None:
                self.pages = [fake_page]

            async def close(self) -> None:
                pass

        class FakePlaywrightCM:
            async def __aenter__(self):
                return object()

            async def __aexit__(self, *_args):
                pass

        poll_show_step = {"count": 0}
        hold_step = {"count": 0}

        async def fake_find_shows(_page, _cfg):
            poll_show_step["count"] += 1
            # First healthy poll (goto_calls == 2): no shows yet -> triggers soft refresh on next poll
            if poll_show_step["count"] == 1:
                return []
            # Soft refresh poll and rebook poll find showtime!
            from src.matcher import MatchedShowtime, ShowtimeCandidate

            return [
                MatchedShowtime(
                    candidate=ShowtimeCandidate(
                        time_text="11:00 PM",
                        format_text="IMAX 2D",
                        theatre_name="PVR Palazzo, Nexus Vijaya Mall",
                        status_text="11:00 PM IMAX 2D",
                        is_available=True,
                        dom_index=0,
                    ),
                    minutes_from_midnight=23 * 60,
                    delta_minutes=0,
                    exact_time_match=True,
                )
            ]

        async def fake_extract_and_score(_page, _cfg):
            from src.seat_scorer import SeatSelectionResult

            seat = RawSeat(
                dom_id="bot-seat-1",
                label="H10",
                x=100,
                y=100,
                width=30,
                height=30,
                is_available=True,
                row_label="H",
                tier_label="ELITE",
                semantic_attrs="",
            )
            return SeatSelectionResult(
                winner=ScoredSeat(
                    seat=seat,
                    priority_tier=1,
                    zone_name="middle_center",
                    row_ratio=0.55,
                    col_ratio=0.50,
                    score=500.0,
                ),
                ranked_candidates=[],
                total_seats_seen=50,
                available_seats_seen=10,
                excluded_tier_count=0,
                excluded_wall_count=0,
                screen_position="bottom",
            )

        async def fake_proceed(page, _cfg):
            page.url = "https://www.district.in/checkout/order-1"
            return True, "Seat locked at checkout/payment screen."

        async def fake_extract_hold(_page):
            return 474

        async def fake_monitor(_page, _cfg, **_kwargs):
            hold_step["count"] += 1
            if hold_step["count"] == 1:
                return "EXPIRED", "Session expired", "https://www.district.in/checkout/order-1"
            return "BOOKED", "Booking confirmation detected", "https://www.district.in/confirmation/ORD-1"

        async def fake_send_ntfy(payload) -> bool:
            ntfy_titles.append(payload.headers["Title"])
            return True

        async def fake_sleep(secs: float) -> None:
            sleeps.append(secs)

        async def fake_launch(*_a, **_kw):
            return FakeContext()

        monkeypatch.setattr("src.district_bot.async_playwright", lambda: FakePlaywrightCM())
        monkeypatch.setattr("src.district_bot._launch_firefox_context", fake_launch)
        monkeypatch.setattr("src.district_bot._find_matching_showtimes", fake_find_shows)
        monkeypatch.setattr("src.district_bot._extract_and_score_seats", fake_extract_and_score)
        monkeypatch.setattr("src.district_bot._proceed_to_checkout_stop", fake_proceed)
        monkeypatch.setattr("src.district_bot.extract_checkout_hold_seconds", fake_extract_hold)
        monkeypatch.setattr("src.district_bot._monitor_checkout_hold", fake_monitor)
        monkeypatch.setattr("src.district_bot.send_ntfy", fake_send_ntfy)
        monkeypatch.setattr("src.district_bot.asyncio.sleep", fake_sleep)

        res = asyncio.run(run_booking_loop(cfg, wait_on_lock=True))
        assert res.success is True
        assert "Booking confirmed" in res.reason
        assert "soft_date_click" in events
        # 429 on first goto -> backoff >= 1.5s; cooldown in [18, 35]
        assert any(18.0 <= s <= 35.0 for s in sleeps)
        assert any("SEAT LOCKED" in t for t in ntfy_titles)
        assert any("HOLD EXPIRED" in t and "Re-booking" in t for t in ntfy_titles)
        assert any("BOOKING CONFIRMED" in t for t in ntfy_titles)

    def test_auto_rebook_disabled_stops_cleanly_on_expiry_and_monitor_never_reloads(self, monkeypatch, tmp_path: Path) -> None:
        from src.district_bot import _monitor_checkout_hold

        cfg = load_config(mode="demo")
        cfg.browser.profile_dir = str(tmp_path / "ff2")
        cfg.browser.headless = True
        cfg.safety.save_screenshots = False
        cfg.polling.auto_rebook_on_expire = False

        class PassiveCheckPage:
            def __init__(self) -> None:
                self.url = "https://www.district.in/checkout/order-5"
                self.checks = 0
                self.goto_called = False
                self.reload_called = False

            async def goto(self, *_a, **_kw):
                self.goto_called = True
                raise AssertionError("Hold monitor must never call goto!")

            async def reload(self, *_a, **_kw):
                self.reload_called = True
                raise AssertionError("Hold monitor must never call reload!")

            async def evaluate(self, script: str):
                if "edgesuite" in script:
                    return None
                self.checks += 1
                if self.checks == 1:
                    return "Order Summary — Time Left 07:30"
                return "Session expired — seats released"

        passive_page = PassiveCheckPage()
        sleep_calls: list[float] = []

        async def fast_sleep(s: float) -> None:
            sleep_calls.append(s)

        monkeypatch.setattr("src.district_bot.asyncio.sleep", fast_sleep)

        state, reason, final_url = asyncio.run(
            _monitor_checkout_hold(
                passive_page,
                cfg,
                initial_checkout_url="https://www.district.in/checkout/order-5",
                hold_deadline_seconds=480,
                meta={"seat_label": "H10", "showtime": "11:00 PM"},
            )
        )
        assert state == "EXPIRED"
        assert "Session expired" in reason
        assert final_url == "https://www.district.in/checkout/order-5"
        assert passive_page.goto_called is False
        assert passive_page.reload_called is False
        assert len(sleep_calls) == 2
        assert all(10.0 <= s <= 15.0 for s in sleep_calls)

    def test_run_booking_loop_stops_cleanly_when_auto_rebook_disabled(self, monkeypatch, tmp_path: Path) -> None:
        cfg = load_config(mode="demo")
        cfg.browser.profile_dir = str(tmp_path / "ff3")
        cfg.browser.headless = True
        cfg.safety.save_screenshots = False
        cfg.polling.auto_rebook_on_expire = False

        class FakeLocator:
            def __init__(self, page) -> None:
                self.page = page
                self.first = self

            async def scroll_into_view_if_needed(self) -> None:
                pass

            async def click(self) -> None:
                self.page.url = "https://www.district.in/seat-layout/1"

        class FakePage:
            def __init__(self) -> None:
                self.url = cfg.target.direct_movie_url or "https://www.district.in/movies/dune-MV207332"

            def set_default_navigation_timeout(self, _ms: int) -> None:
                pass

            def set_default_timeout(self, _ms: int) -> None:
                pass

            def locator(self, _sel: str) -> FakeLocator:
                return FakeLocator(self)

            async def wait_for_timeout(self, _ms: int) -> None:
                pass

            async def wait_for_selector(self, _sel: str, timeout: int = 8000) -> None:
                pass

            async def goto(self, url: str, **_kwargs):
                self.url = url
                return type("Resp", (), {"status": 200})()

            async def evaluate(self, script: str):
                if "edgesuite" in script:
                    return None
                if "rate_limit" in script:
                    return {"rate_limit": False, "empty_hydration": False}
                if "data-bot-date-idx" in script:
                    return [{"dom_idx": 0, "text": "Sun 20 Dec", "href": "", "is_active": True}]
                if "document.querySelector('h1')" in script:
                    return "Dune: Part Three"
                return ""

        class FakeContext:
            def __init__(self) -> None:
                self.pages = [FakePage()]

            async def close(self) -> None:
                pass

        class FakePlaywrightCM:
            async def __aenter__(self):
                return object()

            async def __aexit__(self, *_args):
                pass

        from src.matcher import MatchedShowtime, ShowtimeCandidate
        from src.seat_scorer import SeatSelectionResult

        async def fake_shows(_p, _c):
            return [
                MatchedShowtime(
                    candidate=ShowtimeCandidate("11:00 PM", "IMAX 2D", "PVR Palazzo", "11:00 PM", True, 0),
                    minutes_from_midnight=1380,
                    delta_minutes=0,
                    exact_time_match=True,
                )
            ]

        async def fake_seats(_p, _c):
            seat = RawSeat("bot-seat-1", "H10", 100, 100, 30, 30, True, "H", "ELITE", "")
            return SeatSelectionResult(
                winner=ScoredSeat(seat, 1, "middle_center", 0.55, 0.5, 500.0),
                ranked_candidates=[],
                total_seats_seen=10,
                available_seats_seen=5,
                excluded_tier_count=0,
                excluded_wall_count=0,
                screen_position="bottom",
            )

        async def fake_proceed(page, _c):
            page.url = "https://www.district.in/checkout/order-5"
            return True, "Seat locked"

        async def fake_monitor(_p, _c, **_kw):
            return "EXPIRED", "Payment failed", "https://www.district.in/checkout/order-5"

        ntfy_calls = []

        async def fake_send(payload) -> bool:
            ntfy_calls.append(payload.headers["Title"])
            return True

        async def fake_launch(*_a, **_kw):
            return FakeContext()

        async def fake_extract_hold(_p):
            return None

        monkeypatch.setattr("src.district_bot.async_playwright", lambda: FakePlaywrightCM())
        monkeypatch.setattr("src.district_bot._launch_firefox_context", fake_launch)
        monkeypatch.setattr("src.district_bot._find_matching_showtimes", fake_shows)
        monkeypatch.setattr("src.district_bot._extract_and_score_seats", fake_seats)
        monkeypatch.setattr("src.district_bot._proceed_to_checkout_stop", fake_proceed)
        monkeypatch.setattr("src.district_bot.extract_checkout_hold_seconds", fake_extract_hold)
        monkeypatch.setattr("src.district_bot._monitor_checkout_hold", fake_monitor)
        monkeypatch.setattr("src.district_bot.send_ntfy", fake_send)

        res = asyncio.run(run_booking_loop(cfg, wait_on_lock=True))
        assert res.success is False
        assert "Hold expired" in res.reason
        assert len(ntfy_calls) == 1
        assert "SEAT LOCKED" in ntfy_calls[0]

    def test_http_403_429_triggers_captcha_alert_and_checkout_failure_distinction(
        self, monkeypatch, tmp_path: Path
    ) -> None:
        from src.matcher import MatchedShowtime, ShowtimeCandidate
        from src.seat_scorer import SeatSelectionResult

        cfg = load_config(mode="demo")
        cfg.browser.profile_dir = str(tmp_path / "ff4")
        cfg.browser.headless = True
        cfg.safety.save_screenshots = False

        class BlockPage:
            url = cfg.target.direct_movie_url or "https://www.district.in/movies/dune-MV207332"

            def set_default_navigation_timeout(self, _ms: int) -> None:
                pass

            def set_default_timeout(self, _ms: int) -> None:
                pass

            async def goto(self, url: str, **_kw):
                self.url = url
                return type("Resp", (), {"status": 429})()

            async def evaluate(self, _script: str):
                return None

        class BlockContext:
            pages = [BlockPage()]

            async def close(self) -> None:
                pass

        class FakePW:
            async def __aenter__(self):
                return object()

            async def __aexit__(self, *_a):
                pass

        alerts: list[str] = []

        async def fake_send(payload) -> bool:
            alerts.append(payload.headers["Title"])
            return True

        async def fake_launch(*_a, **_kw):
            return BlockContext()

        monkeypatch.setattr("src.district_bot.async_playwright", lambda: FakePW())
        monkeypatch.setattr("src.district_bot._launch_firefox_context", fake_launch)
        monkeypatch.setattr("src.district_bot.send_ntfy", fake_send)

        transient_res = asyncio.run(run_booking_loop(cfg, once=True))
        assert transient_res.success is False
        assert "HTTP 429" in transient_res.reason
        assert not any("CAPTCHA" in t for t in alerts)

        # OTP login failure sends LOGIN REQUIRED (not CAPTCHA); seat-taken retries next cycle when not once
        class ProceedFailPage(BlockPage):
            def __init__(self) -> None:
                self.url = cfg.target.direct_movie_url or "https://www.district.in/movies/dune-MV207332"

            def locator(self, _sel: str):
                loc = type("Loc", (), {})()
                loc.first = loc
                async def _noop():
                    pass
                loc.scroll_into_view_if_needed = _noop
                loc.click = _noop
                return loc

            async def wait_for_selector(self, _sel: str, timeout: int = 8000) -> None:
                pass

            async def evaluate(self, script: str):
                if "edgesuite" in script:
                    return None
                if "rate_limit" in script:
                    return {"rate_limit": False, "empty_hydration": False}
                if "data-bot-date-idx" in script:
                    return [{"dom_idx": 0, "text": "Sun 20 Dec", "href": "", "is_active": True}]
                if "document.querySelector('h1')" in script:
                    return "Dune: Part Three"
                return ""

            async def goto(self, url: str, **_kw):
                self.url = url
                return type("Resp", (), {"status": 200})()

        class ProceedFailContext:
            pages = [ProceedFailPage()]

            async def close(self) -> None:
                pass

        async def fake_launch_pf(*_a, **_kw):
            return ProceedFailContext()

        async def fake_shows(_p, _c):
            return [
                MatchedShowtime(
                    ShowtimeCandidate("11:00 PM", "IMAX 2D", "PVR Palazzo", "11:00 PM", True, 0),
                    1380,
                    0,
                    True,
                )
            ]

        async def fake_seats(_p, _c):
            seat = RawSeat("bot-seat-1", "H10", 100, 100, 30, 30, True, "H", "ELITE", "")
            return SeatSelectionResult(
                ScoredSeat(seat, 1, "middle_center", 0.55, 0.5, 500.0), [], 10, 5, 0, 0, "bottom"
            )

        monkeypatch.setattr("src.district_bot._launch_firefox_context", fake_launch_pf)
        monkeypatch.setattr("src.district_bot._find_matching_showtimes", fake_shows)
        monkeypatch.setattr("src.district_bot._extract_and_score_seats", fake_seats)

        async def fake_sleep(_s: float) -> None:
            pass

        monkeypatch.setattr("src.district_bot.asyncio.sleep", fake_sleep)

        # Case A: OTP login requested
        alerts.clear()
        async def fake_proceed_otp(_p, _c):
            return False, "District requested OTP login at Proceed (run --login to refresh ./ff_profile)."
        monkeypatch.setattr("src.district_bot._proceed_to_checkout_stop", fake_proceed_otp)
        otp_res = asyncio.run(run_booking_loop(cfg, once=True))
        assert otp_res.success is False
        assert alerts == ["LOGIN REQUIRED (DEMO)"]

        # Case B: Seat taken retries on next cycle when not once (no CAPTCHA alert!)
        alerts.clear()
        proceed_calls = {"n": 0}
        async def fake_proceed_taken(page, _c):
            proceed_calls["n"] += 1
            if proceed_calls["n"] == 1:
                return False, "Seat selection rejected by District: seat no longer available"
            page.url = "https://www.district.in/checkout/ok"
            return True, "Seat locked at checkout/payment screen."
        monkeypatch.setattr("src.district_bot._proceed_to_checkout_stop", fake_proceed_taken)
        retry_res = asyncio.run(run_booking_loop(cfg, once=False, wait_on_lock=False))
        assert retry_res.success is True
        assert proceed_calls["n"] == 2
        assert all("CAPTCHA" not in t for t in alerts)

    def test_multi_showtime_fallback_on_no_acceptable_seats(self, monkeypatch, tmp_path: Path) -> None:
        from src.matcher import MatchedShowtime, ShowtimeCandidate
        from src.seat_scorer import SeatSelectionResult

        cfg = load_config(mode="demo")
        cfg.browser.profile_dir = str(tmp_path / "ff_fb")
        cfg.browser.headless = True
        cfg.safety.save_screenshots = False

        def _make_empty_seats() -> SeatSelectionResult:
            return SeatSelectionResult(None, [], 20, 0, 0, 0, "bottom")

        def _make_winner_seats(label: str) -> SeatSelectionResult:
            seat = RawSeat("bot-seat-1", label, 100, 100, 30, 30, True, "H", "ELITE", "")
            return SeatSelectionResult(
                ScoredSeat(seat, 1, "middle_center", 0.55, 0.5, 500.0), [], 20, 5, 0, 0, "bottom"
            )

        def _make_show_list(shows: list[ShowtimeCandidate]) -> list[MatchedShowtime]:
            return [MatchedShowtime(c, 780 + i * 15, i * 15, i == 0) for i, c in enumerate(shows)]

        def _run_scenario(shows: list[ShowtimeCandidate], seat_map: dict[str, SeatSelectionResult]):
            visited: list[str] = []
            seat_calls: list[str] = []

            class FallbackPage:
                def __init__(self) -> None:
                    self.url = cfg.target.direct_movie_url or "https://www.district.in/movies/dune-MV207332"

                def set_default_navigation_timeout(self, _ms: int) -> None:
                    pass

                def set_default_timeout(self, _ms: int) -> None:
                    pass

                def locator(self, sel: str):
                    page_ref = self

                    class _Loc:
                        first = None

                        def __init__(self) -> None:
                            self.first = self

                        async def scroll_into_view_if_needed(self) -> None:
                            pass

                        async def click(self) -> None:
                            if "data-bot-show-idx" in sel:
                                idx_str = sel.split('"')[1]
                                target = shows[int(idx_str)]
                                page_ref.url = f"https://www.district.in/seat-layout/{idx_str}"
                                visited.append(f"click:{target.time_text}")

                    return _Loc()

                async def goto(self, url: str, **_kw):
                    self.url = url
                    visited.append(f"goto:{url}")
                    return type("Resp", (), {"status": 200})()

                async def wait_for_selector(self, _sel: str, timeout: int = 8000) -> None:
                    pass

                async def evaluate(self, script: str):
                    if "edgesuite" in script:
                        return None
                    if "rate_limit" in script:
                        return {"rate_limit": False, "empty_hydration": False}
                    if "data-bot-date-idx" in script:
                        return [{"dom_idx": 0, "text": "Sun 20 Dec", "href": "", "is_active": True}]
                    if "document.querySelector('h1')" in script:
                        return "Dune: Part Three"
                    return ""

            class FakeCtx:
                def __init__(self) -> None:
                    self.pages = [FallbackPage()]

                async def close(self) -> None:
                    pass

            class FakePW:
                async def __aenter__(self):
                    return object()

                async def __aexit__(self, *_a):
                    pass

            async def fake_launch(*_a, **_kw):
                return FakeCtx()

            async def fake_shows(_p, _c):
                return _make_show_list(shows)

            async def fake_seats(page, _c):
                seat_calls.append(page.url)
                return seat_map[page.url]

            async def fake_proceed(page, _c):
                page.url = "https://www.district.in/checkout/fb-ok"
                return True, "Seat locked"

            async def fake_extract_hold(_p):
                return None

            async def fake_send(_p) -> bool:
                return True

            monkeypatch.setattr("src.district_bot.async_playwright", lambda: FakePW())
            monkeypatch.setattr("src.district_bot._launch_firefox_context", fake_launch)
            monkeypatch.setattr("src.district_bot._find_matching_showtimes", fake_shows)
            monkeypatch.setattr("src.district_bot._extract_and_score_seats", fake_seats)
            monkeypatch.setattr("src.district_bot._proceed_to_checkout_stop", fake_proceed)
            monkeypatch.setattr("src.district_bot.extract_checkout_hold_seconds", fake_extract_hold)
            monkeypatch.setattr("src.district_bot.send_ntfy", fake_send)

            res = asyncio.run(run_booking_loop(cfg, once=True, wait_on_lock=False))
            return res, visited, seat_calls

        # Case A: [0] empty, [1] insecure external href (skipped), [2] valid https relative href wins!
        shows_a = [
            ShowtimeCandidate("1:00 PM", "IMAX 2D", "PVR Palazzo", "1:00 PM", True, 0, href="/seat-layout/0"),
            ShowtimeCandidate("1:15 PM", "IMAX 2D", "PVR Palazzo", "1:15 PM", True, 1, href="http://evil.example/seat-layout/1"),
            ShowtimeCandidate("1:30 PM", "IMAX 2D", "PVR Palazzo", "1:30 PM", True, 2, href="/seat-layout/2"),
            ShowtimeCandidate("1:45 PM", "IMAX 2D", "PVR Palazzo", "1:45 PM", True, 3, href="/seat-layout/3"),
        ]
        res_a, visited_a, calls_a = _run_scenario(
            shows_a,
            {
                "https://www.district.in/seat-layout/0": _make_empty_seats(),
                "https://www.district.in/seat-layout/2": _make_winner_seats("H12"),
            },
        )
        assert res_a.success is True
        assert res_a.showtime == "1:30 PM"
        assert res_a.seat_label == "H12"
        assert not any("evil.example" in v for v in visited_a)
        assert calls_a == ["https://www.district.in/seat-layout/0", "https://www.district.in/seat-layout/2"]

        # Case B: Button-only fallback (href=None) reloads movie_url and picks show[1]
        shows_b = [
            ShowtimeCandidate("1:00 PM", "IMAX 2D", "PVR Palazzo", "1:00 PM", True, 0, href=None),
            ShowtimeCandidate("1:15 PM", "IMAX 2D", "PVR Palazzo", "1:15 PM", True, 1, href=None),
        ]
        res_b, visited_b, calls_b = _run_scenario(
            shows_b,
            {
                "https://www.district.in/seat-layout/0": _make_empty_seats(),
                "https://www.district.in/seat-layout/1": _make_winner_seats("F10"),
            },
        )
        assert res_b.success is True
        assert res_b.showtime == "1:15 PM"
        assert res_b.seat_label == "F10"
        assert "click:1:00 PM" in visited_b and "click:1:15 PM" in visited_b
        assert len(calls_b) == 2

        # Case C: 4 shows all empty -> tries ONLY ranked_shows[:3]
        shows_c = [
            ShowtimeCandidate(f"1:{i*15:02d} PM", "IMAX 2D", "PVR Palazzo", "open", True, i, href=f"/seat-layout/{i}")
            for i in range(4)
        ]
        res_c, _visited_c, calls_c = _run_scenario(
            shows_c,
            {f"https://www.district.in/seat-layout/{i}": _make_empty_seats() for i in range(4)},
        )
        assert res_c.success is False
        assert calls_c == [
            "https://www.district.in/seat-layout/0",
            "https://www.district.in/seat-layout/1",
            "https://www.district.in/seat-layout/2",
        ]

    def test_javascript_showtime_anchor_clicked_and_locks_seat(self, monkeypatch, tmp_path: Path) -> None:
        from src.matcher import MatchedShowtime, ShowtimeCandidate
        from src.seat_scorer import SeatSelectionResult

        cfg = load_config(mode="demo")
        cfg.browser.profile_dir = str(tmp_path / "ff_js_href")
        cfg.browser.headless = True
        cfg.safety.save_screenshots = False

        def _run_with_href(href: str, expected_lock: bool):
            clicked: list[str] = []
            seat = RawSeat("bot-seat-1", "H10", 100, 100, 30, 30, True, "H", "ELITE", "")
            cand = ShowtimeCandidate("1:00 PM", "IMAX 2D", "PVR Palazzo", "1:00 PM", True, 0, href=href)

            class JsHrefPage:
                def __init__(self) -> None:
                    self.url = cfg.target.direct_movie_url or "https://www.district.in/movies/dune-MV207332"

                def set_default_navigation_timeout(self, _ms: int) -> None:
                    pass

                def set_default_timeout(self, _ms: int) -> None:
                    pass

                def locator(self, sel: str):
                    page_ref = self

                    class _Loc:
                        def __init__(self) -> None:
                            self.first = self

                        async def scroll_into_view_if_needed(self) -> None:
                            pass

                        async def click(self) -> None:
                            clicked.append(sel)
                            if "data-bot-show-idx" in sel:
                                page_ref.url = "https://www.district.in/seat-layout/js-0"

                    return _Loc()

                async def goto(self, url: str, **_kw):
                    self.url = url
                    return type("Resp", (), {"status": 200})()

                async def wait_for_selector(self, _sel: str, timeout: int = 8000) -> None:
                    pass

                async def evaluate(self, script: str):
                    if "edgesuite" in script:
                        return None
                    if "rate_limit" in script:
                        return {"rate_limit": False, "empty_hydration": False}
                    if "data-bot-date-idx" in script:
                        return [{"dom_idx": 0, "text": "Sun 20 Dec", "href": "", "is_active": True}]
                    if "document.querySelector('h1')" in script:
                        return "Dune: Part Three"
                    return ""

            class FakeCtx:
                def __init__(self) -> None:
                    self.pages = [JsHrefPage()]

                async def close(self) -> None:
                    pass

            class FakePW:
                async def __aenter__(self):
                    return object()

                async def __aexit__(self, *_a):
                    pass

            async def fake_launch(*_a, **_kw):
                return FakeCtx()

            async def fake_shows(_p, _c):
                return [MatchedShowtime(cand, 780, 0, True)]

            async def fake_seats(_p, _c):
                return SeatSelectionResult(
                    ScoredSeat(seat, 1, "middle_center", 0.55, 0.5, 500.0), [], 10, 5, 0, 0, "bottom"
                )

            async def fake_proceed(page, _c):
                page.url = "https://www.district.in/checkout/js-ok"
                return True, "Seat locked at checkout/payment screen."

            async def fake_extract_hold(_p):
                return 474

            async def fake_send(_p) -> bool:
                return True

            monkeypatch.setattr("src.district_bot.async_playwright", lambda: FakePW())
            monkeypatch.setattr("src.district_bot._launch_firefox_context", fake_launch)
            monkeypatch.setattr("src.district_bot._find_matching_showtimes", fake_shows)
            monkeypatch.setattr("src.district_bot._extract_and_score_seats", fake_seats)
            monkeypatch.setattr("src.district_bot._proceed_to_checkout_stop", fake_proceed)
            monkeypatch.setattr("src.district_bot.extract_checkout_hold_seconds", fake_extract_hold)
            monkeypatch.setattr("src.district_bot.send_ntfy", fake_send)

            res = asyncio.run(run_booking_loop(cfg, once=True, wait_on_lock=False))
            assert res.success is expected_lock
            return res, clicked

        for pseudo_href in ("javascript:void(0)", "JAVASCRIPT:void(0)", "data:text/plain,noop", "VBScript:msgbox(1)"):
            res, clicked = _run_with_href(pseudo_href, expected_lock=True)
            assert res.seat_label == "H10"
            assert '[data-bot-show-idx="0"]' in clicked

        _res_evil, clicked_evil = _run_with_href("https://evil.example/seat-layout/0", expected_lock=False)
        assert not any("data-bot-show-idx" in s for s in clicked_evil)

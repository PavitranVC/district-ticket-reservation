from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone

import pytest

from src.district_bot import is_browser_closed_error
from src.seat_timeline import SeatTimelineStore

IST = timezone(timedelta(hours=5, minutes=30))


def _ms(dt: datetime) -> int:
    return int(dt.timestamp() * 1000)


def test_conftest_clears_sensitive_env_vars():
    for name in (
        "NTFY_TOPIC",
        "NTFY_AUTH_TOKEN",
        "SIGNAL_NUMBER",
        "WHATSAPP_BRIDGE_URL",
        "AUTH_KEY",
        "REMOTE_PIN",
    ):
        assert name not in os.environ
    assert "isolated_test_vault.dpapi" in os.environ["DISTRICT_VAULT_PATH"]
    assert os.environ["DISTRICT_LOG_DIR"].endswith("logs")


def test_is_browser_closed_error_detects_message_and_page_state():
    assert is_browser_closed_error(RuntimeError("Target page, context or browser has been closed"))
    assert is_browser_closed_error(RuntimeError("playwright connection closed"))
    assert not is_browser_closed_error(RuntimeError("Timeout waiting for selector"))

    class _ClosedPage:
        def is_closed(self) -> bool:
            return True

    assert is_browser_closed_error(RuntimeError("generic"), page=_ClosedPage())


def test_fetch_log_persists_non_target_budget_across_reopen(tmp_path):
    db_path = tmp_path / "seat.db"
    now = datetime(2026, 12, 27, 10, 0, tzinfo=IST)
    now_ms = _ms(now)

    with SeatTimelineStore(db_path) as store:
        for i in range(6):
            store.record_fetch(f"other-{i}", is_target=False, fetched_at_ms=now_ms - i * 1000)
        store.record_fetch("target-show", is_target=True, fetched_at_ms=now_ms)
        assert store.count_recent_non_target_fetches(now_ms) == 6
        assert store.count_recent_fetches(now_ms) == 7

    # Reopen simulates a tracker restart — count must persist.
    with SeatTimelineStore(db_path) as store:
        assert store.count_recent_non_target_fetches(now_ms) == 6


def test_get_resume_state_ignores_removed_and_sold_out_shows(tmp_path):
    db_path = tmp_path / "seat.db"
    now = datetime(2026, 12, 27, 10, 0, tzinfo=IST)
    now_ms = _ms(now)

    with SeatTimelineStore(db_path) as store:
        # Insert a show that later leaves the page.
        store.record_snapshot(
            show_key="removed-show",
            theatre_name="Palazzo",
            movie_name="Dune",
            format_label="IMAX",
            show_date="2026-12-27",
            show_time="1:05 PM",
            raw_seats=[{"seat_id": "E10", "row_label": "E", "seat_number": 10, "status": "open"}],
            captured_at_ms=now_ms - 600_000,
        )
        active = [
            {
                "show_key": "sold-out-show",
                "theatre_name": "Palazzo",
                "movie_name": "Dune",
                "format_label": "IMAX",
                "show_date": "2026-12-27",
                "show_time": "4:00 PM",
                "is_available": "0",
                "status": "SOLD_OUT",
            }
        ]
        rs = store.get_resume_state(now_ms, active_shows=active)
        assert rs["next_due_in_ms"] is None


def test_get_resume_state_respects_per_show_failure_backoff(tmp_path):
    db_path = tmp_path / "seat.db"
    now = datetime(2026, 12, 27, 10, 0, tzinfo=IST)
    now_ms = _ms(now)

    with SeatTimelineStore(db_path) as store:
        active = [
            {
                "show_key": "failing-show",
                "theatre_name": "Palazzo",
                "movie_name": "Dune",
                "format_label": "IMAX",
                "show_date": "2026-12-27",
                "show_time": "1:05 PM",
                "is_available": "1",
                "status": "OPEN",
            }
        ]
        backoff_until = now_ms + 300_000
        rs = store.get_resume_state(
            now_ms,
            active_shows=active,
            failure_backoff_until_ms={"failing-show": backoff_until},
        )
        assert rs["next_due_in_ms"] == 300_000


def _make_test_config():
    from src.config import BotConfig, TargetConfig

    return BotConfig(mode="demo", target=TargetConfig(movie_names=["Dune"]))


def test_monitor_checkout_hold_raises_on_browser_closed_evaluate(monkeypatch):
    import asyncio
    from src import district_bot as db

    async def _no_sleep(_s: float) -> None:
        return None

    async def _no_captcha(_page, _cfg) -> bool:
        return False

    monkeypatch.setattr(db.asyncio, "sleep", _no_sleep)
    monkeypatch.setattr(db, "_handle_captcha_if_present", _no_captcha)

    class _FakePage:
        url = "https://www.district.in/checkout"

        def is_closed(self) -> bool:
            return False

        async def evaluate(self, _script: str):
            raise RuntimeError("Target page, context or browser has been closed")

    with pytest.raises(RuntimeError, match="closed"):
        asyncio.run(
            db._monitor_checkout_hold(
                _FakePage(),
                _make_test_config(),
                initial_checkout_url="https://www.district.in/checkout",
                hold_deadline_seconds=60,
                meta={"seat_label": "E10", "showtime": "7:00 PM"},
            )
        )


def test_monitor_checkout_hold_raises_when_page_closed_after_sleep(monkeypatch):
    import asyncio
    from src import district_bot as db

    class _FakePage:
        url = "https://www.district.in/checkout"
        _closed = False

        def is_closed(self) -> bool:
            return self._closed

    page = _FakePage()

    async def _close_during_sleep(_s: float) -> None:
        page._closed = True

    monkeypatch.setattr(db.asyncio, "sleep", _close_during_sleep)

    with pytest.raises(RuntimeError, match="closed"):
        asyncio.run(
            db._monitor_checkout_hold(
                page,
                _make_test_config(),
                initial_checkout_url="https://www.district.in/checkout",
                hold_deadline_seconds=60,
                meta={"seat_label": "E10", "showtime": "7:00 PM"},
            )
        )


def _patch_booking_loop_to_checkout(monkeypatch, *, closed_exc: Exception):
    """Minimal harness that drives real run_booking_loop straight to _proceed_to_checkout_stop."""
    from types import SimpleNamespace
    from src import district_bot as db

    cfg = _make_test_config()
    cfg.target.preferred_time = "7:00 PM"
    cfg.polling.auto_rebook_on_expire = True
    cfg.polling.max_attempts = 3

    class _FakeLocator:
        @property
        def first(self):
            return self

        async def scroll_into_view_if_needed(self):
            return None

        async def click(self):
            return None

        async def inner_text(self, *_a, **_kw):
            return "Dune"

        async def count(self):
            return 1

    class _FakePage:
        url = "https://www.district.in/movies/dune"

        def is_closed(self) -> bool:
            return False

        def locator(self, *_a, **_kw):
            return _FakeLocator()

        async def goto(self, *_a, **_kw):
            return SimpleNamespace(status=200)

        async def reload(self, *_a, **_kw):
            return SimpleNamespace(status=200)

        async def inner_text(self, *_a, **_kw):
            return "Dune"

        async def evaluate(self, *_a, **_kw):
            return ""

        async def wait_for_load_state(self, *_a, **_kw):
            return None

    class _FakeContext:
        async def close(self):
            return None

    class _FakePW:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            return False

    fake_page = _FakePage()
    fake_ctx = _FakeContext()
    launch_calls = 0
    notifications = []

    async def _launch(_p, _cfg):
        nonlocal launch_calls
        launch_calls += 1
        return fake_ctx

    async def _get_page(_ctx, _cfg):
        return fake_page

    async def _no_op(*_a, **_kw):
        return None

    async def _no_captcha(*_a, **_kw):
        return False

    async def _dispatch(_cfg, payload):
        notifications.append(payload)

    async def _extract_hold(_page):
        return 300

    async def _discover_movie(*_a, **_kw):
        return "https://www.district.in/movies/dune"

    async def _ensure_date(*_a, **_kw):
        return True, "2026-12-27"

    async def _find_shows(*_a, **_kw):
        cand = SimpleNamespace(
            theatre_name="Palazzo",
            time_text="7:00 PM",
            format_text="IMAX",
            dom_index=0,
            href="",
        )
        return [SimpleNamespace(candidate=cand, delta_minutes=0)]

    async def _extract_score_seats(*_a, **_kw):
        seat = SimpleNamespace(
            label="E10",
            row_label="E",
            seat_number=10,
            tier_label="Prime",
            dom_id="E10",
        )
        winner = SimpleNamespace(
            seat=seat,
            zone_name="center",
            priority_tier=1,
            row_ratio=0.5,
            col_ratio=0.5,
            score=100.0,
        )
        return SimpleNamespace(
            winner=winner,
            available_seats_seen=1,
            excluded_tier_count=0,
            excluded_wall_count=0,
        )

    async def _checkout_ok(*_a, **_kw):
        return True, "Stopped at checkout"

    monkeypatch.setattr(db, "async_playwright", lambda: _FakePW())
    monkeypatch.setattr(db, "_launch_firefox_context", _launch)
    monkeypatch.setattr(db, "_get_primary_page", _get_page)
    monkeypatch.setattr(db, "_wait_for_dom_event", _no_op)
    monkeypatch.setattr(db, "_handle_optional_seat_count_prompt", _no_op)
    monkeypatch.setattr(db, "_handle_captcha_if_present", _no_captcha)
    monkeypatch.setattr(db, "_dispatch_notifications", _dispatch)
    monkeypatch.setattr(db, "extract_checkout_hold_seconds", _extract_hold)
    monkeypatch.setattr(db, "_discover_movie_url", _discover_movie)
    monkeypatch.setattr(db, "_ensure_target_date_selected", _ensure_date)
    monkeypatch.setattr(db, "_find_matching_showtimes", _find_shows)
    monkeypatch.setattr(db, "_extract_and_score_seats", _extract_score_seats)
    monkeypatch.setattr(db, "_proceed_to_checkout_stop", _checkout_ok)
    monkeypatch.setattr(db.asyncio, "sleep", _no_op)

    return db, cfg, notifications, lambda: launch_calls


def test_run_booking_loop_crash_right_after_checkout_alerts_and_stops(monkeypatch):
    import asyncio
    closed_exc = RuntimeError("Target page, context or browser has been closed")
    db, cfg, notifications, get_launches = _patch_booking_loop_to_checkout(monkeypatch, closed_exc=closed_exc)

    async def _crash_shot(_page, _cfg, label: str):
        if label == "checkout_locked":
            raise closed_exc
        return ""

    monkeypatch.setattr(db, "_save_screenshot", _crash_shot)

    res = asyncio.run(db.run_booking_loop(cfg, wait_on_lock=True))
    assert res.success is False
    assert "seat was held" in res.reason.lower()
    assert get_launches() == 1
    assert any("urgent" in str(n.priority).lower() for n in notifications)
    assert any("held" in str(n.body).lower() for n in notifications)


def test_run_booking_loop_crash_during_hold_monitor_alerts_and_stops(monkeypatch):
    import asyncio
    closed_exc = RuntimeError("Target page, context or browser has been closed")
    db, cfg, notifications, get_launches = _patch_booking_loop_to_checkout(monkeypatch, closed_exc=closed_exc)

    async def _ok_shot(_page, _cfg, _label: str):
        return ""

    async def _crash_monitor(*_a, **_kw):
        raise closed_exc

    monkeypatch.setattr(db, "_save_screenshot", _ok_shot)
    monkeypatch.setattr(db, "_monitor_checkout_hold", _crash_monitor)

    res = asyncio.run(db.run_booking_loop(cfg, wait_on_lock=True))
    assert res.success is False
    assert "seat was held" in res.reason.lower()
    assert get_launches() == 1
    assert any("urgent" in str(n.priority).lower() for n in notifications)


def test_run_booking_loop_crash_after_expiry_relaunches(monkeypatch):
    import asyncio
    closed_exc = RuntimeError("Target page, context or browser has been closed")
    db, cfg, notifications, get_launches = _patch_booking_loop_to_checkout(monkeypatch, closed_exc=closed_exc)
    crashed_once = False

    async def _shot_crash_on_expired(_page, _cfg, label: str):
        nonlocal crashed_once
        if label == "hold_expired" and not crashed_once:
            crashed_once = True
            raise closed_exc
        return ""

    async def _expired_monitor(*_a, **_kw):
        return "EXPIRED", "Seat hold timer deadline expired", "https://www.district.in/checkout"

    monkeypatch.setattr(db, "_save_screenshot", _shot_crash_on_expired)
    monkeypatch.setattr(db, "_monitor_checkout_hold", _expired_monitor)

    calls = 0

    async def _date_then_stop(*_a, **_kw):
        nonlocal calls
        calls += 1
        if calls >= 2:
            raise KeyboardInterrupt()
        return True, "2026-12-27"

    monkeypatch.setattr(db, "_ensure_target_date_selected", _date_then_stop)

    with pytest.raises(KeyboardInterrupt):
        asyncio.run(db.run_booking_loop(cfg, wait_on_lock=True))

    assert get_launches() == 2
    assert any("attempting relaunch" in str(n.body).lower() for n in notifications)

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

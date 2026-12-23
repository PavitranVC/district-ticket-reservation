"""Tests for Task 3: multi-movie sweep, shared budgets, block backoff, and group alerts."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from src.config import BotConfig, NotificationConfig, TargetConfig
from src.multi_sweep import (
    CRASH_ALERT_COOLDOWN_MS,
    MULTI_FIREFOX_PROFILE_DIR,
    MultiSweepRunner,
    build_entry_seat_alert_payload,
    find_matching_seat_groups,
    matches_watchlist_entry,
    send_entry_seat_alert_if_eligible,
)
from src.pattern_tracker import IST, _CaptchaBlockError
from src.run_catalog import (
    BLOCK_BACKOFF_SEQUENCE_MS,
    HALF_SPEED_DURATION_MS,
    HEALTH_BLOCKED,
    USER_CHOICE_ACTIVE,
    USER_CHOICE_ARCHIVED,
    RunCatalog,
)
from src.scan_planner import (
    HOUR_MS,
    MAX_SEAT_READS_PER_HOUR,
    MAX_TOTAL_PAGE_LOADS_PER_HOUR,
    SCAN_MODES,
)
from src.seat_timeline import PRIME_REOPEN_COOLDOWN_MS, SeatTimelineStore, build_show_key
from src.watchlist import WatchlistEntry, build_watchlist_entry


BASE_TIME = datetime(2026, 12, 24, 9, 0, tzinfo=IST)
BASE_MS = int(BASE_TIME.timestamp() * 1000)


class FakeClock:
    def __init__(self, start_ms: int = BASE_MS) -> None:
        self.now_ms = int(start_ms)

    def __call__(self) -> int:
        return self.now_ms

    def advance_ms(self, delta_ms: int) -> int:
        self.now_ms += int(delta_ms)
        return self.now_ms

    def advance_minutes(self, minutes: float) -> int:
        return self.advance_ms(int(round(minutes * 60_000)))


def _make_cfg() -> BotConfig:
    return BotConfig(
        mode="monitor",
        target=TargetConfig(movie_names=["Test Movie"]),
        notifications=NotificationConfig(
            ntfy_topic="test-topic-multi-sweep-12345",
            notify_on_captcha=True,
        ),
    )


def _make_seats(
    row: str = "H",
    open_cols: set[int] | None = None,
    count: int = 10,
    tier: str = "Prime",
) -> list[dict[str, Any]]:
    open_set = open_cols or set()
    seats: list[dict[str, Any]] = []
    for col in range(1, count + 1):
        seats.append(
            {
                "id": f"{row}{col}",
                "label": f"{row}{col}",
                "row_label": row,
                "col": col,
                "tier_label": tier,
                "is_available": col in open_set,
                "x": col * 24,
                "y": 100,
                "w": 20,
                "h": 20,
            }
        )
    return seats


def _make_entry(
    catalog: RunCatalog,
    *,
    movie_id: str,
    slug: str,
    title: str,
    city: str = "chennai",
    theatres: tuple[str, ...] = ("PVR Palazzo",),
    formats: tuple[str, ...] = ("IMAX 2D",),
    dates: tuple[str, ...] = ("2026-12-26", "2026-12-27"),
    weekdays: tuple[str, ...] = (),
    time_range: dict[str, str] | None = None,
    wanted_rows: tuple[str, ...] = ("H", "F"),
    seat_number_range: dict[str, int] | None = None,
    seats_together: int = 2,
    alert_style: str = "silent",
    must_have_show: str | None = None,
    suffix: str | None = None,
) -> tuple[Any, WatchlistEntry]:
    link = f"https://www.district.in/movies/{slug}-movie-tickets-in-{city}-MV{movie_id}"
    run = catalog.create_run(
        title=title,
        link=link,
        user_choice=USER_CHOICE_ACTIVE,
        suffix=suffix,
        now_ms=BASE_MS,
    )
    entry = build_watchlist_entry(
        link=link,
        run_id=run.run_id,
        title=title,
        chosen_theatres=theatres,
        formats=formats,
        dates=dates,
        weekdays=weekdays,
        time_range=time_range or {"start": "10:00", "end": "23:00"},
        wanted_rows=wanted_rows,
        seat_number_range=seat_number_range or {"min": 1, "max": 10},
        seats_together=seats_together,
        alert_style=alert_style,
        must_have_show=must_have_show,
    )
    return run, entry


def _make_show(
    entry: WatchlistEntry,
    *,
    theatre: str = "PVR Palazzo",
    show_date: str = "2026-12-26",
    show_time: str = "19:00",
    format_label: str = "IMAX 2D",
    idx: int = 1,
) -> dict[str, Any]:
    sk = build_show_key(entry.title, theatre, show_date, show_time, format_label)
    return {
        "show_key": sk,
        "theatre_name": theatre,
        "movie_name": entry.title,
        "format_label": format_label,
        "show_date": show_date,
        "show_time": show_time,
        "seat_url": f"https://www.district.in/movies/seat-layout/{entry.run_id}/{idx}",
        "is_available": "1",
    }


def _max_rolling_1h(timestamps_ms: list[int]) -> int:
    if not timestamps_ms:
        return 0
    ordered = sorted(timestamps_ms)
    best = 0
    left = 0
    for right, ts in enumerate(ordered):
        while ts - ordered[left] >= HOUR_MS:
            left += 1
        best = max(best, right - left + 1)
    return best


def test_gitignore_includes_multi_firefox_profile() -> None:
    repo_root = Path(__file__).resolve().parent.parent
    gitignore_text = (repo_root / ".gitignore").read_text(encoding="utf-8")
    lines = [line.strip() for line in gitignore_text.splitlines() if not line.strip().startswith("#")]
    assert MULTI_FIREFOX_PROFILE_DIR == "ff_profile_multi"
    assert any(line.rstrip("/") == MULTI_FIREFOX_PROFILE_DIR for line in lines)


def test_watchlist_filter_exact_theatre_format_dates_weekdays_time_range(tmp_path: Path) -> None:
    with RunCatalog(tmp_path / "catalog.db") as catalog:
        _run, entry = _make_entry(
            catalog,
            movie_id="1001",
            slug="interstellar",
            title="Interstellar",
            theatres=("PVR Palazzo",),
            formats=("IMAX 2D",),
            dates=("2026-12-26",),
            weekdays=("Sun",),
            time_range={"start": "18:00", "end": "21:30"},
        )

    assert matches_watchlist_entry(
        {"theatre_name": "PVR Palazzo", "format_label": "IMAX 2D", "show_date": "2026-12-26", "show_time": "7:00 PM"},
        entry,
    )
    # Weekday match (2026-12-27 is Sunday)
    assert matches_watchlist_entry(
        {"theatre_name": "pvr palazzo", "format_label": "IMAX 2D", "show_date": "2026-12-27", "show_time": "21:30"},
        entry,
    )
    # Reject substring theatre match
    assert not matches_watchlist_entry(
        {"theatre_name": "PVR Palazzo Annex", "format_label": "IMAX 2D", "show_date": "2026-12-26", "show_time": "19:00"},
        entry,
    )
    # Reject wrong format
    assert not matches_watchlist_entry(
        {"theatre_name": "PVR Palazzo", "format_label": "2D", "show_date": "2026-12-26", "show_time": "19:00"},
        entry,
    )
    # Reject wrong date/weekday
    assert not matches_watchlist_entry(
        {"theatre_name": "PVR Palazzo", "format_label": "IMAX 2D", "show_date": "2026-12-28", "show_time": "19:00"},
        entry,
    )
    # Reject outside time_range
    assert not matches_watchlist_entry(
        {"theatre_name": "PVR Palazzo", "format_label": "IMAX 2D", "show_date": "2026-12-26", "show_time": "21:31"},
        entry,
    )


@pytest.mark.parametrize(
    "mode_slug,movie_count,shows_per_movie",
    [
        ("more_snapshots", 1, 8),
        ("balanced", 2, 8),
        ("more_movies", 4, 10),
    ],
)
def test_all_modes_stay_under_both_limits_and_never_starve_over_24h(
    tmp_path: Path,
    mode_slug: str,
    movie_count: int,
    shows_per_movie: int,
) -> None:
    clock = FakeClock()
    mode = SCAN_MODES[mode_slug]
    seat_read_ts: list[int] = []
    total_load_ts: list[int] = []
    reads_by_show: dict[tuple[str, str], int] = {}

    with RunCatalog(tmp_path / "catalog.db") as catalog:
        entries: list[WatchlistEntry] = []
        shows_by_run: dict[str, list[dict[str, Any]]] = {}
        all_show_keys: set[tuple[str, str]] = set()
        for m in range(movie_count):
            _run, entry = _make_entry(
                catalog,
                movie_id=str(2000 + m),
                slug=f"movie-{m}",
                title=f"Movie {m}",
                dates=("2026-12-26", "2026-12-27", "2026-12-28"),
                time_range={"start": "09:00", "end": "23:59"},
                alert_style="off",
                suffix=f"m{m}",
            )
            entries.append(entry)
            run_shows: list[dict[str, Any]] = []
            for s in range(shows_per_movie):
                hour = 10 + (s % 12)
                show_date = "2026-12-26" if s < 6 else "2026-12-27"
                show = _make_show(
                    entry,
                    show_date=show_date,
                    show_time=f"{hour:02d}:{(s * 5) % 60:02d}",
                    idx=s + 1,
                )
                run_shows.append(show)
                all_show_keys.add((entry.run_id, show["show_key"]))
            shows_by_run[entry.run_id] = run_shows

        async def movie_loader(entry: WatchlistEntry, ts: int) -> tuple[str, list[dict[str, Any]]]:
            total_load_ts.append(ts)
            return entry.title, shows_by_run[entry.run_id]

        async def seat_reader(
            entry: WatchlistEntry,
            show: dict[str, Any],
            _url: str,
            ts: int,
        ) -> tuple[list[dict[str, Any]], str]:
            seat_read_ts.append(ts)
            total_load_ts.append(ts)
            key = (entry.run_id, show["show_key"])
            reads_by_show[key] = reads_by_show.get(key, 0) + 1
            return _make_seats(open_cols={1, 2}), "top"

        runner = MultiSweepRunner(
            catalog,
            entries,
            _make_cfg(),
            mode=mode,
            movie_loader=movie_loader,
            seat_reader=seat_reader,
            clock_ms=clock,
        )

        # Simulate 24 hours with 1-minute ticks.
        for _minute in range(24 * 60):
            asyncio.run(runner.step(clock()))
            clock.advance_minutes(1)

        assert _max_rolling_1h(seat_read_ts) <= MAX_SEAT_READS_PER_HOUR
        assert _max_rolling_1h(total_load_ts) <= MAX_TOTAL_PAGE_LOADS_PER_HOUR
        # Every chosen show must be read multiple times over 24h (zero starvation).
        assert set(reads_by_show.keys()) == all_show_keys
        assert min(reads_by_show.values()) >= 1


def test_preload_counting_persists_before_browser_call_and_survives_restart(tmp_path: Path) -> None:
    clock = FakeClock()
    catalog_path = tmp_path / "catalog.db"

    with RunCatalog(catalog_path) as catalog:
        run, entry = _make_entry(
            catalog,
            movie_id="3001",
            slug="blade-runner",
            title="Blade Runner",
            suffix="br1",
        )
        show = _make_show(entry, idx=1)

        seen_counts_inside_loader: list[int] = []
        seen_seat_counts_inside_reader: list[int] = []

        async def movie_loader(e: WatchlistEntry, ts: int) -> tuple[str, list[dict[str, Any]]]:
            # Count MUST already be persisted in catalog.db BEFORE loader runs!
            with RunCatalog(catalog_path) as check_cat:
                seen_counts_inside_loader.append(check_cat.count_recent_page_loads(ts))
            return e.title, [show]

        async def seat_reader(
            _e: WatchlistEntry,
            _show: dict[str, Any],
            _url: str,
            ts: int,
        ) -> tuple[list[dict[str, Any]], str]:
            with RunCatalog(catalog_path) as check_cat:
                seen_seat_counts_inside_reader.append(check_cat.count_recent_seat_reads(ts))
            raise RuntimeError("transient read error")

        runner = MultiSweepRunner(
            catalog,
            [entry],
            _make_cfg(),
            mode="More snapshots",
            movie_loader=movie_loader,
            seat_reader=seat_reader,
            clock_ms=clock,
        )
        asyncio.run(runner.step(clock()))

        assert seen_counts_inside_loader == [1]
        assert seen_seat_counts_inside_reader == [1]

    # Simulate restart: reopen catalog.db and confirm failed load is still counted in rolling 1h.
    with RunCatalog(catalog_path) as reopened:
        assert reopened.count_recent_page_loads(clock()) == 2
        assert reopened.count_recent_seat_reads(clock()) == 1
        # Fill remaining seat_read budget up to hard cap 36 and confirm caller cannot override cap upward.
        for _ in range(MAX_SEAT_READS_PER_HOUR - 1):
            assert reopened.reserve_page_load(
                run.run_id,
                kind="seat_read",
                now_ms=clock(),
                max_seat_reads_per_hour=999,
                max_total_loads_per_hour=999,
            ) is not None
        assert reopened.reserve_page_load(
            run.run_id,
            kind="seat_read",
            now_ms=clock(),
            max_seat_reads_per_hour=999,
            max_total_loads_per_hour=999,
        ) is None


def test_newest_show_list_replaces_stale_cached_shows(tmp_path: Path) -> None:
    clock = FakeClock()
    with RunCatalog(tmp_path / "catalog.db") as catalog:
        _run, entry = _make_entry(
            catalog,
            movie_id="3050",
            slug="arrival",
            title="Arrival",
            alert_style="off",
            suffix="arr",
        )
        old_show = _make_show(entry, show_time="17:00", idx=1)
        new_show = _make_show(entry, show_time="20:00", idx=2)
        phase = {"n": 0}
        read_keys: list[str] = []

        async def movie_loader(e: WatchlistEntry, _ts: int) -> tuple[str, list[dict[str, Any]]]:
            phase["n"] += 1
            if phase["n"] == 1:
                return e.title, [old_show]
            return e.title, [new_show]

        async def seat_reader(
            _e: WatchlistEntry,
            show: dict[str, Any],
            _url: str,
            _ts: int,
        ) -> tuple[list[dict[str, Any]], str]:
            read_keys.append(show["show_key"])
            return _make_seats(open_cols={1, 2}), "top"

        runner = MultiSweepRunner(
            catalog,
            [entry],
            _make_cfg(),
            mode="More snapshots",
            movie_loader=movie_loader,
            seat_reader=seat_reader,
            clock_ms=clock,
        )
        asyncio.run(runner.step(clock()))
        assert read_keys == [old_show["show_key"]]

        # Advance past movie refresh interval (20m) so newer list replaces stale old_show.
        clock.advance_minutes(25)
        asyncio.run(runner.step(clock()))
        assert read_keys[-1] == new_show["show_key"]
        assert len(runner.discovered_shows_by_run[entry.run_id][1]) == 1
        assert runner.discovered_shows_by_run[entry.run_id][1][0]["show_key"] == new_show["show_key"]


def test_global_block_escalation_restart_persistence_and_half_speed(tmp_path: Path) -> None:
    clock = FakeClock()
    catalog_path = tmp_path / "catalog.db"
    block_alerts: list[tuple[str, int]] = []
    loader_calls: list[int] = []

    with RunCatalog(catalog_path) as catalog:
        run_a, entry_a = _make_entry(catalog, movie_id="4001", slug="dune-a", title="Dune A", suffix="a")
        run_b, entry_b = _make_entry(catalog, movie_id="4002", slug="dune-b", title="Dune B", suffix="b")
        entries = [entry_a, entry_b]

        async def blocking_loader(_e: WatchlistEntry, ts: int) -> tuple[str, list[dict[str, Any]]]:
            loader_calls.append(ts)
            raise _CaptchaBlockError("HTTP 429 rate limit", "https://www.district.in/movies/x", 429)

        async def ok_seat_reader(_e, _s, _u, _ts):
            return _make_seats(open_cols={1, 2}), "top"

        async def block_alert(reason: str, _url: str, ts: int) -> bool:
            block_alerts.append((reason, ts))
            return True

        runner = MultiSweepRunner(
            catalog,
            entries,
            _make_cfg(),
            mode="Balanced",
            movie_loader=blocking_loader,
            seat_reader=ok_seat_reader,
            block_alert_sender=block_alert,
            clock_ms=clock,
        )

        # Block #1 -> 30 minutes pause, 1 alert, health BLOCKED, NEVER archived.
        res1 = asyncio.run(runner.step(clock()))
        assert res1.status == "BLOCKED"
        assert res1.alerts_sent == 1
        assert len(block_alerts) == 1
        assert len(loader_calls) == 1
        reloaded_a = catalog.get_run(run_a.run_id)
        assert reloaded_a is not None
        assert reloaded_a.health == HEALTH_BLOCKED
        assert reloaded_a.user_choice == USER_CHOICE_ACTIVE
        expected_b1 = clock() + BLOCK_BACKOFF_SEQUENCE_MS[0]
        assert res1.next_wake_ms == expected_b1

    # Restart before pause expires: MUST NOT retry early or touch ANY run.
    with RunCatalog(catalog_path) as catalog:
        clock.advance_ms(BLOCK_BACKOFF_SEQUENCE_MS[0] - 1000)
        runner2 = MultiSweepRunner(
            catalog,
            entries,
            _make_cfg(),
            mode="Balanced",
            movie_loader=blocking_loader,
            seat_reader=ok_seat_reader,
            block_alert_sender=block_alert,
            clock_ms=clock,
        )
        early = asyncio.run(runner2.step(clock()))
        assert early.status == "BLOCKED_PAUSE"
        assert len(loader_calls) == 1

        # Expire Block #1 -> triggers Block #2 (2 hours pause).
        clock.advance_ms(1000)
        res2 = asyncio.run(runner2.step(clock()))
        assert res2.status == "BLOCKED"
        assert res2.next_wake_ms == clock() + BLOCK_BACKOFF_SEQUENCE_MS[1]
        assert len(block_alerts) == 2

        # Expire Block #2 -> triggers Block #3 (6 hours pause).
        clock.advance_ms(BLOCK_BACKOFF_SEQUENCE_MS[1])
        res3 = asyncio.run(runner2.step(clock()))
        assert res3.status == "BLOCKED"
        assert res3.next_wake_ms == clock() + BLOCK_BACKOFF_SEQUENCE_MS[2]
        assert len(block_alerts) == 3

        # Verify 24h half-speed window after Block #3 pause expires.
        b3_end = clock() + BLOCK_BACKOFF_SEQUENCE_MS[2]
        clock.now_ms = b3_end
        seat_ts_half: list[int] = []
        total_ts_half: list[int] = []

        async def ok_loader(e: WatchlistEntry, ts: int) -> tuple[str, list[dict[str, Any]]]:
            total_ts_half.append(ts)
            return e.title, [_make_show(e, show_date="2026-12-26", show_time="19:00", idx=1)]

        async def counting_reader(_e, _s, _u, ts: int):
            seat_ts_half.append(ts)
            total_ts_half.append(ts)
            return _make_seats(open_cols={1, 2}), "top"

        runner_half = MultiSweepRunner(
            catalog,
            entries,
            _make_cfg(),
            mode="Balanced",
            movie_loader=ok_loader,
            seat_reader=counting_reader,
            clock_ms=clock,
        )
        # First hour of half-speed window MUST stay <= half caps (18 seats/hr, 30 total/hr).
        for _ in range(60):
            r = asyncio.run(runner_half.step(clock()))
            assert r.half_speed is True
            clock.advance_minutes(1)
        assert _max_rolling_1h(seat_ts_half) <= MAX_SEAT_READS_PER_HOUR // 2
        assert _max_rolling_1h(total_ts_half) <= MAX_TOTAL_PAGE_LOADS_PER_HOUR // 2

        # After 24h half-speed finishes cleanly, escalation streak resets to 0.
        clock.now_ms = b3_end + HALF_SPEED_DURATION_MS
        r_reset = asyncio.run(runner_half.step(clock()))
        assert r_reset.half_speed is False
        assert catalog.get_global_block_state().block_count == 0


def test_two_runs_same_movie_date_time_never_mix_databases(tmp_path: Path) -> None:
    clock = FakeClock()
    with RunCatalog(tmp_path / "catalog.db") as catalog:
        link = "https://www.district.in/movies/same-movie-movie-tickets-in-chennai-MV5001"
        run1 = catalog.create_run(title="Same Movie", link=link, user_choice=USER_CHOICE_ACTIVE, suffix="r1", now_ms=BASE_MS)
        # Archive run1, then create a brand new run2 for the same movie/date/time.
        catalog.archive_run(run1.run_id, now_ms=BASE_MS + 1000)
        run2 = catalog.start_new_release(title="Same Movie", link=link, previous_run_id=run1.run_id, suffix="r2", now_ms=BASE_MS + 2000)

        assert run1.db_path != run2.db_path
        with catalog.open_run_store(run1.run_id, allow_archived=True) as s1:
            sk = build_show_key("Same Movie", "PVR Palazzo", "2026-12-26", "19:00", "IMAX 2D")
            s1.record_snapshot(
                show_key=sk,
                theatre_name="PVR Palazzo",
                movie_name="Same Movie",
                format_label="IMAX 2D",
                show_date="2026-12-26",
                show_time="19:00",
                raw_seats=_make_seats(open_cols={1}),
                captured_at_ms=BASE_MS,
            )

        entry2 = build_watchlist_entry(
            link=link,
            run_id=run2.run_id,
            title="Same Movie",
            chosen_theatres=("PVR Palazzo",),
            formats=("IMAX 2D",),
            dates=("2026-12-26",),
            time_range={"start": "18:00", "end": "21:00"},
            wanted_rows=("H",),
            seat_number_range={"min": 1, "max": 10},
            seats_together=2,
            alert_style="off",
        )
        show2 = _make_show(entry2, show_date="2026-12-26", show_time="19:00", idx=1)

        async def loader(e, _ts):
            return e.title, [show2]

        async def reader(_e, _s, _u, _ts):
            return _make_seats(open_cols={5, 6, 7}), "top"

        runner = MultiSweepRunner(
            catalog,
            [entry2],
            _make_cfg(),
            mode="More snapshots",
            movie_loader=loader,
            seat_reader=reader,
            clock_ms=clock,
        )
        res = asyncio.run(runner.step(clock()))
        assert res.snapshots_written == 1

        # run1 archived DB untouched; run2 has only its own snapshot.
        with SeatTimelineStore(run1.db_path) as s1, SeatTimelineStore(run2.db_path) as s2:
            assert s1.get_open_seat_ids(sk) == {"H1"}
            assert s2.get_open_seat_ids(sk) == {"H5", "H6", "H7"}


def test_archived_run_db_is_never_opened(tmp_path: Path) -> None:
    clock = FakeClock()
    with RunCatalog(tmp_path / "catalog.db") as catalog:
        arch_run, arch_entry = _make_entry(catalog, movie_id="6001", slug="old-film", title="Old Film", suffix="old")
        catalog.archive_run(arch_run.run_id, now_ms=BASE_MS)
        assert catalog.get_run(arch_run.run_id).user_choice == USER_CHOICE_ARCHIVED

        opened_paths: list[Path] = []
        orig_open = catalog.open_run_store

        def spy_open(run_id: str, *, allow_archived: bool = False):
            opened_paths.append(catalog.get_run(run_id).db_path)
            return orig_open(run_id, allow_archived=allow_archived)

        async def loader(e, _ts):
            raise AssertionError("archived movie must not be loaded")

        async def reader(_e, _s, _u, _ts):
            raise AssertionError("archived seat map must not be read")

        with patch.object(catalog, "open_run_store", side_effect=spy_open):
            runner = MultiSweepRunner(
                catalog,
                [arch_entry],
                _make_cfg(),
                mode="More snapshots",
                movie_loader=loader,
                seat_reader=reader,
                clock_ms=clock,
            )
            res = asyncio.run(runner.step(clock()))
            assert res.status == "IDLE"
            assert arch_run.db_path not in opened_paths


def test_entry_aware_seat_alerts_groups_transition_styles_cooldown_and_retry(tmp_path: Path) -> None:
    cfg = _make_cfg()
    clock = FakeClock()

    with RunCatalog(tmp_path / "catalog.db") as catalog:
        run_ring, entry_ring = _make_entry(
            catalog,
            movie_id="7001",
            slug="matrix",
            title="The Matrix",
            wanted_rows=("H",),
            seat_number_range={"min": 3, "max": 7},
            seats_together=2,
            alert_style="ring",
            suffix="ring",
        )
        _run_sil, entry_silent = _make_entry(
            catalog,
            movie_id="7002",
            slug="inception",
            title="Inception",
            wanted_rows=("F",),
            seat_number_range={"min": 1, "max": 6},
            seats_together=2,
            alert_style="silent",
            suffix="sil",
        )
        _run_off, entry_off = _make_entry(
            catalog,
            movie_id="7003",
            slug="tenet",
            title="Tenet",
            wanted_rows=("H",),
            seat_number_range={"min": 1, "max": 6},
            seats_together=2,
            alert_style="off",
            suffix="off",
        )

    # Non-adjacent open seats (H3, H5) and out-of-range (H8, H9) do NOT match.
    seats_non_match = [{"id": f"H{i}", "r": "H", "c": i} for i in range(1, 10)]
    states_non_match = [0 if i in {3, 5, 8, 9} else 1 for i in range(1, 10)]
    assert find_matching_seat_groups(seats_non_match, states_non_match, entry_ring) == []

    # Adjacent open pair inside range (H4, H5) matches.
    states_match = [0 if i in {4, 5} else 1 for i in range(1, 10)]
    assert find_matching_seat_groups(seats_non_match, states_match, entry_ring) == [("H4", "H5")]

    # Alert styles: off -> None, silent -> default, ring -> high.
    assert build_entry_seat_alert_payload(
        cfg.notifications, entry_off,
        movie_name="Tenet", theatre_name="PVR Palazzo", show_date="2026-12-26",
        show_time="19:00", format_label="IMAX 2D", seat_ids=("H4", "H5"),
    ) is None

    silent_payload = build_entry_seat_alert_payload(
        cfg.notifications, entry_silent,
        movie_name="Inception", theatre_name="PVR Palazzo", show_date="2026-12-26",
        show_time="19:00", format_label="IMAX 2D", seat_ids=("F2", "F3"),
    )
    assert silent_payload is not None and silent_payload.priority == "default"

    ring_payload = build_entry_seat_alert_payload(
        cfg.notifications, entry_ring,
        movie_name="The Matrix", theatre_name="PVR Palazzo", show_date="2026-12-26",
        show_time="19:00", format_label="IMAX 2D", seat_ids=("H4", "H5"),
    )
    assert ring_payload is not None and ring_payload.priority == "high"
    assert "The Matrix" in ring_payload.plain_body
    assert "PVR Palazzo" in ring_payload.plain_body
    assert "2026-12-26" in ring_payload.plain_body
    assert "19:00" in ring_payload.plain_body
    assert "H4, H5" in ring_payload.plain_body

    # End-to-end transition-only, 30m cooldown, and pending retry via MultiSweepRunner.
    sent_payloads: list[Any] = []
    send_results = [False, True, True]  # 1st send fails -> queued pending -> retried!

    async def fake_sender(payload) -> bool:
        ok = send_results.pop(0)
        if ok:
            sent_payloads.append(payload)
        return ok

    snapshots = [
        _make_seats(open_cols={3, 5}),     # baseline (no match)
        _make_seats(open_cols={4, 5}),     # newly opens H4+H5 -> alert fails -> queued pending
        _make_seats(open_cols={4, 5}),     # unchanged, pending retry -> succeeds!
        _make_seats(open_cols={4, 5}),     # unchanged, no pending -> NO alert
        _make_seats(open_cols={4, 5, 6}),  # H5+H6 newly opens inside 30m cooldown -> queued pending
        _make_seats(open_cols={4, 5, 6}),  # after 30m cooldown -> pending retry fires!
    ]
    show = _make_show(entry_ring, show_date="2026-12-26", show_time="19:00", idx=1)

    with RunCatalog(tmp_path / "catalog2.db") as catalog:
        run_live = catalog.create_run(
            title="The Matrix",
            link=entry_ring.link,
            user_choice=USER_CHOICE_ACTIVE,
            suffix="live",
            now_ms=BASE_MS,
        )
        live_entry = build_watchlist_entry(
            link=entry_ring.link,
            run_id=run_live.run_id,
            title="The Matrix",
            chosen_theatres=("PVR Palazzo",),
            formats=("IMAX 2D",),
            dates=("2026-12-26",),
            time_range={"start": "18:00", "end": "21:00"},
            wanted_rows=("H",),
            seat_number_range={"min": 3, "max": 7},
            seats_together=2,
            alert_style="ring",
        )
        show = _make_show(live_entry, show_date="2026-12-26", show_time="19:00", idx=1)

        with catalog.open_run_store(run_live.run_id) as store:
            sk = show["show_key"]
            # Snapshot 1: baseline
            store.record_snapshot(
                show_key=sk, theatre_name="PVR Palazzo", movie_name="The Matrix",
                format_label="IMAX 2D", show_date="2026-12-26", show_time="19:00",
                raw_seats=snapshots[0], captured_at_ms=clock(),
            )
            # Snapshot 2: H4+H5 opens, send fails -> queued pending
            clock.advance_minutes(5)
            ok2 = asyncio.run(send_entry_seat_alert_if_eligible(
                store, cfg.notifications, live_entry,
                show_key=sk, movie_name="The Matrix", theatre_name="PVR Palazzo",
                show_date="2026-12-26", show_time="19:00", format_label="IMAX 2D",
                newly_opened_groups=[("H4", "H5")], current_groups=[("H4", "H5")],
                now_ms=clock(), sender=fake_sender,
            ))
            assert ok2 is False
            assert store.get_pending_prime_alert(sk) == ["H4", "H5"]

            # Snapshot 3: retry succeeds, clears pending
            clock.advance_minutes(5)
            ok3 = asyncio.run(send_entry_seat_alert_if_eligible(
                store, cfg.notifications, live_entry,
                show_key=sk, movie_name="The Matrix", theatre_name="PVR Palazzo",
                show_date="2026-12-26", show_time="19:00", format_label="IMAX 2D",
                newly_opened_groups=[], current_groups=[("H4", "H5")],
                now_ms=clock(), sender=fake_sender,
            ))
            assert ok3 is True
            assert len(sent_payloads) == 1
            assert store.get_pending_prime_alert(sk) == []

            # Snapshot 4: unchanged, no pending -> no repeat alert
            clock.advance_minutes(5)
            ok4 = asyncio.run(send_entry_seat_alert_if_eligible(
                store, cfg.notifications, live_entry,
                show_key=sk, movie_name="The Matrix", theatre_name="PVR Palazzo",
                show_date="2026-12-26", show_time="19:00", format_label="IMAX 2D",
                newly_opened_groups=[], current_groups=[("H4", "H5")],
                now_ms=clock(), sender=fake_sender,
            ))
            assert ok4 is False
            assert len(sent_payloads) == 1

            # Snapshot 5: new group opens inside 30m cooldown -> suppressed & queued pending
            clock.advance_minutes(10)
            ok5 = asyncio.run(send_entry_seat_alert_if_eligible(
                store, cfg.notifications, live_entry,
                show_key=sk, movie_name="The Matrix", theatre_name="PVR Palazzo",
                show_date="2026-12-26", show_time="19:00", format_label="IMAX 2D",
                newly_opened_groups=[("H5", "H6")], current_groups=[("H4", "H5"), ("H5", "H6")],
                now_ms=clock(), sender=fake_sender,
            ))
            assert ok5 is False
            assert store.get_pending_prime_alert(sk) == ["H5", "H6"]

            # Snapshot 6: after 30m cooldown elapses -> pending alert sends
            clock.advance_ms(PRIME_REOPEN_COOLDOWN_MS)
            ok6 = asyncio.run(send_entry_seat_alert_if_eligible(
                store, cfg.notifications, live_entry,
                show_key=sk, movie_name="The Matrix", theatre_name="PVR Palazzo",
                show_date="2026-12-26", show_time="19:00", format_label="IMAX 2D",
                newly_opened_groups=[], current_groups=[("H4", "H5"), ("H5", "H6")],
                now_ms=clock(), sender=fake_sender,
            ))
            assert ok6 is True
            assert len(sent_payloads) == 2
            assert sent_payloads[1].priority == "high"
            assert "H5, H6" in sent_payloads[1].plain_body


def test_phone_relay_defaults_off(tmp_path: Path) -> None:
    clock = FakeClock()
    relay_calls = 0

    async def fake_relay(*_args, **_kwargs) -> bool:
        nonlocal relay_calls
        relay_calls += 1
        return True

    with RunCatalog(tmp_path / "catalog.db") as catalog:
        _run, entry = _make_entry(catalog, movie_id="8001", slug="relay-test", title="Relay Test", alert_style="off", suffix="rt")
        show = _make_show(entry, idx=1)

        async def loader(e, _ts):
            return e.title, [show]

        async def reader(_e, _s, _u, _ts):
            return _make_seats(open_cols={1, 2}), "top"

        runner = MultiSweepRunner(
            catalog,
            [entry],
            _make_cfg(),
            mode="More snapshots",
            movie_loader=loader,
            seat_reader=reader,
            relay_sender=fake_relay,
            clock_ms=clock,
        )
        assert runner.phone_relay is False
        res = asyncio.run(runner.step(clock()))
        assert res.relays_sent == 0
        assert relay_calls == 0


def test_crash_loop_exits_after_three_crashes_with_single_alert_and_30m_cooldown(tmp_path: Path) -> None:
    clock = FakeClock()
    crash_alerts: list[int] = []

    async def crash_loader(_e, _ts):
        raise RuntimeError("Target page, context or browser has been closed")

    async def ok_reader(_e, _s, _u, _ts):
        return _make_seats(open_cols={1}), "top"

    async def crash_alert(_err: str, ts: int) -> bool:
        crash_alerts.append(ts)
        return True

    with RunCatalog(tmp_path / "catalog.db") as catalog:
        _run, entry = _make_entry(catalog, movie_id="9001", slug="crash-test", title="Crash Test", suffix="cr")
        runner = MultiSweepRunner(
            catalog,
            [entry],
            _make_cfg(),
            mode="More snapshots",
            movie_loader=crash_loader,
            seat_reader=ok_reader,
            crash_alert_sender=crash_alert,
            clock_ms=clock,
        )

        # Crash 1: sends 1 alert.
        r1 = asyncio.run(runner.step(clock()))
        assert r1.status == "CRASH"
        assert r1.alerts_sent == 1
        assert len(crash_alerts) == 1

        # Crash 2: suppressed within same episode.
        clock.advance_minutes(5)
        r2 = asyncio.run(runner.step(clock()))
        assert r2.status == "CRASH"
        assert r2.alerts_sent == 0
        assert len(crash_alerts) == 1

        # Crash 3: exits non-zero (SystemExit(1)), still only 1 alert.
        clock.advance_minutes(5)
        with pytest.raises(SystemExit) as exc_info:
            asyncio.run(runner.step(clock()))
        assert exc_info.value.code == 1
        assert len(crash_alerts) == 1

        # Restart within 30m DB cooldown: alert MUST still be suppressed.
        runner2 = MultiSweepRunner(
            catalog,
            [entry],
            _make_cfg(),
            mode="More snapshots",
            movie_loader=crash_loader,
            seat_reader=ok_reader,
            crash_alert_sender=crash_alert,
            clock_ms=clock,
        )
        r_cd = asyncio.run(runner2.step(clock()))
        assert r_cd.status == "CRASH"
        assert r_cd.alerts_sent == 0
        assert len(crash_alerts) == 1

        # After 30m DB cooldown expires, a fresh episode can alert again.
        clock.advance_ms(CRASH_ALERT_COOLDOWN_MS)
        r_after = asyncio.run(runner2.step(clock()))
        assert r_after.status == "CRASH"
        assert r_after.alerts_sent == 1
        assert len(crash_alerts) == 2


def test_multi_sweep_uses_cached_show_meta_seat_url_when_discovered_url_empty(
    tmp_path: Path,
) -> None:
    clock = FakeClock()
    link = "https://www.district.in/movies/dune-part-three-movie-tickets-in-chennai-MV207332"
    cached_url = "https://www.district.in/movies/seat-layout/abc123?fromdate=2026-12-27"
    show_key = "dune|pvr-palazzo|2026-12-27|13:25|IMAX 2D"
    theatre = "PVR Palazzo, The Nexus Vijaya Mall, Chennai"
    used_direct_urls: list[str] = []
    click_calls = 0

    with RunCatalog(tmp_path / "catalog.db", runs_dir=tmp_path / "runs") as catalog:
        run = catalog.create_run(
            title="Dune: Part Three",
            link=link,
            user_choice=USER_CHOICE_ACTIVE,
            now_ms=clock(),
        )
        entry = build_watchlist_entry(
            link=link,
            run_id=run.run_id,
            title="Dune: Part Three",
            chosen_theatres=(theatre,),
            formats=("IMAX 2D",),
            dates=("2026-12-27",),
            weekdays=(),
            time_range={"start": "13:00", "end": "14:00"},
            wanted_rows=("E",),
            seat_number_range={"min": 1, "max": 20},
            seats_together=1,
            alert_style="silent",
        )
        with catalog.open_run_store(run.run_id) as store:
            store.record_snapshot(
                show_key=show_key,
                theatre_name=theatre,
                movie_name="Dune: Part Three",
                format_label="IMAX 2D",
                show_date="2026-12-27",
                show_time="01:25 PM",
                seat_url=cached_url,
                raw_seats=[{"seat_id": "E10", "row_label": "E", "seat_number": 10, "status": "open"}],
                captured_at_ms=clock() - 2 * 3600_000,
            )

        async def movie_loader(_entry, _ts):
            return "Dune: Part Three", [
                {
                    "show_key": show_key,
                    "theatre_name": theatre,
                    "movie_name": "Dune: Part Three",
                    "format_label": "IMAX 2D",
                    "show_date": "2026-12-27",
                    "show_time": "01:25 PM",
                    "seat_url": "",  # empty on discovered link
                }
            ]

        async def direct_reader(_entry, _show, seat_url, _ts):
            used_direct_urls.append(seat_url)
            return [{"seat_id": "E10", "row_label": "E", "seat_number": 10, "status": "open"}], "top"

        async def click_reader(_entry, _show, _ts):
            nonlocal click_calls
            click_calls += 1
            return [], "top", ""

        runner = MultiSweepRunner(
            catalog,
            [entry],
            _make_cfg(),
            mode="Balanced",
            movie_loader=movie_loader,
            seat_reader=direct_reader,
            click_reader=click_reader,
            clock_ms=clock,
        )
        res = asyncio.run(runner.step(clock()))
        assert res.status == "OK"
        assert used_direct_urls == [cached_url]
        assert click_calls == 0


def test_multi_sweep_keeps_heartbeat_fresh_while_waiting_between_movie_refreshes(
    tmp_path: Path,
) -> None:
    clock = FakeClock()
    link = "https://www.district.in/movies/dune-part-three-movie-tickets-in-chennai-MV207332"
    with RunCatalog(tmp_path / "catalog.db", runs_dir=tmp_path / "runs") as catalog:
        run = catalog.create_run(
            title="Dune: Part Three",
            link=link,
            user_choice=USER_CHOICE_ACTIVE,
            now_ms=clock(),
        )
        entry = build_watchlist_entry(
            link=link,
            run_id=run.run_id,
            title="Dune: Part Three",
            chosen_theatres=("PVR Palazzo",),
            formats=("IMAX 2D",),
            dates=("2026-12-27",),
            weekdays=(),
            time_range={"start": "13:00", "end": "14:00"},
            wanted_rows=("E",),
            seat_number_range={"min": 1, "max": 20},
            seats_together=1,
            alert_style="silent",
        )

        async def empty_movie_loader(_entry, _ts):
            return "Dune: Part Three", []

        async def unused_reader(_entry, _show, _seat_url, _ts):
            return [], "top"

        runner = MultiSweepRunner(
            catalog,
            [entry],
            _make_cfg(),
            mode="Balanced",
            movie_loader=empty_movie_loader,
            seat_reader=unused_reader,
            clock_ms=clock,
        )
        asyncio.run(runner.step(clock()))
        hb1 = catalog.get_run(run.run_id).last_heartbeat_ms

        # Advance 5 minutes (less than 20m movie refresh interval, still alive).
        clock.advance_ms(5 * 60_000)
        res2 = asyncio.run(runner.step(clock()))
        assert res2.movie_pages_loaded == 0
        hb2 = catalog.get_run(run.run_id).last_heartbeat_ms
        assert hb2 is not None and hb1 is not None and hb2 > hb1
        assert catalog.get_run(run.run_id).health == "SCANNING"

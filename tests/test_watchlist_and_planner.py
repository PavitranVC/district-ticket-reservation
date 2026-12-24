"""Unit tests for Task 1: watchlist validation and fixed rate-limited scan planner."""

from __future__ import annotations

import inspect
import json
import math
import os
from pathlib import Path

import pytest

from src import scan_planner, watchlist
from src.scan_planner import (
    DAY_MS,
    HOUR_MS,
    MAX_FINITE_GAP_MINUTES,
    MAX_SEAT_READS_PER_HOUR,
    MAX_TOTAL_PAGE_LOADS_PER_HOUR,
    STATUS_OK,
    STATUS_TIGHT,
    STATUS_TOO_MUCH,
    PlannedShow,
    plan_scans,
    resolve_scan_mode,
)
from src.watchlist import (
    DEFAULT_WATCHLIST_PATH,
    WatchlistError,
    build_watchlist_entry,
    load_watchlist,
    parse_movie_link,
    save_watchlist,
)


def _sample_entry(
    *,
    link: str = "https://www.district.in/movies/dune-part-three-movie-tickets-in-chennai-MV12345",
    run_id: str = "run-dune-chennai",
    title: str = "Dune: Part Three",
    chosen_theatres: list[str] | None = None,
    formats: list[str] | None = None,
    dates: list[str] | None = None,
    weekdays: list[str] | None = None,
    time_range: dict[str, str] | None = None,
    wanted_rows: list[str] | None = None,
    seat_number_range: dict[str, int] | None = None,
    seats_together: int = 2,
    alert_style: str = "silent",
    must_have_show: str | None = None,
):
    return build_watchlist_entry(
        link=link,
        run_id=run_id,
        title=title,
        chosen_theatres=chosen_theatres or ["PVR Palazzo, The Nexus Vijaya Mall, Chennai"],
        formats=formats or ["IMAX 2D"],
        dates=dates if dates is not None else ["2026-12-25"],
        weekdays=weekdays,
        time_range=time_range or {"start": "18:00", "end": "23:30"},
        wanted_rows=wanted_rows or ["g", "h", "i"],
        seat_number_range=seat_number_range or {"min": 6, "max": 14},
        seats_together=seats_together,
        alert_style=alert_style,
        must_have_show=must_have_show,
    )


class TestMovieLinkValidation:
    def test_accepts_canonical_and_apex_hosts_and_drops_query_fragment(self) -> None:
        p1 = parse_movie_link(
            "https://www.district.in/movies/interstellar-movie-tickets-in-chennai-MV999999?fromdate=2026-12-25#shows"
        )
        p2 = parse_movie_link(
            "https://district.in/movies/interstellar-movie-tickets-in-chennai-MV999999/?utm=abc"
        )
        assert p1.canonical_url == "https://www.district.in/movies/interstellar-movie-tickets-in-chennai-MV999999"
        assert p1.canonical_url == p2.canonical_url
        assert p1.movie_id == "999999"
        assert p1.city == "chennai"
        assert p1.key == "mv999999|chennai"
        assert p1.key == p2.key

    def test_different_city_produces_separate_key(self) -> None:
        chennai = parse_movie_link(
            "https://www.district.in/movies/dune-movie-tickets-in-chennai-MV42"
        )
        bengaluru = parse_movie_link(
            "https://www.district.in/movies/dune-movie-tickets-in-bengaluru-MV42"
        )
        new_delhi = parse_movie_link(
            "https://www.district.in/movies/dune-movie-tickets-in-new-delhi-MV42"
        )
        assert chennai.key != bengaluru.key
        assert bengaluru.key != new_delhi.key
        assert new_delhi.city == "new-delhi"
        assert new_delhi.key == "mv42|new-delhi"

    def test_cityless_movie_link_uses_unknown_city_key(self) -> None:
        parsed = parse_movie_link("https://www.district.in/movies/dune-MV1")
        assert parsed.city == "unknown"
        assert parsed.key == "mv1|unknown"

    def test_explicit_default_port_443_normalized_away(self) -> None:
        parsed = parse_movie_link("https://www.district.in:443/movies/dune-in-chennai-MV77")
        assert parsed.canonical_url == "https://www.district.in/movies/dune-in-chennai-MV77"
        assert parsed.key == "mv77|chennai"

    @pytest.mark.parametrize(
        "bad_url",
        [
            "",
            "http://www.district.in/movies/dune-in-chennai-MV123",
            "ftp://www.district.in/movies/dune-in-chennai-MV123",
            "javascript:alert(1)",
            "https://evil.example/movies/dune-in-chennai-MV123",
            "https://sub.district.in/movies/dune-in-chennai-MV123",
            "https://www.district.in.evil.example/movies/dune-in-chennai-MV123",
            "https://user:pass@www.district.in/movies/dune-in-chennai-MV123",
            "https://user@www.district.in/movies/dune-in-chennai-MV123",
            "https://www.district.in:8443/movies/dune-in-chennai-MV123",
            "https://www.district.in:80/movies/dune-in-chennai-MV123",
            "https://www.district.in:/movies/dune-in-chennai-MV123",
            "https://www.district.in/movies/dune-in chennai-MV123",
            " https://www.district.in/movies/dune-in-chennai-MV123",
            "https://www.district.in/movies/dune-in-chennai-MV123\n",
            "https://www.district.in\\movies\\dune-in-chennai-MV123",
            "https://www.district.in/movies/dune%2fextra-MV123",
            "https://www.district.in/movies/dune%5cextra-MV123",
            "https://www.district.in/movies/../movies/dune-MV123",
            "https://www.district.in/movies//dune-MV123",
            "https://www.district.in/movies/dune-in-chennai-MV123/extra",
            "https://www.district.in/movies/dune-in-chennai",
            "https://www.district.in/movies/-MV123",
            "https://www.district.in/events/concert-EV123",
            "https://www.district.in/movies/pvr-palazzo-CD5678",
            "https://www.district.in/cinemas/pvr-palazzo-CD5678",
        ],
    )
    def test_rejects_invalid_links(self, bad_url: str) -> None:
        with pytest.raises(ValueError):
            parse_movie_link(bad_url)

    def test_cinema_link_has_clear_error_message(self) -> None:
        with pytest.raises(ValueError, match="Cinema links"):
            parse_movie_link("https://www.district.in/movies/pvr-palazzo-CD5678")


class TestWatchlistStorageAndValidation:
    def test_default_path_is_under_logs_multi(self) -> None:
        assert DEFAULT_WATCHLIST_PATH == Path("logs") / "multi" / "watchlist.json"

    def test_missing_file_returns_empty_list(self, tmp_path: Path) -> None:
        assert load_watchlist(tmp_path / "missing.json") == []

    def test_save_and_load_roundtrip_and_atomic_replace(self, tmp_path: Path, monkeypatch) -> None:
        wl_path = tmp_path / "multi" / "watchlist.json"
        fsync_calls: list[int] = []
        replace_calls: list[tuple[Path, Path]] = []
        orig_fsync = os.fsync
        orig_replace = os.replace

        def spy_fsync(fd: int) -> None:
            fsync_calls.append(fd)
            orig_fsync(fd)

        def spy_replace(src, dst) -> None:
            replace_calls.append((Path(src), Path(dst)))
            orig_replace(src, dst)

        monkeypatch.setattr(watchlist.os, "fsync", spy_fsync)
        monkeypatch.setattr(watchlist.os, "replace", spy_replace)

        e1 = _sample_entry(
            link="https://www.district.in/movies/dune-movie-tickets-in-chennai-MV100?ref=x#y",
            run_id="run-chennai",
            alert_style="ring",
            must_have_show="show-1",
        )
        e2 = _sample_entry(
            link="https://district.in/movies/dune-movie-tickets-in-mumbai-MV100",
            run_id="run-mumbai",
            chosen_theatres=["PVR Icon: Lower Parel, Mumbai"],
            dates=[],
            weekdays=["Fri", "saturday"],
            alert_style="off",
        )
        save_watchlist([e1, e2], wl_path)

        assert len(fsync_calls) == 1
        assert len(replace_calls) == 1
        assert replace_calls[0][1] == wl_path
        assert replace_calls[0][0].parent == wl_path.parent
        assert not replace_calls[0][0].exists()

        loaded = load_watchlist(wl_path)
        assert len(loaded) == 2
        assert loaded[0].key == "mv100|chennai"
        assert loaded[0].link == "https://www.district.in/movies/dune-movie-tickets-in-chennai-MV100"
        assert loaded[0].chosen_theatres == ("PVR Palazzo, The Nexus Vijaya Mall, Chennai",)
        assert loaded[0].wanted_rows == ("G", "H", "I")
        assert loaded[0].alert_style == "ring"
        assert loaded[0].must_have_show == "show-1"
        assert loaded[1].key == "mv100|mumbai"
        assert loaded[1].weekdays == ("Fri", "Sat")
        assert loaded[1].alert_style == "off"

    def test_rejects_duplicate_key_and_duplicate_run_id(self, tmp_path: Path) -> None:
        wl_path = tmp_path / "watchlist.json"
        e1 = _sample_entry(run_id="run-1")
        e2_same_key = _sample_entry(
            link="https://district.in/movies/dune-part-three-movie-tickets-in-chennai-MV12345",
            run_id="run-2",
        )
        with pytest.raises(WatchlistError, match="Duplicate movie key"):
            save_watchlist([e1, e2_same_key], wl_path)

        e2_same_run = _sample_entry(
            link="https://www.district.in/movies/other-movie-tickets-in-chennai-MV999",
            run_id="run-1",
        )
        with pytest.raises(WatchlistError, match="Duplicate run_id"):
            save_watchlist([e1, e2_same_run], wl_path)
        assert not wl_path.exists()

    @pytest.mark.parametrize(
        "mutator",
        [
            lambda d: d.update({"alert_style": "loud"}),
            lambda d: d.update({"alert_style": "RING"}),
            lambda d: d.update({"key": "mv999|chennai"}),
            lambda d: d.update({"link": "http://www.district.in/movies/x-in-chennai-MV12345"}),
            lambda d: d.update({"dates": [], "weekdays": []}),
            lambda d: d.update({"dates": ["2026-02-30"]}),
            lambda d: d.update({"weekdays": ["Funday"]}),
            lambda d: d.update({"time_range": {"start": "22:00", "end": "18:00"}}),
            lambda d: d.update({"time_range": {"start": "25:00", "end": "23:00"}}),
            lambda d: d.update({"seat_number_range": {"min": 10, "max": 5}}),
            lambda d: d.update({"seat_number_range": {"min": True, "max": 5}}),
            lambda d: d.update({"seats_together": 12}),
            lambda d: d.update({"seats_together": True}),
            lambda d: d.update({"chosen_theatres": []}),
            lambda d: d.update({"formats": ["  "]}),
            lambda d: d.update({"wanted_rows": []}),
            lambda d: d.update({"must_have_show": ""}),
            lambda d: d.update({"extra_unknown": 123}),
        ],
    )
    def test_damaged_entry_never_overwritten_on_load(self, tmp_path: Path, mutator) -> None:
        wl_path = tmp_path / "watchlist.json"
        raw_entry = _sample_entry().to_dict()
        mutator(raw_entry)
        raw_text = json.dumps({"version": 1, "entries": [raw_entry]}, indent=2)
        wl_path.write_text(raw_text, encoding="utf-8")

        with pytest.raises(WatchlistError):
            load_watchlist(wl_path)
        assert wl_path.read_text(encoding="utf-8") == raw_text

    @pytest.mark.parametrize(
        "corrupt_bytes",
        [
            b"",
            b"{not valid json",
            b"[]",
            b'{"version": 3, "entries": []}',
            b'{"version": true, "entries": []}',
            b'{"version": 1, "entries": {}, "x": 1}',
            b"\xff\xfe\x00\x00",
        ],
    )
    def test_damaged_file_raises_and_is_never_overwritten(self, tmp_path: Path, corrupt_bytes: bytes) -> None:
        wl_path = tmp_path / "watchlist.json"
        wl_path.write_bytes(corrupt_bytes)

        with pytest.raises(WatchlistError):
            load_watchlist(wl_path)
        assert wl_path.read_bytes() == corrupt_bytes

    def test_failed_save_preserves_existing_valid_file(self, tmp_path: Path) -> None:
        wl_path = tmp_path / "watchlist.json"
        good = _sample_entry()
        save_watchlist([good], wl_path)
        before = wl_path.read_bytes()

        bad = good.to_dict()
        bad["alert_style"] = "alarm"
        with pytest.raises(WatchlistError):
            save_watchlist([bad], wl_path)
        assert wl_path.read_bytes() == before


class TestScanPlanner:
    def test_rate_limits_are_fixed_constants_not_api_parameters(self) -> None:
        assert MAX_SEAT_READS_PER_HOUR == 36
        assert MAX_TOTAL_PAGE_LOADS_PER_HOUR == 60
        params = set(inspect.signature(plan_scans).parameters.keys())
        for forbidden in params:
            assert "max_seat" not in forbidden.lower()
            assert "max_total" not in forbidden.lower()
            assert "rate_limit" not in forbidden.lower()

    def test_mode_definitions_and_resolution(self) -> None:
        m1 = resolve_scan_mode("More snapshots")
        m2 = resolve_scan_mode("balanced")
        m3 = resolve_scan_mode("MORE-MOVIES")
        assert (m1.max_movie_pages, m1.max_shows) == (1, 8)
        assert (m2.max_movie_pages, m2.max_shows) == (2, 16)
        assert (m3.max_movie_pages, m3.max_shows) == (4, 40)
        assert resolve_scan_mode("more_snapshots") == m1
        with pytest.raises(ValueError, match="Invalid scan mode"):
            resolve_scan_mode("turbo")

    def test_empty_watchlist_returns_ok_and_can_start(self) -> None:
        plan = plan_scans([], [], "More snapshots", now_ms=1_000_000_000)
        assert plan.status == STATUS_OK
        assert plan.can_start is True
        assert plan.loads.total_loads_per_hour == 0.0
        assert plan.suggestions == ()

    def test_all_target_gap_bands(self) -> None:
        now_ms = 1_800_000_000_000
        entry = _sample_entry(must_have_show="mh-show")
        shows = [
            PlannedShow(
                show_key="mh-show",
                run_id=entry.run_id,
                title=entry.title,
                theatre_name="PVR Palazzo",
                start_ms=now_ms + 6 * HOUR_MS,
                first_seen_ms=now_ms - 30 * 60_000,
            ),
            PlannedShow(
                show_key="new-0-2h",
                run_id=entry.run_id,
                title=entry.title,
                theatre_name="PVR Palazzo",
                start_ms=now_ms + 3 * DAY_MS,
                first_seen_ms=now_ms - 60 * 60_000,
            ),
            PlannedShow(
                show_key="new-2-24h",
                run_id=entry.run_id,
                title=entry.title,
                theatre_name="PVR Palazzo",
                start_ms=now_ms + 3 * DAY_MS,
                first_seen_ms=now_ms - 6 * HOUR_MS,
            ),
            PlannedShow(
                show_key="last-24h",
                run_id=entry.run_id,
                title=entry.title,
                theatre_name="PVR Palazzo",
                start_ms=now_ms + 12 * HOUR_MS,
                first_seen_ms=now_ms - 3 * DAY_MS,
            ),
            PlannedShow(
                show_key="baseline",
                run_id=entry.run_id,
                title=entry.title,
                theatre_name="PVR Palazzo",
                start_ms=now_ms + 5 * DAY_MS,
                first_seen_ms=now_ms - 3 * DAY_MS,
            ),
            PlannedShow(
                show_key="started",
                run_id=entry.run_id,
                title=entry.title,
                theatre_name="PVR Palazzo",
                start_ms=now_ms - 60_000,
                first_seen_ms=now_ms - 2 * DAY_MS,
            ),
        ]

        plan = plan_scans([entry], shows, "More snapshots", now_ms=now_ms)
        by_key = {p.show_key: p for p in plan.show_plans}

        assert by_key["mh-show"].tier == "must_have_last_24h"
        assert by_key["mh-show"].is_must_have is True
        assert (by_key["mh-show"].target_min_gap_min, by_key["mh-show"].target_max_gap_min) == (2.0, 4.0)

        assert by_key["new-0-2h"].tier == "new_0_2h"
        assert by_key["new-0-2h"].treated_as_new is True
        assert (by_key["new-0-2h"].target_min_gap_min, by_key["new-0-2h"].target_max_gap_min) == (5.0, 8.0)

        assert by_key["new-2-24h"].tier == "new_2_24h"
        assert by_key["new-2-24h"].treated_as_new is True
        assert (by_key["new-2-24h"].target_min_gap_min, by_key["new-2-24h"].target_max_gap_min) == (20.0, 30.0)

        assert by_key["last-24h"].tier == "last_24h"
        assert by_key["last-24h"].treated_as_new is False
        assert (by_key["last-24h"].target_min_gap_min, by_key["last-24h"].target_max_gap_min) == (6.0, 10.0)

        assert by_key["baseline"].tier == "baseline"
        assert (by_key["baseline"].target_min_gap_min, by_key["baseline"].target_max_gap_min) == (60.0, 120.0)

        assert by_key["started"].tier == "started"
        assert by_key["started"].expected_gap_min is None
        assert by_key["started"].reads_per_hour == 0.0

        # Overhead accounting adds up cleanly and stays within hard limits.
        loads = plan.loads
        expected_sum = (
            loads.movie_pages_per_hour
            + loads.seat_reads_per_hour
            + loads.click_fallbacks_per_hour
            + loads.failed_loads_per_hour
        )
        assert math.isclose(loads.total_loads_per_hour, expected_sum, abs_tol=0.05)
        assert loads.seat_reads_per_hour <= MAX_SEAT_READS_PER_HOUR
        assert loads.total_loads_per_hour <= MAX_TOTAL_PAGE_LOADS_PER_HOUR

    def test_first_scan_and_interruption_suppress_new_classification(self) -> None:
        now_ms = 1_800_000_000_000
        e1 = _sample_entry(
            link="https://www.district.in/movies/a-in-chennai-MV1",
            run_id="run-first",
            title="Movie A",
        )
        e2 = _sample_entry(
            link="https://www.district.in/movies/b-in-chennai-MV2",
            run_id="run-interrupt",
            title="Movie B",
        )
        shows = [
            PlannedShow(
                show_key="s1",
                run_id="run-first",
                title="Movie A",
                theatre_name="PVR Palazzo",
                start_ms=now_ms + 3 * DAY_MS,
                first_seen_ms=now_ms - 10 * 60_000,
            ),
            PlannedShow(
                show_key="s2",
                run_id="run-interrupt",
                title="Movie B",
                theatre_name="PVR Palazzo",
                start_ms=now_ms + 3 * DAY_MS,
                first_seen_ms=now_ms - 10 * 60_000,
            ),
            PlannedShow(
                show_key="s3",
                run_id="run-interrupt",
                title="Movie B",
                theatre_name="PVR Palazzo",
                start_ms=now_ms + 10 * HOUR_MS,
                first_seen_ms=now_ms - 10 * 60_000,
            ),
        ]
        plan = plan_scans(
            [e1, e2],
            shows,
            "Balanced",
            now_ms=now_ms,
            first_scan_for_run={"run-first"},
            interrupted_runs={"run-interrupt"},
        )
        by_key = {p.show_key: p for p in plan.show_plans}
        assert by_key["s1"].tier == "baseline"
        assert by_key["s1"].treated_as_new is False
        assert by_key["s2"].tier == "baseline"
        assert by_key["s2"].treated_as_new is False
        assert by_key["s3"].tier == "last_24h"
        assert by_key["s3"].treated_as_new is False

    def test_ok_tight_and_too_much_with_concrete_suggestions(self) -> None:
        now_ms = 1_800_000_000_000
        e1 = _sample_entry(
            link="https://www.district.in/movies/a-in-chennai-MV1",
            run_id="run-1",
            title="Movie A",
            must_have_show="mh",
        )
        # OK: light load within More snapshots.
        ok_shows = [
            PlannedShow(
                show_key="ok-1",
                run_id="run-1",
                title="Movie A",
                theatre_name="PVR Palazzo",
                start_ms=now_ms + 4 * DAY_MS,
            ),
            PlannedShow(
                show_key="ok-2",
                run_id="run-1",
                title="Movie A",
                theatre_name="PVR Palazzo",
                start_ms=now_ms + 5 * DAY_MS,
            ),
        ]
        ok_plan = plan_scans([e1], ok_shows, "More snapshots", now_ms=now_ms)
        assert ok_plan.status == STATUS_OK
        assert ok_plan.can_start is True
        assert ok_plan.suggestions == ()

        # TIGHT: within 1 movie / 8 shows, but stretching required near cap.
        tight_shows = [
            PlannedShow(
                show_key="mh",
                run_id="run-1",
                title="Movie A",
                theatre_name="PVR Palazzo",
                start_ms=now_ms + 6 * HOUR_MS,
            )
        ] + [
            PlannedShow(
                show_key=f"tight-{i}",
                run_id="run-1",
                title="Movie A",
                theatre_name="PVR Palazzo",
                start_ms=now_ms + (10 + i) * HOUR_MS,
                show_time_label=f"{i + 1}:00 PM",
            )
            for i in range(4)
        ]
        tight_plan = plan_scans([e1], tight_shows, "More snapshots", now_ms=now_ms)
        assert tight_plan.status == STATUS_TIGHT
        assert tight_plan.can_start is True
        assert tight_plan.suggestions
        assert all(s.identifier != "mh" for s in tight_plan.suggestions)
        assert tight_plan.loads.seat_reads_per_hour <= MAX_SEAT_READS_PER_HOUR
        assert tight_plan.loads.total_loads_per_hour <= MAX_TOTAL_PAGE_LOADS_PER_HOUR

        # TOO MUCH: too many movies for mode.
        e2 = _sample_entry(
            link="https://www.district.in/movies/b-in-chennai-MV2",
            run_id="run-2",
            title="Movie B",
        )
        over_movie_plan = plan_scans([e1, e2], tight_shows, "More snapshots", now_ms=now_ms)
        assert over_movie_plan.status == STATUS_TOO_MUCH
        assert over_movie_plan.can_start is False
        assert any(s.kind == "movie" and s.identifier == e2.key for s in over_movie_plan.suggestions)

    def test_fair_stretching_prioritizes_must_have_and_never_starves_others(self) -> None:
        now_ms = 1_800_000_000_000
        e1 = _sample_entry(
            link="https://www.district.in/movies/a-in-chennai-MV1",
            run_id="run-1",
            title="Movie A",
            must_have_show="mh-show",
        )
        shows = [
            PlannedShow(
                show_key="mh-show",
                run_id="run-1",
                title="Movie A",
                theatre_name="PVR Palazzo",
                start_ms=now_ms + 5 * HOUR_MS,
            )
        ] + [
            PlannedShow(
                show_key=f"hot-{i}",
                run_id="run-1",
                title="Movie A",
                theatre_name="PVR Palazzo",
                start_ms=now_ms + (6 + i) * HOUR_MS,
                first_seen_ms=now_ms - 15 * 60_000,
            )
            for i in range(15)
        ]

        plan = plan_scans([e1], shows, "More snapshots", now_ms=now_ms)
        assert plan.status == STATUS_TOO_MUCH
        assert plan.can_start is False
        assert plan.loads.seat_reads_per_hour <= MAX_SEAT_READS_PER_HOUR
        assert plan.loads.total_loads_per_hour <= MAX_TOTAL_PAGE_LOADS_PER_HOUR

        by_key = {p.show_key: p for p in plan.show_plans}
        mh_gap = by_key["mh-show"].expected_gap_min
        assert mh_gap is not None
        assert mh_gap <= 4.0

        for i in range(15):
            gap = by_key[f"hot-{i}"].expected_gap_min
            assert gap is not None and math.isfinite(gap)
            assert gap > 0
            assert gap <= MAX_FINITE_GAP_MINUTES
            assert mh_gap < gap

    def test_more_movies_over_capacity_still_assigns_finite_gaps(self) -> None:
        now_ms = 1_800_000_000_000
        entries = [
            _sample_entry(
                link=f"https://www.district.in/movies/m{i}-in-chennai-MV{i + 1}",
                run_id=f"run-{i}",
                title=f"Movie {i}",
            )
            for i in range(4)
        ]
        shows = [
            PlannedShow(
                show_key=f"s-{i}",
                run_id=f"run-{i % 4}",
                title=f"Movie {i % 4}",
                theatre_name="PVR Palazzo",
                start_ms=now_ms + 3 * DAY_MS,
            )
            for i in range(45)
        ]
        plan = plan_scans(entries, shows, "More movies", now_ms=now_ms)
        assert plan.status == STATUS_TOO_MUCH
        assert plan.can_start is False
        assert plan.loads.seat_reads_per_hour <= MAX_SEAT_READS_PER_HOUR
        assert plan.loads.total_loads_per_hour <= MAX_TOTAL_PAGE_LOADS_PER_HOUR
        assert all(
            p.expected_gap_min is not None and math.isfinite(p.expected_gap_min)
            for p in plan.show_plans
        )

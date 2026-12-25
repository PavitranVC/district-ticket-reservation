"""Several starred shows per movie, each read more often within the same hourly limits."""

from __future__ import annotations

import pytest

from src.scan_planner import (
    DAY_MS,
    HOUR_MS,
    MAX_SEAT_READS_PER_HOUR,
    MAX_TOTAL_PAGE_LOADS_PER_HOUR,
    PlannedShow,
    plan_scans,
)
from src.watchlist import WatchlistEntry, WatchlistError, build_watchlist_entry, load_watchlist, save_watchlist

NOW = 1_800_000_000_000


def _entry(movie: int = 1, **kwargs) -> WatchlistEntry:
    return build_watchlist_entry(
        link=f"https://www.district.in/movies/film-{movie}-movie-tickets-in-chennai-MV{movie}",
        run_id=f"run{movie}", title=f"Film {movie}", wanted_rows=["H"],
        seat_number_range={"min": 1, "max": 30}, seats_together=1, alert_style="silent", **kwargs,
    )


def _shows(count: int, start_in_ms: int, movie: int = 1) -> list[PlannedShow]:
    return [
        PlannedShow(show_key=f"m{movie}s{i}", run_id=f"run{movie}", title="Film", theatre_name="T",
                    start_ms=NOW + start_in_ms + i, seen_on_first_scan=True)
        for i in range(count)
    ]


def _gaps(plan) -> dict[str, float]:
    return {p.show_key: p.expected_gap_min for p in plan.show_plans}


def _within_limits(plan) -> bool:
    return (
        plan.loads.seat_reads_per_hour <= MAX_SEAT_READS_PER_HOUR + 0.01
        and plan.loads.total_loads_per_hour <= MAX_TOTAL_PAGE_LOADS_PER_HOUR + 0.01
    )


def test_stars_work_days_before_the_show_and_only_for_starred_shows() -> None:
    keys = [f"m1s{i}" for i in range(6)]
    shows = _shows(6, 3 * DAY_MS)
    plain = _gaps(plan_scans([_entry(picks=keys)], shows, "balanced", now_ms=NOW))
    plan = plan_scans([_entry(picks=keys, starred=keys[:2])], shows, "balanced", now_ms=NOW)
    gaps = _gaps(plan)
    assert set(plain.values()) == {90.0}
    assert gaps["m1s0"] == gaps["m1s1"] == 6.0 and {gaps[k] for k in keys[2:]} == {90.0}
    assert plan.can_start and _within_limits(plan)
    assert [p.show_key for p in plan.show_plans if p.is_starred] == keys[:2]


@pytest.mark.parametrize("start_in_ms", [5 * HOUR_MS, 3 * DAY_MS])
@pytest.mark.parametrize("movies", [1, 2])
def test_stars_share_equally_and_never_block_the_start_or_pass_the_limits(start_in_ms: int, movies: int) -> None:
    entries, shows = [], []
    for movie in range(1, movies + 1):
        keys = [f"m{movie}s{i}" for i in range(4)]
        entries.append(_entry(movie, picks=keys, must_have_show=keys[0], starred=keys))
        shows += _shows(4, start_in_ms, movie)
    plan = plan_scans(entries, shows, "balanced", now_ms=NOW)
    assert plan.can_start and _within_limits(plan)
    gaps = list(_gaps(plan).values())
    assert max(gaps) - min(gaps) < 0.1 and max(gaps) <= 15.0


@pytest.mark.parametrize(("shows", "stars", "star_gap"), [(6, 1, 3.0), (6, 2, 4.5), (8, 1, 3.0), (6, 4, 8.0), (16, 1, 10.0)])
def test_other_shows_give_way_in_the_last_day(shows: int, stars: int, star_gap: float) -> None:
    keys = [f"m1s{i}" for i in range(shows)]
    entry = _entry(picks=keys, must_have_show=keys[0], starred=keys[:stars])
    plan = plan_scans([entry], _shows(shows, 5 * HOUR_MS), "balanced", now_ms=NOW)
    gaps = _gaps(plan)
    assert plan.can_start and _within_limits(plan)
    assert max(gaps[k] for k in keys[:stars]) <= star_gap
    assert all(gaps[keys[0]] * 2 < gaps[k] <= 30.01 for k in keys[stars:])


def test_stars_are_checked_and_survive_saving(tmp_path) -> None:
    entry = _entry(picks=["a", "b"], must_have_show="a", starred=["a", "b"])
    assert entry.stars == ("a", "b")
    path = tmp_path / "watchlist.json"
    save_watchlist([entry], path)
    assert load_watchlist(path)[0] == entry
    assert "starred" not in _entry(picks=["a"]).to_dict()  # files without stars stay as they were
    for bad in (
        {"picks": ["a"], "starred": ["b"]},
        {"follows": [{"theatres": ["T"]}], "skips": ["a"], "starred": ["a"]},
        {"picks": list("abcde"), "starred": list("abcde")},
        {"picks": list("abcde"), "must_have_show": "e", "starred": list("abcd")},
    ):
        with pytest.raises(WatchlistError):
            _entry(**bad)

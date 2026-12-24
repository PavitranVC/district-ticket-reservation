"""[Multi 7] regression tests: real MultiSweepRunner, fake pages, fake clock."""

from __future__ import annotations

import asyncio
import contextlib
import json
import random
import re
from pathlib import Path
from typing import Any

import pytest

from src.multi_sweep import MultiSweepRunner
from src.multi_viewer import MultiViewer
from src.pattern_tracker import _CaptchaBlockError
from src.run_catalog import RunCatalog
from src.scan_planner import HOUR_MS
from src.watchlist import save_watchlist
import track_movies as tm
from tests.test_multi_sweep import (
    FakeClock,
    _make_cfg,
    _make_entry,
    _make_seats,
    _make_show,
    _max_rolling_1h,
)

MIN = 60_000


class Sim:
    """Real runner + real catalog on temp files; fake loaders, clock and sleep."""

    def __init__(
        self, tmp_path: Path, movies: int = 1, shows: int = 6, catalog_path: Path | None = None
    ) -> None:
        self.catalog_path = catalog_path or tmp_path / "catalog.db"
        self.clock = FakeClock()
        self.loads: list[tuple[int, str]] = []
        self.reads: dict[str, list[int]] = {}
        self.failing = False
        self.blocking = False
        self.catalog = RunCatalog(self.catalog_path)
        self.entries = []
        self.shows: dict[str, list[dict[str, Any]]] = {}
        for m in range(movies):
            _run, entry = _make_entry(
                self.catalog,
                movie_id=str(7000 + m),
                slug=f"multi7-{m}",
                title=f"Multi Seven {m}",
                dates=("2026-12-31",),
                time_range={"start": "00:00", "end": "23:59"},
                alert_style="off",
                suffix=f"s{m}",
            )
            self.entries.append(entry)
            self.shows[entry.run_id] = [self.show(entry, i) for i in range(shows)]
        self.runner = self._new_runner()

    @staticmethod
    def show(entry, i: int) -> dict[str, Any]:
        return _make_show(entry, show_date="2026-12-31", show_time=f"{10 + i:02d}:00", idx=i + 1)

    def _new_runner(self) -> MultiSweepRunner:
        return MultiSweepRunner(
            self.catalog,
            self.entries,
            _make_cfg(),
            mode="Balanced",
            movie_loader=self._movie,
            seat_reader=self._seat,
            block_alert_sender=self._alert,
            crash_alert_sender=self._alert,
            clock_ms=self.clock,
            sleep_fn=self._sleep,
            rng=random.Random(7),
            max_movie_refreshes_per_step=len(self.entries),
            max_seat_reads_per_step=6,
        )

    async def _sleep(self, seconds: float) -> None:
        self.clock.advance_ms(int(seconds * 1000) + 1)

    async def _alert(self, *_a: Any) -> bool:
        return True

    def _hit(self, kind: str) -> None:
        self.loads.append((self.clock(), kind))
        if self.blocking:
            raise _CaptchaBlockError("HTTP 429", "https://www.district.in/movies/x", 429)
        if self.failing:
            raise RuntimeError("page down")

    async def _movie(self, entry, _ts):
        self._hit("movie")
        return entry.title, list(self.shows[entry.run_id])

    async def _seat(self, _entry, show, _url, _ts):
        self._hit("seat")
        self.reads.setdefault(show["show_key"], []).append(self.clock())
        return _make_seats(open_cols={1, 2}), "top"

    def restart(self) -> None:
        self.catalog.close()
        self.catalog = RunCatalog(self.catalog_path)
        self.runner = self._new_runner()

    def run_for(self, minutes: float) -> list[str]:
        end = self.clock() + int(minutes * MIN)
        statuses = []
        while self.clock() < end:
            statuses.append(asyncio.run(self.runner.step()).status)
            self.clock.advance_ms(MIN)
        return statuses


def test_far_shows_read_at_most_twice_in_two_hours_even_after_restart(tmp_path: Path) -> None:
    sim = Sim(tmp_path)
    sim.run_for(120)
    assert len(sim.reads) == 6
    assert max(len(v) for v in sim.reads.values()) <= 2
    sim.restart()
    sim.reads.clear()
    sim.run_for(120)
    assert max((len(v) for v in sim.reads.values()), default=0) <= 2


def _assert_new_show_read_often(sim: Sim) -> None:
    entry = sim.entries[0]
    added = sim.show(entry, 8)
    sim.shows[entry.run_id].append(added)
    sim.run_for(150)
    times = sim.reads[added["show_key"]]
    window = [t for t in times if t < times[0] + 115 * MIN]
    gaps = [(b - a) / MIN for a, b in zip(window, window[1:])]
    assert len(window) >= 13, gaps
    assert max(gaps) <= 10, gaps


def test_show_added_later_is_read_often(tmp_path: Path) -> None:
    sim = Sim(tmp_path, shows=2)
    sim.run_for(30)
    _assert_new_show_read_often(sim)


def test_show_added_later_is_read_often_after_an_interruption(tmp_path: Path) -> None:
    sim = Sim(tmp_path, shows=2)
    sim.run_for(30)
    sim.clock.advance_ms(3 * HOUR_MS)
    during_gap = sim.show(sim.entries[0], 7)
    sim.shows[sim.entries[0].run_id].append(during_gap)
    sim.restart()
    sim.run_for(60)
    assert len(sim.reads[during_gap["show_key"]]) <= 2
    _assert_new_show_read_often(sim)


def test_no_two_page_loads_within_ten_seconds(tmp_path: Path) -> None:
    sim = Sim(tmp_path, movies=2)
    sim.run_for(45)
    sim.restart()
    asyncio.run(sim.runner.step())
    times = [t for t, _ in sim.loads]
    assert len(times) > 12
    assert min(b - a for a, b in zip(times, times[1:])) >= 10_000
    rows = [r[0] for r in sim.catalog._conn.execute("SELECT loaded_at_ms FROM run_page_loads ORDER BY id")]
    assert rows == times


def test_click_fallback_pauses_between_its_two_loads_and_reserves_both(tmp_path: Path) -> None:
    sim = Sim(tmp_path, shows=1)
    times: list[int] = []
    rows_at_start: list[list[str]] = []

    async def empty_direct(_e, _s, _u, _ts):
        times.append(sim.clock())
        return [], "top"

    async def click(_e, _s, _ts):
        rows_at_start.append(
            [r[0] for r in sim.catalog._conn.execute("SELECT kind FROM run_page_loads ORDER BY id")]
        )
        times.append(sim.clock())
        await sim.runner.wait_between_loads()
        times.append(sim.clock())
        return _make_seats(open_cols={1, 2}), "top", ""

    sim.runner = MultiSweepRunner(
        sim.catalog, sim.entries, _make_cfg(), movie_loader=sim._movie, seat_reader=empty_direct,
        click_reader=click, clock_ms=sim.clock, sleep_fn=sim._sleep,
    )
    asyncio.run(sim.runner.step())
    assert rows_at_start == [["movie_page", "seat_read", "click_fallback", "seat_read"]]
    assert min(b - a for a, b in zip(times, times[1:])) >= 10_000
    last = sim.catalog._conn.execute("SELECT MAX(loaded_at_ms) FROM run_page_loads").fetchone()[0]
    assert last == times[-1]


def test_click_fallback_is_skipped_when_budget_is_too_small(tmp_path: Path) -> None:
    for with_direct_url in (True, False):
        sim = Sim(tmp_path / str(with_direct_url), shows=1)
        if not with_direct_url:
            sim.shows[sim.entries[0].run_id][0]["seat_url"] = ""
        clicks: list[int] = []

        async def empty_direct(_e, _s, _u, _ts):
            return [], "top"

        async def click(_e, _s, _ts):
            clicks.append(1)
            return [], "top", ""

        sim.runner = MultiSweepRunner(
            sim.catalog, sim.entries, _make_cfg(), movie_loader=sim._movie, seat_reader=empty_direct,
            click_reader=click, clock_ms=sim.clock, sleep_fn=sim._sleep,
        )
        # 57 earlier loads: movie page = 58, direct read = 59, only one slot left.
        for _ in range(57 if with_direct_url else 58):
            sim.catalog.reserve_page_load(None, kind="failed", now_ms=sim.clock() - 30 * MIN)
        asyncio.run(sim.runner.step())
        assert clicks == []
        assert sim.catalog.count_recent_page_loads(sim.clock()) <= 60


def test_failing_pages_back_off_and_leave_one_gap(tmp_path: Path) -> None:
    for movies in (1, 2):
        sim = Sim(tmp_path / str(movies), movies=movies, shows=3)
        sim.run_for(5)
        sim.failing = True
        start = sim.clock()  # fails straight after healthy scanning
        sim.run_for(90)
        sim.restart()
        sim.run_for(90)
        times = [t for t, _ in sim.loads if t >= start]
        assert _max_rolling_1h(times) <= 12, len(times)
        assert sim.catalog.get_global_block_state().block_count == 0
        for entry in sim.entries:
            gaps = sim.catalog.list_gaps(entry.run_id)
            assert len(gaps) == 1, gaps
            assert gaps[0]["ended_at_ms"] is None
        sim.failing = False
        before = len(sim.loads)
        sim.run_for(45)
        assert len(sim.loads) > before


def test_movie_backoff_steps_are_saved(tmp_path: Path) -> None:
    sim = Sim(tmp_path, shows=0)
    sim.failing = True
    sim.run_for(3)
    sim.restart()
    sim.run_for(100)
    times = [t for t, _ in sim.loads]
    gaps = [round((b - a) / MIN) for a, b in zip(times, times[1:])]
    for got, want in zip(gaps, [2, 4, 8, 16, 30, 30]):
        assert want <= got <= want + 2, gaps


def test_block_resumes_by_itself_without_early_loads_after_restart(tmp_path: Path) -> None:
    sim = Sim(tmp_path, shows=2)
    sim.blocking = True
    first = asyncio.run(sim.runner.step())
    assert first.status == "BLOCKED"
    sim.blocking = False
    sim.restart()
    statuses = sim.run_for(45)
    assert "OK" in statuses
    assert all(t >= first.next_wake_ms for t, _ in sim.loads[1:])
    assert len(sim.loads) > 1


def test_older_catalog_is_migrated_and_old_shows_are_not_new(tmp_path: Path) -> None:
    sim = Sim(tmp_path, shows=3)
    sim.run_for(5)
    with sim.catalog._conn:
        sim.catalog._conn.execute("DROP TABLE run_scan_state")
        sim.catalog._conn.execute("DROP TABLE run_shows")
    sim.restart()
    sim.reads.clear()
    sim.run_for(60)
    assert max((len(v) for v in sim.reads.values()), default=0) <= 1
    assert sim.catalog.list_live_runs()


def test_start_plan_uses_saved_show_listing(tmp_path: Path) -> None:
    paths = tm.TrackerPaths.under(tmp_path)
    paths.catalog_path.parent.mkdir(parents=True, exist_ok=True)
    sim = Sim(tmp_path, catalog_path=paths.catalog_path)
    save_watchlist(sim.entries, paths.watchlist_path)
    launcher = tm.MultiMovieLauncher(paths, clock_ms=sim.clock, print_fn=lambda _m: None)

    def _new_keys() -> tuple[set[str], int]:
        plan, _ = launcher.compute_start_plan()
        return {p.show_key for p in plan.show_plans if p.treated_as_new}, len(plan.show_plans)

    sim.run_for(5)
    assert _new_keys() == (set(), 6)

    sim.run_for(25)
    added = sim.show(sim.entries[0], 8)
    sim.shows[sim.entries[0].run_id].append(added)
    sim.run_for(25)
    assert _new_keys() == ({added["show_key"]}, 7)


def test_archive_retry_page_contains_snapshots_scanned_after_interruption(tmp_path: Path) -> None:
    sim = Sim(tmp_path, shows=2)
    sim.run_for(5)
    run_id = sim.entries[0].run_id
    viewer = MultiViewer(sim.catalog, report_dir=tmp_path / "report", clock_ms=sim.clock)

    def _boom(phase: str) -> None:
        if phase == "REPORT_BUILT":
            raise RuntimeError("power cut")

    def _page_data() -> dict[str, Any]:
        html = viewer.run_page_path(run_id).read_text(encoding="utf-8")
        match = re.search(r'id="timeline-data">(.*?)</script>', html, re.S)
        assert match is not None
        return json.loads(match.group(1))

    with pytest.raises(RuntimeError):
        sim.catalog.archive_run(
            run_id, report_builder=viewer.archive_report_builder, _phase_hook=_boom, now_ms=sim.clock()
        )
    before = _page_data()

    added = sim.show(sim.entries[0], 8)
    sim.shows[run_id].append(added)
    sim.run_for(30)
    assert added["show_key"] in sim.reads

    done = sim.catalog.archive_run(run_id, report_builder=viewer.archive_report_builder, now_ms=sim.clock())
    assert done.user_choice == "ARCHIVED"
    after = _page_data()
    assert added["show_key"] not in json.dumps(before)
    assert added["show_key"] in json.dumps(after)
    assert after["snapshot_count"] > before["snapshot_count"]


def test_real_runner_waits_out_block_through_sweep_sessions(tmp_path: Path) -> None:
    class _Stop(Exception):
        pass

    sim = Sim(tmp_path, shows=2)
    events: list[str] = []

    @contextlib.asynccontextmanager
    async def _session():
        events.append("open")
        try:
            yield sim.runner
        finally:
            events.append("close")

    def _run(sleep_fn, after_step) -> None:
        asyncio.run(
            tm.run_sweep_sessions(
                _session, catalog=sim.catalog, clock_ms=sim.clock, sleep_fn=sleep_fn,
                print_fn=lambda _m: None, after_step=after_step,
            )
        )

    async def _stop_mid_pause(seconds: float) -> None:
        await sim._sleep(seconds)
        if sim.clock() >= sim.loads[0][0] + 10 * MIN:
            raise _Stop

    sim.blocking = True
    with pytest.raises(_Stop):
        _run(_stop_mid_pause, None)
    until = sim.catalog.get_global_block_state().block_until_ms
    assert events == ["open", "close"]
    assert len(sim.loads) == 1 and sim.clock() < until

    # Fresh catalog and runner while the pause is still running.
    sim.blocking = False
    sim.restart()
    events.clear()

    def _stop_after_resume() -> None:
        if len(sim.loads) > 1:
            raise _Stop

    with pytest.raises(_Stop):
        _run(sim._sleep, _stop_after_resume)
    assert events == ["open", "close"]
    assert len(sim.loads) > 1
    assert all(t >= until for t, _ in sim.loads[1:])


def test_three_failed_loads_in_a_row_pause_all_loads_and_survive_restart(tmp_path: Path) -> None:
    sim = Sim(tmp_path, shows=6)

    async def _failing_seat(_entry, _show, _url, _ts):
        sim.loads.append((sim.clock(), "seat"))
        raise RuntimeError("page down")

    sim._seat = _failing_seat
    sim.restart()
    result = asyncio.run(sim.runner.step())
    assert [kind for _t, kind in sim.loads] == ["movie", "seat", "seat", "seat"]
    assert result.next_wake_ms == sim.catalog.get_failure_pause_until_ms() > sim.clock()
    sim.restart()
    assert asyncio.run(sim.runner.step()).status == "BACKOFF"
    assert len(sim.loads) == 4
    assert sim.catalog.get_global_block_state().block_count == 0

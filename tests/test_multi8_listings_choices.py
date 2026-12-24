"""[Multi 8] full listings and flexible choices: real runner and date reader, fake pages."""

from __future__ import annotations

import asyncio
import json
import os
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import src.pattern_tracker as pattern_tracker
import track_movies as tm
from src.multi_sweep import (
    MultiSweepRunner,
    _match_entry_session_for_click,
    _read_seat_map_by_click_readonly_entry,
    matches_watchlist_entry,
    read_all_show_listings,
)
from src.run_catalog import RunCatalog
from src.watchlist import (
    FORMAT_NOT_SHOWN,
    FollowRule,
    WatchlistError,
    WatchlistWatcher,
    build_watchlist_entry,
    load_watchlist,
    save_watchlist,
    validate_entry,
)
from tests.test_multi_sweep import FakeClock, _make_cfg, _make_entry, _make_seats

MIN = 60_000
SAT, SUN, MON = "2026-12-26", "2026-12-27", "2026-12-28"
PALAZZO, GALAXY, OTHER = "PVR Palazzo", "Galaxy Cinema", "Other Screens"


def _session(theatre: str, time_text: str, fmt: str = "IMAX 2D", tag: str = "") -> dict[str, Any]:
    slug = re.sub(r"\W+", "-", f"{theatre}-{time_text}-{tag}").lower()
    return {
        "theatre_name": theatre,
        "time_text": time_text,
        "format_text": fmt,
        "href": f"/movies/seat-layout/{slug}",
        "dom_index": 1,
        "is_available": True,
    }


class FakeDatePage:
    """District movie page with date pills. ``stuck`` dates ignore clicks."""

    def __init__(self, sessions: dict[str, list[dict[str, Any]]]) -> None:
        self.sessions = sessions
        self.url = "https://www.district.in/movies/x-MV1"
        self.active = next(iter(sessions))
        self.shown = self.active
        self.stuck: set[str] = set()
        self.frozen: set[str] = set()  # becomes active but keeps the old sessions
        self.unmarked: set[str] = set()  # sessions change but the pill never becomes active
        self.use_href = False
        self.active_pill_unlinked = False  # linked pills whose active one has no href
        self.gotos: list[str] = []
        self.on_goto = lambda url: None

    def _href(self, day: str) -> str:
        if self.active_pill_unlinked:
            return "" if day == self.active else f"?fromdate={day}"
        return f"?fromdate={day}" if self.use_href else ""

    async def goto(self, url: str, **_kw: Any) -> Any:
        self.gotos.append(url)
        self.on_goto(url)
        match = re.search(r"fromdate=([\d-]+)", url)
        if match:
            self.active = self.shown = match.group(1)
        return SimpleNamespace(status=200)

    async def wait_for_timeout(self, _ms: int) -> None:
        return None

    async def wait_for_selector(self, _selector: str, **_kw: Any) -> None:
        return None

    def locator(self, selector: str) -> Any:
        async def click() -> None:
            match = re.search(r'data-bot-date-idx="(\d+)"', selector)
            if not match:
                return
            day = list(self.sessions)[int(match.group(1))]
            if day in self.stuck or self.use_href:
                return
            if day in self.unmarked:
                self.shown = day
                return
            self.active = day
            if day not in self.frozen:
                self.shown = day

        return SimpleNamespace(first=SimpleNamespace(click=click))

    async def evaluate(self, script: str) -> Any:
        if script == pattern_tracker._EXTRACT_DATES_JS:
            return [
                {"dom_idx": i, "text": day, "href": self._href(day), "is_active": day == self.active}
                for i, day in enumerate(self.sessions)
            ]
        if script == pattern_tracker._EXTRACT_SESSIONS_JS:
            return [dict(s) for s in self.sessions[self.shown]]
        if "h1" in script:
            return "Multi Eight"
        if "edgesuite" in script:
            return None
        return {"rate_limit": False, "empty_hydration": False}


@pytest.fixture(autouse=True)
def _no_click_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _no_sleep(_s: float) -> None:
        return None

    monkeypatch.setattr(pattern_tracker, "asyncio", SimpleNamespace(sleep=_no_sleep))


class Rig:
    """Real runner + real date reader + real catalog, with a fake page and clock."""

    def __init__(self, tmp_path: Path, page: FakeDatePage, **entry_kwargs: Any) -> None:
        self.page = page
        self.clock = FakeClock()
        self.catalog = RunCatalog(tmp_path / "catalog.db")
        kwargs: dict[str, Any] = dict(
            movie_id="8001",
            slug="multi8",
            title="Multi Eight",
            theatres=(PALAZZO,),
            dates=(SAT, SUN, MON),
            time_range={"start": "00:00", "end": "23:59"},
            alert_style="off",
        )
        kwargs.update(entry_kwargs)
        self.run, self.entry = _make_entry(self.catalog, **kwargs)
        self.reads: list[str] = []
        self.waits: list[float] = []
        self.runner = self.new_runner([self.entry])

    def new_runner(self, entries: Any, **kwargs: Any) -> MultiSweepRunner:
        async def movie(entry: Any, _ts: int) -> Any:
            return await read_all_show_listings(
                self.page, _make_cfg(), entry.link, entry.title,
                date_gate=self.runner.date_goto_gate(entry.key),
            )

        async def seat(_e: Any, show: Any, _u: str, _ts: int) -> Any:
            self.reads.append(show["show_key"])
            return _make_seats(open_cols={1, 2}), "top"

        async def sleep(seconds: float) -> None:
            self.waits.append(seconds)
            self.clock.advance_ms(int(seconds * 1000) + 1)

        return MultiSweepRunner(
            self.catalog, entries, _make_cfg(), movie_loader=movie, seat_reader=seat,
            clock_ms=self.clock, sleep_fn=sleep, max_seat_reads_per_step=6, **kwargs,
        )

    def step(self, after_minutes: int = 0) -> Any:
        """Step once, or every minute for ``after_minutes`` so the run never looks interrupted.

        Returns the first result that loaded a movie page, else the last one.
        """
        if not after_minutes:
            return asyncio.run(self.runner.step())
        results = []
        for _ in range(after_minutes):
            self.clock.advance_ms(MIN)
            results.append(asyncio.run(self.runner.step()))
        return next((r for r in results if r.movie_pages_loaded), results[-1])

    def listing(self) -> list[dict[str, Any]]:
        return self.catalog.get_listing(self.entry.key)

    def find(self, theatre: str, day: str) -> dict[str, Any]:
        return next(s for s in self.listing() if s["theatre_name"] == theatre and s["show_date"] == day)


def _three_day_page() -> FakeDatePage:
    return FakeDatePage(
        {
            SAT: [_session(PALAZZO, "10:00 AM", tag="sat")],
            SUN: [_session(PALAZZO, "10:00 AM", tag="sun"), _session(GALAXY, "06:00 PM", tag="sun")],
            MON: [_session(PALAZZO, "10:00 AM", tag="mon")],
        }
    )


def test_all_dates_and_unchosen_theatres_listed_but_not_scanned(tmp_path: Path) -> None:
    rig = Rig(tmp_path, _three_day_page())
    rig.step()
    assert {(s["theatre_name"], s["show_date"]) for s in rig.listing()} == {
        (PALAZZO, SAT), (PALAZZO, SUN), (GALAXY, SUN), (PALAZZO, MON)
    }
    galaxy = rig.find(GALAXY, SUN)["show_key"]
    assert len(rig.reads) == 3 and galaxy not in rig.reads
    with rig.catalog.open_run_store(rig.run.run_id) as store:
        assert store.get_show_meta(galaxy) is None


@pytest.mark.parametrize("broken", ["stuck", "frozen", "unmarked", "empty"])
def test_unconfirmed_date_keeps_old_list_as_stale_and_others_update(tmp_path: Path, broken: str) -> None:
    page = _three_day_page()
    rig = Rig(tmp_path, page)
    rig.step()
    page.sessions[MON].append(_session(PALAZZO, "09:00 PM", tag="mon-new"))
    if broken == "empty":
        page.sessions[SUN] = []
    else:
        getattr(page, broken).add(SUN)
    result = rig.step(after_minutes=25)
    assert result.status == "OK"
    sunday = [s for s in rig.listing() if s["show_date"] == SUN]
    assert len(sunday) == 2 and all(s["stale"] and s["listed_now"] for s in sunday)
    monday = [s for s in rig.listing() if s["show_date"] == MON]
    assert len(monday) == 2 and not any(s["stale"] for s in monday)
    assert not any(s["show_date"] == SUN and s["show_time"] != "10:00 AM" and s["theatre_name"] == PALAZZO
                   for s in rig.listing())


def test_every_date_opening_empty_is_a_successful_empty_scan(tmp_path: Path) -> None:
    page = _three_day_page()
    rig = Rig(tmp_path, page)
    rig.step()
    page.sessions = {day: [] for day in page.sessions}
    for _ in range(3):
        assert rig.step(after_minutes=25).status == "OK"
    assert rig.catalog.get_failure_pause_until_ms() == 0
    assert len(rig.listing()) == 4 and all(s["stale"] and s["listed_now"] for s in rig.listing())
    assert rig.catalog.get_run(rig.run.run_id).empty_scans_count >= 3


def test_every_date_failing_is_a_failed_movie_load(tmp_path: Path) -> None:
    page = _three_day_page()
    rig = Rig(tmp_path, page)
    rig.step()
    page.stuck = set(page.sessions)
    page.active = "none"
    assert rig.step(after_minutes=25).status == "ERROR"
    assert len(rig.listing()) == 4 and all(s["stale"] for s in rig.listing())


def test_removed_shows_and_dates_are_kept_but_flagged_not_listed(tmp_path: Path) -> None:
    page = _three_day_page()
    rig = Rig(tmp_path, page)
    rig.step()
    del page.sessions[MON]
    page.sessions[SUN] = page.sessions[SUN][:1]
    rig.reads.clear()
    rig.step(after_minutes=60)
    gone = {(s["theatre_name"], s["show_date"]) for s in rig.listing() if not s["listed_now"]}
    assert gone == {(GALAXY, SUN), (PALAZZO, MON)}
    assert rig.find(PALAZZO, MON)["show_key"] not in rig.reads


def test_unknown_format_has_its_own_label_and_key(tmp_path: Path) -> None:
    page = FakeDatePage({SAT: [_session(PALAZZO, "10:00 AM", "2D", "a"), _session(PALAZZO, "10:00 AM", "", "b")]})
    rig = Rig(tmp_path, page, formats=("2D",))
    rig.step()
    by_format = {s["format_label"]: s["show_key"] for s in rig.listing()}
    assert set(by_format) == {"2D", FORMAT_NOT_SHOWN}
    assert by_format["2D"].endswith("|2D") and by_format[FORMAT_NOT_SHOWN] != by_format["2D"]
    assert rig.reads == [by_format["2D"]]
    unknown = next(s for s in rig.listing() if s["format_label"] == FORMAT_NOT_SHOWN)
    assert matches_watchlist_entry(unknown, _choice_entry(follows=[FollowRule(formats=(FORMAT_NOT_SHOWN,))]))


def test_date_fallback_goto_is_paced_reserved_and_budgeted(tmp_path: Path) -> None:
    page = _three_day_page()
    page.use_href = True
    rig = Rig(tmp_path, page)
    at_goto: list[tuple[int, int]] = []
    page.on_goto = lambda url: at_goto.append(
        (rig.clock(), rig.catalog._conn.execute("SELECT COUNT(*) FROM run_page_loads").fetchone()[0])
    )
    rig.runner.max_seat_reads_per_step = 1
    rig.step()
    # Initial page, then one fallback for Sunday and one for Monday, each reserved first.
    assert [count for _t, count in at_goto] == [1, 2, 3]
    assert min(b[0] - a[0] for a, b in zip(at_goto, at_goto[1:])) >= 10_000
    rows = rig.catalog._conn.execute(
        "SELECT kind, outcome, run_id FROM run_page_loads ORDER BY id LIMIT 3"
    ).fetchall()
    # Date pages belong to no run, so they never count as a finished movie refresh.
    assert [tuple(r) for r in rows] == [("movie_page", "ok", rig.run.run_id)] + [("movie_page", "ok", None)] * 2


def test_no_budget_means_no_fallback_goto_and_a_stale_date(tmp_path: Path) -> None:
    page = _three_day_page()
    page.use_href = True
    rig = Rig(tmp_path, page)
    for _ in range(59):
        assert rig.catalog.reserve_page_load(None, kind="movie_page", now_ms=rig.clock()) is not None
    rig.step()
    assert len(page.gotos) == 1
    assert rig.catalog.get_listing_dates(rig.entry.key)[SUN]["stale"]
    assert rig.catalog.count_recent_page_loads(rig.clock()) == 60


def test_click_fallback_date_goto_does_not_stamp_the_seat_slot(tmp_path: Path) -> None:
    page = _three_day_page()
    page.use_href = True
    rig = Rig(tmp_path, page)
    ids = rig.catalog.reserve_page_loads(rig.run.run_id, kinds=("click_fallback", "seat_read"), now_ms=rig.clock())
    rig.runner._fallback_seat_load_id = ids[1]
    stamped_at = rig.clock()
    asyncio.run(
        _read_seat_map_by_click_readonly_entry(
            page, _make_cfg(), rig.entry,
            {"theatre_name": "Nobody", "show_date": SUN, "show_time": "10:00 AM", "date_label": SUN},
            date_gate=rig.runner.date_goto_gate(rig.entry.key),
        )
    )
    assert rig.runner._fallback_seat_load_id == ids[1]
    assert len(page.gotos) == 2 and rig.waits
    seat_time = rig.catalog._conn.execute(
        "SELECT loaded_at_ms FROM run_page_loads WHERE id = ?", (ids[1],)
    ).fetchone()[0]
    assert seat_time == stamped_at


def _new_flags(rig: Rig) -> dict[tuple[str, str, str], bool]:
    listed = rig.catalog.get_listed_shows(rig.run.run_id)
    return {
        (s["theatre_name"], s["show_date"], s["show_time"]): not listed[s["show_key"]][1]
        for s in rig.listing()
    }


def test_only_genuinely_new_shows_count_as_new(tmp_path: Path) -> None:
    page = _three_day_page()
    rig = Rig(tmp_path, page)
    rig.step()
    assert not any(_new_flags(rig).values()) and len(_new_flags(rig)) == 4  # unchosen recorded too
    # Upgrade from Multi 7: the run already had scans but no saved listing.
    with rig.catalog._conn:
        rig.catalog._conn.execute("DELETE FROM listed_shows")
        rig.catalog._conn.execute("DELETE FROM listed_dates")
        rig.catalog._conn.execute("UPDATE run_scan_state SET listing_done = 0")
    page.sessions[SAT].append(_session(PALAZZO, "01:00 PM", tag="upgrade"))
    rig.step(after_minutes=25)
    assert not _new_flags(rig)[(PALAZZO, SAT, "01:00 PM")]

    page.stuck.add(SUN)
    rig.step(after_minutes=25)
    rig.step(after_minutes=25)  # unread for more than two refresh intervals
    page.stuck.clear()
    page.sessions[SUN].append(_session(PALAZZO, "02:00 PM", tag="after-stale"))
    page.sessions[SAT].append(_session(PALAZZO, "03:00 PM", tag="normal"))
    page.sessions["2026-12-29"] = [_session(PALAZZO, "10:00 AM", tag="tue")]
    rig.step(after_minutes=25)
    flags = _new_flags(rig)
    assert not flags[(PALAZZO, SUN, "02:00 PM")]
    assert flags[(PALAZZO, SAT, "03:00 PM")]
    assert flags[(PALAZZO, "2026-12-29", "10:00 AM")]
    assert not flags[(GALAXY, SUN, "06:00 PM")]


def test_one_failed_refresh_does_not_hide_a_new_show(tmp_path: Path) -> None:
    page = _three_day_page()
    rig = Rig(tmp_path, page)
    rig.step()
    good = dict(page.sessions)
    page.stuck, page.active = set(good), "none"
    assert rig.step(after_minutes=20).status == "ERROR"
    page.stuck, page.active = set(), SAT
    page.sessions[SUN] = good[SUN] + [_session(PALAZZO, "02:00 PM", tag="after-failure")]
    assert rig.step(after_minutes=5).movie_pages_loaded == 1
    assert _new_flags(rig)[(PALAZZO, SUN, "02:00 PM")]


def test_date_never_read_stays_exempt(tmp_path: Path) -> None:
    page = _three_day_page()
    page.stuck.add(SUN)
    rig = Rig(tmp_path, page)
    rig.step()
    page.stuck.clear()
    rig.step(after_minutes=20)
    assert not _new_flags(rig)[(GALAXY, SUN, "06:00 PM")]


def test_menu_saved_listing_does_not_make_an_upgraded_run_all_new(tmp_path: Path) -> None:
    page = _three_day_page()
    rig = Rig(tmp_path, page)
    rig.step()
    # Back to a Multi 7 catalog (no per-run flag), with a listing saved by the menu.
    with rig.catalog._conn:
        rig.catalog._conn.execute("ALTER TABLE run_scan_state DROP COLUMN listing_done")
        rig.catalog._conn.execute("DELETE FROM run_shows")
    rig.catalog.close()
    rig.catalog = RunCatalog(tmp_path / "catalog.db")
    rig.runner = rig.new_runner([rig.entry])
    assert not rig.catalog.has_full_listing(rig.run.run_id) and rig.listing()
    rig.step(after_minutes=20)
    assert len(_new_flags(rig)) == 4 and not any(_new_flags(rig).values())
    assert rig.catalog.has_full_listing(rig.run.run_id)


def test_active_pill_that_is_no_longer_a_link_is_still_recognised(tmp_path: Path) -> None:
    page = _three_day_page()
    page.active_pill_unlinked = True
    rig = Rig(tmp_path, page)
    rig.step()
    assert {s["show_date"] for s in rig.listing()} == {SAT, SUN, MON}
    assert not any(s["stale"] for s in rig.listing())


def test_click_fallback_only_takes_another_format_when_it_is_alone() -> None:
    entry = _choice_entry(picks=["k"])
    show = {**_show(PALAZZO, SAT), "show_key": "k"}
    flat, four_d = _session(PALAZZO, "10:00 AM", "2D", "a"), _session(PALAZZO, "10:00 AM", "4DX", "b")
    imax = _session(PALAZZO, "10:00 AM", "IMAX 2D", "c")
    assert _match_entry_session_for_click([flat, four_d], show, entry) is None
    assert _match_entry_session_for_click([flat, imax], show, entry) is imax
    assert _match_entry_session_for_click([flat], show, entry) is flat


def test_new_pick_is_scanned_next_step_without_restart_and_is_not_new(tmp_path: Path) -> None:
    page = _three_day_page()
    wl = tmp_path / "watchlist.json"
    rig = Rig(tmp_path, page)
    save_watchlist([rig.entry], wl)
    watcher = WatchlistWatcher(wl)
    watcher.poll()
    rig.runner = rig.new_runner(watcher.entries, watchlist_watcher=watcher)
    rig.step()
    galaxy = rig.find(GALAXY, SUN)["show_key"]
    gotos = len(page.gotos)

    data = rig.entry.to_dict()
    data["picks"] = [galaxy]
    save_watchlist([data], wl)
    rig.step(after_minutes=2)
    assert galaxy in rig.reads and len(page.gotos) == gotos
    assert rig.catalog.get_listed_shows(rig.run.run_id)[galaxy][1]

    # Removing the movie stops reads and keeps history.
    save_watchlist([], wl)
    rig.reads.clear()
    assert rig.step(after_minutes=200).status == "IDLE"
    assert not rig.reads and len(rig.listing()) == 4

    save_watchlist([data], wl)  # added again
    assert rig.step(after_minutes=2).movie_pages_loaded == 1


def test_corrupt_or_missing_watchlist_keeps_last_good_and_warns_once(tmp_path: Path) -> None:
    wl = tmp_path / "watchlist.json"
    rig = Rig(tmp_path, _three_day_page())
    warnings: list[str] = []
    wl.write_text("{broken", encoding="utf-8")
    watcher = WatchlistWatcher(wl, warn=warnings.append)
    watcher.poll()
    rig.runner = rig.new_runner(watcher.entries, watchlist_watcher=watcher)
    assert rig.step().status == "IDLE" and rig.step(after_minutes=1).status == "IDLE"
    assert len(warnings) == 1

    save_watchlist([rig.entry], wl)
    assert rig.step(after_minutes=1).movie_pages_loaded == 1
    wl.write_text("{broken again", encoding="utf-8")
    rig.step(after_minutes=25)
    rig.step(after_minutes=1)
    assert len(warnings) == 2 and watcher.entries == [rig.entry]
    wl.unlink()
    assert rig.step(after_minutes=25).movie_pages_loaded == 1
    rig.step(after_minutes=1)
    assert len(warnings) == 3 and watcher.entries == [rig.entry]


def test_save_retries_a_windows_permission_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    real = os.replace
    calls: list[int] = []

    def flaky(src: Any, dst: Any) -> None:
        calls.append(1)
        if len(calls) < 3:
            raise PermissionError("in use")
        real(src, dst)

    monkeypatch.setattr("src.watchlist.os.replace", flaky)
    save_watchlist([_choice_entry(picks=["a"])], tmp_path / "watchlist.json")
    assert len(calls) == 3 and load_watchlist(tmp_path / "watchlist.json")[0].picks == ("a",)


LINK = "https://www.district.in/movies/multi8-movie-tickets-in-chennai-MV8001"


def _choice_entry(**kwargs: Any) -> Any:
    return build_watchlist_entry(
        link=LINK, run_id="run-1", title="Multi Eight", wanted_rows=("H",),
        seat_number_range={"min": 1, "max": 10}, seats_together=2, alert_style="off", **kwargs,
    )


def _show(theatre: str, day: str, time_text: str = "10:00 AM", fmt: str = "IMAX 2D") -> dict[str, str]:
    return {
        "show_key": f"{theatre}|{day}|{time_text}|{fmt}",
        "theatre_name": theatre, "show_date": day, "show_time": time_text, "format_label": fmt,
    }


def test_follows_combine_with_or_and_skip_beats_pick_and_follow() -> None:
    entry = _choice_entry(
        follows=[
            {"theatres": [PALAZZO], "formats": ["IMAX 2D"], "weekdays": ["Sat"]},
            {"theatres": [GALAXY]},
        ]
    )
    assert matches_watchlist_entry(_show(PALAZZO, SAT), entry)
    assert not matches_watchlist_entry(_show(PALAZZO, SUN), entry)
    assert not matches_watchlist_entry(_show(PALAZZO, SAT, fmt="2D"), entry)
    assert matches_watchlist_entry(_show(GALAXY, SUN, "11:55 PM", "2D"), entry)
    assert not matches_watchlist_entry(_show(OTHER, SAT), entry)

    other, followed = _show(OTHER, SAT), _show(GALAXY, SUN)
    both = _choice_entry(
        picks=[other["show_key"], followed["show_key"]],
        skips=[other["show_key"], followed["show_key"]],
        follows=[{"theatres": [GALAXY]}],
    )
    assert not matches_watchlist_entry(other, both)
    assert not matches_watchlist_entry(followed, both)
    assert matches_watchlist_entry(other, _choice_entry(picks=[other["show_key"]]))
    assert not matches_watchlist_entry(other, _choice_entry())
    with pytest.raises(WatchlistError):
        _choice_entry(follows=[{}])
    with pytest.raises(WatchlistError, match="dates"):
        _choice_entry(dates=[SAT], picks=["a"])


def test_must_have_must_be_trackable() -> None:
    with pytest.raises(WatchlistError, match="skips"):
        _choice_entry(follows=[{"theatres": [GALAXY]}], skips=["a"], must_have_show="a")
    with pytest.raises(WatchlistError, match="not tracked"):
        _choice_entry(picks=["b"], must_have_show="a")
    assert _choice_entry(picks=["a"], must_have_show="a").must_have_show == "a"


def test_old_file_converts_to_identical_follow_and_is_backed_up_once(tmp_path: Path) -> None:
    old = {
        "link": LINK, "key": "mv8001|chennai", "run_id": "run-1", "title": "Multi Eight",
        "chosen_theatres": [PALAZZO], "formats": ["IMAX 2D"], "dates": [MON], "weekdays": ["Sat"],
        "time_range": {"start": "10:00", "end": "18:00"}, "wanted_rows": ["H"],
        "seat_number_range": {"min": 1, "max": 10}, "seats_together": 2, "alert_style": "off",
        "must_have_show": "never-matched",
    }
    wl = tmp_path / "watchlist.json"
    original = json.dumps({"version": 1, "entries": [old]})
    wl.write_text(original, encoding="utf-8")
    entry = load_watchlist(wl)[0]
    assert wl.read_text(encoding="utf-8") == original and len(entry.follows) == 1

    shows = [
        _show(PALAZZO, SAT), _show(PALAZZO, MON), _show(PALAZZO, SUN), _show(GALAXY, SAT),
        _show(PALAZZO, SAT, "06:00 PM"), _show(PALAZZO, SAT, "06:01 PM"), _show(PALAZZO, SAT, "09:00 AM"),
        _show(PALAZZO, SAT, fmt="2D"), _show(PALAZZO, SAT, fmt=""), _show(PALAZZO, "bad-date"),
    ]
    assert [matches_watchlist_entry(s, entry) for s in shows] == [
        True, True, False, False, True, False, False, False, False, False
    ]

    backup = tmp_path / "watchlist.json.v1.bak"
    save_watchlist([entry], wl)
    assert backup.read_text(encoding="utf-8") == original
    saved = json.loads(wl.read_text(encoding="utf-8"))
    assert saved["version"] == 2 and "chosen_theatres" not in saved["entries"][0]
    assert load_watchlist(wl) == [entry]
    wl.write_text(original.replace("Multi Eight", "Later"), encoding="utf-8")
    save_watchlist([entry], wl)
    assert backup.read_text(encoding="utf-8") == original


@pytest.mark.parametrize(
    "change",
    [
        {"chosen_theatres": []}, {"formats": ["  "]}, {"dates": ["2026-02-30"]},
        {"dates": [], "weekdays": []}, {"time_range": {"start": "22:00", "end": "18:00"}},
    ],
)
def test_old_format_fields_are_still_validated(change: dict[str, Any]) -> None:
    raw = _choice_entry().to_dict()
    for key in ("picks", "skips", "follows"):
        del raw[key]
    raw.update(chosen_theatres=[PALAZZO], formats=["2D"], weekdays=["Sat"],
               time_range={"start": "10:00", "end": "18:00"})
    validate_entry(raw)
    with pytest.raises(WatchlistError):
        validate_entry({**raw, **change})


def test_edit_uses_saved_listing_and_keeps_picks_skips_and_other_follows(tmp_path: Path) -> None:
    paths = tm.TrackerPaths.under(tmp_path)
    with RunCatalog(paths.catalog_path, reports_dir=paths.report_dir / "runs") as catalog:
        run, entry = _make_entry(catalog, movie_id="8001", slug="multi8", title="Multi Eight")
        catalog.save_listing(
            entry.key,
            [{**_show(GALAXY, "2099-01-01"), "movie_name": "Multi Eight"}],
            read_dates={"2099-01-01"},
            now_ms=1,
        )
    data = entry.to_dict()
    data.update(
        picks=["p"], skips=["s"],
        follows=[
            FollowRule(theatres=(PALAZZO,), dates=(SUN,), weekdays=("Sat",)).to_dict(),
            FollowRule(theatres=(OTHER,)).to_dict(),
        ],
    )
    save_watchlist([data], paths.watchlist_path)
    answers = iter(["1", "1", "1", "", "", "", "", "", "", ""])
    output: list[str] = []
    launcher = tm.MultiMovieLauncher(
        paths=paths, input_fn=lambda _p: next(answers), print_fn=lambda *a: output.append(" ".join(map(str, a)))
    )
    updated = launcher.edit_movie_action()
    assert updated is not None
    assert any(GALAXY in line for line in output)  # offered from the saved listing
    assert updated.picks == ("p",) and updated.skips == ("s",)
    assert updated.follows[1] == FollowRule(theatres=(OTHER,))
    first = updated.follows[0]
    assert first.theatres == (GALAXY,)
    assert (first.dates, first.weekdays, first.time_range) == ((SUN,), ("Sat",), None)


def test_prestart_plan_includes_chosen_shows_not_scanned_yet(tmp_path: Path) -> None:
    with RunCatalog(tmp_path / "catalog.db") as catalog:
        run, entry = _make_entry(catalog, movie_id="8001", slug="multi8", title="Multi Eight", dates=(SAT,))
        catalog.save_listing(entry.key, [_show(PALAZZO, SAT), _show(GALAXY, SAT)], read_dates={SAT}, now_ms=1)
        planned = tm.collect_planned_shows_from_db([run], [entry], FakeClock()(), catalog=catalog)
    assert [p.theatre_name for p in planned] == [PALAZZO]


def test_multi7_catalog_gains_listing_tables_without_losing_data(tmp_path: Path) -> None:
    path = tmp_path / "catalog.db"
    with RunCatalog(path) as catalog:
        run, entry = _make_entry(catalog, movie_id="8001", slug="multi8", title="Multi Eight")
        catalog.record_listed_shows(run.run_id, {"k": None}, now_ms=5, baseline=False)
        with catalog._conn:
            catalog._conn.execute("DROP TABLE listed_shows")
            catalog._conn.execute("DROP TABLE listed_dates")
    with RunCatalog(path) as catalog:
        assert catalog.get_listed_shows(run.run_id) == {"k": (5, False)}
        assert catalog.get_listing(entry.key) == [] and catalog.get_run(run.run_id) is not None

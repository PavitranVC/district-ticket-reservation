"""Tests for Task 5: track_movies.py launcher, lock, backoff, and start_movie_tracker.bat."""

from __future__ import annotations

import asyncio
from collections import deque
import contextlib
from pathlib import Path
import subprocess
import sys

import pytest

from src.pattern_tracker import _CaptchaBlockError
from src.run_catalog import (
    RunCatalog,
    USER_CHOICE_ACTIVE,
    USER_CHOICE_ARCHIVED,
    USER_CHOICE_PAUSED,
)
from src.scan_planner import (
    DAY_MS,
    HOUR_MS,
    MAX_SEAT_READS_PER_HOUR,
    MAX_TOTAL_PAGE_LOADS_PER_HOUR,
    PlannedShow,
    plan_scans,
)
from src.watchlist import build_watchlist_entry, load_watchlist, save_watchlist
import track_movies as tm


REPO_ROOT = Path(__file__).resolve().parent.parent
BASE_NOW_MS = 1_798_000_000_000  # fixed deterministic epoch ms


class ScriptedIO:
    """Feeds scripted inputs and captures printed lines."""

    def __init__(self, answers: list[str]) -> None:
        self.answers = deque(answers)
        self.prompts: list[str] = []
        self.lines: list[str] = []

    def input_fn(self, prompt: str) -> str:
        self.prompts.append(prompt)
        if not self.answers:
            raise AssertionError(f"Unexpected extra prompt: {prompt!r}")
        return self.answers.popleft()

    def print_fn(self, message: str) -> None:
        self.lines.append(str(message))

    @property
    def output(self) -> str:
        return "\n".join(self.lines)


def _sample_page_info(
    title: str = "Interstellar",
    theatres: tuple[str, ...] = ("PVR Palazzo", "SPI Sathyam"),
    formats: tuple[str, ...] = ("IMAX 2D", "2D"),
    dates: tuple[str, ...] = ("2026-12-26", "2026-12-27"),
) -> tm.MoviePageInfo:
    return tm.MoviePageInfo(
        title=title,
        theatres=theatres,
        formats=formats,
        dates=dates,
    )


def _make_launcher(
    tmp_path: Path,
    answers: list[str],
    *,
    page_loader=None,
    open_fn=None,
    shows_provider=None,
    sweep_worker_factory=None,
    now_ms: int = BASE_NOW_MS,
    sleep_fn=None,
    mono_clock_fn=None,
) -> tuple[tm.MultiMovieLauncher, ScriptedIO, tm.TrackerPaths]:
    paths = tm.TrackerPaths.under(tmp_path)
    io = ScriptedIO(answers)
    launcher = tm.MultiMovieLauncher(
        paths,
        input_fn=io.input_fn,
        print_fn=io.print_fn,
        open_fn=open_fn or (lambda _url: True),
        page_loader=page_loader or (lambda _parsed, _ts: _sample_page_info()),
        shows_provider=shows_provider,
        sweep_worker_factory=sweep_worker_factory,
        clock_ms=lambda: now_ms,
        sleep_fn=sleep_fn or (lambda _s: None),
        mono_clock_fn=mono_clock_fn or (lambda: 0.0),
    )
    return launcher, io, paths


def _seed_movie(
    paths: tm.TrackerPaths,
    *,
    link: str = "https://www.district.in/movies/interstellar-movie-tickets-in-chennai-MV1001",
    title: str = "Interstellar",
    user_choice: str = USER_CHOICE_ACTIVE,
    now_ms: int = BASE_NOW_MS,
) -> tuple[str, tm.WatchlistEntry]:
    with RunCatalog(paths.catalog_path, reports_dir=paths.report_dir / "runs") as catalog:
        run = catalog.create_run(
            title=title,
            link=link,
            user_choice=user_choice,
            now_ms=now_ms,
        )
        run_id = run.run_id
    entry = build_watchlist_entry(
        link=link,
        run_id=run_id,
        title=title,
        chosen_theatres=("PVR Palazzo",),
        formats=("IMAX 2D",),
        dates=("2026-12-27",),
        time_range={"start": "10:00", "end": "22:00"},
        wanted_rows=("F", "G"),
        seat_number_range={"min": 5, "max": 20},
        seats_together=2,
        alert_style="silent",
    )
    existing = load_watchlist(paths.watchlist_path)
    existing.append(entry)
    save_watchlist(existing, paths.watchlist_path)
    return run_id, entry


# ---------------------------------------------------------------------------
# a) Menu actions & settings persistence
# ---------------------------------------------------------------------------

def test_menu_exit_and_window_close_explanation(tmp_path: Path) -> None:
    launcher, io, _paths = _make_launcher(tmp_path, ["0"])
    rc = launcher.run_menu()
    assert rc == tm.EXIT_OK
    assert "Closing this window only interrupts scanning" in io.output
    for label in (
        "1. Start",
        "2. Add movie",
        "3. Edit",
        "4. Pause",
        "5. Resume",
        "6. Stop and archive",
        "7. Archive list",
        "8. Change mode",
        "9. Open viewer",
        "0. Exit",
    ):
        assert label in io.output


def test_change_mode_persists_atomically(tmp_path: Path) -> None:
    launcher, io, paths = _make_launcher(tmp_path, ["8", "3", "0"])
    rc = launcher.run_menu()
    assert rc == tm.EXIT_OK
    assert tm.load_settings(paths.settings_path)["mode"] == "more_movies"
    assert "More movies" in io.output

    # Reload via fresh launcher instance
    launcher2, _io2, _ = _make_launcher(tmp_path, ["8", "1", "0"])
    assert launcher2.run_menu() == tm.EXIT_OK
    assert tm.load_settings(paths.settings_path)["mode"] == "more_snapshots"


def test_edit_pause_resume_via_menu(tmp_path: Path) -> None:
    paths = tm.TrackerPaths.under(tmp_path)
    run_id, _entry = _seed_movie(paths)

    launcher, io, _ = _make_launcher(
        tmp_path,
        [
            "10",  # Edit in terminal
            "1",  # movie 1
            "SPI Sathyam",  # theatre
            "2D",  # format
            "Sat, Sun",  # weekdays
            "18:00-23:00",  # time range
            "G, H",  # wanted rows
            "8-16",  # seat range
            "3",  # seats together
            "ring",  # alert style
            "4",  # Pause
            "1",  # run 1
            "5",  # Resume
            "1",  # run 1
            "0",  # Exit
        ],
    )
    assert launcher.run_menu() == tm.EXIT_OK

    updated = load_watchlist(paths.watchlist_path)
    assert len(updated) == 1
    assert updated[0].chosen_theatres == ("SPI Sathyam",)
    assert updated[0].formats == ("2D",)
    assert updated[0].weekdays == ("Sat", "Sun")
    assert updated[0].time_range == {"start": "18:00", "end": "23:00"}
    assert updated[0].wanted_rows == ("G", "H")
    assert updated[0].seat_number_range == {"min": 8, "max": 16}
    assert updated[0].seats_together == 3
    assert updated[0].alert_style == "ring"
    assert f"Paused run: Interstellar [{run_id}]" in io.output
    assert f"Resumed run: Interstellar [{run_id}]" in io.output
    index_html = (paths.report_dir / "index.html").read_text(encoding="utf-8")
    assert '"user_choice":"ACTIVE"' in index_html
    assert '"user_choice":"PAUSED"' not in index_html


def test_open_viewer_rebuilds_missing_index(tmp_path: Path) -> None:
    paths = tm.TrackerPaths.under(tmp_path)
    _seed_movie(paths)
    opened: list[str] = []
    launcher, io, _ = _make_launcher(
        tmp_path,
        ["9", "0"],
        open_fn=lambda url: opened.append(url),
    )
    assert not (paths.report_dir / "index.html").exists()
    assert launcher.run_menu() == tm.EXIT_OK
    index_path = paths.report_dir / "index.html"
    assert index_path.is_file()
    assert len(opened) == 1
    assert opened[0] == index_path.resolve().as_uri()
    assert "rebuilding cleanly" in io.output


# ---------------------------------------------------------------------------
# b) Add movie flow
# ---------------------------------------------------------------------------

def test_add_movie_invalid_link_rejected_without_loading(tmp_path: Path) -> None:
    loads = 0

    def _loader(_parsed, _ts):
        nonlocal loads
        loads += 1
        return _sample_page_info()

    launcher, io, paths = _make_launcher(
        tmp_path,
        ["http://evil.example/movies/foo-MV123"],
        page_loader=_loader,
    )
    assert launcher.add_movie_action() is None
    assert loads == 0
    assert "Invalid movie link" in io.output
    assert load_watchlist(paths.watchlist_path) == []


def test_add_movie_new_counted_load_numbered_selection_and_defaults(tmp_path: Path) -> None:
    calls = []

    def _loader(parsed, ts):
        calls.append((parsed.canonical_url, ts))
        return _sample_page_info()

    # Enter defaults for days/dates, time range, rows, seat range, seats together, alert
    launcher, io, paths = _make_launcher(
        tmp_path,
        [
            "https://www.district.in/movies/interstellar-movie-tickets-in-chennai-MV1001",
            "1, 2",  # theatres
            "1",     # format
            "", "", "", "", "", "",
        ],
        page_loader=_loader,
    )
    run = launcher.add_movie_action()
    assert run is not None
    assert len(calls) == 1
    assert "1. PVR Palazzo" in io.output
    assert "2. SPI Sathyam" in io.output
    assert "1. IMAX 2D" in io.output

    # Verify counted load persisted in catalog.db
    with RunCatalog(paths.catalog_path, reports_dir=paths.report_dir / "runs") as catalog:
        assert catalog.count_recent_page_loads(BASE_NOW_MS) == 1
        assert catalog.count_recent_page_loads(BASE_NOW_MS, kind="movie_page") == 1
        assert catalog.get_run(run.run_id) is not None

    entries = load_watchlist(paths.watchlist_path)
    assert len(entries) == 1
    assert entries[0].chosen_theatres == ("PVR Palazzo", "SPI Sathyam")
    assert entries[0].formats == ("IMAX 2D",)
    assert entries[0].dates == ("2026-12-26", "2026-12-27")
    assert entries[0].time_range == {"start": "09:00", "end": "23:59"}
    assert entries[0].wanted_rows == ("E", "F", "G", "H", "I", "J")
    assert entries[0].seat_number_range == {"min": 1, "max": 30}
    assert entries[0].seats_together == 1
    assert entries[0].alert_style == "silent"


def test_add_movie_block_persists_cooldown_and_never_bypasses(tmp_path: Path) -> None:
    def _blocked_loader(_parsed, _ts):
        raise _CaptchaBlockError("Cloudflare challenge", page_url="https://www.district.in/...", http_status=403)

    launcher, io, paths = _make_launcher(
        tmp_path,
        ["https://www.district.in/movies/interstellar-movie-tickets-in-chennai-MV1001"],
        page_loader=_blocked_loader,
    )
    assert launcher.add_movie_action() is None
    assert "Never bypassing" in io.output
    with RunCatalog(paths.catalog_path, reports_dir=paths.report_dir / "runs") as catalog:
        state = catalog.get_global_block_state()
        assert state.is_blocked(BASE_NOW_MS)
        assert catalog.count_recent_page_loads(BASE_NOW_MS) == 1
        assert catalog.list_runs() == []

    # Second attempt during cooldown refuses without loading page again
    second_calls = 0

    def _second_loader(_parsed, _ts):
        nonlocal second_calls
        second_calls += 1
        return _sample_page_info()

    launcher2, io2, _ = _make_launcher(
        tmp_path,
        ["https://www.district.in/movies/interstellar-movie-tickets-in-chennai-MV1001"],
        page_loader=_second_loader,
    )
    assert launcher2.add_movie_action() is None
    assert second_calls == 0
    assert "global block pause active" in io2.output


@pytest.mark.parametrize("existing_choice", [USER_CHOICE_ACTIVE, USER_CHOICE_PAUSED])
def test_add_movie_existing_live_run_opens_without_duplicate(
    tmp_path: Path, existing_choice: str
) -> None:
    paths = tm.TrackerPaths.under(tmp_path)
    run_id, _ = _seed_movie(paths, user_choice=existing_choice)
    loads = 0

    def _loader(_parsed, _ts):
        nonlocal loads
        loads += 1
        return _sample_page_info()

    launcher, io, _ = _make_launcher(
        tmp_path,
        ["https://www.district.in/movies/interstellar-movie-tickets-in-chennai-MV1001"],
        page_loader=_loader,
    )
    selected = launcher.add_movie_action()
    assert selected is not None
    assert selected.run_id == run_id
    assert loads == 0
    assert "no duplicate created" in io.output


def test_add_movie_archived_suggests_continue_and_new_release(tmp_path: Path) -> None:
    paths = tm.TrackerPaths.under(tmp_path)
    link = "https://www.district.in/movies/interstellar-movie-tickets-in-chennai-MV1001"
    with RunCatalog(paths.catalog_path, reports_dir=paths.report_dir / "runs") as catalog:
        arch = catalog.create_run(
            title="Interstellar",
            link=link,
            user_choice=USER_CHOICE_ACTIVE,
            now_ms=BASE_NOW_MS - 5 * DAY_MS,
        )
        catalog.record_scan_outcome(arch.run_id, status="ok", upcoming_shows_count=1, now_ms=BASE_NOW_MS - 5 * DAY_MS)
        catalog.archive_run(arch.run_id, now_ms=BASE_NOW_MS - 4 * DAY_MS)
        arch_id = arch.run_id

    # Continue path (<= 21 days suggests Continue)
    launcher, io, _ = _make_launcher(tmp_path, [link, "1"])
    res = launcher.add_movie_action()
    assert res is not None and res.run_id == arch_id
    assert "Continue this run (<= 21 days" in io.output
    with RunCatalog(paths.catalog_path, reports_dir=paths.report_dir / "runs") as catalog:
        assert catalog.get_run(arch_id).user_choice == USER_CHOICE_ACTIVE

    # Archive again as > 21 days old, choose new release
    old_now = BASE_NOW_MS + 40 * DAY_MS
    with RunCatalog(paths.catalog_path, reports_dir=paths.report_dir / "runs") as catalog:
        catalog.archive_run(arch_id, now_ms=BASE_NOW_MS)

    launcher2, io2, _ = _make_launcher(
        tmp_path,
        [link, "2", "", "", "", "", "", "", "", ""],
        now_ms=old_now,
    )
    new_run = launcher2.add_movie_action()
    assert new_run is not None and new_run.run_id != arch_id
    assert "Start a new release (> 21 days" in io2.output
    with RunCatalog(paths.catalog_path, reports_dir=paths.report_dir / "runs") as catalog:
        rel_ids = {r["run_id"] for r in catalog.get_related_runs(new_run.run_id)}
        assert arch_id in rel_ids


def test_add_movie_same_title_different_mv_flags_rerelease_and_links(tmp_path: Path) -> None:
    paths = tm.TrackerPaths.under(tmp_path)
    old_run_id, _ = _seed_movie(
        paths,
        link="https://www.district.in/movies/interstellar-movie-tickets-in-chennai-MV1001",
        title="Interstellar",
    )
    launcher, io, _ = _make_launcher(
        tmp_path,
        [
            "https://www.district.in/movies/interstellar-movie-tickets-in-chennai-MV9999",
            "y",  # link as related
            "", "", "", "", "", "", "", "",
        ],
    )
    new_run = launcher.add_movie_action()
    assert new_run is not None and new_run.run_id != old_run_id
    assert "different MV id" in io.output
    assert "re-release" in io.output
    with RunCatalog(paths.catalog_path, reports_dir=paths.report_dir / "runs") as catalog:
        rel_ids = {r["run_id"] for r in catalog.get_related_runs(new_run.run_id)}
        assert old_run_id in rel_ids


# ---------------------------------------------------------------------------
# c) Stop & archive confirmation + exact report path + Archive list actions
# ---------------------------------------------------------------------------

def test_stop_and_archive_requires_confirmation_and_uses_viewer_report_dir(tmp_path: Path) -> None:
    paths = tm.TrackerPaths.under(tmp_path)
    run_id, _ = _seed_movie(paths)

    # Cancel when confirmation is not 'yes' / 'archive'
    launcher_cancel, io_cancel, _ = _make_launcher(tmp_path, ["6", "1", "no", "0"])
    assert launcher_cancel.run_menu() == tm.EXIT_OK
    assert "Archive cancelled" in io_cancel.output
    with RunCatalog(paths.catalog_path, reports_dir=paths.report_dir / "runs") as catalog:
        assert catalog.get_run(run_id).user_choice == USER_CHOICE_ACTIVE

    # Confirm with 'archive'
    launcher_ok, io_ok, _ = _make_launcher(tmp_path, ["6", "1", "archive", "0"])
    assert launcher_ok.run_menu() == tm.EXIT_OK
    expected_report = (paths.report_dir / "runs" / f"{run_id}.html").resolve()
    assert expected_report.is_file()
    with RunCatalog(paths.catalog_path, reports_dir=paths.report_dir / "runs") as catalog:
        rec = catalog.get_run(run_id)
        assert rec.user_choice == USER_CHOICE_ARCHIVED
        assert rec.report_path.resolve() == expected_report
    assert str(expected_report) in io_ok.output


def test_archive_list_view_continue_and_new_release(tmp_path: Path) -> None:
    paths = tm.TrackerPaths.under(tmp_path)
    run_id, _ = _seed_movie(paths, user_choice=USER_CHOICE_ACTIVE)
    launcher_arch, _io_arch, _ = _make_launcher(tmp_path, ["1", "yes"])
    assert launcher_arch.stop_and_archive_action().run_id == run_id

    # View
    opened: list[str] = []
    launcher_view, _io_view, _ = _make_launcher(
        tmp_path,
        ["7", "1", "1", "0"],
        open_fn=lambda url: opened.append(url),
    )
    assert launcher_view.run_menu() == tm.EXIT_OK
    assert len(opened) == 1
    assert f"{run_id}.html" in opened[0]

    # Continue
    launcher_cont, io_cont, _ = _make_launcher(tmp_path, ["7", "1", "2", "0"])
    assert launcher_cont.run_menu() == tm.EXIT_OK
    assert f"Continued archived run: Interstellar [{run_id}]" in io_cont.output

    # Re-archive and test New release
    launcher_rearch, _io_ra, _ = _make_launcher(tmp_path, ["1", "yes"])
    launcher_rearch.stop_and_archive_action()
    launcher_new, _io_new, _ = _make_launcher(
        tmp_path,
        ["7", "1", "3", "", "", "", "", "", "", "", "", "0"],
    )
    assert launcher_new.run_menu() == tm.EXIT_OK
    with RunCatalog(paths.catalog_path, reports_dir=paths.report_dir / "runs") as catalog:
        live = catalog.list_live_runs()
        assert len(live) == 1
        assert live[0].run_id != run_id


# ---------------------------------------------------------------------------
# d) Pre-start plan confirmation & TOO MUCH block
# ---------------------------------------------------------------------------

def test_pre_start_plan_display_confirmation_and_disclaimer(tmp_path: Path) -> None:
    paths = tm.TrackerPaths.under(tmp_path)
    run_id, _ = _seed_movie(paths)

    def _shows(_runs, _entries, now_ms):
        return [
            PlannedShow(
                show_key="s1",
                run_id=run_id,
                title="Interstellar",
                theatre_name="PVR Palazzo",
                start_ms=now_ms + 3 * DAY_MS,
            )
        ]

    started = 0

    def _worker_factory(_mode):
        def _w():
            nonlocal started
            started += 1
            return tm.EXIT_OK
        return _w

    # Decline confirmation
    launcher_no, io_no, _ = _make_launcher(
        tmp_path,
        ["n"],
        shows_provider=_shows,
        sweep_worker_factory=_worker_factory,
    )
    assert launcher_no.start_action(require_confirmation=True) == tm.EXIT_OK
    assert started == 0
    assert "Active movies (1): Interstellar" in io_no.output
    assert "Shows count: 1" in io_no.output
    assert "Expected gap:" in io_no.output
    assert f"/{MAX_SEAT_READS_PER_HOUR} seat reads" in io_no.output
    assert f"/{MAX_TOTAL_PAGE_LOADS_PER_HOUR} total page loads" in io_no.output
    assert "Plan status: OK" in io_no.output
    assert tm.PLAN_DISCLAIMER in io_no.output

    # Accept confirmation
    launcher_yes, _io_yes, _ = _make_launcher(
        tmp_path,
        ["y"],
        shows_provider=_shows,
        sweep_worker_factory=_worker_factory,
    )
    assert launcher_yes.start_action(require_confirmation=True) == tm.EXIT_OK
    assert started == 1


def test_pre_start_refuses_too_much_plan(tmp_path: Path) -> None:
    paths = tm.TrackerPaths.under(tmp_path)
    run_id, _ = _seed_movie(paths)
    tm.save_settings("more_snapshots", paths.settings_path)  # max 8 shows

    def _too_many_shows(_runs, _entries, now_ms):
        return [
            PlannedShow(
                show_key=f"s{i}",
                run_id=run_id,
                title="Interstellar",
                theatre_name="PVR Palazzo",
                start_ms=now_ms + 4 * HOUR_MS,
            )
            for i in range(12)
        ]

    started = 0

    def _worker_factory(_mode):
        def _w():
            nonlocal started
            started += 1
            return tm.EXIT_OK
        return _w

    launcher, io, _ = _make_launcher(
        tmp_path,
        ["y"],
        shows_provider=_too_many_shows,
        sweep_worker_factory=_worker_factory,
    )
    rc = launcher.start_action(require_confirmation=False)
    assert rc == tm.EXIT_ERROR
    assert started == 0
    assert "Plan status: TOO MUCH" in io.output
    assert "Suggestions:" in io.output
    assert tm.PLAN_DISCLAIMER in io.output


# ---------------------------------------------------------------------------
# e) Shared exclusive lock (logs\seat_tracker.lock)
# ---------------------------------------------------------------------------

def test_shared_lock_blocks_second_holder_and_prevents_page_loads(tmp_path: Path) -> None:
    paths = tm.TrackerPaths.under(tmp_path)
    _seed_movie(paths)
    started = 0

    def _worker_factory(_mode):
        def _w():
            nonlocal started
            started += 1
            return tm.EXIT_OK
        return _w

    lock1 = tm.ExclusiveFileLock(paths.lock_path)
    assert lock1.acquire() is True
    try:
        # Second Python lock fails immediately
        lock2 = tm.ExclusiveFileLock(paths.lock_path)
        assert lock2.acquire() is False

        # Start action refuses cleanly without launching worker/loading any page
        launcher, io, _ = _make_launcher(
            tmp_path,
            ["y"],
            sweep_worker_factory=_worker_factory,
        )
        rc = launcher.start_action(require_confirmation=True)
        assert rc == tm.EXIT_LOCKED
        assert started == 0
        assert "Another tracker is already running" in io.output
    finally:
        lock1.release()

    # After release, acquiring succeeds again
    lock3 = tm.ExclusiveFileLock(paths.lock_path)
    assert lock3.acquire() is True
    lock3.release()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows FileShare.None parity check")
def test_windows_lock_matches_powershell_fileshare_none(tmp_path: Path) -> None:
    lock_path = tmp_path / "logs" / "seat_tracker.lock"
    lock = tm.ExclusiveFileLock(lock_path)
    assert lock.acquire() is True
    try:
        ps_cmd = (
            f"$p = '{str(lock_path.resolve()).replace(chr(39), chr(39)*2)}'; "
            "try { "
            "$s = [System.IO.File]::Open($p, [System.IO.FileMode]::OpenOrCreate, "
            "[System.IO.FileAccess]::ReadWrite, [System.IO.FileShare]::None); "
            "$s.Dispose(); exit 0 "
            "} catch [System.IO.IOException] { exit 42 }"
        )
        proc = subprocess.run(
            ["powershell.exe", "-NoProfile", "-Command", ps_cmd],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 42, f"Expected IOException (42), got {proc.returncode}: {proc.stderr}"
    finally:
        lock.release()


# ---------------------------------------------------------------------------
# f) Crash restart backoff, no menu loop, no block restart loop
# ---------------------------------------------------------------------------

def test_supervisor_backoff_sequence_and_reset_after_300s() -> None:
    # Each call simulates (start, end) clock readings and exit code
    results = deque([1, 1, 1, 1, 1, 1, 0])
    durations = deque([10.0, 10.0, 10.0, 10.0, 305.0, 10.0, 5.0])
    clock_val = 0.0
    reading_start = True
    pending_duration = 0.0

    def _clock() -> float:
        nonlocal clock_val, reading_start, pending_duration
        if reading_start:
            reading_start = False
            pending_duration = durations.popleft()
            return clock_val
        reading_start = True
        clock_val += pending_duration
        return clock_val

    sleeps: list[float] = []
    lines: list[str] = []

    def _worker() -> int:
        return results.popleft()

    rc = tm.supervise_worker(
        _worker,
        sleep_fn=lambda s: sleeps.append(s),
        clock_fn=_clock,
        print_fn=lambda msg: lines.append(msg),
    )
    assert rc == tm.EXIT_OK
    # 15 -> 30 -> 60 -> 120 -> (ran 305s -> reset to 15) -> 30
    assert sleeps == [15, 30, 60, 120, 15, 30]
    assert not any("1. Start" in line for line in lines)


@pytest.mark.parametrize("exit_code", [tm.EXIT_OK, tm.EXIT_BLOCKED, tm.EXIT_LOCKED, tm.EXIT_SIGINT])
def test_supervisor_never_restarts_on_clean_or_block_exit(exit_code: int) -> None:
    calls = 0
    sleeps: list[float] = []

    def _worker() -> int:
        nonlocal calls
        calls += 1
        return exit_code

    rc = tm.supervise_worker(
        _worker,
        sleep_fn=lambda s: sleeps.append(s),
        print_fn=lambda _msg: None,
    )
    assert rc == exit_code
    assert calls == 1
    assert sleeps == []


def test_bat_launcher_exists_is_thin_and_readme_updated() -> None:
    bat_path = REPO_ROOT / "start_movie_tracker.bat"
    assert bat_path.is_file()
    bat_text = bat_path.read_text(encoding="utf-8")
    assert "track_movies.py" in bat_text
    assert "%*" in bat_text
    assert ".venv\\Scripts\\python.exe" in bat_text
    assert len(bat_text.splitlines()) <= 25

    readme_text = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    assert "Multi-Movie Seat Tracker" in readme_text
    assert "start_movie_tracker.bat" in readme_text
    assert "track_movies.py" in readme_text
    assert "ff_profile_multi" in readme_text
    assert "seat_tracker.lock" in readme_text
    assert "run_catalog import" in readme_text


def test_add_movie_backfills_watchlist_for_imported_existing_run(tmp_path: Path) -> None:
    paths = tm.TrackerPaths.under(tmp_path)
    link = "https://www.district.in/movies/dune-part-three-movie-tickets-in-chennai-MV207332"
    with RunCatalog(paths.catalog_path, reports_dir=paths.report_dir / "runs") as catalog:
        imported = catalog.create_run(
            title="Dune: Part Three",
            link=link,
            user_choice=USER_CHOICE_ACTIVE,
            now_ms=BASE_NOW_MS,
        )
        imported_run_id = imported.run_id

    # Imported run exists in catalog.db, but watchlist.json does not exist yet.
    assert not paths.watchlist_path.exists()
    loads = 0

    def fake_loader(_parsed, _ts):
        nonlocal loads
        loads += 1
        return tm.MoviePageInfo(
            title="Dune: Part Three",
            theatres=("PVR Palazzo", "SPI Sathyam"),
            formats=("IMAX 2D",),
        )

    launcher, io, _ = _make_launcher(
        tmp_path,
        [
            link,
            "1",  # theatre: PVR Palazzo
            "1",  # format: IMAX 2D
            "",   # days default
            "",   # time default
            "",   # rows default
            "",   # seat range default
            "",   # seats together default
            "",   # alert style default
        ],
        page_loader=fake_loader,
    )
    assert launcher.add_movie_action() is not None
    assert loads == 1
    assert f"Added watchlist entry for existing run {imported_run_id}" in io.output

    with RunCatalog(paths.catalog_path, reports_dir=paths.report_dir / "runs") as catalog:
        live = catalog.list_live_runs()
        assert len(live) == 1
        assert live[0].run_id == imported_run_id

    entries = load_watchlist(paths.watchlist_path)
    assert len(entries) == 1
    assert entries[0].run_id == imported_run_id
    assert entries[0].chosen_theatres == ("PVR Palazzo",)


def test_edit_accepts_numbers_and_plan_filters_by_watchlist_entry(tmp_path: Path) -> None:
    from src.seat_timeline import SeatTimelineStore

    paths = tm.TrackerPaths.under(tmp_path)
    link = "https://www.district.in/movies/dune-part-three-movie-tickets-in-chennai-MV207332"
    with RunCatalog(paths.catalog_path, reports_dir=paths.report_dir / "runs") as catalog:
        run = catalog.create_run(
            title="Dune: Part Three",
            link=link,
            user_choice=USER_CHOICE_ACTIVE,
            now_ms=BASE_NOW_MS,
        )
        run_id = run.run_id
        db_path = run.db_path

    # Seed two theatres in the run DB (both upcoming).
    with SeatTimelineStore(db_path) as store:
        for idx, (theatre, show_time) in enumerate(
            [
                ("PVR Palazzo", "01:05 PM"),
                ("INOX Phoenix", "04:40 PM"),
            ]
        ):
            store.record_snapshot(
                show_key=f"show-{idx}",
                theatre_name=theatre,
                movie_name="Dune: Part Three",
                format_label="IMAX 2D",
                show_date="2026-12-27",
                show_time=show_time,
                raw_seats=[{"seat_id": "E10", "row_label": "E", "seat_number": 10, "status": "open"}],
                captured_at_ms=BASE_NOW_MS,
            )

    entry = build_watchlist_entry(
        link=link,
        run_id=run_id,
        title="Dune: Part Three",
        chosen_theatres=("PVR Palazzo", "INOX Phoenix"),
        formats=("IMAX 2D",),
        weekdays=("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"),
        time_range={"start": "09:00", "end": "23:59"},
        wanted_rows=("E",),
        seat_number_range={"min": 1, "max": 20},
        seats_together=1,
        alert_style="ring",
    )
    tm.save_watchlist([entry], paths.watchlist_path)

    launcher, _io, _ = _make_launcher(
        tmp_path,
        [
            "10",  # Edit in terminal
            "1",  # Movie 1
            "2",  # Choose theatre #2 -> PVR Palazzo (sorted: 1=INOX Phoenix, 2=PVR Palazzo)
            "",   # Keep format
            "",   # Keep days
            "",   # Keep time range
            "",   # Keep rows
            "",   # Keep seat range
            "",   # Keep seats together
            "",   # Keep alert style
            "0",  # Exit
        ],
    )
    assert launcher.run_menu() == tm.EXIT_OK

    updated = load_watchlist(paths.watchlist_path)
    assert updated[0].chosen_theatres == ("PVR Palazzo",)

    with RunCatalog(paths.catalog_path, reports_dir=paths.report_dir / "runs") as catalog:
        planned = tm.collect_planned_shows_from_db(
            catalog.list_live_runs(), updated, BASE_NOW_MS
        )
    assert len(planned) == 1
    assert planned[0].theatre_name == "PVR Palazzo"


def test_edit_lists_db_theatres_numbered_even_when_watchlist_had_digit_or_commas(
    tmp_path: Path,
) -> None:
    from src.seat_timeline import SeatTimelineStore

    paths = tm.TrackerPaths.under(tmp_path)
    link = "https://www.district.in/movies/dune-part-three-movie-tickets-in-chennai-MV207332"
    full_name = "PVR Palazzo, The Nexus Vijaya Mall, Chennai"
    with RunCatalog(paths.catalog_path, reports_dir=paths.report_dir / "runs") as catalog:
        run = catalog.create_run(
            title="Dune: Part Three",
            link=link,
            user_choice=USER_CHOICE_ACTIVE,
            now_ms=BASE_NOW_MS,
        )
        run_id = run.run_id
        db_path = run.db_path

    with SeatTimelineStore(db_path) as store:
        store.record_snapshot(
            show_key="show-0",
            theatre_name=full_name,
            movie_name="Dune: Part Three",
            format_label="IMAX 2D",
            show_date="2026-12-27",
            show_time="01:05 PM",
            raw_seats=[{"seat_id": "E10", "row_label": "E", "seat_number": 10, "status": "open"}],
            captured_at_ms=BASE_NOW_MS,
        )

    # Simulate corrupted watchlist entry where Edit had previously stored "1".
    bad_entry = build_watchlist_entry(
        link=link,
        run_id=run_id,
        title="Dune: Part Three",
        chosen_theatres=("1",),
        formats=("IMAX 2D",),
        weekdays=("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"),
        time_range={"start": "09:00", "end": "23:59"},
        wanted_rows=("E",),
        seat_number_range={"min": 1, "max": 20},
        seats_together=1,
        alert_style="ring",
    )
    tm.save_watchlist([bad_entry], paths.watchlist_path)

    launcher, io, _ = _make_launcher(
        tmp_path,
        [
            "10",  # Edit in terminal
            "1",  # Movie 1
            "1",  # Pick #1 from DB theatres -> full comma-containing name!
            "", "", "", "", "", "", "",
            "0",  # Exit
        ],
    )
    assert launcher.run_menu() == tm.EXIT_OK
    assert f"1. {full_name}" in io.output
    updated = load_watchlist(paths.watchlist_path)
    assert updated[0].chosen_theatres == (full_name,)


def test_edit_shows_available_dates_and_timings_and_accepts_date_numbers(
    tmp_path: Path,
) -> None:
    from src.seat_timeline import SeatTimelineStore

    paths = tm.TrackerPaths.under(tmp_path)
    link = "https://www.district.in/movies/dune-part-three-movie-tickets-in-chennai-MV207332"
    full_name = "PVR Palazzo, The Nexus Vijaya Mall, Chennai"
    with RunCatalog(paths.catalog_path, reports_dir=paths.report_dir / "runs") as catalog:
        run = catalog.create_run(
            title="Dune: Part Three",
            link=link,
            user_choice=USER_CHOICE_ACTIVE,
            now_ms=BASE_NOW_MS,
        )
        run_id = run.run_id
        db_path = run.db_path

    with SeatTimelineStore(db_path) as store:
        for idx, (sdate, stime) in enumerate(
            [
                ("2026-12-26", "10:10 AM"),
                ("2026-12-26", "04:40 PM"),
                ("2026-12-27", "01:05 PM"),
            ]
        ):
            store.record_snapshot(
                show_key=f"show-{idx}",
                theatre_name=full_name,
                movie_name="Dune: Part Three",
                format_label="IMAX 2D",
                show_date=sdate,
                show_time=stime,
                raw_seats=[{"seat_id": "E10", "row_label": "E", "seat_number": 10, "status": "open"}],
                captured_at_ms=BASE_NOW_MS,
            )

    entry = build_watchlist_entry(
        link=link,
        run_id=run_id,
        title="Dune: Part Three",
        chosen_theatres=(full_name,),
        formats=("IMAX 2D",),
        weekdays=("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"),
        time_range={"start": "09:00", "end": "23:59"},
        wanted_rows=("E",),
        seat_number_range={"min": 1, "max": 20},
        seats_together=1,
        alert_style="ring",
    )
    tm.save_watchlist([entry], paths.watchlist_path)

    launcher, io, _ = _make_launcher(
        tmp_path,
        [
            "10",  # Edit in terminal
            "1",  # Movie 1
            "1",  # Theatre #1
            "1",  # Format #1
            "2",  # Date #2 -> 2026-12-27
            "", "", "", "", "", "",
            "0",  # Exit
        ],
    )
    assert launcher.run_menu() == tm.EXIT_OK
    assert "Available upcoming dates & show timings:" in io.output
    assert "1. 2026-12-26" in io.output
    assert "10:10 AM" in io.output and "04:40 PM" in io.output
    assert "2. 2026-12-27" in io.output
    assert "01:05 PM" in io.output
    assert "Show timings on selected date(s): 01:05 PM" in io.output

    updated = load_watchlist(paths.watchlist_path)
    assert updated[0].dates == ("2026-12-27",)
    assert updated[0].weekdays == ()


def test_archive_refused_while_a_sweep_holds_the_lock(tmp_path: Path) -> None:
    paths = tm.TrackerPaths.under(tmp_path)
    with RunCatalog(paths.catalog_path, reports_dir=paths.report_dir / "runs") as catalog:
        run = catalog.create_run(
            title="Busy",
            link="https://www.district.in/movies/busy-movie-tickets-in-chennai-MV7788",
            user_choice=USER_CHOICE_ACTIVE,
            now_ms=BASE_NOW_MS,
        )
    launcher, io, _ = _make_launcher(tmp_path, ["1", "yes"])
    lock = tm.ExclusiveFileLock(paths.lock_path)
    assert lock.acquire()
    try:
        assert launcher.stop_and_archive_action() is None
    finally:
        lock.release()
    assert "running" in io.output
    with RunCatalog(paths.catalog_path) as catalog:
        assert catalog.get_run(run.run_id).user_choice == USER_CHOICE_ACTIVE


def test_worker_waits_out_a_block_with_browser_closed_then_resumes(tmp_path: Path) -> None:
    now = {"ms": BASE_NOW_MS}
    events: list[str] = []
    lines: list[str] = []
    until = BASE_NOW_MS + 30 * 60_000

    class _Runner:
        async def step(self):
            events.append(f"step@{now['ms'] >= until}")
            if len(events) > 3:
                raise KeyboardInterrupt
            return tm.MultiStepResult(status="OK")

    @contextlib.asynccontextmanager
    async def _session():
        events.append("open")
        try:
            yield _Runner()
        finally:
            events.append("close")

    async def _sleep(seconds: float) -> None:
        now["ms"] += int(seconds * 1000)

    with RunCatalog(tmp_path / "catalog.db") as catalog:
        catalog.record_global_block("HTTP 429", now_ms=BASE_NOW_MS)
        with pytest.raises(KeyboardInterrupt):
            asyncio.run(
                tm.run_sweep_sessions(
                    _session,
                    catalog=catalog,
                    once=False,
                    clock_ms=lambda: now["ms"],
                    sleep_fn=_sleep,
                    print_fn=lines.append,
                )
            )
    assert events[0] == "open" and now["ms"] >= until
    assert "step@False" not in events
    assert any("[BLOCKED]" in line for line in lines)


def test_worker_closes_browser_when_a_step_reports_a_block(tmp_path: Path) -> None:
    events: list[str] = []
    now = {"ms": BASE_NOW_MS}

    with RunCatalog(tmp_path / "catalog.db") as catalog:

        class _Runner:
            async def step(self):
                if "close" not in events:
                    state = catalog.record_global_block("HTTP 429", now_ms=now["ms"])
                    return tm.MultiStepResult(status="BLOCKED", next_wake_ms=state.block_until_ms)
                events.append("resumed")
                raise KeyboardInterrupt

        @contextlib.asynccontextmanager
        async def _session():
            events.append("open")
            try:
                yield _Runner()
            finally:
                events.append("close")

        async def _sleep(seconds: float) -> None:
            events.append("sleep")
            now["ms"] += int(seconds * 1000)

        with pytest.raises(KeyboardInterrupt):
            asyncio.run(
                tm.run_sweep_sessions(
                    _session, catalog=catalog, once=False, clock_ms=lambda: now["ms"],
                    sleep_fn=_sleep, print_fn=lambda _m: None,
                )
            )
    assert events[:3] == ["open", "close", "sleep"]
    assert "resumed" in events


def test_add_movie_load_is_paced_and_reserved_with_real_time(tmp_path: Path) -> None:
    now = {"ms": BASE_NOW_MS}
    sleeps: list[float] = []
    loaded_at: list[int] = []

    def _sleep(seconds: float) -> None:
        sleeps.append(seconds)
        now["ms"] += int(seconds * 1000) + 1

    def _loader(_parsed, ts: int):
        loaded_at.append(ts)
        return _sample_page_info()

    launcher, _io, paths = _make_launcher(tmp_path, [], page_loader=_loader, sleep_fn=_sleep)
    launcher.clock_ms = lambda: now["ms"]
    parsed = tm.parse_movie_link("https://www.district.in/movies/paced-movie-tickets-in-chennai-MV7790")
    with RunCatalog(paths.catalog_path) as catalog:
        catalog.reserve_page_load(None, kind="movie_page", now_ms=BASE_NOW_MS - 2000)
        assert launcher._load_counted_movie_page(catalog, parsed) is not None
        assert len(sleeps) == 1 and 8.0 <= sleeps[0] <= 16.0
        assert loaded_at == [now["ms"]]
        assert catalog.get_last_page_load_ms() == now["ms"]
        assert now["ms"] - (BASE_NOW_MS - 2000) >= 10_000


def test_add_movie_loads_nothing_during_failure_pause(tmp_path: Path) -> None:
    loads: list[int] = []
    launcher, io, paths = _make_launcher(tmp_path, [], page_loader=lambda _p, ts: loads.append(ts))
    parsed = tm.parse_movie_link("https://www.district.in/movies/paused-movie-tickets-in-chennai-MV7791")
    with RunCatalog(paths.catalog_path) as catalog:
        for _ in range(3):
            catalog.record_load_failure(BASE_NOW_MS)
        assert launcher._load_counted_movie_page(catalog, parsed) is None
        assert catalog.count_recent_page_loads(BASE_NOW_MS) == 0
    assert loads == []
    assert "paused after repeated load failures until" in io.output


def test_menu_add_and_edit_open_the_picker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    launcher, io, _ = _make_launcher(tmp_path, ["2", "3", "0"])
    opened: list[bool] = []
    monkeypatch.setattr(tm, "run_picker", lambda _service, **kw: opened.append(kw["add"]))
    assert launcher.run_menu() == tm.EXIT_OK
    assert opened == [True, False]
    assert "10. Edit in terminal" in io.output


def test_open_picker_bat_passes_the_picker_flag() -> None:
    text = (REPO_ROOT / "open_picker.bat").read_text(encoding="utf-8")
    assert "track_movies.py\" --picker %*" in text
    assert "open_picker.bat" in (REPO_ROOT / "README.md").read_text(encoding="utf-8")
